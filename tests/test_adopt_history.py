"""``makemigrations --adopt``: adopt a database whose history the files lack, then author.

Each test composes a host in a temporary directory and runs it in fresh processes. SQLite
always runs. PostgreSQL runs when DJANGO_COMPOSE_PROVISION_POSTGRES_ENV names a private JSON
file holding DJANGO_COMPOSE_TEST_POSTGRES_URL: each test then works in a schema of its own in
that database, dropped afterwards.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import unquote, urlsplit
from uuid import uuid4

import pytest

SRC = Path(__file__).resolve().parents[1] / "src"

CATALOG = """\
from django.db import models
from django_compose.models import Composable


class Tag(Composable, concrete=True):
    name = models.CharField(max_length=20)

    class Meta:
        abstract = True


class Item(Composable, concrete=True):
    code = models.CharField(max_length=20, unique=True)
    title = models.CharField(max_length=40, db_index=True)
    rank = models.PositiveIntegerField(default=0)
    price = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    uid = models.UUIDField(null=True)
    data = models.JSONField(default=dict)
    owner = models.ForeignKey("catalog.Tag", null=True, on_delete=models.SET_NULL, related_name="+")
    parent = models.ForeignKey("catalog.Tag", null=True, on_delete=models.DB_CASCADE, related_name="+")
    tags = models.ManyToManyField("catalog.Tag", db_table="catalog_item_tag_links", related_name="items")
    # extra

    class Meta:
        abstract = True
        indexes = [models.Index(fields=["rank"], name="catalog_item_rank_ix")]
        constraints = [
            models.UniqueConstraint(fields=["title", "rank"], name="catalog_item_title_rank"),
            models.UniqueConstraint(
                fields=["title"], condition=models.Q(rank__gt=0), name="catalog_item_ranked_title"
            ),
            models.CheckConstraint(condition=models.Q(rank__lt=1000), name="catalog_item_rank_bound"),
        ]
"""
NOTE = "    note = models.CharField(max_length=10, null=True)\n    # extra"
EXTRAS = """\
from django.db import models
from django_compose.models import Composable


class ItemExtras(Composable, extends="catalog.Item"):
    shelf_mark = models.CharField(max_length=12, null=True)

    class Meta:
        abstract = True
"""
SHELF = """\
from django.db import models
from django_compose.models import Composable


class Shelf(Composable, concrete=True):
    item = models.ForeignKey("catalog.Item", on_delete=models.CASCADE)

    class Meta:
        abstract = True
"""
PRELUDE = """\
import os
import django
django.setup()
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections
from django.db.migrations.recorder import MigrationRecorder


def make(*labels, **options):
    try:
        call_command("makemigrations", *labels, **options)
    except CommandError as error:
        print("REFUSED", error)


def adopt(*labels, **options):
    make(*labels, adopt=True, **options)


def rows(app="catalog", alias="default"):
    return sorted(name for label, name in MigrationRecorder(connections[alias]).applied_migrations()
                  if label == app)


def tables():
    with connection.cursor() as cursor:
        return sorted(connection.introspection.table_names(cursor))
