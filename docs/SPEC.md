# Contract details

This is the current contract for django-compose. For a compact map of commands,
Python entry points and app hooks, start with the [API overview](api.md).
For runnable examples, use the [quick start](quickstart.md) and
[project configuration](configuration.md). [Compatibility](dependencies.md)
defines supported versions and platforms.

- [Terms](#terms)
- [Model declarations](#model-declarations)
- [Application selection](#application-selection)
- [Package metadata](#package-metadata)
- [Settings and snapshots](#settings-and-snapshots)
- [Setup lifecycle](#setup-lifecycle)
- [Integration protocols](#integration-protocols)
- [Generated output and freshness](#generated-output-and-freshness)
- [Artifact access](#artifact-access)
- [Native history](#native-history)
- [Database preparation and readiness](#database-preparation-and-readiness)
- [Typing and import boundaries](#typing-and-import-boundaries)

## Terms

- A **source model** is an abstract `Composable` declaration that requests a
  concrete identity. An **extension class** contributes another abstract base to
  a selected source model; the composition-query API calls it a *donor*.
- A **generated model** is the concrete Django class emitted into the project's
  generated package. Application code obtains it through Django's app registry.
- A **root app** is a project-authored `INSTALLED_APPS` entry. A **component** is a
  Python distribution participating in the optional selection group.
  Each component currently provides one Django app. Distribution names, Python
  import paths and native app identities remain distinct.
- A **snapshot** is the immutable set of composition inputs and their digest.
  The digest covers each selected component's resolved `path`, so a component
  that moves (an editable install replacing a site-packages copy, or a moved
  checkout) changes it even when its bytes are identical.
  A **build record**, represented by `serving.Receipt`, records generated-file
  hashes and retained migration labels in the generated package.
- A **history-only app** retains a Django app label for migrations after the
  source app is deselected. Its generated *tombstone config* loads no old models.

## Model declarations

`django_compose.models.Composable` is a native abstract Django model. Its class
keywords are:

| Keyword | Declaration | Inherited through abstract Python bases |
| --- | --- | --- |
| `concrete=True` | Generate a new concrete model identity | No |
| `extends="label.Model"` | Contribute an extension class to that identity | No |
| `extends=AbstractBase` | Contribute it to every source model inheriting from that class | No |
| `inherits="label.Model"` | Generate a concrete child of a multi-table parent | No |
| `demands="label.Model"` | Require this concrete ancestor | Yes |

`concrete`, `extends` and `inherits` are mutually exclusive, including an explicit
`concrete=False`. `inherits` implies concrete; it cannot repeat `concrete`.
`demands` can accompany any declaration or none. References use Django's lazy
`app_label.Model` form. `extends` alone also takes a class, which must be an abstract
model that declares no concrete identity. Invalid combinations or references fail at native class
creation, including factories passing keywords to `type()`.

Every declaration must explicitly set `Meta.abstract = True`. The keywords store
`compose_concrete`, `compose_extends`, `compose_inherits` and `compose_demands`
facts; they do not replace Django's `ModelBase` or infer native abstractness.
Only `demands` propagates as a declaration requirement through the MRO.

Discovery reads each selected AppConfig's native `models_module` exports,
including model packages and custom `import_models()` hooks. Foreign reexports,
ordinary native models and abstract helpers carrying only inherited concrete or
extension markers do not become declarations. A concrete class with its own
composition markers is rejected.

An extension of a class applies to each source model whose declaration is a subclass of
it, except where the declaration or a concrete ancestor already has that extension. A
class no source model inherits from is valid and contributes nothing.

Generated bases are the extensions of a class, then those naming the model, each in
selected app/declaration order, the source model, then its concrete parent. An extension
that subclasses another one precedes it. Django clones fields and resolves the
native method-resolution order. Shared abstract ancestry contributes once. The
first extension manager overrides a source manager; distinct extensions
claiming one manager name fail. Field-name, attname, same-table database-column,
field/manager and parent-field redeclaration collisions fail. Native generated
metadata also checks inherited and automatically created managers and refuses
integration literals that replace structural fields, including implicit MTI
parent links and their attnames, before artifact hooks or ready callbacks.
Unknown targets,
parent or module dependency cycles, and unmet ancestor demands fail explicitly.

The generated class has the source's docstring, or an empty one when the source has
none. Extension and parent docstrings are not used.

The source's `Meta` is preserved. Extension classes may author native
`constraints`, `abstract` and `app_label` options; other authored native options
are refused. Constraint selection preserves shared ancestry and rejects duplicate
effective names using Django's interpolation rules.

`ModelComposition` exposes `ordered_models`, `models_by_label`, `donors(source)`,
`parent(source)`, `contributed_fields(source)` and
`contributed_field_origins(source)`. Generated models expose
`compose_contributed_field_origins` as sorted `(field_name, declaring_app_name)`
pairs. The methods taking a source also accept its generated model. See
[model examples](models.md) for usage.

`django_compose.inheritance` reads Django's multi-table inheritance metadata and rows for
any loaded model. Its [guide](models.md#find-a-models-children-and-parents) states the
rules for proxies, unmanaged models, several parents, caches and database routing.

## Application selection

`django_compose.snapshot.app_entries(entries) -> tuple[Entry, ...]` normalizes an
already ordered selection using native `AppConfig.create`. It accepts native
app/config strings and previously normalized `Entry` values, preserves explicit
config classes, and rejects config instances or duplicate native identities and
labels. It does not expand dependencies.

The base `django_compose.components.enabled_apps(roots, *, group=None) -> Closure`
uses a nonempty group for distribution activation. Without a group it skips
distribution metadata and the roots are the whole selection. An explicitly
empty or invalid group fails. Its frozen result has
`entries: tuple[str, ...]` in dependency order, `roots: tuple[str, ...]` of authored
root app names, and `required: frozenset[str]` of dependency-only app names.
`components: Mapping[str, str]` maps selected canonical distribution names to
their native app names. `dependencies` maps selected native app names to ordered
direct dependency app names. These mappings are immutable.
Each exact app/config entry is resolved once per call; later calls resolve afresh.

Each participating distribution declares exactly one group entry point, keyed
by native `AppConfig.name`, whose value is a native app/config string. Active
installed `Requires-Dist` requirements evaluated with `extra=""` select providers
in the same group; they are the only dependency declaration followed. Other Django
apps a component uses are the project's to list among its roots.
Explicit root configs override dependency defaults. A plain root outside the
group has no metadata-based activation expansion. Installation alone never
activates a component or an optional extra. A component can contain only resources:
an importable app package is sufficient, with no custom AppConfig, models or hooks.
App-less and multi-app components are outside the current selection contract.

With a group, a root without a provider whose app directory holds a `pyproject.toml`
naming a `[project]` that is not installed fails, naming the package; an unreadable
document fails too. An installed project outside the group, a document that another
installed distribution records as its file, and one without a project name leave it an
ordinary Django app. Parent directories are not searched.

`sources.distribution_file(distribution, name, *, project=None) -> Path` returns the
file `RECORD` lists as `name`. When an editable install does not list it, it returns
`project`, by default `name`, in the PEP 610 project directory. An absent file, or a path
that is absolute or contains `..`, raises `ImproperlyConfigured`. Nothing is imported.

Competing providers, invalid entry-point identities, duplicate labels,
missing active installed requirements and cycles fail. The selector reads
installed metadata; it does not install packages or compose settings. See
[installed components](components.md) for complete package examples.

`django_compose.components.inspect_apps(roots, *, group=None, timeout=30.0) -> AppSelection`
delegates the same selection to a fresh current-interpreter subprocess. It uses
the caller's import paths, clears `DJANGO_SETTINGS_MODULE` and
`DJANGO_COMPOSE_MODE` in the child, and disables bytecode writes. The caller's
registry, settings and imported app modules are unchanged. The inspector invokes
no Django setup, model loading, app settings contributions, composition or
database work. Selected native app/config modules must be safe before setup;
their import behavior remains Django-owned.

`AppSelection` is a `TypedDict` containing detached JSON-compatible facts:
`app_entries` is a dependency-ordered list of dictionaries with the existing
`Entry` fields (`name`, `label`, `config`, `path`, `entry`); `roots` is a list of
native root app names in authored order; `required` is a sorted list of dependency
app names; `components` maps canonical distribution names to their selected native
app names; `dependencies` maps every selected native app name to its direct
dependency names. No native app instance crosses the process boundary. Selection
failures raise `ImproperlyConfigured` with the child diagnostic. A positive finite
`timeout` bounds the child process; launch failures and timeouts raise the same
exception without changing the caller's application state.

The standalone `django-compose inspect-apps [--group GROUP] [--timeout SECONDS] [APP_ENTRY ...]`
and `python -m django_compose inspect-apps ...` commands print this object as JSON
without importing native management dispatch or project settings. Zero roots
produce an empty selection. Import diagnostics go to stderr, separately from
JSON stdout, including native writes to file descriptor 1 and inherited subprocess
stdout. A reserved response descriptor carries only JSON; malformed or empty
responses raise `ImproperlyConfigured`. Selection failures exit with status 1.
This is a standalone command, not a Django management command.

## Package metadata

`components.index_components(distributions, *, group) -> InstalledComponents`
validates an iterable of native `importlib.metadata.Distribution` objects without
importing app modules or loading entry points. Prepared source metadata may use
native `Distribution.at(path)` / `PathDistribution`; preparation is caller-owned.
Each participating distribution declares exactly one group entry point. Duplicate
canonical distribution names and competing declared app keys fail explicitly.
Its read-only `distributions`, `entry_points` and `providers` maps retain native
objects, with canonical distribution-name and declared app-key indexes. Libraries
without group entries remain in `distributions`; indexing neither activates apps
nor checks importability, actual AppConfig identity or installed dependencies.

`components.installed_components(group)` selects each canonical installed name's
native `metadata.distribution()` winner, then delegates to that same index owner.
The index is reused for the same group and `sys.path` until
`importlib.invalidate_caches()` runs. A process that installs or writes
distribution metadata at runtime invalidates the import caches before indexing
again, as it must before importing modules written at runtime. Code that
replaces `importlib.metadata` functions, such as a test that monkeypatches
`metadata.distributions`, must call `importlib.invalidate_caches()` too;
pytest's `monkeypatch.syspath_prepend` already calls it.
`active_requirements(iterable_of_strings)` and the index method
`active_requirements(provider)` return native Requirement values active with
`extra=""`. Metadata inspection does not activate apps.

## Settings and snapshots

`django_compose.conf.configure(namespace) -> None` is called once at the end of
project settings, normally with `globals()`. It resolves authored
`INSTALLED_APPS` through `enabled_apps`, applies app contributions, creates one
immutable snapshot and projects native app configurations and migration modules.
Authored migration overrides, including `None`, apply after generated defaults.
`COMPOSE_ROOTS`, `COMPOSE_SNAPSHOT` and `COMPOSE_CLOSURE` are derived and refused on entry.
`COMPOSE_ROOTS` preserves the authored app/config strings and their order.
`COMPOSE_CLOSURE` is the same selected Closure available before app contribution
callbacks and after configuration. `app_entries` is a tuple of immutable native
identity descriptors (`name`, `label`, `path`, `config`, `entry`); `app_configs`
retains selection-time native AppConfig instances for app-owned behavior. They
are not the later populated registry's config objects. `dependencies` is the
selected direct graph, also frozen in `Snapshot.dependencies` and fingerprinted.
`conf.setting_name(key)` projects a native yamlconf key's root by removing colon,
then dotted suffixes; it does not normalize or validate names.

Enabled apps' optional `autoconfig.py` modules declare `SETTINGS` mappings and
`settings(namespace)` callbacks returning mappings. Dependency order determines
contribution order. Plain defaults preserve project-authored settings; competing
plain scalar defaults name both apps and fail even with a project override.
Native django-yamlconf dotted keys, directives, injection errors and provenance
are preserved. Contributions can reference authored project settings through
native `{BASE_DIR}` syntax. Untouched project values stay literal; explicit dotted
or append contributions opt affected containers into normal native expansion.
Contributions cannot set roots, output package choices or derived
state. Declared `COMPOSE_ENV_PREFIXES` allow environment overlays of matching
static contribution names before callbacks. Each callback receives a detached,
read-only mapping of effective public uppercase setting values; nested containers
are detached and the returned mapping is its sole contribution. There is no
ambient environment fallback; static declarations or a project loader must supply
environment values. Environment-sourced structural inputs, including custom
fingerprint settings and native reference chains, fail with the setting named.
The check follows native yamlconf provenance and references, not arbitrary Python
computations or direct `os.environ` reads.

`django_compose.conf.apply_app_settings(namespace, closure: Closure) -> None`
exposes this same contribution phase for projects with authored concrete models.
It supplies `COMPOSE_CLOSURE` before callbacks and preserves the authored native
app list, without creating a snapshot, receipt or generated output. Call it once;
`configure` delegates to it internally. See [app settings with authored models](configuration.md#app-settings-with-authored-models).

`django_compose.conf.expand_attribute_refs(attributes) -> None` is the native
loader adapter for preserving this provenance. Loaders call it instead of
upstream `django_yamlconf.expand_attribute_refs`, then use native `inject_attr`
and retain `_YAMLCONF_ATTRIBUTES` in the namespace passed to `configure` once.
It delegates native expansion while updating only `evalue` fields; `value` and
`history` templates remain intact. Native logged errors retain upstream behavior;
strict loaders use `conf.fail_on_yamlconf_errors()` around loading, expansion
and injection. This context manager raises `ImproperlyConfigured` with the native
message for `django_yamlconf` ERROR records. It temporarily enables that logger
and lowers its threshold enough to admit ERROR, retaining previous lower-level
record admission. It restores the original explicit level and disabled flag and
removes its handler on exit, including nested scopes and failures. If process-wide
`logging.disable` suppresses ERROR, it refuses entry with `ImproperlyConfigured`
instead of changing unrelated loggers. Compiler contributions use the same context.
Ordinary upstream expansion
mutates list/dict templates: once erased from both value and history, their
reference origins cannot be recovered from already-expanded metadata. See the
[native loader handoff](configuration.md#native-yamlconf-loader-handoff).

`conf.resolve_path(value, *, base=None) -> Path` expands `~`, anchors a relative path at
`base` or the working directory, and follows symlinks, without requiring the target.
A non-path or empty value raises `ImproperlyConfigured`. The compiler does not apply it
to its own settings: `COMPOSE_OUTPUT_DIR` enters the digest as authored and its symlinks
are refused, and watch paths keep theirs so that a changed link is noticed.

Low-level `snapshot(entries, *, namespace=..., ...) -> Snapshot` remains available
for integrations needing immutable input inspection. Serving helpers project
native configs/history from that snapshot; project settings use `configure` to
keep ordering and input ownership in one place. See the
[settings example](configuration.md#shopsettingspy).

| Setting | Meaning / default |
| --- | --- |
| `COMPOSE_COMPONENT_GROUP` | Optional installed entry-point group; absent means native dependencies only |
| `COMPOSE_ENV_PREFIXES` | Declared prefixes permitted for static contribution environment overlays; empty by default |
| `COMPOSE_OUTPUT_DIR` | Project-selected generated package directory; required for building |
| `COMPOSE_OUTPUT_MODULE` | Import path for that directory; defaults to `"runtime"` |
| `COMPOSE_WATCH_PATHS` | Files and `(directory, glob)` pairs additionally watched by native reloaders |
| `COMPOSE_INTEGRATIONS` | Ordered dotted integration class paths; empty by default |
| `COMPOSE_FINGERPRINT_GLOBS` | Additional per-app source globs; empty by default |
| `COMPOSE_FINGERPRINT_EXCLUDES` | Source exclusion patterns; defaults to `**/tests/**`, `**/migrations/**`, `**/__pycache__/**` |
| `COMPOSE_FINGERPRINT_SETTINGS` | Additional setting names affecting the build; empty by default |
| `COMPOSE_EXTERNAL_ARTIFACT_ROOTS` | Permitted integration output directories; empty by default |
| `COMPOSE_CLOSURE` | Derived selected Closure, available to contribution callbacks |
| `COMPOSE_SNAPSHOT` | Derived Snapshot used by lifecycle configurations |

Mandatory inputs include resolved app/config identities, source Python and
extra-glob bytes, selected config MRO implementation modules, integration modules,
`DEFAULT_AUTO_FIELD`, `AUTH_USER_MODEL`, authored migration mappings, every
`COMPOSE_*` value except derived `COMPOSE_ROOTS`, `COMPOSE_SNAPSHOT` and
`COMPOSE_CLOSURE`, and compiler identity. Built-in/frozen config owners use a
deterministic interpreter implementation/version identity instead of file bytes.
A redundant root list cannot alter the digest of an unchanged resolved selection.

The snapshot freezes mappings and sequences, and refuses a changed composition
mode after its creation. `Path` and string output paths normalize to the same
value. Additional `settings_keys=` are combined with
`COMPOSE_FINGERPRINT_SETTINGS`; custom swappable settings must participate.
Explicit `integration_paths=`, `fingerprint_globs=` and `fingerprint_excludes=`
arguments must agree with corresponding namespace values when both are supplied.
Explicit authored migration mappings must also agree with `MIGRATION_MODULES` in
the namespace. Deployment secrets are excluded unless deliberately named.

Default exclusions can be replaced and prune the default Python walk. Explicit
extra globs include matching files even beneath excluded directories. Other
subdirectories, including any directory named `web`, are ordinary source inputs.
`SourceResolver` locates modules through native path finders over selected app
directories and then `sys.path`, without executing parent packages. Path-only
lookups for fingerprints, serving and reload inputs do not inspect distribution
metadata. Migration import audits additionally determine providers through exact
RECORD or PEP 610 ownership, with one lazy index per audit. The drop guard asks only
whether a distribution owns a migration package, which the first RECORD or PEP 610
project found to name it settles before that index is built. Native app/config
modules are imported to select configurations and must remain safe before Django
setup. Snapshot and serving do not import the model compiler or execute integrations.

## Setup lifecycle

`DJANGO_COMPOSE_MODE` is `write`, `check`, or absent for serving; every other value
is invalid. `django_compose.management.execute(argv=None)` selects the mode
before importing settings. `compose --help` answers without Django startup.
`compose --if-stale` exits before setup for verified current output; `--check`
compares without mutation; `--wait SECONDS` bounds writer lock acquisition
(default five seconds). `--report-inputs FD` writes sorted JSON file/glob evidence
to a caller-owned open descriptor, including partial failure inputs. The runserver
launcher is the native reloader parent: compose first, then start the serving child;
on failure watch reported candidates and retry after changes. Settings loaders
call `autoreload.report_inputs(files=(), globs=())` before reads. Files may be
absent and globs initially empty. `COMPOSE_WATCH_PATHS` extends the same owner.
`execute(argv=None, *, utility_class=ManagementUtility)` dispatches through the
given native `ManagementUtility` class, which owns command parsing, parser errors
and connection cleanup. A project wraps command execution by supplying a subclass;
the launcher adds no middleware of its own, and the reloader parent's compose
subprocess uses the default dispatcher.
Direct Django launchers must set composition mode themselves before settings
load; migration commands require it to be absent.

`configure` selects the process configuration. In write/check mode it installs
selected source configs, retained history-only configs, then
`django_compose.apps.BuildComposeConfig` last. In serving mode it verifies the
build record and uses `serving.installed_apps` for generated config substitution
and retained history, then installs `django_compose.apps.ComposeConfig` last. The two configs have the same native identity and cannot coexist.

Build begins in native app-population phase 2, after source `import_models()`
hooks, and finalizes in the final `ready()` callback:

1. Check mode verifies the build record and owned file contents before resolving
   integrations or discovering model declarations. Write mode permits an absent
   output package.
2. Discover and validate declarations; render or compare generated models.
3. Import generated models so native concrete classes are registered.
4. Render or compare `models` artifacts through the restricted model view.
5. Earlier native ready callbacks run, then the final build config renders `ready`
   artifacts with the native app registry and finalizes the record. A check performs
   no mutation.

After every app has loaded its models and before any `ready()` callback, in both
serving and build modes, each `concrete` or `inherits` declaration's name is
replaced by its generated model in every loaded module of the declaring app that
exports it under that name; a module of an app nested in another app's package belongs
to the nested app. Builds do this after emission, so the compiler reads
the authored declarations. Extensions, helpers and names in other apps' modules are
unchanged. A Django model signal already connected with a declaration as its sender
raises `ImproperlyConfigured`. See
[using the generated model](models.md#use-the-generated-model).

All native `ready()` callbacks see concrete models and models-phase files.
`BuildComposeConfig.ready()` additionally compares native migration history in
check mode. Ordinary write composition does not load
migration history, query a deployment database, author migrations or apply them.
Native source import hooks still execute as part of Django population.

Serving imports no compiler. Generated configurations subclass selected native
configs, run their source import hook once, then select the generated
`models_module`. Source packages remain runtime dependencies. `ComposeConfig` compares the retained startup receipt bytes before releasing
startup ownership. Generated modules carry no generation headers.

`makemigrations`, `migrate`, `check_migrations`, `retire_history` and
`reset_migration_history` require serving mode. The package launcher rejects a
set composition-mode variable before loading settings; command handlers enforce
the same rule for native dispatch.

## Integration protocols

Ordered `COMPOSE_INTEGRATIONS` classes are instantiated once during build, and the
[drop guard](#drop-guard) instantiates them once per run for their `MigrationPolicy`
exemptions. They implement one or more independent protocols from
`django_compose.declarations`:

- `ModelDeclarationHook.model_declaration(composition, source) -> ModelDeclaration`.
- `ArtifactHook.external_root`, `phase` (`"models"` or `"ready"`) and
  `render(composition, models) -> Mapping[Path, bytes]`.
- `MigrationPolicy.retired_primary_keys(model, alias) -> Iterable[Any]`.

`ModelDeclaration` accepts literal attributes and custom `Meta` options: `None`,
booleans, integers, strings, nested lists/tuples and string-keyed dictionaries.
Fields, managers, methods, private/structural names, native `Meta` options and
competing output names are refused.

Artifact hooks receive `ModelsView.composition` and `get_model(label, name)`,
backed by native lookup with `require_ready=False`; full registry readiness
belongs to `ready()` callbacks. Each file must be bytes and lie strictly beneath
the hook's single output root in `COMPOSE_EXTERNAL_ARTIFACT_ROOTS`. Each hook's
render mapping is its exact file-ownership declaration; filenames may be
computed from populated model facts in the ready phase. The build records those
paths and hashes in `Receipt.OWNED_FILES`, which owns serving lookup and cleanup.
Roots cannot claim generated model packages, retained or retired history roots,
or core structure. A selected model-free app may use its own label as an artifact
root when that label owns no generated model or history package. Traversal,
symlinks, file/directory collisions, overwriting unowned
files, competing hooks across either phase and migration/history collisions fail.
Models-phase hooks receive `ModelsView`; ready-phase hooks receive the native
registry in the final ready callback, before publication. See [build integrations](extensions.md) for an example.

## Generated output and freshness

```text
<output>/
├── __init__.py           # literal build record (Receipt)
└── <label>/
    ├── __init__.py
    ├── apps.py          # subclass of the selected source config
    ├── models.py        # concrete composed classes
    └── migrations/      # durable native migration history
```

`Receipt` records `HISTORY_LABELS`, `RETIRED_LABELS`, `MODEL_LABELS`,
`DIGEST`, `OWNED_FILES` with sha256 hashes, `COMPILER`, and `IN_PROGRESS`.
`serving.read_receipt(output_module_or_path)` parses literal assignments without executing
generated Python, returning `None` when absent. Invalid or symlinked records
fail. `serving.verify(snapshot, output_module)` requires an importable package
and rejects absent, interrupted, mismatched or content-altered output, naming
composition as the remedy. It checks every owned file hash. By default verification is short-lived;
`configure` requests `retain_startup=True` for serving/check so shared output
ownership remains through the final native `ready()` callback. A retained startup
requires an existing real `.compose.lock` alongside the receipt; readers never
create output or lock files. Configuration errors and package-launcher failures
close retained ownership. A failed bare `django.setup()` process must terminate.
Reloader children retain shared ownership for their lifetime. Other commands may
use `receipt_lease()` to hold a shared lock while acting on the startup-verified
receipt. It yields that Receipt and refuses changed receipt bytes.
The lock coordinates only processes
in the same filesystem lock domain, not unrelated copies on different hosts.

Generation and emitted bytes are deterministic for identical inputs. No clock,
random identifier or absolute source path is emitted. Generated Python modules
contain no generation markers; the retained receipt and shared lock own startup
consistency. The literal reader accepts the historical receipt field only.

Every record mutation uses the common output lock. Writers invalidate first,
validate existing ownership, record intended paths in the incomplete receipt,
write guarded files atomically through `GeneratedTree`, then finalize last.
A retry retains ownership of files written by an interrupted build.
A failed build remains `IN_PROGRESS`; reverting source bytes does not revive it.
Stale cleanup removes only previously recorded generated paths. Normal build
and clean preserve migration directories and unowned files, and refuse foreign
or symlinked trees. Atomic publication uses the
[file-permission policy](packaging.md#prepare-the-application-artifact) for new
and existing files. First composition also admits a migration-only scaffold:
label directories containing native `migrations/` subtrees, with optional zero-byte
root/label `__init__.py` files. It preserves every history byte and file mode,
including disabled history graphs. Unknown files, symlinks and special files fail;
no foreign marker knowledge is required. This permits a fresh clone containing
only durable reviewed migration history to compose before serving. Check mode neither creates output nor changes
existing bytes. Preserve native history as explained in [packaging](packaging.md).

## Artifact access

`serving.verified_receipt()` returns the process startup receipt;
`serving.artifact_path(relative)` validates receipt ownership, safe
path and current hash before returning a Path. During build-ready callbacks it
supports models-phase artifacts before final publication.

## Native history

For generated labels, history defaults to `<output_module>.<label>.migrations`.
`serving.migration_modules(authored, receipt, output_module)` derives retained
defaults from the record, then applies authored overrides, including `None`.
`HISTORY_LABELS` retains model labels, previous history, on-disk migration
packages, minus `RETIRED_LABELS`. History-only configs use
`django_compose.history.History_<label>`, generated dynamically from retained
receipt facts; they load no old source models or app lifecycle.

Django owns migration detection, graphs, state, execution, recording and routers.
`effective_states(loader, registry, purge=...)` preserves history-only models in
comparison state until explicit purge. History-only membership is retained
record labels minus retired and snapshot-selected app labels. An enabled app
that loses its last model remains active and yields a native model deletion.
All package migration comparisons use this state calculation.

`makemigrations` delegates authoring to Django using the shared drop-guard
autodetector. Django owns `--check`, `--dry-run`, `--empty`, `--merge`, `--update`,
serialization and file destinations. There is no custom multi-phase authoring or
whole-command rollback journal; native command semantics apply. Authoring may
read routed databases for the [drop guard](#drop-guard), and writes no migration
recorder rows except for an adoption, below. Native `migrate` owns application and
recording.

`makemigrations --adopt` first adopts, then authors, without prompting, over
`migrations.authoring_labels()`: the build record's history labels less history-only
labels and labels whose `MIGRATION_MODULES` entry is `None`. A recorded row matches a
label when it names one of its migration files or a migration a file's `replaces`
lists. A label is adopted when its database records rows and none of them match:
without files it gets an initial migration named `adopted`; with files, only when
every operation in them is one of Django's plain schema operations (`CreateModel`,
`DeleteModel`, `RenameModel`, `AlterModelTable`, `AlterModelTableComment`,
`AlterUniqueTogether`, `AlterIndexTogether`, `AlterOrderWithRespectTo`,
`AlterModelOptions`, `AlterModelManagers`, `AddField`, `RemoveField`, `AlterField`,
`RenameField`, `AddIndex`, `RemoveIndex`, `RenameIndex`, `AddConstraint`,
`RemoveConstraint`, `AlterConstraint`, by exact class). Any other operation, including
`IntendedRemoveField`, `IntendedDeleteModel` and custom ones, is refused by name, as are
rows no file holds beside rows that match, rows on a database the router sends none of
the label's models, rows or candidates on more than one database, a database that
cannot roll back DDL, and a schema-qualified `db_table`. A label without managed models
has nothing to compare and keeps its rows.

The adoption builds the state the label's migrations reach beside its real tables,
with a deterministic reference name for each table, many-to-many table, `Meta.indexes`
name and `Meta.constraints` name, inside a transaction that is always rolled back
(SQLite disables foreign-key checks before it; PostgreSQL sets a ten-second
`lock_timeout`), and reads both sides after the schema editor exits through the same
introspection, pairing them through the model and mapping reference names back. On every
backend it compares, per table: every `get_table_list` and `get_table_description`
attribute but the name, plus the field family from `get_field_type` (an auto field's
default and identity flag excepted, so a serial and an identity key are equal); the
primary-key columns; each foreign key's target and database `on_delete`; and each explicit
index and constraint name, which later migrations address by name. On PostgreSQL it also
compares each column's `format_type(atttypid, atttypmod)`, so type modifiers such as
`vector(3)` or `bit(4)` count, and each index's `pg_get_indexdef` without its own name
and each constraint's `pg_get_constraintdef`: access method, opclasses, expressions,
partial conditions, `INCLUDE`, `NULLS NOT DISTINCT`, check conditions, deferral and
foreign-key actions. Other backends compare a multiset of name-free constraint and index
shapes instead (columns, primary key, unique, foreign key, check, index, type, orders),
which does not see conditions, expressions, opclasses, `include`, deferral or
`nulls_distinct`; SQLite reports no decimal precision or scale and no comments either. No
backend compares Python-only field and model facts, implicit index and constraint names,
column order, rows, sequences, triggers, views or grants, and none reports a table the
history does not create. A build error, such as a missing extension type or a lock that
times out, refuses naming it. On a match the label's migrations are recorded as applied
and its other rows removed, in one transaction with the file rollback history reset uses,
which removes only the files that run wrote; on a difference the refusal lists each one
and nothing is written or recorded. With no candidate it writes nothing. Aliases that
name one database, as `provision.database_identity` tells (PostgreSQL's database name and
cluster system identifier, SQLite's resolved file, otherwise host, port and name), count
as one database: its rows are read once and it is locked and adopted once. A run holds
the advisory lock `provision` takes, once on each distinct PostgreSQL database, and
refuses at once while another run or a provision holds it; on SQLite a file another run
wrote first, or a database another run holds locked, is a refusal to run again. Lost files of a label that another label's files still depend on,
and an initial migration that needs another label's unwritten change, are refused naming
the remedy, including the case of an app that extends the adopted label's models.
`--dry-run` reports what it would adopt and leaves those labels' initial migrations out of
its authoring report, and `--check` exits 1 when an adoption is pending. `--wait-db
SECONDS` waits for every configured database first.
[Proposal 0006](proposals/0006-adopt-history.md) records these decisions.

`migrations.check_native_history(apps, *, labels)` compares native graph state
with effective composed state without database access. `migrations.history_labels()`
reads retained labels from the build record. Compiler revision is 3; the receipt
schema is unchanged. For the prerelease cutoff and retained historical files,
see [upgrade guidance](migrations.md#upgrade-from-the-removed-prerelease-protocol).

Retirement requires consistent fully applied history across all configured
migration-relevant aliases and refuses retained incoming cross-app dependencies. The
alias scope includes native data-operation routing hints; custom database behavior
that cannot establish a narrower scope requires all configured aliases. Optional purge
authors/applies a final native deletion migration on that same alias scope, applying
only the retired label's migrations and naming a targeted `migrate <app> <name>` for
any other app's pending migration in its chain, since a full `migrate` would reach the
purge; purge alone is not retirement. Successful retirement updates the record; the
next compose removes the history-only config. Databases absent from command settings
lie outside that proof. Guarded history reset additionally requires a fully applied,
model-clean graph and uses transactional recorder changes with filesystem rollback
preserving original bytes and permissions. Normal build and clean never reset history.

`check_migrations` checks native state.
`check_migrations --imports` statically audits selected migration sources,
authored mappings, project and historical helpers and literal dynamic imports. It
classifies exact distribution providers, interpreter-owned modules, app/project
sources and unresolved/unsupported imports. Native loader diagnostics may import
ordinary migration modules, but the audit issues no database queries and applies
no migration operations. `--imports --removing DIST...` refuses enabled providers,
retained imports, unresolved/unsupported entries and loader failures; it does not
uninstall anything. See [migration workflows](migrations.md).

### Drop guard

The drop guard refuses a native removal that would destroy stored data. A removal is a
`RemoveField` or `DeleteModel`, also one among the database operations of a
`SeparateDatabaseAndState`. It drops a concrete field's column, a field's implicit
many-to-many table, or a model's table; an explicit through model owns no storage of its
own, and a generated column holds no data of its own. Storage is empty when no row holds
data in it, read without the model's managers: a nullable column is empty at NULL and a
non-null column at its native default, while a database default cannot prove emptiness.
Rows a deleted table still holds may be retired explicitly by
`MigrationPolicy.retired_primary_keys(model, alias)`. Eligibility follows native model
options and routers. Storage identity follows the backend's own rules: on PostgreSQL
quoted case, explicit schemas and `search_path`, and on SQLite its case rule and the
temporary tables it resolves first. Attached SQLite databases, an identifier Django's
`split_identifier` does not represent faithfully, a namespace on another backend, a name
over the backend's length limit, and an unavailable eligible database cannot prove a
drop safe. A table that an active model still owns on the same alias is never deleted,
even when empty; identical names on disjoint aliases are not shared. An unmanaged, proxy
or swapped model owns no table, since Django neither creates nor deletes one for it, so
it keeps no table from deletion; the rows of that table remain protected.

It runs at two points on these rules:

- **Authoring:** `DropGuardAutodetector`, shared by native `makemigrations` and
  `migrate`, refuses an autodetected removal unless every eligible configured database
  proves it safe, and refuses deleting a table that the target state still owns. It
  judges whatever the command autodetects for the apps it is given; it has no scope
  of its own.
- **Applying:** the package's `migrate` judges the plan it is about to run from
  `pre_migrate`, before the syncdb phase and the first operation, also under
  `--skip-checks`, through `migrations.check_plan_drops(plan, *, using)`. It judges a
  forward plan on the alias being migrated, on the graph native `migrate` planned with,
  including for a squash-replaced target, in the order the executor applies it. A
  planned migration the walk cannot follow is refused by name. What happens where the
  walk's own work raises depends on whether its state can still move. Where copying an
  operation that can change the state, or moving the state with one, raises, the state
  is lost and the walk ends: every removal in the history the guard judges from there
  on is refused, whatever its kind and on every database, since without the state a
  field's removal cannot be told from a many-to-many table's, and so is every table
  drop it met, whose owners at the end of the plan cannot be told. Where rendering or
  reading the state raises instead, as where Django cannot render afresh a state that
  native `migrate`, keeping its rendering current in place, applies, the state still
  moves, as Django moves it, and the walk goes blind, whichever history left the state so. A
  blind walk reads no model and refuses each removal in the history the guard judges
  that it would have to read: every one that can drop a table, which the unrendered
  state tells, and, where data is stored, every undeclared one, however empty. A
  declared column drop needs no proof and applies, and where nothing is stored a column
  removal is not refused. After each later migration a blind walk tries to render its
  state afresh, as native `migrate` renders the state it starts from, and where it can,
  it reads its state again. Names moved unfollowed meanwhile, so from the first time it
  goes blind the walk follows no name and proves nothing: where data is stored it
  refuses every undeclared removal it judges, and it tells who owns the tables it drops,
  met before it went blind or after it reads again, from names alone at the end of the
  plan. Where the state at the end of the plan does not render, every table drop it met
  is refused. The refusals name what was raised, and raise from it; a plan with no such
  removal applies as native `migrate` applies it. Whatever the guard itself raises
  outside its walk refuses the plan in the same way.

At `migrate`:

- **Nothing stored:** an alias whose only tables are Django's migration recorder and
  `provision`'s record, such as a fresh or test database on PostgreSQL or SQLite, holds
  no data to lose, so the guard probes nothing there. It follows the plan's renames
  there only where the shared-table rule would otherwise refuse a removal in the history
  it judges, to tell whether the plan put storage of its own under the dropped table's
  name. Only a complete inventory shows that the alias stores nothing: PostgreSQL's
  catalog across every schema, in which a relation an extension owns, such as PostGIS's
  `spatial_ref_sys`, does not count, or SQLite's main database with nothing attached; on
  other backends the guard always probes. `--fake-initial` adoption finds tables, so it
  is probed. The shared-table rule needs no data and still applies, from names alone:
  names only a catalog could tell apart are refused. Elsewhere the catalog tells them
  apart only where it holds both before the plan, since the plan may create a name it
  lacks.
- **Scope:** the history the project owns: the build record's `HISTORY_LABELS` and
  every project-source app, one whose migration package no installed distribution
  owns, as the retained-import audit's resolver classifies it. Django's and installed
  third-party apps' history belongs to their owners. A project installed as a
  distribution keeps its composed history judged, but its other apps then classify as
  installed, so `migrate` does not judge their history although `makemigrations`
  still guards what it autodetects for them. That includes an editable install, such
  as `uv sync` or `pip install -e` makes, which records the project directory as PEP
  610 `dir_info`.
- **Probe:** the plan's state at each removal routes it and tells only what Django
  drops: the model's tables, a many-to-many field's table, or a field's column, which a
  field without a database type does not have. That storage is probed under the name it
  had before the plan. A column is judged by the definition the state before the plan
  gives it, on a model that migrates on the alias, under which its rows were written,
  whatever the plan redefines in any form or under any name: its class, `null`,
  `default` or `db_default`, from which Django derives its default, or whether it is
  generated. A table without rows proves every column such a definition stores in it
  empty without any default; a column no field of that state is stored in stays unproved,
  rows or none. Where the table holds rows, the guard calls the callable `default` of
  each such definition
  once for each column it proves, at `pre_migrate`: that runs the history's code before
  the plan, and what it writes stays written even where the plan is refused. A column
  generated before the plan holds no data of its own, while one the
  plan redefines as generated still holds the rows written before it. Where no field
  of that state is stored in the column, as for a table `--fake-initial` adopts, or
  where the fields stored in it read as empty differently, the column cannot be proved
  empty. Nor can any storage whose proof raises anything while the guard builds or reads
  it, such as a field that cannot be resolved or a default that raises or that the
  query's lookup rejects: that leaves the storage unproved, naming what was raised, and
  never stops `migrate` itself. The walk follows every rename the plan's database
  operations make, whoever owns them: `AlterModelTable`, `RenameModel`, `RenameField`
  and `AlterField`. It follows each where Django applies it, on an alias that migrates
  the model the operation produces, so a swapped model or one routed elsewhere renames
  nothing. A subclass that replaces Django's `database_forwards` runs custom database
  code, which is not followed. Two spellings of a name that the backend does not tell
  apart name the same storage: a rename between them moves nothing, and storage under
  either is present. Case does not tell table names apart where Django's
  `ignores_table_name_case` is set, as on SQLite, nor column names on SQLite and MySQL
  whatever MySQL's table-name setting, nor any name where the backend's quoting folds
  case, as Oracle's does. SQLite folds the case of ASCII letters only, and the guard
  folds names that way on SQLite and on MySQL; for MySQL that is simulated, not verified
  on a server, which may fold other letters too. Where quoting folds case, the guard
  compares names as Django quotes them. Only SQLite and PostgreSQL have real-backend
  coverage. A name that an earlier rename or removal of the plan vacated holds the
  plan's own storage only once a native `CreateModel` or `AddField` fills it again, or a
  followed rename moves storage under it, which is then probed under its name before the
  plan; storage under a vacated name nothing native filled, such as a table a `RunSQL`
  renamed there, cannot be proved empty and its removal is refused. Storage absent
  before the plan is the plan's own only where a native creation of the plan adds it;
  any other absent storage cannot be proved empty either. A table owned at the end of
  the plan is not deleted, even by a declared drop, unless after the drop a native
  creation, or a followed rename, puts storage under its name, as Django's removal and
  addition of a many-to-many field with a new target does, and the owner did not own the
  table when it was dropped: a model that comes to own the name after the drop owns that
  new storage, but one that owned the table then owned the dropped rows. That identity
  follows `RenameModel` only: a model that owned the table and moves to another app by
  state-only operations after the drop, as Django documents for moving a model, is taken
  for a new owner. A model that a state-only operation gives the name after the drop,
  where nothing refilled the name, owns no table, and the drop stays refused. Under a
  deleted model's own label, though, a model that did not own the table when it was
  dropped is taken for that model created again, as histories commonly delete and create
  a model again. So a model that state alone gives the deleted label's table is left
  without one unnoticed, whichever operations do it: a state-only `CreateModel` or
  `RenameModel` under that label, or a native creation or rename under another table
  whose state a state-only operation then points at the deleted table. Where the dropped
  table holds rows, the probe still refuses an undeclared drop.
- **Snapshot:** every proof is taken at `pre_migrate`, before the first operation.
  Rows the plan itself writes, such as a `RunPython` that fills storage a later
  operation of the plan drops, are not protected.
- **Refusal:** one `CommandError` names every refused migration, operation, model,
  column or table and row count, shared tables included, and nothing is migrated, then
  each remedy once. Removals that would destroy stored data, or delete a table another
  model still owns, come under `unsafe migration drop`, and those the guard cannot judge
  under `cannot prove migration drop safe`. The remedy for a shared table is to keep it
  or change that owner first, since declaring the drop cannot help; authoring and
  `retire_history --purge` refuse it in the same words. Shared storage whose identity
  cannot be resolved needs a name that can be. A column no field of the state before
  the plan is stored in needs the plan to start after the migration that gives it one:
  where a native creation of the plan names that storage, the refusal names its
  migration, as `migrate <app> <migration> --fake-initial` where that is an initial
  migration, whose tables `--fake-initial` adopts, and native `migrate` can start after
  it, and otherwise asks for the migration
  that gives the storage its model. A plan that starts between the two halves of
  Django's documented move of a model between apps, after the old app's state-only
  deletion and before the new app's state-only creation, meets such columns too, and
  the new app's creation is the migration to apply first. Where the walk went blind and
  reads its state again after a migration, a removal it refuses from there on names
  that migration: `migrate <app> <migration>` first, then `migrate`, judges the rest
  afresh, its names followed again. Where the walk ended at an operation it cannot
  copy, a removal it refuses from there on names that operation's migration the same
  way, since native `migrate` copies no operation. Either is named only where native
  `migrate` can start after it: copies of the operations that migration needs, the one
  that cannot be copied stepped itself, applied to the state before the plan, render
  afresh, as native `migrate` renders the state it starts from before it plans. Where
  migrating there first would apply a migration whose removal the same refusal refuses,
  the remedy says to resolve those removals first. `retire_history --purge` names the
  rest of a retired label's chain to migrate first under the same check. Every
  other refusal a stopped walk makes needs the history changed: a removal it cannot
  read, ordered to come in a migration after the one where the state renders again; a
  table drop whose owners at the end of the plan it cannot tell, ordered so that the
  state renders there; and after the walk ends without that remedy, the operations of
  the migration where it ended made ones that `copy.deepcopy` copies, or that Django's
  migration state applies, or the removals ordered before it. Every remedy that names
  `migrate` names `--database <alias>` where the alias migrated is not the default.

A migration declares a drop it intends with `IntendedRemoveField` or
`IntendedDeleteModel` from `django_compose.operations`: native subclasses applied and
serialized exactly like `RemoveField` and `DeleteModel`, so squashing keeps them.
Squashing folds a declared field removal into a following native `DeleteModel`, which
stays guarded. Only the declaring operation is exempt. A purge migration authored by
`retire_history --purge` declares nothing: purging retired data is a per-deployment
decision that `retire_history <label> --purge` applies, and a refusal names that
command.

Faked and backwards plans are not judged. `RunSQL` and other custom database code are
not parsed: a drop they make is not judged, and the walk follows no rename they make.
Beside the storage the probe refuses, under a vacated name or one absent before the
plan, storage they move under a name the walk accounts for is not detected: under a name
that held other storage before the plan, the guard probes that other storage, and under
one a native operation of the plan created or filled, it takes the storage for the
plan's own and probes nothing. That includes a `RunSQL` that swaps two tables present
before the plan. Two native drops predate the guard and are not judged:
`AlterOrderWithRespectTo` to `None` removes the `_order` column, and a model deletion
drops its implicit many-to-many tables unprobed, which can lose rows only when the field
sets `db_constraint=False`.

Native dispatch must resolve this package's `makemigrations` and `migrate`, or a
subclass of each. `ComposeConfig` is last in `INSTALLED_APPS`, so a same-named command
of any other app wins and would switch the guard off. System check
`django_compose.E002`, tagged `commands`, reports either. Before any database work,
`provision` refuses a shadowing `migrate`, which it runs, silenced or not, and refuses
whatever the `commands` checks report unless it is silenced, as its final system
check would only after migrating, with the provision record left `in_progress`. A
host that ships its own `makemigrations`, as django-linear-migrations does, keeps the
guard with a command that subclasses both, as `class Command(LinearCommand,
ComposeCommand)`: it keeps the guard's autodetector and passes both checks, with nothing
silenced. A host that silences `django_compose.E002` and Django's `commands.E001`
instead provisions as the system checks allow, but authors migrations without the
guard. The guard wraps the command's `execute`, so a subclass that replaces
`handle` keeps it; a subclass that overrides `execute` without calling it passes E002
but has no guard.
[Proposal 0005](proposals/0005-migrate-time-drop-guard.md) records these decisions.

## Database preparation and readiness

`django_compose.provision` owns database preparation for a startup-verified
composition. The native `provision` command is registered by the existing
ComposeConfig and supports `--database`, `--wait-db` and read-only `--check`.
Compose continues to generate artifacts without database work.

Optional `AppConfig.compose_provision(context)` hooks receive an immutable
`ProvisionContext(database, stdout, stderr, verbosity=1)` after native migrations.
The context's `call()` uses native management dispatch with the selected IO;
each hook supplies its command's supported database option. Apps without hooks
require no substitute. Resource declaration/loading policy stays with the
selected resource-owning app.

`require_provisioned(using="default", timeout=0)` verifies the current receipt
under its lease and reads readiness and native migration state without repair.
The single private recorder, durable failure/retry boundary, PostgreSQL lock and
explicit `base_provision` table cutover are defined in [provisioning](provisioning.md).

django-compose composes no URLconf, ASGI application or command middleware.
Projects route selected apps' URLconfs with Django's native `include()` and serve
them with Django's ASGI or WSGI handlers; see
[proposal 0004](proposals/0004-serving-boundary.md).

## Typing and import boundaries

The optional `django_compose.typing` plugin extends django-stubs inference for
composed fields, relations, managers, methods, properties, generics and ancestor
demands, while retaining native diagnostics. Effective member access follows the
generated class's native MRO, including an extension overriding an existing source
member; authored bodies and override checks retain their original signatures.
An extension naming a model is typed as that model in its own body. An extension of a
class has only the members it inherits, and is not checked against each model's overrides.
The [typing guide](dependencies.md#advanced-typing) documents the remaining
read-only-to-writable property limitation. It tracks source dependencies for
cold, warm and incremental analysis. Its extra pins the supported published
fork versions; ordinary serving needs neither mypy nor django-stubs.

App selection, snapshots and serving are usable before Django setup when the
selected app/config modules satisfy Django's pre-setup import requirements.
Serving never imports the compiler; model declarations depend on native Django
models without importing build; build is loaded lazily by the build lifecycle.
Package imports do not configure Django or load a consumer framework. Django,
packaging and django-yamlconf are base dependencies; typing is optional.

`typing.CompositionPlugin.project_model` projects native generated model classes
into django-stubs TypeInfo in memory, including missing runtime-module symbols.
It writes no source or stub files; custom constructor/generic specialization stays
with the dependency's native field owner. A class statement or a module-level assignment
of the model's name, such as one from a model factory, is authoritative and is not projected.
