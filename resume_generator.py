#!/usr/bin/env python3
"""
Resume Generator
================================
Generates a tailored PDF resume based on a Job Description.

base_resume.json is the single source of truth. Each professional experience
entry contains a `role_variants` dict keyed by role profile (fullstack_dotnet,
backend, devops, data_ai, web_dev, ux_ui, game_dev, computer_engineering),
each with its own Client / Project / tags / Responsibilities written
specifically for that role. No per-position JSON sidecars are generated —
only the PDF.

One PDF is kept per ROLE PROFILE / POSITION under tailored_resumes/ (e.g.
Resume_FullStack_Dotnet.pdf), not one per job application. Re-running the
generator for the same role profile overwrites that position's PDF. The
fixed-name Resume.pdf upload copy is refreshed from whichever
position file was just generated.

Usage:
    python resume_generator.py --jd-text "We are looking for a .Net developer..." --role auto --jd-url "https://..." --location "Remote"
    python resume_generator.py --jd "path/to/jd.txt" --role fullstack_dotnet
    python resume_generator.py --list-roles

Roles:
    fullstack_dotnet, backend, devops, data_ai, web_dev, ux_ui, game_dev, computer_engineering, auto
"""

import json
import argparse
import os
import shutil
import sys
import textwrap
from datetime import datetime
from pathlib import Path

try:
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.units import mm
    from reportlab.lib.colors import HexColor, black, white
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_JUSTIFY
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle,
        HRFlowable, KeepTogether
    )
    from reportlab.pdfgen import canvas
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
except ImportError:
    print("Missing reportlab. Run: pip install reportlab --break-system-packages")
    sys.exit(1)

# ─── Paths ──────────────────────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).parent
BASE_RESUME = SCRIPT_DIR / "base_resume.json"
OUTPUT_DIR = SCRIPT_DIR / "tailored_resumes"
TRACKER_FILE = SCRIPT_DIR / "job_tracker.json"
# Fixed-name upload copies, one per language, refreshed from whichever position
# file was just generated. English keeps the "Resume" name; Spanish uses "CV".
UPLOAD_PATH = SCRIPT_DIR / "Resume.pdf"
UPLOAD_PATH_ES = SCRIPT_DIR / "CV.pdf"
UPLOAD_PATHS = {"en": UPLOAD_PATH, "es": UPLOAD_PATH_ES}

OUTPUT_DIR.mkdir(exist_ok=True)

# ─── Colors (matching original CV design) ───────────────────────────────────
C_BLACK      = HexColor("#1a1a1a")
C_DARK       = HexColor("#2c2c2c")
C_GRAY       = HexColor("#555555")
C_LIGHT_GRAY = HexColor("#888888")
C_LINE       = HexColor("#cccccc")
C_TAG_BG     = HexColor("#eeeeee")
C_TAG_TEXT   = HexColor("#333333")
C_ACCENT     = HexColor("#1a1a1a")
C_WHITE      = white


# ─── Role keyword mapping for auto-detection ────────────────────────────────
ROLE_KEYWORDS = {
    "fullstack_dotnet": [".net", "c#", "asp.net", "blazor", "fullstack", "full stack", "full-stack"],
    "backend":          ["backend", "back-end", "api", "microservice", "server-side", "node", "spring"],
    "devops":           ["devops", "ci/cd", "pipeline", "kubernetes", "docker", "terraform", "infrastructure", "cloud engineer", "sre"],
    "data_ai":          ["data engineer", "machine learning", "ai", "artificial intelligence", "data scientist", "ml", "nlp", "llm", "pytorch", "tensorflow"],
    "web_dev":          ["frontend", "front-end", "web developer", "react", "angular", "vue", "javascript", "typescript"],
    "ux_ui":            ["ux", "ui", "user experience", "user interface", "design system", "figma", "product design"],
    "game_dev":         ["game", "unity", "unreal", "godot", "gameplay", "game engine", "game developer"],
    "computer_engineering": ["systems", "embedded", "firmware", "computer engineer", "software engineer"],
    "computer_security": ["devsecops", "security", "cybersecurity", "infosec", "siem", "soc", "vulnerability", "compliance", "iam", "pentest", "threat"],
}