"""
REFERENCE = re.compile(r"^ca[0-9a-f]{8}_")


def _postgres() -> str | None:
    environment = os.environ.get("DJANGO_COMPOSE_PROVISION_POSTGRES_ENV")
    if not environment:
        return None
    return str(json.loads(Path(environment).read_text())["DJANGO_COMPOSE_TEST_POSTGRES_URL"])


BACKENDS = [
    "sqlite",
    pytest.param(
        "postgresql",
        marks=pytest.mark.skipif(_postgres() is None, reason="set DJANGO_COMPOSE_PROVISION_POSTGRES_ENV"),
    ),
]


class Host:
    """A composed host in ``root``, run in fresh processes."""

    def __init__(self, root: Path, backend: str = "sqlite") -> None:
        self.root = root
        self.backend = backend
        self.schema = f"adopt_{uuid4().hex[:12]}"
        self.apps: tuple[str, ...] = ()
        self.extra_settings = ""
        self.environment = {
            name: value
            for name, value in os.environ.items()
            if name not in {"DATABASE_URL", "DJANGO_SETTINGS_MODULE", "PYTHONPATH", "DJANGO_COMPOSE_MODE"}
        }
        self.environment.update(
            DJANGO_SETTINGS_MODULE="host_settings",
            PYTHONPATH=os.pathsep.join((str(root), str(SRC))),
            # An edit that keeps a module's size within one second would load stale bytecode.
            PYTHONDONTWRITEBYTECODE="1",
        )
        if backend == "postgresql":
            import psycopg

            with psycopg.connect(self.url, autocommit=True) as connection:
                connection.execute(f'CREATE SCHEMA "{self.schema}"')

    @property
    def url(self) -> str:
        url = _postgres()
        assert url is not None
        return url

    def close(self) -> None:
        if self.backend == "postgresql":
            import psycopg

            with psycopg.connect(self.url, autocommit=True) as connection:
                connection.execute(f'DROP SCHEMA "{self.schema}" CASCADE')

    def databases(self) -> str:
        if self.backend == "sqlite":
            return repr({"default": {"ENGINE": "django.db.backends.sqlite3", "NAME": str(self.root / "db")}})
        parts = urlsplit(self.url)
        database = {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": parts.path.lstrip("/"),
            "USER": unquote(parts.username or ""),
            "PASSWORD": unquote(parts.password or ""),
            "HOST": parts.hostname or "",
            "PORT": str(parts.port or ""),
            "OPTIONS": {"options": f"-c search_path={self.schema}"},
        }
        return repr({"default": database})

    def app(self, name: str, models: str) -> None:
        package = self.root / name
        package.mkdir(exist_ok=True)
        (package / "__init__.py").write_text("")
        (package / "models.py").write_text(models)

    def compose(self, *apps: str) -> None:
        self.apps = apps or self.apps
        (self.root / "host_settings.py").write_text(
            "from pathlib import Path\n"
            "from django_compose.conf import configure\n"
            'SECRET_KEY = "adopt"\n'
            f"INSTALLED_APPS = {list(self.apps)!r}\n"
            'COMPOSE_OUTPUT_MODULE = "runtime"\n'
            f"COMPOSE_OUTPUT_DIR = Path({str(self.root / 'runtime')!r})\n"
            f"DATABASES = {self.databases()}\n"
            'DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"\n'
            "USE_TZ = True\n"
            f"{self.extra_settings}"
            "configure(globals())\n"
        )
        result = self.run(
            "from django_compose.management import execute\nexecute(['manage.py', 'compose'])\n",
            prelude=False,
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def run(self, script: str, *, prelude: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-c", (PRELUDE if prelude else "") + script],
            cwd=self.root,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            stdin=subprocess.DEVNULL,
        )

    def ok(self, script: str) -> str:
        result = self.run(script)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    def history(self) -> dict[str, bytes]:
        return {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for path in sorted(self.root.glob("runtime/*/migrations/*.py"))
            if path.name != "__init__.py"
        }

    def forget_files(self, label: str = "catalog") -> None:
        for path in (self.root / "runtime" / label / "migrations").glob("0*.py"):
            path.unlink()


@pytest.fixture(params=BACKENDS)
def backend(request: pytest.FixtureRequest) -> str:
    return str(request.param)


@pytest.fixture
def host(tmp_path: Path) -> Iterator[Host]:
    created = Host(tmp_path)
    yield created
    created.close()


def _migrated(host: Host, source: str = CATALOG) -> None:
    """A catalog with two applied migrations and a row of data."""
    host.app("catalog", source)
    host.compose("catalog")
    host.ok("make('catalog', interactive=False, verbosity=0)\n")
    host.app("catalog", source.replace("    # extra", NOTE))
    host.compose()
    host.ok(
        "make('catalog', interactive=False, verbosity=0)\n"
        "call_command('migrate', interactive=False, verbosity=0)\n"
        "from django.apps import apps\n"
        "tag = apps.get_model('catalog', 'Tag').objects.create(name='kept')\n"
        "apps.get_model('catalog', 'Item').objects.create(code='a', title='kept', owner=tag)\n"
    )
    assert sorted(host.history()) == [
        "runtime/catalog/migrations/0001_initial.py",
        "runtime/catalog/migrations/0002_item_note.py",
    ]


def test_a_matching_database_is_adopted_and_its_other_rows_removed(tmp_path: Path, backend: str) -> None:
    host = Host(tmp_path, backend)
    try:
        _migrated(host)
        if backend == "postgresql":
            # A table created before Django 4.1 numbers its key with a serial, not an identity.
            host.ok(
                "with connection.cursor() as cursor:\n"
                "    cursor.execute('ALTER TABLE catalog_tag ALTER COLUMN id DROP IDENTITY')\n"
                "    cursor.execute('CREATE SEQUENCE catalog_tag_id_seq OWNED BY catalog_tag.id')\n"
                '    cursor.execute("ALTER TABLE catalog_tag ALTER COLUMN id SET DEFAULT '
                "nextval('catalog_tag_id_seq')\")\n"
            )
        host.forget_files()
        output = host.ok(
            "adopt(verbosity=1)\n"
            "print('ROWS', rows())\n"
            "print('TABLES', tables())\n"
            "call_command('migrate', interactive=False)\n"
            "call_command('check_migrations')\n"
            "from django.apps import apps\n"
            "print('DATA', list(apps.get_model('catalog', 'Item').objects.values_list('title', flat=True)))\n"
        )
        assert "REFUSED" not in output, output
        assert (
            "adopted catalog on database 'default': 0001_adopted recorded as applied; "
            "rows removed: 0001_initial, 0002_item_note"
        ) in output
        assert "ROWS ['0001_adopted']" in output
        assert "No migrations to apply." in output
        assert "DATA ['kept']" in output
        tables = re.search(r"TABLES (\[.*\])", output)
        assert tables is not None and not [t for t in eval(tables[1]) if REFERENCE.match(t)]
        assert sorted(host.history()) == ["runtime/catalog/migrations/0001_adopted.py"]
        assert "initial = True" in host.history()["runtime/catalog/migrations/0001_adopted.py"].decode()
    finally:
        host.close()


DIFFERENCES = [
    ("a missing column", ("    # extra", NOTE.replace("note", "memo")), "catalog_item.memo: missing"),
    (
        "an unexpected column",
        ("    code = models.CharField(max_length=20, unique=True)\n", ""),
        "catalog_item.code: unexpected",
    ),
    ("a size", ("max_length=40", "max_length=50"), "catalog_item.title: "),
    (
        "nullability",
        ("rank = models.PositiveIntegerField(default=0)", "rank = models.PositiveIntegerField(null=True)"),
        "catalog_item.rank: null_ok False, expected True",
    ),
    (
        "a foreign key target",
        ('owner = models.ForeignKey("catalog.Tag"', 'owner = models.ForeignKey("catalog.Item"'),
        "catalog_item.owner_id: foreign key catalog_tag.id",
    ),
    (
        "a unique column",
        ("title = models.CharField(max_length=40, db_index=True)", "title = models.CharField(max_length=40)"),
        "catalog_item: index (title) unexpected",
    ),
    (
        "a primary key",
        (
            "name = models.CharField(max_length=20)",
            "name = models.CharField(max_length=20, primary_key=True)",
        ),
        "catalog_tag: primary key (id), expected (name)",
    ),
    (
        "a missing table",
        (
            "class Item(",
            "class Box(Composable, concrete=True):\n"
            "    class Meta:\n        abstract = True\n\n\nclass Item(",
        ),
        "catalog_box: missing",
    ),
    (
        "an explicit name",
        ('name="catalog_item_rank_ix"', 'name="catalog_item_rank_iy"'),
        "'catalog_item_rank_iy'",
    ),
]


@pytest.mark.parametrize(
    "edit, line", [pytest.param(edit, line, id=name) for name, edit, line in DIFFERENCES]
)
def test_each_difference_refuses_and_writes_nothing(host: Host, edit: tuple[str, str], line: str) -> None:
    _migrated(host)
    host.forget_files()
    source = CATALOG.replace("    # extra", NOTE)
    assert edit[0] in source
    host.app("catalog", source.replace(*edit))
    host.compose()
    output = host.ok("adopt(verbosity=1)\nprint('ROWS', rows())\nprint('TABLES', tables())\n")
    assert (
        "REFUSED makemigrations --adopt: database 'default' differs from the migrations of catalog" in output
    )
    assert line in output, output
    assert "Nothing was written or recorded." in output
    assert "ROWS ['0001_initial', '0002_item_note']" in output
    assert host.history() == {}
    tables = re.search(r"TABLES (\[.*\])", output)
    assert tables is not None and not [t for t in eval(tables[1]) if REFERENCE.match(t)]


def test_differences_are_read_on_postgresql_too(tmp_path: Path) -> None:
    if _postgres() is None:
        pytest.skip("set DJANGO_COMPOSE_PROVISION_POSTGRES_ENV")
    host = Host(tmp_path, "postgresql")
    try:
        _migrated(host)
        host.forget_files()
        source = CATALOG.replace("    # extra", NOTE)
        host.app(
            "catalog",
            source.replace("max_digits=8", "max_digits=9").replace(
                'name="catalog_item_rank_ix"', 'name="catalog_item_rank_iy"'
            ),
        )
        host.compose()
        output = host.ok("adopt(verbosity=1)\nprint('ROWS', rows())\nprint('TABLES', tables())\n")
        assert "catalog_item.price: precision 8, expected 9" in output, output
        assert "index or constraint 'catalog_item_rank_iy' missing" in output
        assert "ROWS ['0001_initial', '0002_item_note']" in output
        tables = re.search(r"TABLES (\[.*\])", output)
        assert tables is not None and not [t for t in eval(tables[1]) if REFERENCE.match(t)]
    finally:
        host.close()


def test_an_interrupted_adoption_resumes(host: Host) -> None:
    _migrated(host)
    host.forget_files()
    # A hard stop after the file is written and before the rows are: no cleanup runs.
    result = host.run(
        "from unittest.mock import patch\n"
        "with patch.object(MigrationRecorder, 'record_applied', side_effect=lambda *a: os._exit(9)):\n"
        "    adopt(verbosity=1)\n"
    )
    assert result.returncode == 9
    assert sorted(host.history()) == ["runtime/catalog/migrations/0001_adopted.py"]
    output = host.ok("adopt(verbosity=1)\nprint('ROWS', rows())\n")
    assert "adopted catalog on database 'default': 0001_adopted recorded as applied" in output, output
    assert "ROWS ['0001_adopted']" in output


def _rename_rows(host: Host) -> None:
    host.ok(
        "with connection.cursor() as cursor:\n"
        "    cursor.execute(\"UPDATE django_migrations SET name = 'old_' || name WHERE app = 'catalog'\")\n"
    )


def test_files_without_a_matching_row_are_adopted_when_plain(host: Host) -> None:
    _migrated(host)
    _rename_rows(host)
    output = host.ok("adopt(verbosity=1)\nprint('ROWS', rows())\n")
    assert (
        "adopted catalog on database 'default': 0001_initial, 0002_item_note recorded as applied; "
        "rows removed: old_0001_initial, old_0002_item_note"
    ) in output, output
    assert "ROWS ['0001_initial', '0002_item_note']" in output


@pytest.mark.parametrize(
    "operation, name",
    [
        ("migrations.RunPython(migrations.RunPython.noop)", "RunPython"),
        ("migrations.RunSQL('SELECT 1')", "RunSQL"),
        ("IntendedRemoveField(model_name='item', name='note')", "IntendedRemoveField"),
    ],
)
def test_files_that_cannot_be_read_back_are_refused_by_name(host: Host, operation: str, name: str) -> None:
    _migrated(host)
    (host.root / "runtime" / "catalog" / "migrations" / "0003_by_hand.py").write_text(
        "from django.db import migrations\n"
        "from django_compose.operations import IntendedRemoveField\n\n\n"
        "class Migration(migrations.Migration):\n"
        "    dependencies = [('catalog', '0002_item_note')]\n"
        f"    operations = [{operation}]\n"
    )
    _rename_rows(host)
    output = host.ok("adopt(verbosity=1)\nprint('ROWS', rows())\n")
    assert (
        f"catalog.0003_by_hand: {name} cannot be read back from the database; migrate catalog by hand"
        in output
    )
    assert "ROWS ['old_0001_initial', 'old_0002_item_note']" in output


def test_a_squash_that_replaces_the_rows_matches_them(host: Host) -> None:
    _migrated(host)
    host.ok("call_command('squashmigrations', 'catalog', '0002', interactive=False, verbosity=0)\n")
    for name in ("0001_initial", "0002_item_note"):
        (host.root / "runtime" / "catalog" / "migrations" / f"{name}.py").unlink()
    output = host.ok(
        "adopt(verbosity=1)\nprint('ROWS', rows())\ncall_command('migrate', interactive=False)\n"
    )
    assert "adopted" not in output and "REFUSED" not in output, output
    assert "ROWS ['0001_initial', '0002_item_note']" in output
    assert "No migrations to apply." in output


def test_rows_no_file_holds_beside_ones_that_match_are_refused(host: Host) -> None:
    _migrated(host)
    host.ok("MigrationRecorder(connection).record_applied('catalog', '0009_gone')\n")
    output = host.ok("adopt(verbosity=1)\n")
    assert (
        "catalog: database 'default' records 0009_gone, which no migration file of it holds; "
        "restore those files, or remove those rows explicitly"
    ) in output, output


ROUTER = """\
class Router:
    def allow_migrate(self, db, app_label, **hints):
        return db == "default"
