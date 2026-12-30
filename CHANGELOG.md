# Changelog

## Unreleased

- Importing a declared model now gives the generated one: after Django setup,
  `from catalog.models import Item` is the class `apps.get_model("catalog", "Item")`
  returns. The name is replaced once all models are loaded, before any `ready()`.
  A `models.py` loads earlier and still sees the abstract declaration. See
  [using the generated model](docs/models.md#use-the-generated-model).
- **Upgrade impact:** a Django model signal connected with a declaration as its sender
  now stops startup, because it never fired; use `sender="catalog.Item"`. In a
  declaration, write `super().save()`, because `super(Item, self)` would now recurse.
  In an artifact hook's `render`, a model imported from the hook's own app is now the
  generated one.
- `extends` also takes an abstract base class, as in `extends=BaseModel`, to extend every
  composed model whose declaration inherits from it. See
  [extend every model with a shared base](docs/models.md#extend-every-model-with-a-shared-base).
- The mypy plugin treats a `concrete` or `inherits` declaration as instantiable, so
  `Item(title="x")` and passing `Item` as a `type[Model]` type-check.
- A generated model has the docstring of its declaration, or an empty one when the
  declaration has none, instead of a sentence about composition.
- Add `django_compose.inheritance`, which finds a model's multi-table children, family,
  nearest ancestor and reverse accessor, and reads a row's child or most derived row. See
  [find children and parents](docs/models.md#find-a-models-children-and-parents).
- Add `conf.resolve_path(value, *, base=None)` for path settings, and
  `sources.distribution_file(distribution, name, *, project=None)` for a file an installed
  or editable distribution ships.
- The mypy plugin keeps a model assigned at module level, such as `Role = anchor("role")`,
  wherever it stands. After another model class it reported "Cannot assign to a type".
- **Upgrade impact:** with `COMPOSE_COMPONENT_GROUP`, an enabled app whose directory is a
  source package that is not installed is now refused, naming the package to install.
- **Upgrade impact:** the compiler revision is now 3, so run `compose` before serving
  output an earlier version wrote.
- Remove `AppConfig.requires_apps`. A component declares what it needs in its
  `pyproject.toml` requirements alone, which `COMPOSE_COMPONENT_GROUP` follows.
- **Upgrade impact:** breaking. The attribute is no longer read. List the Django apps it
  selected, such as `django.contrib.auth` and `django.contrib.contenttypes`, in the
  project's `INSTALLED_APPS`, and express component dependencies as package
  requirements. Without a group, `INSTALLED_APPS` is the whole selection. See
  [selection rules](docs/components.md#dependency-and-configuration-rules).

## 0.1.0.dev15

- Add `makemigrations --adopt`, for a host that authors its own history on every run.
  It first adopts each history label whose database records migrations none of its
  files hold. It writes the label's initial migration, `0001_adopted`, when it has no
  files, or keeps files that hold only plain schema operations. It then builds the
  state those migrations reach beside the real tables, in a transaction it always
  rolls back, and compares the two through Django's introspection. On a match it
  records the label's migrations as applied and removes its other rows, naming them. On
  a difference it writes and records nothing and lists each difference by table and
  column. On PostgreSQL the comparison includes each column's type modifiers and each
  index's and constraint's own definition (opclasses, expressions, partial and check
  conditions, `include`, deferral); other backends compare name-free shapes. A run holds
  `provision`'s advisory lock once on each distinct PostgreSQL database, so aliases naming
  one database share it, and refuses while another run holds it. It
  then authors every pending migration of the history labels without prompting. See
  [adopt](docs/migrations.md#adopt-a-database-whose-history-has-no-files) and
  [proposal 0006](docs/proposals/0006-adopt-history.md).
- Add `makemigrations --wait-db SECONDS`, which waits for every configured database
  to accept connections first.
- Add `migrations.authoring_labels()`: the history labels a host authors and adopts,
  less history-only labels and labels whose migrations `MIGRATION_MODULES` switches off.
- `reset_migration_history` writes and records through the same helper as an
  adoption; its behaviour is unchanged. An adoption that fails removes only the files
  it wrote, never a file a concurrent run wrote.
- `provision.advisory_lock(connection, *, wait=True)`: with `wait=False` a lock another
  session holds refuses at once. `provision.database_identity(connection)` tells which
  database an alias reaches, so aliases naming one database count once.
- `provision.wait_for_database` names the database it waits for and no longer prefixes
  its messages with `provision:`, since `makemigrations --wait-db` shares it.
- **Upgrade impact:** none for existing commands. `makemigrations` without `--adopt`
  still writes no recorder rows; with it, recorder rows are written only after a proven
  match, and nothing is written when no label needs adopting.

## 0.1.0.dev14

- Apply the [drop guard](docs/SPEC.md#drop-guard) when `migrate` runs, and so in
  `provision`, also under `--skip-checks`: a pending removal in the history the project
  owns is refused before any operation runs where it would destroy stored data or delete
  a table another model still owns, or where the guard cannot prove that it would not.
  Previously only autodetected removals were judged, at `makemigrations`, so a removal
  migration already on disk was applied unchecked. The specification states what the
  guard judges, on which databases, and what it leaves undetected; see
  [proposal 0005](docs/proposals/0005-migrate-time-drop-guard.md) for the decisions.
- Add `django_compose.operations.IntendedRemoveField` and `IntendedDeleteModel` to
  declare a drop a migration intends; see
  [intended drops](docs/migrations.md#declare-an-intended-drop).
- Report another app's `migrate` or `makemigrations` that shadows this package's, and
  so switches the drop guard off, with system check `django_compose.E002`, tagged
  `commands`. Before any database work `provision` refuses a shadowing `migrate`, and
  whatever the `commands` checks report unless it is silenced; see the
  [drop guard](docs/SPEC.md#drop-guard).
- `retire_history --purge` applies only the retired label's own migrations.
- `django_compose.provision.TABLE` and `LEGACY_TABLE` are gone: the provision record's
  table name is `ProvisionRecorder.Record._meta.db_table`, read from the model that owns
  it, and the name `provision --upgrade-from` renames is `ProvisionRecorder.legacy_table`.
- The drop guard proves storage empty with one EXISTS query, or two for a column of a
  table that holds rows, and counts rows only for a refusal. On a database that stores
  data it walks and renders the whole pending plan before the first operation, so
  `migrate` there takes longer on a large plan: a few seconds for two hundred pending
  migrations of a composed host on an idle machine, several times that on a loaded one.
  Deleting a table another model still owns is refused in the same words, with the
  same remedy, at `makemigrations`, `migrate` and `retire_history --purge`.
- `check_migrations`, and so `provision`, builds native history's state from copies of
  the migration operations. Django rewrites in place the fields that reference a renamed
  field, so a history renaming a field that another model's `to_field` names failed to
  migrate after the check in the same process.
- `SourceResolver.installed(module)` tells whether an installed distribution owns a
  module, settled by the first owner found rather than the full index.
- **Upgrade impact:** a host whose unapplied history removes a column or table that
  still holds data is now refused at `migrate` and `provision`, which is the point.
  Review each named removal: keep the storage, or move its data and write the removal as
  `IntendedRemoveField(model_name=..., name=...)` or `IntendedDeleteModel(name=...)` in
  that migration. Deleting a table another model still owns is refused even when
  declared: keep the table, or change that owner first. A pending purge migration is
  refused the same way; apply it on each deployment with `retire_history <label>
  --purge`. Where the guard cannot read the migration state, as where a history leaves a
  relation's target undefined for a while, it refuses under `cannot prove migration drop
  safe` each table drop it cannot read, each table drop whose owners at the end of the
  plan it cannot tell, and, on a database that stores data, each undeclared removal from
  there on; where it cannot copy an operation or move the state, every removal from
  there on. Where the state renders again after a later migration, or the walk ended at
  an operation it cannot copy, a refusal names that migration: migrate to it first, then
  migrate. Otherwise order the history as the refusal says. Any other installed app, the
  project's or a third party's, that ships a `migrate` or `makemigrations` command now
  fails system check `django_compose.E002` and makes `provision` refuse: remove that
  command, or make it subclass this package's. A `makemigrations` that must stay, such
  as django-linear-migrations', keeps the guard as a command subclassing both, as
  `class Command(LinearCommand, ComposeCommand)`, with nothing silenced; silencing
  `django_compose.E002` and `commands.E001` instead provisions, but authors without the
  guard.

## 0.1.0.dev13

- Include each selected component's resolved `path` in the snapshot digest. A
  component that moved with identical bytes, such as an editable install replacing
  a site-packages copy or a moved checkout, left the digest unchanged, so
  `compose --if-stale` reported the composition current while the emitted roots
  still named the old location, which might no longer exist.

## 0.1.0.dev12

- Rebase each composition target on its own target first in `django_compose.typing`,
  so no source, donor or `demands` mixin is linearized over a partial ancestry.
  Depending on declaration and import order, a source or donor analyzed before its
  parent was rebased was not a subtype of that parent's ancestors, and the generated
  concrete model kept mypy's placeholder MRO: it was neither a `Model` nor a subtype
  of its source, and consumers saw only the resulting assignment and attribute errors.

## 0.1.0.dev11

- Reuse the `installed_components(group)` index for the same group and `sys.path`
  until `importlib.invalidate_caches()` runs, instead of re-reading every installed
  distribution's metadata on each call: with 280 distributions a call fell from
  about 40 ms to a lookup. A process that installs or writes distribution metadata
  at runtime invalidates the import caches before indexing again, as before
  importing new modules. Code that replaces `importlib.metadata` functions, such
  as a test that monkeypatches `metadata.distributions`, must call
  `importlib.invalidate_caches()` too; `monkeypatch.syspath_prepend` already does.
- Register the cache's invalidation hook on `sys.meta_path` once per process,
  including across `importlib.reload` of `django_compose.components`.

## 0.1.0.dev10

- Answer directory and editable-project distribution ownership by key from the one
  audit index instead of scanning every recorded file per lookup.
- Attribute zip-imported namespace portions to the distributions recording files
  inside them, so removal audits retain those providers.

## 0.1.0.dev9

- Remove the URL/ASGI serving and command-context seams; consumers own serving
  (prerelease API cutoff; see [proposal 0004](docs/proposals/0004-serving-boundary.md)).
- Add keyword-only `utility_class` to `management.execute()`.

## 0.1.0.dev8

- Replace reusable transition discovery, binding, baseline/adoption and sealing
  with ordinary project-authored Django migrations. Preserve existing native
  history and independent destructive-change/import-audit protections. This is
  an explicit [prerelease API cutoff](docs/migrations.md#upgrade-from-the-removed-prerelease-protocol).
- Keep native Watchman daemon acceptance and a shared mandatory PostgreSQL
  CI/release gate open for the stable 0.1.0 release.

## 0.1.0.dev7

- Add explicit `adopt_transition` authoring for a declared transition satisfied by
  a named retained native initial, with frozen source checks, sealed anchor
  provenance, idempotent retries and database-free dry-run validation.

## 0.1.0.dev6

- Allow transition owners to declare an adoption-safe initial baseline through
  `initial_baseline: "satisfied"`, preserving true-guard data work and immutable
  source hashes. Roll back initial schema, bindings and reconciliation together
  when migration authoring raises.
- Expose the existing transition discovery owner as `discover_transitions` so
  settings adapters can annotate addon-owned records without copying discovery.

## 0.1.0.dev5

- Respect Django's swapped-model storage semantics when guarding migrations, so
  projects with a custom user model can create migrations and provision normally.

## 0.1.0.dev4 — not published

The immutable tag is retained; these changes are included in dev5.

- Avoid distribution ownership scans for module-path lookups and reuse each exact
  native app configuration within one dependency selection.

## 0.1.0.dev3

- Reorganize documentation around the project workflow, public APIs and app hooks,
  with a shorter introduction and quick start.
- Expose `index_components(distributions, *, group)` for prepared native package
  metadata; installed discovery delegates to the same validation and index.
- Protect quoted and schema-qualified migration storage, including implicit
  many-to-many tables, using native eligibility and per-database ownership checks.
  Keep reusable transition planning database-free.
- Reject integration literals that overwrite Django's generated parent links
  before artifact hooks or ready callbacks run.
- Project effective extension member reads and calls through native MRO and
  mypy member access while preserving authored-body and override diagnostics.
- Create new generated files with ordinary umask-filtered permissions while
  preserving existing or explicit modes during atomic replacement.
- Diagnose identical native URL matching chains without rejecting disjoint
  custom converters merely because they share a regex.
- Reuse packaging's distribution-name normalization and document Unix platform
  requirements and the remaining property-setter typing limitation.

## 0.1.0.dev2

- Use component vocabulary for installed distributions, keeping distribution and
  Django app identities distinct in selection and isolated inspection results.
- Bound isolated inspection and expose the strict native YAML error context.
- Own verified database provisioning, optional app hooks and durable readiness
  upstream, with explicit legacy-record cutover and native PostgreSQL locking.
- Protect active shared tables during history purge and include native data-operation
  routing hints in retirement and reset checks.
- Preserve migration file permissions during failed history reset through the
  common atomic writer.
- Recover interrupted model publication through the same ownership sequence used
  by artifact hooks.
- Reject inherited and implicit manager/field collisions while allowing identical
  column names in separate multi-table inheritance tables.
- Share native relation typing for authored and generated fields, including proxy
  relations, and call model discovery directly from its owner.

## 0.1.0.dev1

- Report the composition lock path and wait duration when another reader or
  writer blocks a build, without assuming that a development server holds it.
- Publish checked wheel and source archives through the GitHub release workflow.
- Keep the `typing` extra installable from PyPI with the published
  `angee-django-stubs`, `angee-django-stubs-ext`, and `angee-mypy` forks.
- Give `settings.COMPOSE_SNAPSHOT` and `settings.COMPOSE_CLOSURE` their exact
  native types while preserving Django's ordinary settings diagnostics.
- Expose `apply_app_settings(namespace, closure)` for applying selected apps'
  settings contributions to a project with ordinary authored concrete models.

## 0.1.0.dev0 — unreleased

- Compose reusable Django source apps and extension classes into ordinary
  concrete models with `concrete`, `extends`, `inherits` and `demands` declarations.
- Configure project settings through `configure(globals())`, with native
  app dependencies, django-yamlconf contributions and immutable inputs.
- Verify generated output under a shared startup lock through native ready
  callbacks, and reject stale or altered output before model population.
- Optionally select installed apps through entry-point and dependency metadata.
- Keep native migration history when an app is disabled; bind reusable authored
  transitions and guard automatic destructive changes across routed databases.
- Audit retained migration imports and installed providers before a proposed
  distribution removal, with explicit unsupported/unresolved results.
- Offer advanced composed-model typing through pinned django-stubs/mypy forks;
  base dependencies are Django, packaging and django-yamlconf.
- Include a plain Django example, user guides and fresh installed-wheel checks.
- Render declared artifacts in models and ready phases, then finalize publication;
  expose verified artifact paths and receipt leases to startup and serving readers.
- Compose native URL declarations, ASGI mounts/protocols and ordered lifespans.
- Recompose before native development-server children start, report inputs before
  reads and recover after failed composition and file creation/deletion.
- Inspect installed component metadata without importing app modules and project
  generated model typing in memory without rewriting source or stub files.
