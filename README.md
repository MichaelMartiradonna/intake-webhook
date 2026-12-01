# Client Intake Webhook Validation (n8n + Postman)

A self-hosted **n8n** workflow in Docker that accepts JSON client intake submissions over HTTP (`POST /webhook/intake`), checks every required field and format rule without silently altering values, logs both accepted and rejected submissions to CSV audit files, and returns a structured JSON pass/reject response.

Includes a 12-request **Postman** collection (24 assertions) runnable from the Postman app or CLI (`newman`), plus spreadsheet formula-injection protection on both CSV audit logs. All sample payloads use fictional data.

## Workflow Overview

![Client Intake Webhook Validation workflow in n8n](docs/workflow-canvas.png)

```mermaid
flowchart LR
    A["Intake Webhook<br/>POST /webhook/intake"] --> B["Validate Intake Payload<br/>Check all rules, collect every error"]
    B --> C{"Is Submission Valid?"}
    C -- Yes --> D["Log Accepted to CSV<br/>accepted_intakes.csv"]
    D --> E["Respond 201 Accepted<br/>JSON + submission_id"]
    C -- No --> F["Log Rejected to CSV<br/>rejected_intakes.csv"]
    F --> G["Respond 400 Rejected<br/>JSON + full error list"]
```

Design principle: **fail closed and report every issue at once.** Rather than stopping on the first bad field or silently guessing what a user meant, the validator checks the entire payload and returns every rule violation in a single `400 Bad Request` response while preserving an audit log of rejected attempts.

## CSV Formula-Injection Protection

Both CSV writers (`Log Accepted to CSV` and `Log Rejected to CSV`) guard against spreadsheet formula injection (DDE / OWASP CSV Injection):

- Any cell beginning with `=`, `+`, `-`, `@`, tab (`\t`), carriage return (`\r`), or leading whitespace followed by `=`, `+`, `-`, or `@` is prefixed with a leading single quote (`'`) before RFC-4180 CSV quoting.
- The JSON HTTP response echoes submitted `record` values unchanged and reports which CSV columns were neutralized in `csv_guard` (`{ "protected": true, "prefixed_columns": [...] }`).
- `scripts/verify_csv_logs.js` parses both CSV logs on disk after a Newman run and confirms zero unguarded formula-trigger cells exist.

## Validation Rules

| Field | Required | Rule ID(s) | Requirement |
|---|---|---|---|
| Request body | Yes | `P001` | Must be a JSON object |
| `full_name` | Yes | `R001` | Non-empty string after trimming whitespace |
| `email` | Yes | `R001`, `F001` | Non-empty valid email format (`name@domain.tld`) |
| `phone` | Yes | `R001`, `F002` | Valid 10-digit US phone number (optional leading `+1` and standard punctuation) |
| `service_type` | Yes | `R001`, `E001` | Exact match: `physical_therapy`, `chiropractic`, `personal_training`, or `movement_assessment` |
| `preferred_date` | Yes | `R001`, `D001`, `D002` | Real calendar date in `YYYY-MM-DD` format (catches dates like `2026-02-30`), not before today |
| `referral_source` | No | `E002` | If supplied, exact match: `google`, `referral`, `instagram`, `walk_in`, or `other` |
| `notes` | No | `F003`, `L001` | If supplied, must be text of 500 characters or fewer |

## Quick Start (Docker + Newman)

Prerequisites: Docker Desktop and Node.js (for running the Postman collection via `newman`, or open the collection directly in the Postman desktop app).

From the repository folder (PowerShell):

```powershell
# 1. Start self-hosted n8n on http://localhost:5678
docker compose up -d

# 2. Import and activate the workflow, then restart to register /webhook/intake
docker compose exec -T n8n n8n import:workflow --input=/workflow/intake-validation-workflow.json
docker compose exec -T n8n n8n update:workflow --id=intakeValidationWorkflow01 --active=true
docker compose restart n8n

# 3. Run the 12-request Postman test suite against the live webhook and verify CSV log safety
npx --yes newman run postman/intake-webhook.postman_collection.json -e postman/local.postman_environment.json
node scripts/verify_csv_logs.js
```

To test manually with a sample file:

```powershell
curl.exe -s -X POST http://localhost:5678/webhook/intake -H "Content-Type: application/json" --data-binary "@samples/valid-intake.json"
curl.exe -s -X POST http://localhost:5678/webhook/intake -H "Content-Type: application/json" --data-binary "@samples/invalid-intake.json"
```

Generated CSV logs are written locally to `logs/accepted_intakes.csv` and `logs/rejected_intakes.csv` (both git-ignored). Stop the container when finished with `docker compose down`.

