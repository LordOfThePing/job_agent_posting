"""Streamlit UI for the job-apply agent.

Personal tool: a shell around `run.py` that gives the user a visible dashboard
instead of raw stdout. Lets you kick off a dry or live run, watch the log
stream live, toggle role profiles + daily cap without editing config.json
by hand, and see the latest applications in the tracker.

Main area:
 - Stats of the current run (applied / skipped / total / mode / elapsed)
 - Two side-by-side scrollable boxes (fixed height): log on the left,
   per-posting status table (Company / Role / %Fit / Decision) on the right.
 - Only the log+table fragment auto-refreshes while a run is in flight — the
   outer page does not rerun, so sidebar config edits + scroll position stick.
 - History tab lists past runs from `runs/<timestamp>.jsonl`; selecting one
   renders the same stats + table + full log text for that past run.

Launch:
    streamlit run streamlit_app.py
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from datetime import date, datetime
from pathlib import Path

import pandas as pd
import streamlit as st

ROOT = Path(__file__).parent
CONFIG_PATH = ROOT / "config.json"
TRACKER_PATH = ROOT / "job_tracker.json"
LOG_PATH = ROOT / "run.log"
RUNS_DIR = ROOT / "runs"


def _log_path_for_run(run_file: Path) -> Path:
    """Sibling .log file next to a `runs/<slug>.jsonl`."""
    return run_file.with_suffix(".log")

st.set_page_config(page_title="Job Agent", layout="wide", page_icon=None)


def _load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def _save_config(cfg: dict) -> None:
    CONFIG_PATH.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")


def _load_tracker() -> list[dict]:
    if not TRACKER_PATH.exists():
        return []
    try:
        return json.loads(TRACKER_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []


def _read_log(path: Path, max_chars: int = 200_000) -> str:
    if not path.exists():
        return ""
    try:
        data = path.read_text(encoding="utf-8", errors="ignore")
    except Exception:
        return ""
    return data[-max_chars:]


def _read_run_events(path: Path) -> list[dict]:
    if not path.exists():
        return []
    events: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except Exception:
                continue
    except Exception:
        return []
    return events


def _run_summary(events: list[dict]) -> dict:
    """Collapse an events list into a UI-ready summary."""
    meta: dict = {}
    end: dict = {}
    decisions: list[dict] = []
    apply_results: dict[str, dict] = {}
    for e in events:
        t = e.get("type")
        if t == "meta":
            meta = e
        elif t == "end":
            end = e
        elif t == "decision":
            decisions.append(e)
        elif t == "apply_result":
            apply_results[str(e.get("pid"))] = e
    for d in decisions:
        ar = apply_results.get(str(d.get("pid")))
        if ar:
            d["applied_status"] = ar.get("status")
            d["apply_artifacts"] = ar
    applied = sum(1 for d in decisions if d.get("decision") == "APPLY")
    skipped = sum(1 for d in decisions if d.get("decision") == "SKIP")
    incompletes = [
        d for d in decisions
        if d.get("apply_artifacts")
        and str(d["apply_artifacts"].get("status", "")).lower().startswith("incomplete")
    ]
    return {
        "meta": meta,
        "end": end,
        "decisions": decisions,
        "applied": applied,
        "skipped": skipped,
        "total": len(decisions),
        "incompletes": incompletes,
    }


def _list_run_files() -> list[Path]:
    if not RUNS_DIR.exists():
        return []
    return sorted(RUNS_DIR.glob("*.jsonl"), reverse=True)


def _start_run(
    live: bool, filter_query: str | None, retry_incompletes: bool = False,
) -> tuple[subprocess.Popen, str]:
    """Spawn run.py. Returns (process, run_slug).

    Both this UI and run.py agree on the slug via env JOB_AGENT_RUN_SLUG, so
    the per-run jsonl + .log live side by side in `runs/` and the UI can
    track a single run even if another process touched `run.log`.
    """
    run_slug = datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    per_run_log = RUNS_DIR / f"{run_slug}.log"

    args = [sys.executable, "-u", str(ROOT / "run.py")]
    if retry_incompletes:
        args.append("--retry-incompletes")
    elif live:
        args.append("--live")
    if filter_query:
        args.append(filter_query)

    header = (
        f"=== run started at {time.strftime('%Y-%m-%d %H:%M:%S')} "
        f"(live={live}, filter={filter_query!r}, slug={run_slug}) ===\n"
    )
    LOG_PATH.write_text(header, encoding="utf-8")
    per_run_log.write_text(header, encoding="utf-8")

    # We route the child's stdout into per_run_log and leave a small
    # tail-mirror thread writing to run.log for backward-compat in the UI.
    # Simpler: write to per_run_log directly; the current-run tab reads
    # from there instead of run.log.
    log_fh = open(per_run_log, "a", encoding="utf-8", buffering=1)
    child_env = os.environ.copy()
    child_env["PYTHONIOENCODING"] = "utf-8"
    child_env["PYTHONUTF8"] = "1"
    child_env["JOB_AGENT_RUN_SLUG"] = run_slug
    popen_kwargs: dict = {
        "cwd": str(ROOT),
        "stdout": log_fh,
        "stderr": subprocess.STDOUT,
        "env": child_env,
        "shell": False,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(args, **popen_kwargs)
    return proc, run_slug


def _stop_run(proc: subprocess.Popen) -> None:
    try:
        if os.name == "nt":
            proc.send_signal(signal.CTRL_BREAK_EVENT)  # type: ignore[attr-defined]
    except Exception:
        pass
    try:
        proc.terminate()
    except Exception:
        pass


def _current_run_file() -> Path | None:
    """Newest run file — assumed current while the subprocess is alive."""
    files = _list_run_files()
    return files[0] if files else None


def _format_elapsed(started_iso: str, ended_iso: str | None) -> str:
    try:
        started = datetime.fromisoformat(started_iso)
    except Exception:
        return "-"
    end = datetime.fromisoformat(ended_iso) if ended_iso else datetime.now()
    delta = end - started
    secs = int(delta.total_seconds())
    if secs < 60:
        return f"{secs}s"
    return f"{secs // 60}m {secs % 60}s"


def _decisions_df(decisions: list[dict]) -> pd.DataFrame:
    cols = ["Company", "Role", "Profile", "%Fit", "Decision", "Reason", "Link"]
    if not decisions:
        return pd.DataFrame(columns=cols)
    return pd.DataFrame([
        {
            "Company": d.get("company") or "-",
            "Role": d.get("role") or "-",
            "Profile": d.get("role_profile") or "-",
            "%Fit": int(d.get("fit_pct") or 0),
            "Decision": d.get("decision") or "-",
            "Reason": d.get("applied_status") or d.get("reason") or "",
            "Link": d.get("url") or "",
        }
        for d in decisions
    ])


def _render_stats(summary: dict, running: bool) -> None:
    meta = summary["meta"]
    end = summary["end"]
    mode = (meta.get("mode") or "-").upper()
    started = meta.get("started_at", "")
    ended = end.get("ended_at") if end else None
    elapsed = _format_elapsed(started, ended) if started else "-"
    state = "RUNNING" if running else ("DONE" if end else "IDLE")

    c1, c2, c3, c4, c5, c6, c7 = st.columns(7)
    c1.metric("State", state)
    c2.metric("Mode", mode)
    c3.metric("Applied", summary["applied"])
    c4.metric("Skipped", summary["skipped"])
    c5.metric("Evaluated", summary["total"])
    c6.metric("Incomplete", len(summary.get("incompletes") or []))
    c7.metric("Elapsed", elapsed)


def _render_incompletes(summary: dict, *, key_suffix: str = "") -> None:
    incs = summary.get("incompletes") or []
    if not incs:
        return
    st.subheader(f"Incompletes ({len(incs)}) — diagnostics")
    st.caption("Open each to see the final URL, saved page HTML, screenshot and any traceback. Use these to figure out which form field or vendor rule broke the apply.")
    for i, d in enumerate(incs):
        art = d.get("apply_artifacts") or {}
        header = (
            f"[{d.get('pid', '-')}] {art.get('status', '-')}  ·  "
            f"{d.get('company', '-')} — {d.get('role', '-')}"
        )
        with st.expander(header, expanded=False):
            st.markdown(
                f"- **Posting:** [{d.get('url', '')}]({d.get('url', '')})\n"
                f"- **Final URL:** `{art.get('final_url') or '-'}`\n"
                f"- **Method:** `{art.get('method') or '-'}`\n"
                f"- **Status:** `{art.get('status') or '-'}`"
            )
            html_rel = art.get("html_path")
            if html_rel:
                html_abs = ROOT / html_rel
                if html_abs.exists():
                    try:
                        st.download_button(
                            "Download page HTML",
                            data=html_abs.read_bytes(),
                            file_name=html_abs.name,
                            mime="text/html",
                            key=f"dl_html_{key_suffix}_{i}",
                        )
                    except Exception as e:
                        st.caption(f"html read failed: {e}")
                else:
                    st.caption(f"html path recorded but missing: {html_rel}")
            png_rel = art.get("screenshot_path")
            if png_rel:
                png_abs = ROOT / png_rel
                if png_abs.exists():
                    try:
                        st.image(str(png_abs), caption=png_abs.name, width="stretch")
                    except Exception as e:
                        st.caption(f"screenshot render failed: {e}")
                else:
                    st.caption(f"screenshot path recorded but missing: {png_rel}")
            tb = art.get("traceback")
            if tb:
                st.caption("Traceback")
                st.code(tb, language="text")


def _render_log_and_table(log_text: str, decisions: list[dict], *, key_suffix: str = "") -> None:
    col_log, col_tbl = st.columns([1, 1])
    with col_log:
        st.caption("Log")
        with st.container(height=520, border=True):
            st.code(log_text or "(empty)", language="text")
    with col_tbl:
        st.caption(f"Postings evaluated ({len(decisions)})")
        df = _decisions_df(decisions)
        st.dataframe(
            df,
            width="stretch",
            hide_index=True,
            height=520,
            column_config={
                "%Fit": st.column_config.ProgressColumn(
                    "%Fit", min_value=0, max_value=100, format="%d%%"
                ),
                "Link": st.column_config.LinkColumn(
                    "Link", display_text="open", help="Open the posting in a new tab"
                ),
            },
            key=f"decisions_df{key_suffix}",
        )


# --- Session state init ---
if "proc" not in st.session_state:
    st.session_state.proc = None
if "running_live" not in st.session_state:
    st.session_state.running_live = False
if "current_run_file" not in st.session_state:
    st.session_state.current_run_file = None

cfg = _load_config()
tracker = _load_tracker()
today = date.today().isoformat()
today_entries = [t for t in tracker if t.get("date") == today]


# --- Sidebar: config editor ---
with st.sidebar:
    st.header("Config")

    new_cap = st.number_input(
        "Daily application cap",
        min_value=1, max_value=200,
        value=int(cfg.get("daily_application_cap", 20)),
    )

    date_filter = st.selectbox(
        "Date-posted filter",
        options=list(cfg.get("date_posted_options", {}).keys()) or ["past_week"],
        index=(list(cfg.get("date_posted_options", {}).keys()).index(
            cfg.get("date_posted_filter", "past_week")
        ) if cfg.get("date_posted_filter") in cfg.get("date_posted_options", {}) else 0),
    )

    st.subheader("Role profiles enabled")
    enabled = dict(cfg.get("role_profiles_enabled", {}))
    for rp in list(enabled.keys()):
        enabled[rp] = st.checkbox(rp, value=bool(enabled[rp]), key=f"rp_{rp}")

    if st.button("Save config", type="primary"):
        cfg["daily_application_cap"] = int(new_cap)
        cfg["date_posted_filter"] = date_filter
        cfg["role_profiles_enabled"] = enabled
        _save_config(cfg)
        st.success("Saved config.json")
        st.rerun()

    st.divider()
    st.caption(f"Tracker: {len(tracker)} total applications logged")
    st.caption(f"Today: {len(today_entries)} new")


# --- Main area ---
st.title("Job Agent")

# Run controls.
proc: subprocess.Popen | None = st.session_state.proc
is_running = proc is not None and proc.poll() is None

col1, col2, col3, col4, col5 = st.columns([2, 2, 2, 2, 2])
with col1:
    filter_q = st.text_input(
        "Filter query (optional)",
        value="",
        help="Run only this search_query entry. Leave blank to run all enabled.",
        disabled=is_running,
    )
with col2:
    dry_clicked = st.button(
        "Start dry run",
        disabled=is_running,
        help="Search + screen + print verdicts. No application submitted.",
    )
with col3:
    live_clicked = st.button(
        "Start LIVE run",
        type="primary",
        disabled=is_running,
        help="Actually submits applications. Respects daily cap.",
    )
with col4:
    retry_clicked = st.button(
        "Retry Incompletes",
        disabled=is_running,
        help="Re-attempt today's Incomplete entries using the saved posting URLs. Skips LinkedIn search + dedupe.",
    )
with col5:
    stop_clicked = st.button("Stop run", disabled=not is_running)

if dry_clicked and not is_running:
    proc_new, slug = _start_run(live=False, filter_query=filter_q or None)
    st.session_state.proc = proc_new
    st.session_state.running_live = False
    st.session_state.current_run_file = RUNS_DIR / f"{slug}.jsonl"
    st.rerun()

if live_clicked and not is_running:
    proc_new, slug = _start_run(live=True, filter_query=filter_q or None)
    st.session_state.proc = proc_new
    st.session_state.running_live = True
    st.session_state.current_run_file = RUNS_DIR / f"{slug}.jsonl"
    st.rerun()

if retry_clicked and not is_running:
    proc_new, slug = _start_run(live=True, filter_query=None, retry_incompletes=True)
    st.session_state.proc = proc_new
    st.session_state.running_live = True
    st.session_state.current_run_file = RUNS_DIR / f"{slug}.jsonl"
    st.rerun()

if stop_clicked and is_running and proc is not None:
    _stop_run(proc)
    st.warning("Stop signal sent. May take a moment to exit cleanly.")

# Status banner.
if is_running:
    mode = "LIVE" if st.session_state.running_live else "DRY"
    st.info(f"Run in progress ({mode}) — PID {proc.pid}")
elif proc is not None:
    code = proc.returncode
    if code == 0:
        st.success("Last run finished cleanly (exit 0)")
    elif code == 2:
        st.error(
            "LinkedIn is not signed in on the Chrome profile. "
            "Switch to the Chrome window that just opened (linkedin.com/login) "
            "and sign in, then start the run again."
        )
    else:
        st.warning(f"Last run exited with code {code}")


# ---------------------------------------------------------------------------
# Incompletes tab helpers.
# ---------------------------------------------------------------------------

SECRETS_PATH = ROOT / "secrets.json"
SECRETS_TEMPLATE = ROOT / "secrets.template.json"


def _load_secrets_dict() -> dict:
    if SECRETS_PATH.exists():
        try:
            return json.loads(SECRETS_PATH.read_text(encoding="utf-8"))
        except Exception:
            return {}
    if SECRETS_TEMPLATE.exists():
        try:
            return json.loads(SECRETS_TEMPLATE.read_text(encoding="utf-8"))
        except Exception:
            return {}
    return {}


def _save_secrets_dict(d: dict) -> None:
    SECRETS_PATH.write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")


def _ats_url_from(entry: dict) -> str:
    import re as _re
    notes = entry.get("notes", "") or ""
    first = notes.split("|", 1)[0].strip()
    m = _re.search(r"https?://\S+", first)
    if m:
        return m.group(0).rstrip(" ,;")
    return entry.get("jd_url", "") or ""


def _classify_status(status: str) -> str:
    s = (status or "").lower()
    if "account_required" in s or "account creation" in s or "account/login" in s or "candidate account" in s:
        return "account_required"
    if "govt_id_required" in s or "dni" in s or " cuil" in s or " cuit" in s:
        return "govt_id_required"
    if "posting_closed" in s or "no longer available" in s or "posting_lost" in s:
        return "posting_closed"
    if "excluded_company" in s:
        return "posting_closed"
    if "email_verification_pending" in s:
        return "partial_resume"
    if "submit_disabled" in s or "form_invalid" in s:
        return "submit_disabled"
    if "email_verification" in s or "verification_pending" in s or "partial" in s:
        return "partial_resume"
    if "no_submit_button" in s or "no_form" in s or "submit_no_confirmation" in s:
        return "unclassified_tech"
    return "other"


_CATEGORY_LABEL = {
    "govt_id_required": "Government ID required",
    "account_required": "Account required",
    "partial_resume": "Partial — resume where it left off",
    "submit_disabled": "Submit disabled (form invalid)",
    "unclassified_tech": "Unclassified technical failure",
    "posting_closed": "Posting closed",
    "other": "Other",
}

_CATEGORY_HINT = {
    "govt_id_required": (
        "Fill `dni` in secrets.json below and click Retry. The agent will "
        "fill the ID field automatically on the next attempt."
    ),
    "account_required": (
        "Create the account in Chrome at the URL below (use the suggested "
        "email shown in the status line), OR for Workday tenants, set "
        "`password_master` below and let the agent create the account."
    ),
    "partial_resume": (
        "Agent already got part-way. Follow the instruction in the status "
        "line (usually: complete email verification), then click Retry."
    ),
    "submit_disabled": (
        "Agent filled every field it recognized but one required control "
        "(usually a custom autocomplete) stayed empty. Open the URL, fix "
        "it, then click Retry."
    ),
    "unclassified_tech": (
        "Generic handler bailed with a non-actionable error. Open the URL "
        "and apply manually, or dig into the handler logs."
    ),
    "posting_closed": (
        "Posting is no longer available on the ATS. Nothing to do — row "
        "can be archived."
    ),
    "other": "Open the URL and inspect manually.",
}

_CATEGORY_ORDER = [
    "govt_id_required", "account_required", "partial_resume",
    "submit_disabled", "unclassified_tech", "posting_closed", "other",
]


def _spawn_debug_apply(tracker_id: str) -> tuple[subprocess.Popen, Path]:
    """Spawn `python debug_apply.py <id>`. Writes stdout+stderr into a
    per-retry log file under `runs/debug/retry_<id>_<slug>.log` so the UI
    can tail it. Returns (process, log_path)."""
    RUNS_DIR.mkdir(parents=True, exist_ok=True)
    (RUNS_DIR / "debug").mkdir(parents=True, exist_ok=True)
    slug = datetime.now().strftime("%Y-%m-%dT%H-%M-%S")
    log_path = RUNS_DIR / "debug" / f"retry_{tracker_id}_{slug}.log"
    log_fh = open(log_path, "a", encoding="utf-8", buffering=1)
    child_env = os.environ.copy()
    child_env["PYTHONIOENCODING"] = "utf-8"
    child_env["PYTHONUTF8"] = "1"
    popen_kwargs: dict = {
        "cwd": str(ROOT),
        "stdout": log_fh,
        "stderr": subprocess.STDOUT,
        "env": child_env,
        "shell": False,
    }
    if os.name == "nt":
        popen_kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        [sys.executable, "-u", str(ROOT / "debug_apply.py"), str(tracker_id)],
        **popen_kwargs,
    )
    return proc, log_path


def _archive_row(tracker_id: str) -> bool:
    """Flip an Incomplete row to 'Archived - <prior status>'. Removes it
    from the Incompletes tab list but keeps the entry for history. Used
    for posting_closed / excluded_company rows where there's nothing to
    retry and the row is just clutter."""
    try:
        rows = json.loads(TRACKER_PATH.read_text(encoding="utf-8"))
    except Exception:
        return False
    stamp = datetime.now().isoformat(timespec="seconds")
    for r in rows:
        if str(r.get("id")) == str(tracker_id):
            prior = r.get("status", "")
            r["status"] = f"Archived - {prior}"
            r.pop("last_step_url", None)
            existing = r.get("notes", "") or ""
            tag = f"archived {stamp}: {prior}"
            r["notes"] = f"{existing} | {tag}" if existing else tag
            TRACKER_PATH.write_text(
                json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8",
            )
            return True
    return False


def _mark_applied(tracker_id: str, note: str) -> bool:
    try:
        rows = json.loads(TRACKER_PATH.read_text(encoding="utf-8"))
    except Exception:
        return False
    found = False
    stamp = datetime.now().isoformat(timespec="seconds")
    for r in rows:
        if str(r.get("id")) == str(tracker_id):
            r["status"] = "Applied"
            existing = r.get("notes", "") or ""
            tag = f"manual mark-applied {stamp}: {note}"
            r["notes"] = f"{existing} | {tag}" if existing else tag
            found = True
            break
    if found:
        TRACKER_PATH.write_text(
            json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8",
        )
    return found


tab_current, tab_history, tab_incompletes, tab_secrets = st.tabs(
    ["Current run", "History", "Incompletes", "Secrets"],
)


with tab_current:
    current_file: Path | None = st.session_state.current_run_file or _current_run_file()

    # Fragment: only this block reruns on the auto-refresh interval, so the
    # rest of the page (sidebar, controls, history tab state, scroll pos on
    # unrelated widgets) stays put.
    refresh_every = 2.0 if is_running else None

    @st.fragment(run_every=refresh_every)
    def _current_run_fragment() -> None:
        if current_file is None or not current_file.exists():
            st.info("No run yet. Click **Start dry run** or **Start LIVE run** above.")
            _render_stats({"meta": {}, "end": {}, "decisions": [], "applied": 0, "skipped": 0, "total": 0}, is_running)
            _render_log_and_table(_read_log(LOG_PATH), [], key_suffix="_cur_empty")
            return
        events = _read_run_events(current_file)
        summary = _run_summary(events)
        st.caption(f"Run file: `runs/{current_file.name}`")
        _render_stats(summary, is_running)
        log_text = _read_log(_log_path_for_run(current_file)) or _read_log(LOG_PATH)
        _render_log_and_table(log_text, summary["decisions"], key_suffix="_cur")
        _render_incompletes(summary, key_suffix="cur")

    _current_run_fragment()


with tab_history:
    files = _list_run_files()
    if not files:
        st.info("No past runs yet. Runs are saved to `runs/<timestamp>.jsonl` when you click Start.")
    else:
        def _label(p: Path) -> str:
            ev = _read_run_events(p)
            s = _run_summary(ev)
            meta = s["meta"]
            mode = (meta.get("mode") or "?").upper()
            ended = s["end"].get("ended_at") if s["end"] else None
            state = "done" if ended else "incomplete"
            return (f"{p.stem}  ·  {mode}  ·  applied={s['applied']} "
                    f"skipped={s['skipped']} total={s['total']}  ·  {state}")

        labels = [_label(p) for p in files]
        picked_label = st.selectbox("Pick a past run", labels, index=0)
        picked = files[labels.index(picked_label)]

        events = _read_run_events(picked)
        summary = _run_summary(events)

        meta = summary["meta"]
        end = summary["end"]
        st.caption(
            f"started: {meta.get('started_at', '-')}  ·  "
            f"filter: {meta.get('filter_query') or '(none)'}  ·  "
            f"daily cap: {meta.get('daily_cap', '-')}  ·  "
            f"exit: {end.get('exit_code', '-') if end else '(no end event — run interrupted)'}"
        )
        _render_stats(summary, running=False)
        log_text = _read_log(_log_path_for_run(picked))
        _render_log_and_table(log_text, summary["decisions"], key_suffix=f"_hist_{picked.stem}")
        _render_incompletes(summary, key_suffix=f"hist_{picked.stem}")

        with st.expander("Raw events"):
            st.code(
                "\n".join(json.dumps(e, ensure_ascii=False) for e in events) or "(no events)",
                language="json",
            )


with tab_incompletes:
    all_rows = _load_tracker()
    incompletes = [
        r for r in all_rows
        if (r.get("status") or "").lower().startswith("incomplete")
    ]
    st.subheader(f"Incompletes ({len(incompletes)})")
    st.caption(
        "Grouped by root cause. Edit identity + password in the **Secrets** "
        "tab. Each row has a Retry button (spawns `debug_apply.py`) and a "
        "Mark as Applied button for when you finished it yourself."
    )

    # Running-retry state kept in session so we can tail the log.
    if "retry_procs" not in st.session_state:
        st.session_state.retry_procs = {}  # tid -> (pid, log_path, started_at)

    # Group incompletes.
    buckets: dict[str, list[dict]] = {}
    for r in incompletes:
        buckets.setdefault(_classify_status(r.get("status", "")), []).append(r)

    if not incompletes:
        st.success("No Incompletes. All caught up.")
    else:
        for cat in _CATEGORY_ORDER:
            rows_cat = buckets.get(cat) or []
            if not rows_cat:
                continue
            with st.expander(
                f"{_CATEGORY_LABEL[cat]} ({len(rows_cat)})", expanded=True,
            ):
                st.caption(_CATEGORY_HINT[cat])
                for r in rows_cat:
                    tid = str(r.get("id"))
                    co = r.get("company", "")
                    role = r.get("role", "") or "(no role)"
                    status = (r.get("status") or "").replace("Incomplete - ", "")
                    url = _ats_url_from(r)
                    last_url = (r.get("last_step_url") or "").strip()
                    st.markdown(f"**#{tid} · {co}** — {role}")
                    st.caption(f"status: {status[:260]}")
                    if last_url:
                        st.markdown(
                            f"**Resume at:** [{last_url}]({last_url})  \n"
                            f"_This is where the agent gave up — do the manual step "
                            f"here (sign in / verify email / fill one field), then "
                            f"click Retry. The agent will pick up from this exact page._"
                        )
                    elif url:
                        st.markdown(f"[Open ATS page]({url})")
                    cols = st.columns([1, 1, 1, 2])
                    retry_key = f"retry_{tid}"
                    applied_key = f"applied_{tid}"
                    archive_key = f"archive_{tid}"
                    # Dead buckets (posting_closed / excluded / lost): no
                    # Retry button — there's nothing to retry. Offer an
                    # Archive action instead so the user can remove the row
                    # from the Incompletes list once he's seen it.
                    is_dead = cat in ("posting_closed",)
                    with cols[0]:
                        if is_dead:
                            st.caption("_(no retry — row is terminal)_")
                        elif st.button("Retry", key=retry_key):
                            proc, lp = _spawn_debug_apply(tid)
                            st.session_state.retry_procs[tid] = {
                                "pid": proc.pid,
                                "log": str(lp),
                                "started": datetime.now().isoformat(timespec="seconds"),
                            }
                            st.toast(f"Retry started for #{tid} (log runs/debug/{lp.name})")
                    with cols[1]:
                        if st.button("Mark as Applied", key=applied_key):
                            if _mark_applied(tid, "via Streamlit button"):
                                st.toast(f"#{tid} marked Applied")
                                st.rerun()
                            else:
                                st.error(f"Failed to mark #{tid}")
                    with cols[2]:
                        if st.button("Archive", key=archive_key,
                                     help="Hides this row from the Incompletes list by "
                                          "flipping status to 'Archived'. The row stays "
                                          "in job_tracker.json for history."):
                            if _archive_row(tid):
                                st.toast(f"#{tid} archived")
                                st.rerun()
                            else:
                                st.error(f"Failed to archive #{tid}")
                    with cols[3]:
                        running_info = st.session_state.retry_procs.get(tid)
                        if running_info:
                            st.caption(
                                f"last retry started {running_info['started']} · "
                                f"log: runs/debug/{Path(running_info['log']).name}"
                            )
                            try:
                                log_text = Path(running_info["log"]).read_text(
                                    encoding="utf-8", errors="replace",
                                )[-2000:]
                                st.code(log_text or "(empty)", language="text")
                            except Exception:
                                st.caption("(log not readable yet)")
                    st.divider()


with tab_secrets:
    st.subheader("Secrets — identity + credentials")
    st.caption(
        "Values the agent writes into ATS forms when a field is required. "
        "Saved to `secrets.json` in the project root (gitignored). "
        "Leave a field empty to skip auto-fill for that field — the row "
        "stays blocked on wizards that require it."
    )
    secrets = _load_secrets_dict()
    GENDER_OPTIONS = [
        "", "Masculino", "Femenino", "No binario", "Prefiero no decirlo",
        "Otro", "No especificado",
    ]

    st.markdown("### Identity")
    c1, c2 = st.columns(2)
    with c1:
        dni_val = st.text_input(
            "DNI (Argentine national ID)",
            value=secrets.get("dni", "") or "",
            help="Required on HiringRoom / Indeed screeners that gate on "
                 "N° de documento.",
            key="secrets_dni",
        )
        cuil_val = st.text_input(
            "CUIL (optional)",
            value=secrets.get("cuil", "") or "",
            key="secrets_cuil",
        )
        cuit_val = st.text_input(
            "CUIT (optional)",
            value=secrets.get("cuit", "") or "",
            key="secrets_cuit",
        )
        passport_val = st.text_input(
            "Passport number (optional)",
            value=secrets.get("passport_number", "") or "",
            key="secrets_passport",
        )
    with c2:
        nationality_val = st.text_input(
            "Nationality",
            value=secrets.get("nationality", "Argentina") or "Argentina",
            help="Used by LATAM wizards with a 'Nacionalidad' select.",
            key="secrets_nationality",
        )
        doc_type_val = st.text_input(
            "Document type",
            value=secrets.get("document_type", "DNI") or "DNI",
            help="Usually DNI. Overridable for Pasaporte / LC / LE.",
            key="secrets_doctype",
        )
        current_gender = secrets.get("gender", "") or ""
        if current_gender not in GENDER_OPTIONS:
            GENDER_OPTIONS.append(current_gender)
        gender_val = st.selectbox(
            "Gender (Género)",
            options=GENDER_OPTIONS,
            index=GENDER_OPTIONS.index(current_gender),
            help="Required on HiringRoom step 2 (dropdown). Empty = skip.",
            key="secrets_gender",
        )
        # Date of birth as a real date picker. Accepts empty state when
        # the row has never been set; Streamlit returns a date object
        # otherwise so we serialize to YYYY-MM-DD on save.
        from datetime import date as _date
        dob_str = (secrets.get("date_of_birth", "") or "").strip()
        dob_default: _date | None = None
        if dob_str:
            try:
                dob_default = _date.fromisoformat(dob_str)
            except Exception:
                dob_default = None
        dob_picker = st.date_input(
            "Date of birth",
            value=dob_default,
            min_value=_date(1940, 1, 1),
            max_value=_date.today(),
            format="YYYY-MM-DD",
            help="Required on HiringRoom step 2. Clear to disable auto-fill.",
            key="secrets_dob_picker",
        )

    st.markdown("### Credentials")
    pwd_val = st.text_input(
        "password_master",
        value=secrets.get("password_master", "") or "",
        type="password",
        help="Used to derive per-vendor passwords for Workday / Avature / "
             "iCIMS account creation. Any string; keep it stable so re-runs "
             "against the same tenant hit the same account.",
        key="secrets_master",
    )

    if st.button("Save secrets.json", key="save_secrets_btn", type="primary"):
        new_secrets = {
            "dni": dni_val.strip(),
            "cuil": cuil_val.strip(),
            "cuit": cuit_val.strip(),
            "passport_number": passport_val.strip(),
            "password_master": pwd_val.strip(),
            "gender": gender_val.strip() if isinstance(gender_val, str) else "",
            "date_of_birth": dob_picker.isoformat() if dob_picker else "",
            "nationality": nationality_val.strip() or "Argentina",
            "document_type": doc_type_val.strip() or "DNI",
            "password_vendor_overrides": secrets.get(
                "password_vendor_overrides", {}
            ) or {},
        }
        try:
            _save_secrets_dict(new_secrets)
            st.success("Saved. Next Retry will use these values.")
        except Exception as e:
            st.error(f"Save failed: {e}")

    with st.expander("account_credentials.json — auto-created accounts", expanded=False):
        cred_path = ROOT / "account_credentials.json"
        if cred_path.exists():
            try:
                rows = json.loads(cred_path.read_text(encoding="utf-8")) or []
                if rows:
                    df_creds = pd.DataFrame([{
                        "Vendor": r.get("vendor", ""),
                        "Email": r.get("email", ""),
                        "Created": r.get("created_at", ""),
                        "Posting URL": r.get("posting_url", ""),
                        "Notes": r.get("notes", ""),
                    } for r in rows])
                    st.dataframe(df_creds, hide_index=True, width="stretch")
                    st.caption(
                        "Passwords are saved to disk but hidden here. Open "
                        "`account_credentials.json` to copy them."
                    )
                else:
                    st.caption("No accounts created yet.")
            except Exception as e:
                st.error(f"Could not read account_credentials.json: {e}")
        else:
            st.caption(
                "No accounts created yet. Fill `password_master` above and "
                "click Retry on a Workday / Avature / iCIMS row — the agent "
                "will create an account and record it here."
            )


# Today's applications.
st.subheader(f"Applications logged today ({today})")
if today_entries:
    df_today = pd.DataFrame([{
        "ID": str(t.get("id", "")),
        "Company": t.get("company") or "",
        "Role": t.get("role") or "",
        "Profile": t.get("role_profile") or "",
        "Status": t.get("status") or "",
        "Via": t.get("applied_via") or "",
        "JD": t.get("jd_url") or "",
    } for t in today_entries])
    st.dataframe(df_today, width="stretch", hide_index=True)
else:
    st.caption("No applications logged yet today.")

# Recent history (last 20).
with st.expander(f"Last 20 applications (of {len(tracker)} total)"):
    recent = list(reversed(tracker[-20:]))
    if recent:
        df_recent = pd.DataFrame([{
            "ID": str(t.get("id", "")),
            "Date": t.get("date") or "",
            "Company": t.get("company") or "",
            "Role": t.get("role") or "",
            "Profile": t.get("role_profile") or "",
            "Status": t.get("status") or "",
            "Via": t.get("applied_via") or "",
        } for t in recent])
        st.dataframe(df_recent, width="stretch", hide_index=True)
