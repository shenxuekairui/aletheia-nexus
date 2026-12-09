"""Ignore only confirmed windowless, unlisted empty CDP page targets.

Some Edge sessions expose an internal page that never answers Page.enable.
It isn't a tab and cannot be closed like one. A local transport relay detaches
only its own debugging session from that target. Browser pages, authentication,
download behavior, and all other protocol traffic remain unchanged.
"""

from __future__ import annotations

import json
import re
import threading
import time
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener
from uuid import uuid4

_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kwargs):
        return None


def _browser_websocket(endpoint):
    parts = urlsplit(endpoint)
    if (
        parts.scheme not in {"http", "https"}
        or parts.hostname not in _LOOPBACK
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or parts.path not in {"", "/"}
    ):
        return None
    opener = build_opener(ProxyHandler({}), _NoRedirect())
    with opener.open(endpoint.rstrip("/") + "/json/version", timeout=0.5) as r:
        body = r.read(1024 * 1024 + 1)
    if len(body) > 1024 * 1024:
        return None
    websocket = json.loads(body).get("webSocketDebuggerUrl", "")
    target = urlsplit(websocket)
    if (
        target.scheme not in {"ws", "wss"}
        or target.hostname != parts.hostname
        or target.port != parts.port
        or target.username
        or target.password
        or target.query
        or target.fragment
        or not target.path.startswith("/devtools/browser/")
    ):
        return None
    return websocket


def _empty_page(info):
    return (
        info.get("type") == "page"
        and info.get("url") == ""
        and not info.get("openerId")
        and not info.get("parentFrameId")
        and isinstance(info.get("targetId"), str)
        and re.fullmatch(r"[a-fA-F0-9]{32}", info["targetId"]) is not None
    )


def _find_unlisted_empty_targets(websocket, connect):
    deadline = time.monotonic() + 2
    with connect(websocket, proxy=None, open_timeout=1, close_timeout=0.2) as client:
        sequence, candidates = 0, {}

        def call(method, params=None):
            nonlocal sequence
            sequence += 1
            identifier = sequence
            client.send(
                json.dumps({"id": identifier, "method": method, "params": params or {}})
            )
            for _ in range(256):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("CDP target inspection exceeded its budget")
                data = json.loads(client.recv(timeout=remaining))
                if data.get("method") == "Target.attachedToTarget":
                    info = data.get("params", {}).get("targetInfo", {})
                    if _empty_page(info):
                        candidates[info["targetId"]] = info
                if data.get("id") == identifier:
                    return data
            raise ValueError("CDP target inspection exceeded its event cap")

        # Never pause page JavaScript while inspecting an existing browser.
        call(
            "Target.setAutoAttach",
            {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True},
        )
        listed = call("Target.getTargets", {"filter": [{}]})
        if "result" not in listed:
            return set()
        protected = {t["targetId"] for t in listed["result"]["targetInfos"]}
        eligible = set()
        for target in list(candidates)[:4]:
            if target in protected:
                continue
            current = call("Target.getTargetInfo", {"targetId": target})
            if not _empty_page(current.get("result", {}).get("targetInfo", {})):
                continue
            window = call("Browser.getWindowForTarget", {"targetId": target})
            if window.get("error", {}).get("code") == -32000:
                eligible.add(target)
        return eligible


class LocalCdpRelay:
    def __init__(self, websocket, targets):
        from websockets.sync.client import connect
        from websockets.sync.server import serve

        self.targets = frozenset(targets)
        self.ignored = 0
        self._path = "/devtools/browser/" + uuid4().hex
        self._active = threading.Lock()

        def handler(client):
            if client.request.path != self._path or not self._active.acquire(False):
                client.close(1008, "Unknown or active AN session")
                return
            try:
                with connect(
                    websocket,
                    proxy=None,
                    open_timeout=2,
                    close_timeout=0.2,
                    max_size=None,
                    ping_interval=None,
                ) as upstream:

                    def outgoing():
                        try:
                            for message in client:
                                upstream.send(message)
                        except Exception:
                            pass
                        finally:
                            upstream.close()

                    thread = threading.Thread(target=outgoing, daemon=True)
                    thread.start()
                    internal_ids, detached_sessions = set(), set()
                    identifier = -100000
                    try:
                        for message in upstream:
                            # Large response bodies pass through without another
                            # JSON copy; acquisition retains its existing cap.
                            data = json.loads(message) if len(message) <= 65536 else {}
                            if data.get("id") in internal_ids:
                                internal_ids.discard(data["id"])
                                continue
                            params = data.get("params", {})
                            info = params.get("targetInfo", {})
                            if (
                                data.get("method") == "Target.attachedToTarget"
                                and info.get("targetId") in self.targets
                                and _empty_page(info)
                            ):
                                session_id = params["sessionId"]
                                detached_sessions.add(session_id)
                                self.ignored += 1
                                detach = {
                                    "id": identifier,
                                    "method": "Target.detachFromTarget",
                                    "params": {"sessionId": session_id},
                                }
                                if data.get("sessionId"):
                                    detach["sessionId"] = data["sessionId"]
                                internal_ids.add(identifier)
                                identifier -= 1
                                upstream.send(json.dumps(detach))
                                continue
                            if (
                                data.get("method") == "Target.detachedFromTarget"
                                and params.get("sessionId") in detached_sessions
                            ):
                                continue
                            client.send(message)
                    except Exception:
                        pass
                    finally:
                        client.close()
                        thread.join(timeout=1)
            finally:
                self._active.release()

        self._server = serve(
            handler,
            "127.0.0.1",
            0,
            max_size=None,
            ping_interval=None,
            close_timeout=0.2,
            open_timeout=1,
        )
        port = self._server.socket.getsockname()[1]
        self.endpoint = f"ws://127.0.0.1:{port}{self._path}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()

    def close(self):
        self._server.shutdown()
        self._thread.join(timeout=1)


def existing_browser_relay(endpoint):
    """Optional bounded repair; any uncertainty leaves the ordinary path intact."""
    try:
        from websockets.sync.client import connect

        websocket = _browser_websocket(endpoint)
        if websocket is None:
            return None
        targets = _find_unlisted_empty_targets(websocket, connect)
        return LocalCdpRelay(websocket, targets) if targets else None
    except Exception:
        return None
