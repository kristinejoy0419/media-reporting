"""Tests for the hardening pass: live-only runs, conversion lag, pipeline timing,
UTM matching, time zones and currency, data checks, alerts, history, and the
summary number check."""
from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from reporter import combine, notify, pipeline, rules, validate
from reporter.config import load_settings
from reporter.sources import MissingCredentials, build_ad_sources, build_crm_source
from reporter.sources.crm import Attribution, SalesforceSource, aggregate_records
from reporter.sources.linkedin import LinkedInSource
from reporter.sources.meta import MetaSource
from reporter.verify import unverified_numbers
from tests.test_connectors import FakeResponse, FakeSession

WEEK_START, WEEK_END = date(2026, 11, 23), date(2026, 11, 29)
LIVE_ENV = ("ANTHROPIC_API_KEY", "GOOGLE_ADS_DEVELOPER_TOKEN", "LINKEDIN_ACCESS_TOKEN", "LINKEDIN_REFRESH_TOKEN",
            "META_ACCESS_TOKEN", "SALESFORCE_INSTANCE_URL", "SALESFORCE_ACCESS_TOKEN", "SLACK_WEBHOOK_URL")


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for var in LIVE_ENV:
        monkeypatch.delenv(var, raising=False)
    s = load_settings()
    s.output_dir = tmp_path
    return s


class PostSession(FakeSession):
    def __init__(self, responses, posts):
        super().__init__(responses)
        self.posts = list(posts)
        self.post_calls = []

    def post(self, url, data=None, json=None, timeout=None):
        self.post_calls.append((url, data))
        return FakeResponse(self.posts.pop(0))


# --- 1. No silent sample data ---------------------------------------------------

def test_require_live_fails_instead_of_using_sample_data(settings):
    settings.raw["require_live"] = True
    with pytest.raises(MissingCredentials):
        build_ad_sources(settings, force_mock=False, anomaly_week_start=None)
    with pytest.raises(MissingCredentials):
        build_crm_source(settings, force_mock=False, anomaly_week_start=None)


def test_draft_says_which_sources_are_sample_data(settings):
    result = pipeline.run(settings, week_ending=WEEK_END, mock=True, no_llm=True, local_only=True)
    draft = (settings.output_dir / WEEK_START.isoformat() / "report_draft.md").read_text()
    assert draft.index("## Data status") < draft.index("## Headline")
    assert "**LinkedIn**: SAMPLE DATA" in draft
    assert result.verification == "every figure in the summary matches the data"


# --- 2. Conversion lag ---------------------------------------------------------

def _periods(platform, cur_conv):
    rows = [
        {"period_start": date(2026, 11, d), "platform": platform, "campaign_name": "C", "spend": 1000,
         "impressions": 100000, "clicks": 2000, "conversions": 100}
        for d in (2, 9, 16)
    ]
    rows.append({"period_start": WEEK_START, "platform": platform, "campaign_name": "C", "spend": 1000,
                 "impressions": 100000, "clicks": 2000, "conversions": cur_conv})
    df = pd.DataFrame(rows)
    df["campaign_id"], df["opportunities"], df["pipeline"] = "1", 0, 0.0
    return combine.add_ratios(df)


def test_click_dated_conversion_flags_are_provisional_until_mature(settings):
    w = combine.report_window(date(2026, 12, 2), 3)
    _, flags = rules.evaluate(_periods("linkedin", 40), w, settings, today=date(2026, 12, 2),
                              conversion_basis={"linkedin": "click_date"})
    cvr = next(f for f in flags if f.rule == "conversion_rate_drop")
    assert cvr.provisional and cvr.severity == "medium" and "Provisional" in cvr.detail
    _, later = rules.evaluate(_periods("linkedin", 40), w, settings, today=date(2026, 12, 10),
                              conversion_basis={"linkedin": "click_date"})
    assert not any(f.provisional for f in later)


