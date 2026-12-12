"""Build LinkedIn job-search URLs from config.json entries and scrape posting IDs."""

from __future__ import annotations

import re
import time
import urllib.parse as up

from playwright.sync_api import Page


def _fetch_guest(page: Page, url: str) -> tuple[int, str]:
    """GET `url` via a fresh incognito context on the connected Chrome.

    Real browser fingerprint (so no 429 anti-bot challenge), but no cookies
    (so LinkedIn serves the plain guest HTML instead of the signed-in React
    bundle).
    """
    cdp_browser = page.context.browser
    if cdp_browser is None:
        return 0, ""
    ctx = cdp_browser.new_context()
    try:
        p = ctx.new_page()
        p.set_extra_http_headers({"Referer": "https://www.linkedin.com/jobs/"})
        resp = p.goto(url, wait_until="domcontentloaded", timeout=20_000)
        status = resp.status if resp is not None else 0
        html = p.content()
        return status, html
    except Exception as e:
        return 0, f"<!-- fetch error: {e} -->"
    finally:
        try:
            ctx.close()
        except Exception:
            pass

# LinkedIn's internal f_E codes.
_EXPERIENCE = {
    "internship": "1",
    "entry": "2",
    "associate": "3",
    "mid_senior": "4",
    "senior": "4",  # no distinct code — LinkedIn groups senior ICs under mid_senior
    "director": "5",
    "executive": "6",
}

# LinkedIn's internal f_WT codes.
_WORKPLACE = {
    "on-site": "1",
    "remote": "2",
    "hybrid": "3",
}


def build_linkedin_search_url(entry: dict, cfg: dict) -> str:
    """Assemble the LinkedIn /jobs/search URL for one `search_runs` entry."""
    date_opt = cfg["date_posted_options"][cfg["date_posted_filter"]]
    f_tpr = date_opt["linkedin_f_TPR"]

    # dedupe while keeping order
    def _unique(xs):
        seen, out = set(), []
        for x in xs:
            if x and x not in seen:
                seen.add(x)
                out.append(x)
        return out

    f_wt = ",".join(_unique(
        _WORKPLACE[w] for w in cfg.get("workplace_types", []) if w in _WORKPLACE
    ))
    f_e = ",".join(_unique(
        _EXPERIENCE[e] for e in cfg.get("experience_levels", []) if e in _EXPERIENCE
    ))

    locations = cfg.get("locations", [])
    location = locations[0] if locations else ""

    params = {
        "keywords": entry["search_query"],
        "location": location,
        "sortBy": "DD",  # date, descending
    }
    if f_tpr:
        params["f_TPR"] = f_tpr
    if f_wt:
        params["f_WT"] = f_wt
    if f_e:
        params["f_E"] = f_e

    return "https://www.linkedin.com/jobs/search/?" + up.urlencode(params)


# Guest HTML and search pages use several shapes for the same posting id.
_POSTING_ID_PATTERNS = [
    re.compile(r"/jobs/view/(\d+)"),
    re.compile(r"urn:li:jobPosting:(\d+)"),
    re.compile(r'data-entity-urn="[^"]*jobPosting:(\d+)'),
    re.compile(r'data-job-id="(\d+)"'),
    re.compile(r'data-occludable-job-id="(\d+)"'),
    re.compile(r"/jobs/[^/]*-at-[^/]*-(\d+)"),
    re.compile(r"currentJobId=(\d+)"),
]
# Alias kept for anywhere that still referenced the old name.
_POSTING_HREF_RE = _POSTING_ID_PATTERNS[0]


