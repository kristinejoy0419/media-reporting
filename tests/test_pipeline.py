from datetime import date
from types import SimpleNamespace

import pandas as pd
import pytest

from reporter import combine, rules
from reporter.config import load_settings
from reporter.pipeline import run
from reporter.sources.crm import aggregate_records
from reporter.summarize import ClaudeSummarizer, TemplateSummarizer, build_payload

WEEK_END = date(2026, 11, 29)
WEEK_START = date(2026, 11, 23)


@pytest.fixture
def settings(tmp_path, monkeypatch):
    for var in ("ANTHROPIC_API_KEY", "GOOGLE_ADS_DEVELOPER_TOKEN", "LINKEDIN_ACCESS_TOKEN", "META_ACCESS_TOKEN"):
        monkeypatch.delenv(var, raising=False)
    s = load_settings()
    s.output_dir = tmp_path
    return s


def test_report_window_uses_last_complete_week():
    w = combine.report_window(date(2026, 12, 2), 6)
    assert (w.start, w.end) == (WEEK_START, WEEK_END)
    assert w.baselines[-1][0] == date(2026, 10, 12) and len(w.baselines) == 6
    assert w.is_week and w.compare_label == "average of the previous 6 weeks"


def test_mock_run_end_to_end_catches_planted_problems(settings):
    result = run(settings, week_ending=WEEK_END, mock=True, no_llm=True, local_only=True)
    found = {(f.campaign_name, f.rule) for f in result.flags}
    assert ("Prospecting - Lookalike 1%", "overspend") in found
    assert ("Search - Non-Brand", "cpa_spike") in found
    assert ("Lead Gen Forms - Ebook", "conversion_rate_drop") in found
    # Low-volume campaigns are not flagged on noise.
    assert not any(f.campaign_name == "ABM - Enterprise Tier 1" for f in result.flags)
    assert len(result.scorecard) == 9
    for name in ("daily", "periods", "scorecard", "flags", "pipeline_trend"):
        assert (settings.output_dir / WEEK_START.isoformat() / f"{name}.csv").exists()
    assert (settings.output_dir / "report_log.csv").exists()
    draft = (settings.output_dir / WEEK_START.isoformat() / "report_draft.md").read_text()
    assert "## Recommended next steps" in draft and "Campaign scorecard" in draft


def test_quiet_week_has_no_flags(settings):
    """With no planted anomaly, the clean sample data should raise few or no flags."""
    from reporter.sources.mock_data import generate

    w = combine.report_window(date.today(), 6, WEEK_END)
    ads, crm = generate(w.baselines[-1][0], w.end, anomaly_week_start=None)
    periods = combine.to_periods(combine.combine_daily(ads, crm), w)
    _, flags = rules.evaluate(periods, w, settings)
    assert len(flags) <= 1


def _weekly(rows):
    df = pd.DataFrame(rows)
    df["campaign_id"] = "1"
    df["opportunities"] = 0
    df["pipeline"] = 0.0
    return combine.add_ratios(df)


def test_overspend_and_cvr_rules(settings):
    base = [
        {"week_start": date(2026, 11, d), "platform": "meta", "campaign_name": "Webinar Promo - Q4",
         "spend": 550, "impressions": 30000, "clicks": 1000, "conversions": 60}
        for d in (2, 9, 16)
    ]
    cur = {"week_start": WEEK_START, "platform": "meta", "campaign_name": "Webinar Promo - Q4",
           "spend": 900, "impressions": 30000, "clicks": 1000, "conversions": 25}
    scorecard, flags = rules.evaluate(_weekly(base + [cur]), WEEK_START, settings)
    kinds = {f.rule for f in flags}
    assert {"overspend", "conversion_rate_drop", "cpa_spike"} <= kinds
    assert scorecard.iloc[0]["pacing"] > 1.1