def test_meta_and_google_report_by_conversion_date(monkeypatch):
    monkeypatch.setenv("META_ACCESS_TOKEN", "x")
    monkeypatch.setenv("META_AD_ACCOUNT_ID", "1")
    session = FakeSession([{"data": [], "paging": {}}])
    seen = {}
    session.get = lambda url, params=None, timeout=None: (seen.update(params or {}), FakeResponse({"data": []}))[1]
    MetaSource(["lead"], session=session).fetch_daily(WEEK_START, WEEK_END)
    assert seen["action_report_time"] == "conversion"
    from reporter.sources import google_ads
    assert google_ads.CONVERSION_METRIC["conversion_date"] == "conversions_by_conversion_date"


# --- 3. Pipeline on a trailing window --------------------------------------------

def test_pipeline_trend_flags_a_sustained_drop(settings):
    days = pd.date_range("2026-08-10", "2026-11-29").date
    rows = [{"date": d, "platform": "meta", "campaign_id": "1", "campaign_name": "C", "spend": 10.0,
             "impressions": 100, "clicks": 10, "conversions": 1,
             "opportunities": 1 if d.day % 4 == 0 else 0,
             "pipeline": (2000.0 if d < date(2026, 11, 2) else 500.0) if d.day % 4 == 0 else 0.0} for d in days]
    trend = combine.pipeline_trend(pd.DataFrame(rows), WEEK_END, 4, 3)
    w = combine.report_window(date(2026, 12, 2), 6)
    periods = combine.to_periods(pd.DataFrame(rows), w)
    _, flags = rules.evaluate(periods, w, settings, today=date(2026, 12, 2), trend=trend)
    assert any(f.rule == "pipeline_trend_drop" for f in flags)
    assert not any(f.rule == "pipeline_drop" for f in flags)


# --- 4. Token refresh and API versions ---------------------------------------------

def test_salesforce_refreshes_its_access_token(monkeypatch):
    monkeypatch.setenv("SALESFORCE_INSTANCE_URL", "https://acme.my.salesforce.com")
    monkeypatch.setenv("SALESFORCE_ACCESS_TOKEN", "")
    for var, val in zip(SalesforceSource.REFRESH_ENV, ("id", "secret", "refresh")):
        monkeypatch.setenv(var, val)
    assert SalesforceSource.is_configured()
    session = PostSession([{"records": []}], [{"access_token": "fresh", "instance_url": "https://na1.salesforce.com"}])
    fields = load_settings().raw["crm_fields"]["salesforce"]
    SalesforceSource(fields, {"google": "google_ads"}, session=session).fetch_daily(WEEK_START, WEEK_END)
    assert session.post_calls[0][1]["grant_type"] == "refresh_token"
    assert session.headers["Authorization"] == "Bearer fresh"
    assert session.urls[0].startswith("https://na1.salesforce.com/")


def test_linkedin_refresh_warns_before_refresh_token_expires(monkeypatch):
    monkeypatch.setenv("LINKEDIN_AD_ACCOUNT_ID", "507")
    for var, val in (("LINKEDIN_CLIENT_ID", "id"), ("LINKEDIN_CLIENT_SECRET", "s"), ("LINKEDIN_REFRESH_TOKEN", "r")):
        monkeypatch.setenv(var, val)
    monkeypatch.delenv("LINKEDIN_API_VERSION", raising=False)
    session = PostSession([{"currency": "USD"}], [{"access_token": "fresh", "refresh_token_expires_in": 10 * 86400}])
    src = LinkedInSource(session=session)
    warnings = src.check()
    assert session.headers["Authorization"] == "Bearer fresh"
    assert session.headers["LinkedIn-Version"] == "202611"
    assert src.currency == "USD" and "expires in 10 days" in warnings[0]


def test_meta_warns_before_token_expires(monkeypatch):
    import time

    monkeypatch.setenv("META_ACCESS_TOKEN", "x")
    monkeypatch.setenv("META_AD_ACCOUNT_ID", "1")
    session = FakeSession([{"currency": "EUR", "timezone_name": "Europe/Dublin"},
                           {"data": {"expires_at": int(time.time()) + 5 * 86400}}])
    src = MetaSource(["lead"], session=session)
    warnings = src.check()
    assert "v27.0" in session.urls[0]
    assert src.currency == "EUR" and warnings and "expires in" in warnings[0]


