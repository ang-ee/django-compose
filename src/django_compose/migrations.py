"""Native migration state, retained history and the drop guard."""

from __future__ import annotations

import copy
import importlib
import importlib.util
import re
import stat
import string
import sys
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from enum import Enum
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple, cast

from django.apps import apps as global_apps
from django.apps.registry import Apps
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.management.base import CommandError
from django.db import DEFAULT_DB_ALIAS, DatabaseError, connections, router, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.backends.utils import names_digest, split_identifier
from django.db.migrations import Migration
from django.db.migrations.autodetector import MigrationAutodetector
from django.db.migrations.exceptions import InconsistentMigrationHistory, NodeNotFoundError
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.graph import MigrationGraph
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.operations import fields as field_operations
from django.db.migrations.operations import models as model_operations
from django.db.migrations.operations.base import Operation
from django.db.migrations.operations.fields import AddField, AlterField, RemoveField, RenameField
from django.db.migrations.operations.models import AlterModelTable, CreateModel, DeleteModel, RenameModel
from django.db.migrations.operations.special import RunPython, RunSQL, SeparateDatabaseAndState
from django.db.migrations.questioner import MigrationQuestioner
from django.db.migrations.recorder import MigrationRecorder
from django.db.migrations.state import ProjectState
from django.db.migrations.utils import field_is_referenced, get_references
from django.db.migrations.writer import MigrationWriter
from django.db.models import QuerySet
from django.db.models.expressions import DatabaseDefault
from django.utils.module_loading import module_dir

from django_compose.artifacts import atomic_write, receipt_lock, update_receipt
from django_compose.declarations import MigrationPolicy, resolve_integrations
from django_compose.management import require_serving_mode as require_serving_mode
from django_compose.migration_imports import HistoricalImport as HistoricalImport
from django_compose.migration_imports import historical_imports as historical_imports
from django_compose.operations import IntendedDeleteModel, IntendedRemoveField
from django_compose.provision import ProvisionRecorder, database_identity
from django_compose.serving import Receipt, read_receipt, verified_receipt
from django_compose.sources import SourceResolver


def _build_record() -> Receipt | None:
    """The build record this process acts on, or ``None`` without a composition.

    A serving process acts on the record its startup verified. The build phase,
    which retains no startup verification, reads the record it is checking.
    """
    try:
        return verified_receipt()
    except ImproperlyConfigured:
        output = getattr(settings, "COMPOSE_OUTPUT_DIR", None)
        return None if output is None else read_receipt(Path(output))


def history_only_labels() -> frozenset[str]:
    """Receipt-retained labels absent from the frozen selected source apps.

    A live app may legitimately have no models module. Native apps without a
    composition snapshot have no compiler-declared history-only membership.
    """
    snap = getattr(settings, "COMPOSE_SNAPSHOT", None)
    if snap is None:
        return frozenset()
    receipt = _build_record()
    if receipt is None:
        return frozenset()
    active = {entry.label for entry in snap.entries}
    return frozenset(receipt.HISTORY_LABELS) - active - frozenset(receipt.RETIRED_LABELS)


def _preserve_history(
    before: ProjectState, after: ProjectState, purge: frozenset[str] = frozenset()
) -> ProjectState:
    retained = history_only_labels() - purge
    for key, model in before.models.items():
        if key[0] in retained:
            after.models[key] = model.clone()
    return after


def effective_states(
    loader: MigrationLoader, registry: Apps, *, purge: frozenset[str] = frozenset()
) -> tuple[ProjectState, ProjectState]:
    """Compare active models while retaining disabled labels' historical state.

    Receipt retention and frozen source selection identify history-only labels.
    Only explicit purge compares their durable history with an empty target state.
    """
    before = loader.project_state()
    after = _preserve_history(before, ProjectState.from_apps(registry), purge)
    return before, after


def _directory(label: str, *, missing: bool = False) -> Path:
    package, _ = MigrationLoader.migrations_module(label)
    if package is None:
        raise ImproperlyConfigured(f"Migrations are disabled for app {label!r}")
    try:
        module = importlib.import_module(package)
        if not hasattr(module, "__path__"):
            raise ValueError("Migrations must be a Python package")
        return Path(module_dir(module)).resolve()
    except ModuleNotFoundError as error:
        if (
            not missing
            or error.name is None
            or not (package == error.name or package.startswith(error.name + "."))
        ):
            raise ImproperlyConfigured(f"Migration package {package!r} must be importable") from error
        parent, _, name = package.rpartition(".")
        config = global_apps.get_app_config(label)
        if parent == config.name:
            return (Path(config.path) / name).resolve()
        try:
            parent_module = importlib.import_module(parent)
            if not hasattr(parent_module, "__path__"):
                raise ValueError("Migration parent must be a Python package")
            return (Path(module_dir(parent_module)) / name).resolve()
        except (ImportError, ValueError) as parent_error:
            raise ImproperlyConfigured(
                f"Initialize importable migration parent package {parent!r}"
            ) from parent_error
    except (ImportError, ValueError) as error:
        raise ImproperlyConfigured(f"Migration package {package!r} must be an importable package") from error


def history_labels() -> tuple[str, ...]:
    """Read the compiler receipt without invoking composition."""
    receipt = _build_record()
    if receipt is None:
        raise CommandError("Migration authoring requires a receipt; run compose first")
    return tuple(receipt.HISTORY_LABELS)


def authoring_labels() -> tuple[str, ...]:
    """The history labels a host authors and adopts, sorted.

    The build record's history labels, less the history-only labels of deselected apps,
    whose history is retained as it is, and less the labels whose ``MIGRATION_MODULES``
    entry is ``None``, for which Django keeps no history.
    """
    return tuple(
        label
        for label in sorted(set(history_labels()) - history_only_labels())
        if MigrationLoader.migrations_module(label)[0] is not None
    )


def _own(operation: Operation) -> Operation:
    """A copy of ``operation`` for a state this package progresses itself, or ``operation``
    itself where it leaves the state as it is; see ``_leaves_state``.

    Django's ``ProjectState.rename_field`` rewrites in place the fields that reference a
    renamed field, and every loader's migrations share their modules' operations, which
    native ``migrate`` may apply later in the same process. An operation that changes no
    state puts nothing into one. Copying runs the history's own code, which may raise
    anything.
    """
    return operation if _leaves_state(operation) else copy.deepcopy(operation)


def _own_fields(state: ProjectState) -> ProjectState:
    """Give ``state`` field objects of its own; see ``_own``. ``ModelState.clone`` shares them."""
    for model_state in state.models.values():
        model_state.fields = {name: copy.deepcopy(field) for name, field in model_state.fields.items()}
    return state


def check_native_history(apps: Apps, *, labels: Iterable[str]) -> None:
    """Require model-clean native history without database access.

    Compose check calls this after population, and ``provision`` before it migrates in
    the same process, so the history's state is built from operations of its own.
    Disabled native migration mappings remain authoritative, and tombstones retain
    historical state.
    """
    enabled = {label for label in labels if MigrationLoader.migrations_module(label)[0] is not None}
    if not enabled:
        return
    loader = MigrationLoader(None, ignore_no_migrations=True)
    for migration in loader.graph.nodes.values():
        owned = []
        for operation in migration.operations:
            try:
                owned.append(_own(operation))
            except Exception:
                # An operation that cannot be copied stays shared, as Django shares it.
                owned.append(operation)
        migration.operations = owned
    before, after = effective_states(loader, apps)
    changes = MigrationAutodetector(before, after).changes(
        graph=loader.graph,
        trim_to_apps=enabled,
        convert_apps=enabled,
    )
    if changes:
        operations = ", ".join(
            f"{label}: {operation.__class__.__name__}"
            for label, migrations in sorted(changes.items())
            for migration in migrations
            for operation in migration.operations
        )
        raise RuntimeError(f"native migration history does not match composed models: {operations}")


_ASCII_LOWER: Final = str.maketrans(string.ascii_uppercase, string.ascii_lowercase)


def _name_key(connection: BaseDatabaseWrapper, *, column: bool = False) -> Callable[[str], str]:
    """How the backend tells two spellings of a table name, or of a column name, apart.

    Where ``quote_name`` folds case, as Oracle's upper-cases every name, a name is the
    object Django quotes it as. SQLite folds the case of ASCII letters only, and so do
    names here on SQLite and on MySQL, where it ignores case, though a MySQL server may
    fold other letters too: table names where Django's ``ignores_table_name_case`` says
    so, and column names whatever that setting. Elsewhere spellings compare exactly.
    """
    quote = connection.ops.quote_name
    if quote("a") == quote("A"):
        return quote
    if connection.vendor in {"sqlite", "mysql"} if column else connection.features.ignores_table_name_case:
        return lambda name: name.translate(_ASCII_LOWER)
    return str


def _storage_identifier(connection: BaseDatabaseWrapper, identifier: str) -> tuple[str, str]:
    """Interpret only native Django's simple or double-quoted identifiers.

    split_identifier() is not a SQL parser. Reject spellings it cannot represent
    faithfully rather than silently turn quoted storage into an absent object.
    """
    namespace, name = split_identifier(identifier)
    convert = connection.introspection.identifier_converter
    limit = connection.ops.max_name_length()
    if (
        not name
        or (limit is not None and max(len(namespace.encode()), len(name.encode())) > limit)
        or '"' in namespace + name
        or identifier.startswith(("`", "["))
        or (namespace and connection.vendor != "postgresql")
        or (
            identifier != name
            and convert(connection.ops.quote_name(identifier)) != convert(connection.ops.quote_name(name))
            and not (namespace and identifier == f'"{namespace}"."{name}"')
        )
    ):
        raise ImproperlyConfigured(
            f"cannot resolve storage identifier {identifier!r} on {connection.alias!r}: "
            "unsupported identifier syntax, length or namespace"
        )
    return convert(namespace), convert(name)


def _storage_identity(connection: BaseDatabaseWrapper, table: str, cursor: Any) -> tuple[str, str] | None:
    """Resolve physical storage through the backend's native catalog semantics."""
    namespace, name = _storage_identifier(connection, table)
    if connection.vendor == "postgresql":
        cursor.execute(
            "SELECT n.nspname, c.relname FROM pg_catalog.pg_class c "
            "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
            "WHERE c.oid = pg_catalog.to_regclass(%s)",
            [connection.ops.quote_name(table)],
        )
        row = cursor.fetchone()
        return (row[0], row[1]) if row else None
    if connection.vendor == "sqlite":
        # SQLite resolves temp before main, and identifiers with native NOCASE.
        # Do not substitute Python's broader Unicode case folding for that rule.
        cursor.execute("PRAGMA database_list")
        if any(row[1] not in {"main", "temp"} for row in cursor.fetchall()):
            raise ImproperlyConfigured("cannot resolve storage across attached SQLite database namespaces")
        cursor.execute(
            "SELECT 'temp', name, 0 FROM sqlite_temp_master WHERE name = %s COLLATE NOCASE "
            "UNION ALL SELECT 'main', name, 1 FROM sqlite_master WHERE name = %s COLLATE NOCASE "
            "ORDER BY 3 LIMIT 1",
            [name, name],
        )
        row = cursor.fetchone()
        return (row[0], row[1]) if row else None
    # A name no table matches, even in another case, is absent.
    convert, key = connection.introspection.identifier_converter, _name_key(connection)
    tables = {key(convert(item)) for item in connection.introspection.table_names(cursor)}
    return (namespace, key(name)) if key(name) in tables else None


def _model_storage(model: Any, *, removed_field: str | None = None) -> Iterator[Any]:
    """Tables a native model deletion or implicit M2M field removal drops, and its creation adds."""
    # Django intentionally creates no implicit through classes for swapped models.
    if model._meta.swapped:
        return
    if removed_field is None:
        yield model
        fields = model._meta.local_many_to_many
    else:
        field = model._meta.get_field(removed_field)
        fields = (field,) if field.many_to_many else ()
    for field in fields:
        through = field.remote_field.through
        if through._meta.auto_created:
            yield through


def _native(operation: Operation) -> bool:
    """Whether Django's own model or field operation applies ``operation`` to the database.

    A subclass that replaces ``database_forwards`` runs custom database code.
    """
    forwards = type(operation).database_forwards
    return any(
        vars(owner).get("database_forwards") is forwards
        and any(
            getattr(module, owner.__name__, None) is owner for module in (model_operations, field_operations)
        )
        for owner in type(operation).__mro__
        if owner is not Operation
    )


def _removal(operation: Operation) -> tuple[str, str | None] | None:
    """The model and field a native removal drops; a deleted model drops no single field."""
    if isinstance(operation, RemoveField):
        return operation.model_name, operation.name
    if isinstance(operation, DeleteModel):
        return operation.name, None
    return None


class _Removal(NamedTuple):
    """A native removal, the model it drops storage from, and its removed field, if any."""

    operation: Operation
    model: Any
    field: str | None
    # Where the migrate walk meets one that can drop a table: the models, by label,
    # owning that table as it drops it, under their later names.
    holders: frozenset[str] = frozenset()


def _changed_removals(state: ProjectState, changes: Mapping[str, list[Migration]]) -> Iterator[_Removal]:
    """Each native removal in authored changes, with the model it drops storage from in ``state``."""
    for label, migrations in sorted(changes.items()):
        for migration in migrations:
            for operation in migration.operations:
                if (removed := _removal(operation)) is not None:
                    yield _Removal(operation, state.apps.get_model(label, removed[0]), removed[1])


