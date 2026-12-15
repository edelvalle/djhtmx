import logging
from typing import Any, Literal, assert_never

import pydantic_core
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from pydantic import BaseModel, TypeAdapter

from .commands import (
    Command,
    Destroy,
    DispatchDOMEvent,
    Focus,
    Open,
    PushURL,
    Redirect,
    ReplaceURL,
    ScrollIntoView,
    SendHtml,
)
from .exceptions import UnknownEventHandler
from .introspection import parse_request_data
from .repo import Repository
from .utils import get_params
from .utils.json import _dump_json

__all__ = ("ComponentsAdded", "ComponentsRemoved", "Consumer")


class ComponentsRemoved(BaseModel):
    type: Literal["removed"]
    component_ids: list[str]


class ComponentsAdded(BaseModel):
    type: Literal["added"]
    states: list[str]
    subscriptions: dict[str, str]


Event = ComponentsRemoved | ComponentsAdded
EventAdapter: TypeAdapter[Event] = TypeAdapter(Event)


class Consumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        await self.accept()
        self.repo = Repository.from_websocket(self.scope["user"])

    async def receive_json(self, event_data: dict[str, Any]):
        if headers := event_data.pop("HEADERS", None):
            url = headers["HX-Current-URL"]
            component_id = headers["HX-Component-Id"]
            event_handler = headers["HX-Component-Handler"]
            params = get_params(url)
            self.repo.params.clear()
            self.repo.params.update(params)  # type: ignore
            try:
                async for command in self.repo.adispatch_event(
                    component_id, event_handler, parse_request_data(event_data)
                ):
                    match command:
                        case SendHtml(html):
                            await self.send(html)
                        case (
                            Destroy()
                            | Redirect()
                            | Focus()
                            | ScrollIntoView()
                            | DispatchDOMEvent()
                            | PushURL()
                            | Open()
                            | ReplaceURL()
                        ):
                            await self.send_json(command)
                        case unreachable:
                            assert_never(unreachable)
            except UnknownEventHandler:
                # Refused and logged by the command processor; nothing ran.
                return

    async def send_commands(self, commands: list[Command]):
        for command in commands:
            await self.send_json(command)

    @classmethod
    async def decode_json(cls, text_data) -> dict[str, Any]:
        return pydantic_core.from_json(text_data)

    @classmethod
    async def encode_json(cls, content) -> str:
        return _dump_json(content)


logger = logging.getLogger(__name__)