# --- 5. UTM matching ---------------------------------------------------------------

def _records(rows):
    return pd.DataFrame(rows, columns=["date", "utm_source", "utm_medium", "utm_campaign", "utm_id", "amount"])


def test_paid_identifier_excludes_organic_posts(settings):
    attribution = Attribution.from_settings(settings)
    stats = {}
    out = aggregate_records(_records([
        ["2026-11-24", "linkedin", "paid_social", "ABM", "", 1000],
        ["2026-11-24", "linkedin", "organic_social", "ABM", "", 5000],   # organic company-page post
        ["2026-11-24", "linkedin.com", "paid_social", "ABM", "", 300],   # alias maps to linkedin
    ]), attribution, stats)
    assert out["pipeline"].sum() == 1300 and stats["organic_or_untagged"] == 1


def test_paid_identifier_field_is_configurable(settings):
    settings.raw["attribution"]["paid_identifier"] = {"field": "utm_content", "values": ["paid"]}
    attribution = Attribution.from_settings(settings)
    recs = _records([["2026-11-24", "linkedin", "social", "ABM", "", 1000],
                     ["2026-11-24", "linkedin", "social", "ABM", "", 50]])
    recs["utm_content"] = ["paid", "organic"]
    assert aggregate_records(recs, attribution)["pipeline"].sum() == 1000


def test_campaign_id_match_survives_a_rename():
    ads = pd.DataFrame([{"date": WEEK_START, "platform": "meta", "campaign_id": "9303", "campaign_name": "Webinar Promo - Q4 v2",
                         "spend": 100.0, "impressions": 1000, "clicks": 50, "conversions": 5}])
    crm = pd.DataFrame([{"date": WEEK_START, "platform": "meta", "campaign_id": "9303", "campaign_name": "Webinar Promo - Q4",
                         "opportunities": 1, "pipeline": 15000.0}])
    stats = {}
    out = combine.combine_daily(ads, crm, stats)
    assert len(out) == 1 and out.iloc[0]["pipeline"] == 15000 and stats["unmatched_share"] == 0


def test_unmatched_pipeline_share_is_reported():
    issues = validate.check_crm("salesforce", {}, {"unmatched_share": 0.35, "unmatched_campaigns": ["spring_promo"]}, 0.2)
    assert issues and "35%" in issues[0].message and "spring_promo" in issues[0].message


# --- 6. Time zones and currency ---------------------------------------------------

def test_crm_timestamps_use_the_reporting_time_zone(settings):
    attribution = Attribution.from_settings(settings)  # America/Los_Angeles
    out = aggregate_records(_records([["2026-11-24T05:00:00Z", "google", "cpc", "Search", "", 10]]), attribution)
    assert out.iloc[0]["date"] == date(2026, 11, 23)  # 9 PM Pacific the day before


def test_currency_is_converted_or_blocks(settings):
    df = pd.DataFrame({"spend": [100.0]})
    rep = {**settings.reporting, "fx_rates": {"EUR": 1.1}}
    out, issues = validate.convert_currency(df, "meta", "EUR", rep)
    assert out.iloc[0]["spend"] == pytest.approx(110.0) and issues[0].level == "warn"
    _, issues = validate.convert_currency(df, "meta", "GBP", rep)
    assert issues[0].level == "block"


def test_time_zone_mismatch_is_noted():
    issues = validate.check_timezones({"linkedin": "UTC", "google_ads": "America/Los_Angeles"}, "America/Los_Angeles")
    assert [i.source for i in issues] == ["linkedin"]


# --- 7. Data checks -----------------------------------------------------------------

