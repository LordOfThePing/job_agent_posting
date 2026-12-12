# Job Agent

Autonomous job-search-and-apply agent for LinkedIn + Indeed, with a Streamlit
dashboard on top. Built on Playwright (attached to a real Chrome via CDP so
LinkedIn's anti-bot path doesn't block it), [TypeSafe / Jev][typesafe] for the
screening calls, and a small routing layer that recognizes 9 ATS vendors
(Greenhouse, Lever, Ashby, SmartRecruiters, Breezy, Teamtailor, Recruitee,
BambooHR, iCIMS/Workday/Oracle HCM detection).

> **This is a reference implementation**, not a plug-and-play tool. It's
> shared publicly so others can crib the ATS-handler patterns, the deterministic
> form-fill layer, and the Jev-driven generic apply. Expect to edit code before
> it runs for you — the "Configure" section below lists every file you need to
> touch.

> **⚠️ Terms-of-service notice.** Automated applying is against the ToS of
> LinkedIn, Indeed, and most ATSes. Running this risks your accounts. Use for
> research, personal study, or at your own risk; do not use it in a way that
> impersonates other people.

[typesafe]: https://github.com/anthropics/typesafe-sdk

## What it does

- **Searches** LinkedIn (and Indeed) via guest API using queries you define in
  `config.json`.
- **Screens** each posting with Jev (lead/principal / years-required / stack
  mismatch / pay / location / language) and a deterministic `decide.should_skip`
  truth table.
- **Dedupes** against `job_tracker.json` using the policy in `APPLICATION_POLICY.md`.
- **Applies** via LinkedIn Easy Apply or the posting's external ATS, with
  fallbacks for `vendor=unknown` driven by Jev.
- **Logs** each outcome to `job_tracker.json` + `.xlsx` and emits a per-run
  JSONL to `runs/<timestamp>.jsonl` for the Streamlit history view.
- **Pauses**, never silent-submits, when it hits CAPTCHAs (interactive v2 /
  hCaptcha), account walls (Workday / iCIMS / Oracle HCM), or government-ID
  fields it doesn't have in `secrets.json`.

## Run the whole app

### 1. Install

```bash
pip install -r requirements.txt
python -m playwright install chromium
```

Set your TypeSafe API key in a `.env` file at the repo root — `run.py` and
`apply_loop.py` refuse to start without it:

```
TYPESAFE_API_KEY=sk-...
```

([TypeSafe / Jev][typesafe] is the typed-question SDK used for posting
screening and field classification.)

### 2. Configure (required — none of these work out of the box)

Copy the templates and fill in your data:

```bash
cp secrets.template.json secrets.json
cp base_resume.template.json base_resume.json
```

Then open each of these and replace the placeholders:

| File                      | What to change                                                          |
| ------------------------- | ----------------------------------------------------------------------- |
| `apply.py`                | The `CANDIDATE` dict (name, emails, phone, LinkedIn/GitHub URLs, etc.)  |
| `credentials.py`          | `_CANDIDATE_EMAIL_BASE` (your Gmail base used for +tag vendor aliases)  |
| `secrets.json`            | `dni` / `passport_number` / `password_master` for account-wall ATSes    |
| `base_resume.json`        | Your full resume content — consumed by `resume_generator.py`            |
| `config.json`             | `search_runs` queries, daily cap, excluded companies, role profiles     |

Also tune per-role salary floors in `apply.py` (`SALARY_EXPECTATION_USD_MONTHLY`)
and cover-letter copy in `_COVER_LETTER_VARIANTS` / `_ROLE_PHRASES`.

### 3. Provide at least one resume PDF

You have two options:

**Easy path — drop a single PDF.** Put `Resume.pdf` in the repo root. Every
`role_profile` will fall back to it when the per-role PDF is missing. Good
for a quick trial run.

```
job_agent_posting/
├── Resume.pdf             ← your pre-built resume, any format
├── apply.py
└── ...
```

**Full path — generate per-role PDFs from `base_resume.json`.** Fill in
`base_resume.json` (copied from the template) and run:

