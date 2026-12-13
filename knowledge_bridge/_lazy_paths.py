"""Zero-dependency helper for override-first dynamic module path attributes (PEP 562)."""
from __future__ import annotations

from typing import Any, Callable

_MISSING = object()


class lazy_paths:
    """Resolve module-level path attributes lazily while honoring mock.patch overrides.

    When a test calls ``patch.object(mod, "CONST", value)`` or ``patch("pkg.mod.CONST", value)``,
    ``unittest.mock`` writes the override into ``mod.__dict__`` (aliased by ``self.ns``) and
    removes it on exit. ``get(name)`` checks ``self.ns`` first so overrides always take precedence
    and cascade automatically to dependent rules that call ``g("CONST")``.
    """

    def __init__(
        self,
        ns: dict[str, Any],
        rules: dict[str, Callable[[Callable[[str], Any]], Any]],
    ) -> None:
        self.ns = ns
        self.rules = dict(rules)

    def is_overridden(self, name: str) -> bool:
        return self.ns.get(name, _MISSING) is not _MISSING

    def get(self, name: str) -> Any:
        value = self.ns.get(name, _MISSING)
        if value is not _MISSING:
            return value
        rule = self.rules.get(name)
        if rule is None:
            raise KeyError(f"unknown lazy path {name!r} in module {self.ns.get('__name__')!r}")
        return rule(self.get)

    def module_getattr(self, name: str) -> Any:
        if name in self.rules:
            return self.get(name)
        raise AttributeError(f"module {self.ns.get('__name__')!r} has no attribute {name!r}")

    def module_dir(self) -> list[str]:
        return sorted(set(self.ns.keys()) | set(self.rules.keys()))
