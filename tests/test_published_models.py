"""After setup, a declaration's name imports the generated model everywhere."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_bootstrap import files, invoke, successful

MODEL_HEADER = "from django.db import models\nfrom django_compose.models import Composable\n"
META = "    class Meta:\n        abstract = True\n"

NOTES = {
    "__init__.py": "",
    "apps.py": """from django.apps import AppConfig
class NotesConfig(AppConfig):
    name = "notes"
    default_auto_field = "django.db.models.BigAutoField"
    saved = []
    def ready(self):
        from django.apps import apps
        from django.db.models.signals import post_save
        from notes.models import Note
        assert Note is apps.get_model("notes.Note")
        assert Note._meta.get_field("rating")
        post_save.connect(self.on_save, sender=Note)
    def on_save(self, instance, **kwargs):
        self.saved.append(instance)
""",
    "models/__init__.py": "from .note import Base, Checklist, Helper, Note\n",
    "models/note.py": MODEL_HEADER
    + f"""from django.db.models.signals import post_save
from django.dispatch import receiver
class Helper(models.Model):
{META}
class Base(Composable, concrete=True):
    created = models.BooleanField(default=False)
{META}
class Note(Helper, Composable, concrete=True):
    title = models.CharField(max_length=30)
{META}
    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
    def twin(self):
        return Note(title=self.title)
class Checklist(Composable, inherits="notes.Note"):
    done = models.BooleanField(default=False)
{META}
Authored = Note
lazy = []
@receiver(post_save, sender="notes.Note")
def on_save(instance, **kwargs):
    lazy.append(instance)
""",
}
REVIEWS = {
    "__init__.py": "",
    "models.py": MODEL_HEADER
    + f"""from notes.models import Note
class Rating(Composable, extends="notes.Note"):
    rating = models.IntegerField(default=3)
{META}
class Special(Note):
    class Meta:
        app_label = "reviews"
""",
}
SETTINGS = """from pathlib import Path
from django_compose.conf import configure
SECRET_KEY = "test"
INSTALLED_APPS = ["notes.apps.NotesConfig", "reviews"]
COMPOSE_OUTPUT_DIR = Path(__file__).parent / "runtime"
COMPOSE_OUTPUT_MODULE = "runtime"
DATABASES = {"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": ":memory:"}}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
configure(globals())
"""
SETUP = "import django; django.setup()\n"


@pytest.fixture
def host(tmp_path: Path) -> Path:
    for app, sources in (("notes", NOTES), ("reviews", REVIEWS)):
        for relative, source in sources.items():
            path = tmp_path / app / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source)
    (tmp_path / "settings.py").write_text(SETTINGS)
    return tmp_path


def test_imports_give_the_generated_model(host: Path) -> None:
    successful(invoke(host, "compose"))
    first = {path: content for path, (content, _) in files(host / "runtime").items()}
    successful(invoke(host, "compose"))
    assert {path: content for path, (content, _) in files(host / "runtime").items()} == first
    successful(
        invoke(
            host,
            script=SETUP
            + """
import pickle
from django.apps import apps
from django.core.management import call_command
import notes.models, notes.models.note, reviews.models
from notes.models import Base, Checklist, Helper, Note
from django_compose.models import declaration_of
for model in (Base, Checklist, Note):
    assert model is apps.get_model("notes", model.__name__)
    assert getattr(notes.models.note, model.__name__) is model
assert issubclass(Checklist, Note)
from django_compose.inheritance import concrete_children
assert concrete_children(Note) == (Checklist,)
# Mixins, extensions, other names and other apps' early imports keep the authored class.
assert Helper._meta.abstract and reviews.models.Rating._meta.abstract
assert notes.models.note.Authored is declaration_of(Note) is reviews.models.Note
# An ordinary subclass of the declaration is not its generated model.
assert reviews.models.Special is apps.get_model("reviews.Special") is not Note
call_command("makemigrations", "notes", "reviews", verbosity=0)
call_command("makemigrations", check=True, verbosity=0)
call_command("migrate", verbosity=0)
call_command("check")
note = Note.objects.create(title="one")
assert apps.get_app_config("notes").saved == notes.models.note.lazy == [note]
assert type(note.twin()) is Note
assert pickle.loads(pickle.dumps(note)) == note
assert pickle.loads(pickle.dumps(Note)) is Note
""",
        )
    )
    successful(invoke(host, "compose", "--check"))


def test_a_module_imported_at_the_top_gives_methods_the_generated_model(host: Path) -> None:
    (host / "reviews/models.py").write_text(
        MODEL_HEADER
        + f"""from notes import models as notes
