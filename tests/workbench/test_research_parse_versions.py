"""Readable version labels must never substitute the actual material/artifact IDs."""

from pathlib import Path

import pytest
from an_testkit.workbench import research as research_fixture


@pytest.fixture(name="research")
def source_fixture(tmp_path):
    yield from research_fixture.__wrapped__(tmp_path)


def test_version_projection_has_gated_title_and_role_without_changing_identity(
    research,
):
    research.parse(["p1"])
    material = research.versions("p1")[0]
    assert material["title"] == "Alpha catalysis"
    assert material["document_role"] == "ARTICLE"
    assert material["id"] == "p1"
    document = material["versions"][0]["document"]
    assert material["active_artifact"] == document["artifact"]
    assert document["id"] == material["id"]
    pdf = Path(research.library.get("p1")["pdf_path"])
    pdf.write_bytes(pdf.read_bytes() + b" changed after the trusted version")
    with pytest.raises((ValueError, RuntimeError)):
        research.versions("p1")