"""


@pytest.mark.parametrize("routed", [False, True])
def test_rows_on_an_unrouted_or_second_database_are_refused(host: Host, routed: bool) -> None:
    other = {"ENGINE": "django.db.backends.sqlite3", "NAME": str(host.root / "other")}
    host.extra_settings = f"DATABASES['other'] = {other!r}\n"
    if not routed:
        (host.root / "routing.py").write_text(ROUTER)
        host.extra_settings += "DATABASE_ROUTERS = ['routing.Router']\n"
    _migrated(host)
    host.forget_files()
    host.ok(
        "recorder = MigrationRecorder(connections['other'])\n"
        "recorder.ensure_schema()\n"
        "recorder.record_applied('catalog', '0001_initial')\n"
    )
    output = host.ok("adopt(verbosity=1)\n")
    if routed:
        assert (
            "catalog: databases 'default', 'other' all record its migrations; "
            "adopt it on one database at a time"
        ) in output, output
    else:
        assert (
            "catalog: database 'other' records its migrations, but the router sends it no model of it"
            in output
        )
    assert host.history() == {}


def test_a_database_that_cannot_roll_back_schema_changes_is_refused(host: Host) -> None:
    _migrated(host)
    host.forget_files()
    output = host.ok("connection.features.can_rollback_ddl = False\nadopt(verbosity=1)\n")
    assert "database 'default' cannot roll back schema changes" in output
    assert host.history() == {}


def test_dry_run_and_check_report_and_change_nothing(host: Host) -> None:
    _migrated(host)
    host.forget_files()
    output = host.ok("adopt(dry_run=True, verbosity=1)\nprint('ROWS', rows())\n")
    assert "would adopt catalog on database 'default': 0001_adopted recorded as applied" in output
    assert "0001_initial.py" not in output and "Migrations for" not in output, output
    assert "ROWS ['0001_initial', '0002_item_note']" in output
    assert host.history() == {}
    result = host.run("adopt(check_changes=True, verbosity=1)\n")
    assert result.returncode == 1, result.stdout + result.stderr
    assert host.history() == {}


def test_a_label_without_managed_models_keeps_its_rows(host: Host) -> None:
    host.app(
        "catalog",
        "from django.db import models\nfrom django_compose.models import Composable\n\n\n"
        "class View(Composable, concrete=True):\n"
        "    class Meta:\n        abstract = True\n        managed = False\n",
    )
    host.compose("catalog")
    host.ok(
        "MigrationRecorder(connection).ensure_schema()\n"
        "MigrationRecorder(connection).record_applied('catalog', '0001_initial')\n"
    )
    output = host.ok("adopt(verbosity=1)\nprint('ROWS', rows())\n")
    assert "adopted" not in output and "REFUSED" not in output, output
    assert "ROWS ['0001_initial']" in output


def test_a_fresh_host_writes_every_initial_once_and_deterministically(tmp_path: Path) -> None:
    written = []
    for name in ("one", "two"):
        root = tmp_path / name
        root.mkdir()
        host = Host(root)
        host.app("catalog", CATALOG)
        host.app("extras", EXTRAS)
        host.compose("catalog", "extras")
        host.ok(
            "adopt(include_header=False, verbosity=0)\n"
            "call_command('migrate', interactive=False, verbosity=0)\n"
            "call_command('check_migrations')\nadopt(verbosity=1)\n"
        )
        written.append(host.history())
    assert written[0] == written[1]
    assert sorted(written[0]) == ["runtime/catalog/migrations/0001_initial.py"]
    assert "shelf_mark" in written[0]["runtime/catalog/migrations/0001_initial.py"].decode()
    assert not [name for name in written[0] if "auto_" in name]
    assert b"Generated by Django" not in written[0]["runtime/catalog/migrations/0001_initial.py"]


def test_a_new_app_an_extending_app_and_an_edit_are_all_written(host: Host) -> None:
    _migrated(host)
    host.app("extras", EXTRAS)
    host.app("shelf", SHELF)
    host.app("catalog", CATALOG.replace("    # extra", NOTE + "\n    memo = models.TextField(default='')"))
    host.compose("catalog", "extras", "shelf")
    output = host.ok(
        "adopt(verbosity=1)\ncall_command('migrate', interactive=False, verbosity=0)\n"
        "call_command('check_migrations')\n"
    )
    assert "REFUSED" not in output, output
    history = host.history()
    assert "runtime/shelf/migrations/0001_initial.py" in history
    third = next(
        text for path, text in history.items() if path.startswith("runtime/catalog/migrations/0003_")
    )
    assert b"shelf_mark" in third and b"memo" in third


def test_a_drop_of_stored_data_is_still_refused(host: Host) -> None:
    _migrated(host)
    host.ok("from django.apps import apps\napps.get_model('catalog', 'Item').objects.update(note='kept')\n")
    host.app("catalog", CATALOG)
    host.compose()
    output = host.ok("adopt(verbosity=1)\n")
    assert "REFUSED" in output and "holds data" in output, output
    assert sorted(host.history()) == [
        "runtime/catalog/migrations/0001_initial.py",
        "runtime/catalog/migrations/0002_item_note.py",
    ]


def test_switched_off_and_history_only_labels_are_left_alone(host: Host) -> None:
    host.app("shelf", SHELF)
    _migrated(host)
    host.compose("catalog", "shelf")
    host.ok("adopt(verbosity=0)\ncall_command('migrate', interactive=False, verbosity=0)\n")
    shelf = {path: text for path, text in host.history().items() if "/shelf/" in path}
    assert shelf
    # Deselected, shelf keeps its history as a history-only label; files gone, it is not adopted.
    host.compose("catalog")
    host.forget_files("shelf")
    output = host.ok("adopt(verbosity=1)\nprint('ROWS', rows('shelf'))\n")
    assert "adopted" not in output and "REFUSED" not in output, output
    assert "ROWS ['0001_initial']" in output
    # Switched off, no file is written for it.
    host.extra_settings = "MIGRATION_MODULES = {'catalog': None}\n"
    host.compose()
    before = host.history()
    host.ok("adopt(verbosity=0)\n")
    assert host.history() == before


def test_partial_runs_are_completed_by_the_next_run(host: Host) -> None:
    _migrated(host)
    host.app("extras", EXTRAS)
    host.compose("catalog", "extras")
    host.ok("adopt(verbosity=0)\n")
    authored = [path for path in host.history() if "/0003_" in path]
    assert len(authored) == 1
    # Deselected before provision: the next run writes the removal of the unapplied addition.
    host.compose("catalog")
    host.ok(
        "adopt(verbosity=0)\ncall_command('migrate', interactive=False, verbosity=0)\n"
        "call_command('check_migrations')\n"
    )
    assert [path for path in host.history() if "/0004_" in path]
    # A file removed before provision is written again by the next run.
    host.app("catalog", CATALOG.replace("    # extra", NOTE + "\n    memo = models.TextField(default='')"))
    host.compose()
    host.ok("adopt(verbosity=0)\n")
    fifth = [path for path in host.history() if "/0005_" in path]
    (host.root / fifth[0]).unlink()
    host.ok(
        "adopt(verbosity=0)\ncall_command('migrate', interactive=False, verbosity=0)\n"
        "call_command('check_migrations')\n"
    )
    assert [path for path in host.history() if "/0005_" in path] == fifth


@pytest.mark.parametrize("flag", ["empty", "merge", "update"])
def test_adopt_refuses_options_that_author_by_hand(host: Host, flag: str) -> None:
    host.app("catalog", CATALOG)
    host.compose("catalog")
    output = host.ok(f"adopt('catalog', {flag}=True, verbosity=0)\n")
    assert f"REFUSED --adopt cannot be combined with --{flag}" in output


def test_wait_db_waits_for_every_database_and_names_the_one_that_never_answers(host: Host) -> None:
    host.app("catalog", CATALOG)
    host.compose("catalog")
    assert "REFUSED" not in host.ok("make('catalog', wait_db=2, dry_run=True, verbosity=0)\n")
    host.extra_settings = (
        "DATABASES['other'] = {'ENGINE': 'django.db.backends.sqlite3', 'NAME': '/nonexistent/dir/db'}\n"
    )
    host.compose()
    output = host.ok("make('catalog', wait_db=2, dry_run=True, verbosity=0)\n")
    assert "waiting for database 'other' (1/2)..." in output
    assert "REFUSED database 'other' did not accept connections within 2s" in output


def test_a_table_the_database_cannot_create_is_a_refusal_naming_the_error(host: Host) -> None:
    _migrated(host)
    host.forget_files()
    output = host.ok(
        "from unittest.mock import patch\n"
        "from django.db import DatabaseError\n"
        "from django.db.backends.sqlite3.schema import DatabaseSchemaEditor\n"
        "error = DatabaseError('type \"vector\" does not exist')\n"
        "with patch.object(DatabaseSchemaEditor, 'create_model', side_effect=error):\n"
        "    adopt(verbosity=1)\n"
        "print('ROWS', rows())\nprint('TABLES', tables())\n"
    )
    assert (
        "cannot create the tables of catalog to compare them on database 'default': "
        'type "vector" does not exist. Nothing was written or recorded.'
    ) in output, output
    assert "ROWS ['0001_initial', '0002_item_note']" in output
    assert host.history() == {}


def _shelved(host: Host) -> None:
    """The migrated catalog, and a shelf app whose history depends on it."""
    _migrated(host)
    host.app("shelf", SHELF)
    host.compose("catalog", "shelf")
    host.ok(
        "make('shelf', interactive=False, verbosity=0)\n"
        "call_command('migrate', interactive=False, verbosity=0)\n"
    )


BITS = """

