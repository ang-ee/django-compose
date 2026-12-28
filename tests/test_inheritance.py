"""Multi-table inheritance helpers over ordinary Django models and real databases."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_bootstrap import invoke, successful

MODELS = """from django.db import models
class Party(models.Model):
    name = models.CharField(max_length=20)
class PartyProxy(Party):
    class Meta:
        proxy = True
class Person(Party):
    pass
class Company(Party):
    # Its own primary key: the parent link is an ordinary unique column.
    code = models.AutoField(primary_key=True)
    party = models.OneToOneField(Party, on_delete=models.CASCADE, parent_link=True, related_name="firm")
class Branch(Company):
    pass
class Silent(Party):
    base = models.OneToOneField(Party, on_delete=models.CASCADE, parent_link=True, primary_key=True,
        related_name="+")
class External(Party):
    class Meta:
        managed = False
class Legacy(Party):
    class Meta:
        managed = False
class Leaf(Legacy):
    pass
class PersonProxy(Person):
    class Meta:
        proxy = True
class Asset(models.Model):
    asset_id = models.AutoField(primary_key=True)
class Fund(Party, Asset):
    pass
class Profile(models.Model):
    # A one-to-one relation that is no parent link.
    party = models.OneToOneField(Party, on_delete=models.CASCADE)
class Alone(models.Model):
    pass
"""
SETTINGS = """SECRET_KEY = "test"
INSTALLED_APPS = ["shop"]
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
DATABASES = {name: {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}
    for name in ("default", "other")}
"""
SETUP = """import django; django.setup()
from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import connection, connections
from django.test.utils import CaptureQueriesContext
from django_compose.inheritance import (child_accessor, child_row, concrete_children,
    concrete_family, most_derived_row, nearest_ancestor)
from shop.models import *
for alias in connections:
    call_command("migrate", run_syncdb=True, verbosity=0, database=alias)
    # Rows of its managed child need the table that Django leaves to the project.
    with connections[alias].schema_editor() as editor:
        editor.create_model(Legacy)
def queries(function):
    with CaptureQueriesContext(connection) as captured:
        result = function()
    return result, len(captured)
def refused(function, text):
    try:
        function()
    except ImproperlyConfigured as error:
        assert text in str(error), error
    else:
        raise AssertionError("accepted")
"""


@pytest.fixture
def run(tmp_path: Path):
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop/__init__.py").write_text("")
    (tmp_path / "shop/models.py").write_text(MODELS)
    (tmp_path / "settings.py").write_text(SETTINGS)
    return lambda script: successful(invoke(tmp_path, script=SETUP + script))


def test_model_relations_read_native_metadata_without_queries(run):
    run("""
def metadata():
    direct = (Company, Fund, Person, Silent)
    assert concrete_children(Party) == concrete_children(PartyProxy) == direct
    assert concrete_children(Company) == (Branch,)
    assert concrete_children(Asset) == (Fund,)
    assert concrete_children(Branch) == concrete_children(Alone) == ()
    # Unmanaged models are not listed, but the managed one below Legacy is found.
    family = (Asset, Branch, Company, Fund, Leaf, Party, Person, Silent)
    for member in (*family, PartyProxy):
        assert concrete_family(member) == family
    assert concrete_family(Alone) == (Alone,)
    assert concrete_children(Legacy) == (Leaf,)
    assert set(concrete_family(Legacy)) == {Legacy, *family}
    assert nearest_ancestor(Branch, {Party, Company}) is Company
    assert nearest_ancestor(Branch, {Party, Branch}) is Branch
    assert nearest_ancestor(Fund, {Asset, Party}) is Party
    assert nearest_ancestor(PartyProxy, {Party}) is Party
    assert nearest_ancestor(PartyProxy, {PartyProxy, Party}) is PartyProxy
    assert nearest_ancestor(Alone, {Party}) is None
    assert child_accessor(Party, Company) == child_accessor(PartyProxy, Company) == "firm"
    assert child_accessor(Party, Person) == "person"
    refused(lambda: child_accessor(Party, Branch), "shop.Branch is not a direct child of shop.Party")
    refused(lambda: child_accessor(Party, Profile), "not a direct child")
    refused(lambda: child_accessor(Party, Silent), "shop.Silent.base hides its reverse accessor")
