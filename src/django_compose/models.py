"""Native abstract model declarations for generated concrete composition."""

from __future__ import annotations

import keyword
import sys
from collections.abc import Iterable
from types import ModuleType
from typing import Any, ClassVar

from django.apps.registry import Apps
from django.core.exceptions import ImproperlyConfigured
from django.db import models
from django.db.models import signals
from django.db.models.utils import make_model_tuple

_UNSET: Any = object()


class Composable(models.Model):
    """Declare composition through class keywords, retaining Django's Meta rules.

    ``concrete``, ``extends`` and ``inherits`` are mutually exclusive and
    apply only to the class declaring them. ``inherits`` implies concrete.
    ``demands`` applies through the complete MRO and combines with any
    declaration. Every source and mixin must explicitly remain abstract using
    native Meta. Factories may pass the same keywords to ``type()``.
    """

    compose_concrete: ClassVar[bool] = False
    compose_extends: ClassVar[str | None] = None
    compose_inherits: ClassVar[str | None] = None
    compose_demands: ClassVar[str | None] = None

    class Meta:
        abstract = True

    def __init_subclass__(
        cls,
        *,
        concrete: bool = _UNSET,
        extends: str | None = None,
        inherits: str | None = None,
        demands: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init_subclass__(**kwargs)
        identity = f"{cls.__module__}.{cls.__name__}"
        if concrete is not _UNSET and type(concrete) is not bool:
            raise ImproperlyConfigured(f"{identity}: concrete must be a boolean")
        if sum((concrete is not _UNSET, extends is not None, inherits is not None)) > 1:
            raise ImproperlyConfigured(f"{identity}: concrete, extends and inherits are mutually exclusive")
        if concrete is True or inherits is not None:
            cls.compose_concrete = True
        for name, value in (
            ("extends", extends),
            ("inherits", inherits),
            ("demands", demands),
        ):
            if value is None:
                continue
            if isinstance(value, str):
                try:
                    label, model = make_model_tuple(value)
                    if label.isidentifier() and not keyword.iskeyword(label) and model.isidentifier():
                        setattr(cls, f"compose_{name}", f"{label}.{model}")
                        continue
                except ValueError:
                    pass
            raise ImproperlyConfigured(f"{identity}: {name} requires an 'app_label.Model' reference")


def declaration_of(model: Any) -> type[models.Model] | None:
    """Return the declaration a generated model was made from, or None for any other object."""
    if not isinstance(model, type) or "compose_contributed_field_origins" not in vars(model):
        return None
    for base in model.__bases__:
        if base.__name__ == model.__name__ and vars(base).get("compose_concrete"):
            return base
    return None


def _within(module: str, package: str) -> bool:
    return module == package or module.startswith(package + ".")


def publish_models(registry: Apps) -> None:
    """Make each declaration's name in its own app import the generated model.

    Runs after every app has loaded its models and before any ``ready()``. The
    name is replaced in each loaded module of the app that exports it, not in an app
    nested below it. Another
    name for the declaration, such as a generated module's alias, keeps it.
    """
    names = tuple(config.name for config in registry.get_app_configs())
    for config in registry.get_app_configs():
        published: dict[type[models.Model], type[models.Model]] = {
            declaration: model
            for model in (config.models or {}).values()
            if (declaration := declaration_of(model)) is not None
        }
        if not published:
            continue
        _refuse_declaration_receivers(published)
        nested = tuple(other for other in names if other.startswith(config.name + "."))
        for name, module in tuple(sys.modules.items()):
            if (
                not isinstance(module, ModuleType)
                or not _within(name, config.name)
                or any(_within(name, other) for other in nested)
            ):
                continue
            exports = vars(module)
            for source, generated in published.items():
                if exports.get(source.__name__) is source:
                    setattr(module, source.__name__, generated)


def _refuse_declaration_receivers(declarations: Iterable[type[models.Model]]) -> None:
    """Refuse a model signal connected to a declaration, which would never fire."""
    senders = {id(declaration): declaration for declaration in declarations}
    for signal_name, signal in vars(signals).items():
        if not isinstance(signal, signals.ModelSignal):
            continue
        for (_, sender), *_ in signal.receivers:
            if declaration := senders.get(sender):
                raise ImproperlyConfigured(
                    f"A {signal_name} receiver uses {declaration.__module__}.{declaration.__name__} as its "
                    f"sender before the generated model replaces it, so it would never run. Use "
                    f"sender={declaration._meta.label!r}, or connect it in AppConfig.ready()"
                )
