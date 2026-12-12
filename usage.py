"""How the agent decided things: code rules first, then Jev, Claude last.

the user's priority (2026-12-02): reduce LLM tokens. Every decision point
records which tier answered it, so the app can show how much is already
handled by code and where Jev / Claude are still needed.

Tiers / kinds:
    rule        answered by code (built-in rules, taught answers, caches)
    jev         one Jev (system_one) call
    claude      one Claude call (the Learnings chat, `claude -p`)

Append-only JSONL (runs/llm_usage.jsonl, gitignored) so parallel processes
never overwrite each other's counts.
"""
from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

import paths
PATH = paths.RUNS_DIR / "llm_usage.jsonl"


def record(tier: str, where: str, n: int = 1) -> None:
    """tier: rule | jev | claude. where: short site name, e.g. 'screen',
    'form_field', 'heal', 'teach_chat'."""
    try:
        PATH.parent.mkdir(parents=True, exist_ok=True)
        with PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"t": datetime.now().isoformat(timespec="seconds"),
                                "tier": tier, "where": where, "n": int(n)}) + "\n")
    except Exception:
        pass


def summary(days: int = 14) -> dict:
    """{'tiers': Counter(tier->n), 'by_where': {where: Counter(tier->n)}}."""
    since = datetime.now() - timedelta(days=days)
    tiers: Counter = Counter()
    by_where: dict[str, Counter] = {}
    try:
        lines = PATH.read_text(encoding="utf-8").splitlines()
    except Exception:
        lines = []
    for ln in lines:
        try:
            e = json.loads(ln)
            if datetime.fromisoformat(e["t"]) < since:
                continue
        except Exception:
            continue
        tiers[e["tier"]] += e.get("n", 1)
        by_where.setdefault(e.get("where", "?"), Counter())[e["tier"]] += e.get("n", 1)
    return {"tiers": tiers, "by_where": by_where}
