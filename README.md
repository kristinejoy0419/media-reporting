# Weekly Paid Media Reporter

An automated weekly report for B2B paid media. Every Monday at 7 AM Pacific it
pulls last week's performance from **Google Ads, LinkedIn Ads and Meta Ads** (plus **DV360** and
**Reddit Ads** when turned on), lines
it up with **pipeline from the CRM**, **checks the data** before trusting it,
compares every campaign with its **budget pacing** and its **usual performance
range**, and has **Claude** write a plain-English draft: what changed, the likely
reasons, and what to do next. Every number in the draft is **checked against the
data**, a person reviews it and sends it, and Slack gets a "draft ready" ping (or
an alert saying what broke).

It turns a few hours of spreadsheet work into a few minutes of review, so the team
spends its time acting on what the data says instead of building the report.

```
python -m reporter run --mock      # runs end to end on sample data, no credentials needed
```

---

## How it works

```mermaid
flowchart LR
    subgraph Extract["1. Extract (weekly, via APIs)"]
        GA[Google Ads API<br/>GAQL query]
        LI[LinkedIn Marketing API<br/>adAnalytics]
        META[Meta Marketing API<br/>Insights]
        DV[DV360 + Bid Manager API<br/>Reddit Ads API]
        CRM[CRM<br/>HubSpot / Salesforce / CSV]
    end

    subgraph Combine["2. Check + combine"]
        V{Data checks<br/>totals reconcile,<br/>no gaps or dupes,<br/>one currency}
        J[Daily rows joined on<br/>platform + campaign ID/name<br/>paid UTMs only]
        W[Roll up to the report period<br/>+ comparison periods<br/>CTR, CPC, CVR, CPA, ROAS]
    end

    subgraph Store["3. Store"]
        S[(Google Sheets<br/>or BigQuery<br/>or CSV)]
    end

    subgraph Rules["4. Rules engine"]
        R[Budget pacing<br/>CPA spike<br/>Conversion rate drop<br/>CTR drop<br/>Trailing pipeline drop]
    end

    subgraph LLM["5. Summarize"]
        C[Claude API<br/>what changed, likely reasons,<br/>next steps]
        N{Every number<br/>checked against<br/>the data}
    end

    subgraph Review["6. Human review"]
        D[Gmail draft +<br/>HTML / Markdown file<br/>+ Slack ping]
        H((You review,<br/>add context,<br/>send))
    end

    GA --> V
    LI --> V
    META --> V
    DV --> V
    CRM --> V
    V --> J --> W --> S
    W --> R --> C --> N --> D --> H
```

### 1. Extract
Each source is a small connector with one job: return **one row per campaign per
day** in a shared format (`date, platform, campaign_id, campaign_name, spend,
impressions, clicks, conversions`). Because every connector speaks the same
format, adding a platform (TikTok, Microsoft Ads, The Trade Desk) means writing one file.

| Source | API | What it pulls |
|---|---|---|
| Google Ads | Google Ads API via the official `google-ads` client, GAQL on the `campaign` resource | `cost_micros`, impressions, clicks, `conversions_by_conversion_date` by `segments.date` |
| LinkedIn | Marketing API `rest/adAnalytics` (version `202611`), `pivot=CAMPAIGN`, daily granularity | cost, impressions, clicks, website conversions + Lead Gen Form leads |
| Meta | Graph API `v27.0` `act_{id}/insights`, `level=campaign`, `time_increment=1`, `action_report_time=conversion` | spend, impressions, clicks, and the conversion `actions` you choose |
| DV360 | Bid Manager API v2: a one-time query grouped by date and campaign (`FILTER_MEDIA_PLAN`), run, polled, and its CSV downloaded | revenue (advertiser currency, incl. fees), impressions, clicks, total conversions |
| Reddit | Reddit Ads API v3 `ad_accounts/{id}/reports`, breakdowns `DATE` + `CAMPAIGN_ID` | spend (micros), impressions, clicks, lead and sign-up conversions |
| CRM | HubSpot deals search API, Salesforce SOQL, or any CSV export | opportunities and pipeline amount, attributed by UTMs |

Each run pulls the report period, its comparison periods, and 16 weeks of
pipeline history, so it has its own baseline and doesn't depend on what an
earlier run stored. Before pulling, every live source does a cheap
**pre-flight call**: it confirms the token works, records the account's
currency and time zone, and warns two to four weeks before a token expires.

