"""Fast-path field resolution for strawberry-django types.

The problem: every field on a ``@strawberry_django.type`` goes through
``django_resolver``, which checks ``in_async_context()`` on every resolution. In
sync Django that check raises and catches a ``RuntimeError`` internally — a
microsecond or two per field, with zero database queries. On a list of N objects
with M fields each it is paid N x M times.

The fix: on types marked with :func:`fast_path`, *plain* fields are read with a
direct ``getattr`` instead of going through the resolver pipeline.

What is a plain field
---------------------

Only fields for which skipping the pipeline cannot change the result. Everything
else is handed to the normal resolver, unchanged:

- fields with a custom resolver,
- fields with ``permission_classes`` or any other field extension,
- fields that take arguments (filters, ordering, pagination),
- fields whose class overrides ``get_result`` / ``get_queryset``,
- to-many relations whose GraphQL type defines ``get_queryset``,
- fields that use a ``__`` lookup path as their ``field_name``.

So ``fast_path`` never bypasses an access check: it can sit on a type that mixes
cheap columns with guarded or computed fields.

Usage::

    import strawberry_django
    from fastberry import fast_path, FastPathExtension

    @fast_path
    @strawberry_django.type(MyModel)
    class MyType:
        ...

    schema = strawberry.Schema(query=Query, extensions=[FastPathExtension])

To disable globally, remove ``FastPathExtension`` from the schema extensions
list. To disable for a single type, remove the ``@fast_path`` decorator.

Implementation note: ``root`` in :meth:`FastPathExtension.resolve` is a Django
model instance, so its class says nothing about the GraphQL type. The Strawberry
definition is read from the GraphQL type itself (``info.parent_type``), so two
schemas can use the same type name without affecting each other.
"""

import asyncio
from collections.abc import Callable
from typing import Any, TypeVar

from django.core.exceptions import ObjectDoesNotExist, SynchronousOnlyOperation
from django.core.files.base import File
from django.db.models import Manager, QuerySet
from graphql import GraphQLResolveInfo
from strawberry.extensions import SchemaExtension
from strawberry.types.field import StrawberryField

__all__ = ["FastPathExtension", "fast_path"]

_T = TypeVar("_T")

# Set on a decorated class, and looked up in its own __dict__ so that a subclass
# has to opt in for itself.
_MARKER = "__fastberry_fast_path__"

# Key strawberry uses in ``GraphQLObjectType.extensions`` / ``GraphQLField.extensions``
# to point back at its own definition.
_DEFINITION = "strawberry-definition"

# Key under which the per-type plan is stored on the GraphQL type. Living there,
# it is dropped together with the schema.
_PLAN = "fastberry-fast-path"

# graphql field name -> (attribute to read, whether a related manager may be
# materialized directly). Fields missing from the plan resolve normally.
_Plan = dict[str, tuple[str, bool]]


class FastPathExtension(SchemaExtension):
    """Bypasses ``strawberry_django``'s ``django_resolver`` on plain fields.

    Only applies to types marked with :func:`fast_path`; all other types, and
    every field that is not plain, resolve through the normal path.

    A fast field does not call the next resolver in the chain, so a schema
    extension that hooks ``resolve`` does not see it if listed *before* this one.
    List ``FastPathExtension`` first if such an extension must see every field.
    """

    def resolve(
        self, _next: Callable, root: Any, info: GraphQLResolveInfo, *args: Any, **kwargs: Any
    ) -> Any:
        extensions = info.parent_type.extensions
        plan = extensions.get(_PLAN)
        if plan is None:
            plan = extensions[_PLAN] = _build_plan(info.parent_type)

        entry = plan.get(info.field_name)
        if entry is None or root is None:
            return _next(root, info, *args, **kwargs)

        attr, allow_manager = entry
        try:
            value = getattr(root, attr)
        except (AttributeError, ObjectDoesNotExist, SynchronousOnlyOperation):
            # Missing attribute, empty one-to-one, or lazy load under async: the
            # normal path knows how to report or handle each of these.
            return _next(root, info, *args, **kwargs)

        if isinstance(value, Manager):
            if allow_manager and not _in_event_loop():
                return value.all()
            return _next(root, info, *args, **kwargs)
        if isinstance(value, QuerySet) or callable(value):
            return _next(root, info, *args, **kwargs)
        if isinstance(value, File) and not value:
            return None  # empty FileField, null in strawberry-django too
        return value


def _in_event_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def _build_plan(graphql_type: Any) -> _Plan:
    """Decide, once per GraphQL type, which of its fields can be read directly."""
    definition = graphql_type.extensions.get(_DEFINITION)
    origin = getattr(definition, "origin", None)
    if origin is None or _MARKER not in vars(origin):
        return {}

    plan: _Plan = {}
    for name, graphql_field in graphql_type.fields.items():
        field = graphql_field.extensions.get(_DEFINITION)
        if field is None or graphql_field.args or not _is_plain(field):
            continue
        attr = getattr(field, "django_name", None) or field.python_name
        if "__" in attr:
            continue
        plan[name] = (attr, _allows_direct_manager(field))
    return plan


def _is_plain(field: Any) -> bool:
    """True if ``field`` does nothing but read an attribute."""
    if field.base_resolver is not None or field.extensions:
        return False
    # Older strawberry versions keep permission classes apart from extensions.
    if getattr(field, "permission_classes", None):
        return False
    return any(type(field).get_result is base.get_result for base in _known_field_classes())


def _allows_direct_manager(field: Any) -> bool:
    """True if a to-many relation can be read with ``manager.all()``.

    ``get_queryset`` is where per-user filtering usually lives, both on the
    GraphQL type and on custom field classes, so either one rules it out.
    """
    if not getattr(field, "is_list", False):
        return False
    if getattr(getattr(field, "django_type", None), "get_queryset", None) is not None:
        return False
    get_queryset = getattr(type(field), "get_queryset", None)
    return any(
        get_queryset is getattr(base, "get_queryset", None) for base in _known_field_classes()
    )


def _known_field_classes() -> tuple[Any, ...]:
    """Field classes whose stock behaviour the fast path reproduces."""
    try:
        from strawberry_django.fields.field import StrawberryDjangoField
    except ImportError:
        return (StrawberryField,)
    return (StrawberryField, StrawberryDjangoField)


def fast_path(cls: type[_T]) -> type[_T]:
    """Mark a ``@strawberry_django.type`` for fast-path field resolution.

    Apply *after* ``@strawberry_django.type`` (i.e. as the outermost
    decorator)::

        @fast_path
        @strawberry_django.type(MyModel)
        class MyType:
            ...
    """
    if "__strawberry_definition__" not in vars(cls):
        raise TypeError(
            f"fast_path: {cls.__name__} is not a Strawberry type. "
            f"Apply @fast_path above @strawberry_django.type, not below it."
        )
    setattr(cls, _MARKER, True)
    return cls
