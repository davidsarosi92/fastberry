"""Domain models + fastberry.rest wiring.

Shared shape across all examples: House -> Space -> Stock -> Product.

This module demonstrates the three registration styles described in the
README (auto-derive here, explicit fields here, and a hand-written ``FastRest``
registered in ``schemas.py``).
"""

from django.db import models

from fastberry.rest import fast_rest


class Product(models.Model):
    name = models.CharField(max_length=100)
    ean = models.CharField(max_length=32)
    # A column that must not reach any response — see ProductRest in schemas.py.
    cost_secret = models.DecimalField(max_digits=10, decimal_places=2, default=0)

    def __str__(self) -> str:
        return self.name


class House(models.Model):
    name = models.CharField(max_length=100)
    address = models.CharField(max_length=200)

    def __str__(self) -> str:
        return self.name


class Space(models.Model):
    name = models.CharField(max_length=100)
    house = models.ForeignKey(House, related_name="spaces", on_delete=models.CASCADE)


class Stock(models.Model):
    title = models.CharField(max_length=200)
    amount = models.FloatField()
    price = models.DecimalField(max_digits=10, decimal_places=2)
    space = models.ForeignKey(Space, related_name="stocks", on_delete=models.CASCADE)
    product = models.ForeignKey(Product, on_delete=models.CASCADE)


# --- fastberry.rest registration --------------------------------------------
#
# House: auto-derive, expanding relations (House -> Space -> Stock). FKs become
# nested objects, reverse FKs become nested lists. Every field of House and Space
# is emitted; Stock has an explicit schema below, so that one is reused as it is.
fast_rest(depth=2)(House)

# Stock: explicit field list, exposing product_id rather than the full Product.
# It applies both to /stocks/ and to the stocks nested under /houses/.
fast_rest(fields=["id", "title", "amount", "price", "product_id"])(Stock)

# Product gets a hand-written nested FastRest registered in schemas.py instead,
# so it can pick the safe columns explicitly.
