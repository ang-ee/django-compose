"""Source-only native model fixtures for disposable mypy hosts."""

MODEL_SOURCE = """
from __future__ import annotations
from uuid import uuid4
from django.db import models
from django_compose.models import Composable
class EntityQuerySet[T: models.Model](models.QuerySet[T]):
    def tagged(self) -> EntityQuerySet[T]:
        return self
class EntityManager[T: models.Model](models.Manager[T]):
    def label(self) -> str:
        return "entity"
class Entity(Composable, concrete=True):
    key = models.UUIDField(primary_key=True, default=uuid4)
    title = models.CharField(max_length=30)
    objects = EntityManager.from_queryset(EntityQuerySet)()
    def winner(self) -> str:
        return "source"
    class Meta:
        abstract = True
        base_manager_name = "objects"
class Shared(Composable):
    shared = models.IntegerField()
    class Meta:
        abstract = True
class Required(Composable, demands="modelapp.Entity"):
    def parent_title(self) -> str:
        return self.title
    class Meta:
        abstract = True
class Child(Required, inherits="modelapp.Entity"):
    active = models.BooleanField()
    class Meta:
        abstract = True
class Grandchild(Required, inherits="modelapp.Child"):
    class Meta:
        abstract = True
class ExplicitManager[T: models.Model](models.Manager[T]):
    def alternate(self) -> int:
        return 1
class ExplicitChild(Required, inherits="modelapp.Entity"):
    objects = ExplicitManager()
    class Meta:
        abstract = True
        base_manager_name = "objects"
class Link(Composable, concrete=True):
    entity = models.ForeignKey("modelapp.Entity", on_delete=models.CASCADE)
    entities = models.ManyToManyField("modelapp.Entity", related_name="all_links")
    class Meta:
        abstract = True
class Ordinary(Composable):
    count = models.IntegerField()
from .donors import Audit as Audit, Extra as Extra, ChildComponent as ChildComponent
"""

DONOR_SOURCE = """
from typing import Self, overload
from django.db import models
from django_compose.models import Composable
from .models import Shared
class GenericMethods[T]:
    def echo(self, value: T) -> T:
        return value
    @classmethod
    def echo_class(cls, value: T) -> T:
        return value
class Descriptor:
    def __get__(self, row: object, owner: type[object] | None = None) -> str:
        return "description"
    def __set__(self, row: object, value: str) -> None:
        pass
class Audit(Shared, GenericMethods[int], extends="modelapp.Entity"):
    rank = models.IntegerField()
    description: Descriptor = Descriptor()
    def score(self) -> int:
        return self.rank
    def clone(self) -> Self:
        return self
    @classmethod
    def make(cls) -> Self:
        return cls()
    @staticmethod
    def format(value: int) -> str:
        return str(value)
    @property
    def display(self) -> str:
        return self.title
    @display.setter
    def display(self, value: str) -> None:
        self.title = value
    @property
    def read_only(self) -> int:
        return self.rank
    @property
    def reflected(self) -> Self:
        return self
    @overload
    def convert(self, value: int) -> int: ...
    @overload
    def convert(self, value: str) -> str: ...
    def convert(self, value: int | str) -> int | str:
        return value
    def winner(self) -> str:
        return "audit"
    class Meta:
        abstract = True
class ChildComponent(Composable, extends="modelapp.Child"):
    adopted = models.BooleanField()
    def ancestor_title(self) -> str:
        return self.title
    class Meta:
        abstract = True
class Extra(Shared, extends="modelapp.Entity"):
    note = models.CharField(max_length=30)
    def extra(self) -> str:
        return self.note
    class Meta:
        abstract = True
"""