def _ads(spend=(100.0, 50.0)):
    return pd.DataFrame([{"date": WEEK_START, "platform": "meta", "campaign_id": str(i), "campaign_name": f"C{i}",
                          "spend": s, "impressions": 1000, "clicks": 10, "conversions": 1} for i, s in enumerate(spend)])


def test_spend_must_reconcile_with_account_total():
    assert validate.check_ads("meta", _ads(), WEEK_START, WEEK_END, 150.0, 0.02) == []
    issues = validate.check_ads("meta", _ads(), WEEK_START, WEEK_END, 200.0, 0.02)
    assert issues[0].level == "block" and "account total" in issues[0].message


def test_duplicates_and_empty_pulls_block():
    dup = pd.concat([_ads(), _ads()])
    assert any("duplicate" in i.message for i in validate.check_ads("meta", dup, WEEK_START, WEEK_END, None, 0.02))
    old = _ads().assign(date=date(2026, 11, 1))
    assert any("no rows for" in i.message for i in validate.check_ads("meta", old, WEEK_START, WEEK_END, None, 0.02))


# --- 8. Alerts -----------------------------------------------------------------------

def test_slack_gets_draft_ready_and_failure_alerts(settings, monkeypatch):
    sent = []
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.test/x")
    monkeypatch.setattr(notify.requests, "post", lambda url, json=None, timeout=None: (
        sent.append(json["text"]), SimpleNamespace(raise_for_status=lambda: None))[1])
    pipeline.run(settings, week_ending=WEEK_END, mock=True, no_llm=True, local_only=False)
    assert "ready for review" in sent[-1]
    settings.raw["require_live"] = True
    with pytest.raises(MissingCredentials):
        pipeline.run(settings, week_ending=WEEK_END, mock=False, no_llm=True, local_only=False)
    assert "did not run" in sent[-1]


# --- 9. History -----------------------------------------------------------------------

def test_report_log_keeps_every_run(settings):
    for _ in range(2):
        pipeline.run(settings, week_ending=WEEK_END, mock=True, no_llm=True, local_only=True)
    log = pd.read_csv(settings.output_dir / "report_log.csv")
    assert len(log) == 2 and log["summary"].str.contains("## Headline").all()


# --- 10. Summary number check ----------------------------------------------------------

def test_invented_numbers_are_caught():
    payload = {"totals_this_period": {"spend": 14913.0}, "flags": [
        {"campaign_name": "Prospecting - Lookalike 1%", "change_pct": 0.7301, "detail": "Spent 173% (3,028 vs 1,750)."}]}
    good = "Spend was 14,913. **Prospecting - Lookalike 1%** spent 173% of budget (3,028 vs 1,750), up 73%."
    assert unverified_numbers(good, payload) == []
    bad = "Spend was $15.2k and CPA rose 41% on 3 campaigns."
    assert unverified_numbers(bad, payload) == ["$15.2k", "41%"]


def test_template_draft_always_verifies(settings):
    result = pipeline.run(settings, week_ending=WEEK_END, mock=True, no_llm=True, local_only=True)
    assert result.verification.startswith("every figure")


def test_llm_draft_with_made_up_numbers_is_retried_then_replaced(settings, monkeypatch):
    calls = []

    class Liar:
        name = "claude"

        def summarize(self, payload, feedback=None):
            calls.append(feedback)
            return "## Headline\nSpend was 99,999,999.\n\n## What changed\n- none"

    monkeypatch.setattr(pipeline, "build_summarizer", lambda s, no_llm: Liar())
    result = pipeline.run(settings, week_ending=WEEK_END, mock=True, local_only=True)
    assert len(calls) == 2 and "99,999,999" in calls[1]
    assert "replaced by the template" in result.verification
    assert "99,999,999" not in result.summary and "## Recommended next steps" in result.summary


# --- 11. Dashboard features: ranges, comparisons, filters, owners ----------------------

