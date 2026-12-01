# 0006: adopt a database whose history has no files

Status: accepted.

A host that authors its own history on every run (a development or disposable
staging host) meets a database that already records migrations its files no
longer hold: the generated runtime was rebuilt, a checkout lost its untracked
migrations, or a database outlived the project that created it. Native Django has
two answers, both wrong here. `makemigrations` writes a new `0001_initial` and
`migrate` then tries to create tables that exist, or, where an old row already
says `0001_initial`, records nothing and never checks the schema. `migrate
--fake-initial` (`MigrationExecutor.detect_soft_applied`) checks only that the
initial migration's table and column names exist, and trusts any recorder row of
the same name. The project-history labels and the history-only rules that tell
which labels count belong to this package, so the missing behaviour is owned here.

## Decision

`makemigrations --adopt` adopts, then authors. The [specification](../SPEC.md#native-history)
states the contract; this record keeps the choices behind it.

- **Owner and seam.** A mode of this package's drop-guarded `makemigrations`, so the
  job that authors history also adopts it, in one process, before authoring. It
  covers the composed host's `authoring_labels()`: the build record's history labels
  less history-only labels and labels whose migrations `MIGRATION_MODULES` switches
  off. `--adopt` never prompts.
- **Candidates.** A recorded row matches when it names one of the label's migration
  files or a migration a file's `replaces` lists. A label whose database records rows
  and which has no files is adopted by writing its initial migration. A label with
  files, none of whose rows match, is adopted only when every operation in its files
  is a plain schema operation the comparison covers; `RunPython`, `RunSQL`,
  `SeparateDatabaseAndState`, `IntendedRemoveField`, `IntendedDeleteModel` and any
  custom operation are refused by name, since their effect on the schema or the data
  cannot be read back. This also recovers an adoption interrupted after its file was
  written. Rows that match nothing beside rows that do are refused: restore the files,
  or remove the rows explicitly.
- **The comparison builds what the history creates.** Comparing composed fields with
  introspection directly needs a field-to-backend-type map, which Django does not
  own and which breaks on extension types. Instead the label's migration state is
  created beside the real tables, under deterministic reference names for every
  explicit storage name (tables, many-to-many tables, index and constraint names),
  inside a transaction that is always rolled back, and both sides are read through the
  same introspection. Objects are paired through the model. Explicit index and
  constraint names are compared with the real table's directly, since later
  migrations address them by name. Backends that cannot roll back DDL are refused.
- **Writing recorder rows.** This is the first authoring path that writes migration
  recorder rows. It is safe because it writes only after a proven match, records
  exactly the label's migration nodes and removes only that label's unmatched rows,
  in one transaction with the file rollback `reset_migration_history` uses (one shared
  helper), and does nothing at all when there are no candidates. A difference writes
  and records nothing and prints the per-table, per-column diff.
- **One database.** The database comes from the router; rows on a database the label
  is not routed to, rows on two databases, or candidates on two databases are refused,
  since one recorder transaction cannot span them.

## Compared, and not

Both sides go through the same backend introspection. Every backend compares tables,
columns, field families, nullability, collations, database defaults, primary keys,
foreign-key targets with their database `on_delete`, and explicit index and constraint
names. PostgreSQL adds each column's `format_type` (type modifiers such as `vector(3)`)
and each index's and constraint's own definition (`pg_get_indexdef`,
`pg_get_constraintdef`, own names left out, reference names mapped back), so access
methods, opclasses, expressions, partial and check conditions, `include`,
`nulls_distinct` and deferral count; a review showed that without them an `hnsw`
opclass, a check condition and a partial condition each adopted a mismatch. Other
backends compare name-free shapes (columns, uniqueness, kind, order) and do not see
those; SQLite reports no decimal precision or scale and has no comments. No backend
compares Python-only field and model facts, implicit names, column order, rows,
sequences, triggers, views or grants, or reports tables the history does not create. A
label without managed models has nothing to compare and is left as it is.

## Concurrency

A run holds the advisory lock `provision` takes, without waiting, once on each distinct
PostgreSQL database: a concurrent run or provision refuses at once. Aliases naming one
database share that lock, since a second session of the same run would otherwise wait on
the first, and they share one reading of its recorder rows. On other backends a file
another run wrote first, or a database another run holds locked, refuses the later run,
and a failed run removes only the files it wrote.

## Compatibility

New option; no existing behaviour changes. `makemigrations` without `--adopt` still
writes no recorder rows. `--wait-db SECONDS` is a separate option on the same command
and waits for every configured database. `wait_for_database` no longer prefixes its
messages with `provision:`.
