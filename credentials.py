"""Secrets + per-vendor credential derivation for account-wall ATSes.

`secrets.json` (gitignored) holds the user's DNI and a password master. This
module reads it, derives a per-vendor password + email alias for use by
the apply handlers, and records each account creation to
`account_credentials.json` (also gitignored) so the user can retrieve the
login later.

Copy `secrets.template.json` to `secrets.json` and fill it in to enable
account-creation + DNI-filling paths. Without `secrets.json` the apply
handlers bail as before (`account_required` / `govt_id_required`) so the
agent never blindly submits empty fields.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

import paths

SECRETS_PATH = paths.SECRETS
CREDENTIALS_PATH = paths.CREDENTIALS
TEMPLATE_PATH = paths.SECRETS_TEMPLATE



class SecretsNotConfigured(Exception):
    """Raised when secrets.json is missing or lacks the needed key."""


def _load_secrets() -> dict[str, Any]:
    if not SECRETS_PATH.exists():
        return {}
    try:
        return json.loads(SECRETS_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def has_dni() -> bool:
    s = _load_secrets()
    return bool((s.get("dni") or "").strip())


def get_dni() -> str:
    s = _load_secrets()
    v = (s.get("dni") or "").strip()
    if not v:
        raise SecretsNotConfigured(
            "DNI missing — set `dni` in secrets.json (copy from secrets.template.json)"
        )
    return v


def get_cuil() -> str:
    s = _load_secrets()
    return (s.get("cuil") or "").strip()


def get_cuit() -> str:
    s = _load_secrets()
    return (s.get("cuit") or "").strip()


def get_passport_number() -> str:
    s = _load_secrets()
    return (s.get("passport_number") or "").strip()


def get_gender() -> str:
    s = _load_secrets()
    return (s.get("gender") or "").strip()


def get_date_of_birth() -> str:
    """ISO date string YYYY-MM-DD, or ''. the user fills this in secrets.json
    to let the agent handle LATAM wizards (HiringRoom / Selenios) that
    gate step 2 on birthday."""
    s = _load_secrets()
    return (s.get("date_of_birth") or "").strip()


def get_nationality() -> str:
    s = _load_secrets()
    return (s.get("nationality") or "Argentina").strip()


def get_document_type() -> str:
    s = _load_secrets()
    return (s.get("document_type") or "DNI").strip()


def get_province() -> str:
    """Province of residence (e.g. 'Buenos Aires')."""
    return (_load_secrets().get("province") or "Buenos Aires").strip()


def get_city() -> str:
    """Localidad / city of residence (e.g. 'Ingeniero Maschwitz')."""
    return (_load_secrets().get("city") or "").strip()


def get_partido() -> str:
    """Partido / department containing the city (e.g. 'Escobar')."""
    return (_load_secrets().get("partido") or "").strip()


def get_address_line1() -> str:
    """Street address (e.g. 'Av. Example 123'). Empty when not set."""
    return (_load_secrets().get("address_line1") or "").strip()


def get_postal_code() -> str:
    """Postal code (e.g. '1623' or CPA 'B1623XXX'). Empty when not set."""
    return (_load_secrets().get("postal_code") or "").strip()


def has_password_master() -> bool:
    s = _load_secrets()
    return bool((s.get("password_master") or "").strip())


def _vendor_slug(company_or_host: str) -> str:
    """Normalize to a short, filename-safe slug — used as a cache key and
    email tag. "PwC Argentina" -> "pwc_argentina". "pwc.wd3.myworkdayjobs.com"
    -> "pwc_wd3_myworkdayjobs_com"."""
    s = (company_or_host or "").strip().lower()
    s = re.sub(r"[^a-z0-9]+", "_", s)
    s = s.strip("_")
    return s[:48] or "unknown"


def vendor_email(company_or_host: str) -> str:
    """The candidate's default address with a +tag per vendor so inbound mail is sortable.

    Gmail treats `<user>+<tag>@gmail.com` as the same mailbox but the
    tag survives into the To: header, so the user can filter per vendor.
    """
    import candidate
    base = candidate.load()["email_default"]
    tag = _vendor_slug(company_or_host)
    local, _, domain = base.partition("@")
    return f"{local}+{tag}@{domain}" if tag and domain else base


def vendor_password(company_or_host: str) -> str:
    """Deterministic per-vendor password derived from the master + slug.

    Shape satisfies the typical enterprise policy:
      - length 16
      - at least one uppercase, lowercase, digit, special char
      - no spaces

    Same input (master + slug) always produces the same password, so a
    re-run on the same posting lands on the same account. If `secrets.json`
    has an override for this vendor, use it verbatim.
    """
    s = _load_secrets()
    slug = _vendor_slug(company_or_host)
    overrides = s.get("password_vendor_overrides") or {}
    if slug in overrides and (overrides[slug] or "").strip():
        return overrides[slug]
    master = (s.get("password_master") or "").strip()
    if not master:
        raise SecretsNotConfigured(
            "password_master missing — set it in secrets.json to enable "
            "account-creation flows (Workday / Avature / iCIMS)"
        )
    raw = f"{master}:{slug}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    # Take the first 12 hex chars, map to an alnum-biased charset, then
    # guarantee the class requirements by appending a known tail.
    body = digest[:12]
    # Replace a few hex chars with uppercase so we definitely hit mixed case.
    body = body[:4] + body[4:8].upper() + body[8:12]
    return f"{body}!Aa9"


def record_created_account(
    vendor_slug_or_host: str, email: str, password: str,
    posting_url: str = "", notes: str = "",
) -> None:
    """Append a created-account row to account_credentials.json."""
    now = datetime.now().isoformat(timespec="seconds")
    rows = []
    if CREDENTIALS_PATH.exists():
        try:
            rows = json.loads(CREDENTIALS_PATH.read_text(encoding="utf-8")) or []
        except Exception:
            rows = []
    rows.append({
        "vendor": _vendor_slug(vendor_slug_or_host),
        "email": email,
        "password": password,
        "posting_url": posting_url,
        "created_at": now,
        "notes": notes,
    })
    CREDENTIALS_PATH.write_text(
        json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8",
    )


def load_created_account(vendor_slug_or_host: str) -> dict[str, Any] | None:
    """Return the most recently recorded account for this vendor, if any."""
    if not CREDENTIALS_PATH.exists():
        return None
    try:
        rows = json.loads(CREDENTIALS_PATH.read_text(encoding="utf-8")) or []
    except Exception:
        return None
    slug = _vendor_slug(vendor_slug_or_host)
    matches = [r for r in rows if r.get("vendor") == slug]
    return matches[-1] if matches else None
