"""UTM taxonomy audit: every landing page URL running in the ad platforms, checked
against the team's UTM rules, grouped, and given a sanitized version to paste back.

How it works
  1. Each ad platform lists the URLs its live and paused ads send people to,
     with the tracking parameters the platform adds on top (Google Ads final URL
     suffix, Meta URL parameters). See `fetch_ad_urls` on each connector.
  2. Each URL is checked against `utm_taxonomy` in settings.yaml: required
     parameters present, the right utm_source and utm_medium for the platform,
     lowercase, no spaces or stray characters, no misspelled or repeated
     parameters, https, and optionally a campaign naming pattern.
  3. Every value is sanitized (trimmed, lowercased, spaces to the separator,
     known variants like "fb" rewritten to "facebook"), and missing parameters
     are filled from the platform and campaign name. The result is a clean URL.
  4. URLs are grouped by platform, campaign and landing page, so the same URL
     used by 40 ads is one row, and a campaign that uses three different
     utm_campaign values stands out.

Each URL gets one status:
  pass     matches the taxonomy
  fix      has problems, and the sanitized URL fixes all of them
  review   has a problem a person has to decide on (an unknown utm_medium,
           a campaign name that breaks the pattern, no URL at all)

Placeholders the platform fills in at click time ({campaignid},
{{campaign.name}}, {{CAMPAIGN_ID}}) are accepted as they are.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit

import pandas as pd

log = logging.getLogger(__name__)

UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_id", "utm_term", "utm_content")
MACRO = re.compile(r"\{\{?[^{}]+\}?\}")
PLATFORM_LABEL = {"google_ads": "Google Ads", "linkedin": "LinkedIn", "meta": "Meta", "dv360": "DV360",
                  "reddit": "Reddit"}

DEFAULT_TAXONOMY: dict[str, Any] = {
    "required": ["utm_source", "utm_medium", "utm_campaign"],
    "optional": ["utm_id", "utm_content", "utm_term"],
    "separator": "_",
    "lowercase": True,
    "allowed_chars": "a-z0-9_.:-",
    "sources": {"google_ads": ["google"], "linkedin": ["linkedin"], "meta": ["meta", "facebook", "instagram"],
                "dv360": ["dv360"], "reddit": ["reddit"]},
    "mediums": {"google_ads": ["cpc", "paid_search"], "linkedin": ["paid_social"], "meta": ["paid_social"],
                "dv360": ["display", "video"], "reddit": ["paid_social"]},
    "synonyms": {},
    "campaign_pattern": "",
    "campaign_naming": {},
    "content_naming": {},
    "fill_campaign_from_name": True,
    "require_https": True,
}


@dataclass
class Taxonomy:
    required: list[str]
    optional: list[str]
    separator: str
    lowercase: bool
    allowed_chars: str
    sources: dict[str, list[str]]
    mediums: dict[str, list[str]]
    synonyms: dict[str, dict[str, str]]
    campaign_pattern: str
    fill_campaign_from_name: bool
    require_https: bool
    paid_field: str = ""
    paid_values: set[str] = field(default_factory=set)
    campaign_naming: dict = field(default_factory=dict)
    content_naming: dict = field(default_factory=dict)

    @classmethod
    def from_settings(cls, settings) -> "Taxonomy":
        raw = {**DEFAULT_TAXONOMY, **(settings.raw.get("utm_taxonomy") or {})}
        listify = lambda m: {k: [str(x).lower() for x in (v if isinstance(v, list) else [v])] for k, v in (m or {}).items()}
        paid = (settings.attribution.get("paid_identifier") or {})
        return cls(
            required=[k.lower() for k in raw["required"]],
            optional=[k.lower() for k in raw["optional"]],
            separator=str(raw["separator"]),
            lowercase=bool(raw["lowercase"]),
            allowed_chars=str(raw["allowed_chars"]),
            sources=listify(raw["sources"]),
            mediums=listify(raw["mediums"]),
            synonyms={k.lower(): {str(a).lower(): str(b) for a, b in (v or {}).items()}
                      for k, v in (raw["synonyms"] or {}).items()},
            campaign_pattern=str(raw.get("campaign_pattern") or ""),
            fill_campaign_from_name=bool(raw["fill_campaign_from_name"]),
            require_https=bool(raw["require_https"]),
            paid_field=str(paid.get("field") or "").strip().lower(),
            paid_values={str(v).strip().lower() for v in paid.get("values", []) or []},
            campaign_naming=_naming(raw.get("campaign_naming")),
            content_naming=_naming(raw.get("content_naming")),
        )

    @property
    def known_keys(self) -> list[str]:
        return list(dict.fromkeys(self.required + self.optional + list(UTM_KEYS)))

    def sanitize(self, key: str, value: str) -> str:
        """Clean one UTM value. Platform placeholders are left untouched."""
        if is_macro(value):
            return value.strip()
        v = value.strip()
        if self.lowercase:
            v = v.lower()
        sep = self.separator
        # A run of spaces/underscores/hyphens that holds a space, or more than one
        # character, becomes one separator ("Search - Non Brand" -> search_non_brand),
        # while a lone hyphen inside a word stays (non-brand).
        v = re.sub(r"[\s_\-]*\s[\s_\-]*|[_\-]{2,}", sep, v)
        v = re.sub(r"[/\\|+&=?#,;]+" if ":" in self.allowed_chars else r"[/\\|+&=?#,;:]+", sep, v)
        if self.allowed_chars:
            v = re.sub(f"[^{self.allowed_chars}]", "", v)
        if sep:
            v = re.sub(re.escape(sep) + "{2,}", sep, v).strip(sep + "-.")
        return self.synonyms.get(key, {}).get(v, v)


def _naming(raw) -> dict:
    """Positional naming spec: {"fields": [...], "values": {field: [codes]}}; empty when unset."""
    raw = raw or {}
    fields = [str(f).strip().lower() for f in raw.get("fields") or []]
    if not fields:
        return {}
    values = {str(k).strip().lower(): {str(x).strip().lower() for x in (v if isinstance(v, list) else [v])}
              for k, v in (raw.get("values") or {}).items()}
    return {"fields": fields, "values": values, "separator": str(raw.get("separator") or "_")}


def check_naming(value: str, spec: dict, label: str) -> list[str]:
    """Check a utm_campaign or utm_content against a positional naming spec.

    Each position is one field; a position named "a-b" holds two fields joined by
    a hyphen (channel-platform, yyyy-mm). "x" always means not applicable.
    Returns plain-language problems; empty when the name follows the spec.
    """
    if not spec or not value or is_macro(value):
        return []
    parts = value.split(spec["separator"])
    fields = spec["fields"]
    if len(parts) != len(fields):
        return [f"{label} has {len(parts)} parts, the naming convention has {len(fields)} "
                f"({spec['separator'].join(fields)})"]
    problems = []
    for pos, (name, part) in enumerate(zip(fields, parts), start=1):
        names = name.split("-") if "-" in name else [name]
        vals = part.split("-", len(names) - 1) if len(names) > 1 else [part]
        if len(vals) != len(names):
            problems.append(f"position {pos} ({name}) is '{part}', expected {'-'.join(names)}")
            continue
        for n, v in zip(names, vals):
            if v == "x":
                continue
            if n == "yyyy" and not re.fullmatch(r"20\d{2}", v):
                problems.append(f"position {pos} ({name}) year '{v}' isn't yyyy")
            elif n == "mm" and not re.fullmatch(r"0[1-9]|1[0-2]", v):
                problems.append(f"position {pos} ({name}) month '{v}' isn't mm")
            elif n in spec["values"] and v not in spec["values"][n]:
                problems.append(f"position {pos} ({n}) '{v}' isn't in your list")
    return problems


def is_macro(value: str) -> bool:
    return bool(MACRO.search(value or ""))


@dataclass
class Issue:
    code: str
    message: str
    fixable: bool


@dataclass
class UrlCheck:
    url: str
    params: list[tuple[str, str]]
    issues: list[Issue]
    clean_url: str

    @property
    def status(self) -> str:
        if not self.issues:
            return "pass"
        return "fix" if all(i.fixable for i in self.issues) else "review"


# --- building the URL the visitor actually lands on ---------------------------

def apply_suffix(url: str, suffix: str) -> str:
    """Add a tracking suffix (Google final URL suffix, Meta URL parameters) to a URL."""
    suffix = (suffix or "").strip().lstrip("?&")
    if not url or not suffix:
        return url or ""
    base, hash_, frag = url.partition("#")
    joiner = "&" if "?" in base else "?"
    if base.endswith(("?", "&")):
        joiner = ""
    return f"{base}{joiner}{suffix}{hash_}{frag}"


def _encode(value: str) -> str:
    # Keep placeholders readable: {campaignid} and {{campaign.name}} stay as typed.
    return quote(value, safe="{}._-~:")


def _rebuild(parts, params: list[tuple[str, str]]) -> str:
    query = "&".join(f"{_encode(k)}={_encode(v)}" for k, v in params)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def landing_page(url: str) -> str:
    """Host + path, without the query: what the ads have in common. A bare "box.com/ai" works too."""
    url = (url or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    p = urlsplit(url)
    host = p.netloc.lower().removeprefix("www.")
    return f"{host}{p.path.rstrip('/') or '/'}" if host else ""


# --- checking one URL ---------------------------------------------------------

def _typo_of(key: str, known: list[str]) -> list[str]:
    """utm_campain -> utm_campaign, utmsource -> utm_source; utm_campaign_id is not a typo."""
    k = key.replace("-", "_").replace(" ", "_")
    if k in known:
        return [k]
    return [c for c in difflib.get_close_matches(k, known, n=3, cutoff=0.85) if abs(len(c) - len(k)) <= 2][:1]


def check_url(url: str, platform: str, campaign_name: str, campaign_id: str, tax: Taxonomy,
              tracker_row: dict | None = None, use_tracker: bool = False) -> UrlCheck:
    """Check one URL. With a tracker loaded (use_tracker), the campaign's approved row wins over
    guesses, and a campaign that isn't in the tracker needs review."""
    issues: list[Issue] = []
    url = (url or "").strip()
    if not url:
        return UrlCheck(url, [], [Issue("no_url", "No landing page URL on this ad (fine for a "
                                                 "lead gen form with no website link)", False)], "")
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return UrlCheck(url, [], [Issue("bad_url", "Not a full URL (needs https:// and a domain)", False)], "")

    if tax.require_https and parts.scheme == "http":
        issues.append(Issue("http", "Uses http instead of https", True))
        parts = parts._replace(scheme="https")

    params = parse_qsl(parts.query, keep_blank_values=True)
    out: list[tuple[str, str]] = []
    seen: dict[str, int] = {}
    known = tax.known_keys
    for key, value in params:
        k = key.strip().lower()
        if k != key:
            issues.append(Issue("key_format", f"Parameter name '{key}' should be '{k}'", True))
        if (k.startswith("utm") or difflib.get_close_matches(k, known, n=1, cutoff=0.85)) and k not in known:
            near = _typo_of(k, known)
            if near:
                issues.append(Issue("misspelled_key", f"'{key}' looks like a typo for '{near[0]}'", True))
                k = near[0]
            else:
                issues.append(Issue("unknown_key", f"'{key}' isn't in the UTM taxonomy", False))
                out.append((key, value))
                continue
        if k in known:
            if k in seen:
                prev = out[seen[k]][1]
                same = prev == value
                issues.append(Issue("duplicate_key",
                                    f"{k} appears twice" + ("" if same else f" ('{prev}' and '{value}'); the first is kept"),
                                    same))
                continue
            clean = tax.sanitize(k, value)
            if clean != value and value.strip():
                issues.append(Issue("value_format", f"{k}='{value}' should be '{clean}'", True))
            if not clean:
                issues.append(Issue("empty_value", f"{k} is empty", k not in tax.required))
                if k not in tax.required:
                    continue
            seen[k] = len(out)
            out.append((k, clean))
        else:
            out.append((key, value))

    values = {k: v for k, v in out}
    t = tracker_row or {}
    defaults = {"utm_source": t.get("utm_source") or tax.sources.get(platform, [None])[0],
                "utm_medium": t.get("utm_medium") or tax.mediums.get(platform, [None])[0],
                "utm_campaign": t.get("utm_campaign") or (tax.sanitize("utm_campaign", campaign_name)
                                                          if tax.fill_campaign_from_name else None)}

    def put(k: str, v: str) -> None:
        if k in seen:
            out[seen[k]] = (k, v)
        else:
            seen[k] = len(out)
            out.append((k, v))
        values[k] = v

    for k in tax.required:
        if not values.get(k):
            fill = defaults.get(k)
            src = "from the tracker" if t.get(k) else "suggested"
            issues.append(Issue("missing", f"Missing {k}" + (f" ({src}: {fill})" if fill else ""), bool(fill)))
            if fill:
                put(k, fill)

    if tracker_row:
        for k in ("utm_source", "utm_medium", "utm_campaign", "utm_content"):
            want, have = t.get(k, ""), values.get(k, "")
            if not want or not have or have == want:
                continue
            if is_macro(have):
                # Meta's {{campaign.name}} sends the campaign name exactly as typed.
                if re.search(r"\{\{\s*campaign\.name\s*\}\}", have, re.I) and campaign_name != want:
                    issues.append(Issue("macro_name", f"{have} sends '{campaign_name}', but the tracker says '{want}'", True))
                    put(k, want)
                continue
            issues.append(Issue("tracker_mismatch", f"{k}='{have}' but the tracker says '{want}'", True))
            put(k, want)
        page = landing_page(t.get("landing_page", ""))
        if page and landing_page(url) != page:
            issues.append(Issue("wrong_page", f"Goes to {landing_page(url)}, but the tracker sends this campaign to "
                                f"{page}", False))
    elif use_tracker:
        issues.append(Issue("not_in_tracker", f"'{campaign_name}' isn't in the tracker, so nobody approved these tags",
                            False))

    before = dict(values)
    for k, allowed_map, label in (("utm_source", tax.sources, "source"), ("utm_medium", tax.mediums, "medium")):
        allowed = allowed_map.get(platform)
        v = values.get(k, "")
        if not allowed or not v or is_macro(v) or v in allowed:
            continue
        if len(allowed) == 1 or k == "utm_source":
            issues.append(Issue(f"wrong_{label}", f"{k}='{v}' on a {PLATFORM_LABEL.get(platform, platform)} ad should be "
                                + " or ".join(f"'{a}'" for a in allowed), True))
            put(k, allowed[0])
        else:
            issues.append(Issue(f"wrong_{label}", f"{k}='{v}' isn't one of " + ", ".join(allowed), False))

    if tax.paid_field and tax.paid_values:
        v = before.get(tax.paid_field, "")
        if v and not is_macro(v) and v not in tax.paid_values:
            fixed = values.get(tax.paid_field, "") in tax.paid_values
            issues.append(Issue("not_paid", f"{tax.paid_field}='{v}' reads as organic, so its pipeline is left out of "
                                "paid reporting", fixed))

    camp = values.get("utm_campaign", "")
    if tax.campaign_pattern and camp and not is_macro(camp) and not re.fullmatch(tax.campaign_pattern, camp):
        issues.append(Issue("campaign_pattern", f"utm_campaign='{camp}' doesn't follow the naming pattern", False))
    if (tax.campaign_pattern and not tracker_row and re.search(r"\{\{\s*campaign\.name\s*\}\}", camp, re.I)
            and campaign_name and not re.fullmatch(tax.campaign_pattern, campaign_name)):
        issues.append(Issue("macro_name", f"{camp} sends '{campaign_name}' as typed, which breaks the naming pattern",
                            False))

    for msg in check_naming(camp, tax.campaign_naming, "utm_campaign"):
        issues.append(Issue("campaign_naming", msg, False))
    for msg in check_naming(values.get("utm_content", ""), tax.content_naming, "utm_content"):
        issues.append(Issue("content_naming", msg, False))

    uid = values.get("utm_id", "")
    if uid and not is_macro(uid) and campaign_id and uid != str(campaign_id):
        issues.append(Issue("utm_id_mismatch", f"utm_id='{uid}' but the campaign ID is {campaign_id}", True))
        put("utm_id", str(campaign_id))

    # Required keys first in taxonomy order, then the rest as they were.
    order = {k: i for i, k in enumerate(tax.known_keys)}
    out.sort(key=lambda kv: order.get(kv[0], len(order)))
    return UrlCheck(url, params, issues, _rebuild(parts, out))


