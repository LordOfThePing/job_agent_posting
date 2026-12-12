"""Run the full search + screen (+ optional apply) pipeline over config.json.

For each enabled `search_runs` entry:
  - discover posting IDs via LinkedIn's guest API
  - open each, extract title/description/company
  - call Jev posting_screen + decide.should_skip
  - in --live mode: dedupe via check_company.py, call apply.apply_to_posting,
    and append the outcome to job_tracker.json
  - in --dry (default): print the verdict only

Usage:
    python run.py                           # all entries, dry
    python run.py "AI Engineer"             # one entry, dry
    python run.py --live                    # all entries, apply
    python run.py --live "AI Engineer"      # one entry, apply
"""

from __future__ import annotations

import json
import re
import os
import subprocess
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

# Force UTF-8 on stdout/stderr so printing non-ASCII characters from job
# descriptions (emoji, acentos, etc.) doesn't crash on Windows where the
# console default is cp1252. `errors="replace"` means weird bytes become
# "?" instead of blowing up the run.
for _stream_name in ("stdout", "stderr"):
    _stream = getattr(sys, _stream_name, None)
    if _stream is not None and hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

import paths
import llm
import screen_rules

from apply import apply_to_posting, _detect_ats
from debug_apply import _VENDOR_FLOWS, _resolve_url
from browser import browser, ensure_linkedin_signed_in, extract_linkedin_posting
from decide import Decision, should_skip
import usage
from jev_questions import posting_screen
from search import build_linkedin_search_url, find_posting_ids
from tracker import append_application, resume_for, update_application_status, TRACKER_PATH
import learnings

paths.load_env()

ROOT = Path(__file__).parent
CFG = json.loads(paths.CONFIG.read_text(encoding="utf-8"))
RUNS_DIR = paths.RUNS_DIR


class _RunWriter:
    """Append-only JSONL writer for the structured run history.

    One file per run under `runs/`. The Streamlit UI reads these to render the
    status table and history selector.
    """

    def __init__(self, path: Path):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "a", encoding="utf-8", buffering=1)

    def write(self, event: dict) -> None:
        event = {"ts": datetime.now().isoformat(timespec="seconds"), **event}
        self._fh.write(json.dumps(event, ensure_ascii=False) + "\n")

    def close(self) -> None:
        try:
            self._fh.close()
        except Exception:
            pass


def _title_matches_excluded_keyword(title: str, keywords: list[str]) -> str | None:
    tl = title.lower()
    for kw in keywords:
        if kw.lower() in tl:
            return kw
    return None


def _entry_enabled(entry: dict) -> bool:
    enabled = CFG.get("role_profiles_enabled", {})
    return enabled.get(entry["role_profile"], True)


def _company_excluded(company: str) -> bool:
    cl = (company or "").lower()
    return any(ex.lower() in cl for ex in CFG.get("excluded_companies", []))


def _check_company_ok(company: str, role_profile: str) -> tuple[bool, str]:
    """Run check_company.py — returns (ok_to_apply, reason).

    Full stdout/stderr is echoed to our stdout so it lands in the per-run
    log file; the returned `reason` keeps the last line for compact display.
    """
    if not company:
        return True, "no company name (skipping dedupe)"
    r = subprocess.run(
        [
            sys.executable,
            str(ROOT / "check_company.py"),
            company,
            "--role-profile",
            role_profile,
            "--days-threshold",
            str(CFG.get("duplicate_check_days_threshold", 30)),
        ],
        capture_output=True,
        text=True,
    )
    combined = (r.stdout or "") + (("\n" + r.stderr) if r.stderr else "")
    for line in combined.strip().splitlines():
        print(f"         check_company: {line}")
    ok = r.returncode == 0
    last = combined.strip().splitlines()
    reason = last[-1] if last else ""
    return ok, reason


