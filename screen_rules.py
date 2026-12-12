"""Posting screening by code: the no-LLM default (2026-12-10).

Answers the same questions `jev_questions.posting_screen` asks Jev, with
regexes and the overlap between the posting and the candidate's resume, and
hands them to the same decision table (`decide.should_skip`), so both tiers
skip for the same reasons.

    decision, fit_pct = screen_rules.screen(title, description, role_profile)

Each answer is 1.0 (the rule fired) or 0.0. A posting the rules cannot judge
is applied to (the old Jev behaviour for "silent" postings); the user can
still review the run's decisions in the app.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import candidate
from decide import Decision, should_skip


@dataclass
class _Ans:
    noul: float = 0.0
    choice: str | None = None


# Title-only signals: a description mentions many things in passing.
_LEAD_RX = re.compile(
    r"\b(lead|principal|staff|architect|head of|director|vice president|vp|manager|gerente|jefe|l[ií]der)\b", re.I)
_ML_ONLY_RX = re.compile(
    r"\b(machine learning|ml engineer|mlops|data scientist|cient[ií]fic[oa] de datos|computer vision|"
    r"research scientist|deep learning|nlp engineer|ai researcher)\b", re.I)
_CLOUD_INFRA_RX = re.compile(
    r"\b(cloud infrastructure|infrastructure engineer|network engineer|system administrator|sysadmin|"
    r"administrador de (sistemas|redes)|data ?center|platform engineer|sre|site reliability)\b", re.I)
_SECOPS_RX = re.compile(
    r"\b(soc analyst|security operations|incident response|pen ?tester|penetration tester|threat hunter|"
    r"grc|security analyst|analista de (seguridad|soc)|blue team|red team)\b", re.I)
_NICHE_RX = re.compile(
    r"\b(sap|abap|cobol|pega|apex|salesforce|mainframe|as/?400|rpg|guidewire|servicenow|dynamics 365|"
    r"oracle (ebs|forms|apex)|genexus|progress 4gl|delphi|powerbuilder)\b", re.I)

# Description signals.
_YEARS_RX = re.compile(
    r"(?:(?:at least|minimum(?: of)?|al menos|m[ií]nimo(?: de)?|\+)\s*)?(\d{1,2})\s*\+?\s*"
    r"(?:-\s*\d{1,2}\s*)?(?:years?|yrs?|a[nñ]os)\b[^.\n]{0,60}?"
    r"(?:experience|experiencia|working|trabajando|in (?:software|development|a similar)|como)", re.I)
_YEARS_RX_REV = re.compile(
    r"(?:experience|experiencia)[^.\n]{0,25}?(?:of|de)?\s*(\d{1,2})\s*\+?\s*(?:years?|yrs?|a[nñ]os)", re.I)
_OTHER_LANG = (
    r"german|alem[aá]n|french|franc[eé]s|portuguese|portugu[eé]s|italian|italiano|dutch|holand[eé]s|"
    r"japanese|japon[eé]s|mandarin|chinese|chino|korean|coreano|polish|hebrew|hebreo|arabic|[aá]rabe|"
    r"russian|ruso|swedish|danish|norwegian|finnish|turkish|hindi")
_LANG_RX = re.compile(
    rf"(?:(?:fluent|fluency|native|proficien\w*|c1|c2|b2|business[- ]level|advanced|avanzado|nativo|fluido)"
    rf"[^.\n]{{0,30}}\b(?:{_OTHER_LANG})\b)|(?:\b(?:{_OTHER_LANG})\b[^.\n]{{0,25}}"
    rf"(?:required|mandatory|fluent|native|c1|c2|b2|excluyente|requerido|obligatorio))", re.I)
_NON_LATAM_PLACES = (
    r"europe|european union|\beu\b|uk|united kingdom|germany|france|spain|portugal|netherlands|poland|"
    r"india|pakistan|philippines|china|japan|singapore|australia|canada|israel|uae|dubai|saudi|"
    r"south africa|nigeria|egypt|turkey|romania|ukraine")
_RELOCATE_RX = re.compile(
    rf"(?:relocat\w*|reubicaci[oó]n|mudarse)[^.\n]{{0,40}}\b(?:{_NON_LATAM_PLACES})\b|"
    rf"(?:must|only|need to|required to|should)[^.\n]{{0,20}}(?:be )?(?:based|located|residing|resident|live)"
    rf"[^.\n]{{0,10}}\bin\b[^.\n]{{0,15}}\b(?:{_NON_LATAM_PLACES})\b|"
    rf"\b(?:us|u\.s\.) (?:citizens?|persons?) only\b|must be (?:a )?(?:us|u\.s\.) citizen|"
    rf"security clearance|green card (?:holders? )?(?:only|required)", re.I)
_PAY_RX = re.compile(
    r"(?:usd|us\$|u\$s|\$)\s?(\d[\d.,]*)\s*(?:k\b)?\s*(?:/|per|por|a(?:l)?)\s*(?:month|mes|mo\b)", re.I)

# Off-stack: the posting's main languages, none of them the candidate's.
_LANGUAGES = ("c#", ".net", "java", "kotlin", "scala", "go", "rust", "c++", "python", "ruby", "php",
              "javascript", "typescript", "node", "swift", "flutter")
_FRAMEWORKS = ("react", "angular", "vue", "svelte", "react native", "django", "flask", "spring", "blazor")


def _required_years(text: str) -> int:
    nums = [int(m.group(1)) for rx in (_YEARS_RX, _YEARS_RX_REV) for m in rx.finditer(text)]
    nums = [n for n in nums if 1 <= n <= 15]
    return max(nums) if nums else 0


def _monthly_pay_usd(text: str) -> int | None:
    m = _PAY_RX.search(text)
    if not m:
        return None
    try:
        v = float(m.group(1).replace(",", "").rstrip("."))
    except ValueError:
        return None
    if re.search(r"k\b", m.group(0), re.I):
        v *= 1000
    return int(v)


def answers(title: str, description: str, role_profile: str | None) -> tuple[dict[str, _Ans], int]:
    """Rule answers keyed like jev_questions.posting_screen, plus fit %."""
    t, d = title or "", description or ""
    full = f"{t}\n{d}"
    P = candidate.load()
    try:
        my_years = int(str(P.get("years_experience") or "0").rstrip("+"))
    except ValueError:
        my_years = 0

    mine = candidate.resume_skills()
    asked = candidate.techs_in(full)
    matched = asked & mine
    asked_langs = asked & set(_LANGUAGES + _FRAMEWORKS)
    off_stack = bool(asked_langs) and not (asked_langs & mine)

    need = _required_years(d)
    pay = _monthly_pay_usd(d)
    # Fit: share of the posting's technologies the candidate has, with a
    # floor of 2 matches for "fits" so a posting naming one tool is not a fit.
    fit = (len(matched) / len(asked)) if asked else 0.0
    fits = len(matched) >= 2 or (bool(asked) and fit >= 0.5)

    a = {
        "title_is_lead_or_principal": _LEAD_RX.search(t),
        "requires_four_plus_years": need >= 4,
        # Above the candidate's own years + 1 (with 4 years: 6+ skips).
        "requires_five_plus_years": need > max(my_years + 1, 4),
        "is_ml_or_mlops_only": _ML_ONLY_RX.search(t),
        "is_cloud_infra_only": _CLOUD_INFRA_RX.search(t),
        "is_security_ops_only": _SECOPS_RX.search(t),
        "off_stack_languages_only": off_stack,
        "niche_enterprise_stack": _NICHE_RX.search(t),
        "requires_relocation_outside_latam_us": _RELOCATE_RX.search(d),
        "requires_language_other_than_en_es": _LANG_RX.search(d),
        "pay_below_1500_usd_monthly": pay is not None and pay < 1500,
        "role_profile_fits": fits,
    }
    out = {k: _Ans(1.0 if v else 0.0) for k, v in a.items()}
    out["role_profile"] = _Ans(1.0, role_profile)
    return out, int(round(fit * 100))


def screen(title: str, description: str, role_profile: str | None) -> tuple[Decision, int]:
    """Skip/apply by rules; the reason says it came from code."""
    ans, fit_pct = answers(title, description, role_profile)
    d = should_skip(ans)
    return Decision(d.skip, f"rules: {d.reason}", d.role_profile), fit_pct


if __name__ == "__main__":
    samples = [
        ("Senior .NET Developer", "We need 3+ years of experience with C#, ASP.NET Core, SQL Server and Azure. Remote from LATAM.", "fullstack_dotnet"),
        ("Backend Engineer (Go)", "5+ years of experience building services in Golang and Kafka. Remote.", "backend"),
        ("Full Stack Developer", "React, Node.js and PostgreSQL. Minimum 7 years of experience in software development.", "fullstack_dotnet"),
        ("Frontend Developer", "React + TypeScript. Fluent German required (C1). Based in Germany.", "web_dev"),
        ("Data Scientist", "Python, PyTorch, 2 years of experience.", "data_ai"),
        ("Desarrollador .NET Ssr", "Buscamos 2 años de experiencia en C# y .NET, SQL Server. Modalidad remota.", "fullstack_dotnet"),
    ]
    for title, desc, prof in samples:
        dec, fit = screen(title, desc, prof)
        print(f"{'SKIP ' if dec.skip else 'APPLY'} fit={fit:3d}% {dec.reason:55s} | {title}")
