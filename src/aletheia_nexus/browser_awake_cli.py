"""Keep an already-running dedicated AN browser active without navigating it."""

from __future__ import annotations

import argparse
import json
import math
import os
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

from .acquire.access import BrowserAccessConfig, browser_profile_dir
from .acquire.access.browser_engine.launcher import _active_endpoint


def _page_session(event):
    if event.get("method") != "Target.attachedToTarget":
        return None
    params = event.get("params", {})
    info = params.get("targetInfo", {})
    # Empty internal targets, workers and extensions need no page lifecycle call.
    if info.get("type") != "page" or urlsplit(info.get("url", "")).scheme not in {
        "http",
        "https",
        "file",
    }:
        return None
    return params.get("sessionId")


def keep_awake(endpoint, *, interval=20, stop_file=None, notify=lambda _: None):
    from websockets.sync.client import connect

    if isinstance(interval, bool) or not math.isfinite(interval) or interval < 1:
        raise ValueError("awake interval must be at least one second")
    parts = urlsplit(endpoint)
    if (
        parts.scheme != "ws"
        or parts.hostname != "127.0.0.1"
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
        or not parts.path.startswith("/devtools/browser/")
    ):
        raise ValueError("awake requires a registered local AN browser")
    sessions, confirmed, pending, sequence = set(), set(), {}, 0
    active_count = 0
    with connect(
        endpoint,
        proxy=None,
        open_timeout=3,
        close_timeout=0.2,
        max_size=1024**2,
        ping_interval=None,
    ) as client:

        def send(method, params, session=None):
            nonlocal sequence
            sequence += 1
            payload = {"id": sequence, "method": method, "params": params}
            if session:
                payload["sessionId"] = session
                pending[sequence] = session
            client.send(json.dumps(payload))

        send(
            "Target.setAutoAttach",
            {"autoAttach": True, "waitForDebuggerOnStart": False, "flatten": True},
        )
        next_tick = time.monotonic() + interval
        notify({"status": "CONNECTED", "pages_active": 0})
        while stop_file is None or not Path(stop_file).exists():
            try:
                event = json.loads(client.recv(timeout=min(0.5, interval)))
            except TimeoutError:
                event = {}
            session = _page_session(event)
            if session:
                sessions.add(session)
                send("Page.setWebLifecycleState", {"state": "active"}, session)
            if event.get("method") == "Target.detachedFromTarget":
                detached = event.get("params", {}).get("sessionId")
                sessions.discard(detached)
                confirmed.discard(detached)
                pending = {
                    key: value for key, value in pending.items() if value != detached
                }
            if event.get("id") in pending:
                finished = pending.pop(event["id"])
                if "error" in event:
                    sessions.discard(finished)
                    confirmed.discard(finished)
                else:
                    confirmed.add(finished)
                    active_count += 1
                    notify(
                        {
                            "status": "KEEPING_AWAKE",
                            "pages_active": len(confirmed),
                            "activation_acknowledgements": active_count,
                        }
                    )
            if time.monotonic() >= next_tick:
                for session in tuple(sessions):
                    if session not in pending.values():
                        send("Page.setWebLifecycleState", {"state": "active"}, session)
                next_tick = time.monotonic() + interval
        notify({"status": "STOPPED", "pages_active": len(confirmed)})


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Keep existing AN browser pages awake without launching a browser, navigating, or modifying login state."
    )
    parser.add_argument("--profile", default="default")
    parser.add_argument("--profile-root", type=Path)
    parser.add_argument("--interval", type=float, default=20)
    parser.add_argument("--state-file", type=Path)
    parser.add_argument("--stop-file", type=Path)
    args = parser.parse_args(argv)
    if args.state_file:
        args.state_file.parent.mkdir(parents=True, exist_ok=True)

    def record(event):
        value = {
            "profile": args.profile,
            "pid": os.getpid(),
            "updated_unix": time.time(),
            **event,
        }
        if args.state_file:
            payload = json.dumps(value, ensure_ascii=False, indent=2)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=args.state_file.parent,
                prefix=f".{args.state_file.name}.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temporary = Path(handle.name)
                try:
                    handle.write(payload)
                    handle.flush()
                except Exception:
                    handle.close()
                    temporary.unlink(missing_ok=True)
                    raise
            try:
                os.replace(temporary, args.state_file)
            except Exception:
                temporary.unlink(missing_ok=True)
                raise

    try:
        profile = browser_profile_dir(
            BrowserAccessConfig(
                profile_name=args.profile, profile_root=args.profile_root
            )
        )
        # No launch fallback: reuse only the profile's verified browser identity.
        endpoint = _active_endpoint(profile)
        if not endpoint:
            raise ValueError(
                "Selected AN browser is not running; keep-awake will not launch a new window."
            )
        keep_awake(
            endpoint, interval=args.interval, stop_file=args.stop_file, notify=record
        )
        return 0
    except KeyboardInterrupt:
        record({"status": "STOPPED"})
        return 0
    except Exception as exc:
        record({"status": "STOPPED", "error_type": type(exc).__name__})
        print(f"AN page keep-awake stopped: {type(exc).__name__}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