```bash
python resume_generator.py --role fullstack_dotnet --no-track
python resume_generator.py --role fullstack_dotnet --lang es --no-track
# ...one per role_profile you plan to use
```

Generated PDFs land in `tailored_resumes/Resume_<Role>.pdf` and get picked
up automatically.

### 4. Launch the dashboard (recommended)

```bash
streamlit run streamlit_app.py
```

Opens at http://localhost:8501. Kick off a dry or live run, watch the log +
per-posting fit/decision table stream live, browse past runs under `runs/`,
and triage `Incomplete` rows with the HTML + screenshot captures.

### 5. Or run from the CLI

```bash
python run.py                       # all enabled queries, dry (no applies)
python run.py "AI Engineer"         # one query, dry
python run.py --live                # all queries, actually apply
python run.py --live "AI Engineer"  # one query, actually apply
python run.py --retry-incompletes   # retry today's Incomplete rows
```

### Useful side commands

```bash
python incompletes_report.py                    # triage Incomplete rows
python debug_apply.py <tracker_id>              # retry a single posting
python check_company.py "Acme" --role-profile backend
```

## Attaching Playwright to your Chrome

LinkedIn blocks fresh Playwright profiles, so `browser.py` attaches to a real
Chrome window over the CDP (Chrome DevTools Protocol) port and reuses a
persistent, repo-local profile at `.chrome-profile/` (gitignored).

**On Windows**, `browser.py` auto-launches Chrome from its usual install path
with the right flags — you don't need to do anything manually. The first time
you run a live flow, a blank Chrome window opens; sign in to LinkedIn by hand
once and future runs reuse the session.

**On macOS**, start Chrome yourself before the first run:

```bash
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  --remote-debugging-port=9222 \
  --user-data-dir="$PWD/.chrome-profile" \
  --no-first-run --no-default-browser-check
```

**On Linux:**

```bash
google-chrome \
  --remote-debugging-port=9222 \
  --user-data-dir="$PWD/.chrome-profile" \
  --no-first-run --no-default-browser-check
```

Then sign in to LinkedIn in that window once. `browser.py` connects to
`http://localhost:9222` and uses the first context/page. See `CDP_PORT` and
`CHROME_PATHS` in `browser.py` to customize.

## Project layout

```
apply.py              — vendor-specific apply flows (9 ATSes + Easy Apply + generic)
apply_loop.py         — long-running worker loop
browser.py            — Playwright-over-CDP setup, Chrome attach
check_company.py      — duplicate-application guard (see APPLICATION_POLICY.md)
config.json           — run settings (search queries, cap, filters)
credentials.py        — per-vendor password + email alias derivation
debug_apply.py        — reapply a single posting with the tab kept open
decide.py             — truth-table on top of Jev's answers
incompletes_report.py — triage surface for Incomplete rows
jev_questions.py      — the TypeSafe question bundle for screening
login.py              — LinkedIn sign-in state check
resume_generator.py   — render tailored_resumes/*.pdf from base_resume.json
run.py                — the orchestrator
search.py             — LinkedIn guest-search API client
streamlit_app.py      — the dashboard
tracker.py            — job_tracker.{json,xlsx} writer
```

## Caveats

- The public tree is kept in sync from a separate private repo via a scrub
  script, so the two can drift between releases.
- Cover-letter templates, `_ROLE_PHRASES`, and `SALARY_EXPECTATION_USD_MONTHLY`
  in `apply.py` are all seeded with a .NET / TypeScript / Python background.
  Edit them to your stack and rates.
- Vendor flows are tuned against LATAM / US / EU English + Spanish postings.
  Portuguese / German are covered in the apply-vocabulary regex but less tested.
- Workday / Oracle HCM / iCIMS detect-and-bail (`account_required`) rather
  than auto-creating accounts without explicit `secrets.json` opt-in.
- Streamlit dashboard runs clean with only `Resume.pdf` in the root — you
  don't need to touch `base_resume.json` just to try it out.

## License

MIT — see [LICENSE](./LICENSE).
