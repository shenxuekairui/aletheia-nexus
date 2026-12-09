"""Local workbench services, independent of the optional NiceGUI runtime."""

from __future__ import annotations

import importlib

_LAZY_SUBMODULES = {
    "acquisition_input",
    "acquisition_workflow",
    "input_normalization",
    "library",
    "scientific_text",
    "settings",
    "standalone_supplements",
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


def __getattr__(name: str):
    if name in _LAZY_SUBMODULES:
        return importlib.import_module(f"{__name__}.{name}")
    if name == "reacquire_supplements_for_papers":
        return importlib.import_module(
            f"{__name__}.acquisition_workflow"
        ).reacquire_supplements_for_papers
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
