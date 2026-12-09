import pytest


@pytest.fixture
def in_memory_background_pages(monkeypatch):
    """These test doubles have no CDP; real background ownership is tested separately."""
    from aletheia_nexus.acquire.access.browser_engine import pages

    monkeypatch.setattr(
        pages, "new_background_page", lambda context, **_: context.new_page()
    )