## Example Responses

**Accepted (`201 Created`):**

```json
{
  "status": "accepted",
  "submission_id": "INT-20261124-f8dab602",
  "received_at": "2026-11-24T19:46:44.413Z",
  "logged_to": "accepted_intakes.csv",
  "record": {
    "full_name": "Jordan Example",
    "email": "jordan.example@example.com",
    "phone": "312-555-0142",
    "service_type": "physical_therapy",
    "preferred_date": "2026-12-15",
    "referral_source": "google",
    "notes": "Right knee stiffness after running"
  },
  "errors": []
}
```

**Rejected (`400 Bad Request`):**

```json
{
  "status": "rejected",
  "submission_id": "INT-20261124-5d4e2703",
  "received_at": "2026-11-24T19:46:46.516Z",
  "error_count": 6,
  "errors": [
    { "field": "full_name", "rule": "R001", "why": "full_name is required and must be a non-empty string." },
    { "field": "email", "rule": "F001", "why": "email must be a valid email address (example@domain.com)." },
    { "field": "phone", "rule": "F002", "why": "phone must be a valid 10-digit US phone number (optional leading +1)." },
    { "field": "service_type", "rule": "E001", "why": "service_type must be one of: physical_therapy, chiropractic, personal_training, movement_assessment." },
    { "field": "preferred_date", "rule": "D001", "why": "preferred_date must be a real calendar date in YYYY-MM-DD format." },
    { "field": "referral_source", "rule": "E002", "why": "referral_source must be one of: google, referral, instagram, walk_in, other." }
  ]
}
```

## Verified Test Run

Running the Postman collection via Newman against the live local Docker container. A collection pre-request script sets each valid `preferred_date` to 30 days after the run date, so the suite does not expire.

- **Requests:** 12 executed, 0 failed
- **Test scripts:** 12 executed, 0 failed
- **Assertions:** 24 executed, 0 failed
- **CSV logs written & verified:** 5 rows in `logs/accepted_intakes.csv`, 7 rows in `logs/rejected_intakes.csv` (`0` unguarded formula-trigger cells)

| # | Test case | Expected HTTP | Rules verified |
|---|---|---|---|
| 01 | Valid intake (full payload) | `201` | Accepted, `submission_id` format, fields echoed intact |
| 02 | Valid intake (optional fields omitted) | `201` | Accepted with empty optional columns |
| 03 | Valid intake (formatted US phone with `+1`) | `201` | Accepted without stripping or rejecting valid formatting |
| 04 | Missing and whitespace-only required fields | `400` | `R001` on `full_name`, `email`, `phone` |
| 05 | Invalid email and short phone | `400` | `F001` on `email`, `F002` on `phone` |
| 06 | Miscased `service_type` and unknown `referral_source` | `400` | `E001`, `E002` |
| 07 | Impossible calendar date (`2026-02-30`) | `400` | `D001` |
| 08 | Preferred date in the past (`2020-01-15`) | `400` | `D002` |
| 09 | Multiple errors in one submission | `400` | All 6 violations returned together (`R001`, `F001`, `F002`, `E001`, `D001`, `E002`) |
| 10 | Formula-leading accepted fields (`=`, `+`, `@`) | `201` | JSON echoed intact; `full_name`, `phone`, `notes` prefixed with `'` in `accepted_intakes.csv` |
| 11 | Formula-leading accepted fields (`-`) | `201` | JSON echoed intact; `full_name` and `notes` prefixed with `'` in `accepted_intakes.csv` |
| 12 | Formula-leading rejected email (`=CMD`) | `400` | `F001` returned; `email` prefixed with `'` in `rejected_intakes.csv` |

## Zero-to-Live Customer Onboarding Pipeline (`POST /webhook/onboarding`)

In addition to single-record JSON intake validation (`/webhook/intake`), this repository includes an end-to-end **Zero-to-Live Onboarding Pipeline** joining a browser intake form, self-hosted n8n, real **Cutover** (`validate.py`) validation, HubSpot CRM v3 API batch upsert (`destinations/hubspot/push_hubspot.py`), and Zendesk / local JSON fallback ticketing:

```mermaid
flowchart LR
    F["Intake Form<br/>pipeline/intake-form.html"] --> W["n8n Webhook<br/>POST /webhook/onboarding"]
    W --> E["Validate Envelope<br/>(customer + CSV)"]
    E -- Invalid --> R400["Respond 400 Bad Request"]
    E -- Valid --> C["Cutover Pipeline Runner<br/>Real Cutover validate.py"]
    C -- "exit 0 (PASS)" --> H["HubSpot CRM v3 Upsert<br/>(live or --dry-run)<br/>+ Confirmation Email File"]
    H --> R201["Log CSV + Respond 201"]
    C -- "exit 1 (REJECT)" --> Z["Zendesk Ticket API<br/>(or Local JSON Fallback)<br/>+ Fix-Request Email File"]
    Z --> R422["Log CSV + Respond 422"]
```

