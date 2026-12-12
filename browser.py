"""Browser helper: attach Playwright to your real Chrome via CDP.

LinkedIn (and other ATS) detect Playwright's bundled Chromium and serve a
security challenge — the reCAPTCHA refuses to even load. Workaround: launch
*real* Chrome.exe with a dedicated user-data-dir and the remote-debugging
port, then connect Playwright to it over the Chrome DevTools Protocol.

- Dedicated profile at `.chrome-profile/` so it doesn't touch your normal
  Chrome. Log in once; cookies persist.
- Does NOT close Chrome on exit — the `with sync_playwright(): ...` just
  detaches, Chrome keeps running. Close its window manually when you want.
"""

from __future__ import annotations

import os
import re

import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import Page, sync_playwright


def _safe_print(s: str) -> None:
    """Print without crashing on stdout encodings that can't handle emoji
    or accented characters. Falls back to an ascii-safe repr if the stream
    doesn't accept the raw string. Used for printing job-description tails
    where emojis are common and cp1252 would otherwise raise."""
    try:
        print(s)
    except UnicodeEncodeError:
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(s.encode(enc, errors="replace").decode(enc, errors="replace"))

import paths
CHROME_PROFILE_DIR = paths.CHROME_PROFILE
CDP_PORT = 9222

CHROME_PATHS = [
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    Path.home() / "AppData" / "Local" / "Google" / "Chrome" / "Application" / "chrome.exe",
]


def _find_chrome() -> Path:
    for p in CHROME_PATHS:
        if p.exists():
            return p
    raise RuntimeError(
        "Could not find chrome.exe in the usual Windows locations. "
        "Install Google Chrome or edit CHROME_PATHS in browser.py."
    )


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def _ensure_chrome_running(port: int = CDP_PORT) -> None:
    """Start Chrome with --remote-debugging-port if it's not already listening."""
    if _port_open(port):
        return
    CHROME_PROFILE_DIR.mkdir(exist_ok=True)
    subprocess.Popen(
        [
            str(_find_chrome()),
            f"--remote-debugging-port={port}",
            f"--user-data-dir={CHROME_PROFILE_DIR.absolute()}",
            "--no-first-run",
            "--no-default-browser-check",
        ]
    )
    for _ in range(50):  # up to 10s
        if _port_open(port):
            return
        time.sleep(0.2)
    raise RuntimeError(f"Chrome did not open CDP port {port} within 10s")


# Answer for any native "Open file" dialog a click triggers (an "Upload resume"
# / "Attach" button wired to a hidden <input type=file>). Without a listener
# Chrome opens the Windows file explorer and the run stalls on it.
UPLOAD_FILE = paths.upload_resume("en")


def _on_file_chooser(chooser) -> None:
    try:
        chooser.set_files(str(UPLOAD_FILE))
        print(f"    file chooser: auto-selected {UPLOAD_FILE.name}")
    except Exception as e:
        print(f"    file chooser: could not set {UPLOAD_FILE.name}: {type(e).__name__}: {e}")


_TRACKERS = re.compile(r"tiktok|linkedin\.com/wa|google|facebook|doubleclick|hotjar|segment|sentry|analytics|clarity", re.I)


def _on_response(resp) -> None:
    """JOB_AGENT_DEBUG_NET=1: print form submissions and their server verdict
    (e.g. a 422 with the validation message), skipping ad/analytics pings."""
    try:
        req = resp.request
        if req.method not in ("POST", "PUT", "PATCH") or _TRACKERS.search(resp.url):
            return
        line = f"    net: {req.method} {resp.status} {resp.url[:120]}"
        if resp.status >= 400:
            body = re.sub(r"<[^>]+>", " ", resp.text() or "")
            msgs = re.findall(r"[^\s.]{0,40}[^.\n]{0,60}(?:no puede estar en blanco|can't be blank|is invalid|"
                              r"no es válido|is required|obligatorio)[^.\n]{0,40}", body, re.I)
            line += " | " + " / ".join(dict.fromkeys(m.strip() for m in msgs))[:400]
        _safe_print(line)
    except Exception:
        pass


