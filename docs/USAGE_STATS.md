# Usage statistics

The public site records **pseudonymous** usage so the viewer can be
improved based on real use: how many people load schemas, from where, which
schemas, how big they are and how long they take to parse. **Schema files are
never stored**. The application neither stores nor logs the raw client IP; Cloud Run's request logs do (30 days,
`_Default` log bucket). The public statement is `backend/app/content/pages/privacy.md`: change it together with
what is collected.

One narrow exception exists so the sample-XML generator can be fixed: when a
generated sample document fails its own schema check, the generated document
(synthetic data we produced) and a few XSD lines around the declarations the
errors point at are recorded in `sample_issue` — see
[Sample diagnostics](#sample-diagnostics).

The feature is **off by default** — it only activates when `USAGE_DB_URL` is
set. Self-hosted installs without it record nothing.

## What is collected

One row per event in table `usage_event` (DDL: `backend/sql/usage_stats.sql`):

| Column | Meaning |
|---|---|
| `event_type` | `page_view` (SPA shell or content page served), `schema_load`, `validate`, `export`, `share` (the Share button copied a link: `source` = `url`, `fundsxml`, `iso20022`, or `local` for an upload or pasted text, whose link only works for someone with the file), `feature` (a browser-only feature was used, pinged via `POST /api/usage/feature?name=`: `source` = `diagram_png`, `diagram_svg`, `search_open`, `app_open`, `example_load`, `fundsxml_latest`, `feedback_open`, `handoff_validate`, `handoff_sample`, `handoff_document`; `search_open` at most once per page load; unknown names get a 400 and no row). `app_open` (since 2026-11-24) is pinged once per page load when the SPA starts (not on `/embed`): the funnel's denominator, because `page_view` counts the served shell, which link previews and crawlers that run no JS fetch too. `example_load` is a click on an example schema under the start page's upload box (a `schema_load` with `source=iso20022` follows), `fundsxml_latest` the "Load FundsXML … (latest)" button above the release table. `feedback_open` (since 2026-11-24): the feedback dialog opened, sent or not — from the header, About, a load error, the sample dialog ("Sample not what you expected?") or a failed validation ("Result looks wrong?"); the last two send their `topic` (e.g. `sample XML for Order`) as the feedback's `error_detail` when no error is attached. `handoff_*` (since 2026-11-24): a hand-off to the XML Viewer, which validates there and leaves no `validate` row here — `handoff_validate` the header's "Validate XML ↗" (schema only), `handoff_sample` the sample dialog (sample and schema), `handoff_document` an XML document uploaded here by mistake. Before that date only the `export`/`bundle` row of the first two hinted at a hand-off, and could not tell them apart. Counting people who validate: in-app `validate` (not `source='sample'`) plus `handoff_validate`; `schema_load` with `source=iso20022` and `schema_name` = message id is a load from the ISO 20022 tab |
| `visitor_hash` | `sha256(daily_salt ‖ ip ‖ user-agent)[:32]`; salt = `HMAC(USAGE_HASH_SECRET, date)` ⇒ same visitor within a day, unlinkable across days, not reversible |
| `country_code` | ISO-3166-1 alpha-2 derived server-side via MaxMind GeoLite2; NULL if unknown |
| `user_agent`, `device` | UA string (≤255) and a cheap classification `desktop`/`mobile`/`bot`/`unknown` |
| `referrer` | `scheme://host/path` of the `Referer` header, query dropped |
| `utm_source`, `utm_medium`, `utm_campaign` | page_view only — the request's `utm_*` parameters, lower-cased, kept only as slugs of ≤64 `[a-z0-9._-]`. The sister sites link here with `utm_source=<site>&utm_medium=sister`; the badge and embeds use `utm_source=badge` / `embed` |
| `is_reload` | `true` when the browser re-submitted the schema on its own after a `schema not found or expired` 404 (cache TTL or another Cloud Run instance; header `X-Schema-Reload: 1`, `lib/schemaSession.ts`). Such a `schema_load` is no user action — leave it out when counting loads |
| `path` | page_view only — SPA path (`/`, `/paste`, `/url`, `/fundsxml`, `/api-docs`, `/embed` with `source=embed`) or content page (`backend/app/content/pages/**`, e.g. `/fundsxml/4.2.11`); unknown paths get a 404 and are not recorded. `/go/xml-viewer`, `/go/odata-viewer` are clicks to the sister sites. `/go/freexmltoolkit/docs` or `/go/freexmltoolkit/releases` with `source=freexmltoolkit` and `status_code=302` is an outbound click on a FreeXmlToolkit link (Learn more / Download); `/go/sponsor` with `source=sponsor` is a click on the GitHub Sponsors link (both counted redirects, see `app/api/go.py`) |
| `source` | `upload`/`text`/`url`/`release` (loads, validations); `html`/`formatted`/`sample` (exports — `sample` is a generated sample XML instance; `input_bytes` then holds the size of the generated document). A `validate` event with `source='sample'` is the automatic schema check the sample dialog runs on a generated document — only document roots are checked, so such an event marks the preceding sample export (same visitor, same `input_bytes`) as a whole-document sample; its `status` (`ok`/`invalid`/`rejected`) tells whether the generated XML was schema-valid |
| `schema_name` | upload/text: file **basename**; url: URL without query string; release: `tag/file`; sample export and `validate` (incl. its rejections): main file of the loaded schema (basename, or URL without query) — never the XML document's name or URL; NULL on `validate` rows recorded before 2026-10-21 |
| `target_namespace` | of the main schema |
| `input_bytes`, `file_count`, `element_count`, `type_count`, `diagnostic_count` | sizes and counts |
| `error_count` | validate: number of validation errors |
| `duration_ms`, `status`, `status_code`, `error_detail` | timing and outcome (`ok`/`invalid`/`parse_error`/`rejected`/`aborted`); `error_detail` is the exception message, ≤255 chars. `aborted` (`status_code` 499, `schema_load` only, since 2026-11-24): the client disconnected before the parse began, so it was skipped — crawlers that open a FundsXML deep link and move on. Before that date such parses ran on with Cloud Run's throttled CPU, and their `duration_ms` (minutes; 348 s / 533 s on 17.11.) measures the throttling, not the parser |
| `app_version`, `received_at` | release (package version plus Cloud Run revision, e.g. `0.2.0+xsdviewer-00046-abc`; the bare version off Cloud Run), server timestamp |

### Feedback

`POST /api/feedback` (💬 button in the app) writes one row per message to table
`feedback` (same DDL file): `message` (≤ 4000 chars), optional `email` (only
if the user typed one), `page`, `schema_name`, `error_detail` (the error the
user was looking at, prefilled by the UI), plus the same `visitor_hash`,
`country_code`, `user_agent`, `device`, `app_version` as above. The insert is
synchronous (the user gets a real success/failure) and rate-limited to
5/minute per IP; a hidden honeypot field drops naive bots. Without
`USAGE_DB_URL` the endpoint answers 503.

**Never collected:** whole schema files, XML you validate, raw IP, cookies,
anything from the browser beyond the standard request headers. There is no
client-side tracking script (the CSP forbids one anyway).

### Sample diagnostics

The sample-XML generator is best-effort: it walks a content model and fills in
placeholders. When the result does not validate we need to know whether *we*
gave up somewhere (a bug worth fixing) or the schema never offered what the
generator needed (nothing to fix). Table `sample_issue` answers that.

A row is written only when the generated sample failed its schema check or the
generator had to fudge its way to a valid one — never for an ordinary sample.
It holds:

| column | what |
| --- | --- |
| `kind` | `invalid`, `not_well_formed`, `degraded`, `abstract_root`, `setup_error` (the schema does not compile — XSD 1.1, which libxml2 cannot do, or a missing part the sample never reached; a sample that itself hit references the loaded files do not define is never checked: the `X-Sample-Missing` header tells the dialog to name them instead, so nothing is recorded), `generator_error` |
| `report` | the generator's own account of every spot it fudged, each classified `generator_limit` (our bug) or `schema_incomplete` (the schema's gap) |
| `errors` | the validator's errors, in full; for `setup_error` the compiler's message (one entry, `kind: schema-setup`, file paths relative to the schema) |
| `diagnostics` | what our parser complained about while reading the schema |
| `sample_xml` | the generated document — synthetic data, capped at 1 MB |
| `xsd_excerpts` | ±8 XSD lines around each declaration an error points at, capped at 16 kB — never whole files |
| `element_id`, `include_optional`, `repeat_count`, `max_depth`, `generation_ms` | how the sample was produced |
| `fingerprint`, `occurrences`, `first_seen_at`, `last_seen_at` | dedup: one row per defect per release, with a hit counter; a `setup_error` is one row per schema and compiler message, whatever root or options reached it |

