#!/usr/bin/env python3
"""
the user — Duplicate-Application Guard
==========================================
Run this BEFORE applying to a company to decide whether it's safe to apply.

Rule (see APPLICATION_POLICY.md):
  - If the company has NO prior entries in job_tracker.json -> OK to apply.
  - If it DOES have prior entries:
      - OK if the most recent application is older than --days-threshold
        (default 60 days) — enough time has passed that a fresh application
        is normal, regardless of role profile.
      - Otherwise (recent prior application): OK ONLY if the role profile
        being applied to now (e.g. data_ai) MATCHES a role profile already
        used for this company — i.e. it's the SAME resume, which is normal
        (applying to a similar/duplicate posting). If the role profile is
        DIFFERENT (a different resume) -> SKIP, because sending visibly
        different resumes to the same company within a short window looks
        suspicious.

Usage:
    python check_company.py "Company Name" --role-profile data_ai
    python check_company.py "Company Name" --role-profile data_ai --days-threshold 60
    python check_company.py --list-applied   # list all companies applied to so far
"""

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

SCRIPT_DIR = Path(__file__).parent
import paths
TRACKER_FILE = paths.TRACKER

DEFAULT_DAYS_THRESHOLD = 60


def load_tracker():
    if not TRACKER_FILE.exists():
        return []
    with open(TRACKER_FILE) as f:
        return json.load(f)


def normalize(name: str) -> str:
    return " ".join(name.strip().lower().split())


def main():
    parser = argparse.ArgumentParser(description="Check whether it's safe to (re)apply to a company")
    parser.add_argument("company", nargs="?", help="Company name")
    parser.add_argument("--role-profile", default="", help="Role profile key for the new application (e.g. data_ai, fullstack_dotnet)")
    parser.add_argument("--days-threshold", type=int, default=DEFAULT_DAYS_THRESHOLD,
                         help=f"Minimum days since last application before reapplying with a different role profile (default {DEFAULT_DAYS_THRESHOLD})")
    parser.add_argument("--list-applied", action="store_true", help="List all companies already applied to, with dates and role profiles")
    args = parser.parse_args()

    tracker = load_tracker()

    if args.list_applied:
        from collections import defaultdict
        by_company = defaultdict(list)
        for e in tracker:
            by_company[e["company"]].append(e)
        for company in sorted(by_company, key=str.lower):
            print(company)
            for e in sorted(by_company[company], key=lambda x: x["date"]):
                print(f"    {e['date']}  {e.get('role_profile',''):20s} {e['role']}")
        return

    if not args.company:
        parser.error("company is required unless --list-applied is given")

    target = normalize(args.company)
    prior = [e for e in tracker if normalize(e["company"]) == target]

    if not prior:
        print(f"OK - no prior applications to '{args.company}'.")
        return 0

    prior.sort(key=lambda e: e["date"])
    most_recent = prior[-1]
    last_date = datetime.strptime(most_recent["date"], "%Y-%m-%d")
    days_since = (datetime.now() - last_date).days

    prior_profiles = {e.get("role_profile", "") for e in prior}
    prior_profiles_str = ", ".join(sorted(p for p in prior_profiles if p))

    print(f"Found {len(prior)} prior application(s) to '{args.company}':")
    for e in prior:
        print(f"    {e['date']}  {e.get('role_profile',''):20s} {e['role']} (status: {e['status']})")

    if days_since >= args.days_threshold:
        print(f"\nOK - most recent application was {days_since} days ago (>= {args.days_threshold}), enough time has passed.")
        return 0

    if args.role_profile and args.role_profile in prior_profiles:
        print(f"\nOK - new role profile '{args.role_profile}' matches a prior application "
              f"({prior_profiles_str}), so the same resume would be used. "
              f"Applying to a similar/duplicate posting at the same company is normal.")
        return 0

    if args.role_profile:
        reason = f"a different role profile ({prior_profiles_str}) than '{args.role_profile}'"
    else:
        reason = "a recent application"

    print(f"\nSKIP - already applied {days_since} day(s) ago using {reason}. "
          f"Sending a different resume to the same company within {args.days_threshold} days "
          f"looks suspicious. Wait until the prior application is older than "
          f"{args.days_threshold} days, or only reapply with the SAME role profile/resume.")
    return 1


if __name__ == "__main__":
    sys.exit(main() or 0)
