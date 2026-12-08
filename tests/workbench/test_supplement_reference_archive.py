import zipfile

import pytest

from aletheia_nexus.workbench.supplements import _validate_attachment

POINTER = '<p>Supplemental material is hosted below by <a href="https://repository.example">the repository</a></p>'


@pytest.mark.parametrize("name", ["package.suppl", "index.html", "readme.txt"])
def test_external_reference_only_zip_is_not_a_delivered_si(tmp_path, name):
    path = tmp_path / "file.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(name, POINTER)
    with pytest.raises(
        ValueError, match="attachment_archive_contains_only_external_references"
    ):
        _validate_attachment(path, ".zip")


@pytest.mark.parametrize("payload", [b"a,b\n1,2\n", b"Scientific observations " * 100])
def test_archive_with_real_data_or_substantive_text_is_preserved(tmp_path, payload):
    path = tmp_path / "file.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("index.html", POINTER)
        archive.writestr("data.csv", payload)
    assert _validate_attachment(path, ".zip")["archive_crc_verified"]


def test_substantive_html_is_not_rejected_for_linking_to_more_material(tmp_path):
    path = tmp_path / "file.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("data.html", POINTER + "<p>" + "Observation " * 100 + "</p>")
    assert _validate_attachment(path, ".zip")["archive_crc_verified"]