def test_crm_attribution_maps_utm_to_platform():
    records = pd.DataFrame(
        [
            {"date": "2026-11-24T10:00:00Z", "utm_source": "LinkedIn", "utm_campaign": "ABM - Enterprise Tier 1", "amount": 50000},
            {"date": "2026-11-24T12:00:00Z", "utm_source": "linkedin", "utm_campaign": "ABM - Enterprise Tier 1", "amount": 25000},
            {"date": "2026-11-24T12:00:00Z", "utm_source": "organic", "utm_campaign": "", "amount": 99999},
        ]
    )
    out = aggregate_records(records, {"linkedin": "linkedin"})  # no paid identifier configured
    assert len(out) == 1
    assert out.iloc[0]["opportunities"] == 2 and out.iloc[0]["pipeline"] == 75000


def test_combine_matches_campaign_names_case_insensitively():
    ads = pd.DataFrame([{"date": WEEK_START, "platform": "meta", "campaign_id": "9", "campaign_name": "Webinar Promo - Q4",
                         "spend": 100.0, "impressions": 1000, "clicks": 50, "conversions": 5}])
    crm = pd.DataFrame([{"date": WEEK_START, "platform": "meta", "campaign_name": "webinar promo - q4",
                         "opportunities": 1, "pipeline": 15000.0}])
    out = combine.combine_daily(ads, crm)
    assert len(out) == 1 and out.iloc[0]["pipeline"] == 15000


def test_claude_summarizer_request_shape(settings):
    calls = {}

    def create(**kwargs):
        calls.update(kwargs)
        return SimpleNamespace(
            stop_reason="end_turn",
            content=[SimpleNamespace(type="thinking"), SimpleNamespace(type="text", text="## Headline\nAll good.")],
        )

    summarizer = ClaudeSummarizer.__new__(ClaudeSummarizer)
    summarizer.client = SimpleNamespace(beta=SimpleNamespace(messages=SimpleNamespace(create=create)))
    summarizer.model, summarizer.effort, summarizer.max_tokens = "claude-opus-5-5", "medium", 16000
    text = summarizer.summarize({"flags": []})
    assert text == "## Headline\nAll good."
    assert calls["model"] == "claude-opus-5-5"
    assert calls["output_config"] == {"effort": "medium"}
    assert calls["fallbacks"] == "default"


def test_template_summary_has_all_sections(settings):
    result = run(settings, week_ending=WEEK_END, mock=True, no_llm=True, local_only=True)
    periods = pd.read_csv(settings.output_dir / WEEK_START.isoformat() / "periods.csv", parse_dates=["period_start"])
    periods["period_start"] = periods["period_start"].dt.date
    payload = build_payload(result.scorecard, result.flags, result.window, periods)
    text = TemplateSummarizer().summarize(payload)
    for section in ("## Headline", "## What changed", "## Likely reasons", "## Recommended next steps", "## Needs your context"):
        assert section in text


def test_check_ads_flags_dark_days():
    from datetime import date

    import pandas as pd

    from reporter.validate import check_ads

    rows = [{"date": f"2026-12-{d:02d}", "platform": "reddit", "campaign_id": "1", "campaign_name": "c",
             "spend": 0.0 if d in (11, 12) else 100.0, "impressions": 1000, "clicks": 10, "conversions": 1}
            for d in range(7, 14)]
    issues = check_ads("reddit", pd.DataFrame(rows), date(2026, 12, 7), date(2026, 12, 13), None, 0.02)
    assert any("no spend on Dec 11, Dec 12" in str(i) for i in issues)


def test_project_run_scopes_to_its_campaigns_and_keeps_its_own_history(settings):
    from reporter.config import apply_project

    base = settings.output_dir
    settings.raw["projects"] = [{"name": "Search push", "utm_campaign": ["search"]}]
    with pytest.raises(KeyError):
        apply_project(settings, "Nope")
    apply_project(settings, "search push")
    assert settings.project == "Search push" and settings.filters["utm_campaign_contains"] == ["search"]
    result = run(settings, week_ending=WEEK_END, mock=True, no_llm=True, local_only=True)
    assert set(result.scorecard["campaign_name"]) == {"Search - Brand", "Search - Non-Brand"}
    folder = base / "projects" / "search-push"
    assert (folder / "report_log.csv").exists() and not (base / "report_log.csv").exists()
    log = pd.read_csv(folder / "report_log.csv")
    assert list(log["project"]) == ["Search push"]
    draft = (folder / WEEK_START.isoformat() / "report_draft.md").read_text()
    assert "Search push" in draft.splitlines()[0]
