"""Validate requests before acquisition and preserve failure evidence and controls."""

import json
import math
from types import SimpleNamespace

import pytest

from aletheia_nexus.acquire.access import batch as native_batch
from aletheia_nexus.acquire.access.batch import BatchAcquisitionItem, BatchItemStatus
from aletheia_nexus.acquire.access.models import ChallengeKind, ChallengeReport
from aletheia_nexus.workbench import acquisition
from aletheia_nexus.workbench.acquisition import AcquisitionService, _options
from aletheia_nexus.workbench.jobs import TaskCancelled


class Context:
    def __init__(self, decision="skip", cancel=False):
        self.decision, self.cancel = decision, cancel
        self.gates = 0
        self.records = []

    def checkpoint(self, **kwargs):
        if self.cancel and self.gates:
            raise TaskCancelled("cancelled_during_interaction")

    def progress(self, *args, **kwargs):
        pass

    def should_skip(self, *args):
        return False

    def record(self, *args, **kwargs):
        self.records.append((args, kwargs))

    def wait_interaction(self, details, **kwargs):
        self.gates += 1
        return self.decision


def test_explicit_interaction_skip_never_reenters_native_batch_retries(
    tmp_path, monkeypatch
):
    entered = []

    def fetch(request, *, browser_session, **kwargs):
        entered.append(request.doi)
        browser_session.config.interaction_callback(
            ChallengeReport(ChallengeKind.AUTHENTICATION),
            "https://publisher.example/login?ticket=private-value",
        )
        pytest.fail("a skipped interaction must leave the current engine attempt")

    monkeypatch.setattr(native_batch, "_acquire_item", fetch)
    context = Context()
    report = AcquisitionService(tmp_path).run(
        ["10.1000/one", "10.1000/two"],
        {
            "public_only": False,
            "browser_enabled": True,
            "include_si": False,
            "max_item_attempts": 3,
            "retry_backoff": 0,
        },
        context,
    )
    assert entered == ["10.1000/one", "10.1000/two"]
    assert context.gates == 2
    assert [r["status"] for r in report["items"]] == ["SKIPPED", "SKIPPED"]
    assert all(r["attempts"] is None for r in report["items"])
    assert all("自动重新进入" in r["reason"] for r in report["items"])
    assert "private-value" not in json.dumps(report)


def test_cancellation_wins_over_skip_without_retry_or_later_dispatch(
    tmp_path, monkeypatch
):
    entered = []

    def fetch(request, *, browser_session, **kwargs):
        entered.append(request.doi)
        browser_session.config.interaction_callback(
            ChallengeReport(ChallengeKind.MFA), "https://publisher.example/login"
        )

    monkeypatch.setattr(native_batch, "_acquire_item", fetch)
    context = Context(cancel=True)
    with pytest.raises(TaskCancelled, match="cancelled_during_interaction"):
        AcquisitionService(tmp_path).run(
            ["10.1000/one", "10.1000/two"],
            {
                "public_only": False,
                "browser_enabled": True,
                "include_si": False,
                "max_item_attempts": 3,
                "retry_backoff": 0,
            },
            context,
        )
    assert entered == ["10.1000/one"]
    assert context.records[-1][0][1] == "CANCELLED"


def test_browser_event_wait_failure_stops_without_native_retry_or_later_paper(
    tmp_path, monkeypatch
):
    entered = []

    class BrokenWait(Context):
        def wait_interaction(self, details, **kwargs):
            assert callable(kwargs["pump"])
            raise RuntimeError("https://user:private@publisher.example/?ticket=secret")

    def fetch(request, *, browser_session, **kwargs):
        entered.append(request.doi)
        browser_session.config.interaction_callback(
            ChallengeReport(ChallengeKind.CAPTCHA),
            "https://publisher.example/login?ticket=secret",
        )
        pytest.fail("a broken dispatcher must not continue acquisition")

    monkeypatch.setattr(native_batch, "_acquire_item", fetch)
    context = BrokenWait()
    with pytest.raises(ValueError, match="无法继续处理浏览器事件") as failure:
        AcquisitionService(tmp_path).run(
            ["10.1000/one", "10.1000/two"],
            {
                "public_only": False,
                "browser_enabled": True,
                "include_si": False,
                "max_item_attempts": 3,
                "retry_backoff": 0,
            },
            context,
        )
    assert entered == ["10.1000/one"]
    assert context.records[-1][0][1] == "ERROR"
    assert context.records[-1][1]["error_type"] == "RuntimeError"
    assert "secret" not in str(failure.value) + json.dumps(context.records)


