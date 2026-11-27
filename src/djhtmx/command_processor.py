"""Command processor for djhtmx.

Owns the command loop that drives an event from its initial `Execute` (or
other root command) through to the stream of `ProcessedCommand` values that
the transport layer (HTTP endpoint, SSE renderer) turns into wire output.

This module is the single source of truth for command semantics.
`Repository` keeps responsibility for component lifecycle, session storage,
template rendering, and query parameter patching — i.e. the *state* a
command consults — but the *decisions* about what each command means live
here.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Generator, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, assert_never

from djhtmx.global_events import HtmxUnhandledError
from djhtmx.tracing import tracing_span

from .command_queue import CommandQueue
from .commands import (
    BuildAndRender,
    Command,
    Destroy,
    DispatchDOMEvent,
    Emit,
    Execute,
    Focus,
    HandleSSEEvents,
    InternalCommand,
    InvalidateModelCache,
    Open,
    ProcessedCommand,
    PushURL,
    Redirect,
    Render,
    ReplaceURL,
    ScrollIntoView,
    SendHtml,
    Signal,
    SkipRender,
)
from .component import (
    LISTENERS,
    HtmxComponent,
)
from .exceptions import LoginRequired, UnknownEventHandler
from .introspection import filter_parameters
from .settings import LOGIN_URL

if TYPE_CHECKING:
    from .repo import Repository

logger = logging.getLogger(__name__)


class CommandProcessor:
    """Run djhtmx commands against a `Repository` and yield processed commands.

    Instantiated per command run.  The processor is stateless beyond its repository reference; all
    session and component state lives on the `Repository`.

    """

    def __init__(self, repo: Repository):
        self.repo = repo

    def process(self, commands: Iterable[Command | InternalCommand]) -> Generator[ProcessedCommand]:
        """Drive the command queue until exhausted, yielding processed output.

        Converts a component that requires a logged-in user and got none into a redirect to
        `LOGIN_URL`, so a request arriving on a dead session lands on the login page instead of
        answering with a 500.  `Repository.build` is what decides that, raising `LoginRequired` no
        matter which layer rejected the user.

        """
        from .sse import sse_source_session
        from .utils import compact_hash

        roots = list(commands)
        queue = CommandQueue(roots)
        with tracing_span(
            "djhtmx.CommandProcessor.process",
            session=compact_hash(self.repo.session.id),
            roots=str(len(roots)),
        ):
            try:
                with sse_source_session(self.repo.session.id):
                    while queue:
                        yield from self._run_command(queue)
            except LoginRequired as e:
                logger.info("HTMX component %s requires a logged user", e.component_name)
                yield Redirect(LOGIN_URL)

    def _run_command(self, commands: CommandQueue) -> Generator[ProcessedCommand]:
        repo = self.repo
        command = commands.pop()
        logger.debug("COMMAND: %s", command)
        commands_to_append: list[Command] = []
        match command:
            case Execute(component_id, event_handler, event_data):
                commands.processing_component_id = component_id
                match repo.get_component_by_id(component_id):
                    case Destroy() as command:
                        yield command
                    case HtmxComponent() as component:
                        method = _get_event_handler(component, event_handler, repo.user)
                        handler_kwargs = filter_parameters(method, event_data)
                        emitted_commands = _drain_commands_safely(method, **handler_kwargs)
                        yield from self._process_emitted_commands(
                            component,
                            emitted_commands,
                            commands,
                            during_execute=True,
                            method_name=event_handler,
                        )

            case HandleSSEEvents(component_id, envelopes):
                commands.processing_component_id = component_id
                match repo.get_component_by_id(component_id):
                    case Destroy():
                        # Stale consumer record: the component was destroyed elsewhere in this
                        # dispatch (or earlier) but its SSE consumer entry in Redis hasn't been
                        # cleaned up yet.  Silently skip; the browser-side OOB delete has already
                        # been (or will be) emitted by whoever destroyed it.
                        return
                    case HtmxComponent() as component:
                        handler = getattr(component, "_handle_sse_events", None)
                        if handler is None:
                            # Component dropped its SSE subscription between
                            # enqueue and dispatch; nothing to do.
                            return
                        emitted_commands = []
                        for envelope in envelopes:
                            emitted_commands.extend(_drain_commands_safely(handler, envelope))
                        yield from self._process_emitted_commands(
                            component,
                            emitted_commands,
                            commands,
                            during_execute=False,
                            method_name="_handle_sse_events",
                        )

            case SkipRender(component):
                commands.processing_component_id = component.id
                repo.session.store(component)

            case BuildAndRender(component_type, state, oob, parent_id):
                commands.processing_component_id = state.get("id", "")
                component = repo.build(component_type.__name__, state)
                child_id = component.id
                repo.session.register_child(parent_id, child_id)
                commands_to_append.append(Render(component, oob=oob))

            case Render(component, template, oob, lazy, context):
                commands.processing_component_id = component.id
                html = repo.render_html(
                    component, oob=oob, template=template, lazy=lazy, context=context
                )
                yield SendHtml(html, debug_trace=f"{component.hx_name}({component.id})")

            case Destroy(component_id) as command:
                commands.processing_component_id = component_id
                repo.unregister_component(component_id)
                yield command

            case Emit(event):
                for component in repo.get_components_by_names(*LISTENERS[type(event)]):
                    commands.processing_component_id = component.id
                    logger.debug("< AWAKED: %s id=%s", component.hx_name, component.id)
                    try:
                        emitted_commands = _drain_commands_unsafely(
                            component._handle_event,  # type: ignore
                            event,
                        )
                    except Exception as error:
                        logger.exception(
                            "HTMX unhandled error in the event handler of %s",
                            component.__class__.__name__,
                        )
                        # Don't enter a spiral of death with HtmxUnhandledError
                        if not isinstance(event, HtmxUnhandledError):
                            emitted_commands = [Emit(HtmxUnhandledError(error))]
                        else:
                            raise
                    yield from self._process_emitted_commands(
                        component,
                        emitted_commands,
                        commands,
                        during_execute=False,
                        method_name="_handle_event",
                    )

            case Signal(signals):
                commands.processing_component_id = ""
                for component_or_destroy in repo.get_components_subscribed_to(signals):
                    match component_or_destroy:
                        case Destroy() as command:
                            yield command
                        case component:
                            logger.debug("< AWAKED: %s id=%s", component.hx_name, component.id)
                            commands_to_append.append(Render(component))

            case InvalidateModelCache(model_class, pk):
                commands.processing_component_id = ""
                repo.invalidate_model_cache(model_class, pk)

            case (
                Open()
                | ReplaceURL()
                | PushURL()
                | Redirect()
                | Focus()
                | ScrollIntoView()
                | DispatchDOMEvent() as command
            ):
                commands.processing_component_id = ""
                yield command

        commands.extend(commands_to_append)
        repo.session.flush()

    def _process_emitted_commands(
        self,
        component: HtmxComponent,
        emitted_commands: Iterable[Command] | None,
        commands: CommandQueue,
        during_execute: bool,
        method_name: str | None = None,
    ) -> Iterable[ProcessedCommand]:
        """Normalise the commands a handler emitted for `component`.

        Shared post-processing for the three handler entry points (`Execute`, `Emit` fan-out,
        `HandleSSEEvents`).  Rules:

        - If the handler returns `None` or yields nothing, enqueue an implicit default
          `Render(component)`.

        - If the handler yields `SkipRender(component)` (i.e. of the same component being handled),
          suppress the implicit default render for this invocation.  Other yielded commands still
          take effect.

        - An explicit `Render(component)` likewise stands in for the default render.

        - Under `during_execute=True` (HTTP direct event handler), the default render — and any
          partial `Render` for the same component with `lazy is None` — is forced non-lazy.  In the
          `Emit`/`HandleSSEEvents` paths the default render respects `component.lazy`.

        - Query-patcher parameter changes emit a `ReplaceURL` and a `Signal` for subscribers.

        """
        repo = self.repo
        component_was_rendered = False
        commands_to_add: list[Command | InternalCommand] = []
        for command in emitted_commands or []:
            self._record_command(command, component, method_name)
            if method_name:
                logger.debug("< YIELD: %s.%s -> %s", component.hx_name, method_name, command)
            component_was_rendered = component_was_rendered or (
                isinstance(command, SkipRender | Render) and command.component.id == component.id
            )
            if (
                component_was_rendered
                and during_execute
                and isinstance(command, Render)
                and command.lazy is None
            ):
                # make partial updates not lazy during_execute
                command.lazy = False
            if isinstance(command, InvalidateModelCache):
                # Not queued: the other listeners of the same Emit, and the other consumers of the
                # same SSE wakeup, are hydrated before the queue would reach it.
                repo.invalidate_model_cache(command.model_class, command.pk)
            else:
                commands_to_add.append(command)

        if not component_was_rendered:
            commands_to_add.append(
                Render(component, lazy=False if during_execute else component.lazy)
            )

        if signals := repo.update_params_from(component):
            yield ReplaceURL.from_params(repo.params)
            commands_to_add.append(Signal({(signal, component.id) for signal in signals}))

        commands.extend(commands_to_add)
        repo.session.store(component)

    @classmethod
    @contextmanager
    def _install_recorder(cls) -> Iterator[CommandRecorder]:
        """Record the commands handlers yield while the block runs.

        The recorder lives in a `ContextVar`, so it also reaches the handlers that run on another
        thread inside the block: the SSE drain goes through `sse_executor.submit_sse_render`, which
        carries the context over to whichever thread renders.

        A recorder already installed is reused instead of shadowed, so several watchers open at
        once (`with htmx.assertYields(Redirect), htmx.assertEmits(Message)`) share one tape and
        each reads the window that opened with it.

        """
        if (recorder := _recorder.get()) is not None:
            yield recorder
        else:
            recorder = CommandRecorder()
            token = _recorder.set(recorder)
            try:
                yield recorder
            finally:
                _recorder.reset(token)

    def _record_command(
        self,
        command: Command,
        component: HtmxComponent,
        method_name: str | None,
    ) -> None:
        """Hand a command a handler just yielded to the recorder, if one is installed.

        Only what a handler yields reaches here.  The commands djhtmx adds on its own -- the
        default `Render` for a handler that yielded nothing, the `ReplaceURL`/`Signal` pair a
        query patcher produces, the `SendHtml` a `Render` becomes -- are added elsewhere and are
        deliberately out of the tape: a test that asks what a block yielded means the handlers'
        yields.

        """
        if (recorder := _recorder.get()) is not None:
            source = f"{component.hx_name}.{method_name}" if method_name else component.hx_name
            recorder.commands.append(RecordedCommand(command=command, source=source))


@dataclass(frozen=True, slots=True)
class RecordedCommand:
    """A command a handler yielded, and where it came from.

    `source` names the handler that yielded it (`TodoItem.toggle_editing`).

    """

    command: Command
    source: str

    def describe(self) -> str:
        """Answer with the command and the handler that yielded it, in one short piece of text.

        A command carrying a component names it by hx-name and id rather than printing its whole
        state, which is what keeps an assertion message readable.

        """
        match self.command:
            case Emit(event=event):
                described = f"Emit({event!r})"
            case Render(component=component) | SkipRender(component=component) as command:
                described = f"{type(command).__name__}({component.hx_name}#{component.id})"
            case (
                BuildAndRender()
                | Destroy()
                | Open()
                | Focus()
                | ScrollIntoView()
                | Redirect()
                | DispatchDOMEvent()
                | PushURL()
                | ReplaceURL()
                | Execute()
                | InvalidateModelCache() as command
            ):
                described = repr(command)
            case unreachable:
                assert_never(unreachable)
        return f"{self.source} -> {described}"


class CommandRecorder:
    """The tape of commands handlers yielded while it was installed.

    One recorder serves every watcher open at the same time: a watcher keeps the length of the
    tape at the moment it opened and reads through `since`, so what it sees is what the handlers
    yielded inside it.

    """

    def __init__(self):
        self.commands: list[RecordedCommand] = []

    def since(self, start: int) -> list[RecordedCommand]:
        """The commands recorded after `start`."""
        return self.commands[start:]


def _get_event_handler(
    component: HtmxComponent, event_handler: str, user: object
) -> Callable[..., Any]:
    """Return the event handler `event_handler` of `component`, which a request asked to run.

    The name comes from the URL of the request, so it is not trusted.  A name that starts with `_`
    is never run, whatever the component declares: `__init__`, `__setattr__` or `_handle_event`
    would let a request rebuild the component or change any of its fields.  Any other name must be
    an event handler of the component.  Otherwise log the attempt, run nothing, and raise
    `UnknownEventHandler`.

    """
    if event_handler.startswith("_") or event_handler not in type(component)._event_handler_params:
        logger.warning(
            "Refused event handler %r of %s for user %s",
            event_handler,
            component.hx_name,
            getattr(user, "pk", None),
        )
        raise UnknownEventHandler(component.hx_name, event_handler)
    else:
        return getattr(component, event_handler)


def _drain_commands_safely[**P](
    handler: Callable[P, Iterable[Command] | None], *args: P.args, **kwargs: P.kwargs
) -> list[Command]:
    """Drains the `handler` for commands.

    Any error while calling the handler or during the drain gets converted
    trapped and transformed to an ``Emit`` of ``HtmxUnhandledError``.  Any annotation (given by
    `annotate_handler`:func:) gets recorded.  If `trap_error` is False, errors are propagated.

    """
    try:
        return _drain_commands_unsafely(handler, *args, **kwargs)
    except Exception as error:
        annotations = getattr(handler, "_htmx_annotations_", None)
        logger.exception("HTMX unhandled exception in component")
        return [Emit(HtmxUnhandledError(error, handler_annotations=annotations))]


def _drain_commands_unsafely[**P](
    handler: Callable[P, Iterable[Command] | None], *args: P.args, **kwargs: P.kwargs
) -> list[Command]:
    yielded = handler(*args, **kwargs)
    return list(yielded) if yielded is not None else []


_recorder: ContextVar[CommandRecorder | None] = ContextVar("djhtmx.command_recorder", default=None)


__all__ = ["CommandProcessor", "CommandRecorder", "RecordedCommand"]
