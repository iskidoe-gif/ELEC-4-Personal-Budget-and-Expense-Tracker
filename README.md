# Daybook — Personal Budget and Expense Analyzer

**CS-08** · A thoughtful, private-by-default budget tracker for students and young professionals.  
**Live URL:** https://elec-4-personal-budget-and-expense.onrender.com/

## 1. Problem, objectives and intended users

Students and young workers can run short before payday when small purchases, recurring costs,
and changing income are hard to keep in view. Daybook records income and expenses, helps members
set category limits, and presents a monthly summary so spending patterns are easier to understand.

Objectives:

- Record, edit, delete, search by type, and CSV-import/export income and expenses.
- Set category budgets and see how recorded spending compares with each limit.
- Summarize income, spending, savings rate and spending categories for the current month.
- Convert an amount from USD to PHP using the free Frankfurter API.
- Validate transactions through a logged, testable Python processing pipeline.

Intended users: students and young professionals managing their own personal budget. Each
account sees only its own records. This is an educational budgeting tool, not financial advice.

## 2. Features

- **Overview:** monthly income, expenses, available balance, savings rate, category chart,
  budget progress and recent activity.
- **Transactions:** create, update and delete income or expense records; schedule recurring
  transactions weekly, monthly, quarterly or yearly, with due entries generated on the next
  signed-in app request;
  filter by type; import CSV and export reports.
- **Budgets:** create, edit and delete category limits for a month, with an at-a-glance progress
  indicator.
- **Reports:** current-month totals and category breakdown.
- **Financial planning:** yearly, monthly, and daily projections with editable saved plans.
- **Excel exports:** transaction reports with real date cells, readable date formats, filters and column widths.
- **Planning assistant:** backend-proxied optional Gemini chatbot with manual fallback and no exposed API key.
- **Appearance:** light and dark themes follow the device preference by default; a manual choice
  is saved in the browser.
- **Currency exchange:** USD-to-PHP conversion using Frankfurter, daily cache and friendly
  offline behavior.
- **Pipeline and architecture:** processing run history in the app and a responsive
  [architecture page](docs/architecture.html).

Screenshots are to be captured from the running app for presentation materials. The app is
responsive and its category chart is drawn locally on a canvas.

## 3. Tech stack

| Area | Technology |
|---|---|
| Language/runtime | Python 3.11+ |
| Web framework | Flask |
| Database | SQLite |
| Browser UI | HTML, CSS, vanilla JavaScript, Canvas |
| External API | Frankfurter USD/PHP rates |
| Python modules installed by pip | Flask, requests, python-dotenv (plus their transitive dependencies) |
| Tests | Python built-in `unittest`, Flask test client, `unittest.mock` |
| Hosting target | Render (not configured or deployed yet) |

Install the declared direct dependencies with `pip install -r requirements.txt`. Run `pip list`
to inspect the full environment after installation. No Node.js is used for backend, data
processing or tests.

## 4. System architecture

See [docs/architecture.html](docs/architecture.html), also available from the app at
`/architecture`. The Flask server renders the UI and exposes a same-origin JSON API. SQLite
stores password hashes, per-user budget data, transaction records, pipeline logs and the cached
USD/PHP rate.

The separate defense comparison page is available at
[docs/ai-slop-vs-engineered-daybook.html](docs/ai-slop-vs-engineered-daybook.html) and
`/engineering-comparison`.

```mermaid
flowchart TB
  U[Students and young professionals] -->|HTTPS / HTML| F[Flask pages and vanilla JavaScript]
  F -->|JSON / session cookie| A[Flask REST API]
  A -->|parameterized SQL| D[(SQLite)]
  A -->|HTTPS / timeout| X[Frankfurter USD to PHP API]
  D -->|JSON summaries| F
```

## 5. Processing pipeline

Pipeline source: `pipeline/run.py`. The form submission and CSV import run through the
Acquire → Validate → Clean → Analyze → Store stages; results are then served by the REST API
and visualized by the dashboard. Each stage records its status and record counts. Invalid
records are rejected before saving, with a reason in the pipeline log.

```mermaid
flowchart LR
  A[Acquire: transaction form or CSV] --> B[Validate: required fields, types and ranges]
  B -->|valid| C[Clean: trim text and remove duplicates]
  B -->|invalid| X[Failed stage log with reason]
  C --> D[Analyze: normalize amounts and recurring flag]
  D --> E[(Store: SQLite and run log)]
  E --> F[REST API]
  F --> G[Dashboard, charts and CSV report]
  H[Frankfurter USD/PHP] --> I[Daily cached rate]
  I --> G
```