def test_acquisition_passes_same_owned_event_pump_to_wait_and_pause_checkpoint(
    tmp_path, monkeypatch
):
    pumps = []

    class ContinuingContext(Context):
        def checkpoint(self, **kwargs):
            if "pump" in kwargs:
                pumps.append(kwargs["pump"])
                kwargs["pump"](0)

        def wait_interaction(self, details, **kwargs):
            pumps.append(kwargs["pump"])
            kwargs["pump"](0)
            return "continue"

    def batch(requests, *, browser_session, **kwargs):
        browser_session.config.interaction_callback(
            ChallengeReport(ChallengeKind.CAPTCHA), "https://publisher.example/check"
        )
        return SimpleNamespace(
            items=[
                BatchAcquisitionItem(
                    requests[0], requests[0].doi, BatchItemStatus.EXHAUSTED
                )
            ]
        )

    monkeypatch.setattr(acquisition, "acquire_full_text_batch_maximized", batch)
    result = AcquisitionService(tmp_path).run(
        ["10.1000/one"],
        {"public_only": False, "browser_enabled": True, "include_si": False},
        ContinuingContext(),
    )
    assert result["items"][0]["status"] == "EXHAUSTED"
    # P1-03: Every checkpoint and wait_interaction call receives the exact same
    # owned BrowserSession.pump_events method.
    assert len(pumps) >= 2 and all(p == pumps[0] for p in pumps)


def test_normal_engine_failure_projects_readable_reason_route_and_redacted_trace(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "an-environment-secret-value")
    url = "https://user:password@publisher.example/paper?session=opaque-session&arbitrary=opaque-query"
    route_result = SimpleNamespace(
        status="AUTH_REQUIRED",
        error="Login unavailable at "
        + url
        + " bearer abcdefghijklm\nCookie: private-cookie\napi_key=an-environment-secret-value",
        message=None,
        attempts=2,
        elapsed_seconds=1.2,
    )
    result = SimpleNamespace(
        message="Access needs a legitimate login at " + url,
        base_result=SimpleNamespace(
            status="EXHAUSTED",
            message=None,
            route_attempts=[
                SimpleNamespace(candidate=SimpleNamespace(url=url), result=route_result)
            ],
            file_attempts=[],
        ),
        browser_attempts=[],
        elsevier_attempt=None,
    )

    def batch(requests, **kwargs):
        return SimpleNamespace(
            items=[
                BatchAcquisitionItem(
                    requests[0],
                    requests[0].doi,
                    BatchItemStatus.AUTH_REQUIRED,
                    result=result,
                    error=None,
                    attempts=2,
                )
            ]
        )

    monkeypatch.setattr(acquisition, "acquire_full_text_batch_maximized", batch)
    report = AcquisitionService(tmp_path).run(
        ["10.1000/one"], {"interaction_policy": "skip", "include_si": False}
    )
    row = report["items"][0]
    assert row["main_status"] == row["status"] == "SKIPPED"
    assert row["acquisition_status"] == "AUTH_REQUIRED"
    assert row["base_status"] == "EXHAUSTED"
    assert row["source"] == "publisher.example" and row["source_kind"] == "公共来源"
    assert row["diagnostics"][0]["status"] == "AUTH_REQUIRED"
    assert row["retry_count"] == 1 and row["folder"] == str(tmp_path.resolve())
    assert row["checkpoint"] == report["checkpoint"]
    assert row["reason"] and row["message"]
    serialized = json.dumps(report, ensure_ascii=False)
    for secret in (
        "opaque-session",
        "opaque-query",
        "private-cookie",
        "abcdefghijklm",
        "an-environment-secret-value",
        "user:password",
    ):
        assert secret not in serialized


