"""Tests for fastberry.fastpath, run against real strawberry-django schemas.

The central property is parity: with the extension on, every query must return
exactly what it returns without it. Whether a field actually takes the fast path
is asserted separately, on the plan built for its GraphQL type.
"""

import asyncio

import pytest
import strawberry
import strawberry_django
from django.db import connection, models
from strawberry.extensions import SchemaExtension
from strawberry.extensions.field_extension import FieldExtension
from strawberry.permission import BasePermission
from strawberry_django.optimizer import DjangoOptimizerExtension

from fastberry import FastPathExtension, fast_path


class FpShop(models.Model):
    name = models.CharField(max_length=20)
    secret = models.CharField(max_length=20, default="TOP")
    logo = models.FileField(blank=True)

    class Meta:
        app_label = "rest_test_app"

    @property
    def shout(self):
        return self.name.upper()


class FpItem(models.Model):
    shop = models.ForeignKey(FpShop, on_delete=models.CASCADE, related_name="items")
    title = models.CharField(max_length=20)
    hidden = models.BooleanField(default=False)

    class Meta:
        app_label = "rest_test_app"


class FpBadge(models.Model):
    shop = models.OneToOneField(FpShop, on_delete=models.CASCADE, related_name="badge")
    label = models.CharField(max_length=20)

    class Meta:
        app_label = "rest_test_app"


@pytest.fixture(scope="module", autouse=True)
def _data():
    for m in (FpShop, FpItem, FpBadge):
        with connection.schema_editor() as se:
            se.create_model(m)
    one = FpShop.objects.create(name="one")
    FpShop.objects.create(name="two")
    FpItem.objects.create(shop=one, title="a")
    FpItem.objects.create(shop=one, title="b", hidden=True)
    FpBadge.objects.create(shop=one, label="gold")


class Deny(BasePermission):
    message = "denied"

    def has_permission(self, source, info, **kwargs):
        return False


class Upper(FieldExtension):
    def resolve(self, next_, source, info, **kwargs):
        return next_(source, info, **kwargs).upper()


def _build(fast):
    """The same schema with or without the fast path."""
    mark = fast_path if fast else (lambda cls: cls)

    @strawberry_django.filter_type(FpItem)
    class ItemFilter:
        title: strawberry.auto

    @mark
    @strawberry_django.type(FpItem)
    class ItemType:
        title: str
        shop: "ShopType"

    @mark
    @strawberry_django.type(FpItem)
    class VisibleItemType:
        title: str

        @classmethod
        def get_queryset(cls, queryset, info, **kwargs):
            return queryset.filter(hidden=False)

    @mark
    @strawberry_django.type(FpItem, filters=ItemFilter)
    class FilterableItemType:
        title: str

    @mark
    @strawberry_django.type(FpBadge)
    class BadgeType:
        label: str

    @mark
    @strawberry_django.type(FpShop)
    class ShopType:
        name: str
        shout: str
        logo: strawberry_django.DjangoFileType | None
        renamed: str = strawberry_django.field(field_name="name")
        guarded: str | None = strawberry_django.field(
            field_name="secret", permission_classes=[Deny]
        )
        extended: str = strawberry_django.field(field_name="name", extensions=[Upper()])
        items: list[ItemType]
        visible: list[VisibleItemType] = strawberry_django.field(field_name="items")
        filterable: list[FilterableItemType] = strawberry_django.field(field_name="items")
        badge: BadgeType | None

        @strawberry_django.field(permission_classes=[Deny])
        def guarded_resolver(self) -> str | None:
            return self.secret

        @strawberry_django.field
        def repeat(self, my_count: int) -> str:
            return self.name * my_count

        @strawberry_django.field
        def python_name(self, info: strawberry.Info, my_arg: int = 1) -> str:
            return f"{info.python_name}{my_arg}"

    # Resolve the forward reference of ItemType.shop from this scope.
    globals()["ShopType"] = ShopType

    @strawberry.type
    class Query:
        shops: list[ShopType] = strawberry_django.field()

    return Query


def _schema(fast, *extensions):
    extra = [FastPathExtension] if fast else []
    return strawberry.Schema(query=_build(fast), extensions=[*extensions, *extra])


def _outcome(result):
    return result.data, sorted(e.message for e in result.errors or [])


SELECTIONS = [
    "name",
    "shout",
    "logo { name }",
    "renamed",
    "guarded",
    "extended",
    "items { title shop { name } }",
    "visible { title }",
    "filterable { title }",
    'filterable(filters: {title: "a"}) { title }',
    "badge { label }",
    "guardedResolver",
    "repeat(myCount: 2)",
    "pythonName(myArg: 3)",
    "__typename name",
]


