import json
import threading

import pytest

from aletheia_nexus.acquire.access.browser_engine import cdp_relay as module

GHOST = "A" * 32
VISIBLE = "B" * 32


class Inspection:
    def __init__(
        self, *, listed=False, window=False, url="", opener=None, changed=False
    ):
        self.info = {"type": "page", "targetId": GHOST, "url": url, "openerId": opener}
        self.listed, self.window, self.changed = listed, window, changed
        self.calls, self.messages = [], []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def send(self, message):
        data = json.loads(message)
        method = data["method"]
        self.calls.append(data)
        response = {"id": data["id"], "result": {}}
        if method == "Target.setAutoAttach":
            self.messages.append(
                {
                    "method": "Target.attachedToTarget",
                    "params": {"targetInfo": self.info, "sessionId": "inspection-only"},
                }
            )
        elif method == "Target.getTargets":
            response["result"] = {
                "targetInfos": [self.info]
                if self.listed
                else [
                    {
                        "targetId": VISIBLE,
                        "type": "page",
                        "url": "https://publisher.example/",
                    }
                ]
            }
        elif method == "Target.getTargetInfo":
            response["result"] = {
                "targetInfo": {
                    **self.info,
                    **(
                        {"url": "https://publisher.example/login"}
                        if self.changed
                        else {}
                    ),
                }
            }
        elif method == "Browser.getWindowForTarget":
            response = {
                "id": data["id"],
                **(
                    {"result": {"windowId": 7}}
                    if self.window
                    else {"error": {"code": -32000}}
                ),
            }
        else:
            pytest.fail("Unexpected CDP mutation: " + method)
        self.messages.append(response)

    def recv(self, **_):
        return json.dumps(self.messages.pop(0))


@pytest.mark.parametrize(
    "options,eligible",
    [
        ({}, True),
        ({"listed": True}, False),
        ({"window": True}, False),
        ({"url": "about:blank"}, False),
        ({"opener": VISIBLE}, False),
        ({"changed": True}, False),
    ],
)
def test_only_unlisted_windowless_still_empty_target_is_eligible(options, eligible):
    connection = Inspection(**options)
    found = module._find_unlisted_empty_targets(
        "ws://127.0.0.1:9222/devtools/browser/local", lambda *_a, **_k: connection
    )
    assert found == ({GHOST} if eligible else set())
    assert connection.calls[0]["params"]["waitForDebuggerOnStart"] is False
    assert not any(c["method"] == "Target.closeTarget" for c in connection.calls)


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://external.example:9222",
        "http://user:password@127.0.0.1:9222",
        "http://127.0.0.1:9222/?token=secret",
        "file:///private",
        "http://127.0.0.1:9222/other",
    ],
)
def test_nonlocal_or_credentialed_endpoint_is_not_probed(monkeypatch, endpoint):
    monkeypatch.setattr(
        module, "build_opener", lambda *_: pytest.fail("must not request endpoint")
    )
    assert module._browser_websocket(endpoint) is None


def test_relay_forwards_visible_changed_and_large_messages_without_closing_tabs():
    pytest.importorskip("websockets.sync.server")
    from websockets.exceptions import ConnectionClosed
    from websockets.sync.client import connect
    from websockets.sync.server import serve

    commands = []
    received = threading.Event()
    ordinary = {
        "method": "Target.attachedToTarget",
        "params": {
            "targetInfo": {"targetId": VISIBLE, "type": "page", "url": ""},
            "sessionId": "visible-session",
        },
    }
    changed = {
        "method": "Target.attachedToTarget",
        "params": {
            "targetInfo": {
                "targetId": GHOST,
                "type": "page",
                "url": "https://publisher.example/article",
            },
            "sessionId": "usable-session",
        },
    }
    large = json.dumps({"id": 1, "result": {"payload": "x" * 70000}})

    def backend(socket):
        commands.append(json.loads(socket.recv(timeout=2)))
        socket.send(
            json.dumps(
                {
                    "method": "Target.attachedToTarget",
                    "params": {
                        "targetInfo": {"targetId": GHOST, "type": "page", "url": ""},
                        "sessionId": "internal-empty",
                    },
                }
            )
        )
        detach = json.loads(socket.recv(timeout=2))
        commands.append(detach)
        socket.send(json.dumps({"id": detach["id"], "result": {}}))
        for payload in [json.dumps(ordinary), json.dumps(changed), large]:
            socket.send(payload)
        received.set()
        try:
            socket.recv(timeout=5)
        except ConnectionClosed:
            pass

    with serve(backend, "127.0.0.1", 0, close_timeout=0.2) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        relay = module.LocalCdpRelay(
            f"ws://127.0.0.1:{server.socket.getsockname()[1]}", {GHOST}
        )
        try:
            with connect(relay.endpoint, proxy=None, close_timeout=0.2) as client:
                client.send(json.dumps({"id": 1, "method": "Browser.getVersion"}))
                assert json.loads(client.recv(timeout=3)) == ordinary
                assert json.loads(client.recv(timeout=3)) == changed
                assert client.recv(timeout=3) == large
                assert received.wait(2)
            assert relay.ignored == 1
            assert commands[1]["method"] == "Target.detachFromTarget"
            assert commands[1]["params"] == {"sessionId": "internal-empty"}
            assert not any(c["method"] == "Target.closeTarget" for c in commands)
        finally:
            relay.close()
            server.shutdown()
            thread.join(timeout=1)
