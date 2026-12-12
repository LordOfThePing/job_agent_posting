"""Debug driver: retry one tracker entry directly against its ATS URL.

Skips LinkedIn entirely. Loads the tracker row by id, pulls the ATS URL
out of the first line of `notes`, navigates the attached Chrome page to
that URL, and calls the matching vendor flow. On failure, dumps HTML +
screenshot of the ATS page (not the LinkedIn tab, which is what run.py's
retry mode captures by mistake) and leaves the page open for inspection.

Usage:
    python debug_apply.py <tracker_id>              # single entry
    python debug_apply.py <id1> <id2> ...           # multiple
    python debug_apply.py --keep-open <tracker_id>  # don't close new tab
"""

from __future__ import annotations

import json
import os
import re
import sys
import traceback
from datetime import datetime
from pathlib import Path

import paths
import llm

from apply import (
    apply_ashby, apply_avature, apply_bamboohr, apply_breezy, apply_generic,
    apply_greenhouse, apply_hiringroom, apply_icims, apply_indeed, apply_lever,
    apply_recruitee, apply_smartrecruiters, apply_teamtailor, _detect_ats, VENDOR_FLOWS,
)
from browser import browser
from tracker import resume_for, update_application_status
import learnings

paths.load_env()

ROOT = Path(__file__).parent
TRACKER = paths.TRACKER
DEBUG_DIR = paths.RUNS_DIR / "debug"

# One registry for every entry point (run.py, debug_apply.py, the app).
_VENDOR_FLOWS = dict(VENDOR_FLOWS)


def _load_entry(tid: int) -> dict:
    rows = json.loads(TRACKER.read_text(encoding="utf-8"))
    for r in rows:
        if str(r.get("id")) == str(tid):
            return r
    raise SystemExit(f"tracker id {tid} not found")


def _ats_url_from_notes(notes: str) -> str:
    if not notes:
        return ""
    # First line of notes is the ATS URL; subsequent lines are retry history.
    first = notes.split("|", 1)[0].strip()
    m = re.search(r"https?://\S+", first)
    return m.group(0).rstrip(" ,;") if m else ""


def _resolve_url(entry: dict) -> str:
    """Pick the URL to navigate to on retry.

    Priority:
      1. `last_step_url` — set by the previous bail; this is where the
         agent gave up (e.g., post-login landing page, step 3 of a wizard).
         Resuming here skips redoing manual steps the user just did.
      2. First URL inside `notes` — the original ATS URL recorded when the
         row was first created.
      3. `jd_url` — the LinkedIn/Indeed posting URL, which for a few
         vendors (Ciklum/Oracle HCM, HiringRoom, Workday) is already the
         ATS URL.
    """
    last = (entry.get("last_step_url") or "").strip()
    if last:
        return last
    u = _ats_url_from_notes(entry.get("notes", "") or "")
    if u:
        return u
    return entry.get("jd_url", "") or ""


def _capture(page, tid: int, suffix: str) -> dict:
    DEBUG_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%H%M%S")
    base = DEBUG_DIR / f"{tid}_{stamp}_{suffix}"
    out = {"final_url": None, "html": None, "png": None}
    try:
        out["final_url"] = page.url
    except Exception:
        pass
    try:
        (base.with_suffix(".html")).write_text(page.content(), encoding="utf-8", errors="replace")
        out["html"] = str(base.with_suffix(".html").relative_to(paths.DATA_DIR)).replace("\\", "/")
    except Exception as e:
        print(f"  capture html failed: {e}")
    try:
        page.screenshot(path=str(base.with_suffix(".png")), full_page=True, timeout=6000)
        out["png"] = str(base.with_suffix(".png").relative_to(paths.DATA_DIR)).replace("\\", "/")
    except Exception as e:
        print(f"  capture png failed: {e}")
    return out


