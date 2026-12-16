"""溯光（Aletheia Nexus）: local-first scientific literature tools."""

from importlib import metadata as _metadata

DISPLAY_NAME = "溯光 · Aletheia Nexus"

try:
    __version__ = _metadata.version("aletheia-nexus")
except _metadata.PackageNotFoundError:
    __version__ = "0.9.0"
