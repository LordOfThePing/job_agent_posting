"""Pause the agent for a step only the user can do (emailed PIN, CAPTCHA, ...).

Enabled when the process was started with JOB_AGENT_WAIT_FOR_HUMAN=1 (the
app's "Retry and wait for me" button). While waiting:
  - the tab is brought to the front and the Chrome window is raised,
  - runs/.waiting/<pid>.json tells the app to show a "waiting for you" banner,
  - done(page) is polled until it returns True, the tab closes, or timeout.
Without the env var, wait() returns False immediately and the caller bails
as before (unattended runs never block).
"""
from __future__ import annotations

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent
import paths
WAIT_DIR = paths.RUNS_DIR / ".waiting"


def enabled() -> bool:
    return os.environ.get("JOB_AGENT_WAIT_FOR_HUMAN") == "1"


def focus(page) -> None:
    """Bring the tab to the front and raise the Chrome window."""
    try:
        page.bring_to_front()
    except Exception:
        pass
    try:
        cdp = page.context.new_cdp_session(page)
        win = cdp.send("Browser.getWindowForTarget")
        wid = win["windowId"]
        # minimize -> normal makes Windows actually raise the window.
        cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "minimized"}})
        time.sleep(0.3)
        cdp.send("Browser.setWindowBounds", {"windowId": wid, "bounds": {"windowState": "normal"}})
        page.bring_to_front()
    except Exception:
        pass


def _marker(reason: str, url: str) -> Path:
    WAIT_DIR.mkdir(parents=True, exist_ok=True)
    p = WAIT_DIR / f"{os.getpid()}.json"
    p.write_text(json.dumps({
        "pid": os.getpid(), "reason": reason, "url": url,
        "tracker_id": os.environ.get("JOB_AGENT_TRACKER_ID", ""),
        "company": os.environ.get("JOB_AGENT_COMPANY", ""),
        "since": datetime.now().isoformat(timespec="seconds"),
    }), encoding="utf-8")
    return p


def wait(page, reason: str, done: Callable[[object], bool], timeout_s: int = 900,
         poll_s: float = 2.0) -> bool:
    """Block until done(page) is True. Returns False when disabled, timed out
    or the tab was closed."""
    if not enabled():
        return False
    try:
        url = page.url
    except Exception:
        url = ""
    marker = _marker(reason, url)
    print(f"        WAITING FOR YOU: {reason}", flush=True)
    focus(page)
    deadline = time.time() + timeout_s
    last_focus = time.time()
    try:
        while time.time() < deadline:
            try:
                if page.is_closed():
                    print("        wait: tab closed", flush=True)
                    return False
                if done(page):
                    print("        wait: done, continuing", flush=True)
                    return True
            except Exception:
                pass
            if time.time() - last_focus > 60:  # nudge again every minute
                try:
                    page.bring_to_front()
                except Exception:
                    pass
                last_focus = time.time()
            time.sleep(poll_s)
        print("        wait: timed out", flush=True)
        return False
    finally:
        marker.unlink(missing_ok=True)


def waiting() -> list[dict]:
    """For the UI: processes currently waiting on the user."""
    out = []
    if not WAIT_DIR.exists():
        return out
    for f in WAIT_DIR.glob("*.json"):
        try:
            out.append(json.loads(f.read_text(encoding="utf-8")))
        except Exception:
            f.unlink(missing_ok=True)
    return out