# --- the approved tracker -----------------------------------------------------

TRACKER_COLUMNS = ["platform", "campaign", "utm_source", "utm_medium", "utm_campaign", "utm_content", "landing_page",
                   "sfdc_campaign_id", "salesforce_campaign_name"]
_ALIASES = {"campaign_name": "campaign", "url": "landing_page", "destination_url": "landing_page", "landing_page_url": "landing_page",
            "source": "utm_source", "medium": "utm_medium", "content": "utm_content", "site_url": "landing_page",
            "sfcid": "sfdc_campaign_id", "salesforce_campaign_id": "sfdc_campaign_id", "sfdc_id": "sfdc_campaign_id",
            "sflsa": "salesforce_campaign_name", "sfdc_campaign_name": "salesforce_campaign_name"}
_PLATFORM_NAMES = {"google": "google_ads", "google ads": "google_ads", "adwords": "google_ads", "linkedin": "linkedin",
                   "facebook": "meta", "instagram": "meta", "meta": "meta", "dv360": "dv360",
                   "display & video 360": "dv360", "display and video 360": "dv360", "reddit": "reddit"}


def _platform_from_source(source: str, tax: Taxonomy) -> str:
    """Map a utm_source value to its platform via the taxonomy, then common names; '' matches any platform."""
    v = source.strip().lower()
    if not v:
        return ""
    v = (tax.synonyms.get("utm_source") or {}).get(v, v)
    for platform, allowed in tax.sources.items():
        if v in allowed:
            return platform
    return {"youtube": "google_ads"}.get(v) or _PLATFORM_NAMES.get(v, v)