### Handling the hard parts

These are the things that make paid media numbers quietly wrong. Each one has a
specific answer here.

| Problem | What the pipeline does |
|---|---|
| **Conversion lag.** Platforms credit a conversion to the click date, so last week keeps gaining conversions for days and always looks worse than older weeks. | Google Ads and Meta are pulled **by conversion date** (`conversions_by_conversion_date`, `action_report_time=conversion`), so a finished week is complete. LinkedIn only reports by click date, so its CPA and conversion-rate flags are marked **provisional** (and capped at medium) until the period is 7 days old. |
| **Pipeline lags clicks by weeks.** A single week of pipeline vs a single week of spend is mostly noise. | Pipeline is judged on a **trailing 4-week window** vs the three windows before it. It can be dated by the lead's first-touch date (`attributed_date`) instead of opportunity creation. |
| **Organic traffic counted as paid.** An organic LinkedIn post tagged `utm_source=linkedin` looks like a paid lead. | A configurable **paid identifier** (by default `utm_medium` in `paid_social, cpc, ...`) must be present. Set it to whatever UTM your team uses to mark paid vs organic. |
| **Campaign renames break the join.** | Records match on **campaign ID** (`utm_id`) first, then on name. The share of paid pipeline that matched no campaign is reported. |
| **UTMs live on the Lead/Contact, not the Opportunity.** | The default `attribution: primary_campaign` credits pipeline through the Opportunity's Primary Campaign Source, with utm_campaign read off the Campaign. `campaign_influence` uses Customizable Campaign Influence (revenue share). `opportunity_fields` (or the `OpportunityContactRole` example in `settings.yaml`) is the fallback for orgs that copy UTMs onto the Opportunity. |
| **Time zones and currencies.** Google and Meta use the account's zone; LinkedIn uses UTC; accounts can bill in different currencies. | CRM timestamps are converted to the **reporting time zone**; each source's zone is listed and mismatches are flagged. Spend is converted to the **reporting currency** with configured rates; a missing rate stops the run. |
| **Bad pulls.** A platform returns nothing, rows double up, or totals don't match the UI. | **Data checks** run before anything is summarized: campaign spend must reconcile with the platform's own account total within 2%, and empty pulls, duplicates and negative values stop the run with an alert. |
| **Expiring credentials.** | Salesforce and LinkedIn use **refresh tokens**, so a fresh access token is fetched every run; Meta uses a system user token and warns before any expiry; Google's client refreshes itself. |
| **Sample data leaking into a real report.** | Scheduled runs use `--require-live`: a missing credential or failed pull **fails the run and alerts** instead of falling back. Every draft opens with a **Data status** block that says what each source was. |

### 2. Check and combine
Data checks run first (see above). Then ad rows and CRM rows are joined on date,
platform and campaign: by campaign ID when the CRM has `utm_id`, else by name
(case-insensitive). CRM `utm_source` values, including variants like
`linkedin.com` or `fb`, are mapped to a platform in `config/settings.yaml`, and
only records carrying the paid identifier count. CRM pipeline that matches no
live campaign is kept with zero spend, so it never silently disappears. Daily
rows roll up to the report period and its comparison periods with efficiency
metrics: CTR, CPC, conversion rate, CPA, cost per opportunity and pipeline ROAS.

