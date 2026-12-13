m# Daybook transaction pipeline

Every transaction created from the form or imported from CSV follows these stages. Invalid
input stops before storage; the database records a stage status and the rejected reason.
Scheduled recurring occurrences are generated from their saved transaction when a signed-in user
next makes an API request; they are idempotent and do not create duplicate dates if a request is
retried.

```mermaid
flowchart LR
  A[Acquire: form or CSV] --> B[Validate: required fields, types and ranges]
  B -->|valid| C[Clean: trim text and remove duplicate rows]
  B -->|invalid| X[Failed stage log with reason]
  C --> D[Analyze: normalize amounts and recurring flag]
  D --> E[(Store: SQLite transactions and run log)]
  E --> F[Serve: Flask JSON API]
  F --> G[Visualize: budget dashboard and reports]
  H[Frankfurter USD to PHP] --> I[Daily cached exchange rate]
  I --> G
```

| Stage | Implementation | Input | Output |
|---|---|---|---|
| Acquire | `pipeline.run.acquire` | Form values or CSV rows | Copied record dictionaries |
| Validate | `pipeline.run.validate` | Acquired records | Checked transaction records or a clear validation error |
| Clean | `pipeline.run.clean` | Checked records | Trimmed records with duplicate entries removed |
| Analyze | `pipeline.run.analyze` | Clean records | Rounded amounts and normalized recurring flags |
| Store | `pipeline.run.store` | Analyzed records and user ID | SQLite transaction identifiers |
| Serve and visualize | `app.py` API routes; `static/app.js` dashboard | Stored records | JSON summaries, tables, category chart and reports |

Pipeline runs and per-stage durations, input/output counts, and errors are stored in the
`pipeline_runs` and `pipeline_stage_logs` tables. A signed-in user can inspect recent runs
on the Data pipeline page and through `GET /api/pipeline/runs`.

