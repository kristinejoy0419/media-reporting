"""UTM taxonomy audit: URL checks, sanitizing, grouping, and the connectors' URL parsing."""

import pandas as pd
import pytest

from reporter.config import load_settings
from reporter.sources.linkedin import LinkedInSource, post_links
from reporter.sources.meta import MetaSource, creative_links
from reporter.utm_audit import Taxonomy, apply_suffix, audit, check_url, landing_page, run_audit

from .test_connectors import FakeSession


@pytest.fixture
def tax():
    return Taxonomy.from_settings(load_settings())


def codes(check):
    return [i.code for i in check.issues]


def test_clean_url_passes(tax):
    c = check_url("https://www.yourco.com/?utm_source=google&utm_medium=cpc&utm_campaign=search_brand",
                  "google_ads", "Search - Brand", "1101", tax)
    assert c.status == "pass" and c.issues == []


def test_sanitizes_case_spaces_and_synonyms(tax):
    assert tax.sanitize("utm_campaign", "  Search - Non Brand ") == "search_non_brand"
    assert tax.sanitize("utm_campaign", "Search - Non-Brand") == "search_non-brand"
    assert tax.sanitize("utm_campaign", "Q4/Webinar & Promo!!") == "q4_webinar_promo"
    assert tax.sanitize("utm_source", "FB") == "facebook"
    assert tax.sanitize("utm_medium", "Paid-Social") == "paid_social"
    assert tax.sanitize("utm_campaign", "{{campaign.name}}") == "{{campaign.name}}"


def test_missing_parameters_are_filled_from_platform_and_campaign(tax):
    c = check_url("https://yourco.com/demo/", "google_ads", "PMax - Demo Requests", "1103", tax)
    assert c.status == "fix" and codes(c) == ["missing", "missing", "missing"]
    assert c.clean_url == "https://yourco.com/demo/?utm_source=google&utm_medium=cpc&utm_campaign=pmax_demo_requests"


def test_wrong_platform_source_and_typo_key(tax):
    c = check_url("https://yourco.com/w?utm_source=google&utm_medium=cpc&utm_campain=webinar", "meta", "Webinar", "9", tax)
    assert {"wrong_source", "wrong_medium", "misspelled_key"} <= set(codes(c))
    assert "utm_source=facebook&utm_medium=paid_social&utm_campaign=webinar" in c.clean_url


def test_organic_medium_on_a_paid_ad_is_called_out(tax):
    c = check_url("https://yourco.com/?utm_source=linkedin&utm_medium=social&utm_campaign=tl", "linkedin", "TL", "5", tax)
    assert "not_paid" in codes(c) and "utm_medium=paid_social" in c.clean_url


def test_unknown_key_needs_review_but_is_kept(tax):
    c = check_url("https://yourco.com/?utm_source=linkedin&utm_medium=paid_social&utm_campaign=x&utm_campaign_id=5",
                  "linkedin", "X", "5", tax)
    assert c.status == "review" and codes(c) == ["unknown_key"] and "utm_campaign_id=5" in c.clean_url


def test_duplicates_http_and_macros(tax):
    url = apply_suffix("http://yourco.com/p?utm_source=facebook#top",
                       "utm_source=facebook&utm_medium=paid_social&utm_campaign={{campaign.name}}")
    assert url == "http://yourco.com/p?utm_source=facebook&utm_source=facebook&utm_medium=paid_social&utm_campaign={{campaign.name}}#top"
    c = check_url(url, "meta", "Retargeting", "9302", tax)
    assert set(codes(c)) == {"http", "duplicate_key"} and c.status == "fix"
    assert c.clean_url == "https://yourco.com/p?utm_source=facebook&utm_medium=paid_social&utm_campaign={{campaign.name}}#top"


def test_conflicting_duplicates_and_pattern_need_review(tax):
    tax.campaign_pattern = r"^(na|emea)_[a-z0-9_-]+$"
    c = check_url("https://y.com/?utm_source=google&utm_source=linkedin&utm_medium=cpc&utm_campaign=brand",
                  "google_ads", "Brand", "1", tax)
    assert {"duplicate_key", "campaign_pattern"} <= set(codes(c)) and c.status == "review"


def test_utm_id_must_be_the_campaign_id(tax):
    c = check_url("https://y.com/?utm_source=google&utm_medium=cpc&utm_campaign=b&utm_id=999", "google_ads", "B", "1101", tax)
    assert codes(c) == ["utm_id_mismatch"] and "utm_id=1101" in c.clean_url
    ok = check_url("https://y.com/?utm_source=google&utm_medium=cpc&utm_campaign=b&utm_id={campaignid}", "google_ads", "B", "1", tax)
    assert ok.status == "pass"


