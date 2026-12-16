"""Title translation, cache identity and shared budget accounting."""

import json
from copy import deepcopy

import httpx
import pytest

from aletheia_nexus.processing.provider import ProcessingError
from aletheia_nexus.workbench.translation import TITLE_PROMPT, TranslationService


class Library:
    def __init__(self):
        self.items = {
            "a": {"title": "Selective reduction of CO₂ on Cu(I)"},
            "b": {"title": "Oxidation of Fe(II)"},
        }

    def get(self, paper_id):
        return deepcopy(self.items[paper_id])

    def update_metadata(self, paper_id, **fields):
        self.items[paper_id].update(fields)
        return self.get(paper_id)


def response(translations):
    return httpx.Response(
        200,
        json={
            "status": "completed",
            "usage": {"input_tokens": 100, "output_tokens": 60},
            "output": [
                {
                    "type": "message",
                    "content": [
                        {
                            "type": "output_text",
                            "text": json.dumps({"translations": translations}),
                        }
                    ],
                }
            ],
        },
    )


def test_translation_ids_cache_confirmation_and_remote_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-key")
    calls = []

    def handler(request):
        data = json.loads(request.content)
        calls.append(data)
        assert data["instructions"].startswith(TITLE_PROMPT)
        assert "paper.pdf" not in request.content.decode()
        return response(
            [
                {"id": "b", "title": "Fe(II)的氧化"},
                {"id": "a", "title": "Cu(I)上CO₂的选择性还原"},
            ]
        )

    library = Library()
    service = TranslationService(
        library, tmp_path, transport=httpx.MockTransport(handler)
    )
    with pytest.raises(ProcessingError, match="consent"):
        service.translate(["a"])
    result = service.translate(["a", "b"], consent=True)
    assert result["status"] == "COMPLETED"
    assert result["accounted_cost"] == pytest.approx(0.00068)
    assert library.items["a"]["title"] == "Selective reduction of CO₂ on Cu(I)"
    assert library.items["a"]["title_zh"].startswith("Cu(I)")
    service.translate(["a", "b"])
    assert len(calls) == 1
    service.edit("a", "人工确认的译名", confirmed=True)
    service.translate(["a"], force=True, consent=True)
    assert library.items["a"]["title_zh"] == "人工确认的译名"
    assert len(calls) == 1
    assert "fake-test-key" not in "".join(
        p.read_text(encoding="utf-8") for p in tmp_path.rglob("*.json")
    )


