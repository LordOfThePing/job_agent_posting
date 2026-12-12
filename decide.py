"""Decision table: combine Jev answers into skip/apply.

Judgments live in `jev_questions.py`. This module is the code half — the
truth table from CLAUDE.md's skip patterns, applied to a Jev response.

A single function, `should_skip`, returns `(skip, reason)`. `apply_loop.py`
calls it right after `client.system_one(...)`.
"""

from __future__ import annotations

from dataclasses import dataclass

# Defaults from the TypeSafe skill: 0.7 yes, 0.3 no. Raised where a false
# positive would waste an apply slot more than a false negative wastes one.
YES = 0.7


@dataclass(frozen=True)
class Decision:
    skip: bool
    reason: str
    role_profile: str | None  # None when no profile fits


def should_skip(answers) -> Decision:
    """Combine a Jev response's `answers` into a skip/apply decision.

    `answers` is the `.answers` dict from a `client.system_one(...)` call
    with the questions from `jev_questions.posting_screen`.
    """
    # Safe lookup: missing qid -> 0.0, so old-shape test cases still run.
    def n(qid: str) -> float:
        a = answers.get(qid)
        return a.noul if a is not None else 0.0

    # Null case for role profile (companion Noul per TypeSafe skill).
    role_fits = n("role_profile_fits") >= YES
    role_profile = answers["role_profile"].choice if role_fits else None

    # Hard skips — CLAUDE.md skip patterns.
    if n("title_is_lead_or_principal") >= YES:
        return Decision(True, "title is Lead/Principal/Staff/Architect", role_profile)
    if n("requires_five_plus_years") >= YES:
        return Decision(True, "requires 5+ years of experience", role_profile)
    # 4+ years is close to the user's real experience (~3.5 yrs engineering since
    # Apr 2023 at Middlesoft) — apply anyway and be transparent in form fields.
    # Noul kept in the bundle but no longer gates apply.
    if n("niche_enterprise_stack") >= YES:
        return Decision(True, "niche enterprise stack (SAP/COBOL/Pega/Apex)", role_profile)
    if n("is_security_ops_only") >= YES:
        return Decision(True, "security-ops-only specialist role", role_profile)
    if n("is_cloud_infra_only") >= YES:
        return Decision(True, "cloud-infra-only specialist role", role_profile)
    if n("pay_below_1500_usd_monthly") >= YES:
        return Decision(True, "pay below USD 1,500/month", role_profile)
    # On-site-only is no longer a skip on its own — the user will apply to
    # LATAM/US on-site roles. Relocation outside LATAM/US below still skips.
    if n("requires_relocation_outside_latam_us") >= YES:
        return Decision(True, "requires relocation outside LATAM / US", role_profile)
    # Silent on location = give it a shot. We only skip on a positive relocation
    # signal; the companion Noul `confirms_remote_or_located_in_latam_us` is
    # still asked (kept in the question bundle) but no longer gates the apply.
    if n("requires_language_other_than_en_es") >= YES:
        return Decision(True, "requires fluency in a language other than EN/ES", role_profile)

    # Specialist-mismatch conflict resolution: "off-stack Python-only" is
    # correct for most profiles but expected for data_ai, so we suppress
    # that Noul when the chosen profile is data_ai. Same idea for the
    # ML-only Noul: it's a skip for every profile except data_ai.
    if role_profile != "data_ai":
        if n("is_ml_or_mlops_only") >= YES:
            return Decision(True, "ML/MLOps-only specialist role", role_profile)
        if n("off_stack_languages_only") >= YES:
            return Decision(True, "off-stack languages only (Java/Python-only/PHP/Go)", role_profile)

    # No profile fits at all → nothing to tailor; skip.
    if not role_fits:
        return Decision(True, "no role profile fits", role_profile)

    return Decision(False, "apply", role_profile)


# Smoke tests — run `python decide.py` to see the three canonical cases
# resolve the right way. Uses the numbers from the real Jev run captured
# on 2026-11-10 so the table stays honest about actual model output.
if __name__ == "__main__":

    class _A:  # minimal shim: answers[qid].noul / .choice
        def __init__(self, v):
            self.noul = v

        def __init_choice__(self, c):  # unused helper
            self.choice = c

    def _mk(nouls: dict[str, float], choice: str):
        d = {k: _A(v) for k, v in nouls.items()}
        d["role_profile"] = type("Ch", (), {"choice": choice})()
        return d

    cases = [
        (
            "clear fit",
            _mk(
                {
                    "title_is_lead_or_principal": 0.01,
                    "requires_four_plus_years": 0.08,
                    "requires_five_plus_years": 0.02,
                    "is_ml_or_mlops_only": 0.01,
                    "is_cloud_infra_only": 0.01,
                    "is_security_ops_only": 0.01,
                    "off_stack_languages_only": 0.01,
                    "niche_enterprise_stack": 0.02,
                    "is_onsite_only": 0.01,
                    "pay_below_1500_usd_monthly": 0.02,
                    "role_profile_fits": 0.94,
                },
                "fullstack_dotnet",
            ),
        ),
        (
            "clear skip",
            _mk(
                {
                    "title_is_lead_or_principal": 0.99,
                    "requires_four_plus_years": 0.98,
                    "requires_five_plus_years": 0.97,
                    "is_ml_or_mlops_only": 0.01,
                    "is_cloud_infra_only": 0.31,
                    "is_security_ops_only": 0.01,
                    "off_stack_languages_only": 0.82,
                    "niche_enterprise_stack": 0.02,
                    "is_onsite_only": 0.86,
                    "pay_below_1500_usd_monthly": 0.01,
                    "role_profile_fits": 0.93,
                },
                "backend",
            ),
        ),
        (
            "ML-only (data_ai profile -> suppressed)",
            _mk(
                {
                    "title_is_lead_or_principal": 0.02,
                    "requires_four_plus_years": 0.03,
                    "requires_five_plus_years": 0.02,
                    "is_ml_or_mlops_only": 0.78,
                    "is_cloud_infra_only": 0.15,
                    "is_security_ops_only": 0.01,
                    "off_stack_languages_only": 0.77,
                    "niche_enterprise_stack": 0.02,
                    "is_onsite_only": 0.02,
                    "pay_below_1500_usd_monthly": 0.01,
                    "role_profile_fits": 0.93,
                },
                "data_ai",
            ),
        ),
    ]

    for label, ans in cases:
        d = should_skip(ans)
        verdict = "SKIP" if d.skip else "APPLY"
        print(f"{verdict:6s} {label:42s} -> {d.reason}  (profile={d.role_profile})")