_KEEP_SHARED = "keep a table another model may still own, or first change that owner"
_RESOLVE = (
    "give the table a name the guard can resolve and tell apart from every other table on that database"
)


def _refused(drop: str, refusals: Iterable[tuple[str, str, bool]], outcome: str = "") -> CommandError:
    """One error naming every ``(remedy, refusal, unsafe)``, then each distinct remedy once,
    in order: under "unsafe ``drop``" those that would destroy stored data or a table another
    model owns, and under "cannot prove ``drop`` safe" those the guard cannot judge. What
    was raised names objects without their memory addresses, so the error reads the same
    on every run."""
    refusals = tuple(refusals)
    remedies = dict.fromkeys(remedy for remedy, _, _ in refusals)
    headings = ((True, f"unsafe {drop}"), (False, f"cannot prove {drop} safe"))
    parts = [
        f"{heading}: " + "; ".join(refusal for _, refusal, unsafe in refusals if unsafe is kind)
        for kind, heading in headings
        if any(unsafe is kind for _, _, unsafe in refusals)
    ]
    return CommandError(_readable(". ".join(parts) + f".{outcome} To proceed, " + "; ".join(remedies) + "."))


def _readable(message: str) -> str:
    """``message`` without the memory addresses that what was raised may quote, so that it
    reads the same on every run."""
    return re.sub(r" at 0x[0-9a-f]+", "", message)


def _identities(connection: BaseDatabaseWrapper, table: str) -> tuple[tuple[str, str], tuple[str, str]]:
    """Table name ``table`` as Django's identifiers spell it, its namespace and name, then
    with its name as the backend tells names apart; see ``_name_key``."""
    namespace, name = _storage_identifier(connection, table)
    return (namespace, name), (namespace, _name_key(connection)(name))


def _owners(state: ProjectState) -> Iterator[tuple[Any, Any]]:
    """Each model of ``state``, swapped ones included, with each table it owns: its own
    and its implicit many-to-many tables."""
    for owner in state.apps.get_models(include_swapped=True):
        for storage in _model_storage(owner):
            yield owner, storage


def _holders(
    state: ProjectState, model: Any, field: str | None, connection: BaseDatabaseWrapper
) -> frozenset[str]:
    """The labels of the models of ``state`` that own a table the removal of ``model``,
    or of its ``field``, drops, besides that storage itself, under a name the backend
    does not tell apart from it."""

    def name(storage: Any) -> tuple[str, str] | None:
        try:
            return _identities(connection, storage._meta.db_table)[1]
        except ImproperlyConfigured:
            # The shared-table rule refuses a name it cannot resolve on its own.
            return None

    dropped = tuple(_model_storage(model, removed_field=field))
    names = {name(storage) for storage in dropped} - {None}
    return frozenset(
        owner._meta.label_lower
        for owner, storage in _owners(state)
        if storage not in dropped and name(storage) in names
    )


def _shared_table_drops(
    removals: Sequence[_Removal],
    after: ProjectState,
    aliases: Iterable[str],
    *,
    catalog: bool,
    planned: bool = False,
    refilled: Callable[[str], bool] | None = None,
) -> list[tuple[int, str, str, bool]]:
    """Each removal, by position, that would drop a table a model of ``after`` still owns,
    and whether it is known to, rather than not proved not to.

    Each comes with its remedy: declaring the drop cannot help a table that is not the
    removed model's alone, and storage whose identity cannot be resolved needs a name
    that can be. Without the ``catalog``, names are compared alone, and two that only
    the catalog could tell apart cannot be resolved. A catalog read before a ``planned``
    run, whose operations may create a name it lacks, tells two apart only where it
    holds both. ``refilled`` tells whether a native
    operation put storage under a dropped table's name after the drop, as Django's
    ``RemoveField`` and ``AddField`` for a retargeted many-to-many field do: a model
    owning that name at the end owns the new storage, not the dropped table, unless it
    is among the removal's holders, the models that owned the table when it was dropped,
    and so owned the dropped rows. A model under a deleted model's own label is taken
    for that model created again, unless it is among those holders.
    """
    owners = tuple(_owners(after))
    aliases = tuple(aliases)
    refusals: list[tuple[int, str, str, bool]] = []
    for index, (operation, model, field, owners_then) in enumerate(removals):
        dropped = tuple(_model_storage(model, removed_field=field))
        if not dropped:
            continue
        for alias in aliases:
            connection = connections[alias]
            try:
                if not operation.allow_migrate_model(alias, model):
                    continue
                for storage in dropped:
                    table = storage._meta.db_table
                    identity, keyed = _identities(connection, table)
                    filled = refilled is not None and refilled(table)
                    remaining = set()
                    for owner, active_storage in owners:
                        # The specification names what taking a model for the deleted one
                        # created again misses.
                        if (
                            field is None
                            and owner._meta.label_lower == model._meta.label_lower
                            and owner._meta.label_lower not in owners_then
                        ) or not operation.allow_migrate_model(alias, owner):
                            continue
                        active_table = active_storage._meta.db_table
                        other, other_keyed = _identities(connection, active_table)
                        if filled and owner._meta.label_lower not in owners_then and keyed == other_keyed:
                            continue
                        if identity == other:
                            remaining.add(active_storage._meta.label_lower)
                        elif keyed[1] == other_keyed[1]:
                            # Another namespace or case: only the catalog can tell them apart.
                            physical: set[tuple[str, str] | None] = {None}
                            if catalog:
                                with connection.cursor() as cursor:
                                    physical = {
                                        _storage_identity(connection, name, cursor)
                                        for name in (table, active_table)
                                    }
                            if not catalog or planned and None in physical:
                                raise ImproperlyConfigured(
                                    f"cannot tell {table!r} from {active_table!r} from names alone"
                                )
                            if len(physical) == 1 and None not in physical:
                                remaining.add(active_storage._meta.label_lower)
                    if remaining:
                        owners_text = ", ".join(sorted(remaining))
                        refusals.append(
                            (
                                index,
                                _KEEP_SHARED,
                                f"table {table!r} is still owned by {owners_text} on {alias!r}",
                                True,
                            )
                        )
            except (DatabaseError, ImproperlyConfigured) as error:
                refusal = f"cannot prove shared storage safe on {alias!r}: {error}"
                refusals.append((index, _RESOLVE, refusal, False))
    return refusals


class _Dropped(NamedTuple):
    """Storage a native removal drops, and its rows that still hold data on an alias, or
    ``None`` where it holds no data of its own."""

    table: str
    column: str | None
    rows: Callable[[str], QuerySet[Any] | None]


def _policies() -> tuple[MigrationPolicy, ...]:
    """The configured row-retirement policies, instantiated once per drop-guard run."""
    return tuple(
        integration
        for integration in resolve_integrations(getattr(settings, "COMPOSE_INTEGRATIONS", ()))
        if isinstance(integration, MigrationPolicy)
    )


def _empty(field: Any) -> Any:
    """What reads as empty in a concrete field's column: NULL, as ``None``, where the field
    is nullable, otherwise its native default. A ``DatabaseDefault`` stands for a database
    default, which cannot prove emptiness."""
    return None if field.null else field.get_default()


def _rows(model: Any, field: Any, empty: Any) -> QuerySet[Any]:
    """The rows of ``model`` holding data in ``field``'s column, where ``empty`` reads as empty."""
    query: QuerySet[Any] = QuerySet(model)
    if empty is None:
        return query.exclude(**{f"{field.attname}__isnull": True})
    if isinstance(empty, DatabaseDefault):
        return query
    return query.exclude(**{field.attname: empty})


def _dropped(model: Any, field: str | None, policies: tuple[MigrationPolicy, ...]) -> _Dropped | None:
    """Apply the shared emptiness rules to a deleted model or one removed field.

    A column is empty where it holds what reads as empty in it; see ``_empty``. Explicit
    through models and generated columns own no independently dropped storage.
    ``policies`` may explicitly retire rows of a deleted table; other rows remain
    protected. Rows are read through a plain ``QuerySet``, not the model's base manager:
    a historical model keeps ``Meta.base_manager_name`` but only the managers marked
    ``use_in_migrations``, and a manager may filter rows out.
    """
    if field is None:

        def remaining_rows(alias: str) -> Any:
            retired = {pk for policy in policies for pk in policy.retired_primary_keys(model, alias)}
            return QuerySet(model).exclude(pk__in=retired)

        return _Dropped(model._meta.db_table, None, remaining_rows)
    removed = model._meta.get_field(field)
    if removed.many_to_many:
        through = next(_model_storage(model, removed_field=field), None)
        if through is None:
            return None
        return _Dropped(through._meta.db_table, None, lambda alias: QuerySet(through))
    if not removed.concrete or removed.generated:
        return None
    return _Dropped(
        model._meta.db_table, removed.column, lambda alias: _rows(model, removed, _empty(removed))
    )


_ABSENT = "it is absent before the plan, and no native operation of the plan creates it"
_UNFILLED = "an earlier operation of the plan vacated its name, and no native operation fills it again"


class _Undefined(Exception):
    """The state before the plan gives stored rows no one definition to judge them by;
    ``remedy`` is what to do instead of declaring the drop, where that differs."""

    def __init__(self, reason: str, remedy: str | None = None) -> None:
        super().__init__(reason)
        self.remedy = remedy


def _unproved(model: Any, table: str, column: str | None, alias: str, reason: object) -> str:
    """The refusal for storage of ``model``, its table or a column of it, that cannot be
    proved empty on ``alias``."""
    return f"{model._meta.label_lower}: cannot prove {table}.{column or '*'} empty on {alias!r} ({reason})"


def _proofs(
    operation: Operation,
    routed: type[Any],
    dropped: _Dropped,
    aliases: Iterable[str],
    *,
    added: bool,
    absent: str = _ABSENT,
) -> Iterator[tuple[str | None, str, bool]]:
    """Yield a refusal for each alias the operation drops ``dropped`` on where it may hold
    data, after the remedy it has of its own, if any, and before whether it is known to.

    Routing is decided here, once per alias: Django routes the operation with
    ``routed``, the model it removes, while ``dropped`` names the storage as the
    database holds it now and reads its rows. Absent storage holds nothing where a
    native creation ``added`` it; otherwise nothing accounts for its absence, so it
    cannot be proved empty, for the reason ``absent`` gives. One EXISTS query proves
    present storage empty; only storage holding data is counted.

    This is where a proof is built and read, so whatever Django, a database or the
    history's code raises here, such as a default a lookup rejects, leaves the storage
    unproved on that alias rather than stopping ``migrate``.
    """
    table, column, rows = dropped

    for alias in aliases:
        connection = connections[alias]
        try:
            if not operation.allow_migrate_model(alias, routed):
                continue
            with connection.cursor() as cursor:
                present = _storage_identity(connection, table, cursor) is not None
                if present and column is not None:
                    namespace, name = _storage_identifier(connection, column)
                    if namespace:
                        raise ImproperlyConfigured(f"column {column!r} cannot have a namespace")
                    if connection.vendor == "sqlite":
                        cursor.execute(
                            "SELECT name FROM pragma_table_xinfo(%s) WHERE name = %s COLLATE NOCASE",
                            [split_identifier(table)[1], name],
                        )
                        present = cursor.fetchone() is not None
                    else:
                        if connection.vendor == "postgresql":
                            # Native PostgreSQL introspection only describes
                            # visible unqualified tables; the cursor owns the
                            # actual columns of this fully quoted relation.
                            cursor.execute(f"SELECT * FROM {connection.ops.quote_name(table)} LIMIT 0")
                            names = [field[0] for field in cursor.description]
                        else:
                            description = connection.introspection.get_table_description(
                                cursor, split_identifier(table)[1]
                            )
                            names = [field.name for field in description]
                        # A name no column matches, even in another case, is absent.
                        convert = connection.introspection.identifier_converter
                        key = _name_key(connection, column=True)
                        present = key(name) in {key(convert(item)) for item in names}
            data = rows(alias) if present else None
            count = data.using(alias).count() if data is not None and data.using(alias).exists() else 0
        except _Undefined as error:
            yield error.remedy, _unproved(routed, table, column, alias, error), False
            continue
        except Exception as error:
            yield None, _unproved(routed, table, column, alias, f"{type(error).__name__}: {error}"), False
            continue
        if not present and not added:
            yield None, _unproved(routed, table, column, alias, absent), False
        elif count:
            storage = f"{table}.{column or '*'}"
            yield None, f"{routed._meta.label_lower}: {storage} holds data in {count} rows on {alias!r}", True


_AUTHOR = "declare a reviewed cutover migration before native makemigrations"