def _attach_file_chooser(page: Page) -> None:
    try:
        page.on("filechooser", _on_file_chooser)
    except Exception:
        pass
    if os.environ.get("JOB_AGENT_DEBUG_NET"):
        try:
            page.on("response", _on_response)
        except Exception:
            pass


@contextmanager
def browser():
    """Yield a Playwright Page attached to real Chrome via CDP."""
    _ensure_chrome_running()
    with sync_playwright() as pw:
        cdp = pw.chromium.connect_over_cdp(f"http://localhost:{CDP_PORT}")
        ctx = cdp.contexts[0] if cdp.contexts else cdp.new_context()
        # Every tab, including ones opened later (ATS popups, new_page()).
        for pg in ctx.pages:
            _attach_file_chooser(pg)
        ctx.on("page", _attach_file_chooser)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            yield page
        finally:
            cdp.close()  # CDP disconnect; Chrome window stays open


_UNAUTHED_URL_MARKERS = (
    "/login", "/authwall", "/signup", "/uas/login", "/checkpoint",
)


def ensure_linkedin_signed_in(page: Page) -> bool:
    """Probe whether Chrome has an authenticated LinkedIn session.

    Navigates to /feed/ (the authenticated home) and checks the final URL.
    LinkedIn redirects unauthenticated requests to /login or /authwall; a
    signed-in session lands on /feed/ with no redirect.

    Returns True when signed in, False otherwise. Never raises.
    """
    try:
        page.goto("https://www.linkedin.com/feed/",
                  wait_until="domcontentloaded", timeout=20_000)
    except Exception:
        # Network / nav timeout — can't tell. Be conservative: treat as
        # not-signed-in so the caller surfaces the issue instead of
        # silently hammering the guest API.
        return False
    try:
        page.wait_for_load_state("load", timeout=5_000)
    except Exception:
        pass
    final = (page.url or "").lower()
    return not any(m in final for m in _UNAUTHED_URL_MARKERS)


TITLE_SELECTORS = [
    "h1.top-card-layout__title",
    "h1.jobs-unified-top-card__job-title",
    ".job-details-jobs-unified-top-card__job-title h1",
    ".job-details-jobs-unified-top-card__job-title",
    "main h1",
    "h1",
]

# Patterns that the Show More button's accessible name may match. LinkedIn's
# current Spanish build renders just "… más" with no stable aria-label, so we
# target the button's visible text.
SHOW_MORE_TEXT_PATTERNS = [
    r"ver más",
    r"show more",
    r"see more",
    r"^\.{3}\s*más",   # "...más"
    r"…\s*más",         # "…más"
    r"más\s*$",          # trailing bare "más"
]

SHOW_MORE_CSS_FALLBACKS = [
    "button.show-more-less-html__button--more",
    "button.jobs-description__footer-button",
    "button[aria-label*='Show more' i]",
    "button[aria-label*='see more' i]",
    "button[aria-label*='Ver más' i]",
]

DESC_SELECTORS = [
    "div.show-more-less-html__markup",
    "div.jobs-description-content__text",
    "div.jobs-box__html-content",
    "div.jobs-description__content",
    "div.jobs-description__content__text",
    "div.description__text",
    "article",
    "#job-details",
    "[data-test-description]",
]


def _first_match_text(
    page: Page, selectors: list[str], timeout_ms: int = 2000
) -> tuple[str, str]:
    """Try each selector; return (text, matched_selector). Empty strings if none."""
    for sel in selectors:
        try:
            loc = page.locator(sel).first
            loc.wait_for(state="visible", timeout=timeout_ms)
            text = (loc.inner_text(timeout=1000) or "").strip()
            if text:
                return text, sel
        except Exception:
            continue
    return "", ""


