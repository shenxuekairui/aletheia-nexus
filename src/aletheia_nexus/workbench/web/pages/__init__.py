"""SPA route page builders for all 9 business sections."""

from .acquire import render_acquire_page
from .guide import render_guide_page
from .home import render_home_page
from .library import render_library_page
from .research import render_research_page
from .results import render_results_page
from .search import render_search_page
from .settings import render_settings_page
from .tasks import render_tasks_page

__all__ = [
    "render_acquire_page",
    "render_guide_page",
    "render_home_page",
    "render_library_page",
    "render_research_page",
    "render_results_page",
    "render_search_page",
    "render_settings_page",
    "render_tasks_page",
]