# ─── Stable per-position filenames ──────────────────────────────────────────
# One resume PDF per role profile, kept under tailored_resumes/. This avoids
# generating a new PDF for every single job application (which would bloat
# the git history with binary files). The agent picks the file matching the
# job's role profile and reuses it; only regenerates if missing or stale.
POSITION_FILES = {
    "fullstack_dotnet":     "FullStack_Dotnet",
    "backend":              "Backend",
    "devops":               "DevOps",
    "data_ai":              "Data_AI",
    "web_dev":              "WebDev",
    "ux_ui":                "UX_UI",
    "game_dev":             "GameDev",
    "computer_engineering": "Computer_Engineering",
    "computer_security":    "Computer_Security",
}


def position_filename(role_key: str, lang: str = "en") -> str:
    """Return the stable filename stem (no extension) for a role profile.

    Spanish resumes get an _ES suffix so both language versions can live side
    by side in tailored_resumes/.
    """
    suffix = "_ES" if lang == "es" else ""
    return f"Resume_{POSITION_FILES.get(role_key, role_key)}{suffix}"


# ─── Localisation ────────────────────────────────────────────────────────────
# Section headings and inline labels. Body content comes from base_resume.json:
# any field with an `_es` sibling (responsibilities_es, summary_angle_es, ...)
# is swapped in when lang == "es", falling back to English when absent.
LABELS = {
    "en": {
        "skills": "SKILLS", "experience": "PROFESSIONAL EXPERIENCE",
        "projects": "FREELANCE PROJECTS", "education": "EDUCATION",
        "client": "Client", "project": "Project",
        "responsibilities": "Responsibilities", "more_projects": "More projects",
        "cat": {
            "languages": "Languages", "frontend": "Frontend", "backend": "Backend",
            "databases": "Databases", "cloud_devops": "Cloud/DevOps", "tools": "Tools",
        },
    },
    "es": {
        "skills": "HABILIDADES", "experience": "EXPERIENCIA LABORAL",
        "projects": "PROYECTOS FREELANCE", "education": "EDUCACIÓN",
        "client": "Cliente", "project": "Proyecto",
        "responsibilities": "Responsabilidades", "more_projects": "Más proyectos",
        "cat": {
            "languages": "Lenguajes", "frontend": "Frontend", "backend": "Backend",
            "databases": "Bases de datos", "cloud_devops": "Cloud/DevOps",
            "tools": "Herramientas",
        },
    },
}

# Month abbreviations and employment types differ between the two languages.
ES_MONTHS = {"Jan": "Ene", "Apr": "Abr", "Aug": "Ago", "Dec": "Dic"}
ES_TERMS = {
    "Present": "Actualidad", "actualidad": "Actualidad",
    "Full Time": "Tiempo Completo", "Part Time": "Medio Tiempo",
    "Freelance": "Freelance", "Contract": "Contrato",
    "Freelance / Client project": "Freelance / Proyecto para cliente",
}


def es_date(value: str) -> str:
    """Translate a 'Mon YYYY' / 'Present' date token into Spanish."""
    if value in ES_TERMS:
        return ES_TERMS[value]
    parts = value.split(" ", 1)
    if len(parts) == 2 and parts[0] in ES_MONTHS:
        return f"{ES_MONTHS[parts[0]]} {parts[1]}"
    return value


def localize(obj: dict, key: str, lang: str, default=None):
    """Return obj[key + '_es'] when generating Spanish, else obj[key]."""
    if lang == "es":
        val = obj.get(f"{key}_es")
        if val:
            return val
    return obj.get(key, default)


