"""Landing page checks for the UTM audit, run in a headless browser (Playwright).

Each unique landing page is opened once with test UTMs and a test click ID, the
way a visitor arriving from an ad would see it. Four things are checked:

  page       the page loads (no 4xx/5xx)
  redirect   the UTMs and click ID survive every redirect to the final URL
  form       if the page has a form, its hidden UTM fields picked up the test
             values (Marketo forms render inline; Pardot/Account Engagement
             forms and handlers often sit in an iframe, so every frame is read)
  pixels     the tracking tag for each platform sending ads to the page made a
             request (LinkedIn Insight Tag, Meta Pixel, Google tag, DV360
             Floodlight, Reddit Pixel)

Nothing is submitted. A cookie banner can hold tags back until someone
accepts, so `consent_selector` is clicked first when it's set.

Install for live runs: pip install playwright && python -m playwright install chromium
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlsplit, urlunsplit

log = logging.getLogger(__name__)

TEST_VALUES = {
    "utm_source": "qa_src",
    "utm_medium": "qa_med",
    "utm_campaign": "qa_camp",
    "utm_content": "qa_content",
    "gclid": "qa_gclid",
}

DEFAULT_PIXELS = {
    "google_ads": ["googleadservices.com", "googletagmanager.com/gtag", "googleads.g.doubleclick.net"],
    "linkedin": ["snap.licdn.com", "px.ads.linkedin.com"],
    "meta": ["connect.facebook.net", "facebook.com/tr"],
    "dv360": ["fls.doubleclick.net", "ad.doubleclick.net/activity"],
    "reddit": ["redditstatic.com/ads/pixel.js", "alb.reddit.com"],
}
PIXEL_NAMES = {"google_ads": "Google tag", "linkedin": "LinkedIn Insight Tag", "meta": "Meta Pixel",
               "dv360": "DV360 Floodlight", "reddit": "Reddit Pixel"}

# Hidden field names differ by form tool and admin; any of these spellings count.
DEFAULT_FORM_FIELDS = {
    "utm_source": ["utm_source", "utmsource", "utm_source__c", "leadsource_detail"],
    "utm_medium": ["utm_medium", "utmmedium", "utm_medium__c"],
    "utm_campaign": ["utm_campaign", "utmcampaign", "utm_campaign__c"],
}


@dataclass
class PageResult:
    url: str
    status: int = 0
    final_url: str = ""
    form_found: bool = False
    hidden_fields: dict | None = None
    requests: list | None = None
    error: str = ""


def test_url(url: str) -> str:
    """The landing page with test values in place of whatever UTMs it had."""
    p = urlsplit(url)
    keep = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
            if k.lower() not in TEST_VALUES]
    query = "&".join(f"{k}={v}" for k, v in keep + list(TEST_VALUES.items()))
    return urlunsplit((p.scheme or "https", p.netloc, p.path, query, p.fragment))


def evaluate(result: PageResult, platforms: set[str], cfg: dict) -> list[tuple[str, str]]:
    """PageResult -> [(issue_code, message)]. Pure, so it is tested without a browser."""
    issues: list[tuple[str, str]] = []
    if result.error:
        return [("page_error", f"Page couldn't be checked: {result.error}")]
    if result.status >= 400:
        return [("page_404", f"Landing page returns {result.status}, so this spend goes nowhere")]
    final = dict(parse_qsl(urlsplit(result.final_url).query))
    lost = [k for k in ("utm_source", "utm_medium", "utm_campaign") if final.get(k) != TEST_VALUES[k]]
    if lost:
        where = urlsplit(result.final_url).netloc + urlsplit(result.final_url).path
        issues.append(("redirect_drops", f"Lands on {where} without {', '.join(lost)}: a redirect drops the UTMs"))
    if "google_ads" in platforms and final.get("gclid") != TEST_VALUES["gclid"] and not lost:
        issues.append(("redirect_drops", "A redirect drops gclid, so Google Ads can't match conversions to clicks"))

    if result.form_found and cfg.get("check_forms", True):
        fields = {k.lower(): v for k, v in (result.hidden_fields or {}).items()}
        names = {**DEFAULT_FORM_FIELDS, **(cfg.get("form_fields") or {})}
        missing, empty = [], []
        for utm, candidates in names.items():
            hit = next((n for n in fields if any(c.lower() == n or c.lower() in n for c in candidates)), None)
            if hit is None:
                missing.append(utm)
            elif fields[hit] != TEST_VALUES[utm]:
                empty.append(utm)
        if missing:
            issues.append(("form_no_utm_field", "The form has no hidden field for " + ", ".join(missing)
                           + ", so leads arrive without it"))
        if empty:
            issues.append(("form_utm_empty", "The form's hidden " + ", ".join(empty)
                           + " field didn't fill from the URL, so leads arrive without it"))

    if cfg.get("check_pixels", True):
        hosts = {**DEFAULT_PIXELS, **(cfg.get("pixels") or {})}
        reqs = result.requests or []
        for platform in sorted(platforms):
            patterns = hosts.get(platform) or []
            if patterns and not any(any(pat in r for pat in patterns) for r in reqs):
                issues.append(("pixel_missing", f"The {PIXEL_NAMES.get(platform, platform)} didn't fire on this page, "
                                                "so conversions from these ads go uncounted"))
    return issues


def load_pages(urls: list[str], cfg: dict) -> dict[str, PageResult]:
    """Open each URL in headless Chromium and record what a visitor's browser would see."""
    from playwright.sync_api import sync_playwright  # optional dependency

    wait_ms = int(cfg.get("wait_ms", 4000))
    consent = cfg.get("consent_selector") or ""
    out: dict[str, PageResult] = {}
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=cfg.get("chromium_path") or None)
        context = browser.new_context(user_agent=cfg.get("user_agent") or None)
        for url in urls:
            res = PageResult(url=url, requests=[])
            page = context.new_page()
            page.on("request", lambda r, res=res: res.requests.append(r.url))
            try:
                resp = page.goto(test_url(url), wait_until="domcontentloaded", timeout=30_000)
                res.status = resp.status if resp else 0
                if consent:
                    try:
                        page.click(consent, timeout=3_000)
                    except Exception:  # noqa: BLE001 - no banner is fine
                        pass
                page.wait_for_timeout(wait_ms)
                res.final_url = page.url
                hidden: dict[str, str] = {}
                for frame in page.frames:
                    try:
                        if frame.query_selector("form"):
                            res.form_found = True
                        for name, value in frame.eval_on_selector_all(
                                "form input[type=hidden]", "els => els.map(e => [e.name || e.id, e.value])"):
                            if name:
                                hidden[name] = value
                    except Exception:  # noqa: BLE001 - a cross-origin frame that can't be read
                        continue
                res.hidden_fields = hidden
            except Exception as exc:  # noqa: BLE001 - report it on the URL, keep going
                res.error = str(exc).splitlines()[0][:200]
            finally:
                page.close()
            out[url] = res
        browser.close()
    return out


# Sample results so `utm-audit --mock` shows what the checks find, without a browser.
def mock_results(urls: list[str]) -> dict[str, PageResult]:
    tracked = [f"https://{h}/x" for hs in DEFAULT_PIXELS.values() for h in hs]
    out = {}
    for url in urls:
        final = test_url(url).replace("http://", "https://")
        res = PageResult(url=url, status=200, final_url=final, requests=list(tracked))
        if "/webinars/" in url:
            res.form_found = True
            res.hidden_fields = {"utm_source": "qa_src", "utm_medium": "qa_med", "utm_campaign": ""}
        if "/events/old-" in url:
            res.status = 404
        if "/lp/reddit" in url:
            res.final_url = urlsplit(url)._replace(query="", scheme="https").geturl()
        out[url] = res
    return out