The `fingerprint` covers the release (`app_version`: package version plus
Cloud Run revision), so a defect that gets fixed stops counting up and a
regression starts a fresh row. A repeat that the same instance already wrote
goes out again without its payload (no document, errors or excerpts): the
upsert only needs the fingerprint to bump `occurrences`. The generator report reaches
the recording endpoint via the `X-Sample-Report` response header, which the
browser hands back with the validation request; it is treated as untrusted
input and rebuilt field by field (`app/usage/sample_issue.py`).

An **invalid sample with an empty report** is the most interesting row there
is: the generator believed it emitted faithful content and was wrong.

## Architecture

```
request → request_logging middleware binds RequestUsage(ip, ua, referrer)
        → router calls emit("schema_load", …)      (app/usage/context.py)
        → UsageRecorder queue (in-memory, 1000)     (app/usage/recorder.py)
        → background task: batched INSERT via psycopg, 3 attempts, then drop
```

- `emit()` never raises and is a no-op when no tracker is installed.
- Writes happen in a background task, but on Cloud Run the CPU is throttled
  once the response is sent and the task starves. The middleware therefore
  waits (bounded by `USAGE_DRAIN_SECONDS`, default 2 s) for pending writes
  **before** returning a response that emitted events — only those requests
  pay the ~50–150 ms round-trip to Helsinki; `/api/health`, assets and
  cache hits are unaffected. On SIGTERM the lifespan `stop()` flushes for ≤5 s.
