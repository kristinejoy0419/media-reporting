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
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit, urlunsplit

import pandas as pd

UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_id", "utm_term", "utm_content")
MACRO = re.compile(r"\{\{?[^{}]+\}?\}")
PLATFORM_LABEL = {"google_ads": "Google Ads", "linkedin": "LinkedIn", "meta": "Meta"}

DEFAULT_TAXONOMY: dict[str, Any] = {
    "required": ["utm_source", "utm_medium", "utm_campaign"],
    "optional": ["utm_id", "utm_content", "utm_term"],
    "separator": "_",
    "lowercase": True,
    "allowed_chars": "a-z0-9_.-",
    "sources": {"google_ads": ["google"], "linkedin": ["linkedin"], "meta": ["facebook", "instagram"]},
    "mediums": {"google_ads": ["cpc"], "linkedin": ["paid_social"], "meta": ["paid_social"]},
    "synonyms": {},
    "campaign_pattern": "",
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
        v = re.sub(r"[/\\|+&=?#,;:]+", sep, v)
        if self.allowed_chars:
            v = re.sub(f"[^{self.allowed_chars}]", "", v)
        if sep:
            v = re.sub(re.escape(sep) + "{2,}", sep, v).strip(sep + "-.")
        return self.synonyms.get(key, {}).get(v, v)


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
    return quote(value, safe="{}._-~")


def _rebuild(parts, params: list[tuple[str, str]]) -> str:
    query = "&".join(f"{_encode(k)}={_encode(v)}" for k, v in params)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))


def landing_page(url: str) -> str:
    """Host + path, without the query: what the ads have in common."""
    p = urlsplit(url or "")
    host = p.netloc.lower().removeprefix("www.")
    return f"{host}{p.path.rstrip('/') or '/'}" if host else ""


# --- checking one URL ---------------------------------------------------------

def _typo_of(key: str, known: list[str]) -> list[str]:
    """utm_campain -> utm_campaign, utmsource -> utm_source; utm_campaign_id is not a typo."""
    k = key.replace("-", "_").replace(" ", "_")
    if k in known:
        return [k]
    return [c for c in difflib.get_close_matches(k, known, n=3, cutoff=0.85) if abs(len(c) - len(k)) <= 2][:1]


def check_url(url: str, platform: str, campaign_name: str, campaign_id: str, tax: Taxonomy) -> UrlCheck:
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
    defaults = {"utm_source": tax.sources.get(platform, [None])[0],
                "utm_medium": tax.mediums.get(platform, [None])[0],
                "utm_campaign": tax.sanitize("utm_campaign", campaign_name) if tax.fill_campaign_from_name else None}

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
            issues.append(Issue("missing", f"Missing {k}" + (f" (suggested: {fill})" if fill else ""), bool(fill)))
            if fill:
                put(k, fill)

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

    uid = values.get("utm_id", "")
    if uid and not is_macro(uid) and campaign_id and uid != str(campaign_id):
        issues.append(Issue("utm_id_mismatch", f"utm_id='{uid}' but the campaign ID is {campaign_id}", True))
        put("utm_id", str(campaign_id))

    # Required keys first in taxonomy order, then the rest as they were.
    order = {k: i for i, k in enumerate(tax.known_keys)}
    out.sort(key=lambda kv: order.get(kv[0], len(order)))
    return UrlCheck(url, params, issues, _rebuild(parts, out))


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

    def tables(self) -> dict[str, pd.DataFrame]:
        return {"utm_audit": self.urls, "utm_audit_campaigns": self.campaigns, "utm_audit_issues": self.issues}

    def summary(self) -> dict[str, int]:
        c = Counter(self.urls["status"]) if not self.urls.empty else Counter()
        return {"urls": len(self.urls), "ads": len(self.ads), "pass": c["pass"], "fix": c["fix"], "review": c["review"]}

    def to_json(self) -> dict:
        """The shape the dashboard's UTM audit tab reads."""
        def rows(df):
            return df.astype(object).where(df.notna(), None).to_dict(orient="records")

        return {"generated_at": self.generated_at, "modes": self.modes, "summary": self.summary(),
                "urls": rows(self.urls), "campaigns": rows(self.campaigns), "issues": rows(self.issues)}


