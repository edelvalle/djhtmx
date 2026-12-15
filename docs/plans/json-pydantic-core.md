# Remove `djhtmx.json` and `orjson`, use pydantic-core — plan

## Goal

Drop the `orjson` dependency and delete `src/djhtmx/json.py`.  JSON is read with `pydantic_core.from_json` and written with a small private `_dump_json` helper over `pydantic_core.to_json`.  This ships as **1.8.0**.

`pydantic_core` is already a hard dependency (it ships with `pydantic`).  Removing `orjson` drops a dependency and a bespoke serialization module that mostly re-implements what `pydantic_core` does natively.

Only the sites that read or write non-model JSON through `djhtmx.json` change.  Serialization of pydantic models and `TypeAdapter`s is completely out of scope and is not touched.

## Why a minor release

`djhtmx.json` was never a documented API: the README, the skills and the CHANGELOG never mention it, it has no docstrings, and `djhtmx/__init__.py` exports only `middleware`.  It is internal plumbing whose name lacks a leading underscore, so removing it is treated as an internal change, not a breaking one.

## Why it is safe

Re-verified with `pydantic_core` 2.46.4 against `orjson` 3.10.7, comparing `orjson.dumps(o, default).decode()` with `pydantic_core.to_json(o, fallback=_fallback).decode()`, and `orjson.loads` with `pydantic_core.from_json`:

