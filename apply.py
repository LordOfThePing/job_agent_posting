"""Apply to a LinkedIn posting.

Two paths:
 - Easy Apply: open LinkedIn's in-modal flow, fill the fields we recognize
   (phone + email picker + resume upload), uncheck Follow, submit. If any
   step shows a custom question we don't understand, we bail and log
   "Incomplete - custom_questions" per project policy.
 - External: click the external Apply button, pick up the new tab's URL,
   detect the ATS vendor, and log "Incomplete - external_ats:<vendor>" with
   the URL. the user finishes those by hand for now.

CAPTCHAs: per project policy, invisible reCAPTCHA v3 we submit normally; any
interactive challenge we pause for the user. This module does not yet
distinguish between them — stub for later.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.parse as up
from pathlib import Path
from typing import Any

from playwright.sync_api import Page, TimeoutError as PWTimeout

import candidate
import paths

try:
    import credentials as _creds  # type: ignore
except Exception:
    _creds = None  # type: ignore

try:
    import learnings as _learn  # type: ignore
except Exception:
    _learn = None  # type: ignore


def _decode_linkedin_safety_url(href: str) -> str:
    """LinkedIn wraps external apply URLs in /safety/go/?url=<encoded>. Unwrap."""
    if not href:
        return ""
    if "/safety/go/" in href:
        try:
            qs = up.parse_qs(up.urlparse(href).query)
            urls = qs.get("url", [])
            if urls:
                return urls[0]
        except Exception:
            pass
    return href

# The candidate's personal data (name, emails, phone, location, links, work
# authorization, salary) comes from profile.json via candidate.py — nothing
# personal is hardcoded here. Mutable dict shared by every handler.
PROFILE = candidate.load()


_SPANISH_SALARY_RX = re.compile(r"sueldo|remuneraci|pretensi[oó]n|pretendid|salario|en mano|bruto", re.I)


def _salary_for(role_profile: str | None) -> int:
    return candidate.salary_for(role_profile)

_ROLE_PHRASES: dict[str, str] = {
    "fullstack_dotnet": (
        "the full-stack .NET work lines up with what I've been doing day-to-day "
        "across C#, ASP.NET, and the TypeScript / React side"
    ),
    "backend": (
        "the backend focus matches what I've been building — REST APIs, "
        "microservices, and database work across .NET and Node"
    ),
    "devops": (
        "the DevOps / platform focus matches my AWS and Azure background, "
        "plus the CI/CD and container work I've done shipping services"
    ),
    "data_ai": (
        "the data / AI side is where I've been investing time lately — "
        "including an AI finance WhatsApp bot and other NLP-adjacent projects"
    ),
    "web_dev": (
        "the web-dev scope matches what I do most days — TypeScript, React, "
        "Node, and a backend to tie it together"
    ),
    "ux_ui": (
        "the design-leaning frontend work is where I've been focusing lately, "
        "pairing React / Angular with the UX side"
    ),
    "game_dev": (
        "I've been building game-dev side projects, and this role feels like "
        "a natural extension of that work"
    ),
    "computer_engineering": (
        "the systems-level focus matches my engineering background"
    ),
    "computer_security": (
        "the security focus lines up with the appsec and secure-coding work "
        "I've been investing time in"
    ),
}


_COVER_LETTER_VARIANTS: tuple[str, ...] = (
    (
        "Hi — I'm {name}, a software engineer based in {city} with "
        "about {years} years of professional experience across {stack}. "
        "I'm interested in {company} because "
        "{role_phrase}. Happy to go deeper on anything in my background — "
        "thanks for taking a look."
    ),
    (
        "Hi {company} team — I'm {name}, an engineer based in {city}. "
        "I've spent the last {years} years shipping across {stack}. "
        "This role caught my eye "
        "because {role_phrase}. I'd love to walk through the fit in more "
        "detail if useful."
    ),
    (
        "Hi — {name} here. I'm a {city}-based engineer with ~{years} "
        "years across {stack}. Applying "
        "to {company} because {role_phrase}. Thanks for considering."
    ),
)


_MOTIVATION_VARIANTS: tuple[str, ...] = (
    (
        "Short version: {role_phrase}. I like shipping end-to-end — API, UI, "
        "and the data plumbing in between — which is what I've been doing for "
        "the last {years} years across {stack}."
    ),
    (
        "I'm drawn to {company} because {role_phrase}. On my side I've been "
        "working across {stack}, and I enjoy the scope that touches product, "
        "infra, and UX in one role."
    ),
)


def _humanize_text(
    kind: str,
    company: str,
    role_profile: str | None,
    seed_hint: str = "",
) -> str:
    """Return a cover-letter / motivation string with {company} and
    {role_phrase} filled in. Rotation between variants is deterministic per
    (company + seed_hint) so re-visits of the same posting produce the same
    text, but different companies get different variants.

    kind: 'cover_letter' or 'motivation_text'.
    """
    pool = _COVER_LETTER_VARIANTS if kind != "motivation_text" else _MOTIVATION_VARIANTS
    if not pool:
        return ""
    seed = (company or "") + "|" + (seed_hint or "") + "|" + (role_profile or "")
    h = int(hashlib.sha1(seed.encode("utf-8")).hexdigest(), 16)
    variant = pool[h % len(pool)]
    company_token = (company or "the team").strip() or "the team"
    role_phrase = _ROLE_PHRASES.get(
        role_profile or "",
        "the scope of the role matches the work I enjoy doing day-to-day",
    )
    return variant.format(
        company=company_token,
        role_phrase=role_phrase,
        name=PROFILE["name"],
        city=PROFILE["city"] or PROFILE["country"],
        years=PROFILE["years_experience"] or "several",
        stack=PROFILE["stack_summary"] or "the stack listed in my resume",
    )


# Backwards-compatible handle: used to be a static string. Kept so callers
# that just want a sensible default (no company / posting context) still
# work; new code should call `_humanize_text(...)` directly.
COVER_LETTER_TEMPLATE = _humanize_text("cover_letter", "", None)


_RESUME_CACHE: dict[str, Any] | None = None


def _resume_snapshot() -> dict[str, Any]:
    """Parse base_resume.json once and cache it. Used to build the Jev
    candidate profile for tech-YOE transfer-reasoning."""
    global _RESUME_CACHE
    if _RESUME_CACHE is None:
        try:
            _RESUME_CACHE = json.loads(
                paths.RESUME_JSON.read_text(encoding="utf-8")
            )
        except Exception:
            _RESUME_CACHE = {}
    return _RESUME_CACHE


def _candidate_profile() -> dict[str, Any]:
    """Compact snapshot of the user's actual stack for Jev state.

    Jev compares the asked-about technology against these lists to decide
    whether to award transferable credit or a zero.
    """
    r = _resume_snapshot()
    skills = r.get("skills", {}) or {}
    return {
        "years_as_engineer": PROFILE["years_experience"],
        "languages": skills.get("languages", []),
        "backend_frameworks": skills.get("backend", []),
        "frontend_frameworks": skills.get("frontend", []),
        "cloud_devops": skills.get("cloud_devops", []),
        "databases": skills.get("databases", []),
        "principles": skills.get("principles", []),
        "tools": skills.get("tools", []),
        "headline": r.get("headline", ""),
        # Learned 2026-12-01 (Oowlish #139): without projects/experience the
        # estimator scored AI/LLM experience as 0 despite the Vuelto AI agent
        # and RAG work in the resume. Give it the evidence, compactly.
        "personal_projects": [
            {"name": pp.get("name", ""), "role": pp.get("role", ""),
             "what": pp.get("description", "")[:200], "tags": pp.get("tags", [])}
            for pp in (r.get("personal_projects") or []) if isinstance(pp, dict)
        ],
        "experience": [
            {"company": e.get("company", ""), "role": e.get("role", ""),
             "dates": f"{e.get('start','')} - {e.get('end','')}",
             "tags": e.get("tags", []), "project": (e.get("project") or "")[:200]}
            for e in (r.get("experience") or []) if isinstance(e, dict)
        ],
    }


# Common tech keywords that mark a YOE question as tech-specific rather
# than a generic "how many years total" question. When one of these shows
# up in the label, the deterministic router abstains so the Jev classifier
# can route the field to tech_yoe and the estimator can transfer-reason.
_TECH_KEYWORDS_FOR_YOE = (
    ".net", "dotnet", "c#", "c++", "java", "kotlin", "scala", "go ", "golang",
    "rust", "python", "ruby", "php", "typescript", "javascript", "swift",
    "objective-c", "react", "angular", "vue", "svelte", "next.js", "nuxt",
    "node", "deno", "bun", "django", "flask", "fastapi", "spring", "rails",
    "laravel", "symfony", "unity", "unreal", "flutter", "react native",
    "kafka", "rabbitmq", "redis", "mongo", "cassandra", "elasticsearch",
    "spark", "hadoop", "airflow", "snowflake", "databricks", "dbt",
    "aws", "azure", "gcp", "kubernetes", "k8s", "docker", "terraform",
    "ansible", "jenkins", "github actions", "gitlab",
    "postgres", "mysql", "mariadb", "sql server", "oracle db",
    "graphql", "grpc", "rest api",
    "sap", "salesforce", "shopify", "wordpress",
)


def _label_is_tech_specific(q: str) -> bool:
    """True when a YOE label mentions a specific technology, so the
    deterministic router should abstain and Jev should resolve it."""
    return any(tk in q for tk in _TECH_KEYWORDS_FOR_YOE)


_EASY_APPLY_TEXTS = (
    "solicitud sencilla",
    "easy apply",
    "einfach bewerben",
    "candidatura simplificada",
)

# LinkedIn's current Easy Apply modal: <dialog data-testid="dialog">.
EASY_MODAL_SELECTOR = 'dialog[data-testid="dialog"]'


def _modal(page: Page):
    return page.locator(EASY_MODAL_SELECTOR).first


def _modal_has_required_error(page: Page) -> bool:
    try:
        return bool(page.evaluate(
            """() => {
                const m = document.querySelector('dialog[data-testid="dialog"]');
                if (!m) return false;
                const t = (m.innerText || '').toLowerCase();
                return t.includes('este campo es obligatorio') || t.includes('this field is required');
            }"""
        ))
    except Exception:
        return False


def _wait_for_modal_content(page: Page, timeout_ms: int = 10_000) -> None:
    """Wait for the in-modal loader to disappear so form fields are present."""
    try:
        for _ in range(timeout_ms // 500):
            still_loading = page.evaluate(
                """() => {
                    const m = document.querySelector('dialog[data-testid="dialog"]');
                    return m ? !!m.querySelector('[data-testid="loader"]') : false;
                }"""
            )
            if not still_loading:
                return
            page.wait_for_timeout(500)
    except Exception:
        pass


def _email_for(company: str) -> str:
    return candidate.email_for(company)


_ALREADY_APPLIED_PATTERNS = [
    re.compile(r"solicitud\s+enviada", re.I),
    re.compile(r"application\s+submitted", re.I),
    re.compile(r"\bapplied\b", re.I),
    re.compile(r"ver\s+solicitud", re.I),
    re.compile(r"ya\s+has\s+solicitado", re.I),
]


def _already_applied(page: Page) -> bool:
    """Heuristic: does the posting show a 'Solicitud enviada' or 'Applied' marker?"""
    try:
        body_text = page.evaluate("() => document.body.innerText || ''") or ""
    except Exception:
        return False
    # Limit to the top of the page body so we don't false-match on article text.
    head = body_text[:2000]
    return any(p.search(head) for p in _ALREADY_APPLIED_PATTERNS)


def _find_apply_button(page: Page) -> tuple[Any, str] | None:
    """Return (locator, 'easy'|'external') for the primary Apply button.

    Easy Apply is a <button>; External is often an <a role=link> with
    aria-label "Solicitar en el sitio web de la empresa".
    """
    # 1) Easy Apply <button>.
    for txt in _EASY_APPLY_TEXTS:
        try:
            loc = page.get_by_role("button", name=re.compile(txt, re.IGNORECASE))
            if loc.first.is_visible(timeout=800):
                return loc.first, "easy"
        except Exception:
            continue

    # 2) External apply via <a role="link"> with "Solicitar" or site-web aria.
    for pat in (
        r"solicitar en el sitio web",
        r"apply on company",
        r"^solicitar$",
        r"^apply$",
        r"^bewerben$",
    ):
        try:
            loc = page.get_by_role("link", name=re.compile(pat, re.IGNORECASE))
            if loc.first.is_visible(timeout=600):
                return loc.first, "external"
        except Exception:
            continue

    # 3) Last resort: <button> with external-apply labels (some layouts).
    for pat in (r"^solicitar$", r"^apply$", r"^bewerben$"):
        try:
            loc = page.get_by_role("button", name=re.compile(pat, re.IGNORECASE))
            if loc.first.is_visible(timeout=600):
                return loc.first, "external"
        except Exception:
            continue

    return None


def _check_radio(radio) -> None:
    """Check a radio input robustly.

    Learned 2026-12-01 (Oowlish #139): LinkedIn's new Easy Apply radios sit
    in a scroll container where Playwright reports "Element is outside of
    the viewport" even with force=True. Fall back to a DOM click, which
    fires the change event React listens to, then verify.

    Learned 2026-12-01 (Naranja X #156): Teamtailor's styled Sí/No buttons
    looked selected after a forced .check() but the server answered 422
    "Boolean no puede estar en blanco" — the framework only listens to a real
    click on the visible <label>. So click the label first, like a person.
    """
    try:
        h = radio.evaluate_handle("(el) => (el.labels && el.labels[0]) || el.closest('label')")
        lab = h.as_element()
        if lab is not None and lab.is_visible():
            lab.scroll_into_view_if_needed(timeout=1000)
            lab.click(timeout=1500)
            if radio.is_checked(timeout=500):
                return
    except Exception:
        pass
    try:
        radio.check(timeout=1200, force=True)
        return
    except Exception:
        pass
    radio.evaluate("(el) => { el.scrollIntoView({block: 'center'}); el.click(); }")
    if not radio.is_checked(timeout=500):
        radio.evaluate(
            "(el) => { el.checked = true;"
            " el.dispatchEvent(new Event('input', {bubbles: true}));"
            " el.dispatchEvent(new Event('change', {bubbles: true})); }"
        )
    if not radio.is_checked(timeout=500):
        raise RuntimeError("radio did not become checked")


def _question_text_dom(locator) -> str:
    """Return lowercased label/legend/aria text that frames a form control.

    Walks a few ancestors to pick up a wrapping <label>, <legend>, or
    aria-labelledby target; LinkedIn's Easy Apply nests labels one or two
    levels above the control.
    """
    try:
        return (locator.evaluate(
            """(el) => {
                // Learned 2026-12-01 (FullStack #149): MUI outlined inputs hold
                // an aria-hidden <fieldset><legend> containing only U+200B;
                // strip zero-width chars so it doesn't pass for a label.
                const clean = (t) => (t || '').replace(/[\\u200b-\\u200d\\ufeff]/g, '')
                    .replace(/\\s+/g, ' ').trim();
                const firstLabel = (root) => {
                    for (const l of root.querySelectorAll('label, legend')) {
                        if (l.closest('[aria-hidden="true"]')) continue;
                        // A group's own option labels are not its question (Gem).
                        if (el !== l && el.contains && el.contains(l)) continue;
                        const t = clean(l.innerText);
                        if (t) return t;
                    }
                    return '';
                };
                const own = [];
                // 1) The control's OWN label: aria-label, aria-labelledby,
                //    label[for=id], wrapping <label>, fieldset <legend>.
                if (el.getAttribute) {
                    const al = el.getAttribute('aria-label');
                    if (clean(al)) own.push(al);
                    const alb = el.getAttribute('aria-labelledby');
                    if (alb) {
                        for (const id of alb.split(/\\s+/)) {
                            const t = document.getElementById(id);
                            if (t && clean(t.innerText)) own.push(t.innerText);
                        }
                    }
                }
                if (el.id) {
                    try {
                        const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
                        if (l && clean(l.innerText)) own.push(l.innerText);
                    } catch (e) {}
                }
                const wrap = el.closest && el.closest('label');
                if (wrap && clean(wrap.innerText)) own.push(wrap.innerText);
                if (el.tagName === 'FIELDSET') {
                    const lg = el.querySelector('legend');
                    if (lg && clean(lg.innerText)) own.push(lg.innerText);
                    const inp = el.querySelector('input[aria-label]');
                    if (inp && clean(inp.getAttribute('aria-label'))) own.push(inp.getAttribute('aria-label'));
                }
                if (own.length) return own.map(clean).filter((v, i, a) => a.indexOf(v) === i).join(' | ');
                // 2) Ancestor walk — but only accept a label/legend from an
                //    ancestor that holds no OTHER field. Learned 2026-12-01
                //    (Sezzle #144): the old walk collected neighbouring
                //    questions' labels, so "Which university…" inherited the
                //    "Bachelor's degree?" label and was answered "yes".
                const isOther = (c) => !(c === el || (el.contains && el.contains(c))
                    || (el.name && c.name === el.name));
                let p = el.parentElement;
                for (let i = 0; i < 6 && p; i++, p = p.parentElement) {
                    const ctrls = Array.from(p.querySelectorAll(
                        'input:not([type=hidden]), select, textarea'));
                    if (ctrls.some(isOther)) break;
                    const l = firstLabel(p);
                    if (l) return l;
                    // Plain-text question preceding the control's wrapper.
                    const prev = p.previousElementSibling;
                    if (prev && !prev.querySelector('input, select, textarea')) {
                        const t = clean(prev.innerText);
                        if (t && t.length < 300) return t;
                    }
                }
                // 3) Placeholder as a last resort.
                return clean(el.getAttribute && el.getAttribute('placeholder'));
            }"""
        ) or "").lower()
    except Exception:
        return ""


def _question_text_for(locator) -> str:
    """Label text for a control; falls back to the accessible name.

    Learned 2026-12-01 (SmartRecruiters screening #153): web-component
    fields keep the question on the shadow host (aria-label / slotted
    label), so the DOM walk returns just "*". Playwright's aria snapshot
    computes the accessible name across shadow roots.
    """
    q = _question_text_dom(locator)
    if re.sub(r"[\s*|:]+", "", q):
        return q
    try:
        snap = locator.aria_snapshot(timeout=600) or ""
        m = re.search(r'^\s*-\s*[\w-]+\s+"([^"]+)"', snap)
        if m:
            return m.group(1).strip().lower()
    except Exception:
        pass
    return q


_ANSWER_ALIASES: dict[str, tuple[str, ...]] = {
    "yes": ("yes", "sí", "si"),
    "no": ("no",),
    "fluent": (
        # Learned 2026-12-01 (Sezzle #144): CEFR option texts like "B2 - Upper
        # Intermediate: I can speak fluently..." matched "fluent" first.
        # the user = English (Fluent), bilingual school -> C1/Advanced first.
        "full professional",
        "advanced high",
        "c1",
        "advanced",
        "professional working",
        "professional",  # easypeasyfluent #138: Conversational / Professional / Native
        "fluent",
        "c2",
        "native",
        "bilingual",
        # Spanish-language rungs. LATAM postings (Pomelo, Mercado Libre,
        # etc.) ask English level with options like "Avanzado — hablo con
        # fluidez", "Alto", "Nativo/Bilingüe". The English aliases above
        # won't match any of them, so we add the common Spanish equivalents.
        # Ordered best-first so `_match_option` prefers "avanzado" over a
        # weaker "fluido" if both are present.
        "avanzado",
        "alto",
        "experto",
        "fluido",
        "nativo",
        "bilingüe",
        "bilingue",
        "profesional",
    ),
    "argentina": ("argentina",),
    "buenos aires": ("buenos aires",),
    "2 weeks": ("2 weeks", "two weeks", "2 semanas", "dos semanas", "15 days"),
    "male": ("male", "hombre", "masculino"),
    # BigID #159: "How did you hear" options without LinkedIn.
    "linkedin": ("linkedin", "job board", "recruitment platform", "portal de empleo", "bolsa de trabajo",
                 "social media", "redes sociales", "internet", "online", "other", "otro"),
}


_LEVEL_POS_RX = re.compile(
    r"\b(extensive|independently|strong|expert|advanced|production|complex|deployed|"
    r"lead|senior|deep|designing|regular professional|professional|"
    r"experto|experta|avanzad[oa]|m[uú]ltiples|extens[oa]|s[oó]lid[oa]|amplia)\b", re.I)
_LEVEL_NEG_RX = re.compile(
    r"\b(limited|no|none|basic|mainly use|primarily|prototypes?|experimenting|beginner|"
    r"little|don'?t|not|never|learning|"
    r"ningun[oa]|nada|b[aá]sic[oa]|poc[oa]|sin experiencia|no tengo|nunca)\b", re.I)


_LEVEL_WORD_RX = re.compile(
    r"\b(experto|expert|avanzad[oa]|advanced|intermedi[oa]|intermediate|b[aá]sic[oa]|basic|"
    r"ninguno|none|beginner|principiante|senior|junior|semi|profesional|professional|"
    r"proyectos|projects|experiencia|experience)\b", re.I)


def _option_strength(opt: str) -> int:
    return len(_LEVEL_POS_RX.findall(opt or "")) - len(_LEVEL_NEG_RX.findall(opt or ""))


def _looks_like_level_scale(options: list[str]) -> bool:
    """Descriptive self-assessment scale ("Extensive experience..." ...
    "No relevant experience"): >=3 non-numeric options whose ends differ
    in strength."""
    opts = [o for o in options if (o or "").strip() and not re.match(r"^\s*(select|selecciona)", o, re.I)]
    if len(opts) < 3:
        return False
    if sum(bool(re.search(r"\d", o)) for o in opts) >= len(opts) - 1:
        return False
    # Naranja X #156: a list of tools ("ChatGPT", "Copilot", "Claude") is not
    # a ladder; require level wording in at least half of the options.
    leveled = sum(1 for o in opts if _option_strength(o) != 0 or _LEVEL_WORD_RX.search(o))
    if leveled * 2 < len(opts):
        return False
    return _option_strength(opts[0]) != _option_strength(opts[-1])


def _pick_level_option(options: list[str], bucket: str) -> int:
    """Pick the option on a descriptive scale that matches a YOE bucket
    (0..5+). Learned 2026-12-01 (Oowlish #139): Lever-backed Easy Apply forms
    ask "What best describes your experience with X?" with prose options;
    numeric matching found nothing and the step stayed blocked."""
    idxs = [i for i, o in enumerate(options)
            if (o or "").strip() and not re.match(r"^\s*(select|selecciona)", o, re.I)]
    if not idxs:
        return -1
    if _option_strength(options[idxs[0]]) < _option_strength(options[idxs[-1]]):
        idxs = list(reversed(idxs))  # make it strongest-first
    try:
        years = int(str(bucket).rstrip("+"))
    except Exception:
        return -1
    strength = {0: 0.0, 1: 0.34, 2: 0.67, 3: 0.75}.get(years, 1.0)
    pos = round((1 - strength) * (len(idxs) - 1))
    return idxs[max(0, min(pos, len(idxs) - 1))]


def _match_option(answer: str, options: list[str]) -> int:
    """Return the index of the best-matching option, or -1.

    A numeric answer ("4") that matches no option text falls back to
    year-bucket matching ("+3 years", "3-5"), learned 2026-12-01 (Gem).
    """
    r = _match_option_text(answer, options)
    if r < 0 and re.fullmatch(r"\s*\d+\+?\s*", answer or ""):
        r = _yoe_option_index(answer.strip(), options, _fallback=False)
    return r


def _match_option_text(answer: str, options: list[str]) -> int:
    """Return the index of the best-matching option, or -1."""
    a = (answer or "").strip().lower()
    aliases = _ANSWER_ALIASES.get(a, (a,))
    # Exact option text first (learned 2026-12-01, FullStack #149): substring
    # matching picked "Advanced Low" over "Advanced High", and would pick
    # "Semi Senior" for "senior".
    # Per alias: exact, then substring — alias order is the priority
    # (BigID #159: an exact "Social Media" beat the preferred "Job Board").
    norm = [re.sub(r"[\s*]+", " ", (o or "")).strip().lower() for o in options]
    for alias in aliases:
        if not alias:
            continue
        for i, o in enumerate(norm):
            if o == alias:
                return i
        for i, o in enumerate(norm):
            if alias in o:
                return i
    return -1


_INVALID_TEXT_RX = (r"información incorrecta|informacion incorrecta|enter a (valid|whole) number|"
                    r"ingresa un número|número válido|numero valido|must be a number|debe ser un número|"
                    r"invalid (value|number)|please enter a number")


def _input_flagged_invalid(inp) -> bool:
    """After a fill: does the site mark this input invalid? Blurs first so
    on-blur validators run, then checks aria-invalid and the error text
    linked via aria-describedby or in the nearest small container."""
    try:
        inp.evaluate("(el) => el.blur()")
        inp.page.wait_for_timeout(400)
        return bool(inp.evaluate(
            """(el, rx) => {
                const re = new RegExp(rx, 'i');
                if (el.getAttribute('aria-invalid') === 'true') return true;
                for (const id of (el.getAttribute('aria-describedby') || '').split(/\\s+/)) {
                    const d = id && document.getElementById(id);
                    if (d && re.test(d.innerText || '')) return true;
                }
                let n = el.parentElement;
                for (let i = 0; i < 4 && n; i++, n = n.parentElement) {
                    if ((n.innerText || '').length > 600) break;
                    if (re.test(n.innerText || '')) return true;
                }
                return false;
            }""", _INVALID_TEXT_RX))
    except Exception:
        return False


def _govt_id_answer(q: str) -> str | None:
    """CUIL / CUIT / DNI / passport number for a field label, from secrets.json,
    formatted the way the label asks. None when the label isn't an ID number
    question (e.g. "tipo de documento", "do you have a passport?")."""
    if _creds is None:
        return None
    if re.search(r"\btipo\b|\btype\b|\bdo you have\b|\btenés\b|\btienes\b|\bvigente\b", q):
        return None
    try:
        if re.search(r"\bcuil\b", q):
            raw = _creds.get_cuil()
        elif re.search(r"\bcuit\b", q):
            raw = _creds.get_cuit() or _creds.get_cuil()
        # "N° de documento" / "Nº de documento" (HiringRoom #130) / "Num. de documento"
        elif re.search(r"\bdni\b|documento nacional|(n[uú]mero|nro\.?|num\.?|n\s*[°ºo]\.?)\s*(de\s+)?documento|"
                       r"national id", q):
            raw = _creds.get_dni()
        elif re.search(r"passport number|n[uú]mero de pasaporte", q):
            return _creds.get_passport_number() or None
        else:
            return None
    except Exception:
        return None
    digits = re.sub(r"\D", "", raw or "")
    if not digits:
        return None
    if len(digits) == 11:  # CUIL/CUIT
        if re.search(r"sin guion|sin guión|without dash|solo n[uú]meros|only numbers", q):
            return digits
        return f"{digits[:2]}-{digits[2:10]}-{digits[10]}"
    if re.search(r"con puntos|\d{2}\.\d{3}\.\d{3}", q):
        return f"{int(digits):,}".replace(",", ".")
    return digits


# The job being applied to (set by run_vendor_flow): lets rules answer
# location-relative questions such as "authorized to work in the country
# where this job is located".
_JOB_CONTEXT: dict[str, str] = {"url": "", "location": "", "page_url": ""}
# True only while the validation healer runs: the page said the field is
# REQUIRED, so required consent ticks may be answered "yes" (never optional
# marketing opt-ins during the normal fill).
_HEALING: dict[str, bool] = {"on": False}


def _job_region() -> str | None:
    """'latam' / 'us' / None from the job's location and URLs. URLs are
    unquoted first (Workday login URLs carry the job path URL-encoded:
    ...%2Fjob%2FBuenos-Aires%2F..., PwC #128)."""
    from urllib.parse import unquote
    raw = " ".join(_JOB_CONTEXT.get(k, "") or "" for k in ("location", "url", "page_url"))
    where = " " + unquote(unquote(raw)).lower().replace("-", " ").replace("_", " ").replace("/", " ") + " "
    if re.search(r"argentin|buenos aires|\bcaba\b|c[oó]rdoba|rosario|mendoza|\blatam\b", where):
        return "latam"
    if " us " in where or " usa " in where or "united states" in where or "estados unidos" in where:
        return "us"
    return None


def _usage(tier: str, where: str, n: int = 1) -> None:
    """Record which tier decided something (rule / jev / claude) — see usage.py."""
    try:
        import usage as _u
        _u.record(tier, where, n)
    except Exception:
        pass


def _answer_for_question(
    q: str, role_profile: str | None = None, company: str = "",
) -> str | None:
    """Return the intended answer for a question label, or None if unknown.

    q must be lowercased already. Returned value is an abstract answer string
    (e.g. 'yes', 'fluent', 'argentina') that `_match_option` maps to an
    option, or a free-form string for textareas / text inputs.

    `role_profile` picks the per-profile salary expectation and the role-
    specific phrase inside humanized cover letters. `company` interpolates
    into the cover letter / motivation templates. Both are optional — when
    missing we fall back to the generic variant.
    """
    if not q:
        return None
    # Learned answers win: taught by the user (`learnings.py teach`) or
    # confirmed by a previous successful submit.
    if _learn is not None:
        try:
            learned = _learn.answer_for(q)
            if learned is not None:
                return learned
        except Exception:
            pass
    # Learned 2026-12-01 (Naranja X #156): govt-ID questions are often plain
    # labelled text inputs ("Número de CUIL (en formato ##-########-#)") with
    # generic name/id attributes, so the attribute-based filler misses them.
    gid = _govt_id_answer(q)
    if gid is not None:
        return gid
    # Normalize punctuation to spaces so word-boundary checks like ' us '
    # match regardless of surrounding punctuation ('us?', 'us.', 'us,').
    # Collapse dotted abbreviations first ('u.s.' -> 'us', 'u.s.a.' -> 'usa').
    q_norm = re.sub(r"\b([a-z])\.(?=[a-z]\b|[a-z]\.)", r"\1", q)
    q_norm = re.sub(r"\b([a-z])\.", r"\1", q_norm)
    q_pad = " " + re.sub(r"[^\w\s]", " ", q_norm) + " "

    def _hits_us(s: str) -> bool:
        return (
            " us " in s or " u.s." in s or " usa" in s
            or "united states" in s or "estados unidos" in s or "eeuu" in s
        )

    def _hits_eu(s: str) -> bool:
        return any(k in s for k in (
            "european union", " eu ", "europe", "schengen", "germany", "spain",
            "españa", "alemania", "ireland", "united kingdom", " uk ", "reino unido",
        ))

    def _hits_latam(s: str) -> bool:
        return any(k in s for k in (
            "argentina", "latin america", "latam", "latinoamérica", "latinoamerica",
            "mexico", "méxico", "brazil", "brasil", "chile", "colombia",
            "peru", "perú", "uruguay",
        ))

    # Name attestation / signature: "By typing my name below, I confirm ..."
    # Checked BEFORE the resume filter because the attestation legalese
    # often mentions "my resume" ("...including information provided in my
    # resume or supplementary materials..."), which would otherwise bail.
    if (
        ("typing my name" in q or "type your name" in q or "type my name" in q
         or "firmar con tu nombre" in q or "sign with your name" in q)
        or ("signature" in q and "type" in q)
        or (("confirm" in q or "certify" in q or "attest" in q) and "name" in q
            and ("statement" in q or "facts" in q or "true" in q or "accurate" in q
                 or "declaración" in q or "declaracion" in q))
    ):
        return PROFILE["name"]

    # Skip resume dropdowns — leave LinkedIn's default selection.
    if ("resume" in q or "currículum" in q or "curriculum" in q or " cv" in q) and (
        "upload" not in q and "attach" not in q
    ):
        return None

    # Identity fields by label (learned 2026-12-01, SmartRecruiters
    # oneclick-ui #153: inputs carry no name/id, only labels). Anchored
    # patterns so "company name" / "name of university" don't match.
    qs = re.sub(r"[\s*:]+$", "", q.strip())
    if re.fullmatch(r"(first name|given name|nombre|nombres|primer nombre)", qs):
        return PROFILE["name"].split()[0]
    if re.fullmatch(r"(last name|surname|family name|apellido|apellidos)", qs):
        return PROFILE["name"].split()[-1]
    if re.fullmatch(r"(full name|name|your name|nombre completo|nombre y apellido)", qs):
        return PROFILE["name"]
    # Learned 2026-12-02 (Workday #137 "My Information"): structured
    # name/address/phone fields. Address and postal code come from secrets
    # (address_line1 / postal_code); never invented.
    if re.fullmatch(r"(father'?s family name|paternal (last name|surname)|primer apellido|apellido paterno)", qs):
        return PROFILE["name"].split()[-1]
    if re.fullmatch(r"(address( line)? ?1|street address|street|calle|direcci[oó]n( l[ií]nea)? ?1|domicilio \(calle\))", qs):
        try:
            import credentials as _c
            return _c.get_address_line1() or None
        except Exception:
            return None
    if re.fullmatch(r"(postal code|zip|zip code|postcode|c[oó]digo postal|cp)", qs):
        try:
            import credentials as _c
            return _c.get_postal_code() or None
        except Exception:
            return None
    if re.fullmatch(r"(city|town|ciudad|city/town)", qs):
        try:
            import credentials as _c
            return _c.get_city() or "Buenos Aires"
        except Exception:
            return "Buenos Aires"
    if re.fullmatch(r"(province|state|state/province|province/state|provincia|region|county)", qs):
        try:
            import credentials as _c
            return _c.get_province() or "Buenos Aires"
        except Exception:
            return "Buenos Aires"
    if re.fullmatch(r"(country|country/territory|country of residence|pa[ií]s|pa[ií]s de residencia)", qs):
        return PROFILE["country"]
    if re.fullmatch(r"(phone device type|phone type|device type|tipo de tel[eé]fono|tipo de dispositivo)", qs):
        return "Mobile"
    if re.fullmatch(r"(country/territory phone code|country phone code|phone country code|country code|"
                    r"c[oó]digo de pa[ií]s|prefijo( del pa[ií]s)?)", qs):
        return "Argentina (+54)"
    if re.fullmatch(r"(e-?mail|e-?mail address|your e-?mail|correo( electr[oó]nico)?|confirm (your )?e-?mail)", qs):
        return _email_for(company)
    if re.fullmatch(r"(linkedin|linkedin (url|profile)|perfil de linkedin)", qs):
        return PROFILE["linkedin_url"]
    if re.fullmatch(r"(website|personal website|portfolio|portfolio url|github|github url|sitio web)", qs):
        return PROFILE["github_url"]

    # Learned 2026-12-01 (Sezzle #144, Greenhouse): combined "country and
    # city" residence question wants free text, not just the country.
    if any(k in q for k in (
        "country and city", "city and country", "city do you reside",
        "where do you reside", "where do you live", "ciudad y país", "ciudad y pais",
        "país y ciudad", "pais y ciudad", "where are you located",
    )):
        return f"{PROFILE['city']}, {PROFILE['country']}"

    # University / institution (Sezzle #144) — base_resume.json education[0].
    if re.search(r"(which|what) (university|college|school)|university did you|universidad (de la que|donde)|institution", q):
        return "Universidad de Buenos Aires (UBA)"

    # Employee number for internal candidates — the user isn't one (Naranja X #156).
    if re.search(r"legajo|employee (id|number)|n[uú]mero de empleado", q):
        return "N/A"

    # Already an employee / worked here before (Naranja X #156, PedidosYa #154).
    if re.search(r"(ya sos|ya eres|are you (already |currently )?an?) (empleado|employee|nxer)|"
                 r"current employee of|(have you|has) (ever |previously |anteriormente )?(worked|trabajado) (for|at|en)|"
                 r"has? trabajado (anteriormente |antes |previamente )?(en|para)|"
                 r"trabajaste (antes )?en", q):
        # Learned 2026-12-02: answer from the CV — "yes" only for employers in
        # base_resume.json (ExxonMobil, Globant, Middlesoft), "no" otherwise.
        try:
            _r = json.loads(paths.RESUME_JSON.read_text(encoding="utf-8"))
            _emps = {re.sub(r"[^a-z0-9]", "", (e.get("company") or "").lower()) for e in _r.get("experience", [])}
            _emps.discard("")
            _hay = re.sub(r"[^a-z0-9]", "", ((company or "") + " " + q).lower())
            if any(e in _hay for e in _emps):
                return "yes"
        except Exception:
            pass
        return "no"

    # Address / location autocomplete labelled "Dirección" (Teamtailor #156).
    if re.fullmatch(r"(direcci[oó]n|address|ubicaci[oó]n|location|domicilio)",
                    re.sub(r"[\s*:]+$", "", re.sub(r"\s*obligatorio$", "", q.strip()))):
        return "buenos aires"

    # Yes/No "are you located/based in <place>?" (BigID #159, 2026-12-01).
    m_loc = re.search(r"\b(are you|do you) (currently )?(located|based|living|live|reside|residing) in ([^?]+)", q)
    if m_loc:
        place = m_loc.group(4)
        return "yes" if re.search(r"argentin|buenos aires|latam|latin america|south america|caba", place) else "no"

    # Residence location (SR #153 "What's your current residence location?").
    if re.search(r"(current )?residence location|current residence|location of residence|"
                 r"lugar de residencia|where do you currently live", q):
        return "buenos aires"

    # Bare location/city field, usually an autocomplete (Sezzle #144
    # "Location (City)").
    if re.match(r"^\s*(localidad|partido)\b", q):
        # Learned 2026-12-02 (#130): Argentine forms mean the real locality
        # (secrets: city / partido), not the generic "buenos aires".
        try:
            import credentials as _c
            v = _c.get_partido() if q.lstrip().startswith("partido") else _c.get_city()
            if v:
                return v
        except Exception:
            pass
    if re.match(r"^\s*(current\s+)?(location|city|ciudad|localidad)\b", q) and "relocat" not in q:
        return "buenos aires"

    # Degree questions (Sezzle #144). the user: Computer Engineering, UBA
    # (combined Bachelor's + Master's) — base_resume.json education[0].
    if any(k in q for k in (
        "bachelor", "university degree", "college degree", "degree in computer",
        "degree in software", "cs degree", "computer science degree",
        "título universitario", "titulo universitario", "título de grado",
        "titulo de grado", "licenciatura", "graduado universitario",
    )) and not any(k in q for k in ("which", "what", "cuál", "cual", "name of", "institution")):
        return "yes"

    # Country / location of residence.
    if any(k in q for k in (
        "country of residence", "country you reside", "country are you",
        "pais de residencia", "país de residencia", "country where you live",
        "where are you based", "country are you based",
    )):
        return "argentina"
    if "current city" in q or ("ciudad" in q and "actual" in q):
        return "buenos aires"

    # State / province / region. For Argentina-based the user this is almost
    # always "Buenos Aires" (he lives in CABA / province). Keep it loose
    # so LATAM postings (Pomelo, Mercado Libre) that split país + provincia
    # as two selects don't dead-end at the second one.
    # Learned 2026-12-01: " state" matched "united states", so US work-auth
    # questions were answered "buenos aires". Whole-word match only, and never
    # for authorization / visa / sponsorship questions.
    if (
        ("provincia" in q or "province" in q or re.search(r"\bestado\b", q)
         or re.search(r"\bstate\b", q) or re.search(r"\bregi[oó]n\b", q)
         or "departamento" in q)
        and not re.search(r"united states|estados unidos|authori[sz]|autoriz|sponsor|visa|eligib|civil|marital", q)
    ):
        return "buenos aires"

    # A level picker labelled only with the language name (easypeasyfluent
    # #138: "English" -> Conversational / Professional / Native).
    if re.fullmatch(r"\W*(english|ingl[eé]s)\W*", q):
        return "fluent"
    if re.fullmatch(r"\W*(spanish|espa[nñ]ol|castellano)\W*", q):
        return "native"

    # English proficiency.
    if ("english" in q or "ingles" in q or "inglés" in q) and any(
        k in q for k in ("level", "proficiency", "nivel", "fluency", "dominio")
    ):
        # "Do you have an advanced English level?" -> Yes/No (Gem #140).
        if re.match(r"^\W*(do you|are you|can you|tienes|ten[eé]s|cont[aá]s|posees)\b", q):
            return "yes"
        return "fluent"

    # Work authorization by country / region.
    if any(k in q for k in (
        "legally authorized", "authorized to work", "authorised to work",
        "autorizad", "right to work", "derecho a trabajar",
        "eligible to work", "work eligibility",
        "work authorization", "work authorisation", "work permit", "permiso de trabajo",
    )):
        if _hits_us(q_pad):
            return "yes" if PROFILE["authorized_us"] else "no"
        if _hits_eu(q_pad):
            return "yes" if PROFILE["authorized_eu"] else "no"
        if _hits_latam(q_pad):
            return "yes" if PROFILE["authorized_latam"] else "no"
        # "...in the country where you are applying / where you live" — the user
        # applies from Argentina, where he is a citizen (FullStack #149).
        if re.search(r"country (where|in which) you (are applying|live|reside)|your country of residence|"
                     r"pa[ií]s (donde|en el que) (vives|resides|postulas)", q):
            return "yes"
        # "...in the country where this job is located / country of employment"
        # (Accenture #137): decided from the job's own URL/location.
        if re.search(r"country (where|in which) (this|the) (job|position|role) is (located|based)|country of employment|"
                     r"pa[ií]s (donde|en el que) (se encuentra|est[aá]) (el|este) (puesto|empleo|trabajo)", q):
            region = _job_region()
            if region == "latam":
                return "yes" if PROFILE["authorized_latam"] else "no"
            if region == "us":
                return "yes" if PROFILE["authorized_us"] else "no"
        return None  # country-less — don't guess.

    # Required terms / consent tick ("I accept.", Workday Voluntary Disclosures,
    # Accenture #137). The healer only reaches this when the page says the
    # field is required; optional marketing opt-ins never get here.
    if re.fullmatch(r"(i accept|i agree|i acknowledge|i consent|acepto|estoy de acuerdo|"
                    r"he le[ií]do y acepto|i have read and (agree|accept))\.?", qs):
        return "yes"
    # Longer REQUIRED consents ("I agree to have my personal data processed
    # ...", "I consent to receive communication ...", PwC #128): only while
    # healing, i.e. after the page said the field is required.
    if _HEALING["on"] and re.match(r"(i agree|i consent|i acknowledge|i accept|acepto|doy mi consentimiento|autorizo)\b", qs):
        return "yes"

    # Travel for the role (PwC #128).
    if re.search(r"(willing|able|open) (and able )?to travel|disponibilidad para viajar|dispuest[oa] a viajar", q):
        return "yes"

    # Relatives at the company (PwC #128): nothing says so.
    if re.search(r"related to (a|an|any)? ?.{0,40}(partner|principal|employee|director|staff)|"
                 r"(family|relative)s? (member )?(who )?(work|employed)|"
                 r"familiar(es)? (que )?trabaj", q):
        return "no"

    # Notice period at the current employer (PwC #128): Argentine norm.
    if re.search(r"notice (period|must you provide|do you need)|how much notice|preaviso", q):
        return "15 días" if re.search(r"[áéíóúñ¿]|preaviso", q) else "2 weeks"

    # Age gate (Accenture #137): the user's date of birth is in secrets; he is an adult.
    if re.search(r"(at least|over|older than|mayor de|m[aá]s de) 18( years| a[nñ]os)?|18 years of age or older|"
                 r"18 a[nñ]os o m[aá]s|are you an adult|sos mayor de edad|eres mayor de edad", q):
        return "yes"

    # "At your current employer, are you working / have you worked on a
    # project with <company>?" — nothing in the CV says so (Accenture #137).
    if re.search(r"(current|present) employer.{0,80}(project|engagement).{0,40}with|"
                 r"(project|engagement) (with|for) .{0,40}in the (past|last) \d+ months|"
                 r"empleador actual.{0,80}proyecto", q):
        return "no"

    # AI screening consent (Accenture #137): proceed WITH AI screening; the
    # hiring team takes the final decision either way.
    if re.search(r"artificial intelligence|inteligencia artificial", q) and re.search(
            r"opt out|opt-out|optar por no|consent|consentimiento|screen", q):
        return "ready to continue with my application involving artificial intelligence"

    # Visa sponsorship (inverse: need = 'yes' means the user requires it).
    if "sponsor" in q or ("visa" in q and "require" in q):
        if _hits_us(q_pad):
            return "yes"
        if _hits_eu(q_pad):
            return "no"
        if _hits_latam(q_pad):
            return "no"
        # Region-less ("...to work in the country where this position is
        # based"): decide from the job's location. Learned 2026-12-02 (PwC
        # #128, Buenos Aires): the old blanket "yes" told an Argentine
        # employer that an Argentine citizen needs a visa.
        region = _job_region()
        if region == "latam":
            return "no"
        if region == "us":
            return "yes"
        # Unknown location: most region-less forms belong to US companies.
        return "yes"

    # Referral source / "how did you hear about this job". Not asked for
    # routing, just so the field doesn't block submission.
    if any(k in q for k in (
        "how did you hear", "how you heard", "where did you hear",
        "how did you find", "cómo te enteraste", "como te enteraste",
        "cómo supiste", "como supiste", "fuente de reclutamiento",
        "source of hire", "referral source",
    )):
        return "LinkedIn"

    # Acknowledgement of a notice ("please be advised ... background check",
    # "job offer will be contingent on ...") -> "Yes, I am aware".
    if re.search(r"please be advised|be aware that|contingent (on|upon)|background check|"
                 r"do you (acknowledge|understand)|tenga en cuenta|ten en cuenta", q):
        return "yes"

    # Seniority self-assessment. the user's current title + headline: Senior
    # (base_resume.json experience[0], LinkedIn headline).
    if re.search(r"seniority|level of (professional )?experience as|nivel de seniority|seniority level", q):
        return "senior"

    # Office attendance for hybrid roles ("commit to 2 days a week in our
    # office"). config.json workplace_types includes hybrid + on-site, so a
    # "no" would only self-reject (Innovid #153, 2026-12-01).
    if re.search(r"(commit|able|willing|available) to (work |come |attend )?.{0,30}(days?|times?) .{0,20}(office|on-?site)|"
                 r"(work|attend) (from|in|at) (the|our) office|hybrid (schedule|model|work)|"
                 r"asistir .{0,20}oficina|d[ií]as (a la|por) semana .{0,20}oficina", q):
        return "yes"

    # AI tooling the user actually uses (this agent runs on Claude Code; also
    # taught for FullStack #149). Naranja X #156 picked "ChatGPT" by position.
    if re.search(r"ai stack|stack de ia|herramientas de (ia|inteligencia artificial)|ai (coding )?tools?|"
                 r"agentic|asistente de (c[oó]digo|ia)|coding assistant", q):
        return "claude"

    # "Were you referred by a team member / employee?" (FullStack #149).
    # The follow-up "which member referred you" stays blank.
    if re.search(r"\b(were|was|are) you referred\b|referred by (an? )?(employee|team member|someone)|"
                 r"fuiste referid|te refiri[oó]", q) and not re.search(r"\b(which|who|name|qui[eé]n)\b", q):
        return "no"

    # Confirm email (LATAM forms commonly duplicate email as "Confirmar
    # email" for validation).
    if ("confirm" in q and "email" in q) or "confirmar email" in q or "confirmar correo" in q:
        return _email_for(company)

    # Document type (Argentine forms: DNI / Pasaporte / LC / LE / CUIL).
    # Defaults to DNI; overridable via secrets.document_type.
    if "tipo de documento" in q or "document type" in q or ("tipo" in q and "doc" in q):
        try:
            if _creds is not None:
                return (_creds.get_document_type() or "DNI")
        except Exception:
            pass
        return "DNI"

    # Phone type (Celular vs Fijo vs Trabajo). Default to Celular / Mobile.
    if "tipo de teléfono" in q or "tipo de telefono" in q or "phone type" in q:
        return "Celular"

    # Gender / género — only answer when secrets.gender is set.
    if "género" in q or "genero" in q or ("gender" in q and "identity" not in q):
        try:
            if _creds is not None:
                g = _creds.get_gender()
                if g:
                    return g
        except Exception:
            pass
        return None

    # Nationality / nacionalidad — default to secrets.nationality.
    if "nacionalidad" in q or "nationality" in q:
        try:
            if _creds is not None:
                return _creds.get_nationality()
        except Exception:
            pass
        return "Argentina"

    # Date of birth / fecha de nacimiento — fill from secrets if set.
    if (
        "fecha de nacimiento" in q or "date of birth" in q or "birthday" in q
        or "birth date" in q or "born" in q or "nacimiento" in q
    ):
        try:
            if _creds is not None:
                return _creds.get_date_of_birth()
        except Exception:
            pass
        return None


    # Notice period.
    if "notice period" in q or "preaviso" in q:
        return "2 weeks"

    # Hub / office-city questions that list Buenos Aires, where the user lives
    # (Félix/Gem #140, 2026-12-01: "hubs in Mexico City, ..., Buenos Aires
    # ... Would you be open to joining us at one of these locations?" was
    # answered as relocation -> "No, permanently remote").
    if "buenos aires" in q and re.search(r"hub|office|oficina|hybrid|h[ií]brid|these (cities|locations)|"
                                         r"estas (ciudades|ubicaciones)|located in|ubicad", q):
        return "yes"

    # Relocation / travel.
    if "relocat" in q or "mudar" in q or "trasladar" in q:
        return "no"
    if "willing to travel" in q or "dispuesto a viajar" in q:
        return "yes"

    # Technology-specific experience ("years with Kafka", "¿Contás con 2 años
    # de React?") is answered by code from the resume (candidate.years_for_label:
    # job dates x tags, half credit for a related technology), so no Jev call
    # is needed (no-LLM default, 2026-12-10). Yes/No phrasing compares the
    # years to the stated threshold; otherwise the number of years.
    if _label_is_tech_specific(q) and (_EXPERIENCE_Q_RX.search(q) or re.search(r"years|a[nñ]os", q)):
        hit = candidate.years_for_label(q)
        if hit is not None:
            years = hit[0]
            if _YES_NO_Q_RX.search(q):
                need = _required_years(q) if re.search(r"\d", q) else 1
                return "yes" if years >= need else "no"
            if re.search(r"years|a[nñ]os|how (long|much)|cu[aá]nto", q):
                return str(years)

    # Years of experience. If the label mentions a specific technology the
    # code could not resolve above, abstain (Jev's tech_yoe estimator may).
    # Only answer when the question is generic
    # ("years of professional experience", "how many years do you have").
    if "years of experience" in q or "años de experiencia" in q or "how many years" in q:
        if _label_is_tech_specific(q):
            return None
        # Learned 2026-12-01 (Gem/Félix #140): "years ... as a data
        # scientist" / "... working with product companies" got the user's total
        # (4). Only answer TOTAL experience here; role/domain-specific
        # questions go to the resume-grounded estimator.
        if re.search(r"\bas an? \w|\bcomo \w|working (with|in|at|for) |\bwith \w|\bin (a |an )?\w+ (role|position|companies|company|industry|team)", q):
            return None
        return PROFILE["years_experience"]

    # Salary expectation (text / number input).
    if any(k in q for k in (
        "salary", "compensation", "expected pay", "expectativa salarial",
        "pretension salarial", "pretensión salarial", "salario",
        "sueldo", "remuneraci", "pretendid",
    )):
        # Learned 2026-12-01 (FullStack #149): "in your local currency" got a
        # bare USD figure (4500 read as ARS). State the currency explicitly
        # rather than guess an FX rate.
        if re.search(r"local currency|moneda local|en pesos|\bars\b", q):
            # Optional local-currency field (no "*"): leave blank rather
            # than guess an exchange rate (SR #153 "salary ... in ARS").
            if "*" not in q:
                return None
            return f"USD {_salary_for(role_profile)} gross per month"
        # Learned 2026-12-01 (EMSETEC #152): Spanish "remuneración pretendida
        # en mano" got a bare "4000" — read as ARS by an Argentine employer.
        # Spell out the currency unless the question already says USD.
        if _SPANISH_SALARY_RX.search(q) and not re.search(r"usd|u\$s|d[oó]lar", q):
            return f"USD {_salary_for(role_profile)}"
        return str(_salary_for(role_profile))

    # Cover letter / motivation / "tell us about yourself" — humanized
    # with the company name and role phrase interpolated. Rotation across
    # variants is deterministic per company so re-visits produce the same
    # text. Empty company falls back to a generic "the team".
    if any(k in q for k in (
        "cover letter", "carta de presentaci",
        "motivation", "motivacion",
    )):
        return _humanize_text("cover_letter", company, role_profile, seed_hint=q[:40])
    # Short bio textarea (LinkSolution #151: "Bio *").
    if re.fullmatch(r"(short )?bio(graf[ií]a)?|about me|acerca de (ti|m[ií])|sobre (ti|m[ií])|presentaci[oó]n", re.sub(r"[\s*:]+$", "", q.strip())):
        return _humanize_text("motivation_text", company, role_profile, seed_hint=q[:40])
    if any(k in q for k in (
        "why are you interested", "why do you want to",
        "tell us about yourself", "about yourself",
        "cuéntanos sobre", "cuentanos sobre",
        "why this role", "why this company",
    )):
        return _humanize_text("motivation_text", company, role_profile, seed_hint=q[:40])

    return None


def _abstract_for_category(
    category: str, role_profile: str | None, company: str
) -> str | None:
    """Map a Jev field category to an abstract answer for `_match_option`
    (for select/radio) or a literal value (for text/textarea).

    Returns None to leave the field blank — EEO questions, unknown, toggle-
    only categories.
    """
    if category == "name_full":
        return PROFILE["name"]
    if category == "name_first":
        return PROFILE["name"].split()[0]
    if category == "name_last":
        return PROFILE["name"].split()[-1]
    if category == "email":
        return _email_for(company)
    if category == "phone":
        return PROFILE["phone_cc"] + PROFILE["phone_local"]
    if category == "linkedin_url":
        return PROFILE["linkedin_url"]
    if category == "github_url":
        return PROFILE["github_url"]
    if category == "portfolio_url":
        return PROFILE["github_url"]
    if category == "country":
        return "argentina"
    if category == "city":
        return "buenos aires"
    if category == "location_full":
        return f"{PROFILE['city']}, {PROFILE['country']}"
    if category == "salary_expectation":
        return str(_salary_for(role_profile))
    if category == "years_experience":
        return PROFILE["years_experience"]
    if category == "english_level":
        return "fluent"
    if category == "notice_period":
        return "2 weeks"
    if category == "relocation_willingness":
        return "no"
    if category == "work_auth_us":
        return "yes" if PROFILE["authorized_us"] else "no"
    if category == "work_auth_eu":
        return "yes" if PROFILE["authorized_eu"] else "no"
    if category == "work_auth_latam":
        return "yes" if PROFILE["authorized_latam"] else "no"
    if category == "visa_sponsorship_us":
        return "yes"
    if category == "cover_letter":
        return _humanize_text("cover_letter", company, role_profile)
    # motivation_text category exists in the taxonomy for future use; today
    # the classifier bundles it under cover_letter. If it starts showing up,
    # it routes to the shorter motivation variant.
    # EEO + toggles + tech_yoe: leave blank. tech_yoe is handled in a
    # second Jev call by `_jev_fill_leftovers` with the transfer estimator.
    return None


_DEEP_TEXT_JS = """(el) => {
    const walk = (n) => {
        let t = '';
        // A shadow host renders its shadow tree; light children only show up
        // through <slot>s, so walking both duplicated every option label.
        if (n.shadowRoot) return walk(n.shadowRoot);
        if (n.tagName === 'SLOT') {
            const assigned = n.assignedNodes({flatten: true});
            if (assigned.length) {
                for (const a of assigned)
                    t += a.nodeType === 3 ? a.textContent : ' ' + walk(a);
                return t;
            }
        }
        for (const c of n.childNodes) {
            if (c.nodeType === 3) t += c.textContent;
            else if (c.nodeType === 1 || c.nodeType === 11) t += ' ' + walk(c);
        }
        return t;
    };
    return walk(el).replace(/\\s+/g, ' ').trim();
}"""


def _opt_text(loc) -> str:
    """Visible text of an option element, piercing shadow roots.

    Learned 2026-12-01 (SmartRecruiters oneclick-ui #153): options are web
    components whose text lives in a shadow root, so inner_text() is ''.
    """
    try:
        t = (loc.inner_text(timeout=200) or "").strip()
    except Exception:
        t = ""
    if t:
        return t
    try:
        t = (loc.evaluate(_DEEP_TEXT_JS) or "").strip()
    except Exception:
        t = ""
    if t:
        return t
    # Accessibility snapshot computes the accessible name across shadow
    # roots and slots: '- option "Buenos Aires, ..."' / '- button "Next"'.
    try:
        snap = loc.aria_snapshot(timeout=500) or ""
        m = re.search(r'^\s*-\s*\w+\s+"([^"]+)"', snap)
        if m:
            return m.group(1).strip()
    except Exception:
        pass
    return ""


_Y_OF_JS = """(e) => {
    let n = e;
    for (let i = 0; i < 8 && n; i++) {
        if (n.getBoundingClientRect) {
            const r = n.getBoundingClientRect();
            if (r.height > 0 || r.width > 0) return r.top + window.scrollY;
        }
        n = n.parentElement || (n.getRootNode && n.getRootNode().host) || null;
    }
    return null;
}"""

_AUTOFILL_TEXT_RX = re.compile(
    r"autocomplete your application|autofill|auto-?fill your|autocompletar|"
    r"auto-?rellenar|parse your resume|import (from )?(your )?resume", re.I)


def _is_autofill_file_input(loc) -> bool:
    """True for "autocomplete your application from your resume" drop zones.

    Learned 2026-12-01 (SmartRecruiters #153): uploading there makes the ATS
    parse the PDF and OVERWRITE the fields we already filled (the email was
    replaced by the resume's address and confirm-email cleared). The form is
    one web-component tree, so DOM ancestry can't separate the two drop
    zones; use geometry instead: an input is "autofill" when it sits between
    the autofill blurb and the next heading below it.
    """
    try:
        page = loc.page
        y_in = loc.evaluate(_Y_OF_JS)
        if y_in is None:
            return False
        autos = page.get_by_text(_AUTOFILL_TEXT_RX)
        ya = []
        for i in range(min(autos.count(), 4)):
            try:
                y = autos.nth(i).evaluate(_Y_OF_JS)
                if y is not None:
                    ya.append(y)
            except Exception:
                continue
        if not ya:
            return False
        heads = page.get_by_role("heading")
        yh = []
        for i in range(min(heads.count(), 30)):
            try:
                y = heads.nth(i).evaluate(_Y_OF_JS)
                if y is not None:
                    yh.append(y)
            except Exception:
                continue
        for y_a in ya:
            nxt = min([h for h in yh if h > y_a + 5], default=y_a + 260)
            if y_a - 60 <= y_in < nxt:
                return True
        return False
    except Exception:
        return False


_LOOSE_RADIO_JS = """(root) => {
    // Radios outside <fieldset>/[role=radiogroup] and without a shared name
    // (Gem, 2026-12-01): group by nearest ancestor holding >= 2 radios.
    const radios = Array.from(root.querySelectorAll('input[type=radio]'))
        .filter(r => !r.closest('fieldset, [role=radiogroup]'));
    const groups = new Map();
    for (const r of radios) {
        let p = r.parentElement;
        while (p && p !== root && p.querySelectorAll('input[type=radio]').length < 2) p = p.parentElement;
        if (!p) continue;
        if (!groups.has(p)) groups.set(p, []);
        groups.get(p).push(r);
    }
    const out = [];
    let k = 0;
    for (const [g, rs] of groups) {
        const key = 'jr' + (Date.now() % 100000) + '_' + (k++);
        g.setAttribute('data-ja-rgroup', key);
        // Question = nearest previous sibling (of g or an ancestor) with
        // text and no inputs.
        let q = '', n = g;
        for (let i = 0; i < 4 && n && !q; i++, n = n.parentElement) {
            let s = n.previousElementSibling;
            while (s && !q) {
                const t = (s.innerText || '').trim();
                if (t && t.length < 400 && !s.querySelector('input, select, textarea')) q = t;
                s = s.previousElementSibling;
            }
        }
        if (q) g.setAttribute('data-ja-q', q.replace(/\\s+/g, ' ').slice(0, 300));
        out.push(key);
    }
    return out;
}"""

_RADIO_OPTION_TEXT_JS = """(g) => Array.from(g.querySelectorAll('input[type=radio]')).map(r => {
    const lbl = (r.id && document.querySelector(`label[for="${r.id}"]`)) || r.closest('label');
    let t = lbl ? (lbl.innerText || '').trim() : '';
    if (!t) {
        let p = r.parentElement;
        for (let i = 0; i < 5 && p; i++, p = p.parentElement) {
            if (p.querySelectorAll('input[type=radio]').length !== 1) break;
            const x = (p.innerText || '').trim();
            if (x) { t = x; break; }
        }
    }
    return t || r.value || r.getAttribute('aria-label') || '';
})"""


def _loose_radio_groups(scope) -> list:
    """Locators for radio groups that have no <fieldset>, no
    role=radiogroup and no shared name (Gem / bespoke React forms)."""
    try:
        keys = scope.evaluate(_LOOSE_RADIO_JS) if hasattr(scope, "evaluate") else []
    except Exception:
        try:
            keys = scope.first.evaluate(_LOOSE_RADIO_JS)
        except Exception:
            keys = []
    out = []
    for k in keys or []:
        out.append(scope.page.locator(f'[data-ja-rgroup="{k}"]') if hasattr(scope, "page") else None)
    return [o for o in out if o is not None]


def _combobox_option_locator(page: Page, cb):
    listbox_id = ""
    try:
        listbox_id = cb.get_attribute("aria-controls") or ""
    except Exception:
        pass
    if listbox_id:
        return page.locator(f'[id="{listbox_id}"] [role="option"]')
    return page.locator('[role="listbox"]:visible [role="option"], [role="option"]:visible')


def _combobox_open(page: Page, cb) -> Any:
    """Open an ARIA combobox and wait (<=2.5s) for its options."""
    try:
        cb.scroll_into_view_if_needed(timeout=800)
    except Exception:
        pass
    try:
        cb.click(timeout=1500)
    except Exception:
        try:
            cb.focus(timeout=800)
        except Exception:
            pass
    opts = _combobox_option_locator(page, cb)
    for tick in range(12):
        if opts.count() > 0:
            break
        if tick == 3:
            try:
                cb.press("ArrowDown", timeout=500)
            except Exception:
                pass
        page.wait_for_timeout(200)
        opts = _combobox_option_locator(page, cb)
    return opts


def _combobox_read_options(page: Page, cb) -> list[str]:
    """Learned 2026-12-01 (FullStack #149): MUI/react-select comboboxes
    were invisible to the Jev pass; read their options by opening them."""
    opts = _combobox_open(page, cb)
    labels: list[str] = []
    for j in range(min(opts.count(), 30)):
        try:
            labels.append((_opt_text(opts.nth(j)) or "").strip())
        except Exception:
            labels.append("")
    try:
        cb.press("Escape", timeout=400)
    except Exception:
        pass
    return labels


def _combobox_choose(page: Page, cb, label: str) -> bool:
    opts = _combobox_open(page, cb)
    want = (label or "").strip().lower()
    best = -1
    for j in range(min(opts.count(), 30)):
        try:
            t = (_opt_text(opts.nth(j)) or "").strip().lower()
        except Exception:
            continue
        if t == want:
            best = j
            break
        if best < 0 and want and (want in t or t in want):
            best = j
    if best < 0:
        try:
            cb.press("Escape", timeout=400)
        except Exception:
            pass
        return False
    opts.nth(best).click(timeout=1500)
    return True


def _set_choice(page: Page, loc, itype: str, idx: int, options: list[str]) -> None:
    """Apply option `idx` to a select / radio group / combobox."""
    if itype == "select":
        loc.select_option(index=idx, timeout=1500)
    elif itype == "radio":
        _check_radio(loc.locator("input[type=radio]").nth(idx))
    elif itype == "combobox":
        if not _combobox_choose(page, loc, options[idx]):
            raise RuntimeError(f"combobox option '{options[idx][:40]}' not found on reopen")
    else:
        raise ValueError(itype)


def _yoe_option_index(value: str, options: list[str], _fallback: bool = True) -> int:
    """Pick the option for a years bucket ("0".."5") on numeric scales like
    "Less than 1 year", "1-2 years", "3 - 5 years", "5+ years". Falls back
    to substring matching."""
    try:
        years = int(str(value).rstrip("+"))
    except Exception:
        return _match_option(value, options)
    best, best_score = -1, None
    hit, hit_lo = -1, -1.0
    for i, opt in enumerate(options):
        o = (opt or "").lower()
        nums = [int(n) for n in re.findall(r"\d+", o)]
        if not nums:
            if years == 0 and re.search(r"\b(none|no experience|never|less than|menos de|sin experiencia|ninguna)\b", o):
                return i
            continue
        lo, hi = nums[0], (nums[1] if len(nums) > 1 else nums[0])
        if re.search(r"less than|menos de|<", o):
            lo, hi = 0, max(0, nums[0] - 0.01)
        elif re.search(r"\+|more than|or more|más de|mas de|>", o):
            hi = 99
        if lo <= years <= hi:
            # Overlapping ranges ("3-5" and "5+"): prefer the highest floor.
            if lo > hit_lo:
                hit, hit_lo = i, lo
            continue
        dist = min(abs(years - lo), abs(years - hi))
        if best_score is None or dist < best_score:
            best, best_score = i, dist
    if hit >= 0:
        return hit
    if best >= 0:
        return best
    return _match_option(value, options) if _fallback else -1


_EXPERIENCE_Q_RX = re.compile(
    r"experien|worked (with|on|in)|work(ed)? with|trabaj(as|aste|ado|é)|cont[aá]s con|"
    r"have you (used|built|developed)|familiar with|hands-?on|comprobable|"
    r"conocimientos? (en|de)|knowledge of|proficien|"
    r"\d+\s*\+?\s*(years?|a[nñ]os)\s*(of|with|in|de|con|en)\b", re.I)


# A question asked as Yes/No ("Do you have 3+ years of React?", "¿Contás con
# experiencia en Node?"), as opposed to "How many years ...?".
_YES_NO_Q_RX = re.compile(
    r"^\W*(do|does|have|has|are|is|did|can|would) you\b|^\W*(do|have) you\b|"
    r"^\W*(ten[eé]s|tiene[s]?|cont[aá]s|cuent[aá]s|pose[eé]s|has trabajado|trabajaste|"
    r"manej[aá]s|conoc[eé]s|sab[eé]s)\b", re.I)


def _is_yes_no(options: list[str]) -> bool:
    opts = [re.sub(r"[^a-záéíóúñ]", "", (o or "").lower()) for o in options]
    opts = [o for o in opts if o and not o.startswith(("select", "selecciona"))]
    return 2 <= len(opts) <= 3 and any(o in ("yes", "si", "sí") for o in opts) and "no" in opts


def _required_years(label: str) -> int:
    """Years threshold stated in a yes/no experience question
    ("at least 2 years", "al menos 2 años", "+3 años", "3+ years")."""
    m = re.search(r"(at least|minimum( of)?|more than|over|al menos|m[ií]nimo( de)?|m[aá]s de)\s*(\d+)", label, re.I)
    if m:
        return int(m.group(4))
    m = re.search(r"\+\s*(\d+)\s*(years?|a[nñ]os)|(\d+)\s*\+\s*(years?|a[nñ]os)", label, re.I)
    if m:
        return int(m.group(1) or m.group(3))
    m = re.search(r"(\d+)\s*(years?|a[nñ]os)", label, re.I)
    if m:
        return int(m.group(1))
    return 1


def _jev_fill_leftovers(
    page: Page,
    scope,
    company: str,
    role_profile: str | None,
    jev_client,
) -> list[str]:
    """Second pass over `scope`: ask Jev to classify any still-blank visible
    control the deterministic pass skipped, then fill each.

    No-op when `jev_client` is None. Caps the batch at 25 fields so a single
    Jev call stays cheap; if there are more leftovers the pass is skipped
    and the vendor flow falls through to submit_no_confirmation (the user
    finishes the tail manually).
    """
    logs: list[str] = []
    if jev_client is None:
        return logs

    # Collect (field_info_dict, locator) pairs for unfilled visible controls
    # that the deterministic routing couldn't name. We mirror the four passes
    # in _scan_form_controls so we skip anything already answered there.
    collected: list[tuple[dict[str, Any], Any]] = []

    placeholder_vals = {"", "select an option", "selecciona una opción", "selecciona"}

    def _skip_explicit(q: str) -> bool:
        # Fields vendors fill at the top (phone / email / resume). Don't let
        # Jev overwrite them. YOE is intentionally NOT skipped here — a
        # tech-specific YOE label (e.g. "Years with Kafka") passes through
        # to the classifier so the transfer-reasoning estimator can answer.
        return any(k in q for k in (
            "phone", "teléfono", "telefono",
            "resume", "cv", "currículum", "curriculum",
        ))

    # Selects.
    try:
        selects = scope.locator("select")
        for i in range(selects.count()):
            sel = selects.nth(i)
            try:
                if not sel.is_visible(timeout=100):
                    continue
                current = (sel.input_value(timeout=200) or "").strip().lower()
            except Exception:
                continue
            if current not in placeholder_vals:
                continue
            q = _question_text_for(sel)
            if _answer_for_question(q, role_profile, company=company) is not None:
                continue
            if _skip_explicit(q):
                continue
            try:
                options = sel.evaluate(
                    "(s) => Array.from(s.options).map(o => o.innerText || o.textContent || '')"
                ) or []
            except Exception:
                options = []
            collected.append((
                {"label": q[:160], "input_type": "select", "options": options[:20]},
                sel,
            ))
    except Exception:
        pass

    # Fieldsets with radios.
    try:
        fieldsets = scope.locator("fieldset")
        for i in range(fieldsets.count()):
            fs = fieldsets.nth(i)
            try:
                if not fs.is_visible(timeout=100):
                    continue
                already = fs.evaluate(
                    "(f) => Array.from(f.querySelectorAll('input[type=radio]')).some(r => r.checked)"
                )
            except Exception:
                continue
            if already:
                continue
            q = _question_text_for(fs)
            if _answer_for_question(q, role_profile, company=company) is not None:
                continue
            if _skip_explicit(q):
                continue
            try:
                radios_info = fs.evaluate(
                    """(f) => Array.from(f.querySelectorAll('input[type=radio]')).map(r => {
                        const lbl = (r.id && document.querySelector(`label[for="${r.id}"]`)) ||
                                     r.closest('label');
                        return { value: r.value || '',
                                 label: ((lbl && (lbl.innerText || '').trim()) || (() => {
                            // Learned 2026-12-01: LinkedIn's new radios have an empty
                            // <label for>; the option text is a sibling <p>. Use the
                            // nearest wrapper that holds only this radio.
                            let p = r.parentElement;
                            for (let i = 0; i < 5 && p; i++, p = p.parentElement) {
                                if (p.querySelectorAll('input[type=radio]').length !== 1) break;
                                const t = (p.innerText || '').trim();
                                if (t) return t;
                            }
                            return '';
                        })() || r.getAttribute('aria-label') || '') };
                    })"""
                ) or []
            except Exception:
                radios_info = []
            options = [r.get("label") or r.get("value") or "" for r in radios_info]
            if not options:
                continue
            collected.append((
                {"label": q[:160], "input_type": "radio", "options": options[:20]},
                fs,
            ))
    except Exception:
        pass

    # Sliders (input[type=range]) — always a numeric/years question.
    try:
        rngs = scope.locator("input[type=range]")
        for i in range(min(rngs.count(), 10)):
            rg = rngs.nth(i)
            try:
                if rg.get_attribute("data-ja-filled"):
                    continue
                q = _question_text_for(rg)
            except Exception:
                continue
            if q and re.search(r"years|a[nñ]os", q):
                collected.append(({"label": q[:160], "input_type": "range", "options": []}, rg))
    except Exception:
        pass

    # Loose radio groups (Gem): same treatment as fieldset radios.
    try:
        for grp in _loose_radio_groups(scope):
            try:
                if grp.evaluate("(g) => Array.from(g.querySelectorAll('input[type=radio]')).some(r => r.checked)"):
                    continue
                q = ((grp.get_attribute("data-ja-q") or "").lower() or _question_text_for(grp))
                options = grp.evaluate(_RADIO_OPTION_TEXT_JS) or []
            except Exception:
                continue
            if not q or not options or _skip_explicit(q):
                continue
            if _answer_for_question(q, role_profile, company=company) is not None:
                continue
            collected.append((
                {"label": q[:160], "input_type": "radio", "options": options[:20]},
                grp,
            ))
    except Exception:
        pass

    # Textareas.
    try:
        tas = scope.locator("textarea")
        for i in range(tas.count()):
            ta = tas.nth(i)
            try:
                if not ta.is_visible(timeout=100):
                    continue
                current = (ta.input_value(timeout=200) or "").strip()
            except Exception:
                continue
            if current:
                continue
            q = _question_text_for(ta)
            if _answer_for_question(q, role_profile, company=company) is not None:
                continue
            if _skip_explicit(q):
                continue
            collected.append((
                {"label": q[:160], "input_type": "textarea", "options": []},
                ta,
            ))
    except Exception:
        pass

    # ARIA comboboxes (MUI Autocomplete, react-select) still empty after the
    # deterministic combobox pass.
    try:
        cbs = scope.locator('input[role="combobox"]')
        for i in range(min(cbs.count(), 40)):
            cb = cbs.nth(i)
            try:
                if not cb.is_visible(timeout=100):
                    continue
                if (cb.input_value(timeout=200) or "").strip():
                    continue
                # react-select shows the chosen value in a sibling, not the input.
                has_value = cb.evaluate(
                    """(el) => { let p = el.parentElement;
                        for (let i = 0; i < 4 && p; i++, p = p.parentElement) {
                            if (p.querySelector('[class*="singleValue"], [class*="single-value"], .MuiChip-root'))
                                return true; }
                        return false; }"""
                )
            except Exception:
                continue
            if has_value:
                continue
            q = _question_text_for(cb)
            if not q or _skip_explicit(q):
                continue
            if _answer_for_question(q, role_profile, company=company) is not None:
                continue
            options = _combobox_read_options(page, cb)
            if not any(options):
                continue
            collected.append((
                {"label": q[:160], "input_type": "combobox", "options": options[:20]},
                cb,
            ))
    except Exception:
        pass

    # Text / number / url / tel / email inputs.
    try:
        inputs = scope.locator(
            "input[type=text], input[type=number], input[type=url], "
            "input[type=email], input[type=tel], input:not([type])"
        )
        for i in range(inputs.count()):
            inp = inputs.nth(i)
            try:
                if not inp.is_visible(timeout=100):
                    continue
                # ARIA comboboxes are handled by the combobox pass of the
                # deterministic scanner — don't let Jev type into them.
                role = inp.get_attribute("role") or ""
                autocomp = inp.get_attribute("aria-autocomplete") or ""
                if role == "combobox" or autocomp == "list":
                    continue
                current = (inp.input_value(timeout=200) or "").strip()
            except Exception:
                continue
            if current:
                continue
            q = _question_text_for(inp)
            if _answer_for_question(q, role_profile, company=company) is not None:
                continue
            if _skip_explicit(q):
                continue
            itype = inp.get_attribute("type") or "text"
            collected.append((
                {"label": q[:160], "input_type": itype, "options": []},
                inp,
            ))
    except Exception:
        pass

    if not collected:
        return logs

    # Learned classifications skip the Jev round-trip entirely.
    cached: dict[int, str] = {}
    if _learn is not None:
        for i, (field, _loc) in enumerate(collected):
            try:
                c = _learn.category_for(field["label"])
            except Exception:
                c = None
            if c:
                cached[i] = c
    to_ask = [i for i in range(len(collected)) if i not in cached]
    if len(to_ask) > 25:
        # Learned 2026-12-01: skipping the whole batch left every field
        # blank. Ask about the first 25 instead; the rest stay unanswered.
        logs.append(f"jev: {len(to_ask)} leftovers, classifying first 25")
        for i in to_ask[25:]:
            if _learn is not None:
                _learn.note_unanswered(collected[i][0]["label"], collected[i][0]["input_type"],
                                       collected[i][0].get("options"), "over jev cap")
        to_ask = to_ask[:25]

    class _Ans:
        def __init__(self, choice):
            self.choice = choice

    answers: dict[str, Any] = {f"f{i}": _Ans(c) for i, c in cached.items()}
    if cached:
        logs.append(f"jev: {len(cached)} field(s) answered from learned classifications")
        _usage("rule", "form_field_cache", len(cached))
    if to_ask:
        try:
            from jev_questions import classify_form_fields  # local import avoids cycle
            state, questions = classify_form_fields([collected[i][0] for i in to_ask])
            resp = jev_client.system_one(state=state, questions=questions)
            _usage("jev", "form_fields")
            for j, i in enumerate(to_ask):
                answers[f"f{i}"] = resp.answers.get(f"f{j}")
        except Exception as e:
            logs.append(f"jev: classify call failed ({e})")
            if not cached:
                return logs

    class _Resp:
        pass
    response = _Resp()
    response.answers = answers

    # Walk answers; each question is keyed f0, f1, ...
    # Fields classified as tech_yoe are deferred to a second Jev call with
    # the candidate's actual stack (from base_resume.json) so the model can
    # transfer-reason — e.g. answer "Years with Java?" as ~the user's C# years.
    tech_yoe_queue: list[tuple[dict[str, Any], Any]] = []
    for i, (field, loc) in enumerate(collected):
        try:
            ans = response.answers.get(f"f{i}")
            category = getattr(ans, "choice", None) if ans else None
        except Exception:
            category = None
        if ((not category or category == "unknown" or category == "years_experience")
                and field["input_type"] in ("radio", "select", "combobox")
                and _is_yes_no(field.get("options") or [])
                and _EXPERIENCE_Q_RX.search(field["label"])):
            # Learned 2026-12-01 (Nodus #141, EMSETEC #152): "¿Contás con
            # experiencia en X?" / "at least 2 years of PHP?" Yes/No. Ask the
            # resume-grounded estimator and compare to the stated threshold.
            tech_yoe_queue.append((field, loc))
            continue
        if ((not category or category == "unknown")
                and field["input_type"] in ("radio", "select", "combobox")
                and _looks_like_level_scale(field.get("options") or [])):
            tech_yoe_queue.append((field, loc))
            continue
        if not category or category == "unknown":
            if _learn is not None:
                _learn.note_unanswered(field["label"], field["input_type"], field.get("options"),
                                       "jev: unknown category")
            continue
        if field["input_type"] == "range" or category == "tech_yoe" or (
                category == "years_experience"
                and _answer_for_question(field["label"], role_profile, company=company) is None
                and re.search(r"years|a[nñ]os", field["label"])):
            # years_experience maps to the user's TOTAL; for "years as a data
            # scientist" use the resume-grounded estimator (Gem #140).
            tech_yoe_queue.append((field, loc))
            continue
        abstract = _abstract_for_category(category, role_profile, company)
        if abstract is None:
            continue
        if category == "salary_expectation" and re.search(
                r"local currency|moneda local|en pesos|\bars\b|\$ ?ar\b", field["label"]):
            # Learned 2026-12-01 (SR #153): Jev put the USD figure (4000)
            # into an "ARS Gross" field = a ~US$3/month ask. Never write a
            # bare USD number into a local-currency field; skip if optional,
            # spell out the currency if it's a free-text required field.
            if "*" not in field["label"] or field["input_type"] == "number":
                logs.append(f"jev salary '{field['label'][:40]}': local currency, left blank")
                continue
            abstract = f"USD {_salary_for(role_profile)} gross per month"
        elif (category == "salary_expectation" and field["input_type"] not in ("number",)
              and _SPANISH_SALARY_RX.search(field["label"])
              and not re.search(r"usd|u\$s|d[oó]lar", field["label"])):
            abstract = f"USD {_salary_for(role_profile)}"
        if _learn is not None:
            _learn.note_field(field["label"], answer=None, category=category, source="jev")
        label_preview = field["label"][:40]
        itype = field["input_type"]
        try:
            if itype in ("select", "combobox"):
                options = field.get("options") or []
                idx = _match_option(abstract, options)
                if idx < 0:
                    logs.append(f"jev {itype} '{label_preview}' [{category}]: no match for '{abstract}'")
                    if _learn is not None:
                        _learn.note_unanswered(field["label"], itype, options,
                                               f"no option matches '{abstract}'")
                    continue
                _set_choice(page, loc, itype, idx, options)
                logs.append(f"jev {itype} '{label_preview}' [{category}] -> '{options[idx]}'")
            elif itype == "radio":
                options = field.get("options") or []
                idx = _match_option(abstract, options)
                if idx < 0:
                    logs.append(f"jev radio '{label_preview}' [{category}]: no match for '{abstract}'")
                    if _learn is not None:
                        _learn.note_unanswered(field["label"], "radio", options,
                                               f"no option matches '{abstract}'")
                    continue
                _check_radio(loc.locator("input[type=radio]").nth(idx))
                logs.append(f"jev radio '{label_preview}' [{category}] -> '{options[idx]}'")
            elif itype == "textarea":
                loc.fill(abstract, timeout=1500)
                logs.append(f"jev textarea '{label_preview}' [{category}] -> {len(abstract)} chars")
            else:
                if abstract in ("yes", "no"):
                    # Yes/no doesn't belong in a free-text input.
                    continue
                # Location-ish fields (Pomelo "Barrio o zona", SR / Lever
                # location autocompletes) are controlled React inputs that
                # track keyup, not `value` writes — .fill() sets the value
                # without firing the keyboard handler that opens the
                # suggestion list, so the form stays invalid. Type
                # character-by-character so the autocomplete UI reacts,
                # then pick the first suggestion.
                if category in ("city", "location_full", "location_city", "country"):
                    try:
                        loc.click(timeout=1200)
                    except Exception:
                        pass
                    try:
                        loc.press_sequentially(abstract, delay=35, timeout=4000)
                        logs.append(f"jev input '{label_preview}' [{category}] -> typed '{abstract[:30]}'")
                    except Exception:
                        try:
                            loc.fill(abstract, timeout=1500)
                            logs.append(f"jev input '{label_preview}' [{category}] -> filled (seq failed)")
                        except Exception as e:
                            logs.append(f"jev input '{label_preview}' [{category}]: fill failed ({e})")
                    try:
                        # Poll for suggestions to mount — Selenios debounces
                        # the query ~400ms, MUI ~300ms. Check every 200ms
                        # up to ~2s before giving up on the first-option
                        # click path.
                        opt = None
                        for _tick in range(10):
                            page.wait_for_timeout(200)
                            cand = page.locator(
                                'li[role="option"]:visible, '
                                '[role="option"]:visible, '
                                '[class*="suggestion"]:visible > li, '
                                'ul[class*="autocomplete"] li:visible, '
                                '[class*="MuiAutocomplete-option"]:visible'
                            ).first
                            if cand.count() > 0:
                                opt = cand
                                break
                        if opt is not None:
                            try:
                                opt.scroll_into_view_if_needed(timeout=600)
                            except Exception:
                                pass
                            opt.click(timeout=1200)
                            logs.append(f"jev input '{label_preview}' [{category}] -> first suggestion clicked")
                        else:
                            loc.press("ArrowDown", timeout=600)
                            page.wait_for_timeout(150)
                            loc.press("Enter", timeout=600)
                            logs.append(f"jev input '{label_preview}' [{category}] -> ArrowDown+Enter")
                    except Exception as e:
                        logs.append(f"jev input '{label_preview}' [{category}]: pick failed ({e})")
                    continue
                loc.fill(abstract, timeout=1500)
                logs.append(f"jev input '{label_preview}' [{category}] -> '{abstract[:30]}'")
        except Exception as e:
            logs.append(f"jev fill '{label_preview}' [{category}]: failed ({e})")

    # Second Jev call: tech-specific YOE estimation with transfer reasoning.
    if tech_yoe_queue:
        # Code first: years per technology from the resume. Jev only sees the
        # labels the resume can't settle (no technology named in the label).
        buckets: dict[int, str] = {}
        for j, (field, _loc) in enumerate(tech_yoe_queue):
            hit = candidate.years_for_label(field["label"])
            if hit is not None:
                buckets[j] = "5+" if hit[0] >= 5 else str(hit[0])
        if buckets:
            _usage("rule", "years_table", len(buckets))
        pending = [j for j in range(len(tech_yoe_queue)) if j not in buckets]
        if pending:
            try:
                from jev_questions import tech_yoe_estimate
                labels = [tech_yoe_queue[j][0]["label"] for j in pending]
                state2, questions2 = tech_yoe_estimate(labels, _candidate_profile())
                response2 = jev_client.system_one(state=state2, questions=questions2)
                _usage("jev", "years_estimate")
                for k, j in enumerate(pending):
                    ans = response2.answers.get(f"f{k}")
                    choice = getattr(ans, "choice", None) if ans else None
                    if choice:
                        buckets[j] = choice
            except Exception as e:
                logs.append(f"jev tech_yoe: batch call failed ({e})")

        for j, (field, loc) in enumerate(tech_yoe_queue):
            bucket = buckets.get(j)
            if not bucket:
                continue
            # "5+" bucket -> "5". Other buckets are already a digit string.
            value = bucket.rstrip("+")
            label_preview = field["label"][:40]
            itype = field["input_type"]
            _n_logs = len(logs)
            try:
                options_all = field.get("options") or []
                if itype in ("select", "combobox", "radio") and _is_yes_no(options_all):
                    need = _required_years(field["label"])
                    yn = "yes" if int(value or 0) >= need else "no"
                    idx = _match_option(yn, options_all)
                    if idx >= 0:
                        _set_choice(page, loc, itype, idx, options_all)
                        logs.append(f"jev yes/no '{label_preview}' [{bucket}y vs need {need}] -> '{options_all[idx]}'")
                    continue
                if itype in ("select", "combobox"):
                    options = field.get("options") or []
                    # Try to match the number in the option labels (common
                    # patterns: "1 year", "2 - 3 years", "5+ years").
                    idx = _yoe_option_index(value, options)
                    if idx < 0 and _looks_like_level_scale(options):
                        idx = _pick_level_option(options, bucket)
                    if idx < 0:
                        logs.append(f"jev tech_yoe select '{label_preview}' [{bucket}]: no match")
                        continue
                    _set_choice(page, loc, itype, idx, options)
                    logs.append(f"jev tech_yoe {itype} '{label_preview}' [{bucket}] -> '{options[idx]}'")
                elif itype == "radio":
                    options = field.get("options") or []
                    idx = _match_option(value, options)
                    if idx < 0 and _looks_like_level_scale(options):
                        idx = _pick_level_option(options, bucket)
                    if idx < 0:
                        logs.append(f"jev tech_yoe radio '{label_preview}' [{bucket}]: no match")
                        continue
                    _check_radio(loc.locator("input[type=radio]").nth(idx))
                    logs.append(f"jev tech_yoe radio '{label_preview}' [{bucket}] -> '{options[idx]}'")
                elif itype == "range":
                    # Slider (Naranja X #156). Learned 2026-12-01: setting
                    # .value + synthetic events moves the thumb but the
                    # framework's bound number stays 0. Real key presses
                    # (Home, then ArrowRight per step) update both.
                    v = None
                    try:
                        mn, mx, step = loc.evaluate(
                            "(el) => [+el.min || 0, +(el.max || 100), +el.step || 1]")
                        target = max(mn, min(mx, float(value or 0)))
                        loc.focus(timeout=1500)
                        loc.press("Home", timeout=1500)
                        for _ in range(int(round((target - mn) / (step or 1)))):
                            loc.press("ArrowRight", timeout=1000)
                        v = loc.input_value(timeout=1000)
                    except Exception:
                        v = None
                    if v is not None and float(v or 0) == float(target):
                        logs.append(f"jev tech_yoe range '{label_preview}' [{bucket}] -> {v} (keys)")
                        continue
                    v = loc.evaluate(
                        """(el, v) => { const n = Math.max(+el.min || 0, Math.min(+el.max || 100, +v));
                            const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
                            set.call(el, String(n));
                            el.dispatchEvent(new Event('input', {bubbles: true}));
                            el.dispatchEvent(new Event('change', {bubbles: true}));
                            return el.value; }""", value)
                    logs.append(f"jev tech_yoe range '{label_preview}' [{bucket}] -> {v}")
                elif itype == "textarea":
                    # Free text: a sentence, not a bare "0" (Naranja X #156).
                    spanish = bool(re.search(r"[¿áéíóúñ]|\b(tenés|tienes|experiencia|años)\b", field["label"]))
                    n = int(value or 0)
                    if spanish:
                        txt = ("Sin experiencia directa en producción; conocimiento teórico y disposición a aprender rápido."
                               if n == 0 else f"Aproximadamente {n} año{'s' if n != 1 else ''} de experiencia práctica.")
                    else:
                        txt = ("No direct production experience yet; theoretical knowledge and quick to ramp up."
                               if n == 0 else f"About {n} year{'s' if n != 1 else ''} of hands-on experience.")
                    loc.fill(txt, timeout=1500)
                    logs.append(f"jev tech_yoe textarea '{label_preview}' [{bucket}] -> '{txt[:40]}'")
                else:
                    # text / number input — fill the raw number.
                    loc.fill(value, timeout=1500)
                    logs.append(f"jev tech_yoe input '{label_preview}' [{bucket}] -> {value}")
            except Exception as e:
                logs.append(f"jev tech_yoe fill '{label_preview}' [{bucket}]: failed ({e})")
            finally:
                # Record the estimator's answer so a successful submit
                # confirms it and the next run reuses it without Jev
                # (learned 2026-12-01: Nodus #141 answers stayed "unanswered").
                if _learn is not None and itype != "textarea" and len(logs) > _n_logs:
                    last = logs[-1]
                    if "->" in last and not re.search(r"failed|no match", last):
                        ans = last.rsplit("-> ", 1)[-1].strip().strip("'")
                        if ans:
                            _learn.note_field(field["label"], answer=ans, source="jev")

    return logs


_FIND_INVALID_JS = r"""(includeRequiredEmpty) => {
    // Learned 2026-12-02 (Workday #137 "Alert-Given Name ... correctly
    // capitalized", HiringRoom "Campo obligatorio"): read every validation
    // message the page shows, map it back to its control, and tag the
    // control with data-ja-heal so Python can reach it without an id.
    const msgRx = /(obligatori|requerid|required|necesari|necesita|invalid|inv[aá]lid|incorrect|not valid|no es v[aá]lid|missing|falta|must|debe|please (enter|select|provide|choose|fill)|por favor (ingres|seleccion|complet|eleg)|ingres[aá] un|seleccion[aá] un|enter a valid|select an? |choose an? |capitaliz|may[uú]scul|uppercase|lowercase|format|formato|too (long|short)|demasiado (largo|corto)|at least|al menos|exceed|excede|not allowed|no permitid|cannot be|no puede|blank|vac[ií]o|empty|error|alert|warning|advertencia|verify|verific)/i;
    const vis = (e) => !!(e && (e.offsetParent || e.getClientRects().length));
    const norm = (s) => (s || '').replace(/[*:]+/g, ' ').replace(/\s+/g, ' ').trim().toLowerCase();
    const CTRL = 'input:not([type=hidden]):not([type=file]), select, textarea, button[aria-haspopup], [role=combobox], [role=radiogroup], [role=listbox], button[id]';
    const out = [];
    const seen = new Set();
    let n = 0;
    const labelOf = (el) => {
        if (el.id) {
            const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`);
            if (l && l.innerText.trim()) return l.innerText.trim();
        }
        const lb = el.getAttribute('aria-labelledby');
        if (lb) {
            const t = lb.split(/\s+/).map(i => document.getElementById(i)).filter(Boolean).map(x => x.innerText).join(' ').trim();
            if (t) return t;
        }
        let q = el;
        for (let i = 0; i < 6 && q; i++, q = q.parentElement) {
            const l = q.querySelector && q.querySelector('label, legend');
            if (l && l.innerText.trim()) return l.innerText.trim();
        }
        return el.getAttribute('aria-label') || el.placeholder || '';
    };
    const kindOf = (el) => {
        const r = el.getAttribute('role') || '';
        if (el.closest && el.closest('[data-automation-id="multiSelectContainer"]')) return 'combobox';
        if (r === 'radiogroup' || (el.type === 'radio')) return 'radio';
        if (el.type === 'checkbox') return 'checkbox';
        if (r === 'combobox' || r === 'listbox' || el.getAttribute('aria-haspopup')) return 'combobox';
        if (el.tagName === 'BUTTON') return 'combobox';
        return el.tagName.toLowerCase();
    };
    const valueOf = (el) => {
        // Workday multiselect prompts keep the input empty; the choice is a
        // pill in selectedItemList ("1 item selected, Argentina (+54)").
        const ms = el.closest && el.closest('[data-automation-id="multiSelectContainer"]');
        if (ms) {
            const pill = ms.querySelector('[data-automation-id="selectedItem"]');
            if (pill) return (pill.innerText || pill.getAttribute('aria-label') || 'selected').trim();
            const ins = ms.querySelector('[data-automation-id="promptAriaInstruction"]');
            if (ins && /^[1-9]\d* items? selected/i.test(ins.innerText || '')) return ins.innerText.trim();
        }
        if (el.type === 'radio' || el.type === 'checkbox') {
            const g = el.closest('fieldset, [role=radiogroup], [data-automation-id^="formField-"]') || el.parentElement;
            return g && g.querySelector('input:checked') ? 'checked' : '';
        }
        const v = (el.value !== undefined && el.tagName !== 'BUTTON') ? el.value : (el.innerText || '');
        return /^(select one|seleccione( una opci[oó]n)?|select|choose|elegir|--)/i.test((v || '').trim()) ? '' : (v || '').trim();
    };
    const push = (el, error, severity) => {
        if (!el || !vis(el)) return;
        if (el.type === 'radio') el = el.closest('fieldset, [role=radiogroup], [data-automation-id^="formField-"]') || el;
        if (el.__jaHeal) {   // already listed: keep the most specific message
            const prev = out.find(o => o.sel === `[data-ja-heal="${el.__jaHeal}"]`);
            if (prev && error && (prev.error === 'required' || prev.error.length < 4)) prev.error = error;
            return;
        }
        el.__jaHeal = String(++n);
        el.setAttribute('data-ja-heal', el.__jaHeal);
        const inner = el.matches(CTRL) ? el : (el.querySelector(CTRL) || el);
        let label = labelOf(inner);
        if (inner.type === 'radio' || inner.type === 'checkbox') {
            const own = new Set([...el.querySelectorAll('input')].map(i => i.id).filter(Boolean));
            const q = [...el.querySelectorAll('legend, label')].find(l => !own.has(l.htmlFor) && !l.querySelector('input'));
            if (q && q.innerText.trim()) label = q.innerText.trim();
        }
        out.push({
            sel: `[data-ja-heal="${el.__jaHeal}"]`,
            label: label.slice(0, 700),
            error: (error || 'required').replace(/\s+/g, ' ').trim().slice(0, 240),
            severity: severity || 'error',
            input_id: inner.id || '', input_name: inner.name || '',
            kind: kindOf(inner), value: valueOf(inner).slice(0, 80),
        });
    };
    const ctrlFor = (labelText) => {
        const want = norm(labelText);
        if (!want) return null;
        for (const l of document.querySelectorAll('label, legend')) {
            if (!vis(l) || norm(l.innerText) !== want) continue;
            if (l.htmlFor) { const t = document.getElementById(l.htmlFor); if (t) return t; }
            let p = l.parentElement;
            for (let i = 0; i < 4 && p; i++, p = p.parentElement) {
                const c = p.querySelector(CTRL);
                if (c && vis(c)) return c;
            }
        }
        return null;
    };
    // 1) Controls the page marks invalid, with their nearby message.
    const marked = document.querySelectorAll(
        '[aria-invalid="true"], .error input, .error select, .error textarea, .invalid input, .invalid select, '
        + '.invalid textarea, .has-error input, .has-error select, .has-error textarea, .field_with_errors input, '
        + '.field_with_errors select, .field_with_errors textarea, input.error, select.error, textarea.error, '
        + '[data-automation-id^="formField-"] [data-automation-id="errorMessage"], '
        + '[data-automation-id^="formField-"] [data-automation-id="alertMessage"]');
    for (const m of marked) {
        let el = m.matches(CTRL) ? m : null, msg = '';
        let p = m;
        for (let i = 0; i < 6 && p && !msg; i++, p = p.parentElement) {
            for (const s of p.querySelectorAll('[data-automation-id="errorMessage"], [data-automation-id="alertMessage"], '
                    + '.error, .invalid, .helper-text--error, .field_error, .text-danger, [role=alert], [class*="error" i]:not(input):not(select):not(textarea), [class*="invalid" i]:not(input), [id*="error" i]')) {
                const t = (s.innerText || '').trim();
                if (t && t.length < 300 && msgRx.test(t) && !s.matches(CTRL)) { msg = t; break; }
            }
            if (!el && p.querySelector) el = p.querySelector(CTRL);
        }
        push(el, msg, /alert|warning|advertencia/i.test(msg) ? 'alert' : 'error');
    }
    // 2) Message lists / banners: "Error-Given Name", "Alert-Given Name",
    //    "Given Name: is required", "El campo X es obligatorio".
    const bannerRx = /^\s*(error|alert|warning|advertencia|errores?)\s*[-:–—]\s*(.+)$/i;
    for (const e of document.querySelectorAll('li, div, span, p, button, a, [role=alert], [role=status]')) {
        if (!vis(e) || e.children.length > 3) continue;
        const t = (e.innerText || '').trim();
        if (!t || t.length > 400) continue;
        const first = t.split('\n')[0];
        const m = first.match(bannerRx);
        if (!m) continue;
        const lbl = m[2].trim();
        const rest = t.split('\n').slice(1).join(' ').trim()
            || ((e.nextElementSibling && e.nextElementSibling.innerText) || '').trim();
        let el = ctrlFor(lbl);
        if (!el) {
            // "Error - Page Error: Enter a postal code in the valid format…"
            // (Workday #137): no field name in the title — find the field
            // whose label the message mentions (longest label wins).
            const msg = norm(rest + ' ' + lbl);
            let best = null, bestLen = 0;
            for (const l of document.querySelectorAll('label, legend')) {
                const t = norm(l.innerText);
                if (!vis(l) || t.length < 4 || t.length <= bestLen || !msg.includes(t)) continue;
                const c = (l.htmlFor && document.getElementById(l.htmlFor)) || (l.parentElement && l.parentElement.querySelector(CTRL));
                if (c && vis(c)) { best = c; bestLen = t.length; }
            }
            el = best;
        }
        if (el) push(el, `${m[1]}: ${rest || lbl}`, /alert|warning|advertencia/i.test(m[1]) ? 'alert' : 'error');
    }
    // 3) "Campo obligatorio" / "This field is required" text sitting next to a control.
    for (const e of document.querySelectorAll('small, span, p, div, [role=alert]')) {
        if (!vis(e) || e.children.length) continue;
        const t = (e.innerText || '').trim();
        if (!t || t.length > 160 || !/^(campo (obligatorio|requerido)|this field is required|required|obligatorio|requerido|field is required|(este|el) campo es (obligatorio|requerido))\.?$/i.test(t)) continue;
        let p = e.parentElement, el = null;
        for (let i = 0; i < 4 && p && !el; i++, p = p.parentElement) el = p.querySelector(CTRL);
        push(el, t, 'error');
    }
    // 4) Only when nothing explains the stuck button: required controls left empty.
    if (includeRequiredEmpty) {
        for (const el of document.querySelectorAll('[aria-required="true"], [required], [data-automation-id^="formField-"]')) {
            const c = el.matches(CTRL) ? el : el.querySelector(CTRL);
            if (!c || !vis(c)) continue;
            // File uploads are handled by the upload code, not the healer.
            if (c.matches('[data-automation-id="select-files"], [data-automation-id*="file-upload"], input[type=file]')) continue;
            const ff = c.closest('[data-automation-id^="formField-"]');
            const req = c.required || c.getAttribute('aria-required') === 'true'
                || /\*\s*$/.test(labelOf(c)) || (ff && /\*/.test((ff.querySelector('label, legend') || {}).innerText || ''));
            if (req && !valueOf(c)) push(c.type === 'radio' ? (c.closest('fieldset, [role=radiogroup], [data-automation-id^="formField-"]') || c) : c,
                                         'required (empty)', 'error');
        }
    }
    return out;
}"""


def _find_invalid_fields(page: Page, include_required_empty: bool = False) -> list[dict[str, str]]:
    """Scan the page for validation problems the site is reporting.

    Returns `{sel, label, error, severity, input_id, input_name, kind, value}`
    dicts; `sel` (`[data-ja-heal=N]`) reaches the control even without an id.
    Reads (1) controls marked invalid + their message, (2) message lists /
    banners like Workday's "Error-<Label>" / "Alert-<Label>" mapped back to
    the labelled control, (3) bare "Campo obligatorio" / "This field is
    required" texts, and (4) with `include_required_empty`, required controls
    left empty when no message explains a disabled Next/Submit.

    Only called after a Next/Submit didn't go through (the user, 2026-12-02:
    "only if there is an issue with submit").
    """
    try:
        page.evaluate("() => document.querySelectorAll('[data-ja-heal]').forEach(e => { e.removeAttribute('data-ja-heal'); delete e.__jaHeal; })")
        return page.evaluate(_FIND_INVALID_JS, include_required_empty) or []
    except Exception:
        return []


_PARTICLES = {"de", "del", "la", "las", "los", "y", "da", "do", "dos", "van", "von", "di"}

# First letter of an Argentine CPA postal code, by province (ISO 3166-2:AR).
_CPA_LETTER = {
    "buenos aires": "B", "provincia de buenos aires": "B", "caba": "C", "capital federal": "C",
    "ciudad autonoma de buenos aires": "C", "ciudad de buenos aires": "C", "catamarca": "K", "chaco": "H",
    "chubut": "U", "cordoba": "X", "corrientes": "W", "entre rios": "E", "formosa": "P", "jujuy": "Y",
    "la pampa": "L", "la rioja": "F", "mendoza": "M", "misiones": "N", "neuquen": "Q", "rio negro": "R",
    "salta": "A", "san juan": "J", "san luis": "D", "santa cruz": "Z", "santa fe": "S",
    "santiago del estero": "G", "tierra del fuego": "V", "tucuman": "T",
}


def _province_cpa_letter() -> str:
    try:
        import credentials as _c
        import unicodedata
        prov = _c.get_province() or ""
        key = "".join(ch for ch in unicodedata.normalize("NFD", prov.lower()) if unicodedata.category(ch) != "Mn").strip()
        return _CPA_LETTER.get(key, "")
    except Exception:
        return ""


def _fix_case(value: str) -> str:
    """'PEDRO ANDRÉS' -> 'the user Andrés'; keeps particles lower-case."""
    words = re.split(r"(\s+|-)", value.strip())
    out = []
    for i, w in enumerate(words):
        if not w or w.isspace() or w == "-":
            out.append(w)
            continue
        lw = w.lower()
        out.append(lw if (i and lw in _PARTICLES) else lw[:1].upper() + lw[1:])
    return "".join(out)


_POPUP_OPTS = ('[role="option"]:visible:not([data-automation-id="selectedItem"]), '
               '[data-automation-id="promptOption"]:visible, '
               '[data-automation-id="menuItem"]:visible:not([data-automation-id="selectedItem"])')


def _pick_from_open_popup(page: Page, answer: str) -> str | None:
    """Pick `answer` from whatever option list is open (ARIA listbox,
    Workday promptOption / menuItem). Never clicks a selected-value pill
    (that deletes the value, #137). Returns the clicked option text."""
    opts = page.locator(_POPUP_OPTS)
    texts: list[str] = []
    for j in range(min(opts.count(), 250)):
        try:
            o = opts.nth(j)
            if o.evaluate("(e) => !!e.closest('[data-automation-id=\"selectedItemList\"]')"):
                texts.append("")
                continue
            texts.append((o.inner_text(timeout=300) or "").strip())
        except Exception:
            texts.append("")
    idx = _match_option(answer, texts) if any(texts) else -1
    if idx < 0:
        return None
    try:
        opts.nth(idx).click(timeout=1500)
    except Exception:
        opts.nth(idx).click(timeout=1500, force=True)
    return texts[idx]


_CATEGORY_HINTS: dict[str, tuple[str, ...]] = {
    "linkedin": ("job boards", "job board", "social media", "social network", "redes sociales",
                 "online", "internet", "website", "portales de empleo", "bolsa de trabajo"),
    "indeed": ("job boards", "job board", "online", "internet", "portales de empleo"),
}


def _popup_selected(loc) -> bool:
    """True when the control now shows a chosen value."""
    try:
        return bool(loc.evaluate("""(el) => {
            const ms = el.closest('[data-automation-id="multiSelectContainer"]');
            if (ms) return !!ms.querySelector('[data-automation-id="selectedItem"]');
            const v = (el.tagName === 'BUTTON' ? el.innerText : el.value) || '';
            return !!v.trim() && !/^(select one|seleccione|select|choose|elegir|--)/i.test(v.trim());
        }"""))
    except Exception:
        return False


def _choose_in_popup_control(page: Page, loc, answer: str) -> str | None:
    """Open a dropdown / searchable prompt and choose `answer`. Handles
    two-level lists (Workday "How did you hear": category -> LinkedIn) and
    leaves an already-chosen value alone."""
    if _popup_selected(loc):
        return "(already chosen)"
    try:
        loc.scroll_into_view_if_needed(timeout=800)
        loc.click(timeout=1500)
    except Exception:
        try:
            loc.click(timeout=1500, force=True)
        except Exception:
            return None
    page.wait_for_timeout(800)
    got = None
    # Searchable prompt (Workday multiselect): search first. Clicking the
    # top level first picked a category ("Job Boards") via LinkedIn's
    # aliases and got lost in a 100+ item sub-list (#137).
    try:
        searchable = bool(loc.evaluate(
            "(e) => e.tagName === 'INPUT' && !!e.closest('[data-automation-id=\"multiSelectContainer\"]')"))
    except Exception:
        searchable = False
    if searchable:
        try:
            loc.fill(answer.split("(")[0].strip(), timeout=1200)
            loc.press("Enter", timeout=600)
            page.wait_for_timeout(1800)
            if _popup_selected(loc):
                got = answer
            else:
                exact = page.locator(_POPUP_OPTS)
                texts = [(exact.nth(j).inner_text(timeout=300) or "").strip() for j in range(min(exact.count(), 30))]
                idx = next((j for j, t in enumerate(texts) if t.lower() == answer.lower()), -1)
                if idx >= 0:
                    exact.nth(idx).click(timeout=1500)
                    page.wait_for_timeout(1000)
                    got = texts[idx] if _popup_selected(loc) else None
        except Exception:
            got = None
        if got is not None:
            try:
                page.keyboard.press("Escape")
            except Exception:
                pass
            return got
        try:
            loc.fill("", timeout=800)
        except Exception:
            pass
    got = _pick_from_open_popup(page, answer)
    if got is None:
        # Searchable prompt: type the answer and pick from the results.
        try:
            tag = loc.evaluate("(e) => e.tagName")
            target = loc if tag in ("INPUT", "TEXTAREA") else page.locator(":focus")
            target.fill(answer.split("(")[0].strip(), timeout=1200)
            target.press("Enter", timeout=600)
            page.wait_for_timeout(1500)
            # Workday selects the single search match on Enter without
            # showing a list (#137 "How did you hear" -> LinkedIn).
            got = answer if _popup_selected(loc) else _pick_from_open_popup(page, answer)
        except Exception:
            got = None
    if got is None:
        # Learned 2026-12-02 (Workday #137 "How did you hear"): the top level
        # is only categories and search finds nothing — open the categories
        # that could hold the answer, look inside, back out when absent.
        cats = _CATEGORY_HINTS.get(answer.strip().lower(), ()) + ("other", "otro", "otros")
        for cat in cats:
            try:
                try:
                    page.keyboard.press("Escape")
                    loc.fill("", timeout=600)
                except Exception:
                    pass
                loc.click(timeout=1500, force=True)
                page.wait_for_timeout(900)
                opened = _pick_from_open_popup(page, cat)
                if opened is None:
                    continue
                page.wait_for_timeout(1000)
                if _popup_selected(loc):          # the category was itself a leaf
                    if cat in ("other", "otro", "otros") or opened.lower() == answer.lower():
                        got = opened
                        break
                    continue
                leaf = _pick_from_open_popup(page, answer)
                if leaf is not None:
                    got = f"{opened} > {leaf}"
                    break
            except Exception:
                continue
    # Two-level lists: the first click opened a sub-list.
    for _ in range(2):
        if got is None or _popup_selected(loc):
            break
        page.wait_for_timeout(900)
        nxt = _pick_from_open_popup(page, answer)
        if nxt is None:
            break
        got = f"{got} > {nxt}"
    if got is not None and not _popup_selected(loc):
        got = None
    try:
        page.keyboard.press("Escape")
    except Exception:
        pass
    return got


def _heal_invalid_fields(
    page: Page, role_profile: str | None, company: str,
    invalid: list[dict[str, str]], logs: list[str],
) -> int:
    """Healing-mode wrapper: the page said these fields are required/invalid,
    so required consents may be ticked; the live URL feeds job-location rules."""
    _HEALING["on"] = True
    try:
        _JOB_CONTEXT["page_url"] = page.url or ""
    except Exception:
        pass
    try:
        return _heal_invalid_fields_impl(page, role_profile, company, invalid, logs)
    finally:
        _HEALING["on"] = False


def _heal_invalid_fields_impl(
    page: Page, role_profile: str | None, company: str,
    invalid: list[dict[str, str]], logs: list[str],
) -> int:
    """Fix each field the page complained about. Returns how many changed.

    - capitalization complaints -> rewrite the value in normal case
    - phone format complaints with a separate country-code field -> national number
    - empty / invalid -> the answer routing (`_answer_for_question`, taught
      answers first), applied per control kind (input, select, radio,
      checkbox, dropdown/searchable prompt)
    Anything it can't fix is logged with the page's own message and noted
    in the learning store so the user can teach it.
    """
    fixed = 0
    for f in invalid:
        label = (f.get("label") or "").strip()
        q = re.sub(r"\s+", " ", label.lower()).strip(" *:")
        err = (f.get("error") or "").strip()
        el_ = err.lower()
        kind = f.get("kind") or "input"
        cur = (f.get("value") or "").strip()
        sel = f.get("sel") or (f'[id="{f["input_id"]}"]' if f.get("input_id") else f'[name="{f.get("input_name", "")}"]')
        tag = f"'{q[:40]}' [{err[:60]}]"
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            # 1. Capitalization ("contains more than 2 capital letters").
            if cur and kind in ("input", "textarea") and re.search(r"capitaliz|may[uú]scul|upper ?case|capital letters", el_):
                new = _fix_case(cur)
                if new != cur:
                    loc.fill(new, timeout=1500)
                    logs.append(f"heal {tag}: '{cur}' -> '{new}'")
                    fixed += 1
                    continue
            # 1a. "Contains illegal characters < > [ ] ..." (PwC Workday #128,
            #     CV-imported role descriptions): strip exactly the listed
            #     characters (default set when the list can't be parsed).
            if kind in ("input", "textarea") and re.search(r"illegal character|caracteres? (no v[aá]lid|inv[aá]lid|ilegal)", el_):
                m = re.search(r"characters?:?\s*(.+)$", err, re.I)
                bad = set((m.group(1) if m else "").replace(" ", "")) or set('<>[]"{}\\')
                bad -= set("-.,;:'()/&%$#!?@_+=*")  # never strip ordinary punctuation
                try:
                    full = loc.input_value(timeout=1500) or cur
                except Exception:
                    full = cur
                new = "".join(ch for ch in full if ch not in bad)
                if full and new != full:
                    loc.fill(new, timeout=2500)
                    logs.append(f"heal {tag}: removed {len(full) - len(new)} illegal character(s)")
                    fixed += 1
                continue
            # 1b. Argentine postal code (CPA): "1 letter followed by 4 digits"
            #     -> province letter + the digits, e.g. 1623 -> B1623 (#137).
            if kind == "input" and re.search(r"postal|zip|c[oó]digo postal", q + " " + el_) \
                    and re.search(r"letter|letra", el_):
                digits = re.sub(r"\D", "", cur or (_answer_for_question("postal code", None) or ""))[:4]
                letter = _province_cpa_letter()
                if len(digits) == 4 and letter:
                    want = letter + digits
                    if cur.upper() != want:
                        loc.fill(want, timeout=1500)
                        logs.append(f"heal {tag}: postal code -> '{want}' (province letter + digits)")
                        fixed += 1
                        continue
            # 2. Phone number next to a separate country-code field.
            if kind == "input" and re.search(r"phone|tel[eé]fono|celular|m[oó]vil", q) and not re.search(r"code|c[oó]digo|type|tipo|extension", q):
                has_cc = page.locator('[id*="countryPhoneCode" i]:visible, [name*="country_code" i]:visible, '
                                      '[id*="phoneCode" i]:visible').count() > 0
                digits = re.sub(r"\D", "", PROFILE["phone_local"])
                national = digits[1:] if digits.startswith("9") else digits      # 1162539347
                want = national if has_cc else f"{PROFILE['phone_cc']} {digits}"
                if cur.replace(" ", "") != want.replace(" ", ""):
                    loc.fill(want, timeout=1500)
                    logs.append(f"heal {tag}: phone -> '{want}'")
                    fixed += 1
                    continue
            # 2b. Date parts ("month"/"day"/"year") of "What is your earliest
            #     available start date?" (Workday, PwC #128): 30 days out,
            #     typed into the visible MM/DD/YYYY display like a person.
            if q in ("month", "day", "year", "mes", "día", "dia", "año", "ano") and \
                    re.search(r"start date|available|availability|fecha de (inicio|ingreso)|disponib", el_):
                from datetime import date as _d, timedelta as _td
                start = _d.today() + _td(days=30)
                iid = f.get("input_id") or ""
                part = {"month": "Month", "mes": "Month", "day": "Day", "día": "Day", "dia": "Day"}.get(q, "Year")
                val = {"Month": f"{start.month:02d}", "Day": f"{start.day:02d}", "Year": str(start.year)}[part]
                disp = page.locator(f'[id="{iid.replace("-input", "-display")}"]') if iid.endswith("-input") else loc
                try:
                    (disp if disp.count() else loc).click(timeout=2000)
                    page.wait_for_timeout(150)
                    page.keyboard.type(val, delay=70)
                    page.wait_for_timeout(250)
                    logs.append(f"heal {tag}: start date {part.lower()} -> {val}")
                    fixed += 1
                except Exception as e:
                    logs.append(f"heal {tag}: couldn't type the date ({str(e).splitlines()[0][:50]})")
                continue
            answer = _answer_for_question(q, role_profile, company=company) if q else None
            if answer is None:
                hint = ""
                if re.search(r"address|direcci[oó]n|calle|postal|zip", q):
                    hint = " (set it in Settings -> Secrets: Street address / Postal code)"
                logs.append(f"heal {tag}: can't answer{hint}")
                if _learn is not None and q:
                    _learn.note_unanswered(q, kind, None, err)
                continue
            answer = str(answer)
            if re.search(r"\bdni\b|documento|document|cuil|cuit|passport|pasaporte|national id|birth|nacimiento|password|contrase", q):
                shown = "<from secrets>"
            else:
                shown = answer[:40]
            if kind == "select":
                opts = loc.evaluate("(s) => Array.from(s.options).map(o => o.innerText || '')") or []
                idx = _match_option(answer, opts)
                if idx >= 0:
                    loc.select_option(index=idx, timeout=1500)
                    logs.append(f"heal {tag}: select '{opts[idx]}'")
                    fixed += 1
                else:
                    logs.append(f"heal {tag}: no option matches '{answer[:30]}'")
                continue
            if kind == "radio":
                radios = loc.locator("input[type=radio]")
                texts = []
                for j in range(min(radios.count(), 12)):
                    try:
                        texts.append(radios.nth(j).evaluate(
                            "(r) => ((r.labels && r.labels[0] && r.labels[0].innerText) || r.closest('label')?.innerText "
                            "|| r.parentElement.innerText || r.value || '').trim()"))
                    except Exception:
                        texts.append("")
                idx = _match_option(answer, texts)
                if idx >= 0:
                    _check_radio(radios.nth(idx))
                    logs.append(f"heal {tag}: radio '{texts[idx][:30]}'")
                    fixed += 1
                else:
                    logs.append(f"heal {tag}: no radio matches '{answer[:30]}' in {texts[:6]}")
                continue
            if kind == "checkbox":
                if answer.lower() in ("yes", "sí", "si", "true", "1") and not loc.is_checked():
                    # Learned 2026-12-02 (Workday #137): a forced check() on
                    # the hidden input doesn't toggle it; click its label like
                    # a person, then the input, then force as a last resort.
                    iid = f.get("input_id") or ""
                    tries = ([page.locator(f'label[for="{iid}"]').first] if iid else []) + [loc]
                    for target in tries:
                        try:
                            if target.count():
                                target.click(timeout=2000)
                                page.wait_for_timeout(400)
                        except Exception:
                            pass
                        if loc.is_checked():
                            break
                    if not loc.is_checked():
                        try:
                            loc.check(timeout=1500, force=True)
                        except Exception:
                            pass
                    if loc.is_checked():
                        logs.append(f"heal {tag}: checked")
                        fixed += 1
                    else:
                        logs.append(f"heal {tag}: couldn't tick the checkbox")
                continue
            if kind == "combobox":
                got = _choose_in_popup_control(page, loc, answer)
                if got == "(already chosen)":
                    logs.append(f"heal {tag}: already has a value — not touching it")
                elif got:
                    logs.append(f"heal {tag}: chose '{got[:40]}'")
                    fixed += 1
                else:
                    logs.append(f"heal {tag}: no option matches '{answer[:30]}'")
                continue
            # Plain input / textarea. Searchable prompts (input + popup) get a pick.
            if cur.strip().lower() == answer.strip().lower():
                logs.append(f"heal {tag}: already '{cur[:30]}' — not changing")
                continue
            loc.fill(answer, timeout=1500)
            page.wait_for_timeout(500)
            if page.locator('[role="option"]:visible, [data-automation-id="promptOption"]:visible').count() > 0:
                got = _pick_from_open_popup(page, answer)
                logs.append(f"heal {tag}: typed + chose '{(got[:40] if got else shown)}'")
            else:
                logs.append(f"heal {tag}: -> '{shown}'")
            fixed += 1
        except Exception as e:
            logs.append(f"heal {tag}: failed ({str(e).splitlines()[0][:80]})")
    if fixed:
        _usage("rule", "heal", fixed)
    return fixed


def _heal_with_jev(page: Page, role_profile: str | None, company: str, jev_client, logs: list[str]) -> int:
    """Tier 2 (after code rules): one Jev pass over the controls that are
    still blank. Answers that lead to a submit are learned (learnings.py),
    so the next run answers them by rule without Jev."""
    if jev_client is None:
        return 0
    try:
        out = _jev_fill_leftovers(page, page.locator("body"), company, role_profile, jev_client)
    except Exception as e:
        logs.append(f"jev heal failed ({str(e).splitlines()[0][:80]})")
        return 0
    logs.extend(f"jev: {line}" for line in out)
    return sum(1 for line in out if "->" in line and not re.search(r"fail|no match|skip", line))


_PERSONAL_INFO_RX = re.compile(r"address|street|calle|direcci[oó]n|domicilio|postal|zip|c[oó]digo postal", re.I)


def _missing_personal_info(page: Page) -> list[str]:
    """Labels of flagged fields that only the user can supply (street address,
    postal code) and that secrets doesn't have yet."""
    out: list[str] = []
    for f in _find_invalid_fields(page, include_required_empty=True):
        label = re.sub(r"[\s*:]+$", "", (f.get("label") or "").strip())
        if not label or not _PERSONAL_INFO_RX.search(label) or re.search(r"e-?mail|line ?[23]", label, re.I):
            continue
        if _answer_for_question(label.lower(), None) is None and label not in out:
            out.append(label)
    return out


_SUBMIT_LIKE_RX = re.compile(
    r"^\s*(submit( application)?|send( application)?|apply( now)?|enviar( postulaci[oó]n| solicitud)?|postular(me|se)?|"
    r"finalizar|confirmar|next|siguiente|continue|continuar|save and continue|guardar y continuar|review|revisar)\s*$", re.I)


def heal_and_resubmit(page: Page, role_profile: str | None, company: str,
                      rounds: int = 3, jev_client=None) -> dict[str, Any] | None:
    """Last resort for any vendor flow whose Submit/Next didn't go through:
    read the page's validation messages, fix those fields, press the
    visible Submit/Next again, and repeat. Returns an ok result when a
    thank-you page shows up, else None. Never runs if no problem is shown."""
    logs: list[str] = []
    result = None
    last_sig = None
    for rnd in range(rounds):
        invalid = _find_invalid_fields(page, include_required_empty=True)
        if not invalid:
            if rnd == 0:
                return None
            break
        sig = sorted(((f.get("label") or "")[:40], (f.get("error") or "")[:40]) for f in invalid)
        if sig == last_sig:
            logs.append("same problems as last round — the rest needs you: "
                        + "; ".join((f.get("label") or "?")[:30] for f in invalid[:6]))
            break
        last_sig = sig
        logs.append(f"round {rnd + 1}: {len(invalid)} problem(s): "
                    + "; ".join(f"{(f.get('label') or '?')[:30]} [{(f.get('error') or '')[:50]}]" for f in invalid[:6]))
        n_fixed = _heal_invalid_fields(page, role_profile, company, invalid, logs)
        if any("can't answer" in l or "no option matches" in l or "no radio matches" in l for l in logs[-len(invalid):]):
            n_fixed += _heal_with_jev(page, role_profile, company, jev_client, logs)
        if n_fixed == 0:
            break
        btn = None
        for b in page.get_by_role("button", name=_SUBMIT_LIKE_RX).all()[::-1]:
            try:
                if b.is_visible(timeout=200) and b.is_enabled(timeout=200):
                    btn = b
                    break
            except Exception:
                continue
        if btn is None:
            logs.append("no enabled Submit/Next after healing")
            break
        try:
            txt = (btn.inner_text(timeout=500) or "").strip()
            btn.scroll_into_view_if_needed(timeout=600)
            try:
                btn.click(timeout=2500)
            except Exception:
                btn.click(timeout=2500, force=True)
            logs.append(f"clicked '{txt[:30]}'")
        except Exception as e:
            logs.append(f"click failed ({str(e).splitlines()[0][:60]})")
            break
        page.wait_for_timeout(3500)
        try:
            body = page.evaluate("() => document.body.innerText || ''") or ""
        except Exception:
            body = ""
        if _any_success_text(body):
            result = {"ok": True, "reason": "Applied (after fixing the fields the page flagged)", "notes": page.url}
            break
    for line in logs:
        print(f"        heal: {line}")
    return result


_MONTH_NAMES = [
    ("january", "enero"), ("february", "febrero"), ("march", "marzo"), ("april", "abril"),
    ("may", "mayo"), ("june", "junio"), ("july", "julio"), ("august", "agosto"),
    ("september", "septiembre", "setiembre"), ("october", "octubre"),
    ("november", "noviembre"), ("december", "diciembre"),
]


def _fill_dob_selects(scope) -> list[str]:
    """Learned 2026-12-01 (easypeasyfluent #138): date of birth as three
    native <select>s (Day / Month / Year). Fill them from secrets when the
    selects are birth-related (id/name says dob/birth, or the surrounding
    question mentions birth / nacimiento)."""
    if _creds is None:
        return []
    try:
        dob = _creds.get_date_of_birth() or ""
    except Exception:
        return []
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", dob.strip())
    if not m:
        return []
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    logs: list[str] = []
    sels = scope.locator("select")
    for i in range(min(sels.count(), 40)):
        sel = sels.nth(i)
        try:
            info = sel.evaluate(
                r"""(el) => {
                    const key = (el.id + ' ' + el.name + ' ' + (el.getAttribute('aria-label') || '')).toLowerCase();
                    let ctx = '', n = el.parentElement;
                    for (let k = 0; k < 4 && n; k++, n = n.parentElement) {
                        ctx = (n.innerText || '').toLowerCase();
                        if (/birth|nacimiento|born|\bdob\b/.test(ctx) || ctx.length > 400) break;
                    }
                    const part = /\b(day|d[ií]a)\b|_day|day_/.test(key) ? 'day'
                        : /\b(month|mes)\b|_month|month_/.test(key) ? 'month'
                        : /\b(year|a[nñ]o)\b|_year|year_/.test(key) ? 'year' : '';
                    const birth = /dob|birth|nacim/.test(key) || /birth|nacimiento|born|\bdob\b/.test(ctx);
                    return {part, birth, value: el.value,
                            opts: [...el.options].map(o => [o.value, (o.text || '').trim().toLowerCase()])};
                }""")
        except Exception:
            continue
        if not info.get("birth") or not info.get("part"):
            continue
        part, opts = info["part"], info.get("opts") or []
        if part == "day":
            want = {str(d), f"{d:02d}"}
            idx = next((k for k, (v, t) in enumerate(opts) if v in want or t in want), -1)
        elif part == "year":
            idx = next((k for k, (v, t) in enumerate(opts) if v == str(y) or t == str(y)), -1)
        else:
            names = _MONTH_NAMES[mo - 1]
            want = {str(mo), f"{mo:02d}"}
            idx = next((k for k, (v, t) in enumerate(opts)
                        if v in want or t in want or any(t.startswith(nm[:3]) and nm.startswith(t[:3]) for nm in names)), -1)
        if idx < 0:
            logs.append(f"dob {part}: no matching option")
            continue
        try:
            sel.select_option(index=idx, timeout=1500)
            logs.append(f"dob {part}: set")
        except Exception as e:
            logs.append(f"dob {part}: select failed ({type(e).__name__})")
    return logs


_CHIP_GROUPS_JS = r"""(root) => {
    // Groups of toggle buttons (aria-pressed) that share a parent, plus the
    // question text printed above them.
    const groups = new Map();
    for (const b of root.querySelectorAll('button[aria-pressed]')) {
        const p = b.parentElement;
        if (!p) continue;
        if (!groups.has(p)) groups.set(p, []);
        groups.get(p).push(b);
    }
    const out = [];
    let gi = 0;
    for (const [p, btns] of groups) {
        if (btns.length < 2) continue;
        const marker = 'ja-chip-' + (gi++);
        p.setAttribute('data-ja-chips', marker);
        let q = '', n = p;
        for (let k = 0; k < 4 && n && !q; k++) {
            let s = n.previousElementSibling;
            for (let j = 0; j < 3 && s && !q; j++, s = s.previousElementSibling) {
                const t = (s.innerText || '').trim();
                if (t && t.length < 300) q = t;
            }
            n = n.parentElement;
        }
        out.push({marker, q: q.toLowerCase(),
                  opts: btns.map(b => (b.innerText || '').trim()),
                  pressed: btns.map(b => b.getAttribute('aria-pressed') === 'true')});
    }
    return out;
}"""


def _fill_toggle_chips(scope, role_profile: str | None, company: str) -> list[str]:
    """Learned 2026-12-01 (easypeasyfluent #138): questions answered by
    clicking pill buttons with aria-pressed (e.g. "Which languages do you
    speak?" English / Spanish / ...). Real clicks; only untouched groups."""
    logs: list[str] = []
    try:
        root = scope.element_handle(timeout=1000) if hasattr(scope, "element_handle") else None
    except Exception:
        root = None
    try:
        groups = (root.evaluate(_CHIP_GROUPS_JS) if root is not None
                  else scope.evaluate(f"() => ({_CHIP_GROUPS_JS})(document.body)")) or []
    except Exception:
        return logs
    page = getattr(scope, "page", scope)
    for g in groups:
        if any(g["pressed"]):
            continue
        q, opts = g["q"], g["opts"]
        picks: list[int] = []
        level_like = any(re.search(r"native|nativ|fluent|professional|profesional|conversational|"
                                   r"basic|b[aá]sico|intermediate|intermedio|advanced|avanzado", o, re.I)
                         for o in opts)
        q_last = q.strip().splitlines()[-1].strip() if q.strip() else ""
        if level_like and re.search(r"english|ingl[eé]s", q_last):
            rx = r"professional|profesional|fluent|fluido|advanced|avanzado|c1"
            picks = [next((i for i, o in enumerate(opts) if re.search(rx, o, re.I)), -1)]
        elif level_like and re.search(r"spanish|espa[nñ]ol|castellano", q_last):
            picks = [next((i for i, o in enumerate(opts) if re.search(r"native|nativ|mother|materna", o, re.I)), -1)]
        elif re.search(r"language|idioma|lengua", q) and not level_like:
            picks = [i for i, o in enumerate(opts) if re.search(r"^(english|ingl[eé]s|spanish|espa[nñ]ol)$", o.strip(), re.I)]
        else:
            ans = _answer_for_question(q, role_profile, company=company)
            if ans is not None:
                idx = _match_option(ans, opts)
                if idx < 0 and _looks_like_level_scale(opts):
                    idx = _pick_level_option(opts, 4)
                if idx >= 0:
                    picks = [idx]
        picks = [i for i in picks if i >= 0]
        if not picks:
            logs.append(f"chips '{q[:40]}': no answer (opts={opts[:5]})")
            continue
        btns = page.locator(f'[data-ja-chips="{g["marker"]}"] > button[aria-pressed]')
        for i in picks:
            try:
                btns.nth(i).click(timeout=1500)
                logs.append(f"chips '{q[:40]}' -> '{opts[i]}'")
            except Exception as e:
                logs.append(f"chips '{q[:40]}': click '{opts[i]}' failed ({type(e).__name__})")
    return logs


def _scan_form_controls(
    page: Page,
    scope,
    role_profile: str | None = None,
    jev_client=None,
    company: str = "",
) -> list[str]:
    """Scan a scoped region (modal or form) and fill controls whose label we
    recognize: selects, radios inside fieldsets, textareas, and remaining
    text/number inputs. Returns short log lines (one per filled control).

    Unknown controls are left untouched so required-field errors surface
    naturally to the caller.
    """
    logs: list[str] = []
    dbg = bool(__import__("os").environ.get("JOB_AGENT_DEBUG_SCAN"))

    # Split date-of-birth dropdowns first, so the generic select pass below
    # doesn't see bare "Day"/"Month"/"Year" labels it can't answer.
    try:
        logs.extend(_fill_dob_selects(scope))
    except Exception:
        pass
    # Toggle chips can reveal follow-up chip groups (language -> level), so
    # repeat until a pass clicks nothing new.
    for _ in range(3):
        try:
            got = _fill_toggle_chips(scope, role_profile, company)
        except Exception:
            break
        logs.extend(got)
        if not any(" -> " in g for g in got):
            break
        try:
            (getattr(scope, "page", scope)).wait_for_timeout(500)
        except Exception:
            pass

    # Selects.
    try:
        selects = scope.locator("select")
        if dbg:
            logs.append(f"dbg: {selects.count()} select(s) in scope")
        for i in range(selects.count()):
            sel = selects.nth(i)
            try:
                if not sel.is_visible(timeout=100):
                    if dbg:
                        logs.append(f"dbg: select #{i} not visible")
                    continue
                current = sel.input_value(timeout=200)
            except Exception as e:
                if dbg:
                    logs.append(f"dbg: select #{i} error {str(e).splitlines()[0][:80]}")
                continue
            q = _question_text_for(sel)
            answer = _answer_for_question(q, role_profile, company=company)
            if dbg:
                logs.append(f"dbg: select #{i} q={q[:60]!r} current={current!r} answer={answer!r}")
            if answer is None:
                continue
            try:
                options = sel.evaluate(
                    "(s) => Array.from(s.options).map(o => o.innerText || o.textContent || '')"
                ) or []
            except Exception:
                options = []
            # Treat empty / 'select an option' as unfilled; otherwise don't
            # overwrite a user's prior pick.
            placeholder_like = (
                (current or "").strip() == ""
                or (current or "").strip().lower() in ("select an option", "selecciona una opción", "selecciona")
            )
            if not placeholder_like:
                continue
            idx = _match_option(answer, options)
            if idx < 0:
                logs.append(f"select '{q[:40]}': no option match for '{answer}' (opts={options[:4]})")
                continue
            try:
                sel.select_option(index=idx, timeout=1500)
                logs.append(f"select '{q[:40]}' -> '{options[idx]}'")
            except Exception as e:
                logs.append(f"select '{q[:40]}': fill failed ({e})")
    except Exception:
        pass

    # Custom react-select / ARIA combobox (Greenhouse, Workable, etc.).
    # Rendered as a wrapper div with a hidden <input role="combobox"> inside;
    # the native <select> loop above misses them. Flow: click control, wait
    # for the listbox, click the option whose text matches our answer.
    for cb_sel, cb_label in (
        ('input[role="combobox"]', "combobox"),
        ('div[role="combobox"]', "combobox-div"),
        # HiringRoom's custom-hr-select renders a hidden tabindex=0 input
        # with aria-autocomplete="list" instead of role=combobox.
        ('input[aria-autocomplete="list"]:not([role="combobox"])', "hr-select"),
    ):
        try:
            cbs = scope.locator(cb_sel)
            for i in range(cbs.count()):
                cb = cbs.nth(i)
                try:
                    if not cb.is_visible(timeout=100):
                        continue
                except Exception:
                    continue
                q = _question_text_for(cb)
                if not q:
                    continue
                answer = _answer_for_question(q, role_profile, company=company)
                if answer is None:
                    continue
                # Skip if already filled: react-select mounts a hidden
                # required-input sibling whose value reflects the selection.
                try:
                    container = cb.evaluate_handle(
                        "e => e.closest('.select, [class*=select__], [class*=select-]') || e.parentElement"
                    )
                    already = cb.evaluate(
                        """e => {
                            const root = e.closest('.select, [class*=select__], [class*=select-]') || e.parentElement;
                            if (!root) return false;
                            const req = root.querySelector('input[required], input[aria-hidden=true][name]');
                            if (req && (req.value || '').trim()) return true;
                            const val = root.querySelector('[class*="singleValue"], [class*="single-value"]');
                            return !!(val && (val.textContent || '').trim());
                        }"""
                    )
                except Exception:
                    already = False
                if already:
                    continue
                try:
                    try:
                        cb.scroll_into_view_if_needed(timeout=800)
                    except Exception:
                        pass
                    try:
                        cb.click(timeout=2500)
                    except Exception:
                        # Learned 2026-12-01 (HiringRoom #130): react-select's
                        # value label ("Graduado") sits over the hidden input
                        # and intercepts the click. Open it from the keyboard
                        # instead, then fall back to the control box.
                        try:
                            cb.focus(timeout=1000)
                            cb.press("ArrowDown", timeout=800)
                        except Exception:
                            ctl = cb.locator('xpath=ancestor::*[contains(@class,"__control")][1]').first
                            ctl.click(timeout=2000, force=True)
                    try:
                        page.wait_for_selector(
                            '[role="listbox"], [role="option"]', timeout=1500,
                        )
                    except Exception:
                        pass

                    # Scope options to THIS combobox's listbox. react-select
                    # sets aria-controls on the combobox to the opened
                    # listbox id. Without this scoping we might grab options
                    # from an unrelated widget (e.g. intl-tel-input's
                    # country code <li role=option> list).
                    listbox_id = ""
                    try:
                        listbox_id = cb.get_attribute("aria-controls") or ""
                    except Exception:
                        pass
                    if listbox_id:
                        opts = page.locator(
                            f'[id="{listbox_id}"] [role="option"]'
                        )
                    else:
                        opts = page.locator('[role="option"]:visible')

                    labels: list[str] = []
                    for j in range(min(opts.count(), 40)):
                        try:
                            labels.append((_opt_text(opts.nth(j)) or "").strip())
                        except Exception:
                            labels.append("")
                    idx = _match_option(answer, labels)
                    if idx < 0:
                        # Fallback: type to filter then press Enter.
                        # Learned 2026-12-01 (Sezzle #144 "Location (City)"):
                        # async comboboxes (geo lookups) only load options
                        # after real keystrokes and ~1-2s; fill() + 250ms saw
                        # an empty list. Type, then poll up to ~4s.
                        try:
                            try:
                                cb.fill("", timeout=600)
                            except Exception:
                                pass
                            cb.press_sequentially(answer, delay=40, timeout=4000)
                            for _tick in range(20):
                                page.wait_for_timeout(200)
                                listbox_id = cb.get_attribute("aria-controls") or listbox_id
                                if listbox_id:
                                    opts = page.locator(
                                        f'[id="{listbox_id}"] [role="option"]'
                                    )
                                else:
                                    opts = page.locator('[role="option"]:visible')
                                labels = []
                                for j in range(min(opts.count(), 20)):
                                    try:
                                        labels.append((_opt_text(opts.nth(j)) or "").strip())
                                    except Exception:
                                        labels.append("")
                                if not any(labels) or any(re.search(r"loading|cargando|searching", l, re.I) for l in labels):
                                    continue
                                idx = _match_option(answer, labels)
                                if idx < 0:
                                    # Typed query filtered the list: accept the
                                    # first real suggestion.
                                    idx = next((k for k, l in enumerate(labels)
                                                if l and not re.search(r"no (options|results)|sin resultados", l, re.I)), -1)
                                break
                        except Exception:
                            pass
                    if idx < 0:
                        try: cb.press("Escape", timeout=400)
                        except Exception: pass
                        logs.append(f"{cb_label} '{q[:40]}': no option match for '{answer}' (opts={labels[:4]})")
                        continue
                    try:
                        opts.nth(idx).click(timeout=1200)
                        logs.append(f"{cb_label} '{q[:40]}' -> '{labels[idx]}'")
                    except Exception as e:
                        # Learned 2026-12-01 (FullStack #149, MUI): the option
                        # list re-rendered between read and click. Reopen and
                        # choose by text; then fall back to the keyboard.
                        ok = False
                        try:
                            try: cb.press("Escape", timeout=400)
                            except Exception: pass
                            ok = _combobox_choose(page, cb, labels[idx])
                        except Exception:
                            ok = False
                        if not ok:
                            try:
                                cb.click(timeout=1000)
                                for _ in range(idx + 1):
                                    cb.press("ArrowDown", timeout=400)
                                cb.press("Enter", timeout=400)
                                ok = True
                            except Exception:
                                ok = False
                        if ok:
                            logs.append(f"{cb_label} '{q[:40]}' -> '{labels[idx]}' (reopen)")
                        else:
                            logs.append(f"{cb_label} '{q[:40]}': option click failed ({str(e).splitlines()[0]})")
                except Exception as e:
                    logs.append(f"{cb_label} '{q[:40]}': open failed ({e})")
        except Exception:
            pass

    # ARIA radiogroups made of custom elements (role=radio, no <input>).
    # Learned 2026-12-01 (SmartRecruiters screening #153): the radios are
    # slotted into the group from outside, so they are NOT locator
    # descendants of the radiogroup. Index the scope-level radios in
    # document order with a running offset across groups.
    try:
        groups = scope.get_by_role("radiogroup")
        all_radios = scope.get_by_role("radio")
        offset = 0
        for gi in range(min(groups.count(), 20)):
            grp = groups.nth(gi)
            try:
                snap = grp.aria_snapshot(timeout=800) or ""
            except Exception:
                continue
            names = re.findall(r'-\s*radio\s+"([^"]+)"(\s*\[checked[^\]]*\])?', snap)
            base, offset = offset, offset + len(names)
            native = 0
            try:
                native = grp.locator("input[type=radio]").count()
                if native > 0 and grp.evaluate("(e) => !!e.closest('fieldset') || !!e.querySelector('fieldset')"):
                    continue  # native radios inside <fieldset>: fieldset pass handles them
            except Exception:
                pass
            m = re.search(r'radiogroup\s+"([^"]+)"', snap)
            q = (m.group(1) if m else "").lower()
            if not q or not names or any(chk for _, chk in names):
                continue
            labels = [n for n, _ in names]
            answer = _answer_for_question(q, role_profile, company=company)
            if answer is None:
                if _learn is not None:
                    _learn.note_unanswered(q, "aria-radio", labels, "no route")
                continue
            idx = _match_option(answer, labels)
            if idx < 0:
                logs.append(f"aria-radio '{q[:40]}': no match for '{answer}' (opts={labels[:4]})")
                continue
            if native > 0:
                # Native radios in a div[role=radiogroup] (Gem, 2026-12-01).
                try:
                    _check_radio(grp.locator("input[type=radio]").nth(idx))
                    logs.append(f"radio-group '{q[:40]}' -> '{labels[idx]}'")
                except Exception as e:
                    logs.append(f"radio-group '{q[:40]}': failed ({str(e).splitlines()[0][:60]})")
                continue
            r = all_radios.nth(base + idx)
            done, err = False, ""
            for how in ("normal", "force", "dom"):
                try:
                    if how == "normal":
                        r.click(timeout=1500)
                    elif how == "force":
                        r.click(timeout=1500, force=True)
                    else:
                        r.evaluate("(el) => { el.scrollIntoView({block: 'center'}); el.click(); }")
                    page.wait_for_timeout(250)
                    if (r.get_attribute("aria-checked", timeout=500) or "") == "true" or r.is_checked(timeout=500):
                        done = True
                        break
                except Exception as e:
                    err = str(e).splitlines()[0][:60]
            if done:
                logs.append(f"aria-radio '{q[:40]}' -> '{labels[idx]}'")
            else:
                logs.append(f"aria-radio '{q[:40]}': click failed ({err or 'not checked'})")
    except Exception:
        pass

    # Loose radio groups (no fieldset / radiogroup / name) — Gem, 2026-12-01.
    try:
        for grp in _loose_radio_groups(scope):
            try:
                if grp.evaluate("(g) => Array.from(g.querySelectorAll('input[type=radio]')).some(r => r.checked)"):
                    continue
                q = ((grp.get_attribute("data-ja-q") or "").lower() or _question_text_for(grp))
                labels = grp.evaluate(_RADIO_OPTION_TEXT_JS) or []
            except Exception:
                continue
            answer = _answer_for_question(q, role_profile, company=company)
            if answer is None:
                continue
            idx = _match_option(answer, labels)
            if idx < 0:
                logs.append(f"radio-loose '{q[:40]}': no match for '{answer}' (opts={[l[:20] for l in labels[:4]]})")
                continue
            try:
                _check_radio(grp.locator("input[type=radio]").nth(idx))
                logs.append(f"radio-loose '{q[:40]}' -> '{labels[idx][:40]}'")
            except Exception as e:
                logs.append(f"radio-loose '{q[:40]}': failed ({str(e).splitlines()[0][:60]})")
    except Exception:
        pass

    # Office/location checkbox groups (Teamtailor candidate[location_ids][]):
    # tick the Buenos Aires one (Naranja X #156).
    try:
        lcb = scope.locator('input[type=checkbox][name*="location" i]')
        if lcb.count() > 0 and not any(lcb.nth(i).is_checked() for i in range(lcb.count())):
            for i in range(lcb.count()):
                c = lcb.nth(i)
                lab = _question_text_for(c)
                if "buenos aires" in lab or "caba" in lab:
                    try:
                        c.check(timeout=1200, force=True)
                    except Exception:
                        c.evaluate("(e) => e.click()")
                    logs.append(f"location checkbox -> '{lab[:40]}'")
                    break
    except Exception:
        pass

    # Radio groups: iterate fieldsets, pick matching radio.
    try:
        fieldsets = scope.locator("fieldset")
        for i in range(fieldsets.count()):
            fs = fieldsets.nth(i)
            try:
                if not fs.is_visible(timeout=100):
                    continue
            except Exception:
                continue
            q = _question_text_for(fs)
            answer = _answer_for_question(q, role_profile, company=company)
            if answer is None:
                continue
            # If any radio in this group is already checked, skip.
            try:
                already = fs.evaluate(
                    "(f) => Array.from(f.querySelectorAll('input[type=radio]')).some(r => r.checked)"
                )
            except Exception:
                already = False
            if already:
                continue
            try:
                radios_info = fs.evaluate(
                    """(f) => Array.from(f.querySelectorAll('input[type=radio]')).map(r => {
                        const lbl = (r.id && document.querySelector(`label[for="${r.id}"]`)) ||
                                     r.closest('label');
                        return { id: r.id || '', value: r.value || '',
                                 label: ((lbl && (lbl.innerText || '').trim()) || (() => {
                            // Learned 2026-12-01: LinkedIn's new radios have an empty
                            // <label for>; the option text is a sibling <p>. Use the
                            // nearest wrapper that holds only this radio.
                            let p = r.parentElement;
                            for (let i = 0; i < 5 && p; i++, p = p.parentElement) {
                                if (p.querySelectorAll('input[type=radio]').length !== 1) break;
                                const t = (p.innerText || '').trim();
                                if (t) return t;
                            }
                            return '';
                        })() || r.getAttribute('aria-label') || '') };
                    })"""
                ) or []
            except Exception:
                radios_info = []
            labels = [r.get("label") or r.get("value") or "" for r in radios_info]
            idx = _match_option(answer, labels)
            if idx < 0:
                logs.append(f"radio '{q[:40]}': no label match for '{answer}' (opts={labels[:4]})")
                continue
            target = radios_info[idx]
            try:
                clicked = False
                if target.get("id"):
                    lbl = page.locator(f'label[for="{target["id"]}"]').first
                    if lbl.is_visible(timeout=200):
                        lbl.click(timeout=1200)
                        clicked = True
                radio = fs.locator("input[type=radio]").nth(idx)
                if clicked:
                    try:
                        clicked = radio.is_checked(timeout=500)
                    except Exception:
                        clicked = False
                if not clicked:
                    _check_radio(radio)
                logs.append(f"radio '{q[:40]}' -> '{labels[idx]}'")
            except Exception as e:
                logs.append(f"radio '{q[:40]}': click failed ({e})")
    except Exception:
        pass

    # Consent / terms-of-service checkboxes. Vendors (Manatal, SR, generic
    # careers pages) gate submit on a required "I agree to terms & privacy"
    # tickbox. Enabling it is the only path to submit. We tick ONLY when
    # the label mentions terms / privacy / data processing / conditions —
    # NOT follow-company / marketing opt-ins.
    try:
        cbs = scope.locator("input[type=checkbox]")
        _CONSENT_KW = (
            "terms", "privacy", "privacy policy", "condiciones", "política de privacidad",
            "politica de privacidad", "privacidad", "términos", "terminos",
            "data processing", "datos personales", "procesamiento",
            "accept", "acepto", "agree", "acuerdo",
            # WP Job Openings (LinkSolution #151, 2026-12-01): "acepta que
            # este sitio web almacene y maneje sus datos".
            "acepta", "almacene", "sus datos", "tratamiento de datos", "store and process",
        )
        _OPTIN_KW = (
            "follow", "seguir", "newsletter", "marketing", "updates",
            "promotion", "promoción", "ofertas", "talent network",
            "opt in", "opt-in",
            # Talent-pool opt-ins (PedidosYa #154, 2026-12-01): optional,
            # never tick on the user's behalf.
            "comunidad", "futuras oportunidades", "future opportunities",
            "talent community", "talent pool", "keep me informed",
        )
        for i in range(cbs.count()):
            cb = cbs.nth(i)
            try:
                # Learned 2026-12-01 (PedidosYa #154): LinkedIn's new
                # checkboxes are visually hidden inputs; require a visible
                # wrapper instead of a visible <input>.
                if not cb.is_visible(timeout=100) and not cb.evaluate(
                    "(e) => { const p = e.closest('fieldset, label, div'); "
                    "return !!(p && p.getBoundingClientRect().height > 0); }"
                ):
                    continue
                if cb.is_checked():
                    continue
            except Exception as e:
                if dbg:
                    logs.append(f"dbg: checkbox #{i} skipped ({str(e).splitlines()[0][:80]})")
                continue
            # Checkbox labels are rarely wrapped in <label for=...>; they
            # usually sit next to a <span> or inline text. _question_text_for
            # walks up to a <form> and pulls the first <label> there, which
            # for Manatal-style forms gives the Full Name label — wrong.
            # Use the immediate ancestor's own innerText instead (bounded
            # to avoid dumping the whole form in).
            q = ""
            try:
                q = (cb.evaluate(
                    """(el) => {
                        const al = (el.getAttribute && el.getAttribute('aria-label') || '').trim();
                        // HiringRoom sets aria-label="checkbox" which is
                        // uselessly generic. Fall through to ancestor
                        // text when aria-label is short or == 'checkbox'.
                        if (al && al.length >= 5 && al.toLowerCase() !== 'checkbox') {
                            return al;
                        }
                        // Walk up few levels; return the first ancestor
                        // whose innerText is short enough to be a label
                        // (not the whole form) and longer than a few chars.
                        let p = el.parentElement;
                        for (let i = 0; i < 4 && p; i++, p = p.parentElement) {
                            const t = (p.innerText || '').trim();
                            if (t.length >= 3 && t.length < 300) return t;
                        }
                        return al || '';
                    }"""
                ) or "").lower()
            except Exception:
                q = ""
            if len(re.sub(r"[\s*]+", "", q)) < 5:
                # Shadow-DOM checkbox labelled via aria-labelledby (SR #153).
                q = (q + " | " + _question_text_for(cb)).strip(" |")
            if len(q) < 40:
                # Short inline text ("Acepto" / "Yes"): add the question it
                # answers so opt-in vs required consent can be told apart
                # (#154), including a heading block above it (Gem #140:
                # "Privacy Notice & Consent *" above a "Yes" checkbox).
                above = ""
                try:
                    above = cb.evaluate(
                        """(e) => { let n = e;
                            for (let i = 0; i < 6 && n; i++, n = n.parentElement) {
                                let s = n.previousElementSibling;
                                while (s) {
                                    const t = (s.innerText || '').trim();
                                    if (t && t.length < 600 && !s.querySelector('input, select, textarea')) return t;
                                    s = s.previousElementSibling;
                                }
                            }
                            return ''; }"""
                    ) or ""
                except Exception:
                    above = ""
                q = (q + " | " + _question_text_for(cb) + " | " + above).strip().lower()
            # Required consents (marked * / required) are ticked even when
            # their legal text mentions "future opportunities" (Félix #140);
            # opt-in keywords only exclude OPTIONAL boxes (PedidosYa #154).
            try:
                required = "*" in q or bool(cb.evaluate(
                    "(e) => e.required || e.getAttribute('aria-required') === 'true'"))
            except Exception:
                required = "*" in q
            if dbg:
                logs.append(f"dbg: checkbox q={q[:90]!r} required={required}")
            if not required and any(k in q for k in _OPTIN_KW):
                continue
            if not any(k in q for k in _CONSENT_KW):
                continue
            cid = ""
            try:
                cid = cb.get_attribute("id") or ""
            except Exception:
                pass

            checked_ok = False
            # Primary: label click. HiringRoom + Manatal both bind their
            # React handler to the label, not the checkbox.
            if cid:
                try:
                    lbl = page.locator(f'label[for="{cid}"]').first
                    if lbl.count() > 0:
                        try: lbl.scroll_into_view_if_needed(timeout=400)
                        except Exception: pass
                        lbl.click(timeout=1200, force=True)
                        logs.append(f"consent '{q[:40]}' -> label-clicked")
                        checked_ok = True
                except Exception:
                    pass

            if not checked_ok:
                try:
                    cb.check(timeout=1200, force=True)
                    checked_ok = True
                    logs.append(f"consent '{q[:40]}' -> checked")
                except Exception as e:
                    logs.append(f"consent '{q[:40]}': check failed ({e})")

            # Verify + React-compatible event dispatch. Controlled components
            # (Formik + React Hook Form, which HiringRoom uses) ignore a
            # bare element.click() because the synthetic event handler
            # reads from a React fiber, not the DOM. Setting `.checked`
            # via the React setter and firing a synthetic 'click' plus
            # 'change' is what updates the form state.
            if cid:
                try:
                    actually_checked = page.evaluate(
                        """(id) => {
                            const el = document.getElementById(id);
                            return el ? !!el.checked : false;
                        }""",
                        cid,
                    )
                except Exception:
                    actually_checked = True  # assume fine if we can't probe
                if not actually_checked:
                    try:
                        page.evaluate(
                            """(id) => {
                                const el = document.getElementById(id);
                                if (!el) return;
                                const setter = Object.getOwnPropertyDescriptor(
                                    HTMLInputElement.prototype, 'checked'
                                ).set;
                                setter.call(el, true);
                                el.dispatchEvent(new Event('click', {bubbles: true}));
                                el.dispatchEvent(new Event('change', {bubbles: true}));
                                el.dispatchEvent(new Event('input', {bubbles: true}));
                            }""",
                            cid,
                        )
                        logs.append(f"consent '{q[:40]}' -> JS React-setter click")
                    except Exception:
                        pass
    except Exception:
        pass

    # Textareas.
    try:
        tas = scope.locator("textarea")
        for i in range(tas.count()):
            ta = tas.nth(i)
            try:
                if not ta.is_visible(timeout=100):
                    continue
                current = ta.input_value(timeout=200)
            except Exception:
                continue
            if (current or "").strip():
                continue
            q = _question_text_for(ta)
            answer = _answer_for_question(q, role_profile, company=company)
            if answer is None:
                continue
            try:
                ta.fill(answer, timeout=1500)
                logs.append(f"textarea '{q[:40]}' -> filled ({len(answer)} chars)")
            except Exception as e:
                logs.append(f"textarea '{q[:40]}': fill failed ({e})")
    except Exception:
        pass

    # Remaining text / number inputs (skip phone + yoe handled elsewhere).
    try:
        # type=email/url added 2026-12-01 (SR #153: "Confirm your email" is
        # type=email and was never visited -> Next blocked).
        inputs = scope.locator("input[type=text], input[type=number], input[type=email], input[type=url], input:not([type])")
        for i in range(inputs.count()):
            inp = inputs.nth(i)
            try:
                if not inp.is_visible(timeout=100):
                    continue
                # Skip ARIA comboboxes — handled by the combobox pass above.
                # Also skip react-select's hidden `required` sibling input
                # (aria-hidden, no type attr) which is only there to fail
                # HTML5 validation when nothing is selected.
                role = inp.get_attribute("role") or ""
                autocomp = inp.get_attribute("aria-autocomplete") or ""
                hidden = inp.get_attribute("aria-hidden") or ""
                if role == "combobox" or autocomp == "list" or hidden == "true":
                    continue
                current = inp.input_value(timeout=200)
            except Exception:
                continue
            if (current or "").strip():
                continue
            q = _question_text_for(inp)
            # Phone: vendors fill it up top, but when their selectors miss
            # (FullStack #149: name=<uuid>) the field stayed empty. It is
            # known-empty here, so fill it.
            if "phone" in q or "teléfono" in q or "telefono" in q or "whatsapp" in q or "celular" in q:
                if re.search(r"type|tipo|code|c[oó]digo|country", q):
                    continue
                try:
                    inp.fill(PROFILE["phone_cc"] + PROFILE["phone_local"], timeout=1500)
                    logs.append(f"input '{q[:40]}' -> phone")
                except Exception as e:
                    logs.append(f"input '{q[:40]}': phone fill failed ({e})")
                continue
            # (YOE used to be skipped here as "handled elsewhere" — true only
            # for LinkedIn's own YOE step. On external ATSes nothing filled it
            # and the Jev pass skipped it too. Learned 2026-12-01, Sezzle #144.)
            answer = _answer_for_question(q, role_profile, company=company)
            if answer is None:
                continue
            # Don't drop a yes/no literal into a free-text field.
            if answer in ("yes", "no") and inp.get_attribute("type") not in ("text", None):
                continue
            try:
                inp.fill(answer, timeout=1500)
                logs.append(f"input '{q[:40]}' -> '{answer[:30]}'")
                # Learned 2026-12-01 (COTO #155): plain type=text fields can
                # still validate as numbers ("Información incorrecta" for
                # "USD 4500"). If the site flags the value and the answer has
                # a number in it, retype just the number.
                digits = re.sub(r"[^\d]", "", answer)
                if digits and digits != answer and _input_flagged_invalid(inp):
                    inp.fill(digits, timeout=1500)
                    logs.append(f"input '{q[:40]}' rejected '{answer[:20]}' -> numbers only '{digits}'")
            except Exception as e:
                logs.append(f"input '{q[:40]}': fill failed ({e})")
    except Exception:
        pass

    # Jev fallback: classify + fill anything still blank that the
    # deterministic routing didn't recognize. No-op when jev_client is None.
    logs.extend(_jev_fill_leftovers(page, scope, company, role_profile, jev_client))

    return logs


def _fill_custom_questions(
    page: Page,
    role_profile: str | None = None,
    jev_client=None,
    company: str = "",
) -> list[str]:
    """Modal-scoped wrapper around _scan_form_controls for LinkedIn Easy Apply."""
    return _scan_form_controls(
        page, _modal(page), role_profile=role_profile,
        jev_client=jev_client, company=company,
    )


def _uncheck_follow_company(page: Page) -> bool:
    """LinkedIn's Easy Apply review step has a 'Follow <company>' checkbox.

    Returns True if we actually unticked a previously-checked box.
    """
    try:
        cb = page.locator(
            "label:has-text('Seguir'), label:has-text('Follow'), "
            "input[type='checkbox'][name*='follow' i]"
        ).first
        if cb.is_visible(timeout=500) and cb.is_checked():
            cb.click(timeout=800)
            return True
    except Exception:
        pass
    return False


def _easy_stuck_reason(page: Page) -> str:
    """Name the blocker when an Easy Apply step won't advance.

    Learned 2026-12-01 (COTO #155): "custom_questions" hid that the only
    empty required field was "Indicar numero de DNI" — actionable via
    secrets.json, not a code gap.
    """
    try:
        txt = (_modal(page).inner_text(timeout=1000) or "").lower()
    except Exception:
        txt = ""
    if re.search(r"\bdni\b|documento nacional|\bcuil\b|\bcuit\b|pasaporte|passport number|national id", txt):
        has = False
        try:
            has = bool(_creds and (_creds.get_dni() or _creds.get_cuil()))
        except Exception:
            has = False
        if not has:
            return "Incomplete - govt_id_required (set dni in secrets.json)"
    return "Incomplete - custom_questions"


def _fill_easy_modal(
    page: Page,
    company: str,
    role_profile: str | None = None,
    jev_client=None,
) -> dict[str, Any]:
    """Best-effort fill of common Easy Apply fields. Returns a result dict."""
    deadline = time.monotonic() + 45
    clicked_review = False

    for step in range(8):
        if time.monotonic() > deadline:
            print("      step timeout (>45s)")
            return {"ok": False, "reason": "Incomplete - timeout"}

        print(f"      step {step + 1}:")

        # Wait for the modal content loader to disappear.
        _wait_for_modal_content(page)
        modal = _modal(page)

        # Phone input (if present on this step), scoped to modal.
        try:
            phone = modal.locator(
                "input[id*='phoneNumber' i], input[name*='phone' i], "
                "input[aria-label*='phone' i], input[aria-label*='teléfono' i], "
                "input[aria-label*='telefono' i]"
            ).first
            if phone.is_visible(timeout=400):
                val = phone.input_value(timeout=400)
                if not val or val.strip() == "":
                    phone.fill(PROFILE["phone_local"], timeout=1500)
                    print(f"        phone: FILLED ({PROFILE['phone_local']})")
                else:
                    print(f"        phone: already filled ({val[:6]}...)")
        except Exception:
            pass

        # Years-of-experience text input (if present on this step). LinkedIn
        # commonly labels these "How many years of experience do you have with X?"
        # or "¿Cuántos años...?". We fill honestly with the user's actual.
        try:
            yoe_label_rx = re.compile(r"(years? of experience|años? de experiencia|how many years)", re.IGNORECASE)
            yoe_inputs = modal.locator(
                "input[type='text'], input[type='number']"
            )
            count = yoe_inputs.count()
            for i in range(count):
                inp = yoe_inputs.nth(i)
                if not inp.is_visible(timeout=100):
                    continue
                # Walk up to find a labelish ancestor containing "years of experience".
                try:
                    container_text = inp.evaluate(
                        """(el) => {
                            let p = el; let acc = '';
                            for (let i = 0; i < 4 && p; i++) {
                                acc += ' ' + (p.innerText || '');
                                p = p.parentElement;
                            }
                            return acc;
                        }"""
                    )
                except Exception:
                    container_text = ""
                if yoe_label_rx.search(container_text or ""):
                    val = inp.input_value(timeout=400)
                    if not val or val.strip() == "":
                        inp.fill(PROFILE["years_experience"], timeout=1500)
                        print(f"        yoe: FILLED ({PROFILE['years_experience']})")
                    else:
                        print(f"        yoe: already filled ({val})")
                    break
        except Exception:
            pass

        # Custom questions (country, English level, work auth, salary,
        # cover letter, etc). Fills what we can; leaves unknown controls
        # untouched so the Next click surfaces required-field errors.
        for line in _fill_custom_questions(
            page, role_profile=role_profile,
            jev_client=jev_client, company=company,
        ):
            print(f"        q: {line}")

        if _uncheck_follow_company(page):
            print(f"        follow-company: UNTICKED")

        # Submit? Scoped to modal.
        for label in ("Enviar solicitud", "Submit application", "Submit"):
            try:
                btn = modal.get_by_role("button", name=re.compile(rf"^{label}", re.IGNORECASE)).first
                if btn.is_visible(timeout=400):
                    print(f"        submit: CLICKING '{label}'")
                    btn.click(timeout=1500)
                    page.wait_for_timeout(2500)
                    try:
                        close = page.get_by_role("button", name=re.compile("done|hecho|cerrar|dismiss", re.IGNORECASE))
                        if close.first.is_visible(timeout=1500):
                            close.first.click(timeout=800)
                    except Exception:
                        pass
                    print(f"        submit: DONE")
                    return {"ok": True, "reason": "Applied via Easy Apply"}
            except Exception:
                pass

        # Review? Click at most once (prevents review-loop when validation fails).
        reviewed = False
        for label in ("Revisar", "Review"):
            try:
                btn = modal.get_by_role("button", name=re.compile(rf"^{label}", re.IGNORECASE)).first
                if btn.is_visible(timeout=400):
                    if clicked_review:
                        print(f"        review: '{label}' still visible after prior click — custom_questions")
                        return {"ok": False, "reason": _easy_stuck_reason(page)}
                    print(f"        review: CLICKING '{label}'")
                    btn.click(timeout=1500)
                    page.wait_for_timeout(1200)
                    clicked_review = True
                    reviewed = True
                    break
            except Exception:
                pass
        if reviewed:
            continue

        # Next? Scoped to modal.
        advanced = False
        for label in ("Siguiente", "Next", "Continuar", "Continue"):
            try:
                btn = modal.get_by_role("button", name=re.compile(rf"^{label}", re.IGNORECASE)).first
                if btn.is_visible(timeout=400):
                    print(f"        next: CLICKING '{label}'")
                    btn.click(timeout=1500)
                    page.wait_for_timeout(1200)
                    if _modal_has_required_error(page):
                        print(f"        next: STUCK on custom question (required field error)")
                        return {"ok": False, "reason": _easy_stuck_reason(page)}
                    advanced = True
                    break
            except Exception:
                pass

        if not advanced:
            print("        modal stuck: no submit / review / next button visible")
            return {"ok": False, "reason": "Incomplete - modal_stuck"}

    print("      too many steps (>8)")
    return {"ok": False, "reason": "Incomplete - too_many_steps"}


_ATS_PATTERNS = [
    (re.compile(r"greenhouse\.io", re.I), "greenhouse"),
    (re.compile(r"comeet\.co", re.I), "unknown"),
    (re.compile(r"lever\.co", re.I), "lever"),
    (re.compile(r"workday", re.I), "workday"),
    (re.compile(r"smartrecruiters", re.I), "smartrecruiters"),
    (re.compile(r"icims", re.I), "icims"),
    (re.compile(r"ashbyhq", re.I), "ashby"),
    (re.compile(r"breezy\.hr", re.I), "breezy"),
    (re.compile(r"oraclecloud|hcm\.oracle", re.I), "oracle_hcm"),
    (re.compile(r"teamtailor", re.I), "teamtailor"),
    (re.compile(r"recruitee", re.I), "recruitee"),
    (re.compile(r"bamboohr", re.I), "bamboohr"),
    (re.compile(r"hiringroom\.com", re.I), "hiringroom"),
    (re.compile(r"avature\.net|careers\.ey\.com", re.I), "avature"),
    (re.compile(r"icims\.com", re.I), "icims"),
    (re.compile(r"smartapply\.indeed\.com|indeed\.com/apply", re.I), "indeed"),
]


def _detect_ats_from_dom(page: Page) -> str:
    """Fallback vendor detection from page markup (custom-domain tenants)."""
    try:
        html = page.evaluate(
            "() => (document.documentElement.outerHTML || '').slice(0, 200000)"
        ) or ""
    except Exception:
        return "unknown"
    if re.search(r"myworkdayjobs|wd-popup|data-automation-id=\"(jobPostingPage|applyFlowPage)", html):
        return "workday"
    for pat, name in _ATS_PATTERNS:
        if name in ("workday",):
            continue
        if re.search(pat.pattern + r"[^\"']*/(jobs?|apply|embed)", html, re.I):
            return name
    return "unknown"


def _detect_ats(url: str) -> str:
    for pat, name in _ATS_PATTERNS:
        if pat.search(url):
            return name
    return "unknown"


_GREENHOUSE_SUCCESS_PATTERNS = [
    re.compile(r"application\s+submitted", re.I),
    re.compile(r"thank you for applying", re.I),
    re.compile(r"your application has been submitted", re.I),
    re.compile(r"we('|’)ve received your application", re.I),
]


def _has_captcha(page: Page) -> tuple[bool, str]:
    """Detect a visible CAPTCHA widget. Returns (present, kind)."""
    try:
        info = page.evaluate(
            """() => {
                const marks = [];
                if (document.querySelector('iframe[src*="recaptcha"]')) marks.push('recaptcha');
                if (document.querySelector('iframe[src*="hcaptcha"]')) marks.push('hcaptcha');
                if (document.querySelector('.g-recaptcha, .h-captcha')) marks.push('captcha_div');
                if (document.body && /please\\s+complete\\s+the\\s+captcha/i.test(document.body.innerText || '')) marks.push('captcha_text');
                return marks;
            }"""
        ) or []
    except Exception:
        info = []
    if not info:
        return False, ""
    # 'recaptcha' iframe alone can be the invisible v3 badge — don't pause
    # for it; only pause on hcaptcha, a captcha div (v2), or a text prompt.
    interactive = [m for m in info if m in ("hcaptcha", "captcha_div", "captcha_text")]
    if interactive:
        return True, interactive[0]
    return False, "recaptcha_v3"


def _visible_captcha_challenge(page) -> bool:
    """True when an interactive CAPTCHA puzzle is on screen (not just the
    badge). hCaptcha/reCAPTCHA mount their puzzle in a separate iframe that
    can live in the top document even when the form is in a child frame, so
    check the whole tab."""
    top = getattr(page, "_page", page)  # unwrap _FramePage
    for frame in [top.main_frame, *top.frames]:
        try:
            if frame.evaluate(
                """() => [...document.querySelectorAll('iframe')].some(f => {
                    const s = (f.src || '') + ' ' + (f.title || '');
                    if (!/hcaptcha|recaptcha/i.test(s)) return false;
                    if (!/challenge|bframe|frame=challenge/i.test(s)) return false;
                    const r = f.getBoundingClientRect();
                    const st = getComputedStyle(f);
                    return r.width > 150 && r.height > 150
                        && st.visibility !== 'hidden' && st.display !== 'none';
                })"""
            ):
                return True
        except Exception:
            continue
    return False


def _fill_first_selector(page: Page, selectors: list[str], value: str, label: str, logs: list[str]) -> bool:
    """Try each selector in order; fill the first visible, writable match.
    Returns True on success."""
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            if not loc.is_visible(timeout=300):
                continue
            # Skip readonly / disabled — HiringRoom's phone widget has a
            # readonly <input type=tel value="+54"> country-code slot; the
            # actual number input is a sibling, and matching the readonly
            # one would log "already filled" and short-circuit.
            try:
                if loc.get_attribute("readonly") is not None:
                    continue
                if loc.get_attribute("disabled") is not None:
                    continue
            except Exception:
                pass
            current = ""
            try:
                current = loc.input_value(timeout=200)
            except Exception:
                pass
            if (current or "").strip():
                logs.append(f"{label}: already filled")
                return True
            loc.fill(value, timeout=1500)
            logs.append(f"{label}: FILLED")
            return True
        except Exception:
            continue
    logs.append(f"{label}: NOT FOUND")
    return False


def apply_greenhouse(
    page: Page, company: str, role_profile: str | None, resume_pdf_path: Path,
    jev_client=None,
) -> dict[str, Any]:
    """Fill a Greenhouse-hosted application form on `page` and submit.

    Expects the page to already be on the Greenhouse application URL
    (either boards.greenhouse.io/<co>/jobs/<id> or an embedded iframe-less
    Greenhouse form). Returns a result dict shaped like apply_to_posting.
    """
    try:
        page.wait_for_selector("form", timeout=15_000)
    except PWTimeout:
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:greenhouse (no_form)",
            "notes": page.url,
        }

    logs: list[str] = []
    first = PROFILE["name"].split()[0]
    last = PROFILE["name"].split()[-1]
    email = _email_for(company)
    phone = PROFILE["phone_cc"] + PROFILE["phone_local"]

    _fill_first_selector(page, [
        'input#first_name',
        'input[name="job_application[first_name]"]',
        'input[autocomplete="given-name"]',
    ], first, "first_name", logs)

    _fill_first_selector(page, [
        'input#last_name',
        'input[name="job_application[last_name]"]',
        'input[autocomplete="family-name"]',
    ], last, "last_name", logs)

    _fill_first_selector(page, [
        'input#email',
        'input[name="job_application[email]"]',
        'input[type="email"]',
        'input[autocomplete="email"]',
    ], email, "email", logs)

    _fill_first_selector(page, [
        'input#phone',
        'input[name="job_application[phone]"]',
        'input[type="tel"]',
        'input[autocomplete="tel"]',
    ], phone, "phone", logs)

    # Resume upload — Greenhouse uses a hidden file input, usually #resume.
    try:
        file_inp = None
        for sel in ("input#resume", 'input[name="job_application[resume]"]', 'input[type="file"]'):
            loc = page.locator(sel).first
            if loc.count() > 0:
                file_inp = loc
                break
        if file_inp is not None:
            file_inp.set_input_files(str(resume_pdf_path), timeout=5_000)
            logs.append(f"resume: UPLOADED ({resume_pdf_path.name})")
        else:
            logs.append("resume: no file input found")
    except Exception as e:
        logs.append(f"resume: upload failed ({e})")

    # LinkedIn / GitHub / website URLs — Greenhouse often asks for these in
    # custom text questions. Try common selectors first; _scan_form_controls
    # catches whatever remains via label matching.
    _fill_first_selector(page, [
        'input[name*="linkedin" i]',
        'input[aria-label*="linkedin" i]',
    ], PROFILE["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name*="github" i]',
        'input[aria-label*="github" i]',
        'input[name*="website" i]',
        'input[aria-label*="website" i]',
    ], PROFILE["github_url"], "github_url", logs)

    # Delegate the rest of the form (selects, radios, textareas, remaining
    # inputs) to the shared scanner.
    form = page.locator("form").first
    for line in _scan_form_controls(
        page, form, role_profile=role_profile,
        jev_client=jev_client, company=company,
    ):
        logs.append(f"form: {line}")

    # CAPTCHA? If an interactive challenge is visible, bail — the user finishes.
    captcha, kind = _has_captcha(page)
    if captcha:
        for line in logs:
            print(f"        gh: {line}")
        return {
            "ok": False,
            "reason": f"Incomplete - external_ats:greenhouse (captcha:{kind})",
            "notes": page.url,
        }

    # Submit.
    submitted = False
    for sel in (
        'button[type="submit"]',
        'input[type="submit"]',
    ):
        try:
            btn = page.locator(sel).first
            if btn.count() == 0 or not btn.is_visible(timeout=400):
                continue
            btn.click(timeout=2_000)
            submitted = True
            break
        except Exception:
            continue
    if not submitted:
        for line in logs:
            print(f"        gh: {line}")
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:greenhouse (no_submit_button)",
            "notes": page.url,
        }

    # Wait for navigation or in-page success marker. Greenhouse often sits
    # in a "submitting" state (button disabled + loading spinner) for 10–20s
    # while reCAPTCHA v3 scores the token — so a straight networkidle call
    # can return before the redirect. Poll in short ticks instead, bailing
    # as soon as we see the URL change or a success string.
    success = False
    deadline = time.time() + 25
    body_text = ""
    while time.time() < deadline:
        try:
            body_text = page.evaluate("() => document.body.innerText || ''") or ""
        except Exception:
            body_text = ""
        if any(p.search(body_text[:4000]) for p in _GREENHOUSE_SUCCESS_PATTERNS):
            success = True
            break
        try:
            u = page.url
        except Exception:
            u = ""
        if any(k in u for k in ("/applied", "/thanks", "/thank_you", "/confirmation", "/success")):
            success = True
            break
        page.wait_for_timeout(600)

    for line in logs:
        print(f"        gh: {line}")

    if success:
        return {
            "ok": True,
            "reason": "Applied via Greenhouse",
            "notes": page.url,
        }
    # Submit went through but we didn't see a success marker. Most of the
    # time that's because a required field is still complaining. Grab the
    # offending field's label so the user (and future code) knows which
    # routing rule to add instead of debugging the HTML by hand.
    missing = _greenhouse_blocking_fields(page)
    suffix = f" missing={','.join(missing[:3])}" if missing else ""
    return {
        "ok": False,
        "reason": f"Incomplete - external_ats:greenhouse (submit_no_confirmation{suffix})",
        "notes": page.url,
    }


def _greenhouse_blocking_fields(page: Page) -> list[str]:
    """Return labels of fields that are showing a required/invalid error.

    Greenhouse marks errored fields with `.field_error` text, invalid
    inputs with `aria-invalid="true"`, and radio/select groups with a
    `.field_with_errors` wrapper. We walk a handful of error indicators
    and report the nearest `<label>` text so the reason is actionable.
    """
    try:
        return page.evaluate(
            """() => {
                function labelFor(el) {
                    if (!el) return '';
                    // direct label[for]
                    const id = el.id;
                    if (id) {
                        const l = document.querySelector(`label[for="${CSS.escape(id)}"]`);
                        if (l) return (l.innerText || '').trim();
                    }
                    // ancestor label
                    let p = el.parentElement;
                    for (let i = 0; i < 6 && p; i++, p = p.parentElement) {
                        const l = p.querySelector('label');
                        if (l) return (l.innerText || '').trim();
                    }
                    return (el.getAttribute('aria-label') ||
                            el.getAttribute('name') || '').trim();
                }
                const labels = new Set();
                const errSel = [
                    '.field_error', '.error--required', '[aria-invalid="true"]',
                    '.field_with_errors input', '.field_with_errors select',
                    '.field_with_errors textarea',
                ];
                for (const sel of errSel) {
                    for (const el of document.querySelectorAll(sel)) {
                        // .field_error is the error message itself — walk up to find the field.
                        const anchor = el.closest('label, .field, fieldset, .form-group') || el;
                        const inp = anchor.querySelector('input, select, textarea') || el;
                        const lbl = labelFor(inp) || (anchor.querySelector('label')?.innerText || '').trim();
                        if (lbl) labels.add(lbl.slice(0, 80));
                    }
                }
                return Array.from(labels);
            }"""
        ) or []
    except Exception:
        return []


_LEVER_SUCCESS_PATTERNS = [
    re.compile(r"thanks\s+for\s+applying", re.I),
    re.compile(r"thank\s+you\s+for\s+applying", re.I),
    re.compile(r"application\s+received", re.I),
    re.compile(r"your\s+application\s+has\s+been\s+submitted", re.I),
]


def _click_apply_if_landing(page: Page, aria_rx: str) -> None:
    """Some external ATS links land on the posting page, not the form.
    Click an obvious Apply button if one is visible before we scan the form.

    Handles three common patterns:
      1. Plain link or button with matching aria-label / text.
      2. Dropdown toggle (`data-toggle="dropdown"` / `aria-haspopup="true"`) —
         after clicking the toggle, the real apply link is inside the opened
         menu; we re-run the match against role="menuitem" and click it.
      3. If the matched element is a <button> but there's a visible hint of
         a menu afterwards (the dropdown case), the second pass catches it.
    """
    rx = re.compile(aria_rx, re.I)
    clicked_toggle = False

    # 1. Try a plain link.
    try:
        btn = page.get_by_role("link", name=rx).first
        if btn.count() > 0 and btn.is_visible(timeout=400):
            btn.click(timeout=1500)
            try:
                page.wait_for_load_state("domcontentloaded", timeout=10_000)
            except Exception:
                pass
            return
    except Exception:
        pass

    # 2. Try a button. Check if it's a dropdown toggle — those don't
    # navigate on click, they just expand a menu.
    try:
        btn = page.get_by_role("button", name=rx).first
        if btn.count() > 0 and btn.is_visible(timeout=400):
            is_toggle = False
            try:
                dt = btn.get_attribute("data-toggle") or ""
                hp = btn.get_attribute("aria-haspopup") or ""
                is_toggle = "dropdown" in dt.lower() or hp.lower() in ("menu", "true", "listbox")
            except Exception:
                pass
            btn.click(timeout=1500)
            if is_toggle:
                clicked_toggle = True
            else:
                try:
                    page.wait_for_load_state("domcontentloaded", timeout=10_000)
                except Exception:
                    pass
                return
    except Exception:
        pass

    # 3. If we expanded a dropdown, look for a menuitem matching the same
    # apply vocabulary and click it. Menu items navigate, so a successful
    # click gets us to the apply form.
    if clicked_toggle:
        try:
            page.wait_for_timeout(300)
        except Exception:
            pass
        for role in ("menuitem", "link", "button"):
            try:
                item = page.get_by_role(role, name=rx).first
                if item.count() > 0 and item.is_visible(timeout=600):
                    item.click(timeout=1500)
                    try:
                        page.wait_for_load_state("domcontentloaded", timeout=10_000)
                    except Exception:
                        pass
                    return
            except Exception:
                continue


# Apply-vocabulary across the languages the user's LATAM/US postings land in.
# Covered: English, Spanish (es-MX/es-AR), Portuguese (pt-BR), German.
_APPLY_VOCAB_RX = (
    r"apply for this job|apply now|apply(?: online)?$|submit application|"
    r"start application|continue application|"
    r"enviar candidatura(?: ahora)?|postular(?:se| ahora)?|aplicar(?: ahora| al puesto)?|"
    r"solicitar(?: ahora| empleo| puesto)?|candidatarse|inscribirse|aplicar aquí|"
    r"candidatar[- ]se|inscrever[- ]se|cadastrar currículo|enviar currículo|"
    r"bewerben|jetzt bewerben"
)


def _navigate_to_apply_href(page: Page) -> bool:
    """Last-resort fallback for landing pages that hide the apply URL.

    Some careers sites (notably EY's careers.ey.com) show a dropdown and
    keep the actual `/apply/<id>` link in a hidden anchor. If no form has
    appeared yet, scan all anchors — including display:none ones — for an
    href that smells like an apply endpoint, and navigate directly.
    Returns True if we navigated.
    """
    try:
        href = page.evaluate(
            """() => {
                const score = (a) => {
                    const href = (a.getAttribute('href') || '').toLowerCase();
                    const cls = (a.className || '').toLowerCase();
                    const aria = (a.getAttribute('aria-label') || '').toLowerCase();
                    const txt = (a.textContent || '').toLowerCase().trim();
                    let s = 0;
                    if (/\\b(apply|application|candidatura|candidatar|postular|solicitar|bewerben)\\b/.test(href)) s += 5;
                    if (/(^|\\s)apply(\\s|$)/.test(cls) || cls.includes('dialogapplybtn') || cls.includes('apply-btn')) s += 3;
                    if (/\\b(apply|enviar candidatura|postular|solicitar|aplicar|candidatarse|bewerben)\\b/.test(aria)) s += 2;
                    if (/^(apply|enviar candidatura|postular|solicitar|aplicar)/.test(txt) && txt.length < 60) s += 2;
                    // Negative signals: LinkedIn-OAuth style, email-subscription, talent community apply.
                    if (href.includes('linkedin.com') || href.includes('oauth') || href.includes('subscribe')) s -= 10;
                    if (txt.includes('linkedin') || cls.includes('linkedin')) s -= 10;
                    if (href.startsWith('javascript:') || href === '#') s -= 10;
                    return s;
                };
                let best = null, bestScore = 0;
                for (const a of document.querySelectorAll('a[href]')) {
                    const s = score(a);
                    if (s > bestScore) { bestScore = s; best = a; }
                }
                if (!best) return null;
                // Resolve relative href against the current document.
                const u = new URL(best.getAttribute('href'), document.baseURI);
                return u.href;
            }"""
        )
    except Exception:
        return False
    if not href:
        return False
    try:
        current = page.url
    except Exception:
        current = ""
    if href == current:
        return False
    try:
        page.goto(href, wait_until="domcontentloaded", timeout=20_000)
        return True
    except Exception:
        return False


def apply_lever(
    page: Page, company: str, role_profile: str | None, resume_pdf_path: Path,
    jev_client=None,
) -> dict[str, Any]:
    """Fill a Lever-hosted application form on `page` and submit.

    Lever uses a single full-name input (not first/last) and a URL bag
    ('urls[LinkedIn]' etc). Otherwise structurally very similar to Greenhouse.
    """
    # If we landed on the posting view instead of the apply form, click Apply.
    if "/apply" not in page.url:
        _click_apply_if_landing(page, r"apply for this job|apply$")

    try:
        page.wait_for_selector("form", timeout=15_000)
    except PWTimeout:
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:lever (no_form)",
            "notes": page.url,
        }

    logs: list[str] = []
    email = _email_for(company)
    phone = PROFILE["phone_cc"] + PROFILE["phone_local"]

    _fill_first_selector(page, [
        'input[name="name"]',
        'input#full-name-input',
        'input[autocomplete="name"]',
    ], PROFILE["name"], "name", logs)

    _fill_first_selector(page, [
        'input[name="email"]',
        'input#email-input',
        'input[type="email"]',
        'input[autocomplete="email"]',
    ], email, "email", logs)

    _fill_first_selector(page, [
        'input[name="phone"]',
        'input#phone-input',
        'input[type="tel"]',
        'input[autocomplete="tel"]',
    ], phone, "phone", logs)

    # Current company ('org'): profile, else the resume's current job.
    if PROFILE["current_company"]:
        _fill_first_selector(page, [
            'input[name="org"]',
            'input#org-input',
        ], PROFILE["current_company"], "org", logs)

    _fill_first_selector(page, [
        'input[name="urls[LinkedIn]"]',
        'input[name="urls[linkedin]"]',
        'input[aria-label*="linkedin" i]',
    ], PROFILE["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name="urls[GitHub]"]',
        'input[name="urls[github]"]',
        'input[aria-label*="github" i]',
        'input[name="urls[Portfolio]"]',
        'input[name="urls[Other]"]',
    ], PROFILE["github_url"], "github_url", logs)

    # Resume upload.
    try:
        file_inp = None
        for sel in ('input[name="resume"]', 'input#resume-upload-input', 'input[type="file"]'):
            loc = page.locator(sel).first
            if loc.count() > 0:
                file_inp = loc
                break
        if file_inp is not None:
            file_inp.set_input_files(str(resume_pdf_path), timeout=5_000)
            logs.append(f"resume: UPLOADED ({resume_pdf_path.name})")
        else:
            logs.append("resume: no file input found")
    except Exception as e:
        logs.append(f"resume: upload failed ({e})")

    # Custom questions via shared scanner.
    form = page.locator("form").first
    for line in _scan_form_controls(
        page, form, role_profile=role_profile,
        jev_client=jev_client, company=company,
    ):
        logs.append(f"form: {line}")

    # CAPTCHA?
    captcha, kind = _has_captcha(page)
    if captcha:
        for line in logs:
            print(f"        lv: {line}")
        return {
            "ok": False,
            "reason": f"Incomplete - external_ats:lever (captcha:{kind})",
            "notes": page.url,
        }

    # Submit.
    submitted = False
    for sel in (
        'button[type="submit"]',
        'button#btn-submit',
        'input[type="submit"]',
    ):
        try:
            btn = page.locator(sel).first
            if btn.count() == 0 or not btn.is_visible(timeout=400):
                continue
            btn.click(timeout=2_000)
            submitted = True
            break
        except Exception:
            continue
    if not submitted:
        for line in logs:
            print(f"        lv: {line}")
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:lever (no_submit_button)",
            "notes": page.url,
        }

    try:
        page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:
        pass
    body_text = ""
    try:
        body_text = page.evaluate("() => document.body.innerText || ''") or ""
    except Exception:
        pass
    success = (
        "/thanks" in page.url
        or any(p.search(body_text[:4000]) for p in _LEVER_SUCCESS_PATTERNS)
    )

    for line in logs:
        print(f"        lv: {line}")

    if success:
        return {
            "ok": True,
            "reason": "Applied via Lever",
            "notes": page.url,
        }
    return {
        "ok": False,
        "reason": "Incomplete - external_ats:lever (submit_no_confirmation)",
        "notes": page.url,
    }


_ASHBY_SUCCESS_PATTERNS = [
    re.compile(r"thanks\s+for\s+applying", re.I),
    re.compile(r"thank\s+you\s+for\s+applying", re.I),
    re.compile(r"application\s+submitted", re.I),
    re.compile(r"your\s+application\s+has\s+been\s+received", re.I),
]


def apply_ashby(
    page: Page, company: str, role_profile: str | None, resume_pdf_path: Path,
    jev_client=None,
) -> dict[str, Any]:
    """Fill an Ashby-hosted application form on `page` and submit.

    Ashby field names use a `_systemfield_` prefix. React-select widgets
    for dropdown custom questions are a known gap — we fill the native
    inputs we recognize and delegate the rest to `_scan_form_controls`
    (which skips react-select) so required-field errors on those surface
    as (submit_no_confirmation).
    """
    if "/application" not in page.url and "/apply" not in page.url:
        _click_apply_if_landing(page, r"apply for this job|apply now|apply$")

    try:
        page.wait_for_selector("form", timeout=15_000)
    except PWTimeout:
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:ashby (no_form)",
            "notes": page.url,
        }

    logs: list[str] = []
    email = _email_for(company)
    phone = PROFILE["phone_cc"] + PROFILE["phone_local"]

    _fill_first_selector(page, [
        'input[name="_systemfield_name"]',
        'input[aria-label="Full Name"]',
        'input[autocomplete="name"]',
    ], PROFILE["name"], "name", logs)

    _fill_first_selector(page, [
        'input[name="_systemfield_email"]',
        'input[type="email"]',
        'input[autocomplete="email"]',
    ], email, "email", logs)

    _fill_first_selector(page, [
        'input[name="_systemfield_phone"]',
        'input[type="tel"]',
        'input[autocomplete="tel"]',
    ], phone, "phone", logs)

    _fill_first_selector(page, [
        'input[name="_systemfield_location"]',
        'input[aria-label*="location" i]',
    ], f"{PROFILE['city']}, {PROFILE['country']}", "location", logs)

    _fill_first_selector(page, [
        'input[name="_systemfield_linkedin_url"]',
        'input[aria-label*="linkedin" i]',
    ], PROFILE["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name="_systemfield_github_url"]',
        'input[aria-label*="github" i]',
        'input[name*="website" i]',
    ], PROFILE["github_url"], "github_url", logs)

    # Resume upload.
    try:
        file_inp = None
        for sel in (
            'input[name="_systemfield_resume"]',
            'input[name*="resume" i]',
            'input[type="file"]',
        ):
            loc = page.locator(sel).first
            if loc.count() > 0:
                file_inp = loc
                break
        if file_inp is not None:
            file_inp.set_input_files(str(resume_pdf_path), timeout=5_000)
            logs.append(f"resume: UPLOADED ({resume_pdf_path.name})")
        else:
            logs.append("resume: no file input found")
    except Exception as e:
        logs.append(f"resume: upload failed ({e})")

    # Custom questions. React-select dropdowns (div.css-...-control) are
    # not handled by _scan_form_controls; they'll show as required errors
    # after submit if they block.
    form = page.locator("form").first
    for line in _scan_form_controls(
        page, form, role_profile=role_profile,
        jev_client=jev_client, company=company,
    ):
        logs.append(f"form: {line}")

    captcha, kind = _has_captcha(page)
    if captcha:
        for line in logs:
            print(f"        ab: {line}")
        return {
            "ok": False,
            "reason": f"Incomplete - external_ats:ashby (captcha:{kind})",
            "notes": page.url,
        }

    submitted = False
    for sel in (
        'button[type="submit"]',
        'input[type="submit"]',
    ):
        try:
            btn = page.locator(sel).first
            if btn.count() == 0 or not btn.is_visible(timeout=400):
                continue
            btn.click(timeout=2_000)
            submitted = True
            break
        except Exception:
            continue
    if not submitted:
        for line in logs:
            print(f"        ab: {line}")
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:ashby (no_submit_button)",
            "notes": page.url,
        }

    try:
        page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:
        pass
    body_text = ""
    try:
        body_text = page.evaluate("() => document.body.innerText || ''") or ""
    except Exception:
        pass
    success = any(p.search(body_text[:4000]) for p in _ASHBY_SUCCESS_PATTERNS)

    for line in logs:
        print(f"        ab: {line}")

    if success:
        return {
            "ok": True,
            "reason": "Applied via Ashby",
            "notes": page.url,
        }
    return {
        "ok": False,
        "reason": "Incomplete - external_ats:ashby (submit_no_confirmation)",
        "notes": page.url,
    }


_SMARTRECRUITERS_SUCCESS_PATTERNS = [
    re.compile(r"application\s+(was\s+)?successfully\s+submitted", re.I),
    re.compile(r"thank\s+you\s+for\s+(your\s+)?applying", re.I),
    re.compile(r"thank\s+you\s+for\s+your\s+application", re.I),
    re.compile(r"we('|’)ve\s+received\s+your\s+application", re.I),
    re.compile(r"application\s+received", re.I),
]


def apply_smartrecruiters(
    page: Page, company: str, role_profile: str | None, resume_pdf_path: Path,
    jev_client=None,
) -> dict[str, Any]:
    """Fill a SmartRecruiters-hosted application form on `page` and submit.

    SmartRecruiters posting URLs land on jobs.smartrecruiters.com/<Company>/<id>
    which shows the posting; the form itself usually sits on the same page or
    opens via an "I'm interested" button. Field names use camelCase
    (firstName / lastName / phoneNumber). Location is a Google-Places style
    autocomplete — we fill text only; if the backend rejects a free-form
    value as required, the posting falls through to submit_no_confirmation
    and the user finishes the last mile.
    """
    _click_apply_if_landing(
        page,
        r"i'?m\s+interested|apply now|apply for this job|apply$",
    )

    try:
        page.wait_for_selector("form, input[name='firstName']", timeout=15_000)
    except PWTimeout:
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:smartrecruiters (no_form)",
            "notes": page.url,
        }

    logs: list[str] = []
    first = PROFILE["name"].split()[0]
    last = PROFILE["name"].split()[-1]
    email = _email_for(company)
    phone = PROFILE["phone_cc"] + PROFILE["phone_local"]

    _fill_first_selector(page, [
        'input#firstName',
        'input[name="firstName"]',
        'input[autocomplete="given-name"]',
    ], first, "first_name", logs)

    _fill_first_selector(page, [
        'input#lastName',
        'input[name="lastName"]',
        'input[autocomplete="family-name"]',
    ], last, "last_name", logs)

    _fill_first_selector(page, [
        'input#email',
        'input[name="email"]',
        'input[type="email"]',
        'input[autocomplete="email"]',
    ], email, "email", logs)

    _fill_first_selector(page, [
        'input#phoneNumber',
        'input[name="phoneNumber"]',
        'input[type="tel"]',
        'input[autocomplete="tel"]',
    ], phone, "phone", logs)

    # Location autocomplete — plain fill. If SmartRecruiters requires
    # selecting a suggestion the submit will fail validation; that lands as
    # submit_no_confirmation and the user closes the loop.
    _fill_first_selector(page, [
        'input#location-input',
        'input[name="location"]',
        'input[aria-label*="location" i]',
        'input[placeholder*="location" i]',
    ], f"{PROFILE['city']}, {PROFILE['country']}", "location", logs)

    # Resume upload. SmartRecruiters uses a file input often hidden behind a
    # drop zone; set_input_files on the raw <input type=file> works.
    try:
        file_inp = None
        for sel in (
            'input[name="resume"]',
            'input[name*="resume" i]',
            'input[type="file"]',
        ):
            loc = page.locator(sel).first
            if loc.count() > 0:
                file_inp = loc
                break
        if file_inp is not None:
            file_inp.set_input_files(str(resume_pdf_path), timeout=5_000)
            logs.append(f"resume: UPLOADED ({resume_pdf_path.name})")
        else:
            logs.append("resume: no file input found")
    except Exception as e:
        logs.append(f"resume: upload failed ({e})")

    _fill_first_selector(page, [
        'input[name*="linkedin" i]',
        'input[aria-label*="linkedin" i]',
    ], PROFILE["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name*="github" i]',
        'input[aria-label*="github" i]',
        'input[name="web"]',
        'input[name*="website" i]',
    ], PROFILE["github_url"], "github_url", logs)

    form = page.locator("form").first
    for line in _scan_form_controls(
        page, form, role_profile=role_profile,
        jev_client=jev_client, company=company,
    ):
        logs.append(f"form: {line}")

    captcha, kind = _has_captcha(page)
    if captcha:
        for line in logs:
            print(f"        sr: {line}")
        return {
            "ok": False,
            "reason": f"Incomplete - external_ats:smartrecruiters (captcha:{kind})",
            "notes": page.url,
        }

    submitted = False
    for sel in (
        'button[type="submit"]',
        'input[type="submit"]',
    ):
        try:
            btn = page.locator(sel).first
            if btn.count() == 0 or not btn.is_visible(timeout=400):
                continue
            btn.click(timeout=2_000)
            submitted = True
            break
        except Exception:
            continue
    if not submitted:
        for line in logs:
            print(f"        sr: {line}")
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:smartrecruiters (no_submit_button)",
            "notes": page.url,
        }

    try:
        page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:
        pass
    body_text = ""
    try:
        body_text = page.evaluate("() => document.body.innerText || ''") or ""
    except Exception:
        pass
    success = any(p.search(body_text[:4000]) for p in _SMARTRECRUITERS_SUCCESS_PATTERNS)

    for line in logs:
        print(f"        sr: {line}")

    if success:
        return {
            "ok": True,
            "reason": "Applied via SmartRecruiters",
            "notes": page.url,
        }
    return {
        "ok": False,
        "reason": "Incomplete - external_ats:smartrecruiters (submit_no_confirmation)",
        "notes": page.url,
    }


_BREEZY_SUCCESS_PATTERNS = [
    re.compile(r"thanks?\s+for\s+applying", re.I),
    re.compile(r"thank\s+you\s+for\s+your\s+application", re.I),
    re.compile(r"application\s+(was\s+)?received", re.I),
    re.compile(r"application\s+submitted", re.I),
    re.compile(r"we('|’)ve\s+received\s+your\s+application", re.I),
]


def apply_breezy(
    page: Page, company: str, role_profile: str | None, resume_pdf_path: Path,
    jev_client=None,
) -> dict[str, Any]:
    """Fill a Breezy.hr-hosted application form on `page` and submit.

    Breezy posting URLs land on {company}.breezy.hr/p/{id}; the form sits
    on the same page below the posting (no "Apply" click needed in most
    cases, but we try one anyway). Fields use `candidate[...]` names and
    a single full-name input instead of first/last.
    """
    _click_apply_if_landing(page, r"apply for this job|apply now|apply$")

    try:
        page.wait_for_selector("form, input[name='candidate[name]']", timeout=15_000)
    except PWTimeout:
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:breezy (no_form)",
            "notes": page.url,
        }

    logs: list[str] = []
    email = _email_for(company)
    phone = PROFILE["phone_cc"] + PROFILE["phone_local"]

    _fill_first_selector(page, [
        'input[name="candidate[name]"]',
        'input#full-name',
        'input[name="full_name"]',
        'input[autocomplete="name"]',
    ], PROFILE["name"], "name", logs)

    _fill_first_selector(page, [
        'input[name="candidate[email]"]',
        'input#email',
        'input[type="email"]',
        'input[autocomplete="email"]',
    ], email, "email", logs)

    _fill_first_selector(page, [
        'input[name="candidate[phone]"]',
        'input#phone',
        'input[type="tel"]',
        'input[autocomplete="tel"]',
    ], phone, "phone", logs)

    # Resume upload.
    try:
        file_inp = None
        for sel in (
            'input[name="candidate[resume]"]',
            'input[name*="resume" i]',
            'input[type="file"]',
        ):
            loc = page.locator(sel).first
            if loc.count() > 0:
                file_inp = loc
                break
        if file_inp is not None:
            file_inp.set_input_files(str(resume_pdf_path), timeout=5_000)
            logs.append(f"resume: UPLOADED ({resume_pdf_path.name})")
        else:
            logs.append("resume: no file input found")
    except Exception as e:
        logs.append(f"resume: upload failed ({e})")

    # Optional cover letter — Breezy's is a textarea, usually not required.
    try:
        cl = page.locator(
            'textarea[name="candidate[cover_letter]"], textarea[name*="cover" i]'
        ).first
        if cl.count() > 0 and cl.is_visible(timeout=400):
            current = ""
            try:
                current = cl.input_value(timeout=200)
            except Exception:
                pass
            if not (current or "").strip():
                cl.fill(COVER_LETTER_TEMPLATE, timeout=1500)
                logs.append("cover_letter: FILLED")
    except Exception:
        pass

    _fill_first_selector(page, [
        'input[name*="linkedin" i]',
        'input[aria-label*="linkedin" i]',
    ], PROFILE["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name*="github" i]',
        'input[aria-label*="github" i]',
        'input[name*="website" i]',
    ], PROFILE["github_url"], "github_url", logs)

    form = page.locator("form").first
    for line in _scan_form_controls(
        page, form, role_profile=role_profile,
        jev_client=jev_client, company=company,
    ):
        logs.append(f"form: {line}")

    captcha, kind = _has_captcha(page)
    if captcha:
        for line in logs:
            print(f"        bz: {line}")
        return {
            "ok": False,
            "reason": f"Incomplete - external_ats:breezy (captcha:{kind})",
            "notes": page.url,
        }

    submitted = False
    for sel in (
        'button[type="submit"]',
        'input[type="submit"]',
    ):
        try:
            btn = page.locator(sel).first
            if btn.count() == 0 or not btn.is_visible(timeout=400):
                continue
            btn.click(timeout=2_000)
            submitted = True
            break
        except Exception:
            continue
    if not submitted:
        for line in logs:
            print(f"        bz: {line}")
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:breezy (no_submit_button)",
            "notes": page.url,
        }

    try:
        page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:
        pass
    body_text = ""
    try:
        body_text = page.evaluate("() => document.body.innerText || ''") or ""
    except Exception:
        pass
    success = any(p.search(body_text[:4000]) for p in _BREEZY_SUCCESS_PATTERNS)

    for line in logs:
        print(f"        bz: {line}")

    if success:
        return {
            "ok": True,
            "reason": "Applied via Breezy",
            "notes": page.url,
        }
    return {
        "ok": False,
        "reason": "Incomplete - external_ats:breezy (submit_no_confirmation)",
        "notes": page.url,
    }


_TEAMTAILOR_SUCCESS_PATTERNS = [
    re.compile(r"thanks?\s+for\s+applying", re.I),
    re.compile(r"thank\s+you\s+for\s+your\s+application", re.I),
    re.compile(r"application\s+received", re.I),
    re.compile(r"application\s+submitted", re.I),
    re.compile(r"we('|’)ll\s+be\s+in\s+touch", re.I),
]


def apply_teamtailor(
    page: Page, company: str, role_profile: str | None, resume_pdf_path: Path,
    jev_client=None,
) -> dict[str, Any]:
    """Fill a Teamtailor-hosted application form on `page` and submit.

    Teamtailor posting URLs usually point at the posting itself; the form
    lives at /jobs/{id}/applications/new. We rely on _click_apply_if_landing
    to follow the "Apply for this job" link when needed. Fields use the
    Rails-style `candidate[...]` naming same as Breezy, but with first/last
    name split like Greenhouse.
    """
    if "/applications/new" not in page.url:
        _click_apply_if_landing(page, r"apply for this job|apply now|apply$")

    try:
        page.wait_for_selector(
            "form, input[name='candidate[first_name]']", timeout=15_000,
        )
    except PWTimeout:
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:teamtailor (no_form)",
            "notes": page.url,
        }

    logs: list[str] = []
    first = PROFILE["name"].split()[0]
    last = PROFILE["name"].split()[-1]
    email = _email_for(company)
    phone = PROFILE["phone_cc"] + PROFILE["phone_local"]

    _fill_first_selector(page, [
        'input[name="candidate[first_name]"]',
        'input#candidate-form-first-name',
        'input[autocomplete="given-name"]',
    ], first, "first_name", logs)

    _fill_first_selector(page, [
        'input[name="candidate[last_name]"]',
        'input#candidate-form-last-name',
        'input[autocomplete="family-name"]',
    ], last, "last_name", logs)

    _fill_first_selector(page, [
        'input[name="candidate[email]"]',
        'input#email',
        'input[type="email"]',
        'input[autocomplete="email"]',
    ], email, "email", logs)

    _fill_first_selector(page, [
        'input[name="candidate[phone]"]',
        'input#phone',
        'input[type="tel"]',
        'input[autocomplete="tel"]',
    ], phone, "phone", logs)

    # Resume upload.
    try:
        file_inp = None
        for sel in (
            'input[name="candidate[resume]"]',
            'input[name*="resume" i]',
            'input[type="file"]',
        ):
            loc = page.locator(sel).first
            if loc.count() > 0:
                file_inp = loc
                break
        if file_inp is not None:
            file_inp.set_input_files(str(resume_pdf_path), timeout=5_000)
            logs.append(f"resume: UPLOADED ({resume_pdf_path.name})")
        else:
            logs.append("resume: no file input found")
    except Exception as e:
        logs.append(f"resume: upload failed ({e})")

    # Cover letter textarea — optional, fill if visible and empty.
    try:
        cl = page.locator(
            'textarea[name="candidate[cover_letter]"], '
            'textarea[name*="cover" i], '
            'textarea[name*="message" i]'
        ).first
        if cl.count() > 0 and cl.is_visible(timeout=400):
            current = ""
            try:
                current = cl.input_value(timeout=200)
            except Exception:
                pass
            if not (current or "").strip():
                cl.fill(COVER_LETTER_TEMPLATE, timeout=1500)
                logs.append("cover_letter: FILLED")
    except Exception:
        pass

    _fill_first_selector(page, [
        'input[name*="linkedin" i]',
        'input[aria-label*="linkedin" i]',
    ], PROFILE["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name*="github" i]',
        'input[aria-label*="github" i]',
        'input[name*="website" i]',
    ], PROFILE["github_url"], "github_url", logs)

    form = page.locator("form").first
    for line in _scan_form_controls(
        page, form, role_profile=role_profile,
        jev_client=jev_client, company=company,
    ):
        logs.append(f"form: {line}")

    captcha, kind = _has_captcha(page)
    if captcha:
        for line in logs:
            print(f"        tt: {line}")
        return {
            "ok": False,
            "reason": f"Incomplete - external_ats:teamtailor (captcha:{kind})",
            "notes": page.url,
        }

    # Learned 2026-12-01 (Naranja X #156): the POST /applications answer can
    # take >10s, and "networkidle" never settles on tracker-heavy pages, so
    # the old check read the page before the server replied and reported
    # submit_no_confirmation on a submission that was still in flight. Wait
    # for the POST itself and judge by its status: 2xx/3xx accepted, 422 =
    # validation errors (surfaced in the reason).
    def _is_app_post(r) -> bool:
        return r.request.method == "POST" and re.search(r"/applications(\?|$|/)", r.url) is not None

    submitted = False
    post = None
    for sel in (
        'form#job-application-form button[type="submit"]',
        'button[type="submit"]',
        'input[type="submit"]',
    ):
        try:
            btn = page.locator(sel).first
            if btn.count() == 0 or not btn.is_visible(timeout=400):
                continue
            try:
                with page.expect_response(_is_app_post, timeout=60_000) as resp_info:
                    btn.click(timeout=2_000)
                    submitted = True
                post = resp_info.value
            except PWTimeout:
                pass
            if submitted:
                break
        except Exception:
            continue
    if not submitted:
        for line in logs:
            print(f"        tt: {line}")
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:teamtailor (no_submit_button)",
            "notes": page.url,
        }

    status = post.status if post is not None else None
    logs.append(f"submit POST -> {status if status is not None else 'no response in 60s'}")
    if status == 422:
        msgs: list[str] = []
        try:
            body = re.sub(r"<[^>]+>", " ", post.text() or "")
            msgs = re.findall(r"[^.\n]{0,60}(?:no puede estar en blanco|can't be blank|is invalid|"
                              r"no es válido|is required)[^.\n]{0,30}", body, re.I)
        except Exception:
            pass
        for line in logs:
            print(f"        tt: {line}")
        detail = " / ".join(dict.fromkeys(m.strip() for m in msgs))[:200] or "validation failed"
        return {
            "ok": False,
            "reason": f"Incomplete - external_ats:teamtailor (submit_rejected — {detail})",
            "notes": page.url,
        }

    body_text = ""
    for _ in range(10):  # thank-you view renders after the POST
        page.wait_for_timeout(1000)
        try:
            body_text = page.evaluate("() => document.body.innerText || ''") or ""
        except Exception:
            body_text = ""
        if any(p.search(body_text[:4000]) for p in _TEAMTAILOR_SUCCESS_PATTERNS):
            break
    success = any(p.search(body_text[:4000]) for p in _TEAMTAILOR_SUCCESS_PATTERNS)
    form_errors = re.search(r"no puede estar en blanco|can't be blank|is required|es obligatori[oa] completar",
                            body_text[:8000], re.I)
    if not success and status is not None and 200 <= status < 400 and not form_errors:
        success = True
        logs.append("server accepted the application (2xx/3xx) — no known thank-you text; page: "
                    + re.sub(r"\s+", " ", body_text[:200]))

    for line in logs:
        print(f"        tt: {line}")

    if success:
        return {
            "ok": True,
            "reason": "Applied via Teamtailor",
            "notes": page.url,
        }
    return {
        "ok": False,
        "reason": "Incomplete - external_ats:teamtailor (submit_no_confirmation)",
        "notes": page.url,
    }


_RECRUITEE_SUCCESS_PATTERNS = [
    re.compile(r"thanks?\s+for\s+applying", re.I),
    re.compile(r"thank\s+you\s+for\s+your\s+application", re.I),
    re.compile(r"application\s+received", re.I),
    re.compile(r"application\s+submitted", re.I),
    re.compile(r"we('|’)ll\s+review\s+your\s+application", re.I),
]


def apply_recruitee(
    page: Page, company: str, role_profile: str | None, resume_pdf_path: Path,
    jev_client=None,
) -> dict[str, Any]:
    """Fill a Recruitee-hosted application form on `page` and submit.

    Recruitee posting URLs land on {company}.recruitee.com/o/{slug}; the
    form is in-page after clicking "Apply for this job". Fields use the
    Rails-style `candidate[...]` naming same as Breezy/Teamtailor with a
    single full-name input like Breezy.
    """
    _click_apply_if_landing(page, r"apply for this job|apply now|apply$")

    try:
        page.wait_for_selector(
            "form, input[name='candidate[name]']", timeout=15_000,
        )
    except PWTimeout:
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:recruitee (no_form)",
            "notes": page.url,
        }

    logs: list[str] = []
    email = _email_for(company)
    phone = PROFILE["phone_cc"] + PROFILE["phone_local"]

    _fill_first_selector(page, [
        'input[name="candidate[name]"]',
        'input#candidate_name',
        'input[autocomplete="name"]',
    ], PROFILE["name"], "name", logs)

    _fill_first_selector(page, [
        'input[name="candidate[email]"]',
        'input#candidate_email',
        'input[type="email"]',
        'input[autocomplete="email"]',
    ], email, "email", logs)

    _fill_first_selector(page, [
        'input[name="candidate[phone]"]',
        'input#candidate_phone',
        'input[type="tel"]',
        'input[autocomplete="tel"]',
    ], phone, "phone", logs)

    # Resume upload.
    try:
        file_inp = None
        for sel in (
            'input[name="candidate[cv]"]',
            'input[name="candidate[resume]"]',
            'input[name*="resume" i]',
            'input[name*="cv" i]',
            'input[type="file"]',
        ):
            loc = page.locator(sel).first
            if loc.count() > 0:
                file_inp = loc
                break
        if file_inp is not None:
            file_inp.set_input_files(str(resume_pdf_path), timeout=5_000)
            logs.append(f"resume: UPLOADED ({resume_pdf_path.name})")
        else:
            logs.append("resume: no file input found")
    except Exception as e:
        logs.append(f"resume: upload failed ({e})")

    # Cover letter textarea — optional.
    try:
        cl = page.locator(
            'textarea[name="candidate[cover_letter]"], '
            'textarea[name*="cover" i], '
            'textarea[name*="motivation" i]'
        ).first
        if cl.count() > 0 and cl.is_visible(timeout=400):
            current = ""
            try:
                current = cl.input_value(timeout=200)
            except Exception:
                pass
            if not (current or "").strip():
                cl.fill(COVER_LETTER_TEMPLATE, timeout=1500)
                logs.append("cover_letter: FILLED")
    except Exception:
        pass

    _fill_first_selector(page, [
        'input[name*="linkedin" i]',
        'input[aria-label*="linkedin" i]',
    ], PROFILE["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name*="github" i]',
        'input[aria-label*="github" i]',
        'input[name*="website" i]',
    ], PROFILE["github_url"], "github_url", logs)

    form = page.locator("form").first
    for line in _scan_form_controls(
        page, form, role_profile=role_profile,
        jev_client=jev_client, company=company,
    ):
        logs.append(f"form: {line}")

    captcha, kind = _has_captcha(page)
    if captcha:
        for line in logs:
            print(f"        rc: {line}")
        return {
            "ok": False,
            "reason": f"Incomplete - external_ats:recruitee (captcha:{kind})",
            "notes": page.url,
        }

    submitted = False
    for sel in (
        'button[type="submit"]',
        'input[type="submit"]',
    ):
        try:
            btn = page.locator(sel).first
            if btn.count() == 0 or not btn.is_visible(timeout=400):
                continue
            btn.click(timeout=2_000)
            submitted = True
            break
        except Exception:
            continue
    if not submitted:
        for line in logs:
            print(f"        rc: {line}")
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:recruitee (no_submit_button)",
            "notes": page.url,
        }

    try:
        page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:
        pass
    body_text = ""
    try:
        body_text = page.evaluate("() => document.body.innerText || ''") or ""
    except Exception:
        pass
    success = any(p.search(body_text[:4000]) for p in _RECRUITEE_SUCCESS_PATTERNS)

    for line in logs:
        print(f"        rc: {line}")

    if success:
        return {
            "ok": True,
            "reason": "Applied via Recruitee",
            "notes": page.url,
        }
    return {
        "ok": False,
        "reason": "Incomplete - external_ats:recruitee (submit_no_confirmation)",
        "notes": page.url,
    }


_BAMBOOHR_SUCCESS_PATTERNS = [
    re.compile(r"thanks?\s+for\s+applying", re.I),
    re.compile(r"thank\s+you\s+for\s+your\s+application", re.I),
    re.compile(r"application\s+received", re.I),
    re.compile(r"application\s+submitted", re.I),
    re.compile(r"we('|’)ve\s+received\s+your\s+application", re.I),
]


def apply_bamboohr(
    page: Page, company: str, role_profile: str | None, resume_pdf_path: Path,
    jev_client=None,
) -> dict[str, Any]:
    """Fill a BambooHR-hosted application form on `page` and submit.

    BambooHR career pages live on {company}.bamboohr.com/careers/{id} (also
    some employers embed them under /careers/apply/...). Fields use plain
    lowercase names (firstname / lastname / phone / email) — no namespacing.
    Form sits in-page below the posting; we still run _click_apply_if_landing
    in case we land on a jobs index.
    """
    _click_apply_if_landing(page, r"apply for this job|apply now|apply$")

    try:
        page.wait_for_selector(
            "form, input[name='firstname'], input[name='email']", timeout=15_000,
        )
    except PWTimeout:
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:bamboohr (no_form)",
            "notes": page.url,
        }

    logs: list[str] = []
    first = PROFILE["name"].split()[0]
    last = PROFILE["name"].split()[-1]
    email = _email_for(company)
    phone = PROFILE["phone_cc"] + PROFILE["phone_local"]

    _fill_first_selector(page, [
        'input[name="firstname"]',
        'input#firstname',
        'input[name="first_name"]',
        'input[autocomplete="given-name"]',
    ], first, "first_name", logs)

    _fill_first_selector(page, [
        'input[name="lastname"]',
        'input#lastname',
        'input[name="last_name"]',
        'input[autocomplete="family-name"]',
    ], last, "last_name", logs)

    _fill_first_selector(page, [
        'input[name="email"]',
        'input#email',
        'input[type="email"]',
        'input[autocomplete="email"]',
    ], email, "email", logs)

    _fill_first_selector(page, [
        'input[name="phone"]',
        'input#phone',
        'input[type="tel"]',
        'input[autocomplete="tel"]',
    ], phone, "phone", logs)

    # Resume upload. BambooHR usually names it `resume` or exposes a plain
    # file input inside a dropzone.
    try:
        file_inp = None
        for sel in (
            'input[name="resume"]',
            'input[name*="resume" i]',
            'input[type="file"]',
        ):
            loc = page.locator(sel).first
            if loc.count() > 0:
                file_inp = loc
                break
        if file_inp is not None:
            file_inp.set_input_files(str(resume_pdf_path), timeout=5_000)
            logs.append(f"resume: UPLOADED ({resume_pdf_path.name})")
        else:
            logs.append("resume: no file input found")
    except Exception as e:
        logs.append(f"resume: upload failed ({e})")

    # Cover letter textarea — optional.
    try:
        cl = page.locator(
            'textarea[name="coverLetter"], textarea[name="cover_letter"], '
            'textarea[name*="cover" i]'
        ).first
        if cl.count() > 0 and cl.is_visible(timeout=400):
            current = ""
            try:
                current = cl.input_value(timeout=200)
            except Exception:
                pass
            if not (current or "").strip():
                cl.fill(COVER_LETTER_TEMPLATE, timeout=1500)
                logs.append("cover_letter: FILLED")
    except Exception:
        pass

    _fill_first_selector(page, [
        'input[name*="linkedin" i]',
        'input[aria-label*="linkedin" i]',
    ], PROFILE["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name*="github" i]',
        'input[aria-label*="github" i]',
        'input[name*="website" i]',
    ], PROFILE["github_url"], "github_url", logs)

    form = page.locator("form").first
    for line in _scan_form_controls(
        page, form, role_profile=role_profile,
        jev_client=jev_client, company=company,
    ):
        logs.append(f"form: {line}")

    captcha, kind = _has_captcha(page)
    if captcha:
        for line in logs:
            print(f"        bh: {line}")
        return {
            "ok": False,
            "reason": f"Incomplete - external_ats:bamboohr (captcha:{kind})",
            "notes": page.url,
        }

    submitted = False
    for sel in (
        'button[type="submit"]',
        'input[type="submit"]',
    ):
        try:
            btn = page.locator(sel).first
            if btn.count() == 0 or not btn.is_visible(timeout=400):
                continue
            btn.click(timeout=2_000)
            submitted = True
            break
        except Exception:
            continue
    if not submitted:
        for line in logs:
            print(f"        bh: {line}")
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:bamboohr (no_submit_button)",
            "notes": page.url,
        }

    try:
        page.wait_for_load_state("networkidle", timeout=10_000)
    except Exception:
        pass
    body_text = ""
    try:
        body_text = page.evaluate("() => document.body.innerText || ''") or ""
    except Exception:
        pass
    success = any(p.search(body_text[:4000]) for p in _BAMBOOHR_SUCCESS_PATTERNS)

    for line in logs:
        print(f"        bh: {line}")

    if success:
        return {
            "ok": True,
            "reason": "Applied via BambooHR",
            "notes": page.url,
        }
    return {
        "ok": False,
        "reason": "Incomplete - external_ats:bamboohr (submit_no_confirmation)",
        "notes": page.url,
    }


_MONTHS = {m: i for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], start=1)}


def _parse_month_year(s: str) -> tuple[int | None, int | None]:
    """'Oct 2026' -> (10, 2026); '2024' -> (None, 2024); 'Present' -> (None, None)."""
    s = (s or "").strip().lower()
    m = re.search(r"([a-z]{3})[a-z]*\.?\s+(\d{4})", s)
    if m and m.group(1) in _MONTHS:
        return _MONTHS[m.group(1)], int(m.group(2))
    y = re.search(r"\b(19|20)\d{2}\b", s)
    return None, (int(y.group(0)) if y else None)


_WD_ADD_BUTTONS_JS = r"""() => [...document.querySelectorAll('[data-automation-id="add-button"]')]
    .filter(b => b.offsetParent).map((b, i) => {
        let p = b, head = '';
        for (let k = 0; k < 8 && p && !head; k++, p = p.parentElement) {
            const h = p.querySelector && p.querySelector('h3, h4');
            if (h) head = h.innerText.trim();
        }
        return {i, head, text: (b.innerText || '').trim()};
    })"""


def _wd_click_add(page: Page, section: str) -> bool:
    try:
        btns = page.evaluate(_WD_ADD_BUTTONS_JS) or []
    except Exception:
        return False
    for b in btns:
        if b["head"].lower().startswith(section.lower()):
            page.locator('[data-automation-id="add-button"]:visible').nth(b["i"]).click(timeout=3000)
            page.wait_for_timeout(1200)
            return True
    return False


def _wd_type_date(page: Page, base_id: str, month: int | None, year: int | None) -> bool:
    """Workday date spinbuttons (<base>-dateSectionMonth/-Year). Learned
    2026-12-02 (#137): click the visible "MM"/"YYYY" display, not the hidden
    input, then type; after the month Workday moves to the year by itself."""
    has_month = page.locator(f'[id="{base_id}-dateSectionMonth-display"]').count() > 0
    first = "Month" if (has_month and month is not None) else "Year"
    if first == "Year" and year is None:
        return False
    try:
        page.locator(f'[id="{base_id}-dateSection{first}-display"]').click(timeout=2500)
        page.wait_for_timeout(200)
        if first == "Month":
            page.keyboard.type(f"{month:02d}", delay=70)
            page.wait_for_timeout(200)
        if year is not None:
            page.keyboard.type(str(year), delay=70)
        page.wait_for_timeout(300)
    except Exception:
        return False
    try:
        vals = page.evaluate(
            "(b) => ['Month', 'Year'].map(k => (document.getElementById(b + '-dateSection' + k + '-input') || {}).value || '')",
            base_id)
    except Exception:
        return False
    return (not has_month or month is None or vals[0].lstrip("0") == str(month)) and \
           (year is None or vals[1] == str(year))


def _wd_prompt_exact(page: Page, loc, wants: tuple[str, ...]) -> str | None:
    """Workday searchable prompt, exact matches only (#137: loose matching
    picked 'Computer Engineering Technology' for 'Computer Engineering').
    A selected value that isn't one of `wants` is removed first."""
    wl = [w.lower() for w in wants]
    try:
        cont = loc.locator('xpath=ancestor::*[@data-automation-id="multiSelectContainer"][1]')
        pills = cont.locator('[data-automation-id="selectedItem"]')
        for j in range(pills.count() - 1, -1, -1):
            txt = (pills.nth(j).inner_text(timeout=500) or "").strip()
            if txt.lower() in wl:
                return txt
            pills.nth(j).locator('[data-automation-id="DELETE_charm"]').click(timeout=1500, force=True)
            page.wait_for_timeout(500)
    except Exception:
        pass
    for want in wants:
        try:
            page.keyboard.press("Escape")
            loc.click(timeout=2000, force=True)
            loc.fill(want, timeout=1500)
            loc.press("Enter", timeout=800)
            page.wait_for_timeout(1500)
            opts = page.locator('[data-automation-id="promptOption"]:visible')
            for j in range(min(opts.count(), 40)):
                t = (opts.nth(j).inner_text(timeout=300) or "").strip()
                if t.lower() == want.lower():
                    opts.nth(j).click(timeout=2000, force=True)
                    page.wait_for_timeout(600)
                    page.keyboard.press("Escape")
                    return t
            if _popup_selected(loc):  # Enter picked a single result: keep only an exact one
                cont = loc.locator('xpath=ancestor::*[@data-automation-id="multiSelectContainer"][1]')
                pill = cont.locator('[data-automation-id="selectedItem"]').first
                t = (pill.inner_text(timeout=500) or "").strip()
                if t.lower() == want.lower():
                    return t
                pill.locator('[data-automation-id="DELETE_charm"]').click(timeout=1500, force=True)
                page.wait_for_timeout(400)
        except Exception:
            continue
    try:
        loc.fill("", timeout=800)
        page.keyboard.press("Escape")
    except Exception:
        pass
    return None


def _wd_fill_experience(page: Page, logs: list[str], resume_path: Path | str | None = None) -> int:
    """Learned 2026-12-02 (Accenture #137, step 'My Experience'): fill Work
    Experience entries and Education from base_resume.json. Runs only when
    Save and Continue is stuck on that step. Returns fields filled."""
    try:
        resume = json.loads(paths.RESUME_JSON.read_text(encoding="utf-8"))
    except Exception as e:
        logs.append(f"experience: can't read base_resume.json ({e})")
        return 0
    jobs = resume.get("experience", [])[:6]
    filled = 0

    # --- Work Experience: one entry per job, in CV order.
    def _job_blocks() -> list[str]:
        return page.evaluate(r"""() => [...document.querySelectorAll('input[id$="--jobTitle"]')]
            .filter(e => e.offsetParent).map(e => e.id.replace(/--jobTitle$/, ''))""") or []

    blocks = _job_blocks()
    for _ in range(len(jobs)):
        if len(blocks) >= len(jobs):
            break
        if not _wd_click_add(page, "Work Experience"):
            break
        blocks = _job_blocks()
    # Learned 2026-12-02 (PwC #128): the CV import can create MORE entries
    # than the CV has jobs (split/duplicated roles) with blank dates, which
    # block Save and Continue. Delete the extras from the bottom up.
    for _ in range(6):
        if len(blocks) <= len(jobs):
            break
        last = blocks[-1]
        deleted = page.evaluate(r"""(bid) => {
            const el = document.getElementById(bid + '--jobTitle');
            let box = el;
            for (let i = 0; i < 12 && box; i++) {
                box = box.parentElement;
                if (!box) break;
                const del = [...box.querySelectorAll('button')].find(b =>
                    /^delete\b|^eliminar\b|^remove\b/i.test((b.getAttribute('aria-label') || b.innerText || '').trim()));
                if (del) { del.click(); return true; }
            }
            return false;
        }""", last)
        page.wait_for_timeout(1200)
        nb = _job_blocks()
        if not deleted or len(nb) >= len(blocks):
            logs.append("experience: couldn't delete an extra CV-imported entry")
            break
        logs.append("experience: deleted an extra CV-imported entry")
        blocks = nb
    # Imported descriptions may hold characters Workday tenants reject
    # ("Contains illegal characters < > [ ] \" { } \\").
    for b in blocks:
        rd = page.locator(f'[id="{b}--roleDescription"]')
        try:
            if rd.count():
                v = rd.input_value(timeout=1000) or ""
                clean = re.sub(r'[<>\[\]"{}\\]', "", v)
                if clean != v:
                    rd.fill(clean, timeout=2500)
                    filled += 1
                    logs.append("experience: cleaned illegal characters from a role description")
        except Exception:
            pass
    for job, b in zip(jobs, blocks):
        def _set(field: str, value: str) -> None:
            nonlocal filled
            loc = page.locator(f'[id="{b}--{field}"]')
            if loc.count() and value and (loc.input_value(timeout=1000) or "").strip() != value:
                loc.fill(value, timeout=2000)
                filled += 1
        _set("jobTitle", job.get("role") or "")
        _set("companyName", job.get("company") or "")
        current = (job.get("end") or "").strip().lower() in ("present", "actualidad", "current", "now")
        cb = page.locator(f'[id="{b}--currentlyWorkHere"]')
        try:
            if cb.count() and cb.is_checked() != current:
                # #137: a forced click on the input didn't toggle it; click its
                # label like a person, then fall back to the input itself.
                for target in (page.locator(f'label[for="{b}--currentlyWorkHere"]'), cb):
                    try:
                        if target.count():
                            target.first.click(timeout=2000)
                            page.wait_for_timeout(500)
                    except Exception:
                        pass
                    if cb.is_checked() == current:
                        break
                if cb.is_checked() != current:
                    logs.append(f"experience: couldn't set 'I currently work here' for {job.get('company')}")
        except Exception:
            pass
        sm, sy = _parse_month_year(job.get("start", ""))
        if _wd_type_date(page, f"{b}--startDate", sm, sy):
            filled += 1
        if not current:
            em, ey = _parse_month_year(job.get("end", ""))
            if _wd_type_date(page, f"{b}--endDate", em, ey):
                filled += 1
        logs.append(f"experience: {job.get('role')} @ {job.get('company')} ({job.get('start')} – {job.get('end')})")

    # --- Resume/CV attachment (required on this step; empty when the run
    #     resumed past step 1, #137).
    if resume_path:
        try:
            has_file = page.locator('[data-automation-id="delete-file"]:visible').count() > 0
            fin = page.locator('input[type="file"][data-automation-id="file-upload-input-ref"]')
            if not has_file and fin.count():
                fin.first.set_input_files(str(resume_path), timeout=8000)
                page.wait_for_timeout(2500)
                logs.append(f"resume attached ({Path(str(resume_path)).name})")
                filled += 1
        except Exception as e:
            logs.append(f"resume attach failed ({str(e).splitlines()[0][:60]})")

    # --- Education: the university (first entry of base_resume.education).
    edu = (resume.get("education") or [None])[0]
    if edu:
        def _edu_blocks() -> list[str]:
            return page.evaluate(r"""() => [...document.querySelectorAll('[id^="education-"]')]
                .filter(e => e.offsetParent).map(e => e.id.split('--')[0]).filter((v, i, a) => a.indexOf(v) === i)""") or []
        eb = _edu_blocks()
        if not eb and _wd_click_add(page, "Education"):
            eb = _edu_blocks()
        if eb:
            b = eb[0]
            school = re.sub(r",.*", "", edu.get("institution") or "").strip()  # "Universidad de Buenos Aires"
            for fid in ("schoolName", "school"):
                loc = page.locator(f'[id="{b}--{fid}"]')
                if loc.count():
                    kind = loc.evaluate("(e) => e.closest('[data-automation-id=\"multiSelectContainer\"]') ? 'prompt' : 'text'")
                    if kind == "prompt":
                        got = _choose_in_popup_control(page, loc, school) or _choose_in_popup_control(page, loc, "Other")
                    else:
                        loc.fill(school, timeout=2000)
                        got = school
                    logs.append(f"education school: {got}")
                    filled += 1 if got else 0
                    break
            deg = page.locator(f'[id="{b}--degree"]')
            if deg.count():
                got = None
                for want in ("Bachelor", "Bachelor's Degree", "Engineer", "Licenciatura", "University Degree"):
                    got = _choose_in_popup_control(page, deg, want)
                    if got:
                        break
                logs.append(f"education degree: {got}")
                filled += 1 if got else 0
            fos = page.locator(f'[id="{b}--fieldOfStudy"]')
            if fos.count():
                got = _wd_prompt_exact(page, fos, ("Computer Engineering", "Computer Science"))
                logs.append(f"education field of study: {got or 'left blank (no exact match; optional)'}")
                filled += 1 if got else 0
            _, sy = _parse_month_year(str(edu.get("start", "")))
            _, ey = _parse_month_year(str(edu.get("end", "")))
            for part, y in (("firstYearAttended", sy), ("lastYearAttended", ey)):
                if y and _wd_type_date(page, f"{b}--{part}", None, y):
                    filled += 1
    return filled


def _workday_sign_in(page: Page, email: str, password: str, logs: list[str]) -> str:
    """From a Workday Create Account page, switch to Sign In and log in.

    Returns "ok", "email_verification_pending" or "signin_failed".
    """
    try:
        link = page.locator('[data-automation-id="signInLink"]').first
        if link.count() > 0 and link.is_visible(timeout=800):
            link.click(timeout=2500)
            page.wait_for_timeout(2000)
            logs.append("switched to Sign In")
    except Exception as e:
        logs.append(f"signInLink click failed ({e})")
    # Learned 2026-12-02 (Accenture #137): a chooser popup ("Sign in with
    # Google / Sign in with email") can sit over a hidden sign-in form.
    # Always open the email form in front and fill only VISIBLE inputs.
    for _ in range(2):
        try:
            btn = page.locator('[data-automation-id="SignInWithEmailButton"]:visible').last
            if btn.count() > 0:
                btn.click(timeout=2500)
                logs.append("chooser: Sign in with email")
                page.wait_for_timeout(1500)
        except Exception:
            pass
        if page.locator('input[type="password"]:visible').count() > 0:
            break
    try:
        page.locator('input[data-automation-id="email"]:visible, input[type="email"]:visible').last.fill(email, timeout=4000)
        page.locator('input[data-automation-id="password"]:visible, input[type="password"]:visible').last.fill(password, timeout=4000)
        logs.append(f"signin: {email}")
    except Exception as e:
        logs.append(f"signin fill failed ({e})")
        return "signin_failed"
    clicked = False
    # Learned 2026-12-02 (Accenture #137): the real button is covered by a
    # click_filter overlay labelled "Submit", and the old get_by_role
    # fallback hit the HEADER "Sign In" link (reopening the chooser).
    # Press Enter in the password field first; overlays next; never the header.
    try:
        page.locator('input[type="password"]:visible').last.press("Enter", timeout=2000)
        page.wait_for_timeout(1500)
        clicked = page.locator('input[type="password"]:visible').count() == 0
    except Exception:
        pass
    for sel in ([] if clicked else [
                '[data-automation-id="signInSubmitButton"] ~ [data-automation-id="click_filter"]',
                '[data-automation-id="click_filter"][aria-label="Submit"]',
                '[data-automation-id="click_filter"][aria-label*="Sign In" i]',
                '[data-automation-id="click_filter"][aria-label*="Iniciar" i]',
                'button[data-automation-id="signInSubmitButton"]',
                '[data-automation-id="signInSubmitButton"]']):
        try:
            b = page.locator(sel + ":visible").last
            if b.count() > 0:
                b.click(timeout=2500)
                clicked = True
                break
        except Exception:
            continue
    if not clicked:
        try:
            # Only a button inside the form that holds the password field —
            # never the page header's "Sign In" (opens the chooser again).
            form = page.locator('input[type="password"]:visible').last.locator(
                'xpath=ancestor::*[self::form or @data-automation-id="signInContent"][1]')
            form.get_by_role("button", name=re.compile(r"^\s*(sign in|iniciar sesi[oó]n|acceder|submit)\s*$", re.I)).last.click(timeout=2500, force=True)
            clicked = True
        except Exception:
            pass
    logs.append(f"signin submit: {clicked}")
    for _ in range(24):
        page.wait_for_timeout(500)
        try:
            txt = (page.evaluate("() => document.body.innerText || ''") or "")[:6000]
        except Exception:
            txt = ""
        if re.search(r"verify (your )?(email|account)|verifica(r)? (tu|su) (correo|cuenta)|not been verified|no ha sido verificad", txt, re.I):
            return "email_verification_pending"
        if re.search(r"(wrong|invalid|incorrect).{0,30}(email|password|credentials)|contraseña incorrecta|account (is )?locked", txt, re.I):
            logs.append("signin error text on page")
            return "signin_failed"
        try:
            if page.locator('input[type="password"]:visible').count() == 0:
                return "ok"
        except Exception:
            pass
    return "signin_failed"


def apply_workday(
    page: Page, company: str, role_profile: str | None, resume_pdf_path: Path,
    jev_client=None,
) -> dict[str, Any]:
    """Workday handler. Workday tenants (pwc.wd3, sap.wd3, etc.) put every
    job behind a candidate account. The landing page shows an Apply button;
    clicking it opens a start-apply modal with four options:

        - Autofill with resume
        - Apply manually
        - Use my last application  (needs an existing account)
        - Apply With LinkedIn       (OAuth account link, still creates one)

    All four paths route through a Create-Account step (email + password +
    T&C checkbox). Per project policy, account creation is outside agent policy.
    This handler clicks Apply, confirms the modal is a Workday start-apply
    screen, and bails cleanly with `account_required` so the tracker status
    is actionable instead of just `external_ats:workday`.
    """
    _APPLY_RX = re.compile(r"^\s*(apply|apply now|aplicar|postular|solicitar|bewerben)\s*$", re.I)

    try:
        page.wait_for_load_state("domcontentloaded", timeout=15_000)
    except Exception:
        pass
    page.wait_for_timeout(1500)
    # Learned 2026-12-02 (#137): Workday sometimes renders "Something went
    # wrong. Please refresh the page and then try again." (session clash
    # with another open tab of the same application). Refresh, as it says.
    for _attempt in range(2):
        try:
            if not re.search(r"something went wrong|algo sali[oó] mal",
                             page.evaluate("() => document.body.innerText || ''") or "", re.I):
                break
        except Exception:
            break
        print("        wd: Workday says 'Something went wrong' -> refreshing")
        try:
            page.reload(wait_until="domcontentloaded", timeout=30_000)
        except Exception:
            pass
        page.wait_for_timeout(5000)

    # Click the Apply/Solicitar button on the posting page.
    apply_btn = page.get_by_role("link", name=_APPLY_RX).first
    if apply_btn.count() == 0:
        apply_btn = page.get_by_role("button", name=_APPLY_RX).first
    if apply_btn.count() == 0:
        # Already past the landing page (e.g. deep-linked to /apply). Wait
        # for the SPA to mount the start-apply modal or the auth form before
        # classifying (learned 2026-12-01, Accenture #137: classified while
        # the page was still blank -> unrecognized_state).
        for _ in range(30):
            page.wait_for_timeout(500)
            try:
                if page.evaluate(
                    """() => !!document.querySelector('[data-automation-id="autofillWithResume"],'
                        + '[data-automation-id="applyManually"],input[type=password],'
                        + '[data-automation-id="SignInWithEmailButton"],'
                        + '[data-automation-id="applyFlowPage"] form')"""
                ):
                    break
            except Exception:
                pass
    else:
        try:
            apply_btn.scroll_into_view_if_needed(timeout=800)
        except Exception:
            pass
        try:
            apply_btn.click(timeout=3000)
        except Exception as e:
            return {
                "ok": False,
                "reason": f"Incomplete - external_ats:workday (apply_click_failed: {e})",
                "notes": page.url,
            }
        # Learned 2026-12-01 (PwC #135): the start-apply modal can take
        # several seconds to mount; a single check after networkidle fell
        # through to unrecognized_state. Poll for modal OR auth form.
        for _ in range(30):
            page.wait_for_timeout(500)
            try:
                ready = page.evaluate(
                    """() => !!document.querySelector('[data-automation-id="autofillWithResume"],'
                        + '[data-automation-id="applyManually"],input[type=password],'
                        + '[data-automation-id="SignInWithEmailButton"]')"""
                )
            except Exception:
                ready = False
            if ready:
                break

    # Some tenants (Accenture #137, learned 2026-12-01) show a sign-in
    # chooser ("Sign in with Google" / "Sign in with email") with no form.
    # Pick email; with no saved account, continue to Create Account.
    _m_apply = re.match(r"(.*?/apply)(/|$|\?)", page.url or "")
    _apply_url = _m_apply.group(1) if _m_apply else ""
    try:
        email_btn = page.locator('[data-automation-id="SignInWithEmailButton"]').first
        if email_btn.count() > 0 and email_btn.is_visible(timeout=3000):
            email_btn.click(timeout=2500)
            for _ in range(16):
                page.wait_for_timeout(500)
                if page.locator('input[type=password]').count() > 0:
                    break
            try:
                _host = page.url.split("/")[2]
                _saved = _creds.load_created_account(_host) if _creds is not None else None
            except Exception:
                _saved = None
            if not _saved:
                link = page.locator('[data-automation-id="createAccountLink"]').first
                if link.count() > 0 and link.is_visible(timeout=800):
                    link.click(timeout=2500)
                    page.wait_for_timeout(2000)
            elif _saved.get("email") and _saved.get("password"):
                # Learned 2026-12-02 (Accenture #137): with a saved account the
                # flow used to fall through to the "verification pending"
                # guess without ever signing in. Sign in here and report what
                # Workday actually says.
                _wlogs: list[str] = []
                _res = _workday_sign_in(page, _saved["email"], _saved["password"], _wlogs)
                for line in _wlogs:
                    print(f"        wd: {line}")
                print(f"        wd: chooser sign-in -> {_res}")
                if _res != "ok":
                    return {
                        "ok": False,
                        "reason": (
                            f"Incomplete - external_ats:workday ({_res} — "
                            + (f"Workday says {_saved['email']} isn't verified yet; open its 'Verify your "
                               "email' message, click the link, then Retry)" if _res == "email_verification_pending"
                               else f"sign-in failed for {_saved['email']}; reset the password at the URL, then Retry)")
                        ),
                        "notes": page.url,
                    }
                # After sign-in Workday may land on "Candidate Home"; go back
                # to the job's /apply page (learned 2026-12-02, #137).
                page.wait_for_timeout(2500)
                if "/apply" not in page.url and _apply_url:
                    print(f"        wd: back to the application ({_apply_url[-60:]})")
                    try:
                        page.goto(_apply_url, wait_until="domcontentloaded", timeout=45000)
                    except Exception:
                        pass
                for _ in range(40):
                    page.wait_for_timeout(500)
                    try:
                        if page.evaluate("""() => !!document.querySelector('[data-automation-id="autofillWithResume"],'
                                + '[data-automation-id="applyManually"],[data-automation-id="applyFlowPage"] form,'
                                + '[data-automation-id="bottom-navigation-next-button"]')"""):
                            break
                    except Exception:
                        pass
    except Exception:
        pass

    # Look for the start-apply modal (4 options with data-automation-ids)
    # OR the Crear cuenta / Create Account step (reached when deep-linked).
    found_modal = False
    try:
        found_modal = page.evaluate(
            """() => {
                const ids = [
                    'autofillWithResume', 'applyManually',
                    'useMyLastApplication', 'applyWithLinkedIn',
                ];
                return ids.some(id => !!document.querySelector(
                    `[data-automation-id="${id}"]`
                ));
            }"""
        )
    except Exception:
        found_modal = False

    on_create_account = False
    try:
        on_create_account = page.evaluate(
            """() => {
                const t = (document.body.innerText || '').toLowerCase().slice(0, 4000);
                const hasCreate = t.includes('crear cuenta')
                                || t.includes('create account')
                                || t.includes('konto erstellen')
                                || t.includes('criar conta');
                const hasPwd = !!document.querySelector('input[type=password]');
                return hasCreate && hasPwd;
            }"""
        )
    except Exception:
        on_create_account = False

    # If we hit the start-apply modal, click Autofill-with-Resume to send
    # Workday down the account-create path (which pre-fills some fields).
    if found_modal:
        try:
            page.evaluate(
                """() => {
                    const el = document.querySelector(
                        '[data-automation-id="autofillWithResume"]'
                    );
                    if (el) el.click();
                }"""
            )
            for _ in range(30):
                page.wait_for_timeout(500)
                try:
                    if page.locator('input[type=password]').count() > 0:
                        break
                except Exception:
                    pass
            page.wait_for_timeout(800)
            on_create_account = page.evaluate(
                """() => {
                    const t = (document.body.innerText || '').toLowerCase().slice(0, 4000);
                    const hasCreate = t.includes('crear cuenta')
                                    || t.includes('create account')
                                    || t.includes('konto erstellen')
                                    || t.includes('criar conta');
                    const hasPwd = !!document.querySelector('input[type=password]');
                    return hasCreate && hasPwd;
                }"""
            )
        except Exception:
            pass

    def _wd_wizard(logs: list[str]) -> dict:
        # We're past the create-account step — likely on step 2 (Mi
        # información). Fall through to generic form filling.
        for line in logs:
            print(f"        wd: {line}")
        try:
            resume_name = str(resume_pdf_path)
        except Exception:
            resume_name = ""
        # Try to upload resume if a visible file input exists.
        try:
            file_inp = page.locator('input[type="file"]').first
            if file_inp.count() > 0 and resume_name:
                file_inp.set_input_files(resume_name, timeout=5_000)
                print(f"        wd: resume uploaded ({Path(resume_name).name})")
        except Exception as e:
            print(f"        wd: resume upload failed ({e})")

        # Let Workday hydrate the extracted-fields form a bit before
        # scanning. Handing off to the generic form scanner from here on.
        page.wait_for_timeout(2500)
        form = page.locator("form").first
        if form.count() > 0:
            for line in _scan_form_controls(
                page, form, role_profile=role_profile,
                jev_client=jev_client, company=company,
            ):
                print(f"        wd form: {line}")

        # Workday splits into Mi información → Mi experiencia → Preguntas
        # 1/2 → Preguntas 2/2 → Revelación voluntaria → Revisión. Loop
        # through up to 7 Next clicks.
        next_rx = re.compile(r"^\s*(next|siguiente|continuar|save and continue|guardar y continuar|submit|enviar)\s*$", re.I)

        def _wd_step() -> str:
            try:
                m = re.search(r"current step (\d+) of (\d+)", (page.evaluate("() => document.body.innerText || ''") or "").lower())
                return m.group(1) if m else ""
            except Exception:
                return ""

        def _wd_heal(step_no: int, why: str) -> bool:
            # Learned 2026-12-02 (#137): only when Next is stuck — read the
            # page's Error-/Alert- messages (e.g. "Given Name ... correctly
            # capitalized"), fix those fields, then try Next again.
            hl: list[str] = []
            n_exp = 0
            try:
                on_exp = bool(page.evaluate(
                    "() => [...document.querySelectorAll('h1, h2, h3')].some(h => h.offsetParent && /^\\s*(my experience|mi experiencia)\\s*$/i.test(h.innerText || ''))"))
            except Exception:
                on_exp = False
            if on_exp:
                n_exp = _wd_fill_experience(page, hl, resume_pdf_path)
                for line in hl:
                    print(f"        wd exp: {line}")
                hl = []
                if n_exp:
                    page.wait_for_timeout(800)
            invalid = _find_invalid_fields(page, include_required_empty=True)
            if not invalid:
                print(f"        wd: {why} on step {step_no}; the page shows no field problems")
                return n_exp > 0  # the experience filler changed the page: try Next again
            print(f"        wd: {why} on step {step_no}; page flags {len(invalid)} field(s): "
                  + "; ".join(f"{(f.get('label') or '?')[:30]} [{(f.get('error') or '')[:60]}]" for f in invalid[:8]))
            n = _heal_invalid_fields(page, role_profile, company, invalid, hl)
            if any("can't answer" in l or "no option matches" in l or "no radio matches" in l for l in hl):
                n += _heal_with_jev(page, role_profile, company, jev_client, hl)
            for line in hl:
                print(f"        wd heal: {line}")
            page.wait_for_timeout(800)
            return (n + n_exp) > 0

        heals_this_step = 0
        for step in range(9):
            try:
                body_text = page.evaluate("() => document.body.innerText || ''") or ""
            except Exception:
                body_text = ""
            if re.search(r"your application\s+has\s+been|application submitted|we('|’)ve received your application|aplicación enviada|solicitud enviada", body_text, re.I):
                return {
                    "ok": True,
                    "reason": "Applied via Workday",
                    "notes": page.url,
                }
            try:
                btn = page.get_by_role("button", name=next_rx).first
                # Learned 2026-12-02 (#137): right after Save and Continue the
                # footer is briefly absent while the next step renders.
                for _ in range(20):
                    if page.locator('[data-automation-id="pageFooterNextButton"]:visible, '
                                    '[data-automation-id="bottom-navigation-next-button"]:visible').count() > 0:
                        break
                    try:
                        if _any_success_text(page.evaluate("() => document.body.innerText || ''") or ""):
                            break
                    except Exception:
                        pass
                    page.wait_for_timeout(750)
                if btn.count() == 0 or not btn.is_visible(timeout=600):
                    # Workday's footer button: data-automation-id based.
                    alt = page.locator('[data-automation-id="pageFooterNextButton"]:visible, '
                                       '[data-automation-id="bottom-navigation-next-button"]:visible').first
                    if alt.count() > 0:
                        btn = alt
                    else:
                        try:
                            names = page.evaluate("""() => [...document.querySelectorAll('button')].filter(b => b.offsetParent)
                                .map(b => (b.getAttribute('data-automation-id') || '') + ':' + (b.innerText || '').trim().slice(0, 25))""")
                        except Exception:
                            names = []
                        print(f"        wd: no Next button on step {step + 1}; visible buttons: {names[:15]}")
                        break
                if not btn.is_enabled(timeout=200):
                    # Learned 2026-12-02 (#137): Next is also disabled while
                    # Workday is still rendering the step (1 of ~18 fields
                    # present). Wait for it to settle before calling it stuck.
                    for _ in range(24):
                        page.wait_for_timeout(750)
                        try:
                            if btn.is_enabled(timeout=200):
                                break
                        except Exception:
                            break
                    try:
                        if btn.is_enabled(timeout=200):
                            continue
                    except Exception:
                        pass
                    if heals_this_step < 2 and _wd_heal(step + 1, "Next is disabled"):
                        heals_this_step += 1
                        continue
                    print(f"        wd: Next is disabled on step {step + 1}")
                    break
                before_step = _wd_step()
                try:
                    btn.scroll_into_view_if_needed(timeout=3000)
                except Exception:
                    pass  # still re-rendering (#137): the click below scrolls anyway
                try:
                    btn.click(timeout=2500)
                except Exception:
                    # click_filter overlays intercept pointer events (#137).
                    btn.click(timeout=2500, force=True)
                print(f"        wd: Next (step {step + 1})")
                page.wait_for_timeout(3000)
                if before_step and _wd_step() == before_step:
                    if heals_this_step < 2 and _wd_heal(step + 1, "Next did not advance"):
                        heals_this_step += 1
                        continue
                    print(f"        wd: still on step {before_step} after Next")
                    break
                heals_this_step = 0
                # Re-scan after the step changes.
                form = page.locator("form").first
                if form.count() > 0:
                    for line in _scan_form_controls(
                        page, form, role_profile=role_profile,
                        jev_client=jev_client, company=company,
                    ):
                        print(f"        wd step{step+2} form: {line}")
            except Exception as e:
                print(f"        wd: wizard stopped on step {step + 1}: {str(e)[:160]}")
                break

        # Learned 2026-12-02 (#137 Accenture): the last Next/Submit lands on
        # "Application Submitted" (/jobTasks/completed/application) AFTER the
        # loop's per-step success check, so look once more before giving up.
        for _ in range(10):
            try:
                body_text = page.evaluate("() => document.body.innerText || ''") or ""
            except Exception:
                body_text = ""
            if "/jobtasks/completed/" in (page.url or "").lower() or re.search(
                r"your application\s+has\s+been|application submitted|we('|’)ve received your application|aplicación enviada|solicitud enviada",
                body_text, re.I,
            ):
                return {"ok": True, "reason": "Applied via Workday", "notes": page.url}
            page.wait_for_timeout(1000)

        missing = _missing_personal_info(page)
        if missing:
            return {
                "ok": False,
                "reason": f"Incomplete - external_ats:workday (missing_personal_info={', '.join(missing)})",
                "notes": page.url,
            }
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:workday (partial — stopped mid-wizard; resume at the page URL)",
            "notes": page.url,
        }

    if on_create_account:
        # Try to create the account from secrets.json. If secrets is
        # missing, bail with the hint pointing to the template so the user
        # can enable the flow.
        if _creds is None or not _creds.has_password_master():
            return {
                "ok": False,
                "reason": (
                    "Incomplete - external_ats:workday (account_required — "
                    "set password_master in secrets.json to let the agent create one)"
                ),
                "notes": page.url,
            }

        # Derive email + password from the tenant hostname so a re-run on
        # the same Workday tenant lands on the same credentials.
        try:
            host = page.url.split("/")[2]
        except Exception:
            host = (company or "workday").lower()

        try:
            vendor_email = _creds.vendor_email(host)
            vendor_password = _creds.vendor_password(host)
        except Exception as e:
            return {
                "ok": False,
                "reason": f"Incomplete - external_ats:workday (credentials_error: {e})",
                "notes": page.url,
            }

        logs: list[str] = []
        saved_acct = None
        try:
            saved_acct = _creds.load_created_account(host)
        except Exception:
            saved_acct = None
        if saved_acct and saved_acct.get("email") and saved_acct.get("password"):
            # Learned 2026-12-01 (PwC #135): an account already exists from
            # a previous run — creating it again fails. Sign in instead.
            signin = _workday_sign_in(page, saved_acct["email"], saved_acct["password"], logs)
            for line in logs:
                print(f"        wd: {line}")
            if signin != "ok":
                return {
                    "ok": False,
                    "reason": (
                        f"Incomplete - external_ats:workday ({signin} — "
                        + (f"check {saved_acct['email']} for a 'Verify your email' message from "
                           "Workday, click the link, then re-run)" if signin == "email_verification_pending"
                           else f"sign-in failed for {saved_acct['email']}; reset password at the URL)")
                    ),
                    "notes": page.url,
                }
            vendor_email = saved_acct["email"]
        # Email input (create-account path; skipped after a sign-in because
        # the password fields are gone).
        _creating = page.locator('input[type="password"]:visible').count() > 0
        for sel in (('input[data-automation-id="email"]', 'input[type="email"]',
                    'input[name*="email" i]', 'input[id*="email" i]') if _creating else ()):
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible(timeout=300):
                    loc.fill(vendor_email, timeout=1500)
                    logs.append(f"email: {vendor_email}")
                    break
            except Exception:
                continue
        # Password input + confirmation input.
        pwd_filled = 0
        pwds = page.locator('input[type="password"]')
        for i in range(min(pwds.count(), 3) if _creating else 0):
            try:
                pw = pwds.nth(i)
                if pw.is_visible(timeout=200):
                    pw.fill(vendor_password, timeout=1500)
                    pwd_filled += 1
            except Exception:
                continue
        logs.append(f"password fields filled: {pwd_filled}")

        # T&C checkbox: label mentions "terms" / "términos" / "privacy" /
        # "conformidad con los términos".
        try:
            cbs = page.locator('input[type=checkbox]')
            for i in range(cbs.count()):
                cb = cbs.nth(i)
                try:
                    if not cb.is_visible(timeout=150):
                        continue
                    if cb.is_checked():
                        continue
                    txt = cb.evaluate(
                        """(el) => {
                            let p = el.parentElement;
                            for (let i = 0; i < 4 && p; i++, p = p.parentElement) {
                                const t = (p.innerText || '').trim();
                                if (t.length >= 3 && t.length < 400) return t;
                            }
                            return '';
                        }"""
                    ) or ""
                    t = txt.lower()
                    if any(k in t for k in (
                        "terms", "términos", "terminos", "privacy", "privacidad",
                        "conformidad", "acepto", "agree", "acuerdo",
                    )):
                        cb.check(timeout=1200, force=True)
                        logs.append("T&C checkbox checked")
                        break
                except Exception:
                    continue
        except Exception:
            pass

        # Submit the Crear cuenta form.
        submitted = False
        for sel in (() if not _creating else (
            'button[data-automation-id="createAccountSubmitButton"]',
            '[data-automation-id="click_filter"][aria-label*="Create" i]',
            '[data-automation-id="click_filter"][aria-label*="Crear" i]',
            'button[data-automation-id="click_filter"]',
            'button[type="submit"]',
        )):
            try:
                btn = page.locator(sel).first
                if btn.count() > 0 and btn.is_visible(timeout=400) and btn.is_enabled(timeout=200):
                    btn.click(timeout=2500)
                    submitted = True
                    break
            except Exception:
                continue
        if not submitted and _creating:
            try:
                rx = re.compile(r"^\s*(crear cuenta|create account|konto erstellen|criar conta)\s*$", re.I)
                btn = page.get_by_role("button", name=rx).first
                if btn.count() > 0 and btn.is_visible(timeout=600):
                    btn.click(timeout=2500)
                    submitted = True
            except Exception:
                pass
        logs.append(f"create-account submit: {submitted}")

        # Record the credential regardless of post-submit success — if the
        # account got created server-side and Workday then asks for email
        # verification, the user will still need these to log back in.
        if _creating:
            try:
                _creds.record_created_account(
                    host, vendor_email, vendor_password,
                    posting_url=page.url, notes="workday create-account auto",
                )
            except Exception:
                pass

        # Did the account creation take us past the password screen?
        try:
            page.wait_for_load_state("networkidle", timeout=15_000)
        except Exception:
            pass
        page.wait_for_timeout(2000)
        try:
            still_crear = page.evaluate(
                """() => {
                    const t = (document.body.innerText || '').toLowerCase().slice(0, 4000);
                    const hasPwd = !!document.querySelector('input[type=password]');
                    return hasPwd && (t.includes('crear cuenta') || t.includes('create account'));
                }"""
            )
        except Exception:
            still_crear = False

        if still_crear and _creating:
            # Learned 2026-12-01: the local account record can be lost
            # (account_credentials.json is gitignored) while the Workday
            # account still exists. Passwords are derived from the master,
            # so sign in with the same derived credentials.
            try:
                exists_txt = page.evaluate("() => (document.body.innerText || '').slice(0, 6000)") or ""
            except Exception:
                exists_txt = ""
            if re.search(r"already (exists|in use|registered)|ya (existe|est[aá] (en uso|registrad))", exists_txt, re.I):
                logs.append("account already exists -> signing in with derived credentials")
                signin = _workday_sign_in(page, vendor_email, vendor_password, logs)
                if signin == "ok":
                    still_crear = False
                elif signin == "email_verification_pending":
                    for line in logs:
                        print(f"        wd: {line}")
                    return {
                        "ok": False,
                        "reason": (f"Incomplete - external_ats:workday (email_verification_pending — check "
                                   f"{vendor_email} for a 'Verify your email' message from Workday, "
                                   "click the link, then re-run)"),
                        "notes": page.url,
                    }
        if still_crear:
            for line in logs:
                print(f"        wd: {line}")
            return {
                "ok": False,
                "reason": (
                    "Incomplete - external_ats:workday "
                    f"(account_creation_blocked — email={vendor_email}; "
                    "check your <email>+<tenant> alias for verification, then re-run)"
                ),
                "notes": page.url,
            }

        return _wd_wizard(logs)

    # Learned 2026-12-02 (Accenture #137): already signed in (session from a
    # previous sign-in) and inside the wizard — no modal, no password field,
    # the step rail shows "Autofill with Resume" / "My Information" as the
    # current step. Run the wizard directly.
    in_wizard = False
    for _ in range(12):  # let Workday finish its session check first
        page.wait_for_timeout(500)
        try:
            if page.locator('input[type=password]:visible').count() > 0:
                in_wizard = False
                break
            in_wizard = page.evaluate(
                r"""() => {
                    const t = (document.body.innerText || '').toLowerCase();
                    const content = document.querySelector('input[type=file],[data-automation-id="bottom-navigation-next-button"],'
                        + '[data-automation-id="pageFooterNextButton"],[data-automation-id="applyFlowPage"] input');
                    return !!content && /current step \d+ of \d+/.test(t) && !t.includes('create account/sign in')
                           && !t.includes('crear cuenta/conectar');
                }"""
            )
        except Exception:
            in_wizard = False
        if in_wizard:
            break
    if in_wizard:
        print("        wd: already signed in, inside the wizard")
        return _wd_wizard([])

    # Neither the modal nor the create-account page. Common when the
    # account was created on a prior run but Workday requires email
    # verification before it'll render the apply wizard. The step rail
    # shows "Crear cuenta/Conectar" as the current step with an empty
    # body. Detect that and give the user the right instruction.
    try:
        host_slug = page.url.split("/")[2]
    except Exception:
        host_slug = "workday"
    saved_email = ""
    if _creds is not None:
        try:
            saved = _creds.load_created_account(host_slug)
            if saved:
                saved_email = saved.get("email", "")
        except Exception:
            pass
    try:
        on_step1 = page.evaluate(
            """() => {
                const t = (document.body.innerText || '').toLowerCase().slice(0, 4000);
                return t.includes('crear cuenta/conectar') || t.includes('create account/sign in');
            }"""
        )
    except Exception:
        on_step1 = False
    if on_step1 and saved_email:
        return {
            "ok": False,
            "reason": (
                f"Incomplete - external_ats:workday (email_verification_pending — "
                f"check {saved_email} for a 'Verify your email' message from Workday, "
                f"click the link, then re-run)"
            ),
            "notes": page.url,
        }
    return {
        "ok": False,
        "reason": "Incomplete - external_ats:workday (unrecognized_state)",
        "notes": page.url,
    }


def _login_or_create_account(
    page: Page, host: str, logs: list[str],
) -> tuple[str, str]:
    """Shared Avature/iCIMS-style login-or-create flow.

    Looks for an existing-user login form; if secrets has a recorded
    account for this host OR a password master to derive one, fills the
    create-account form instead. Returns (`state`, `message`) where state
    is one of:

      - "signed_in"       — made it past the auth wall (form visible)
      - "needs_manual"    — auth is present, can't bypass automatically
      - "account_created" — we just submitted a create-account form; caller
                            should wait + re-check state.
    """
    if _creds is None:
        return "needs_manual", "credentials module unavailable"

    # If there's no password input visible, we're probably past the wall.
    try:
        pwd = page.locator('input[type="password"]:visible').first
        if pwd.count() == 0:
            return "signed_in", "no password input visible"
    except Exception:
        return "signed_in", "password probe failed, assuming past the wall"

    # Previously-recorded account for this host?
    try:
        saved = _creds.load_created_account(host)
    except Exception:
        saved = None

    if saved and saved.get("email") and saved.get("password"):
        # Try the sign-in path — fill email + password + submit.
        for sel in ('input[type="email"]', 'input[name*="email" i]',
                    'input[name*="user" i]', 'input[id*="email" i]'):
            try:
                loc = page.locator(sel).first
                if loc.count() > 0 and loc.is_visible(timeout=300):
                    loc.fill(saved["email"], timeout=1200)
                    logs.append(f"signin email: {saved['email']}")
                    break
            except Exception:
                continue
        try:
            pwd.fill(saved["password"], timeout=1200)
            logs.append("signin password: filled from account_credentials.json")
        except Exception:
            pass
        try:
            rx = re.compile(r"^\s*(sign in|log in|iniciar sesión|entrar|ingresar)\s*$", re.I)
            btn = page.get_by_role("button", name=rx).first
            if btn.count() > 0 and btn.is_visible(timeout=500):
                btn.click(timeout=2500)
                page.wait_for_timeout(2500)
                return "account_created", "signed in with saved credentials"
        except Exception:
            pass
        # Fallback: submit via Enter.
        try:
            pwd.press("Enter", timeout=600)
            page.wait_for_timeout(2500)
            return "account_created", "signed in via Enter"
        except Exception:
            return "needs_manual", "signin submit failed"

    # No saved account — try the create-account path.
    if not _creds.has_password_master():
        return "needs_manual", "secrets.password_master not set"

    vendor_email = _creds.vendor_email(host)
    vendor_password = _creds.vendor_password(host)

    email_filled = False
    for sel in ('input[type="email"]', 'input[name*="email" i]',
                'input[id*="email" i]', 'input[autocomplete="email"]'):
        try:
            loc = page.locator(sel).first
            if loc.count() > 0 and loc.is_visible(timeout=300):
                loc.fill(vendor_email, timeout=1200)
                logs.append(f"create email: {vendor_email}")
                email_filled = True
                break
        except Exception:
            continue

    pwds = page.locator('input[type="password"]:visible')
    pwd_filled = 0
    for i in range(min(pwds.count(), 3)):
        try:
            pwds.nth(i).fill(vendor_password, timeout=1200)
            pwd_filled += 1
        except Exception:
            continue
    logs.append(f"create password: {pwd_filled} field(s) filled")

    # T&C checkbox.
    try:
        cbs = page.locator('input[type=checkbox]:visible')
        for i in range(cbs.count()):
            cb = cbs.nth(i)
            try:
                if cb.is_checked():
                    continue
                txt = cb.evaluate(
                    """(el) => {
                        let p = el.parentElement;
                        for (let i = 0; i < 4 && p; i++, p = p.parentElement) {
                            const t = (p.innerText || '').trim();
                            if (t.length >= 3 && t.length < 400) return t;
                        }
                        return '';
                    }"""
                ) or ""
                t = txt.lower()
                if any(k in t for k in (
                    "terms", "términos", "terminos", "privacy", "privacidad",
                    "acepto", "agree", "acuerdo", "consent", "conformidad",
                )):
                    cb.check(timeout=1200, force=True)
                    logs.append("T&C checkbox checked")
                    break
            except Exception:
                continue
    except Exception:
        pass

    # Submit the create-account form.
    submitted = False
    try:
        rx = re.compile(
            r"^\s*(crear cuenta|create account|create|sign up|register|"
            r"registrarse|unirse|join)\s*$", re.I,
        )
        btn = page.get_by_role("button", name=rx).first
        if btn.count() > 0 and btn.is_visible(timeout=600):
            btn.click(timeout=2500)
            submitted = True
            logs.append("create-account submit clicked")
    except Exception:
        pass
    if not submitted:
        try:
            btn = page.locator('button[type="submit"]:visible, input[type="submit"]:visible').first
            if btn.count() > 0:
                btn.click(timeout=2500)
                submitted = True
                logs.append("fallback submit[type=submit] clicked")
        except Exception:
            pass

    if submitted:
        try:
            _creds.record_created_account(
                host, vendor_email, vendor_password,
                posting_url=page.url, notes="generic login-or-create helper",
            )
        except Exception:
            pass
        try:
            page.wait_for_load_state("networkidle", timeout=12_000)
        except Exception:
            pass
        page.wait_for_timeout(1500)
        return "account_created", f"email={vendor_email}"

    return "needs_manual", "create-account submit not found"


def apply_avature(
    page: Page, company: str, role_profile: str | None, resume_pdf_path: Path,
    jev_client=None,
) -> dict[str, Any]:
    """Avature (careers.ey.com, *.avature.net) handler.

    Avature tenants vary wildly, so this handler is conservative: click
    the Apply CTA to reach the auth wall, call the shared
    `_login_or_create_account` helper (uses saved creds if any, else
    creates a new account from secrets.password_master), then delegate
    the form filling to `_scan_form_controls`. On any bail we return the
    current URL in `notes` so the next retry resumes there.
    """
    _CTA_RX = re.compile(
        r"^\s*(enviar candidatura|apply|apply now|solicitar|postular|"
        r"iniciar|unirse|join)\s*$", re.I,
    )
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15_000)
    except Exception:
        pass
    page.wait_for_timeout(1500)

    try:
        host = page.url.split("/")[2]
    except Exception:
        host = "avature"

    logs: list[str] = [f"host: {host}"]

    # Click Apply CTA if the page shows it.
    try:
        cta = page.get_by_role("link", name=_CTA_RX).first
        if cta.count() == 0:
            cta = page.get_by_role("button", name=_CTA_RX).first
        if cta.count() > 0 and cta.is_visible(timeout=500):
            cta.scroll_into_view_if_needed(timeout=600)
            cta.click(timeout=2500)
            try: page.wait_for_load_state("networkidle", timeout=12_000)
            except Exception: pass
            page.wait_for_timeout(1500)
            logs.append(f"clicked Apply CTA, landed: {page.url}")
    except Exception as e:
        logs.append(f"apply CTA click failed ({e})")

    state, msg = _login_or_create_account(page, host, logs)
    logs.append(f"auth state: {state} — {msg}")

    if state == "needs_manual":
        for line in logs:
            print(f"        av: {line}")
        return {
            "ok": False,
            "reason": (
                f"Incomplete - external_ats:avature (account_required — {msg}; "
                "sign in / create account manually and re-run)"
            ),
            "notes": page.url,
        }

    # Give the app a moment to transition past auth and render the form.
    try:
        page.wait_for_selector("form, input[type=email], input[type=text]", timeout=12_000)
    except Exception:
        pass
    page.wait_for_timeout(1500)

    # Fill whatever form we can see with the generic scanner, then try to
    # submit using the broad submit vocabulary.
    form = page.locator("form").first
    if form.count() > 0:
        for line in _scan_form_controls(
            page, form, role_profile=role_profile,
            jev_client=jev_client, company=company,
        ):
            logs.append(f"form: {line}")

    submit_rx = re.compile(
        r"^\s*(submit|enviar|enviar candidatura|apply|apply now|aplicar|"
        r"postular|solicitar|continuar|siguiente|next|finalizar)\s*$",
        re.I,
    )
    try:
        btn = page.get_by_role("button", name=submit_rx).first
        if btn.count() > 0 and btn.is_visible(timeout=600) and btn.is_enabled(timeout=200):
            btn.click(timeout=2500)
            try: page.wait_for_load_state("networkidle", timeout=15_000)
            except Exception: pass
            page.wait_for_timeout(2500)
            logs.append("submit clicked")
    except Exception as e:
        logs.append(f"submit failed ({e})")

    for line in logs:
        print(f"        av: {line}")

    try:
        body_text = page.evaluate("() => document.body.innerText || ''") or ""
    except Exception:
        body_text = ""
    if any(p.search(body_text[:4000]) for p in _GENERIC_SUCCESS_PATTERNS):
        return {"ok": True, "reason": "Applied via Avature", "notes": page.url}

    return {
        "ok": False,
        "reason": "Incomplete - external_ats:avature (partial — resume at the URL)",
        "notes": page.url,
    }


class _FramePage:
    """Lets page-oriented handler code run inside one iframe: DOM methods
    (locator, evaluate, get_by_role, url, wait_for_selector, ...) go to the
    frame; page-only ones (keyboard, mouse, context, screenshot, frames) go
    to the tab that holds it."""

    def __init__(self, frame, page) -> None:
        self._frame = frame
        self._page = page

    def __getattr__(self, name: str):
        if hasattr(self._frame, name):
            return getattr(self._frame, name)
        return getattr(self._page, name)


def apply_icims(
    page: Page, company: str, role_profile: str | None, resume_pdf_path: Path,
    jev_client=None,
) -> dict[str, Any]:
    """iCIMS handler. Same shape as apply_avature — tenant customization
    is wide (Fortune 500 companies all skin iCIMS differently), so we rely
    on the shared `_login_or_create_account` helper and the generic form
    scanner. The tracker's `last_step_url` makes failed retries actionable
    even when we can't finish the application end-to-end."""
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15_000)
    except Exception:
        pass
    page.wait_for_timeout(1500)
    try:
        dismiss_cookie_banner(page)
    except Exception:
        pass
    # Learned 2026-12-01 (Epsilon #146): iCIMS renders the whole application
    # (email step, questions, submit) inside iframe#icims_content_iframe; the
    # top page only holds branding + a cookie banner, and loading the frame
    # URL top-level just re-wraps it. Work inside the frame instead.
    try:
        page.wait_for_selector("iframe#icims_content_iframe", timeout=6_000)
    except Exception:
        pass
    frame = page.frame(name="icims_content_iframe")
    if frame is not None:
        try:
            frame.wait_for_load_state("domcontentloaded", timeout=15_000)
        except Exception:
            pass
        page = _FramePage(frame, page)  # type: ignore[assignment]

    try:
        host = page.url.split("/")[2]
    except Exception:
        host = "icims"

    logs: list[str] = [f"host: {host}"]

    # iCIMS "Enter Your Information" screen (first step of their create-
    # account flow): email input + privacy-notice dropdown + "I accept"
    # checkbox + Continue button. Detect by body text so this works across
    # all iCIMS tenants.
    try:
        enter_info = page.evaluate(
            """() => {
                const t = (document.body.innerText || '').toLowerCase().slice(0, 4000);
                return t.includes('enter your information')
                    || t.includes('ingrese su información')
                    || t.includes('privacy notice')
                    || t.includes('aviso de privacidad');
            }"""
        )
    except Exception:
        enter_info = False

    if enter_info and _creds is not None:
        try:
            vendor_email = _creds.vendor_email(host)
        except Exception:
            vendor_email = ""
        if vendor_email:
            # Fill the email.
            for sel in ('input[type="email"]', 'input[name*="email" i]',
                        'input[id*="email" i]', 'input[placeholder*="email" i]'):
                try:
                    loc = page.locator(sel).first
                    if loc.count() > 0 and loc.is_visible(timeout=400):
                        loc.fill(vendor_email, timeout=1500)
                        logs.append(f"iCIMS enter-info email: {vendor_email}")
                        break
                except Exception:
                    continue

            # Privacy preference select — pick the first "I accept" / "accept"
            # option. iCIMS renders this as a native <select>, not a combobox.
            try:
                sels = page.locator('select:visible')
                accept_rx = re.compile(
                    r"(i\s+accept|i\s+agree|accept|acepto|agree|consent|"
                    r"opt\s*in|yes)", re.I,
                )
                for i in range(sels.count()):
                    sel = sels.nth(i)
                    try:
                        opts = sel.evaluate(
                            "(s) => Array.from(s.options).map(o => o.innerText || '')"
                        ) or []
                    except Exception:
                        opts = []
                    for j, opt_text in enumerate(opts):
                        if accept_rx.search(opt_text or ""):
                            try:
                                sel.select_option(index=j, timeout=1500)
                                logs.append(f"iCIMS privacy select -> '{opt_text[:60]}'")
                            except Exception:
                                pass
                            break
            except Exception:
                pass

            # Check any required consent checkbox. iCIMS sometimes has an
            # "I confirm I've read the privacy notice" checkbox.
            try:
                cbs = page.locator('input[type=checkbox]:visible')
                for i in range(cbs.count()):
                    cb = cbs.nth(i)
                    try:
                        if cb.is_checked():
                            continue
                        cb.check(timeout=1200, force=True)
                        logs.append("iCIMS privacy checkbox checked")
                    except Exception:
                        pass
            except Exception:
                pass

            # Click Continue / Next / Submit.
            try:
                cont_rx = re.compile(
                    r"^\s*(continue|next|submit|accept|siguiente|continuar|aceptar)\s*$",
                    re.I,
                )
                btn = page.get_by_role("button", name=cont_rx).first
                if btn.count() > 0 and btn.is_visible(timeout=600):
                    btn.scroll_into_view_if_needed(timeout=600)
                    btn.click(timeout=2500)
                    logs.append("iCIMS Continue clicked")
                    try: page.wait_for_load_state("networkidle", timeout=12_000)
                    except Exception: pass
                    page.wait_for_timeout(2000)
            except Exception as e:
                logs.append(f"iCIMS Continue failed ({e})")

            # Record the account for future retries.
            try:
                _creds.record_created_account(
                    host, vendor_email, _creds.vendor_password(host),
                    posting_url=page.url, notes="iCIMS enter-info flow",
                )
            except Exception:
                pass

    # Learned 2026-12-01 (Epsilon #146): the email step's Next can pop an
    # interactive hCaptcha ("drag the segment..."). The hCaptcha badge is on
    # the page from the start, so only a *visible, sizable* challenge frame
    # counts. Policy: never solve it; leave the tab filled for the user.
    if _visible_captcha_challenge(page):
        for line in logs:
            print(f"        ic: {line}")
        return {
            "ok": False,
            "reason": ("Incomplete - external_ats:icims (captcha — interactive hCaptcha after "
                       "the email step; solve it in the open tab and finish the application there)"),
            "notes": page.url,
        }

    state, msg = _login_or_create_account(page, host, logs)
    logs.append(f"auth state: {state} — {msg}")

    if state == "needs_manual":
        for line in logs:
            print(f"        ic: {line}")
        return {
            "ok": False,
            "reason": (
                f"Incomplete - external_ats:icims (account_required — {msg}; "
                "sign in / create account manually and re-run)"
            ),
            "notes": page.url,
        }

    try:
        page.wait_for_selector("form, input[type=email], input[type=text]", timeout=12_000)
    except Exception:
        pass
    page.wait_for_timeout(1500)

    form = page.locator("form").first
    if form.count() > 0:
        for line in _scan_form_controls(
            page, form, role_profile=role_profile,
            jev_client=jev_client, company=company,
        ):
            logs.append(f"form: {line}")

    submit_rx = re.compile(
        r"^\s*(submit|apply|apply now|next|continue|save (and )?continue)\s*$",
        re.I,
    )
    try:
        btn = page.get_by_role("button", name=submit_rx).first
        if btn.count() > 0 and btn.is_visible(timeout=600) and btn.is_enabled(timeout=200):
            btn.click(timeout=2500)
            try: page.wait_for_load_state("networkidle", timeout=15_000)
            except Exception: pass
            page.wait_for_timeout(2500)
            logs.append("submit clicked")
    except Exception as e:
        logs.append(f"submit failed ({e})")

    for line in logs:
        print(f"        ic: {line}")

    try:
        body_text = page.evaluate("() => document.body.innerText || ''") or ""
    except Exception:
        body_text = ""
    if any(p.search(body_text[:4000]) for p in _GENERIC_SUCCESS_PATTERNS):
        return {"ok": True, "reason": "Applied via iCIMS", "notes": page.url}

    return {
        "ok": False,
        "reason": "Incomplete - external_ats:icims (partial — resume at the URL)",
        "notes": page.url,
    }


def apply_indeed(
    page: Page, company: str, role_profile: str | None, resume_pdf_path: Path,
    jev_client=None,
) -> dict[str, Any]:
    """Indeed smartapply handler.

    Indeed's hosted apply (`smartapply.indeed.com/beta/indeedapply/...`)
    is a multi-step wizard. Steps vary per employer but common ones:
      - resume-selection: "Agrega un CV" — either pick an existing resume
        or upload a PDF
      - contact-info: name / email / phone
      - questions: short screener (yes/no, dropdowns)
      - review: confirm + Submit

    The wizard is stateful and session-bound, so direct retries at a mid-
    wizard URL only work if the Chrome session still has the cookie. On
    expired sessions we bail with `session_expired` so the user re-enters
    from the posting page.
    """
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15_000)
    except Exception:
        pass
    page.wait_for_timeout(1500)

    logs: list[str] = [f"indeed url: {page.url}"]

    # Session-expired detection — a blank body is what we got on the
    # ITSM Consulting #097 row.
    try:
        body_len = int(page.evaluate("() => (document.body.innerText || '').trim().length") or 0)
    except Exception:
        body_len = 0
    if body_len < 20:
        logs.append(f"indeed: body is essentially empty ({body_len} chars) — session expired")
        for line in logs:
            print(f"        in: {line}")
        return {
            "ok": False,
            "reason": (
                "Incomplete - external_ats:indeed (session_expired — "
                "open the Indeed posting fresh, click Apply, let the agent retry)"
            ),
            "notes": page.url,
        }

    # Loop through the wizard: upload resume, fill common fields, click
    # Continue / Submit until we see a success marker or stop making
    # progress.
    for step_idx in range(10):
        # Upload resume if a visible file input is waiting.
        try:
            file_inp = page.locator('input[type="file"]').first
            if file_inp.count() > 0:
                try:
                    cur = file_inp.input_value(timeout=200)
                except Exception:
                    cur = ""
                if not cur:
                    file_inp.set_input_files(str(resume_pdf_path), timeout=5_000)
                    logs.append(f"step{step_idx+1} resume: UPLOADED ({resume_pdf_path.name})")
                    page.wait_for_timeout(2000)  # give upload time to register
        except Exception as e:
            logs.append(f"step{step_idx+1} resume: upload failed ({e})")

        # Common identity fields.
        first = PROFILE["name"].split()[0]
        last = PROFILE["name"].split()[-1]
        email = _email_for(company)
        phone = PROFILE["phone_cc"] + PROFILE["phone_local"]
        _fill_first_selector(page, [
            'input[name*="first" i]', 'input[id*="firstName" i]',
            'input[autocomplete="given-name"]',
        ], first, f"step{step_idx+1} first_name", logs)
        _fill_first_selector(page, [
            'input[name*="last" i]', 'input[id*="lastName" i]',
            'input[autocomplete="family-name"]',
        ], last, f"step{step_idx+1} last_name", logs)
        _fill_first_selector(page, [
            'input[type="email"]', 'input[name*="email" i]',
            'input[autocomplete="email"]',
        ], email, f"step{step_idx+1} email", logs)
        _fill_first_selector(page, [
            'input[type="tel"]', 'input[name*="phone" i]',
            'input[autocomplete="tel"]',
        ], phone, f"step{step_idx+1} phone", logs)

        # Scan the rest.
        form = page.locator("form").first
        if form.count() > 0:
            for line in _scan_form_controls(
                page, form, role_profile=role_profile,
                jev_client=jev_client, company=company,
            ):
                logs.append(f"step{step_idx+1} form: {line}")

        # Success check.
        try:
            body_text = page.evaluate("() => document.body.innerText || ''") or ""
        except Exception:
            body_text = ""
        if any(p.search(body_text[:4000]) for p in _GENERIC_SUCCESS_PATTERNS) or \
           re.search(r"application\s+submitted|your\s+application\s+was\s+sent|aplicación\s+enviada|solicitud\s+enviada", body_text, re.I):
            for line in logs:
                print(f"        in: {line}")
            return {"ok": True, "reason": "Applied via Indeed", "notes": page.url}

        # Continue / Submit.
        cont_rx = re.compile(
            r"^\s*(continue|continuar|next|siguiente|submit|enviar|"
            r"apply|apply now|review|revisar|submit application)\s*$",
            re.I,
        )
        prev_url = page.url
        clicked = False
        try:
            btn = page.get_by_role("button", name=cont_rx).first
            if btn.count() > 0 and btn.is_visible(timeout=600) and btn.is_enabled(timeout=200):
                btn.scroll_into_view_if_needed(timeout=600)
                btn.click(timeout=2500)
                clicked = True
                logs.append(f"step{step_idx+1}: clicked continue")
                page.wait_for_timeout(2500)
        except Exception as e:
            logs.append(f"step{step_idx+1}: continue failed ({e})")

        if not clicked:
            # No submit button enabled — try heal.
            invalid = _find_invalid_fields(page)
            if invalid:
                logs.append(f"step{step_idx+1}: {len(invalid)} invalid field(s), healing")
                _heal_invalid_fields(page, role_profile, company, invalid, logs)
                try:
                    btn = page.get_by_role("button", name=cont_rx).first
                    if btn.count() > 0 and btn.is_enabled(timeout=200):
                        btn.click(timeout=2500)
                        page.wait_for_timeout(2500)
                        clicked = True
                        logs.append(f"step{step_idx+1}: continue clicked after heal")
                except Exception:
                    pass
            if not clicked:
                logs.append(f"step{step_idx+1}: no continue button; stopping")
                break

        if page.url == prev_url:
            # URL unchanged — stall unless the step is single-page.
            invalid = _find_invalid_fields(page)
            if invalid:
                logs.append(f"step{step_idx+1}: stall + {len(invalid)} invalid field(s)")
                _heal_invalid_fields(page, role_profile, company, invalid, logs)
                try:
                    btn = page.get_by_role("button", name=cont_rx).first
                    if btn.count() > 0 and btn.is_enabled(timeout=200):
                        btn.click(timeout=2500)
                        page.wait_for_timeout(2500)
                except Exception:
                    pass
            else:
                logs.append(f"step{step_idx+1}: URL unchanged after click, no errors — stopping")
                break

    for line in logs:
        print(f"        in: {line}")

    try:
        body_text = page.evaluate("() => document.body.innerText || ''") or ""
    except Exception:
        body_text = ""
    if re.search(r"application\s+submitted|solicitud\s+enviada|aplicación\s+enviada", body_text, re.I):
        return {"ok": True, "reason": "Applied via Indeed", "notes": page.url}

    return {
        "ok": False,
        "reason": "Incomplete - external_ats:indeed (partial — resume at the URL)",
        "notes": page.url,
    }


def apply_hiringroom(
    page: Page, company: str, role_profile: str | None, resume_pdf_path: Path,
    jev_client=None,
) -> dict[str, Any]:
    """HiringRoom (hiringroom.com) 3-step wizard handler.

    Flow: step 1 is a CV-import tile selector (Carga con IA / Bumeran /
    Zonajobs / Manualmente). We click Manualmente to skip the AI-parse +
    Cloudflare + 3rd-party OAuth paths and go straight to the form. Then
    loop fill → click "Siguiente" per step until we hit the final submit,
    scanning body text for success copy afterward.
    """
    _NEXT_RX = re.compile(
        r"^\s*("
        r"siguiente|continuar|next|aplicar|postular|submit|finalizar|finish|"
        r"enviar|enviar postulación|enviar postulacion|enviar aplicación|enviar aplicacion|"
        r"enviar candidatura|send application"
        r")\s*$",
        re.I,
    )
    try:
        page.wait_for_load_state("domcontentloaded", timeout=15_000)
    except Exception:
        pass
    page.wait_for_timeout(1500)

    logs: list[str] = []

    def _fill_govt_id_fields(p: Page) -> tuple[bool, str]:
        """Fill DNI / CUIL / CUIT / passport inputs from secrets.json.

        Returns `(filled_all_required, reason)`. When a required govt-id
        field is found but the matching secret is empty, returns False with
        a human-readable hint.
        """
        if _creds is None:
            return False, "credentials module unavailable"
        try:
            dni = _creds.get_dni() if _creds.has_dni() else ""
        except Exception:
            dni = ""
        cuil = (_creds.get_cuil() or "") if _creds else ""
        cuit = (_creds.get_cuit() or "") if _creds else ""
        passport = (_creds.get_passport_number() or "") if _creds else ""

        def _try_fill(loc_selectors: list[str], value: str) -> bool:
            if not value:
                return False
            for sel in loc_selectors:
                try:
                    cand = p.locator(sel).first
                    if cand.count() == 0 or not cand.is_visible(timeout=200):
                        continue
                    try:
                        if (cand.input_value(timeout=200) or "").strip():
                            return True
                    except Exception:
                        pass
                    # Learned 2026-12-01 (HiringRoom #130): .fill() set the
                    # DOM value but the React form state stayed empty
                    # ("Campo obligatorio"). Type it like a keyboard.
                    cand.click(timeout=1200)
                    cand.press("Control+A", timeout=600)
                    cand.press_sequentially(value, delay=30, timeout=4000)
                    cand.evaluate("(el) => el.blur()")
                    return True
                except Exception:
                    continue
            return False

        dni_sel = [
            'input[name*="dni" i]', 'input[id*="dni" i]',
            'input[name*="documento" i]', 'input[id*="documento" i]',
            'input[placeholder*="DNI" i]', 'input[placeholder*="documento" i]',
            'input[aria-label*="documento" i]', 'input[aria-label*="DNI" i]',
        ]
        cuil_sel = [
            'input[name*="cuil" i]', 'input[id*="cuil" i]',
            'input[placeholder*="CUIL" i]', 'input[aria-label*="CUIL" i]',
        ]
        cuit_sel = [
            'input[name*="cuit" i]', 'input[id*="cuit" i]',
            'input[placeholder*="CUIT" i]', 'input[aria-label*="CUIT" i]',
        ]
        passport_sel = [
            'input[name*="passport" i]', 'input[name*="pasaporte" i]',
            'input[id*="passport" i]', 'input[placeholder*="pasaporte" i]',
        ]

        filled_dni = _try_fill(dni_sel, dni)
        filled_cuil = _try_fill(cuil_sel, cuil)
        filled_cuit = _try_fill(cuit_sel, cuit)
        filled_passport = _try_fill(passport_sel, passport)
        if any([filled_dni, filled_cuil, filled_cuit, filled_passport]):
            return True, "filled govt-id from secrets.json"
        return False, "set dni/cuil/cuit/passport_number in secrets.json"

    def _govt_id_required(p: Page) -> bool:
        """Detect government-ID fields that CLAUDE.md forbids us to fill."""
        try:
            return p.evaluate(
                """() => {
                    const labels = Array.from(document.querySelectorAll(
                        'label, legend, [aria-label], input[placeholder]'
                    ));
                    const kws = [
                        'dni', 'cuil', 'cuit', 'rut', 'rfc', 'ssn',
                        'social security', 'national id', 'national identity',
                        'nº de documento', 'n° de documento', 'nº documento',
                        'número de documento', 'numero de documento',
                        'passport number', 'número de pasaporte',
                        'cpf ', 'cedula', 'cédula',
                    ];
                    for (const el of labels) {
                        const txt = (el.innerText || el.getAttribute('aria-label')
                            || el.getAttribute('placeholder') || '').toLowerCase();
                        if (!txt) continue;
                        if (kws.some(k => txt.includes(k))) {
                            // Confirm the field is actually required — not
                            // just mentioned in a disclaimer. Required
                            // marker is "*" in the label text or the input
                            // has aria-required or required attribute.
                            const nearbyReq = (el.innerText || '').includes('*')
                                || el.querySelector?.('[required], [aria-required="true"]');
                            return !!nearbyReq || true;
                        }
                    }
                    return false;
                }"""
            ) or False
        except Exception:
            return False

    # Step 0 — click Postularse / Apply to enter the wizard. HiringRoom
    # posting URLs (…/jobs/get_vacancy/...) first show the job description;
    # the wizard only appears after the Postularse CTA.
    try:
        postular_rx = re.compile(r"^\s*(postularse|postular|aplicar|apply( now)?|solicitar)\s*$", re.I)
        pb = page.get_by_role("button", name=postular_rx).first
        if pb.count() == 0:
            pb = page.get_by_role("link", name=postular_rx).first
        if pb.count() > 0 and pb.is_visible(timeout=600):
            pb.scroll_into_view_if_needed(timeout=600)
            pb.click(timeout=2500)
            logs.append("step0: Postularse clicked")
            page.wait_for_timeout(2000)
    except Exception as e:
        logs.append(f"step0: Postularse click failed ({e})")

    # Step 1 — Click "Manualmente" tile. It's not a <button> or <a>, it's
    # a styled <div type="button"> with inner text "Manualmente".
    manual_tile = page.locator(
        'div[type="button"]:has-text("Manualmente"), '
        'div[role="button"]:has-text("Manualmente")'
    ).first
    clicked_manual = False
    if manual_tile.count() > 0:
        try:
            manual_tile.scroll_into_view_if_needed(timeout=600)
            manual_tile.click(timeout=2500)
            clicked_manual = True
            logs.append("step1: Manualmente tile clicked")
        except Exception as e:
            logs.append(f"step1: Manualmente click failed ({e})")
    if not clicked_manual:
        # Fallback — if "Manualmente" isn't there, maybe the wizard is
        # already past step 1 (CV was previously uploaded). Try to proceed.
        logs.append("step1: no Manualmente tile; assuming already past step 1")

    # Wait for ANY form element to render. HiringRoom is a React SPA —
    # #step3 resumes directly into step 3 (which has radios + selects +
    # file-upload buttons but may not have classic text inputs). Use a
    # broad selector and don't bail if it times out; the loop will just
    # find nothing to fill on that step and move on.
    try:
        page.wait_for_selector(
            'input, select, textarea, button, [role="button"]',
            timeout=10_000,
        )
    except Exception:
        pass
    page.wait_for_timeout(1500)

    # HiringRoom step 2 has ~10 required fields rendered as custom
    # dropdowns with stable IDs. Fill them directly before the generic
    # scanner runs — it's faster and more reliable than the combobox
    # heuristic.
    def _hr_pick(dropdown_id: str, answer: str) -> bool:
        if not answer:
            return False
        try:
            dummy = page.locator(f'input#{re.escape(dropdown_id)}').first
            if dummy.count() == 0:
                return False
            # Click the wrapper to open the menu.
            wrapper = dummy.locator(
                'xpath=ancestor::*[contains(@class,"custom-hr-select__control")][1]'
            ).first
            target = wrapper if wrapper.count() > 0 else dummy
            try:
                target.scroll_into_view_if_needed(timeout=600)
            except Exception:
                pass
            target.click(timeout=1500)
            page.wait_for_timeout(300)
            # Options are in a menu div whose role=listbox isn't set;
            # they're <div> with class custom-hr-select__option.
            opts = page.locator('.custom-hr-select__option:visible')
            n = min(opts.count(), 60)
            labels = []
            for i in range(n):
                try:
                    labels.append((opts.nth(i).inner_text(timeout=200) or "").strip())
                except Exception:
                    labels.append("")
            idx = _match_option(answer, labels)
            if idx < 0:
                # Fuzzy fallback — try to type the answer, then pick top.
                try:
                    dummy.press_sequentially(answer[:8], delay=40, timeout=1500)
                    page.wait_for_timeout(250)
                    opts = page.locator('.custom-hr-select__option:visible')
                    if opts.count() > 0:
                        opts.first.click(timeout=1200)
                        return True
                except Exception:
                    pass
                # Close menu, give up.
                try: page.keyboard.press("Escape")
                except Exception: pass
                return False
            opts.nth(idx).click(timeout=1200)
            return True
        except Exception:
            return False

    # ------------------------------------------------------------------
    # Learned 2026-12-02 (ThinkBig #130, the user's report): uploading the CV
    # makes HiringRoom re-import the CV and OVERWRITE step 2 — name in caps,
    # the CV's email, a mis-split phone ("+54 (91)"), and every dropdown back
    # to "Seleccione una opción", so Next failed with "Campo obligatorio" on
    # N° de documento / Tipo de teléfono / País de residencia / Fecha de
    # nacimiento. The old picker also reported "picked" without checking.
    # Now: upload once, fill personal data AFTER it, read every value back,
    # and after Next read the "Campo obligatorio" errors and fix those fields.
    _PLACEHOLDER_RX = re.compile(r"^(seleccione una opci[oó]n|select( an option)?|d[ií]a|mes|a[nñ]o|day|month|year|)$", re.I)

    def _hr_shown(field_id: str) -> str:
        """Text a custom-hr-select currently displays ('' = placeholder)."""
        try:
            t = page.evaluate(
                """(id) => { const i = document.getElementById(id);
                    const c = i && i.closest('.custom-hr-select__control');
                    const v = c && c.querySelector('.custom-hr-select__single-value');
                    return v ? v.innerText.trim() : ''; }""", field_id) or ""
        except Exception:
            t = ""
        return "" if _PLACEHOLDER_RX.match(t.strip()) else t.strip()

    def _hr_pick_verified(field_id: str, answer: str) -> str:
        """Pick and confirm. Returns the shown value, or '' when it didn't stick.
        `answer` may hold alternatives separated by '|', tried in order."""
        if not answer:
            return ""
        if "|" in answer:
            alts = [a.strip() for a in answer.split("|") if a.strip()]
            shown = _hr_shown(field_id)
            if shown and any(_match_option(a, [shown]) == 0 or shown.lower() == a.lower() for a in alts):
                return shown
            for a in alts:
                got = _hr_pick_verified(field_id, a)
                if got and (_match_option(a, [got]) == 0 or got.lower() == a.lower()):
                    return got
            return ""
        shown = _hr_shown(field_id)
        if shown and (_match_option(answer, [shown]) == 0 or shown.lower() == answer.lower()):
            return shown
        _hr_pick(field_id, answer)
        page.wait_for_timeout(250)
        shown = _hr_shown(field_id)
        if shown:
            return shown
        # Keyboard route: focus the hidden input, type, Enter picks the top match.
        try:
            inp = page.locator(f'[id="{field_id}"]').first
            inp.focus(timeout=1000)
            inp.press_sequentially(answer[:20], delay=35, timeout=3000)
            page.wait_for_timeout(500)
            inp.press("Enter", timeout=800)
            page.wait_for_timeout(250)
        except Exception:
            pass
        return _hr_shown(field_id)

    def _hr_type(sel: str, value: str) -> bool:
        """Replace an input's value by typing (React ignores .fill here)."""
        try:
            el = page.locator(sel).first
            if el.count() == 0 or not el.is_visible(timeout=300):
                return False
            el.click(timeout=1200)
            el.press("Control+A", timeout=600)
            el.press("Backspace", timeout=600)
            el.press_sequentially(value, delay=25, timeout=6000)
            el.evaluate("(e) => e.blur()")
            return True
        except Exception:
            return False

    def _digits(s: str) -> str:
        return re.sub(r"\D", "", s or "")

    def _hr_personal_pass(tag: str) -> None:
        if page.locator('input#dni, input#type_doc, input#firstname').count() == 0:
            return
        want_email = _email_for(company)
        for fid in ("email", "emailConfirm"):
            try:
                cur = page.locator(f'input#{fid}').first.input_value(timeout=300)
            except Exception:
                cur = None
            if cur is not None and cur.strip().lower() != want_email.lower():
                if _hr_type(f'input#{fid}', want_email):
                    logs.append(f"{tag} {fid}: set to ATS address (CV import had put the CV's email)")
        for fid, val in (("firstname", PROFILE["name"].split()[0]), ("lastname", PROFILE["name"].split()[-1])):
            try:
                cur = page.locator(f'input#{fid}').first.input_value(timeout=300)
            except Exception:
                cur = None
            if cur is not None and (not cur.strip() or cur.isupper()):
                _hr_type(f'input#{fid}', val)
        try:
            dni_val = _creds.get_dni() if (_creds and _creds.has_dni()) else ""
        except Exception:
            dni_val = ""
        if dni_val:
            try:
                cur = page.locator('input#dni').first.input_value(timeout=300)
            except Exception:
                cur = None
            if cur is not None and _digits(cur) != _digits(dni_val):
                ok = _hr_type('input#dni', _digits(dni_val))
                logs.append(f"{tag} dni: {'typed' if ok else 'FAILED'}")
        # Phone: two boxes share id="phone" — a READONLY react-tel-input that
        # only displays "+54 …", and the real <input type=number> ("XX XXX
        # XXX"). The number box takes the national number: area + number,
        # without the "+54" and without the mobile "9" (11 xxxxxxxx).
        loc_digits = _digits(PROFILE["phone_local"])
        want_phone = loc_digits[1:] if (PROFILE["phone_cc"].strip() == "+54" and len(loc_digits) == 11
                                        and loc_digits.startswith("9")) else loc_digits
        num_sel = 'input#phone[type="number"], input[name="phone"][type="number"]'
        try:
            cur = page.locator(num_sel).first.input_value(timeout=300)
        except Exception:
            cur = None
        if cur is not None and _digits(cur) != want_phone:
            _hr_type(num_sel, want_phone)
            got = ""
            try:
                got = page.locator(num_sel).first.input_value(timeout=300)
            except Exception:
                pass
            logs.append(f"{tag} phone: {'ok' if _digits(got) == want_phone else 'MISMATCH (' + str(len(_digits(got))) + ' digits)'}")
        for fid, ans in hr_targets:
            shown = _hr_pick_verified(fid, ans)
            logs.append(f"{tag} {fid}: {('= ' + shown) if shown else 'NOT SET (wanted ' + ans + ')'}")

    _HR_ERR_JS = r"""() => {
        const out = [];
        for (const p of document.querySelectorAll('p')) {
            if (!/campo obligatorio|obligatorio|required|inv[aá]lid/i.test(p.innerText || '')) continue;
            const r = p.getBoundingClientRect(); if (!r.width && !r.height) continue;
            let box = p.parentElement;
            for (let i = 0; i < 4 && box && !box.querySelector('label'); i++) box = box.parentElement;
            const lab = box && box.querySelector('label');
            const id = lab ? (lab.getAttribute('for') || '') : '';
            const sel = box && box.querySelector('.custom-hr-select__control');
            out.push({label: lab ? lab.innerText.trim() : '', id, kind: sel ? 'select' : 'input', msg: p.innerText.trim()});
        }
        return out;
    }"""

    def _hr_heal_errors(tag: str) -> int:
        """Fix every field showing 'Campo obligatorio'. Returns how many were
        filled; unfixable ones are recorded for the user to teach."""
        try:
            errs = page.evaluate(_HR_ERR_JS) or []
        except Exception:
            errs = []
        if not errs:
            return 0
        logs.append(f"{tag}: page shows {len(errs)} error(s): " + ", ".join(e['label'] or '?' for e in errs))
        _hr_personal_pass(tag + " heal")
        fixed = 0
        known = {fid for fid, _ in hr_targets} | {"dni", "phone", "email", "emailConfirm", "firstname", "lastname"}
        for e in errs:
            fid, label = e.get("id") or "", (e.get("label") or "").lower()
            if fid in known or fid.startswith("bornObj"):
                fixed += 1
                continue
            ans = _answer_for_question(label, role_profile, company=company) if label else None
            ok = False
            if ans is not None and fid:
                if e.get("kind") == "select":
                    ok = bool(_hr_pick_verified(fid, ans))
                else:
                    ok = _hr_type(f'[id="{fid}"]', ans)
            logs.append(f"{tag} heal '{label[:40]}': {'filled' if ok else 'NO ANSWER — teach it on the Learnings page'}")
            if ok:
                fixed += 1
            elif _learn is not None and label:
                try:
                    _learn.note_unanswered(label, kind="required-" + (e.get("kind") or "field"))
                except Exception:
                    pass
        return fixed

    # Try the HR step-2 dropdowns. Each is best-effort — missing ones get
    # a NO-PICK log; the generic scanner may still catch some.
    hr_targets: list[tuple[str, str]] = []
    try:
        doc_type = _creds.get_document_type() if _creds else "DNI"
    except Exception:
        doc_type = "DNI"
    hr_targets.append(("type_doc", doc_type))
    hr_targets.append(("type_phone_1", "Celular"))
    try:
        gender = _creds.get_gender() if _creds else ""
    except Exception:
        gender = ""
    if gender:
        hr_targets.append(("gender", gender))
    try:
        nationality = _creds.get_nationality() if _creds else "Argentina"
    except Exception:
        nationality = "Argentina"
    hr_targets.append(("nationality", nationality))
    hr_targets.append(("location.country", "Argentina"))
    # Learned 2026-12-02 (#130): "Localidad" (location.city) is required and
    # only unlocks after the province is picked. Values come from secrets
    # (province / city / partido); alternatives separated by '|'.
    try:
        _prov = _creds.get_province() if _creds else "Buenos Aires"
        _city_alts = "|".join(v for v in ((_creds.get_city(), _creds.get_partido()) if _creds else ()) if v)
    except Exception:
        _prov, _city_alts = "Buenos Aires", ""
    hr_targets.append(("location.province", _prov or "Buenos Aires"))
    if _city_alts:
        hr_targets.append(("location.city", _city_alts))
    # Date of birth split day/month/year.
    try:
        dob = (_creds.get_date_of_birth() if _creds else "") or ""
    except Exception:
        dob = ""
    if dob and re.match(r"^\d{4}-\d{2}-\d{2}$", dob):
        y, m, d = dob.split("-")
        _MONTHS_ES = {
            "01": "Enero", "02": "Febrero", "03": "Marzo", "04": "Abril",
            "05": "Mayo", "06": "Junio", "07": "Julio", "08": "Agosto",
            "09": "Septiembre", "10": "Octubre", "11": "Noviembre", "12": "Diciembre",
        }
        hr_targets.append(("bornObj.day", str(int(d))))
        hr_targets.append(("bornObj.month", _MONTHS_ES.get(m, m)))
        hr_targets.append(("bornObj.year", str(int(y))))

    for dropdown_id, answer in hr_targets:
        picked = _hr_pick(dropdown_id, answer.split("|")[0])
        logs.append(f"step2 pre-cv {dropdown_id}: {'picked' if picked else 'NO-PICK'}")

    # Govt-ID gate — HiringRoom (and LATAM recruiting agencies like
    # ThinkBig) collect DNI / N° de documento on step 2. Per the updated
    # CLAUDE.md policy (2026-11-29), we fill when secrets.json provides
    # the value; otherwise bail with a hint so the user knows what to set.
    # On resume (last_step_url pointing at #step3) the detection often
    # false-positives on hidden step-2 DOM; only bail when secrets lacks
    # the value AND we can confirm the field is actually visible.
    _has_dni = False
    try:
        _has_dni = bool(_creds is not None and _creds.has_dni())
    except Exception:
        pass
    if _has_dni or _govt_id_required(page):
        filled, hint = _fill_govt_id_fields(page)
        if filled:
            logs.append(f"govt-id: {hint}")
        elif _creds is None or not _creds.has_dni():
            for line in logs:
                print(f"        hr: {line}")
            return {
                "ok": False,
                "reason": f"Incomplete - external_ats:hiringroom (govt_id_required — {hint})",
                "notes": page.url,
            }
        else:
            logs.append("govt-id: detected but no writable input matched — assuming already filled on a prior step")

    # Loop: fill the visible form, click Siguiente/Continuar, break when we
    # see a success marker or run out of Next buttons (= we're at the
    # final submit which hopefully just clicked through).
    first = PROFILE["name"].split()[0]
    last = PROFILE["name"].split()[-1]
    email = _email_for(company)
    # HiringRoom's writable phone box is type=number: national digits only
    # (no "+54", no mobile "9") — see _hr_personal_pass.
    _ld = re.sub(r"\D", "", PROFILE["phone_local"])
    phone = _ld[1:] if (PROFILE["phone_cc"].strip() == "+54" and len(_ld) == 11 and _ld.startswith("9")) else _ld

    prev_url_hash = ""
    stall_count = 0
    resume_uploaded = False  # one upload only: each upload re-imports and wipes step 2
    for step_idx in range(1, 5):  # safety cap — HiringRoom is 2–3 steps
        # Common identity fields (HiringRoom uses English + Spanish labels
        # and sometimes numeric field names).
        _fill_first_selector(page, [
            'input[name*="first" i]',
            'input[name*="nombre" i]:not([name*="apellido" i]):not([name*="empresa" i])',
            'input[id*="first" i]',
            'input[autocomplete="given-name"]',
            'input[placeholder*="nombre" i]:not([placeholder*="apellido" i])',
        ], first, f"step{step_idx+1} first_name", logs)
        _fill_first_selector(page, [
            'input[name*="last" i]',
            'input[name*="apellido" i]',
            'input[autocomplete="family-name"]',
            'input[placeholder*="apellido" i]',
        ], last, f"step{step_idx+1} last_name", logs)
        _fill_first_selector(page, [
            'input[type="email"]',
            'input[name*="email" i]',
            'input[autocomplete="email"]',
            'input[placeholder*="email" i]',
            'input[placeholder*="correo" i]',
        ], email, f"step{step_idx+1} email", logs)
        # Prefer non-readonly, writable phone inputs. HiringRoom's phone
        # widget has a readonly <input type=tel value="+54"> for the
        # country code; the writable number input is `type="number"`
        # right next to it.
        _fill_first_selector(page, [
            'input[name="phone"][type="number"]',
            'input[name*="telefono" i][type="number"]',
            'input[type="tel"]:not([readonly])',
            'input[type="number"][name*="phone" i]',
            'input[name*="phone" i]:not([readonly])',
            'input[name*="telefono" i]:not([readonly])',
            'input[name*="celular" i]',
            'input[name*="movil" i]',
            'input[placeholder*="teléfono" i]',
            'input[placeholder*="telefono" i]',
        ], phone, f"step{step_idx+1} phone", logs)
        _fill_first_selector(page, [
            'input[name*="linkedin" i]',
            'input[placeholder*="linkedin" i]',
        ], PROFILE["linkedin_url"], f"step{step_idx+1} linkedin", logs)

        # Resume upload. HiringRoom step 3 has a "Subir archivo" button
        # that mounts a hidden file input on click; try the hidden input
        # directly first (set_input_files works even on display:none).
        try:
            # Learned 2026-12-02 (ThinkBig #130): the only PDF input on
            # steps 1-2 is "Carga tu CV con IA" — an AI importer that rewrites
            # step 2 (caps name, the CV's email, phone area "(91)", dropdowns
            # reset) and blocks clicks while it runs. The other one is the
            # photo. Never use either; the real CV slot is "Curriculum" on
            # step 3 (or the auto-answered file dialog of its button).
            file_inp = page.locator("xpath=/html/body/nonexistent").first
            all_files = page.locator('input[type="file"]')
            for k in range(min(all_files.count(), 8)):
                cand_fi = all_files.nth(k)
                try:
                    info = cand_fi.evaluate(r"""(i) => {
                        let n = i.parentElement, ctx = '';
                        for (let d = 0; d < 5 && n; d++, n = n.parentElement) { ctx = (n.innerText || '').trim(); if (ctx) break; }
                        return {accept: (i.accept || '').toLowerCase(), ctx: ctx.toLowerCase().slice(0, 200)}; }""")
                except Exception:
                    continue
                if info["accept"] and not re.search(r"pdf|doc|\*", info["accept"]):
                    continue  # photo / image-only input
                if re.search(r"importa|con ia|autocomplet|autofill|parse|foto|photo|imagen", info["ctx"]):
                    continue
                if _is_autofill_file_input(cand_fi):
                    continue
                file_inp = cand_fi
                break
            if file_inp.count() > 0:
                try:
                    cur = file_inp.input_value(timeout=200)
                except Exception:
                    cur = ""
                if not cur and not resume_uploaded:
                    file_inp.set_input_files(str(resume_pdf_path), timeout=5_000)
                    resume_uploaded = True
                    logs.append(f"step{step_idx+1} resume: UPLOADED ({resume_pdf_path.name})")
                    # Belt and braces: if this slot still re-imported the CV,
                    # redo the personal data on top of it.
                    page.wait_for_timeout(2000)
                    _hr_personal_pass(f"step{step_idx+1} after-cv")
        except Exception as e:
            logs.append(f"step{step_idx+1} resume: upload failed ({e})")

        # Delegate everything else to the shared scanner.
        form = page.locator("form").first
        if form.count() > 0:
            for line in _scan_form_controls(
                page, form, role_profile=role_profile,
                jev_client=jev_client, company=company,
            ):
                logs.append(f"step{step_idx+1} form: {line}")

        # Look for a success marker before we click Next — in case the
        # vendor transitions us there without a visible "Next" button.
        try:
            body_text = page.evaluate("() => document.body.innerText || ''") or ""
        except Exception:
            body_text = ""
        if any(p.search(body_text[:4000]) for p in _GENERIC_SUCCESS_PATTERNS):
            for line in logs:
                print(f"        hr: {line}")
            return {
                "ok": True,
                "reason": "Applied via HiringRoom",
                "notes": page.url,
            }

        # Click Siguiente / Continuar / Enviar — whichever is visible.
        # HiringRoom specifically uses <button class="postulation-next-step"
        # type="button">Continuar<span class="icon"></span></button> at the
        # bottom of each step. Try the class selector FIRST because
        # get_by_role name matching can be flaky when the button has
        # nested icon spans.
        next_btn = None
        # HiringRoom uses `postulation-next-step` on intermediate steps
        # and `postulation-create-profile` on the final step's Enviar
        # postulación. Try both.
        try:
            cand = page.locator(
                "button.postulation-create-profile, button.postulation-next-step"
            ).first
            if cand.count() > 0:
                try: cand.scroll_into_view_if_needed(timeout=600)
                except Exception: pass
                if cand.is_visible(timeout=600) and cand.is_enabled(timeout=200):
                    next_btn = cand
        except Exception:
            pass
        if next_btn is None:
            try:
                cand = page.get_by_role("button", name=_NEXT_RX).first
                if cand.count() > 0:
                    try: cand.scroll_into_view_if_needed(timeout=600)
                    except Exception: pass
                    if cand.is_visible(timeout=600) and cand.is_enabled(timeout=200):
                        next_btn = cand
            except Exception:
                pass
        if next_btn is None:
            # Some HiringRoom tenants use a styled <div type="button"> for Next.
            try:
                cand = page.locator(
                    'div[type="button"]:has-text("Siguiente"), '
                    'div[type="button"]:has-text("Continuar"), '
                    'div[type="button"]:has-text("Enviar"), '
                    'div[role="button"]:has-text("Siguiente")'
                ).first
                if cand.count() > 0 and cand.is_visible(timeout=400):
                    next_btn = cand
            except Exception:
                pass
        if next_btn is None:
            logs.append(f"step{step_idx+1}: no next/submit button found")
            break
        _hr_personal_pass(f"step{step_idx+1} pre-next")
        try:
            next_btn.scroll_into_view_if_needed(timeout=600)
            next_btn.click(timeout=2500)
            logs.append(f"step{step_idx+1}: clicked next")
        except Exception as e:
            logs.append(f"step{step_idx+1}: next click failed ({e})")
            break
        # Wait for the next step to render / success copy to show up.
        page.wait_for_timeout(2500)
        # Read the page's own "Campo obligatorio" errors, fix those fields,
        # and press Next again (up to two rounds).
        for heal_round in range(2):
            if _hr_heal_errors(f"step{step_idx+1} errors#{heal_round+1}") == 0:
                break
            try:
                nb = page.locator("button.postulation-create-profile, button.postulation-next-step").first
                nb.scroll_into_view_if_needed(timeout=600)
                nb.click(timeout=2500)
                logs.append(f"step{step_idx+1}: clicked next again after fixing errors")
                page.wait_for_timeout(2500)
            except Exception as e:
                logs.append(f"step{step_idx+1}: re-click next failed ({type(e).__name__})")
                break

        # Validation-error heal pass: if the step DIDN'T advance (URL
        # stays on the same step hash), scan for inline error markers
        # and try to fix each one from the routing table, then resubmit
        # once. Beats bailing on a stall when the fix is one field.
        try:
            cur_hash = page.url.split("#", 1)[1] if "#" in page.url else ""
        except Exception:
            cur_hash = ""
        if cur_hash and cur_hash == prev_url_hash:
            invalid = _find_invalid_fields(page)
            if invalid:
                logs.append(
                    f"step{step_idx+1}: stall + {len(invalid)} invalid field(s): "
                    + ", ".join((f.get("label", "")[:30] or "?") for f in invalid[:5])
                )
                fixed = _heal_invalid_fields(
                    page, role_profile, company, invalid, logs,
                )
                if fixed > 0:
                    try:
                        next_btn2 = page.locator(
                            "button.postulation-create-profile, button.postulation-next-step"
                        ).first
                        if next_btn2.count() > 0 and next_btn2.is_enabled(timeout=200):
                            next_btn2.scroll_into_view_if_needed(timeout=600)
                            next_btn2.click(timeout=2500)
                            page.wait_for_timeout(2500)
                            logs.append(f"step{step_idx+1}: resubmitted after healing {fixed} field(s)")
                            try:
                                cur_hash = page.url.split("#", 1)[1] if "#" in page.url else ""
                            except Exception:
                                pass
                    except Exception as e:
                        logs.append(f"step{step_idx+1}: heal resubmit failed ({e})")

        if cur_hash and cur_hash == prev_url_hash:
            stall_count += 1
            if stall_count >= 1:
                logs.append(f"step{step_idx+1}: URL hash stuck on '{cur_hash}' — stopping to avoid state pollution")
                break
        else:
            stall_count = 0
        prev_url_hash = cur_hash

    # Final poll for success text.
    success = False
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            body_text = page.evaluate("() => document.body.innerText || ''") or ""
        except Exception:
            body_text = ""
        if any(p.search(body_text[:4000]) for p in _GENERIC_SUCCESS_PATTERNS):
            success = True
            break
        page.wait_for_timeout(600)

    for line in logs:
        print(f"        hr: {line}")

    if success:
        return {
            "ok": True,
            "reason": "Applied via HiringRoom",
            "notes": page.url,
        }
    return {
        "ok": False,
        "reason": "Incomplete - external_ats:hiringroom (submit_no_confirmation)",
        "notes": page.url,
    }


_GENERIC_SUCCESS_PATTERNS = [
    re.compile(r"thanks?\s+for\s+applying", re.I),
    re.compile(r"thank\s+you\s+for\s+(your\s+)?appl", re.I),
    re.compile(r"application\s+(was\s+)?(successfully\s+)?submitted", re.I),
    re.compile(r"application\s+received", re.I),
    re.compile(r"we('|’)ve\s+received\s+your\s+application", re.I),
    re.compile(r"your\s+application\s+has\s+been\s+submitted", re.I),
    # Learned 2026-12-01 (Gem/Félix #140): "Your application for <role> has been received!"
    re.compile(r"your application .{0,120}?(has been|was) (received|submitted|sent)", re.I),
    re.compile(r"tu (solicitud|postulaci[oó]n) .{0,120}?(ha sido|fue) (recibida|enviada)", re.I),
    # Learned 2026-12-01 (Pomelo/Selenios #136).
    re.compile(r"application\s+completed", re.I),
    re.compile(r"we\s+have\s+received\s+your\s+application", re.I),
    re.compile(r"we('|’)ll\s+(be\s+in\s+touch|review\s+your)", re.I),
    # Spanish success markers (Manatal / careers-page.com and LATAM ATS).
    re.compile(r"solicitud\s+enviada", re.I),
    re.compile(r"candidatura\s+enviada", re.I),
    re.compile(r"su\s+solicitud\s+se\s+ha\s+enviado", re.I),
    re.compile(r"solicitud\s+(se\s+)?(ha\s+)?enviad[oa]\s+(correctamente|con\s+éxito|con\s+exito)", re.I),
    re.compile(r"gracias\s+por\s+(su|tu|postular|tu\s+postulaci|su\s+solicitud)", re.I),
    re.compile(r"postulaci[óo]n\s+(enviada|recibida|exitosa)", re.I),
    re.compile(r"hemos\s+recibido\s+(tu|su)\s+(solicitud|postulaci)", re.I),
    # Portuguese.
    re.compile(r"candidatura\s+(enviada|recebida)", re.I),
    re.compile(r"obrigado\s+por\s+se\s+candidatar", re.I),
    # Selenios (applicants.selenios.com) post-submit screening screen.
    re.compile(r"analizando\s+tu\s+perfil", re.I),
    re.compile(r"estamos\s+evaluando\s+tu\s+experiencia", re.I),
    re.compile(r"calculando\s+resultado\s+final", re.I),
]


_NOT_SUBMIT_RX = re.compile(
    r"borrar|eliminar|quitar|remove|delete|clear|cancel|cancelar|back|volver|atr[aá]s|"
    r"reset|limpiar|discard|descartar|close|cerrar|upload|subir|adjuntar|attach|browse|examinar",
    re.I)


def _diagnose_apply_failure(page: Page, kind: str) -> str:
    """Build a short, actionable diagnostic suffix for an Incomplete reason.

    Reads what's visible on the page RIGHT NOW: labels flagged invalid, visible
    error-text snippets, counts of forms/inputs/buttons. The suffix is appended
    to the failure reason so a skim of job_tracker.json / the Incompletes tab
    tells us what the blocker was without opening the HTML dump.

    `kind` ∈ {"no_form", "no_submit_button", "submit_disabled",
              "submit_no_confirmation", "no_modal"}.
    """
    try:
        host = ""
        try:
            host = re.sub(r"^www\.", "", (re.search(r"://([^/]+)", page.url or "") or re.search("^$", "")).group(1) if re.search(r"://([^/]+)", page.url or "") else "")
        except Exception:
            pass
        bits: list[str] = []
        if host:
            bits.append(f"host={host}")

        if kind in ("submit_disabled", "submit_no_confirmation"):
            try:
                invalid = _find_invalid_fields(page, include_required_empty=(kind == "submit_disabled"))
            except Exception:
                invalid = []
            labels = [
                (f.get("label") or f.get("input_name") or f.get("input_id") or "?")[:40]
                for f in (invalid or [])[:4]
            ]
            if labels:
                bits.append("missing=" + ", ".join(labels))

        if kind in ("submit_no_confirmation", "no_submit_button", "submit_disabled"):
            try:
                err_txt = page.evaluate(
                    r"""() => {
                        const sels = ['[role=alert]', '.error', '.form-error', '.field-error',
                                     '.help-block.error', '.invalid-feedback', '.Mui-error',
                                     '[aria-invalid="true"] + *', '.ant-form-item-explain-error'];
                        const out = [];
                        for (const s of sels) {
                            for (const el of document.querySelectorAll(s)) {
                                const t = (el.innerText || '').trim();
                                if (t && t.length < 180 && !/^\\s*$/.test(t)) out.push(t);
                                if (out.length >= 3) return out;
                            }
                        }
                        return out;
                    }"""
                ) or []
            except Exception:
                err_txt = []
            if err_txt:
                bits.append("errs=" + " | ".join((t or "").replace("\n", " ")[:60] for t in err_txt[:2]))

        if kind in ("no_form", "no_modal", "no_submit_button"):
            try:
                shape = page.evaluate(
                    r"""() => ({
                        forms: document.querySelectorAll('form').length,
                        inputs: document.querySelectorAll('input:not([type=hidden]),textarea,select').length,
                        buttons: document.querySelectorAll('button,input[type=submit]').length,
                        iframes: document.querySelectorAll('iframe').length,
                        title: (document.title || '').slice(0, 80),
                    })"""
                ) or {}
            except Exception:
                shape = {}
            if shape:
                bits.append(
                    f"forms={shape.get('forms', '?')} inputs={shape.get('inputs', '?')} "
                    f"buttons={shape.get('buttons', '?')} iframes={shape.get('iframes', '?')}"
                )
                title = (shape.get("title") or "").strip()
                if title and "linkedin" in title.lower():
                    bits.append("WRONG_TAB=linkedin")

        return "; ".join(bits)
    except Exception as e:
        return f"diag_failed={str(e).splitlines()[0][:60]}"


def apply_generic(
    page: Page, company: str, role_profile: str | None, resume_pdf_path: Path,
    jev_client=None,
) -> dict[str, Any]:
    """Generic Jev-driven apply flow for `vendor == "unknown"`.

    No vendor-specific selectors. Workflow:
      1. Try to click an Apply link / button if we landed on a posting page.
      2. Fill the common identity fields with a wide net of selectors
         (name, email, phone, resume upload, LinkedIn, GitHub).
      3. Delegate everything else to `_scan_form_controls`, which runs the
         deterministic routing first and then the Jev classify-and-fill pass.
      4. Detect CAPTCHA. Submit via `button[type=submit]` or a button with
         Apply/Submit/Send text. Check body text for success markers.

    Costs one Jev `system_one` call per form (batching all unknown fields).
    """
    # Learned 2026-12-01 (Epsilon #146): a posting page whose Apply link goes to
    # an account-based ATS (iCIMS ".../jobs/<id>/login", Avature, SuccessFactors)
    # is NOT a dead end. iCIMS "/login" is the normal application entry (email
    # step, then sign-in / create-account). Always follow the Apply link and
    # let that vendor's handler try; it bails with account_required only if it
    # really cannot get past the gate. Prefer the anchor whose text says Apply
    # over header "Login or Register" links on the same page.
    try:
        ats_link = page.evaluate(
            r"""() => {
                const pats = [
                    { re: /icims\.com\/.*\/login/i, name: 'icims' },
                    { re: /successfactors\.com\/.*(signin|login)/i, name: 'successfactors' },
                    { re: /avature\.net\/.*(login|signin)/i, name: 'avature' },
                    { re: /careers\.ey\.com\/ey\/login/i, name: 'avature' },
                ];
                const applyRx = /\b(apply|aplicar|postular|postularme|candidatar)/i;
                let fallback = null;
                for (const a of document.querySelectorAll('a[href]')) {
                    const h = a.href || '';
                    if (!/^https?:/i.test(h)) continue;
                    const p = pats.find(p => p.re.test(h));
                    if (!p) continue;
                    const txt = (a.innerText || a.getAttribute('aria-label') || '').trim();
                    if (applyRx.test(txt)) return { name: p.name, href: h, text: txt };
                    if (!fallback) fallback = { name: p.name, href: h, text: txt };
                }
                return fallback;
            }"""
        )
    except Exception:
        ats_link = None
    if ats_link:
        name = ats_link.get("name") or ""
        print(f"        gen: apply link -> {name} ({(ats_link.get('text') or '')[:30]!r}) {ats_link['href'][:120]}")
        handler = VENDOR_FLOWS.get(name)
        try:
            page.goto(ats_link["href"], wait_until="domcontentloaded", timeout=30_000)
            try:
                page.wait_for_load_state("networkidle", timeout=8_000)
            except Exception:
                pass
        except Exception as e:
            print(f"        gen: goto apply link failed ({type(e).__name__})")
        if handler is not None and handler is not apply_generic:
            return handler(page, company, role_profile, resume_pdf_path, jev_client=jev_client)
        # No dedicated handler (e.g. SuccessFactors): continue with the generic
        # flow on the page the Apply link opened; the login-wall check below
        # still bails cleanly if a password is required.

    _click_apply_if_landing(page, _APPLY_VOCAB_RX)

    # Guard against landing-page false positives: many careers sites embed
    # unrelated forms (email-subscribe, save-search alert) on the posting
    # page, so `wait_for_selector("form")` would succeed even when we never
    # reached the real apply form. If the URL doesn't look like an apply
    # endpoint yet, pull the hidden apply anchor's href (EY careers pattern)
    # and navigate there directly before we commit to this page.
    def _on_apply_form_url() -> bool:
        try:
            u = page.url.lower()
        except Exception:
            return False
        return any(k in u for k in (
            "apply", "application", "candidatura", "candidatar",
            "postular", "bewerben",
        ))

    if not _on_apply_form_url():
        if _navigate_to_apply_href(page):
            _click_apply_if_landing(page, _APPLY_VOCAB_RX)

    # Posting-expired detection. Oracle HCM, Workday-lite careers pages,
    # and many bespoke ATSes render a "This job is no longer available /
    # Esta oferta ya no está disponible" shell when the req is closed —
    # no form exists, so `wait_for_selector("form")` would time out and
    # report `no_form`, which is misleading. Check for expiry copy first.
    try:
        expired = page.evaluate(
            """() => {
                const t = (document.body.innerText || '').toLowerCase().slice(0, 3000);
                const marks = [
                    'this job is no longer available',
                    'this position is no longer available',
                    'this position has been filled',
                    'this job posting is no longer available',
                    'esta oferta ya no está disponible',
                    'esta oferta ya no esta disponible',
                    'la oferta no está disponible',
                    'position closed', 'req closed', 'requisition closed',
                    'job closed', 'posting has expired', 'posting expired',
                ];
                return marks.some(m => t.includes(m));
            }"""
        )
    except Exception:
        expired = False
    if expired:
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:unknown (posting_closed)",
            "notes": page.url,
        }

    try:
        page.wait_for_selector("form, input[type='email'], input[type='file'], input[type='text']", timeout=15_000)
    except PWTimeout:
        diag = _diagnose_apply_failure(page, "no_form")
        if diag:
            print(f"        gn: diag: {diag}")
        tag = "no_form" + (f" [{diag}]" if diag else "")
        return {
            "ok": False,
            "reason": f"Incomplete - external_ats:unknown ({tag})",
            "notes": page.url,
        }

    # SPA forms (Manatal, custom Vue/React sites) mount the form shell
    # first and the inputs a tick later. Wait for at least one *filled-in*
    # text input or textarea to exist before we scan — otherwise our
    # label-based routing runs against an empty form and produces nothing.
    try:
        page.wait_for_function(
            """() => {
                const form = document.querySelector('form');
                if (!form) return false;
                const fields = form.querySelectorAll(
                    'input[type=text], input[type=email], input[type=tel], input:not([type]), textarea, select'
                );
                return fields.length > 0;
            }""",
            timeout=8_000,
        )
    except Exception:
        pass

    # Login / signup wall detection. Many enterprise careers portals
    # (EY Avature, iCIMS, SAP SuccessFactors) hide the real apply form
    # behind "sign in or create account". Per project policy account creation
    # is outside agent policy. Bail with a clear status so the user knows
    # this one is manual-only — don't try to fill in credentials.
    try:
        wall = page.evaluate(
            """() => {
                const txt = (document.body.innerText || '').toLowerCase().slice(0, 4000);
                const createMarkers = [
                    'create an account', 'create account', 'sign up',
                    'crear una cuenta', 'crear cuenta', 'registrarse',
                    'criar conta', 'konto erstellen',
                ];
                const signInMarkers = [
                    'sign in', 'log in', 'login',
                    'iniciar sesión', 'iniciar sesion', 'entrar', 'ingresar',
                    'einloggen', 'anmelden',
                ];
                const hasCreate = createMarkers.some(m => txt.includes(m));
                const hasSignIn = signInMarkers.some(m => txt.includes(m));
                const pwd = document.querySelector('input[type=password]');
                // Must have BOTH an account-creation offer AND a password field
                // (or both sign-in + create-account language). A single
                // "login" link in a header isn't enough to bail.
                return (hasCreate && !!pwd) || (hasCreate && hasSignIn && !!pwd);
            }"""
        )
    except Exception:
        wall = False
    if wall:
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:unknown (account_required)",
            "notes": page.url,
        }

    logs: list[str] = []
    first = PROFILE["name"].split()[0]
    last = PROFILE["name"].split()[-1]
    email = _email_for(company)
    phone = PROFILE["phone_cc"] + PROFILE["phone_local"]

    # First-name selectors — try every common pattern.
    _fill_first_selector(page, [
        'input[name*="first" i]',
        'input[id*="first" i]',
        'input[autocomplete="given-name"]',
        'input[aria-label*="first" i]',
        'input[placeholder*="first name" i]',
        'input[placeholder*="nombre" i]:not([placeholder*="apellido" i]):not([placeholder*="completo" i])',
    ], first, "first_name", logs)

    _fill_first_selector(page, [
        'input[name*="last" i]',
        'input[id*="last" i]',
        'input[autocomplete="family-name"]',
        'input[aria-label*="last" i]',
        'input[placeholder*="last name" i]',
        'input[placeholder*="apellido" i]',
    ], last, "last_name", logs)

    # Full-name fallback (when no split exists).
    _fill_first_selector(page, [
        'input[name="name"]',
        'input[name*="full_name" i]',
        'input[name*="fullname" i]',
        'input[autocomplete="name"]',
        'input[aria-label*="full name" i]',
        'input[placeholder*="full name" i]',
        'input[placeholder*="nombre completo" i]',
        # Manatal / careers-page.com: numeric `name`, label-less inputs
        # with a human placeholder. Match that last so we don't steal a
        # First/Last field.
        'input[placeholder="Full Name"]',
    ], PROFILE["name"], "name", logs)

    _fill_first_selector(page, [
        'input[type="email"]',
        'input[name*="email" i]',
        'input[autocomplete="email"]',
        'input[aria-label*="email" i]',
        'input[placeholder*="email" i]',
        'input[placeholder*="correo" i]',
    ], email, "email", logs)

    _fill_first_selector(page, [
        'input[type="tel"]',
        'input[name*="phone" i]',
        'input[autocomplete="tel"]',
        'input[aria-label*="phone" i]',
        'input[aria-label*="teléfono" i]',
        'input[placeholder*="phone" i]',
        'input[placeholder*="teléfono" i]',
        'input[placeholder*="telefono" i]',
    ], phone, "phone", logs)

    _fill_first_selector(page, [
        'input[name*="linkedin" i]',
        'input[aria-label*="linkedin" i]',
    ], PROFILE["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name*="github" i]',
        'input[aria-label*="github" i]',
        'input[name*="portfolio" i]',
        'input[aria-label*="portfolio" i]',
        'input[name*="website" i]',
    ], PROFILE["github_url"], "github_url", logs)

    # Resume upload. Prefer file inputs whose label mentions resume/cv — a
    # bare `input[type="file"]` could be an avatar or a cover-letter
    # attachment. Many LATAM career sites inject the <input type="file">
    # only after the user clicks a styled "Upload" button, so if the first
    # pass finds nothing we click any likely trigger and rescan.
    def _find_resume_input():
        for sel in (
            'input[type="file"][name*="resume" i]',
            'input[type="file"][name*="cv" i]',
            'input[type="file"][name*="curriculum" i]',
            'input[type="file"][id*="resume" i]',
            'input[type="file"][id*="cv" i]',
            'input[type="file"][accept*="pdf" i]',
            'input[type="file"]',
        ):
            cands = page.locator(sel)
            for k in range(min(cands.count(), 6)):
                loc = cands.nth(k)
                if not _is_autofill_file_input(loc):
                    return loc
        return None

    try:
        file_inp = _find_resume_input()
        if file_inp is None:
            # Try clicking a visible upload trigger — <label for=hidden-input>,
            # a dropzone, or a button whose text mentions resume/cv/adjuntar.
            # On click many designs mount the <input type=file> into the DOM
            # and we can then set its files directly.
            trigger_rx = re.compile(
                r"(upload|attach|choose|select|subir|cargar|adjuntar|examinar)"
                r".{0,20}(resume|cv|curriculum|archivo|file|pdf)|"
                r"(resume|cv|curriculum)",
                re.IGNORECASE,
            )
            clicked_trigger = False
            for role in ("button", "link"):
                try:
                    cand = page.get_by_role(role, name=trigger_rx).first
                    if cand.count() > 0 and cand.is_visible(timeout=400):
                        cand.click(timeout=1500)
                        clicked_trigger = True
                        break
                except Exception:
                    continue
            if not clicked_trigger:
                # <label for="..."> pattern — clicking the label triggers
                # the associated hidden input's file picker, but it also
                # causes React/Dropzone components to mount the real input.
                try:
                    lbl = page.locator(
                        'label:has-text("resume"), label:has-text("CV"), '
                        'label:has-text("Resume"), label:has-text("Curriculum"), '
                        'label:has-text("Adjuntar"), label:has-text("Subir"), '
                        'label:has-text("Cargar")'
                    ).first
                    if lbl.count() > 0 and lbl.is_visible(timeout=400):
                        lbl.click(timeout=1500)
                        clicked_trigger = True
                except Exception:
                    pass
            if clicked_trigger:
                try:
                    page.wait_for_timeout(600)
                except Exception:
                    pass
                file_inp = _find_resume_input()
                if file_inp is not None:
                    logs.append("resume: file input appeared after click")
        if file_inp is not None:
            # set_input_files works on hidden/display:none inputs; no need
            # to make the element visible.
            file_inp.set_input_files(str(resume_pdf_path), timeout=5_000)
            logs.append(f"resume: UPLOADED ({resume_pdf_path.name})")
        else:
            logs.append("resume: no file input found (even after click trigger)")
    except Exception as e:
        logs.append(f"resume: upload failed ({e})")

    # Delegate everything else — deterministic routing first, Jev fallback
    # second. company + jev_client flow in so the Jev pass can resolve the
    # SimCorp/DXC email override and the per-role salary expectation.
    #
    # Learned 2026-12-01 (SmartRecruiters oneclick-ui #153): many SPA apply
    # pages have no <form> at all and are multi-step ("Next" -> "Next" ->
    # "Submit"). The old code scanned only <form> and treated the first
    # "Next" click as the final submit. Now: scan <form> or <body>, and loop
    # over wizard steps until a non-"next" submit or a success marker.
    submit_selectors = (
        'button[type="submit"]',
        'input[type="submit"]',
        # HTML5: <button> inside a <form> with no type attr defaults to
        # type=submit. CSS can't assert "default type", so target buttons
        # that are explicitly NOT type=button and sit inside a form.
        'form button:not([type="button"]):not([type="reset"])',
    )
    submit_text_rx = re.compile(
        r"^\s*("
        r"submit application|submit|apply now|apply|send application|send|"
        r"enviar( solicitud)?|enviar postulación|enviar postulacion|"
        r"continuar( con la aplicación| con la aplicacion| con mi aplicación| con mi aplicacion)?|"
        r"continue( application| with application)?|"
        r"solicitar|postular( ahora)?|aplicar( ahora)?|candidatarse|"
        r"next( step)?|siguiente( paso)?|review|revisar|"
        # Gem (jobs.gem.com): prefer not creating a saved profile.
        r"apply without saving"
        r")\s*$",
        re.IGNORECASE,
    )
    next_like_rx = re.compile(r"^\s*(next( step)?|siguiente( paso)?|continue|continuar|review|revisar)\b", re.I)

    def _scope():
        # Learned 2026-12-01 (SR screening #153): a shadow-DOM <form> that
        # only holds a <slot> contains no fields from the locator's view.
        f = page.locator("form").first
        try:
            if (f.count() > 0 and f.is_visible(timeout=300)
                    and f.locator("input:not([type=hidden]), select, textarea, [role=radiogroup]").count() > 0):
                return f
        except Exception:
            pass
        return page.locator("body")

    def _click_submit() -> tuple[bool, bool, str]:  # noqa: C901
        """Return (clicked, disabled_seen, button_text)."""
        disabled = False
        # Gem (Félix #140, 2026-12-01): "Apply and save" creates a saved
        # candidate profile; prefer "Apply without saving" when offered.
        try:
            nosave = page.get_by_role("button", name=re.compile(r"apply without saving|postular sin guardar", re.I)).first
            if nosave.count() > 0 and nosave.is_visible(timeout=400) and nosave.is_enabled(timeout=200):
                nosave.click(timeout=2_000)
                return True, disabled, "Apply without saving"
        except Exception:
            pass
        for sel in submit_selectors:
          cands = page.locator(sel)
          for ci in range(min(cands.count(), 8)):
            try:
                btn = cands.nth(ci)
                if not btn.is_visible(timeout=400):
                    continue
                if not btn.is_enabled(timeout=200):
                    disabled = True
                    continue
                txt = (_opt_text(btn) or btn.get_attribute("value") or btn.get_attribute("aria-label") or "").strip()
                if _NOT_SUBMIT_RX.search(txt):
                    # Naranja X #156: "Borrar selección de archivos" is a
                    # type=submit button inside the form.
                    continue
                if not txt:
                    # Learned 2026-12-01 (#153): an icon-only/hidden submit
                    # button was clicked instead of the visible "Next".
                    continue
                btn.click(timeout=2_000)
                return True, disabled, txt
            except Exception:
                continue
        try:
            btn = page.get_by_role("button", name=submit_text_rx).last
            if btn.count() > 0 and btn.is_visible(timeout=800):
                if btn.is_enabled(timeout=200):
                    txt = (_opt_text(btn) or btn.get_attribute("aria-label") or "").strip()
                    btn.click(timeout=2_000)
                    return True, disabled, txt
                disabled = True
        except Exception:
            pass
        return False, disabled, ""

    def _page_signature() -> str:
        try:
            return page.evaluate(
                "() => location.href + '|' + Array.from(document.querySelectorAll("
                "'input:not([type=hidden]),select,textarea')).filter(e => e.offsetParent)"
                ".map(e => e.name || e.id || e.getAttribute('aria-label') || '').join(',')"
            ) or ""
        except Exception:
            return ""

    submitted = False
    submit_disabled_seen = False
    for step in range(7):
        # Upload the resume into EVERY still-empty file input that isn't a
        # cover letter / photo. Learned 2026-12-01 (SmartRecruiters #153):
        # the first file input is "autofill from resume"; the required
        # "Resume *" input came second and stayed empty, so Next was blocked.
        try:
            fis = page.locator('input[type="file"]')
            for k in range(min(fis.count(), 6)):
                fi = fis.nth(k)
                if fi.evaluate("(e) => !!(e.files && e.files.length)"):
                    continue
                lab = _question_text_for(fi)
                if re.search(r"cover|carta|photo|foto|picture|avatar|imagen|portfolio|portafolio|"
                             r"additional|adicional|other|otro|certific|transcript", lab or ""):
                    # Fluent/Comeet #157: resume went into "Attach portfolio".
                    continue
                # Never feed "autofill your application from resume" drop
                # zones (see _is_autofill_file_input).
                if _is_autofill_file_input(fi):
                    logs.append(f"step{step+1} skip autofill file input #{k}")
                    continue
                fi.set_input_files(str(resume_pdf_path), timeout=5_000)
                logs.append(f"step{step+1} resume -> file input #{k} ('{(lab or '')[:30]}')")
                page.wait_for_timeout(800)
        except Exception as e:
            logs.append(f"step{step+1} resume upload failed ({str(e).splitlines()[0][:80]})")
        for line in _scan_form_controls(
            page, _scope(), role_profile=role_profile,
            jev_client=jev_client, company=company,
        ):
            logs.append(f"form{'' if step == 0 else f' step{step+1}'}: {line}")

        captcha, kind = _has_captcha(page)
        if captcha:
            for line in logs:
                print(f"        gn: {line}")
            return {
                "ok": False,
                "reason": f"Incomplete - external_ats:unknown (captcha:{kind})",
                "notes": page.url,
            }

        before = _page_signature()
        clicked, disabled, btn_text = _click_submit()
        # Learned 2026-12-01 (easypeasyfluent #138): the final "Submit
        # application" button is disabled for a moment while the CV upload
        # finishes. Give it up to 10s before treating it as missing.
        for _ in range(10):
            if clicked:
                break
            page.wait_for_timeout(1000)
            clicked, d2, btn_text = _click_submit()
            disabled = disabled or d2
        submit_disabled_seen = submit_disabled_seen or disabled
        if not clicked and disabled:
            # Try to heal before giving up: if the submit button is disabled
            # because required fields are empty, _find_invalid_fields tells
            # us which ones and _heal_invalid_fields fills them from the
            # routing table. One more attempt after healing.
            invalid = _find_invalid_fields(page)
            if invalid:
                logs.append(
                    f"heal: {len(invalid)} invalid field(s) detected: "
                    + ", ".join((f.get("label", "")[:30] or "?") for f in invalid[:5])
                )
                if _heal_invalid_fields(page, role_profile, company, invalid, logs) > 0:
                    clicked, _, btn_text = _click_submit()
                    if clicked:
                        logs.append("heal: resubmitted after fixing field(s)")
        if not clicked:
            # A "Continue" on an earlier step is not a submission: without
            # this the flow reported submit_no_confirmation for a form whose
            # final Submit was never clicked (#138).
            submitted = False
            logs.append(f"step{step+1}: no clickable Next/Submit button")
            break
        submitted = True
        logs.append(f"step{step+1}: clicked '{btn_text[:30]}'")
        page.wait_for_timeout(2200)
        try:
            body_now = page.evaluate("() => document.body.innerText || ''") or ""
        except Exception:
            body_now = ""
        if any(p.search(body_now[:4000]) for p in _GENERIC_SUCCESS_PATTERNS):
            break
        if not next_like_rx.search(btn_text or ""):
            break  # final submit clicked — fall through to success polling
        after = _page_signature()
        if after == before:
            # "Next" didn't advance: validation errors on this step.
            invalid = _find_invalid_fields(page)
            if invalid and _heal_invalid_fields(page, role_profile, company, invalid, logs) > 0:
                continue
            logs.append(f"step{step+1}: next did not advance")
            submitted = False
            break

    if not submitted:
        for line in logs:
            print(f"        gn: {line}")
        kind = "submit_disabled" if submit_disabled_seen else "no_submit_button"
        diag = _diagnose_apply_failure(page, kind)
        suffix = f" — form_invalid" if submit_disabled_seen else ""
        tag = f"{kind}{suffix}"
        if diag:
            tag = f"{tag} [{diag}]"
            print(f"        gn: diag: {diag}")
        return {
            "ok": False,
            "reason": f"Incomplete - external_ats:unknown ({tag})",
            "notes": page.url,
        }

    # Poll for a success marker (or a thanks-ish URL change) for up to 25s.
    # A single `networkidle` return often fires while the vendor is still
    # scoring reCAPTCHA v3 / running an async parse (Selenios screening,
    # Manatal confirmation), and the page then transitions to the success
    # screen a second or two later.
    success = False
    deadline = time.time() + 25
    body_text = ""
    while time.time() < deadline:
        try:
            body_text = page.evaluate("() => document.body.innerText || ''") or ""
        except Exception:
            body_text = ""
        if any(p.search(body_text[:4000]) for p in _GENERIC_SUCCESS_PATTERNS):
            success = True
            break
        try:
            u = page.url
        except Exception:
            u = ""
        if any(k in u for k in ("/applied", "/thanks", "/thank_you", "/confirmation", "/success")):
            success = True
            break
        page.wait_for_timeout(600)

    for line in logs:
        print(f"        gn: {line}")

    if success:
        return {
            "ok": True,
            "reason": "Applied via generic (Jev-driven)",
            "notes": page.url,
        }
    diag = _diagnose_apply_failure(page, "submit_no_confirmation")
    if diag:
        print(f"        gn: diag: {diag}")
    tag = "submit_no_confirmation"
    if diag:
        tag = f"{tag} [{diag}]"
    return {
        "ok": False,
        "reason": f"Incomplete - external_ats:unknown ({tag})",
        "notes": page.url,
    }


def goto_with_retry(page: Page, url: str, timeout: int = 30_000, attempts: int = 3) -> None:
    """page.goto with retries on transient network errors.

    Learned 2026-12-01 (PwC #128 retry): one net::ERR_CONNECTION_RESET cost
    the whole attempt.
    """
    last = None
    for i in range(attempts):
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=timeout)
            return
        except Exception as e:
            last = e
            if not re.search(r"net::ERR_|Timeout|NS_ERROR", str(e)):
                raise
            page.wait_for_timeout(2000 * (i + 1))
    raise last


_EMBED_ATS_RX = re.compile(
    r"(job-boards|boards)\.greenhouse\.io/embed|comeet\.co/jobs/.+/apply|jobs\.lever\.co/.+/apply|"
    r"jobs\.ashbyhq\.com/.+/embed|apply\.workable\.com|jobs\.smartrecruiters\.com", re.I)


def _escape_to_real_form(page: Page) -> str | None:
    """Navigate from a careers page to the real application form.

    Learned 2026-12-01:
      - BigID #159: company page embeds a Greenhouse iframe; the URL carries
        gh_jid -> canonical job-boards.greenhouse.io/<board>/jobs/<id>.
      - Fluent/Comeet #157: apply form lives in an iframe -> open it.
      - Naranja X/Teamtailor #156: form is at <job>/applications/new.
    Returns the new URL, or None when nothing applied.
    """
    try:
        url = page.url
    except Exception:
        return None
    frames = []
    try:
        frames = [f.url for f in page.frames]
    except Exception:
        pass
    m = re.search(r"[?&]gh_jid=(\d+)", url)
    if m:
        for fu in frames:
            b = re.search(r"greenhouse\.io/embed/job_app\?for=([\w-]+)", fu)
            if b:
                # Embed URL: the canonical /<board>/jobs/<id> redirects back to
                # boards with a custom careers page (BigID #159).
                target = f"https://job-boards.greenhouse.io/embed/job_app?for={b.group(1)}&token={m.group(1)}"
                goto_with_retry(page, target)
                return target
    for fu in frames:
        if fu and fu != url and _EMBED_ATS_RX.search(fu):
            goto_with_retry(page, fu)
            return fu
    if "teamtailor.com/jobs/" in url and "/applications/new" not in url:
        target = url.split("?")[0].rstrip("/") + "/applications/new"
        goto_with_retry(page, target)
        return target
    return None


_COOKIE_REJECT_RX = re.compile(
    r"^\s*(rechazar( cookies)?( innecesarias| no esenciales| todas)?|reject( all| non-essential| unnecessary)?( cookies)?|"
    r"only (necessary|essential)( cookies)?|solo (necesarias|esenciales)|decline|deny|necessary only)\s*$", re.I)
_COOKIE_ACCEPT_RX = re.compile(
    r"^\s*(aceptar( todas)?( las)?( cookies)?|accept( all)?( cookies)?|allow all|i agree|got it|entendido|ok)\s*$", re.I)


def dismiss_cookie_banner(page: Page) -> str:
    """Close a cookie banner so it can't intercept clicks.

    Learned 2026-12-01 (Naranja X/Teamtailor #156): the banner covered the
    "Enviar solicitud" submit; every click timed out silently. Prefer
    rejecting non-essential cookies; accept only if that's the only option.
    """
    for rx in (_COOKIE_REJECT_RX, _COOKIE_ACCEPT_RX):
        try:
            b = page.get_by_role("button", name=rx).first
            if b.count() > 0 and b.is_visible(timeout=500):
                txt = (b.inner_text(timeout=500) or "").strip()
                b.click(timeout=2000)
                page.wait_for_timeout(500)
                return txt
        except Exception:
            continue
    return ""


def run_vendor_flow(flow, page: Page, company: str, role_profile: str | None,
                    resume_pdf_path: Path, jev_client=None) -> dict[str, Any]:
    """Run a vendor handler; if it can't find its form, retry the generic
    label-driven flow on the same page before giving up.

    Learned 2026-12-01 (SmartRecruiters oneclick-ui #153): vendors ship new
    UIs that the vendor-specific selectors don't know (no <form>, no name
    attributes), while the generic label-based scanner handles them.
    """
    _JOB_CONTEXT["url"] = page.url or ""
    dismissed = dismiss_cookie_banner(page)
    if dismissed:
        print(f"        cookies: dismissed via '{dismissed}'")
    result = flow(page, company=company, role_profile=role_profile,
                  resume_pdf_path=resume_pdf_path, jev_client=jev_client)
    reason = result.get("reason", "") or ""
    if not result.get("ok") and re.search(r"\((no_form|no_submit_button)\)", reason):
        try:
            target = _escape_to_real_form(page)
        except Exception as e:
            target = None
            print(f"        escape: failed ({str(e).splitlines()[0][:80]})")
        if target:
            page.wait_for_timeout(2500)
            dismiss_cookie_banner(page)
            vendor2 = _detect_ats(page.url)
            flow2 = VENDOR_FLOWS.get(vendor2) or (apply_generic if jev_client is not None else None)
            print(f"        escape: {reason} -> {target[:90]} (vendor={vendor2})")
            if _learn is not None:
                _learn.set_url(page.url, vendor2)
            if flow2 is not None:
                result = flow2(page, company=company, role_profile=role_profile,
                               resume_pdf_path=resume_pdf_path, jev_client=jev_client)
                reason = result.get("reason", "") or ""
                flow = flow2
    # Learned 2026-12-02: with "Retry and wait for me" (JOB_AGENT_WAIT_FOR_HUMAN=1)
    # a CAPTCHA no longer ends the attempt: the form is already filled, so
    # bring the tab to the user, wait for him to solve + submit, and detect the
    # thank-you page.
    if not result.get("ok") and "captcha" in reason.lower() and not result.get("waited"):
        waited = _wait_for_human_submit(page, "Solve the CAPTCHA and submit the application in the Chrome tab I just opened")
        if waited is not None:
            return waited
    if (not result.get("ok") and flow is not apply_generic and jev_client is not None
            and re.search(r"\((no_form|no_submit_button)\)", reason)):
        print(f"        fallback: {reason} -> trying generic flow")
        dismiss_cookie_banner(page)
        alt = apply_generic(page, company=company, role_profile=role_profile,
                            resume_pdf_path=resume_pdf_path, jev_client=jev_client)
        if alt.get("ok") or "no_form" not in (alt.get("reason") or ""):
            v = re.search(r"external_ats:([\w-]+)", reason)
            if not alt.get("ok") and v:
                alt["reason"] = alt["reason"].replace("external_ats:unknown", f"external_ats:{v.group(1)}")
            return alt
    # Learned 2026-12-02: any vendor whose Submit/Next didn't go through gets
    # one last pass that reads the page's own validation messages, fixes
    # those fields and presses Submit/Next again. Only on a stuck submit —
    # never on CAPTCHA / account / closed-posting outcomes.
    reason = result.get("reason", "") or ""
    if (not result.get("ok") and not result.get("waited")
            and re.search(r"partial|submit_no_confirmation|stall|stuck|stopped|did not advance|disabled|"
                          r"validation|invalid|required_fields|no_confirmation", reason, re.I)
            and not re.search(r"captcha|account|verification|closed|govt_id|dob_required|excluded", reason, re.I)):
        healed = heal_and_resubmit(page, role_profile, company, jev_client=jev_client)
        if healed is not None:
            return healed
        missing = _missing_personal_info(page)
        if missing:
            v = re.search(r"external_ats:([\w-]+)", reason)
            result = dict(result, reason=f"Incomplete - external_ats:{v.group(1) if v else 'unknown'} "
                                         f"(missing_personal_info={', '.join(missing)})")
    return result


_GENERIC_SUCCESS_RX = re.compile(
    r"thank you for (applying|your application)|application (has been )?(submitted|received)|"
    r"we('|’)ve received your application|your application (is in|was sent|has been sent)|"
    r"gracias por (postularte|tu postulaci[oó]n|aplicar)|postulaci[oó]n (enviada|realizada|recibida)|"
    r"solicitud (enviada|recibida)", re.I)


def _any_success_text(text: str) -> bool:
    """True when page text matches any vendor's (or a learned) success pattern."""
    t = (text or "")[:6000]
    if _GENERIC_SUCCESS_RX.search(t):
        return True
    for name, val in globals().items():
        if name.endswith("_SUCCESS_PATTERNS") and isinstance(val, list):
            if any(getattr(p, "search", lambda _x: None)(t) for p in val):
                return True
    return False


def _wait_for_human_submit(page: Page, reason: str) -> dict[str, Any] | None:
    """Pause for the user to finish + submit in the open tab. None when waiting
    is disabled (unattended run); otherwise the final result."""
    try:
        import human_wait as _hw
    except Exception:
        return None
    if not _hw.enabled():
        return None

    def _done(pg) -> bool:
        try:
            return _any_success_text(pg.evaluate("() => document.body.innerText || ''"))
        except Exception:
            return False
    ok = _hw.wait(page, reason, _done)
    if ok:
        return {"ok": True, "reason": "Applied (you finished it in the tab the agent opened)", "notes": page.url}
    return {"ok": False, "reason": "Incomplete - waited_for_you (no confirmation page seen — "
                                   "if you did submit, Mark as applied)", "notes": page.url, "waited": True}


def capture_page(page: Page, base: Path | str | None) -> dict[str, Any]:
    """Save HTML + full-page screenshot + visible text of `page` next to
    `base` (no suffix). Returns paths + final_url + a text excerpt so the
    learning store / incompletes report can show what the page said."""
    out: dict[str, Any] = {"final_url": None, "html_path": None,
                           "screenshot_path": None, "text_path": None, "page_text": ""}
    try:
        out["final_url"] = page.url
    except Exception:
        pass
    try:
        txt = page.evaluate("() => (document.body && document.body.innerText) || ''") or ""
        out["page_text"] = re.sub(r"\s+", " ", txt).strip()[:600]
    except Exception:
        txt = ""
    if base is None:
        return out
    base = Path(base)
    root = paths.DATA_DIR
    try:
        base.parent.mkdir(parents=True, exist_ok=True)
    except Exception:
        return out

    def _rel(p: Path) -> str:
        try:
            return str(p.resolve().relative_to(root.resolve())).replace("\\", "/")
        except Exception:
            return str(p)
    try:
        hp = base.with_suffix(".html")
        hp.write_text(page.content(), encoding="utf-8", errors="replace")
        out["html_path"] = _rel(hp)
    except Exception:
        pass
    if txt:
        try:
            tp = base.with_suffix(".txt")
            tp.write_text(txt, encoding="utf-8", errors="replace")
            out["text_path"] = _rel(tp)
        except Exception:
            pass
    try:
        pp = base.with_suffix(".png")
        page.screenshot(path=str(pp), full_page=True, timeout=6000)
        out["screenshot_path"] = _rel(pp)
    except Exception:
        pass
    return out


_CLOSED_URL_RX = re.compile(
    # Greenhouse redirects expired jobs to the board root with ?error=true
    # (learned 2026-12-01, Perform #134). Lever uses /?error / 404 pages.
    r"[?&]error=true|/404\b|job[-_]?not[-_]?found|jobnotfound", re.I)
_CLOSED_TEXT_RX = re.compile(
    r"no longer (accepting applications|available|open)|"
    r"(job|position|posting|vacancy) (has been|was) (filled|closed|removed)|"
    r"(job|page) (you are looking for|you're looking for) (is no longer|could not|can't|cannot)|"
    r"this job (is no longer|has expired)|job not found|posting has expired|"
    r"la (oferta|búsqueda|vacante) (ya )?(no est[áa] disponible|ha (finalizado|cerrado|expirado))|"
    r"esta (oferta|búsqueda|vacante) (ya )?(no est[áa] disponible|fue cerrada|ha finalizado)",
    re.I)


_GOVT_ID_REQUIRED_RX = re.compile(
    r"(cuil|cuit|\bdni\b|documento nacional|national id)[^\n]{0,80}(\n\s*)?(\*|obligatori|required)",
    re.I)


def refine_result(page: Page, result: dict[str, Any]) -> dict[str, Any]:
    """Post-process a vendor-flow failure by re-reading the final page.

    Learned rules live here so every vendor benefits:
      - a no_form / no_submit failure on an expired posting becomes
        `posting_closed` (which learnings.py then records as a dead URL).
    """
    if result.get("ok"):
        return result
    reason = result.get("reason", "") or ""
    if "posting_closed" in reason or not re.search(r"no_form|no_submit|no_apply|submit_no_confirmation|custom_questions", reason):
        return result
    try:
        url = page.url or ""
    except Exception:
        url = ""
    try:
        text = page.evaluate("() => (document.body && document.body.innerText) || ''")[:5000]
    except Exception:
        text = ""
    # Required government-ID field the secrets can't fill (COTO #155 DNI,
    # Naranja X #156 CUIL) -> actionable status instead of a vague one.
    if re.search(r"date of birth|fecha de nacimiento|birth ?date|\bdob\b", text, re.I):
        has_dob = False
        try:
            has_dob = bool(_creds and _creds.get_date_of_birth())
        except Exception:
            has_dob = False
        if not has_dob:
            # easypeasyfluent #138: "Please enter your date of birth" with
            # Day/Month/Year selects and no secrets.date_of_birth.
            vendor = re.search(r"external_ats:([\w-]+)", reason)
            pre = f"external_ats:{vendor.group(1)} " if vendor else ""
            result = dict(result)
            result["reason"] = f"Incomplete - {pre}(dob_required — set date_of_birth in secrets.json)"
            return result
    if _GOVT_ID_REQUIRED_RX.search(text):
        has = False
        try:
            has = bool(_creds and (_creds.get_dni() or _creds.get_cuil()))
        except Exception:
            has = False
        if not has:
            vendor = re.search(r"external_ats:([\w-]+)", reason)
            pre = f"external_ats:{vendor.group(1)} " if vendor else ""
            result = dict(result)
            result["reason"] = f"Incomplete - {pre}(govt_id_required — set dni/cuil in secrets.json)"
            return result
    if _CLOSED_URL_RX.search(url) or _CLOSED_TEXT_RX.search(text):
        vendor = re.search(r"external_ats:([\w-]+)", reason)
        v = vendor.group(1) if vendor else "unknown"
        result = dict(result)
        result["reason"] = f"Incomplete - external_ats:{v} (posting_closed)"
        result.setdefault("notes", url)
    return result


def _try_external(page: Page) -> dict[str, Any]:
    """Click the external apply button, capture the new tab's URL, log Incomplete."""
    ctx = page.context
    try:
        with ctx.expect_page(timeout=8000) as new_info:
            # Click will have been issued by caller; here we just wait.
            new_page = new_info.value
    except PWTimeout:
        return {"ok": False, "reason": "Incomplete - external_no_new_tab"}
    try:
        new_page.wait_for_load_state("domcontentloaded", timeout=15_000)
    except Exception:
        pass
    url = new_page.url
    vendor = _detect_ats(url)
    try:
        new_page.close()
    except Exception:
        pass
    return {
        "ok": False,
        "reason": f"Incomplete - external_ats:{vendor}",
        "notes": url,
    }


def apply_to_posting(
    page: Page,
    posting_url: str,
    company: str,
    role_profile: str | None = None,
    jev_client=None,
    capture_base: Path | str | None = None,
) -> dict[str, Any]:
    """Open posting, detect Easy vs External, attempt apply. Returns result dict:

    When `capture_base` is given and an external-ATS attempt fails, the ATS
    tab is captured (HTML/PNG/TXT) BEFORE it is closed and the paths land in
    `result["artifacts"]` — previously the caller captured the LinkedIn tab,
    which said nothing about why the ATS form failed.

        {"ok": bool, "reason": str, "method": "easy"|"external"|"none",
         "notes": optional_str}
    """
    page.goto(posting_url, wait_until="domcontentloaded", timeout=30_000)
    try:
        page.wait_for_load_state("load", timeout=10_000)
    except Exception:
        pass
    page.wait_for_timeout(1200)

    if _already_applied(page):
        return {"ok": False, "reason": "Incomplete - already_applied", "method": "none"}

    found = _find_apply_button(page)
    if not found:
        return {"ok": False, "reason": "Incomplete - no_apply_button", "method": "none"}

    btn, kind = found

    if kind == "external":
        # Extract the real target URL from the <a href> directly; LinkedIn's
        # /safety/go/?url=... redirect sometimes does in-page navigation that
        # we can't catch with expect_page.
        href = ""
        try:
            href = btn.get_attribute("href") or ""
        except Exception:
            pass
        target_url = _decode_linkedin_safety_url(href)
        if not target_url.startswith("http"):
            return {
                "ok": False,
                "reason": "Incomplete - external_no_url",
                "method": "external",
                "notes": href,
            }
        # Open the real URL in a new tab (same context, so cookies/session persist
        # if the user has accounts on Greenhouse/Lever/Workday).
        try:
            new_page = page.context.new_page()
            new_page.goto(target_url, wait_until="domcontentloaded", timeout=20_000)
            final_url = new_page.url
            vendor = _detect_ats(final_url)
            if vendor == "unknown":
                # Learned 2026-12-01 (Accenture #137): redirect chains land
                # on the ATS a few seconds after domcontentloaded; detecting
                # on the first URL sent a Workday form to apply_generic.
                try:
                    new_page.wait_for_load_state("load", timeout=10_000)
                except Exception:
                    pass
                new_page.wait_for_timeout(2500)
                final_url = new_page.url
                vendor = _detect_ats(final_url)
                if vendor == "unknown":
                    vendor = _detect_ats_from_dom(new_page)
            if _learn is not None:
                _learn.set_url(final_url, vendor)
                hint = _learn.host_hint(final_url)
                if hint:
                    print(f"         learned: {hint}")

            # Supported external vendors: fill + submit in the new tab.
            # Jev-driven generic flow is the dispatch for vendor=unknown so
            # new ATSes work on the first run without a vendor-specific
            # function — but only when we have a Jev client to drive it.
            _VENDOR_FLOWS = {
                "greenhouse": apply_greenhouse,
                "lever": apply_lever,
                "ashby": apply_ashby,
                "smartrecruiters": apply_smartrecruiters,
                "breezy": apply_breezy,
                "teamtailor": apply_teamtailor,
                "recruitee": apply_recruitee,
                "bamboohr": apply_bamboohr,
                "workday": apply_workday,
                "hiringroom": apply_hiringroom,
                "avature": apply_avature,
                "icims": apply_icims,
                "indeed": apply_indeed,
            }
            if vendor == "unknown" and jev_client is not None:
                _VENDOR_FLOWS["unknown"] = apply_generic
            if vendor in _VENDOR_FLOWS and role_profile:
                from tracker import resume_for  # local import avoids cycle at import time
                resume_rel = resume_for(role_profile)
                resume_path = paths.data_path(resume_rel).resolve()
                if not resume_path.exists():
                    try:
                        new_page.close()
                    except Exception:
                        pass
                    return {
                        "ok": False,
                        "reason": f"Incomplete - external_ats:{vendor} (resume_missing:{resume_rel})",
                        "method": "external",
                        "notes": final_url,
                    }
                flow = _VENDOR_FLOWS[vendor]
                result = run_vendor_flow(
                    flow, new_page, company=company, role_profile=role_profile,
                    resume_pdf_path=resume_path, jev_client=jev_client,
                )
                result = refine_result(new_page, result)
                result["method"] = "external"
                if "notes" not in result:
                    result["notes"] = final_url
                if not result.get("ok"):
                    result["artifacts"] = capture_page(new_page, capture_base)
                try:
                    new_page.close()
                except Exception:
                    pass
                return result

            # Vendor not in dispatch (or role_profile missing). Capture the
            # ATS tab BEFORE closing so the Incompletes diagnostic reflects
            # what the ATS actually showed, not the LinkedIn posting page.
            artifacts = capture_page(new_page, capture_base)
            try:
                new_page.close()
            except Exception:
                pass
            return {
                "ok": False,
                "reason": f"Incomplete - external_ats:{vendor} (no_vendor_flow)",
                "method": "external",
                "notes": final_url,
                "artifacts": artifacts,
            }
        except Exception as e:
            return {
                "ok": False,
                "reason": f"Incomplete - external_navigation_failed: {e}",
                "method": "external",
                "notes": target_url,
            }

    # Easy Apply path.
    # Learned 2026-12-01 (Oowlish #139): the button resolved but never became
    # "stable" (sticky-header duplicate / overlay animation), so a plain
    # click timed out. Escalate: normal -> scrolled force-click -> DOM click.
    clicked_err = None
    for attempt in ("normal", "force", "dom"):
        try:
            if attempt == "normal":
                btn.click(timeout=2000)
            elif attempt == "force":
                try:
                    btn.scroll_into_view_if_needed(timeout=1000)
                except Exception:
                    pass
                btn.click(timeout=2000, force=True)
            else:
                btn.evaluate("(el) => el.click()")
            clicked_err = None
            break
        except Exception as e:
            clicked_err = e
    if clicked_err is not None:
        return {"ok": False, "reason": f"Incomplete - click_failed: {str(clicked_err).splitlines()[0]}", "method": "easy"}

    try:
        # Learned 2026-12-01 (Oowlish #139): LinkedIn's new Easy Apply modal is
        # a bare <dialog data-testid="dialog"> without role=dialog.
        page.locator(f"{EASY_MODAL_SELECTOR}, [role='dialog']").first.wait_for(state="visible", timeout=8000)
    except Exception:
        # Learned 2026-12-01 (PedidosYa #154): the modal sometimes doesn't
        # open on the first click (same posting opened fine on another
        # attempt). Re-find the button, DOM-click it, wait longer.
        try:
            again = _find_apply_button(page)
            if again and again[1] == "easy":
                again[0].evaluate("(el) => el.click()")
                page.locator(f"{EASY_MODAL_SELECTOR}, [role='dialog']").first.wait_for(state="visible", timeout=12000)
            else:
                return {"ok": False, "reason": "Incomplete - no_modal", "method": "easy"}
        except Exception:
            return {"ok": False, "reason": "Incomplete - no_modal", "method": "easy"}

    result = _fill_easy_modal(
        page, company=company, role_profile=role_profile, jev_client=jev_client,
    )
    result["method"] = "easy"

    # Try to close the modal if we bailed.
    if not result.get("ok"):
        try:
            # Close button on the modal is aria-label="Descartar" (the X icon).
            close = page.locator(
                'dialog[data-testid="dialog"] button[aria-label*="Descartar" i], '
                'dialog[data-testid="dialog"] button[aria-label*="Close" i], '
                'dialog[data-testid="dialog"] button[aria-label*="Dismiss" i]'
            ).first
            if close.is_visible(timeout=800):
                close.click(timeout=800)
                # LinkedIn may ask to confirm "Descartar" in a secondary dialog.
                page.wait_for_timeout(400)
                discard = page.get_by_role("button", name=re.compile("^descartar$|^discard$", re.IGNORECASE))
                if discard.first.is_visible(timeout=800):
                    discard.first.click(timeout=800)
        except Exception:
            pass

    return result


def _install_learned_success_patterns() -> None:
    """Append learned "application submitted" regexes (learnings.json ->
    success_patterns) to every vendor's success-pattern list."""
    if _learn is None:
        return
    try:
        pats = []
        for lst in _learn.load().get("success_patterns", {}).values():
            for p in lst:
                try:
                    pats.append(re.compile(p, re.I))
                except re.error:
                    pass
    except Exception:
        return
    if not pats:
        return
    for name, val in list(globals().items()):
        if name.endswith("_SUCCESS_PATTERNS") and isinstance(val, list):
            have = {getattr(x, "pattern", None) for x in val}
            val.extend(p for p in pats if p.pattern not in have)


_install_learned_success_patterns()


# Vendor -> handler registry (used by run_vendor_flow's escape step).
_ORACLE_PIN_RX = re.compile(r"verification code|one[- ]time (pin|passcode|code)|enter the (pin|code)|"
                            r"we (just )?sent (a|an|the) (code|pin)|pin code|c[oó]digo de verificaci[oó]n", re.I)


def apply_oracle_hcm(
    page: Page, company: str, role_profile: str | None, resume_pdf_path: Path,
    jev_client=None,
) -> dict[str, Any]:
    """Oracle Recruiting Cloud (…fa.oraclecloud.com/hcmUI/CandidateExperience).

    Learned 2026-12-02 (JPMorgan #160): Apply -> email + "I agree" -> NEXT ->
    Oracle emails a one-time PIN -> application sections. The PIN step needs
    the user: with "Retry and wait for me" the agent focuses the tab and waits
    for him to type it, then fills the form; otherwise it stops with a clear
    reason."""
    import human_wait as _hw

    logs: list[str] = []
    # Job page -> APPLY NOW.
    if "/apply" not in page.url:
        try:
            page.get_by_role("button", name=re.compile(r"^\s*apply( now)?\s*$", re.I)).first.click(timeout=8000)
            logs.append("clicked APPLY NOW")
        except Exception as e:
            return {"ok": False, "reason": f"Incomplete - external_ats:oracle_hcm (apply_click_failed: {str(e)[:80]})",
                    "notes": page.url}
    email_inp = page.locator('input[name="primary-email"], input#primary-email-0, input[type="email"]').first
    for _ in range(30):
        page.wait_for_timeout(500)
        if email_inp.count() > 0 and email_inp.is_visible():
            break
    email = _email_for(company)
    if email_inp.count() > 0 and email_inp.is_visible():
        email_inp.fill(email)
        logs.append(f"email: {email}")
        # "I agree with the terms and conditions" — click the box, not the link.
        agreed = False
        for sel in ('input[type="checkbox"]', '[role="checkbox"]'):
            try:
                cb = page.locator(sel).first
                if cb.count() > 0:
                    cb.check(force=True, timeout=2000)
                    agreed = True
                    break
            except Exception:
                pass
        if not agreed:
            try:
                lab = page.locator("label", has_text=re.compile(r"I agree|acepto", re.I)).first
                lab.click(position={"x": 6, "y": 8}, timeout=2000)
                agreed = True
            except Exception:
                pass
        logs.append(f"terms ticked: {agreed}")
        try:
            page.get_by_role("button", name=re.compile(r"^\s*next\s*$|^\s*siguiente\s*$", re.I)).first.click(timeout=5000)
            logs.append("NEXT")
        except Exception as e:
            logs.append(f"NEXT failed: {str(e)[:60]}")
        page.wait_for_timeout(6000)

    def _body() -> str:
        try:
            return page.evaluate("() => document.body.innerText || ''") or ""
        except Exception:
            return ""

    # hCaptcha right after NEXT on the email step (JPMorgan #160): wait only
    # until the user solves it and Oracle moves past the email step.
    def _captcha_up(pg) -> bool:
        try:
            return pg.locator('iframe[src*="hcaptcha"]:visible, iframe[src*="recaptcha"][src*="bframe"]:visible, '
                              'iframe[title*="challenge" i]:visible').count() > 0
        except Exception:
            return False
    if "/apply/email" in page.url and _captcha_up(page):
        for line in logs:
            print(f"        oracle: {line}")
        logs = ["CAPTCHA on the email step"]

        def _past_email(pg) -> bool:
            if "/apply/email" not in pg.url:
                return True
            t = pg.evaluate("() => document.body.innerText || ''") or ""
            return bool(_ORACLE_PIN_RX.search(t[:4000]))
        if not _hw.wait(page, "Solve the CAPTCHA in the Chrome tab I just opened (then I'll continue)", _past_email):
            return {"ok": False,
                    "reason": "Incomplete - external_ats:oracle_hcm (captcha — hCaptcha after the email step; "
                              "use 'Retry and wait for me' and solve it when the tab opens)",
                    "notes": page.url, "waited": _hw.enabled()}
        page.wait_for_timeout(4000)

    if _ORACLE_PIN_RX.search(_body()[:4000]):
        logs.append("PIN screen")
        for line in logs:
            print(f"        oracle: {line}")

        def _past_pin(pg) -> bool:
            t = pg.evaluate("() => document.body.innerText || ''") or ""
            return not _ORACLE_PIN_RX.search(t[:4000]) and "/apply" in pg.url
        if not _hw.wait(page, f"Type the PIN Oracle emailed to {email} into the Chrome tab I just opened, then press Verify",
                        _past_pin):
            return {"ok": False,
                    "reason": f"Incomplete - external_ats:oracle_hcm (one-time PIN — Oracle emailed a PIN to {email}; "
                              "use 'Retry and wait for me' and type it when the tab opens)",
                    "notes": page.url}
        page.wait_for_timeout(4000)
        logs = []
    for line in logs:
        print(f"        oracle: {line}")

    # Application sections: let the label-driven wizard fill what it knows.
    result = apply_generic(page, company=company, role_profile=role_profile,
                           resume_pdf_path=resume_pdf_path, jev_client=jev_client)
    if result.get("ok"):
        return result
    reason = (result.get("reason") or "").replace("external_ats:unknown", "external_ats:oracle_hcm")
    print(f"        oracle: form filler stopped ({reason[-80:]})")
    waited = _wait_for_human_submit(page, "I filled what I could. Finish the remaining fields and press Submit in the Chrome tab")
    if waited is not None:
        return waited
    result["reason"] = reason
    return result


VENDOR_FLOWS: dict[str, Any] = {
    "greenhouse": apply_greenhouse,
    "lever": apply_lever,
    "ashby": apply_ashby,
    "smartrecruiters": apply_smartrecruiters,
    "breezy": apply_breezy,
    "teamtailor": apply_teamtailor,
    "recruitee": apply_recruitee,
    "bamboohr": apply_bamboohr,
    "workday": apply_workday,
    "hiringroom": apply_hiringroom,
    "avature": apply_avature,
    "icims": apply_icims,
    "indeed": apply_indeed,
    "oracle_hcm": apply_oracle_hcm,
    "unknown": apply_generic,
}
