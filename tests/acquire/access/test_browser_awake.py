import json

import pytest

from aletheia_nexus import browser_awake_cli as module


def test_only_real_pages_get_lifecycle_commands_and_stop_does_not_close_browser(
    tmp_path, monkeypatch
):
    client_module = pytest.importorskip("websockets.sync.client")
    messages, sent, notices = [], [], []
    stop = tmp_path / "stop"

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def send(self, message):
            data = json.loads(message)
            sent.append(data)
            if data["method"] == "Target.setAutoAttach":
                for session, url, kind in [
                    ("article", "https://publisher.example/article", "page"),
                    ("internal", "", "page"),
                    ("worker", "https://publisher.example/worker", "worker"),
                    ("extension", "chrome-extension://id/", "page"),
                ]:
                    messages.append(
                        {
                            "method": "Target.attachedToTarget",
                            "params": {
                                "sessionId": session,
                                "targetInfo": {"type": kind, "url": url},
                            },
                        }
                    )
            messages.append({"id": data["id"], "result": {}})

        def recv(self, **_):
            return json.dumps(messages.pop(0))

    monkeypatch.setattr(client_module, "connect", lambda *_a, **_k: Connection())

    def notify(value):
        notices.append(value)
        if value["status"] == "KEEPING_AWAKE":
            stop.touch()

    module.keep_awake(
        "ws://127.0.0.1:9222/devtools/browser/owned", stop_file=stop, notify=notify
    )
    assert notices[-1] == {"status": "STOPPED", "pages_active": 1}
    assert sent == [
        {
            "id": 1,
            "method": "Target.setAutoAttach",
            "params": {
                "autoAttach": True,
                "waitForDebuggerOnStart": False,
                "flatten": True,
            },
        },
        {
            "id": 2,
            "method": "Page.setWebLifecycleState",
            "params": {"state": "active"},
            "sessionId": "article",
        },
    ]


def test_keep_awake_never_launches_a_missing_browser(tmp_path, monkeypatch):
    monkeypatch.setattr(module, "_active_endpoint", lambda *_: None)
    state = tmp_path / "state.json"
    assert module.main(["--profile", "not-running", "--state-file", str(state)]) == 1
    result = json.loads(state.read_text("utf-8"))
    assert result["status"] == "STOPPED" and result["error_type"] == "ValueError"


@pytest.mark.parametrize(
    "endpoint",
    [
        "ws://remote.example:9222/devtools/browser/a",
        "ws://user:pass@127.0.0.1:9222/devtools/browser/a",
        "ws://127.0.0.1:9222/other",
    ],
)
def test_keep_awake_refuses_nonowned_endpoint_shape(endpoint):
    pytest.importorskip("websockets.sync.client")
    with pytest.raises(ValueError):
        module.keep_awake(endpoint)
