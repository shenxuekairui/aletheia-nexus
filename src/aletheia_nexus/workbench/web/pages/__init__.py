"""SPA route page builders for AN web workbench."""

from .acquire import render_acquire_page
from .guide import render_guide_page
from .home import render_home_page
from .library import render_library_page
from .placeholders import make_placeholder_page
from .tasks import render_tasks_page

__all__ = [
    "make_placeholder_page",
    "render_acquire_page",
    "render_guide_page",
    "render_home_page",
    "render_library_page",
    "render_tasks_page",
]