def _extract_ids(html: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for pat in _POSTING_ID_PATTERNS:
        for m in pat.finditer(html):
            pid = m.group(1)
            if pid not in seen and pid.isdigit() and len(pid) >= 8:
                seen.add(pid)
                found.append(pid)
    return found


_COLLECT_JS = """
() => {
  const out = [];
  const push = (v) => { if (v && !out.includes(v)) out.push(v); };
  // 1) Anchors whose href points at a job view.
  document.querySelectorAll('a[href*="/jobs/view/"]').forEach(a => {
    const h = a.getAttribute('href') || '';
    const m = h.match(/\\/jobs\\/view\\/(\\d+)/);
    if (m) push(m[1]);
  });
  // 2) LinkedIn's virtualized-list markers.
  document.querySelectorAll('[data-occludable-job-id]').forEach(el => {
    push(el.getAttribute('data-occludable-job-id'));
  });
  document.querySelectorAll('[data-job-id]').forEach(el => {
    const v = el.getAttribute('data-job-id') || '';
    if (/^\\d+$/.test(v)) push(v);
  });
  return out;
}
"""

_SCROLL_JS = """
() => {
  // 1) Known-good selectors first.
  const named = [
    'div.scaffold-layout__list-detail-inner',
    'div.jobs-search-results-list',
    'ul.scaffold-layout__list-container',
    'div.scaffold-layout__list',
  ];
  for (const sel of named) {
    const el = document.querySelector(sel);
    if (el && el.scrollHeight > el.clientHeight + 20) {
      const before = el.scrollTop;
      el.scrollBy(0, Math.max(400, el.clientHeight * 0.9));
      if (el.scrollTop !== before) return 'named:' + sel;
    }
  }
  // 2) Walk up from the first job card looking for any scrollable ancestor.
  const firstCard = document.querySelector(
    '[data-occludable-job-id], [data-job-id], a[href*="/jobs/view/"]'
  );
  if (firstCard) {
    let p = firstCard.parentElement;
    while (p) {
      const s = getComputedStyle(p);
      if ((s.overflowY === 'auto' || s.overflowY === 'scroll')
          && p.scrollHeight > p.clientHeight + 20) {
        const before = p.scrollTop;
        p.scrollBy(0, Math.max(400, p.clientHeight * 0.9));
        if (p.scrollTop !== before) return 'ancestor:' + p.tagName;
      }
      p = p.parentElement;
    }
  }
  // 3) Any element on the page with the most job cards; scroll its scrollable ancestor.
  const buckets = Array.from(document.querySelectorAll('ul, div')).map(el => ({
    el, n: el.querySelectorAll('[data-occludable-job-id], [data-job-id], a[href*="/jobs/view/"]').length
  })).filter(b => b.n >= 3).sort((a, b) => b.n - a.n);
  for (const {el} of buckets) {
    let p = el;
    while (p) {
      const s = getComputedStyle(p);
      if ((s.overflowY === 'auto' || s.overflowY === 'scroll')
          && p.scrollHeight > p.clientHeight + 20) {
        const before = p.scrollTop;
        p.scrollBy(0, Math.max(400, p.clientHeight * 0.9));
        if (p.scrollTop !== before) return 'bucket:' + p.tagName;
      }
      p = p.parentElement;
    }
  }
  window.scrollBy(0, 1500);
  return 'window';
}
"""


def _guest_url(entry: dict, cfg: dict, start: int = 0) -> str:
    """Build the LinkedIn guest-API URL (paginated HTML, 25 cards per page)."""
    date_opt = cfg["date_posted_options"][cfg["date_posted_filter"]]
    f_tpr = date_opt["linkedin_f_TPR"]
    location = (cfg.get("locations") or [""])[0]
    params = {
        "keywords": entry["search_query"],
        "location": location,
        "start": start,
        "sortBy": "DD",
    }
    if f_tpr:
        params["f_TPR"] = f_tpr
    return (
        "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search?"
        + up.urlencode(params)
    )


def find_posting_ids(
    page: Page, entry: dict, cfg: dict, limit: int = 20, debug: bool = True
) -> list[str]:
    """Return unique posting IDs for one search entry via LinkedIn's guest API.

    The signed-in /jobs/search page uses a virtualized React list that often
    fails to hydrate in an attached CDP session. The guest endpoint returns
    plain HTML cards, 25 per page, paginated by `start=`. Same geolocation
    since we still go through the user's Chrome.
    """
    ids: list[str] = []
    seen: set[str] = set()
    start = 0
    page_num = 0

    while len(ids) < limit and page_num < 8:
        url = _guest_url(entry, cfg, start=start)
        try:
            status, html = _fetch_guest(page, url)
        except Exception as e:
            if debug:
                print(f"    guest page {page_num} fetch failed: {e}")
            break

        page_ids: list[str] = []
        for pid in _extract_ids(html):
            if pid not in seen:
                seen.add(pid)
                page_ids.append(pid)
                ids.append(pid)

        if debug:
            print(
                f"    guest page {page_num} (start={start}) status={status} "
                f"html_len={len(html)} +{len(page_ids)} total={len(ids)}"
            )

        # If we got no IDs but the response was substantial, dump it for
        # inspection so we can adjust patterns.
        if not page_ids and len(html) > 1000:
            dump = f"_guest_dump_{page_num}.html"
            try:
                import pathlib

                pathlib.Path(dump).write_text(html, encoding="utf-8")
                if debug:
                    print(f"    wrote {dump} ({len(html)} bytes) for inspection")
            except Exception:
                pass

        if not page_ids:
            break  # exhausted or blocked

        page_num += 1
        start += 25
        time.sleep(0.4)  # polite

    return ids[:limit]


# Back-compat shim for any external callers of the old name. Signature changed:
# old was (page, url, limit). New callers should use `find_posting_ids`.
def find_posting_ids_on_page(page: Page, url: str, limit: int = 20) -> list[str]:  # noqa: ARG001
    raise RuntimeError(
        "find_posting_ids_on_page is deprecated — call find_posting_ids(page, entry, cfg, limit)."
    )