class DropGuardAutodetector(MigrationAutodetector):
    """Drop guard for authoring: every routed database proves autodetected drops empty.

    The shared emptiness rules apply; see ``_dropped``. ``migrate`` applies the
    same rules to the plan it is about to run; see ``check_plan_drops``.
    """

    def __init__(self, from_state: ProjectState, to_state: ProjectState, questioner: Any = None) -> None:
        to_state = _preserve_history(from_state, to_state.clone())
        super().__init__(from_state, to_state, questioner)

    def changes(
        self,
        graph: MigrationGraph,
        trim_to_apps: set[str] | None = None,
        convert_apps: set[str] | None = None,
        migration_name: str | None = None,
    ) -> dict[str, list[Migration]]:
        changes = super().changes(graph, trim_to_apps, convert_apps, migration_name)
        removals = tuple(_changed_removals(self.from_state, changes))
        aliases = sorted(connections)
        policies = _policies()
        refusals = [
            (_AUTHOR, refusal, unsafe)
            for operation, model, field, _ in removals
            if (dropped := _dropped(model, field, policies)) is not None
            # A database that lags the history holds nothing in storage it lacks.
            for _, refusal, unsafe in _proofs(operation, model, dropped, aliases, added=True)
        ]
        refusals.extend(
            (remedy, refusal, unsafe)
            for _, remedy, refusal, unsafe in _shared_table_drops(
                removals, self.to_state, aliases, catalog=True
            )
        )
        if refusals:
            raise _refused("autodetected drop", refusals)
        return changes


_INTENDED = (IntendedRemoveField, IntendedDeleteModel)
# retire_history --purge names its migration with this suffix. The guard reads the
# suffix only to choose the remedy text; it judges a purge like any other migration.
_PURGE = "compose_purge"
_DECLARE = (
    "keep the storage, or move its data and declare the drop in that migration of the "
    "project's history with django_compose.operations.IntendedRemoveField or IntendedDeleteModel"
)


_RENDER = (
    "order the history so that each removal named here comes in a migration after the one where the "
    "migration state renders again, each relation's target defined, for example by making the "
    "removal's migration depend on the one that defines that target again or removes the relation"
)
_RENDER_END = (
    "order the history so that the migration state renders at the end of the plan, each relation's "
    "target defined"
)


def _initial(migration: Migration) -> bool:
    """Whether ``--fake-initial`` adopts the tables ``migration`` creates: an initial
    migration, as ``MigrationExecutor.detect_soft_applied`` tells one."""
    if migration.initial is None:
        return not any(app == migration.app_label for app, _ in migration.dependencies)
    return bool(migration.initial)


def _migrate(alias: str, *arguments: str) -> str:
    """The ``migrate`` command a remedy names, with ``arguments``, on ``alias``."""
    database = () if alias == DEFAULT_DB_ALIAS else ("--database", alias)
    return " ".join(("migrate", *arguments, *database))


def _adopt(creating: Migration | None, alias: str) -> str:
    """The remedy for stored rows that the state before the plan defines no field for:
    migrate first to ``creating``, the migration whose native creation of the plan names
    that storage, with ``--fake-initial`` where it adopts existing tables, on ``alias``.
    ``creating`` is ``None`` where none does, or native ``migrate`` could not start after it."""
    then = _migrate(alias)
    if creating is None or not _initial(creating):
        return f"{then} first to the migration that gives that storage its model, then {then}"
    return f"{_migrate(alias, creating.app_label, creating.name, '--fake-initial')} first, then {then}"


class _End(Exception):
    """Where the walk lost its migration state, at ``migration`` or, where it is ``None``, at
    the end of the plan, and why: ``error`` was raised while it was ``doing`` something to
    that state: ``follow`` where copying an operation, as ``copied`` tells, or moving the
    state with one raised, so the walk ends; ``render`` or ``read`` where rendering or
    reading it raised, so the walk goes blind, its state still moving."""

    def __init__(
        self, migration: Migration | None, error: Exception, doing: str, *, copied: bool = False
    ) -> None:
        where = "the end of the plan" if migration is None else f"{migration.app_label}.{migration.name}"
        super().__init__(f"cannot {doing} the migration state at {where} ({type(error).__name__}: {error})")
        self.migration = migration
        self.error = error
        self.copied = copied


def _render(state: ProjectState) -> Apps:
    """Render ``state``, afresh where it holds no rendering, as native ``migrate`` renders the
    state it starts from."""
    return state.apps


def _unfollowed(end: _End) -> str:
    """The remedy for what the walk refuses since it ended at ``end``, where migrating past
    the migration that stopped it first does not help."""
    migration = cast(Migration, end.migration)
    where = f"{migration.app_label}.{migration.name}"
    change = "copy.deepcopy copies" if end.copied else "Django's migration state applies"
    return (
        f"make the operations of {where} ones that {change}, or order the history so that each "
        f"removal named here comes before {where}"
    )


class _Refused(NamedTuple):
    """A refused removal: its migration and operation, the remedy where the refusal has one
    of its own (see ``_refusal``), the refusal, and whether the removal is known to destroy
    stored data or a table another model owns, rather than not proved not to."""

    migration: Migration
    operation: Operation
    remedy: str | None
    refusal: str
    unsafe: bool = False
    # Where the remedy is to migrate to this migration first, if native migrate can start
    # after it; see _Walk._remedied.
    restart: Migration | None = None


class _Vacated(Enum):
    """A name whose storage the plan moved away or dropped, and has not filled since."""

    NAME = "vacated"


_VACATED: Final = _Vacated.NAME
# The storage under a name, as named before the plan: None where the plan created it.
type _Before = str | None | Literal[_Vacated.NAME]


class _Origin(NamedTuple):
    """The names storage a removal drops had before the plan."""

    table: str
    column: str | None
    # Whether a native creation of the plan adds that storage, should it be absent before
    # it, and the migration of that creation.
    added: bool
    creating: Migration | None = None


class _Storage:
    """Table and column names the plan's database operations change, create or drop, on one alias.

    Each name maps back to the storage under it before the plan: that storage's name
    then; ``None`` where a native creation of the plan added it; or ``_VACATED`` where a
    followed rename moved its storage away or a native removal dropped it, and no native
    creation or followed rename has filled it since. Custom code is not followed, so
    storage it moves under a vacated name cannot be proved. Storage absent before the
    plan is the plan's own only under a name a native creation adds. Names are kept as
    the backend tells them apart; see ``_name_key``.
    """

    def __init__(self, connection: BaseDatabaseWrapper) -> None:
        self._tables: dict[str, _Before] = {}
        self._columns: dict[tuple[str, str | None], _Before] = {}
        # The names before the plan of storage a native creation adds, and its migration.
        self._added: dict[tuple[str, str | None], Migration] = {}
        # Native creations the walk passed, whose storage it names at its next render.
        self._unnamed: list[tuple[Migration, Operation, str, str | None]] = []
        self._alias = connection.alias
        self._table_key = _name_key(connection)
        self._column_key = _name_key(connection, column=True)

    def key(self, table: str, column: str | None) -> tuple[str, str | None]:
        """A table name, or one of its column names, as the backend tells it apart."""
        return self._table_key(table), None if column is None else self._column_key(column)

    def _table(self, name: str) -> _Before:
        """The storage under table ``name``."""
        return self._tables.get(self._table_key(name), name)

    def _column(self, table: str, name: str) -> _Before:
        """The storage under column ``name`` of ``table``, which shares a created or vacated table's fate."""
        before = self._table(table)
        return self._columns.get(self.key(before, name), name) if isinstance(before, str) else before

    def _rename_table(self, old: str, new: str) -> None:
        if self._table_key(old) != self._table_key(new):
            self._tables[self._table_key(new)] = self._table(old)
            self._tables[self._table_key(old)] = _VACATED

    def follow(self, before: Any, after: Any, renamed: Mapping[str, str]) -> None:
        """Record what a database operation renamed, from the model before and after it.

        The caller follows only an operation that migrates ``after`` on the alias,
        as Django's ``database_forwards`` does, so a swapped model never arrives here.
        """
        self._rename_table(before._meta.db_table, after._meta.db_table)
        table = self._table(after._meta.db_table)
        for field in (*before._meta.local_fields, *before._meta.local_many_to_many):
            now = after._meta.get_field(renamed.get(field.name, field.name))
            if field.many_to_many and now.many_to_many:
                old, new = field.remote_field.through, now.remote_field.through
                if old._meta.auto_created and new._meta.auto_created:
                    self._rename_table(old._meta.db_table, new._meta.db_table)
            elif (
                field.concrete
                and now.concrete
                and isinstance(table, str)
                and self._column_key(field.column) != self._column_key(now.column)
            ):
                self._columns[self.key(table, now.column)] = self._column(after._meta.db_table, field.column)
                self._columns[self.key(table, field.column)] = _VACATED

    def creating(self, migration: Migration, operation: Operation, named: tuple[str, str | None]) -> None:
        """Note the native creation of the model and field ``named``; see ``name_created``."""
        self._unnamed.append((migration, operation, *named))

    def name_created(self, state: ProjectState) -> None:
        """Name the storage each creation noted since added, from ``state`` rendered since.

        Nothing is rendered while no creation is unnamed. Django creates storage only where
        the operation migrates the model. The walk renders before any removal and before
        any operation it does not follow, so a created model or field is still there.
        """
        if not self._unnamed:
            return
        for migration, operation, name, field in self._unnamed:
            model = state.apps.get_model(migration.app_label, name)
            if operation.allow_migrate_model(self._alias, model):
                self._create(migration, model, field)
        self._unnamed.clear()

    def _create(self, migration: Migration, model: Any, field: str | None) -> None:
        """Record the storage a native creation of ``migration`` adds: a model's tables, or a
        field's table or column.

        A vacated name it fills holds the plan's own storage from then on.
        """
        added: list[tuple[str, str | None]] = [
            (storage._meta.db_table, None) for storage in _model_storage(model, removed_field=field)
        ]
        if field is not None and (definition := model._meta.get_field(field)).concrete:
            added.append((model._meta.db_table, definition.column))
        for table, column in added:
            origin = self._table(table)
            if column is None:
                if origin is _VACATED:
                    self._tables[self._table_key(table)] = None
                elif origin is not None:
                    self._added.setdefault(self.key(origin, None), migration)
            elif isinstance(origin, str):
                before = self._column(table, column)
                if before is _VACATED:
                    self._columns[self.key(origin, column)] = None
                elif before is not None:
                    self._added.setdefault(self.key(origin, before), migration)

    def end(self, model: Any, field: str | None) -> None:
        """Record what a native removal drops: a deleted model's tables, its implicit
        many-to-many tables among them, or a removed field's column or many-to-many table."""
        if field is not None and not (definition := model._meta.get_field(field)).many_to_many:
            if definition.concrete and isinstance(origin := self._table(model._meta.db_table), str):
                self._columns[self.key(origin, definition.column)] = _VACATED
            return
        for storage in _model_storage(model, removed_field=field):
            self._tables[self._table_key(storage._meta.db_table)] = _VACATED

    def refilled(self, table: str) -> bool:
        """Whether a native creation or followed rename put storage under table name
        ``table``, which a native removal of the plan dropped, since it last did."""
        return self._tables.get(self._table_key(table), _VACATED) is not _VACATED

    def stored(self, table: str, column: str | None) -> _Origin | None | Literal[_Vacated.NAME]:
        """The names the storage now under ``table``, or its ``column``, had before the plan.

        ``None`` means the plan itself created that storage, and ``_VACATED`` that its
        name was vacated.
        """
        before = self._table(table) if column is None else self._column(table, column)
        if not isinstance(before, str):
            return before
        names = (cast(str, self._table(table)), None if column is None else before)
        creating = self._added.get(self.key(*names)) or self._added.get(self.key(names[0], None))
        return _Origin(*names, creating is not None, creating)


def _as_stored(state: ProjectState, label: str, removed: tuple[str, str | None], table: str) -> Any:
    """The removed model, re-rendered from ``state`` with the table its removal drops, its
    own or a many-to-many field's, named ``table`` as it was before the plan."""
    name, field = removed
    renamed = state.clone()
    model_state = renamed.models[label, name.lower()]
    if field is None:
        model_state.options["db_table"] = table
    else:
        definition = model_state.fields[field].clone()
        definition.db_table = table
        model_state.fields[field] = definition
    renamed.reload_model(label, name.lower(), delay=True)
    return renamed.apps.get_model(label, name)


def _relinks(operation: Operation, state: ProjectState, label: str) -> bool:
    """Whether Django re-renders, recursively, every model related to the one ``operation`` changes.

    ``ProjectState`` delays re-rendering relations except where an operation creates a
    model with a relational field, adds or removes one, alters a field into one or alters
    a field that another field references, or renames a referenced field. Where models
    share a hub, that re-renders nearly the whole state. This is the ``delay`` that
    ``add_model``, ``add_field``, ``remove_field``, ``alter_field`` and ``rename_field``
    pass to ``reload_model``, asked of the state before the operation through Django's
    own ``get_references``.
    """
    if isinstance(operation, CreateModel):
        return any(field.is_relation for _, field in operation.fields)
    if isinstance(operation, AddField):
        return bool(operation.field.is_relation)
    if not isinstance(operation, RemoveField | AlterField | RenameField):
        return False
    key = (label, operation.model_name_lower)
    model = state.models.get(key)
    if isinstance(operation, RenameField):
        field = None if model is None else model.fields.get(operation.old_name)
        return field is not None and field_is_referenced(state, key, (operation.old_name, field))
    if isinstance(operation, RemoveField):
        field = None if model is None else model.fields.get(operation.name)
        return field is not None and bool(field.is_relation)
    # Django asks after the change; before it, only the altered field itself differs.
    return bool(operation.field.is_relation) or any(
        not (owner is model and name == operation.name)
        for owner, name, _, _ in get_references(state, key, (operation.name, operation.field))
    )


