# Weekly Paid Media Reporter

An automated weekly report for B2B paid media. Every Monday it pulls last week's
performance from **Google Ads, LinkedIn Ads and Meta Ads**, lines it up with
**pipeline from the CRM**, checks every campaign against its **budget pacing** and
its **usual performance range**, and has **Claude** write a plain-English draft:
what changed, the likely reasons, and what to do next. A person reviews the draft
and sends it.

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
        CRM[CRM<br/>HubSpot / Salesforce / CSV]
    end

    subgraph Combine["2. Combine"]
        J[Daily rows joined on<br/>platform + campaign<br/>UTM attribution for CRM]
        W[Roll up to weeks<br/>CTR, CPC, CVR, CPA,<br/>cost per opp, pipeline ROAS]
    end

    subgraph Store["3. Store"]
        S[(Google Sheets<br/>or BigQuery<br/>or CSV)]
    end

    subgraph Rules["4. Rules engine"]
        R[Budget pacing<br/>CPA spike<br/>Conversion rate drop<br/>CTR drop<br/>Pipeline drop]
    end

    subgraph LLM["5. Summarize"]
        C[Claude API<br/>what changed, likely reasons,<br/>next steps]
    end

    subgraph Review["6. Human review"]
        D[Gmail draft +<br/>HTML / Markdown file]
        H((You review,<br/>add context,<br/>send))
    end

    GA --> J
    LI --> J
    META --> J
    CRM --> J
    J --> W --> S
    W --> R --> C --> D --> H
