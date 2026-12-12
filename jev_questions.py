"""Jev (TypeSafe System One) question definitions.

Single place for every question the job-apply loop asks. Keep wording here;
decision logic (how to combine answers into skip/apply/pause) lives in code
in `apply_loop.py`, not in question text.

Each public builder returns a `(state, questions)` tuple ready to pass to
`client.system_one(state=state, questions=questions)`.
"""

from __future__ import annotations

from typing import Any

from typesafe_sdk import Choice, Noul, NoulCriteria

ROLE_PROFILES: dict[str, str] = {
    "fullstack_dotnet": "The role centers on .NET / C# with web frontend (TypeScript, React, Angular, or similar) across the full stack.",
    "backend": "The role is backend-only: APIs, services, databases. Any stack.",
    "devops": "The role is DevOps, SRE, platform engineering, CI/CD, or cloud infrastructure as its main focus.",
    "data_ai": "The role is data engineering, machine learning, LLM / AI engineering, or NLP as its main focus.",
    "web_dev": "The role is web development without a strong .NET requirement: Node, Python web, PHP, Ruby, or JS/TS-first stacks.",
    "ux_ui": "The role is UI/UX design, product design, or front-end work defined primarily by design output.",
    "game_dev": "The role is game development (Unity, Unreal, game engines, gameplay programming).",
    "computer_engineering": "The role is embedded systems, firmware, hardware-adjacent engineering, or low-level systems.",
    "computer_security": "The role is cybersecurity, appsec, pentesting, or security engineering as its main focus.",
}


