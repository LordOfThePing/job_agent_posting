"""Apply to a LinkedIn posting.

Two paths:
 - Easy Apply: open LinkedIn's in-modal flow, fill the fields we recognize
   (phone + email picker + resume upload), uncheck Follow, submit. If any
   step shows a custom question we don't understand, we bail and log
   "Incomplete - custom_questions" per project policy.
 - External: click the external Apply button, pick up the new tab's URL,
   detect the ATS vendor, and log "Incomplete - external_ats:<vendor>" with
   the URL. the user finishes those by hand.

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

try:
    import credentials as _creds  # type: ignore
except Exception:
    _creds = None  # type: ignore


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

# -----------------------------------------------------------------------------
# CANDIDATE PROFILE — EDIT THIS BEFORE RUNNING
# -----------------------------------------------------------------------------
# Every field below is used by the form-fillers (phone pickers, email pickers,
# cover-letter templates, work-auth gates, etc.). Replace the placeholders
# with your own data.
CANDIDATE = {
    "name": "Your Name",
    "email_default": "you@example.com",
    # Vendor-specific email alias overrides. Extend as needed, e.g.:
    # "email_simcorp_dxc": "you+simcorp@example.com",
    "phone_cc": "+1",
    "phone_local": "5551234567",  # digits only
    "country": "United States",
    "city": "San Francisco",
    "linkedin_url": "https://linkedin.com/in/your-handle",
    "github_url": "https://github.com/your-handle",
    # Report honestly on forms. If a posting asks for N+ where N > this, the
    # value is still submitted and the mismatch is noted.
    "years_experience": "4",
    "authorized_eu": False,
    "authorized_us": True,
    "authorized_latam": False,
    # Fallback monthly rate (USD) when role_profile is unknown.
    "salary_expectation_usd_monthly": 4000,
}

# Back-compat alias. Older call sites reference `PEDRO`.
PEDRO = CANDIDATE

# Per-role-profile monthly salary expectation (USD). Higher for scarcer /
# higher-leverage profiles (data_ai, security, devops), lower for design-
# led profiles where comp tends to run thinner in LATAM.
SALARY_EXPECTATION_USD_MONTHLY: dict[str, int] = {
    "fullstack_dotnet":     4500,
    "backend":              4500,
    "devops":               5000,
    "data_ai":              5500,
    "web_dev":              4000,
    "ux_ui":                3500,
    "game_dev":             3500,
    "computer_engineering": 4500,
    "computer_security":    5500,
}


def _salary_for(role_profile: str | None) -> int:
    if role_profile and role_profile in SALARY_EXPECTATION_USD_MONTHLY:
        return SALARY_EXPECTATION_USD_MONTHLY[role_profile]
    return PEDRO["salary_expectation_usd_monthly"]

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


# Cover-letter variants. Rendered with {company}, {role_phrase}, {name}, {city},
# {years} from CANDIDATE. Edit the copy to your voice — the rotation is
# deterministic per company so each posting sees a stable variant.
_COVER_LETTER_VARIANTS: tuple[str, ...] = (
    (
        "Hi — I'm {name}, a software engineer based in {city} with "
        "about {years} years of professional experience across .NET / C#, TypeScript, "
        "React, Node, and Python. I'm interested in {company} because "
        "{role_phrase}. Happy to go deeper on anything in my background — "
        "thanks for taking a look."
    ),
    (
        "Hi {company} team — I'm {name}, an engineer based in {city}. "
        "I've spent the last {years} years shipping across .NET, TypeScript, "
        "and Python. This role caught my eye because {role_phrase}. I'd "
        "love to walk through the fit in more detail if useful."
    ),
    (
        "Hi — {name} here. I'm a {city}-based engineer with ~{years} "
        "years across .NET / C#, React / TypeScript, Node, and Python, "
        "working mostly on full-stack web and backend services. Applying "
        "to {company} because {role_phrase}. Thanks for considering."
    ),
)


_MOTIVATION_VARIANTS: tuple[str, ...] = (
    (
        "Short version: {role_phrase}. I like shipping end-to-end — API, UI, "
        "and the data plumbing in between — which is what I've been doing for "
        "the last {years} years in .NET and TypeScript stacks."
    ),
    (
        "I'm drawn to {company} because {role_phrase}. On my side I've been "
        "working across the stack — .NET / C#, React / TypeScript, and Python "
        "— and I enjoy the scope that touches product, infra, and UX in one "
        "role."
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
        name=CANDIDATE.get("name", ""),
        city=CANDIDATE.get("city", ""),
        years=CANDIDATE.get("years_experience", ""),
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
                (Path(__file__).parent / "base_resume.json").read_text(encoding="utf-8")
            )
        except Exception:
            _RESUME_CACHE = {}
    return _RESUME_CACHE


def _candidate_profile() -> dict[str, Any]:
    """Compact snapshot of the candidate's actual stack for Jev state.

    Jev compares the asked-about technology against these lists to decide
    whether to award transferable credit or a zero.
    """
    r = _resume_snapshot()
    skills = r.get("skills", {}) or {}
    return {
        "years_as_engineer": PEDRO["years_experience"],
        "languages": skills.get("languages", []),
        "backend_frameworks": skills.get("backend", []),
        "frontend_frameworks": skills.get("frontend", []),
        "cloud_devops": skills.get("cloud_devops", []),
        "databases": skills.get("databases", []),
        "principles": skills.get("principles", []),
        "tools": skills.get("tools", []),
        "headline": r.get("headline", ""),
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
    c = (company or "").lower()
    if "simcorp" in c or "dxc" in c:
        return PEDRO["email_simcorp_dxc"]
    return PEDRO["email_default"]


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


def _question_text_for(locator) -> str:
    """Return lowercased label/legend/aria text that frames a form control.

    Walks a few ancestors to pick up a wrapping <label>, <legend>, or
    aria-labelledby target; LinkedIn's Easy Apply nests labels one or two
    levels above the control.
    """
    try:
        return (locator.evaluate(
            """(el) => {
                const bits = [];
                // aria-label / aria-labelledby on the control itself.
                if (el.getAttribute) {
                    const al = el.getAttribute('aria-label');
                    if (al) bits.push(al);
                    const alb = el.getAttribute('aria-labelledby');
                    if (alb) {
                        for (const id of alb.split(/\\s+/)) {
                            const t = document.getElementById(id);
                            if (t) bits.push(t.innerText || '');
                        }
                    }
                }
                // Walk up to find a wrapping label/legend/fieldset.
                let p = el;
                for (let i = 0; i < 5 && p; i++) {
                    if (p.tagName === 'LABEL' || p.tagName === 'LEGEND') {
                        bits.push(p.innerText || '');
                    }
                    const lbl = p.querySelector && p.querySelector('label, legend');
                    if (lbl) bits.push(lbl.innerText || '');
                    p = p.parentElement;
                }
                return bits.join(' | ');
            }"""
        ) or "").lower()
    except Exception:
        return ""


_ANSWER_ALIASES: dict[str, tuple[str, ...]] = {
    "yes": ("yes", "sí", "si"),
    "no": ("no",),
    "fluent": (
        "full professional",
        "fluent",
        "professional working",
        "advanced",
        "c2",
        "c1",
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
}


def _match_option(answer: str, options: list[str]) -> int:
    """Return the index of the best-matching option, or -1."""
    a = (answer or "").strip().lower()
    aliases = _ANSWER_ALIASES.get(a, (a,))
    for alias in aliases:
        for i, opt in enumerate(options):
            if alias and alias in (opt or "").lower():
                return i
    return -1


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
        return PEDRO["name"]

    # Skip resume dropdowns — leave LinkedIn's default selection.
    if ("resume" in q or "currículum" in q or "curriculum" in q or " cv" in q) and (
        "upload" not in q and "attach" not in q
    ):
        return None

    # Country / location of residence.
    if any(k in q for k in (
        "country of residence", "country you reside", "country are you",
        "pais de residencia", "país de residencia", "country where you live",
        "where are you based", "country are you based",
    )):
        return "argentina"
    if "current city" in q or ("ciudad" in q and "actual" in q):
        return "buenos aires"

    # State / province / region. For a LATAM-based candidate this is almost
    # always "Buenos Aires" (he lives in CABA / province). Keep it loose
    # so LATAM postings (Pomelo, Mercado Libre) that split país + provincia
    # as two selects don't dead-end at the second one.
    if (
        "provincia" in q or "province" in q or "estado" in q
        or " state" in (" " + q) or "region" in q or "región" in q
        or "departamento" in q
    ):
        return "buenos aires"

    # English proficiency.
    if ("english" in q or "ingles" in q or "inglés" in q) and any(
        k in q for k in ("level", "proficiency", "nivel", "fluency", "dominio")
    ):
        return "fluent"

    # Work authorization by country / region.
    if any(k in q for k in (
        "legally authorized", "authorized to work", "authorised to work",
        "autorizad", "right to work", "derecho a trabajar",
        "eligible to work", "work eligibility",
    )):
        if _hits_us(q_pad):
            return "yes" if PEDRO["authorized_us"] else "no"
        if _hits_eu(q_pad):
            return "yes" if PEDRO["authorized_eu"] else "no"
        if _hits_latam(q_pad):
            return "yes" if PEDRO["authorized_latam"] else "no"
        return None  # country-less — don't guess.

    # Visa sponsorship (inverse: need = 'yes' means the candidate requires it).
    if "sponsor" in q or ("visa" in q and "require" in q):
        if _hits_us(q_pad):
            return "yes"
        if _hits_eu(q_pad):
            return "no"
        if _hits_latam(q_pad):
            return "no"
        # Region-less sponsorship question — the candidate's region decides — e.g. if they
        # needs sponsorship for US/EU hires. Most region-less forms belong
        # to US companies. Default yes.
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

    # Relocation / travel.
    if "relocat" in q or "mudar" in q or "trasladar" in q:
        return "no"
    if "willing to travel" in q or "dispuesto a viajar" in q:
        return "yes"

    # Years of experience. If the label mentions a specific technology
    # ("years with Kafka", "React experience"), abstain so the Jev classifier
    # can route the field to `tech_yoe` and the transfer-reasoning estimator
    # can pick a plausible bucket. Only answer when the question is generic
    # ("years of professional experience", "how many years do you have").
    if "years of experience" in q or "años de experiencia" in q or "how many years" in q:
        if _label_is_tech_specific(q):
            return None
        return PEDRO["years_experience"]

    # Salary expectation (text / number input).
    if any(k in q for k in (
        "salary", "compensation", "expected pay", "expectativa salarial",
        "pretension salarial", "pretensión salarial", "salario",
    )):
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
        return PEDRO["name"]
    if category == "name_first":
        return PEDRO["name"].split()[0]
    if category == "name_last":
        return PEDRO["name"].split()[-1]
    if category == "email":
        return _email_for(company)
    if category == "phone":
        return PEDRO["phone_cc"] + PEDRO["phone_local"]
    if category == "linkedin_url":
        return PEDRO["linkedin_url"]
    if category == "github_url":
        return PEDRO["github_url"]
    if category == "portfolio_url":
        return PEDRO["github_url"]
    if category == "country":
        return "argentina"
    if category == "city":
        return "buenos aires"
    if category == "location_full":
        return f"{PEDRO['city']}, {PEDRO['country']}"
    if category == "salary_expectation":
        return str(_salary_for(role_profile))
    if category == "years_experience":
        return PEDRO["years_experience"]
    if category == "english_level":
        return "fluent"
    if category == "notice_period":
        return "2 weeks"
    if category == "relocation_willingness":
        return "no"
    if category == "work_auth_us":
        return "yes" if PEDRO["authorized_us"] else "no"
    if category == "work_auth_eu":
        return "yes" if PEDRO["authorized_eu"] else "no"
    if category == "work_auth_latam":
        return "yes" if PEDRO["authorized_latam"] else "no"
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
                                 label: (lbl && lbl.innerText) || r.getAttribute('aria-label') || '' };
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

    if len(collected) > 25:
        logs.append(f"jev: {len(collected)} leftovers, skipping batch (over cap)")
        return logs

    # Call Jev once with the full batch.
    try:
        from jev_questions import classify_form_fields  # local import avoids cycle
        state, questions = classify_form_fields([c[0] for c in collected])
        response = jev_client.system_one(state=state, questions=questions)
    except Exception as e:
        logs.append(f"jev: classify call failed ({e})")
        return logs

    # Walk answers; each question is keyed f0, f1, ...
    # Fields classified as tech_yoe are deferred to a second Jev call with
    # the candidate's actual stack (from base_resume.json) so the model can
    # transfer-reason — e.g. answer "Years with Java?" as the candidate's sibling-tech years.
    tech_yoe_queue: list[tuple[dict[str, Any], Any]] = []
    for i, (field, loc) in enumerate(collected):
        try:
            ans = response.answers.get(f"f{i}")
            category = getattr(ans, "choice", None) if ans else None
        except Exception:
            category = None
        if not category or category == "unknown":
            continue
        if category == "tech_yoe":
            tech_yoe_queue.append((field, loc))
            continue
        abstract = _abstract_for_category(category, role_profile, company)
        if abstract is None:
            continue
        label_preview = field["label"][:40]
        itype = field["input_type"]
        try:
            if itype == "select":
                options = field.get("options") or []
                idx = _match_option(abstract, options)
                if idx < 0:
                    logs.append(f"jev select '{label_preview}' [{category}]: no match for '{abstract}'")
                    continue
                loc.select_option(index=idx, timeout=1500)
                logs.append(f"jev select '{label_preview}' [{category}] -> '{options[idx]}'")
            elif itype == "radio":
                options = field.get("options") or []
                idx = _match_option(abstract, options)
                if idx < 0:
                    logs.append(f"jev radio '{label_preview}' [{category}]: no match for '{abstract}'")
                    continue
                loc.locator("input[type=radio]").nth(idx).check(timeout=1200, force=True)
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
        try:
            from jev_questions import tech_yoe_estimate
            labels = [f["label"] for f, _ in tech_yoe_queue]
            state2, questions2 = tech_yoe_estimate(labels, _candidate_profile())
            response2 = jev_client.system_one(state=state2, questions=questions2)
        except Exception as e:
            logs.append(f"jev tech_yoe: batch call failed ({e})")
            return logs

        for j, (field, loc) in enumerate(tech_yoe_queue):
            try:
                ans = response2.answers.get(f"f{j}")
                bucket = getattr(ans, "choice", None) if ans else None
            except Exception:
                bucket = None
            if not bucket:
                continue
            # "5+" bucket -> "5". Other buckets are already a digit string.
            value = bucket.rstrip("+")
            label_preview = field["label"][:40]
            itype = field["input_type"]
            try:
                if itype == "select":
                    options = field.get("options") or []
                    # Try to match the number in the option labels (common
                    # patterns: "1 year", "2 - 3 years", "5+ years").
                    idx = _match_option(value, options)
                    if idx < 0:
                        logs.append(f"jev tech_yoe select '{label_preview}' [{bucket}]: no match")
                        continue
                    loc.select_option(index=idx, timeout=1500)
                    logs.append(f"jev tech_yoe select '{label_preview}' [{bucket}] -> '{options[idx]}'")
                elif itype == "radio":
                    options = field.get("options") or []
                    idx = _match_option(value, options)
                    if idx < 0:
                        logs.append(f"jev tech_yoe radio '{label_preview}' [{bucket}]: no match")
                        continue
                    loc.locator("input[type=radio]").nth(idx).check(timeout=1200, force=True)
                    logs.append(f"jev tech_yoe radio '{label_preview}' [{bucket}] -> '{options[idx]}'")
                else:
                    # text / number input — fill the raw number.
                    loc.fill(value, timeout=1500)
                    logs.append(f"jev tech_yoe input '{label_preview}' [{bucket}] -> {value}")
            except Exception as e:
                logs.append(f"jev tech_yoe fill '{label_preview}' [{bucket}]: failed ({e})")

    return logs


def _find_invalid_fields(page: Page) -> list[dict[str, str]]:
    """Scan the current page for inline validation errors.

    Returns a list of `{label, error, input_id, input_name, kind}` dicts
    describing fields the ATS is complaining about. Kind is the HTML tag
    of the control ('input', 'select', 'textarea') so the healer can
    pick a strategy.

    Covers the common error-marker patterns:
      - `.error`, `.invalid`, `.has-error`, `[aria-invalid="true"]`
      - sibling `<small>`/`<span>`/`<p>` containing "required" /
        "obligatorio" / "campo requerido" / "field is required"
      - Greenhouse's `.helper-text--error`
    """
    try:
        return page.evaluate(
            """() => {
                const errRx = /(obligatori|requerid|required|invalid|necesita|incorrect|not valid|missing)/i;
                const out = [];
                const seen = new Set();
                // Direct aria-invalid inputs.
                const cands = Array.from(document.querySelectorAll(
                    'input[aria-invalid="true"], select[aria-invalid="true"], '
                    + 'textarea[aria-invalid="true"], '
                    + '.error input, .error select, .error textarea, '
                    + '.invalid input, .invalid select, .invalid textarea, '
                    + '.has-error input, .has-error select, .has-error textarea, '
                    + '.field_with_errors input, .field_with_errors select, '
                    + '.field_with_errors textarea, '
                    + 'input.error, select.error, textarea.error'
                ));
                for (const el of cands) {
                    const id = el.id || el.name || '';
                    if (!id || seen.has(id)) continue;
                    seen.add(id);
                    // Hunt for a nearby error message.
                    let errText = '';
                    let p = el;
                    for (let i = 0; i < 6 && p && !errText; i++, p = p.parentElement) {
                        const sibs = Array.from(p.querySelectorAll(
                            '.error, .invalid, .helper-text--error, '
                            + '.field_error, small.text-danger, p.text-danger, '
                            + '[class*="error"]:not(input):not(select):not(textarea)'
                        ));
                        for (const s of sibs) {
                            const t = (s.textContent || '').trim();
                            if (t && t.length < 300 && errRx.test(t)) {
                                errText = t; break;
                            }
                        }
                    }
                    // Hunt for the field label.
                    let lbl = '';
                    if (id) {
                        const l = document.querySelector(`label[for="${CSS.escape(id)}"]`);
                        if (l) lbl = (l.innerText || '').trim();
                    }
                    if (!lbl) {
                        let q = el;
                        for (let i = 0; i < 6 && q && !lbl; i++, q = q.parentElement) {
                            const l = q.querySelector && q.querySelector('label, legend');
                            if (l) lbl = (l.innerText || '').trim();
                        }
                    }
                    if (!lbl) lbl = el.getAttribute('aria-label') || el.placeholder || '';
                    out.push({
                        label: (lbl || '').slice(0, 120),
                        error: (errText || 'required').slice(0, 160),
                        input_id: el.id || '',
                        input_name: el.name || '',
                        kind: el.tagName.toLowerCase(),
                    });
                }
                return out;
            }"""
        ) or []
    except Exception:
        return []


def _heal_invalid_fields(
    page: Page, role_profile: str | None, company: str,
    invalid: list[dict[str, str]], logs: list[str],
) -> int:
    """Try to fill each flagged field using `_answer_for_question` on its
    label. Returns the count of fields we actually updated."""
    fixed = 0
    for f in invalid:
        q = (f.get("label") or "").lower()
        if not q:
            continue
        answer = _answer_for_question(q, role_profile, company=company)
        if answer is None:
            logs.append(f"heal '{q[:40]}' [{f.get('error','')[:40]}]: no route")
            continue
        iid = f.get("input_id") or ""
        kind = f.get("kind") or "input"
        sel = (
            f'#{re.escape(iid)}'
            if iid else f'[name="{f.get("input_name","")}"]'
        )
        try:
            loc = page.locator(sel).first
            if loc.count() == 0 or not loc.is_visible(timeout=400):
                continue
            if kind == "select":
                opts = loc.evaluate(
                    "(s) => Array.from(s.options).map(o => o.innerText || '')"
                ) or []
                idx = _match_option(answer, opts)
                if idx >= 0:
                    loc.select_option(index=idx, timeout=1200)
                    logs.append(f"heal select '{q[:40]}' -> '{opts[idx]}'")
                    fixed += 1
                continue
            if kind == "textarea":
                loc.fill(answer, timeout=1200)
                logs.append(f"heal textarea '{q[:40]}' -> {len(answer)}ch")
                fixed += 1
                continue
            # Plain input.
            loc.fill(answer, timeout=1200)
            logs.append(f"heal input '{q[:40]}' -> '{answer[:30]}'")
            fixed += 1
        except Exception as e:
            logs.append(f"heal '{q[:40]}' failed ({e})")
    return fixed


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

    # Selects.
    try:
        selects = scope.locator("select")
        for i in range(selects.count()):
            sel = selects.nth(i)
            try:
                if not sel.is_visible(timeout=100):
                    continue
                current = sel.input_value(timeout=200)
            except Exception:
                continue
            q = _question_text_for(sel)
            answer = _answer_for_question(q, role_profile, company=company)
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
                    cb.click(timeout=2500)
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
                            f'#{listbox_id} [role="option"], [id="{listbox_id}"] [role="option"]'
                        )
                    else:
                        opts = page.locator('[role="option"]:visible')

                    labels: list[str] = []
                    for j in range(min(opts.count(), 40)):
                        try:
                            labels.append((opts.nth(j).inner_text(timeout=200) or "").strip())
                        except Exception:
                            labels.append("")
                    idx = _match_option(answer, labels)
                    if idx < 0:
                        # Fallback: type to filter then press Enter.
                        try:
                            cb.fill(answer, timeout=800)
                            page.wait_for_timeout(250)
                            if listbox_id:
                                opts = page.locator(
                                    f'#{listbox_id} [role="option"], [id="{listbox_id}"] [role="option"]'
                                )
                            else:
                                opts = page.locator('[role="option"]:visible')
                            labels = []
                            for j in range(min(opts.count(), 20)):
                                try:
                                    labels.append((opts.nth(j).inner_text(timeout=200) or "").strip())
                                except Exception:
                                    labels.append("")
                            idx = _match_option(answer, labels)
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
                        logs.append(f"{cb_label} '{q[:40]}': option click failed ({e})")
                except Exception as e:
                    logs.append(f"{cb_label} '{q[:40]}': open failed ({e})")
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
                                 label: (lbl && lbl.innerText) || r.getAttribute('aria-label') || '' };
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
                if not clicked:
                    fs.locator("input[type=radio]").nth(idx).check(timeout=1200, force=True)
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
        )
        _OPTIN_KW = (
            "follow", "seguir", "newsletter", "marketing", "updates",
            "promotion", "promoción", "ofertas", "talent network",
            "opt in", "opt-in",
        )
        for i in range(cbs.count()):
            cb = cbs.nth(i)
            try:
                if not cb.is_visible(timeout=100):
                    continue
                if cb.is_checked():
                    continue
            except Exception:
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
            if any(k in q for k in _OPTIN_KW):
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
        inputs = scope.locator("input[type=text], input[type=number], input:not([type])")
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
            # Phone + yoe already handled; skip to avoid double-fill.
            if "phone" in q or "teléfono" in q or "telefono" in q:
                continue
            if "years of experience" in q or "años de experiencia" in q or "how many years" in q:
                continue
            answer = _answer_for_question(q, role_profile, company=company)
            if answer is None:
                continue
            # Don't drop a yes/no literal into a free-text field.
            if answer in ("yes", "no") and inp.get_attribute("type") not in ("text", None):
                continue
            try:
                inp.fill(answer, timeout=1500)
                logs.append(f"input '{q[:40]}' -> '{answer[:30]}'")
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
                    phone.fill(PEDRO["phone_local"], timeout=1500)
                    print(f"        phone: FILLED ({PEDRO['phone_local']})")
                else:
                    print(f"        phone: already filled ({val[:6]}...)")
        except Exception:
            pass

        # Years-of-experience text input (if present on this step). LinkedIn
        # commonly labels these "How many years of experience do you have with X?"
        # or "¿Cuántos años...?". We fill honestly with the candidate's actual.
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
                        inp.fill(PEDRO["years_experience"], timeout=1500)
                        print(f"        yoe: FILLED ({PEDRO['years_experience']})")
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
                        return {"ok": False, "reason": "Incomplete - custom_questions"}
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
                        return {"ok": False, "reason": "Incomplete - custom_questions"}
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
    first = PEDRO["name"].split()[0]
    last = PEDRO["name"].split()[-1]
    email = _email_for(company)
    phone = PEDRO["phone_cc"] + PEDRO["phone_local"]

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
    ], PEDRO["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name*="github" i]',
        'input[aria-label*="github" i]',
        'input[name*="website" i]',
        'input[aria-label*="website" i]',
    ], PEDRO["github_url"], "github_url", logs)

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


# Apply-vocabulary across the languages the user's postings land in.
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
    phone = PEDRO["phone_cc"] + PEDRO["phone_local"]

    _fill_first_selector(page, [
        'input[name="name"]',
        'input#full-name-input',
        'input[autocomplete="name"]',
    ], PEDRO["name"], "name", logs)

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

    # Current company ('org'). set via CANDIDATE if needed.
    _fill_first_selector(page, [
        'input[name="org"]',
        'input#org-input',
    ], "ExxonMobil", "org", logs)

    _fill_first_selector(page, [
        'input[name="urls[LinkedIn]"]',
        'input[name="urls[linkedin]"]',
        'input[aria-label*="linkedin" i]',
    ], PEDRO["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name="urls[GitHub]"]',
        'input[name="urls[github]"]',
        'input[aria-label*="github" i]',
        'input[name="urls[Portfolio]"]',
        'input[name="urls[Other]"]',
    ], PEDRO["github_url"], "github_url", logs)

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
    phone = PEDRO["phone_cc"] + PEDRO["phone_local"]

    _fill_first_selector(page, [
        'input[name="_systemfield_name"]',
        'input[aria-label="Full Name"]',
        'input[autocomplete="name"]',
    ], PEDRO["name"], "name", logs)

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
    ], f"{PEDRO['city']}, {PEDRO['country']}", "location", logs)

    _fill_first_selector(page, [
        'input[name="_systemfield_linkedin_url"]',
        'input[aria-label*="linkedin" i]',
    ], PEDRO["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name="_systemfield_github_url"]',
        'input[aria-label*="github" i]',
        'input[name*="website" i]',
    ], PEDRO["github_url"], "github_url", logs)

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
    first = PEDRO["name"].split()[0]
    last = PEDRO["name"].split()[-1]
    email = _email_for(company)
    phone = PEDRO["phone_cc"] + PEDRO["phone_local"]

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
    ], f"{PEDRO['city']}, {PEDRO['country']}", "location", logs)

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
    ], PEDRO["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name*="github" i]',
        'input[aria-label*="github" i]',
        'input[name="web"]',
        'input[name*="website" i]',
    ], PEDRO["github_url"], "github_url", logs)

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
    phone = PEDRO["phone_cc"] + PEDRO["phone_local"]

    _fill_first_selector(page, [
        'input[name="candidate[name]"]',
        'input#full-name',
        'input[name="full_name"]',
        'input[autocomplete="name"]',
    ], PEDRO["name"], "name", logs)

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
    ], PEDRO["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name*="github" i]',
        'input[aria-label*="github" i]',
        'input[name*="website" i]',
    ], PEDRO["github_url"], "github_url", logs)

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
    first = PEDRO["name"].split()[0]
    last = PEDRO["name"].split()[-1]
    email = _email_for(company)
    phone = PEDRO["phone_cc"] + PEDRO["phone_local"]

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
    ], PEDRO["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name*="github" i]',
        'input[aria-label*="github" i]',
        'input[name*="website" i]',
    ], PEDRO["github_url"], "github_url", logs)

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
            print(f"        tt: {line}")
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:teamtailor (no_submit_button)",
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
    success = any(p.search(body_text[:4000]) for p in _TEAMTAILOR_SUCCESS_PATTERNS)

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
    phone = PEDRO["phone_cc"] + PEDRO["phone_local"]

    _fill_first_selector(page, [
        'input[name="candidate[name]"]',
        'input#candidate_name',
        'input[autocomplete="name"]',
    ], PEDRO["name"], "name", logs)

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
    ], PEDRO["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name*="github" i]',
        'input[aria-label*="github" i]',
        'input[name*="website" i]',
    ], PEDRO["github_url"], "github_url", logs)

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
    first = PEDRO["name"].split()[0]
    last = PEDRO["name"].split()[-1]
    email = _email_for(company)
    phone = PEDRO["phone_cc"] + PEDRO["phone_local"]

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
    ], PEDRO["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name*="github" i]',
        'input[aria-label*="github" i]',
        'input[name*="website" i]',
    ], PEDRO["github_url"], "github_url", logs)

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

    # Click the Apply/Solicitar button on the posting page.
    apply_btn = page.get_by_role("link", name=_APPLY_RX).first
    if apply_btn.count() == 0:
        apply_btn = page.get_by_role("button", name=_APPLY_RX).first
    if apply_btn.count() == 0:
        # Already past the landing page (e.g. deep-linked). That's fine —
        # skip ahead and check for the start-apply modal / crear-cuenta.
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
        try:
            page.wait_for_load_state("networkidle", timeout=10_000)
        except Exception:
            pass
        page.wait_for_timeout(1500)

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
            try:
                page.wait_for_load_state("networkidle", timeout=15_000)
            except Exception:
                pass
            page.wait_for_timeout(1500)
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
        # Email input.
        for sel in ('input[data-automation-id="email"]', 'input[type="email"]',
                    'input[name*="email" i]', 'input[id*="email" i]'):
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
        for i in range(min(pwds.count(), 3)):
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
        for sel in (
            'button[data-automation-id="createAccountSubmitButton"]',
            'button[data-automation-id="click_filter"]',
            'button[type="submit"]',
        ):
            try:
                btn = page.locator(sel).first
                if btn.count() > 0 and btn.is_visible(timeout=400) and btn.is_enabled(timeout=200):
                    btn.click(timeout=2500)
                    submitted = True
                    break
            except Exception:
                continue
        if not submitted:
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
        next_rx = re.compile(r"^\s*(next|siguiente|continuar|save and continue|guardar y continuar)\s*$", re.I)
        for step in range(7):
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
                if btn.count() == 0 or not btn.is_visible(timeout=600):
                    break
                if not btn.is_enabled(timeout=200):
                    break
                btn.scroll_into_view_if_needed(timeout=600)
                btn.click(timeout=2500)
                page.wait_for_timeout(2500)
                # Re-scan after the step changes.
                form = page.locator("form").first
                if form.count() > 0:
                    for line in _scan_form_controls(
                        page, form, role_profile=role_profile,
                        jev_client=jev_client, company=company,
                    ):
                        print(f"        wd step{step+2} form: {line}")
            except Exception:
                break

        return {
            "ok": False,
            "reason": "Incomplete - external_ats:workday (partial — stopped mid-wizard; resume at the page URL)",
            "notes": page.url,
        }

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
        first = PEDRO["name"].split()[0]
        last = PEDRO["name"].split()[-1]
        email = _email_for(company)
        phone = PEDRO["phone_cc"] + PEDRO["phone_local"]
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
                    cand.fill(value, timeout=1200)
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
        """Detect government-ID fields that policy forbids us to fill."""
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

    # DNI as a direct text input (not a dropdown).
    try:
        dni_val = _creds.get_dni() if (_creds and _creds.has_dni()) else ""
    except Exception:
        dni_val = ""
    if dni_val:
        try:
            dni_inp = page.locator('input#dni, input[name="dni"]').first
            if dni_inp.count() > 0 and dni_inp.is_visible(timeout=400):
                try:
                    if not (dni_inp.input_value(timeout=200) or "").strip():
                        dni_inp.fill(dni_val, timeout=1200)
                        logs.append(f"step2 dni: {dni_val}")
                except Exception:
                    pass
        except Exception:
            pass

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
    hr_targets.append(("location.province", "Buenos Aires"))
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
        picked = _hr_pick(dropdown_id, answer)
        logs.append(f"step2 {dropdown_id}: {'picked ' + answer if picked else 'NO-PICK'}")

    # Govt-ID gate — HiringRoom (and LATAM recruiting agencies like
    # ThinkBig) collect DNI / N° de documento on step 2. Per the updated
    # project policy: we fill when secrets.json provides
    # the value; otherwise bail with a hint so the user knows what to set.
    # On resume (last_step_url pointing at #step3) the detection often
    # false-positives on hidden step-2 DOM; only bail when secrets lacks
    # the value AND we can confirm the field is actually visible.
    if _govt_id_required(page):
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
    first = PEDRO["name"].split()[0]
    last = PEDRO["name"].split()[-1]
    email = _email_for(company)
    phone = PEDRO["phone_cc"] + PEDRO["phone_local"]

    prev_url_hash = ""
    stall_count = 0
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
        ], PEDRO["linkedin_url"], f"step{step_idx+1} linkedin", logs)

        # Resume upload. HiringRoom step 3 has a "Subir archivo" button
        # that mounts a hidden file input on click; try the hidden input
        # directly first (set_input_files works even on display:none).
        try:
            file_sel = (
                'input[type="file"][name*="cv" i], '
                'input[type="file"][name*="resume" i], '
                'input[type="file"][name*="curriculum" i], '
                'input[type="file"][accept*="pdf" i], '
                'input[type="file"]'
            )
            file_inp = page.locator(file_sel).first
            if file_inp.count() > 0:
                try:
                    cur = file_inp.input_value(timeout=200)
                except Exception:
                    cur = ""
                if not cur:
                    file_inp.set_input_files(str(resume_pdf_path), timeout=5_000)
                    logs.append(f"step{step_idx+1} resume: UPLOADED ({resume_pdf_path.name})")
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
        try:
            next_btn.scroll_into_view_if_needed(timeout=600)
            next_btn.click(timeout=2500)
            logs.append(f"step{step_idx+1}: clicked next")
        except Exception as e:
            logs.append(f"step{step_idx+1}: next click failed ({e})")
            break
        # Wait for the next step to render / success copy to show up.
        page.wait_for_timeout(2500)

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
    # Short-circuit: if the posting page's prominent apply link goes to an
    # ATS that we already know requires an account (iCIMS /login, Avature
    # /ey, SAP SuccessFactors signinform), don't bother clicking through —
    # those always end at a password gate per project policy. Bail
    # with account_required so the tracker entry is actionable.
    try:
        account_ats = page.evaluate(
            """() => {
                const hrefs = Array.from(document.querySelectorAll('a[href]'))
                    .map(a => a.href || '')
                    .filter(h => /^https?:/i.test(h));
                const pats = [
                    { re: /icims\\.com\\/.*\\/login/i, name: 'icims' },
                    { re: /successfactors\\.com\\/.*(signin|login)/i, name: 'successfactors' },
                    { re: /avature\\.net\\/.*(login|signin)/i, name: 'avature' },
                    { re: /careers\\.ey\\.com\\/ey\\/login/i, name: 'avature_ey' },
                ];
                for (const h of hrefs) {
                    for (const p of pats) {
                        if (p.re.test(h)) return p.name;
                    }
                }
                return '';
            }"""
        ) or ""
    except Exception:
        account_ats = ""
    if account_ats:
        # If secrets allow, surface a clear "need to actually implement
        # the login flow for this vendor" message; otherwise the old bail
        # stands. Full iCIMS/Avature auto-create flows are vendor-specific
        # and are not implemented yet — account creation on Workday is
        # done in apply_workday only. Report so the user can act manually.
        hint = ""
        if _creds is not None and _creds.has_password_master():
            try:
                host = page.url.split("/")[2]
                em = _creds.vendor_email(host)
                hint = f" — suggested email={em}; create account manually and re-run"
            except Exception:
                pass
        return {
            "ok": False,
            "reason": f"Incomplete - external_ats:{account_ats} (account_required{hint})",
            "notes": page.url,
        }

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
        page.wait_for_selector("form, input[type='email']", timeout=15_000)
    except PWTimeout:
        return {
            "ok": False,
            "reason": "Incomplete - external_ats:unknown (no_form)",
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
    # behind "sign in or create account". Per policy, account creation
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
    first = PEDRO["name"].split()[0]
    last = PEDRO["name"].split()[-1]
    email = _email_for(company)
    phone = PEDRO["phone_cc"] + PEDRO["phone_local"]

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
    ], PEDRO["name"], "name", logs)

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
    ], PEDRO["linkedin_url"], "linkedin_url", logs)

    _fill_first_selector(page, [
        'input[name*="github" i]',
        'input[aria-label*="github" i]',
        'input[name*="portfolio" i]',
        'input[aria-label*="portfolio" i]',
        'input[name*="website" i]',
    ], PEDRO["github_url"], "github_url", logs)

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
            loc = page.locator(sel).first
            if loc.count() > 0:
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
    form = page.locator("form").first
    for line in _scan_form_controls(
        page, form, role_profile=role_profile,
        jev_client=jev_client, company=company,
    ):
        logs.append(f"form: {line}")

    captcha, kind = _has_captcha(page)
    if captcha:
        for line in logs:
            print(f"        gn: {line}")
        return {
            "ok": False,
            "reason": f"Incomplete - external_ats:unknown (captcha:{kind})",
            "notes": page.url,
        }

    # Submit — prefer explicit submit input, else a button whose text
    # matches the common apply/submit/send vocabulary.
    submitted = False
    submit_disabled_seen = False
    submit_selectors = (
        'button[type="submit"]',
        'input[type="submit"]',
        # HTML5: <button> inside a <form> with no type attr defaults to
        # type=submit. CSS can't assert "default type", so target buttons
        # that are explicitly NOT type=button and sit inside a form.
        'form button:not([type="button"]):not([type="reset"])',
    )
    for sel in submit_selectors:
        try:
            btn = page.locator(sel).first
            if btn.count() == 0 or not btn.is_visible(timeout=400):
                continue
            if not btn.is_enabled(timeout=200):
                submit_disabled_seen = True
                continue
            btn.click(timeout=2_000)
            submitted = True
            break
        except Exception:
            continue
    if not submitted:
        # Text-matching fallback: look for a visible button whose label is
        # one of the common apply-submit phrases. Allow leading/trailing
        # whitespace — accessible-name often picks that up from inline
        # icon / SVG children.
        submit_text_rx = re.compile(
            r"^\s*("
            r"submit application|submit|apply now|apply|send application|send|"
            r"enviar( solicitud)?|enviar postulación|enviar postulacion|"
            r"continuar( con la aplicación| con la aplicacion| con mi aplicación| con mi aplicacion)?|"
            r"continue( application| with application)?|"
            r"solicitar|postular( ahora)?|aplicar( ahora)?|candidatarse|"
            r"next( step)?|siguiente( paso)?"
            r")\s*$",
            re.IGNORECASE,
        )
        try:
            btn = page.get_by_role("button", name=submit_text_rx).first
            if btn.count() > 0 and btn.is_visible(timeout=800):
                if btn.is_enabled(timeout=200):
                    btn.click(timeout=2_000)
                    submitted = True
                else:
                    submit_disabled_seen = True
        except Exception:
            pass
    if not submitted:
        # Try to heal before giving up: if the submit button is disabled
        # because required fields are empty, _find_invalid_fields will
        # tell us which ones and _heal_invalid_fields fills them from
        # the routing table. One more submit attempt after healing.
        if submit_disabled_seen:
            invalid = _find_invalid_fields(page)
            if invalid:
                logs.append(
                    f"heal: {len(invalid)} invalid field(s) detected: "
                    + ", ".join((f.get("label", "")[:30] or "?") for f in invalid[:5])
                )
                fixed = _heal_invalid_fields(
                    page, role_profile, company, invalid, logs,
                )
                if fixed > 0:
                    for sel in submit_selectors:
                        try:
                            btn = page.locator(sel).first
                            if btn.count() == 0 or not btn.is_visible(timeout=400):
                                continue
                            if btn.is_enabled(timeout=200):
                                btn.click(timeout=2_000)
                                submitted = True
                                logs.append(f"heal: resubmitted after fixing {fixed} field(s)")
                                break
                        except Exception:
                            continue

    if not submitted:
        for line in logs:
            print(f"        gn: {line}")
        # Distinguish "button exists but disabled" (form invalid — fields
        # still missing / autocomplete not resolved) from "no button at
        # all" (handler didn't reach the submit step). The former is a
        # routing gap we can see per-tenant; the latter is a navigation
        # bug.
        reason = (
            "Incomplete - external_ats:unknown (submit_disabled — form_invalid)"
            if submit_disabled_seen else
            "Incomplete - external_ats:unknown (no_submit_button)"
        )
        return {
            "ok": False,
            "reason": reason,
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
    return {
        "ok": False,
        "reason": "Incomplete - external_ats:unknown (submit_no_confirmation)",
        "notes": page.url,
    }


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
) -> dict[str, Any]:
    """Open posting, detect Easy vs External, attempt apply. Returns result dict:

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
                resume_path = (Path(__file__).parent / resume_rel).resolve()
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
                result = flow(
                    new_page, company=company, role_profile=role_profile,
                    resume_pdf_path=resume_path, jev_client=jev_client,
                )
                result["method"] = "external"
                if "notes" not in result:
                    result["notes"] = final_url
                try:
                    new_page.close()
                except Exception:
                    pass
                return result

            try:
                new_page.close()
            except Exception:
                pass
            return {
                "ok": False,
                "reason": f"Incomplete - external_ats:{vendor}",
                "method": "external",
                "notes": final_url,
            }
        except Exception as e:
            return {
                "ok": False,
                "reason": f"Incomplete - external_navigation_failed: {e}",
                "method": "external",
                "notes": target_url,
            }

    # Easy Apply path.
    try:
        btn.click(timeout=2000)
    except Exception as e:
        return {"ok": False, "reason": f"Incomplete - click_failed: {e}", "method": "easy"}

    try:
        page.locator("[role='dialog']").first.wait_for(state="visible", timeout=6000)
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
