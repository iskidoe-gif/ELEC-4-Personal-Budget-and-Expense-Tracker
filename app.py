import calendar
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
from openpyxl.styles import Font, PatternFill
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

    @app.post("/api/plans/generate")
    def api_generate_plan():
        user, error = require_user()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="Send planning details as a JSON object."), 400
        plan_type = str(data.get("plan_type", "")).strip().lower()
        period = str(data.get("period", "")).strip()
        if plan_type not in ("yearly", "monthly", "daily"):
            return jsonify(error="Planning type must be yearly, monthly, or daily."), 400
        try:
            if plan_type == "yearly":
                if not period.isdigit() or len(period) != 4:
                    raise ValueError("Year must use YYYY format.")
                int(period)
            elif plan_type == "monthly":
                _validate_period(period)
            else:
                date.fromisoformat(period)
        except (ValueError, TypeError) as exc:
            return jsonify(error=str(exc) if str(exc) else "Enter a valid planning period."), 400

        try:
            expected_income = round(float(data.get("expected_income", 0) or 0), 2)
            expenses = round(float(data.get("expenses", 0) or 0), 2)
            savings_goal = round(float(data.get("savings_goal", 0) or 0), 2)
        except (TypeError, ValueError, OverflowError):
            return jsonify(error="Income, expenses, and savings goal must be valid amounts."), 400
        if min(expected_income, expenses, savings_goal) < 0:
            return jsonify(error="Planning amounts cannot be negative."), 400

        if expected_income == 0:
            if plan_type == "yearly":
                period_prefix = period
            elif plan_type == "monthly":
                period_prefix = period
            else:
                period_prefix = period[:7]
            row = g.db.execute(
                """SELECT type, amount FROM transactions
                   WHERE user_id = ? AND substr(date, 1, ?) = ?""",
                (user["id"], len(period_prefix), period_prefix),
            ).fetchall()
            expected_income = sum(float(r["amount"]) for r in row if r["type"] == "income")

        if expenses == 0:
            if plan_type == "yearly":
                period_prefix = period
            elif plan_type == "monthly":
                period_prefix = period
            else:
                period_prefix = period
            row = g.db.execute(
                """SELECT category, amount FROM transactions
                   WHERE user_id = ? AND substr(date, 1, ?) = ? AND type = 'expense'""",
                (user["id"], len(period_prefix), period_prefix),
            ).fetchall()
            expenses = sum(float(r["amount"]) for r in row)

        allocations = data.get("allocations")
        if not isinstance(allocations, dict):
            allocations = {}
        clean_allocations = {}
        for category, amount in allocations.items():
            if category in CATEGORIES and str(category) != "Income":
                try:
                    value = round(float(amount), 2)
                    if value > 0:
                        clean_allocations[str(category)] = value
                except (TypeError, ValueError, OverflowError):
                    continue

        budget = round(expected_income - expenses - savings_goal, 2)
        if not clean_allocations:
            remaining_allocation = max(expected_income - expenses - savings_goal, 0)
            clean_allocations = {
                "Essentials": round(remaining_allocation * 0.60, 2),
                "Flexible spending": round(remaining_allocation * 0.30, 2),
                "Savings": round(savings_goal, 2),
            }
        remaining = round(max(expected_income - expenses - savings_goal, 0), 2)
        recommendations = [
            "Keep savings separate before spending from the remaining budget.",
            "Review the plan against your actual records and adjust any estimate.",
            "Avoid commitments that exceed the remaining planned balance.",
        ]
        plan = {
            "plan_type": plan_type,
            "period": period,
            "title": f"{plan_type.title()} financial plan",
            "expected_income": expected_income,
            "budget": max(budget, 0),
            "expenses": expenses,
            "savings_goal": savings_goal,
            "remaining": remaining,
            "allocations": clean_allocations,
            "recommendations": recommendations,
            "chatbot_suggestions": [],
        }
        return jsonify(plan=plan)

    @app.route("/api/plans", methods=["GET", "POST"])
    def api_plans():
        user, error = require_user()
        if error:
            return error
        if request.method == "GET":
            rows = g.db.execute(
                """SELECT id, plan_type, period, title, expected_income, budget, expenses,
                          savings_goal, remaining, allocations, recommendations,
                          chatbot_suggestions, created_at, updated_at
                   FROM financial_plans WHERE user_id = ? ORDER BY updated_at DESC, id DESC""",
                (user["id"],),
            ).fetchall()
            plans = []
            for row in rows:
                item = dict(row)
                item["allocations"] = json.loads(item["allocations"] or "{}")
                item["recommendations"] = json.loads(item["recommendations"] or "[]")
                item["chatbot_suggestions"] = json.loads(item["chatbot_suggestions"] or "[]")
                plans.append(item)
            return jsonify(plans=plans)
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="Send a financial plan as a JSON object."), 400
        plan_type = str(data.get("plan_type", "")).strip().lower()
        period = str(data.get("period", "")).strip()
        if plan_type not in ("yearly", "monthly", "daily"):
            return jsonify(error="Planning type must be yearly, monthly, or daily."), 400
        if not period or len(period) > 20:
            return jsonify(error="Enter a valid planning period."), 400
        numeric_fields = ("expected_income", "budget", "expenses", "savings_goal", "remaining")
        values = {}
        try:
            for field in numeric_fields:
                values[field] = round(float(data.get(field, 0) or 0), 2)
        except (TypeError, ValueError, OverflowError):
            return jsonify(error="Plan amounts must be valid numbers."), 400
        if any(value < 0 for value in values.values()):
            return jsonify(error="Plan amounts cannot be negative."), 400
        allocations = data.get("allocations") if isinstance(data.get("allocations"), dict) else {}
        recommendations = data.get("recommendations") if isinstance(data.get("recommendations"), list) else []
        chatbot_suggestions = data.get("chatbot_suggestions") if isinstance(data.get("chatbot_suggestions"), list) else []
        title = str(data.get("title") or f"{plan_type.title()} financial plan").strip()[:120]
        cursor = g.db.execute(
            """INSERT INTO financial_plans
               (user_id, plan_type, period, title, expected_income, budget, expenses,
                savings_goal, remaining, allocations, recommendations, chatbot_suggestions)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id""",
            (user["id"], plan_type, period, title, values["expected_income"], values["budget"],
             values["expenses"], values["savings_goal"], values["remaining"],
             json.dumps(allocations), json.dumps(recommendations[:20]),
             json.dumps(chatbot_suggestions[:20]),
            ),
        )
        plan_id = cursor.fetchone()["id"]
        g.db.commit()
        return jsonify(plan={"id": plan_id, **data, "title": title}), 201

    @app.route("/api/plans/<int:plan_id>", methods=["GET", "PUT", "DELETE"])
    def api_plan(plan_id):
        user, error = require_user()
        if error:
            return error
        row = g.db.execute(
            "SELECT * FROM financial_plans WHERE id = ? AND user_id = ?", (plan_id, user["id"])
        ).fetchone()
        if row is None:
            return jsonify(error="Financial plan not found."), 404
        if request.method == "GET":
            item = dict(row)
            item["allocations"] = json.loads(item["allocations"] or "{}")
            item["recommendations"] = json.loads(item["recommendations"] or "[]")
            item["chatbot_suggestions"] = json.loads(item["chatbot_suggestions"] or "[]")
            return jsonify(plan=item)
        if request.method == "DELETE":
            g.db.execute("DELETE FROM financial_plans WHERE id = ? AND user_id = ?", (plan_id, user["id"]))
            g.db.commit()
            return "", 204
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="Send financial plan details as a JSON object."), 400
        fields = {}
        for field in ("title", "expected_income", "budget", "expenses", "savings_goal", "remaining"):
            if field in data:
                fields[field] = data[field]
        for field in ("expected_income", "budget", "expenses", "savings_goal", "remaining"):
            if field in fields:
                try:
                    fields[field] = round(float(fields[field]), 2)
                except (TypeError, ValueError, OverflowError):
                    return jsonify(error="Plan amounts must be valid numbers."), 400
                if fields[field] < 0:
                    return jsonify(error="Plan amounts cannot be negative."), 400
        fields["allocations"] = json.dumps(data.get("allocations", json.loads(row["allocations"] or "{}")))
        fields["recommendations"] = json.dumps(data.get("recommendations", json.loads(row["recommendations"] or "[]")))
        fields["chatbot_suggestions"] = json.dumps(data.get("chatbot_suggestions", json.loads(row["chatbot_suggestions"] or "[]")))
        g.db.execute(
            """UPDATE financial_plans SET title = ?, expected_income = ?, budget = ?, expenses = ?,
               savings_goal = ?, remaining = ?, allocations = ?, recommendations = ?,
               chatbot_suggestions = ?, updated_at = CURRENT_TIMESTAMP
               WHERE id = ? AND user_id = ?""",
            (
                str(fields.get("title", row["title"]))[:120],
                round(float(fields.get("expected_income", row["expected_income"]) or 0), 2),
                round(float(fields.get("budget", row["budget"]) or 0), 2),
                round(float(fields.get("expenses", row["expenses"]) or 0), 2),
                round(float(fields.get("savings_goal", row["savings_goal"]) or 0), 2),
                round(float(fields.get("remaining", row["remaining"]) or 0), 2),
                fields["allocations"], fields["recommendations"], fields["chatbot_suggestions"],
                plan_id, user["id"],
            ),
        )
        g.db.commit()
        updated = g.db.execute("SELECT * FROM financial_plans WHERE id = ? AND user_id = ?", (plan_id, user["id"])).fetchone()
        item = dict(updated)
        item["allocations"] = json.loads(item["allocations"] or "{}")
        item["recommendations"] = json.loads(item["recommendations"] or "[]")
        item["chatbot_suggestions"] = json.loads(item["chatbot_suggestions"] or "[]")
        return jsonify(plan=item)

    @app.post("/api/plans/chat")
    def api_plan_chat():
        user, error = require_user()
        if error:
            return error
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify(error="Send a chatbot question as a JSON object."), 400
        message = str(data.get("message", "")).strip()
        if not message or len(message) > 1200:
            return jsonify(error="Enter a question of 1 to 1200 characters."), 400
        api_key = os.getenv("OPENAI_API_KEY", "").strip()
        if not api_key:
            return jsonify(
                reply="The external chatbot is not configured. Your deterministic plan and manual workflow remain available.",
                suggestions=[
                    "Review your fixed expenses and savings goal.",
                    "Keep a daily spending limit below the remaining planned budget.",
                    "Revisit the plan after you add or edit transactions.",
                ],
                configured=False,
            )
        now = __import__("time").time()
        limiter_key = str(user["id"])
        events = getattr(app, "_chat_events", {})
        events[limiter_key] = [stamp for stamp in events.get(limiter_key, []) if now - stamp < 60]
        if len(events[limiter_key]) >= 10:
            return jsonify(error="Too many chatbot requests. Please wait before trying again."), 429
        events[limiter_key].append(now)
        app._chat_events = events
        context = {
            "available_balance": data.get("available_balance", 0),
            "plan_type": data.get("plan_type", ""),
            "period": data.get("period", ""),
            "expected_income": data.get("expected_income", 0),
            "expenses": data.get("expenses", 0),
            "savings_goal": data.get("savings_goal", 0),
        }
        prompt = (
            "You are a practical Daybook financial planning assistant. "
            "Give suggestions, not guaranteed outcomes or professional advice. "
            "Use only this authorized planning context: " + json.dumps(context) +
            "\nUser question: " + message
        )
        try:
            response = requests.post(
                "https://api.openai.com/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={"model": os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
                      "messages":[{"role":"system","content":"Be concise, practical, privacy-conscious, and relevant to personal budgeting."},
                                  {"role":"user","content":prompt}],
                      "temperature":0.3,"max_tokens":350},
                timeout=float(os.getenv("OPENAI_TIMEOUT_SECONDS", "15")),
            )
            response.raise_for_status()
            reply = response.json()["choices"][0]["message"]["content"].strip()
        except (requests.RequestException, KeyError, TypeError, ValueError, IndexError):
            return jsonify(error="The external chatbot is temporarily unavailable. Please use the manual plan.", configured=True), 503
        return jsonify(reply=reply, suggestions=[], configured=True)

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
        valid_count = 0
        for row in rows:
            raw_date = str(row["date"]).strip()
            try:
                parsed_date = date.fromisoformat(raw_date)
            except ValueError:
                continue
            sheet.append([
                parsed_date,
                str(row["type"]),
                str(row["category"]),
                str(row["description"]),
                float(row["amount"]),
                "Yes" if row["recurring"] else "No",
            ])
            valid_count += 1
            date_cell = sheet.cell(sheet.max_row, 1)
            date_cell.number_format = "MMM DD, YYYY"
            amount_cell = sheet.cell(sheet.max_row, 5)
            amount_cell.number_format = '₱#,##0.00;[Red]-₱#,##0.00'
        for column, width in {
            1: 16, 2: 12, 3: 20, 4: 36, 5: 18, 6: 12,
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