def tracker_from_frame(df: pd.DataFrame, tax: Taxonomy) -> pd.DataFrame:
    """Normalize a tracker sheet: header spellings, platform names, and clean UTM values."""
    df = df.copy()
    df.columns = [_ALIASES.get(c, c) for c in (str(c).strip().lower().replace(" ", "_") for c in df.columns)]
    if "utm_campaign" not in df:
        raise ValueError("The UTM tracker needs a 'utm_campaign' column")
    if "campaign" not in df:
        # The template builds the campaign name and uses it in the ad platform as is.
        df["campaign"] = df["utm_campaign"]
    df = df.reindex(columns=TRACKER_COLUMNS).fillna("").astype(str)
    # The tracker template has no platform column: utm_source says which platform a row belongs to.
    # A platform column, if a team keeps one, still wins.
    df["platform"] = [_PLATFORM_NAMES.get(p.strip().lower(), p.strip().lower().replace(" ", "_")) if p.strip()
                      else _platform_from_source(s, tax) for p, s in zip(df["platform"], df["utm_source"])]
    for k in ("utm_source", "utm_medium", "utm_campaign", "utm_content"):
        df[k] = [tax.sanitize(k, v) if v.strip() else "" for v in df[k]]
    df["campaign"] = df["campaign"].str.strip()
    return df[df["campaign"] != ""].reset_index(drop=True)


