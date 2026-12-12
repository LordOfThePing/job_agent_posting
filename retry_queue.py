"""Retry queue: retries run ONE AT A TIME (they share one Chrome).

The app appends items with `enqueue(...)`; a single background worker
(`python retry_queue.py`) runs them in order and exits when the queue is
empty. The worker also waits while a full agent run (run.py) is using Chrome.

State lives in runs/.queue.json so every browser tab, a page refresh or a
Streamlit restart sees the same queue:

    {"items": [{"qid", "tracker_id", "company", "wait_for_you", "status",
                "queued_at", "started_at", "ended_at", "pid", "log", "result"}]}

status: queued -> running -> applied | incomplete | failed | canceled
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
import paths
RUNS_DIR = paths.RUNS_DIR
QUEUE_FILE = RUNS_DIR / ".queue.json"
LOCK_FILE = RUNS_DIR / ".queue.lock"
ACTIVE_DIR = RUNS_DIR / ".active"
TRACKER = paths.TRACKER
KEEP_FINISHED = 20


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


@contextmanager
def _locked(timeout: float = 10.0):
    """Cross-process lock (exclusive create of a lock file)."""
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    deadline = time.time() + timeout
    while True:
        try:
            fd = os.open(str(LOCK_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            break
        except FileExistsError:
            try:  # stale lock (crashed holder)
                if time.time() - LOCK_FILE.stat().st_mtime > 30:
                    LOCK_FILE.unlink(missing_ok=True)
                    continue
            except FileNotFoundError:
                continue
            if time.time() > deadline:
                break  # proceed unlocked rather than hang the UI
            time.sleep(0.05)
    try:
        yield
    finally:
        LOCK_FILE.unlink(missing_ok=True)


def _read() -> dict:
    try:
        return json.loads(QUEUE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {"items": []}


def _write(data: dict) -> None:
    tmp = QUEUE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    os.replace(tmp, QUEUE_FILE)


def pid_alive(pid: int) -> bool:
    if not pid:
        return False
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


# ------------------------------------------------------------ app side

def items() -> list[dict]:
    """Current queue (also repairs items whose worker died mid-run)."""
    with _locked():
        data = _read()
        changed = False
        for it in data["items"]:
            if it["status"] == "running" and not pid_alive(it.get("pid", 0)):
                it["status"], it["ended_at"], changed = "failed", _now(), True
                it["result"] = it.get("result") or "The agent process stopped unexpectedly."
        if changed:
            _write(data)
        return data["items"]


def enqueue(entries: list[dict], wait_for_you: bool = False) -> list[str]:
    """entries: [{"tracker_id", "company"}]. Rows already queued/running are
    skipped. Returns the tracker ids actually added; starts the worker."""
    added: list[str] = []
    with _locked():
        data = _read()
        busy = {str(i["tracker_id"]) for i in data["items"] if i["status"] in ("queued", "running")}
        for e in entries:
            tid = str(e["tracker_id"])
            if tid in busy:
                continue
            data["items"].append({
                "qid": uuid.uuid4().hex[:8], "tracker_id": tid, "company": e.get("company", ""),
                "wait_for_you": bool(wait_for_you), "status": "queued", "queued_at": _now(),
                "started_at": None, "ended_at": None, "pid": None, "log": None, "result": None,
            })
            busy.add(tid)
            added.append(tid)
        _write(data)
    if added:
        ensure_worker()
    return added


def cancel(qid: str) -> bool:
    """Cancel a queued item; stop it if it's the one running."""
    with _locked():
        data = _read()
        for it in data["items"]:
            if it["qid"] != qid:
                continue
            if it["status"] == "queued":
                it["status"], it["ended_at"], it["result"] = "canceled", _now(), "Canceled before it started."
                _write(data)
                return True
            if it["status"] == "running" and it.get("pid"):
                try:
                    os.kill(int(it["pid"]), 15)
                except Exception:
                    pass
                it["status"], it["ended_at"], it["result"] = "canceled", _now(), "Stopped by you."
                _write(data)
                return True
    return False


def cancel_all_queued() -> int:
    n = 0
    with _locked():
        data = _read()
        for it in data["items"]:
            if it["status"] == "queued":
                it["status"], it["ended_at"], it["result"] = "canceled", _now(), "Canceled before it started."
                n += 1
        _write(data)
    return n


def clear_finished() -> None:
    with _locked():
        data = _read()
        data["items"] = [i for i in data["items"] if i["status"] in ("queued", "running")]
        _write(data)


def worker_pid() -> int | None:
    for f in ACTIVE_DIR.glob("*.json") if ACTIVE_DIR.exists() else []:
        try:
            info = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if info.get("kind") == "queue" and pid_alive(info.get("pid", 0)):
            return int(info["pid"])
    return None