Details and input/output notes are in [docs/pipeline.md](docs/pipeline.md).

## 6. Course topics map

| Syllabus topic | Implementation |
|---|---|
| Variables, data types, arithmetic and comments | `app.py`: `api_summary` calculates monthly totals and savings rate; `pipeline/run.py`: `analyze` normalizes amounts. |
| Strings, numeric input, selection and loops | `app.py`: `parse_transaction`, `parse_budget`; `pipeline/run.py`: `validate` and `clean`. |
| Lists, tuples and dictionaries | `app.py`: `CATEGORIES`, JSON payloads, summaries and API responses; `pipeline/run.py`: ordered record batches. |
| Functions and modules | `pipeline/run.py`: one function for each processing stage; `services`-style API logic is kept with Flask routes in `app.py`. |
| Sets and duplicate detection | `pipeline/run.py`: `clean` tracks normalized transaction fingerprints in a set. |
| Exceptions | `pipeline/run.py`: custom `PipelineError`; `app.py`: API routes convert validation and upstream failures to consistent JSON errors. |
| File input/output | `app.py`: `api_import_transactions` reads CSV uploads; `api_report_export` writes a CSV response. |
| Recursion | `app.py`: `_summarize_transaction_rows` recursively splits monthly transactions into bounded chunks and combines income, expense and category totals. |
| OOP, constructors, access modifiers | Not yet used in the domain layer; the current small model is represented by SQLite rows and dictionaries. |
| Inheritance and polymorphism | Not yet used; pipeline stages are explicit functions rather than a class hierarchy. |
| Git and GitHub | This repository. Add each group member as a collaborator and make commits using their own GitHub identity. |

OOP and inheritance/polymorphism remain course requirements; the initial implementation
prioritizes real budget workflows over adding artificial examples. Add these to the working
domain where they make sense before claiming full syllabus coverage.

## 7. RESTful API

All JSON errors use `{"error":"..."}`. Transaction and budget data endpoints require a signed-in
member session. Registration creates the `member` role; the browser receives an HttpOnly Flask
session cookie. `DELETE` success returns `204 No Content`.

| Method | Path | Description | Request body / query | Success response | Role |
|---|---|---|---|---|---|
| GET | `/api/session` | Check current session | — | `{"authenticated":true,"user":{...}}` | Public |
| POST | `/api/register` | Create an account | `{"name":"...","email":"...","password":"..."}` | `201 {"user":{...}}` | Public |
| POST | `/api/login` | Sign in | `{"email":"...","password":"..."}` | `{"user":{...}}` | Public |
| POST | `/api/logout` | Sign out | — | `{"message":"Signed out."}` | Member |
| GET | `/api/categories` | List transaction categories | — | `{"categories":[...]}` | Public |
| GET | `/api/summary?period=YYYY-MM` | Monthly totals and category expenses | Optional period | `{"income":...,"expenses":...,"balance":...}` | Member |
| GET | `/api/transactions` | List own transactions | — | `{"transactions":[...]}` | Member |
| POST | `/api/transactions` | Add a transaction | Description, category, type, positive amount, ISO date, optional `recurring_frequency` (`weekly`, `monthly`, `quarterly`, `yearly`) with `recurring: true` | `201 {"transaction":{...}}` | Member |
| PUT | `/api/transactions/:id` | Update a transaction | Same fields as create | `{"transaction":{...}}` | Member |
| DELETE | `/api/transactions/:id` | Delete a transaction | — | `204` | Member |
| POST | `/api/transactions/import` | Import CSV | Multipart `file`; required columns: description, category, type, amount, date; optional `recurring` and `recurrence_frequency` columns | `201 {"imported":1,...}` | Member |
| GET | `/api/budgets?period=YYYY-MM` | List own budgets and spending | Optional period | `{"budgets":[...]}` | Member |
| POST | `/api/budgets` | Create a monthly limit | Category, month, positive amount | `201 {"budget":{...}}` | Member |
| PUT | `/api/budgets/:id` | Update a monthly limit | Same fields as create | `{"budget":{...}}` | Member |
| DELETE | `/api/budgets/:id` | Delete a budget | — | `204` | Member |
| GET | `/api/exchange-rate?amount=10` | Convert USD to PHP | Positive amount | Rate, converted value and cache state | Member |
| GET | `/api/pipeline/runs` | Inspect own latest pipeline runs | — | `{"runs":[...]}` | Member |
| GET | `/api/reports/export` | Download own transactions as CSV | — | CSV attachment | Member |

