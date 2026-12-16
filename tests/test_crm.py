"""Each CRM option parses its API/export format into the same daily pipeline rows."""
from datetime import date

import pytest

from reporter.config import load_settings
from reporter.sources import MockCrmSource, build_crm_source
from reporter.sources.crm import Attribution, CsvCrmSource, HubSpotSource, SalesforceSource
from tests.test_connectors import FakeResponse, FakeSession

SOURCE_MAP = {"linkedin": "linkedin", "google": "google_ads", "facebook": "meta"}
START, END = date(2026, 11, 23), date(2026, 11, 29)


class FakePostSession(FakeSession):
    def __init__(self, responses):
        super().__init__(responses)
        self.bodies = []

    def post(self, url, json=None, timeout=None):
        self.urls.append(url)
        self.bodies.append(dict(json))
        return FakeResponse(self.responses.pop(0))


def test_hubspot_deals_search(monkeypatch):
    monkeypatch.setenv("HUBSPOT_PRIVATE_APP_TOKEN", "x")
    deal = lambda amt: {"properties": {"createdate": "2026-11-24T15:00:00Z", "amount": str(amt),  # noqa: E731
                                       "utm_source": "linkedin", "utm_campaign": "ABM - Enterprise Tier 1"}}
    pages = [{"results": [deal(40000)], "paging": {"next": {"after": "1"}}}, {"results": [deal(10000)]}]
    session = FakePostSession(pages)
    fields = load_settings().raw["crm_fields"]["hubspot"]
    out = HubSpotSource(fields, SOURCE_MAP, session=session).fetch_daily(START, END)
    assert session.bodies[1]["after"] == "1"
    assert out.iloc[0]["opportunities"] == 2 and out.iloc[0]["pipeline"] == 50000


def test_salesforce_soql_with_relationship_field(monkeypatch):
    monkeypatch.setenv("SALESFORCE_INSTANCE_URL", "https://acme.my.salesforce.com")
    monkeypatch.setenv("SALESFORCE_ACCESS_TOKEN", "x")
    for var in SalesforceSource.REFRESH_ENV:
        monkeypatch.setenv(var, "")
    fields = {**load_settings().raw["crm_fields"]["salesforce"], "attribution": "opportunity_fields",
              "utm_campaign": "Campaign.Name"}
    page = {"records": [{"CreatedDate": "2026-11-25T10:00:00.000+0000", "Amount": 22000,
                         "UTM_Source__c": "google", "Campaign": {"Name": "Search - Non-Brand"}}]}
    session = FakeSession([page])
    out = SalesforceSource(fields, SOURCE_MAP, session=session).fetch_daily(START, END)
    assert session.urls[0].endswith("/services/data/v61.0/query")
    assert out.iloc[0]["platform"] == "google_ads" and out.iloc[0]["campaign_name"] == "Search - Non-Brand"


def test_salesforce_attribution_modes_build_campaign_soql():
    from reporter.sources.crm import salesforce_fields

    cfg = load_settings().raw["crm_fields"]["salesforce"]
    assert cfg["attribution"] == "primary_campaign"
    src = salesforce_fields(cfg)
    assert src["object"] == "Opportunity" and src["where"] == "CampaignId != null"
    assert src["utm_campaign"] == "Campaign.Name" and src["utm_source"] == "Campaign.UTM_Source__c"
    inf = salesforce_fields({**cfg, "attribution": "campaign_influence"})
    assert inf["object"] == "CampaignInfluence" and inf["amount"] == "RevenueShare"
    assert inf["created"] == "Opportunity.CreatedDate" and "IsDefaultModel" in inf["where"]
    with pytest.raises(ValueError):
        salesforce_fields({**cfg, "attribution": "last_touch"})


def test_salesforce_primary_campaign_reads_utms_off_the_campaign(monkeypatch):
    monkeypatch.setenv("SALESFORCE_INSTANCE_URL", "https://acme.my.salesforce.com")
    monkeypatch.setenv("SALESFORCE_ACCESS_TOKEN", "x")
    for var in SalesforceSource.REFRESH_ENV:
        monkeypatch.setenv(var, "")
    page = {"records": [{"CreatedDate": "2026-11-25T10:00:00.000+0000", "Amount": 30000,
                         "Campaign": {"Name": "fy27q4_na_nb-content-cloud", "UTM_Source__c": "google",
                                      "UTM_Medium__c": "cpc"}}]}
    session = FakeSession([page])
    out = SalesforceSource(load_settings().raw["crm_fields"]["salesforce"], SOURCE_MAP, session=session).fetch_daily(START, END)
    assert out.iloc[0]["platform"] == "google_ads" and out.iloc[0]["pipeline"] == 30000


def test_csv_export_template():
    attribution = Attribution.from_settings(load_settings())
    src = CsvCrmSource(attribution, path="examples/crm_export_template.csv")
    out = src.fetch_daily(START, END)
    assert set(out["platform"]) == {"linkedin", "google_ads", "meta"}
    # The organic row and the organic LinkedIn post (utm_medium=organic_social) are left out.
    assert out["pipeline"].sum() == 48000 + 22000 + 12500
    assert src.stats["organic_or_untagged"] == 1 and src.stats["not_ad_platform"] == 1
    assert set(out["campaign_id"]) == {"5201", "1102", "9301"}


def test_csv_custom_headers(tmp_path):
    path = tmp_path / "export.csv"
    path.write_text("Created,Source,Campaign,Value\n2026-11-24,linkedin,ABM,1000\n")
    fields = {"created": "Created", "utm_source": "Source", "utm_campaign": "Campaign", "amount": "Value"}
    out = CsvCrmSource(SOURCE_MAP, path=str(path), fields=fields).fetch_daily(START, END)
    assert out.iloc[0]["pipeline"] == 1000


@pytest.mark.parametrize("kind", ["hubspot", "salesforce", "csv"])
def test_selected_crm_without_credentials_falls_back_to_sample_data(kind, monkeypatch):
    for var in ("HUBSPOT_PRIVATE_APP_TOKEN", "SALESFORCE_INSTANCE_URL", "SALESFORCE_ACCESS_TOKEN", "CRM_CSV_PATH",
                *SalesforceSource.REFRESH_ENV):
        monkeypatch.setenv(var, "")
    settings = load_settings()
    settings.raw["crm"] = kind
    assert isinstance(build_crm_source(settings, force_mock=False, anomaly_week_start=None), MockCrmSource)


def test_selected_crm_with_credentials_is_live(monkeypatch):
    monkeypatch.setenv("CRM_CSV_PATH", "examples/crm_export_template.csv")
    settings = load_settings()
    settings.raw["crm"] = "csv"
    assert isinstance(build_crm_source(settings, force_mock=False, anomaly_week_start=None), CsvCrmSource)
