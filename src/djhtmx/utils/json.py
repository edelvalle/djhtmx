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
