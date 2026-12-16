"""CNKI CLI session ownership without launching or authenticating a browser."""

import importlib.util
import sys
from pathlib import Path

import pytest

from aletheia_nexus.acquire.access.cnki_provider import _source_candidate
from aletheia_nexus.acquire.access.models import (
    BrowserAccessAttempt,
    BrowserAttemptStatus,
)


def test_batch_cli_accepts_mixed_bibliographic_inputs_and_serializes_report(tmp_path):
    import json
    from types import SimpleNamespace

    from aletheia_nexus import cli
    from aletheia_nexus.acquire.access import (
        BatchAcquisitionItem,
        BatchItemStatus,
        PaperRequest,
    )

    path = tmp_path / "inputs.json"
    path.write_text(
        json.dumps(
            [
                "10.1000/old",
                {"doi": "10.1000/title", "title": "Old DOI title"},
                {
                    "title": "无 DOI 的研究论文",
                    "authors": ["张三"],
                    "journal": "测试学报",
                    "year": 2024,
                },
            ]
        ),
        encoding="utf-8",
    )
    values, titles = cli._load_inputs(path)
    assert values[:2] == [
        "10.1000/old",
        PaperRequest(doi="10.1000/title", title="Old DOI title"),
    ]
    assert titles == {}
    assert isinstance(values[2], PaperRequest) and values[2].doi is None
    item = BatchAcquisitionItem(
        input_value=values[2],
        doi=None,
        status=BatchItemStatus.AMBIGUOUS,
        request_key=values[2].key,
    )
    output = tmp_path / "report.json"
    cli._write_report(
        output,
        SimpleNamespace(
            elapsed_seconds=0,
            halted_for_interaction=False,
            status_counts={"AMBIGUOUS": 1},
            items=(item,),
        ),
    )
    saved = json.loads(output.read_text(encoding="utf-8"))["items"][0]
    assert saved["input"]["authors"] == ["张三"] and saved["doi"] is None
    assert saved["status"] == "AMBIGUOUS"


def test_batch_report_includes_safe_bibliographic_conflicts():
    from types import SimpleNamespace

    from aletheia_nexus.cli import _safe_diagnostics

    attempt = BrowserAccessAttempt(
        source_candidate=_source_candidate(""),
        final_url="https://cnki.net/?token=secret",
        status=BrowserAttemptStatus.PAGE_MISMATCH,
        bibliographic_conflicts=("journal", "year"),
        evidence=("private https://cnki.net/?token=secret",),
        elapsed_seconds=3.5,
    )
    base = SimpleNamespace(
        status=SimpleNamespace(value="NO_CANDIDATES"),
        requested_title=None,
        expected_title="Expected",
        title_source=SimpleNamespace(value="NONE"),
    )
    item = SimpleNamespace(
        result=SimpleNamespace(
            message=None, base_result=base, browser_attempts=(attempt,)
        )
    )
    result = _safe_diagnostics(item)
    assert result["browser_attempts"][0]["bibliographic_conflicts"] == [
        "journal",
        "year",
    ]
    assert result["browser_attempts"][0]["elapsed_seconds"] == 3.5
    assert "secret" not in str(result)


@pytest.mark.parametrize(
    "options,keeps_open",
    [
        pytest.param([], False, id="auto"),
        pytest.param(
            [
                "--browser-launch-mode",
                "normal",
                "--cnki-paper-interval",
                "8.5",
                "--browser-use-system-proxy",
            ],
            False,
            id="normal-proxy",
        ),
        pytest.param(["--browser-launch-mode", "managed"], True, id="managed"),
        pytest.param(
            [
                "--browser-launch-mode",
                "managed",
                "--no-keep-browser-open",
                "--direct-connection",
            ],
            False,
            id="managed-close",
        ),
        pytest.param(
            [
                "--browser-launch-mode",
                "managed",
                "--non-interactive",
                "--browser-direct-connection",
                "--cnki-paper-interval",
                "0",
            ],
            False,
            id="unattended",
        ),
        pytest.param(["--cdp-endpoint", "http://127.0.0.1:9222"], False, id="attached"),
    ],
)
def test_cli_owns_session_and_preserves_interactive_window(
    monkeypatch, tmp_path, capsys, options, keeps_open
):
    script = Path(__file__).parents[3] / "benchmarks/download_cnki.py"
    spec = importlib.util.spec_from_file_location("cnki_cli_fixture", script)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    events = []

    class Session:
        def __init__(self, config):
            self.config = config
            events.append("created")

        def __enter__(self):
            return self

        def __exit__(self, *args):
            events.append("closed")

        def wait_until_closed(self):
            events.append("kept open")

    def acquire(**kwargs):
        assert "config" not in kwargs
        config = kwargs["browser_session"].config
        assert not config.cnki_context_request
        assert config.resolved_use_system_proxy is not any(
            flag in options
            for flag in ("--direct-connection", "--browser-direct-connection")
        )
        expected_mode = (
            options[options.index("--browser-launch-mode") + 1]
            if "--browser-launch-mode" in options
            else "auto"
        )
        assert config.launch_mode == expected_mode
        assert config.interactive is ("--non-interactive" not in options)
        assert config.cdp_endpoint == (
            "http://127.0.0.1:9222" if "--cdp-endpoint" in options else None
        )
        assert config.cnki_paper_interval == (
            float(options[options.index("--cnki-paper-interval") + 1])
            if "--cnki-paper-interval" in options
            else 5.0
        )
        events.append("acquired")
        return BrowserAccessAttempt(
            source_candidate=_source_candidate("10.1000/target"),
            final_url="https://login.cnki.net/login/",
            status=BrowserAttemptStatus.INTERACTION_REQUIRED,
        )

    monkeypatch.setattr(cli, "BrowserSession", Session)
    monkeypatch.setattr(cli, "acquire_cnki_pdf", acquire)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(script),
            "--doi",
            "10.1000/target",
            "--output-dir",
            str(tmp_path),
            *options,
        ],
    )
    assert cli.main() == 2
    assert events == [
        "created",
        "acquired",
        *(["kept open"] if keeps_open else []),
        "closed",
    ]
    assert '"status": "INTERACTION_REQUIRED"' in capsys.readouterr().out


