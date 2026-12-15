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
    """The URL rules on their own; the naming convention has its own tests below."""
    t = Taxonomy.from_settings(load_settings())
    t.campaign_naming, t.content_naming = {}, {}
    return t


@pytest.fixture
def named_tax():
    return Taxonomy.from_settings(load_settings())


GOOD_CAMPAIGN = "mkt_dd_all_amer_us_en_pu_sem-gg_acq_nb-pr_2027-01_demo-request_x_x"
GOOD_CONTENT = "ungated_vid-15_nm:tofu-mobilevidv1-15s-sz:1080x1080_custom-b2b_a_all_amer_aw"


def test_naming_convention_passes_template_names(named_tax):
    c = check_url(f"https://www.yourco.com/demo?utm_source=google&utm_medium=cpc&utm_campaign={GOOD_CAMPAIGN}"
                  f"&utm_content={GOOD_CONTENT}&sfcid=7015G000001abcDQAA&sflsa=2027-01-demo",
                  "google_ads", GOOD_CAMPAIGN, "1", named_tax)
    assert c.status == "pass", [i.message for i in c.issues]


def test_naming_convention_flags_positions(named_tax):
    from reporter.utm_audit import check_naming
    spec = named_tax.campaign_naming
    assert check_naming(GOOD_CAMPAIGN, spec, "utm_campaign") == []
    assert "has 13 parts" in check_naming(GOOD_CAMPAIGN.rsplit("_", 1)[0], spec, "utm_campaign")[0]
    bad = GOOD_CAMPAIGN.replace("_amer_", "_na_").replace("2027-01", "2027-13")
    msgs = check_naming(bad, spec, "utm_campaign")
    assert any("position 4 (region) 'na'" in m for m in msgs) and any("month '13'" in m for m in msgs)
    assert check_naming("{{campaign.name}}", spec, "utm_campaign") == []
    c = check_url(f"https://www.yourco.com/?utm_source=google&utm_medium=cpc&utm_campaign={bad}", "google_ads",
                  bad, "1", named_tax)
    assert c.status == "review" and "campaign_naming" in codes(c)
    assert check_naming(GOOD_CONTENT, named_tax.content_naming, "utm_content") == []
    assert check_naming(GOOD_CONTENT.replace("_all_", "_phone_"), named_tax.content_naming, "utm_content")


def test_template_tracker_without_campaign_column(named_tax):
    from reporter.utm_audit import tracker_from_frame
    df = pd.DataFrame([{"landing_page": "https://www.yourco.com/demo", "utm_source": "google", "utm_medium": "cpc",
                        "region": "americas", "utm_campaign": GOOD_CAMPAIGN, "utm_content": GOOD_CONTENT,
                        "sfdc_campaign_id": "7015G000001abcDQAA", "salesforce_campaign_name": "Demo Request 2027",
                        "tracking_url": "x", "check": "OK"},
                       {"utm_source": "", "utm_campaign": ""}])
    t = tracker_from_frame(df, named_tax)
    assert len(t) == 1 and t.loc[0, "campaign"] == GOOD_CAMPAIGN and t.loc[0, "platform"] == "google_ads"
    assert t.loc[0, "utm_content"] == GOOD_CONTENT and t.loc[0, "sfdc_campaign_id"] == "7015G000001abcDQAA"
    assert t.loc[0, "salesforce_campaign_name"] == "Demo Request 2027"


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
    assert "utm_source=meta&utm_medium=paid_social&utm_campaign=webinar" in c.clean_url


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
    s = result.summary()
    assert (s["urls"], s["ads"], s["pass"], s["fix"], s["review"], s["compliance_pct"]) == (2, 3, 1, 1, 0, 50)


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


# --- tracker, page checks, Salesforce Campaigns, new platforms, daily alert -----

from reporter import page_checks as pc  # noqa: E402
from reporter.crm_campaigns import CampaignIndex  # noqa: E402
from reporter.utm_audit import new_ads_alert, tracker_from_frame  # noqa: E402


def test_tracker_values_win_and_unknown_campaigns_need_review(tax):
    trk = tracker_from_frame(pd.DataFrame([{"Platform": "Google Ads", "Campaign Name": "Brand", "utm_source": "google",
                                            "utm_medium": "cpc", "utm_campaign": "FY27Q4 NA Brand", "URL": "y.com/home"}]), tax)
    row = trk.iloc[0].to_dict()
    assert row["platform"] == "google_ads" and row["utm_campaign"] == "fy27q4_na_brand"
    c = check_url("https://y.com/home?utm_source=google&utm_medium=cpc&utm_campaign=brand", "google_ads", "Brand", "1",
                  tax, tracker_row=row, use_tracker=True)
    assert codes(c) == ["tracker_mismatch"] and "utm_campaign=fy27q4_na_brand" in c.clean_url
    off = check_url("https://y.com/x?utm_source=google&utm_medium=cpc&utm_campaign=x", "google_ads", "Other", "2",
                    tax, use_tracker=True)
    assert codes(off) == ["not_in_tracker"] and off.status == "review"
    page = check_url("https://y.com/other?utm_source=google&utm_medium=cpc&utm_campaign=fy27q4_na_brand",
                     "google_ads", "Brand", "1", tax, tracker_row=row, use_tracker=True)
    assert codes(page) == ["wrong_page"]