def test_no_url(tax):
    assert check_url("", "linkedin", "LGF", "1", tax).status == "review"
    assert landing_page("https://www.YourCo.com/demo/?a=1") == "yourco.com/demo"


def test_audit_groups_ads_by_campaign_and_url(tax):
    base = {"platform": "meta", "campaign_id": "1", "campaign_name": "Webinar", "group_name": "", "status": "ACTIVE",
            "suffix": "", "suffix_level": ""}
    rows = [
        {**base, "ad_id": "a", "ad_name": "A", "url": "https://y.com/w?utm_source=facebook&utm_medium=paid_social&utm_campaign=webinar"},
        {**base, "ad_id": "b", "ad_name": "B", "url": "https://y.com/w?utm_source=facebook&utm_medium=paid_social&utm_campaign=webinar"},
        {**base, "ad_id": "c", "ad_name": "C", "url": "https://y.com/w?utm_source=fb&utm_medium=paid_social&utm_campaign=Webinar Q4"},
    ]
    result = audit(pd.DataFrame(rows), tax)
    assert len(result.urls) == 2 and sorted(result.urls["ads"]) == [1, 2]
    camp = result.campaigns.iloc[0]
    assert camp["ads"] == 3 and not camp["consistent"] and camp["utm_campaign_values"] == "webinar, webinar_q4"
    assert result.summary() == {"urls": 2, "ads": 3, "pass": 1, "fix": 1, "review": 0}


def test_mock_audit_end_to_end(tmp_path):
    s = load_settings()
    s.output_dir = tmp_path
    result = run_audit(s, mock=True, local_only=True)
    summary = result.summary()
    assert summary["urls"] > 10 and summary["fix"] and summary["review"]
    assert (tmp_path / "utm_audit" / "utm_audit.json").exists()
    assert set(result.modes.values()) == {"mock"}


def test_meta_creative_links_and_url_tags(monkeypatch):
    monkeypatch.setenv("META_ACCESS_TOKEN", "x")
    monkeypatch.setenv("META_AD_ACCOUNT_ID", "act_1")
    page = {"data": [{
        "id": "77", "name": "Carousel", "effective_status": "ACTIVE",
        "campaign": {"id": "9301", "name": "Prospecting"}, "adset": {"name": "LAL"},
        "creative": {"url_tags": "utm_source=facebook&utm_medium=paid_social",
                     "object_story_spec": {"link_data": {"link": "https://y.com/a",
                                                         "child_attachments": [{"link": "https://y.com/a"}, {"link": "https://y.com/b"}]}}},
    }]}
    src = MetaSource(["lead"], session=FakeSession([page]))
    rows = src.fetch_ad_urls()
    assert [r["url"] for r in rows] == ["https://y.com/a", "https://y.com/b"]
    assert rows[0]["suffix"] == "utm_source=facebook&utm_medium=paid_social" and rows[0]["campaign_id"] == "9301"
    assert creative_links({"asset_feed_spec": {"link_urls": [{"website_url": "https://y.com/c"}]}}) == ["https://y.com/c"]


def test_linkedin_creatives_resolve_post_links(monkeypatch):
    monkeypatch.setenv("LINKEDIN_AD_ACCOUNT_ID", "508")
    monkeypatch.setenv("LINKEDIN_ACCESS_TOKEN", "t")
    for v in ("LINKEDIN_CLIENT_ID", "LINKEDIN_CLIENT_SECRET", "LINKEDIN_REFRESH_TOKEN"):
        monkeypatch.delenv(v, raising=False)
    campaigns = {"elements": [{"id": 5201, "name": "ABM"}], "metadata": {}}
    creatives = {"elements": [
        {"id": "urn:li:sponsoredCreative:1", "campaign": "urn:li:sponsoredCampaign:5201", "intendedStatus": "ACTIVE",
         "content": {"reference": "urn:li:share:9"}},
        {"id": "urn:li:sponsoredCreative:2", "campaign": "urn:li:sponsoredCampaign:5201", "intendedStatus": "PAUSED",
         "content": {"textAd": {"landingPage": "https://y.com/t?utm_source=linkedin"}}},
    ], "metadata": {}}
    post = {"content": {"article": {"source": "https://y.com/a?utm_source=linkedin"}}}
    session = FakeSession([campaigns, creatives, post])
    rows = LinkedInSource(session=session).fetch_ad_urls()
    assert [(r["ad_id"], r["url"], r["campaign_name"]) for r in rows] == [
        ("1", "https://y.com/a?utm_source=linkedin", "ABM"), ("2", "https://y.com/t?utm_source=linkedin", "ABM")]
    assert "posts/urn%3Ali%3Ashare%3A9" in session.urls[-1]
    assert post_links({"contentLandingPage": "https://y.com/l"}) == ["https://y.com/l"]