def _capture_incomplete_artifacts(page, slug: str, pid: str) -> dict:
    """Dump page HTML + screenshot when an apply ends Incomplete.

    Fallback only — the vendor flow in apply.py normally captures the ATS tab
    itself (into `<pid>.html/.png/.txt`). This routine captures whatever `page`
    points to (usually LinkedIn), writing to `<pid>_linkedin.html/.png` so it
    can never clobber the ATS capture.
    """
    out: dict[str, str | None] = {
        "final_url": None, "html_path": None, "screenshot_path": None,
    }
    inc_dir = RUNS_DIR / slug / "incompletes"
    try:
        inc_dir.mkdir(parents=True, exist_ok=True)
    except Exception as e:
        print(f"         capture: mkdir failed ({e})")
        return out

    page_url = ""
    try:
        page_url = page.url or ""
    except Exception:
        pass
    out["final_url"] = page_url
    is_linkedin = "linkedin.com" in page_url
    tag = "linkedin" if is_linkedin else "fallback"
    if is_linkedin:
        print(f"         capture: WARNING — capturing LinkedIn tab, not the ATS. "
              f"Vendor flow should have already captured the ATS tab. url={page_url}")
    else:
        print(f"         capture: fallback tab url={page_url}")

    html_path = inc_dir / f"{pid}_{tag}.html"
    try:
        html = page.content()
        html_path.write_text(html, encoding="utf-8", errors="replace")
        out["html_path"] = str(html_path.relative_to(paths.DATA_DIR)).replace("\\", "/")
        print(f"         capture: html -> {out['html_path']} ({len(html)} chars)")
    except Exception as e:
        print(f"         capture: html failed ({e})")

    png_path = inc_dir / f"{pid}_{tag}.png"
    try:
        page.screenshot(path=str(png_path), full_page=True, timeout=5000)
        out["screenshot_path"] = str(png_path.relative_to(paths.DATA_DIR)).replace("\\", "/")
        print(f"         capture: screenshot -> {out['screenshot_path']}")
    except Exception as e:
        print(f"         capture: screenshot failed ({e})")

    return out


# Titles the CLAUDE.md skip patterns always reject — decided by code, no Jev call.
_SENIORITY_SKIP_RX = re.compile(
    r"\b(lead|principal|staff|architect|head of|director|vice president|vp|manager|gerente|jefe)\b", re.I)
_SPECIALIST_SKIP_RX = re.compile(
    r"\b(ui/ux|ux/ui|ux designer|ui designer|product designer|game (developer|designer)|unity developer|"
    r"unreal developer|mlops|sre\b|site reliability)", re.I)


def _rule_screen(title: str) -> str | None:
    """A skip reason when a code rule settles the posting, else None."""
    t = title or ""
    m = _SENIORITY_SKIP_RX.search(t)
    if m:
        return f"rule: seniority title '{m.group(0)}'"
    m = _SPECIALIST_SKIP_RX.search(t)
    if m:
        return f"rule: specialist title '{m.group(0)}'"
    return None


