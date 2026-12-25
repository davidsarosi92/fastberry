"""Less common relation shapes and column types on the Django backend."""

import datetime
import json
from decimal import Decimal

import pytest
from django.db import connection, models

from fastberry import rest_backends
from fastberry.rest import Expr, FastRest, LabelRef, M2MLabels, fast_rest, get_schema_for_model


class RelModel(models.Model):
    class Meta:
        abstract = True
        app_label = "rest_test_app"


class RelCategory(RelModel):
    code = models.CharField(max_length=5, unique=True)
    name = models.CharField(max_length=20)


class RelItem(RelModel):
    title = models.CharField(max_length=20)
    category = models.ForeignKey(
        RelCategory, to_field="code", null=True, on_delete=models.CASCADE, related_name="items"
    )


class RelProfile(RelModel):
    # The pk is itself a foreign key.
    category = models.OneToOneField(
        RelCategory, primary_key=True, on_delete=models.CASCADE, related_name="profile"
    )
    bio = models.CharField(max_length=20)


class RelNote(RelModel):
    profile = models.ForeignKey(RelProfile, on_delete=models.CASCADE, related_name="notes")
    text = models.CharField(max_length=20)


class RelTag(RelModel):
    name = models.CharField(max_length=20)

    class Meta(RelModel.Meta):
        abstract = False
        ordering = ["name"]


class RelTagged(RelModel):
    tags = models.ManyToManyField(RelTag)


class RelTypes(RelModel):
    duration = models.DurationField()
    blob = models.BinaryField()


@pytest.fixture(scope="module", autouse=True)
def _data():
    for m in (
        RelCategory, RelItem, RelProfile, RelNote, RelTag, RelTagged, RelTypes,
    ):  # fmt: skip
        with connection.schema_editor() as se:
            se.create_model(m)
    # Offset the pks so that a pk can't be mistaken for another key.
    a = RelCategory.objects.create(id=10, code="A", name="Beers")
    RelCategory.objects.create(id=11, code="B", name="Wines")
    RelItem.objects.create(id=20, title="x", category=a)
    RelItem.objects.create(id=21, title="y", category=None)
    profile = RelProfile.objects.create(category=a, bio="hop")
    RelNote.objects.create(id=30, profile=profile, text="n")
    tagged = RelTagged.objects.create()
    tagged.tags.set([RelTag.objects.create(name=n) for n in ("c", "a", "b")])


class CategorySchema(FastRest):
    class Meta:
        model = RelCategory
        fields = ["name"]


class ItemSchema(FastRest):
    class Meta:
        model = RelItem
        fields = ["title"]


def test_forward_fk_with_to_field():
    class S(FastRest):
        category = CategorySchema()

        class Meta:
            model = RelItem
            fields = ["title"]

    assert S.serialize(RelItem.objects.order_by("id")) == [
        {"title": "x", "category": {"name": "Beers"}},
        {"title": "y", "category": None},
    ]


def test_reverse_fk_with_to_field():
    class S(FastRest):
        items = ItemSchema(many=True)

        class Meta:
            model = RelCategory
            fields = ["name"]

    assert S.serialize(RelCategory.objects.order_by("id")) == [
        {"name": "Beers", "items": [{"title": "x"}]},
        {"name": "Wines", "items": []},
    ]


def test_label_ref_id_is_the_stored_fk_value():
    class S(FastRest):
        category = LabelRef()

        class Meta:
            model = RelItem
            fields = []

    rows = S.serialize(RelItem.objects.order_by("id"))
    assert rows == [{"category": {"id": "A", "label": "Beers"}}, {"category": None}]


def test_reverse_one_to_one_is_object_or_none():
    @fast_rest(depth=1)
    class RelOwner(RelModel):
        pass

    class RelCard(RelModel):
        owner = models.OneToOneField(RelOwner, on_delete=models.CASCADE, related_name="card")

    for m in (RelOwner, RelCard):
        with connection.schema_editor() as se:
            se.create_model(m)
    RelCard.objects.create(id=5, owner=RelOwner.objects.create(id=1))
    RelOwner.objects.create(id=2)

    rows = get_schema_for_model(RelOwner).serialize(RelOwner.objects.order_by("id"))
    assert rows == [{"id": 1, "card": {"id": 5, "owner_id": 1}}, {"id": 2, "card": None}]


