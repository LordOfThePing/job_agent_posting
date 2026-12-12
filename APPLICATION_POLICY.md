# Application Policy — Avoiding Duplicate Applications

**Rule (effective 2026-06-11):** Before applying to any company, check whether
the user has already applied there using `check_company.py`.

```
python check_company.py "Company Name" --role-profile <role_key>
```

## Decision logic

1. **No prior application to this company** → OK, proceed.
2. **Prior application exists**:
   - If the most recent application to that company is **60+ days old** →
     OK to reapply, with any role profile. Enough time has passed that a new
     application looks normal, not repetitive.
   - If the most recent application is **recent (<60 days)**:
     - OK to reapply **only if the role profile for the new application
       matches a role profile already used** for that company (e.g. both
       `fullstack_dotnet`) → this means the SAME resume gets sent again,
       which is normal when applying to a similar/duplicate posting.
     - **SKIP if the role profile is different** (e.g. previously
       `fullstack_dotnet`, now `data_ai`) → this would mean sending a
       visibly different resume to the same company within a short window,
       which is suspicious.

## Why this matters

Each role profile produces a structurally different resume (different
Client/Project/Responsibilities per job, different headline/summary). Sending
two clearly different resumes to the same company in a short time window is
what raises red flags with recruiters/ATS systems — receiving the same resume
twice for similar postings is normal and not suspicious.

## Known pre-existing duplicates (as of 2026-06-11)

These were applied before this policy existed and are left as-is (no action
needed, just don't compound them further):

- Blend (2x, same day, same role profile)
- Yuno (2x, same day, data_ai — different titles: Senior AI Engineer / AI Engineer)
- ElectroNeek (2x, same day, same role profile)
- Trinetix (2x, same day, same role profile)
- EPAM Systems (3x, same day, same role profile)
- Perform (2x, same day, different role profiles: fullstack_dotnet / data_ai — acceptable under this policy)