def audit(ad_urls: pd.DataFrame, tax: Taxonomy, modes: dict[str, str] | None = None) -> AuditResult:
    ads = ad_urls.reindex(columns=AD_COLUMNS).fillna("").astype(str).copy()
    ads["final_url"] = [apply_suffix(u, s) for u, s in zip(ads["url"], ads["suffix"])]
    checks = [check_url(u, p, n, i, tax) for u, p, n, i in
              zip(ads["final_url"], ads["platform"], ads["campaign_name"], ads["campaign_id"])]
    ads["status"] = ads["status"].str.lower()
    ads["_i"] = range(len(ads))
    ads["check"] = [c.status for c in checks]
    ads["issues"] = [" | ".join(i.message for i in c.issues) for c in checks]
    ads["issue_codes"] = [",".join(dict.fromkeys(i.code for i in c.issues)) for c in checks]
    ads["clean_url"] = [c.clean_url for c in checks]
    ads["landing_page"] = ads["final_url"].map(landing_page)
    for k in ("utm_source", "utm_medium", "utm_campaign"):
        ads[k] = [dict(c.params).get(k, "") for c in checks]

    keys = ["platform", "campaign_id", "campaign_name", "final_url"]
    grouped = ads.groupby(keys, sort=False)
    urls = grouped.agg(
        landing_page=("landing_page", "first"), check=("check", "first"), issues=("issues", "first"),
        issue_codes=("issue_codes", "first"), clean_url=("clean_url", "first"),
        utm_source=("utm_source", "first"), utm_medium=("utm_medium", "first"), utm_campaign=("utm_campaign", "first"),
        ads=("ad_id", "count"), active_ads=("status", lambda s: int((s == "active").sum())),
        ad_names=("ad_name", lambda s: "; ".join(list(dict.fromkeys(s))[:5])),
        suffix_level=("suffix_level", "first"), _i=("_i", "first"),
    ).reset_index().rename(columns={"check": "status"})
    urls["platform_label"] = urls["platform"].map(lambda p: PLATFORM_LABEL.get(p, p))
    rank = {"review": 0, "fix": 1, "pass": 2}
    urls = urls.sort_values(["platform", "campaign_name", "status"], key=lambda s: s.map(rank) if s.name == "status" else s)
    urls = urls.reset_index(drop=True)

    camp_rows = []
    for (platform, cid, name), g in urls.groupby(["platform", "campaign_id", "campaign_name"], sort=False):
        # Compared after cleaning, so "Search - Brand" and "search_brand" count as one value.
        variants = sorted({dict(parse_qsl(urlsplit(u).query)).get("utm_campaign", "") for u in g["clean_url"] if u} - {""})
        st = Counter(g["status"])
        camp_rows.append({
            "platform": platform, "platform_label": PLATFORM_LABEL.get(platform, platform),
            "campaign_id": cid, "campaign_name": name, "urls": len(g), "ads": int(g["ads"].sum()),
            "pass": st["pass"], "fix": st["fix"], "review": st["review"],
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

    urls = urls.drop(columns="_i")
    ads = ads.drop(columns="_i")
    return AuditResult(ads=ads, urls=urls, campaigns=campaigns, issues=issues, modes=modes or {},
                       generated_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))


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
    "utm_id_mismatch": "utm_id isn't the campaign ID",
}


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


def run_audit(settings, mock: bool = False, platforms: list[str] | None = None, local_only: bool = False) -> AuditResult:
    import json

    from .sources import build_ad_sources
    from .stores import build_store

    sources = [s for s in build_ad_sources(settings, force_mock=mock, anomaly_week_start=None)
               if not platforms or s.platform in platforms]
    ad_urls, modes = collect_urls(sources)
    result = audit(ad_urls, Taxonomy.from_settings(settings), modes)

    out = settings.output_dir / "utm_audit"
    out.mkdir(parents=True, exist_ok=True)
    result.ads.to_csv(out / "ads.csv", index=False)
    result.urls.to_csv(out / "urls.csv", index=False)
    result.campaigns.to_csv(out / "campaigns.csv", index=False)
    result.issues.to_csv(out / "issues.csv", index=False)
    (out / "utm_audit.json").write_text(json.dumps(result.to_json(), indent=1, default=str))
    if not local_only and settings.store != "csv":
        build_store(settings, force_local=False).write(date.today(), result.tables())
    return result
