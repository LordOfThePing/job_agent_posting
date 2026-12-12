"""Conversational teaching: the user talks about his career, Claude proposes
answers for the questions the agent couldn't answer and asks back when it
needs more. Uses the local Claude Code CLI (`claude -p`), so no API key.

Nothing is saved automatically: the UI shows the proposed answers and the user
picks which ones to teach. Free-text facts he shares are appended to
career_notes.md (gitignored) and fed into every later conversation.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent
import paths
NOTES = paths.CAREER_NOTES
RESUME = paths.RESUME_JSON

SYSTEM = """You help the user teach his job-application agent. The agent fills job \
application forms automatically and got stuck on the OPEN QUESTIONS below.
Your job, each turn:
1. Read the user's message, his resume and his career notes.
2. For every open question you can now answer truthfully, propose an answer.
   - Use only facts from the resume, the notes or the user's messages. Never invent
     facts (grades, employers, tools, numbers). If unsure, ask instead.
   - Match the form's language (Spanish question -> Spanish answer) and format:
     radio/select questions must use EXACTLY one of the listed options;
     yes/no questions answer "Yes"/"No" (or "Sí"/"No" in Spanish);
     textareas get 1-4 concise first-person sentences, no greetings.
   - "why" says in one short line which fact supports it.
3. If a question needs information you don't have, ask the user about it in plain,
   friendly language (max 3 questions per turn, explain briefly what the form is
   asking when the wording is unclear).
4. Put any new durable career fact the user told you in "facts" (one short line
   each) so it is remembered next time.
Reply ONLY with a JSON object, no markdown fence:
{"reply": "<short message to the user>",
 "answers": [{"question": "<exact open-question text>", "answer": "...", "why": "..."}],
 "questions": ["<follow-up question to the user>"],
 "facts": ["<new fact>"]}"""


def available() -> bool:
    return shutil.which("claude") is not None


def read_notes() -> str:
    try:
        return NOTES.read_text(encoding="utf-8")
    except Exception:
        return ""


def add_facts(facts: list[str]) -> None:
    facts = [f.strip() for f in facts if f and f.strip()]
    if not facts:
        return
    have = read_notes()
    new = [f for f in facts if f not in have]
    if not new:
        return
    head = "" if have else "# Career notes (taught in the app's Learnings chat)\n\n"
    stamp = datetime.now().strftime("%Y-%m-%d")
    with NOTES.open("a", encoding="utf-8") as fh:
        fh.write(head + "".join(f"- {f} _(added {stamp})_\n" for f in new))


def _resume_text() -> str:
    try:
        r = json.loads(RESUME.read_text(encoding="utf-8"))
    except Exception:
        return ""
    keep = {k: r.get(k) for k in ("headline", "summary_base", "experience", "education", "skills")}
    return json.dumps(keep, ensure_ascii=False)[:14000]


def _questions_block(questions: list[tuple[str, dict]]) -> str:
    out = []
    for q, meta in questions:
        opts = meta.get("options") or []
        kind = meta.get("kind", "")
        out.append(f"- {q}  [{kind}]" + (f"  options: {opts[:12]}" if opts else ""))
    return "\n".join(out) or "(none)"


def _parse(text: str) -> dict:
    text = (text or "").strip()
    m = re.search(r"\{.*\}", text, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            pass
    return {"reply": text or "(no reply)", "answers": [], "questions": [], "facts": []}


def ask(history: list[dict], questions: list[tuple[str, dict]], model: str = "sonnet",
        timeout: int = 180) -> dict:
    """history: [{"role": "user"|"assistant", "content": str}, ...] (last = user)."""
    convo = "\n\n".join(f"{'PEDRO' if m['role'] == 'user' else 'YOU'}: {m['content']}" for m in history[-12:])
    prompt = (f"{SYSTEM}\n\nOPEN QUESTIONS:\n{_questions_block(questions)}\n\n"
              f"RESUME (JSON):\n{_resume_text()}\n\nCAREER NOTES:\n{read_notes() or '(none yet)'}\n\n"
              f"CONVERSATION:\n{convo}\n\nYour JSON reply:")
    exe = shutil.which("claude")
    if not exe:
        return {"reply": "The Claude Code CLI (`claude`) isn't on PATH, so the chat can't run.",
                "answers": [], "questions": [], "facts": []}
    try:
        p = subprocess.run([exe, "-p", "--model", model, "--output-format", "json", "--max-turns", "1"],
                           input=prompt, capture_output=True, text=True, encoding="utf-8",
                           timeout=timeout, cwd=str(ROOT))
    except subprocess.TimeoutExpired:
        return {"reply": "Claude took too long to answer; try again.", "answers": [], "questions": [], "facts": []}
    try:
        import usage
        usage.record("claude", "teach_chat")
    except Exception:
        pass
    raw = p.stdout or ""
    try:
        text = json.loads(raw).get("result", "")
    except Exception:
        text = raw
    if p.returncode != 0 and not text:
        return {"reply": f"Claude CLI failed: {(p.stderr or raw)[:300]}", "answers": [], "questions": [], "facts": []}
    out = _parse(text)
    for k in ("answers", "questions", "facts"):
        out[k] = out.get(k) or []
    # Keep only answers for questions that are actually open.
    meta = dict(questions)
    good = []
    for a in out["answers"]:
        if not isinstance(a, dict) or a.get("question") not in meta or not str(a.get("answer", "")).strip():
            continue
        ans = str(a["answer"]).strip().lower()
        if meta[a["question"]].get("options") and ans in {"na", "n/a", "none", "unknown", "-", "?"}:
            continue  # a non-answer for a pick-one question — ask instead
        # (Stored option lists can be partial — the form only rendered some —
        # so an answer outside them, like GPA "60-69", is still allowed.)
        good.append(a)
    out["answers"] = good
    return out