_TITLE_JS = """
() => {
  const docTitle = (document.title || '').trim();
  const cleaned = docTitle
    .replace(/\\s*\\|\\s*LinkedIn\\s*$/i, '')
    .replace(/\\s*\\|\\s*[^|]+$/, '')
    .trim();
  if (cleaned && cleaned.length > 6 && !/^LinkedIn/i.test(cleaned)) return cleaned;
  const h1s = Array.from(document.querySelectorAll('h1'));
  const noise = /^(LinkedIn|Empleos|Jobs|Mensajes|Messages|Notifica|Buscar|Search)/i;
  const candidates = h1s
    .map(el => (el.innerText || '').trim())
    .filter(t => t && t.length > 6 && !noise.test(t));
  candidates.sort((a, b) => b.length - a.length);
  return candidates[0] || '';
}
"""

_COMPANY_JS = """
() => {
  // 1) Try the top-card company link.
  const sels = [
    'a.topcard__org-name-link',
    '.job-details-jobs-unified-top-card__company-name a',
    '.jobs-unified-top-card__company-name a',
    '.jobs-unified-top-card__company-name',
    '.job-details-jobs-unified-top-card__company-name',
    '.topcard__flavor--company-name',
  ];
  for (const sel of sels) {
    const el = document.querySelector(sel);
    const t = el && (el.innerText || '').trim();
    if (t) return t;
  }
  // 2) Parse from <title>: "<Job> | <Company> | LinkedIn"
  const m = (document.title || '').match(/\\|\\s*([^|]+?)\\s*\\|\\s*LinkedIn\\s*$/i);
  if (m) return m[1].trim();
  return '';
}
"""


def _fallback_from_body(page: Page) -> tuple[str, str]:
    """Last-resort extraction from the rendered page text.

    Title: `document.title` cleaned, else the longest non-nav <h1>.
    Description: everything between 'Acerca del empleo' / 'About the job'
    and the next LinkedIn landmark.
    """
    try:
        title = page.evaluate(_TITLE_JS)
    except Exception:
        title = ""

    try:
        body = page.evaluate("() => document.body.innerText || ''")
    except Exception:
        body = ""

    description = ""
    if body:
        markers_start = ["Acerca del empleo", "About the job", "Sobre el empleo"]
        markers_end = [
            "Establecer una alerta",
            "Set alert",
            "Más empleos",
            "More jobs",
            "Aprende aptitudes",
            "Learn skills",
            "People you can reach out to",
            "Personas con las que puedes hablar",
        ]
        lower = body
        start = -1
        for m in markers_start:
            i = lower.find(m)
            if i != -1:
                start = i + len(m)
                break
        if start != -1:
            tail = lower[start:]
            end = len(tail)
            for m in markers_end:
                j = tail.find(m)
                if j != -1 and j < end:
                    end = j
            description = tail[:end].strip()

    return title, description