def load_tracker(settings, tax: Taxonomy) -> pd.DataFrame | None:
    """The team's approved UTMs: a CSV in the repo, or a Google Sheet tab (UTM_TRACKER_SHEET_ID)."""
    from .config import ROOT, env

    cfg = settings.raw.get("utm_tracker") or {}
    if env("UTM_TRACKER_SHEET_ID"):
        import gspread  # optional dependency

        gc = gspread.service_account(filename=env("GOOGLE_APPLICATION_CREDENTIALS"))
        ws = gc.open_by_key(env("UTM_TRACKER_SHEET_ID")).worksheet(cfg.get("sheet_tab") or "UTM tracker")
        return tracker_from_frame(pd.DataFrame(ws.get_all_records()), tax)
    path = cfg.get("csv")
    if path:
        p = (ROOT / path) if not str(path).startswith("/") else Path(path)
        if p.exists():
            return tracker_from_frame(pd.read_csv(p, dtype=str), tax)
        log.warning("UTM tracker %s not found; checking against the naming rules only", p)
    return None


def _tracker_index(tracker: pd.DataFrame | None) -> dict[tuple[str, str], dict]:
    if tracker is None:
        return {}
    return {(r["platform"], r["campaign"].lower()): r for r in tracker.to_dict(orient="records")}


def _tracker_row(index: dict, platform: str, campaign: str) -> dict | None:
    return index.get((platform, campaign.lower())) or index.get(("", campaign.lower()))


# --- the audit ----------------------------------------------------------------

AD_COLUMNS = ["platform", "campaign_id", "campaign_name", "group_name", "ad_id", "ad_name", "status",
              "url", "suffix", "suffix_level"]


@dataclass
class AuditResult:
    ads: pd.DataFrame        # one row per ad, with its check
    urls: pd.DataFrame       # one row per platform + campaign + unique URL (the grouped view)
    campaigns: pd.DataFrame  # one row per campaign: URL count, statuses, utm_campaign values in use
    issues: pd.DataFrame     # how often each kind of problem appears
    modes: dict[str, str]
    generated_at: str
    not_live: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(columns=TRACKER_COLUMNS))
    tracking: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(columns=["platform", "check", "ok", "detail"]))
    unmatched_leads: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(columns=["utm_campaign", "leads"]))

    def tables(self) -> dict[str, pd.DataFrame]:
        return {"utm_audit": self.urls, "utm_audit_campaigns": self.campaigns, "utm_audit_issues": self.issues,
                "utm_audit_not_live": self.not_live, "utm_audit_tracking": self.tracking}

    def summary(self) -> dict[str, Any]:
        c = Counter(self.urls["status"]) if not self.urls.empty else Counter()
        spend = float(self.urls["est_weekly_spend"].sum()) if "est_weekly_spend" in self.urls else 0.0
        risk = float(self.urls.loc[self.urls["status"] != "pass", "est_weekly_spend"].sum()) if spend else 0.0
        return {"urls": len(self.urls), "ads": len(self.ads), "pass": c["pass"], "fix": c["fix"], "review": c["review"],
                "compliance_pct": round(100 * c["pass"] / len(self.urls)) if len(self.urls) else 100,
                "weekly_spend": round(spend, 2), "spend_at_risk": round(risk, 2),
                "new_ads": int(self.ads["new"].sum()) if "new" in self.ads else 0,
                "not_live": len(self.not_live)}

    def to_json(self) -> dict:
        """The shape the dashboard's UTM audit tab reads."""
        def rows(df):
            return df.astype(object).where(df.notna(), None).to_dict(orient="records")

        return {"generated_at": self.generated_at, "modes": self.modes, "summary": self.summary(),
                "urls": rows(self.urls), "campaigns": rows(self.campaigns), "issues": rows(self.issues),
                "not_live": rows(self.not_live), "tracking": rows(self.tracking),
                "unmatched_leads": rows(self.unmatched_leads)}


ExtraIssues = Callable[[str, str, str], list[tuple[str, str]]]   # (platform, landing_page, utm_campaign) -> issues


