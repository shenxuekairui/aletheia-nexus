"""Collections, filters, tags and file moves preserve library identity and history."""

import json
from copy import deepcopy
from pathlib import Path

import pytest
from pypdf import PdfWriter

from aletheia_nexus.content.gate import sha256_file
from aletheia_nexus.workbench.file_delivery import split_tags
from aletheia_nexus.workbench.library import LibraryService
from aletheia_nexus.workbench.messages import user_message


def _build_organized(root: Path):
    library = LibraryService(root / "library")
    papers = []
    for number in range(2):
        incoming = root / f"paper-{number}.pdf"
        writer = PdfWriter()
        writer.add_blank_page(width=200 + number, height=300)
        writer.write(incoming)
        papers.append(
            library.import_pdf(incoming, title=f"Original {number}", tags=["保留标签"])
        )
    ids = [paper["id"] for paper in papers]
    library.set_selection(ids)
    library.save_collection("原集合", ids[:1])
    library.save_collection("其他集合", ids[1:])
    library.save_filter("集合内待读", {"collection": "原集合", "tags": ["保留标签"]})
    library.save_filter("只看集合", {"collection": "原集合", "ids": ids})
    library.save_filter("无关筛选", {"collection": "其他集合"})
    library.save_tag_group("原分组", ["保留标签"])
    history = root / "old-research-task.json"
    history.write_text(
        json.dumps({"collection": "原集合", "documents": ids[:1]}), encoding="utf-8"
    )
    immutable = {
        Path(path): Path(path).read_bytes()
        for paper in papers
        for path in (paper["pdf_path"], paper["sidecar_path"])
    }
    immutable[history] = history.read_bytes()
    return library, ids, immutable


@pytest.fixture
def organized(tmp_path):
    return _build_organized(tmp_path)


@pytest.fixture(scope="module")
def organized_readonly(tmp_path_factory):
    return _build_organized(tmp_path_factory.mktemp("library_named_ro"))


def test_collection_rename_updates_all_filter_references_in_one_write(
    organized, monkeypatch
):
    from aletheia_nexus.workbench import library as module

    library, ids, immutable = organized
    before = library._load()
    expected_members = library.scan(**library.filters()["集合内待读"])["items"]
    native_write, writes = module._write, []

    def observed(path, state):
        writes.append(deepcopy(state))
        return native_write(path, state)

    monkeypatch.setattr(module, "_write", observed)
    receipt = library.rename_named("collections", "原集合", " 新集合 ")
    assert receipt["updated_filters"] == ["集合内待读", "只看集合"]
    assert len(writes) == 1
    written = writes[0]
    assert "原集合" not in written["collections"]
    assert written["collections"]["新集合"] == ids[:1]
    assert written["filters"]["集合内待读"]["collection"] == "新集合"
    assert written["filters"]["只看集合"]["collection"] == "新集合"
    assert written["filters"]["无关筛选"] == before["filters"]["无关筛选"]
    for section in before.keys() - {"collections", "filters"}:
        assert written[section] == before[section]
    monkeypatch.setattr(module, "_write", native_write)
    reopened = LibraryService(library.root)
    actual_members = reopened.scan(**reopened.filters()["集合内待读"])["items"]
    assert [row["id"] for row in actual_members] == [
        row["id"] for row in expected_members
    ]
    assert reopened.selection() == ids
    assert all(path.read_bytes() == content for path, content in immutable.items())


def test_referenced_collection_delete_refuses_without_changing_any_scope(organized):
    library, _, immutable = organized
    before = library.state_path.read_bytes()
    with pytest.raises(ValueError) as exc:
        library.delete_named("collections", "原集合")
    assert "集合内待读" in user_message(exc.value)
    assert "只看集合" in user_message(exc.value)
    assert library.state_path.read_bytes() == before
    assert all(path.read_bytes() == content for path, content in immutable.items())
    library.delete_named("filters", "集合内待读")
    library.delete_named("filters", "只看集合")
    library.delete_named("collections", "原集合")
    assert "原集合" not in LibraryService(library.root).collections()


@pytest.mark.parametrize("section", ["filters", "tag_groups"])
def test_filter_and_group_rename_and_delete_leave_other_sections_unchanged(
    organized, section
):
    library, _, immutable = organized
    old = "集合内待读" if section == "filters" else "原分组"
    before = library._load()
    receipt = library.rename_named(section, old, "新名称")
    assert receipt["value"] == before[section][old]
    assert receipt["updated_filters"] == []
    changed = library._load()
    assert changed[section]["新名称"] == before[section][old]
    assert old not in changed[section]
    for name in before.keys() - {section}:
        assert changed[name] == before[name]
    library.delete_named(section, "新名称")
    assert "新名称" not in LibraryService(library.root)._load()[section]
    assert all(path.read_bytes() == content for path, content in immutable.items())


@pytest.mark.parametrize(
    "section,old,new",
    [
        ("collections", "原集合", "其他集合"),
        ("collections", "不存在", "新集合"),
        ("collections", "原集合", " "),
        ("collections", "原集合", "a" * 101),
        ("collections", "原集合", "第一行\n第二行"),
        ("views", "标准文献视图", "新视图"),
        ("papers", "原集合", "新集合"),
    ],
)
def test_invalid_rename_never_overwrites_or_partially_updates(
    organized_readonly, section, old, new
):
    library, _, _ = organized_readonly
    before = library.state_path.read_bytes()
    with pytest.raises(ValueError):
        library.rename_named(section, old, new)
    assert library.state_path.read_bytes() == before


