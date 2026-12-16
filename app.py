import calendar
from decimal import Decimal, InvalidOperation
import time
from threading import Lock
import csv
import io
import json
import os
import sqlite3
from datetime import date, timedelta
from pathlib import Path

import requests
from dotenv import load_dotenv
from flask import Flask, g, jsonify, render_template, request, Response, session, send_from_directory
from werkzeug.security import check_password_hash, generate_password_hash
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter

import psycopg
from database import connect_database as open_database, initialize_database
from pipeline.run import PipelineError, run_pipeline

load_dotenv()

ROOT = Path(__file__).resolve().parent
CATEGORIES = (
    "Food & dining",
    "Transport",
    "Shopping",
    "Housing",
    "Utilities",
    "Health",
    "Education",
    "Entertainment",
    "Income",
    "Other",
)
_BUDGETS_WITH_SPENDING = """SELECT b.*, COALESCE(SUM(t.amount), 0) AS spent
    FROM budgets b LEFT JOIN transactions t
    ON t.user_id = b.user_id AND t.category = b.category
    AND t.type = 'expense' AND substr(t.date, 1, 7) = b.period"""
RECURRENCE_FREQUENCIES = ("weekly", "monthly", "quarterly", "yearly")


def _summarize_transaction_rows(rows):
    def summarize_range(start, end):
        totals = {
            "income": 0,
            "expenses": 0,
            "category_totals": {},
            "transaction_count": 0,
        }
        if end - start <= 64:
            for row in rows[start:end]:
                totals["transaction_count"] += 1
                if row["type"] == "income":
                    totals["income"] += row["amount"]
                elif row["type"] == "expense":
                    totals["expenses"] += row["amount"]
                    category = row["category"]
                    totals["category_totals"][category] = (
                        totals["category_totals"].get(category, 0) + row["amount"]
                    )
            return totals

        midpoint = (start + end) // 2
        left = summarize_range(start, midpoint)
        right = summarize_range(midpoint, end)
        left["income"] += right["income"]
        left["expenses"] += right["expenses"]
        left["transaction_count"] += right["transaction_count"]
        for category, amount in right["category_totals"].items():
            left["category_totals"][category] = (
                left["category_totals"].get(category, 0) + amount
            )
        return left

    return summarize_range(0, len(rows))