def test_custom_range_and_comparisons():
    w = combine.report_window(date(2026, 12, 3), 6, start=date(2026, 11, 1), end=date(2026, 11, 30), compare="previous")
    assert w.baselines == [(date(2026, 10, 2), date(2026, 10, 31))] and not w.is_week
    ly = combine.report_window(date(2026, 12, 3), 6, compare="last_year")
    assert ly.baselines == [(date(2025, 11, 24), date(2025, 11, 30))]
    assert ly.baselines[0][0].weekday() == 0  # same weekdays


def test_month_quarter_and_custom_comparisons():
    w = combine.report_window(date(2026, 12, 15), 6, compare="previous_month")  # week of Dec 7-13
    assert w.baselines == [(date(2026, 11, 1), date(2026, 11, 30))]
    assert w.compare_label == "the previous month (Nov 1 to Nov 30, 2026)"
    jan = combine.report_window(date(2027, 1, 20), 6, compare="previous_month")
    assert jan.baselines == [(date(2026, 12, 1), date(2026, 12, 31))]
    q = combine.report_window(date(2026, 12, 15), 6, compare="previous_quarter")
    assert q.baselines == [(date(2026, 7, 1), date(2026, 9, 30))]
    fq = combine.report_window(date(2026, 12, 15), 6, compare="previous_quarter", fy_start_month=2)
    assert fq.baselines == [(date(2026, 8, 1), date(2026, 10, 31))]
    c = combine.report_window(date(2026, 12, 15), 6, compare="custom",
                              compare_start=date(2026, 10, 5), compare_end=date(2026, 11, 1))
    assert c.baselines == [(date(2026, 10, 5), date(2026, 11, 1))] and c.compare_label == "Oct 5 to Nov 1, 2026"
    with pytest.raises(ValueError):
        combine.report_window(date(2026, 12, 15), 6, compare="custom")
    with pytest.raises(ValueError):
        combine.report_window(date(2026, 12, 15), 6, compare="custom",
                              compare_start=date(2026, 12, 1), compare_end=date(2026, 12, 9))


def test_previous_month_run(settings):
    result = pipeline.run(settings, week_ending=WEEK_END, mock=True, no_llm=True, local_only=True,
                          compare="previous_month")
    assert "the previous month" in result.window.compare_label and result.scorecard is not None


def test_custom_range_run_and_owner(settings):
    settings.raw["owners"] = {"meta": "Social team"}
    result = pipeline.run(settings, mock=True, no_llm=True, local_only=True,
                          start=date(2026, 11, 23), end=date(2026, 11, 29), compare="previous")
    meta_flags = [f for f in result.flags if f.platform == "meta"]
    assert meta_flags and all(f.owner == "Social team" for f in meta_flags)
    draft = (settings.output_dir / WEEK_START.isoformat() / "report_draft.md").read_text()
    assert "(owner: Social team)" in draft and "the previous week" in draft


def test_utm_filters_limit_the_report(settings):
    settings.raw["filters"] = {"utm_source": ["linkedin"], "utm_campaign_contains": ["ebook"]}
    result = pipeline.run(settings, week_ending=WEEK_END, mock=True, no_llm=True, local_only=True)
    assert set(result.scorecard["campaign_name"]) == {"Lead Gen Forms - Ebook"}


def test_period_budget_scales_with_range():
    assert rules.period_budget(3000, date(2026, 11, 1), date(2026, 11, 30)) == pytest.approx(3000)
    assert rules.weekly_budget(3000, WEEK_START) == pytest.approx(700)


# --- 12. Run health ----------------------------------------------------------------------

from reporter.health import RunHealth, with_retries  # noqa: E402


def test_retry_that_works_is_recorded_as_self_fixed():
    health, calls = RunHealth(), []

    def flaky():
        calls.append(1)
        if len(calls) < 2:
            raise ConnectionError("connection reset")
        return "ok"

    assert with_retries(flaky, health, "extract", "meta", sleep=lambda s: None) == "ok"
    assert health.state == "self-fixed" and "attempt 2" in health.incidents[0].auto_fix