def detect_role(jd_text: str) -> str:
    """Auto-detect the best matching role profile from JD text."""
    jd_lower = jd_text.lower()
    scores = {role: 0 for role in ROLE_KEYWORDS}
    for role, keywords in ROLE_KEYWORDS.items():
        for kw in keywords:
            if kw in jd_lower:
                scores[role] += 1
    best = max(scores, key=scores.get)
    if scores[best] == 0:
        return "fullstack_dotnet"
    return best


def build_tailored_data(base: dict, role_key: str, eu: bool = False, lang: str = "en") -> dict:
    """Build tailored resume data for the given role.

    Each experience entry in base_resume.json carries a `role_variants` dict
    keyed by role profile, with its own client/project/tags/responsibilities
    written specifically for that role. This function selects the variant
    matching `role_key` for every experience entry, so every generated resume
    tells a role-coherent story across all jobs (not just a different intro).
    """
    profile = base["role_profiles"].get(role_key, base["role_profiles"]["fullstack_dotnet"])
    emphasized_ids = profile["emphasis"]

    # Order experiences: emphasized first
    all_exp = base["experience"]
    ordered_exp = []
    for eid in emphasized_ids:
        for exp in all_exp:
            if exp["id"] == eid:
                ordered_exp.append(exp)
                break
    for exp in all_exp:
        if exp["id"] not in emphasized_ids:
            ordered_exp.append(exp)

    # Apply the role-specific variant (client/project/tags/responsibilities)
    # to each experience entry.
    tailored_exp = []
    for exp in ordered_exp:
        exp_copy = dict(exp)
        variant = exp.get("role_variants", {}).get(role_key)
        if variant:
            exp_copy["client"] = variant.get("client", exp_copy.get("client"))
            exp_copy["project"] = variant.get("project", exp_copy.get("project"))
            exp_copy["tags"] = variant.get("tags", exp_copy.get("tags", []))
            exp_copy["responsibilities"] = variant.get("responsibilities", exp_copy.get("responsibilities", []))
        if lang == "es":
            # Role variants are written in English only, so Spanish resumes fall
            # back to the translated base entry rather than mixing languages.
            exp_copy["client"] = localize(exp, "client", lang, exp_copy.get("client"))
            exp_copy["project"] = localize(exp, "project", lang, exp_copy.get("project"))
            exp_copy["responsibilities"] = localize(
                exp, "responsibilities", lang, exp_copy.get("responsibilities", []))
            exp_copy["type"] = ES_TERMS.get(exp_copy.get("type", ""), exp_copy.get("type", ""))
            exp_copy["start"] = es_date(exp_copy.get("start", ""))
            exp_copy["end"] = es_date(exp_copy.get("end", ""))
        exp_copy.pop("role_variants", None)
        tailored_exp.append(exp_copy)

    # Reorder skills so role-relevant highlighted skills appear first within each category
    highlight = {s.lower() for s in profile.get("highlight_skills", [])}
    tailored_skills = {}
    for cat, items in base["skills"].items():
        highlighted = [i for i in items if i.lower() in highlight]
        rest = [i for i in items if i.lower() not in highlight]
        tailored_skills[cat] = highlighted + rest

    education = base["education"]
    projects = base.get("personal_projects", [])
    if lang == "es":
        education = [
            {**ed,
             "degree": localize(ed, "degree", lang, ed.get("degree")),
             "detail": localize(ed, "detail", lang, ed.get("detail"))}
            for ed in education
        ]
        projects = [
            {**p, "description": localize(p, "description", lang, p.get("description"))}
            for p in projects
        ]

    return {
        "personal": base["personal"],
        "headline": localize(profile, "headline", lang, profile["headline"]),
        "summary": localize(profile, "summary_angle", lang, profile["summary_angle"]),
        "highlight_skills": profile["highlight_skills"],
        "experience": tailored_exp,
        "education": education,
        "skills": tailored_skills,
        "role_key": role_key,
        "lang": lang,
        "seasonal_context": base.get("seasonal_work_context", {}),
        "eu_note": base["personal"].get("eu_authorization_note") if eu else None,
        "personal_projects": projects,
        "projects_portfolio_url": base.get("projects_portfolio_url"),
    }


