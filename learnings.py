"""Persistent learning store for the apply agent.

Every application attempt — success or failure — teaches the agent
something. This module keeps that knowledge in `learnings.json` (committed,
contains no secrets) so the next run starts smarter than the last one.

What it remembers
-----------------
- field_answers     label -> answer. Taught manually (`python learnings.py
                    teach "<label>" "<answer>"`) or promoted automatically
                    once an answer led to a submitted application.
                    `_answer_for_question` checks this FIRST, so a taught
                    answer overrides the built-in heuristics.
- field_categories  label -> Jev category. Cached classification; once a
                    classification has been part of a successful submit it
                    is reused without calling Jev again.
- unanswered        labels the agent could not answer (no route, Jev said
                    unknown, validation error it couldn't heal). Ranked by
                    count in LEARNINGS.md — the to-do list for teaching.
- hosts             per-ATS-host attempt/applied counts + failure reasons.
- dead_urls         URLs that returned posting_closed / already_applied;
                    never retried.
- success_patterns  extra regexes (global or per host) that mean "submitted",
                    for ATSes whose thank-you page our built-ins miss.
- events            last N attempts with reason / missing fields / artifacts.

Attempt lifecycle (used by run.py, debug_apply.py, apply.py):
    begin_attempt(url, company, vendor)
    note_field(label, answer=..., category=..., source=...)   # many
    note_unanswered(label, kind, options, error)               # many
    end_attempt(ok, reason, final_url, artifacts)

Run `python learnings.py report` to regenerate LEARNINGS.md.
"""

from __future__ import annotations

import json
import re
import sys
import threading
import urllib.parse as up
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).parent
import paths
STORE_PATH = paths.LEARNINGS
REPORT_PATH = paths.LEARNINGS_MD
MAX_EVENTS = 400

# A cached classification / auto-promoted answer is trusted once it has been
# part of this many successful submits.
CONFIRM_THRESHOLD = 1

# Failure reasons that say "this URL will never work" — skip on future runs.
_DEAD_REASON_RX = re.compile(r"posting_closed|already_applied|job_not_found|404", re.I)

_lock = threading.Lock()
_store: dict[str, Any] | None = None
_attempt: dict[str, Any] | None = None


def _empty() -> dict[str, Any]:
    return {
        "version": 1,
        "field_answers": {},
        "field_categories": {},
        "unanswered": {},
        "hosts": {},
        "dead_urls": {},
        "success_patterns": {"*": []},
        "events": [],
        "screen_cache": {},
    }


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def load() -> dict[str, Any]:
    global _store
    if _store is None:
        try:
            _store = json.loads(STORE_PATH.read_text(encoding="utf-8"))
        except Exception:
            _store = _empty()
        base = _empty()
        for k, v in base.items():
            _store.setdefault(k, v)
    return _store