def _named(field: Any) -> tuple[Any, ...]:
    """What names the storage of an unrendered ``field`` as Django's schema editor reads it:
    its column, and where Django creates the field's through itself, that table's name.

    A many-to-many field without a through gets an auto-created one, named by its
    ``db_table``; Django's schema editor creates, alters or drops none other, so only a
    ``ManyToManyField`` gets that far. ``alter_field`` renames only such a table, refuses
    to alter a field to or from one, and leaves a relation through an explicit model
    alone, whatever the field's class, as for django-taggit's managers.
    """
    if field.many_to_many and field.remote_field.through is None:
        return field.column, field.db_table
    return (field.column,)


def _renamed(operation: Operation, state: ProjectState, label: str) -> tuple[str, str, dict[str, str]] | None:
    """The model whose storage a native operation may rename: before, after, renamed fields.

    An ``AlterField`` keeps its model's table, and its field's column or many-to-many
    table unless what names it changes, which ``state`` shows without rendering; see
    ``_named``.
    """
    if isinstance(operation, RenameModel):
        return operation.old_name, operation.new_name, {}
    if isinstance(operation, AlterModelTable):
        return operation.name, operation.name, {}
    if isinstance(operation, RenameField):
        return operation.model_name, operation.model_name, {operation.old_name: operation.new_name}
    if isinstance(operation, AlterField):
        model = state.models.get((label, operation.model_name_lower))
        if model is not None and operation.name in model.fields:
            names = []
            for definition in (model.fields[operation.name], operation.field):
                field: Any = definition.clone()
                field.set_attributes_from_name(operation.name)
                names.append(_named(field))
            if names[0] == names[1]:
                return None
        return operation.model_name, operation.model_name, {}
    return None


def _creation(operation: Operation) -> tuple[str, str | None] | None:
    """The model and field whose storage a native operation creates; a new model adds its tables."""
    if isinstance(operation, CreateModel):
        return operation.name, None
    if isinstance(operation, AddField):
        return operation.model_name, operation.name
    return None


def _leaves_state(operation: Operation) -> bool:
    """Whether a special operation leaves migration state as it is: ``RunPython``, or ``RunSQL``
    without state operations."""
    forwards = type(operation).state_forwards
    return forwards is RunPython.state_forwards or (
        forwards is RunSQL.state_forwards and not cast(RunSQL, operation).state_operations
    )


def _drops_table(state: ProjectState, label: str, removed: tuple[str, str | None]) -> bool:
    """Whether a removal can drop a table: a deleted model's, or a removed many-to-many field's."""
    name, field = removed
    return field is None or bool(state.models[label, name.lower()].fields[field].many_to_many)


def _database_removals(operations: Iterable[Operation]) -> list[Operation]:
    """Native removals that reach the database, including nested database operations."""
    removals: list[Operation] = []
    for operation in operations:
        if isinstance(operation, SeparateDatabaseAndState):
            removals.extend(_database_removals(operation.database_operations))
        elif _removal(operation) is not None:
            removals.append(operation)
    return removals


def _guarded(labels: Iterable[str]) -> frozenset[str]:
    """Those of ``labels`` whose history the drop guard judges when ``migrate`` runs.

    The composition owns its build record's history labels. A project-source app
    owns its own history: the retained-import audit's resolver attributes no
    installed distribution to its migration package. Django's and other installed
    apps' history belongs to their owners. One owning distribution settles an
    installed app cheaply; only a project-source app needs every RECORD read.
    """
    receipt = _build_record()
    composed = frozenset(receipt.HISTORY_LABELS) if receipt else frozenset()
    resolver = SourceResolver(global_apps.get_app_configs())
    guarded = set()
    for label in labels:
        module = MigrationLoader.migrations_module(label)[0]
        if label in composed or (module is not None and not resolver.installed(module)):
            guarded.add(label)
    return frozenset(guarded)


def _stores_nothing(connection: BaseDatabaseWrapper) -> bool:
    """Whether the alias holds no table but Django's migration and provision recorders.

    Such an alias stores nothing a plan could destroy. Only a complete inventory can
    show that: PostgreSQL's catalog across every schema, and SQLite's main database
    without attachments. Other backends never qualify. On PostgreSQL a relation an
    extension owns, such as PostGIS's ``spatial_ref_sys``, holds the extension's data
    and does not count.
    """
    recorders = [MigrationRecorder.Migration._meta.db_table, ProvisionRecorder.Record._meta.db_table]
    with connection.cursor() as cursor:
        if connection.vendor == "postgresql":
            # Schema-qualified storage is invisible to native table introspection.
            cursor.execute(
                "SELECT NOT EXISTS (SELECT FROM pg_catalog.pg_class c "
                "JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace "
                "WHERE c.relkind IN ('r', 'p', 'f', 'm') AND n.nspname !~ '^pg_' "
                "AND n.nspname <> 'information_schema' AND c.relname <> ALL(%s) "
                "AND NOT EXISTS (SELECT FROM pg_catalog.pg_depend d "
                "WHERE d.classid = 'pg_catalog.pg_class'::regclass AND d.objid = c.oid "
                "AND d.deptype = 'e'))",
                [recorders],
            )
            return bool(cursor.fetchone()[0])
        if connection.vendor == "sqlite":
            cursor.execute("PRAGMA database_list")
            if any(row[1] not in {"main", "temp"} for row in cursor.fetchall()):
                return False
            return not set(connection.introspection.table_names(cursor)) - set(recorders)
    return False


def _refusal(
    migration: Migration, operation: Operation, refusal: str, remedy: str | None = None
) -> tuple[str, str]:
    """The ``(remedy, refusal)`` naming ``operation`` of ``migration``; a purge's remedy is its own."""
    label = migration.app_label
    if remedy is None and migration.name.endswith(f"_{_PURGE}"):
        remedy = f"apply the {label!r} purge on this deployment with retire_history {label} --purge"
    return remedy or _DECLARE, f"{label}.{migration.name} ({operation.describe()}): {refusal}"


def _restartable(executor: MigrationExecutor, planned: Sequence[Migration], restart: Migration) -> bool:
    """Whether native ``migrate`` can start where migrating to ``restart`` leaves the
    database: the state before ``planned``, moved by copies of the planned migrations
    ``restart`` needs, renders afresh, as native ``migrate`` renders the state it starts
    from before it plans. Native ``migrate`` copies no operation, so one that cannot be
    copied moves this throwaway state itself, whose fields are then made its own again."""
    needed = set(executor.loader.graph.forwards_plan((restart.app_label, restart.name)))
    try:
        state = _own_fields(executor._create_project_state(with_applied_migrations=True))  # type: ignore[attr-defined]
        for migration in planned:
            if (migration.app_label, migration.name) in needed:
                for operation in migration.operations:
                    try:
                        owned = _own(operation)
                    except Exception:
                        operation.state_forwards(migration.app_label, state)
                        _own_fields(state)
                        continue
                    owned.state_forwards(migration.app_label, state)
        _render(state)
    except Exception:
        return False
    return True