def _process_entry(
    entry: dict,
    client,  # TypeSafeClient, or None when Jev is off
    page,
    daily_remaining: int,
    live: bool,
    writer: "_RunWriter | None" = None,
    run_slug: str = "",
) -> int:
    """Return the number of APPLY attempts counted against the daily cap."""
    cap = min(entry["max_applications"], daily_remaining)
    if cap <= 0:
        print(f"[{entry['search_query']}] remaining=0, skipping")
        return 0

    print(f"\n### {entry['search_query']} (role={entry['role_profile']}, cap={cap})")
    print(f"  search preview: {build_linkedin_search_url(entry, CFG)}")

    ids = find_posting_ids(page, entry, CFG, limit=cap * 4)
    print(f"  found {len(ids)} candidate posting IDs")
    if not ids:
        return 0

    excluded_kw = CFG.get("excluded_keywords", [])
    collected = 0

    for pid in ids:
        if collected >= cap:
            break
        posting_url = f"https://www.linkedin.com/jobs/view/{pid}/"
        posting = extract_linkedin_posting(page, posting_url)
        title = posting.get("title", "") or "(no title)"
        desc = posting.get("description", "") or ""
        company = posting.get("company", "") or ""

        if posting.get("error"):
            print(f"  [{pid}] EXTRACT_FAIL {posting['error']}")
            continue

        kw = _title_matches_excluded_keyword(title, excluded_kw)
        if kw:
            print(f"  [{pid}] SKIP excluded_keyword='{kw}' | {title}")
            continue
        if _company_excluded(company):
            print(f"  [{pid}] SKIP excluded_company='{company}' | {title}")
            continue
        if len(desc) < 200:
            print(f"  [{pid}] SKIP description too short ({len(desc)} chars) | {title}")
            continue

        # Token priority (the user, 2026-12-02): code rules -> cached verdict ->
        # Jev. Claude is never used for screening.
        cached = learnings.screen_cached(pid)
        rule = _rule_screen(title)
        if cached:
            decision = Decision(cached["skip"], cached["reason"] + " (cached)", cached.get("role_profile"))
            fit_pct = int(cached.get("fit_pct") or 0)
            usage.record("rule", "screen_cache")
        elif rule:
            decision = Decision(True, rule, None)
            fit_pct = 0
            usage.record("rule", "screen_rule")
        elif client is None:
            # No-LLM default (2026-12-10): the same questions answered by code.
            decision, fit_pct = screen_rules.screen(title, desc, entry["role_profile"])
            usage.record("rule", "screen_rules")
        else:
            state, questions = posting_screen(title, desc)
            try:
                response = client.system_one(state=state, questions=questions)
            except Exception as e:
                print(f"  [{pid}] JEV_ERROR {e}")
                continue
            usage.record("jev", "screen")
            decision = should_skip(response.answers)
            fit_ans = response.answers.get("role_profile_fits")
            fit_pct = int(round(fit_ans.noul * 100)) if fit_ans is not None else 0
            learnings.screen_remember(pid, title, company, decision.skip, decision.reason,
                                      decision.role_profile, fit_pct)
        verdict = "APPLY" if not decision.skip else "SKIP"
        print(
            f"  [{pid}] {verdict:5s} fit={fit_pct:3d}% {decision.reason:50s}"
            f" profile={decision.role_profile or '-'} | {title}  @ {company}"
        )

        if writer is not None:
            writer.write({
                "type": "decision",
                "pid": pid,
                "search_query": entry["search_query"],
                "company": company,
                "role": title,
                "role_profile": decision.role_profile or entry["role_profile"],
                "fit_pct": fit_pct,
                "decision": verdict,
                "reason": decision.reason,
                "url": posting_url,
                "applied_status": None,
            })

        if decision.skip:
            continue

        if not live:
            print(f"         url: {posting_url}  (dry — would apply)")
            collected += 1
            continue

        # Live path: dedupe, apply, log.
        ok, dedupe_reason = _check_company_ok(company, decision.role_profile or entry["role_profile"])
        if not ok:
            print(f"         DEDUPE SKIP: {dedupe_reason}")
            if writer is not None:
                writer.write({
                    "type": "apply_result",
                    "pid": pid,
                    "company": company,
                    "role": title,
                    "tracker_id": None,
                    "status": f"Skipped (dedupe: {dedupe_reason})",
                })
            continue

        dead = learnings.is_dead_url(posting_url)
        if dead:
            print(f"         LEARNED SKIP: url previously ended as {dead}")
            continue

        print(f"         applying ...")
        tb_text: str | None = None
        learnings.begin_attempt(posting_url, company)
        try:
            result = apply_to_posting(
                page, posting_url, company=company,
                role_profile=decision.role_profile or entry["role_profile"],
                jev_client=client,
                capture_base=RUNS_DIR / run_slug / "incompletes" / str(pid),
            )
        except Exception as e:
            tb_text = traceback.format_exc()
            print(f"         EXCEPTION in apply_to_posting: {e}")
            for line in tb_text.rstrip().splitlines():
                print(f"           {line}")
            result = {"ok": False, "reason": f"Incomplete - exception: {type(e).__name__}", "method": "none"}

        status = "Applied" if result.get("ok") else result.get("reason", "Incomplete - unknown")
        print(f"         result: {status}")

        artifacts: dict = {}
        if not result.get("ok"):
            # External ATS flows capture their own tab before closing it;
            # only fall back to the LinkedIn tab for Easy Apply / no-button.
            artifacts = result.get("artifacts") or _capture_incomplete_artifacts(page, run_slug, str(pid))
            if artifacts.get("page_text"):
                print(f"         page said: {artifacts['page_text'][:300]}")
        learnings.end_attempt(
            bool(result.get("ok")), status,
            final_url=artifacts.get("final_url") or result.get("notes", "") or posting_url,
            artifacts={k: artifacts.get(k) for k in ("html_path", "screenshot_path", "text_path")},
            company=company,
        )

        new_id = append_application(
            company=company or "(unknown)",
            role=title,
            role_profile=decision.role_profile or entry["role_profile"],
            search_query=entry["search_query"],
            location="",
            jd_url=posting_url,
            resume_pdf=resume_for(decision.role_profile or entry["role_profile"]),
            status=status,
            applied_via="LinkedIn",
            notes=result.get("notes", ""),
        )
        print(f"         tracker: #{new_id} {status}")
        if writer is not None:
            writer.write({
                "type": "apply_result",
                "pid": pid,
                "company": company,
                "role": title,
                "tracker_id": new_id,
                "status": status,
                "method": result.get("method"),
                "final_url": artifacts.get("final_url"),
                "html_path": artifacts.get("html_path"),
                "screenshot_path": artifacts.get("screenshot_path"),
                "traceback": tb_text,
            })
        # Per project policy: Incompletes should NOT count toward the daily
        # cap — only successful submissions do. Dry mode keeps counting
        # (see path above) because the "count" there means "would-apply".
        if result.get("ok"):
            collected += 1

    return collected


