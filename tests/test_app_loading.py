"""``@fast_rest`` / ``@fast_schema`` used the documented way: in a models.py.

The rest of the suite defines models after ``django.setup()``, where relations can
already be introspected. A real project runs the decorators *during* setup, so
these tests start a fresh interpreter with a throwaway app.
"""

import subprocess
import sys

import pytest

MODELS = """
from django.db import models
from fastberry.rest import fast_rest

{decorator}
class Stock(models.Model):
    title = models.CharField(max_length=10)
    shelf = models.ForeignKey("Shelf", on_delete=models.CASCADE)

class Shelf(models.Model):
    code = models.CharField(max_length=10)
"""

MAIN = """
import django
from django.conf import settings
settings.configure(INSTALLED_APPS=["shop"], DEFAULT_AUTO_FIELD="django.db.models.BigAutoField")
django.setup()
from shop.models import Stock
{check}
"""


def _run(tmp_path, models_py, check):
    app = tmp_path / "shop"
    app.mkdir()
    (app / "__init__.py").touch()
    (app / "models.py").write_text(models_py)
    main = tmp_path / "main.py"
    main.write_text(MAIN.format(check=check))
    result = subprocess.run([sys.executable, str(main)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


@pytest.mark.parametrize(
    ("decorator", "expected"),
    [
        ("@fast_rest", "['id', 'shelf_id', 'title'] []"),
        ("@fast_rest(fields=['id', 'title'])", "['id', 'title'] []"),
        ("@fast_rest(depth=1)", "['id', 'title'] ['shelf']"),
    ],
)
def test_fast_rest_in_models_py(tmp_path, decorator, expected):
    check = (
        "from fastberry.rest import get_schema_for_model\n"
        "s = get_schema_for_model(Stock)\n"
        "print(sorted(s._declared_fields), [n.attr for n in s._nested])"
    )
    assert _run(tmp_path, MODELS.format(decorator=decorator), check) == expected


def test_fast_schema_in_models_py(tmp_path):
    pytest.importorskip("strawberry_django")
    models_py = MODELS.replace(
        "from fastberry.rest import fast_rest",
        "from fastberry.strawberry_django import fast_schema",
    ).format(decorator="@fast_schema(fields=['id', 'title'])")
    check = "print(Stock.__fast_type__.__strawberry_definition__.name)"
    assert _run(tmp_path, models_py, check) == "StockType"