@pytest.mark.parametrize(
    "statuses,closed_index,expected_count,expected_code",
    [
        ([BrowserAttemptStatus.VERIFIED] * 3, None, 3, 0),
        (
            [
                BrowserAttemptStatus.VERIFIED,
                BrowserAttemptStatus.ACCESS_DENIED,
                BrowserAttemptStatus.VERIFIED,
            ],
            None,
            2,
            1,
        ),
        (
            [
                BrowserAttemptStatus.NO_FILE_CANDIDATES,
                BrowserAttemptStatus.VERIFIED,
                BrowserAttemptStatus.VERIFIED,
            ],
            None,
            3,
            1,
        ),
        (
            [
                BrowserAttemptStatus.VERIFIED,
                BrowserAttemptStatus.INTERACTION_REQUIRED,
                BrowserAttemptStatus.VERIFIED,
            ],
            None,
            2,
            2,
        ),
        (
            [
                BrowserAttemptStatus.VERIFIED,
                BrowserAttemptStatus.RETRIEVAL_FAILED,
                BrowserAttemptStatus.VERIFIED,
            ],
            1,
            2,
            1,
        ),
    ],
)
def test_cli_multiple_dois_share_one_session_and_stop_only_on_handoff_or_closure(
    monkeypatch, tmp_path, statuses, closed_index, expected_count, expected_code
):
    script = Path(__file__).parents[3] / "benchmarks/download_cnki.py"
    spec = importlib.util.spec_from_file_location("cnki_batch_cli_fixture", script)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    sessions, calls = [], []

    class Session:
        def __init__(self, config):
            sessions.append(self)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def acquire(**kwargs):
        index = len(calls)
        calls.append(kwargs)
        return BrowserAccessAttempt(
            source_candidate=_source_candidate(kwargs["doi"]),
            final_url=None,
            status=statuses[index],
            download_started=index == closed_index,
            evidence=("CNKI browser target closed",) if index == closed_index else (),
            error="CNKI_RATE_LIMITED"
            if statuses[index] == BrowserAttemptStatus.ACCESS_DENIED
            else None,
        )

    monkeypatch.setattr(cli, "BrowserSession", Session)
    monkeypatch.setattr(cli, "acquire_cnki_pdf", acquire)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            str(script),
            "--doi",
            "10.1000/first",
            "--doi",
            "10.1000/second",
            "--doi",
            "10.1000/third",
            "--no-keep-browser-open",
            "--output-dir",
            str(tmp_path),
        ],
    )
    assert cli.main() == expected_code
    assert len(sessions) == 1 and len(calls) == expected_count
    assert all(call["browser_session"] is sessions[0] for call in calls)


@pytest.mark.parametrize("use_proxy", [False, True])
def test_batch_cdp_launcher_preserves_publisher_network_configuration(
    monkeypatch, tmp_path, use_proxy
):
    from aletheia_nexus import cli

    commands = []
    monkeypatch.setattr(cli, "_find_browser", lambda: Path("C:/fixture/msedge.exe"))
    monkeypatch.setattr(cli, "_cdp_ready", lambda endpoint: True)
    monkeypatch.setattr(
        cli.subprocess, "Popen", lambda args, **kwargs: commands.append(args)
    )
    cli._start_cdp_browser(
        "http://127.0.0.1:9222", tmp_path / "profile", use_system_proxy=use_proxy
    )
    assert ("--no-proxy-server" in commands[0]) == (not use_proxy)