def _load_tracker_entries() -> list[dict]:
    try:
        return json.loads(TRACKER_PATH.read_text(encoding="utf-8"))
    except Exception:
        return []


def _all_incompletes() -> list[dict]:
    """Every tracker row whose status starts with Incomplete, regardless
    of date. The old "today only" filter was too narrow — new Incompletes
    pile up over days, and once a user does a manual unblock step they want
    to retry old rows too."""
    return [
        e for e in _load_tracker_entries()
        if str(e.get("status", "")).lower().startswith("incomplete")
    ]


# Backward-compat alias — a few places may still import the old name.
_todays_incompletes = _all_incompletes


def _retry_incompletes(
    client, page, writer: "_RunWriter", run_slug: str,
) -> int:
    """Re-attempt every Incomplete entry by its ATS URL.

    Skips the LinkedIn search discovery and the `check_company.py` dedupe
    step — the whole point is to retry postings we already evaluated. On
    success the existing tracker row is updated in place via
    `update_application_status`; the row is NOT duplicated.

    Returns the count of entries that flipped to Applied.
    """
    pending = _all_incompletes()
    if not pending:
        print("\n(no Incomplete entries to retry — tracker is clean)")
        return 0
    print(f"\n### retry-incompletes: {len(pending)} Incomplete entries")
    fixed = 0
    import re as _re_pid
    for e in pending:
        raw_pid = e.get("jd_url", "").rstrip("/").rsplit("/", 1)[-1] or str(e.get("id", ""))
        # Windows filesystem rejects ? * : " < > | — common in search URLs
        # (Indeed, LinkedIn with query params). Sanitize to keep the pid
        # usable as a filename for the per-pid HTML/PNG capture.
        pid = _re_pid.sub(r'[\\/:*?"<>|&=]+', "_", raw_pid)[:80] or str(e.get("id", ""))
        # Resume URL: last_step_url > notes-embedded ATS URL > jd_url.
        # `_resolve_url` from debug_apply encodes this priority.
        url = _resolve_url(e)
        company = e.get("company", "")
        title = e.get("role", "")
        role_profile = e.get("role_profile", "") or "fullstack_dotnet"
        if not url:
            print(f"  [{e.get('id')}] no URL on row, skipping")
            continue
        dead = learnings.is_dead_url(url)
        if dead:
            print(f"  [{e.get('id')}] LEARNED SKIP {company}: url previously ended as {dead}")
            continue
        if _company_excluded(company):
            # Learned 2026-12-01: retry re-attempted BairesDev #109 although
            # it is in excluded_companies.
            print(f"  [{e.get('id')}] SKIP excluded_company '{company}'")
            continue
        print(f"  [{e.get('id')}] retrying {company} — {title}")
        hint = learnings.host_hint(url)
        if hint:
            print(f"         learned: {hint}")
        print(f"         url: {url}")

        # Dispatch to the vendor handler directly: on a retry the URL is
        # already the ATS URL (not a LinkedIn posting page), so going
        # through apply_to_posting's LinkedIn-click flow would fail at
        # "no_apply_button". Mirror debug_apply's behavior instead.
        tb_text: str | None = None
        vendor = _detect_ats(url)
        learnings.begin_attempt(url, company, vendor)
        flow = _VENDOR_FLOWS.get(vendor) or _VENDOR_FLOWS.get("unknown")
        if "linkedin.com/jobs/view" in url:
            # LinkedIn-hosted (Easy Apply) rows go through the LinkedIn flow.
            _li_url = url
            _li_cap = RUNS_DIR / run_slug / "incompletes" / f"{pid}_ats"

            def flow(pg, company, role_profile, resume_pdf_path, jev_client=None):
                return apply_to_posting(pg, _li_url, company=company, role_profile=role_profile,
                                        jev_client=jev_client, capture_base=_li_cap)
        if flow is None:
            result = {"ok": False, "reason": f"Incomplete - no_handler:{vendor}", "method": "retry"}
        else:
            # Open the ATS URL in its own tab so the LinkedIn tab is left
            # alone for the next iteration.
            new_page = None
            try:
                new_page = page.context.new_page()
                __import__("apply").goto_with_retry(new_page, url)
                try:
                    new_page.wait_for_load_state("load", timeout=10_000)
                except Exception:
                    pass
                new_page.wait_for_timeout(1500)
                resume_rel = resume_for(role_profile)
                resume_path = paths.data_path(resume_rel).resolve()
                from apply import run_vendor_flow
                result = run_vendor_flow(
                    flow, new_page, company=company, role_profile=role_profile,
                    resume_pdf_path=resume_path, jev_client=client,
                )
                result.setdefault("method", "retry")
                from apply import refine_result
                result = refine_result(new_page, result)
                if not result.get("ok"):
                    from apply import capture_page
                    result["artifacts"] = capture_page(new_page, RUNS_DIR / run_slug / "incompletes" / str(pid))
                # Capture where we ended up BEFORE closing the tab.
                try:
                    _end_url_for_bail = new_page.url
                except Exception:
                    _end_url_for_bail = url
            except Exception as ex:
                tb_text = traceback.format_exc()
                print(f"         EXCEPTION in retry flow: {ex}")
                for line in tb_text.rstrip().splitlines():
                    print(f"           {line}")
                result = {"ok": False, "reason": f"Incomplete - exception: {type(ex).__name__}", "method": "retry"}
                try:
                    _end_url_for_bail = (new_page.url if new_page else url)
                except Exception:
                    _end_url_for_bail = url
            finally:
                # Always close the ATS tab after the handler returns —
                # otherwise 8 tabs pile up and cdp.close() on the browser
                # context manager can hang waiting for pending Page work.
                # If the user wants to inspect, the last_step_url is on the
                # tracker row and he can reopen it manually.
                if new_page is not None:
                    try: new_page.close()
                    except Exception: pass
        status = "Applied" if result.get("ok") else result.get("reason", "Incomplete - unknown")
        prior = e.get("status", "") or ""
        if (not result.get("ok") and status.startswith("Incomplete - exception")
                and prior.startswith("Incomplete") and "exception" not in prior):
            # A transient error (net::ERR_CONNECTION_RESET on Workday,
            # 2026-12-01) must not replace a more informative status.
            print(f"         transient {status}; keeping prior status")
            status = prior
        print(f"         result: {status}")
        artifacts: dict = {}
        if not result.get("ok"):
            artifacts = result.get("artifacts") or _capture_incomplete_artifacts(page, run_slug, str(pid))
            if artifacts.get("page_text"):
                print(f"         page said: {artifacts['page_text'][:300]}")
        learnings.end_attempt(
            bool(result.get("ok")), status,
            final_url=locals().get("_end_url_for_bail", "") or url,
            artifacts={k: artifacts.get(k) for k in ("html_path", "screenshot_path", "text_path")},
            company=company,
        )
        prior_status = e.get("status", "")
        note = f"retry {datetime.now().isoformat(timespec='seconds')}: {prior_status} -> {status}"
        bail_url = ""
        if not result.get("ok"):
            # Capture from the ATS tab we just opened, NOT the LinkedIn
            # tab — that's the whole point of last_step_url.
            bail_url = locals().get("_end_url_for_bail", "") or ""
            print(f"         last_step_url: {bail_url}")
        if update_application_status(
            e.get("id", ""), status, notes_append=note,
            last_step_url=bail_url,
        ):
            print(f"         tracker: #{e.get('id')} updated -> {status}")
        else:
            print(f"         tracker: #{e.get('id')} not found (skipped update)")
        # Emit the decision first so the raw-event log reads chronologically,
        # then the apply_result. Streamlit merges them by pid either way.
        # Decision = APPLY only on real success. Otherwise SKIP so the UI
        # doesn't miscount every retry as an Applied application. The
        # `applied_status` field carries the real outcome regardless.
        writer.write({
            "type": "decision",
            "pid": pid,
            "search_query": "(retry-incompletes)",
            "company": company,
            "role": title,
            "role_profile": role_profile,
            "fit_pct": 0,
            "decision": "APPLY" if result.get("ok") else "SKIP",
            "reason": f"retry of: {prior_status}",
            "url": url,
            "applied_status": status,
        })
        writer.write({
            "type": "apply_result",
            "pid": pid,
            "company": company,
            "role": title,
            "tracker_id": e.get("id"),
            "status": status,
            "method": result.get("method"),
            "final_url": artifacts.get("final_url"),
            "html_path": artifacts.get("html_path"),
            "screenshot_path": artifacts.get("screenshot_path"),
            "traceback": tb_text,
            "retry_of": prior_status,
        })
        if result.get("ok"):
            fixed += 1
    return fixed


