# ATS Hiring Signals & JD Tech-Stack Extractor

Extract live job postings, hiring velocity, salary ranges, buying intent signals, and **internal company tech stacks directly from Job Descriptions (JDs)** — via native ATS JSON/XML APIs with zero browser overhead.

Unlike fragile LinkedIn or Indeed scrapers that break frequently and require expensive residential proxies, this Actor discovers and queries companies' official Applicant Tracking Systems (**Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Recruitee, Personio**) directly by domain or board URL.

---

## Why Use This Actor?

* **Discover Internal Tech Stacks Invisible to Website Scanners:** Website scanners only see front-end pixels. Job descriptions reveal the internal stack: *Salesforce CPQ, Snowflake, dbt, Looker, HubSpot Ops, Shopify Plus, NetSuite, AWS/Kubernetes*, complete with exact text quotes as evidence.
* **Built for Clay, n8n, Make & RevOps Workflows:** Choose `per_company` mode to get 1 clean aggregated row per domain (`open_jobs_total`, `jobs_posted_last_14d`, `hiring_velocity_tier`, `detected_tech_stack`, `buying_intent_signals`), or `per_job` mode for individual job rows.
* **7 Major ATS Providers Supported Natively:** Greenhouse, Lever, Ashby, Workable, SmartRecruiters, Recruitee, and Personio.
* **Fast & Ultra-Low Cost:** Pure async HTTP/JSON (no headless Chromium). Runs smoothly on **256–512 MB RAM** at a fraction of the cost of browser-based scrapers.
* **Standby HTTP API Ready:** Enrich single domains in real time directly from Clay HTTP columns or n8n workflows.

---

## Supported ATS Platforms

| ATS Provider | Discovery Method | Compensation Data | Full JD Tech Extraction |
| :--- | :--- | :--- | :--- |
| **Greenhouse** | Direct API slug probe + `/careers` embed detection | Parsed from JD text | Yes |
| **Lever** | Direct API slug probe + `/careers` embed detection | Native + JD text | Yes |
| **Ashby** | Direct API slug probe + `/careers` embed detection | Native (`includeCompensation`) + JD text | Yes |
| **Workable** | Direct API slug probe + `/careers` embed detection | Parsed from JD text | Yes |
| **SmartRecruiters** | Direct API slug probe + `/careers` embed detection | Parsed from JD text | Yes |
| **Recruitee** | Direct API slug probe + `/careers` embed detection | Parsed from JD text | Yes |
| **Personio** | Direct XML feed probe + `/careers` embed detection | Parsed from JD text | Yes |

---

## Example Input

```json
{
  "domains": [
    "linear.app",
    "figma.com",
    "stripe.com",
    "webflow.com",
    "ramp.com"
  ],
  "outputMode": "per_company",
  "departmentFilter": [],
  "techKeywordsFilter": [],
  "postedWithinDays": 30,
  "maxJobsPerCompany": 150,
  "includeFullDescription": false,
  "maxConcurrency": 15
}