@pytest.mark.parametrize(
    "options",
    [
        # Public acquisition, per-route retries and SI limits.
        {"timeout": 0},
        {"max_route_attempts": 0},
        {"max_file_attempts": 0},
        {"max_route_expansions_per_page": 0},
        {"discovery_max_attempts": 0},
        {"metadata_max_attempts": 0},
        {"max_attempts_per_route": 0},
        {"max_attempts_per_file": 0},
        {"max_si_files": 101},
        {"max_item_attempts": 0},
        {"si_max_bytes": 0},
        # Browser bounds, then non-finite and wrong-type values.
        {"browser": {"navigation_timeout": 0}},
        {"browser": {"request_timeout": 0}},
        {"browser": {"poll_interval": 0}},
        {"browser": {"max_source_routes": 0}},
        {"browser": {"max_pdf_candidates": 0}},
        {"browser": {"cnki_max_results": 0}},
        {"browser": {"max_bytes": 0}},
        {"browser": {"max_request_redirects": -1}},
        {"browser": {"cnki_paper_interval": -1}},
        {"browser": {"navigation_timeout": math.inf}},
        {"browser": {"request_timeout": math.nan}},
        {"browser": {"max_source_routes": True}},
        # Invalid mode, mutually exclusive choices and remote endpoint.
        {"browser": {"launch_mode": "unavailable-mode"}},
        {"browser": {"headless": True, "interactive": True}},
        {"browser": {"direct_connection": True, "use_system_proxy": True}},
        {"browser": {"cdp_endpoint": "https://external.example/browser"}},
    ],
)
def test_invalid_parameters_never_reach_batch_engine(tmp_path, monkeypatch, options):
    monkeypatch.setattr(
        acquisition,
        "acquire_full_text_batch_maximized",
        lambda *a, **k: pytest.fail(
            "must reject before metadata or acquisition network"
        ),
    )
    # Verify the exact localized range errors at the entry point that invokes
    # _options, without exercising the same invalid request a second time.
    if options == {"timeout": 0}:
        failure = pytest.raises(ValueError, match="公共获取与 SI 请求超时")
    elif options == {"max_si_files": 101}:
        failure = pytest.raises(ValueError, match="关联附件数量上限.*100")
    else:
        failure = pytest.raises((ValueError, TypeError))
    with failure:
        AcquisitionService(tmp_path).run(["10.1000/preflight"], options)
    assert not list(
        (tmp_path / ".an-workbench" / "acquisition").glob("*.checkpoint.json")
    )


def test_real_zero_boundaries_and_si_upper_boundary_remain_supported():
    result = _options(
        {
            "max_route_depth": 0,
            "bulk_interval": 0,
            "backoff_base": 0,
            "retry_backoff": 0,
            "interaction_timeout": 0,
            "max_si_files": 100,
            "browser": {
                "max_request_redirects": 0,
                "auto_challenge_grace": 0,
                "cnki_paper_interval": 0,
            },
        }
    )
    assert result["max_si_files"] == 100 and result["interaction_timeout"] == 0
    assert result["browser"]["cnki_paper_interval"] == 0


def test_skip_policy_validates_the_effective_browser_configuration():
    # The existing adapter disables interactive handoff for the skip policy;
    # validate that effective configuration, not an impossible intermediate one.
    assert (
        _options({"interaction_policy": "skip", "browser": {"headless": True}})[
            "browser"
        ]["headless"]
        is True
    )
