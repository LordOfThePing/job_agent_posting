# Job Agent

Autonomous job-search-and-apply agent for LinkedIn + Indeed, with a Streamlit
dashboard, an attached-real-Chrome browser (via CDP, so LinkedIn's anti-bot
doesn't block it), and vendor-specific apply flows for Greenhouse, Lever,
Ashby, SmartRecruiters, Breezy, Teamtailor, Recruitee, BambooHR, iCIMS,
Workday, plus a generic fallback driven by [TypeSafe / Jev][typesafe] when
the deterministic rules don't know a field.

> **⚠️ Terms-of-service notice.** Automated applying is against the ToS of
> LinkedIn, Indeed, and most ATSes. Running this risks your accounts. Use for
> research, personal study, or at your own risk; do not use it in a way that
> impersonates other people.

[typesafe]: https://github.com/anthropics/typesafe-sdk

## What it does

- **Searches** LinkedIn (and Indeed) via guest API using queries you define
  in `config.json`.
- **Screens** each posting against a deterministic rules table
  (`screen_rules.py`) and — optionally, if `use_jev=true` — against Jev's
  typed questions for the fuzzier judgment calls.
- **Dedupes** against the tracker using the policy in `APPLICATION_POLICY.md`.
- **Applies** via LinkedIn Easy Apply or the posting's external ATS. Unknown
  fields are deferred to Jev for classification; known-but-unanswered
  questions get stored in `learnings.json` and the "Needs you" tab in the UI.
- **Logs** each outcome to `job_tracker.json` + `.xlsx` and a per-run JSONL
  under `runs/` for the History view.
- **Pauses**, never silent-submits, on interactive CAPTCHAs, account walls
  (Workday / iCIMS / Oracle HCM), or government-ID fields it doesn't have in
  `secrets.json`.

## Architecture: code vs. data

Code and personal data are kept apart. The code folder (this repo) has no
personal information. On first run, the agent creates a **data folder** and
seeds it from the templates shipped here. By default:

| OS      | Data folder                                          |
| ------- | ---------------------------------------------------- |
| Windows | `%APPDATA%\JobAgent`                                 |
| macOS   | `~/Library/Application Support/JobAgent`             |
| Linux   | `$XDG_DATA_HOME/job-agent` (default `~/.local/share/job-agent`) |

Override with:
- `JOB_AGENT_DATA` environment variable, **or**
- A `data_dir.txt` file in the code folder containing one line, a path (use `.`
  to keep data in the repo folder itself).

See `paths.py`.

Inside the data folder:

```
<data folder>/
├── profile.json              ← who you are (name, phone, emails, work auth)
├── secrets.json              ← DNI / passport / password master
├── base_resume.json          ← resume content (used by resume_generator.py)
├── config.json               ← search queries, daily cap, filters
├── job_tracker.json / .xlsx  ← application log
├── learnings.json            ← taught answers to custom-question labels
├── tailored_resumes/*.pdf    ← one per role_profile
├── runs/<slug>.jsonl         ← per-run artifacts
├── .env                      ← TYPESAFE_API_KEY=sk-...
└── .chrome-profile/          ← persistent LinkedIn session
```

## Run the whole app

### 1. Install

```bash
pip install -r requirements.txt
python -m playwright install chromium
```

### 2. Fill in your profile

The first `python` import of any module creates the data folder and seeds
`config.json` from the template. Copy the remaining templates and fill them in:

```bash
# Figure out where your data folder is (first line = path)
python paths.py

# From the repo folder, into your data folder:
cp profile.template.json  "$(python paths.py)/profile.json"
cp secrets.template.json  "$(python paths.py)/secrets.json"
```

Then edit `profile.json`, `secrets.json`, and `config.json` in that folder.
`profile.json` fields that are empty fall back to `base_resume.json → personal`
where available.

Set your TypeSafe API key in `.env` inside the data folder (not the code
folder):

```
TYPESAFE_API_KEY=sk-...
```

### 3. Provide at least one resume PDF

Two options:

**Easy path — drop one PDF.** Put a single `Resume.pdf` in your data folder.
It's used for every `role_profile` when the per-role tailored PDF is missing.

**Full path — generate per-role PDFs from `base_resume.json`.** Fill in
`base_resume.json` (create it in your data folder; take the fields from a
real resume) and run:

```bash
python resume_generator.py --role fullstack_dotnet --no-track
python resume_generator.py --role fullstack_dotnet --lang es --no-track
# ...one per role_profile you plan to use
```

### 4. Sign in once

```bash
python login.py
```

Opens the attached Chrome window. Sign in to LinkedIn by hand; the session
persists in `.chrome-profile/` inside the data folder.

### 5. Launch the dashboard

```bash
streamlit run streamlit_app.py
```

Opens at http://localhost:8501. Tabs: Overview, Run Agent, Applications,
Learn, Needs you, Settings.

### Or run from the CLI

```bash
python run.py                       # all enabled queries, dry (no applies)
python run.py "AI Engineer"         # one query, dry
python run.py --live                # all queries, actually apply
python run.py --retry-incompletes   # retry today's Incomplete rows
python debug_apply.py <id>          # retry one tracker entry
python incompletes_report.py        # triage surface
python check_company.py "Acme" --role-profile backend
```

## Attaching Playwright to your Chrome

`browser.py` attaches to a real Chrome window over CDP (`http://localhost:9222`)
and reuses the persistent profile at `<data folder>/.chrome-profile/`.

**On Windows**, `browser.py` auto-launches Chrome from its usual install path
with the right flags — you don't need to do anything.

**On macOS / Linux**, launch Chrome yourself before the first run:

```bash
# macOS
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" \
  --remote-debugging-port=9222 \
  --user-data-dir="$(python paths.py)/.chrome-profile" \
  --no-first-run --no-default-browser-check

# Linux
google-chrome \
  --remote-debugging-port=9222 \
  --user-data-dir="$(python paths.py)/.chrome-profile" \
  --no-first-run --no-default-browser-check
```

Then sign in to LinkedIn once in that window.

## Project layout (code folder)

```
run.py                — orchestrator entry point
apply.py              — vendor-specific apply flows (9+ ATSes + Easy Apply + generic)
apply_loop.py         — long-running worker loop
browser.py            — Playwright-over-CDP attach, auto-launch Chrome
candidate.py          — profile.json loader, cover-letter templates, salary tables
check_company.py      — duplicate-application guard
credentials.py        — per-vendor password + email alias derivation
debug_apply.py        — reapply a single posting with the tab kept open
decide.py             — truth-table on top of screen_rules + Jev
human_wait.py         — small randomized delays to look human
incompletes_report.py — Incomplete triage surface
jev_questions.py      — TypeSafe typed questions for screening + field class.
learnings.py          — taught answers cache (label → answer)
llm.py                — thin OpenAI/Anthropic client used by teach_chat
login.py              — LinkedIn sign-in check + prompt
paths.py              — data folder resolver + template seeding
resume_generator.py   — render tailored_resumes/*.pdf from base_resume.json
retry_queue.py        — scheduled retries after rate limits / auth expiry
screen_rules.py       — deterministic skip rules (titles, YOE, specialist)
search.py             — LinkedIn guest-search API client
streamlit_app.py      — dashboard entrypoint
teach_chat.py         — conversational "teach me X" page backend
tracker.py            — job_tracker.{json,xlsx} writer + status updates
ui_actions.py         — Streamlit callbacks (start/stop runs, retries)
ui_data.py            — Streamlit read-side helpers
usage.py              — LLM token/$ tracking
app_pages/*           — Streamlit multipage views
```

## Caveats

- The public tree is mirrored from a separate private repo via a scrub
  script, so it may lag behind the private by one release.
- Cover-letter templates in `candidate.py` are seeded with a .NET /
  TypeScript / Python background. Adjust `_ROLE_PHRASES` and `stack_summary`
  for your voice.
- Vendor flows are tuned against LATAM / US / EU English + Spanish postings.
  Portuguese / German are covered in the apply-vocabulary regex but less
  tested.
- Workday / Oracle HCM / iCIMS account-create flows require
  `password_master` + `secrets.json` opt-in; otherwise they detect and bail
  with `account_required`.
- Streamlit dashboard runs clean with only a `Resume.pdf` in the data
  folder; you don't need to fill `base_resume.json` just to try it out.

## License

MIT — see [LICENSE](./LICENSE).