def test_config_errors_are_not_retried():
    health, calls = RunHealth(), []

    def bad():
        calls.append(1)
        raise ValueError("missing columns")

    with pytest.raises(ValueError):
        with_retries(bad, health, "extract", "crm:csv", sleep=lambda s: None)
    assert len(calls) == 1


def test_a_source_that_keeps_failing_needs_attention(settings, monkeypatch):
    from reporter.sources import MockAdSource

    def boom(self, start, end):
        if self.platform == "meta":
            raise ConnectionError("503 from graph.facebook.com")
        return orig(self, start, end)

    orig = MockAdSource.fetch_daily
    monkeypatch.setattr(MockAdSource, "fetch_daily", boom)
    result = pipeline.run(settings, week_ending=WEEK_END, mock=True, no_llm=True, local_only=True,
                          retry_sleep=lambda s: None)
    assert result.health.state == "needs attention"
    inc = result.health.open_incidents[0]
    assert inc.source == "meta" and "retried 3 times" in inc.auto_fix and inc.how_to_fix
    draft = (settings.output_dir / WEEK_START.isoformat() / "report_draft.md").read_text()
    assert "needs attention" in draft
    assert (settings.output_dir / "incidents.csv").exists()


def test_failed_run_still_writes_health(settings):
    import json

    settings.raw["require_live"] = True
    with pytest.raises(MissingCredentials):
        pipeline.run(settings, week_ending=WEEK_END, no_llm=True, local_only=True)
    health = json.loads((settings.output_dir / "run_health.json").read_text())
    assert health["state"] == "failed"
    assert "repository secret" in health["incidents"][0]["how_to_fix"]


class IssueSession:
    def __init__(self, open_issues):
        self.headers, self.open_issues, self.calls = {}, open_issues, []

    def get(self, url, params=None, timeout=None):
        return FakeResponse(self.open_issues)

    def post(self, url, json=None, timeout=None):
        self.calls.append(("post", url, json))
        return FakeResponse({"number": 7})

    def patch(self, url, json=None, timeout=None):
        self.calls.append(("patch", url, json))
        return FakeResponse({})


def test_github_issue_opens_on_trouble_and_closes_when_clean(tmp_path, monkeypatch):
    import json

    from reporter.github_issue import sync

    monkeypatch.setenv("GITHUB_REPOSITORY", "me/repo")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    path = tmp_path / "run_health.json"
    h = RunHealth(period="2026-11-23 to 2026-11-29")
    h.add("extract", "linkedin", "401 Client Error: Unauthorized")
    h.write(tmp_path, "Weekly report")
    session = IssueSession([])
    assert sync(path, "https://run", session) == "opened #7"
    body = session.calls[0][2]["body"]
    assert "Reconnect the account" in body and session.calls[0][2]["labels"] == ["report-health"]

    path.write_text(json.dumps({"state": "healthy", "summary": "healthy: nothing went wrong", "incidents": []}))
    session = IssueSession([{"number": 7}])
    assert sync(path, "https://run", session) == "closed #7"
    assert session.calls[-1] == ("patch", "https://api.github.com/repos/me/repo/issues/7", {"state": "closed"})


def test_env_file_fills_blank_vars_but_not_set_ones(tmp_path, monkeypatch):
    from reporter.config import load_env_file

    f = tmp_path / ".env"
    f.write_text("META_AD_ACCOUNT_ID=111\nMETA_ACCESS_TOKEN=from_file\nLINKEDIN_AD_ACCOUNT_ID=\n")
    monkeypatch.setenv("META_AD_ACCOUNT_ID", "")          # unset GitHub secret arrives blank
    monkeypatch.setenv("META_ACCESS_TOKEN", "from_secret")  # individual secret wins
    monkeypatch.delenv("LINKEDIN_AD_ACCOUNT_ID", raising=False)
    load_env_file(f)
    import os
    assert os.environ["META_AD_ACCOUNT_ID"] == "111"
    assert os.environ["META_ACCESS_TOKEN"] == "from_secret"
    assert "LINKEDIN_AD_ACCOUNT_ID" not in os.environ