def test_pk_that_is_a_foreign_key():
    # "category" is both the pk and a nested object, and "notes" joins on the pk.
    class NoteSchema(FastRest):
        class Meta:
            model = RelNote
            fields = ["text"]

    class S(FastRest):
        category = CategorySchema()
        notes = NoteSchema(many=True)

        class Meta:
            model = RelProfile
            fields = ["bio"]

    expected = {"bio": "hop", "category": {"name": "Beers"}, "notes": [{"text": "n"}]}
    assert S.serialize(RelProfile.objects.all()) == [expected]
    assert S.serialize_obj(RelProfile.objects.get()) == expected


def test_m2m_labels_follow_target_ordering():
    class S(FastRest):
        tags = M2MLabels(cap=2)

        class Meta:
            model = RelTagged
            fields = []

    labels = [t["label"] for t in S.serialize(RelTagged.objects.all())[0]["tags"]]
    assert labels == ["a", "b", "+1 more"]


def test_duration_and_binary_to_json():
    RelTypes.objects.all().delete()
    delta = datetime.timedelta(days=1, hours=2, seconds=3, microseconds=4)
    RelTypes.objects.create(duration=delta, blob=b"\x00\xff")
    RelTypes.objects.create(duration=-delta, blob=b"")

    class S(FastRest):
        class Meta:
            model = RelTypes
            fields = ["duration", "blob"]

    rows = json.loads(S.serialize_json(RelTypes.objects.order_by("id")))
    assert rows == [
        {"duration": "P1DT02H00M03.000004S", "blob": "AP8="},
        {"duration": "-P1DT02H00M03.000004S", "blob": ""},
    ]
    # serialize() leaves values as Python objects
    assert S.serialize(RelTypes.objects.order_by("id"))[0]["duration"] == delta


def test_decimal_expr_without_flag_still_encodes():
    class S(FastRest):
        price = Expr(models.Value(Decimal("1.50"), output_field=models.DecimalField()))

        class Meta:
            model = RelCategory
            fields = []

    row = json.loads(S.serialize_json(RelCategory.objects.all()[:1]))[0]
    assert Decimal(row["price"]) == Decimal("1.50")


def test_unencodable_value_raises():
    from fastberry.rest import _dumps

    with pytest.raises(TypeError, match=r"JSON|object"):
        _dumps([object()])
    assert json.loads(_dumps({"s": {1}})) == {"s": [1]}


def test_large_parent_sets_are_split(monkeypatch):
    monkeypatch.setattr(rest_backends, "_IN_CHUNK", 1)

    class S(FastRest):
        items = ItemSchema(many=True)

        class Meta:
            model = RelCategory
            fields = []

    class T(FastRest):
        tags = M2MLabels()

        class Meta:
            model = RelTagged
            fields = []

    assert S.serialize(RelCategory.objects.order_by("id")) == [
        {"items": [{"title": "x"}]},
        {"items": []},
    ]
    assert len(T.serialize(RelTagged.objects.all())[0]["tags"]) == 3


def test_list_source_is_rejected():
    with pytest.raises(TypeError, match="slice the queryset"):
        CategorySchema.serialize(list(RelCategory.objects.all()))


def test_unknown_relation_is_reported():
    with pytest.raises(TypeError, match="no such foreign key"):

        class S(FastRest):
            nope = CategorySchema()

            class Meta:
                model = RelItem
                fields = []


def test_using_is_propagated_to_nested_levels(monkeypatch):
    seen = []
    fetch = rest_backends.DjangoBackend.fetch

    def spy(self, model, columns, **kw):
        seen.append(kw["session"])
        return fetch(self, model, columns, **kw)

    monkeypatch.setattr(rest_backends.DjangoBackend, "fetch", spy)

    class S(FastRest):
        category = CategorySchema()

        class Meta:
            model = RelItem
            fields = []

    S.serialize(RelItem.objects.using("default"))
    assert seen == ["default", "default"]
    seen.clear()
    S.serialize(RelItem.objects.all())
    assert seen == [None, None]  # left to the router
