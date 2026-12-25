"""Provider registry with automatic discovery of *_adapter.py plugins.

Adding support for another Agent only requires dropping a new `<name>_adapter.py`
module in this directory with one or more concrete `BaseProvider` subclasses.
"""
from __future__ import annotations

import importlib
import inspect
import pkgutil

from .base import BaseProvider, UnifiedProject, UnifiedSession, build_unified_projects

__all__ = ["BaseProvider", "UnifiedProject", "UnifiedSession", "get_providers", "get_provider", "build_projects_from_sessions", "build_unified_projects"]


def _load_provider_classes() -> list[type[BaseProvider]]:
    classes: list[type[BaseProvider]] = []
    seen: set[type[BaseProvider]] = set()
    for info in pkgutil.iter_modules(__path__):
        if info.name.startswith("_") or info.name == "base":
            continue
        try:
            mod = importlib.import_module(f"{__name__}.{info.name}")
        except Exception:
            continue
        for _, obj in inspect.getmembers(mod, inspect.isclass):
            if issubclass(obj, BaseProvider) and obj is not BaseProvider and not inspect.isabstract(obj):
                if getattr(obj, "name", "") and obj not in seen and obj.__module__ == mod.__name__:
                    seen.add(obj)
                    classes.append(obj)
    classes.sort(key=lambda c: c.name)
    return classes


def get_providers() -> dict[str, BaseProvider]:
    providers: dict[str, BaseProvider] = {}
    for cls in _load_provider_classes():
        inst = cls()
        providers[inst.name] = inst
    return providers


def get_provider(name: str, providers: dict[str, BaseProvider] | None = None) -> BaseProvider | None:
    if providers is not None and name in providers:
        return providers[name]
    for pname, inst in get_providers().items():
        if pname == name:
            return inst
    return None


def build_projects_from_sessions(providers: dict[str, BaseProvider], sessions: list[UnifiedSession]) -> list[UnifiedProject]:
    ppaths: dict[str, list[str]] = {}
    for name, prov in providers.items():
        try:
            ppaths[name] = prov.discover_projects()
        except Exception:
            ppaths[name] = []
    return build_unified_projects(ppaths, sessions)
