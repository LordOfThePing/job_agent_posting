"""Surface for the user: what's Incomplete, why, how to unblock it.

Prints a table of every tracker row whose status starts with "Incomplete",
classified by root cause (account_required / govt_id_required /
posting_closed / submit_disabled / unknown), with the ATS URL, the
recommended manual step, and the retry command so the user can triage in
seconds.

Usage:
    python incompletes_report.py                  # all incompletes
    python incompletes_report.py --actionable     # only ones the user can fix
    python incompletes_report.py --retryable      # only ones the agent
                                                  # could retry after the user
                                                  # does a manual step
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).parent
import paths
TRACKER = paths.TRACKER


def _ats_url(entry: dict) -> str:
    notes = entry.get("notes", "") or ""
    first = notes.split("|", 1)[0].strip()
    m = re.search(r"https?://\S+", first)
    if m:
        return m.group(0).rstrip(" ,;")
    return entry.get("jd_url", "") or ""


def _classify(status: str) -> str:
    s = (status or "").lower()
    if "account_required" in s or "account creation" in s or "account/login" in s or "candidate account" in s:
        return "account_required"
    if "govt_id_required" in s or "dni" in s or "cuil" in s or "cuit" in s:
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


_MANUAL_STEP = {
    "account_required": (
        "Create the account in Chrome at the URL below (use the suggested email "
        "from the status line). Then re-run the agent."
    ),
    "govt_id_required": (
        "Fill `dni` (and `cuil`/`cuit` if applicable) in secrets.json "
        "(copy from secrets.template.json). Re-run the agent."
    ),
    "posting_closed": (
        "Posting expired — nothing to do. Row can be left as is or archived."
    ),
    "submit_disabled": (
        "Open the URL in Chrome, inspect which required field is empty "
        "(usually a custom autocomplete / dropdown). Fill it manually, then re-run."
    ),
    "partial_resume": (
        "Agent got part-way; see the status line for the exact state "
        "(usually email verification). Resolve, then re-run."
    ),
    "unclassified_tech": (
        "Open URL and submit manually; file a bug — the generic handler bailed with "
        "a non-actionable error."
    ),
    "other": "Unknown. Open the URL and apply manually.",
}

_ACTIONABLE = {"account_required", "govt_id_required", "submit_disabled", "partial_resume"}


def main(argv: list[str]) -> int:
    only_actionable = "--actionable" in argv
    only_retryable = "--retryable" in argv

    rows = json.loads(TRACKER.read_text(encoding="utf-8"))
    incompletes = [r for r in rows if (r.get("status") or "").lower().startswith("incomplete")]
    if not incompletes:
        print("No incompletes. All caught up.")
        return 0

    buckets: dict[str, list[dict]] = {}
    for r in incompletes:
        k = _classify(r.get("status", ""))
        if only_actionable and k not in _ACTIONABLE:
            continue
        if only_retryable and k in ("posting_closed", "unclassified_tech", "other"):
            continue
        buckets.setdefault(k, []).append(r)

    if not buckets:
        print("No rows match the filter.")
        return 0

    order = [
        "govt_id_required", "account_required", "partial_resume",
        "submit_disabled", "unclassified_tech", "posting_closed", "other",
    ]
    for cat in order:
        rows_cat = buckets.get(cat) or []
        if not rows_cat:
            continue
        print()
        print(f"=== {cat.upper()}  ({len(rows_cat)})")
        print(f"    next step: {_MANUAL_STEP[cat]}")
        print()
        for r in rows_cat:
            tid = r.get("id")
            co = r.get("company", "")
            role = r.get("role", "") or "(no role)"
            status = (r.get("status") or "").replace("Incomplete - ", "")
            url = _ats_url(r)
            print(f"  #{tid}  {co} — {role}")
            print(f"      status: {status[:200]}")
            print(f"      url:    {url}")
            print(f"      retry:  python debug_apply.py {tid}")
            print()
    return 0


if __name__ == "__main__":
    for s in ("stdout", "stderr"):
        f = getattr(sys, s, None)
        if f and hasattr(f, "reconfigure"):
            try: f.reconfigure(encoding="utf-8", errors="replace")
            except Exception: pass
    sys.exit(main(sys.argv[1:]))