POSITIVE = """
from typing import assert_type
from uuid import UUID
from django.apps import apps
from modelapp.models import Entity, Child, Link, Required, Ordinary, ExplicitChild, Grandchild
from typed_runtime.modelapp.models import Entity as ConcreteEntity

def check(entity: Entity, child: Child, link: Link, required: Required, grandchild: Grandchild) -> None:
    assert_type(entity.rank, int)
    assert_type(entity.shared, int)
    assert_type(entity.note, str)
    assert_type(entity.score(), int)
    assert_type(entity.extra(), str)
    assert_type(child.score(), int)
    assert_type(child.adopted, bool)
    assert_type(child.ancestor_title(), str)
    assert_type(grandchild.title, str)
    assert_type(grandchild.ancestor_title(), str)
    assert_type(grandchild.clone(), Grandchild)
    assert_type(Grandchild(title="new", rank=1), Grandchild)
    assert_type(entity.clone(), Entity)
    assert_type(child.clone(), Child)
    assert_type(Entity.make(), Entity)
    assert_type(Child.make(), Child)
    assert_type(entity.display, str)
    entity.display = "changed"
    assert_type(entity.read_only, int)
    assert_type(entity.reflected, Entity)
    assert_type(child.reflected, Child)
    assert_type(entity.description, str)
    entity.description = "changed"
    assert_type(entity.convert(1), int)
    assert_type(entity.convert("text"), str)
    assert_type(entity.format(1), str)
    assert_type(Entity.format(1), str)
    assert_type(entity.echo(1), int)
    assert_type(child.echo(1), int)
    assert_type(Entity.echo_class(1), int)
    assert_type(entity.winner(), str)
    assert_type(child.title, str)
    assert_type(child.entity_ptr, ConcreteEntity)
    assert_type(child.entity_ptr_id, UUID)
    child.entity_ptr = entity
    assert_type(link.entity, ConcreteEntity)
    assert_type(link.entity_id, UUID)
    link.entity = child
    link.entities.add(entity, child)
    assert_type(link.entities.get().score(), int)
    assert_type(list(link.entities.all()), list[Entity])
    assert_type(entity.link_set.get().entity.score(), int)
    assert_type(required.title, str)
    assert_type(required.parent_title(), str)
    assert_type(Entity.objects.label(), str)
    assert_type(Entity.objects.tagged().get(), Entity)
    assert_type(Child.objects.label(), str)
    assert_type(Child.objects.tagged().get(), Child)
    assert_type(Required._base_manager.label(), str)
    assert_type(ExplicitChild._base_manager.alternate(), int)
    assert_type(ExplicitChild._default_manager.alternate(), int)
    assert_type(ExplicitChild.objects.get(), ExplicitChild)
    assert_type(Ordinary.objects.get().count, int)
    assert_type(apps.get_model("modelapp.Entity").objects.get().score(), int)
"""

NEGATIVE = """
from modelapp.models import Entity, Child, Link, Required, Ordinary, ExplicitChild, Grandchild

def check(entity: Entity, child: Child, link: Link, required: Required, grandchild: Grandchild) -> None:
    entity.rank = {}
    entity.note = {}
    entity.score(1)
    entity.extra(1)
    entity.display = 1
    entity.read_only = 1
    entity.description = 1
    entity.echo("bad")
    entity.echo_class("bad")
    entity.convert([])
    entity.format("bad")
    entity.missing()
    child.adopted = {}
    grandchild.title = {}
    child.entity_ptr = link
    link.entity = link
    link.entity_id = {}
    link.entities.add(link)
    link.entity.missing()
    entity.link_set.missing()
    required.title = {}
    required.missing()
    Entity.objects.filter(unknown=1)
    Child.objects.missing()
    Required._base_manager.missing()
    ExplicitChild._base_manager.label()
    ExplicitChild._default_manager.label()
    Ordinary.objects.get().count = {}
    Required()
"""