def audit(ad_urls: pd.DataFrame, tax: Taxonomy, modes: dict[str, str] | None = None,
          tracker: pd.DataFrame | None = None, extra_issues: ExtraIssues | None = None) -> AuditResult:
    """Check every ad's URL, then group identical URLs by platform and campaign.

    tracker       approved UTMs per campaign; its values win, and campaigns missing from it need review
    extra_issues  problems found outside the URL itself (landing page, form, pixels, Salesforce Campaign);
                  these always need a person, so they make a URL "review"
    """
    ads = ad_urls.reindex(columns=AD_COLUMNS).fillna("").astype(str).copy()
    for col in ("new", "spend"):
        if col in ad_urls:
            ads[col] = ad_urls[col].values
    index = _tracker_index(tracker)
    ads["final_url"] = [apply_suffix(u, s) for u, s in zip(ads["url"], ads["suffix"])]
    checks = []
    for u, p, n, i in zip(ads["final_url"], ads["platform"], ads["campaign_name"], ads["campaign_id"]):
        row = _tracker_row(index, p, n)
        c = check_url(u, p, n, i, tax, tracker_row=row, use_tracker=tracker is not None)
        if extra_issues and c.url:
            clean_camp = dict(parse_qsl(urlsplit(c.clean_url).query)).get("utm_campaign", "")
            seen_codes = set()
            for code, msg in extra_issues(p, landing_page(u), clean_camp):
                if (code, msg) not in seen_codes:
                    seen_codes.add((code, msg))
                    c.issues.append(Issue(code, msg, False))
        checks.append(c)
    ads["status"] = ads["status"].str.lower()
    ads["in_tracker"] = [_tracker_row(index, p, n) is not None for p, n in zip(ads["platform"], ads["campaign_name"])]
    ads["_i"] = range(len(ads))
    ads["check"] = [c.status for c in checks]
    ads["issues"] = [" | ".join(i.message for i in c.issues) for c in checks]
    ads["issue_codes"] = [",".join(dict.fromkeys(i.code for i in c.issues)) for c in checks]
    ads["clean_url"] = [c.clean_url for c in checks]
    ads["landing_page"] = ads["final_url"].map(landing_page)
    for k in ("utm_source", "utm_medium", "utm_campaign"):
        ads[k] = [dict(c.params).get(k, "") for c in checks]
    if "new" not in ads:
        ads["new"] = False
    if "spend" not in ads:
        ads["spend"] = 0.0
    ads["spend"] = pd.to_numeric(ads["spend"], errors="coerce").fillna(0.0)

    keys = ["platform", "campaign_id", "campaign_name", "final_url"]
    urls = ads.groupby(keys, sort=False).agg(
        landing_page=("landing_page", "first"), check=("check", "first"), issues=("issues", "first"),
        issue_codes=("issue_codes", "first"), clean_url=("clean_url", "first"),
        utm_source=("utm_source", "first"), utm_medium=("utm_medium", "first"), utm_campaign=("utm_campaign", "first"),
        ads=("ad_id", "count"), active_ads=("status", lambda s: int(s.isin(["active", "enabled"]).sum())),
        new_ads=("new", lambda s: int(pd.Series(s).astype(bool).sum())), est_weekly_spend=("spend", "sum"),
        in_tracker=("in_tracker", "first"),
        ad_names=("ad_name", lambda s: "; ".join(list(dict.fromkeys(s))[:5])),
        suffix_level=("suffix_level", "first"), _i=("_i", "first"),
    ).reset_index().rename(columns={"check": "status"})
    urls["platform_label"] = urls["platform"].map(lambda p: PLATFORM_LABEL.get(p, p))
    rank = {"review": 0, "fix": 1, "pass": 2}
    urls = urls.sort_values(["platform", "campaign_name", "status"],
                            key=lambda s: s.map(rank) if s.name == "status" else s).reset_index(drop=True)

    camp_rows = []
    for (platform, cid, name), g in urls.groupby(["platform", "campaign_id", "campaign_name"], sort=False):
        # Compared after cleaning, so "Search - Brand" and "search_brand" count as one value.
        variants = sorted({dict(parse_qsl(urlsplit(u).query)).get("utm_campaign", "") for u in g["clean_url"] if u} - {""})
        st = Counter(g["status"])
        camp_rows.append({
            "platform": platform, "platform_label": PLATFORM_LABEL.get(platform, platform),
            "campaign_id": cid, "campaign_name": name, "urls": len(g), "ads": int(g["ads"].sum()),
            "pass": st["pass"], "fix": st["fix"], "review": st["review"],
            "est_weekly_spend": round(float(g["est_weekly_spend"].sum()), 2),
            "in_tracker": bool(g["in_tracker"].iloc[0]),
            "utm_campaign_values": ", ".join(variants), "consistent": len(variants) <= 1,
            "landing_pages": ", ".join(sorted(set(g["landing_page"]) - {""})),
        })
    campaigns = pd.DataFrame(camp_rows)

    counter: Counter = Counter()
    fixable: dict[str, bool] = {}
    example: dict[str, str] = {}
    for i_ad in urls["_i"]:
        first: dict[str, Issue] = {}
        for i in checks[i_ad].issues:
            first.setdefault(i.code, i)
        for i in first.values():
            counter[i.code] += 1
            fixable[i.code] = fixable.get(i.code, True) and i.fixable
            example.setdefault(i.code, i.message)
    issues = pd.DataFrame([{"code": k, "label": ISSUE_LABELS.get(k, k), "urls": n, "auto_fix": fixable[k],
                            "example": example[k]} for k, n in counter.most_common()],
                          columns=["code", "label", "urls", "auto_fix", "example"])

    not_live = pd.DataFrame(columns=TRACKER_COLUMNS)
    if tracker is not None:
        live = {(p, n.lower()) for p, n in zip(ads["platform"], ads["campaign_name"])}
        live_any = {n for _, n in live}
        mask = [((r["platform"], r["campaign"].lower()) not in live) and not (r["platform"] == "" and r["campaign"].lower() in live_any)
                for r in tracker.to_dict(orient="records")]
        not_live = tracker[mask].reset_index(drop=True)

    return AuditResult(ads=ads.drop(columns="_i"), urls=urls.drop(columns="_i"), campaigns=campaigns, issues=issues,
                       modes=modes or {}, generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                       not_live=not_live)


ISSUE_LABELS = {
    "no_url": "No landing page URL",
    "bad_url": "Not a full URL",
    "http": "http instead of https",
    "key_format": "Uppercase parameter name",
    "misspelled_key": "Misspelled parameter",
    "unknown_key": "Parameter not in taxonomy",
    "duplicate_key": "Parameter repeated",
    "value_format": "Value needs cleaning (case, spaces, characters)",
    "empty_value": "Empty value",
    "missing": "Missing required parameter",
    "wrong_source": "Wrong utm_source for the platform",
    "wrong_medium": "Wrong utm_medium for the platform",
    "not_paid": "Won't count as paid pipeline",
    "campaign_pattern": "utm_campaign breaks the naming pattern",
    "campaign_naming": "utm_campaign doesn't follow the naming convention",
    "content_naming": "utm_content doesn't follow the naming convention",
    "utm_id_mismatch": "utm_id isn't the campaign ID",
    "tracker_mismatch": "Differs from the tracker",
    "not_in_tracker": "Campaign not in the tracker",
    "wrong_page": "Different page than the tracker",
    "macro_name": "Macro sends the raw campaign name",
    "page_404": "Landing page is broken",
    "page_error": "Landing page couldn't be loaded",
    "redirect_drops": "Redirect drops the UTMs or click ID",
    "form_no_utm_field": "Form has no hidden UTM field",
    "form_utm_empty": "Form's hidden UTM field doesn't fill",
    "pixel_missing": "Tracking pixel didn't fire",
    "no_sf_campaign": "No Salesforce Campaign",
    "sf_campaign_inactive": "Salesforce Campaign inactive",
}