class _Walk:
    """One walk of a forward plan as ``migrate`` applies it, on the alias it migrates.

    The walk owns what it progresses and learns: the storage names it follows, the
    table-dropping removals it meets, and what it refuses. Where data is stored, it
    proves each judged removal; where it follows, it follows the names the plan's native
    operations change, create and drop. A column that existed before the plan is judged
    by the definition the state before the plan gives it, reached through the names it
    follows. Whatever is raised while it proves one removal leaves only that removal
    unproved; see ``_proofs``.

    What happens where something else is raised depends on whether the state can still
    move. Where copying an operation or moving the state with one raises, the state is
    lost and the walk ends, see ``_moving``: every judged removal from there on, and every
    judged table drop it met, is refused. Where rendering or reading the state raises,
    the state still moves, as Django moves it, and the walk goes blind, see ``_blinded``: it
    refuses each judged removal it would have to read, and at each later migration it
    tries to render its state afresh, as native ``migrate`` renders the state it starts
    from; where that succeeds, it reads its state again, see ``_resight``. Names moved
    unfollowed meanwhile, so from the first time it goes blind it follows no name and
    proves nothing: it refuses each judged undeclared removal where data is stored, and
    tells the owners of a table it drops from names alone. A remedy that names a
    migration to migrate to first names only one after which native ``migrate`` can
    start; see ``_restartable``.

    It renders its own state in place where it needs a model: at every removal it
    follows, and otherwise at a judged removal it proves or that can drop a table; at a
    rename that can change a storage name; before an operation it does not follow while
    a creation it passed is unnamed; and at the end, after a removal that can drop a
    table. Django's incremental reload then keeps the rendering current while it is
    cheap, and the walk drops it before an operation where Django would re-render every
    related model recursively, see ``_relinks``, unless it follows that operation's
    rename and so reads the model right after it. An ``AlterField`` that changes no
    column or many-to-many table name is read from the state without rendering it.
    Storage a native creation adds is named where the walk next renders, or before an
    operation the walk does not follow. Where data is stored, the walk keeps a copy of
    the state before the plan, taken where its first operation changes it, with the
    rendering the walk had by then, and otherwise renders it where a proof first reads
    it. The walk progresses copies of the planned operations, and its states own their
    fields, so neither native ``migrate``'s operations nor its state before the plan, nor
    the walk's copy of that state, change as the walk progresses; see ``_own``. The
    pre-plan state is the one native ``migrate`` builds, through the private
    ``MigrationExecutor._create_project_state``, on the graph native ``migrate`` planned
    with. Re-check on each Django upgrade: that private call, that graph, ``_relinks``
    against ``ProjectState``'s reload rule, the cached ``apps`` property the walk tests
    and deletes to drop its rendering, and ``_initial`` against
    ``MigrationExecutor.detect_soft_applied``.
    """

    def __init__(
        self,
        executor: MigrationExecutor,
        forwards: Mapping[tuple[str, str], Migration],
        judged: frozenset[str],
        *,
        probe: bool,
        follow: bool,
        policies: tuple[MigrationPolicy, ...],
    ) -> None:
        self.executor = executor
        self.connection = executor.connection
        self.forwards = forwards
        self.judged = judged
        self.probe = probe
        self.following = follow
        self.policies = policies
        self.storage = _Storage(self.connection)
        # The planned migrations, in the order native migrate applies them.
        self.planned: list[Migration] = []
        # The judged removals met that can drop a table, and the removals refused.
        self.drops: list[tuple[Migration, _Removal]] = []
        self.refused: list[_Refused] = []
        # How many of the plan's database removals, in its order, the walk has passed.
        self.passed = 0
        # Why the walk cannot read its state now, if it cannot; see _blinded and _resight.
        self.blind: _End | None = None
        # Why it first could not: it follows no name and proves nothing from there on.
        self.lost: _End | None = None
        # The latest migration after which its state rendered afresh again, once blind.
        self.restart: Migration | None = None
        # The first exception the walk caught: the cause its refusal names.
        self.cause: Exception | None = None
        # Where the walk ended, if it did.
        self.ended: _End | None = None
        self._starts: dict[Migration, bool] = {}
        # The state before the plan, kept where data is stored, and the fields it stores
        # in each column; see _written.
        self.before: ProjectState
        self._written_by: dict[tuple[str, str | None], list[tuple[Any, Any]]] | None = None

    @property
    def follows(self) -> bool:
        """Whether the walk follows the plan's names: until it first goes blind."""
        return self.following and self.lost is None

    @contextmanager
    def _moving(self, migration: Migration, *, copying: bool = False) -> Iterator[None]:
        """Where the walk copies an operation of ``migration``, where ``copying``, or moves its
        state with one: whatever Django or the history's code raises there loses the state
        and ends the walk."""
        try:
            yield
        except Exception as error:
            raise _End(migration, error, "follow", copied=copying) from error

    def _blinded(self, migration: Migration | None, error: Exception, doing: str = "read") -> None:
        """Whatever rendering or reading the state at ``migration`` raised leaves the walk
        blind, if it is not already: it reads no model until ``_resight``."""
        self.blind = self.blind or _End(migration, error, doing)
        self.lost = self.lost or self.blind
        self.cause = self.cause or error

    def _resight(self, migration: Migration, state: ProjectState) -> None:
        """Where the state of a blind walk renders afresh after ``migration``, the walk reads
        it again from there on, still following no name."""
        state.__dict__.pop("apps", None)
        try:
            _render(state)
        except Exception:
            state.__dict__.pop("apps", None)
            return
        self.blind = None
        self.restart = migration

    def run(self) -> list[_Refused]:
        """Walk the plan; return each removal it refuses, whose remedy ``finished`` settles."""
        # Native migrate applies its plan in the order of the full clean plan.
        planned = [
            self.forwards[key]
            for migration, _ in self.executor.migration_plan(
                self.executor.loader.graph.leaf_nodes(), clean_start=True
            )
            if (key := (migration.app_label, migration.name)) in self.forwards
        ]
        if unwalked := sorted(self.forwards.keys() - {(m.app_label, m.name) for m in planned}):
            raise CommandError(
                "the drop guard cannot follow migrate's plan through "
                + ", ".join(f"{label}.{name}" for label, name in unwalked)
                + "; nothing was migrated"
            )
        self.planned = planned
        state = _own_fields(self.executor._create_project_state(with_applied_migrations=True))  # type: ignore[attr-defined]
        # The walk's own state until its first operation changes it.
        self.before = state
        try:
            for migration in planned:
                with self._moving(migration, copying=True):
                    # Native migrate applies the planned operations after the walk.
                    operations = [_own(operation) for operation in migration.operations]
                self._judge(migration, operations, state)
                if self.blind:
                    self._resight(migration, state)
            refused = [*self.refused, *self._shared(state)]
        except _End as end:
            self.cause = self.cause or end.error
            self.ended = end
            refused = [*self.refused, *self._ended(end)]
        return refused

    def finished(self, refused: Sequence[_Refused]) -> list[_Refused]:
        """``refused``, the refusals to report, each with its remedy settled; see ``_remedied``."""
        blocking = {(refusal.migration.app_label, refusal.migration.name) for refusal in refused}
        return [self._remedied(refusal, blocking) for refusal in refused]

    def _shared(self, state: ProjectState) -> list[_Refused]:
        """The judged table drops the shared-table rule refuses at the end of the plan.

        A walk that went blind tells their owners from names alone, as one that follows no
        name does; where the state at the end of the plan does not render, it cannot tell
        them.
        """
        if not self.drops:
            return []
        try:
            _render(state)
        except Exception as error:
            self.cause = self.cause or error
            return self._unjudged(_End(None, error, "render"))
        try:
            if self.follows:
                # Name what the plan's last creations added before asking what fills a name.
                self.storage.name_created(state)
            shared = _shared_table_drops(
                [removal for _, removal in self.drops],
                state,
                (self.connection.alias,),
                catalog=self.probe,
                planned=True,
                refilled=self.storage.refilled if self.follows else None,
            )
        except Exception as error:
            self.cause = self.cause or error
            return self._unjudged(_End(None, error, "read"))
        return [
            _Refused(self.drops[index][0], self.drops[index][1].operation, remedy, refusal, unsafe)
            for index, remedy, refusal, unsafe in shared
        ]

    def _unjudged(self, stop: _End, remedy: str = _RENDER_END) -> list[_Refused]:
        """Each judged table drop the walk met, whose owners at the end of the plan it cannot
        tell, as ``stop`` says."""
        unowned = f"cannot tell who owns its table at the end of the plan: the walk {stop}"
        return [_Refused(migration, removal.operation, remedy, unowned) for migration, removal in self.drops]

    def _ended(self, end: _End) -> list[_Refused]:
        """Each judged removal the walk cannot read since it ended at ``end``, and each
        judged table drop it met, whose owners at the end of the plan it cannot tell.

        Native ``migrate`` copies no operation, so where the walk ended at one it cannot
        copy, migrating past that migration first lets it read the rest; see ``_remedied``.
        """
        removals = [
            (migration, operation)
            for migration in self.planned
            for operation in _database_removals(migration.operations)
        ]
        remedy = _unfollowed(end)
        restart = end.migration if end.copied else None
        return [
            *self._unjudged(end, remedy),
            *(
                _Refused(migration, operation, remedy, str(end), restart=restart)
                for migration, operation in removals[self.passed :]
                if migration.app_label in self.judged
            ),
        ]

    def _remedied(self, refusal: _Refused, blocking: set[tuple[str, str]]) -> _Refused:
        """``refusal``, whose remedy, where it names a migration to migrate to first, names
        one native ``migrate`` can start after, or else is the one it holds. Where the
        migrations named as ``blocking``, those whose removals are refused, include one
        that migrating there first applies, the remedy says to resolve those first."""
        restart = refusal.restart
        if restart is None:
            return refusal
        if not self._can_restart(restart):
            return refusal._replace(restart=None)
        alias = self.connection.alias
        past = (
            "past the operation the drop guard cannot copy"
            if self.ended is not None and self.ended.copied and restart is self.ended.migration
            else "after which the migration state renders again"
        )
        remedy = f"{_migrate(alias, restart.app_label, restart.name)} first, {past}, then {_migrate(alias)}"
        needed = self.executor.loader.graph.forwards_plan((restart.app_label, restart.name))
        if blockers := sorted(blocking.intersection(needed)):
            named = ", ".join(f"{label}.{name}" for label, name in blockers)
            remedy = f"once the removals refused in {named} are resolved, {remedy}"
        return refusal._replace(remedy=remedy, restart=None)

    def _can_restart(self, restart: Migration) -> bool:
        """Whether native ``migrate`` can start after ``restart``, checked once; see
        ``_restartable``."""
        if restart not in self._starts:
            self._starts[restart] = _restartable(self.executor, self.planned, restart)
        return self._starts[restart]

    def _rendered(self, migration: Migration, state: ProjectState, name: str = "") -> Any:
        """Name what noted creations added, from ``state`` rendered in place where the walk
        reads it, and return the model ``name`` of the migration's app, if any.

        A blind walk reads no model, and ``None`` is returned; where rendering the state,
        which Django may do afresh, raises, the walk goes blind; see ``_blinded``. The
        unrendered state still tells which removal can drop a table; see ``_read``.
        """
        if self.blind:
            return None
        try:
            if self.follows:
                self.storage.name_created(state)
            return state.apps.get_model(migration.app_label, name) if name else None
        except Exception as error:
            self._blinded(migration, error, "render")
            return None

    def _prove(
        self,
        migration: Migration,
        operation: Operation,
        state: ProjectState,
        routed: Any,
        removed: tuple[str, str | None],
    ) -> None:
        """Refuse a judged removal unless what it drops on the alias is proved empty or declared.

        The plan's state tells only what Django drops: the removed model's tables, a
        many-to-many field's table, or a field's column, which a field without a database
        type does not have. Reading that is following the state, as are the names before
        the plan it maps to. Whether that storage holds data, the state before the plan
        tells; see ``_written``. The proof is built and read in ``_proofs``.
        """
        using = self.connection.alias
        if isinstance(operation, _INTENDED) or not operation.allow_migrate_model(using, routed):
            return
        field = removed[1]
        definition = None if field is None else routed._meta.get_field(field)
        if definition is not None and not definition.many_to_many:
            if definition.db_parameters(connection=self.connection)["type"] is None:
                return
            table, column, dropped = routed._meta.db_table, definition.column, None
        elif (dropped := _dropped(routed, field, self.policies)) is None:
            return
        else:
            table, column = dropped.table, None
        origin = self.storage.stored(table, column)
        if origin is _VACATED:
            self.refused.append(
                _Refused(migration, operation, None, _unproved(routed, table, column, using, _UNFILLED))
            )
            return
        if origin is None:
            return
        proof: _Dropped | None = dropped
        if origin.column is not None:
            # Its rows were written under the definition its column had before the plan,
            # read only where the column is present.
            before, creating = (origin.table, origin.column), origin.creating
            proof = _Dropped(*before, lambda alias: self._written(*before, creating))
        elif origin.table != table:
            # Only the table's name changed, never what it holds.
            model = _as_stored(state, migration.app_label, removed, origin.table)
            proof = _dropped(model, field, self.policies)
        if proof is None:
            return
        for remedy, refusal, unsafe in _proofs(operation, routed, proof, (using,), added=origin.added):
            self.refused.append(_Refused(migration, operation, remedy, refusal, unsafe))

    def _written(self, table: str, column: str, creating: Migration | None) -> QuerySet[Any] | None:
        """The rows holding data in column ``column`` of table ``table``, named as before the
        plan, judged by the definition they were written under: the field that the state
        before the plan stores in it, on a model that migrates on the alias.

        A generated field owns no storage of its own, so its column holds no data and
        ``None`` is returned. A field without a database type stores nothing in it. Every
        field stored in the column must agree on what reads as empty in it. Where none is,
        or they disagree, the rows cannot be judged, and ``_Undefined`` says why and, where
        it differs from declaring the drop, what to do instead: where no field defines the
        column, migrate first to ``creating``, see ``_adopt``. This runs inside the proof
        that ``_proofs`` reads, which also turns whatever resolving a field or evaluating a
        default raises into a column that cannot be proved empty.
        """
        alias = self.connection.alias
        definitions = [
            (model, field)
            for model, field in self._stored(table, column)
            if router.allow_migrate_model(alias, model)
            and field.db_parameters(connection=self.connection)["type"] is not None
        ]
        if not definitions:
            restart = creating if creating is not None and self._can_restart(creating) else None
            raise _Undefined(
                "the state before the plan defines no field stored in it", _adopt(restart, alias)
            )
        if not QuerySet(definitions[0][0]).using(alias).exists():
            # A table without rows holds no data in any column, whatever its fields' defaults.
            return None
        empty = [(field.generated, None if field.generated else _empty(field)) for _, field in definitions]
        if any(type(value[1]) is not type(empty[0][1]) or value != empty[0] for value in empty):
            raise _Undefined(
                "the state before the plan defines fields stored in it that read as empty differently"
            )
        model, field = definitions[0]
        return None if field.generated else _rows(model, field, empty[0][1])

    def _stored(self, table: str, column: str) -> list[tuple[Any, Any]]:
        """The models of the state before the plan, auto-created ones included, and their
        fields stored in column ``column`` of table ``table``, rendering that state once."""
        if self._written_by is None:
            written: dict[tuple[str, str | None], list[tuple[Any, Any]]] = {}
            for model in self.before.apps.get_models(include_auto_created=True):
                for field in model._meta.local_concrete_fields:
                    written.setdefault(self.storage.key(model._meta.db_table, field.column), []).append(
                        (model, field)
                    )
            self._written_by = written
        return self._written_by.get(self.storage.key(table, column), [])

    def _judge(
        self,
        migration: Migration,
        operations: Iterable[Operation],
        state: ProjectState,
        *,
        database: bool = True,
    ) -> None:
        for operation in operations:
            self._step(migration, operation, state, database=database)

    def _step(
        self, migration: Migration, operation: Operation, state: ProjectState, *, database: bool
    ) -> None:
        """Read ``operation`` of ``migration`` where it removes or renames storage, then move
        ``state`` with it. Whatever reading raises leaves the walk blind; whatever moving
        raises ends it."""
        label = migration.app_label
        using = self.connection.alias
        if isinstance(operation, SeparateDatabaseAndState):
            if database and operation.database_operations:
                # Database operations progress their own state, as Django applies them.
                with self._moving(migration):
                    progressed = state.clone()
                self._judge(migration, operation.database_operations, progressed)
                self._rendered(migration, progressed)
            self._judge(migration, operation.state_operations, state, database=False)
            return
        if (
            isinstance(operation, RunSQL)
            and operation.state_operations
            and type(operation).state_forwards is RunSQL.state_forwards
        ):
            # Its SQL is not followed; RunSQL applies its state operations one by one.
            self._rendered(migration, state)
            self._judge(migration, operation.state_operations, state, database=False)
            return
        if isinstance(operation, RenameModel):
            # A model that owned a dropped table keeps that claim under its new name.
            old, new = (f"{label}.{name.lower()}" for name in (operation.old_name, operation.new_name))
            self.drops = [
                (dropping, removal._replace(holders=removal.holders | {new}))
                if old in removal.holders
                else (dropping, removal)
                for dropping, removal in self.drops
            ]
        removed = _removal(operation) if database else None
        if removed is not None:
            self._read(migration, operation, state, removed)
            self.passed += 1
        # Custom database code, such as RunSQL or a subclass replacing Django's
        # database_forwards, is not followed; the specification's "Drop guard" section
        # states what that leaves undetected.
        renamed: tuple[str, str, dict[str, str]] | None = None
        creation: tuple[str, str | None] | None = None
        before_model = None
        try:
            if self.follows:
                native = database and _native(operation)
                renamed = _renamed(operation, state, label) if native else None
                creation = _creation(operation) if native else None
                if not native and not _leaves_state(operation):
                    # Name what earlier creations added before an operation the walk does
                    # not follow can rename it.
                    self._rendered(migration, state)
                before_model = self._rendered(migration, state, renamed[0]) if renamed else None
            if self.probe and self.lost is None and self.before is state:
                # The walk's state changes from here on; a clone keeps any rendering it has.
                self.before = _own_fields(state.clone())
            if not renamed and "apps" in state.__dict__ and _relinks(operation, state, label):
                # Render afresh where the walk next needs a model instead; after a followed
                # rename it needs one at once, and a fresh render would cost every model.
                del state.apps
        except Exception as error:
            self._blinded(migration, error)
            renamed = creation = None
        with self._moving(migration):
            operation.state_forwards(label, state)
        # Django changes storage only where the operation migrates the model it
        # produces: never for a swapped model, nor on an alias routed away.
        try:
            if renamed:
                after_model = self._rendered(migration, state, renamed[1])
                if before_model and after_model and operation.allow_migrate_model(using, after_model):
                    self.storage.follow(before_model, after_model, renamed[2])
            if creation and self.follows:
                # Named at the walk's next render, before anything can rename it.
                self.storage.creating(migration, operation, creation)
        except Exception as error:
            self._blinded(migration, error)

    def _read(
        self, migration: Migration, operation: Operation, state: ProjectState, removed: tuple[str, str | None]
    ) -> None:
        """Read a removal: where the walk follows names, end what it drops, whoever owns
        it; where data is stored, prove a judged one; and keep a judged one that can drop
        a table for the shared-table rule. Otherwise the walk does not render here.

        A blind walk refuses each judged removal it would have to read: one that can drop
        a table, which the unrendered state tells, and where data is stored an undeclared
        one, and so does a walk that cannot read this removal. A declared column drop needs
        no proof, and where nothing is stored a column removal can lose nothing. Once the
        walk reads its state again, a judged table drop is kept for the shared-table rule,
        but names moved unfollowed since it went blind, so no removal can be proved.
        """
        label = migration.app_label
        judged = label in self.judged
        undeclared = judged and self.probe and not isinstance(operation, _INTENDED)
        # Until the state tells, a judged removal may drop a table.
        drops_table = judged
        refused = len(self.refused)
        try:
            drops_table = judged and _drops_table(state, label, removed)
            if self.lost is not None and self.blind is None:
                if undeclared:
                    self.refused.append(
                        _Refused(migration, operation, _RENDER, str(self.lost), restart=self.restart)
                    )
                    return
                if not drops_table:
                    return
            elif not (self.following or drops_table or self.probe and judged):
                return
            routed = self._rendered(migration, state, removed[0])
            if routed is not None:
                holders = _holders(state, routed, removed[1], self.connection) if drops_table else frozenset()
                if self.probe and judged and self.lost is None:
                    self._prove(migration, operation, state, routed, removed)
                if self.follows and operation.allow_migrate_model(self.connection.alias, routed):
                    self.storage.end(routed, removed[1])
                if drops_table:
                    self.drops.append((migration, _Removal(operation, routed, removed[1], holders)))
                return
        except Exception as error:
            self._blinded(migration, error)
        if self.blind and (drops_table or undeclared) and len(self.refused) == refused:
            self.refused.append(_Refused(migration, operation, _RENDER, str(self.blind)))