RUNTIME_MODELS = """
from __future__ import annotations
from typing import Generic, TypeVar, overload
from django.db import models
T = TypeVar("T", bound=models.Model)
class Rows(Generic[T]):
    @overload
    def __get__(self, instance: None, owner: type[models.Model]) -> models.Manager[T]: ...
    @overload
    def __get__(self, instance: models.Model, owner: type[models.Model]) -> models.Manager[T]: ...
    def __get__(self, instance: models.Model | None, owner: type[models.Model]) -> models.Manager[T]:
        raise NotImplementedError
class AnchorManager(models.Manager[T]):
    def anchored(self) -> str:
        return "anchored"
class Anchor(models.Model):
    name = models.CharField(max_length=40)
    rows: Rows[models.Model] = Rows()
    objects = AnchorManager()
class Membership(models.Model):
    row = models.ForeignKey("modelapp.RuntimeRow", on_delete=models.CASCADE)
    anchor = models.ForeignKey("modelapp.Anchor", on_delete=models.CASCADE)
class RowBase(models.Model):
    number = models.IntegerField()
    inherited_anchor = models.ForeignKey("modelapp.Anchor",
        on_delete=models.CASCADE, null=True, related_name="+")
    inherited_anchors = models.ManyToManyField("modelapp.Anchor", related_name="+")
    class Meta:
        abstract = True
class RowManager(models.Manager[T]):
    def selected(self) -> str:
        return "selected"
"""

RUNTIME_FACTORY = """
from django.db import models
from modelapp import models as declarations

def install():
    setattr(declarations, "RuntimeRow", type("RuntimeRow", (declarations.RowBase,), {
        "__module__": declarations.__name__,
        "Meta": type("Meta", (), {"app_label": "modelapp"}),
        "label": models.CharField(max_length=50),
        "note": models.TextField(null=True),
        "anchor": models.ForeignKey(declarations.Anchor, on_delete=models.CASCADE, related_name="records"),
        "optional_anchor": models.ForeignKey(declarations.Anchor,
            on_delete=models.CASCADE, related_name="+", null=True),
        "anchors": models.ManyToManyField(declarations.Anchor, related_name="m2m_rows"),
        "members": models.ManyToManyField(declarations.Anchor,
            through=declarations.Membership, related_name="member_rows"),
        "objects": declarations.RowManager(),
    }))
"""

RUNTIME_ADAPTER = """
from collections.abc import Callable
from django.apps import apps
from mypy.nodes import TypeInfo
from mypy.plugin import AttributeContext, Plugin
from mypy.types import Instance, Type, get_proper_type

class Adapter(Plugin):
    def get_class_attribute_hook(self, fullname: str) -> Callable[[AttributeContext], Type] | None:
        return self.rows if fullname == "modelapp.models.Anchor.rows" else None

    def rows(self, ctx: AttributeContext) -> Type:
        model = apps.get_model("modelapp", "RuntimeRow")
        symbol = self.lookup_fully_qualified(f"{model.__module__}.{model.__name__}")
        assert symbol is not None and isinstance(symbol.node, TypeInfo)
        descriptor = get_proper_type(ctx.default_attr_type)
        assert isinstance(descriptor, Instance)
        return descriptor.copy_modified(args=[Instance(symbol.node, [])])

def plugin(version: str) -> type[Adapter]:
    return Adapter
"""

