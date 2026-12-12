"""Append applications to job_tracker.json and mirror to job_tracker.xlsx.

Shape matches the existing files (checked on entry 125):
  json: id, date, company, role, role_profile, search_query,
        location, jd_url, resume_pdf, status, applied_via, notes.
  xlsx (sheet 'Applications'):
        ID | Date | Company | Role | Category | Location | JD URL |
        Resume PDF | Status | Applied Via | Last Update | Notes |
        Search Query
Category is the human-readable label for role_profile (see
`_CATEGORY_LABELS`).
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

import openpyxl

TRACKER_PATH = Path(__file__).parent / "job_tracker.json"
TRACKER_XLSX_PATH = Path(__file__).parent / "job_tracker.xlsx"

_CATEGORY_LABELS: dict[str, str] = {
    "fullstack_dotnet":     "Fullstack .NET",
    "backend":              "Backend",
    "devops":               "DevOps",
    "data_ai":              "Data / AI",
    "web_dev":              "Web Development",
    "ux_ui":                "UX/UI",
    "game_dev":             "Game Development",
    "computer_engineering": "Computer Engineering",
    "computer_security":    "Computer Security",
}


def _append_xlsx(entry: dict[str, Any]) -> None:
    """Append one row to the xlsx mirror, matching the existing column order."""
    wb = openpyxl.load_workbook(TRACKER_XLSX_PATH)
    ws = wb.active
    category = _CATEGORY_LABELS.get(entry.get("role_profile", ""), entry.get("role_profile", ""))
    ws.append([
        entry["id"],
        entry["date"],
        entry["company"],
        entry["role"],
        category,
        entry["location"] or None,
        entry["jd_url"],
        entry["resume_pdf"],
        entry["status"],
        entry["applied_via"],
        entry["date"],  # Last Update — same as Date on first write.
        entry["notes"] or None,
        entry["search_query"] or None,
    ])
    wb.save(TRACKER_XLSX_PATH)


def _load() -> list[dict[str, Any]]:
    return json.loads(TRACKER_PATH.read_text(encoding="utf-8"))


def _next_id(entries: list[dict[str, Any]]) -> str:
    """Zero-padded 3-digit incrementing ID matching the existing file."""
    used = [int(e["id"]) for e in entries if str(e.get("id", "")).isdigit()]
    return f"{(max(used) + 1 if used else 1):03d}"


def append_application(
    *,
    company: str,
    role: str,
    role_profile: str,
    search_query: str,
    location: str,
    jd_url: str,
    resume_pdf: str,
    status: str,
    applied_via: str,
    notes: str = "",
) -> str:
    """Append one entry to job_tracker.json. Returns the new id."""
    entries = _load()
    new_id = _next_id(entries)
    entries.append(
        {
            "id": new_id,
            "date": date.today().isoformat(),
            "company": company,
            "role": role,
            "role_profile": role_profile,
            "search_query": search_query,
            "location": location,
            "jd_url": jd_url,
            "resume_pdf": resume_pdf,
            "status": status,
            "applied_via": applied_via,
            "notes": notes,
        }
    )
    TRACKER_PATH.write_text(
        json.dumps(entries, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    _append_xlsx(entries[-1])
    return new_id


def update_application_status(
    tracker_id: str, status: str, notes_append: str = "",
    last_step_url: str = "",
) -> bool:
    """Update an existing tracker entry's status (+ optionally append to notes).

    Used by `--retry-incompletes`: an Incomplete row gets upgraded to
    Applied / a new Incomplete reason in place, keeping the same ID so the
    history stays consistent. Returns True if a matching entry was found.
    The xlsx mirror is not auto-updated here — it is append-only for now.

    `last_step_url` is the ATS page the agent gave up on. When set, we
    stash it in a top-level `last_step_url` field on the row so the next
    retry can resume there (instead of re-navigating to the original job
    posting URL and re-walking the wizard from scratch). Cleared when the
    row becomes Applied.
    """
    entries = _load()
    for e in entries:
        if str(e.get("id")) == str(tracker_id):
            e["status"] = status
            if notes_append:
                prior = e.get("notes") or ""
                sep = " | " if prior else ""
                e["notes"] = prior + sep + notes_append
            if last_step_url:
                e["last_step_url"] = last_step_url
            if status == "Applied" and "last_step_url" in e:
                # Resume URL is only meaningful while the row is still
                # Incomplete; drop it once we've landed success.
                e.pop("last_step_url", None)
            TRACKER_PATH.write_text(
                json.dumps(entries, indent=2, ensure_ascii=False),
                encoding="utf-8",
            )
            return True
    return False


RESUME_BY_PROFILE = {
    "fullstack_dotnet": "tailored_resumes/Resume_FullStack_Dotnet.pdf",
    "backend": "tailored_resumes/Resume_Backend.pdf",
    "devops": "tailored_resumes/Resume_DevOps.pdf",
    "data_ai": "tailored_resumes/Resume_Data_AI.pdf",
    "web_dev": "tailored_resumes/Resume_WebDev.pdf",
    "ux_ui": "tailored_resumes/Resume_UX_UI.pdf",
    "game_dev": "tailored_resumes/Resume_GameDev.pdf",
    "computer_engineering": "tailored_resumes/Resume_Computer_Engineering.pdf",
    "computer_security": "tailored_resumes/Resume_Computer_Security.pdf",
}


_ROOT_RESUME_FALLBACK = Path(__file__).parent / "Resume.pdf"


def resume_for(role_profile: str) -> str:
    """Return the resume PDF path (relative to repo root) for this role_profile.

    Resolution order:
      1. If the mapped `tailored_resumes/Resume_<Role>.pdf` exists, use it.
      2. Else if a top-level `Resume.pdf` is present, use that as the
         single-resume fallback (useful when the user drops a pre-built PDF
         instead of running `resume_generator.py`).
      3. Else return the mapped path anyway — the upload call will surface
         a clear FileNotFound to the apply handler, which is better than
         silently swapping profiles.
    """
    mapped = RESUME_BY_PROFILE.get(role_profile, RESUME_BY_PROFILE["fullstack_dotnet"])
    root = Path(__file__).parent
    if (root / mapped).exists():
        return mapped
    if _ROOT_RESUME_FALLBACK.exists():
        return "Resume.pdf"
    return mapped