from notes.models import Note
class Rating(Composable, extends="notes.Note"):
    rating = models.IntegerField(default=3)
{META}
class Shelf(Composable, concrete=True):
    early = notes.Note
{META}
    def model(self, default=notes.Note):
        return notes.Note, default, Note
"""
    )
    successful(invoke(host, "compose"))
    successful(
        invoke(
            host,
            script=SETUP
            + """
from django.apps import apps
from reviews.models import Shelf
generated = apps.get_model("notes.Note")
late, default, name = Shelf().model()
assert late is generated and late._meta.get_field("rating")
assert default is name is Shelf.early and name._meta.abstract
""",
        )
    )


def test_receiver_on_a_declaration_is_refused(host: Path) -> None:
    successful(invoke(host, "compose"))
    source = host / "notes/models/note.py"
    source.write_text(source.read_text().replace('sender="notes.Note"', "sender=Note"))
    result = invoke(host, "compose")
    assert result.returncode != 0
    assert "A post_save receiver uses notes.models.note.Note as its sender" in result.stderr
    assert "sender='notes.Note'" in result.stderr


@pytest.mark.parametrize("environment", [{}, {"DJANGO_COMPOSE_MODE": "write"}], ids=["serve", "build"])
def test_composition_can_be_discovered_after_publication(host: Path, environment: dict[str, str]) -> None:
    successful(invoke(host, "compose"))
    successful(
        invoke(
            host,
            script=SETUP
            + """
from django.apps import apps
from django_compose.model_composition import ModelComposition
from django_compose.models import declaration_of
from notes.models import Note
composition = ModelComposition.discover(apps.get_app_configs())
assert composition.models_by_label["notes.note"] is declaration_of(Note)
""",
            **environment,
        )
    )


def test_generated_model_has_only_its_declaration_docstring(host: Path) -> None:
    docstring = 'A "note" with \'\'\'quotes\'\'\', """more""" and C:\\new.\n\nSecond — paragraph\\'
    note = host / "notes/models/note.py"
    note.write_text(note.read_text().replace("    title = models", f"    {docstring!r}\n    title = models"))
    reviews = host / "reviews/models.py"
    reviews.write_text(
        reviews.read_text().replace("    rating = models", '    "An extension."\n    rating = models')
        + f'class Extra(Composable, extends="notes.Base"):\n    "Another extension."\n{META}'
    )
    successful(invoke(host, "compose"))
    successful(
        invoke(
            host,
            script=SETUP
            + f"""
from notes.models import Base, Checklist, Note
assert Note.__doc__ == {docstring!r}
# Neither an extension's nor a parent's docstring, nor the field list Django writes.
assert Base.__doc__ == Checklist.__doc__ == ""
""",
        )
    )


def test_a_nested_app_keeps_its_own_imports(host: Path) -> None:
    nested = host / "notes/extra"
    nested.mkdir()
    (nested / "__init__.py").write_text("")
    (nested / "models.py").write_text("from notes.models import Note\n")
    settings = host / "settings.py"
    settings.write_text(settings.read_text().replace('"reviews"]', '"reviews", "notes.extra"]'))
    successful(invoke(host, "compose"))
    successful(
        invoke(
            host,
            script=SETUP
            + """
import notes.extra.models, notes.models
from django_compose.models import declaration_of
assert notes.extra.models.Note is declaration_of(notes.models.Note)
""",
        )
    )


def test_an_artifact_hook_can_query_the_composition_by_an_imported_model(host: Path) -> None:
    (host / "notes/integration.py").write_text("""from pathlib import Path
from notes.models import Checklist, Note
Declared = Note
class Export:
    phase = "models"
    external_root = "export"
    def render(self, composition, models):
        assert Note is not Declared
        assert composition.parent(Checklist) is Declared
        for query in ("parent", "donors", "contributed_fields", "contributed_field_origins",
                "constraint_sources"):
            assert getattr(composition, query)(Note) == getattr(composition, query)(Declared)
        assert composition.contributed_field_origins(Note) == (("rating", "reviews"),)
        return {Path("export/done.txt"): b"done"}
""")
    settings = host / "settings.py"
    settings.write_text(
        settings.read_text().replace(
            "configure(globals())",
            'COMPOSE_INTEGRATIONS = ("notes.integration.Export",)\n'
            'COMPOSE_EXTERNAL_ARTIFACT_ROOTS = ("export",)\nconfigure(globals())',
        )
    )
    successful(invoke(host, "compose"))
    assert (host / "runtime/export/done.txt").read_text() == "done"