def check_plan_drops(plan: Sequence[tuple[Migration, bool]], *, using: str) -> None:
    """Drop guard for ``migrate``: refuse a plan whose undeclared drops lose stored data.

    ``migrate`` calls this from ``pre_migrate`` with the plan and alias it is about
    to apply, before any operation runs. The specification's "Drop guard" section
    defines the rule; ``_Walk`` walks the plan. Where data is stored, the walk judges
    only the history the guard judges. An alias that stores nothing holds no data to
    prove: there the walk judges every app's removals, probes nothing, follows no
    rename and renders only at a removal that can drop a table and at the end, and only
    the shared-table rule, which needs no data, applies, from names alone. Only the
    apps whose removals it refuses are then classified, and only the history the guard
    judges is refused. Only where that history is refused does the walk run again,
    following the plan's names to see whether a native operation filled a dropped
    table's name. Whatever the guard itself raises refuses the plan, naming what was raised;
    a refusal names as its cause the first exception the walk caught.
    """
    try:
        _check_plan_drops(plan, using)
    except CommandError:
        raise
    except Exception as error:
        raise CommandError(
            _readable(
                f"the drop guard cannot judge migrate's plan on {using!r} ({type(error).__name__}: {error}). "
                "Nothing was migrated."
            )
        ) from error


def _check_plan_drops(plan: Sequence[tuple[Migration, bool]], using: str) -> None:
    forwards = {
        (migration.app_label, migration.name): migration for migration, backwards in plan if not backwards
    }
    labels = {key[0] for key, migration in forwards.items() if _database_removals(migration.operations)}
    if not labels:
        return
    connection = connections[using]
    probe = not _stores_nothing(connection)
    judged = _guarded(labels) if probe else frozenset(labels)
    if not judged:
        return
    executor = MigrationExecutor(connection)
    if not forwards.keys() <= executor.loader.graph.nodes.keys():
        # Native migrate planned a replaced target on a graph without replacements.
        executor.loader.replace_migrations = False  # type: ignore[attr-defined]
        executor.loader.build_graph()
    policies = _policies() if probe else ()
    walk = _Walk(executor, forwards, judged, probe=probe, follow=probe, policies=policies)
    refused = walk.run()
    if refused and not probe:
        classified = {migration.app_label for migration, *_ in refused}
        guarded = _guarded(classified)
        if any(migration.app_label in guarded for migration, *_ in refused):
            # Follow the plan's names to see whether a native operation filled the
            # name of a table that names alone keep owned at the end.
            walk = _Walk(executor, forwards, judged, probe=probe, follow=True, policies=policies)
            refused = walk.run()
            if unclassified := {migration.app_label for migration, *_ in refused} - classified:
                guarded |= _guarded(unclassified)
        refused = [refusal for refusal in refused if refusal[0].app_label in guarded]
    refused = walk.finished(refused)
    if refused:
        raise _refused(
            "migration drop",
            (
                (
                    *_refusal(refusal.migration, refusal.operation, refusal.refusal, refusal.remedy),
                    refusal.unsafe,
                )
                for refusal in refused
            ),
            " Nothing was migrated.",
        ) from walk.cause


def _forget_history(labels: Iterable[str], *, packages: Mapping[str, Path] | None = None) -> None:
    # Native writer observation can retain paths even when restored package
    # initializers no longer import successfully. Do not execute them to clean
    # their import caches, or leave newly authored ancestor packages cached.
    directories = dict(packages or {})
    for label in labels:
        package = MigrationLoader.migrations_module(label)[0]
        if package is not None and package not in directories:
            directories[package] = _directory(label, missing=True)
    prefixes = tuple(directories)
    for name in tuple(sys.modules):
        if any(prefix and (name == prefix or name.startswith(prefix + ".")) for prefix in prefixes):
            sys.modules.pop(name, None)
    for directory in set(directories.values()):
        for bytecode in (directory / "__pycache__").glob("*.pyc"):
            bytecode.unlink()
    importlib.invalidate_caches()


def reset_migration_history(
    labels: Iterable[str],
    *,
    database: str = DEFAULT_DB_ALIAS,
) -> tuple[tuple[str, ...], int, int]:
    """Consolidate explicitly selected fully applied, model-clean native history.

    Refuse cross-scope dependents and histories routed to another database.
    Recorder changes are transactional and every original file is restored if
    authoring, consistency validation, or the recorder transaction fails.
    """
    labels = tuple(sorted(set(labels)))
    if not labels:
        return labels, 0, 0
    for label in labels:
        global_apps.get_app_config(label)
    connection = connections[database]
    if not connection.features.supports_transactions:
        raise RuntimeError("history reset requires transactional recorder support")
    offline = MigrationLoader(None, ignore_no_migrations=True)
    for alias in _history_aliases(offline, set(labels)):
        if alias != database:
            raise RuntimeError(
                f"selected history is also routed to database {alias!r}; coordinate its cutoff first"
            )
    executor = MigrationExecutor(connection)
    loader = executor.loader
    loader.check_consistent_history(connection)
    if executor.migration_plan(loader.graph.leaf_nodes()):
        raise RuntimeError("history reset requires a fully applied migration graph")
    _check_dependents(loader, set(labels))
    before, after = effective_states(loader, global_apps)
    if MigrationAutodetector(before, after).changes(
        graph=loader.graph, trim_to_apps=set(labels), convert_apps=set(labels)
    ):
        raise RuntimeError("history reset requires a model-clean native graph")
    directories = {label: _directory(label) for label in labels}
    if len({path.resolve() for path in directories.values()}) != len(directories):
        raise RuntimeError("history reset requires distinct native migration packages")
    replaced = [
        directories[label] / f"{name}.py" for label, name in loader.disk_migrations if label in directories
    ]

    def initials() -> list[Migration]:
        fresh_loader = MigrationLoader(None, ignore_no_migrations=True)
        fresh_before, fresh_after = effective_states(fresh_loader, global_apps)
        for key, model in after.models.items():
            if key[0] in labels:
                fresh_after.models[key] = model.clone()
        changes = MigrationAutodetector(fresh_before, fresh_after).changes(
            graph=fresh_loader.graph, trim_to_apps=set(labels), convert_apps=set(labels)
        )
        return [migration for migrations in changes.values() for migration in migrations]

    _record_history(connection, directories, initials, replacing=replaced, exact=True)
    count = MigrationRecorder(connection).migration_qs.filter(app__in=labels).count()
    return labels, len(replaced), count


def _record_history(
    connection: BaseDatabaseWrapper,
    directories: Mapping[str, Path],
    author: Callable[[], Iterable[Migration]],
    *,
    replacing: Iterable[Path] = (),
    exact: bool = False,
) -> list[tuple[str, str]]:
    """Replace the history of ``directories``' labels and record it as applied, all or nothing.

    Remove the ``replacing`` files, write the migrations ``author`` then returns, each only where
    no file of its name exists, record exactly the labels' migration nodes as applied on
    ``connection`` and remove the labels' other rows there, in one transaction that ends with
    Django's consistency check. On any failure every replaced file is restored with its bytes
    and permissions, and the files this call wrote are removed. With ``exact``, as for history
    reset, every other file that appeared in the packages meanwhile is removed too, restoring
    them exactly; without it a file another process wrote there is never removed. Return the
    removed rows, sorted.
    """
    labels = set(directories)
    baseline = {path for directory in directories.values() for path in directory.glob("*.py")}
    original = {path: (path.read_bytes(), stat.S_IMODE(path.stat().st_mode)) for path in replacing}
    written: list[Path] = []
    try:
        for path in original:
            path.unlink()
        _forget_history(labels)
        for migration in author():
            writer = MigrationWriter(migration, include_header=False)
            path = Path(writer.path)
            # As native makemigrations does, a package it writes into is a package.
            for target, content in ((path.parent / "__init__.py", b""), (path, writer.as_string().encode())):
                if target.name == "__init__.py" and target.exists():
                    continue
                atomic_write(target, content, exclusive=True)
                written.append(target)
        _forget_history(labels)
        fresh = MigrationExecutor(connection).loader
        nodes = {key for key in fresh.graph.nodes if key[0] in labels}
        recorder = MigrationRecorder(connection)
        with transaction.atomic(using=connection.alias):
            applied = set(recorder.applied_migrations())
            for label, name in sorted(nodes - applied):
                recorder.record_applied(label, name)
            removed = sorted(key for key in applied - nodes if key[0] in labels)
            for label, name in removed:
                recorder.record_unapplied(label, name)
            fresh.check_consistent_history(connection)
    except BaseException:
        if exact:
            written.extend(
                path
                for directory in directories.values()
                for path in directory.glob("*.py")
                if path not in baseline
            )
        for path in reversed(written):
            path.unlink(missing_ok=True)
        for path, (content, mode) in original.items():
            atomic_write(path, content, mode=mode)
        _forget_history(labels)
        raise
    return removed


# The plain schema operations whose effect the adoption comparison reads back, by exact class:
# a subclass, such as IntendedRemoveField, or any custom operation is not one of them.
_SCHEMA_OPERATIONS: Final = frozenset(
    {
        model_operations.CreateModel,
        model_operations.DeleteModel,
        model_operations.RenameModel,
        model_operations.AlterModelTable,
        model_operations.AlterModelTableComment,
        model_operations.AlterUniqueTogether,
        model_operations.AlterIndexTogether,
        model_operations.AlterOrderWithRespectTo,
        model_operations.AlterModelOptions,
        model_operations.AlterModelManagers,
        model_operations.AddIndex,
        model_operations.RemoveIndex,
        model_operations.RenameIndex,
        model_operations.AddConstraint,
        model_operations.RemoveConstraint,
        model_operations.AlterConstraint,
        field_operations.AddField,
        field_operations.RemoveField,
        field_operations.AlterField,
        field_operations.RenameField,
    }
)
_AUTO_FIELDS: Final = frozenset({"AutoField", "BigAutoField", "SmallAutoField"})
_ADOPT = "makemigrations --adopt"
_NOTHING = "Nothing was written or recorded."


class _Candidate(NamedTuple):
    """A label whose database records history that none of its migration files hold."""

    label: str
    alias: str
    files: tuple[str, ...]
    rows: tuple[str, ...]


def _databases() -> dict[tuple[Any, ...], tuple[str, ...]]:
    """Each distinct database the configured aliases reach, with its aliases, sorted.

    Aliases that name one database, such as a mirror of the default one, are one database
    here: its recorder rows are read once, and it is locked and adopted once.
    """
    databases: dict[tuple[Any, ...], list[str]] = {}
    for alias in sorted(connections):
        try:
            identity = database_identity(connections[alias])
        except DatabaseError as error:
            raise CommandError(f"{_ADOPT}: cannot read database {alias!r}: {error}") from error
        databases.setdefault(identity, []).append(alias)
    return {identity: tuple(aliases) for identity, aliases in databases.items()}


