# fastberry

[![PyPI](https://img.shields.io/pypi/v/fastberry)](https://pypi.org/project/fastberry/)
[![CI](https://github.com/davidsarosi92/fastberry/actions/workflows/ci.yml/badge.svg)](https://github.com/davidsarosi92/fastberry/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/davidsarosi92/fastberry/blob/master/LICENSE)

Performance helpers for read-heavy Python web APIs, on both GraphQL and REST.

On large or deeply nested payloads, much of the response time is often not the
database but the framework: work repeated for every object and every field.
`fastberry` lets you opt specific hot paths out of it. There are two independent
helpers:

| | `fast_path` | `fastberry.rest` |
| --- | --- | --- |
| For | GraphQL with strawberry-django | REST with Django/DRF, or SQLAlchemy (e.g. FastAPI) |
| Does | reads plain fields directly, skipping the per-field resolver wrapper | builds nested JSON from one column query per level, without model instances |
| Typical gain | ~1.5×, more on wide types | 5-7× vs. DRF with prefetch, ~2.6× vs. SQLAlchemy objects |

- [Install](#install) · [Supported versions](#supported-versions)
- [GraphQL: `fast_path`](#graphql-fast_path)
- [REST: `fastberry.rest`](#rest-fastberryrest): [Django / DRF](#django--drf) ·
  [SQLAlchemy / FastAPI](#sqlalchemy--fastapi) · [Limitations](#limitations)
- [Changelog](https://github.com/davidsarosi92/fastberry/blob/master/CHANGELOG.md), including how to upgrade from 0.5

## Install

The core package has no dependencies. Pick the extra for the helper you want:

```bash
pip install 'fastberry[graphql]'     # fast_path: strawberry-django + Django
pip install 'fastberry[rest]'        # fastberry.rest on Django
pip install 'fastberry[sqlalchemy]'  # fastberry.rest on SQLAlchemy, without Django
```

`FastJSONRenderer` also needs `djangorestframework`, which `[rest]` does not
install, because `fastberry.rest` works without DRF.

### Supported versions

| | Versions | Notes |
| --- | --- | --- |
| Python | 3.10-3.14 | |
| Django | 4.2 and later | CI runs 4.2, 5.2 and the latest release |
| Django REST Framework | 3.14 and later | only for `FastJSONRenderer` |
| strawberry-graphql-django | 0.60 and later | with `strawberry-graphql` 0.264 or later |
| SQLAlchemy | 2.0 and later | sync sessions; async through [`run_sync`](#async-sessions) |

**GraphQL on Django 4.2:** also install `'graphql-core<3.3'`. The last
strawberry-django release that supports Django 4.2 (0.82.1) allows newer
versions, but its query optimizer fails with them.

---

## GraphQL: `fast_path`

`strawberry-django` wraps every field in `django_resolver`, which checks
`in_async_context()` on each resolution. Under sync Django that check raises and
catches a `RuntimeError`: a microsecond or two per field, without any database
work. It is paid per field *and* per object, so it adds up on large results.

Mark hot types with `@fast_path` and register `FastPathExtension` on the schema:

```python
import strawberry
import strawberry_django
from fastberry import FastPathExtension, fast_path

from myapp.models import Stock


@fast_path                          # outermost, above @strawberry_django.type
@strawberry_django.type(Stock)
class StockType:
    id: int
    title: str


@strawberry.type
class Query:
    stocks: list[StockType] = strawberry_django.field()


schema = strawberry.Schema(query=Query, extensions=[FastPathExtension])
```

To turn it off, remove the extension (everywhere) or the decorator (one type).

### What is sped up, and what is not

Only *plain* fields are read directly: columns, properties, foreign keys and
simple to-many relations. Any field where skipping the resolver could change the
result is left to strawberry-django, even on a `@fast_path` type:

- fields with a custom resolver
- fields with `permission_classes` or any other field extension
- fields that take arguments: filters, ordering, pagination
- to-many relations to a type that defines `get_queryset`
- custom field classes that override `get_result`

So a type can safely mix cheap columns with guarded or computed fields.

Two things to know:

- **Schema extensions.** An extension that hooks `resolve` does not see fast
  fields if it is listed before `FastPathExtension`. Put `FastPathExtension`
  first in the list if such an extension (tracing, auditing) must see every field.
- **Async.** The overhead that is removed exists under sync Django. Under async
  execution, relations that would need a query are left to the normal resolver.

### Shortcuts

`fastberry.strawberry_django` combines the two decorators. `type` and `interface`
take the same arguments as the originals:

```python
from fastberry import strawberry_django as fast_strawberry_django

@fast_strawberry_django.type(Stock)
class StockType:
    id: int
    title: str
```

`fast_schema` generates the type from the model and stores it as `__fast_type__`:

```python
from fastberry.strawberry_django import fast_schema

@fast_schema(fields=["id", "title"], name="StockType")
class Stock(models.Model): ...

StockType = Stock.__fast_type__       # use it in your schema
```

Without `fields`, **all** concrete fields are exposed. Extra keyword arguments are
passed on to `strawberry_django.type`. `FastPathExtension` is still needed on the
schema.

### `fast_path` benchmark

The [`strawberry_django` example](https://github.com/davidsarosi92/fastberry/blob/master/example/strawberry_django) with 3 200 stocks, on
sync Django and Postgres. The query optimizer is on in both columns, so only the
per-field overhead differs:

| Fields / type | Without fast-path | With fast-path | Speedup |
| ------------: | ----------------: | -------------: | ------- |
| 1             | 46.7 ms           | 37.1 ms        | 1.26×   |
| 8             | 123.9 ms          | 78.7 ms        | 1.57×   |
| 32            | 380.5 ms          | 214.4 ms       | 1.77×   |
| 64            | 726.0 ms          | 403.9 ms       | 1.80×   |

The gain grows with the number of fields per type and barely depends on the number
of rows. [`BENCHMARKS.md`](https://github.com/davidsarosi92/fastberry/blob/master/example/BENCHMARKS.md) has the full sweeps.

---

## REST: `fastberry.rest`

A nested serializer (DRF's `ModelSerializer`, or walking ORM objects by hand)
creates an instance for every node of the tree and runs a pipeline for every
field. `fastberry.rest` declares the output shape once, fetches each level with a
single query for just the needed columns, joins the levels in Python and encodes
the result to JSON.

It is **read-only by design**. Keep validation and writes on DRF or Pydantic.

### Declare the shape

The declaration is the same for Django models and SQLAlchemy mapped classes; the
backend is picked from the model class.

```python
from fastberry.rest import FastRest


class ProductRest(FastRest):
    class Meta:
        model = Product
        fields = ["id", "name", "ean"]


class StockRest(FastRest):
    product = ProductRest()                # forward FK

    class Meta:
        model = Stock
        fields = ["id", "title", "amount", "price"]


class SpaceRest(FastRest):
    stocks = StockRest(many=True)          # reverse FK

    class Meta:
        model = Space
        fields = ["id", "name"]


class HouseRest(FastRest):
    spaces = SpaceRest(many=True)

    class Meta:
        model = House
        fields = ["id", "name", "address"]
```

The nested attribute name must match the relation on the model. The relation
decides the shape:

| Relation | Output |
| --- | --- |
| foreign key, one-to-one | object, or `null` |
| reverse foreign key (one-to-many) | list |
| reverse one-to-one | object, or `null` |
| many-to-many | only as labels, with [`M2MLabels`](#labels-expressions-many-to-many-django-only) |

Every schema has these methods. The `_json` variants return `bytes`:

```python
HouseRest.serialize(source)            # list[dict]
HouseRest.serialize_json(source)
HouseRest.serialize_obj(instance)      # dict, or None if the row is not found
HouseRest.serialize_obj_json(instance)
```

### Value types

`Decimal` columns become strings. In JSON, dates and times are ISO 8601, binary
values are base64, and durations are ISO 8601 too (`P1DT02H00M00S`, like Django's
`DjangoJSONEncoder`; DRF's `DurationField` writes `1 02:00:00` instead).

### Django / DRF

Pass a queryset. Filters, ordering and slicing apply as usual:

```python
HouseRest.serialize_json(House.objects.filter(name="Bar").order_by("id")[:50])
```

#### Without a schema per view

Register a schema for the model and let `FastJSONRenderer` find it. The view
returns a plain queryset or instance:

```python
from fastberry.rest import fast_rest
from fastberry.rest_renderers import FastJSONRenderer


@fast_rest(fields=["id", "title", "amount"])
class Stock(models.Model): ...


class StockList(APIView):
    renderer_classes = [FastJSONRenderer]

    def get(self, request):
        return Response(Stock.objects.all())
```

There are three ways to register a schema:

| | Emits |
| --- | --- |
| `@fast_rest(fields=[...])` | exactly these columns |
| `register_schema(Model, MyRest)` | whatever the hand-written `FastRest` declares, nesting included |
| `@fast_rest(depth=N)` | **every** column, expanding `N` levels of relations; `@fast_rest` alone emits every column without nesting |

> **Sensitive columns.** Auto-derive (`depth=N`) emits everything it reaches,
> except on related models that have an explicit schema (the first two rows): that
> one is reused. Give every model with sensitive columns an explicit schema.

Schemas are built on first use, so `@fast_rest` is safe in `models.py`. Classes
that inherit from `FastRest` inspect the model right away: put those in a separate
module (e.g. `schemas.py`), and import it when the app starts so that
`register_schema` runs.

`FastJSONRenderer` can be set globally in `DEFAULT_RENDERER_CLASSES`. Data that is
not a queryset or instance of a registered model is rendered by DRF as usual. That
includes DRF's paginated responses: on paginated endpoints, slice the queryset and
call `serialize()` yourself.

#### Labels, expressions, many-to-many (Django only)

Three field markers cover common list columns without creating instances:

```python
from decimal import Decimal

from django.db.models import F, Value
from django.db.models.functions import Concat

from fastberry.rest import Expr, FastRest, LabelRef, M2MLabels


class StockRest(FastRest):
    category = LabelRef(label="name")                 # FK  -> {"id", "label"} | None
    tags = M2MLabels(label="name", cap=20)            # M2M -> capped [{"id","label"}, …]
    full = Expr(Concat("title", Value(" "), "size"))  # DB-computed column
    total = Expr(F("amount") * F("price"), decimal=True)

    class Meta:
        model = Stock
        fields = ["id", "title"]
```

- `LabelRef(relation=None, label="name")`: a foreign key as an id and a label read
  through a join. `id` is the stored key value, which is not the primary key if
  the foreign key uses `to_field`.
- `Expr(expression, decimal=False)`: a value computed by the database. Set
  `decimal=True` to turn a `Decimal` result into a string.
- `M2MLabels(relation=None, label="name", cap=20)`: labels of a many-to-many
  relation, in the related model's `Meta.ordering`. Beyond `cap`, a
  `{"id": None, "label": "+N more"}` entry is added; `cap=None` lists everything.

`relation` defaults to the attribute name.

#### Managers and databases

- Nested levels are read through each model's **default manager**, so a manager
  that hides soft-deleted rows hides them here too. Labels are read through joins,
  which do *not* apply the related model's manager.
- `queryset.using("replica")` applies to every level. Without it, each level
  follows your database router.

### SQLAlchemy / FastAPI

Pass a `session`, and optionally a `select()`:

```python
HouseRest.serialize_json(session=session)                          # all rows
HouseRest.serialize_json(
    select(House).where(House.name == "Bar").order_by(House.id).limit(50),
    session=session,
)
```

fastberry replaces the selected columns and keeps the rest of your query: joins,
filters, ordering and limits. Aliased entities, `UNION`s and legacy
`session.query()` objects work too.

In FastAPI, return the bytes directly. This skips FastAPI's own encoding, and also
its `response_model` validation:

```python
@app.get("/houses")
def houses(session: Session = Depends(get_session)):
    return Response(HouseRest.serialize_json(session=session),
                    media_type="application/json")
```

Nothing here is specific to FastAPI: any framework that can return bytes works.
`@fast_rest`, `register_schema` and `get_schema_for_model` also accept SQLAlchemy
models; `FastJSONRenderer` is DRF only.

#### Async sessions

Serialization is synchronous. With an `AsyncSession`, use `run_sync`:

```python
body = await session.run_sync(lambda s: HouseRest.serialize_json(session=s))
```

#### Differences from Django

- `LabelRef`, `Expr` and `M2MLabels` are not available and raise `TypeError` when
  the class is defined.
- Relationships must join on a single pair of columns. Composite keys and custom
  `primaryjoin` conditions are refused, because ignoring the extra condition would
  return rows that the relationship itself excludes.
- `relationship(order_by=...)` is not applied to nested lists. Sort the result
  yourself if the order matters.
- `serialize_obj` does not support composite primary keys; use `serialize` with a
  `select()`.

### `fastberry.rest` benchmark

The [`django` example](https://github.com/davidsarosi92/fastberry/blob/master/example/django): 200 houses × 4 spaces × 8 stocks (6 400
leaves), each stock with its product, from queryset to JSON bytes on Postgres:

| Approach                      | min ms  | queries | vs DRF+prefetch |
| ----------------------------- | ------- | ------- | --------------- |
| DRF nested, no prefetch       | 1891    | 7401    | 0.05×           |
| DRF nested, with prefetch     | 91.6    | 4       | 1.0×            |
| **fastberry.rest FastRest**   | **15.9**| **4**   | **5.8×**        |

The advantage grows with the payload: ~3.4× at 300 leaves, ~6.9× at 32 000. On
SQLAlchemy the same tree is ~2.6× faster than loading ORM objects. See
[`BENCHMARKS.md`](https://github.com/davidsarosi92/fastberry/blob/master/example/BENCHMARKS.md).

### `ListProvider`

`fastberry.list_provider.ListProvider` turns a plain *field plan* object (model,
columns, foreign key labels, many-to-many labels) into rows. It is meant for admin
or CRUD frameworks that want fast lists without depending on fastberry's types;
[Theia NG](https://pypi.org/project/theia-ng/) uses it through its `LIST_PROVIDER`
setting. Django only. The plan format is described in the
[module docstring](https://github.com/davidsarosi92/fastberry/blob/master/src/fastberry/list_provider.py).

### Limitations

- Read-only: no validation, no writes, no per-field Python code. Compute values in
  the database with `Expr`, or post-process the output of `serialize()`.
- Nested lists cannot be filtered or limited per parent.
- Many-to-many relations are available only as labels, and only on Django.
- ORMs other than Django and SQLAlchemy are not supported.
- `[rest]` and `[sqlalchemy]` install [`meteorjson`](https://pypi.org/project/meteorjson/),
  a patched fork of `orjson`, because `orjson` up to and including 3.13.0 has
  unfixed memory-safety bugs in the function used here (CVE-2026-111186,
  CVE-2026-120506). fastberry will return to `orjson` as soon as a fixed version is
  released.

---

## Development

```bash
pip install -e '.[dev]'
pytest                    # the test suite
nox                       # lint, types, all supported versions, isolation
```

[`example/`](https://github.com/davidsarosi92/fastberry/blob/master/example) has a runnable project for each stack, with a
`docker-compose.yml`. Please report bugs in the
[issue tracker](https://github.com/davidsarosi92/fastberry/issues).

## License

[MIT](https://github.com/davidsarosi92/fastberry/blob/master/LICENSE)