def test_tracker_without_platform_column_takes_platform_from_source(tax):
    trk = tracker_from_frame(pd.DataFrame([
        {"campaign": "Brand", "utm_source": "google", "utm_campaign": "brand"},
        {"campaign": "Lookalike", "utm_source": "meta", "utm_campaign": "lal"},
        {"campaign": "ABM", "utm_source": "linkedin", "utm_campaign": "abm"},
        {"campaign": "Untagged", "utm_source": "", "utm_campaign": "x"}]), tax)
    assert list(trk["platform"]) == ["google_ads", "meta", "linkedin", ""]


def test_meta_campaign_name_macro_is_checked_against_tracker(tax):
    row = {"utm_source": "facebook", "utm_medium": "paid_social", "utm_campaign": "fy27q4_sign"}
    c = check_url("https://y.com/?utm_source=facebook&utm_medium=paid_social&utm_campaign={{campaign.name}}",
                  "meta", "Prospecting - Sign", "9", tax, tracker_row=row, use_tracker=True)
    assert codes(c) == ["macro_name"] and "utm_campaign=fy27q4_sign" in c.clean_url


def test_audit_lists_tracker_campaigns_with_no_live_ads(tax):
    trk = tracker_from_frame(pd.DataFrame([{"platform": "meta", "campaign": "Live", "utm_campaign": "live"},
                                           {"platform": "meta", "campaign": "Planned", "utm_campaign": "planned"}]), tax)
    ads = pd.DataFrame([{"platform": "meta", "campaign_id": "1", "campaign_name": "Live", "ad_id": "a", "ad_name": "A",
                         "status": "ACTIVE", "url": "https://y.com/?utm_source=facebook&utm_medium=paid_social&utm_campaign=live"}])
    result = audit(ads, tax, tracker=trk)
    assert result.summary()["pass"] == 1 and list(result.not_live["campaign"]) == ["Planned"]


def test_page_check_evaluation():
    ok = pc.PageResult(url="u", status=200, final_url=pc.test_url("https://y.com/p"),
                       requests=["https://snap.licdn.com/li.lms-analytics/insight.min.js"])
    assert pc.evaluate(ok, {"linkedin"}, {}) == []
    assert [c for c, _ in pc.evaluate(ok, {"meta"}, {})] == ["pixel_missing"]
    dead = pc.PageResult(url="u", status=404, final_url="https://y.com/p")
    assert [c for c, _ in pc.evaluate(dead, {"meta"}, {})] == ["page_404"]
    stripped = pc.PageResult(url="u", status=200, final_url="https://y.com/p", requests=[])
    assert pc.evaluate(stripped, set(), {})[0][0] == "redirect_drops"
    form = pc.PageResult(url="u", status=200, final_url=pc.test_url("https://y.com/p"), form_found=True,
                         hidden_fields={"UTM_Source__c": "qa_src", "utm_medium": ""})
    got = dict(pc.evaluate(form, set(), {}))
    assert "utm_campaign" in got["form_no_utm_field"] and "utm_medium" in got["form_utm_empty"]
    assert pc.test_url("https://y.com/p?utm_source=x&ref=1").startswith("https://y.com/p?ref=1&utm_source=qa_src")


def test_salesforce_campaign_issues():
    idx = CampaignIndex(active={"brand"}, inactive={"old": "Old campaign"}, mode="live")
    assert idx.issues_for("Brand") == []
    assert idx.issues_for("old")[0][0] == "sf_campaign_inactive"
    assert idx.issues_for("new_one")[0][0] == "no_sf_campaign"
    assert idx.issues_for("{{campaign.name}}") == [] and CampaignIndex().issues_for("x") == []


