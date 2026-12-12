"""Shared data + actions for the Streamlit UI (streamlit_app.py + app_pages/).

Pages stay thin scripts; everything that reads files, classifies statuses,
or spawns agent processes lives here so every page agrees on the numbers.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).parent
import paths
CONFIG_PATH = paths.CONFIG
TRACKER_PATH = paths.TRACKER
LEARNINGS_PATH = paths.LEARNINGS
SECRETS_PATH = paths.SECRETS
SECRETS_TEMPLATE = paths.SECRETS_TEMPLATE
CREDS_PATH = paths.CREDENTIALS
LOG_PATH = paths.RUN_LOG
RUNS_DIR = paths.RUNS_DIR
ACTIVE_DIR = RUNS_DIR / ".active"  # one marker per agent process the UI started


# --------------------------------------------------------------------- files

def _mtime(p: Path) -> float:
    try:
        return p.stat().st_mtime
    except OSError:
        return 0.0


@st.cache_data(max_entries=4)
def _read_json(path_str: str, mtime: float):  # mtime busts the cache on change
    try:
        return json.loads(Path(path_str).read_text(encoding="utf-8"))
    except Exception:
        return None


def load_config() -> dict:
    return _read_json(str(CONFIG_PATH), _mtime(CONFIG_PATH)) or {}


def save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def load_tracker() -> list[dict]:
    return _read_json(str(TRACKER_PATH), _mtime(TRACKER_PATH)) or []


def load_learnings() -> dict:
    return _read_json(str(LEARNINGS_PATH), _mtime(LEARNINGS_PATH)) or {}


def load_secrets() -> dict:
    for p in (SECRETS_PATH, SECRETS_TEMPLATE):
        if p.exists():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                return {}
    return {}


def save_secrets(d: dict) -> None:
    SECRETS_PATH.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")


def load_created_accounts() -> list[dict]:
    if not CREDS_PATH.exists():
        return []
    try:
        return json.loads(CREDS_PATH.read_text(encoding="utf-8")) or []
    except Exception:
        return []


def read_text_tail(path: Path, max_chars: int = 200_000) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")[-max_chars:]
    except Exception:
        return ""


# --------------------------------------------------------- status taxonomy

# What the user has to do for a blocked row. Order = display priority.
NEEDS = {
    "password": (":material/key:", "Account password", "Set `password_master` in Settings → Secrets; the agent creates/signs in to the account."),
    "govt_id": (":material/badge:", "DNI / CUIL", "Fill DNI (and CUIL) in Settings → Secrets."),
    "dob": (":material/cake:", "Date of birth", "Fill date of birth in Settings → Secrets."),
    "personal": (":material/home:", "Personal details", "Fill your street address / postal code in Settings → Secrets."),
    "answer": (":material/quiz:", "Answer a question", "Teach the answer on the Learnings page."),
    "verify": (":material/mark_email_read:", "Verify email", "Click the verification link the ATS emailed, then Retry."),
    "captcha": (":material/smart_toy:", "Solve a CAPTCHA", "Open the page, solve the CAPTCHA and submit yourself."),
    "manual": (":material/open_in_new:", "Finish by hand", "Unsupported site or partial flow: open the URL and finish manually."),
    "site": (":material/cloud_off:", "Site is down", "The company's site is broken (e.g. expired certificate); wait and Retry later."),
    "agent": (":material/build:", "Agent issue", "The agent failed for a technical reason; Retry or check the screenshot."),
    "none": (":material/block:", "Nothing to do", "Posting closed or already applied — archive it."),
}


def outcome_of(status: str) -> str:
    s = (status or "").lower()
    if s.startswith("applied"):
        return "Applied"
    if s.startswith("archived"):
        return "Archived"
    if s.startswith("incomplete"):
        return "Incomplete"
    return "Other"


def need_of(status: str) -> str:
    s = (status or "").lower()
    if not s.startswith("incomplete"):
        return ""
    if re.search(r"posting_closed|already_applied|excluded_company", s):
        return "none"
    if "email_verification" in s:
        return "verify"
    if re.search(r"password_master|account_required|account_creation|signin_failed", s):
        return "password"
    if re.search(r"govt_id|\bdni\b|cuil", s):
        return "govt_id"
    if "dob_required" in s or "date_of_birth" in s:
        return "dob"
    if "missing_personal_info" in s:
        return "personal"
    if "missing=" in s:
        return "answer"
    if "captcha" in s:
        return "captcha"
    if "document_required" in s:
        return "manual"
    if re.search(r"cert_invalid|certificate|err_cert|site_down", s):
        return "site"
    if re.search(r"oracle_hcm|partial|no_handler|session_expired", s):
        return "manual"
    return "agent"


_VENDOR_NAMES = {
    "workday": "Workday", "icims": "iCIMS", "avature": "Avature", "greenhouse": "Greenhouse",
    "lever": "Lever", "hiringroom": "HiringRoom", "teamtailor": "Teamtailor", "indeed": "Indeed",
    "smartrecruiters": "SmartRecruiters", "oracle_hcm": "Oracle HCM", "successfactors": "SuccessFactors",
    "ashby": "Ashby", "breezy": "Breezy", "recruitee": "Recruitee", "bamboohr": "BambooHR",
}


def _secret_set(secrets: dict, *keys: str) -> bool:
    for k in keys:
        v = str(secrets.get(k) or "").strip()
        if v and not v.startswith("<") and "your" not in v.lower() and "xxxx" not in v.lower():
            return True
    return False


def explain(status: str, site: str = "", secrets: dict | None = None) -> tuple[str, str]:
    """Plain-language (what happened, what you need to do) for a tracker status.
    `site` is the ATS host, used when the vendor is unknown."""
    s = status or ""
    low = s.lower()
    outcome = outcome_of(s)
    if outcome == "Applied":
        via = re.sub(r"^applied\s*[-—:]?\s*", "", s, flags=re.I).strip(" ()")
        return (f"Application submitted{f' ({via})' if via else ''}.", "Nothing. Wait for a reply.")
    if outcome == "Archived":
        return ("Archived. The agent won't retry it.", "Nothing.")
    if outcome != "Incomplete":
        return (s or "-", "-")

    secrets = load_secrets() if secrets is None else secrets
    m = re.search(r"external_ats:(\w+)", low)
    vendor = m.group(1) if m else ""
    name = _VENDOR_NAMES.get(vendor) or (site or "The application site")
    hint = ""
    hm = re.search(r"—\s*(.+?)\)?\s*$", s)
    if hm:
        hint = hm.group(1).strip()

    if "cert_invalid" in low or "certificate" in low:
        return (f"{name}'s security certificate has expired, so the agent won't send your details there.",
                "Wait a few days and press Retry. Only apply by hand if your browser shows the site as secure.")
    if "posting_closed" in low:
        return ("The posting is closed and no longer takes applications.", "Nothing. Archive it.")
    if "already_applied" in low:
        return ("LinkedIn says you already applied to this job.", "Nothing. Mark it as applied, or archive it.")
    if "excluded_company" in low:
        return ("This company is on your exclusion list.", "Nothing. Archive it.")
    if "email_verification" in low and "account_required" not in low.split("previously")[0]:
        em = re.search(r"[\w.+-]+@[\w.-]+", s)
        return (f"{name} sent a verification email{f' to {em.group(0)}' if em else ''} before it lets the agent continue.",
                "Open that email, click the verification link, then press Retry.")
    if "signin_failed" in low:
        em = re.search(r"[\w.+-]+@[\w.-]+", s)
        return (f"{name} refused the sign-in{f' for {em.group(0)}' if em else ''}: the saved password doesn't match that account.",
                "Save the right password in Settings → Created accounts (or reset it with “Forgot your password?” on the site), then press Retry.")
    if re.search(r"account_required|password_master|account_creation", low):
        if vendor in ("workday", "icims", "avature"):
            if _secret_set(secrets, "password_master"):
                return (f"{name} needs an account to apply. Your master password is set now.",
                        "Press Retry: the agent will create the account or sign in.")
            return (f"{name} needs an account to apply, and the agent has no master password to create one.",
                    "Set a master password in Settings → Secrets, then press Retry.")
        return (f"{name} only lets you apply after signing up, and the agent can't handle that site's sign-up.",
                "Open the page, sign up and apply yourself, then Mark as applied. Or archive it.")
    if re.search(r"govt_id|\bdni\b|cuil", low):
        if _secret_set(secrets, "dni"):
            return ("The form asks for your DNI/CUIL. Your DNI is set now.", "Press Retry.")
        return ("The form requires your DNI/CUIL, and it isn't in your secrets yet.",
                "Add your DNI (and CUIL) in Settings → Secrets, then press Retry.")
    if "dob_required" in low or "date_of_birth" in low:
        if _secret_set(secrets, "date_of_birth", "dob"):
            return ("The form asks for your date of birth. It's set now.", "Press Retry.")
        return ("The form requires your date of birth, and it isn't in your secrets yet.",
                "Add your date of birth in Settings → Secrets, then press Retry.")
    mp = re.search(r"missing_personal_info=(.+?)(?:\)|$)", s)
    if mp:
        fields = mp.group(1).strip()
        need_addr = re.search(r"address|street|direcci", fields, re.I) and not _secret_set(secrets, "address_line1")
        need_zip = re.search(r"postal|zip", fields, re.I) and not _secret_set(secrets, "postal_code")
        if not need_addr and not need_zip:
            return (f"The form needed {fields}. Those are set in your secrets now.", "Press Retry.")
        return (f"The agent filled the rest of the form, but it needs {fields}, which it doesn't have.",
                "Add your street address and postal code in Settings → Secrets, then press Retry.")
    mm = re.search(r"missing=(.+?)(?:\)|$)", s)
    if mm:
        q = mm.group(1).strip().rstrip("*").strip()
        return (f"The form has a required question the agent couldn't answer: “{q}”.",
                "Teach the answer on the Learnings page, then press Retry.")
    if "captcha" in low:
        return (f"{name} showed a CAPTCHA puzzle. The agent never solves those.",
                "Open the page, solve the puzzle and submit the application yourself, then Mark as applied.")
    if "session_expired" in low:
        return (f"The {name} session expired in the middle of the application.",
                hint[:1].upper() + hint[1:] + "." if hint else "Press Retry.")
    m_doc = re.search(r"document_required\s*[—–-]+\s*(?:upload\s+)?(?:your\s+)?([^)]+)", low)
    if m_doc:
        what = m_doc.group(1).strip()
        return (f"The form requires a document the agent doesn't have: {what}.",
                f"Open the page, attach your {what}, submit, then Mark as applied. "
                "Or add the file to the project and ask Claude to wire it in.")
    if re.search(r"one-time pin|\botp\b|verification code|c[oó]digo de verificaci", low):
        return (f"{name} emails you a one-time PIN before it shows the application form.",
                "Open the page, enter your email, type the PIN from your inbox, fill the form and submit, "
                "then Mark as applied.")
    if "oracle_hcm" in low or "no_handler" in low:
        return (f"{name} isn't supported by the agent yet.", "Apply by hand at the link, then Mark as applied.")
    if "partial" in low:
        return (f"The agent got part of the way through {name} but couldn't finish.",
                "Open the page and finish by hand, then Mark as applied. Or press Retry later.")
    if "no_form" in low:
        return ("The agent opened the page but found no application form (it may be behind a login, or closed).",
                "Open the page. If there's a form, apply by hand and Mark as applied; if the job is gone, archive it.")
    if "submit_no_confirmation" in low:
        return ("The agent pressed Submit, but the site never showed a confirmation.",
                "Open the page to see whether it went through, then Mark as applied or press Retry.")
    if "no_submit_button" in low:
        return ("The agent filled the form but couldn't find the submit button.",
                "Open the page and submit by hand, then Mark as applied.")
    return (f"The agent stopped on a technical problem: {short_status(s)}.",
            "Press Retry. If it fails again, check the screenshot in the attempt history.")


# To-do groups: ordered by what you do next, not by the technical reason.
TODO_GROUPS = {
    "retry": (":material/refresh:", "Ready to retry",
              "The missing info is in place now. Retry and the agent finishes these on its own."),
    "info": (":material/edit_note:", "Give the agent information",
             "The agent needs a value from you (a secret or an answer). Add it, then Retry."),
    "verify": (":material/mark_email_read:", "Verify an email",
               "Click the link the site emailed you, then Retry."),
    "manual": (":material/front_hand:", "Finish it yourself",
               "The agent can't get past these (CAPTCHA, unsupported site, sign-up wall). "
               "Open the page, apply by hand, then Mark as applied."),
    "wait": (":material/hourglass_top:", "Waiting on the site",
             "The company's site is broken right now (e.g. expired security certificate). Retry in a few days."),
    "cleanup": (":material/inventory_2:", "Nothing to do",
                "Closed postings and duplicates. Archive them to clear the list."),
}


def todo_group(need: str, task: str) -> str:
    if not need:
        return ""
    if task.startswith("Press Retry"):
        return "retry"
    if need in ("password", "govt_id", "dob", "personal", "answer") and ("Settings" in task or "Teach" in task):
        return "info"
    if need == "verify":
        return "verify"
    if need == "none":
        return "cleanup"
    if need == "site":
        return "wait"
    return "manual"


def attempts_for(company: str, urls: list[str]) -> list[dict]:
    """Learning-store attempts that belong to one tracker row (newest first).
    Matched by URL, or by company name when the URL changed between attempts."""
    want_urls = {u for u in urls if u}
    comp = (company or "").strip().lower()
    out = [e for e in load_learnings().get("events", [])
           if (e.get("url") or "") in want_urls
           or (comp and (e.get("company") or "").strip().lower() == comp)]
    return sorted(out, key=lambda e: e.get("ts", ""), reverse=True)


def short_status(status: str) -> str:
    s = re.sub(r"^incomplete\s*-\s*", "", status or "", flags=re.I)
    s = re.sub(r"\s*—.*?\)", ")", s)  # drop long hints after an em dash
    return s[:90]


def ats_url(entry: dict) -> str:
    last = (entry.get("last_step_url") or "").strip()
    if last:
        return last
    first = (entry.get("notes") or "").split("|", 1)[0]
    m = re.search(r"https?://\S+", first)
    return m.group(0).rstrip(" ,;") if m else (entry.get("jd_url") or "")


def host_of(url: str) -> str:
    m = re.match(r"https?://([^/]+)", url or "")
    h = (m.group(1) if m else "").lower()
    return h[4:] if h.startswith("www.") else h


def tracker_df() -> pd.DataFrame:
    rows = load_tracker()
    cols = ["id", "date", "company", "role", "role_profile", "search_query", "status",
            "outcome", "need", "short", "what", "task", "todo", "applied_via", "jd_url", "ats_url", "host", "notes", "last_step_url"]
    if not rows:
        return pd.DataFrame(columns=cols)
    df = pd.DataFrame(rows)
    for c in ("role_profile", "search_query", "applied_via", "notes", "last_step_url", "jd_url"):
        if c not in df:
            df[c] = ""
    df["id"] = df["id"].astype(str)  # mixed int/str ids break Arrow conversion
    df["status"] = df["status"].fillna("").astype(str)
    df["outcome"] = df["status"].map(outcome_of)
    df["need"] = df["status"].map(need_of)
    df["short"] = df["status"].map(short_status)
    df["ats_url"] = [ats_url(r) for r in rows]
    df["host"] = df["ats_url"].map(host_of)
    secrets = load_secrets()
    pairs = [explain(st_, h, secrets) for st_, h in zip(df["status"], df["host"])]
    df["what"] = [p[0] for p in pairs]
    df["task"] = [p[1] for p in pairs]
    df["todo"] = [todo_group(n, t) for n, t in zip(df["need"], df["task"])]
    df["date"] = pd.to_datetime(df["date"], errors="coerce").dt.date
    df["id_num"] = pd.to_numeric(df["id"], errors="coerce")
    return df.sort_values("id_num", ascending=False)


def daily_counts(df: pd.DataFrame, days: int = 30) -> pd.DataFrame:
    """Rows per day x outcome for the last `days` days (zero-filled)."""
    end = date.today()
    start = end - timedelta(days=days - 1)
    idx = pd.date_range(start, end, freq="D").date
    sub = df[(df["date"] >= start) & df["outcome"].isin(["Applied", "Incomplete"])]
    grid = (sub.groupby(["date", "outcome"]).size().unstack(fill_value=0)
            .reindex(idx, fill_value=0))
    for c in ("Applied", "Incomplete"):
        if c not in grid:
            grid[c] = 0
    out = grid[["Applied", "Incomplete"]].reset_index(names="date")
    return out.melt(id_vars="date", var_name="outcome", value_name="applications")


# ------------------------------------------------------------- run events

def list_run_files() -> list[Path]:
    return sorted(RUNS_DIR.glob("*.jsonl"), reverse=True) if RUNS_DIR.exists() else []


def read_run_events(path: Path) -> list[dict]:
    out: list[dict] = []
    for line in read_text_tail(path, 5_000_000).splitlines():
        line = line.strip()
        if line:
            try:
                out.append(json.loads(line))
            except Exception:
                pass
    return out


def run_summary(events: list[dict]) -> dict:
    meta, end, decisions, results = {}, {}, [], {}
    for e in events:
        t = e.get("type")
        if t == "meta":
            meta = e
        elif t == "end":
            end = e
        elif t == "decision":
            decisions.append(dict(e))
        elif t == "apply_result":
            results[str(e.get("pid"))] = e
    for d in decisions:
        ar = results.get(str(d.get("pid")))
        if ar:
            d["applied_status"] = ar.get("status")
            d["apply_artifacts"] = ar
    applied = sum(1 for d in decisions if str(d.get("applied_status") or "").startswith("Applied"))
    incompletes = [d for d in decisions if str(d.get("applied_status") or "").lower().startswith("incomplete")]
    return {
        "meta": meta, "end": end, "decisions": decisions,
        "applied": applied,
        "skipped": sum(1 for d in decisions if d.get("decision") == "SKIP"),
        "total": len(decisions), "incompletes": incompletes,
    }


def decisions_df(decisions: list[dict]) -> pd.DataFrame:
    return pd.DataFrame([{
        "Company": d.get("company") or "-",
        "Role": d.get("role") or "-",
        "Profile": d.get("role_profile") or "-",
        "Fit": int(d.get("fit_pct") or 0),
        "Decision": d.get("decision") or "-",
        "Result": short_status(d.get("applied_status") or "") or (d.get("reason") or ""),
        "Link": d.get("url") or "",
    } for d in decisions], columns=["Company", "Role", "Profile", "Fit", "Decision", "Result", "Link"])


def format_elapsed(started_iso: str, ended_iso: str | None) -> str:
    try:
        started = datetime.fromisoformat(started_iso)
        end = datetime.fromisoformat(ended_iso) if ended_iso else datetime.now()
    except Exception:
        return "-"
    secs = int((end - started).total_seconds())
    return f"{secs}s" if secs < 60 else f"{secs // 60}m {secs % 60}s"


# ------------------------------------------------------- process control

def _child_env(extra: dict | None = None) -> dict:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env.update(extra or {})
    return env


def start_run(mode: str, filter_query: str | None = None) -> tuple[subprocess.Popen, Path]:
    """mode: dry | live | retry. Returns (process, run jsonl path)."""
    slug = datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    log = RUNS_DIR / f"{slug}.log"
    args = [sys.executable, "-u", str(ROOT / "run.py")]
    if mode == "retry":
        args.append("--retry-incompletes")
    elif mode == "live":
        args.append("--live")
    if filter_query and mode != "retry":
        args.append(filter_query)
    header = f"=== run started at {time.strftime('%Y-%m-%d %H:%M:%S')} (mode={mode}, filter={filter_query!r}, slug={slug}) ===\n"
    log.write_text(header, encoding="utf-8")
    LOG_PATH.write_text(header, encoding="utf-8")
    fh = open(log, "a", encoding="utf-8", buffering=1)
    # CREATE_NEW_PROCESS_GROUP so CTRL_BREAK_EVENT on Stop stays scoped to the
    # child; without it, the signal propagates to the Streamlit parent and
    # kills the whole app.
    popen_kwargs: dict = dict(cwd=str(ROOT), stdout=fh, stderr=subprocess.STDOUT,
                              env=_child_env({"JOB_AGENT_RUN_SLUG": slug}))
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(args, **popen_kwargs)
    run_file = RUNS_DIR / f"{slug}.jsonl"
    _write_marker(proc.pid, kind="run", mode=mode, run_file=str(run_file), log=str(log))
    return proc, run_file


def stop_process(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            proc.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
    except Exception:
        pass
    try:
        proc.terminate()
    except Exception:
        pass


def spawn_debug_apply(tracker_id: str, wait_for_you: bool = False) -> tuple[subprocess.Popen, Path]:
    """Retry one row in the background. wait_for_you=True: when the agent hits
    a step only the user can do (emailed PIN, CAPTCHA) it focuses that Chrome tab
    and waits for him instead of giving up (see human_wait.py)."""
    (RUNS_DIR / "debug").mkdir(parents=True, exist_ok=True)
    slug = datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    log = RUNS_DIR / "debug" / f"retry_{tracker_id}_{slug}.log"
    fh = open(log, "a", encoding="utf-8", buffering=1)
    env = _child_env()
    env["JOB_AGENT_TRACKER_ID"] = str(tracker_id)
    if wait_for_you:
        env["JOB_AGENT_WAIT_FOR_HUMAN"] = "1"
    popen_kwargs: dict = dict(cwd=str(ROOT), stdout=fh, stderr=subprocess.STDOUT, env=env)
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        [sys.executable, "-u", str(ROOT / "debug_apply.py"),
         "--keep-open" if wait_for_you else "--close-on-fail", str(tracker_id)],
        **popen_kwargs)
    _write_marker(proc.pid, kind="retry", tracker_id=str(tracker_id), log=str(log),
                  wait_for_you=wait_for_you)
    return proc, log


def enqueue_retries(ids: list[str], wait_for_you: bool = False) -> list[str]:
    """Queue retries; they run one at a time (shared Chrome). Returns the ids
    actually added (rows already queued or running are skipped)."""
    import retry_queue as Q
    names = {}
    try:
        df = tracker_df()
        names = {str(r["id"]): str(r["company"]) for _, r in df[df["id"].astype(str).isin([str(i) for i in ids])].iterrows()}
    except Exception:
        pass
    return Q.enqueue([{"tracker_id": str(t), "company": names.get(str(t), "")} for t in ids], wait_for_you)


def queue_items() -> list[dict]:
    import retry_queue as Q
    return Q.items()


def latest_retry_log(tracker_id: str) -> str | None:
    """Log of the newest queued/running/finished retry of this row."""
    for it in reversed(queue_items()):
        if str(it.get("tracker_id")) == str(tracker_id) and it.get("log"):
            return it["log"]
    return None


def waiting_for_you() -> list[dict]:
    """Agent processes paused for the user (PIN, CAPTCHA). Stale markers removed."""
    import human_wait
    out = []
    for w in human_wait.waiting():
        if pid_alive(int(w.get("pid", 0))):
            out.append(w)
        else:
            (human_wait.WAIT_DIR / f"{w.get('pid')}.json").unlink(missing_ok=True)
    return out


# ------------------------------------------------- active-process markers
# Markers live on disk so the "agent is running" banner survives a browser
# refresh, a second tab, or a Streamlit restart (session_state does not).

def _write_marker(pid: int, **info) -> None:
    ACTIVE_DIR.mkdir(parents=True, exist_ok=True)
    info.update(pid=pid, started_at=datetime.now().isoformat(timespec="seconds"))
    (ACTIVE_DIR / f"{pid}.json").write_text(json.dumps(info), encoding="utf-8")


def pid_alive(pid: int) -> bool:
    if os.name == "nt":
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        code = ctypes.c_ulong()
        ok = k32.GetExitCodeProcess(h, ctypes.byref(code))
        k32.CloseHandle(h)
        return bool(ok) and code.value == 259  # STILL_ACTIVE
    try:
        os.kill(int(pid), 0)  # signal 0 = existence check (POSIX only; on Windows it would kill)
        return True
    except OSError:
        return False


def active_processes() -> list[dict]:
    """Agent processes (runs and retries) that are still alive. Dead markers are removed."""
    out: list[dict] = []
    if not ACTIVE_DIR.exists():
        return out
    for f in ACTIVE_DIR.glob("*.json"):
        try:
            info = json.loads(f.read_text(encoding="utf-8"))
            started = datetime.fromisoformat(info["started_at"])
        except Exception:
            f.unlink(missing_ok=True)
            continue
        # >24h old means the PID was most likely reused by an unrelated process.
        if datetime.now() - started > timedelta(hours=24) or not pid_alive(info["pid"]):
            f.unlink(missing_ok=True)
            continue
        out.append(info)
    return sorted(out, key=lambda i: i["started_at"])


def active_run() -> dict | None:
    runs = [p for p in active_processes() if p.get("kind") == "run"]
    return runs[-1] if runs else None


def stop_pid(pid: int) -> None:
    try:
        os.kill(int(pid), signal.SIGTERM)  # TerminateProcess on Windows
    except Exception:
        pass


def run_state() -> dict:
    """Shared across pages: the main agent run, whether this session started it or not."""
    ss = st.session_state
    ss.setdefault("proc", None)
    ss.setdefault("run_mode", None)
    ss.setdefault("current_run_file", None)
    ss.setdefault("retry_procs", {})
    proc = ss.proc
    if proc is not None and proc.poll() is None:
        return {"proc": proc, "pid": proc.pid, "running": True, "mode": ss.run_mode,
                "run_file": ss.current_run_file}
    act = active_run()  # started from another tab, or before a page refresh
    if act:
        return {"proc": None, "pid": act["pid"], "running": True, "mode": act.get("mode"),
                "run_file": act.get("run_file")}
    return {"proc": proc, "pid": None, "running": False, "mode": ss.run_mode,
            "run_file": ss.current_run_file}


def stop_run(state: dict) -> None:
    if state.get("proc") is not None:
        stop_process(state["proc"])
    elif state.get("pid"):
        stop_pid(state["pid"])


# --------------------------------------------------------- tracker edits

_UNDO_FIELDS = ("status", "last_step_url", "notes")


def _edit_row(tracker_id: str, fn, action: str = "") -> bool:
    """Apply fn to one tracker row. With `action`, the fields it may change are
    snapshotted first so undo_row() can put them back."""
    try:
        rows = json.loads(TRACKER_PATH.read_text(encoding="utf-8"))
    except Exception:
        return False
    for r in rows:
        if str(r.get("id")) == str(tracker_id):
            if action:
                snap = {k: r.get(k) for k in _UNDO_FIELDS}
                snap["_action"], snap["_at"] = action, datetime.now().isoformat(timespec="seconds")
                r["undo"] = ((r.get("undo") or []) + [snap])[-5:]
            fn(r)
            TRACKER_PATH.write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")
            return True
    return False


def _append_note(r: dict, tag: str) -> None:
    r["notes"] = f"{r.get('notes') or ''} | {tag}".strip(" |")


def mark_applied(tracker_id: str) -> bool:
    stamp = datetime.now().isoformat(timespec="seconds")

    def fn(r):
        _append_note(r, f"manual mark-applied {stamp} (was: {r.get('status', '')})")
        r["status"] = "Applied"
        r.pop("last_step_url", None)
    return _edit_row(tracker_id, fn, action="Mark as applied")


def archive_row(tracker_id: str) -> bool:
    stamp = datetime.now().isoformat(timespec="seconds")

    def fn(r):
        _append_note(r, f"archived {stamp}")
        r["status"] = f"Archived - {r.get('status', '')}"
        r.pop("last_step_url", None)
    return _edit_row(tracker_id, fn, action="Archive")


def tracker_row(tracker_id: str) -> dict | None:
    try:
        for r in json.loads(TRACKER_PATH.read_text(encoding="utf-8")):
            if str(r.get("id")) == str(tracker_id):
                return r
    except Exception:
        pass
    return None


def last_undo(entry: dict) -> dict | None:
    u = entry.get("undo") or []
    return u[-1] if u else None


def undo_row(tracker_id: str) -> str:
    """Restore the row to how it was before its last app action.
    Returns the action undone ('' when there was nothing to undo)."""
    done = {"a": ""}

    def fn(r):
        stack = r.get("undo") or []
        if not stack:
            return
        snap = stack.pop()
        for k in _UNDO_FIELDS:
            if snap.get(k) is None:
                r.pop(k, None)
            else:
                r[k] = snap[k]
        r["undo"] = stack
        if not stack:
            r.pop("undo", None)
        done["a"] = snap.get("_action", "change")
    _edit_row(tracker_id, fn)
    return done["a"]