def _adoption_candidates(loader: MigrationLoader, labels: Sequence[str]) -> list[_Candidate]:
    """The labels to adopt, or a refusal naming every label that cannot be.

    A recorded row matches when it names one of the label's migration files, or a migration a
    file's ``replaces`` lists. A label without managed models has nothing to compare and is
    left as it is. A database is adopted through the first of its aliases the router sends
    the label to.
    """
    rows: dict[str, dict[tuple[str, ...], set[str]]] = {}
    for aliases in _databases().values():
        try:
            applied = MigrationRecorder(connections[aliases[0]]).applied_migrations()
        except DatabaseError as error:
            raise CommandError(f"{_ADOPT}: cannot read database {aliases[0]!r}: {error}") from error
        for app, name in applied:
            rows.setdefault(app, {}).setdefault(aliases, set()).add(name)
    candidates = []
    refusals = []
    for label in labels:
        recorded = rows.get(label)
        models = [
            model
            for model in global_apps.get_app_config(label).get_models()
            if model._meta.managed and not model._meta.proxy
        ]
        if not recorded or not models:
            continue
        files = sorted(name for app, name in loader.disk_migrations if app == label)
        matching = set(files) | {
            name
            for file in files
            for app, name in loader.disk_migrations[label, file].replaces
            if app == label
        }
        routed = {
            aliases: next(
                (alias for alias in aliases if any(router.allow_migrate_model(alias, m) for m in models)),
                None,
            )
            for aliases in recorded
        }
        if stray := sorted(aliases[0] for aliases, alias in routed.items() if alias is None):
            refusals.append(
                f"{label}: database {', '.join(map(repr, stray))} records its migrations, "
                "but the router sends it no model of it"
            )
            continue
        if len(recorded) > 1:
            refusals.append(
                f"{label}: databases {', '.join(sorted(repr(aliases[0]) for aliases in recorded))} all "
                "record its migrations; adopt it on one database at a time"
            )
            continue
        ((aliases, names),) = recorded.items()
        alias = routed[aliases]
        assert alias is not None
        orphans = sorted(names - matching)
        if not orphans:
            continue
        if len(orphans) < len(names):
            refusals.append(
                f"{label}: database {alias!r} records {', '.join(orphans)}, which no migration file of it "
                "holds; restore those files, or remove those rows explicitly"
            )
            continue
        unreadable = [
            f"{label}.{file}: {type(operation).__name__}"
            for file in files
            for operation in loader.disk_migrations[label, file].operations
            if type(operation) not in _SCHEMA_OPERATIONS
        ]
        if unreadable:
            refusals.append(
                f"{', '.join(unreadable)} cannot be read back from the database; migrate {label} by hand"
            )
            continue
        candidates.append(_Candidate(label, alias, tuple(files), tuple(orphans)))
    if refusals:
        raise CommandError(f"{_ADOPT}: cannot adopt:\n  " + "\n  ".join(refusals) + f"\n{_NOTHING}")
    return candidates


class _Adoption(NamedTuple):
    """What an adoption did, or would do under ``dry_run``: a report line per adopted label,
    and the labels whose initial migration it writes."""

    lines: tuple[str, ...]
    initial: frozenset[str]


def _adopt_history(labels: Iterable[str], *, dry_run: bool = False) -> _Adoption:
    """Adopt each authoring label whose database records history none of its files hold.

    A label without files gets its initial migration, named ``adopted`` and written as native
    ``makemigrations`` writes it; a label whose files hold only plain schema operations keeps
    them. Either way the state those migrations reach is created beside the real tables under
    reference names, inside a transaction that is always rolled back, and both sides are read
    through the backend's introspection. On a match the label's migrations are recorded as
    applied and its other rows removed, in one transaction with file rollback; on a difference
    nothing is written or recorded, and the refusal lists every difference.
    """
    selected = sorted(set(labels) & set(authoring_labels()))
    try:
        loader = MigrationLoader(None, ignore_no_migrations=True)
    except NodeNotFoundError as error:
        missing, dependent = error.node[0], getattr(error.origin, "app_label", error.origin)
        raise CommandError(
            f"{_ADOPT}: {error}. The migration files of {missing} are gone while {dependent} still "
            f"depends on them: restore the files of {missing}, or remove those of {dependent} too so "
            f"that both are adopted. {_NOTHING}"
        ) from error
    candidates = _adoption_candidates(loader, selected)
    if not candidates:
        return _Adoption((), frozenset())
    database = {alias: identity for identity, aliases in _databases().items() for alias in aliases}
    if len({database[candidate.alias] for candidate in candidates}) > 1:
        aliases = sorted({candidate.alias for candidate in candidates})
        raise CommandError(
            f"{_ADOPT}: databases {', '.join(map(repr, aliases))} each need adopting; "
            f"adopt one database at a time, naming its labels. {_NOTHING}"
        )
    connection = connections[candidates[0].alias]
    if not connection.features.can_rollback_ddl:
        raise CommandError(
            f"{_ADOPT}: database {connection.alias!r} cannot roll back schema changes, "
            f"so its tables cannot be compared. {_NOTHING}"
        )
    if connection.in_atomic_block:
        raise CommandError(f"{_ADOPT}: requires an independent autocommit connection. {_NOTHING}")
    adopted = {candidate.label for candidate in candidates}
    new = frozenset(candidate.label for candidate in candidates if not candidate.files)
    before, after = effective_states(loader, global_apps)
    initials: list[Migration] = []
    if new:
        # The autodetector consumes the indexes and constraints of the state it is given.
        detector = MigrationAutodetector(
            before.clone(), after.clone(), MigrationQuestioner(specified_apps=set(new))
        )
        changes = detector.changes(
            graph=loader.graph,
            trim_to_apps=set(new),
            convert_apps=set(new),
            # Not 0001_initial: an old row of that name would read as this migration applied,
            # and an adoption interrupted after writing it could not be told apart and resumed.
            migration_name="adopted",
        )
        if needed := sorted(set(changes) - new):
            raise CommandError(_needed(new, needed))
        initials = [migration for label in sorted(changes) for migration in changes[label]]
    # The state the adopted labels' migrations reach: the new initials reach the composed models.
    models = {key: model.clone() for key, model in before.models.items() if key[0] not in new}
    models.update({key: model.clone() for key, model in after.models.items() if key[0] in new})
    state = ProjectState(models, real_apps=before.real_apps)
    if differences := _differences(connection, state, adopted):
        raise CommandError(
            f"{_ADOPT}: database {connection.alias!r} differs from the migrations of "
            f"{', '.join(sorted(adopted))}:\n  " + "\n  ".join(differences) + "\n"
            "Migrate or restore the database to the shape of those migrations, restore the labels' "
            "committed migration files, or point the host at a database without their history. " + _NOTHING
        )
    recorded = {
        candidate.label: candidate.files
        or tuple(migration.name for migration in initials if migration.app_label == candidate.label)
        for candidate in candidates
    }
    removed: list[tuple[str, str]] = [
        (candidate.label, row) for candidate in candidates for row in candidate.rows
    ]
    if not dry_run:
        directories = {label: _directory(label, missing=True) for label in sorted(adopted)}
        try:
            removed = _record_history(connection, directories, lambda: initials)
        except InconsistentMigrationHistory as error:
            raise CommandError(f"{_ADOPT}: {error} {_NOTHING}") from error
        except DatabaseError as error:
            # Such as SQLite's "database is locked" when a concurrent run holds it.
            raise CommandError(
                f"{_ADOPT}: cannot record the adoption on database {connection.alias!r}: {error}; "
                f"run again. {_NOTHING}"
            ) from error
        except FileExistsError as error:
            raise CommandError(
                f"{_ADOPT}: {error.filename} was written by another run first; run again. {_NOTHING}"
            ) from error
    verb = "would adopt" if dry_run else "adopted"
    return _Adoption(
        tuple(
            f"{verb} {candidate.label} on database {connection.alias!r}: "
            f"{', '.join(recorded[candidate.label])} recorded as applied; rows removed: "
            + (", ".join(name for label, name in removed if label == candidate.label) or "none")
            for candidate in candidates
        ),
        new,
    )


def _needed(new: frozenset[str], needed: Sequence[str]) -> str:
    """The refusal for initial migrations of ``new`` labels that need ``needed`` labels' changes.

    An app that extends a model of a new label puts its fields there, which the database lacks
    until that app's own migration exists; only taking it out lets the label be adopted first.
    """
    labels = {config.name: config.label for config in global_apps.get_app_configs()}
    extending = sorted(
        {
            labels[app]
            for label in new
            for model in global_apps.get_app_config(label).get_models()
            for _, app in vars(model).get("compose_contributed_field_origins", ())
            if labels.get(app) in needed
        }
    )
    others = [label for label in needed if label not in extending]
    reasons = []
    if extending:
        reasons.append(
            f"{', '.join(extending)} extends models of {', '.join(sorted(new))}, whose database has no "
            f"storage for what it adds yet: take {', '.join(extending)} out of the composition, run "
            "again so that they are adopted, then add it back"
        )
    if others:
        reasons.append(
            f"the initial migrations of {', '.join(sorted(new))} also need unwritten changes to "
            f"{', '.join(others)}: write and apply those first"
        )
    return f"{_ADOPT}: {'; '.join(reasons)}. {_NOTHING}"


def _reference_name(name: str, limit: int | None) -> str:
    """A deterministic reference name for storage named ``name``, within ``limit``.

    It keeps the end of ``name``, where Django's introspection reads an index's kind.
    """
    prefix = f"ca{names_digest(name, length=8)}_"
    return prefix + (name if limit is None else name[max(0, len(name) - (limit - len(prefix))) :])


def _reference_copy(item: Any, limit: int | None) -> Any:
    clone = item.clone()
    clone.name = _reference_name(item.name, limit)
    return clone


class _Table(NamedTuple):
    """What a backend's introspection reports of one table, with reference names mapped back."""

    info: dict[str, Any]
    columns: dict[str, dict[str, Any]]
    primary_key: tuple[str, ...]
    relations: dict[str, tuple[Any, ...]]
    shapes: Counter[tuple[Any, ...]]
    names: frozenset[str]
    # PostgreSQL only: each column's type with its modifiers, and each index and constraint
    # definition without its own name.
    types: dict[str, str]
    definitions: Counter[str]


def _differences(connection: BaseDatabaseWrapper, state: ProjectState, labels: set[str]) -> list[str]:
    """Each difference between the database and the tables ``state`` gives ``labels``, sorted.

    The labels' tables are created under reference names for every explicit storage name,
    inside a transaction that is always rolled back, and both sides are read through the
    backend's introspection; objects are paired through the model.
    """
    limit = connection.ops.max_name_length()
    reference = ProjectState(
        {key: model.clone() for key, model in state.models.items()}, real_apps=state.real_apps
    )
    real_apps = state.apps
    keys = []
    explicit: dict[str, tuple[str, ...]] = {}
    for key in sorted(state.models):
        model = real_apps.get_model(*key)
        if key[0] not in labels or model._meta.proxy or not model._meta.managed:
            continue
        if split_identifier(model._meta.db_table)[0]:
            raise CommandError(
                f"{_ADOPT}: {model._meta.label} names its table with a schema, "
                f"{model._meta.db_table!r}; migrate {key[0]} by hand. {_NOTHING}"
            )
        keys.append(key)
        explicit[model._meta.db_table] = tuple(
            item.name if limit is None else item.name[:limit]
            for item in (*model._meta.indexes, *model._meta.constraints)
        )
        options = reference.models[key].options
        options["db_table"] = _reference_name(model._meta.db_table, limit)
        for option in ("indexes", "constraints"):
            options[option] = [_reference_copy(item, limit) for item in options.get(option, ())]
        fields = reference.models[key].fields
        for name, field in tuple(fields.items()):
            if field.many_to_many and field.db_table:
                clone = field.clone()
                clone.db_table = _reference_name(field.db_table, limit)
                fields[name] = clone
    reference_apps = reference.apps
    pairs = []
    for key in keys:
        model, twin = real_apps.get_model(*key), reference_apps.get_model(*key)
        pairs.append((model._meta.db_table, twin._meta.db_table))
        for field in model._meta.local_many_to_many:
            through = field.remote_field.through
            if through._meta.auto_created:
                twin_field = twin._meta.get_field(field.name)
                pairs.append((through._meta.db_table, twin_field.remote_field.through._meta.db_table))
    back = {twin_table: table for table, twin_table in pairs}
    # SQLite cannot disable foreign key checks inside a transaction, so it is disabled first.
    disabled = connection.disable_constraint_checking()
    try:
        with transaction.atomic(using=connection.alias):
            if connection.vendor == "postgresql":
                with connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '10s'")
            with connection.schema_editor(atomic=False) as editor:
                for key in keys:
                    editor.create_model(reference_apps.get_model(*key))
            # Read only after the editor has run its deferred statements, such as foreign keys.
            with connection.cursor() as cursor:
                differences = _compare(connection, cursor, pairs, back, explicit)
            transaction.set_rollback(True, using=connection.alias)
    except DatabaseError as error:
        raise CommandError(
            f"{_ADOPT}: cannot create the tables of {', '.join(sorted(labels))} to compare them "
            f"on database {connection.alias!r}: {error}. {_NOTHING}"
        ) from error
    finally:
        if disabled:
            connection.enable_constraint_checking()
    return differences