# --- running it ---------------------------------------------------------------

def collect_urls(sources) -> tuple[pd.DataFrame, dict[str, str]]:
    """Ask every ad source for its ad URLs. A source that fails is reported, not fatal."""
    frames, modes = [], {}
    for src in sources:
        try:
            rows = src.fetch_ad_urls()
            frames.append(pd.DataFrame(rows, columns=AD_COLUMNS))
            modes[src.platform] = src.mode
        except Exception as exc:  # noqa: BLE001 - one platform failing shouldn't hide the others
            modes[src.platform] = f"error: {exc}"
    df = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=AD_COLUMNS)
    return df, modes


def estimate_spend(sources, ads: pd.DataFrame, days: int = 7) -> pd.Series:
    """Each ad's share of its campaign's spend over the last `days` days.

    Ad-level spend reports differ by platform, so the campaign's spend is split
    evenly across its active ads. Good enough to rank what to fix first.
    """
    end = date.today() - timedelta(days=1)
    start = end - timedelta(days=days - 1)
    spend: dict[tuple[str, str], float] = {}
    for src in sources:
        try:
            daily = src.fetch_daily(start, end)
        except Exception:  # noqa: BLE001 - spend is a nice-to-have here
            log.warning("%s: couldn't pull spend for the UTM audit", src.platform)
            continue
        for (cid, name), v in daily.groupby(["campaign_id", "campaign_name"])["spend"].sum().items():
            spend[(src.platform, str(cid))] = float(v)
            spend.setdefault((src.platform, "name:" + str(name).lower()), float(v))
    active = ads["status"].str.lower().isin(["active", "enabled"])
    per_campaign = active.groupby([ads["platform"], ads["campaign_id"]]).transform("sum").clip(lower=1)
    total = [spend.get((p, c), spend.get((p, "name:" + n.lower()), 0.0))
             for p, c, n in zip(ads["platform"], ads["campaign_id"], ads["campaign_name"])]
    return (pd.Series(total, index=ads.index) * active / per_campaign).round(2)


def _load_seen(path: Path) -> set[str] | None:
    try:
        return set(json.loads(path.read_text()))
    except (FileNotFoundError, ValueError):
        return None


def run_audit(settings, mock: bool = False, platforms: list[str] | None = None, local_only: bool = False,
              page_checks: str = "all", notify: bool = False) -> AuditResult:
    """The whole audit: pull URLs, load the tracker, check pages and Salesforce, then write and alert.

    page_checks: "all" pages, only pages of "new" ads (the daily run), or "off".
    notify:      post new mis-tagged ads to Slack (the daily run).
    """
    from . import crm_campaigns
    from . import page_checks as pc
    from .config import ROOT
    from .sources import build_ad_sources
    from .stores import build_store

    tax = Taxonomy.from_settings(settings)
    sources = [s for s in build_ad_sources(settings, force_mock=mock, anomaly_week_start=None)
               if not platforms or s.platform in platforms]
    ads, modes = collect_urls(sources)

    # New since the last scan (ad IDs are kept between runs in the state file).
    watch = settings.raw.get("utm_watch") or {}
    state = ROOT / watch.get("state_file", "state/utm_seen_ads.json")
    keys = (ads["platform"] + ":" + ads["ad_id"].astype(str)).tolist()
    seen = _load_seen(state)
    ads["new"] = [seen is not None and k not in seen for k in keys]
    if mock and seen is None:
        ads["new"] = ads["ad_id"].isin(SAMPLE_NEW_ADS)
    ads["spend"] = estimate_spend(sources, ads)

    tracker = load_tracker(settings, tax)
    if tracker is None and mock:
        tracker = tracker_from_frame(pd.read_csv(ROOT / "examples" / "utm_tracker_example.csv", dtype=str), tax)

    # Landing pages: one browser visit per page, checked for the platforms that send ads to it.
    page_cfg = settings.raw.get("page_checks") or {}
    page_issues: dict[str, list[tuple[str, str]]] = {}
    if page_checks != "off" and page_cfg.get("enabled", True):
        finals = ads.assign(final=[apply_suffix(u, s) for u, s in zip(ads["url"], ads["suffix"])])
        finals = finals[finals["final"] != ""]
        if page_checks == "new":
            finals = finals[finals["new"]]
        targets = finals.groupby(finals["final"].map(landing_page)).agg(url=("final", "first"),
                                                                         platforms=("platform", lambda s: set(s)))
        try:
            loaded = (pc.mock_results if mock else lambda u: pc.load_pages(u, page_cfg))(list(targets["url"]))
            for lp, row in targets.iterrows():
                page_issues[lp] = pc.evaluate(loaded[row["url"]], row["platforms"], page_cfg)
        except ImportError:
            log.warning("Page checks skipped: install playwright (pip install playwright && "
                        "python -m playwright install chromium)")
            modes["page_checks"] = "skipped: playwright not installed"

    sf = crm_campaigns.load(settings, mock=mock)
    modes["salesforce_campaigns"] = sf.mode

    def extra(platform: str, lp: str, utm_campaign: str) -> list[tuple[str, str]]:
        found = [i for i in page_issues.get(lp, []) if not (i[0] == "pixel_missing" and _pixel_for(i[1]) != platform)]
        return found + sf.issues_for(utm_campaign)

    result = audit(ads, tax, modes, tracker=tracker, extra_issues=extra)
    result.unmatched_leads = sf.unmatched_leads
    tracking = []
    for src in sources:
        try:
            tracking.extend(src.tracking_checks())
        except Exception as exc:  # noqa: BLE001
            tracking.append({"platform": src.platform, "check": "Tracking setup", "ok": False, "detail": f"Couldn't check: {exc}"})
    result.tracking = pd.DataFrame(tracking, columns=["platform", "check", "ok", "detail"])

    out = settings.output_dir / "utm_audit"
    out.mkdir(parents=True, exist_ok=True)
    result.ads.to_csv(out / "ads.csv", index=False)
    for name, df in result.tables().items():
        df.to_csv(out / f"{name.removeprefix('utm_audit_') if name != 'utm_audit' else 'urls'}.csv", index=False)
    result.unmatched_leads.to_csv(out / "unmatched_leads.csv", index=False)
    (out / "utm_audit.json").write_text(json.dumps(result.to_json(), indent=1, default=str))
    if not local_only and settings.store != "csv":
        build_store(settings, force_local=False).write(date.today(), result.tables())

    fixes = fix_list(result)
    fixes.to_csv(out / "fixes.csv", index=False)
    if not mock and not any(str(v).startswith("error") for v in modes.values()):
        save_repository(settings, result, {s.platform for s in sources}, use_sheet=not local_only)
    if notify:
        from .notify import send

        sheet_url = ""
        if not fixes.empty and not mock:
            try:
                sheet_url = publish_fix_sheet(settings, fixes)
            except Exception:  # noqa: BLE001 - a Sheets failure must not stop the alert
                log.exception("Couldn't write the UTM fix list to Google Sheets")
        text = new_ads_alert(result) if page_checks == "new" else fixes_message(result)
        if text:
            link = (f"Fix list: <{sheet_url}|open the Google Sheet>" if sheet_url
                    else "Fix list: output/utm_audit/fixes.csv in the run's files")
            send(settings, text + "\n" + link, kind="failure")
    if not mock and not any(str(v).startswith("error") for v in modes.values()):
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps(sorted(set(keys) | (seen or set()))))
    return result


