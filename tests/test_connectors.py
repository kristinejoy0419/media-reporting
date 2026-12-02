"""Live connectors parse realistic API responses (HTTP is faked, no credentials needed)."""
from datetime import date

from reporter.sources.linkedin import LinkedInSource
from reporter.sources.meta import MetaSource


class FakeResponse:
    def __init__(self, body):
        self.body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self.body


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.headers = {}
        self.urls = []

    def get(self, url, params=None, timeout=None):
        self.urls.append(url)
        return FakeResponse(self.responses.pop(0))


def test_meta_insights_parsing(monkeypatch):
    monkeypatch.setenv("META_ACCESS_TOKEN", "x")
    monkeypatch.setenv("META_AD_ACCOUNT_ID", "act_123")
    page1 = {
        "data": [
            {
                "date_start": "2026-11-23", "campaign_id": "9301", "campaign_name": "Prospecting - Lookalike 1%",
                "spend": "412.50", "impressions": "90000", "clicks": "1100",
                "actions": [{"action_type": "lead", "value": "20"}, {"action_type": "link_click", "value": "1100"}],
            }
        ],
        "paging": {"next": "https://graph.facebook.com/next"},
    }
    page2 = {"data": [], "paging": {}}
    session = FakeSession([page1, page2])
    df = MetaSource(["lead"], session=session).fetch_daily(date(2026, 11, 23), date(2026, 11, 29))
    assert session.urls[0].endswith("/act_123/insights")
    assert len(df) == 1
    row = df.iloc[0]
    assert row["spend"] == 412.5 and row["conversions"] == 20 and row["platform"] == "meta"


def test_linkedin_analytics_parsing(monkeypatch):
    monkeypatch.setenv("LINKEDIN_ACCESS_TOKEN", "x")
    monkeypatch.setenv("LINKEDIN_AD_ACCOUNT_ID", "507")
    analytics = {
        "elements": [
            {
                "dateRange": {"start": {"year": 2026, "month": 11, "day": 23}, "end": {"year": 2026, "month": 11, "day": 23}},
                "pivotValues": ["urn:li:sponsoredCampaign:5203"],
                "costInLocalCurrency": "250.10", "impressions": 6000, "clicks": 40,
                "externalWebsiteConversions": 1, "oneClickLeads": 4,
            }
        ]
    }
    campaigns = {"elements": [{"id": 5203, "name": "Lead Gen Forms - Ebook"}], "metadata": {}}
    session = FakeSession([analytics, campaigns])
    df = LinkedInSource(session=session).fetch_daily(date(2026, 11, 23), date(2026, 11, 29))
    assert "dateRange=(start:(year:2026,month:11,day:23),end:(year:2026,month:11,day:29))" in session.urls[0]
    assert "accounts=List(urn%3Ali%3AsponsoredAccount%3A507)" in session.urls[0]
    row = df.iloc[0]
    assert row["campaign_name"] == "Lead Gen Forms - Ebook" and row["conversions"] == 5
