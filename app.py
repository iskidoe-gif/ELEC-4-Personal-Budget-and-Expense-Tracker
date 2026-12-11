import csv
import io
import os
import sqlite3
from datetime import date
from pathlib import Path

import requests
from dotenv import load_dotenv
from flask import Flask, g, jsonify, render_template, request, Response, session
from werkzeug.security import check_password_hash, generate_password_hash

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
        return {
            "description": description,
            "category": category,
            "type": transaction_type,
            "amount": amount,
            "date": raw_date,
            "recurring": bool(data.get("recurring", False)),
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
        income = sum(row["amount"] for row in rows if row["type"] == "income")
        expenses = sum(row["amount"] for row in rows if row["type"] == "expense")
        category_totals = {}
        for row in rows:
            if row["type"] == "expense":
                category_totals[row["category"]] = (
                    category_totals.get(row["category"], 0) + row["amount"]
                )
        return jsonify(
            period=period,
            income=round(income, 2),
            expenses=round(expenses, 2),
            balance=round(income - expenses, 2),
            savings_rate=round((income - expenses) / income * 100, 1) if income else 0,
            category_totals=category_totals,
            transaction_count=len(rows),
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
        g.db.execute(
            """UPDATE transactions SET description = ?, category = ?, type = ?,
               amount = ?, date = ?, recurring = ? WHERE id = ? AND user_id = ?""",
            (
                item["description"], item["category"], item["type"], item["amount"],
                item["date"], int(item["recurring"]), transaction_id, user["id"],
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
        writer.writerow(["date", "type", "category", "description", "amount", "recurring"])
        writer.writerows([tuple(row) for row in rows])
        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": "attachment; filename=budget-report.csv"},
        )

    return app


app = create_app()

if __name__ == "__main__":
    app.run(
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", "5001")),
        debug=os.getenv("FLASK_DEBUG", "false").lower() == "true",
    )
