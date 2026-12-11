import math
import time
from datetime import datetime


class PipelineError(Exception):
    """Raised when a transaction batch cannot pass the processing pipeline."""


def acquire(records):
    if not isinstance(records, list):
        raise TypeError("Pipeline input must be a list of transaction records.")
    return [dict(record) for record in records]


def validate(records):
    required = {"description", "category", "type", "amount", "date"}
    for index, record in enumerate(records, start=1):
        missing = required.difference(record)
        if missing:
            raise PipelineError(f"Record {index} is missing: {', '.join(sorted(missing))}.")
        if record["type"] not in ("income", "expense"):
            raise PipelineError(f"Record {index} has an invalid transaction type.")
        if record["category"] not in (
            "Food & dining", "Transport", "Shopping", "Housing", "Utilities",
            "Health", "Education", "Entertainment", "Income", "Other",
        ):
            raise PipelineError(f"Record {index} has an invalid category.")
        if (
            not isinstance(record["description"], str)
            or not record["description"].strip()
            or len(record["description"].strip()) > 100
        ):
            raise PipelineError(f"Record {index} needs a description of 1 to 100 characters.")
        if (
            isinstance(record["amount"], bool)
            or not isinstance(record["amount"], (int, float))
            or not math.isfinite(record["amount"])
            or not 0 < record["amount"] <= 1_000_000_000
        ):
            raise PipelineError(f"Record {index} amount must be greater than zero.")
        try:
            datetime.strptime(record["date"], "%Y-%m-%d")
        except (TypeError, ValueError):
            raise PipelineError(f"Record {index} date must use YYYY-MM-DD format.")
    return records


def clean(records):
    cleaned = []
    seen = set()
    for record in records:
        record["description"] = record["description"].strip()
        record["amount"] = round(float(record["amount"]), 2)
        fingerprint = (
            record["description"].casefold(), record["category"], record["type"],
            record["amount"], record["date"],
        )
        if record["description"] and fingerprint not in seen:
            seen.add(fingerprint)
            cleaned.append(record)
    return cleaned


def analyze(records):
    for record in records:
        record["amount"] = round(record["amount"], 2)
        record["recurring"] = bool(record.get("recurring", False))
    return records


def store(records, user_id, database):
    identifiers = []
    for record in records:
        cursor = database.execute(
            """INSERT INTO transactions
               (user_id, description, category, type, amount, date, recurring)
               VALUES (?, ?, ?, ?, ?, ?, ?) RETURNING id""",
            (
                user_id, record["description"], record["category"], record["type"],
                record["amount"], record["date"], int(record["recurring"]),
            ),
        )
        identifiers.append(cursor.fetchone()["id"])
    return identifiers


def run_pipeline(records, user_id, database):
    stages = [
        ("Acquire", acquire),
        ("Validate", validate),
        ("Clean", clean),
        ("Analyze", analyze),
    ]
    started = time.perf_counter()
    cursor = database.execute(
        """INSERT INTO pipeline_runs (user_id, status, records_in)
           VALUES (?, 'running', ?) RETURNING id""",
        (user_id, len(records) if isinstance(records, list) else 0),
    )
    run_id = cursor.fetchone()["id"]
    current = records
    try:
        for name, stage in stages:
            count_in = len(current) if isinstance(current, list) else 0
            stage_started = time.perf_counter()
            try:
                current = stage(current)
            except (TypeError, ValueError, PipelineError) as exc:
                duration = (time.perf_counter() - stage_started) * 1000
                database.execute(
                    """INSERT INTO pipeline_stage_logs
                        (run_id, stage_name, status, records_in, records_out,
                         error_message, duration_ms)
                        VALUES (?, ?, 'failed', ?, 0, ?, ?)""",
                    (run_id, name, count_in, str(exc), duration),
                )
                raise
            duration = (time.perf_counter() - stage_started) * 1000
            database.execute(
                """INSERT INTO pipeline_stage_logs
                    (run_id, stage_name, status, records_in, records_out, duration_ms)
                    VALUES (?, ?, 'done', ?, ?, ?)""",
                (run_id, name, count_in, len(current), duration),
            )
        identifiers = store(current, user_id, database)
        duration = (time.perf_counter() - started) * 1000
        database.execute(
            """INSERT INTO pipeline_stage_logs
               (run_id, stage_name, status, records_in, records_out, duration_ms)
               VALUES (?, 'Store', 'done', ?, ?, ?)""",
            (run_id, len(current), len(identifiers), duration),
        )
        database.execute(
            """UPDATE pipeline_runs SET status = 'done', records_out = ?,
               finished_at = CURRENT_TIMESTAMP WHERE id = ?""",
            (len(identifiers), run_id),
        )
        return identifiers
    except (TypeError, ValueError, PipelineError):
        database.execute(
            """UPDATE pipeline_runs SET status = 'failed', error_count = 1,
               finished_at = CURRENT_TIMESTAMP WHERE id = ?""",
            (run_id,),
        )
        raise
