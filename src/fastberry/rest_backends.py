"""ORM backends for :mod:`fastberry.rest`.

The read-only serialization core in ``fastberry.rest`` is ORM-agnostic: it
assembles the relational tree from lists of plain dicts. Only two things are
ORM-specific, and they live here behind a small backend interface:

- **introspection** — discover a model's primary key, scalar columns, decimal
  columns, and forward/reverse foreign-key relations (``ModelSpec``);
- **fetching** — project a set of columns to a list of dicts, optionally
  filtered by ``<column> IN (...)`` (one query per tree level — no N+1).

Two backends are provided, both optional: Django (the ``rest`` extra) and
SQLAlchemy (the ``sqlalchemy`` extra). :func:`get_backend` picks the right one
from the model class, so the public ``FastRest`` API is identical for both.

The Django backend works off the model's default manager and needs no extra
handle. The SQLAlchemy backend needs a ``Session``, which the caller threads in
via ``serialize(..., session=...)``.
"""

from __future__ import annotations

import sys
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from typing import Any

# Values per ``IN (...)`` list. Databases and drivers cap the bind parameters of
# one statement (SQLite 32 766 by default, the Postgres protocol 65 535), so
# larger parent sets are fetched in several queries.
_IN_CHUNK = 10_000


def _chunks(values: Iterable[Any]) -> Iterator[list[Any]]:
    items = list(values)
    for start in range(0, len(items), _IN_CHUNK):
        yield items[start : start + _IN_CHUNK]


@dataclass
class ForwardFK:
    """A forward foreign key (this model holds the related pk)."""

    attr: str  # relation attribute name on this model
    fk_col: str  # column on THIS model holding the reference
    related_model: Any
    target_col: str  # column on the RELATED model it points at (usually the pk)


@dataclass
class ReverseFK:
    """A reverse relation (the child holds the fk back to us)."""

    accessor: str  # relation attribute name on this model
    child_model: Any
    child_fk_col: str  # column on the CHILD holding the fk back to this model
    parent_col: str  # column on THIS model the child points at (usually the pk)
    many: bool = True  # False for a reverse one-to-one


@dataclass
class M2MRel:
    """A many-to-many relation, described via its through table.

    Lets a label-projecting serializer fetch ``(source_pk, target_pk, label)``
    triples for a set of source rows with a single query over the through
    table — set-based, no per-row manager access and no instances.
    """

    attr: str  # the m2m field/accessor name on this model
    related_model: Any  # the target model
    through: Any  # the through model
    source_col: str  # FK field name on through -> this model (e.g. "stock")
    target_col: str  # FK field name on through -> related model (e.g. "tag")
    target_pk: str  # pk name on the related model


@dataclass
class ModelSpec:
    """Normalized, ORM-independent description of a model."""

    pk_name: str
    scalar_fields: list[str]  # non-FK scalar columns (includes the pk)
    fk_columns: list[str]  # forward-FK id columns
    decimal_fields: set[str]  # columns that may yield Decimal values
    forward_fks: list[ForwardFK]
    reverse_fks: list[ReverseFK]
    m2m_rels: list[M2MRel] | None = None  # many-to-many relations (Django only)
    composite_pk: bool = False  # more than one pk column (pk_name is the first)
    # Relations that exist but cannot be nested: attribute name -> reason.
    unsupported: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.forward_by_attr: dict[str, ForwardFK] = {f.attr: f for f in self.forward_fks}
        self.reverse_by_attr: dict[str, ReverseFK] = {r.accessor: r for r in self.reverse_fks}
        self.m2m_by_attr: dict[str, M2MRel] = {m.attr: m for m in (self.m2m_rels or [])}


