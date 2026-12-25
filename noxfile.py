"""Nox sessions for fastberry.

    nox            # run the default set (lint, typecheck, tests, compat, isolation)
    nox -l         # list sessions
    nox -s lint    # one session
    nox -s isolation   # the dependency-decoupling guard

`tests` runs the suite across the supported Python versions (missing
interpreters are skipped locally; CI provides all of them). `isolation` is the
important one for this package: the normal suite runs under the ``dev`` extra
where *everything* is installed, so it can never notice an optional dependency
leaking into the wrong import path. Those sessions install one extra at a time
and assert the boundaries hold.
"""

import nox

nox.options.sessions = ["lint", "typecheck", "tests", "compat", "isolation"]

PYTHONS = ["3.10", "3.11", "3.12", "3.13", "3.14"]


@nox.session(python=PYTHONS)
def tests(session):
    """Run the test suite with coverage (fail-under enforced via pyproject)."""
    session.install("-e", ".[dev]")
    session.run("pytest", "--cov=fastberry", "--cov-report=term-missing", *session.posargs)


# Dependency sets the `tests` session does not reach: it always installs the
# newest release of everything the interpreter supports. Mirrored in ci.yml.
COMPAT = {
    # Oldest supported release of every dependency.
    "minimum": (
        "Django==4.2",
        "djangorestframework==3.14.0",
        "pytz",  # DRF 3.14 imports it without declaring it
        "strawberry-graphql==0.264.0",
        "strawberry-graphql-django==0.60.0",
        "graphql-core<3.3",
        "SQLAlchemy==2.0.0",
    ),
    # strawberry-graphql-django releases that still support Django 4.2 do not
    # work with graphql-core 3.3, although their metadata allows it.
    "django42": ("Django==4.2.*", "graphql-core<3.3"),
    "django52": ("Django==5.2.*",),
}


@nox.session(python="3.11")
@nox.parametrize("deps", list(COMPAT), ids=list(COMPAT))
def compat(session, deps):
    """Run the suite against older supported framework versions."""
    session.install("-e", ".[dev]", *COMPAT[deps])
    session.run("pytest", "-q", *session.posargs)


@nox.session
def lint(session):
    """Ruff lint + format check."""
    session.install("ruff>=0.6")
    session.run("ruff", "check", ".")
    session.run("ruff", "format", "--check", ".")


@nox.session
def typecheck(session):
    """Static type check with mypy."""
    session.install("-e", ".[dev]")
    session.run("mypy")


# --- decoupling guards ------------------------------------------------------
# Each script installs exactly one extra and asserts that the *other* stacks
# are absent — i.e. that core stays dependency-free and the lazy imports hold.

_REST_ONLY = """
import django
from django.conf import settings
settings.configure(
    INSTALLED_APPS=["django.contrib.contenttypes"],
    DATABASES={"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}},
)
django.setup()
from django.contrib.contenttypes.models import ContentType
from django.core.management import call_command
from fastberry.rest import fast_rest, get_schema_for_model
call_command("migrate", verbosity=0)
fast_rest(fields=["id", "model"])(ContentType)
assert b"contenttype" in get_schema_for_model(ContentType).serialize_json()
import importlib.util as u
assert u.find_spec("strawberry") is None, "strawberry leaked into [rest]"
assert u.find_spec("sqlalchemy") is None, "SQLAlchemy leaked into [rest]"
"""

_SQLALCHEMY_ONLY = """
from sqlalchemy import create_engine, select
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from fastberry.rest import fast_rest, get_schema_for_model
class Base(DeclarativeBase): pass
@fast_rest
class Row(Base):
    __tablename__ = "row"
    id: Mapped[int] = mapped_column(primary_key=True)
engine = create_engine("sqlite://")
Base.metadata.create_all(engine)
with Session(engine) as s:
    s.add(Row(id=1))
    s.flush()
    body = get_schema_for_model(Row).serialize_json(select(Row), session=s)
assert body == b'[{"id":1}]', body
import importlib.util as u
assert u.find_spec("django") is None, "Django leaked into [sqlalchemy]"
"""

_GRAPHQL_ONLY = """
import fastberry
fastberry.fast_path                         # lazy GraphQL helper resolves
import importlib.util as u
assert u.find_spec("meteorjson") is None, "meteorjson leaked into [graphql]"
assert u.find_spec("sqlalchemy") is None, "SQLAlchemy leaked into [graphql]"
"""


@nox.session
@nox.parametrize(
    "extra,script",
    [("rest", _REST_ONLY), ("sqlalchemy", _SQLALCHEMY_ONLY), ("graphql", _GRAPHQL_ONLY)],
    ids=["rest", "sqlalchemy", "graphql"],
)
def isolation(session, extra, script):
    """An optional extra must install only its own stack."""
    session.install(f".[{extra}]")
    session.run("python", "-c", script)