def posting_screen(title: str, description: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Judgments on a single job posting.

    Returns the state + a bundle of atomic Nouls covering every skip rule from
    CLAUDE.md, plus a role-profile Choice with its companion Noul. `apply_loop.py`
    reads the answers and decides skip vs. apply.
    """
    state = {"posting": {"title": title, "description": description}}
    questions = {
        # Seniority / years of experience filters (CLAUDE.md skip patterns).
        "title_is_lead_or_principal": Noul(
            instructions=(
                "Does `posting.title` indicate a Lead, Principal, Staff, "
                "Architect, Director, VP, or Head-of-something level role?"
            ),
            criteria=NoulCriteria(
                true=(
                    "The title contains Lead, Principal, Staff, Architect, "
                    "Director, VP, Vice President, Head of, CTO, CIO, "
                    "Manager (when hiring is for a management role), or an "
                    "equivalent seniority marker."
                ),
                false=(
                    "The title is for an individual-contributor engineer "
                    "role at Junior, Semi-Senior, or Senior level with no "
                    "management-level marker."
                ),
            ),
        ),
        "requires_four_plus_years": Noul(
            instructions=(
                "Does `posting.description` state that the role requires 4 "
                "or more years of professional experience?"
            ),
        ),
        "requires_five_plus_years": Noul(
            instructions=(
                "Does `posting.description` state that the role requires 5 "
                "or more years of professional experience?"
            ),
        ),

        # Specialist mismatches (CLAUDE.md skip patterns).
        "is_ml_or_mlops_only": Noul(
            instructions=(
                "Is `posting.description` for a role that is exclusively "
                "machine learning or MLOps, with no general backend or "
                "full-stack component?"
            ),
        ),
        "is_cloud_infra_only": Noul(
            instructions=(
                "Is `posting.description` for a role that is exclusively "
                "cloud infrastructure or platform engineering, with no "
                "application-level software work?"
            ),
        ),
        "is_security_ops_only": Noul(
            instructions=(
                "Is `posting.description` for a role that is exclusively "
                "security operations, SOC, or incident response, with no "
                "software engineering component?"
            ),
        ),
        "off_stack_languages_only": Noul(
            instructions=(
                "Does `posting.description` require Java, PHP, Go, or "
                "Python-only as the main language, with no mention of "
                ".NET / C#, TypeScript, or React as acceptable?"
            ),
        ),
        "niche_enterprise_stack": Noul(
            instructions=(
                "Does `posting.description` center on a niche enterprise "
                "stack such as SAP ABAP, Mainframe COBOL, Pega, Oracle "
                "Forms, or Salesforce Apex?"
            ),
        ),

        # Location and comp filters.
        "is_onsite_only": Noul(
            instructions=(
                "Does `posting.description` require working on-site, with "
                "no remote or hybrid option?"
            ),
        ),
        "confirms_remote_or_located_in_latam_us": Noul(
            instructions=(
                "Does `posting` explicitly confirm that the role is EITHER "
                "(a) fully remote and open to candidates based in Argentina "
                "or LATAM, OR (b) located on-site or hybrid in a LATAM "
                "country or the United States?"
            ),
            criteria=NoulCriteria(
                true=(
                    "The posting clearly states 'remote', '100% remote', "
                    "'work from anywhere', 'LATAM', 'Argentina', or names "
                    "a specific US / LATAM city or country as the location."
                ),
                false=(
                    "The posting is silent on location, uses vague terms "
                    "like 'flexible' without naming a region, or names a "
                    "location outside LATAM and the US."
                ),
            ),
        ),
        "requires_relocation_outside_latam_us": Noul(
            instructions=(
                "Does `posting` require physical presence (on-site or "
                "hybrid) in a country outside LATAM and outside the United "
                "States, with no fully-remote option available for "
                "candidates based in Argentina?"
            ),
            criteria=NoulCriteria(
                true=(
                    "The posting names a city or country in Europe, Asia, "
                    "Oceania, Africa, or anywhere outside LATAM and the "
                    "US, AND requires on-site or hybrid presence there."
                ),
                false=(
                    "The posting is fully remote, or the on-site/hybrid "
                    "location is in LATAM or the United States."
                ),
            ),
        ),
        "requires_language_other_than_en_es": Noul(
            instructions=(
                "Does `posting.description` require professional-level "
                "fluency in a language other than English or Spanish "
                "(for example German, French, Portuguese native, Dutch, "
                "Italian, Japanese)?"
            ),
            criteria=NoulCriteria(
                true=(
                    "The posting explicitly requires fluent, native, "
                    "C1/C2, or 'sehr gute' / 'tres bonnes' level of a "
                    "language that is not English or Spanish."
                ),
                false=(
                    "The posting mentions only English and/or Spanish, "
                    "or lists another language as a nice-to-have, or "
                    "mentions no language requirement at all."
                ),
            ),
        ),
        "pay_below_1500_usd_monthly": Noul(
            instructions=(
                "Does `posting.description` state a salary that is below "
                "USD 1,500 per month (or the local-currency equivalent)?"
            ),
            criteria=NoulCriteria(
                true="The posting names a salary clearly under USD 1,500/month.",
                false="The posting names no salary, or the salary is at or above USD 1,500/month.",
            ),
        ),

        # Role profile selection (companion Noul for the null case per skill guidance).
        "role_profile_fits": Noul(
            instructions=(
                "Does `posting` fit any of these role profiles: "
                f"{', '.join(ROLE_PROFILES.keys())}? "
                "Fit means a candidate targeting that profile would be a "
                "reasonable applicant."
            ),
        ),
        "role_profile": Choice(
            instructions=(
                "Which role profile best matches `posting`? Pick the single "
                "closest match even if the fit is weak; code will ignore "
                "this answer when `role_profile_fits` is below threshold."
            ),
            criteria=ROLE_PROFILES,
        ),
    }
    return state, questions


FIELD_CATEGORIES: dict[str, str] = {
    "unknown": "The field does not match any of the other categories, or there isn't enough information in the label to classify it.",
    "name_full": "A single input asking for the candidate's full name (not split into first/last).",
    "name_first": "An input asking for the candidate's first / given name only.",
    "name_last": "An input asking for the candidate's last / family / surname only.",
    "email": "An input asking for the candidate's email address.",
    "phone": "An input asking for the candidate's phone or mobile number.",
    "linkedin_url": "A field asking for the candidate's LinkedIn profile URL.",
    "github_url": "A field asking for the candidate's GitHub (or GitLab / Bitbucket) profile URL.",
    "portfolio_url": "A field asking for the candidate's portfolio, personal website, or other professional URL.",
    "country": "A field asking for the country the candidate lives in or is based in.",
    "city": "A field asking for the candidate's current city (not a full address).",
    "location_full": "A field asking for the candidate's location as a single string combining city and country.",
    "salary_expectation": "A field asking for the candidate's desired, expected, or target salary / compensation / pay.",
    "years_experience": "A field asking how many years of professional experience the candidate has in general, not tied to a specific technology, framework, cloud provider, or tool.",
    "tech_yoe": "A field asking how many years of experience the candidate has with a specific technology, framework, language, cloud provider, or tool (e.g. 'Years with Kafka', 'React experience', 'How long have you used AWS?').",
    "english_level": "A field asking the candidate's level or proficiency in English.",
    "notice_period": "A field asking how much notice the candidate needs to give their current employer before starting.",
    "relocation_willingness": "A field asking whether the candidate is willing to relocate (move to another city / country).",
    "work_auth_us": "A field asking whether the candidate is authorized / eligible to work in the United States.",
    "work_auth_eu": "A field asking whether the candidate is authorized / eligible to work in the European Union (or a specific EU country, or the UK).",
    "work_auth_latam": "A field asking whether the candidate is authorized / eligible to work in a Latin America country (Argentina, Brazil, Mexico, etc.).",
    "visa_sponsorship_us": "A field asking whether the candidate needs / will require visa sponsorship to work in the United States.",
    "cover_letter": "A textarea asking for a cover letter, motivation, or a short 'why this role' message.",
    "pronouns": "A field asking for the candidate's pronouns.",
    "gender": "A field asking for the candidate's gender identity.",
    "race_ethnicity": "A field asking for the candidate's race or ethnicity (EEO / diversity question).",
    "veteran_status": "A field asking whether the candidate is a military veteran (US EEO question).",
    "disability_status": "A field asking whether the candidate has a disability (US EEO question).",
    "agree_terms": "A checkbox / toggle asking the candidate to agree to terms of service, privacy policy, or data processing.",
    "follow_opt_in": "A checkbox / toggle asking whether the candidate wants to follow the company / subscribe to a talent newsletter.",
}


def classify_form_fields(
    fields: list[dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Batch-classify unknown form controls into categories.

    `fields` is a list of {label, input_type, options?} dicts gathered by the
    form scanner for controls that the deterministic routing couldn't name.
    Each entry gets one Choice keyed `f{i}` so the caller can zip answers
    back to the original locators.
    """
    state = {"fields": fields}
    questions: dict[str, Any] = {}
    for i in range(len(fields)):
        questions[f"f{i}"] = Choice(
            instructions=(
                f"Look at `fields[{i}]`. Its `label` is the text the form "
                "shows next to the control, `input_type` is the kind of "
                "control (select / radio / textarea / text / number / url / "
                "checkbox), and `options` (when present) lists the choices "
                "for a select or radio group. Which category best describes "
                "what the form is asking for in this field? Pick 'unknown' "
                "only when nothing else fits."
            ),
            criteria=FIELD_CATEGORIES,
        )
    return state, questions


YOE_BUCKETS: dict[str, str] = {
    "0": (
        "The candidate has no experience with the technology this field asks "
        "about, AND no close transferable experience from a sibling technology "
        "they have used (similar paradigm, same stack family, same ecosystem)."
    ),
    "1": (
        "The candidate does not have direct experience with this specific "
        "technology, but has about one year of transferable experience from a "
        "close sibling (same paradigm or ecosystem) that would let them pick "
        "it up quickly."
    ),
    "2": (
        "The candidate has about two years of experience, either directly or "
        "via a very close equivalent they have used regularly."
    ),
    "3": (
        "The candidate has about three years of experience with this "
        "technology, directly or through a close equivalent used as a daily "
        "driver."
    ),
    "4": (
        "The candidate has about four years of experience with this "
        "technology or a direct equivalent — matching their total time in the "
        "field."
    ),
    "5+": (
        "The candidate has five or more years of direct, continuous experience "
        "with this specific technology."
    ),
}


def tech_yoe_estimate(
    field_labels: list[str],
    candidate: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Estimate years-of-experience for technology-specific YOE fields.

    `candidate` is a compact profile the caller builds from `base_resume.json`
    (languages, frameworks, cloud providers, databases — plus total engineer
    years). The model picks a bucket per field, considering transferable
    experience from the candidate's actual stack when they haven't used the
    exact technology being asked about.

    Returns a state + questions ready for `client.system_one`. Each field
    gets a Choice keyed `f{i}` matching the order of `field_labels`.
    """
    state = {
        "candidate": candidate,
        "fields": [{"label": lbl} for lbl in field_labels],
    }
    questions: dict[str, Any] = {}
    for i in range(len(field_labels)):
        questions[f"f{i}"] = Choice(
            instructions=(
                f"Look at `fields[{i}].label` — a form field asking the "
                "candidate how many years of experience they have with a "
                "specific technology, framework, language, or tool. "
                "Using the candidate's actual experience in `candidate` "
                "(languages, backend / frontend / cloud / database / tooling "
                "skills, and `years_as_engineer` as the ceiling on direct "
                "experience with anything), pick the bucket that best "
                "describes a plausible, honestly-defendable answer. When the "
                "candidate hasn't used the exact technology but has a close "
                "sibling in their stack (e.g. they know C# and the field "
                "asks about Java; they know Angular and the field asks "
                "about React; they know Azure and the field asks about AWS), "
                "pick the bucket that reflects the transferable value — not "
                "zero. Pick 0 only when there is no close sibling."
            ),
            criteria=YOE_BUCKETS,
        )
    return state, questions


def workana_proposal_screen(proposal_text: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Pre-submit check for Workana proposals.

    Workana blocks proposals that mention contact details or invite off-platform
    work. These are the two documented pitfalls in CLAUDE.md.
    """
    state = {"proposal": proposal_text}
    questions = {
        "mentions_contact_info": Noul(
            instructions=(
                "Does `proposal` mention an email address, phone number, "
                "WhatsApp, Telegram, or any other direct contact channel?"
            ),
        ),
        "invites_off_platform": Noul(
            instructions=(
                "Does `proposal` suggest moving the conversation, work, "
                "or payment off the Workana platform?"
            ),
        ),
    }
    return state, questions