def _advance_recurrence(current_date, frequency, anchor_date=None):
    if frequency == "weekly":
        return current_date + timedelta(days=7)
    months = {"monthly": 1, "quarterly": 3, "yearly": 12}[frequency]
    month_index = current_date.year * 12 + current_date.month - 1 + months
    year, month = divmod(month_index, 12)
    month += 1
    day = min((anchor_date or current_date).day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def _first_recurrence_after(anchor_date, frequency, after_date):
    occurrence_date = _advance_recurrence(anchor_date, frequency, anchor_date)
    while occurrence_date <= after_date:
        occurrence_date = _advance_recurrence(
            occurrence_date, frequency, anchor_date
        )
    return occurrence_date


def _process_due_recurring_transactions(database, user_id, today=None):
    current_date = today or date.today()
    schedules = database.execute(
        """SELECT * FROM transactions
           WHERE user_id = ? AND recurring = 1
             AND recurrence_frequency IS NOT NULL
             AND recurrence_next_date <= ?
           ORDER BY id""",
        (user_id, current_date.isoformat()),
    ).fetchall()
    for schedule in schedules:
        anchor_date = date.fromisoformat(schedule["date"])
        occurrence_date = date.fromisoformat(schedule["recurrence_next_date"])
        while occurrence_date <= current_date:
            database.execute(
                """INSERT INTO transactions
                   (user_id, description, category, type, amount, date, recurring,
                    recurrence_parent_id)
                   VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                   ON CONFLICT (recurrence_parent_id, date) DO NOTHING""",
                (
                    user_id, schedule["description"], schedule["category"],
                    schedule["type"], schedule["amount"], occurrence_date.isoformat(),
                    schedule["id"],
                ),
            )
            occurrence_date = _advance_recurrence(
                occurrence_date, schedule["recurrence_frequency"], anchor_date
            )
        database.execute(
            """UPDATE transactions SET recurrence_next_date = ?
               WHERE id = ? AND user_id = ?""",
            (occurrence_date.isoformat(), schedule["id"], user_id),
        )
    if schedules:
        database.commit()


def _validate_period(period):
    try:
        date.fromisoformat(period + "-01")
    except ValueError:
        raise ValueError("Period must be in YYYY-MM format.") from None
    return period


def _gemini_key_status():
    value = os.getenv("GEMINI_API_KEY")
    if value is None:
        if any(name.strip().upper() == "GEMINI_API_KEY" for name in os.environ):
            return "incorrect variable name"
        return "missing"
    return "present" if value.strip() else "blank"


def create_app(test_config=None):
    app = Flask(__name__)
    app.config.from_mapping(
        SECRET_KEY=os.getenv("SECRET_KEY", "local-development-key-change-me"),
        DATABASE_URL=os.getenv("DATABASE_URL"),
        DATABASE_PATH=os.getenv("DATABASE_PATH", str(ROOT / "instance" / "budget_tracker.sqlite")),
        TESTING=False,
    )
    if test_config:
        app.config.update(test_config)
    database_target = app.config["DATABASE_URL"] or app.config["DATABASE_PATH"]
    if not app.testing:
        print(f"DAYBOOK startup | GEMINI_API_KEY: {_gemini_key_status()}", flush=True)
    initialize_database(database_target)

    @app.before_request
    def connect_database():
        g.db = open_database(database_target)

    @app.teardown_request
    def close_database(_error=None):
        database = g.pop("db", None)
        if database is not None:
            database.close()

    def current_user():
        user_id = session.get("user_id")
        if user_id is None:
            return None
        return g.db.execute(
            "SELECT id, name, email, role FROM users WHERE id = ?", (user_id,)
        ).fetchone()

    def require_user():
        user = current_user()
        if user is None:
            return None, (jsonify(error="Please sign in to continue."), 401)
        _process_due_recurring_transactions(g.db, user["id"])
        return user, None

    def log_pipeline_rejection(user_id, message, stage_name="Validate", records_in=1):
        cursor = g.db.execute(
            """INSERT INTO pipeline_runs
               (user_id, status, records_in, records_out, error_count, finished_at)
               VALUES (?, 'failed', ?, 0, 1, CURRENT_TIMESTAMP) RETURNING id""",
            (user_id, records_in),
        )
        g.db.execute(
            """INSERT INTO pipeline_stage_logs
               (run_id, stage_name, status, records_in, records_out, error_message)
               VALUES (?, ?, 'failed', ?, 0, ?)""",
            (cursor.fetchone()["id"], stage_name, records_in, message),
        )

    def parse_transaction(data):
        if not isinstance(data, dict):
            raise ValueError("Send transaction details as a JSON object.")
        description = str(data.get("description", "")).strip()
        category = str(data.get("category", "")).strip()
        transaction_type = str(data.get("type", "")).strip().lower()
        raw_amount = data.get("amount")
        raw_date = str(data.get("date", "")).strip()
        if not description or len(description) > 100:
            raise ValueError("Description is required and must be 100 characters or fewer.")
        if category not in CATEGORIES:
            raise ValueError("Choose a valid category.")
        if transaction_type not in ("income", "expense"):
            raise ValueError("Type must be income or expense.")
        try:
            amount = round(float(raw_amount), 2)
        except (TypeError, ValueError):
            raise ValueError("Enter a valid amount greater than zero.")
        if not 0 < amount <= 1_000_000_000:
            raise ValueError("Amount must be greater than zero and at most 1,000,000,000.")
        try:
            date.fromisoformat(raw_date)
        except ValueError:
            raise ValueError("Enter a valid transaction date.")
        recurrence_frequency = str(data.get("recurrence_frequency") or "").strip().lower()
        if recurrence_frequency and recurrence_frequency not in RECURRENCE_FREQUENCIES:
            raise ValueError("Choose a valid recurrence schedule.")
        if recurrence_frequency and not data.get("recurring", False):
            raise ValueError("Enable recurring transactions to choose a schedule.")
        return {
            "description": description,
            "category": category,
            "type": transaction_type,
            "amount": amount,
            "date": raw_date,
            "recurring": bool(data.get("recurring", False)),
            "recurrence_frequency": recurrence_frequency or None,
        }

    def parse_budget(data):
        if not isinstance(data, dict):
            raise ValueError("Send budget details as a JSON object.")
        category = str(data.get("category", "")).strip()
        period = str(data.get("period", date.today().strftime("%Y-%m"))).strip()
        if category not in CATEGORIES or category == "Income":
            raise ValueError("Choose a valid expense category.")
        try:
            amount = round(float(data.get("amount")), 2)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Enter a valid budget amount.")
        if not 0 < amount <= 1_000_000_000:
            raise ValueError("Budget must be greater than zero and at most 1,000,000,000.")
        return {"category": category, "period": _validate_period(period), "amount": amount}

    @app.get("/")
    def index():
        return render_template("index.html", categories=CATEGORIES)

    @app.get("/architecture")
    def architecture():
        return Response(
            (ROOT / "docs" / "architecture.html").read_text(encoding="utf-8"),
            mimetype="text/html",
        )

    @app.get("/docs/<path:filename>")
    def architecture_asset(filename):
        return send_from_directory(ROOT / "docs", filename)

    @app.get("/engineering-comparison")
    def engineering_comparison():
        return Response(
            (ROOT / "docs" / "ai-slop-vs-engineered-daybook.html").read_text(
                encoding="utf-8"
            ),
            mimetype="text/html",
        )

    @app.get("/api/session")
    def api_session():
        user = current_user()
        if user is None:
            return jsonify(authenticated=False)
        return jsonify(
            authenticated=True,
            user={"id": user["id"], "name": user["name"], "email": user["email"]},
        )

    @app.post("/api/register")
    def api_register():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify(error="Send account details as a JSON object."), 400
        name = str(data.get("name", "")).strip()
        email = str(data.get("email", "")).strip().lower()
        password = str(data.get("password", ""))
        if not name or len(name) > 80:
            return jsonify(error="Enter a name of 1 to 80 characters."), 400
        if "@" not in email or len(email) > 254:
            return jsonify(error="Enter a valid email address."), 400
        if len(password) < 8:
            return jsonify(error="Password must be at least 8 characters."), 400
        try:
            cursor = g.db.execute(
                "INSERT INTO users (name, email, password_hash) VALUES (?, ?, ?) RETURNING id",
                (name, email, generate_password_hash(password)),
            )
            user_id = cursor.fetchone()["id"]
            g.db.commit()
        except (sqlite3.IntegrityError, psycopg.IntegrityError):
            return jsonify(error="An account with that email already exists."), 409
        session.clear()
        session["user_id"] = user_id
        return jsonify(
            message="Account created.",
            user={"id": user_id, "name": name, "email": email},
        ), 201

    @app.post("/api/login")
    def api_login():
        data = request.get_json(silent=True) or {}
        if not isinstance(data, dict):
            return jsonify(error="Send sign-in details as a JSON object."), 400
        email = str(data.get("email", "")).strip().lower()
        password = str(data.get("password", ""))
        user = g.db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        if user is None or not check_password_hash(user["password_hash"], password):
            return jsonify(error="Email or password is incorrect."), 401
        session.clear()
        session["user_id"] = user["id"]
        return jsonify(message="Signed in.", user={"id": user["id"], "name": user["name"]})

    @app.post("/api/logout")
    def api_logout():
        session.clear()
        return jsonify(message="Signed out.")

    @app.get("/api/summary")
    def api_summary():
        user, error = require_user()
        if error:
            return error
        period = request.args.get("period", date.today().strftime("%Y-%m"))
        try:
            _validate_period(period)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        rows = g.db.execute(
            """SELECT type, category, amount FROM transactions
               WHERE user_id = ? AND substr(date, 1, 7) = ?""",
            (user["id"], period),
        ).fetchall()
        totals = _summarize_transaction_rows(rows)
        income = totals["income"]
        expenses = totals["expenses"]
        return jsonify(
            period=period,
            income=round(income, 2),
            expenses=round(expenses, 2),
            balance=round(income - expenses, 2),
            savings_rate=round((income - expenses) / income * 100, 1) if income else 0,
            category_totals=totals["category_totals"],
            transaction_count=totals["transaction_count"],
        )

    @app.get("/api/categories")
    def api_categories():
        return jsonify(categories=CATEGORIES)

    @app.route("/api/transactions", methods=["GET", "POST"])
    def api_transactions():
        user, error = require_user()
        if error:
            return error
        if request.method == "GET":
            rows = g.db.execute(
                "SELECT * FROM transactions WHERE user_id = ? ORDER BY date DESC, id DESC",
                (user["id"],),
            ).fetchall()
            return jsonify(transactions=[dict(row) for row in rows])
        try:
            transaction = parse_transaction(request.get_json(silent=True))
        except ValueError as exc:
            log_pipeline_rejection(user["id"], str(exc))
            g.db.commit()
            return jsonify(error=str(exc)), 400
        try:
            transaction_id = run_pipeline([transaction], user["id"], g.db)[0]
            next_date = (
                _advance_recurrence(
                    date.fromisoformat(transaction["date"]),
                    transaction["recurrence_frequency"],
                    date.fromisoformat(transaction["date"]),
                ).isoformat()
                if transaction["recurrence_frequency"]
                else None
            )
            g.db.execute(
                """UPDATE transactions
                   SET recurrence_frequency = ?, recurrence_next_date = ?
                   WHERE id = ? AND user_id = ?""",
                (transaction["recurrence_frequency"], next_date, transaction_id, user["id"]),
            )
            g.db.commit()
        except PipelineError as exc:
            g.db.commit()
            return jsonify(error=str(exc)), 400
        row = g.db.execute(
            "SELECT * FROM transactions WHERE id = ? AND user_id = ?",
            (transaction_id, user["id"]),
        ).fetchone()
        return jsonify(transaction=dict(row)), 201

    @app.post("/api/transactions/import")
    def api_import_transactions():
        user, error = require_user()
        if error:
            return error
        uploaded = request.files.get("file")
        if uploaded is None or not uploaded.filename.lower().endswith(".csv"):
            return jsonify(error="Choose a CSV file to import."), 400
        record_count = 0
        try:
            content = uploaded.stream.read(1_000_001)
            if len(content) > 1_000_000:
                return jsonify(error="CSV files must be smaller than 1 MB."), 413
            text = content.decode("utf-8-sig")
            reader = csv.DictReader(io.StringIO(text))
            expected = {"description", "category", "type", "amount", "date"}
            if reader.fieldnames is None or not expected.issubset(
                {name.strip().lower() for name in reader.fieldnames}
            ):
                return jsonify(error="CSV needs description, category, type, amount and date columns."), 400
            records = []
            for row_number, raw in enumerate(reader, start=2):
                record_count += 1
                normalized = {key.strip().lower(): value for key, value in raw.items() if key}
                if str(normalized.get("date") or "").strip().casefold() == "summary":
                    break
                try:
                    normalized["amount"] = float(normalized.get("amount", ""))
                    normalized["recurring"] = str(normalized.get("recurring", "")).strip().lower() in (
                        "true", "1", "yes",
                    )
                    records.append(parse_transaction(normalized))
                except (TypeError, ValueError) as exc:
                    raise ValueError(f"CSV row {row_number}: {exc}") from exc
            if not records:
                return jsonify(error="The CSV has no transaction rows."), 400
            if len(records) > 500:
                return jsonify(error="A CSV import can contain at most 500 records."), 413
            identifiers = run_pipeline(records, user["id"], g.db)
            for identifier, record in zip(identifiers, records):
                if record["recurrence_frequency"]:
                    anchor_date = date.fromisoformat(record["date"])
                    g.db.execute(
                        """UPDATE transactions
                           SET recurrence_frequency = ?, recurrence_next_date = ?
                           WHERE id = ? AND user_id = ?""",
                        (
                            record["recurrence_frequency"],
                            _advance_recurrence(
                                anchor_date, record["recurrence_frequency"], anchor_date
                            ).isoformat(),
                            identifier,
                            user["id"],
                        ),
                    )
            g.db.commit()
        except (UnicodeDecodeError, csv.Error, ValueError) as exc:
            log_pipeline_rejection(user["id"], str(exc), records_in=max(record_count, 1))
            g.db.commit()
            return jsonify(error=f"Import stopped; no records were saved. {exc}"), 400
        except PipelineError as exc:
            g.db.commit()
            return jsonify(error=f"Import stopped; no records were saved. {exc}"), 400
        return jsonify(imported=len(identifiers), message=f"Imported {len(identifiers)} transactions."), 201

    @app.route("/api/transactions/<int:transaction_id>", methods=["GET", "PUT", "DELETE"])
    def api_transaction(transaction_id):
        user, error = require_user()
        if error:
            return error
        existing = g.db.execute(
            "SELECT * FROM transactions WHERE id = ? AND user_id = ?",
            (transaction_id, user["id"]),
        ).fetchone()
        if existing is None:
            return jsonify(error="Transaction not found."), 404
        if request.method == "GET":
            return jsonify(transaction=dict(existing))
        if request.method == "DELETE":
            g.db.execute("DELETE FROM transactions WHERE id = ?", (transaction_id,))
            g.db.commit()
            return "", 204
        try:
            item = parse_transaction(request.get_json(silent=True))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        if existing["recurrence_parent_id"] is not None and item["recurrence_frequency"]:
            return jsonify(
                error="Generated occurrences inherit their schedule; edit the original transaction."
            ), 400
        next_date = None
        if item["recurrence_frequency"]:
            if (
                item["recurrence_frequency"] == existing["recurrence_frequency"]
                and item["date"] == existing["date"]
                and existing["recurrence_next_date"]
            ):
                next_date = existing["recurrence_next_date"]
            else:
                next_date = _first_recurrence_after(
                    date.fromisoformat(item["date"]),
                    item["recurrence_frequency"],
                    date.today(),
                ).isoformat()
        g.db.execute(
            """UPDATE transactions SET description = ?, category = ?, type = ?,
               amount = ?, date = ?, recurring = ?, recurrence_frequency = ?,
               recurrence_next_date = ?
               WHERE id = ? AND user_id = ?""",
            (
                item["description"], item["category"], item["type"], item["amount"],
                item["date"], int(item["recurring"]), item["recurrence_frequency"],
                next_date,
                transaction_id, user["id"],
            ),
        )
        g.db.commit()
        updated = g.db.execute(
            "SELECT * FROM transactions WHERE id = ?", (transaction_id,)
        ).fetchone()
        return jsonify(transaction=dict(updated))

    def budget_spending(user_id, budget_id):
        return g.db.execute(
            _BUDGETS_WITH_SPENDING + " WHERE b.user_id = ? AND b.id = ? GROUP BY b.id",
            (user_id, budget_id),
        ).fetchone()["spent"]

    @app.route("/api/budgets", methods=["GET", "POST"])
    def api_budgets():
        user, error = require_user()
        if error:
            return error
        if request.method == "GET":
            period = request.args.get("period", date.today().strftime("%Y-%m"))
            try:
                _validate_period(period)
            except ValueError as exc:
                return jsonify(error=str(exc)), 400
            rows = g.db.execute(
                _BUDGETS_WITH_SPENDING
                + " WHERE b.user_id = ? AND b.period = ? GROUP BY b.id ORDER BY b.category",
                (user["id"], period),
            ).fetchall()
            return jsonify(budgets=[dict(row) for row in rows])
        try:
            item = parse_budget(request.get_json(silent=True))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        try:
            cursor = g.db.execute(
                """INSERT INTO budgets (user_id, category, period, amount)
                   VALUES (?, ?, ?, ?) RETURNING id""",
                (user["id"], item["category"], item["period"], item["amount"]),
            )
            budget_id = cursor.fetchone()["id"]
            spent = budget_spending(user["id"], budget_id)
            g.db.commit()
        except (sqlite3.IntegrityError, psycopg.IntegrityError):
            return jsonify(error="A budget already exists for that category and month."), 409
        return jsonify(budget={"id": budget_id, **item, "spent": spent}), 201

    @app.route("/api/budgets/<int:budget_id>", methods=["PUT", "DELETE"])
    def api_budget(budget_id):
        user, error = require_user()
        if error:
            return error
        existing = g.db.execute(
            "SELECT * FROM budgets WHERE id = ? AND user_id = ?", (budget_id, user["id"])
        ).fetchone()
        if existing is None:
            return jsonify(error="Budget not found."), 404
        if request.method == "DELETE":
            g.db.execute("DELETE FROM budgets WHERE id = ? AND user_id = ?", (budget_id, user["id"]))
            g.db.commit()
            return "", 204
        try:
            item = parse_budget(request.get_json(silent=True))
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        try:
            cursor = g.db.execute(
                """UPDATE budgets SET category = ?, period = ?, amount = ?
                   WHERE id = ? AND user_id = ? RETURNING id""",
                (item["category"], item["period"], item["amount"], budget_id, user["id"]),
            )
            if cursor.fetchone() is None:
                return jsonify(error="Budget not found."), 404
            spent = budget_spending(user["id"], budget_id)
            g.db.commit()
        except (sqlite3.IntegrityError, psycopg.IntegrityError):
            return jsonify(error="A budget already exists for that category and month."), 409
        return jsonify(budget={"id": budget_id, **item, "spent": spent})

    @app.get("/api/exchange-rate")
    def api_exchange_rate():
        user, error = require_user()
        if error:
            return error
        try:
            amount = float(request.args.get("amount", "1"))
            if not 0 < amount <= 1_000_000_000:
                raise ValueError
        except ValueError:
            return jsonify(error="Amount must be greater than zero."), 400
        cached = g.db.execute(
            "SELECT rate, fetched_at FROM exchange_cache WHERE base = 'USD' AND quote = 'PHP'"
        ).fetchone()
        if cached:
            fetched = date.fromisoformat(cached["fetched_at"][:10])
            if fetched >= date.today():
                return jsonify(base="USD", quote="PHP", rate=cached["rate"],
                               converted=round(amount * cached["rate"], 2),
                               cached=True, fetched_at=cached["fetched_at"])
        try:
            response = requests.get(
                "https://api.frankfurter.dev/v1/latest",
                params={"base": "USD", "symbols": "PHP"},
                timeout=5,
            )
            response.raise_for_status()
            rate = float(response.json()["rates"]["PHP"])
        except (requests.RequestException, KeyError, TypeError, ValueError):
            if cached:
                return jsonify(
                    base="USD", quote="PHP", rate=cached["rate"],
                    converted=round(amount * cached["rate"], 2), cached=True,
                    notice="Live exchange rate is unavailable; showing the last saved rate.",
                )
            return jsonify(error="Currency rates are temporarily unavailable. Please try again."), 503
        fetched_at = date.today().isoformat()
        g.db.execute(
            """INSERT INTO exchange_cache (base, quote, rate, fetched_at)
               VALUES ('USD', 'PHP', ?, ?)
               ON CONFLICT(base, quote) DO UPDATE SET rate = excluded.rate,
               fetched_at = excluded.fetched_at""",
            (rate, fetched_at),
        )
        g.db.commit()
        return jsonify(base="USD", quote="PHP", rate=rate,
                       converted=round(amount * rate, 2), cached=False, fetched_at=fetched_at)

    def cents(value):
        try:
            number = Decimal(str(value))
            if number.is_finite() and 0 <= number <= 999999999999 and number == number.quantize(Decimal("0.01")):
                return int(number * 100)
        except InvalidOperation:
            pass
        raise ValueError("Use nonnegative amounts up to 999999999999 with at most two decimal places.")

    def project(data, user_id):
        kind, period = data.get("plan_type"), data.get("period")
        suffix = {"yearly": "-01-01", "monthly": "-01", "daily": ""}
        if not isinstance(kind, str) or kind not in suffix or not isinstance(period, str):
            raise ValueError("Choose a planning type and period.")
        try:
            start = date.fromisoformat(period + suffix[kind])
            if start.isoformat() != period + suffix[kind] or start.year < 1900:
                raise ValueError
        except ValueError:
            raise ValueError("Enter a valid planning period from 1900 onward.") from None

        rows = g.db.execute(
            """SELECT type, category, amount FROM transactions
               WHERE user_id = ? AND substr(date, 1, ?) = ?""",
            (user_id, len(period), period),
        ).fetchall()
        income = 0
        history = {}
        for row in rows:
            amount = round(float(row["amount"]) * 100)
            if row["type"] == "income":
                income += amount
            else:
                category = row["category"] if row["category"] in CATEGORIES else "Other"
                history[category] = history.get(category, 0) + amount
        recorded = sum(history.values())
        def estimate(key, fallback=0):
            return fallback if data.get(key) in (None, "") else cents(data[key])

        expected = estimate("expected_income", income)
        variable = estimate("variable_expenses", estimate("expenses", recorded))
        budget = estimate("budget", expected)
        fixed = estimate("fixed")
        due = estimate("obligations")
        emergency = estimate("emergency")
        savings = estimate("savings_goal")
        expenses = variable + fixed + due
        limit = budget - savings - emergency
        remaining = limit - expenses
        if kind == "yearly":
            weights = {calendar.month_name[i]: 1 for i in range(1, 13)}
            pool = max(limit, 0)
        else:
            weights = {key: history[key] for key in sorted(history) if history[key]} or {"Other": 1}
            pool = variable
        total = sum(weights.values())
        allocations = {}
        distributed = cumulative = 0
        for key, weight in weights.items():
            cumulative += weight
            target = pool * cumulative // total
            allocations[key] = (target - distributed) / 100
            distributed = target

        goal = data.get("goal", "")
        title = data.get("title", f"{kind.title()} financial plan")
        if not all(isinstance(v, str) and len(v) <= 120 for v in (goal, title)):
            raise ValueError("Keep the goal and title within 120 characters.")
        suggestions = data.get("chatbot_suggestions", [])
        if not isinstance(suggestions, list) or len(suggestions) > 20:
            raise ValueError("Invalid suggestions.")
        suggestions = [cents(v) / 100 for v in suggestions]
        advice = [f"Cover a PHP {-remaining / 100:,.2f} shortfall before adding expenses."
                  if remaining < 0 else f"Keep additional spending within PHP {remaining / 100:,.2f}."]
        if budget > expected:
            advice.append(f"Confirm PHP {(budget - expected) / 100:,.2f} in other funds beyond expected income.")
        if kind == "monthly":
            days = calendar.monthrange(start.year, start.month)[1]
            advice.append(f"After fixed costs and obligations, allow PHP {max(0, limit-fixed-due)//days/100:,.2f} per day on average.")
        return dict(plan_type=kind, period=period, title=title.strip() or "Financial plan",
                    expected_income=expected/100, budget=budget/100, expenses=expenses/100,
                    savings_goal=savings/100, remaining=remaining/100, allocations=allocations,
                    recommendations=advice, chatbot_suggestions=suggestions,
                    details=dict(variable_expenses=variable/100, fixed=fixed/100, obligations=due/100,
                                 emergency=emergency/100, goal=goal.strip(), spending_limit=max(limit, 0)/100,
                                 recorded_balance=(income-recorded)/100))

    json_fields = ("allocations", "recommendations", "chatbot_suggestions", "details")

    def unpack(row):
        plan = dict(row)
        plan.pop("user_id", None)
        for key in json_fields:
            plan[key] = json.loads(plan[key])
        return plan

    @app.post("/api/plans/generate")
    @app.route("/api/plans", methods=["GET", "POST"])
    @app.route("/api/plans/<int:plan_id>", methods=["GET", "PUT", "DELETE"])
    def api_plans(plan_id=None):
        user, error = require_user()
        if error:
            return error
        uid = user["id"]
        select = "SELECT * FROM financial_plans WHERE user_id = ?"
        previous = {}
        if plan_id is not None:
            row = g.db.execute(select + " AND id = ?", (uid, plan_id)).fetchone()
            if not row:
                return jsonify(error="Financial plan not found."), 404
            if request.method == "DELETE":
                g.db.execute("DELETE FROM financial_plans WHERE user_id = ? AND id = ?", (uid, plan_id))
                g.db.commit()
                return "", 204
            previous = unpack(row)
            if request.method == "GET":
                return jsonify(plan=previous)
        elif request.method == "GET":
            rows = g.db.execute(select + " ORDER BY updated_at DESC, id DESC", (uid,)).fetchall()
            return jsonify(plans=[unpack(row) for row in rows])

        data = request.get_json(silent=True)
        if not isinstance(data, dict) or not isinstance(data.get("details", {}), dict):
            return jsonify(error="Send a financial plan as a JSON object."), 400
        inputs = {**previous, **previous.get("details", {}), **data.get("details", {}), **data}
        if "expenses" in data and "variable_expenses" not in data.get("details", {}) and "variable_expenses" not in data:
            inputs.pop("variable_expenses", None)
        try:
            plan = project(inputs, uid)
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        if request.path.endswith("/generate"):
            return jsonify(plan=plan)

        # Column names come exclusively from the server-defined projection.
        values = tuple(json.dumps(v) if k in json_fields else v for k, v in plan.items())
        if plan_id is None:
            columns = ", ".join(plan)
            placeholders = ", ".join("?" for _ in plan)
            cursor = g.db.execute(
                f"INSERT INTO financial_plans (user_id, {columns}) VALUES (?, {placeholders}) RETURNING id",
                (uid, *values))
            plan_id = cursor.fetchone()["id"]
        else:
            assignments = ", ".join(f"{key} = ?" for key in plan)
            g.db.execute(f"UPDATE financial_plans SET {assignments}, updated_at = CURRENT_TIMESTAMP "
                         "WHERE user_id = ? AND id = ?", (*values, uid, plan_id))
        g.db.commit()
        return jsonify(plan=dict(plan, id=plan_id)), 201 if request.method == "POST" else 200

    chat_lock = Lock()
    chat_events = {}

    @app.post("/api/plans/chat")
    def api_plan_chat():
        user, error = require_user()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="Send a chatbot question as a JSON object."), 400
        message = data["message"].strip() if isinstance(data.get("message"), str) else ""
        if not message or len(message) > 1200:
            return jsonify(error="Enter a question of 1 to 1200 characters."), 400
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        if not api_key:
            status = _gemini_key_status()
            app.logger.warning("DAYBOOK chat | GEMINI_API_KEY: %s", status)
            return jsonify(
                reply=f"Gemini unavailable (server key: {status}). You can still generate and edit plans manually.",
                suggestions=[
                    "Review your fixed expenses and savings goal.",
                    "Keep a daily spending limit below the remaining planned budget.",
                    "Revisit the plan after you add or edit transactions.",
                ],
                configured=False,
            )
        try:
            plan = project(data, user["id"])
        except ValueError as exc:
            return jsonify(error=str(exc)), 400
        # Only relative amounts leave the server. Never attach records or free-text goals.
        budget = cents(plan["budget"])
        expenses = cents(plan["expenses"])
        reserve = cents(plan["details"]["emergency"])
        available = max(0, budget - expenses - reserve)
        context = {"planning_type": plan["plan_type"], "has_budget": bool(budget)}
        if budget:
            context["percent_of_budget"] = {
                "expenses": round(100 * expenses / budget),
                "savings_target": round(100 * cents(plan["savings_goal"]) / budget),
                "emergency": round(100 * reserve / budget),
                "available_for_savings": available * 100 // budget,
            }
        now = time.monotonic()
        uid = user["id"]
        with chat_lock:
            events = [stamp for stamp in chat_events.get(uid, []) if now - stamp < 60]
            if len(events) >= 10:
                return jsonify(error="Too many requests. Retry in a minute."), 429
            chat_events[uid] = events + [now]
        model = os.getenv("GEMINI_MODEL", "gemini-3.1-flash-lite").strip()
        if not model.startswith("gemini-") or not all(c.isalnum() or c in ".-" for c in model):
            return jsonify(error="Check the Gemini model configuration."), 503
        instruction = (
            "Answer only budgeting questions in the user's language. Keep replies brief and practical. "
            "Use rounded percentages only. Do not request personal data or promise returns. "
            "Optionally suggest a total savings_percent as a whole number from 0 to "
            "available_for_savings. Omit it when not relevant or there is no budget."
        )
        payload = {
            "systemInstruction": {"parts": [{"text": instruction}]},
            "contents": [{"role": "user", "parts": [
                {"text": json.dumps({"plan": context, "question": message}, ensure_ascii=False)}
            ]}],
            "generationConfig": {
                "maxOutputTokens": 1024,
                "responseMimeType": "application/json",
                "responseSchema": {
                    "type": "OBJECT",
                    "properties": {"reply": {"type": "STRING"}, "savings_percent": {"type": "INTEGER"}},
                    "required": ["reply"],
                },
            },
        }
        try:
            response = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": api_key}, json=payload, allow_redirects=False,
                timeout=min(60, max(1, float(os.getenv("GEMINI_TIMEOUT_SECONDS", "15")))),
            )
            if response.status_code == 429:
                return jsonify(error="Gemini quota reached. Check limits in Google AI Studio."), 429
            if response.status_code in (400, 401, 403, 404):
                return jsonify(error="Gemini rejected the request. Check the server key and model access."), 503
            response.raise_for_status()
            candidate = response.json()["candidates"][0]
            if candidate["finishReason"] != "STOP":
                raise ValueError
            result = json.loads(candidate["content"]["parts"][-1]["text"])
            reply = result["reply"]
            if not isinstance(reply, str) or not reply.strip() or api_key in reply:
                raise ValueError
            percent = result.get("savings_percent")
            goal = None
            if type(percent) is int and budget and 0 <= percent <= 100 and budget * percent <= available * 100:
                goal = (budget * percent + 50) // 100 / 100
        except requests.Timeout:
            return jsonify(error="Gemini timed out. Retry or continue manually."), 504
        except (requests.RequestException, KeyError, TypeError, ValueError, IndexError, OverflowError):
            return jsonify(error="Assistant unavailable. Retry or continue manually."), 503
        return jsonify(reply=reply.strip(), savings_goal=goal, configured=True)

    @app.get("/api/pipeline/runs")
    def api_pipeline_runs():
        user, error = require_user()
        if error:
            return error
        runs = g.db.execute(
            """SELECT id, status, records_in, records_out, error_count, started_at, finished_at
               FROM pipeline_runs WHERE user_id = ? ORDER BY id DESC LIMIT 10""",
            (user["id"],),
        ).fetchall()
        result = []
        for run in runs:
            item = dict(run)
            item["stages"] = [
                dict(stage) for stage in g.db.execute(
                    """SELECT stage_name, status, records_in, records_out, error_message, duration_ms
                       FROM pipeline_stage_logs WHERE run_id = ? ORDER BY id""",
                    (run["id"],),
                ).fetchall()
            ]
            result.append(item)
        return jsonify(runs=result)

    @app.get("/api/reports/export")
    def api_report_export():
        user, error = require_user()
        if error:
            return error
        rows = g.db.execute(
            """SELECT date, type, category, description, amount, recurring
               FROM transactions WHERE user_id = ? ORDER BY date DESC""",
            (user["id"],),
        ).fetchall()
        output = io.StringIO()
        writer = csv.writer(output)
        headers = ["date", "type", "category", "description", "amount", "recurring"]
        writer.writerow(headers)
        period = date.today().strftime("%Y-%m")
        income = 0.0
        expenses = 0.0
        for row in rows:
            values = [row[column] for column in headers]
            if [str(value).strip().casefold() for value in values] != [
                header.casefold() for header in headers
            ]:
                values[-1] = "Yes" if values[-1] else "No"
                writer.writerow(values)
                if str(values[0]).startswith(period):
                    if values[1] == "income":
                        income += float(values[4])
                    elif values[1] == "expense":
                        expenses += float(values[4])
        writer.writerow([])
        writer.writerow(["SUMMARY", "", "", f"Monthly Summary ({period})", "", ""])
        writer.writerow(["", "", "", "Income", f"{income:.2f}", ""])
        writer.writerow(["", "", "", "Expenses", f"{expenses:.2f}", ""])
        writer.writerow(["", "", "", "Available Balance", f"{income - expenses:.2f}", ""])
        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=budget-report.csv"},
        )

    @app.get("/api/reports/export.xlsx")
    def api_report_excel_export():
        user, error = require_user()
        if error:
            return error
        rows = g.db.execute(
            """SELECT date, type, category, description, amount, recurring
               FROM transactions WHERE user_id = ? ORDER BY date DESC""",
            (user["id"],),
        ).fetchall()
        workbook = Workbook()
        sheet = workbook.active
        sheet.title = "Transactions"
        headers = ["Date", "Type", "Category", "Description", "Amount (PHP)", "Recurring"]
        sheet.append(headers)
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="326B52")
        for row in rows:
            raw_date = str(row["date"]).strip()
            try:
                parsed_date = date.fromisoformat(raw_date)
                if parsed_date.year < 1900:
                    parsed_date = None
            except ValueError:
                parsed_date = None
            sheet.append([
                parsed_date,
                str(row["type"]),
                str(row["category"]),
                str(row["description"]),
                float(row["amount"]),
                "Yes" if row["recurring"] else "No",
            ])
            description = sheet.cell(sheet.max_row, 4)
            description.data_type = "s"
            description.alignment = Alignment(wrap_text=True)
            date_cell = sheet.cell(sheet.max_row, 1)
            date_cell.number_format = "MMM DD, YYYY"
            amount_cell = sheet.cell(sheet.max_row, 5)
            amount_cell.number_format = '₱#,##0.00;[Red]-₱#,##0.00'
        for column, width in {
            1: 22, 2: 14, 3: 24, 4: 48, 5: 28, 6: 12,
        }.items():
            sheet.column_dimensions[get_column_letter(column)].width = width
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = f"A1:F{sheet.max_row}"
        output = io.BytesIO()
        workbook.save(output)
        output.seek(0)
        filename = f"daybook-report-{date.today().isoformat()}.xlsx"
        return Response(
            output.getvalue(),
            mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    return app


app = create_app()

if __name__ == "__main__":
    app.run(
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "5001")),
        debug=os.getenv("FLASK_DEBUG", "false").lower() == "true",
    )