### 3. Store, with history
Tables land side by side: `daily`, `periods`, `scorecard` (the report period
next to each campaign's baseline and pacing), `flags`, `pipeline_trend`, and a
`report_log` with one row per run: the period, what each source was, the data
notes, the summary check and the summary itself. Every row is tagged with
`report_period_start`, and a re-run replaces only its own period, so you can
always see what an earlier report said and what it was based on.

- **Google Sheets**: one tab per table, earlier periods kept.
- **BigQuery**: `paid_media_*` tables; a re-run of the same period replaces it rather than double counting.
- **CSV**: local files under `output/<period>/` plus `output/report_log.csv`, used for demos and tests.

Use Sheets or BigQuery for scheduled runs; on GitHub Actions the CSVs only live
as a 90-day build artifact.

### 4. Rules engine
`reporter/rules.py` checks every campaign in the report period:

| Rule | Fires when |
|---|---|
| Overspend / underspend | Spend is >110% or <75% of the period's share of the monthly budget (`config/budgets.yaml`) |
| CPA spike | CPA is up 30%+ **and** conversions came in well below what that spend usually buys |
| Conversion rate drop | Click-to-conversion rate is down 25%+ **and** the drop is statistically unusual |
| CTR drop | CTR is down 30%+ **and** statistically unusual |
| Pipeline trend drop | Pipeline over the last 4 weeks is down 40%+ vs the usual 4-week window, on enough opportunities to judge |

Each flag carries an **owner** (set per platform or campaign under `owners:`),
so the draft's next steps say who acts.

The second condition is what keeps it useful. A campaign with 20 conversions a week
swings far more by chance than one with 500, so rate metrics use a volume-aware
test (binomial for conversion rate and CTR, Poisson for CPA) instead of a flat
percentage. Campaigns with too little volume to judge are skipped rather than
flagged on noise. Every threshold lives in `config/settings.yaml`, so the team can
tune sensitivity without touching code.

### 5. Summarize with Claude
The flagged rows, platform totals and baseline averages go to the Claude API as
compact JSON, along with the data status, with a system prompt that asks for a
fixed set of sections: **Headline, What changed, Likely reasons, Recommended next
steps, Wins worth noting, Needs your context**. Three guardrails matter here:

- **The LLM explains, it doesn't calculate.** Every number, including each
  percent change, is computed by the pipeline; the prompt tells Claude to use
  only the figures provided.
- **Every number is checked.** `reporter/verify.py` pulls each figure out of the
  draft and matches it, after rounding, against the numbers Claude was given. If
  one doesn't match, Claude gets one retry with the offending numbers named;
  if it still fails, the deterministic template draft is used instead and the
  draft says so.
- **Reasons are framed as hypotheses.** Claude can't see the ad accounts, so it
  suggests what to check ("likely auction pressure; check auction insights")
  rather than stating causes as fact.

With no `ANTHROPIC_API_KEY`, a rule-based template writes the same sections, so
the pipeline still produces a complete draft.

### 6. Human review
The draft opens with a **Data status** block (live or sample per source,
currency, time zone, how conversions are dated, data notes, the summary check),
then the note and a campaign scorecard. It is saved as Markdown and HTML and,
if Gmail is configured, as a **Gmail draft**. Nothing is ever sent
automatically. With `SLACK_WEBHOOK_URL` set, Slack gets "draft ready" with the
headline, or an alert saying what failed. The reviewer adds the context only
they have (a planned budget change, a landing page launch), then sends it.

---

## When something goes wrong

Every run records its **health** in one place, whether or not it finished:

| State | Meaning |
|---|---|
| healthy | nothing went wrong |
| self-fixed | something failed and the pipeline recovered on its own (a retry worked, or the template draft stood in for Claude) |
| needs attention | a draft was made, but something needs a person (a platform kept failing, a token is about to expire, UTMs don't match) |
| failed | no draft; the run stopped (missing credentials, failed data checks) |

Each problem is an **incident** with the step, the source, what happened,
what the pipeline did about it, and **how to fix it**. You can find them in:

- **The GitHub Issues tab.** The scheduled workflow keeps one issue,
  *Weekly report needs attention* (label `report-health`), open while a run
  needs a person, comments on it after each bad run, and closes it after the
  next clean one.
- **Slack.** The draft-ready or failure message lists open incidents and their fixes.
- **The draft.** The data status block opens with the run health.
- **History.** There's an `incidents` table in Sheets or BigQuery (and
  `output/incidents.csv`), `output/run_health.json` for the latest run, and
  a `run_health` column in `report_log`.

Self-healing is deliberately limited to things a retry can fix. API calls are
retried three times with backoff (network errors, 5xx, 429). Config problems
(a missing secret, a wrong field name, a rejected token) aren't retried; they
go straight to "needs attention" with the fix.

## Quick start

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt

python -m reporter run --mock          # sample data, template summary
python -m pytest -q                    # tests
```

Output lands in `output/<week-start>/`. A sample run is committed in
[`examples/`](examples/) so you can see the result without running anything.

The sample data has three problems planted in the latest week, and the rules
engine finds all three:

- Meta **Prospecting - Lookalike 1%** spends 173% of its weekly budget
- Google Ads **Search - Non-Brand** CPA jumps 83% as CPCs rise
- LinkedIn **Lead Gen Forms - Ebook** conversion rate halves (flagged as
  provisional, because LinkedIn dates conversions by click and the week is
  only a few days old)

## UTM taxonomy audit

Bad tagging quietly breaks attribution: a LinkedIn ad tagged `utm_medium=social`
gets its pipeline counted as organic, a typo like `utm_campain` means the
campaign never shows up in the CRM, and a redirect that drops the query string
loses every tag at once. The audit follows each ad's link the whole way: the
tags on the ad, the landing page, the form, the pixel, and the Salesforce
Campaign waiting for the lead.

```bash
python -m reporter utm-audit --mock    # sample ads on all five platforms with common mistakes planted
python -m reporter utm-audit           # weekly: everything, live
python -m reporter utm-audit --daily   # new ads only, posted to Slack
```

1. **Pull every live and paused ad's URL**, with the tracking each platform adds:
   - **Google Ads**: final URLs plus the most specific final URL suffix (ad, ad
     group, campaign, account), and Performance Max asset groups.
   - **Meta**: creative links (single image, video, carousel, dynamic creative)
     plus the ad's URL parameters (`url_tags`).
   - **LinkedIn**: Text/Spotlight landing pages, and the link on the post behind
     Sponsored Content.
   - **DV360**: each creative's exit-event URLs, tied to campaigns through the
     line items that run them.
   - **Reddit**: each ad's click URL.
2. **Check the tags** against `utm_taxonomy` in `config/settings.yaml` (required
   parameters, the right source and medium per platform, case, spaces, typos,
   repeats, https, a medium that counts as paid, `utm_id`, and the naming
   convention position by position: `campaign_naming` and `content_naming`
   say which field sits in each position and which codes each may use),
   **and against the approved tracker**, the sheet links are built from
   (`utm_tracker`: a CSV or a Google Sheet tab). The tracker's values win,
   campaigns missing from it need review, ads pointing at a different page
   than approved are flagged, and approved campaigns with no live ads are listed.
   A fill-in Google Sheet template has pulldowns for every field (names on
   the Lists tab, each with its code) and builds:
   - `utm_campaign`: `funding_bu_sku_region_country_language_funnel_channel-platform_type_targeting_yyyy-mm_specifics_costcenter_initiative`
     (14 positions, `x` for a blank), used as the campaign name in the ad platform
   - `utm_content`: `contenttype_creativetype_nm:imagename-sz:size_segment_copy_device_region_funnel`
   - the tracking URL, with `sfcid` (Salesforce Campaign ID) and `sflsa` (Salesforce Campaign Name) when
     filled and the `#` fragment last, plus a length check (100 characters).
   Its `UTM tracker` tab uses the column names the audit reads; with no
   `campaign` column, the built `utm_campaign` is the campaign name.
3. **Check the landing page** in a headless browser (`page_checks`), opened
   once with test UTMs and a test `gclid`: the page loads, redirects keep the
   tags, the form's hidden UTM fields fill in (Marketo inline or Pardot in an
   iframe), and each platform's tag fires (Google tag, LinkedIn Insight Tag,
   Meta Pixel, DV360 Floodlight, Reddit Pixel). Nothing is submitted.
