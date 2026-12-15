import dataclasses
import enum
from datetime import UTC, datetime, timedelta, timezone
from typing import TYPE_CHECKING, ClassVar

import pydantic_core
from django.test import TestCase
from fision.todo.models import Item  # type: ignore[import-untyped]
from pydantic import BaseModel

from djhtmx.utils.json import _dump_json


class ExampleEnum(enum.Enum):
    ACTIVE = "active"
    INACTIVE = "inactive"


@dataclasses.dataclass
class ExampleDataclass:
    name: str
    value: int


class ExamplePydanticModel(BaseModel):
    title: str
    count: int


class TestDefaultFunction(TestCase):
    if TYPE_CHECKING:
        item: ClassVar[Item]

    @classmethod
    def setUpTestData(cls):
        cls.item = Item.objects.create(text="Test item")

    def test_default_with_model_instance(self):
        """Test `_dump_json` with Django model instance."""
        self.assertEqual(_dump_json(self.item), f'"{self.item.pk}"')

    def test_default_with_enum(self):
        """Test `_dump_json` with enum."""
        self.assertEqual(_dump_json(ExampleEnum.ACTIVE), '"active"')

    def test_default_with_dataclass(self):
        """Test `_dump_json` with dataclass."""
        dc = ExampleDataclass(name="test", value=42)
        self.assertEqual(_dump_json(dc), '{"name":"test","value":42}')

    def test_default_with_pydantic_model(self):
        """Test `_dump_json` with Pydantic model."""
        model = ExamplePydanticModel(title="test", count=5)
        self.assertEqual(_dump_json(model), '{"title":"test","count":5}')

    def test_default_with_generator(self):
        """Test `_dump_json` with generator."""

        def gen():
            yield 1
            yield 2
            yield 3

        self.assertEqual(_dump_json(gen()), "[1,2,3]")

    def test_default_with_set(self):
        """Test `_dump_json` with set."""
        test_set = {1, 2, 3}
        # A set's iteration order, and so the array's order, is not guaranteed.
        self.assertEqual(set(pydantic_core.from_json(_dump_json(test_set))), test_set)

    def test_default_with_frozenset(self):
        """Test `_dump_json` with frozenset."""
        test_frozenset = frozenset([1, 2, 3])
        # A set's iteration order, and so the array's order, is not guaranteed.
        self.assertEqual(
            frozenset(pydantic_core.from_json(_dump_json(test_frozenset))),
            test_frozenset,
        )

    def test_default_with_custom_json_method(self):
        """Test `_dump_json` with object having __json__ method."""

        class CustomObject:
            def __json__(self):
                return {"custom": "serialization"}

        obj = CustomObject()
        self.assertEqual(_dump_json(obj), '{"custom":"serialization"}')

    def test_default_with_datetime_fallback(self):
        """Test `_dump_json` with a naive datetime."""
        dt = datetime(2023, 1, 15, 12, 30, 45)
        self.assertEqual(_dump_json(dt), '"2023-01-15T12:30:45"')

    def test_default_with_utc_datetime(self):
        """Test `_dump_json` writes a UTC datetime with `Z`."""
        dt = datetime(2023, 1, 15, 12, 30, 45, tzinfo=UTC)
        self.assertEqual(_dump_json(dt), '"2023-01-15T12:30:45Z"')

    def test_default_with_offset_datetime(self):
        """Test `_dump_json` writes a non-UTC aware datetime with its offset."""
        dt = datetime(2023, 1, 15, 12, 30, 45, tzinfo=timezone(timedelta(hours=2)))
        self.assertEqual(_dump_json(dt), '"2023-01-15T12:30:45+02:00"')

    def test_default_with_unsupported_type_raises_error(self):
        """Test `_dump_json` raises for unsupported types."""

        class UnsupportedType:
            pass

        obj = UnsupportedType()

        with self.assertRaises(pydantic_core.PydanticSerializationError):
            _dump_json(obj)

    def test_model_inside_containers_is_dumped_as_its_pk(self):
        """Test `_dump_json` writes a model nested in a dict and in a list as its pk."""
        data = {"model": self.item, "models": [self.item]}

        self.assertEqual(
            _dump_json(data),
            f'{{"model":"{self.item.pk}","models":["{self.item.pk}"]}}',
        )
