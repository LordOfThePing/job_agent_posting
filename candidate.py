"""The candidate's personal profile: who the agent applies as.

Everything that used to be hardcoded for one user (name, emails, phone,
location, links, work authorization, salary) lives in `profile.json`
(gitignored, local only). Copy `profile.template.json` to start.

Missing keys fall back to `base_resume.json` -> `personal` where it has
them (name, location, links, phone, email), then to neutral defaults, so a
fresh install with only a resume still fills the basics.

Usage:
    import candidate
    P = candidate.load()
    P["name"], P["email_default"], candidate.email_for("SimCorp")
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import paths

PROFILE_PATH = paths.PROFILE
TEMPLATE_PATH = paths.PROFILE_TEMPLATE
RESUME_PATH = paths.RESUME_JSON

DEFAULTS: dict[str, Any] = {
    "name": "",
    "email_default": "",
    # Company substring (lower-case) -> email to use on that company's ATS
    # (e.g. an existing Workday account registered under another address).
    "email_overrides": {},
    # Argentina-only for now (the user, 2026-12-10): the form rules assume an
    # Argentine candidate (DNI/CUIL, CPA postal codes, partido, ARS vs USD).
    "phone_cc": "+54",
    "phone_local": "",  # digits only, national format, no country code
    "country": "Argentina",
    "city": "",
    "linkedin_url": "",
    "github_url": "",
    "years_experience": "",
    "authorized_eu": False,
    "authorized_us": False,
    "authorized_latam": False,
    # Current employer for "current company" fields; empty = taken from the
    # first base_resume.json experience whose end is "Present".
    "current_company": "",
    # One phrase for cover letters: ".NET / C#, TypeScript, React, Node, and Python".
    "stack_summary": "",
    # Fallback monthly expectation (USD) when the role profile has no entry.
    "salary_expectation_usd_monthly": 0,
    "salary_by_role": {},
    # Overrides for years per technology ({"react": 3}); the rest is
    # computed from base_resume.json job dates and tags (years_by_tech()).
    "years_by_tech": {},
}

_CACHE: dict[str, Any] | None = None


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _from_resume() -> dict[str, Any]:
    """Profile values that base_resume.json -> personal already holds."""
    r = _read_json(RESUME_PATH)
    p = r.get("personal") or {}
    out: dict[str, Any] = {}
    if p.get("name"):
        out["name"] = p["name"]
    if p.get("email"):
        out["email_default"] = p["email"]
    loc = p.get("location") or ""
    if "," in loc:
        city, _, country = loc.rpartition(",")
        out["city"], out["country"] = city.strip(), country.strip()
    for key, src in (("linkedin_url", "linkedin"), ("github_url", "github")):
        v = (p.get(src) or "").strip()
        if v:
            # www. form: Gem rejects "https://linkedin.com/..." (#140).
            if not v.startswith("http"):
                v = "https://" + (v if v.startswith("www.") or "github" in v else "www." + v)
            out[key] = v
    phone = p.get("phone") or ""
    m = re.match(r"\s*(\+\d{1,3})\s*(.*)", phone)
    if m:
        out["phone_cc"] = m.group(1)
        out["phone_local"] = re.sub(r"\D", "", m.group(2))
    for exp in r.get("experience") or []:
        if str(exp.get("end", "")).lower() in ("present", "actualidad", "current"):
            out["current_company"] = exp.get("company", "")
            break
    return out


def load(refresh: bool = False) -> dict[str, Any]:
    """Merged profile: defaults < base_resume.json < profile.json."""
    global _CACHE
    if _CACHE is not None and not refresh:
        return _CACHE
    merged = dict(DEFAULTS)
    merged.update({k: v for k, v in _from_resume().items() if v not in ("", None)})
    merged.update({k: v for k, v in _read_json(PROFILE_PATH).items()
                   if not k.startswith("_") and v not in ("", None)})
    _CACHE = merged
    return merged


def save(values: dict[str, Any]) -> None:
    """Write the given keys into profile.json (keeps the other keys)."""
    data = _read_json(PROFILE_PATH)
    data.update(values)
    PROFILE_PATH.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    load(refresh=True)


def is_configured() -> bool:
    """True when the minimum to apply is present (name, email, phone)."""
    p = load()
    return bool(p["name"] and p["email_default"] and p["phone_local"])


def missing_required() -> list[str]:
    p = load()
    return [k for k in ("name", "email_default", "phone_cc", "phone_local", "country", "city")
            if not p.get(k)]


def email_for(company: str) -> str:
    """Email to apply with at `company`: an override when one matches."""
    p = load()
    c = (company or "").lower()
    for needle, email in (p.get("email_overrides") or {}).items():
        if needle and needle.lower() in c and email:
            return email
    return p["email_default"]


def first_name() -> str:
    parts = load()["name"].split()
    return parts[0] if parts else ""


def last_name() -> str:
    parts = load()["name"].split()
    return parts[-1] if parts else ""


def full_phone() -> str:
    p = load()
    return f"{p['phone_cc']}{p['phone_local']}"


def location() -> str:
    p = load()
    return ", ".join(x for x in (p["city"], p["country"]) if x)


def file_prefix() -> str:
    """'the user' -> 'Pedro_Flynn' for resume file names; 'Candidate' if unset."""
    name = re.sub(r"[^\w\s-]", "", load()["name"], flags=re.UNICODE).strip()
    return re.sub(r"\s+", "_", name) or "Candidate"


def salary_for(role_profile: str | None) -> int:
    p = load()
    by_role = p.get("salary_by_role") or {}
    if role_profile and by_role.get(role_profile):
        return int(by_role[role_profile])
    return int(p.get("salary_expectation_usd_monthly") or 0)


# ─── Technologies and years per technology ──────────────────────────────────
# Canonical name -> regex alternatives as they appear in postings, form
# labels and resume tags. Word edges are added by `_tech_rx`.
TECH_ALIASES: dict[str, tuple[str, ...]] = {
    "c#": (r"c#", r"c ?sharp"),
    ".net": (r"\.net( core| framework)?", r"dotnet", r"asp\.net( core| mvc)?"),
    "blazor": (r"blazor",),
    "java": (r"java(?!\s*script)",),
    "kotlin": (r"kotlin",),
    "scala": (r"scala",),
    "go": (r"golang", r"go(?= developer| engineer|lang)"),
    "rust": (r"rust",),
    "c++": (r"c\+\+", r"cpp"),
    "python": (r"python",),
    "ruby": (r"ruby", r"rails", r"ruby on rails"),
    "php": (r"php", r"laravel", r"symfony"),
    "javascript": (r"javascript", r"js", r"ecmascript"),
    "typescript": (r"typescript", r"ts"),
    "node": (r"node(\.?js)?", r"nestjs", r"express(\.js)?"),
    "react": (r"react(\.?js)?", r"next\.?js"),
    "react native": (r"react native",),
    "angular": (r"angular(js)?",),
    "vue": (r"vue(\.?js)?", r"nuxt"),
    "svelte": (r"svelte",),
    "swift": (r"swift",),
    "flutter": (r"flutter", r"dart"),
    "django": (r"django",),
    "flask": (r"flask", r"fastapi"),
    "spring": (r"spring( boot)?",),
    "sql": (r"sql", r"t-sql", r"pl/sql"),
    "sql server": (r"sql server", r"mssql"),
    "postgresql": (r"postgres(ql)?",),
    "mysql": (r"mysql", r"mariadb"),
    "mongodb": (r"mongo(db)?",),
    "redis": (r"redis",),
    "kafka": (r"kafka",),
    "rabbitmq": (r"rabbitmq",),
    "elasticsearch": (r"elastic(search)?",),
    "aws": (r"aws", r"amazon web services"),
    "azure": (r"azure",),
    "gcp": (r"gcp", r"google cloud"),
    "docker": (r"docker",),
    "kubernetes": (r"kubernetes", r"k8s", r"openshift"),
    "terraform": (r"terraform",),
    "ci/cd": (r"ci/cd", r"github actions", r"azure devops", r"jenkins", r"gitlab ci"),
    "linux": (r"linux",),
    "git": (r"git",),
    "graphql": (r"graphql",),
    "rest": (r"restful( apis?)?", r"rest ?apis?"),
    "microservices": (r"micro-?services?",),
    "spark": (r"spark", r"pyspark", r"databricks"),
    "airflow": (r"airflow",),
    "power bi": (r"power ?bi",),
    "sap": (r"sap",),
    "salesforce": (r"salesforce", r"apex"),
    "unity": (r"unity",),
    "html": (r"html5?",),
    "css": (r"css3?", r"sass", r"scss", r"tailwind"),
}

# Experience that transfers when a form asks about a technology the
# candidate hasn't used: half of the related technology's years (floor).
RELATED_TECH: dict[str, tuple[str, ...]] = {
    "java": ("c#", ".net"), "kotlin": ("java", "c#"), "scala": ("java",),
    "c#": (".net",), ".net": ("c#",), "blazor": (".net",),
    "typescript": ("javascript",), "javascript": ("typescript",),
    "node": ("javascript", "typescript"),
    "vue": ("react", "angular"), "svelte": ("react", "angular"),
    "angular": ("react", "vue"), "react": ("angular", "vue"),
    "react native": ("react",), "flutter": ("react native",),
    "django": ("python",), "flask": ("python",), "spring": ("java", ".net"),
    "postgresql": ("sql server", "mysql", "sql"), "mysql": ("sql server", "postgresql", "sql"),
    "sql server": ("postgresql", "mysql", "sql"), "sql": ("sql server", "postgresql", "mysql"),
    "gcp": ("aws", "azure"), "aws": ("azure", "gcp"), "azure": ("aws", "gcp"),
    "kubernetes": ("docker",), "terraform": ("ci/cd",),
}

# Different names for the same experience.
SAME_TECH: tuple[tuple[str, ...], ...] = (("c#", ".net"),)

_TECH_RX_CACHE: dict[str, re.Pattern] = {}


def _tech_rx(canon: str) -> re.Pattern:
    rx = _TECH_RX_CACHE.get(canon)
    if rx is None:
        alts = "|".join(TECH_ALIASES.get(canon, (re.escape(canon),)))
        rx = re.compile(rf"(?<![\w#+.])(?:{alts})(?![\w#+])", re.I)
        _TECH_RX_CACHE[canon] = rx
    return rx


def techs_in(text: str) -> set[str]:
    """Canonical technologies mentioned in `text`."""
    t = text or ""
    return {canon for canon in TECH_ALIASES if _tech_rx(canon).search(t)}


_MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}


def _month_index(s: str, today: tuple[int, int]) -> int | None:
    """'Oct 2026' -> months since year 0; 'Present' -> today."""
    s = (s or "").strip().lower()
    if s in ("present", "actualidad", "current", "now", "presente"):
        return today[0] * 12 + today[1]
    m = re.match(r"([a-z]{3})[a-z]*\.?\s+(\d{4})", s)
    if m and m.group(1) in _MONTHS:
        return int(m.group(2)) * 12 + _MONTHS[m.group(1)]
    m = re.match(r"(\d{4})", s)
    return int(m.group(1)) * 12 + 1 if m else None


def resume_skills() -> set[str]:
    """Canonical technologies in base_resume.json (skills + experience tags)."""
    r = _read_json(RESUME_PATH)
    words: list[str] = []
    for v in (r.get("skills") or {}).values():
        if isinstance(v, list):
            words.extend(str(x) for x in v)
    for exp in r.get("experience") or []:
        words.extend(str(x) for x in (exp.get("tags") or []))
        for var in (exp.get("role_variants") or {}).values():
            words.extend(str(x) for x in (var.get("tags") or []))
    return techs_in(" , ".join(words))


def years_by_tech() -> dict[str, int]:
    """Whole years per technology: the months of every resume job whose tags
    mention it (overlapping jobs counted once), overridden by profile.json
    `years_by_tech`."""
    from datetime import date
    d = date.today()
    today = (d.year, d.month)
    months: dict[str, set[int]] = {}
    for exp in (_read_json(RESUME_PATH).get("experience") or []):
        a = _month_index(str(exp.get("start", "")), today)
        b = _month_index(str(exp.get("end", "")), today)
        if a is None or b is None or b < a:
            continue
        words = [str(x) for x in (exp.get("tags") or []) + (exp.get("keywords") or [])]
        for var in (exp.get("role_variants") or {}).values():
            words.extend(str(x) for x in (var.get("tags") or []))
        for canon in techs_in(" , ".join(words)):
            months.setdefault(canon, set()).update(range(a, b + 1))
    # Names for the same experience share their months (C# work is .NET work).
    for group in SAME_TECH:
        union = set().union(*(months.get(t, set()) for t in group))
        if union:
            for t in group:
                months[t] = union
    out = {k: len(v) // 12 for k, v in months.items()}
    # Never claim more than the stated total professional experience.
    try:
        total = int(str(load().get("years_experience") or "").strip().rstrip("+"))
        out = {k: min(v, total) for k, v in out.items()}
    except ValueError:
        pass
    for k, v in (load().get("years_by_tech") or {}).items():
        canon = next(iter(techs_in(k)), k.lower())
        try:
            out[canon] = int(v)
        except Exception:
            pass
    return out


def years_for_label(label: str) -> tuple[int, str] | None:
    """Years for the technology a form label asks about, e.g. "Years of
    experience with Java?" -> (2, "java (from c#)"). Several technologies
    ("C# or Java") -> the highest. None when the label names no technology."""
    asked = techs_in(label)
    if not asked:
        return None
    table = years_by_tech()
    best: tuple[int, str] | None = None
    for t in sorted(asked):
        if t in table:
            hit = (table[t], t)
        else:
            rel = [(table[r], r) for r in RELATED_TECH.get(t, ()) if r in table]
            hit = (max(rel)[0] // 2, f"{t} (from {max(rel)[1]})") if rel else (0, t)
        if best is None or hit[0] > best[0]:
            best = hit
    return best