```

### 1. Extract
Each source is a small connector with one job: return **one row per campaign per
day** in a shared format (`date, platform, campaign_id, campaign_name, spend,
impressions, clicks, conversions`). Because every connector speaks the same
format, adding a platform (TikTok, Reddit, Microsoft Ads) means writing one file.

| Source | API | What it pulls |
|---|---|---|
| Google Ads | Google Ads API via the official `google-ads` client, GAQL on the `campaign` resource | `cost_micros`, impressions, clicks, conversions by `segments.date` |
| LinkedIn | Marketing API `rest/adAnalytics`, `pivot=CAMPAIGN`, daily granularity | cost, impressions, clicks, website conversions + Lead Gen Form leads |
| Meta | Graph API `act_{id}/insights`, `level=campaign`, `time_increment=1` | spend, impressions, clicks, and the conversion `actions` you choose |
| CRM | HubSpot deals search API, Salesforce SOQL, or any CSV export | opportunities and pipeline amount, attributed by UTM source/campaign |

It always pulls the report week **plus the previous six weeks**, so every run
has its own baseline and doesn't depend on what an earlier run stored.

### 2. Combine
Ad rows and CRM rows are joined on date, platform and campaign name (matched
case-insensitively; CRM `utm_source` values are mapped to a platform in
`config/settings.yaml`). CRM pipeline that matches no live campaign is kept with
zero spend, so it never silently disappears. Daily rows roll up to Monday-Sunday
weeks with efficiency metrics: CTR, CPC, conversion rate, CPA, cost per
opportunity and pipeline ROAS.

### 3. Store
Four tables land side by side: `daily`, `weekly`, `scorecard` (the report week
next to each campaign's baseline and pacing) and `flags`. The store is pluggable:

- **Google Sheets** (default for teams): one tab per table, refreshed each run.
- **BigQuery**: `paid_media_*` tables; a re-run of the same week replaces it rather than double counting.
- **CSV**: local files under `output/<week>/`, used for demos and tests.

### 4. Rules engine
`reporter/rules.py` checks every campaign in the report week:

| Rule | Fires when |
|---|---|
| Overspend / underspend | Week spend is >110% or <75% of the week's share of the monthly budget (`config/budgets.yaml`) |
| CPA spike | CPA is up 30%+ **and** conversions came in well below what that spend usually buys |
| Conversion rate drop | Click-to-conversion rate is down 25%+ **and** the drop is statistically unusual |
| CTR drop | CTR is down 30%+ **and** statistically unusual |
| Pipeline drop | Attributed pipeline is down 40%+ **and** outside the usual weekly range |

The second condition is what keeps it useful. A campaign with 20 conversions a week
swings far more by chance than one with 500, so rate metrics use a volume-aware
test (binomial for conversion rate and CTR, Poisson for CPA) instead of a flat
percentage. Campaigns with too little volume to judge are skipped rather than
flagged on noise. Every threshold lives in `config/settings.yaml`, so the team can
tune sensitivity without touching code.

### 5. Summarize with Claude
The flagged rows, platform totals and baseline averages go to the Claude API as
compact JSON, with a system prompt that asks for a fixed set of sections:
**Headline, What changed, Likely reasons, Recommended next steps, Wins worth
noting, Needs your context**. Two guardrails matter here:

- **The LLM explains, it doesn't calculate.** Every number is computed by the
  pipeline; the prompt tells Claude to use only the figures provided.
- **Reasons are framed as hypotheses.** Claude can't see the ad accounts, so it
  suggests what to check ("likely auction pressure; check auction insights")
  rather than stating causes as fact.

With no `ANTHROPIC_API_KEY`, a rule-based template writes the same sections, so
the pipeline still produces a complete draft.

### 6. Human review
The draft is saved as Markdown and HTML (with a campaign scorecard table) and,
if Gmail is configured, as a **Gmail draft**. Nothing is ever sent automatically.
The reviewer adds the context only they have (a planned budget change, a
landing page launch), then sends it.

---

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
- LinkedIn **Lead Gen Forms - Ebook** conversion rate halves

## Choosing a CRM

Salesforce is the default. HubSpot and a CSV export are built in too. Set `crm:` in
`config/settings.yaml`, or pick one per run with `--crm hubspot|salesforce|csv|mock`.
Each opportunity is attributed to a campaign by its UTM source and campaign.

| CRM | How it connects | Default fields (change under `crm_fields`) |
|---|---|---|
| HubSpot | Deals search API with a private app token | `createdate`, `amount`, deal properties `utm_source` / `utm_campaign` |
| Salesforce | REST API, SOQL over `Opportunity` | `CreatedDate`, `Amount`, `UTM_Source__c` / `UTM_Campaign__c` (dotted paths like `Campaign.Name` work too) |
| CSV export | Any CRM's export, one row per opportunity | columns `date`, `amount`, `utm_source`, `utm_campaign` (see [`examples/crm_export_template.csv`](examples/crm_export_template.csv)) |

If the CRM you pick has no credentials yet, the run uses sample pipeline data and
says so, so the rest of the report still works.

## Going live

1. `cp .env.example .env` and fill in credentials for the sources you have.
   Any source without credentials keeps using sample data, so you can switch
   platforms on one at a time.
2. In `config/settings.yaml`, set `crm`, `store` and `delivery`, and rename the
   CRM fields under `crm_fields` to match your UTM fields.
3. Put each campaign's monthly budget in `config/budgets.yaml`.
4. `pip install -r requirements-live.txt`, then `python -m reporter run -v`.

| Flag | Effect |
|---|---|
| `--mock` | Sample data for every source |
| `--no-llm` | Skip Claude, use the template draft |
| `--local` | CSVs and draft files only (skip Sheets, BigQuery, Gmail) |
| `--crm hubspot\|salesforce\|csv\|mock` | Override the CRM for this run |
| `--week-ending YYYY-MM-DD` | Report on a specific week (a Sunday) |

### Credentials you'll need

- **Google Ads**: developer token, OAuth client, refresh token, customer ID (and the manager account ID if you go through an MCC).
- **LinkedIn**: an access token with `r_ads` and `r_ads_reporting`, and the ad account ID.
- **Meta**: a system user token with `ads_read`, and the ad account ID.
- **HubSpot**: a private app token with `crm.objects.deals.read`. **Salesforce**: instance URL and an OAuth access token.
- **Google Sheets / BigQuery**: a service account JSON; share the sheet or dataset with its email.
- **Gmail**: an OAuth user token with the `gmail.compose` scope (drafts only).
- **Claude**: an Anthropic API key.

## Scheduling

`.github/workflows/weekly-report.yml` runs every Monday at 13:00 UTC and can be
run by hand for any week. Add the credentials as repository secrets; the run
uploads the CSVs and draft as a build artifact and creates the Gmail draft if
configured. Cron, Cloud Scheduler + Cloud Run, or Airflow work just as well,
because the whole job is a single command.

## Project layout

```
reporter/
  sources/          one connector per platform + CRM, plus sample data
  combine.py        joins ads and CRM, rolls up to weeks, computes ratios
  rules.py          pacing and anomaly rules
  stores.py         Google Sheets, BigQuery, CSV
  summarize.py      Claude summary + template fallback
  deliver.py        Markdown/HTML draft and Gmail draft
  pipeline.py       the weekly run, step by step
config/
  settings.yaml     sources, thresholds, attribution, model
  budgets.yaml      monthly budget per campaign
tests/              rules, joins, connectors (faked HTTP), end-to-end mock run
```

## Design choices

- **Every source has a sample-data mode.** The pipeline runs end to end with no
  credentials, which makes it easy to demo, test in CI, and switch on one
  platform at a time.
- **One failing API doesn't sink the report.** Errors are caught per source and
  listed at the bottom of the draft as data gaps.
- **Deterministic rules decide what matters; the LLM explains it.** The rules are
  auditable and tunable, and the LLM only sees a small, pre-computed payload,
  which keeps cost low and the output grounded.
- **A person stays in the loop.** The output is a draft, never a sent email.