def extract_linkedin_posting(page: Page, url: str) -> dict:
    """Open a LinkedIn posting URL, expand description, return title + description."""
    print(f"  goto {url}")
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=30_000)
        page.wait_for_load_state("load", timeout=10_000)
    except Exception as e:
        print(f"    goto WARN: {e}")

    final_url = page.url
    if "/jobs/view/" not in final_url:
        print(f"    REDIRECT away from /jobs/view/ -> {final_url}")
        return {
            "title": "",
            "description": "",
            "url": url,
            "final_url": final_url,
            "error": "redirected away from /jobs/view/ - likely not logged in or URL invalid",
        }

    # Primary title: document.title — stable, layout-independent.
    doc_title = ""
    try:
        doc_title = (page.evaluate(_TITLE_JS) or "").strip()
    except Exception:
        pass
    if doc_title:
        title, title_sel = doc_title, "document.title"
        print(f"    title: MATCH document.title")
    else:
        title, title_sel = _first_match_text(page, TITLE_SELECTORS)
        print(f"    title: {('MATCH ' + title_sel) if title_sel else 'MISS (will fallback)'}")

    show_more_clicked = False

    # 0) LinkedIn's data-testid for the expand-text button (from live markup).
    #    The button renders lazily after React measures overflow, so we wait
    #    up to 4s for it to attach. `aria-hidden="true"` fails Playwright's
    #    visibility check — hence state="attached" + click(force=True).
    try:
        btn = page.locator('button[data-testid="expandable-text-button"]').first
        btn.wait_for(state="attached", timeout=4000)
        count = page.locator('button[data-testid="expandable-text-button"]').count()
        if count > 0:
            btn.click(force=True, timeout=1500)
            show_more_clicked = True
            print(f"    show_more: CLICKED via [data-testid='expandable-text-button'] (count={count})")
            page.wait_for_timeout(500)
        else:
            print("    show_more: data-testid button absent after 4s wait")
    except Exception as e:
        print(f"    show_more: data-testid wait/click failed: {type(e).__name__}: {e}")

    # JS walker: any small element (<button>, [role=button], <span>, <a>) whose
    # trimmed innerText matches show-more patterns gets clicked. Independent of
    # LinkedIn's class names and aria-label quirks.
    _show_more_js = r"""
    () => {
      const patterns = [
        /^…\s*(más|ver más)$/i,
        /^\.\.\.\s*(más|ver más)$/i,
        /^(ver más|show more|see more)$/i,
        /^(…|\.\.\.)\s*(show more|see more)$/i,
        /^más\s*$/i,
      ];
      const nodes = document.querySelectorAll('button, [role="button"], span, a');
      for (const el of nodes) {
        const t = (el.innerText || '').trim();
        if (!t || t.length > 30) continue;
        for (const p of patterns) {
          if (p.test(t)) {
            try {
              el.click();
              return { ok: true, tag: el.tagName, cls: (el.className || '').toString().slice(0, 80), text: t };
            } catch (e) { continue; }
          }
        }
      }
      return { ok: false };
    }
    """
    if not show_more_clicked:
        try:
            result = page.evaluate(_show_more_js) or {}
            if result.get("ok"):
                show_more_clicked = True
                print(f"    show_more: CLICKED via JS walker <{result.get('tag')}> text={result.get('text')!r}")
                page.wait_for_timeout(500)
        except Exception as e:
            print(f"    show_more: walker error: {e}")

    # Fallback: CSS selectors (for layouts the walker missed).
    if not show_more_clicked:
        for sel in SHOW_MORE_CSS_FALLBACKS:
            try:
                btn = page.locator(sel).first
                if btn.is_visible(timeout=400):
                    btn.click(timeout=1500)
                    show_more_clicked = True
                    print(f"    show_more: CLICKED ({sel})")
                    page.wait_for_timeout(300)
                    break
            except Exception:
                continue
    if not show_more_clicked:
        print("    show_more: none visible (desc may already be full)")

    description, desc_sel = _first_match_text(page, DESC_SELECTORS)
    print(f"    desc:  {('MATCH ' + desc_sel) if desc_sel else 'MISS (will fallback)'}, {len(description)} chars")

    if not title or not description or len(description) < 200:
        fb_title, fb_desc = _fallback_from_body(page)
        used_fb_title = not title and bool(fb_title)
        used_fb_desc = not description or (fb_desc and len(fb_desc) > len(description))
        title = title or fb_title
        if used_fb_desc:
            description = fb_desc
        print(
            f"    fallback: title={'used' if used_fb_title else 'kept'}, "
            f"desc={'used' if used_fb_desc else 'kept'} ({len(description)} chars)"
        )

    try:
        company = (page.evaluate(_COMPANY_JS) or "").strip()
    except Exception:
        company = ""

    # Truncation check: if the tail still carries a show-more affordance,
    # Jev may be reading an incomplete posting.
    tail = description[-120:].lower() if description else ""
    truncated = any(
        re.search(p, tail, re.IGNORECASE)
        for p in (r"…\s*más$", r"\.\.\.\s*más$", r"ver más$", r"see more$", r"show more$", r"más$")
    )
    if truncated:
        _safe_print(f"    desc: TRUNCATED tail=...{description[-60:]!r}")
    else:
        _safe_print(f"    desc_tail: ...{description[-60:]!r}")

    print(f"    company: {company or '(empty)'}")
    print(f"    title:   {title or '(empty)'}")

    return {
        "title": title,
        "description": description,
        "company": company,
        "url": url,
        "final_url": final_url,
        "truncated": truncated,
    }
