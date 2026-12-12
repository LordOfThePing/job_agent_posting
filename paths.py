"""Where the user's data lives, kept apart from the code.

The code folder holds no personal data. Everything a user creates — profile,
secrets, resume, tracker, learnings, run artifacts, the Chrome profile —
lives in one data folder, chosen in this order:

1. `JOB_AGENT_DATA` environment variable.
2. `data_dir.txt` next to the code (gitignored): one line, a path; relative
   paths are taken from the code folder. A personal checkout that keeps its
   data in the repo folder holds `.` here.
3. The platform's per-user app-data folder:
   Windows  %APPDATA%\\JobAgent
   macOS    ~/Library/Application Support/JobAgent
   Linux    $XDG_DATA_HOME/job-agent (default ~/.local/share/job-agent)

Templates (`*.template.json`) stay in the code folder; `ensure_data_dir()`
copies the ones a fresh install needs.
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

CODE_DIR = Path(__file__).resolve().parent


def _default_data_dir() -> Path:
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "JobAgent"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "JobAgent"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "job-agent"


def _resolve_data_dir() -> Path:
    env = (os.environ.get("JOB_AGENT_DATA") or "").strip()
    if env:
        return Path(env).expanduser().resolve()
    pointer = CODE_DIR / "data_dir.txt"
    if pointer.exists():
        txt = pointer.read_text(encoding="utf-8").strip()
        if txt:
            p = Path(txt).expanduser()
            return (p if p.is_absolute() else CODE_DIR / p).resolve()
    return _default_data_dir()


DATA_DIR = _resolve_data_dir()

# User files
CONFIG = DATA_DIR / "config.json"
PROFILE = DATA_DIR / "profile.json"
SECRETS = DATA_DIR / "secrets.json"
CREDENTIALS = DATA_DIR / "account_credentials.json"
RESUME_JSON = DATA_DIR / "base_resume.json"
CAREER_NOTES = DATA_DIR / "career_notes.md"
TRACKER = DATA_DIR / "job_tracker.json"
TRACKER_XLSX = DATA_DIR / "job_tracker.xlsx"
LEARNINGS = DATA_DIR / "learnings.json"
LEARNINGS_MD = DATA_DIR / "LEARNINGS.md"
ENV_FILE = DATA_DIR / ".env"
RUN_LOG = DATA_DIR / "run.log"
RESUMES_DIR = DATA_DIR / "tailored_resumes"
RUNS_DIR = DATA_DIR / "runs"
CHROME_PROFILE = DATA_DIR / ".chrome-profile"

# Templates shipped with the code
CONFIG_TEMPLATE = CODE_DIR / "config.template.json"
PROFILE_TEMPLATE = CODE_DIR / "profile.template.json"
SECRETS_TEMPLATE = CODE_DIR / "secrets.template.json"


def data_path(rel: str | Path) -> Path:
    """Resolve a path stored relative to the data folder (e.g. a tracker
    row's `resume_pdf`); absolute paths pass through."""
    p = Path(rel)
    return p if p.is_absolute() else DATA_DIR / p


def rel_to_data(p: Path) -> str:
    """Path relative to the data folder with forward slashes, for storing."""
    try:
        return str(Path(p).resolve().relative_to(DATA_DIR)).replace("\\", "/")
    except Exception:
        return str(p)


def upload_resume(lang: str = "en") -> Path:
    """The fixed-name resume copy uploaded to job forms ("<Name>_Resume.pdf",
    Spanish: "<Name>_CV.pdf"). Recruiters see this file name."""
    import candidate  # local: candidate imports paths
    suffix = "CV" if lang == "es" else "Resume"
    return DATA_DIR / f"{candidate.file_prefix()}_{suffix}.pdf"


def ensure_data_dir() -> Path:
    """Create the data folder and seed config.json from its template."""
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RUNS_DIR.mkdir(exist_ok=True)
    if not CONFIG.exists() and CONFIG_TEMPLATE.exists():
        shutil.copyfile(CONFIG_TEMPLATE, CONFIG)
    return DATA_DIR


def load_env() -> None:
    """Load `.env` from the data folder (API keys), then the code folder."""
    try:
        from dotenv import load_dotenv
    except Exception:
        return
    load_dotenv(ENV_FILE)
    load_dotenv(CODE_DIR / ".env")


ensure_data_dir()


if __name__ == "__main__":
    print(DATA_DIR)