@pytest.mark.parametrize(
    "field,value",
    [
        ("authors", {"name": "Lee"}),
        ("authors", 10),
        ("authors", [1]),
        ("year", 2024.5),
        ("year", True),
        ("year", "2024.5"),
        ("year", "24"),
    ],
)
def test_batch_cli_rejects_lossy_bibliographic_conversion(tmp_path, field, value):
    import json

    from aletheia_nexus import cli

    source = tmp_path / "inputs.json"
    source.write_text(
        json.dumps([{"title": "Article", field: value}]), encoding="utf-8"
    )
    with pytest.raises(ValueError):
        cli._load_inputs(source)


def test_batch_cli_preserves_different_titles_for_the_same_doi(tmp_path):
    import json

    from aletheia_nexus import cli

    source = tmp_path / "inputs.json"
    source.write_text(
        json.dumps(
            [
                {"doi": "10.1000/one", "title": "First requested title"},
                {"doi": "10.1000/one", "title": "Second requested title"},
            ]
        ),
        encoding="utf-8",
    )
    values, titles = cli._load_inputs(source)
    assert titles == {}
    assert values[0].key != values[1].key
    assert [v.title for v in values] == [
        "First requested title",
        "Second requested title",
    ]


def test_csv_bibliography_normalizes_explicit_types(tmp_path):
    from aletheia_nexus import cli

    source = tmp_path / "inputs.csv"
    source.write_text(
        "doi,title,authors,year\n,Example article,Lee;Zhang,2024\n"
        ",Second article,王明； Lee; Zhang；,2023\n",
        encoding="utf-8",
    )
    values, _ = cli._load_inputs(source)
    assert values[0].authors == ("Lee", "Zhang") and values[0].year == 2024
    assert values[1].authors == ("王明", "Lee", "Zhang")


def test_paper_request_seed_urls_publication_type_and_cli_forwarding(
    monkeypatch, tmp_path
):
    import json
    from types import SimpleNamespace

    from aletheia_nexus import cli
    from aletheia_nexus.acquire.access import PaperRequest
    from aletheia_nexus.acquire.fulltext import FullTextAcquisitionStatus
    from aletheia_nexus.workbench.acquisition_batch import build_requests

    base_req = PaperRequest(doi="10.1000/a", title="Title A")
    with_seeds = PaperRequest(
        doi="10.1000/a",
        title="Title A",
        seed_urls=("https://repo.example/a.pdf", "https://repo.example/a.pdf"),
    )
    assert with_seeds.seed_urls == ("https://repo.example/a.pdf",)
    assert with_seeds.key == base_req.key

    thesis_req = PaperRequest(title="硕士论文题名", publication_type="THESIS")
    assert thesis_req.publication_type == "thesis"

    with pytest.raises(ValueError):
        PaperRequest(title="Bad seed", seed_urls=("https://example.org/\nbad",))

    json_input = tmp_path / "inputs.json"
    json_input.write_text(
        json.dumps(
            [
                {
                    "title": "硕士论文题名",
                    "publication_type": "thesis",
                    "seed_urls": ["https://repo.example/t.pdf"],
                }
            ]
        ),
        encoding="utf-8",
    )
    values, _ = cli._load_inputs(json_input)
    assert values == [
        PaperRequest(
            title="硕士论文题名",
            publication_type="thesis",
            seed_urls=("https://repo.example/t.pdf",),
        )
    ]

    csv_input = tmp_path / "inputs.csv"
    csv_input.write_text(
        "doi,title,publication_type,seed_urls\n,博士论文题名,thesis,https://repo.example/1.pdf;https://repo.example/2.pdf\n",
        encoding="utf-8",
    )
    csv_values, _ = cli._load_inputs(csv_input)
    assert csv_values[0].seed_urls == (
        "https://repo.example/1.pdf",
        "https://repo.example/2.pdf",
    )
    assert csv_values[0].publication_type == "thesis"

    seen_public = []

    def fake_public(doi, **kwargs):
        seen_public.append((doi, kwargs.get("seed_urls")))
        return SimpleNamespace(
            status=FullTextAcquisitionStatus.EXHAUSTED,
            verified_result=None,
            message="none",
        )

    monkeypatch.setattr(cli, "acquire_full_text", fake_public)
    assert (
        cli.main(
            [
                "10.1000/a",
                "--public-only",
                "--seed-url",
                "https://repo.example/seed.pdf",
                "--publication-type",
                "thesis",
                "--output-dir",
                str(tmp_path / "out"),
            ]
        )
        == 0
    )
    assert seen_public == [("10.1000/a", ("https://repo.example/seed.pdf",))]

    batch_requests = build_requests(
        [
            {
                "id": "p1",
                "enabled": True,
                "folder_mode": "root",
                "tags_mode": "inherit",
                "title": "硕士论文题名",
                "publication_type": "thesis",
                "seed_urls": ["https://repo.example/t.pdf"],
            }
        ],
        {"p1": {"title": "硕士论文题名"}},
        default_folder=None,
        default_tags=(),
    )
    assert batch_requests[0]["seed_urls"] == ["https://repo.example/t.pdf"]
    assert batch_requests[0]["publication_type"] == "thesis"