FIX_COLUMNS = ["Done", "Status", "Platform", "Campaign", "Ads", "New this week", "Weekly spend", "Problem",
               "Current URL", "Clean URL (paste this)", "Ad names"]


def fix_list(result: AuditResult) -> pd.DataFrame:
    """Every URL that needs a change, costliest first: the sheet the team works through."""
    u = result.urls
    if u.empty:
        return pd.DataFrame(columns=FIX_COLUMNS)
    u = u[u["status"] != "pass"].copy()
    if u.empty:
        return pd.DataFrame(columns=FIX_COLUMNS)
    u["_rank"] = u["status"].map({"review": 0, "fix": 1}).fillna(2)
    spend = u["est_weekly_spend"] if "est_weekly_spend" in u else 0
    u["_spend"] = spend
    u = u.sort_values(["_spend", "_rank"], ascending=[False, True])
    return pd.DataFrame({
        "Done": "",
        "Status": u["status"].map({"fix": "Fix ready", "review": "Needs review"}).fillna(u["status"]),
        "Platform": u["platform_label"],
        "Campaign": u["campaign_name"],
        "Ads": u["ads"],
        "New this week": u.get("new_ads", 0),
        "Weekly spend": u["_spend"].round(0),
        "Problem": u["issues"],
        "Current URL": u["final_url"],
        "Clean URL (paste this)": [c if s == "fix" else (c + "  (check the page first)" if c else "")
                                   for c, s in zip(u["clean_url"], u["status"])],
        "Ad names": u.get("ad_names", ""),
    }).reset_index(drop=True)


def publish_fix_sheet(settings, fixes: pd.DataFrame) -> str:
    """Overwrite the fix-list tab of UTM_FIXES_SHEET_ID (or the history sheet) and return its link.

    Empty string when no sheet is configured. Uses the same service account as the Sheets store."""
    from .config import env

    sheet_id = env("UTM_FIXES_SHEET_ID") or env("GOOGLE_SHEETS_SPREADSHEET_ID")
    if not sheet_id or not env("GOOGLE_APPLICATION_CREDENTIALS"):
        log.info("No UTM_FIXES_SHEET_ID or service account; fix list stays in output/utm_audit/fixes.csv")
        return ""
    import gspread  # optional dependency

    tab = (settings.raw.get("utm_fixes") or {}).get("tab") or "UTM fixes"
    sh = gspread.service_account(filename=env("GOOGLE_APPLICATION_CREDENTIALS")).open_by_key(sheet_id)
    try:
        ws = sh.worksheet(tab)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=tab, rows=max(100, len(fixes) + 10), cols=len(FIX_COLUMNS))
    ws.clear()
    rows = [list(fixes.columns)] + fixes.astype(object).where(fixes.notna(), "").values.tolist()
    ws.update(values=rows, range_name="A1")
    ws.freeze(rows=1)
    return f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit#gid={ws.id}"


def fixes_message(result: AuditResult) -> str:
    """Slack text for the weekly audit: how many URLs need fixing and what it costs. Empty if none."""
    s = result.summary()
    if not (s["fix"] or s["review"]):
        return ""
    money = f", ${s['spend_at_risk']:,.0f} a week runs on them" if s.get("weekly_spend") else ""
    return (f":wrench: *UTM audit: {s['fix'] + s['review']} URL(s) need fixes* "
            f"({s['fix']} fix ready, {s['review']} need review){money}. {s['compliance_pct']}% of URLs pass.")


def _pixel_for(message: str) -> str:
    from .page_checks import PIXEL_NAMES

    return next((p for p, name in PIXEL_NAMES.items() if name in message), "")


def new_ads_alert(result: AuditResult, limit: int = 10) -> str:
    """Slack text for ads that launched since the last scan with tagging problems. Empty if none."""
    bad = result.urls[(result.urls["new_ads"] > 0) & (result.urls["status"] != "pass")]
    if bad.empty:
        return ""
    lines = [f":warning: *{int(bad['new_ads'].sum())} new ad(s) went live with tagging problems* "
             f"across {bad['campaign_name'].nunique()} campaign(s)."]
    for _, r in bad.head(limit).iterrows():
        lines.append(f"• *{r['platform_label']} / {r['campaign_name']}* ({r['new_ads']} new): "
                     f"{r['issues'].split(' | ')[0]}")
        if r["clean_url"] and r["status"] == "fix":
            lines.append(f"   Clean URL: {r['clean_url']}")
    if len(bad) > limit:
        lines.append(f"…and {len(bad) - limit} more in output/utm_audit/urls.csv")
    return "\n".join(lines)