RUNTIME_CONSUMER = """
from typing import assert_type
from django.db.models import QuerySet
from modelapp.models import Anchor, RuntimeRow
from modelapp.models import Membership

def consume(row: RuntimeRow, anchor: Anchor) -> None:
    assert_type(row.label, str)
    assert_type(row.number, int)
    assert_type(row.note, str | None)
    assert_type(row.anchor, Anchor)
    assert_type(row.optional_anchor, Anchor | None)
    assert_type(row.inherited_anchor, Anchor | None)
    assert_type(row.inherited_anchors.get(), Anchor)
    assert_type(Membership.objects.get().anchor, Anchor)
    assert_type(row.anchor_id, int)
    assert_type(RuntimeRow.objects.selected(), str)
    assert_type(RuntimeRow.objects.get(), RuntimeRow)
    assert_type(Anchor.rows.get(), RuntimeRow)
    assert_type(anchor.records.get(), RuntimeRow)
    assert_type(row.anchors.get(), Anchor)
    assert_type(row.anchors.anchored(), str)
    assert_type(row.members.get(), Anchor)
    assert_type(row.members.anchored(), str)
    assert_type(anchor.m2m_rows.get(), RuntimeRow)
    assert_type(anchor.m2m_rows.selected(), str)
    assert_type(anchor.member_rows.get(), RuntimeRow)
    assert_type(anchor.member_rows.selected(), str)
    assert_type(RuntimeRow.anchors.through.objects.get().runtimerow, RuntimeRow)
    assert_type(RuntimeRow.anchors.through.objects.get().anchor, Anchor)
    assert_type(RuntimeRow.inherited_anchors.through.objects.get().runtimerow, RuntimeRow)
    assert_type(RuntimeRow.inherited_anchors.through.objects.get().anchor, Anchor)
    assert_type(RuntimeRow.members.through.objects.get().row, RuntimeRow)
    assert_type(RuntimeRow.members.through.objects.get(), Membership)
    row.anchors.add(anchor)
    row.members.add(anchor)
    anchor.m2m_rows.add(row)
    anchor.member_rows.add(row)
    assert_type(RuntimeRow.objects.all(), QuerySet[RuntimeRow, RuntimeRow])
    row.label = "text"
    row.note = None
    row.anchor = anchor
    row.optional_anchor = anchor
    row.optional_anchor = None
"""

RUNTIME_RELATION_NEGATIVE = """
def invalid_relations(row: RuntimeRow, anchor: Anchor) -> None:
    row.anchor = row
    row.optional_anchor = row
    row.anchors.add(row)
    row.members.add(row)
    anchor.m2m_rows.add(anchor)
    anchor.member_rows.add(anchor)
"""

# A parent chain whose root is declared last: the middle target becomes
# resolvable, and is rebased on the root, one semantic-analysis iteration late.
CHAIN_MODELS = """
from django.db import models
from django_compose.models import Composable
class Archive(Composable):
    def archive(self) -> bool:
        return True
    class Meta:
        abstract = True
{middle}
class Party(Archive, Composable, concrete=True):
    name = models.CharField(max_length=30)
    class Meta:
        abstract = True
from .donors import CompanyBilling as CompanyBilling
"""

CHAIN_TARGET = """
class Organization(Composable, inherits="modelapp.Party"):
    legal_name = models.CharField(max_length=30)
    class Meta:
        abstract = True
"""

CHAIN_SOURCE = """
class Company(Archive, Composable, inherits="modelapp.Organization"):
    code = models.CharField(max_length=30)
    class Meta:
        abstract = True
"""

CHAIN_DONOR = """
from django.db import models
from django_compose.models import Composable
class CompanyBilling(Composable, extends="modelapp.Company"):
    vat = models.CharField(max_length=30)
    def billed(self) -> int:
        return 1
    class Meta:
        abstract = True
"""

CHAIN_CONSUMER = """
from typing import assert_type
from django.db import models
from modelapp.models import Company, CompanyBilling, Organization, Party
from typed_runtime.modelapp.models import Company as ConcreteCompany

def check(concrete: ConcreteCompany, company: Company, billing: CompanyBilling) -> None:
    model: models.Model = concrete
    source: Company = concrete
    donor: CompanyBilling = concrete
    parent: Organization = concrete
    root: Party = company
    donor_root: Party = billing
    assert_type(concrete.code, str)
    assert_type(concrete.vat, str)
    assert_type(concrete.billed(), int)
    assert_type(concrete.legal_name, str)
    assert_type(concrete.name, str)
    assert_type(concrete.archive(), bool)
    assert_type(ConcreteCompany.objects.get(), ConcreteCompany)
"""
