"""SPA route page builders for AN web workbench."""

from .home import render_home_page
from .library import render_library_page
from .placeholders import make_placeholder_page

__all__ = ["make_placeholder_page", "render_home_page", "render_library_page"]