assert queries(metadata)[1] == 0
""")


def test_child_rows_follow_the_declared_parent_links(run):
    run("""
Party.objects.create(name="offset")
person = Person.objects.create(name="p")
branch = Branch.objects.create(name="b")
silent = Silent.objects.create(name="s")
fund = Fund.objects.create(name="f")
def party(row):
    return Party.objects.get(name=row.name)
assert branch.pk != party(branch).pk
assert child_row(party(person), Person) == person
assert child_row(party(branch), Company) == Company.objects.get()
assert child_row(party(branch), Branch) == branch
assert child_row(party(silent), Silent) == silent
assert child_row(party(fund), Fund) == child_row(Asset.objects.get(), Fund) == fund
assert child_row(PartyProxy.objects.get(name="p"), Person) == person
# From one branch of the tree to another, through the shared ancestor.
assert child_row(Company.objects.get(), Person) is None
Person(party_ptr=party(branch), name="b").save()
assert child_row(Company.objects.get(), Person).name == "b"
assert child_row(party(person), Company) is None
assert child_row(Party(name="unsaved"), Person) is None
assert child_row(branch, Company) is branch
found = child_row(branch, Company, queryset=Company.objects.all())
assert type(found) is Company and found.pk == branch.pk
refused(lambda: child_row(Alone.objects.create(), Person), "shop.Person shares no parent with shop.Alone")
refused(lambda: child_row(person, Company, queryset=Person.objects.all()), "queryset of shop.Company")
""")


def test_caches_answer_only_without_an_explicit_queryset(run):
    run("""
Person.objects.create(name="p")
Company.objects.create(name="c")
plain, absent = Party.objects.order_by("-name")
assert queries(lambda: child_row(plain, Person))[1] == 1
# A miss is not remembered: the child may be created next.
assert queries(lambda: child_row(absent, Person)) == (None, 1)
assert queries(lambda: child_row(absent, Person)) == (None, 1)
for loaded in (Party.objects.select_related("person"), Party.objects.prefetch_related("person")):
    row, other = loaded.order_by("-name")
    assert queries(lambda: child_row(row, Person)) == (row.person, 0)
    assert queries(lambda: child_row(other, Person)) == (None, 0)
    # The cached row is a Person, so a proxy of it needs a query.
    assert type(child_row(row, PersonProxy)) is PersonProxy
row = Party.objects.select_related("person").get(name="p")
assert queries(lambda: child_row(row, Person, queryset=Person.objects.exclude(name="p"))) == (None, 1)
assert queries(lambda: child_row(row, Person, queryset=Person.objects.all()))[1] == 1
""")


def test_rows_are_read_from_their_own_database_or_the_querysets(run):
    run("""
for alias in ("default", "other"):
    Person.objects.using(alias).create(name=alias)
row = Party.objects.using("other").get()
child = child_row(row, Person)
assert (child._state.db, child.name) == ("other", "other")
assert most_derived_row(row)._state.db == "other"
from django.db.models import FETCH_RAISE
row = Party.objects.using("other").fetch_mode(FETCH_RAISE).get()
assert child_row(row, Person)._state.fetch_mode is FETCH_RAISE
child = child_row(row, Person, queryset=Person.objects.using("default"))
assert (child._state.db, child.name) == ("default", "default")
""")


def test_most_derived_row_prefers_depth_then_label(run):
    run("""
branch = Branch.objects.create(name="b")
row = Party.objects.get()
assert most_derived_row(row) == most_derived_row(Company.objects.get()) == branch
assert most_derived_row(branch) is branch
# A person row on the same party: the company branch is deeper.
Person(party_ptr=row, name="b").save()
assert type(most_derived_row(row)) is Branch
# Two children at one depth: the first label wins.
both = Party.objects.create(name="both")
Silent(base=both, name="both").save()
Person(party_ptr=both, name="both").save()
assert type(most_derived_row(both)) is Person
leaf = Leaf.objects.create(name="leaf")
assert most_derived_row(Party.objects.get(name="leaf")) == leaf
alone = Party.objects.create(name="alone")
assert most_derived_row(alone) is alone
""")
