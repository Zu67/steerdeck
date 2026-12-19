from __future__ import annotations

from steerdeck.adapters.base import SessionAdapter

_ADAPTERS: dict[str, SessionAdapter] = {}


def register_adapter(adapter: SessionAdapter) -> None:
    _ADAPTERS[adapter.name] = adapter


def get_adapter(name: str) -> SessionAdapter:
    try:
        return _ADAPTERS[name]
    except KeyError as exc:
        known = ", ".join(sorted(_ADAPTERS)) or "(none)"
        raise KeyError(f"Unknown adapter {name!r}. Known adapters: {known}") from exc


def list_adapters() -> list[str]:
    return sorted(_ADAPTERS)