4. **Check the account setup**: Google Ads auto-tagging is on, and the Meta
   Pixel fired in the last day (`META_PIXEL_ID`).
5. **Check Salesforce** (`crm_campaigns`): every `utm_campaign` running has an
   active Campaign, so leads become Campaign Members; optionally, count recent
   Leads whose `utm_campaign` matches no Campaign.
6. **Sanitize, group and prioritize**: each URL gets a clean version to paste
   back; identical URLs are grouped by campaign, landing page or problem; each
   row carries an estimate of the weekly spend behind it, so the costliest
   fixes go first.

Each URL is **pass**, **fix ready** (the clean URL fixes everything; someone pastes it into the platform, nothing is changed in the ad accounts) or **needs
review** (a person decides: a broken page, a form, a missing Campaign).
Results go to `output/utm_audit/` and, with Sheets or BigQuery set, to
`utm_audit*` tabs. The Monday workflow runs the full audit after the report;
`.github/workflows/utm-watch.yml` runs `--daily` every weekday at 8 AM Pacific
and posts ads launched since the last scan that have problems to Slack, with
the clean URL. Both runs also write the **fix list** (every URL that needs a change,
costliest first, with the clean URL to paste) to the `UTM fixes` tab of the `UTM_FIXES_SHEET_ID` Google Sheet and link
it in the Slack message. The dashboard's **UTM audit** tab shows it all,
loads a run's `utm_audit.json`, and has a sanitizer for a single URL.