def debug_one(tid: int, keep_open: bool = False) -> bool:
    entry = _load_entry(tid)
    url = _resolve_url(entry)
    if not url:
        raise SystemExit(f"[{tid}] no URL in notes or jd_url")
    vendor = _detect_ats(url)
    company = entry.get("company", "")
    os.environ.setdefault("JOB_AGENT_COMPANY", company)  # for the "waiting for you" banner
    role_profile = entry.get("role_profile", "") or "fullstack_dotnet"
    resume_rel = resume_for(role_profile)
    resume_path = paths.data_path(resume_rel).resolve()
    if not resume_path.exists():
        raise SystemExit(f"[{tid}] resume missing: {resume_path}")

    flow = _VENDOR_FLOWS.get(vendor)
    if "linkedin.com/jobs/view" in url:
        # Easy Apply / LinkedIn-hosted rows: drive the LinkedIn flow, not the
        # generic ATS handler (learned 2026-12-01, Oowlish #139).
        vendor = "linkedin"
        from apply import apply_to_posting

        def flow(pg, company, role_profile, resume_pdf_path, jev_client=None, _u=url):
            return apply_to_posting(pg, _u, company=company, role_profile=role_profile,
                                    jev_client=jev_client,
                                    capture_base=DEBUG_DIR / f"{tid}_{datetime.now():%H%M%S}_ats")
    print(f"\n### debug_apply tid={tid} company={company!r} vendor={vendor}")
    print(f"    url: {url}")
    print(f"    resume: {resume_rel}")
    if flow is None:
        print(f"    NO HANDLER registered for vendor={vendor} — cannot drive the form.")
        return False

    with llm.jev_client() as client, browser() as page:
        new_page = page.context.new_page()
        result: dict = {}  # defined before goto so the finally block can read it
        try:
            __import__("apply").goto_with_retry(new_page, url)
            try:
                new_page.wait_for_load_state("load", timeout=10_000)
            except Exception:
                pass
            new_page.wait_for_timeout(1500)
            print(f"    landed: {new_page.url}")
            hint = learnings.host_hint(new_page.url)
            if hint:
                print(f"    learned: {hint}")
            learnings.begin_attempt(new_page.url, company, vendor)
            try:
                from apply import run_vendor_flow
                result = run_vendor_flow(
                    flow, new_page, company=company, role_profile=role_profile,
                    resume_pdf_path=resume_path, jev_client=client,
                )
            except Exception as ex:
                tb = traceback.format_exc()
                print(f"    EXCEPTION in flow: {ex}\n{tb}")
                result = {"ok": False, "reason": f"Incomplete - exception: {type(ex).__name__}"}
            from apply import refine_result
            result = refine_result(new_page, result)
            status = "Applied" if result.get("ok") else result.get("reason", "Incomplete - unknown")
            print(f"    -> {status}")

            art = {}
            if not result.get("ok"):
                art = _capture(new_page, tid, "fail")
                print(f"    artifacts: html={art.get('html')} png={art.get('png')}")
                try:
                    txt = new_page.evaluate("() => document.body ? document.body.innerText : ''") or ""
                    print(f"    page said: {' '.join(txt.split())[:400]}")
                except Exception:
                    pass
            learnings.end_attempt(
                bool(result.get("ok")), status,
                final_url=(new_page.url if not new_page.is_closed() else url),
                artifacts={"html_path": art.get("html"), "screenshot_path": art.get("png")},
                company=company,
            )

            # Stash where the agent ended on bail so the next retry can
            # resume there instead of re-navigating to the original job
            # posting. Cleared automatically by the tracker when status
            # flips to Applied.
            bail_url = ""
            if not result.get("ok"):
                try:
                    bail_url = new_page.url or ""
                except Exception:
                    bail_url = ""
                # Learned 2026-12-01 (#128/#135/#137): a tab that never
                # navigated reports about:blank; saving it made every later
                # retry open an empty tab and fail as no_form.
                if not bail_url.startswith("http"):
                    bail_url = ""
                print(f"    last_step_url: {bail_url}")

            note = f"debug_retry {datetime.now().isoformat(timespec='seconds')}: {entry.get('status','')} -> {status}"
            update_application_status(
                entry.get("id"), status, notes_append=note,
                last_step_url=bail_url,
            )
            return bool(result.get("ok"))
        finally:
            # Default: keep the tab open on FAILURE so the user can see what
            # the agent saw and finish manually. Close on success (the
            # thanks page isn't useful to inspect) or when --close-on-fail
            # is passed. Explicit --keep-open forces keep.
            # A CAPTCHA stop is always kept open: the filled tab is exactly
            # what the user needs to solve the puzzle and submit.
            captcha_stop = "captcha" in str(result.get("reason") or "").lower()
            should_close = (
                result.get("ok", False)
                or ("--close-on-fail" in sys.argv and not keep_open and not captcha_stop)
            )
            if should_close and new_page is not None:
                try:
                    new_page.close()
                except Exception:
                    pass


def main(argv: list[str]) -> int:
    keep_open = "--keep-open" in argv
    # Keep as strings so zero-padded IDs like "097" don't get normalized
    # to 97, which would fail to match the tracker row's "097".
    ids = [a for a in argv if a.isdigit()]
    if not ids:
        print("usage: python debug_apply.py [--keep-open] <tracker_id> [<tracker_id> ...]")
        return 1
    fails = 0
    for tid in ids:
        ok = debug_one(tid, keep_open=keep_open)
        if not ok:
            fails += 1
    return 0 if fails == 0 else 2


if __name__ == "__main__":
    for s in ("stdout", "stderr"):
        f = getattr(sys, s, None)
        if f and hasattr(f, "reconfigure"):
            try: f.reconfigure(encoding="utf-8", errors="replace")
            except Exception: pass
    sys.exit(main(sys.argv[1:]))