class Backend:
    """Interface a model's ORM must satisfy. Stateless — methods take what they need."""

    # Whether LabelRef / Expr / M2MLabels field markers work on this backend.
    supports_markers: bool = False

    def session_for(self, source: Any, session: Any) -> Any:
        """Return the handle every query of one ``serialize()`` call should use.

        ``source`` is the caller's top-level query or instance. The result is
        passed as ``session`` to each nested fetch, so that all levels are read
        from the same place.
        """
        return session

    def introspect(self, model: Any) -> ModelSpec:  # pragma: no cover - interface
        raise NotImplementedError

    def fetch(
        self,
        model: Any,
        columns: Sequence[str],
        *,
        where_col: str | None = None,
        where_values: Iterable[Any] | None = None,
        source: Any = None,
        session: Any = None,
        annotations: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:  # pragma: no cover - interface
        """Return rows of ``model`` (as dicts) projecting ``columns``.

        Exactly one of ``source`` (a caller-provided query for the top level) or
        ``where_col``/``where_values`` (a ``col IN values`` filter built for a
        nested level) is used; both ``None`` means "all rows".

        ``annotations`` (Django only) are applied as ``.annotate(**annotations)``
        before projection, so an expression column can be selected by name.
        """
        raise NotImplementedError

    def fetch_m2m(
        self,
        rel: M2MRel,
        source_ids: Sequence[Any],
        label_path: str | None,
        *,
        session: Any = None,
    ) -> list[tuple[Any, Any, Any]]:  # pragma: no cover - interface
        """Return ``(source_pk, target_pk, label)`` triples for ``source_ids``.

        One query over the through table. ``label_path`` is a field path on the
        target model (e.g. ``"name"``) or ``None`` to omit the label.
        """
        raise NotImplementedError


# --- Django -----------------------------------------------------------------


class DjangoBackend(Backend):
    """Django ORM backend. ``session`` carries a database alias here (or ``None``)."""

    supports_markers = True

    def session_for(self, source: Any, session: Any) -> Any:
        # Django has no session; what must be shared between levels is the
        # database an explicit ``.using()`` (or a loaded instance) is tied to.
        # Without one, each level is left to the database router.
        state = getattr(source, "_state", None)
        return state.db if state is not None else getattr(source, "_db", None)

    def introspect(self, model: Any) -> ModelSpec:
        from django.db import models

        meta = model._meta
        scalars: list[str] = []
        fk_cols: list[str] = []
        decimals: list[str] = []
        forward: list[ForwardFK] = []
        for f in meta.concrete_fields:
            if isinstance(f, models.ForeignKey):
                fk_cols.append(f.attname)  # '<name>_id'
                forward.append(
                    ForwardFK(
                        attr=f.name,
                        fk_col=f.attname,
                        related_model=f.related_model,
                        target_col=f.target_field.attname,  # honours to_field
                    )
                )
            else:
                scalars.append(f.name)
                if isinstance(f, models.DecimalField):
                    decimals.append(f.name)

        reverse: list[ReverseFK] = []
        for rel in meta.related_objects:
            if not isinstance(rel, models.ManyToOneRel):
                continue  # ManyToMany is only available through M2MLabels
            accessor = rel.get_accessor_name()
            if accessor is None:  # related_name='+' hides the relation
                continue
            reverse.append(
                ReverseFK(
                    accessor=accessor,
                    child_model=rel.related_model,
                    child_fk_col=rel.field.attname,
                    parent_col=rel.field.target_field.attname,
                    # OneToOneRel subclasses ManyToOneRel
                    many=not isinstance(rel, models.OneToOneRel),
                )
            )

        # Forward many-to-many fields, described via their through model so a
        # label-projecting serializer can fetch them set-based (see fetch_m2m).
        m2m: list[M2MRel] = []
        for f in meta.many_to_many:
            related = f.related_model
            m2m.append(
                M2MRel(
                    attr=f.name,
                    related_model=related,
                    through=f.remote_field.through,
                    source_col=f.m2m_field_name(),  # through FK -> this model
                    target_col=f.m2m_reverse_field_name(),  # through FK -> target
                    target_pk=related._meta.pk.name,
                )
            )

        # attname, not name: they differ when the pk is itself a foreign key
        # (one-to-one pk, multi-table inheritance).
        return ModelSpec(meta.pk.attname, scalars, fk_cols, set(decimals), forward, reverse, m2m)

    def fetch(
        self,
        model: Any,
        columns: Sequence[str],
        *,
        where_col: str | None = None,
        where_values: Iterable[Any] | None = None,
        source: Any = None,
        session: Any = None,
        annotations: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        if source is None:
            qs = model._default_manager.using(session)
        elif hasattr(source, "values") and hasattr(source, "annotate"):
            qs = source
        else:
            raise TypeError(
                f"fastberry.rest: expected a {model.__name__} queryset, "
                f"got {type(source).__name__}. To paginate, slice the queryset."
            )
        if annotations:
            qs = qs.annotate(**annotations)
        if where_col is None:
            return list(qs.values(*columns))
        # where_values is paired with where_col by the caller; narrow it
        assert where_values is not None  # noqa: S101
        return [
            row
            for chunk in _chunks(where_values)
            for row in qs.filter(**{f"{where_col}__in": chunk}).values(*columns)
        ]

    def fetch_m2m(
        self,
        rel: M2MRel,
        source_ids: Sequence[Any],
        label_path: str | None,
        *,
        session: Any = None,
    ) -> list[tuple[Any, Any, Any]]:
        # ``__pk`` rather than the raw FK column, so a custom through table that
        # uses to_field still yields primary keys. It costs no extra join.
        source_pk = f"{rel.source_col}__pk"
        target_pk = f"{rel.target_col}__pk"
        cols = [source_pk, target_pk]
        if label_path:
            cols.append(f"{rel.target_col}__{label_path}")
        # Ordering by the relation applies the target's Meta.ordering; the pk
        # breaks ties, so which labels survive a cap is deterministic.
        qs = rel.through._default_manager.using(session).order_by(rel.target_col, target_pk)
        return [
            (row[0], row[1], row[2] if label_path else None)
            for chunk in _chunks(source_ids)
            for row in qs.filter(**{f"{source_pk}__in": chunk}).values_list(*cols)
        ]


# --- SQLAlchemy -------------------------------------------------------------


class SQLAlchemyBackend(Backend):
    """SQLAlchemy 2.x backend, for sync ``Session`` (or ``Connection``) objects."""

    def introspect(self, model: Any) -> ModelSpec:
        from sqlalchemy import inspect as sa_inspect
        from sqlalchemy import types as satypes
        from sqlalchemy.orm import interfaces
        from sqlalchemy.sql import operators
        from sqlalchemy.sql.elements import BinaryExpression

        m = sa_inspect(model)
        # Map Column -> python attribute key (they usually match, but need not).
        col_key = {a.columns[0]: a.key for a in m.column_attrs}

        pk_col = m.primary_key[0]
        pk_name = col_key.get(pk_col, pk_col.key)

        fk_keys: set[str] = set()
        forward: list[ForwardFK] = []
        reverse: list[ReverseFK] = []
        unsupported: dict[str, str] = {}
        for rel in m.relationships:
            if rel.direction is interfaces.MANYTOMANY:
                unsupported[rel.key] = "it is many-to-many"
                continue
            pairs = list(rel.local_remote_pairs or ())
            # Levels are joined on one column pair. A composite key or an extra
            # condition in primaryjoin would be dropped silently, returning rows
            # the relationship itself excludes, so refuse those.
            join = rel.primaryjoin
            if (
                len(pairs) != 1
                or not isinstance(join, BinaryExpression)
                or join.operator is not operators.eq
            ):
                unsupported[rel.key] = "it does not join on a single column pair"
                continue
            local, remote = pairs[0]
            local_key = col_key.get(local, local.key)
            related = rel.mapper.class_
            remote_col_key = {a.columns[0]: a.key for a in rel.mapper.column_attrs}
            remote_key = remote_col_key.get(remote, remote.key)
            if rel.direction is interfaces.MANYTOONE:
                fk_keys.add(local_key)
                forward.append(
                    ForwardFK(
                        attr=rel.key,
                        fk_col=local_key,
                        related_model=related,
                        target_col=remote_key,
                    )
                )
            else:
                reverse.append(
                    ReverseFK(
                        accessor=rel.key,
                        child_model=related,
                        child_fk_col=remote_key,
                        parent_col=local_key,
                        many=bool(rel.uselist),
                    )
                )

        scalars: list[str] = []
        fk_cols: list[str] = []
        decimals: list[str] = []
        for a in m.column_attrs:
            key = a.key
            col = a.columns[0]
            if key in fk_keys:
                fk_cols.append(key)
                continue
            scalars.append(key)
            t = col.type
            # Numeric yields Decimal (asdecimal); Float (a Numeric subclass) does not.
            if isinstance(t, satypes.Numeric) and not isinstance(t, satypes.Float):
                decimals.append(key)

        return ModelSpec(
            pk_name,
            scalars,
            fk_cols,
            set(decimals),
            forward,
            reverse,
            composite_pk=len(m.primary_key) > 1,
            unsupported=unsupported,
        )

    def fetch(
        self,
        model: Any,
        columns: Sequence[str],
        *,
        where_col: str | None = None,
        where_values: Iterable[Any] | None = None,
        source: Any = None,
        session: Any = None,
        annotations: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        from sqlalchemy import select

        if annotations:
            raise NotImplementedError(
                "fastberry.rest: Expr/annotation fields are only supported on the Django backend."
            )
        if session is None:
            raise TypeError(
                "fastberry.rest: serializing a SQLAlchemy model needs a session. "
                "Pass it as serialize(..., session=session)."
            )
        if _is_async_session(session):
            raise TypeError(
                "fastberry.rest: serialization is synchronous, but got an async session. "
                "Run it through the session instead: "
                "await session.run_sync(lambda s: Schema.serialize_json(session=s))."
            )

        if source is not None:
            statements = [_project(model, source, columns)]
        else:
            stmt = select(*(getattr(model, c) for c in columns))
            if where_col is None:
                statements = [stmt]
            else:
                # where_values is paired with where_col by the caller; narrow it
                assert where_values is not None  # noqa: S101
                col = getattr(model, where_col)
                statements = [stmt.where(col.in_(chunk)) for chunk in _chunks(where_values)]
        # Keyed by the requested attribute names: result keys may be column names.
        return [
            dict(zip(columns, row, strict=True))
            for stmt in statements
            for row in session.execute(stmt)
        ]


def _is_async_session(session: Any) -> bool:
    # Importing the module needs greenlet, which plain SQLAlchemy does not install.
    # If nobody has imported it yet, this cannot be an async session anyway.
    aio = sys.modules.get("sqlalchemy.ext.asyncio")
    return aio is not None and isinstance(
        session, (aio.AsyncConnection, aio.AsyncSession, aio.async_scoped_session)
    )


def _project(model: Any, source: Any, columns: Sequence[str]) -> Any:
    """Rewrite the caller's query to select ``columns`` of ``model``.

    Filters, joins, ordering and limits are kept in place on the same SELECT, so
    the caller's ORDER BY governs the result. (Wrapping it in a subquery would
    not: SQL does not carry a subquery's order to the outer query.)
    """
    from sqlalchemy import CompoundSelect, Select, select
    from sqlalchemy.orm import Query, aliased
    from sqlalchemy.orm import class_mapper as mapper_of
    from sqlalchemy.orm.util import AliasedClass

    if isinstance(source, Query):
        source = source.statement

    if isinstance(source, CompoundSelect):
        # UNION & co. have no columns to replace; select from them instead.
        entity = aliased(model, source.subquery())
        return select(*(getattr(entity, c) for c in columns))

    if not isinstance(source, Select):
        raise TypeError(
            f"fastberry.rest: expected a select() of {model.__name__}, got {type(source).__name__}."
        )

    for description in source.column_descriptions:
        entity = description.get("entity")
        if entity is None:
            continue
        target = _aliased_class(entity) if isinstance(entity, AliasedClass) else entity
        if isinstance(target, type) and mapper_of(target).isa(mapper_of(model)):
            return source.with_only_columns(
                *(getattr(entity, c) for c in columns), maintain_column_froms=True
            )
    raise TypeError(f"fastberry.rest: the select() does not select from {model.__name__}.")


def _aliased_class(entity: Any) -> Any:
    from sqlalchemy import inspect as sa_inspect

    return sa_inspect(entity).mapper.class_


# --- dispatch + cache -------------------------------------------------------

_DJANGO = DjangoBackend()
_SQLALCHEMY = SQLAlchemyBackend()
_SPEC_CACHE: dict[Any, ModelSpec] = {}


def get_backend(model: Any) -> Backend:
    """Return the backend for ``model`` (Django model or SQLAlchemy mapped class).

    Both ORMs are optional: Django comes with the ``rest`` extra, SQLAlchemy
    with the ``sqlalchemy`` extra. Whichever is installed is probed; a model
    from the other ORM is simply not recognized.
    """
    try:
        from django.db.models import Model as DjangoModel
    except ImportError:
        DjangoModel = None

    if DjangoModel is not None and isinstance(model, type) and issubclass(model, DjangoModel):
        return _DJANGO

    try:
        from sqlalchemy import inspect as sa_inspect
        from sqlalchemy.orm import Mapper
    except ImportError:
        sa_inspect = None  # type: ignore[assignment]

    if sa_inspect is not None:
        info = sa_inspect(model, raiseerr=False)
        if isinstance(info, Mapper):
            return _SQLALCHEMY

    raise TypeError(
        f"fastberry.rest: don't know how to introspect {model!r}; expected a "
        f"Django model (install the 'rest' extra) or a SQLAlchemy mapped class "
        f"(install the 'sqlalchemy' extra)."
    )


def introspect(model: Any) -> ModelSpec:
    """Introspect ``model`` to a :class:`ModelSpec`, cached per model class."""
    spec = _SPEC_CACHE.get(model)
    if spec is None:
        spec = get_backend(model).introspect(model)
        _SPEC_CACHE[model] = spec
    return spec