# ─── PDF Generation ──────────────────────────────────────────────────────────

def tag_flowable(tags: list, canvas_width: float) -> Table:
    """Create inline tag chips (like the original CV design)."""
    tag_items = []
    for tag in tags:
        p = Paragraph(
            f'<font size="7" color="#333333">{tag}</font>',
            ParagraphStyle('tag', backColor=C_TAG_BG, borderPadding=(2, 5, 2, 5),
                           leading=10, borderRadius=3)
        )
        tag_items.append(p)
    # Pack into a single row table
    col_w = canvas_width / max(len(tags), 1)
    t = Table([tag_items], colWidths=[col_w] * len(tags))
    t.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, -1), C_TAG_BG),
        ('ROUNDEDCORNERS', [4]),
        ('LEFTPADDING', (0, 0), (-1, -1), 5),
        ('RIGHTPADDING', (0, 0), (-1, -1), 5),
        ('TOPPADDING', (0, 0), (-1, -1), 2),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ('FONTSIZE', (0, 0), (-1, -1), 7),
    ]))
    return t


def generate_pdf(tailored: dict, output_path: str, jd_company: str = "", jd_role: str = "") -> str:
    L = LABELS.get(tailored.get("lang", "en"), LABELS["en"])
    """Generate the PDF resume."""
    doc = SimpleDocTemplate(
        output_path,
        pagesize=A4,
        rightMargin=15*mm,
        leftMargin=15*mm,
        topMargin=12*mm,
        bottomMargin=12*mm,
    )

    W = A4[0] - 30*mm  # usable width
    story = []
    styles = getSampleStyleSheet()

    # ── Style definitions ────────────────────────────────────────────────────
    def style(name, **kwargs):
        base = ParagraphStyle(name, parent=styles['Normal'], **kwargs)
        return base

    s_name       = style('Name', fontSize=26, fontName='Helvetica-Bold', textColor=C_BLACK, leading=30, spaceAfter=1*mm)
    s_headline   = style('Headline', fontSize=10, fontName='Helvetica-Bold', textColor=C_BLACK,
                         alignment=TA_CENTER, spaceBefore=3*mm, spaceAfter=1*mm)
    s_contact    = style('Contact', fontSize=8, textColor=C_GRAY, alignment=TA_CENTER, spaceAfter=2*mm)
    s_section    = style('Section', fontSize=9, fontName='Helvetica-Bold', textColor=C_BLACK,
                         alignment=TA_CENTER, spaceBefore=4*mm, spaceAfter=1*mm)
    s_company    = style('Company', fontSize=10, fontName='Helvetica-Bold', textColor=C_BLACK)
    s_role_title = style('RoleTitle', fontSize=9, fontName='Helvetica-Bold', textColor=C_DARK, spaceAfter=1*mm)
    s_date       = style('Date', fontSize=8, textColor=C_LIGHT_GRAY, fontName='Helvetica-Oblique')
    s_body       = style('Body', fontSize=8, textColor=C_DARK, leading=12, spaceAfter=1*mm)
    s_bullet     = style('Bullet', fontSize=8, textColor=C_DARK, leading=12,
                         leftIndent=10, firstLineIndent=-8, spaceAfter=1)
    s_label      = style('Label', fontSize=8, fontName='Helvetica-Bold', textColor=C_DARK)
    s_summary    = style('Summary', fontSize=8.5, textColor=C_DARK, leading=13,
                         alignment=TA_JUSTIFY, spaceAfter=3*mm)
    s_edu_inst   = style('EduInst', fontSize=9, fontName='Helvetica-Bold', textColor=C_BLACK)
    s_edu_detail = style('EduDetail', fontSize=8, textColor=C_GRAY, fontName='Helvetica-Oblique')
    s_skills_cat = style('SkillsCat', fontSize=8, fontName='Helvetica-Bold', textColor=C_DARK)
    s_skills_val = style('SkillsVal', fontSize=8, textColor=C_GRAY)

    personal = tailored["personal"]

    # ── HEADER ───────────────────────────────────────────────────────────────
    story.append(Paragraph(personal["name"].upper(), s_name))
    story.append(HRFlowable(width="100%", thickness=1, color=C_LINE, spaceAfter=1*mm))

    # Contact line
    contact_parts = []
    if personal.get("email"):     contact_parts.append(personal["email"])
    if personal.get("linkedin"):  contact_parts.append(personal["linkedin"])
    if personal.get("github"):    contact_parts.append(personal["github"])
    if personal.get("phone"):     contact_parts.append(personal["phone"])
    contact_parts.append(personal["location"])
    if personal.get("citizenship"):
        contact_parts.append(personal["citizenship"])
    story.append(Paragraph("  ·  ".join(contact_parts), s_contact))

    if tailored.get("eu_note"):
        story.append(Paragraph(tailored["eu_note"], s_contact))

    # ── HEADLINE ─────────────────────────────────────────────────────────────
    story.append(Paragraph(tailored["headline"].upper(), s_headline))
    story.append(HRFlowable(width="100%", thickness=0.5, color=C_LINE, spaceAfter=2*mm))

    # ── SUMMARY ──────────────────────────────────────────────────────────────
    story.append(Paragraph(tailored["summary"], s_summary))

    # ── SKILLS ────────────────────────────────────────────────────────────────
    story.append(Paragraph(L["skills"], s_section))
    story.append(HRFlowable(width="100%", thickness=0.5, color=C_LINE, spaceAfter=2*mm))

    skills = tailored["skills"]
    skill_rows = [
        (L["cat"][k], ", ".join(skills.get(k, [])))
        for k in ("languages", "frontend", "backend", "databases", "cloud_devops", "tools")
    ]
    for cat, vals in skill_rows:
        if vals:
            row = Table(
                [[Paragraph(f"{cat}:", s_skills_cat), Paragraph(vals, s_skills_val)]],
                colWidths=[W * 0.18, W * 0.82]
            )
            row.setStyle(TableStyle([
                ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                ('LEFTPADDING', (0, 0), (-1, -1), 0),
                ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                ('TOPPADDING', (0, 0), (-1, -1), 1),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 1),
            ]))
            story.append(row)

    story.append(Spacer(1, 2*mm))

    # ── PROFESSIONAL EXPERIENCE ───────────────────────────────────────────────
    story.append(Paragraph(L["experience"], s_section))
    story.append(HRFlowable(width="100%", thickness=0.5, color=C_LINE, spaceAfter=2*mm))

    for exp in tailored["experience"]:
        exp_flowables = []

        # Company name + date on same row
        date_str = f"{exp['start']} — {exp['end']}"
        header_table = Table(
            [[Paragraph(exp["company"], s_company), Paragraph(date_str, s_date)]],
            colWidths=[W * 0.65, W * 0.35]
        )
        header_table.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
            ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
            ('LEFTPADDING', (0, 0), (-1, -1), 0),
            ('RIGHTPADDING', (0, 0), (-1, -1), 0),
            ('TOPPADDING', (0, 0), (-1, -1), 0),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
        ]))
        exp_flowables.append(header_table)

        # Role + type + tags
        role_line = f"<b>{exp['role']}</b> - <i>{exp['type']}</i>"
        tags_inline = "  " + "  ".join([f"[{t}]" for t in exp.get("tags", [])])
        exp_flowables.append(Paragraph(f'{role_line}  <font size="7" color="#666666">{tags_inline}</font>', s_role_title))

        # Client & Project
        if exp.get("client"):
            exp_flowables.append(Paragraph(f'<b>{L["client"]}:</b> {exp["client"]}', s_body))
        if exp.get("project"):
            exp_flowables.append(Paragraph(f'<b>{L["project"]}:</b> {exp["project"]}', s_body))

        # Responsibilities
        exp_flowables.append(Paragraph(f'<b>{L["responsibilities"]}:</b>', s_label))
        for resp in exp.get("responsibilities", []):
            exp_flowables.append(Paragraph(f"• {resp}", s_bullet))

        exp_flowables.append(Spacer(1, 3*mm))

        story.append(KeepTogether(exp_flowables))

    # ── FREELANCE PROJECTS ────────────────────────────────────────────────────
    if tailored.get("personal_projects"):
        story.append(Paragraph(L["projects"], s_section))
        story.append(HRFlowable(width="100%", thickness=0.5, color=C_LINE, spaceAfter=2*mm))

        for proj in tailored["personal_projects"]:
            proj_flowables = []

            name = proj.get("name", "")
            url = proj.get("url", "")
            role = proj.get("role", "")

            name_line = f"<b>{name}</b>"
            if role:
                name_line += f" - <i>{role}</i>"
            url_text = f'<link href="{url}"><u>{url}</u></link>' if url else ""

            header_table = Table(
                [[Paragraph(name_line, s_role_title), Paragraph(url_text, s_date)]],
                colWidths=[W * 0.6, W * 0.4]
            )
            header_table.setStyle(TableStyle([
                ('VALIGN', (0, 0), (-1, -1), 'BOTTOM'),
                ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
                ('LEFTPADDING', (0, 0), (-1, -1), 0),
                ('RIGHTPADDING', (0, 0), (-1, -1), 0),
                ('TOPPADDING', (0, 0), (-1, -1), 0),
                ('BOTTOMPADDING', (0, 0), (-1, -1), 0),
            ]))
            proj_flowables.append(header_table)

            if proj.get("description"):
                proj_flowables.append(Paragraph(proj["description"], s_body))
            if proj.get("tags"):
                tags_inline = "  ".join([f"[{t}]" for t in proj["tags"]])
                proj_flowables.append(Paragraph(f'<font size="7" color="#666666">{tags_inline}</font>', s_body))

            proj_flowables.append(Spacer(1, 2*mm))

            story.append(KeepTogether(proj_flowables))

        if tailored.get("projects_portfolio_url"):
            purl = tailored["projects_portfolio_url"]
            story.append(Paragraph(
                f'{L["more_projects"]}: <link href="{purl}"><u>{purl}</u></link>', s_body
            ))

    # ── EDUCATION ─────────────────────────────────────────────────────────────
    story.append(Paragraph(L["education"], s_section))
    story.append(HRFlowable(width="100%", thickness=0.5, color=C_LINE, spaceAfter=2*mm))

    for edu in tailored["education"]:
        edu_flowables = []

        edu_date = f"{edu['start']} — {edu['end']}"
        edu_table = Table(
            [[Paragraph(edu["institution"], s_edu_inst), Paragraph(edu_date, s_date)]],
            colWidths=[W * 0.75, W * 0.25]
        )
        edu_table.setStyle(TableStyle([
            ('VALIGN', (0, 0), (-1, -1), 'TOP'),
            ('ALIGN', (1, 0), (1, 0), 'RIGHT'),
            ('LEFTPADDING', (0, 0), (-1, -1), 0),
            ('RIGHTPADDING', (0, 0), (-1, -1), 0),
            ('TOPPADDING', (0, 0), (-1, -1), 0),
            ('BOTTOMPADDING', (0, 0), (-1, -1), 2),
        ]))
        edu_flowables.append(edu_table)
        edu_flowables.append(Paragraph(edu["degree"], s_body))
        if edu.get("detail"):
            edu_flowables.append(Paragraph(edu["detail"], s_edu_detail))
        edu_flowables.append(Spacer(1, 2*mm))

        story.append(KeepTogether(edu_flowables))

    # ── BUILD ──────────────────────────────────────────────────────────────────
    doc.build(story)
    return output_path