def test_noop_and_failed_atomic_write_preserve_original_registry(
    organized, monkeypatch
):
    from aletheia_nexus.workbench import library as module

    library, _, _ = organized
    before = library.state_path.read_bytes()

    def failed_write(*_):
        raise OSError("simulated storage failure")

    monkeypatch.setattr(module, "_write", failed_write)
    assert library.rename_named("collections", "原集合", "原集合")["name"] == "原集合"
    with pytest.raises(OSError, match="simulated storage failure"):
        library.rename_named("collections", "原集合", "新集合")
    assert library.state_path.read_bytes() == before
    assert library.filters()["集合内待读"]["collection"] == "原集合"


def add_paper(library, directory, name, width=200):
    path = directory / (name + ".pdf")
    writer = PdfWriter()
    writer.add_blank_page(width=width, height=300)
    with path.open("wb") as output:
        writer.write(output)
    return library.import_pdf(path, title=name, folder="化学/羧酸")


def test_explicit_root_move_keeps_shared_si_and_can_restore_category(tmp_path):
    library = LibraryService(tmp_path / "library")
    paper = add_paper(library, tmp_path, "main")
    attachment = tmp_path / "data.csv"
    attachment.write_text("name,value\na,1\n", encoding="utf-8")
    si = library.import_attachment(paper["id"], attachment)
    original_hashes = {
        "pdf": sha256_file(Path(paper["pdf_path"])),
        "source": sha256_file(Path(paper["sidecar_path"])),
        "si": sha256_file(Path(si["path"])),
    }
    # Existing callers using None or '' keep their original semantics.
    for value in (None, ""):
        assert library.preview_rename([paper["id"]], "renamed", folder=value)["items"][
            0
        ]["new_path"] == str(library.root / "化学/羧酸/renamed.pdf")
    with pytest.raises(ValueError, match="移动目标冲突"):
        library.preview_rename(
            [paper["id"]], "renamed", folder="other", move_to_root=True
        )
    preview = library.preview_rename([paper["id"]], "中文正文", move_to_root=True)
    assert preview["items"][0]["new_path"] == str(library.root / "中文正文.pdf")
    assert preview["items"][0]["si_directory"] == str(library.root / "SI")
    operation = library.execute_rename(preview)
    assert operation["status"] == "COMPLETED"
    current = library.get(paper["id"])
    assert current["folder"] == ""
    assert Path(current["attachments"][0]["path"]).parent == library.root / "SI"
    assert sha256_file(Path(current["pdf_path"])) == original_hashes["pdf"]
    assert sha256_file(Path(current["sidecar_path"])) == original_hashes["source"]
    assert sha256_file(Path(current["attachments"][0]["path"])) == original_hashes["si"]
    assert library.rollback(operation["id"])["status"] == "ROLLED_BACK"
    assert library.get(paper["id"])["folder"] == "化学/羧酸"


def test_parse_status_filter_can_be_saved_reopened_and_keeps_bool_compatibility(
    tmp_path,
):
    library = LibraryService(tmp_path / "library")
    ids = {}
    for index, status in enumerate(("PARSED", "PARTIAL", "FAILED", "UNPARSED")):
        row = add_paper(library, tmp_path, status, 200 + index)
        library.update_metadata(row["id"], parse_status=status)
        ids[status] = row["id"]
    library.save_filter("解析失败待重试", {"parsed": "FAILED"})
    again = LibraryService(library.root)
    assert [
        r["id"] for r in again.scan(**again.filters()["解析失败待重试"])["items"]
    ] == [ids["FAILED"]]
    assert {r["id"] for r in again.scan(parsed=True)["items"]} == {
        ids["PARSED"],
        ids["PARTIAL"],
    }
    assert {r["id"] for r in again.scan(parsed=False)["items"]} == {
        ids["FAILED"],
        ids["UNPARSED"],
    }
    assert again.scan(parsed="PARTIAL")["items"][0]["id"] == ids["PARTIAL"]


def test_tag_selection_accepts_existing_and_new_values_without_breaking_text_import():
    assert split_tags(["已有标签", "新标签", "已有标签", "追加一，追加二"]) == [
        "已有标签",
        "新标签",
        "追加一",
        "追加二",
    ]
    assert split_tags("已有标签, 新标签;保留分号") == ["已有标签", "新标签;保留分号"]
    assert split_tags(None) == []
    with pytest.raises(ValueError, match="标签"):
        split_tags(["合法", 42])


def test_file_operations_show_newest_creation_time_instead_of_random_id(tmp_path):
    library = LibraryService(tmp_path / "library")
    directory = library.state_dir / "operations"
    directory.mkdir()
    for operation_id, created in (
        ("rename_zzold", "2020-01-01T00:00:00+00:00"),
        ("rename_aanew", "2026-10-28T00:00:00+00:00"),
    ):
        (directory / (operation_id + ".json")).write_text(
            json.dumps(
                {
                    "id": operation_id,
                    "status": "COMPLETED",
                    "created_at": created,
                    "root": str(library.root),
                }
            ),
            encoding="utf-8",
        )
    assert [op["id"] for op in library.operations()] == ["rename_aanew", "rename_zzold"]
