# Changelog

This project follows [Semantic Versioning](https://semver.org). Versions before
1.0.0 are listed on the
[tags page](https://github.com/davidsarosi92/fastberry/tags).

## 1.0.0

First stable release. It fixes two security problems in `fast_path` and
`ListProvider`, so upgrading is recommended. A few outputs change; see
[Upgrading from 0.5](#upgrading-from-05).

### Security

- **`fast_path` no longer bypasses access checks.** Fields with
  `permission_classes` or other field extensions were read directly, so their
  value was returned even when permission was denied. The `get_queryset` of a
  related type, and filter / order / pagination arguments, were ignored on
  relations as well. All of these now go through the normal resolver.
- **`ListProvider` no longer mixes up field plans.** Schemas were cached per
  model, so a restricted plan could be served the columns of an earlier, wider
  plan for the same model. They are now cached per plan.
- **Auto-derived schemas respect explicit ones.** `@fast_rest(depth=N)` emitted
  every column of a related model, even if that model had its own `fields=[...]`
  or registered schema. The explicit schema is now reused.
- **`orjson` is replaced by `meteorjson`.** `orjson.dumps()` has memory-safety
  bugs (CVE-2026-111186, CVE-2026-120506) that attacker-controlled data can
  trigger, and no fixed release exists (3.13.0 is affected). `meteorjson` is a
  patched fork by Trail of Bits with the same API and output. This is temporary:
  fastberry goes back to `orjson` once a fixed version is out.
- **SQLAlchemy:** a `source` that is not a query (a list, a model class, …) was
  ignored and the whole table returned. It now raises `TypeError`.

### Fixed

- `@fast_rest` and `@fast_rest(fields=[...])` crashed with `AppRegistryNotReady`
  when used in a `models.py`. Every form is now built on first use.
- `fast_path` broke custom resolvers that take arguments without `info`, take
  arguments whose GraphQL name differs from the Python one, or use
  `strawberry.Info`; and returned `null` for fields declared with `field_name=`.
- Foreign keys with `to_field` (Django), or pointing at a non-pk column
  (SQLAlchemy), raised an error or produced empty lists.
- Models whose primary key is itself a foreign key can be nested.
- SQLAlchemy: attributes named differently from their column work with a
  `select()`; its `ORDER BY` now applies to the result; aliased entities,
  `UNION`s and legacy `Query` objects are supported.
- Durations, binary values and sets can be encoded as JSON.
- `.using("alias")` applies to nested levels, not only to the top one.
- `M2MLabels` follows the related model's `Meta.ordering`, so the labels kept
  under a `cap` no longer vary between requests.
- Keys are emitted in the order the fields are declared. The order used to change
  from one process to the next.
- Very large result sets no longer exceed the database's bind parameter limit.

### Added

- Clear errors for what is not supported: async SQLAlchemy sessions (with the
  `run_sync` recipe), Django-only markers on SQLAlchemy models, relationships
  with composite keys or extra join conditions, `serialize_obj` on composite
  primary keys, and `@fast_path` applied in the wrong order.
- CI runs the suite on Django 4.2 and 5.2 LTS and on the minimum version of every
  dependency, and runs the example projects against Postgres.

### Upgrading from 0.5

- **Reverse one-to-one relations** are emitted as an object or `null`. They used
  to be a list with at most one element.
- **`fast_path` speeds up plain fields only.** Custom resolvers work as they do
  without it, including their normal resolver overhead.
- **`Model.__fast_schema__`** exists only after the first lookup. Use
  `get_schema_for_model(Model)`. For the same reason, a mistyped field name in
  `@fast_rest(fields=[...])` is reported on first use instead of at import.
- **`@fast_rest(depth=N)` trees** contain only the explicit columns of related
  models that have an explicit schema.
- **Minimum versions** are now `strawberry-graphql` 0.264 and
  `strawberry-graphql-django` 0.60. The previously declared minimums could not be
  installed together.
- **If you call `orjson` yourself** and relied on fastberry to install it, add it
  to your own requirements, after reading the advisories above.