@pytest.mark.parametrize("optimizer", [False, True], ids=["plain", "optimizer"])
@pytest.mark.parametrize("selection", SELECTIONS)
def test_same_result_as_without_fast_path(selection, optimizer):
    extensions = [DjangoOptimizerExtension] if optimizer else []
    query = f"{{ shops {{ {selection} }} }}"
    expected = _outcome(_schema(False, *extensions).execute_sync(query))
    assert _outcome(_schema(True, *extensions).execute_sync(query)) == expected
    # guard against comparing two identical failures
    assert expected[1] == (["denied", "denied"] if "guarded" in selection else [])


def test_permissions_and_get_queryset_are_enforced():
    result = _schema(True).execute_sync("{ shops { guarded guardedResolver visible { title } } }")
    assert [e.message for e in result.errors] == ["denied"] * 4
    assert result.data["shops"][0] == {
        "guarded": None,
        "guardedResolver": None,
        "visible": [{"title": "a"}],  # "b" is hidden by get_queryset
    }


def _plan(schema, type_name):
    schema.execute_sync("{ shops { name items { title } } }")
    return schema._schema.type_map[type_name].extensions["fastberry-fast-path"]


def test_only_plain_fields_are_in_the_plan():
    assert _plan(_schema(True), "ShopType") == {
        "name": ("name", False),
        "shout": ("shout", False),
        "logo": ("logo", False),
        "renamed": ("name", False),
        "items": ("items", True),
        "visible": ("items", False),
        "badge": ("badge", False),
    }


def test_undecorated_types_have_an_empty_plan():
    assert _plan(_schema(True), "Query") == {}


def test_plain_fields_skip_the_resolver_chain():
    seen = []

    class Recorder(SchemaExtension):
        def resolve(self, _next, root, info, *args, **kwargs):
            seen.append(info.field_name)
            return _next(root, info, *args, **kwargs)

    # listed before FastPathExtension -> only sees what is handed on
    _schema(True, Recorder).execute_sync("{ shops { name extended } }")
    assert set(seen) == {"shops", "extended"}

    # listed after it -> sees everything
    seen.clear()
    schema = strawberry.Schema(query=_build(True), extensions=[FastPathExtension, Recorder])
    schema.execute_sync("{ shops { name extended } }")
    assert set(seen) == {"shops", "name", "extended"}


def test_same_type_name_in_another_schema_is_unaffected():
    fast, plain = (
        _schema(True),
        strawberry.Schema(query=_build(False), extensions=[FastPathExtension]),
    )
    assert "name" in _plan(fast, "ShopType")
    assert _plan(plain, "ShopType") == {}


def test_custom_field_class_is_not_bypassed():
    from strawberry_django.fields.field import StrawberryDjangoField

    class Loud(StrawberryDjangoField):
        def get_result(self, source, info, args, kwargs):
            return "LOUD"

    @fast_path
    @strawberry_django.type(FpShop)
    class LoudShop:
        name: str = Loud()

    @strawberry.type
    class Query:
        shops: list[LoudShop] = strawberry_django.field()

    schema = strawberry.Schema(query=Query, extensions=[FastPathExtension])
    assert schema.execute_sync("{ shops { name } }").data["shops"][0] == {"name": "LOUD"}


def test_subclass_has_to_opt_in():
    @fast_path
    @strawberry_django.type(FpShop)
    class ParentShop:
        name: str

    @strawberry_django.type(FpShop)
    class ChildShop(ParentShop):
        pass

    @strawberry.type
    class Query:
        shops: list[ChildShop] = strawberry_django.field()

    schema = strawberry.Schema(query=Query, extensions=[FastPathExtension])
    assert _plan_of(schema, "ChildShop") == {}


def _plan_of(schema, name):
    assert schema.execute_sync("{ shops { name } }").errors is None
    return schema._schema.type_map[name].extensions["fastberry-fast-path"]


def test_plain_strawberry_type():
    @fast_path
    @strawberry.type
    class Point:
        x_pos: int

    @strawberry.type
    class Query:
        @strawberry.field
        def point(self) -> Point:
            return Point(x_pos=3)

    schema = strawberry.Schema(query=Query, extensions=[FastPathExtension])
    assert schema.execute_sync("{ point { xPos } }").data == {"point": {"xPos": 3}}


def test_lazy_loads_under_async_are_handed_to_the_normal_path(monkeypatch):
    # In-memory SQLite is per-thread, so nothing is fetched here; only check that
    # relations are not materialized on the event loop.
    calls = []

    class Info:
        field_name = "items"

        class parent_type:
            extensions = {"fastberry-fast-path": {"items": ("items", True)}}

    def _next(root, info, *args, **kwargs):
        calls.append(info.field_name)
        return "normal"

    async def main():
        return FastPathExtension(execution_context=None).resolve(_next, FpShop(id=1), Info)

    assert asyncio.run(main()) == "normal"
    assert calls == ["items"]


def test_wrong_decorator_order_is_reported():
    with pytest.raises(TypeError, match="not a Strawberry type"):

        @fast_path
        class NotAType:
            name: str