def test_wrong_or_duplicate_id_never_updates_titles(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-key")
    library = Library()
    service = TranslationService(
        library,
        tmp_path,
        transport=httpx.MockTransport(
            lambda r: response([{"id": "a", "title": "甲"}, {"id": "a", "title": "乙"}])
        ),
    )
    result = service.translate(["a", "b"], consent=True)
    assert all(r["status"] == "FAILED" for r in result["items"])
    assert all("title_zh" not in item for item in library.items.values())


def test_unknown_billing_stops_remainder_and_durable_reservation_exists(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-key")
    library = Library()
    calls = []

    def handler(request):
        calls.append(1)
        run = [
            p
            for p in (tmp_path / "translations").glob("*.json")
            if json.loads(p.read_text(encoding="utf-8")).get("calls")
        ][-1]
        assert (
            json.loads(run.read_text(encoding="utf-8"))["calls"][0]["status"]
            == "started"
        )
        raise httpx.ReadTimeout("unknown billing")

    service = TranslationService(
        library, tmp_path, transport=httpx.MockTransport(handler)
    )
    result = service.translate(["a", "b"], {"batch_size": 1}, consent=True)
    assert len(calls) == 1
    assert result["billing_uncertain"]
    assert [r["status"] for r in result["items"]] == ["FAILED", "SKIPPED"]


def test_tiny_budget_blocks_http_and_manual_unconfirmed_is_preserved(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-key")
    service = TranslationService(
        Library(),
        tmp_path,
        transport=httpx.MockTransport(
            lambda r: pytest.fail("budget should block HTTP")
        ),
    )
    result = service.translate(["a"], {"max_cost": 0.0000001}, consent=True)
    assert result["items"][0]["error"] == "cost_budget_exhausted"
    service.edit("b", "人工编辑", confirmed=False)
    estimate = service.estimate(["b"])
    assert estimate["confirmed"] == ["b"]
    assert estimate["pending"] == []
    assert service.translate(["b"])["items"][0]["status"] == "PRESERVED_MANUAL"


def test_missing_token_details_keeps_billing_uncertain(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-test-key")

    def handler(request):
        body = response([{"id": "a", "title": "甲"}]).json()
        body["usage"] = {"total_tokens": 100}
        return httpx.Response(200, json=body)

    service = TranslationService(
        Library(), tmp_path, transport=httpx.MockTransport(handler)
    )
    result = service.translate(["a"], consent=True)
    assert result["billing_uncertain"]
    assert result["accounted_cost"] > 0


def test_other_languages_cannot_pollute_chinese_title_field(tmp_path):
    service = TranslationService(Library(), tmp_path)
    with pytest.raises(ValueError, match="简体中文和繁体中文"):
        service.translate(["a"], {"target_language": "en"})
    assert "title_zh" not in service.library.items["a"]


class BudgetLibrary(Library):
    def __init__(self):
        self.items = {key: {"title": f"Scientific title {key}"} for key in "abc"}

    def update_metadata(self, key, **fields):
        self.items[key].update(fields)


def translated_response(request):
    payload = json.loads(json.loads(request.content)["input"][0]["content"][0]["text"])
    values = [
        {"id": row["id"], "title": "译名" + row["id"]} for row in payload["titles"]
    ]
    return response(values)


def budget_service(tmp_path, handler):
    return TranslationService(
        BudgetLibrary(), tmp_path, transport=httpx.MockTransport(handler)
    )


def options(**updates):
    return {"model": {"min_interval_seconds": 0}, **updates}


def test_shared_call_limit_and_local_receipt_slices_are_not_duplicated(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-shared-translation-key")
    calls = []
    ledger = None

    def handle(request):
        calls.append(request)
        saved = json.loads(ledger.read_text(encoding="utf-8"))
        assert saved["calls"][-1]["status"] == "started"
        assert saved["billing_uncertain"]
        return translated_response(request)

    service = budget_service(tmp_path, handle)
    configuration = options(max_calls=1)
    budget, ledger = service.create_budget(configuration)
    first = service.translate(["a"], configuration, consent=True, budget=budget)
    second = service.translate(["b"], configuration, consent=True, budget=budget)
    assert len(calls) == len(budget.calls) == len(first["calls"]) == 1
    assert second["calls"] == []
    assert first["shared_call_offset"] == 0 and second["shared_call_offset"] == 1
    assert second["items"][0]["error"] == "call_budget_exhausted"
    assert first["accounted_cost"] == pytest.approx(0.00068)
    assert second["accounted_cost"] == 0
    assert (
        json.loads(ledger.read_text(encoding="utf-8"))["accounted_cost"]
        == first["accounted_cost"]
    )
    assert "title_zh" not in service.library.items["b"]
    assert "fake-shared-translation-key" not in "".join(
        p.read_text(encoding="utf-8") for p in tmp_path.rglob("*.json")
    )


def test_shared_cost_limit_is_not_reset_for_each_title(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-key")
    calls = []
    service = budget_service(
        tmp_path, lambda r: calls.append(r) or translated_response(r)
    )
    configuration = options(
        model={
            "min_interval_seconds": 0,
            "input_cost_per_million": 0,
            "output_cost_per_million": 1,
        },
        max_cost=0.00016,
        max_output_tokens=128,
    )
    budget, _ = service.create_budget(configuration)
    first = service.translate(["a"], configuration, consent=True, budget=budget)
    second = service.translate(["b"], configuration, consent=True, budget=budget)
    assert len(calls) == 1 and first["status"] == "COMPLETED"
    assert second["items"][0]["error"] == "cost_budget_exhausted"
    assert (
        first["accounted_cost"] + second["accounted_cost"] <= configuration["max_cost"]
    )


def test_unknown_charge_stops_new_http_but_keeps_cache_available(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-key")
    calls = []

    def handle(request):
        calls.append(request)
        if len(calls) > 1:
            raise httpx.ReadTimeout("unknown charge")
        return translated_response(request)

    service = budget_service(tmp_path, handle)
    configuration = options()
    service.translate(["b"], configuration, consent=True)  # Prime an independent cache.
    budget, ledger = service.create_budget(configuration)
    failed = service.translate(["a"], configuration, consent=True, budget=budget)
    cached = service.translate(["b"], configuration, budget=budget)
    blocked = service.translate(["c"], configuration, consent=True, budget=budget)
    assert len(calls) == 2 and len(budget.calls) == 1
    assert failed["billing_uncertain"] and blocked["billing_uncertain"]
    assert cached["items"][0]["status"] == "CACHED" and cached["calls"] == []
    assert blocked["items"][0]["error"] == "previous_call_requires_review"
    assert blocked["calls"] == []
    assert json.loads(ledger.read_text(encoding="utf-8"))["billing_uncertain"]


def test_shared_provider_preserves_selected_interval_and_rejects_currency_change(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-key")
    from aletheia_nexus.processing import provider

    sleeps = []
    monkeypatch.setattr(provider.time, "monotonic", lambda: 100)
    monkeypatch.setattr(provider.time, "sleep", sleeps.append)
    service = budget_service(tmp_path, translated_response)
    configuration = options(model={"min_interval_seconds": 5})
    budget, _ = service.create_budget(configuration)
    service.translate(["a"], configuration, consent=True, budget=budget)
    service.translate(["b"], configuration, consent=True, budget=budget)
    assert sleeps == [0, 5]
    changed = {**configuration, "model": {**configuration["model"], "currency": "USD"}}
    with pytest.raises(ValueError, match="币种"):
        service.translate(["c"], changed, consent=True, budget=budget)


def test_created_budget_binds_model_before_first_call(tmp_path, monkeypatch):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "fake-key")
    service = budget_service(
        tmp_path, lambda _: pytest.fail("Changed model must not be sent")
    )
    configuration = options()
    budget, _ = service.create_budget(configuration)
    changed = options(model={"min_interval_seconds": 0, "currency": "USD"})
    with pytest.raises(ValueError, match="币种"):
        service.translate(["a"], changed, consent=True, budget=budget)
    assert budget.calls == []
