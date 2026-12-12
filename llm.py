"""Optional LLM tier (Jev). Off by default: the agent runs on code rules.

Turn it on with `"use_jev": true` in config.json plus TYPESAFE_API_KEY in the
data folder's .env. When it is off, or the key or the SDK is missing,
`jev_client()` yields None and every caller falls back to code:
screening -> screen_rules.py, form fields -> rules + taught answers (an
unknown field ends in "needs you"), years per technology -> the resume.

    with llm.jev_client() as client:   # TypeSafeClient or None
        ...
"""

from __future__ import annotations

import contextlib
import json
import os
from typing import Any, Iterator

import paths


def jev_enabled() -> bool:
    try:
        cfg = json.loads(paths.CONFIG.read_text(encoding="utf-8"))
    except Exception:
        cfg = {}
    return bool(cfg.get("use_jev", False))


def jev_status() -> str:
    """One line for logs and the app: why Jev is on or off."""
    if not jev_enabled():
        return "off (use_jev is false in config.json): code rules only"
    if not os.getenv("TYPESAFE_API_KEY"):
        return "off (TYPESAFE_API_KEY missing in .env): code rules only"
    try:
        import typesafe_sdk  # noqa: F401
    except Exception:
        return "off (typesafe_sdk not installed): code rules only"
    return "on: code rules first, Jev for what they can't answer"


@contextlib.contextmanager
def jev_client() -> Iterator[Any]:
    if not jev_status().startswith("on"):
        yield None
        return
    from typesafe_sdk import TypeSafeClient
    with TypeSafeClient() as client:
        yield client