- GeoLite2-Country is **not** in the image (MaxMind EULA). At startup the
  app uses `GEOIP_DB_PATH` if it exists, else downloads it in a background
  thread when `MAXMIND_LICENSE_KEY` is set, else leaves `country_code` NULL.
  Cloud Run's `/tmp` is in-memory, so each new instance downloads once (~6 MB).
  Attribution: *This product includes GeoLite2 data created by MaxMind,
  available from <https://www.maxmind.com>.*

## Configuration

| Env | Meaning |
|---|---|
| `USAGE_DB_URL` | libpq URL **without password**, e.g. `postgresql://xsdviewer@62.238.116.11:5432/xsdviewer_stats?sslmode=require`. Empty ⇒ feature off. |
| `USAGE_DB_PASSWORD` | DB password (Secret Manager on Cloud Run) |
| `USAGE_HASH_SECRET` | random secret for the daily salt; empty ⇒ warning, date-only salt |
| `MAXMIND_LICENSE_KEY` | free GeoLite2 key; empty ⇒ no country |
| `GEOIP_DB_PATH` | default `/tmp/geoip/GeoLite2-Country.mmdb`; the image sets `/app/geoip/GeoLite2-Country.mmdb`, which `scripts/deploy.sh` fills before each deploy (a per-instance runtime download hit MaxMind's daily limit with HTTP 429) |
| `USAGE_DRAIN_SECONDS` | default `2` — upper bound the middleware waits for pending writes on requests that emitted events |

## Production database

Shared **PostgreSQL 18** on the Hetzner VPS `tanzapp-prod` (62.238.116.11):

- DB `xsdviewer_stats`, role `xsdviewer` (owner). Password in
  `/home/deploy/xsdviewer-db-password.txt` on the server and in Secret Manager
  `xsdviewer-usage-db-password` (project `xsd-viewer-495407`).
- Cloud Run has no fixed egress IP ⇒ `pg_hba.conf` allows only
  `hostssl xsdviewer_stats xsdviewer 0.0.0.0/0 scram-sha-256` (TLS, this
  DB/role only). ufw already opens 5432/tcp; fail2ban jail `postgresql` bans
  after 5 failed logins / 10 min.
- Backups: Hetzner VM snapshots (daily, 7 rolling).

### One-time setup (already done for prod; repeat for a new environment)

```bash
# on the VPS
sudo -u postgres psql -c "CREATE ROLE xsdviewer LOGIN PASSWORD '…';" \
                      -c "CREATE DATABASE xsdviewer_stats OWNER xsdviewer;"
echo "hostssl xsdviewer_stats xsdviewer 0.0.0.0/0 scram-sha-256" | sudo tee -a /etc/postgresql/18/main/pg_hba.conf
echo "hostssl xsdviewer_stats xsdviewer ::/0      scram-sha-256" | sudo tee -a /etc/postgresql/18/main/pg_hba.conf
sudo systemctl reload postgresql
psql "postgresql://xsdviewer:…@127.0.0.1/xsdviewer_stats" -f backend/sql/usage_stats.sql

# GCP secrets + deploy
gcloud secrets create xsdviewer-usage-db-password --data-file=- --project xsd-viewer-495407
gcloud secrets create xsdviewer-usage-hash-secret --data-file=- --project xsd-viewer-495407
gcloud secrets create xsdviewer-maxmind-license-key --data-file=- --project xsd-viewer-495407
gcloud run deploy xsdviewer --source . --region europe-west1 --project xsd-viewer-495407 \
  --update-env-vars 'USAGE_DB_URL=postgresql://xsdviewer@62.238.116.11:5432/xsdviewer_stats?sslmode=require' \
  --update-secrets 'USAGE_DB_PASSWORD=xsdviewer-usage-db-password:latest,USAGE_HASH_SECRET=xsdviewer-usage-hash-secret:latest,MAXMIND_LICENSE_KEY=xsdviewer-maxmind-license-key:latest'
```

The Cloud Run service account needs `roles/secretmanager.secretAccessor` on
the secrets.

## Analysis

Quick overview: `python3 tools/usage_report.py [--days 30]` (read-only; password
from `$USAGE_DB_PASSWORD` or Secret Manager via gcloud).

Sample generator audit: `sample_issue` only sees the samples people happened to
generate. `tools/sample_audit.py` replays the generator over every schema loaded
by URL — a sample for every global element, with and without optional content,
each validated against its schema — and writes `results/*.jsonl`, the invalid
samples and a `summary.json` of error clusters and report reasons:

```bash
# URL list (read-only)
psql … -At -c "SELECT DISTINCT schema_name FROM usage_event
               WHERE event_type='schema_load' AND source='url' AND status='ok'" > urls.txt
python3 tools/sample_audit.py --urls urls.txt --out audit/before --cache-dir audit/cache
# … fix the generator …
python3 tools/sample_audit.py --urls urls.txt --out audit/after --cache-dir audit/cache-after
python3 tools/sample_audit.py --compare audit/before audit/after   # exit 1 on regressions
```

Add `--second-validator` to check every sample with the `xmlschema` package as
well (dev extra, `pip install -e "backend[dev]"`). libxml2 cannot compile XSD
1.1 and does not check that an IDREF points at an ID; `xmlschema` does both.
Each record then carries `second` (`valid`/`invalid`/`error`) and
`second_errors`, and `summary.json` lists under `second_validator` the samples
only the second validator rejects. The primary `status` — and with it
`--compare` — is unaffected.

Keep the output and cache outside the repo — they hold the publishers' schemas.
A parser change needs a fresh `--cache-dir`: the cache stores parsed models.

Connect directly:
`psql "postgresql://xsdviewer:…@62.238.116.11:5432/xsdviewer_stats?sslmode=require"`
(or from the VPS via `127.0.0.1`). Useful queries:

```sql
-- Loads and visitors per day (bots excluded from visitors)
SELECT received_at::date d,
       count(*) FILTER (WHERE event_type='page_view') views,
       count(DISTINCT visitor_hash) FILTER (WHERE device<>'bot') visitors,
       count(*) FILTER (WHERE event_type='schema_load') loads
FROM usage_event GROUP BY 1 ORDER BY 1 DESC;

-- Input type & outcome
SELECT source, status, count(*), round(avg(duration_ms)) avg_ms, round(avg(input_bytes)/1024) avg_kb
FROM usage_event WHERE event_type='schema_load' GROUP BY 1,2 ORDER BY 1,3 DESC;

-- Error rate per source
SELECT source, count(*) FILTER (WHERE status<>'ok')*100.0/count(*) pct_failed
FROM usage_event WHERE event_type='schema_load' GROUP BY 1;

-- p50 / p95 parse duration
SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY duration_ms) p50,
       percentile_cont(0.95) WITHIN GROUP (ORDER BY duration_ms) p95
FROM usage_event WHERE event_type='schema_load' AND status='ok';

-- Which schemas / namespaces
SELECT schema_name, count(*) FROM usage_event WHERE event_type='schema_load' GROUP BY 1 ORDER BY 2 DESC LIMIT 25;
SELECT target_namespace, count(*) FROM usage_event WHERE event_type='schema_load' GROUP BY 1 ORDER BY 2 DESC LIMIT 25;

-- Countries, referrers, devices
SELECT country_code, count(DISTINCT visitor_hash) FROM usage_event WHERE device<>'bot' GROUP BY 1 ORDER BY 2 DESC;
SELECT referrer, count(*) FROM usage_event WHERE event_type='page_view' GROUP BY 1 ORDER BY 2 DESC LIMIT 25;
SELECT device, count(*) FROM usage_event GROUP BY 1;

-- Feedback
SELECT received_at::timestamp(0), left(message, 120), email, page, error_detail
FROM feedback ORDER BY received_at DESC LIMIT 20;

-- Sample-generator defects worth fixing first, most-hit first
SELECT occurrences, kind, schema_name, element_qname, error_count,
       report -> 'counts' AS degradations
FROM sample_issue
WHERE kind IN ('invalid', 'not_well_formed', 'generator_error')
ORDER BY occurrences DESC LIMIT 20;

-- Ours or theirs? Split the degradations by category
SELECT e ->> 'category' AS category, e ->> 'reason' AS reason, sum(occurrences)
FROM sample_issue, jsonb_array_elements(report -> 'entries') AS e
GROUP BY 1, 2 ORDER BY 3 DESC;

-- Browser-only features (diagram export, search palette, …)
SELECT source, count(*), count(DISTINCT visitor_hash) FROM usage_event WHERE event_type='feature' AND device<>'bot' GROUP BY 1 ORDER BY 2 DESC;

-- Size watch
SELECT pg_size_pretty(pg_total_relation_size('usage_event')), count(*) FROM usage_event;
SELECT pg_size_pretty(pg_total_relation_size('sample_issue')), count(*) FROM sample_issue;
```

Housekeeping (`usage_event` rows are small; a year is a few MB at current
traffic). `sample_issue` rows are larger but deduplicated, so the table grows
with the number of distinct defects rather than with traffic:

```sql
DELETE FROM usage_event WHERE received_at < now() - interval '24 months';
VACUUM (ANALYZE) usage_event;

-- Fixed defects: nothing seen since the release that fixed them
DELETE FROM sample_issue WHERE last_seen_at < now() - interval '12 months';
VACUUM (ANALYZE) sample_issue;
```

## Privacy

No personal data is persisted: the IP is hashed with a daily rotating salt and
discarded, the user agent is a standard browser string, and schema names are
whatever the user typed or the URL they pasted (never file content). The one
place content is kept is `sample_issue`, and only for a sample that came out
wrong: the generated document, which is synthetic, plus short XSD excerpts
around the declarations the errors point at — never whole schema files. The
README states this and links here.