def _merge_from_disk() -> None:
    """Other processes (CLI teach/dead, a parallel debug run) may have written
    since we loaded. Keep their keys: disk entries we don't know about are
    added; manual answers on disk always win over ours."""
    try:
        disk = json.loads(STORE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return
    ign = _store.setdefault("ignored", [])
    ign.extend(k for k in (disk.get("ignored") or []) if k not in ign)
    res = _store.setdefault("resolved", [])
    res.extend(k for k in (disk.get("resolved") or []) if k not in res)
    for sec in ("field_answers", "field_categories", "unanswered", "hosts", "dead_urls", "screen_cache"):
        mine = _store.setdefault(sec, {})
        for k, v in (disk.get(sec) or {}).items():
            # A question answered/ignored in this process stays resolved even
            # though the disk copy still lists it as unanswered.
            if sec == "unanswered" and (k in _store.get("field_answers", {}) or k in ign
                                        or k in _store.get("resolved", [])):
                continue
            if k not in mine:
                mine[k] = v
            elif sec == "field_answers" and isinstance(v, dict) and v.get("source") == "manual":
                mine[k] = v
    for host, pats in (disk.get("success_patterns") or {}).items():
        lst = _store.setdefault("success_patterns", {}).setdefault(host, [])
        lst.extend(p for p in pats if p not in lst)
    if disk.get("seeded"):
        _store.setdefault("seeded", disk["seeded"])


def save() -> None:
    if _store is None:
        return
    with _lock:
        _merge_from_disk()
        tmp = STORE_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(_store, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(STORE_PATH)


# ---------------------------------------------------------------- helpers

_LABEL_NOISE_RX = re.compile(
    r"\(\s*(required|optional|obligatorio|opcional)\s*\)|\*|\brequired\b$", re.I
)


def norm_label(label: str) -> str:
    """Canonical key for a form label: lowercase, no required-markers,
    collapsed whitespace, trimmed punctuation, max 160 chars."""
    s = (label or "").lower()
    s = _LABEL_NOISE_RX.sub(" ", s)
    s = re.sub(r"\s+", " ", s).strip(" :?¿.-–—\t\n")
    return s[:160]


def host_of(url: str) -> str:
    try:
        h = up.urlparse(url or "").netloc.lower()
    except Exception:
        return ""
    return h[4:] if h.startswith("www.") else h


def norm_url(url: str) -> str:
    """URL without tracking query params, for the dead-URL index."""
    try:
        p = up.urlparse(url or "")
    except Exception:
        return url or ""
    keep = [(k, v) for k, v in up.parse_qsl(p.query)
            if not re.match(r"(utm_|source|src|ref|feedid|iis|lang|trk|refid)", k, re.I)]
    return up.urlunparse((p.scheme, p.netloc.lower(), p.path.rstrip("/"), "", up.urlencode(keep), ""))


def _short_reason(reason: str) -> str:
    """'Incomplete - external_ats:lever (submit_no_confirmation missing=a,b)'
    -> 'external_ats:lever (submit_no_confirmation)' — stable bucket key."""
    r = re.sub(r"^incomplete\s*-\s*", "", reason or "", flags=re.I)
    r = re.sub(r"\s*missing=[^)]*", "", r)
    r = re.sub(r"(email=|check )\S+@\S+", r"\1<email>", r)
    r = re.sub(r"https?://\S+", "<url>", r)
    return r.strip()[:140]


def parse_missing(reason: str) -> list[str]:
    m = re.search(r"missing=([^)]*)", reason or "")
    if not m:
        return []
    return [x.strip() for x in m.group(1).split(",") if x.strip()]


# ---------------------------------------------------------------- queries

def answer_for(label: str) -> str | None:
    """Taught or confirmed answer for a label, or None."""
    rec = load()["field_answers"].get(norm_label(label))
    if not rec:
        return None
    if rec.get("source") == "manual" or rec.get("confirmed", 0) >= CONFIRM_THRESHOLD:
        return rec.get("answer")
    return None


def category_for(label: str) -> str | None:
    """Confirmed Jev category for a label (skip the Jev call), or None."""
    rec = load()["field_categories"].get(norm_label(label))
    if rec and rec.get("confirmed", 0) >= CONFIRM_THRESHOLD and rec.get("category"):
        return rec["category"]
    return None


def screen_cached(posting_id: str) -> dict | None:
    """Earlier screening verdict for this posting (skips a Jev call)."""
    return load().get("screen_cache", {}).get(str(posting_id))


def screen_remember(posting_id: str, title: str, company: str, skip: bool, reason: str,
                    role_profile: str | None, fit_pct: int) -> None:
    cache = load().setdefault("screen_cache", {})
    cache[str(posting_id)] = {"title": title[:120], "company": company[:80], "skip": bool(skip),
                              "reason": reason[:120], "role_profile": role_profile, "fit_pct": int(fit_pct),
                              "t": _now()}
    if len(cache) > 3000:  # keep the newest
        for k in sorted(cache, key=lambda k: cache[k].get("t", ""))[:len(cache) - 3000]:
            cache.pop(k, None)
    save()


def is_dead_url(url: str) -> str | None:
    rec = load()["dead_urls"].get(norm_url(url))
    return rec.get("reason") if rec else None


def success_regexes(url: str = "") -> list[re.Pattern]:
    sp = load()["success_patterns"]
    pats = list(sp.get("*", []))
    if url:
        pats += sp.get(host_of(url), [])
    out = []
    for p in pats:
        try:
            out.append(re.compile(p, re.I))
        except re.error:
            pass
    return out


def host_hint(url: str) -> str:
    """One-line summary of what we know about this ATS host."""
    h = load()["hosts"].get(host_of(url))
    if not h:
        return ""
    top = sorted(h.get("reasons", {}).items(), key=lambda kv: -kv[1])[:2]
    tops = "; ".join(f"{r} x{n}" for r, n in top)
    return f"{host_of(url)}: {h.get('applied',0)}/{h.get('attempts',0)} applied" + (f" | fails: {tops}" if tops else "")


# ---------------------------------------------------------------- attempt lifecycle

def begin_attempt(url: str, company: str = "", vendor: str = "") -> None:
    global _attempt, _store
    _store = None  # re-read: pick up lessons taught since the run started
    load()
    _attempt = {
        "url": url, "host": host_of(url), "company": company, "vendor": vendor,
        "fields": [], "unanswered": [], "started": _now(),
    }


def set_url(url: str, vendor: str = "") -> None:
    """Update the attempt's URL once we land on the real ATS page."""
    if _attempt is None:
        return
    if url:
        _attempt["url"] = url
        _attempt["host"] = host_of(url)
    if vendor:
        _attempt["vendor"] = vendor


_SENSITIVE_RX = re.compile(
    r"\b(dni|cuil|cuit|passport|pasaporte|documento|national id|ssn|password|contrase|"
    r"birth|nacimiento)\b", re.I)


def note_field(label: str, answer: str | None = None, category: str | None = None,
               source: str = "heuristic") -> None:
    """Record an answer the agent gave in the current attempt."""
    if _attempt is None or not label:
        return
    # learnings.json is committed to git: never keep personal identifiers.
    if _SENSITIVE_RX.search(label or ""):
        answer = "<redacted>" if answer else answer
    _attempt["fields"].append({
        "label": norm_label(label), "answer": answer, "category": category, "source": source,
    })


def note_unanswered(label: str, kind: str = "", options: list[str] | None = None,
                    error: str = "") -> None:
    if not label:
        return
    key = norm_label(label)
    if not key:
        return
    if _attempt is not None:
        _attempt["unanswered"].append(key)
    st_ = load()
    if key in st_.get("resolved", []):
        st_["resolved"].remove(key)  # stuck on it again: show it again
    u = st_["unanswered"].setdefault(key, {"count": 0, "hosts": [], "kind": kind})
    u["count"] += 1
    u["last"] = _now()
    if kind:
        u["kind"] = kind
    if options:
        u["options"] = [o.strip()[:60] for o in options if o and o.strip()][:12]
    if error:
        u["error"] = error[:120]
    h = _attempt["host"] if _attempt else ""
    if h and h not in u["hosts"]:
        u["hosts"] = (u["hosts"] + [h])[-8:]


def end_attempt(ok: bool, reason: str = "", final_url: str = "",
                artifacts: dict | None = None, company: str = "") -> None:
    """Fold the attempt into the store and persist."""
    global _attempt
    st = load()
    att = _attempt or {"url": final_url, "host": host_of(final_url), "company": company,
                       "vendor": "", "fields": [], "unanswered": []}
    if final_url and not att.get("host"):
        att["host"] = host_of(final_url)
    host = att.get("host") or host_of(final_url) or "(none)"

    # Host stats.
    h = st["hosts"].setdefault(host, {"attempts": 0, "applied": 0, "reasons": {}})
    h["attempts"] += 1
    h["vendor"] = att.get("vendor") or h.get("vendor", "")
    h["last"] = _now()
    if ok:
        h["applied"] += 1
    else:
        key = _short_reason(reason)
        h["reasons"][key] = h["reasons"].get(key, 0) + 1
        h["last_reason"] = key
        h["last_url"] = final_url or att.get("url", "")

    # Field outcomes: a successful submit confirms every answer we gave.
    for f in att.get("fields", []):
        lab = f["label"]
        if not lab:
            continue
        if f.get("category"):
            c = st["field_categories"].setdefault(lab, {"category": f["category"], "confirmed": 0, "failed": 0})
            if c.get("category") != f["category"]:
                # Classification changed — reset trust.
                c.update({"category": f["category"], "confirmed": 0, "failed": 0})
            c["confirmed" if ok else "failed"] += 1
        if f.get("answer") and f.get("source") in ("jev", "heal", "fallback"):
            a = st["field_answers"].setdefault(lab, {"answer": f["answer"], "source": f["source"], "confirmed": 0, "failed": 0})
            if a.get("source") == "manual":
                continue
            if a.get("answer") != f["answer"]:
                a.update({"answer": f["answer"], "source": f["source"], "confirmed": 0, "failed": 0})
            a["confirmed" if ok else "failed"] += 1
        if ok and lab in st["unanswered"]:
            st["unanswered"].pop(lab, None)

    # Missing-field labels reported in the bail reason.
    for lab in parse_missing(reason):
        if norm_label(lab) not in att.get("unanswered", []):
            note_unanswered(lab, kind="missing", error="reported missing on submit")

    # Dead URLs.
    if not ok and _DEAD_REASON_RX.search(reason or ""):
        for u in {att.get("url", ""), final_url}:
            if u:
                st["dead_urls"][norm_url(u)] = {"reason": _short_reason(reason), "at": _now()}

    st["events"].append({
        "ts": _now(), "ok": ok, "host": host, "vendor": att.get("vendor", ""),
        "company": company or att.get("company", ""), "reason": reason[:300] if reason else "Applied",
        "url": final_url or att.get("url", ""),
        "unanswered": att.get("unanswered", [])[:10],
        "artifacts": {k: v for k, v in (artifacts or {}).items() if v},
    })
    st["events"] = st["events"][-MAX_EVENTS:]
    _attempt = None
    save()


# ---------------------------------------------------------------- teaching / report

def teach(label: str, answer: str) -> None:
    st = load()
    key = norm_label(label)
    st["field_answers"][key] = {"answer": answer, "source": "manual", "confirmed": 0, "failed": 0, "at": _now()}
    st["unanswered"].pop(key, None)
    save()


def add_success_pattern(regex: str, host: str = "*") -> None:
    re.compile(regex)
    st = load()
    lst = st["success_patterns"].setdefault(host or "*", [])
    if regex not in lst:
        lst.append(regex)
    save()


def mark_dead(url: str, reason: str) -> None:
    load()["dead_urls"][norm_url(url)] = {"reason": reason, "at": _now()}
    save()


def ignore(label: str) -> None:
    """Never ask about this label again (optional noise like 'facebook')."""
    st = load()
    key = norm_label(label)
    if key not in st.setdefault("ignored", []):
        st["ignored"].append(key)
    st["unanswered"].pop(key, None)
    save()


def open_questions() -> list[tuple[str, dict]]:
    """Unanswered labels still worth teaching, most frequent first: drops ones
    the current rules answer, duplicated 'a | a' labels and ignored ones."""
    st = load()
    try:
        import apply as _apply
        resolver = lambda lab: _apply._answer_for_question(lab)  # noqa: E731
    except Exception:
        resolver = lambda lab: None  # noqa: E731
    ignored = set(st.get("ignored", []))
    return sorted(((k, v) for k, v in st["unanswered"].items()
                   if " | " not in k and k not in ignored and resolver(k) is None),
                  key=lambda kv: -kv[1].get("count", 0))


def prune() -> list[str]:
    """Delete unanswered entries the agent can now answer by itself (rules,
    secrets, taught answers), duplicated 'a | a' labels and ignored ones.
    Returns the removed labels."""
    st = load()
    keep = {k for k, _ in open_questions()}
    gone = [k for k in list(st["unanswered"]) if k not in keep]
    for k in gone:
        st["unanswered"].pop(k, None)
    if gone:
        # Remember them as resolved so the merge-on-save (stale disk copy)
        # can't bring them back; note_unanswered() clears the mark if the
        # agent really gets stuck on one again.
        res = st.setdefault("resolved", [])
        res.extend(k for k in gone if k not in res)
        save()
    return gone


def write_report() -> Path:
    st = load()
    lines = ["# Agent learnings", "",
             f"_Generated {_now()} from `learnings.json`. Regenerate: `python learnings.py report`._", ""]

    # Drop labels the current rules already answer (fixed in code since they
    # were recorded) and old duplicated "a | a | a" labels.
    try:
        import apply as _apply  # local: report-time only
        resolver = lambda lab: _apply._answer_for_question(lab)  # noqa: E731
    except Exception:
        resolver = lambda lab: None  # noqa: E731
    un = sorted(
        ((k, v) for k, v in st["unanswered"].items()
         if " | " not in k and resolver(k) is None),
        key=lambda kv: -kv[1].get("count", 0))
    lines += ["## Unanswered fields (teach these)", "",
              "`python learnings.py teach \"<label>\" \"<answer>\"`", ""]
    if not un:
        lines.append("_none_")
    for lab, u in un[:40]:
        opts = f" — options: {', '.join(u.get('options', [])[:6])}" if u.get("options") else ""
        lines.append(f"- **{lab}** x{u.get('count',0)} [{u.get('kind','')}] on {', '.join(u.get('hosts', [])[:3])}{opts}")
    lines.append("")

    lines += ["## ATS hosts", "", "| host | vendor | applied/attempts | top failure |", "|---|---|---|---|"]
    for host, h in sorted(st["hosts"].items(), key=lambda kv: -kv[1].get("attempts", 0))[:40]:
        top = max(h.get("reasons", {}).items(), key=lambda kv: kv[1], default=("", 0))
        lines.append(f"| {host} | {h.get('vendor','')} | {h.get('applied',0)}/{h.get('attempts',0)} | {top[0]} {('x'+str(top[1])) if top[1] else ''} |")
    lines.append("")

    taught = {k: v for k, v in st["field_answers"].items()
              if v.get("source") == "manual" or v.get("confirmed", 0) >= CONFIRM_THRESHOLD}
    lines += [f"## Known answers ({len(taught)})", ""]
    for k, v in sorted(taught.items())[:80]:
        lines.append(f"- {k} → `{str(v.get('answer'))[:60]}` ({v.get('source')}, ok x{v.get('confirmed',0)})")
    lines.append("")
    cats = {k: v for k, v in st["field_categories"].items() if v.get("confirmed", 0) >= CONFIRM_THRESHOLD}
    lines += [f"## Cached Jev classifications ({len(cats)})", ""]
    for k, v in sorted(cats.items())[:80]:
        lines.append(f"- {k} → {v['category']}")
    lines.append("")
    lines += [f"## Dead URLs ({len(st['dead_urls'])})", ""]
    for u, d in list(st["dead_urls"].items())[-30:]:
        lines.append(f"- {u} — {d.get('reason')}")
    lines.append("")
    lines += ["## Recent failures", ""]
    for e in [e for e in st["events"] if not e.get("ok")][-25:]:
        miss = f" | unanswered: {', '.join(e['unanswered'][:4])}" if e.get("unanswered") else ""
        lines.append(f"- {e['ts'][:16]} {e.get('company','')} @ {e.get('host','')}: {e.get('reason','')[:120]}{miss}")
    REPORT_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return REPORT_PATH


def seed_from_tracker() -> int:
    """Backfill host stats + dead URLs from job_tracker.json history (idempotent
    only on a fresh store — run once)."""
    st = load()
    if st.get("seeded"):
        return 0
    rows = json.loads(paths.TRACKER.read_text(encoding="utf-8"))
    n = 0
    for r in rows:
        notes = r.get("notes", "") or ""
        m = re.search(r"https?://\S+", notes.split("|", 1)[0])
        url = (r.get("last_step_url") or (m.group(0) if m else "") or r.get("jd_url", "")).rstrip(" ,;")
        status = r.get("status", "") or ""
        ok = status.lower().startswith("applied")
        host = host_of(url) or "(none)"
        h = st["hosts"].setdefault(host, {"attempts": 0, "applied": 0, "reasons": {}})
        h["attempts"] += 1
        if ok:
            h["applied"] += 1
        else:
            k = _short_reason(status)
            h["reasons"][k] = h["reasons"].get(k, 0) + 1
            if _DEAD_REASON_RX.search(status):
                st["dead_urls"][norm_url(url)] = {"reason": k, "at": r.get("date", "")}
            for lab in parse_missing(status):
                note_unanswered(lab, kind="missing", error="seeded from tracker")
        n += 1
    st["seeded"] = _now()
    save()
    return n


def _cli(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help"):
        print(__doc__)
        print("commands: report | seed | teach <label> <answer> | success <regex> [host] | dead <url> <reason> | show")
        return 0
    cmd = argv[0]
    if cmd == "report":
        print(write_report())
    elif cmd == "seed":
        print(f"seeded {seed_from_tracker()} tracker rows")
    elif cmd == "teach" and len(argv) >= 3:
        teach(argv[1], argv[2]); print(f"taught: {norm_label(argv[1])!r} -> {argv[2]!r}")
    elif cmd == "success" and len(argv) >= 2:
        add_success_pattern(argv[1], argv[2] if len(argv) > 2 else "*"); print("ok")
    elif cmd == "dead" and len(argv) >= 3:
        mark_dead(argv[1], argv[2]); print("ok")
    elif cmd == "show":
        st = load()
        print(json.dumps({k: (len(v) if isinstance(v, (dict, list)) else v) for k, v in st.items()}, indent=1))
    else:
        print("bad command; see --help")
        return 1
    return 0


if __name__ == "__main__":
    for s in ("stdout", "stderr"):
        f = getattr(sys, s, None)
        if f and hasattr(f, "reconfigure"):
            try: f.reconfigure(encoding="utf-8", errors="replace")
            except Exception: pass
    sys.exit(_cli(sys.argv[1:]))
