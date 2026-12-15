"""Does every utm_campaign running in the ad platforms have a Salesforce Campaign?

If not, leads from those ads never become Campaign Members, so the campaign's
pipeline never shows up in Salesforce campaign reporting or influence.

Reads the Campaign object with the same connected app as the pipeline pull.
`crm_campaigns.match_field` says which Campaign field holds the utm_campaign
value: a custom field such as UTM_Campaign__c, or Name if the team names
Campaigns exactly like the utm_campaign. Optionally, `lead_utm_field` counts
recent Leads whose utm_campaign matches no Campaign at all.

Only Salesforce is supported; with HubSpot or a CSV export the check is skipped.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import pandas as pd

log = logging.getLogger(__name__)


@dataclass
class CampaignIndex:
    active: set[str] = field(default_factory=set)
    inactive: dict[str, str] = field(default_factory=dict)   # value -> Campaign name
    unmatched_leads: pd.DataFrame = field(default_factory=lambda: pd.DataFrame(columns=["utm_campaign", "leads"]))
    mode: str = "skipped"

    def issues_for(self, utm_campaign: str) -> list[tuple[str, str]]:
        v = (utm_campaign or "").strip().lower()
        if not v or "{" in v or self.mode == "skipped":
            return []
        if v in self.active:
            return []
        if v in self.inactive:
            return [("sf_campaign_inactive", f"The Salesforce Campaign for '{v}' ({self.inactive[v]}) is inactive, "
                                             "so new leads won't be added to it")]
        return [("no_sf_campaign", f"No Salesforce Campaign has utm_campaign '{v}', so leads from these ads never "
                                   "become Campaign Members")]


def _norm(v) -> str:
    return str(v or "").strip().lower()


def load(settings, mock: bool = False) -> CampaignIndex:
    cfg = settings.raw.get("crm_campaigns") or {}
    if not cfg.get("enabled", True):
        return CampaignIndex()
    if mock:
        return _mock()
    if settings.crm != "salesforce":
        log.info("Salesforce Campaign check skipped: crm is %s", settings.crm)
        return CampaignIndex()
    from .sources.crm import Attribution, SalesforceSource

    if not SalesforceSource.is_configured():
        log.warning("Salesforce Campaign check skipped: no Salesforce credentials")
        return CampaignIndex()
    sf = SalesforceSource(settings.raw.get("crm_fields", {}).get("salesforce", {}), Attribution.from_settings(settings))
    match = cfg.get("match_field") or "Name"
    idx = CampaignIndex(mode="live")
    for rec in sf._query(f"SELECT Id, Name, IsActive, {match} FROM Campaign WHERE {match} != null"):
        value = _norm(rec.get(match))
        if rec.get("IsActive"):
            idx.active.add(value)
        else:
            idx.inactive.setdefault(value, rec.get("Name", ""))
    for value in idx.active:
        idx.inactive.pop(value, None)
    lead_field = cfg.get("lead_utm_field")
    if lead_field:
        days = int(cfg.get("lead_days", 7))
        rows = sf._query(f"SELECT {lead_field} v, COUNT(Id) n FROM Lead WHERE CreatedDate = LAST_N_DAYS:{days} "
                         f"AND {lead_field} != null GROUP BY {lead_field}")
        known = idx.active | set(idx.inactive)
        idx.unmatched_leads = pd.DataFrame(
            [{"utm_campaign": _norm(r.get("v")), "leads": int(r.get("n", 0))} for r in rows if _norm(r.get("v")) not in known],
            columns=["utm_campaign", "leads"]).sort_values("leads", ascending=False)
    return idx


def _mock() -> CampaignIndex:
    """Sample Campaign records: most utm_campaigns exist, one is inactive, a few are missing."""
    active = {"mkt_dd_all_amer_us_en_pu_sem-gg_acq_br-pr_2026-12_brand_x_x", "mkt_dd_all_amer_us_en_pu_sem-gg_acq_nb-pr_2026-12_reporting-software_x_x", "mkt_dd_all_amer_us_en_pu_dsp-pmax_acq_pr-rt_2026-12_demo-requests_x_x", "mkt_abm_all_amer_us_en_co_soc-li_acq_tal-1f_2026-12_enterprise-tier-1_x_x", "mkt_dd_all_amer_us_en_co_soc-li_acq_pr_2026-12_ebook_x_x",
              "mkt_dd_all_amer_us_en_pu_soc-fb_acq_w-rt_2026-12_site-visitors_x_x", "mkt_dd_all_amer_us_en_co_soc-fb_acq_pr_2026-12_webinar-q4_x_x", "mkt_dd_all_amer_us_en_aw_soc-fb_acq_pr_2026-12_lookalike-1pct_x_x", "mkt_abm_all_amer_us_en_aw_dsp-dv_acq_tal_2026-12_abm-display_x_x"}
    return CampaignIndex(active=active, inactive={"mkt_abm_all_amer_us_en_aw_soc-li_acq_rt_2026-12_thought-leadership_x_x": "FY26 Thought Leadership (ended)"},
                         unmatched_leads=pd.DataFrame([{"utm_campaign": "ebook_q4", "leads": 37},
                                                       {"utm_campaign": "mkt_dd_all_amer_us_en_co_soc-rd_acq_pr_2026-12_sysadmin_x_x", "leads": 12}]),
                         mode="mock")