def test_mock_audit_runs_every_check(tmp_path):
    s = load_settings()
    s.output_dir = tmp_path
    s.raw["sources"].update(dv360=True, reddit=True)
    result = run_audit(s, mock=True, local_only=True)
    found = set(",".join(result.urls["issue_codes"]).split(","))
    assert {"page_404", "redirect_drops", "form_utm_empty", "no_sf_campaign", "tracker_mismatch", "not_in_tracker"} <= found
    assert set(result.urls["platform"]) == {"google_ads", "linkedin", "meta", "dv360", "reddit"}
    assert list(result.not_live["campaign"]) == ["ABM - Healthcare"]
    assert result.summary()["spend_at_risk"] > 0 and result.tracking["ok"].all()
    alert = new_ads_alert(result)
    assert alert.startswith(":warning:") and "Reddit / Reddit - r/sysadmin Conversation" in alert


class FakeHttp:
    """Answers by URL substring; records calls."""

    def __init__(self, routes):
        self.routes, self.calls, self.headers = routes, [], {}

    def _answer(self, method, url, **kw):
        from .test_connectors import FakeResponse

        self.calls.append((method, url, kw))
        for key, body in self.routes:
            if key in url:
                return FakeResponse(body)
        raise AssertionError(f"unexpected {method} {url}")

    def get(self, url, **kw):
        return self._answer("GET", url, **kw)

    def post(self, url, **kw):
        return self._answer("POST", url, **kw)

    def delete(self, url, **kw):
        return self._answer("DELETE", url, **kw)

    def request(self, method, url, **kw):
        return self._answer(method, url, **kw)


def test_reddit_report_and_ad_urls(monkeypatch):
    from datetime import date

    from reporter.sources.reddit import RedditSource

    for k, v in {"REDDIT_CLIENT_ID": "c", "REDDIT_CLIENT_SECRET": "s", "REDDIT_REFRESH_TOKEN": "r",
                 "REDDIT_AD_ACCOUNT_ID": "a2_x"}.items():
        monkeypatch.setenv(k, v)
    http = FakeHttp([
        ("access_token", {"access_token": "tok"}),
        ("/campaigns", {"data": [{"id": "c1", "name": "r/sysadmin"}], "pagination": {}}),
        ("/ad_groups", {"data": [{"id": "g1", "name": "Sysadmins"}], "pagination": {}}),
        ("/reports", {"data": {"metrics": [{"date": "2026-12-07", "campaign_id": "c1", "spend": 12_500_000,
                                            "impressions": 1000, "clicks": 20, "conversion_lead_clicks": 2}]},
                      "pagination": {}}),
        ("/ads", {"data": [{"id": "ad1", "name": "Post", "campaign_id": "c1", "ad_group_id": "g1",
                            "effective_status": "ACTIVE", "click_url": "https://y.com/?utm_source=reddit"},
                           {"id": "ad2", "campaign_id": "c1", "effective_status": "ARCHIVED", "click_url": "x"}],
                  "pagination": {}}),
    ])
    src = RedditSource(session=http)
    df = src.fetch_daily(date(2026, 12, 7), date(2026, 12, 7))
    assert df.iloc[0]["spend"] == 12.5 and df.iloc[0]["conversions"] == 2 and df.iloc[0]["campaign_name"] == "r/sysadmin"
    report = next(c for c in http.calls if "/reports" in c[1])
    assert report[2]["json"]["data"]["starts_at"] == "2026-12-07T00:00:00Z"
    rows = src.fetch_ad_urls()
    assert [(r["ad_id"], r["group_name"]) for r in rows] == [("ad1", "Sysadmins")]


def test_dv360_report_csv_and_creative_urls():
    from reporter.sources.dv360 import DV360Source, parse_report_csv

    csv_text = ("Date,Campaign ID,Campaign,Advertiser Currency,Impressions,Clicks,Total Conversions,Revenue (Adv Currency)\n"
                "2026/12/07,7401,ABM Display,USD,10000,12,1,250.50\n"
                ",,,,10000,12,1,250.50\n"
                "Report Time:,2026/12/08\n")
    df = parse_report_csv(csv_text)
    assert len(df) == 1 and df.iloc[0]["spend"] == "250.50"
    http = FakeHttp([
        ("/campaigns", {"campaigns": [{"campaignId": "7401", "displayName": "ABM Display"}]}),
        ("/creatives", {"creatives": [{"creativeId": "cr1", "displayName": "300x250",
                                       "exitEvents": [{"type": "EXIT_EVENT_TYPE_DEFAULT", "url": "https://y.com/?utm_source=dv360"}]}]}),
        ("/lineItems", {"lineItems": [{"lineItemId": "li1", "campaignId": "7401", "displayName": "Tier 1",
                                       "entityStatus": "ENTITY_STATUS_ACTIVE", "creativeIds": ["cr1", "missing"]}]}),
    ])
    import os
    os.environ.setdefault("DV360_ADVERTISER_ID", "123")
    rows = DV360Source(session=http).fetch_ad_urls()
    assert rows == [{"platform": "dv360", "campaign_id": "7401", "campaign_name": "ABM Display", "group_name": "Tier 1",
                     "ad_id": "cr1", "ad_name": "300x250", "status": "ACTIVE", "url": "https://y.com/?utm_source=dv360",
                     "suffix": "", "suffix_level": ""}]