Every live scan also updates the **UTM repository**: one row per platform,
campaign and URL, with its UTM values, first and last seen dates and audit
result. URLs that stop running are marked Ended rather than removed, so you can
search everything you've run. It lives in the `UTM repository` tab of the same
sheet (the source of truth when configured) and in `state/utm_repository.csv`.
The dashboard's **UTM repository** tab searches and filters it.

Page checks need Playwright: `pip install playwright && python -m playwright install chromium`.

## Choosing a CRM

Salesforce is the default. HubSpot and a CSV export are built in too. Set `crm:` in
`config/settings.yaml`, or pick one per run with `--crm hubspot|salesforce|csv|mock`.
Each opportunity is attributed to a campaign by its UTMs: `utm_source` picks
the platform, the paid identifier (`utm_medium` by default) separates paid from
organic, and `utm_id` / `utm_campaign` pick the campaign.

| CRM | How it connects | Default fields (change under `crm_fields`) |
|---|---|---|
| HubSpot | Deals search API with a private app token | `createdate`, `amount`, deal properties `utm_source` / `utm_medium` / `utm_campaign` |
| Salesforce | REST API, SOQL over `Opportunity` by Primary Campaign Source (default), `CampaignInfluence`, or Opportunity UTM fields | `CreatedDate`, `Amount`, `Campaign.Name` as utm_campaign (or `RevenueShare` for influence; dotted paths like `Contact.UTM_Source__c` work too) |
| CSV export | Any CRM's export, one row per opportunity | columns `date`, `amount`, `utm_source`, `utm_medium`, `utm_campaign`, optional `utm_id` (see [`examples/crm_export_template.csv`](examples/crm_export_template.csv)) |

If the CRM you pick has no credentials yet, a local run uses sample pipeline
data and says so in the draft; a `--require-live` run stops instead.

## Going live

1. `cp .env.example .env` and fill in credentials for the sources you have.
   Locally, any source without credentials keeps using sample data, so you can
   switch platforms on one at a time.
2. In `config/settings.yaml`, set `crm`, `store` and `delivery`; rename the
   CRM fields under `crm_fields` to match your UTM fields; set
   `attribution.paid_identifier` to the UTM your team uses to mark paid links;
   and set `reporting` (time zone, currency, exchange rates) and `owners`.
3. Put each campaign's monthly budget in `config/budgets.yaml`, in the reporting currency.
4. `pip install -r requirements-live.txt`, then `python -m reporter run -v --require-live`.

| Flag | Effect |
|---|---|
| `--mock` | Sample data for every source |
| `--no-llm` | Skip Claude, use the template draft |
| `--local` | CSVs and draft files only (skip Sheets, BigQuery, Gmail) |
| `--require-live` | Fail (and alert) instead of using sample data; scheduled runs use this |
| `--crm hubspot\|salesforce\|csv\|mock` | Override the CRM for this run |
| `--store csv\|sheets\|bigquery` | Override the store for this run |
| `--week-ending YYYY-MM-DD` | Report on a specific week (a Sunday) |
| `--start YYYY-MM-DD --end YYYY-MM-DD` | Report on any date range |
| `--compare baseline\|previous_month\|previous_quarter\|custom` | Compare with the 6-week average (default), the last full month, the last full fiscal quarter (`fiscal_year_start_month`), or any range with `--compare-start YYYY-MM-DD --compare-end YYYY-MM-DD`. The rules compare rates (CPL, conversion rate, CTR), so a month or quarter is a fair yardstick for a week. `previous` and `last_year` still work |
| `--utm-source`, `--utm-medium`, `--utm-campaign` | Only pull these UTMs (comma-separated; campaign matches on "contains") |
| `--project "Name"` | Report on one project from `projects:` in settings.yaml (its utm_campaign codes, same as in Planning). Titles the draft with it and keeps its history apart |

The date range, comparison and UTM options are the same choices as the
dashboard's date picker and "UTMs to pull" panel.