## 8. External APIs and payments

| Service | Link | Use | API key |
|---|---|---|---|
| Frankfurter | [Frankfurter API](https://frankfurter.dev/) | Latest USD-to-PHP exchange rate; fetched by Flask and cached by day. | No |

The backend sets a five-second timeout. If a refresh fails, the last cached rate is returned with
a notice; with no cached rate, the endpoint responds `503` with a friendly error. Tests mock the
request and do not require internet access. This project does not collect money, so it has no
payment integration.

## 9. Installation and run

From the repository root, using Windows PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
pip list
python -m unittest discover -s tests -v
python app.py
```

Open `http://127.0.0.1:5000`. On macOS/Linux, activate with `source .venv/bin/activate`.
Flask creates the SQLite schema on startup. To create sample accounts and records, run the seed
command below. The first visit lets a new user create a personal account.

## 10. Environment variables

| Variable | Purpose | Example |
|---|---|---|
| `SECRET_KEY` | Flask session signing; set a unique random value for deployment. | `replace-with-a-random-secret` |
| `DATABASE_PATH` | SQLite file location. | `instance/budget_tracker.sqlite` |
| `DEMO_PASSWORD` | Optional password used by the local sample-data seed script. Never use a real account password. | Blank; enter a demo-only value when prompted. |
| `GEMINI_API_KEY` | Optional Gemini API key for Financial Planning chatbot suggestions. Leave blank for manual-only mode. | `server only` |
| `GEMINI_MODEL` | Optional chatbot model. | `gemini-3.1-flash-lite` |
| `GEMINI_TIMEOUT_SECONDS` | Optional chatbot timeout in seconds. | `15` |

See [.env.example](.env.example). Copy it to `.env` for local configuration; `.env` is ignored
by Git. Never publish real secrets or commit `.env`.

## 11. Database setup and sample data

Tables: `users` (hashed passwords and role), `transactions` (income/expenses), `budgets`
(category and month limit), `pipeline_runs`, `pipeline_stage_logs`, and `exchange_cache`.
Recurring schedules are stored on their original transaction; due occurrences are generated
when the signed-in user next makes an API request, including catch-up after missed dates. Monthly,
quarterly, and yearly schedules preserve the original day where possible and clamp to the final
day of shorter months (for example, the 31st becomes the 28th or 30th).
Foreign keys cascade when a member is deleted; application queries scope data by the
authenticated user ID and SQL values use placeholders.

Seed at least 20 synthetic accounts, 20 transactions and 20 budgets per account:

```powershell
$env:DEMO_PASSWORD = "set-a-local-demo-password"
python -m scripts.seed
```

If `DEMO_PASSWORD` is not set, the script prompts without echoing the password. It creates
`demo01@budget.local` through `demo20@budget.local` with the same locally chosen demo
password; only Werkzeug password hashes are stored. The seed can be run again without
duplicating those accounts. Sample names and records are fictional. All sample users have the
`member` role.

For group presentation, make a unique demo-only password locally and share it only with your
group; do not commit it to source control.

## 12. Testing

Run:

```powershell
python -m unittest discover -s tests -v
```

Tests cover pipeline validation/cleaning/analysis/store and error logs; registration and password
hashing; transaction and budget CRUD; CSV import failure atomicity; summary and report export;
session authorization; and mocked exchange-rate success, cache and failure paths. Test results
and screenshots should be captured after running the suite for presentation evidence.

## 13. Deployment

**Deployed on Render.** Live service:
https://elec-4-personal-budget-and-expense.onrender.com/. The build command is
`pip install -r requirements.txt` and the start command is `gunicorn app:app`. The deployed
service uses PostgreSQL through `DATABASE_URL`; local development uses SQLite at
`instance/budget_tracker.sqlite` when `DATABASE_URL` is unset. PostgreSQL data is separate from
the local SQLite database. Verify registration, login, CRUD, CSV, API behavior and data persistence
on the live service before relying on it.

## 14. AI slop vs. engineered comparison

The production dashboard is the engineered implementation: server-side validation, consistent
API errors, password hashing, per-user data scoping, responsive layouts, CSV validation,
pipeline logs and automated tests.

| Review area | Engineered Daybook | Unreviewed first version |
|---|---|---|
| Code structure | Python modules and separated template/static assets | Not retained yet |
| Readability | Named stages and focused route helpers | Not measured |
| Validation | API-side transaction, budget and CSV validation | Not measured |
| Error handling | JSON errors, pipeline failure logs, upstream timeout behavior | Not measured |
| Security | Password hashes, signed sessions and SQL placeholders | Not measured |
| Accessibility | Form labels, status regions, responsive controls | Not audited |
| Responsiveness | Desktop and narrow-screen CSS breakpoints | Needs device screenshot check |
| Performance | Small SQLite queries and daily exchange-rate cache | Not measured |
| Tests | Built-in unittest and mocked external calls | Not run against a slop branch |
| Documentation | This README, pipeline and architecture pages | Not measured |

The assignment also asks for genuine before/after screenshots at matching desktop and phone
sizes and a test run against both versions. Those evidence artifacts have not been captured:
please take them from your own group's accepted first draft and this final version rather than
presenting fabricated screenshots or test results.

## 15. AI usage disclosure

This initial implementation was prepared with AI assistance. The group must review, understand,
run and adapt all generated code, verify the external API and deployment platform policies, and
document the AI tools actually used by each member. Do not claim optional design skills or tools
that were not used.

## 16. Contributors

| Name | GitHub username | Role |
|---|---|---|
| Add group member | Add username | Add contribution area |
| Add group member | Add username | Add contribution area |
| Add group member | Add username | Add contribution area |

Each member should use their own GitHub identity, make regular feature-branch commits, and
participate in pull-request review. Replace the placeholders with your real group information.

## 17. Presentation preparation

Before presentation, verify the deployed URL, complete the live new-user workflow, seed at least
20 synthetic sample users and records, save passing test output, capture desktop/mobile and
before/after comparison screenshots, and confirm every group member can explain the pipeline,
API, database, external API and deployment. This repository is a local working starting point;
deployment and group-specific evidence still need to be completed.

## Financial planning and verification

Choose a period in Financial planning. Empty income and variable expense fields use that period’s recorded totals. Enter zero to exclude history. If you separate fixed costs or upcoming bills, enter only the remaining variable expenses to avoid counting costs twice. The available budget defaults to expected income and can include other available funds.

The server subtracts savings and the emergency reserve from budget to calculate the spending limit, then deducts fixed costs, upcoming obligations and variable expenses to calculate the signed remainder. Annual limits split across twelve months down to the centavo. Monthly and daily category estimates follow recorded spending proportions, falling back to Other. Open a plan, change inputs, generate again and select Update plan. Reset starts a separate plan. Existing plans keep their original snapshots until regenerated and saved. Startup adds a details column without resetting records.

### Optional assistant

Create a key in [Google AI Studio](https://aistudio.google.com/apikey) for a project on the free tier. Leave billing disabled to avoid paid usage. Put `GEMINI_API_KEY` in the ignored local `.env` or server secrets and restart Flask. Leave the key empty for manual planning. Never put it in JavaScript, screenshots or commits. Try Financial planning → Monthly budget advice with a fictional example.

The default [Gemini 3.1 Flash-Lite](https://ai.google.dev/gemini-api/docs/pricing#gemini-3.1-flash-lite) offers free input and output within [project quotas](https://aistudio.google.com/rate-limit). DAYBOOK also limits each user to ten requests per minute per process with a default 15-second timeout. Quota failures leave manual planning available.

Check [Gemini terms](https://ai.google.dev/gemini-api/terms) before enabling. Use only for eligible adult developer projects in supported regions. Keep disabled for audiences likely to include minors. Free-tier inputs and outputs may be reviewed and used for product improvement. Never enter sensitive or identifying data. The server attaches only the planning type, budget availability and rounded percentages. It calculates the suggested peso target locally and discards unaffordable percentages. Apply changes the draft. Save persists the accepted amount without chat history.

Run `python -m unittest discover` and `node --check static/app.js`. Flask serves the static files directly. Local verification used SQLite, Edge at 360, 768 and 1440 pixels, and Excel with synthetic September and leap-day transactions. Chat success, invalid replies, quota and timeout paths use mocks. A live response requires a configured key.