- **Fail-closed:** A rejected CSV (`exit 1`) never touches HubSpot. Every blocking fault is written into a Zendesk ticket (live when `ZENDESK_SUBDOMAIN`, `ZENDESK_EMAIL`, and `ZENDESK_API_TOKEN` are exported, or an offline JSON ticket under `runs/<run_id>/zendesk_fallback/` so the repo stays runnable after a Zendesk trial expires) plus a local `fix_request_email.md` file (no SMTP server).
- **Verified pass:** A clean CSV (`exit 0`) passes its `.sha256` sidecar into Cutover's HubSpot API destination (`live` with `HUBSPOT_ACCESS_TOKEN` or `--dry-run` offline) and writes `onboarding_complete_email.md`. When Cutover's `--report-html` flag is present, the generated HTML readiness scorecard is attached automatically.

### Running the Onboarding Pipeline Locally

Prerequisites: a local clone of [Cutover](https://github.com/MichaelMartiradonna/cutover) with `PyYAML` installed (`CUTOVER_DIR` points to that folder; `CUTOVER_PYTHON` optionally points to its virtualenv Python).

```powershell
# 1. Export a local shared token (required if binding non-loopback for Docker n8n)
$env:ONBOARDING_RUNNER_TOKEN = "local-dev-runner-token"
$env:CUTOVER_DIR = "C:\path\to\cutover"

# 2. Import and activate the onboarding workflow in Docker n8n
docker compose up -d
docker compose exec -T n8n n8n import:workflow --input=/workflow/onboarding-pipeline-workflow.json
docker compose exec -T n8n n8n update:workflow --id=onboardingPipelineWorkflow02 --active=true
docker compose restart n8n

# 3. Start the Cutover bridge + browser intake form (defaults to 127.0.0.1 loopback;
#    pass --host 0.0.0.0 ONLY with ONBOARDING_RUNNER_TOKEN set so Docker n8n can reach it)
python pipeline/onboarding_runner.py --serve --host 0.0.0.0 --port 8787

# 4. Run the Python unit tests and live Newman onboarding suite
python -m unittest discover -s pipeline -p "test_*.py" -v
npx --yes newman run postman/onboarding-pipeline.postman_collection.json -e postman/local.postman_environment.json
```

**Verified Onboarding Pipeline Test Run:**
- **Python end-to-end tests (`pipeline/test_onboarding_runner.py`):** 5/5 passed against real Cutover `validate.py` (`200` clean rows → `exit 0`; messy file → `12` faults / `exit 1`; live Zendesk mock + local JSON fallback; `X-Runner-Token` auth enforcement; refusal to bind non-loopback without token).
- **Newman onboarding collection:** 3/3 requests, 7/7 assertions passed (`0` failed) against live Docker n8n → `onboarding_runner.py` → Cutover.

## Project Layout

```text
intake-webhook/
├── docker-compose.yml                         # Self-hosted n8n bound to 127.0.0.1:5678
├── .env.example                               # Optional config template (no secrets)
├── workflow/
│   ├── intake-validation-workflow.json        # Exported 7-node single-record intake workflow
│   └── onboarding-pipeline-workflow.json      # Exported 9-node Cutover onboarding workflow
├── pipeline/
│   ├── onboarding_runner.py                   # Real Cutover + HubSpot + Zendesk/JSON fallback runner
│   ├── intake-form.html                       # Local browser intake form posting through n8n
│   └── test_onboarding_runner.py              # End-to-end Python unittest suite
├── postman/
│   ├── intake-webhook.postman_collection.json      # 12 API requests + 24 assertions
│   ├── onboarding-pipeline.postman_collection.json # 3 end-to-end onboarding requests + 7 assertions
│   └── local.postman_environment.json              # Local Docker base URL and path
├── scripts/
│   └── verify_csv_logs.js                     # Disk-level CSV formula-injection verifier
├── samples/
│   ├── valid-intake.json                      # Sample valid submission
│   └── invalid-intake.json                    # Sample multi-error submission
├── docs/
│   └── workflow-canvas.png                    # Active 7-node n8n workflow canvas screenshot
├── logs/                                      # Local CSV output directory (CSVs git-ignored)
└── runs/                                      # Local onboarding run artifacts (git-ignored)
```
