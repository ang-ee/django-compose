# Model declarations

A reusable app declares abstract Django models. django-compose generates the
concrete models for a project's selected apps; Django constructs them and owns
their fields, managers, ORM behavior and migration state.

All examples use `Composable` from `django_compose.models`. Each declaration
explicitly sets `Meta.abstract = True`. The keyword describes the generated
result; it does not change Django's abstractness rule for the authored class.

## Give a model its own identity

In `catalog/models.py`:

```python
from django.db import models
from django_compose.models import Composable


class Item(Composable, concrete=True):
    title = models.CharField(max_length=100)

    class Meta:
        abstract = True
        ordering = ["title"]

    def describe(self) -> str:
        return self.title
```

`concrete=True` generates the registered `catalog.Item`, normally stored in
`catalog_item`. Its native `Meta` options, fields and methods carry into the
generated model, which is what [other code imports](#use-the-generated-model).

## Extend that model in another app

In `reviews/models.py`:

```python
from django.db import models
from django_compose.models import Composable


class Rating(Composable, extends="catalog.Item"):
    rating = models.PositiveSmallIntegerField(default=0)

    class Meta:
        abstract = True

    def is_recommended(self) -> bool:
        return self.rating >= 4
```

With both apps selected, the generated `catalog.Item` has `title`, `rating`,
`describe()` and `is_recommended()`. `Rating` adds no table, parent link or
registered model. Its `extends` target must be a declared concrete model in the
selected apps. Targets use `app_label.Model`, with Django's case-insensitive
model-name lookup.

The extension is an extra abstract base of the generated model. This lets an
optional app contribute to a shared model without editing the app that defines
it. It differs from putting a ForeignKey to an independent `Rating` model: here
the rating is a column on each item.

### Extend every model with a shared base

`extends` also takes an abstract base class itself. The extension then reaches every
composed model, in every selected app, whose declaration inherits from that class:

```python
from django.db import models
from django_compose.models import Composable
from shared.models import BaseModel


class Owned(Composable, extends=BaseModel):
    owner = models.CharField(max_length=100, blank=True)

    class Meta:
        abstract = True
```

- An extension of a base comes before the extensions that name the model, and both come
  before the model's own declaration. Its `save()` therefore runs first. An extension
  built on another one comes before it, wherever either is declared.
- A model whose own declaration already subclasses the extension keeps it in that place.
- Subclass `Composable` unless the extension uses what the base defines. If it does,
  subclass the base, `class Owned(BaseModel, extends=BaseModel)`, so that type checkers
  know those members. The extension then carries the base's fields too, so a model that
  redefines one is refused, and a model that removes one with `name = None` gets it back.
- A manager on the extension becomes the default manager of each model reached, before the
  model's own `objects`, unless the model sets `Meta.default_manager_name`.
- A child declared with `inherits` does not get the extension again when its concrete
  parent, or a parent further up, already has it. It inherits it from that parent, so a
  method the child's own declaration or its own extensions define runs **before** the
  extension's. A rule the extension enforces in `save()` is skipped when a child's
  `save()` does not call `super()`.
- Fields and constraints are added to each model reached, so each gets a migration. Use
  `%(app_label)s` and `%(class)s` in constraint names and in a relation's `related_name`.
- A base that no selected model inherits from is accepted and adds nothing. Without the
  app declaring the extension, nothing of it remains in the generated models.
- `extends=Composable` reaches every composed model. The class of one composed model is
  refused: name that model, as in `extends="catalog.Item"`.

## Create a child with its own table

Append this declaration in `catalog/models.py`:

```python
class DigitalItem(Composable, inherits="catalog.Item"):
    download_url = models.URLField()

    class Meta:
        abstract = True
```

`inherits` generates a child using Django's native multi-table inheritance.
There are now two concrete models and two tables:

| Model | Table contents |
| --- | --- |
| `catalog.Item` | Item fields, including selected extensions such as `rating` |
| `catalog.DigitalItem` | `download_url` and Django's parent link to `Item` |

The generated child has an `item_ptr` parent link and inherits access to item
fields and behavior. Its fields remain distinct from the parent's table, so
different field attributes may use the same `db_column` in these separate tables.

`inherits` already implies a concrete model. Do not repeat `concrete=True` on
the same declaration. `extends` merges an abstract class into an existing
model; `inherits` creates a concrete child of that model.

After compose, native migration authoring/application, and Django setup:

```python
from catalog.models import DigitalItem

item = DigitalItem.objects.create(
    title="An ebook", rating=5, download_url="https://example.com/book.pdf"
)
assert item.item_ptr.title == "An ebook"
assert item.is_recommended()
```

## Demand a concrete ancestor

An abstract base can require the generated models using it to descend from a
particular concrete model. Add these declarations in `catalog/models.py` after
`DigitalItem`:

```python
class ItemDetails(Composable, demands="catalog.Item"):
    class Meta:
        abstract = True

    def item_title(self) -> str:
        return self.title


class Download(ItemDetails, inherits="catalog.DigitalItem"):
    download_count = models.PositiveIntegerField(default=0)

    class Meta:
        abstract = True
```

`Download` satisfies the demand indirectly: its concrete parent is `DigitalItem`,
whose parent is `Item`. `demands` checks the concrete parent chain; it does not
add a table, parent or field by itself. Declaring `Download` with `concrete=True`
and no inherited concrete parent would fail this demand.

Only `demands` applies through the full Python MRO, including abstract bases of
extension classes. `concrete`, `extends` and `inherits` apply only to the class
that declares them. A helper subclass with no own declaration stays a helper.
`demands` may accompany another keyword or stand alone on an abstract base.

## Use the generated model

In code that loads after your models, such as views, forms, admin and tests, import a
model from the app that declares it, as in any Django project:

```python
from catalog.models import Item

Item.objects.filter(rating__gte=4)
```

This `Item` is the generated model, with the fields and methods of every selected
extension, such as `rating`. It is the same class as
`apps.get_model("catalog", "Item")`, which still works.

**The class you import is not the one written in the file.** Once every app has
loaded its models, and before any `AppConfig.ready()` runs, django-compose
replaces the name `Item` in `catalog.models` with the generated model. The same
happens in any other loaded module of the `catalog` app that exports it under that
name, such as a `models/` package's `__init__.py` and its `models/item.py`. This
applies to declarations with `concrete=True` or `inherits`. Extensions, mixins and
other abstract classes stay as written.

Never import from the generated output folder, `runtime` in these examples. Its
name is a project setting, so a reusable app cannot rely on it.

### Inside `models.py`

A `models.py` loads before the replacement. A model imported there at the top, or
declared in the same file, is still the abstract declaration while the file runs. The
same goes for every module a `models.py` imports, such as `managers.py` or
`services.py`: a model of another app imported at its top stays abstract there.

| Task | Write | Otherwise |
| --- | --- | --- |
| Link to a model | `models.ForeignKey("catalog.Item", ...)` | Django refuses a relation to an abstract class |
| Use another app's model in a method | `from catalog import models as catalog` at the top, then `catalog.Item` in the method | With `from catalog.models import Item` at the top, `Item` stays abstract, and `Item.objects` raises `AttributeError` |
| Connect a model signal | `@receiver(post_save, sender="catalog.Item")`, or connect in `AppConfig.ready()` | The receiver would never run, so django-compose refuses to start |
| Call the parent method | `super().save()` | `super(Item, self).save()` calls itself until Python raises `RecursionError`. So does `catalog.Item.save(self)` in an extension of `Item` |

The signal check covers Django's own model signals, such as `post_save`. A custom
`Signal` connected with `sender=Item` at the top of a `models.py` is not detected
and silently never runs. Connect those in `ready()`.

Importing the module works because `catalog.Item` is looked up each time the method
runs, after the replacement:

```python
from catalog import models as catalog


class Shelf(Composable, concrete=True):
    class Meta:
        abstract = True

    def item_count(self) -> int:
        return catalog.Item.objects.count()
```

Code that runs while the file loads, such as a class attribute `model = catalog.Item`
or a default argument, still gets the abstract declaration.

A method may use a model declared in its own file by its plain name, for the same reason.

For example, in the same catalog app:

```python
class Bookmark(Composable, concrete=True):
    item = models.ForeignKey("catalog.Item", on_delete=models.CASCADE)

    class Meta:
        abstract = True
```

Django resolves `catalog.Item` to the generated model.

## Find a model's children and parents

`inherits` creates ordinary Django multi-table inheritance.
`django_compose.inheritance` reads it, for generated and hand-written models alike.
Use it once Django has loaded all models, such as in `ready()` or a request.

These functions read model metadata and query nothing:

| Function | Returns |
| --- | --- |
| `concrete_children(model)` | The models whose own parent link points at `model`, in label order |
| `concrete_family(model)` | `model` with every ancestor, descendant and sibling, in label order |
| `nearest_ancestor(model, candidates)` | `model` or its nearest ancestor among `candidates`, or `None` |
| `child_accessor(parent, child)` | The attribute name Django uses on a parent row for its direct child row |

- A **proxy** stands for its concrete model and is never listed.
- An **unmanaged** relative is not listed, because Django does not create its table.
  Managed models below it are. You can still pass an unmanaged model to any function.
- A model with **several concrete parents** is a child of each, which also makes them
  one family.

These two read rows:

```python
from django_compose.inheritance import child_row, most_derived_row

book = child_row(item, Book)      # the Book for this item, or None
actual = most_derived_row(item)   # the item's most specific row, or item itself
```

`child_row` follows the declared parent links, so it also finds a child with its own
primary key, a grandchild, or a sibling through their shared parent. A row that is
already a `Book` is returned as it is.

- **Prefetched rows:** a direct child loaded by `select_related` or `prefetch_related`
  is used without a query, including when it was found absent and when a `Prefetch`
  queryset filtered it.
- **Database:** otherwise the child's base manager reads the database Django routes to
  for that row, by default the one the row came from.
- **Your own queryset:** `child_row(item, Book, queryset=Book.objects.visible_to(user))`
  always queries, so its filters and database decide the result and prefetched rows are
  ignored. Access policy stays with the caller: without a queryset, none is applied.

`most_derived_row` tries the managed descendants with the most ancestors first, then by label,
with at most one query each. If an item has rows in several branches, the first one
found is returned.

## Native behavior and composition errors

The generated class lists extensions of a shared base, then those naming the model,
each in selected-app/declaration order, followed by the original abstract model and then its concrete parent. Python
resolves methods and properties through the resulting MRO. Use cooperative
`super()` where multiple bases participate in a method.

The generated class has the docstring of the original declaration, never that of an
extension. Without one its docstring is empty, so tools that show model docstrings,
such as a GraphQL schema, have nothing to show.

Managers remain native Django managers. An extension manager overrides a manager
of the same name on the original declaration. Two extensions declaring distinct
managers under the same name are refused. Shared abstract ancestry counts once.

The original declaration owns model-wide `Meta` policy, such as ordering.
Extensions may add native constraints and set structural `abstract`/`app_label`
options. Other native `Meta` options on extensions are refused. Constraint names
use Django's normal interpolation, and duplicate effective names fail.

Composition also refuses conflicting field names, ForeignKey attribute names
such as `item_id`, database columns within one table and field/manager names,
including across concrete ancestors. A child cannot redeclare a field inherited
from its concrete parent. Unknown targets, missing demanded ancestors and
inheritance cycles fail before generated models are used.
Move shared declarations to a common abstract base rather than repeat fields.

Integration metadata cannot replace generated structural fields. Composition
checks Django's constructed metadata, including implicit parent links such as
`item_ptr` and `item_ptr_id`, before artifact hooks and ready callbacks. Ordinary
implicit and explicit Django parent links remain supported.

`concrete`, `extends` and `inherits` are mutually exclusive, including an explicit
`concrete=False`. The [API reference](SPEC.md#model-declarations) defines the
complete validation contract. Use [project configuration](configuration.md) to
select these apps and [migration guidance](migrations.md) for the build and
schema-change workflow.