SAMPLE_NEW_ADS = {"g124", "m331", "r811", "d712"}   # sample ads shown as "new this week" in --mock runs


# ---- UTM repository: every tagged URL the audit has seen, kept after the ads stop ----
REPO_COLUMNS = ["Status", "Platform", "Campaign", "utm_campaign", "utm_source", "utm_medium", "utm_content",
                "utm_term", "Landing page", "URL", "First seen", "Last seen", "Ads", "Weekly spend (last seen)",
                "Audit result", "Test"]
_REPO_KEY = ["Platform", "Campaign", "URL"]


def _utm_params(url: str) -> dict[str, str]:
    from urllib.parse import parse_qsl, urlsplit

    return {k.lower(): v for k, v in parse_qsl(urlsplit(url or "").query, keep_blank_values=True)
            if k.lower().startswith("utm_")}


def is_test(campaign: str, utm_campaign: str, marker: str = "_test") -> bool:
    """A test-and-learn line carries the marker (default ``_test``) in its utm_campaign or campaign name."""
    m = (marker or "_test").lower()
    return m in str(utm_campaign or "").lower() or m in str(campaign or "").lower()


def update_repository(existing: pd.DataFrame | None, result: AuditResult, today: date,
                      covered: set[str] | None = None, test_marker: str = "_test") -> pd.DataFrame:
    """Merge this scan into the repository: new URLs are added, seen ones get today's date.

    URLs from earlier scans that weren't seen now are marked Ended, but only on platforms this
    scan covered (a run limited to --platforms google_ads must not end every LinkedIn URL)."""
    u = result.urls
    now = pd.DataFrame(columns=REPO_COLUMNS)
    if not u.empty:
        p = [_utm_params(x) for x in u["final_url"]]
        now = pd.DataFrame({
            "Status": ["Live" if a else "Paused" for a in u["active_ads"]],
            "Platform": u["platform_label"], "Campaign": u["campaign_name"],
            **{k: [d.get(k, "") for d in p] for k in ["utm_campaign", "utm_source", "utm_medium", "utm_content", "utm_term"]},
            "Landing page": u["landing_page"], "URL": u["final_url"],
            "First seen": today.isoformat(), "Last seen": today.isoformat(), "Ads": u["ads"],
            "Weekly spend (last seen)": u["est_weekly_spend"].round(0),
            "Audit result": u["status"].map({"pass": "Pass", "fix": "Fix ready", "review": "Needs review"}).fillna(u["status"]),
        })
        now["Test"] = ["Yes" if is_test(c, d.get("utm_campaign", ""), test_marker) else ""
                       for c, d in zip(u["campaign_name"], p)]
    if existing is None or existing.empty:
        return now.reset_index(drop=True)
    old = existing.reindex(columns=REPO_COLUMNS).astype(object).fillna("")
    key = lambda df: df[_REPO_KEY].astype(str).agg("|".join, axis=1)  # noqa: E731
    firsts = dict(zip(key(old), old["First seen"]))
    if not now.empty:
        now["First seen"] = [firsts.get(k) or today.isoformat() for k in key(now)]
    gone = old[~key(old).isin(set(key(now)) if not now.empty else set())].copy()
    covered_labels = {PLATFORM_LABEL.get(c, c) for c in (covered or set())}
    gone.loc[gone["Platform"].isin(covered_labels) & gone["Status"].isin(["Live", "Paused"]), "Status"] = "Ended"
    out = pd.concat([now, gone], ignore_index=True)
    return out.sort_values(["Last seen", "Platform", "utm_campaign"], ascending=[False, True, True]).reset_index(drop=True)


def _repo_sheet(settings):
    from .config import env

    sheet_id = env("UTM_FIXES_SHEET_ID") or env("GOOGLE_SHEETS_SPREADSHEET_ID")
    if not sheet_id or not env("GOOGLE_APPLICATION_CREDENTIALS"):
        return None, ""
    import gspread  # optional dependency

    tab = (settings.raw.get("utm_repository") or {}).get("tab") or "UTM repository"
    sh = gspread.service_account(filename=env("GOOGLE_APPLICATION_CREDENTIALS")).open_by_key(sheet_id)
    try:
        ws = sh.worksheet(tab)
    except gspread.WorksheetNotFound:
        ws = sh.add_worksheet(title=tab, rows=1000, cols=len(REPO_COLUMNS))
    return ws, f"https://docs.google.com/spreadsheets/d/{sheet_id}/edit#gid={ws.id}"


def save_repository(settings, result: AuditResult, covered: set[str], use_sheet: bool) -> pd.DataFrame:
    """Read the repository (the Google Sheet tab when configured, else state/utm_repository.csv),
    merge this scan in and write it back to both."""
    from .config import ROOT

    path = ROOT / ((settings.raw.get("utm_repository") or {}).get("file") or "state/utm_repository.csv")
    ws = None
    existing = pd.read_csv(path, dtype=str).fillna("") if path.exists() else None
    if use_sheet:
        try:
            ws, _ = _repo_sheet(settings)
            if ws is not None:
                rows = ws.get_all_values()
                if len(rows) > 1:
                    existing = pd.DataFrame(rows[1:], columns=rows[0])
        except Exception:  # noqa: BLE001 - fall back to the local file
            log.exception("Couldn't read the UTM repository tab; using the local copy")
            ws = None
    marker = (settings.raw.get("utm_repository") or {}).get("test_marker") or "_test"
    repo = update_repository(existing, result, date.today(), covered, marker)
    path.parent.mkdir(parents=True, exist_ok=True)
    repo.to_csv(path, index=False)
    if ws is not None:
        try:
            ws.clear()
            ws.update(values=[REPO_COLUMNS] + repo.astype(object).where(repo.notna(), "").values.tolist(), range_name="A1")
            ws.freeze(rows=1)
        except Exception:  # noqa: BLE001
            log.exception("Couldn't write the UTM repository tab")
    return repo
