# Migrations

Django owns migration files, graph ordering, database operations and applied
history. django-compose builds the concrete models that Django compares with
that history. Set up the project's settings and launcher with the
[configuration guide](configuration.md), or try the [quick start](quickstart.md).

## Daily development

After changing a source model, extension class or selected app, run these from
the directory containing `manage.py`, using the project's Python environment:

```sh
python manage.py compose
python manage.py makemigrations
# Review the new migration files before applying them.
python manage.py migrate
python manage.py compose --check
```

`compose` regenerates models and other declared build output. It does not author
or apply migrations. `makemigrations` authors native Django history; review its
operations and data migrations as you would in any Django project. `migrate`
applies that history to the selected database.

`compose --check` changes no output and checks generated files, model/history
agreement. It needs authored migrations before
it can pass on a new project. It does not prove that every deployment database
has applied its migrations. `check_migrations` runs just the native-history comparison.

A development or disposable host that authors its own history on every run uses
`python manage.py makemigrations --adopt --no-header --wait-db 60` before `provision`.
It writes every pending migration of the project's history labels without prompting,
after [adopting](#adopt-a-database-whose-history-has-no-files) a database whose history
the files lack. Review and commit what it wrote, as for any authored migration. Its
indexes are built as Django builds them, not concurrently, so a large table is locked
while its index builds.

Keep `DJANGO_COMPOSE_MODE` unset for migration commands. The
[project launcher](configuration.md#managepy) selects composition mode in the
separate `compose` process; migration commands refuse that mode before settings
load.

## Generated output and durable history

With the guides' `runtime` output package, the relevant files are:

```text
runtime/
├── __init__.py                  # generated build record
└── catalog/
    ├── __init__.py
    ├── apps.py                  # generated app configuration
    ├── models.py                # generated concrete models
    └── migrations/              # durable, reviewed project source
        ├── __init__.py
        └── 0001_initial.py
```

Regenerate models and configurations through `compose`; edit and track native
migration files normally. Ordinary generation and cleanup preserve migration
directories. The generated build record retains history labels between builds;
it is part of the [deployment artifact](packaging.md), not a file to edit.

For a repository-root `runtime/` directory, this `.gitignore` recipe ignores
replaceable files while retaining every migration file, including nested helpers
and SQL assets:

```gitignore
*.py[cod]
/runtime/**
!/runtime/**/
!/runtime/**/migrations/**
__pycache__/
```

Git must be able to traverse the directories for the migration exceptions to
work. Keep the cache-directory exclusion last. General bytecode file patterns go
before the history exceptions: Django can load sourceless migration files outside
cache directories, so those files remain trackable too. After composing and
authoring history, add it with your source changes:

```sh
git add .gitignore runtime/*/migrations/
```

Adapt the prefix if `COMPOSE_OUTPUT_DIR` lives elsewhere. Authored
`MIGRATION_MODULES` mappings take precedence over generated defaults; track those
packages at their actual locations too. `None` keeps Django's native meaning of
disabling migrations for that app. A fresh checkout builds the surrounding
Python package before migration commands or serving.

## Disable, delete or uninstall

These are separate changes:

- **Delete a model from an enabled app:** Django detects the schema deletion,
  even when the app now has no models module. Its removal must pass the
  [drop guard](#advanced-the-drop-guard-and-history-cutoffs).
- **Disable an app:** remove it from the project's selected apps and compose
  again. Its retained migration history is represented by a history-only app
  configuration, without loading its old models or lifecycle hooks. Disabling
  alone does not create `DeleteModel` operations or remove database tables.
- **Uninstall a distribution:** first disable its apps and check retained Python
  imports while the distribution and its ownership metadata are still installed.
  Generated models, app configurations and migration history can still need its
  source code.

Keep selected source distributions installed at runtime. To audit a proposed
removal after updating the app selection and composing:

```sh
python manage.py check_migrations --imports
python manage.py check_migrations --imports --removing old-component historical-fields
```

The second command refuses a named distribution that provides an enabled app or
a retained history dependency. Unsupported or unresolved imports and native
loader failures also block the removal verdict. The command never uninstalls
anything. Run the project's own dependency and application checks before changing
its installation: this audit covers selected apps and retained migration imports,
not every possible runtime dependency.

The report reads every selected native migration module, including authored
migration packages, before relying on loaded migration objects. It follows imports
inside functions and project or historical helpers, recognizes literal
`import_module`, `import_string` and `__import__` calls, and uses Python lexical
bindings rather than merging unrelated aliases. Historical `apps.get_model()`
calls refer to migration state, not Python distribution names. The audit does not
apply migration operations or open a database connection for graph loading. It
can import ordinary migration modules for offline loader diagnostics, so their
top-level Python may run; the source report remains available if loading fails.

Distribution providers come from exact RECORD or PEP 610 file ownership.
Interpreter-owned imports do not block removal. Namespace contributors are
alternatives for namespace availability; concrete child modules still require
their exact providers. Distribution dependencies are leaves except for inspected
historical helpers. This is a static audit: arbitrary reflection or dynamically
constructed import machinery is not a general Python dependency proof. Recognized
non-literal dynamic imports and sourceless bytecode or extension migrations are
reported as unsupported. Loader diagnostics are skipped for unsupported reports
so opaque migration sources are not executed to inspect them.

## Schema and data migrations

Projects author ordinary Django migrations. Use `makemigrations --empty APP_LABEL`
to start a reviewed data migration. In `RunPython`, obtain models from the supplied
historical `apps` registry and use `schema_editor.connection.alias` for queries.
Declare native dependencies so Django applies schema and data work in order.
A final-shaped schema does not prove that earlier data work ran.

Django owns `--check`, `--dry-run`, `--empty`, `--merge` and `--update`, migration
serialization and destinations. Authoring uses the drop guard and can read
eligible databases. Native command failure semantics apply;
there is no separate multi-phase authoring rollback journal. Authoring and compose
do not write migration recorder rows, except an adoption, which records a label's
history only after proving it matches the database. `compose --check` compares native
state without querying a deployment database.

## Adopt a database whose history has no files

A database can outlive its history: the generated runtime was rebuilt without its
migration files, a checkout lost untracked ones, or the database came from another
project. Its recorder still lists the old migrations. Native `makemigrations` would
write a new `0001_initial` that `migrate` then fails to apply over existing tables, or
that an old row of the same name passes as applied without any check, and
`migrate --fake-initial` only checks that the initial's table and column names exist.

`makemigrations --adopt` first adopts each such label, then authors as usual. A
label is adopted when its database records rows none of its files hold, by name or
through a squash's `replaces`. Without files it gets an initial migration named
`0001_adopted`; with files, they must hold only plain schema operations, since the
effect of `RunPython`, `RunSQL`, `SeparateDatabaseAndState`, an intended drop or a
custom operation cannot be read back, and those are refused by name: migrate such a
label by hand. The state those migrations reach is created beside the real tables
under reference names, in a transaction that is always rolled back, and compared with
them through Django's introspection. On a match the label's migrations are recorded as
applied and its other rows removed, listed in the output. On a difference nothing is
written or recorded:

```text
makemigrations --adopt: database 'default' differs from the migrations of catalog:
  catalog_item.rank: null_ok False, expected True
  catalog_item.flags: type bit(3), expected bit(4)
  catalog_item: constraint CHECK ((rank < 2000)) missing
```

Migrate or restore the database to the shape of those migrations, restore the label's
committed files, or point the host at a database without that history.

| Compared | PostgreSQL | SQLite |
| --- | --- | --- |
| Tables, columns, nullability, collations, database defaults, field families | yes | yes |
| Column types | with modifiers (`format_type`: `varchar(40)`, `numeric(8,2)`, `vector(3)`) | declared type text; no decimal precision or scale |
| Comments | yes | none exist |
| Primary keys; foreign-key targets and database `on_delete` | yes | yes |
| Explicit index and constraint names | yes | yes |
| Index and constraint definitions: access method, opclasses, expressions, partial conditions, `include`, `nulls_distinct`, check conditions, deferral | yes (`pg_get_indexdef`, `pg_get_constraintdef`) | columns, uniqueness, kind and order only |

No backend compares Python-only field and model facts (defaults, choices, validators,
`related_name`), implicit index and constraint names, column order, rows, sequences,
triggers, views or grants, and none reports a table the history does not create. A
label without managed models has nothing to compare and keeps its rows.

Other refusals name their remedy:

- rows no file holds beside rows that match: restore the files, or remove the rows
  explicitly;
- files of a label that another label's files still depend on are gone: restore them,
  or remove the dependent label's files too so that both are adopted;
- an app extends the adopted label's models, so its initial migration needs that app's:
  take the app out of the composition, run again, then add it back;
- an initial migration needs another label's unwritten change: write and apply it first;
- rows on a database the router does not send the label to, history on more than one
  database, a backend that cannot roll back DDL, a table named with a schema, and a
  build error such as a missing extension type or a lock that does not come within ten
  seconds.

An adoption interrupted after writing its file resumes on the next run. Aliases that
name one database, such as a mirror of the default one, count as one database. On
PostgreSQL a run holds the advisory lock `provision` takes, once on each distinct database,
and refuses at once while another run or a provision holds it; on SQLite, a file another
run wrote first, or a database another run holds locked, is a refusal to run again, and
the files of the run that wrote first are kept.

The adoption needs `CREATE` on the database's schema and briefly locks the tables its
foreign keys reference. Run it while the host's services are stopped, as the authoring
job of a host's start-up chain does. `--dry-run` reports what it would adopt, without
listing the initial migration it would write for those labels, and `--check` exits 1
while an adoption is pending.

## Upgrade from the removed prerelease protocol

This candidate makes an explicit prerelease API cutoff. The former implementation
is preserved on `codex/deprecated-transitions-dev7`; projects using it must keep
their adopted prerelease pinned until they review pending schema and data work
against their actual native history and represent remaining work with explicit
native migrations. There is no automatic converter, fake application or generated
no-op origin that proves this work complete. Guarded reset is separate maintenance,
never an upgrade step.

`TransitionBinding`, `TransitionPlan`, `discover_transitions`, snapshot transition
arguments, baseline/adoption/sealing APIs and `adopt_transition` are removed.
Explicit `COMPOSE_TRANSITION_SOURCE` configuration fails with migration guidance;
the removed snapshot keyword fails normally. Leftover `compose_migrations` files
are inert assets: they are not discovered, imported, bound or scheduled. Helpers
still imported by native history remain required dependencies.

Compose preserves existing native migration bytes, modes, dependencies and relative
helper context, including previously bound origins, empty baseline origins and
legacy metadata. Old footer classes remain native Django migrations; their seals
are no longer interpreted. Do not rewrite or renumber that history during cutover.
An explicit native `makemigrations --update` retains Django's deliberate rewrite
semantics; the former seal-based ban is gone. Audit retained imports before
removing providers, using `check_migrations --imports --removing`.

## Advanced: the drop guard and history cutoffs

The [drop guard](SPEC.md#drop-guard) refuses a migration that would remove a column
or table still holding data, or delete a table another model still owns.
`makemigrations` applies it to what it autodetects; `migrate`, and therefore
`provision`, to the plan it is about to run, before any operation and also under
`--skip-checks`, judging only the history the project owns. The specification states
what it judges, on which databases, how it tells storage apart, and what it does not
judge.

A refusal names each migration, operation and the storage at stake with its remedy,
and nothing is migrated. Implement required data cutovers as reviewed migrations:
keep the storage, or move its data and [declare the drop](#declare-an-intended-drop).
Integrations exempt rows they retire with `MigrationPolicy`. Proving an unindexed
column empty scans its table.

On upgrade, a host whose unapplied history removes storage that still holds
data is refused at `migrate` and `provision` until each named removal is reviewed.

### Declare an intended drop

A migration may first move data elsewhere and then remove the old storage, which
still holds that data when `migrate` starts. Declare that drop by writing the
removal with `IntendedRemoveField` or `IntendedDeleteModel` from
`django_compose.operations` instead of the native operation:

```python
from django.db import migrations
from django_compose.operations import IntendedRemoveField


def move_prices(apps, schema_editor):
    Item = apps.get_model("catalog", "Item")
    Price = apps.get_model("catalog", "Price")
    alias = schema_editor.connection.alias
    Price._base_manager.using(alias).bulk_create(
        Price(item_id=pk, amount=amount)
        for pk, amount in Item._base_manager.using(alias).values_list("pk", "price")
    )


class Migration(migrations.Migration):
    dependencies = [("catalog", "0007_price")]
    operations = [
        migrations.RunPython(move_prices, migrations.RunPython.noop),
        IntendedRemoveField(model_name="item", name="price"),
    ]
```

A declaration covers only its own operation; other removals in the same migration,
or the same storage removed by another migration, remain guarded. Operations that
drop no stored data, such as `RemoveConstraint`, stay native. A `RunPython` that
copies data may leave the source holding it: the declaration is what allows the drop.
The import becomes part of retained history; the module imports only Django.

`makemigrations` keeps refusing to autodetect a drop while an eligible database still
holds the data. Author the cutover migration first, for example from
`makemigrations --empty`, so the models and history agree.

### History cutoffs

`retire_history <label>` is an explicit cutoff for a history-only app. It requires
consistent, fully applied history across the configured databases selected by
Django's native model eligibility and routers, and no retained migrations in
another app depending on the retired nodes. The database scope includes historical
and transient model routes,
`RunSQL`/`RunPython` hints and nested database operations. Custom operations whose
routes cannot be inferred require every configured alias. Rebase or squash
incoming dependencies first. Databases absent from the command's settings are
outside that proof.

Its optional `--purge` authors and applies a final native deletion migration
across the same database scope before retirement. It refuses deletion of tables
still owned by active models before authoring or applying changes. A failed
application retains that migration for retry and does not mark retirement
complete. The purge is the explicit decision to drop that data, applied on each
deployment with `retire_history <label> --purge`; the [drop guard](SPEC.md#drop-guard)
states how `migrate` treats a pending purge migration. Successful
retirement updates the build record under the normal writer lock; the next
compose removes the history-only configuration. Removing the retired migration
package from version control is a separate coordinated cutoff decision.

`reset_migration_history` replaces an explicitly selected, fully applied,
model-clean history with fresh initial migrations. It refuses unsafe cross-app
or multi-database scope, uses transactional recorder updates, and restores file
bytes and modes if authoring or recording fails. Read the command's
`--help` and review its scope before use. Neither operation is part of ordinary
development, build cleanup or deployment.

A fresh clone may retain only the generated package's durable migration history.
The [first-compose scaffold contract](SPEC.md#generated-output-and-freshness)
defines the accepted layout and preserves history bytes and modes, including
history for disabled apps. No foreign generated marker is needed.
