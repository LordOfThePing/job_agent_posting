"""Glue: open a posting, ask Jev, print the decision.

Usage:
    python apply_loop.py <linkedin_posting_url>

Read-only — opens the posting, extracts title + description, calls Jev's
`posting_screen`, prints every Noul answer and the final skip/apply call
from `decide.should_skip`. No form submission yet.

First run will show a visible browser. If you're not logged in to LinkedIn
in that profile, log in once; the session persists in `.pw-profile/`.
"""

from __future__ import annotations

import os
import sys

from dotenv import load_dotenv
from typesafe_sdk import TypeSafeClient

from browser import browser, extract_linkedin_posting
from decide import should_skip
from jev_questions import posting_screen

load_dotenv()

if not os.getenv("TYPESAFE_API_KEY"):
    raise SystemExit("TYPESAFE_API_KEY missing in .env")


def main(url: str) -> None:
    print(f"opening {url}")
    with browser() as page:
        posting = extract_linkedin_posting(page, url)

    if posting.get("error"):
        raise SystemExit(
            f"extract failed: {posting['error']}\n"
            f"  requested: {posting['url']}\n"
            f"  landed at: {posting.get('final_url')}"
        )

    print(f"\ntitle: {posting['title']}")
    print(f"description: {len(posting['description'])} chars")
    if len(posting["description"]) < 200:
        print("WARN: description looks short - selector may have missed the real body.")
        print(repr(posting["description"][:400]))

    state, questions = posting_screen(posting["title"], posting["description"])
    with TypeSafeClient() as client:
        response = client.system_one(state=state, questions=questions)

    print("\nJev answers:")
    for qid, ans in response.answers.items():
        if hasattr(ans, "noul"):
            print(f"  {qid:38s} {ans.noul:.2f}")
        elif hasattr(ans, "choice"):
            print(f"  {qid:38s} {ans.choice}")

    decision = should_skip(response.answers)
    verdict = "SKIP" if decision.skip else "APPLY"
    print(f"\n==> {verdict}: {decision.reason}  (profile={decision.role_profile})")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python apply_loop.py <linkedin_posting_url>")
    main(sys.argv[1])