def update_tracker(entry: dict):
    """Append an entry to the job tracker JSON. Assigns a sequential ID
    (001, 002, ...) matching the row number used in job_tracker.xlsx."""
    tracker = []
    if TRACKER_FILE.exists():
        with open(TRACKER_FILE) as f:
            tracker = json.load(f)
    entry["id"] = f"{len(tracker) + 1:03d}"
    tracker.append(entry)
    with open(TRACKER_FILE, "w") as f:
        json.dump(tracker, f, indent=2, ensure_ascii=False)


def main():
    parser = argparse.ArgumentParser(description="Resume Generator")
    parser.add_argument("--jd", help="Path to JD text file")
    parser.add_argument("--jd-text", help="JD text inline")
    parser.add_argument("--jd-url", help="URL of the job posting (for tracking only)")
    parser.add_argument("--role", default="auto", help="Role profile key or 'auto'")
    parser.add_argument("--company", default="", help="Company name")
    parser.add_argument("--job-title", default="", help="Job title")
    parser.add_argument("--location", default="", help="Job location (e.g. 'Remote', 'CABA/GBA (Hybrid)') for tracking only")
    parser.add_argument("--output", default="", help="Output PDF path")
    parser.add_argument("--list-roles", action="store_true", help="List available role profiles")
    parser.add_argument("--no-track", action="store_true", help="Skip adding to tracker")
    parser.add_argument("--eu", action="store_true", help="Add EU work authorization note (Spanish/EU citizenship) for EU job applications")
    parser.add_argument("--lang", default="en", choices=["en", "es"], help="Resume language (es writes Resume_<Role>_ES.pdf)")
    args = parser.parse_args()

    # Load base resume
    if not BASE_RESUME.exists():
        print(f"ERROR: base_resume.json not found at {BASE_RESUME}")
        sys.exit(1)
    with open(BASE_RESUME, encoding="utf-8") as f:
        base = json.load(f)

    if args.list_roles:
        print("\nAvailable role profiles:")
        for k, v in base["role_profiles"].items():
            print(f"  {k:25s} -> {v['headline']}")
        return

    # Get JD text (used for role auto-detection only)
    jd_text = ""
    if args.jd:
        with open(args.jd) as f:
            jd_text = f.read()
    elif args.jd_text:
        jd_text = args.jd_text

    # Detect role
    role_key = args.role
    if role_key == "auto":
        role_key = detect_role(jd_text) if jd_text else "fullstack_dotnet"
        print(f"Auto-detected role: {role_key}")

    # Build tailored data (pulls role-specific client/project/responsibilities
    # for every experience entry directly from base_resume.json)
    tailored = build_tailored_data(base, role_key, eu=args.eu, lang=args.lang)

    # Output path: one stable PDF per role profile/position, instead of a new
    # timestamped file per job application.
    if args.output:
        output_path = args.output
    else:
        stem        = position_filename(role_key, args.lang)
        output_path = str(OUTPUT_DIR / f"{stem}.pdf")

    # Generate PDF
    print(f"Generating resume for: {args.company} - {args.job_title}")
    print(f"Role profile: {role_key} ({tailored['headline']})")
    generate_pdf(tailored, output_path, args.company, args.job_title)
    print(f"PDF saved (position resume): {output_path}")

    # Save/overwrite the fixed-name copy used for uploading to job applications.
    # Language-specific so the English copy is never clobbered by a Spanish run.
    upload_path = UPLOAD_PATHS.get(args.lang, UPLOAD_PATH)
    shutil.copyfile(output_path, upload_path)
    print(f"PDF saved (upload copy): {upload_path}")

    # Update tracker
    if not args.no_track:
        if not args.jd_url:
            print("WARNING: --jd-url not provided. Always pass the job posting URL "
                  "(LinkedIn or otherwise) so it gets saved in the tracker.")
        entry = {
            "id": "",
            "date": datetime.now().strftime("%Y-%m-%d"),
            "company": args.company,
            "role": args.job_title,
            "role_profile": role_key,
            "location": args.location or "",
            "jd_url": args.jd_url or "",
            "resume_pdf": f"tailored_resumes/{Path(output_path).name}",
            "status": "Applied",
            "notes": ""
        }
        update_tracker(entry)
        print(f"Tracker updated: {TRACKER_FILE}")

    return output_path


if __name__ == "__main__":
    main()