- `from_json` matches `orjson.loads` for `"false"`, `null`, numbers, strings and objects, from both `str` and `bytes`.
- Identical output for naive `datetime`, `date`, `UUID`, `Decimal`, `defaultdict[str, set]`, `frozenset`, `Enum`, a stdlib dataclass with a `set` field, a nested `BaseModel`, a generator, a `gettext_lazy` string, an object with `__json__`, and non-ASCII strings.
- `pydantic_core` serializes `set`, `frozenset`, generators, dataclasses, `Enum`, `BaseModel`, `datetime`/`date`/`timedelta`/`UUID`/`Decimal` natively; the fallback is only reached for Django lazy strings, `Model` instances and `__json__` objects.
- jiter, the parser behind `from_json`, also caches strings by hash, but on a hash match it compares the strings before reusing the cached one ([`py_string_cache.rs`](https://github.com/pydantic/jiter/blob/main/crates/jiter/src/py_string_cache.rs)), so it does not share CVE-2026-111182.

Behavioral deltas, each harmless:

1. **Timezone-aware `datetime`**: `+00:00` becomes `Z`.  Both are valid RFC 3339.
2. **`timedelta`**: `P0DT00H01M30S` (Django's format) becomes `PT1M30S`.  Both are ISO 8601 durations.
3. **Leniency**: integers beyond 64 bits, non-`str` dict keys and `bytes` raised in `orjson` and serialize in `pydantic_core`.  This only turns former `TypeError`s into output.

## Current API and call sites

`src/djhtmx/json.py` exposes `loads = orjson.loads`, `dumps(obj) = orjson.dumps(obj, default).decode()`, the `default` fallback chain, `HtmxEncoder(json.JSONEncoder)` delegating to `default`, and `encode`/`decode` (Django model (de)serialization, no `orjson`).  Every djhtmx module imports it as `from . import json` (`from .. import json` in templatetags, `from djhtmx import json` in `utils/http.py`).

`loads` sites, all becoming `pydantic_core.from_json`:

- `consumer.py:86` — WebSocket `decode_json`.
- `repo.py:161, 557, 570, 578, 583, 650–652, 665, 681` — signed/stored component state, `__subs__`, `__children__`, and the state merge.
- `sse.py:371, 497` — SSE metadata from Redis.
- `utils/http.py:10` — the `HX-Request` header (`"false"` → `bool`).
- `testing.py:88, 729` — `hx-headers` and `hx-vals` attributes.

`dumps` sites, all becoming `_dump_json`:

- `consumer.py:90` — WebSocket `encode_json` of a `Command`.
- `component.py:520` — `HX-Trigger*` header values.
- `command_response.py:193` — the browser-command payload (`dataclasses.asdict(command)`).
- `templatetags/htmx.py:128` — the `{"HX-Session": ...}` header.
- `templatetags/htmx.py:219` — `hx-vals` from the `{% on %}` kwargs.
- `templatetags/htmx.py:254` — the `safe_json` filter.
- `repo.py:640, 641, 660` — `__subs__`, `__children__`, and the merged state.
- `sse.py:191` — the SSE metadata dict.

`encode`/`decode`/`HtmxEncoder` have no users in djhtmx besides `src/tests/test_json.py`.  Deleted.

## Selected approach

A private `src/djhtmx/utils/json.py` with a single `_dump_json`, used at every `dumps` site; `pydantic_core.from_json` called directly at every `loads` site:

```python
import pydantic_core
from django.core.serializers.json import DjangoJSONEncoder
from django.db import models


def _dump_json(obj) -> str:
    """Serialize `obj` to a JSON string with `pydantic_core`.

    Besides what `pydantic_core` serializes natively, Django lazy strings and
    other `DjangoJSONEncoder` types, objects with a `__json__` method, and model
    instances (as their pk) are accepted.

    """
    return pydantic_core.to_json(obj, fallback=_fallback).decode()


def _fallback(o):
    try:
        return DjangoJSONEncoder().default(o)
    except TypeError:
        if hasattr(o, "__json__"):
            return o.__json__()
        if isinstance(o, models.Model):
            return o.pk
        raise
```

`__json__` stays ahead of `Model` as in the current `default`, so a model that defines `__json__` keeps its own encoding.  Using `_dump_json` at every site, including the ones that only carry native data today, avoids auditing each one and costs nothing when the fallback is not reached.  The module lives under `utils/` and is not re-exported from `djhtmx.utils`, so it does not become a new public API.

## Rejected alternative approaches

- **Keep `djhtmx.json` with its API, rebuilt on `pydantic_core`** (a 1.7.x patch).  Fully compatible with the backend's migrations, but it keeps an undocumented module alive only for two historical migrations, and its removal would still be pending.
- **Delete `djhtmx.json` only in 2.0.**  Treats an undocumented module as public API and leaves 1.x users on a vulnerable `orjson` until they move to 2.0.
- **Bare `pydantic_core.to_json` everywhere, no fallback.**  Breaks on `gettext_lazy` strings and model instances, which realistically reach `safe_json` and `hx-vals` from templates; safe only after auditing every template usage.

## Tests

`src/tests/test_json.py` exercises the deleted module.  Repoint the cases that still describe behavior (`test_loads_function`, `test_dumps_function`, `TestDefaultFunction`, `TestDumpsIntegration.test_dumps_with_complex_data`) at `pydantic_core.from_json` and `_dump_json`, turning the `default(...)` assertions into `_dump_json(...)` assertions.  Delete `test_encode_model_instance`, `test_decode_model_instance`, `test_htmx_encoder_class` and `test_encode_decode_roundtrip`, and fix the "uses orjson" docstring.  No new test cases.

## CHANGELOG

Under `[Unreleased]` (released as 1.8.0):

```markdown
### Security

- **djhtmx no longer depends on `orjson`**: djhtmx reads and writes JSON with `pydantic_core`, so the unfixed `orjson` vulnerabilities [CVE-2026-111182](https://osv.dev/vulnerability/CVE-2026-111182), [CVE-2026-111189](https://osv.dev/vulnerability/CVE-2026-111189) and [CVE-2026-120506](https://osv.dev/vulnerability/CVE-2026-120506) no longer reach it.

### Removed

- **The `djhtmx.json` module**: `loads`, `dumps`, `default`, `encode`, `decode` and `HtmxEncoder` are gone.  Use `pydantic_core.from_json` and `pydantic_core.to_json` instead.

### Changed

- **JSON written by `hx-vals`, `safe_json` and `HX-Trigger` headers**: a timezone-aware `datetime` renders with `Z` instead of `+00:00`, and a `timedelta` as `PT1M30S` instead of `P0DT00H01M30S`.
```

## Step-by-step

1. Add `src/djhtmx/utils/json.py` with `_dump_json` and `_fallback`.
2. Repoint every `loads` site at `pydantic_core.from_json` and every `dumps` site at `_dump_json`, replacing the `from . import json` imports.
3. Delete `src/djhtmx/json.py`.
4. Repoint and trim `src/tests/test_json.py`.
5. Remove both `orjson` lines from `[project].dependencies` in `pyproject.toml`; `make lock`.
6. Add the CHANGELOG entries.
7. `make lint`, `make typecheck`, `make test`.

## Risks

- **Low.**  The wire changes are `+00:00` → `Z` and Django's `timedelta` format → ISO 8601 short form, only in the JSON djhtmx writes outside pydantic models.
- Any undocumented outside importer of `djhtmx.json` breaks on 1.8.0; the only known one is the backend, handled above.
- `pydantic_core` is strictly more lenient; it can only turn former `TypeError`s into output.
