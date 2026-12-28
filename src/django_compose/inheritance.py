"""Read native multi-table inheritance: which models are related, and which rows exist.

Model functions read Django's loaded registry and query nothing. Row functions query
through the child's base manager or the caller's queryset, whose access policy they keep.
A proxy stands for its concrete model and is never returned as a relative.
"""

from __future__ import annotations

from collections.abc import Container, Iterable, Iterator
from typing import Any, cast

from django.core.exceptions import ImproperlyConfigured
from django.db import models


def _concrete(model: type[models.Model]) -> type[models.Model]:
    concrete = model._meta.concrete_model
    if concrete is None:
        raise ImproperlyConfigured(f"{model._meta.label} is abstract and has no table")
    return concrete


def _ancestors(model: type[models.Model]) -> Iterator[type[models.Model]]:
    """Yield concrete ancestors, nearest generation first, each in base-class order."""
    seen: set[type[models.Model]] = set()
    generation = [_concrete(model)]
    while generation:
        parents = dict.fromkeys(parent for child in generation for parent in child._meta.parents)
        generation = [parent for parent in parents if parent not in seen]
        seen.update(generation)
        yield from generation


def _child_relation(parent: type[models.Model], child: type[models.Model]) -> models.OneToOneRel | None:
    """Return the reverse side of ``child``'s own parent link to ``parent``, if it has one."""
    link = _concrete(child)._meta.parents.get(_concrete(parent))
    return None if link is None else cast(models.OneToOneRel, link.remote_field)


def _children(model: type[models.Model]) -> set[type[models.Model]]:
    """Return every model whose own parent link points at ``model``, unmanaged ones included."""
    parent = _concrete(model)
    return {
        child
        for relation in parent._meta.get_fields(include_hidden=True)
        if isinstance(relation, models.OneToOneRel)
        and (child := relation.related_model)._meta.parents.get(parent) is relation.field
    }


def _listed(found: Iterable[type[models.Model]]) -> tuple[type[models.Model], ...]:
    return tuple(
        sorted((model for model in found if model._meta.managed), key=lambda model: model._meta.label_lower)
    )


def concrete_children[T: models.Model](model: type[T]) -> tuple[type[T], ...]:
    """Return the models whose own parent link points at ``model``, in label order.

    A model with several concrete parents is a child of each. Unmanaged children are
    left out, because Django does not create their tables.
    """
    return cast(tuple[type[T], ...], _listed(_children(model)))


def concrete_family(model: type[models.Model]) -> tuple[type[models.Model], ...]:
    """Return ``model`` and every model that parent links connect to it, in label order.

    The family holds ancestors, descendants and siblings, and any other parents of those.
    Other unmanaged models are left out, but models beyond them are found.
    """
    start = _concrete(model)
    family = {start}
    pending = [start]
    while pending:
        member = pending.pop()
        found = {*member._meta.parents, *_children(member)} - family
        family |= found
        pending.extend(found)
    return tuple(
        sorted({start, *_listed(family)}, key=lambda member: member._meta.label_lower),
    )


def nearest_ancestor(
    model: type[models.Model], candidates: Container[type[models.Model]]
) -> type[models.Model] | None:
    """Return ``model`` itself or its nearest concrete ancestor in ``candidates``, or None.

    At equal distance the first base class wins.
    """
    if model in candidates:
        return model
    return next(
        (member for member in (_concrete(model), *_ancestors(model)) if member in candidates),
        None,
    )


def child_accessor(parent: type[models.Model], child: type[models.Model]) -> str:
    """Return the attribute on a ``parent`` row that Django reads its direct ``child`` row by."""
    relation = _child_relation(parent, child)
    if relation is None:
        raise ImproperlyConfigured(f"{child._meta.label} is not a direct child of {parent._meta.label}")
    if relation.hidden:
        raise ImproperlyConfigured(
            f"{child._meta.label}.{relation.field.name} hides its reverse accessor on {parent._meta.label}"
        )
    return str(relation.accessor_name)


def child_row[T: models.Model](
    row: models.Model, child: type[T], *, queryset: models.QuerySet[T] | None = None
) -> T | None:
    """Return the ``child`` row that shares ``row``'s identity, or None.

    ``child`` may be any relative of the row's model: the query follows the declared
    parent links from ``child`` up to their nearest shared ancestor.

    Without ``queryset``, a row that already is a ``child`` is returned as it is, and a
    direct child that ``select_related`` or ``prefetch_related`` loaded, or found absent,
    answers without a query. Otherwise the child's base manager reads the database Django
    routes to for ``row``, by default the one it was loaded from.

    An explicit ``queryset`` is always queried, so its filters and database alias decide
    the result, whatever is cached on ``row``.
    """
    if queryset is None:
        if isinstance(row, child):
            return row
        relation = _child_relation(type(row), child)
        if relation is not None and not relation.hidden and relation.is_cached(row):
            cached = relation.get_cached_value(row)
            # A cached row is of the concrete child, which a proxy child is not.
            if cached is None or isinstance(cached, child):
                return cached
        queryset = (
            child._base_manager.db_manager(hints={"instance": row}).all().fetch_mode(row._state.fetch_mode)
        )
    elif _concrete(queryset.model) is not _concrete(child):
        raise ImproperlyConfigured(
            f"Expected a queryset of {child._meta.label}, got one of {queryset.model._meta.label}"
        )
    ancestor = next(
        (member for member in (_concrete(child), *_ancestors(child)) if isinstance(row, member)), None
    )
    if ancestor is None:
        raise ImproperlyConfigured(f"{child._meta.label} shares no parent with {row._meta.label}")
    if row.pk is None:
        return None
    path = child._meta.get_path_to_parent(ancestor)
    lookup = "__".join(step.join_field.name for step in path) or "pk"
    value: Any = row if path else getattr(row, cast(Any, ancestor._meta.pk).attname)
    return queryset.filter(**{lookup: value}).first()


def most_derived_row[T: models.Model](row: T) -> T:
    """Return the existing row furthest down the inheritance tree from ``row``, or ``row``.

    Managed descendants are tried by falling number of concrete ancestors, then by label, one
    query each, so the first found wins when several branches hold a row.
    """
    descendants: set[type[models.Model]] = set()
    pending: list[type[models.Model]] = [type(row)]
    while pending:
        found = _children(pending.pop()) - descendants
        descendants |= found
        pending.extend(found)
    # Sorting is stable, so models with equally many ancestors stay in label order.
    for model in sorted(_listed(descendants), key=lambda model: -sum(1 for _ in _ancestors(model))):
        if (child := child_row(row, model)) is not None:
            return cast(T, child)
    return row