class Bits(models.Field):
    def __init__(self, *args, length=3, **kwargs):
        self.length = length
        super().__init__(*args, **kwargs)

    def deconstruct(self):
        name, path, args, kwargs = super().deconstruct()
        return name, path, args, {**kwargs, "length": self.length}

    def db_type(self, connection):
        return f"bit({self.length})"


class Tag("""
POSTGRESQL_CATALOG = (
    CATALOG.replace("\n\nclass Tag(", BITS, 1)
    .replace(
        "from django.db import models\n",
        "from django.db import models\nfrom django.db.models.functions import Lower\n",
    )
    .replace("    # extra", "    flags = Bits(length=3, null=True)\n    # extra")
    .replace(
        '        indexes = [models.Index(fields=["rank"], name="catalog_item_rank_ix")]',
        "        indexes = [\n"
        '            models.Index(fields=["rank"], name="catalog_item_rank_ix"),\n'
        "            models.Index(\n"
        '                fields=["code"], name="catalog_item_code_ops", opclasses=["varchar_pattern_ops"]\n'
        "            ),\n"
        '            models.Index(Lower("title"), name="catalog_item_title_lower"),\n'
        "        ]",
    )
)
DEFINITIONS = [
    (
        "a type modifier",
        ("Bits(length=3", "Bits(length=4"),
        "catalog_item.flags: type bit(3), expected bit(4)",
    ),
    ("an opclass", (', opclasses=["varchar_pattern_ops"]', ""), "(code varchar_pattern_ops) unexpected"),
    ("an expression", ('Lower("title")', 'Lower("code")'), "(lower((code)::text)) missing"),
    (
        "an include",
        ('name="catalog_item_rank_ix")', 'name="catalog_item_rank_ix", include=["title"])'),
        "(rank) INCLUDE (title) missing",
    ),
    ("a check condition", ("rank__lt=1000", "rank__lt=2000"), "CHECK ((rank < 2000)) missing"),
    (
        "a partial condition",
        ("condition=models.Q(rank__gt=0)", "condition=models.Q(rank__gt=1)"),
        "WHERE (rank > 1) missing",
    ),
]


@pytest.mark.parametrize(
    "edit, line", [pytest.param(edit, line, id=name) for name, edit, line in DEFINITIONS]
)
def test_postgresql_compares_types_and_definitions_introspection_lacks(
    tmp_path: Path, edit: tuple[str, str], line: str
) -> None:
    if _postgres() is None:
        pytest.skip("set DJANGO_COMPOSE_PROVISION_POSTGRES_ENV")
    host = Host(tmp_path, "postgresql")
    try:
        _migrated(host, POSTGRESQL_CATALOG)
        host.forget_files()
        source = POSTGRESQL_CATALOG.replace("    # extra", NOTE)
        assert edit[0] in source
        host.app("catalog", source.replace(*edit))
        host.compose()
        output = host.ok("adopt(verbosity=1)\nprint('ROWS', rows())\nprint('TABLES', tables())\n")
        assert "differs from the migrations of catalog" in output, output
        assert line in output, output
        assert "ROWS ['0001_initial', '0002_item_note']" in output
        tables = re.search(r"TABLES (\[.*\])", output)
        assert tables is not None and not [t for t in eval(tables[1]) if REFERENCE.match(t)]
    finally:
        host.close()


NOTES = """\
from django.db import models
from django_compose.models import Composable


class Memo(Composable, concrete=True):
    text = models.CharField(max_length=10)

    class Meta:
        abstract = True
"""


def test_candidates_on_two_databases_are_refused(host: Host) -> None:
    other = {"ENGINE": "django.db.backends.sqlite3", "NAME": str(host.root / "other")}
    host.extra_settings = f"DATABASES['other'] = {other!r}\n"
    host.app("catalog", CATALOG)
    host.app("notes", NOTES)
    host.compose("catalog", "notes")
    host.ok(
        "make(interactive=False, verbosity=0)\n"
        "for alias in ('default', 'other'):\n"
        "    call_command('migrate', database=alias, interactive=False, verbosity=0)\n"
        "for alias, label in (('default', 'notes'), ('other', 'catalog')):\n"
        "    recorder = MigrationRecorder(connections[alias])\n"
        "    for name in rows(label, alias):\n"
        "        recorder.record_unapplied(label, name)\n"
    )
    host.forget_files("catalog")
    host.forget_files("notes")
    output = host.ok("adopt(verbosity=1)\n")
    assert "databases 'default', 'other' each need adopting; adopt one database at a time" in output, output
    assert host.history() == {}


def test_an_open_transaction_is_refused(host: Host) -> None:
    _migrated(host)
    host.forget_files()
    output = host.ok(
        "from django.db import transaction\nwith transaction.atomic():\n    adopt(verbosity=1)\n"
    )
    assert "REFUSED makemigrations --adopt: requires an independent autocommit connection" in output, output
    assert host.history() == {}


PINS = """\
from django.db import models
from django_compose.models import Composable


class Pin(Composable, concrete=True):
    text = models.CharField(max_length=10)

    class Meta:
        abstract = True


class ItemPin(Composable, extends="catalog.Item"):
    pin = models.ForeignKey("pins.Pin", null=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        abstract = True
"""


def test_an_initial_needing_an_extending_apps_migration_names_that_app(host: Host) -> None:
    _migrated(host)
    host.forget_files()
    host.app("pins", PINS)
    host.compose("catalog", "pins")
    output = host.ok("adopt(verbosity=1)\nprint('ROWS', rows())\n")
    assert (
        "pins extends models of catalog, whose database has no storage for what it adds yet: "
        "take pins out of the composition, run again so that they are adopted, then add it back"
    ) in output, output
    assert "ROWS ['0001_initial', '0002_item_note']" in output
    assert host.history() == {}


def test_an_initial_needing_another_labels_unwritten_change_names_it(host: Host) -> None:
    _shelved(host)
    host.forget_files("shelf")
    box = "class Box(Composable, concrete=True):\n    class Meta:\n        abstract = True\n\n\nclass Item("
    host.app("catalog", CATALOG.replace("    # extra", NOTE).replace("class Item(", box))
    host.app("shelf", SHELF.replace('"catalog.Item"', '"catalog.Box"'))
    host.compose()
    output = host.ok("adopt(verbosity=1)\n")
    assert (
        "the initial migrations of shelf also need unwritten changes to catalog: write and apply those first"
    ) in output, output


def test_a_held_table_lock_times_out_and_leaves_no_reference(tmp_path: Path) -> None:
    if _postgres() is None:
        pytest.skip("set DJANGO_COMPOSE_PROVISION_POSTGRES_ENV")
    import psycopg

    host = Host(tmp_path, "postgresql")
    try:
        _shelved(host)
        host.forget_files("shelf")
        with psycopg.connect(host.url, options=f"-c search_path={host.schema}") as holder:
            holder.execute("LOCK TABLE catalog_item IN ACCESS EXCLUSIVE MODE")
            run = subprocess.Popen(
                [sys.executable, "-c", PRELUDE + "adopt('shelf', verbosity=1)\n"],
                cwd=host.root,
                env=host.environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                output, _ = run.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                holder.rollback()
                output, _ = run.communicate(timeout=60)
                raise AssertionError("adoption waited for the lock: " + output) from None
        assert "cannot create the tables of shelf to compare them" in output, output
        assert "lock timeout" in output
        output = host.ok("print('ROWS', rows('shelf'))\nprint('TABLES', tables())\n")
        assert "ROWS ['0001_initial']" in output
        tables = re.search(r"TABLES (\[.*\])", output)
        assert tables is not None and not [t for t in eval(tables[1]) if REFERENCE.match(t)]
    finally:
        host.close()


def test_explicit_labels_outside_the_history_are_not_adopted(host: Host) -> None:
    # A native app keeps its history in its own package, outside the project's history labels.
    host.app(
        "legacy",
        "from django.db import models\n\n\nclass Old(models.Model):\n    name = models.TextField()\n",
    )
    (host.root / "legacy" / "migrations").mkdir()
    (host.root / "legacy" / "migrations" / "__init__.py").write_text("")
    host.app("catalog", CATALOG)
    host.compose("catalog", "legacy")
    host.ok("make(interactive=False, verbosity=0)\ncall_command('migrate', interactive=False, verbosity=0)\n")
    (host.root / "legacy" / "migrations" / "0001_initial.py").unlink()
    output = host.ok("adopt('catalog', 'legacy', verbosity=1)\n")
    assert "adopted" not in output and "REFUSED" not in output, output
    assert not (host.root / "legacy" / "migrations" / "0001_adopted.py").exists()
    assert (host.root / "legacy" / "migrations" / "0001_initial.py").exists()


def test_a_schema_qualified_table_is_refused(host: Host) -> None:
    host.app(
        "boxes",
        "from django.db import models\nfrom django_compose.models import Composable\n\n\n"
        "class Box(Composable, concrete=True):\n"
        '    class Meta:\n        abstract = True\n        db_table = \'"main"."boxes_box"\'\n',
    )
    host.compose("boxes")
    host.ok(
        "recorder = MigrationRecorder(connection)\nrecorder.ensure_schema()\n"
        "recorder.record_applied('boxes', '0001_initial')\n"
    )
    output = host.ok("adopt(verbosity=1)\n")
    assert (
        'boxes.Box names its table with a schema, \'"main"."boxes_box"\'; migrate boxes by hand'
    ) in output, output
    assert host.history() == {}


def test_a_candidate_whose_dependency_is_unapplied_is_refused_with_its_rows_intact(host: Host) -> None:
    _shelved(host)
    host.app("catalog", CATALOG.replace("    # extra", NOTE + "\n    memo = models.TextField(default='')"))
    host.compose()
    host.ok("make('catalog', interactive=False, verbosity=0)\n")
    third = next(path for path in host.history() if "/catalog/migrations/0003_" in path)
    shelf = host.root / "runtime" / "shelf" / "migrations" / "0001_initial.py"
    shelf.write_text(shelf.read_text().replace("0002_item_note", Path(third).stem))
    host.ok(
        "with connection.cursor() as cursor:\n"
        "    cursor.execute(\"UPDATE django_migrations SET name = 'old_' || name WHERE app = 'shelf'\")\n"
    )
    output = host.ok("adopt('shelf', verbosity=1)\nprint('ROWS', rows('shelf'))\n")
    assert (
        f"REFUSED makemigrations --adopt: Migration shelf.0001_initial is applied before its dependency "
        f"catalog.{Path(third).stem}"
    ) in output, output
    assert "Nothing was written or recorded." in output
    assert "ROWS ['old_0001_initial']" in output


def test_adopt_never_prompts(host: Host) -> None:
    _migrated(host)
    host.app("catalog", CATALOG.replace("    # extra", NOTE + "\n    stock = models.IntegerField()"))
    host.compose()
    result = host.run("adopt(verbosity=1)\n")
    assert result.returncode == 3, result.stdout + result.stderr
    assert (
        "Field 'stock' on model 'item' not migrated: it is impossible to add a non-nullable field"
    ) in result.stdout + result.stderr


def test_a_concurrent_run_is_refused_on_postgresql(tmp_path: Path) -> None:
    if _postgres() is None:
        pytest.skip("set DJANGO_COMPOSE_PROVISION_POSTGRES_ENV")
    import psycopg

    from django_compose.provision import PROVISION_LOCK

    host = Host(tmp_path, "postgresql")
    try:
        _migrated(host)
        host.forget_files()
        with psycopg.connect(host.url, autocommit=True) as holder:
            holder.execute("SELECT pg_advisory_lock(%s)", (PROVISION_LOCK,))
            output = host.ok("adopt(verbosity=1)\nprint('ROWS', rows())\n")
        assert (
            "database 'default' is busy: provision or makemigrations --adopt is running on it; "
            "run again once it has finished"
        ) in output, output
        assert "ROWS ['0001_initial', '0002_item_note']" in output
        assert host.history() == {}
    finally:
        host.close()


def test_a_file_another_run_wrote_first_is_a_refusal_and_is_kept(host: Host) -> None:
    _migrated(host)
    host.forget_files()
    output = host.ok(
        "from pathlib import Path\n"
        "from unittest.mock import patch\n"
        "from django_compose import migrations\n"
        "write = migrations.atomic_write\n"
        "def racing(path, content, **options):\n"
        "    if Path(path).name == '0001_adopted.py':\n"
        "        write(path, b'# the other run', **options)\n"
        "    write(path, content, **options)\n"
        "with patch.object(migrations, 'atomic_write', racing):\n"
        "    adopt(verbosity=1)\n"
        "print('ROWS', rows())\n"
    )
    assert "0001_adopted.py was written by another run first; run again." in output, output
    assert "ROWS ['0001_initial', '0002_item_note']" in output
    assert host.history() == {"runtime/catalog/migrations/0001_adopted.py": b"# the other run"}


def test_lost_files_a_dependent_still_needs_are_a_named_refusal(host: Host) -> None:
    _shelved(host)
    host.forget_files("catalog")
    output = host.ok("adopt(verbosity=1)\n")
    assert (
        "The migration files of catalog are gone while shelf still depends on them: restore the files "
        "of catalog, or remove those of shelf too so that both are adopted."
    ) in output, output
    host.forget_files("shelf")
    output = host.ok("adopt(verbosity=1)\nprint('ROWS', rows(), rows('shelf'))\n")
    assert (
        "adopted catalog on database 'default'" in output and "adopted shelf on database 'default'" in output
    )
    assert "ROWS ['0001_adopted'] ['0001_adopted']" in output, output


def test_two_aliases_on_one_database_adopt_and_author_once(tmp_path: Path, backend: str) -> None:
    host = Host(tmp_path, backend)
    try:
        # A mirror alias names the same database: one lock, one set of rows, one adoption.
        host.extra_settings = "DATABASES['mirror'] = dict(DATABASES['default'])\n"
        _migrated(host)
        host.forget_files()
        host.app("notes", NOTES)
        host.compose("catalog", "notes")
        output = host.ok("adopt(verbosity=1)\nprint('ROWS', rows())\n")
        assert "REFUSED" not in output, output
        assert "adopted catalog on database 'default': 0001_adopted recorded as applied" in output
        assert "ROWS ['0001_adopted']" in output
        assert "runtime/notes/migrations/0001_initial.py" in host.history()
    finally:
        host.close()


def test_a_database_another_run_holds_locked_is_a_clean_refusal(host: Host) -> None:
    import sqlite3

    _migrated(host)
    host.forget_files()
    holder = sqlite3.connect(host.root / "db", isolation_level=None)
    try:
        holder.execute("BEGIN IMMEDIATE")
        result = host.run("adopt(verbosity=1)\nprint('ROWS', rows())\n")
    finally:
        holder.close()
    assert result.returncode == 0 and "Traceback" not in result.stderr, result.stdout + result.stderr
    assert (
        "cannot create the tables of catalog to compare them on database 'default': database is locked"
        in (result.stdout)
    )
    assert host.history() == {}


def test_a_lock_met_while_recording_is_a_clean_refusal(host: Host) -> None:
    _migrated(host)
    host.forget_files()
    output = host.ok(
        "from unittest.mock import patch\n"
        "from django.db import OperationalError\n"
        "locked = OperationalError('database is locked')\n"
        "with patch.object(MigrationRecorder, 'record_unapplied', side_effect=locked):\n"
        "    adopt(verbosity=1)\n"
        "print('ROWS', rows())\n"
    )
    assert (
        "cannot record the adoption on database 'default': database is locked; run again. "
        "Nothing was written or recorded."
    ) in output, output
    assert "ROWS ['0001_initial', '0002_item_note']" in output
    assert host.history() == {}


SPLIT_ROUTER = """\
class Router:
    def allow_migrate(self, db, app_label, **hints):
        return {"catalog": "default", "notes": "mirror"}.get(app_label, db) == db
"""


def test_labels_routed_to_two_aliases_of_one_database_are_adopted_together(host: Host) -> None:
    (host.root / "routing.py").write_text(SPLIT_ROUTER)
    host.extra_settings = (
        "DATABASES['mirror'] = dict(DATABASES['default'])\nDATABASE_ROUTERS = ['routing.Router']\n"
    )
    host.app("catalog", CATALOG)
    host.app("notes", NOTES)
    host.compose("catalog", "notes")
    host.ok(
        "make(interactive=False, verbosity=0)\n"
        "# One database: each label is migrated through the alias it is routed to.\n"
        "for label, alias in (('catalog', 'default'), ('notes', 'mirror')):\n"
        "    call_command('migrate', label, database=alias, interactive=False, verbosity=0)\n"
    )
    host.forget_files("catalog")
    host.forget_files("notes")
    output = host.ok("adopt(verbosity=1)\nprint('ROWS', rows(), rows('notes'))\n")
    assert "REFUSED" not in output, output
    assert (
        "adopted catalog on database 'default'" in output and "adopted notes on database 'default'" in output
    )
    assert "ROWS ['0001_adopted'] ['0001_adopted']" in output