def ensure_worker() -> None:
    if worker_pid():
        return
    ACTIVE_DIR.mkdir(parents=True, exist_ok=True)
    log = RUNS_DIR / "debug" / "queue_worker.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    proc = subprocess.Popen([sys.executable, "-u", str(Path(__file__).resolve())], cwd=str(ROOT),
                            stdout=open(log, "a", encoding="utf-8"), stderr=subprocess.STDOUT,
                            env=env, creationflags=flags)
    (ACTIVE_DIR / f"{proc.pid}.json").write_text(json.dumps(
        {"kind": "queue", "pid": proc.pid, "started_at": _now(), "log": str(log)}), encoding="utf-8")


# --------------------------------------------------------- worker side

def _full_run_active() -> bool:
    for f in ACTIVE_DIR.glob("*.json") if ACTIVE_DIR.exists() else []:
        try:
            info = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if info.get("kind") == "run" and pid_alive(info.get("pid", 0)):
            return True
    return False


def _tracker_status(tid: str) -> str:
    try:
        rows = json.loads(TRACKER.read_text(encoding="utf-8"))
        rows = rows.get("applications", rows) if isinstance(rows, dict) else rows
        for r in rows:
            if str(r.get("id")) == str(tid):
                return str(r.get("status") or "")
    except Exception:
        pass
    return ""


def _next_item() -> dict | None:
    with _locked():
        data = _read()
        for it in data["items"]:
            if it["status"] == "queued":
                return dict(it)
    return None


def _update(qid: str, **fields) -> None:
    with _locked():
        data = _read()
        for it in data["items"]:
            if it["qid"] == qid:
                if it["status"] == "canceled" and fields.get("status") not in (None, "canceled"):
                    fields.pop("status", None)  # canceled while running: keep it canceled
                it.update(fields)
        finished = [i for i in data["items"] if i["status"] not in ("queued", "running")]
        if len(finished) > KEEP_FINISHED:
            drop = {i["qid"] for i in finished[:-KEEP_FINISHED]}
            data["items"] = [i for i in data["items"] if i["qid"] not in drop]
        _write(data)


def worker() -> None:
    print(f"[{_now()}] queue worker started (pid {os.getpid()})", flush=True)
    while True:
        it = _next_item()
        if it is None:
            break
        if _full_run_active():
            time.sleep(5)  # Chrome is busy with a full run; wait our turn
            continue
        tid = it["tracker_id"]
        slug = datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
        log = RUNS_DIR / "debug" / f"retry_{tid}_{slug}.log"
        env = os.environ.copy()
        env.update(PYTHONIOENCODING="utf-8", PYTHONUTF8="1", JOB_AGENT_TRACKER_ID=str(tid))
        if it.get("wait_for_you"):
            env["JOB_AGENT_WAIT_FOR_HUMAN"] = "1"
        args = [sys.executable, "-u", str(ROOT / "debug_apply.py"),
                "--keep-open" if it.get("wait_for_you") else "--close-on-fail", str(tid)]
        before = _tracker_status(tid)
        with open(log, "a", encoding="utf-8", buffering=1) as fh:
            proc = subprocess.Popen(args, cwd=str(ROOT), stdout=fh, stderr=subprocess.STDOUT, env=env)
            (ACTIVE_DIR / f"{proc.pid}.json").write_text(json.dumps(
                {"kind": "retry", "pid": proc.pid, "tracker_id": tid, "log": str(log), "started_at": _now(),
                 "wait_for_you": bool(it.get("wait_for_you")), "queued": True}), encoding="utf-8")
            _update(it["qid"], status="running", started_at=_now(), pid=proc.pid, log=str(log))
            print(f"[{_now()}] #{tid}: started pid {proc.pid}", flush=True)
            code = proc.wait()
        (ACTIVE_DIR / f"{proc.pid}.json").unlink(missing_ok=True)
        after = _tracker_status(tid)
        if after.lower().startswith("applied"):
            status, result = "applied", after
        elif code not in (0, 2):  # 2 = ran fine but didn't apply (debug_apply.py)
            status, result = "failed", f"The agent crashed (exit code {code}); see the log."
        else:
            status, result = "incomplete", after or "No change"
        _update(it["qid"], status=status, ended_at=_now(), result=result)
        print(f"[{_now()}] #{tid}: {status} — {result[:120]}", flush=True)
    print(f"[{_now()}] queue empty, worker exiting", flush=True)


WORKER_PID_FILE = RUNS_DIR / ".queue_worker.pid"


def _claim_worker() -> bool:
    """Only one worker at a time (two quick Retry clicks could start two)."""
    for _ in range(2):
        try:
            fd = os.open(str(WORKER_PID_FILE), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, str(os.getpid()).encode())
            os.close(fd)
            return True
        except FileExistsError:
            try:
                other = int(WORKER_PID_FILE.read_text().strip() or 0)
            except Exception:
                other = 0
            if other and other != os.getpid() and pid_alive(other):
                return False
            WORKER_PID_FILE.unlink(missing_ok=True)  # stale
    return False


if __name__ == "__main__":
    try:
        if _claim_worker():
            try:
                worker()
            finally:
                WORKER_PID_FILE.unlink(missing_ok=True)
        else:
            print(f"[{_now()}] another queue worker is running; exiting", flush=True)
    finally:
        (ACTIVE_DIR / f"{os.getpid()}.json").unlink(missing_ok=True)