def _compare(
    connection: BaseDatabaseWrapper,
    cursor: Any,
    pairs: Sequence[tuple[str, str]],
    back: Mapping[str, str],
    explicit: Mapping[str, tuple[str, ...]],
) -> list[str]:
    introspection = connection.introspection
    tables = {info.name: info for info in introspection.get_table_list(cursor)}
    rename = _renaming(cursor, back) if connection.vendor == "postgresql" else None
    lines = []
    for table, twin_table in pairs:
        if table not in tables:
            lines.append(f"{table}: missing")
            continue
        actual = _table(connection, cursor, tables[table], back, rename)
        expected = _table(connection, cursor, tables[twin_table], back, rename)
        lines.extend(
            f"{table}: {fact} {actual.info.get(fact)!r}, expected {expected.info.get(fact)!r}"
            for fact in sorted(actual.info.keys() | expected.info.keys())
            if actual.info.get(fact) != expected.info.get(fact)
        )
        for column in sorted(actual.columns.keys() | expected.columns.keys()):
            have, want = actual.columns.get(column), expected.columns.get(column)
            if have is None or want is None:
                lines.append(f"{table}.{column}: {'missing' if have is None else 'unexpected'}")
                continue
            lines.extend(
                f"{table}.{column}: {fact} {_shown(have.get(fact))}, expected {_shown(want.get(fact))}"
                for fact in sorted(have.keys() | want.keys())
                if have.get(fact) != want.get(fact)
            )
            if (have_type := actual.types.get(column)) != (want_type := expected.types.get(column)):
                lines.append(f"{table}.{column}: type {have_type}, expected {want_type}")
        if actual.primary_key != expected.primary_key:
            lines.append(
                f"{table}: primary key ({', '.join(actual.primary_key)}), "
                f"expected ({', '.join(expected.primary_key)})"
            )
        for column in sorted(actual.relations.keys() | expected.relations.keys()):
            have_relation, want_relation = actual.relations.get(column), expected.relations.get(column)
            if have_relation != want_relation:
                lines.append(
                    f"{table}.{column}: foreign key {_relation(have_relation)}, "
                    f"expected {_relation(want_relation)}"
                )
        if rename is not None:
            # PostgreSQL's own definitions: conditions, expressions, opclasses, include, deferral.
            for definition, count in sorted((expected.definitions - actual.definitions).items()):
                lines.extend(f"{table}: {definition} missing" for _ in range(count))
            for definition, count in sorted((actual.definitions - expected.definitions).items()):
                lines.extend(f"{table}: {definition} unexpected" for _ in range(count))
        else:
            for shape, count in sorted((expected.shapes - actual.shapes).items(), key=repr):
                lines.extend(f"{table}: {_shape(shape)} missing" for _ in range(count))
            for shape, count in sorted((actual.shapes - expected.shapes).items(), key=repr):
                lines.extend(f"{table}: {_shape(shape)} unexpected" for _ in range(count))
        lines.extend(
            f"{table}: index or constraint {name!r} missing"
            for name in explicit.get(table, ())
            if name not in actual.names
        )
    return sorted(lines)


def _renaming(cursor: Any, back: Mapping[str, str]) -> Callable[[str], str]:
    """Rewrite PostgreSQL's rendering of each reference table name to its real table's.

    Both names are rendered as PostgreSQL renders identifiers, and a reference name is only
    replaced where it stands as a whole identifier.
    """
    twins = sorted(back, key=len, reverse=True)
    cursor.execute(
        "SELECT quote_ident(name) FROM unnest(%s::text[]) WITH ORDINALITY AS t(name, n) ORDER BY n",
        [[*twins, *(back[twin] for twin in twins)]],
    )
    quoted = [row[0] for row in cursor.fetchall()]
    names = dict(zip(quoted[: len(twins)], quoted[len(twins) :], strict=True))
    if not names:
        return lambda definition: definition
    pattern = re.compile(r'(?<![\w$"])(' + "|".join(map(re.escape, names)) + r')(?![\w$"])')
    return lambda definition: pattern.sub(lambda match: names[match[1]], definition)


def _definitions(
    cursor: Any, table: str, rename: Callable[[str], str]
) -> tuple[dict[str, str], Counter[str]]:
    """PostgreSQL's type of each column of ``table``, with its modifiers, and the definition of
    each index and constraint on it, without the object's own name."""
    cursor.execute(
        "SELECT attname, format_type(atttypid, atttypmod) FROM pg_attribute "
        "WHERE attrelid = %s::regclass AND attnum > 0 AND NOT attisdropped",
        [table],
    )
    types = dict(cursor.fetchall())
    definitions: Counter[str] = Counter()
    cursor.execute(
        "SELECT quote_ident(c.relname), pg_get_indexdef(i.indexrelid) FROM pg_index i "
        "JOIN pg_class c ON c.oid = i.indexrelid WHERE i.indrelid = %s::regclass",
        [table],
    )
    for own, definition in cursor.fetchall():
        definitions[rename(definition.replace(f" INDEX {own} ON ", " INDEX ON ", 1))] += 1
    cursor.execute(
        "SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conrelid = %s::regclass", [table]
    )
    for (definition,) in cursor.fetchall():
        definitions["constraint " + rename(definition)] += 1
    return types, definitions


def _table(
    connection: BaseDatabaseWrapper,
    cursor: Any,
    info: Any,
    back: Mapping[str, str],
    rename: Callable[[str], str] | None = None,
) -> _Table:
    introspection = connection.introspection
    name = info.name
    columns = {}
    for column in introspection.get_table_description(cursor, name):
        facts = column._asdict()
        del facts["name"]
        try:
            facts["family"] = introspection.get_field_type(column.type_code, column)
        except KeyError:
            facts["family"] = None
        if facts["family"] in _AUTO_FIELDS:
            # A serial column and an identity column are the same auto field.
            facts.pop("default", None)
            facts.pop("is_autofield", None)
        columns[column.name] = facts
    relations: dict[str, tuple[Any, ...]] = {}
    relation: tuple[Any, ...]
    for column, relation in introspection.get_relations(cursor, name).items():
        # Django 6.1 reports (target column, target table, database on-delete action).
        relations[column] = (back.get(relation[1], relation[1]), relation[0], *relation[2:])
    constraints = introspection.get_constraints(cursor, name)
    shapes: Counter[tuple[Any, ...]] = Counter()
    for constraint in constraints.values():
        foreign_key = constraint.get("foreign_key")
        if foreign_key:
            foreign_key = (back.get(foreign_key[0], foreign_key[0]), *foreign_key[1:])
        shapes[
            (
                tuple(constraint.get("columns") or ()),
                bool(constraint.get("primary_key")),
                bool(constraint.get("unique")),
                foreign_key,
                bool(constraint.get("check")),
                bool(constraint.get("index")),
                constraint.get("type"),
                tuple(constraint.get("orders") or ()),
            )
        ] += 1
    table_info = info._asdict()
    del table_info["name"]
    types, definitions = (
        _definitions(cursor, connection.ops.quote_name(name), rename) if rename else ({}, Counter())
    )
    return _Table(
        table_info,
        columns,
        tuple(introspection.get_primary_key_columns(cursor, name) or ()),
        relations,
        shapes,
        frozenset(constraints),
        types,
        definitions,
    )


def _shown(value: Any) -> str:
    return getattr(value, "__name__", None) or repr(value)


def _relation(relation: tuple[Any, ...] | None) -> str:
    if relation is None:
        return "none"
    table, column, *rest = relation
    return f"{table}.{column}" + "".join(f" on delete {_shown(action)}" for action in rest if action)


def _shape(shape: tuple[Any, ...]) -> str:
    columns, primary_key, unique, foreign_key, check, index, kind, orders = shape
    kinds = [
        word
        for word, present in (
            ("primary key", primary_key),
            ("unique", unique and not primary_key),
            ("check", check),
            ("index", index),
            ("foreign key", foreign_key),
        )
        if present
    ]
    described = f"{' '.join(kinds) or 'constraint'} ({', '.join(columns)})"
    if foreign_key:
        described += f" -> {'.'.join(foreign_key)}"
    if index and kind not in (None, "idx"):
        described += f" using {kind}"
    if any(order != "ASC" for order in orders):
        described += f" ordered {' '.join(orders)}"
    return described


def _history_aliases(loader: MigrationLoader, labels: set[str]) -> tuple[str, ...]:
    """Include historical model routes and native database-operation hints.

    Follow nested database operations through their native state transitions.
    Custom database behavior without a provable native route includes all aliases.
    """
    aliases: set[str] = set()
    model_labels: set[str] = set()

    def include(state: ProjectState) -> None:
        for model in state.apps.get_models():
            if model._meta.app_label in labels:
                model_labels.add(model._meta.app_label)
                aliases.update(
                    alias for alias in connections if Operation().allow_migrate_model(alias, model)
                )

    def include_operations(operations: Iterable[Operation], label: str, state: ProjectState) -> None:
        include(state)
        for operation in operations:
            forwards = type(operation).database_forwards
            if (
                isinstance(operation, SeparateDatabaseAndState)
                and forwards is SeparateDatabaseAndState.database_forwards
            ):
                include_operations(operation.database_operations, label, state.clone())
            elif isinstance(operation, (RunSQL, RunPython)) and forwards in (
                RunSQL.database_forwards,
                RunPython.database_forwards,
            ):
                aliases.update(
                    alias for alias in connections if router.allow_migrate(alias, label, **operation.hints)
                )
            elif (
                not _native(operation)
                or type(operation).allow_migrate_model is not Operation.allow_migrate_model
            ):
                aliases.update(connections)
            operation.state_forwards(label, state)
            include(state)

    for node, migration in sorted(loader.graph.nodes.items()):
        if node[0] in labels:
            state = loader.project_state(nodes=[node], at_end=False)
            include_operations(migration.operations, node[0], state)
    aliases.update(
        alias
        for alias in connections
        if any(router.allow_migrate(alias, label) for label in labels - model_labels)
    )
    return tuple(sorted(aliases))


def _check_dependents(loader: MigrationLoader, labels: set[str]) -> None:
    for key in sorted(loader.graph.nodes):
        if key[0] not in labels and any(node[0] in labels for node in loader.graph.forwards_plan(key)):
            raise RuntimeError(
                f"cross-app dependent retained migration {key!r} depends on retiring history; "
                "include its app in the cutoff scope, or squash or rebase dependents first"
            )


def _fully_applied(labels: set[str], aliases: Iterable[str]) -> None:
    for alias in aliases:
        connection = connections[alias]
        executor = MigrationExecutor(connection)
        loader = executor.loader
        loader.check_consistent_history(connection)
        targets = [node for node in loader.graph.leaf_nodes() if node[0] in labels]
        if executor.migration_plan(targets):
            raise RuntimeError(f"history retirement requires fully applied history on database {alias!r}")


def retire_history(label: str, *, purge: bool = False) -> None:
    """Retire a disabled label only after all routed configured databases agree.

    Purge authors a native final migration, applies only the label's own history on
    every routed alias, and then runs the same retirement proof. Another app's
    unapplied migration in that chain belongs to ``migrate`` and its drop guard. A
    failed application leaves durable history for retry; it never records
    retirement prematurely.
    """
    require_serving_mode()
    output = Path(settings.COMPOSE_OUTPUT_DIR)
    with receipt_lock(output):
        receipt = read_receipt(output)
        if receipt is None:
            raise RuntimeError("History retirement requires a composed receipt")
        if label in receipt.RETIRED_LABELS:
            return
        if label not in receipt.HISTORY_LABELS:
            raise RuntimeError(f"Unknown history label {label!r}")
        global_apps.get_app_config(label)
        if label not in history_only_labels():
            raise RuntimeError(f"{label!r} must be history-only before retirement")
        loader = MigrationLoader(None, ignore_no_migrations=True)
        _check_dependents(loader, {label})
        aliases = _history_aliases(loader, {label})
        if purge:
            before, after = effective_states(loader, global_apps, purge=frozenset({label}))
            changes = MigrationAutodetector(before, after).changes(
                graph=loader.graph, trim_to_apps={label}, migration_name=_PURGE
            )
            removals = tuple(_changed_removals(before, changes))
            if shared := _shared_table_drops(removals, after, sorted(connections), catalog=True):
                raise _refused("autodetected drop", (refusal[1:] for refusal in shared))
            for migration in changes.get(label, ()):
                writer = MigrationWriter(migration, include_header=False)
                path = Path(writer.path)
                if path.exists():
                    raise RuntimeError(f"Refusing to overwrite native purge migration {path}")
                atomic_write(path, writer.as_string().encode(), exclusive=True)
            _forget_history({label})
            for alias in aliases:
                executor = MigrationExecutor(connections[alias])
                executor.loader.check_consistent_history(connections[alias])
                targets = executor.loader.graph.leaf_nodes(label)
                plan = executor.migration_plan(targets)
                # A full migrate would reach the purge and be refused; name each app's
                # last pending migration of the chain as a targeted migrate instead.
                foreign = {node.app_label: node.name for node, _ in plan if node.app_label != label}
                planned = [node for node, _ in plan]
                if unready := [
                    f"{app}.{name}"
                    for app, name in sorted(foreign.items())
                    if not _restartable(executor, planned, executor.loader.graph.nodes[app, name])
                ]:
                    raise RuntimeError(
                        f"purge applies only {label!r} history, and native migrate could not start after "
                        + ", ".join(unready)
                        + " in the rest of its chain: order the history so that the state renders there"
                    )
                if foreign:
                    raise RuntimeError(
                        f"purge applies only {label!r} history; first apply the rest of its chain with "
                        + "; ".join(_migrate(alias, app, name) for app, name in sorted(foreign.items()))
                    )
                executor.migrate(targets, plan=plan)
        _fully_applied({label}, aliases)
        loader = MigrationLoader(None, ignore_no_migrations=True)
        _check_dependents(loader, {label})
        before, after = effective_states(loader, global_apps)
        if MigrationAutodetector(before, after).changes(graph=loader.graph, trim_to_apps={label}):
            raise RuntimeError("History retirement requires model-clean history")
        update_receipt(output, retired_labels=tuple(sorted({*receipt.RETIRED_LABELS, label})), locked=True)