### Credentials you'll need

- **Google Ads**: developer token, OAuth client, refresh token, customer ID (and the manager account ID if you go through an MCC).
  Publish the OAuth app (in "Testing" mode refresh tokens expire after 7 days).
- **LinkedIn**: app client ID and secret plus a refresh token (lasts a year) with `r_ads` and `r_ads_reporting`, and the ad account ID. Bump `LINKEDIN_API_VERSION` about once a year; LinkedIn retires versions after roughly 12 months.
- **Meta**: a system user token with `ads_read` (can be set to never expire), and the ad account ID. `META_PIXEL_ID` for the pixel check.
- **DV360**: the Google service account added as a user on the DV360 advertiser, and the advertiser ID.
- **Reddit**: a Reddit Ads developer app's client ID and secret, a refresh token, and the ad account ID.
- **HubSpot**: a private app token with `crm.objects.deals.read`. **Salesforce**: instance URL plus a connected app's client ID, secret and refresh token.
- **Slack**: an incoming webhook URL for alerts.
- **Google Sheets / BigQuery**: a service account JSON; share the sheet or dataset with its email.
- **Gmail**: an OAuth user token with the `gmail.compose` scope (drafts only).
- **Claude**: an Anthropic API key.

## Scheduling

`.github/workflows/weekly-report.yml` runs every Monday at **7 AM Pacific**.
GitHub's cron is UTC-only, so it is scheduled at both 14:00 and 15:00 UTC and
a first step lets through only the one that lands at 7 AM Pacific, whether or
not daylight saving is on. It can also be run by hand with a week, a custom
range, a comparison and UTM filters. Add the credentials as repository
secrets: either one secret named `REPORTING_ENV` holding the `.env` lines
(`NAME=value`, one per line, as in `.env.example`), or one secret per
variable. An individual secret that is set wins over its line in
`REPORTING_ENV`. `GOOGLE_SA_JSON` and `GMAIL_TOKEN_JSON` hold whole JSON files,
so they stay separate secrets. The run uses `--require-live`, uploads the CSVs and draft as a 90-day
build artifact, creates the Gmail draft if configured, and posts to Slack when
the draft is ready or when anything fails. Cron, Cloud Scheduler + Cloud Run,
or Airflow work just as well, because the whole job is a single command.

## Project layout

```
reporter/
  sources/          one connector per platform + CRM, plus sample data
  validate.py       data checks: reconciliation, gaps, duplicates, currency, time zones
  combine.py        report windows, joins ads and CRM, rolls up periods, pipeline trend
  rules.py          pacing and anomaly rules
  stores.py         Google Sheets, BigQuery, CSV, all keeping history
  summarize.py      Claude summary + template fallback
  verify.py         checks every number in the summary against the data
  deliver.py        Markdown/HTML draft and Gmail draft
  notify.py         Slack "draft ready" and failure alerts
  health.py         run health, incidents, retries with backoff
  github_issue.py   opens/closes the "needs attention" GitHub issue
  pipeline.py       one run, step by step
  utm_audit.py      UTM taxonomy audit: pull ad URLs, check vs rules + tracker, sanitize, group
  page_checks.py    landing page, redirect, form hidden-field and pixel checks (Playwright)
  crm_campaigns.py  every utm_campaign has an active Salesforce Campaign
config/
  settings.yaml     sources, thresholds, attribution, UTM taxonomy, model
  budgets.yaml      monthly budget per campaign
tests/              rules, joins, connectors (faked HTTP), checks, end-to-end mock run
```

## Design choices

- **Every source has a sample-data mode, but never by accident.** The pipeline
  runs end to end with no credentials for demos and CI; scheduled runs require
  live data and every draft says what each source was.
- **Bad data stops the run; it doesn't become a report.** Checks run before the
  summary, and a failure alerts in Slack with the reason.
- **Deterministic rules decide what matters; the LLM explains it.** The rules are
  auditable and tunable, and the LLM only sees a small, pre-computed payload,
  which keeps cost low and the output grounded.
- **A person stays in the loop.** The output is a draft, never a sent email.

## Dashboard

The Media Pulse reporting dashboard (sample data) lives in `docs/index.html` and is published with GitHub Pages:
https://kristinejoy0419.github.io/media-reporting/