def main(filter_query: str | None = None, live: bool = False, retry_incompletes: bool = False) -> int:
    """Return exit code. 0 ok, 2 sign-in required, other non-zero on failure."""
    daily_cap = CFG.get("daily_application_cap", 20)
    inter_sleep = int(CFG.get("inter_query_sleep_seconds", 3))
    daily_collected = 0

    started_at = datetime.now()
    # Honor a slug injected by the Streamlit launcher so its sibling .log
    # file and our .jsonl share a stem; fall back to a fresh timestamp for
    # plain CLI runs.
    run_slug = os.environ.get("JOB_AGENT_RUN_SLUG") or started_at.strftime("%Y-%m-%dT%H-%M-%S")
    writer = _RunWriter(RUNS_DIR / f"{run_slug}.jsonl")
    mode_label = "retry-incompletes" if retry_incompletes else ("live" if live else "dry")
    writer.write({
        "type": "meta",
        "started_at": started_at.isoformat(timespec="seconds"),
        "mode": mode_label,
        "filter_query": filter_query,
        "daily_cap": daily_cap,
    })

    if retry_incompletes:
        print("\nmode: RETRY — reattempting today's Incomplete applications")
    else:
        print(f"\nmode: {'LIVE — will submit applications' if live else 'DRY — screen only, no submit'}")
    print(f"daily_application_cap: {daily_cap}")
    if inter_sleep > 0:
        print(f"inter_query_sleep_seconds: {inter_sleep}")
    print(f"run id: {run_slug}")

    print(f"LLM tier (Jev): {llm.jev_status()}")
    with llm.jev_client() as client, browser() as page:
        # Gate: require an authenticated LinkedIn session before we spend a
        # single Jev call. Unauthenticated searches burn 429s and bad data.
        print("\nchecking LinkedIn sign-in ...")
        if not ensure_linkedin_signed_in(page):
            print(
                "\n*** LinkedIn is NOT signed in on this Chrome profile ***\n"
                "    A browser window should now be open at linkedin.com/login\n"
                "    (or /authwall). Sign in there, then start the run again.\n"
            )
            writer.write({"type": "end", "ended_at": datetime.now().isoformat(timespec="seconds"),
                          "total_applied": 0, "exit_code": 2, "reason": "not signed in"})
            writer.close()
            return 2
        print(f"  signed in — current URL: {page.url}")

        if retry_incompletes:
            daily_collected = _retry_incompletes(client, page, writer, run_slug)
        else:
            entries = [e for e in CFG["search_runs"]]
            last_idx = len(entries) - 1
            for idx, entry in enumerate(entries):
                if filter_query and entry["search_query"].lower() != filter_query.lower():
                    continue
                if not _entry_enabled(entry):
                    print(f"\n### {entry['search_query']} role_profile disabled, skipping")
                    continue
                if daily_collected >= daily_cap:
                    print(f"\ndaily_application_cap ({daily_cap}) reached, stopping run")
                    break

                remaining = daily_cap - daily_collected
                daily_collected += _process_entry(entry, client, page, remaining, live, writer, run_slug)

                # Breather between queries so LinkedIn's guest-search path doesn't
                # start returning 429. Skip the sleep on the final entry.
                if inter_sleep > 0 and idx < last_idx:
                    time.sleep(inter_sleep)

    if retry_incompletes:
        print(f"\n==> retry complete: {daily_collected} Incompletes flipped to Applied")
    else:
        print(f"\n==> run complete: {daily_collected} APPLYs {'submitted' if live else 'surfaced'}")
    writer.write({"type": "end", "ended_at": datetime.now().isoformat(timespec="seconds"),
                  "total_applied": daily_collected, "exit_code": 0})
    writer.close()
    try:
        print(f"learnings report: {learnings.write_report()}")
    except Exception as ex:
        print(f"learnings report failed: {ex}")
    return 0


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if a]
    live = "--live" in args
    retry = "--retry-incompletes" in args
    args = [a for a in args if a not in ("--live", "--retry-incompletes")]
    q = args[0] if args else None
    # Retry mode implies live (we're actually submitting).
    sys.exit(main(q, live=live or retry, retry_incompletes=retry) or 0)
