"""Headless application services shared across CLI, MCP, and workbench UI."""

from __future__ import annotations

import importlib

_SUBMODULES = {
    "acquisition_input",
    "input_normalization",
    "library",
    "scientific_text",
    "settings",
    "standalone_supplements",
    "storage_paths",
    "supplement_aliases",
    "supplement_browser_repository",
    "supplement_figshare",
    "supplement_formats",
    "supplement_interaction",
    "supplement_inventory",
    "supplement_markup",
    "supplement_pages",
    "supplement_plos",
    "supplement_repositories",
    "supplements",
    "supplements_browser",
}

__all__ = sorted(_SUBMODULES)


def __getattr__(name: str):
    if name in _SUBMODULES:
        return importlib.import_module(f"{__name__}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
