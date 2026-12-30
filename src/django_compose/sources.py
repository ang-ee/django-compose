"""Import-free module locations and exact installed-distribution file ownership."""

from __future__ import annotations

import json
import sys
import sysconfig
from collections.abc import Iterable
from dataclasses import dataclass, replace
from importlib import metadata
from importlib.machinery import BuiltinImporter, FrozenImporter, ModuleSpec, PathFinder
from itertools import chain
from pathlib import Path, PurePosixPath
from typing import Protocol
from urllib.parse import unquote, urlsplit

from django.core.exceptions import ImproperlyConfigured


class AppSource(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def path(self) -> str: ...


@dataclass(frozen=True)
class ModuleSource:
    module: str
    path: Path | None
    kind: str
    distributions: tuple[str, ...] = ()
    app: str | None = None
    search_locations: tuple[Path, ...] = ()


class SourceResolver:
    """Resolve without executing packages; keep metadata indexing local to one audit."""

    def __init__(
        self,
        entries: Iterable[AppSource] = (),
        *,
        distributions: Iterable[metadata.Distribution] | None = None,
    ) -> None:
        self.entries = tuple(sorted(entries, key=lambda entry: -len(entry.name)))
        # A one-shot iterable is held whole so a failed index build fails again on retry.
        self._distributions = None if distributions is None else tuple(distributions)
        self._owners: dict[Path, set[str]] | None = None

    def _all(self) -> Iterable[metadata.Distribution]:
        return metadata.distributions() if self._distributions is None else self._distributions

    @staticmethod
    def _project(distribution: metadata.Distribution, *, editable: bool = False) -> Path | None:
        """The local project directory a PEP 610 ``dir_info`` install records, if any.

        With ``editable``, only an editable install's.
        """
        direct = distribution.read_text("direct_url.json")
        if direct:
            try:
                direct_url = json.loads(direct)
                url = urlsplit(direct_url.get("url", ""))
                if editable and direct_url.get("dir_info", {}).get("editable") is not True:
                    return None
                if "dir_info" in direct_url and url.scheme == "file" and url.netloc in ("", "localhost"):
                    return Path(unquote(url.path)).resolve()
            except ValueError, TypeError, AttributeError:
                pass
        return None

    def _index(self) -> tuple[dict[Path, set[str]], dict[Path, set[str]]]:
        """Key each resolved RECORD file and its ancestors, and each PEP 610 project, to owners."""
        owners: dict[Path, set[str]] = {}
        projects: dict[Path, set[str]] = {}
        for distribution in self._all():
            name = distribution.metadata["Name"]
            if not name:
                continue
            for file in distribution.files or ():
                location = Path(str(distribution.locate_file(file))).resolve()
                for directory in chain((location,), location.parents):
                    names = owners.setdefault(directory, set())
                    if name in names:
                        break  # Every further ancestor already records this distribution.
                    names.add(name)
            if (project := self._project(distribution)) is not None:
                projects.setdefault(project, set()).add(name)
        return owners, projects

    def _owns(self, distribution: metadata.Distribution, location: Path) -> bool:
        """Whether ``distribution`` owns resolved ``location``, as the index would say, if its
        PEP 610 project holds it or its RECORD's text names it: a cheap partial test."""
        project = self._project(distribution)
        if project is None or not location.is_relative_to(project):
            base = Path(str(distribution.locate_file(""))).resolve()
            if not location.is_relative_to(base):
                return False
            named = location.relative_to(base).as_posix()
            if named not in (distribution.read_text("RECORD") or "") or not any(
                Path(str(distribution.locate_file(file))).resolve().is_relative_to(location)
                for file in distribution.files or ()
                if file.as_posix() == named or file.as_posix().startswith(f"{named}/")
            ):
                return False
        return bool(distribution.metadata["Name"])

    def distribution_names(self, path: Path) -> tuple[str, ...]:
        """Match RECORD files or a PEP 610 local project directory, never package names.

        A path is owned by every distribution recording a file at or beneath it. Lookups
        read the once-built index by key, so their cost never grows with recorded files.
        """
        if self._owners is None:
            self._owners, self._projects = self._index()
        location = path.resolve()
        names = set(self._owners.get(location, ()))
        for directory in chain((location,), location.parents):
            names.update(self._projects.get(directory, ()))
        return tuple(sorted(names))

    @staticmethod
    def _find(parts: list[str], locations: Iterable[str] | None = None) -> ModuleSpec | None:
        search = list(locations) if locations is not None else None
        for index, part in enumerate(parts):
            spec = PathFinder.find_spec(part, search)
            if spec is None:
                return None
            if index == len(parts) - 1:
                return spec
            if spec.submodule_search_locations is None:
                return None
            search = list(spec.submodule_search_locations)
        return None

    def _locate(self, module: str) -> tuple[ModuleSource, tuple[Path, ...]]:
        if not module or not all(part and ("_" + part).isidentifier() for part in module.split(".")):
            return ModuleSource(module, None, "unresolved"), ()
        for finder, kind in ((BuiltinImporter, "builtin"), (FrozenImporter, "frozen")):
            if finder.find_spec(module) is not None:
                return ModuleSource(module, None, kind), ()
        spec = None
        for entry in self.entries:
            if module == entry.name:
                spec = ModuleSpec(module, loader=None, is_package=True)
                spec.submodule_search_locations = [entry.path]
                candidate = Path(entry.path) / "__init__.py"
                if candidate.is_file():
                    spec.origin = str(candidate)
            elif module.startswith(entry.name + "."):
                spec = self._find(module[len(entry.name) + 1 :].split("."), (entry.path,))
            if spec is not None:
                break
        if spec is None:
            spec = self._find(module.split("."))
        if spec is None:
            return ModuleSource(module, None, "unresolved"), ()
        locations = tuple(Path(path).resolve() for path in spec.submodule_search_locations or ())
        path = Path(spec.origin).resolve() if spec.origin else next(iter(locations), None)
        if path is None:
            return ModuleSource(module, None, "unresolved"), ()
        paths = sysconfig.get_paths()
        site_roots = {Path(paths[key]).resolve() for key in ("purelib", "platlib")}
        if (
            module.partition(".")[0] in sys.stdlib_module_names
            and path.is_relative_to(Path(paths["stdlib"]).resolve())
            and not any(path.is_relative_to(root) for root in site_roots)
        ):
            return ModuleSource(module, path, "stdlib"), ()
        ownership_paths = (path,) if spec.origin else locations
        app = next(
            (entry.name for entry in self.entries if path.is_relative_to(Path(entry.path).resolve())), None
        )
        return (
            ModuleSource(module, path, "app" if app else "project", app=app, search_locations=locations),
            ownership_paths,
        )

    def locate(self, module: str) -> ModuleSource:
        """Locate without imports or distribution metadata; kind excludes installed ownership."""
        return self._locate(module)[0]

    def resolve(self, module: str) -> ModuleSource:
        """Locate and attribute exact installed ownership, indexing metadata once per resolver."""
        source, ownership_paths = self._locate(module)
        names = tuple(sorted({name for path in ownership_paths for name in self.distribution_names(path)}))
        return replace(source, kind="distribution", distributions=names) if names else source

    def installed(self, module: str) -> bool:
        """Whether ``resolve`` attributes ``module`` to an installed distribution.

        One owner settles it, so before the index is built each distribution's PEP 610
        project and RECORD text are asked for one; only a module no distribution owns
        that way needs every RECORD resolved.
        """
        _, ownership_paths = self._locate(module)
        locations = [path.resolve() for path in ownership_paths]
        if self._owners is None and any(
            self._owns(distribution, location) for distribution in self._all() for location in locations
        ):
            return True
        return any(self.distribution_names(path) for path in ownership_paths)


def resolve_module(module: str, entries: Iterable[AppSource] = ()) -> ModuleSource:
    return SourceResolver(entries).resolve(module)


def distribution_names(path: Path) -> tuple[str, ...]:
    return SourceResolver().distribution_names(path)


def distribution_file(distribution: metadata.Distribution, name: str, *, project: str | None = None) -> Path:
    """Return the file an installed distribution ships as ``name``, without importing it.

    ``name`` is the path relative to the installation, as ``RECORD`` lists it, such as
    ``acme/invoice/pyproject.toml``. An editable install does not list its package files:
    there the file is read from the project directory PEP 610 records, at ``project``,
    which defaults to ``name``. Any other install that does not list the file fails, even
    beside its source, since the built package lacks it.
    """
    for relative in (name, project):
        if relative is not None and (
            not relative or PurePosixPath(relative).is_absolute() or ".." in PurePosixPath(relative).parts
        ):
            raise ImproperlyConfigured(f"A distribution file needs a relative path, got {relative!r}")
    path = next(
        (
            Path(str(distribution.locate_file(file)))
            for file in distribution.files or ()
            if file.as_posix() == name
        ),
        None,
    )
    if path is None and (root := SourceResolver._project(distribution, editable=True)) is not None:
        path = root / (project or name)
    owner = distribution.metadata["Name"]
    if path is None:
        raise ImproperlyConfigured(f"Distribution {owner!r} does not ship {name!r}")
    if not path.is_file():
        raise ImproperlyConfigured(f"Distribution {owner!r} has no file {name!r} at {path}")
    return path