def test_fix_list_and_slack_message(tmp_path, monkeypatch):
    from reporter import utm_audit as ua
    from reporter.config import load_settings

    settings = load_settings()
    settings.raw["output_dir"] = str(tmp_path)
    monkeypatch.setattr(type(settings), "output_dir", property(lambda self: tmp_path), raising=False)
    sent = []
    monkeypatch.setattr("reporter.notify.send", lambda s, text, kind="success": sent.append(text) or True)
    result = ua.run_audit(settings, mock=True, local_only=True, page_checks="off", notify=True)
    fixes = ua.fix_list(result)
    assert list(fixes.columns) == ua.FIX_COLUMNS
    assert len(fixes) == int((result.urls["status"] != "pass").sum())
    assert set(fixes["Status"]) <= {"Fix ready", "Needs review"}
    assert fixes["Weekly spend"].is_monotonic_decreasing
    assert (tmp_path / "utm_audit" / "fixes.csv").exists()
    assert sent and "need fixes" in sent[0] and "fixes.csv" in sent[0]


def test_publish_fix_sheet_skips_without_sheet(monkeypatch):
    from reporter import utm_audit as ua
    from reporter.config import load_settings

    for k in ("UTM_FIXES_SHEET_ID", "GOOGLE_SHEETS_SPREADSHEET_ID"):
        monkeypatch.delenv(k, raising=False)
    assert ua.publish_fix_sheet(load_settings(), ua.pd.DataFrame(columns=ua.FIX_COLUMNS)) == ""


def test_repository_adds_updates_and_ends():
    from datetime import date

    import pandas as pd

    from reporter.utm_audit import AuditResult, update_repository

    def res(rows):
        r = AuditResult.__new__(AuditResult)
        r.urls = pd.DataFrame(rows, columns=["platform_label", "campaign_name", "final_url", "landing_page",
                                             "active_ads", "ads", "est_weekly_spend", "status"])
        return r

    a = ["Google Ads", "Brand", "https://x.com/?utm_source=google&utm_medium=cpc&utm_campaign=fy27q4_na_brand", "x.com/", 2, 2, 100.0, "pass"]
    b = ["LinkedIn", "ABM", "https://x.com/abm?utm_source=linkedin&utm_medium=paid_social&utm_campaign=fy27q4_na_abm&utm_content=c1", "x.com/abm", 1, 1, 50.0, "fix"]
    first = update_repository(None, res([a, b]), date(2026, 12, 1), {"google_ads", "linkedin"})
    assert list(first["Status"]) == ["Live", "Live"] and first.loc[first["Campaign"] == "ABM", "utm_content"].item() == "c1"
    # Next week only Google ran: Brand keeps its first-seen date, ABM ends.
    second = update_repository(first.astype(str), res([a]), date(2026, 12, 8), {"google_ads", "linkedin"})
    brand = second[second["Campaign"] == "Brand"].iloc[0]
    assert (brand["First seen"], brand["Last seen"]) == ("2026-12-01", "2026-12-08")
    abm = second[second["Campaign"] == "ABM"].iloc[0]
    assert (abm["Status"], abm["Last seen"]) == ("Ended", "2026-12-01")
    # A Google-only scan doesn't end LinkedIn URLs.
    third = update_repository(first.astype(str), res([a]), date(2026, 12, 8), {"google_ads"})
    assert third.loc[third["Campaign"] == "ABM", "Status"].item() == "Live"


def test_repository_flags_test_lines():
    from datetime import date

    import pandas as pd

    from reporter.utm_audit import AuditResult, update_repository

    r = AuditResult.__new__(AuditResult)
    r.urls = pd.DataFrame([
        ["LinkedIn", "Conversation Ads _test-t01", "https://x.com/?utm_campaign=fy27q4_na_abm_test-t01", "x.com/", 1, 1, 10.0, "pass"],
        ["LinkedIn", "ABM", "https://x.com/?utm_campaign=fy27q4_na_abm", "x.com/", 1, 1, 10.0, "pass"],
    ], columns=["platform_label", "campaign_name", "final_url", "landing_page", "active_ads", "ads", "est_weekly_spend", "status"])
    out = update_repository(None, r, date(2026, 12, 1))
    assert dict(zip(out["Campaign"], out["Test"])) == {"Conversation Ads _test-t01": "Yes", "ABM": ""}
