import csv
import io
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import requests
from openpyxl import load_workbook

# Module import creates the default Flask app. Never initialize a configured remote database here.
with patch.dict("os.environ", DATABASE_URL="", DATABASE_PATH=":memory:"):
    import app as app_module
from app import (
    _advance_recurrence,
    _first_recurrence_after,
    _summarize_transaction_rows,
    create_app,
)


class TestRecursiveTransactionSummary(unittest.TestCase):
    def test_summary_combines_many_transaction_chunks(self):
        rows = (
            [{"type": "expense", "category": "Food & dining", "amount": 1} for _ in range(130)]
            + [{"type": "income", "category": "Income", "amount": 5} for _ in range(70)]
            + [{"type": "expense", "category": "Transport", "amount": 2} for _ in range(3)]
        )

        summary = _summarize_transaction_rows(rows)

        self.assertEqual(summary, {
            "income": 350,
            "expenses": 136,
            "category_totals": {"Food & dining": 130, "Transport": 6},
            "transaction_count": 203,
        })


class TestRecurrenceDateMath(unittest.TestCase):
    def test_recurrence_intervals_and_short_months(self):
        self.assertEqual(
            _advance_recurrence(date(2026, 12, 1), "weekly"),
            date(2026, 12, 8),
        )
        self.assertEqual(
            _advance_recurrence(date(2025, 1, 31), "monthly"),
            date(2025, 2, 28),
        )
        self.assertEqual(
            _advance_recurrence(
                date(2025, 2, 28), "monthly", date(2025, 1, 31)
            ),
            date(2025, 3, 31),
        )
        self.assertEqual(
            _advance_recurrence(date(2025, 1, 31), "quarterly"),
            date(2025, 4, 30),
        )
        self.assertEqual(
            _advance_recurrence(date(2024, 2, 29), "yearly"),
            date(2025, 2, 28),
        )
        self.assertEqual(
            _advance_recurrence(
                date(2025, 2, 28), "yearly", date(2024, 2, 29)
            ),
            date(2026, 2, 28),
        )
        self.assertEqual(
            _first_recurrence_after(
                date(2025, 1, 31), "monthly", date(2025, 3, 1)
            ),
            date(2025, 3, 31),
        )


class TestBudgetApi(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-key",
            "DATABASE_URL": None,
            "DATABASE_PATH": str(Path(self.temporary_directory.name) / "test.sqlite"),
        })
        self.client = self.app.test_client()
        self.register("member@example.test")

    def tearDown(self):
        self.temporary_directory.cleanup()

    def register(self, email="member@example.test"):
        return self.client.post("/api/register", json={
            "name": "Sample Member",
            "email": email,
            "password": "secure-test-password",
        })

    def test_engineering_comparison_is_a_separate_page(self):
        home = self.client.get("/")
        architecture = self.client.get("/architecture")
        comparison = self.client.get("/engineering-comparison")

        self.assertIn('href="/engineering-comparison"', home.get_data(as_text=True))
        self.assertEqual(architecture.status_code, 200)
        self.assertNotIn("AI slop", architecture.get_data(as_text=True))
        self.assertEqual(comparison.status_code, 200)
        self.assertIn("AI slop", comparison.get_data(as_text=True))
        self.assertIn("Engineered Daybook", comparison.get_data(as_text=True))

    def test_registration_hashes_password_and_returns_created(self):
        response = self.client.post("/api/register", json={
            "name": "New Member", "email": "new@example.test", "password": "long-enough-password",
        })
        self.assertEqual(response.status_code, 201)
        with self.app.test_request_context():
            import sqlite3
            database = sqlite3.connect(self.app.config["DATABASE_PATH"])
            password_hash = database.execute(
                "SELECT password_hash FROM users WHERE email = 'new@example.test'"
            ).fetchone()[0]
            database.close()
        self.assertNotEqual(password_hash, "long-enough-password")

    def test_registration_rejects_duplicate_email_and_malformed_json_shape(self):
        duplicate = self.register()
        malformed = self.client.post("/api/register", json=["not", "an", "object"])
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(malformed.status_code, 400)
        self.assertIn("error", malformed.json)

    def test_login_establishes_session_and_rejects_invalid_credentials(self):
        self.client.post("/api/logout")
        malformed = self.client.post("/api/login", json=["not", "an", "object"])
        invalid = self.client.post("/api/login", json={
            "email": "member@example.test",
            "password": "incorrect-password",
        })
        signed_in = self.client.post("/api/login", json={
            "email": "MEMBER@example.test",
            "password": "secure-test-password",
        })

        self.assertEqual(malformed.status_code, 400)
        self.assertEqual(invalid.status_code, 401)
        self.assertEqual(signed_in.status_code, 200)
        self.assertEqual(signed_in.json["user"]["name"], "Sample Member")
        self.assertNotIn("password_hash", signed_in.json["user"])
        self.assertTrue(self.client.get("/api/session").json["authenticated"])

        self.client.post("/api/logout")
        self.assertFalse(self.client.get("/api/session").json["authenticated"])

    def test_daily_history_zero_and_deficit(self):
        for day in ("01", "02"):
            self.client.post("/api/transactions", json=dict(description="Salary", category="Income",
                             type="income", date="2026-12-" + day, amount=100))
        data = dict(plan_type="daily", period="2026-12-02", fixed=25, obligations=15,
                    emergency=10, savings_goal=60, remaining=999)
        plan = self.client.post("/api/plans/generate", json=data).json["plan"]
        self.assertEqual(plan["expected_income"], 100)
        self.assertEqual(plan["remaining"], -10)
        data["expected_income"] = 0
        saved = self.client.post("/api/plans", json=data).json["plan"]
        self.assertEqual(saved["remaining"], -110)
        url = f"/api/plans/{saved['id']}"
        self.assertEqual(self.client.put(url, json={"remaining": 500}).json["plan"]["remaining"], -110)
        self.client.post("/api/logout")
        self.register("other@example.test")
        for method in ("get", "put", "delete"):
            self.assertEqual(getattr(self.client, method)(url).status_code, 404)

    def test_yearly_rounding_and_bad_inputs(self):
        data = dict(plan_type="yearly", period="2026", budget=100.01)
        plan = self.client.post("/api/plans/generate", json=data).json["plan"]
        self.assertEqual(len(plan["allocations"]), 12)
        self.assertEqual(sum(round(x*100) for x in plan["allocations"].values()), 10001)
        for bad in (dict(period="0000"), dict(expenses=-1), dict(budget="NaN"),
                    dict(savings_goal=0.001), dict(emergency="Infinity")):
            self.assertEqual(self.client.post("/api/plans", json=data | bad).status_code, 400)

    @patch.dict("os.environ", {"GEMINI_API_KEY": "test-secret"})
    @patch("app.requests.post")
    def test_chat_context_and_failures(self, post):
        data = dict(plan_type="monthly", period="2026-12", message="Review my savings",
                    budget=1234.56, expenses=100, goal="private-goal", available_balance="private-override")
        def send():
            return self.client.post("/api/plans/chat", json=data)
        response = post.return_value
        response.status_code = 200
        part = {"text": '{"reply":"Review","savings_percent":20}'}
        candidate = {"finishReason": "STOP", "content": {"parts": [part]}}
        response.json.return_value = {"candidates": [candidate]}
        self.assertEqual(send().json["savings_goal"], 246.91)
        self.assertIn("generativelanguage.googleapis.com/v1beta/models/", post.call_args.args[0])
        self.assertEqual(post.call_args.kwargs["headers"]["x-goog-api-key"], "test-secret")
        payload = str(post.call_args.kwargs["json"])
        for private in ("test-secret", "private-", "member@example.test", "1234.56", "2026-12"):
            self.assertNotIn(private, payload)
        self.assertEqual(self.client.get("/api/plans").json["plans"], [])
        part["text"] = '{"reply":"Review","savings_percent":99}'
        self.assertIsNone(send().json["savings_goal"])
        candidate["finishReason"] = "SAFETY"
        self.assertEqual(send().status_code, 503)
        response.status_code = 403
        self.assertEqual(send().status_code, 503)
        response.status_code = 200
        response.json.return_value = {}
        self.assertEqual(send().status_code, 503)
        response.status_code = 429
        self.assertEqual(send().status_code, 429)
        post.side_effect = requests.Timeout()
        self.assertEqual(send().status_code, 504)
        for _ in range(3):
            send()
        self.assertEqual(send().status_code, 429)
        self.assertEqual(post.call_count, 10)

    def test_financial_plans_generate_save_update_and_delete(self):
        generated = self.client.post("/api/plans/generate", json={
            "plan_type": "monthly",
            "period": "2026-12",
            "expected_income": 20000,
            "expenses": 8000,
            "savings_goal": 3000,
        })
        self.assertEqual(generated.status_code, 200)
        plan = generated.json["plan"]
        self.assertEqual(plan["remaining"], 9000)
        saved = self.client.post("/api/plans", json=plan)
        self.assertEqual(saved.status_code, 201)
        plan_id = saved.json["plan"]["id"]
        updated = self.client.put(f"/api/plans/{plan_id}", json={
            "title": "December edited plan",
            "savings_goal": 3500,
            "remaining": 8500,
        })
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json["plan"]["title"], "December edited plan")
        listed = self.client.get("/api/plans")
        self.assertEqual(listed.status_code, 200)
        self.assertEqual(len(listed.json["plans"]), 1)
        deleted = self.client.delete(f"/api/plans/{plan_id}")
        self.assertEqual(deleted.status_code, 204)

    def test_gemini_diagnostics_do_not_expose_credentials(self):
        for env, expected in [
            ({}, "missing"),
            ({"GEMINI_API_KEY": "  "}, "blank"),
            ({"GEMINI_API_KEY ": "private-value"}, "incorrect variable name"),
            ({"GEMINI_API_KEY": "private-value"}, "present"),
        ]:
            with patch.dict("os.environ", env, clear=True):
                self.assertEqual(app_module._gemini_key_status(), expected)

    def test_chatbot_without_credentials_returns_manual_fallback(self):
        with patch.dict("os.environ", {"GEMINI_API_KEY": ""}, clear=False):
            response = self.client.post("/api/plans/chat", json={
                "message": "How can I save more?",
                "plan_type": "monthly",
                "period": "2026-12",
            })
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.json["configured"])
        self.assertIn("server key: blank", response.json["reply"])
        self.assertIn("manual", response.json["reply"].lower())

    def test_excel_report_uses_date_and_currency_cell_types(self):
        self.client.post("/api/transactions", json={
            "description": "Excel lunch",
            "category": "Food & dining",
            "type": "expense",
            "amount": 125.50,
            "date": "2026-12-09",
        })
        response = self.client.get("/api/reports/export.xlsx")
        self.assertEqual(response.status_code, 200)
        self.assertIn("spreadsheetml", response.content_type)
        workbook = load_workbook(io.BytesIO(response.data), data_only=True)
        sheet = workbook["Transactions"]
        date_cell = sheet["A2"]
        amount_cell = sheet["E2"]
        self.assertIsInstance(date_cell.value, date)
        self.assertEqual(date_cell.number_format, "MMM DD, YYYY")
        self.assertIn("₱", amount_cell.number_format)
        self.assertGreater(sheet.column_dimensions["A"].width, 12)

    def test_private_api_requires_sign_in(self):
        self.client.post("/api/logout")
        response = self.client.get("/api/transactions")
        self.assertEqual(response.status_code, 401)
        self.assertIn("error", response.json)

    def test_member_data_is_isolated_across_transactions_budgets_and_reports(self):
        period = date.today().strftime("%Y-%m")
        transaction = self.client.post("/api/transactions", json={
            "description": "Private test expense",
            "category": "Food & dining",
            "type": "expense",
            "amount": 25,
            "date": date.today().isoformat(),
        })
        budget = self.client.post("/api/budgets", json={
            "category": "Food & dining",
            "period": period,
            "amount": 300,
        })
        self.assertEqual(transaction.status_code, 201)
        self.assertEqual(budget.status_code, 201)

        other_client = self.app.test_client()
        registered = other_client.post("/api/register", json={
            "name": "Other Test Member",
            "email": "other-member@example.test",
            "password": "another-secure-password",
        })
        self.assertEqual(registered.status_code, 201)
        transaction_id = transaction.json["transaction"]["id"]

        self.assertEqual(other_client.get("/api/transactions").json["transactions"], [])
        self.assertEqual(
            other_client.get(f"/api/transactions/{transaction_id}").status_code, 404
        )
        self.assertEqual(
            other_client.get(f"/api/budgets?period={period}").json["budgets"], []
        )
        self.assertEqual(
            other_client.get(f"/api/summary?period={period}").json["expenses"], 0
        )
        self.assertNotIn(
            "Private test expense",
            other_client.get("/api/reports/export").get_data(as_text=True),
        )

    def test_transaction_create_update_delete_and_summary(self):
        body = {
            "description": "Lunch",
            "category": "Food & dining",
            "type": "expense",
            "amount": 120,
            "date": "2026-12-09",
        }
        created = self.client.post("/api/transactions", json=body)
        self.assertEqual(created.status_code, 201)
        identifier = created.json["transaction"]["id"]
        retrieved = self.client.get(f"/api/transactions/{identifier}")
        self.assertEqual(retrieved.status_code, 200)
        self.assertEqual(retrieved.json["transaction"]["description"], "Lunch")
        self.assertEqual(self.client.get("/api/summary?period=2026-12").json["balance"], -120)
        invalid_create = self.client.post("/api/transactions", json=dict(body, amount=-1))
        self.assertEqual(invalid_create.status_code, 400)
        self.assertIn("error", invalid_create.json)
        transactions = self.client.get("/api/transactions").json["transactions"]
        self.assertEqual([transaction["id"] for transaction in transactions], [identifier])
        rejected_run = self.client.get("/api/pipeline/runs").json["runs"][0]
        self.assertEqual(rejected_run["status"], "failed")
        self.assertEqual(rejected_run["stages"][0]["stage_name"], "Validate")
        invalid = self.client.put(f"/api/transactions/{identifier}", json=dict(body, amount=-1))
        self.assertEqual(invalid.status_code, 400)
        self.assertIn("error", invalid.json)
        updated = self.client.put(f"/api/transactions/{identifier}", json=dict(body, amount=240))
        self.assertEqual(updated.status_code, 200)
        summary = self.client.get("/api/summary?period=2026-12")
        self.assertEqual(summary.json["expenses"], 240)
        self.assertEqual(summary.json["balance"], -240)
        deleted = self.client.delete(f"/api/transactions/{identifier}")
        missing = self.client.put("/api/transactions/999", json=body)
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(self.client.get("/api/summary?period=2026-12").json["balance"], 0)

    def test_due_recurring_transactions_are_caught_up_once(self):
        today = date.today()
        start = today - timedelta(days=14)
        created = self.client.post("/api/transactions", json={
            "description": "Weekly allowance",
            "category": "Income",
            "type": "income",
            "amount": 500,
            "date": start.isoformat(),
            "recurring": True,
            "recurrence_frequency": "weekly",
        })
        self.assertEqual(created.status_code, 201, created.json)
        self.assertEqual(created.json["transaction"]["recurrence_frequency"], "weekly")

        first_read = self.client.get("/api/transactions").json["transactions"]
        second_read = self.client.get("/api/transactions").json["transactions"]
        expected_dates = {
            start.isoformat(),
            (start + timedelta(days=7)).isoformat(),
            today.isoformat(),
        }
        self.assertEqual(len(first_read), 3)
        self.assertEqual(len(second_read), 3)
        self.assertEqual({row["date"] for row in first_read}, expected_dates)
        generated = [row for row in first_read if row["recurrence_parent_id"] is not None]
        self.assertEqual(len(generated), 2)
        self.assertTrue(all(row["recurring"] for row in generated))

    def test_recurring_transaction_rejects_unknown_frequency(self):
        response = self.client.post("/api/transactions", json={
            "description": "Bad schedule",
            "category": "Housing",
            "type": "expense",
            "amount": 100,
            "date": date.today().isoformat(),
            "recurring": True,
            "recurrence_frequency": "daily",
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("schedule", response.json["error"])

    def test_recurring_schedule_can_be_stopped_by_updating_its_source(self):
        body = {
            "description": "Monthly rent",
            "category": "Housing",
            "type": "expense",
            "amount": 1000,
            "date": date.today().isoformat(),
            "recurring": True,
            "recurrence_frequency": "monthly",
        }
        created = self.client.post("/api/transactions", json=body)
        transaction_id = created.json["transaction"]["id"]
        stopped = self.client.put(
            f"/api/transactions/{transaction_id}",
            json=dict(body, recurring=False, recurrence_frequency=None),
        )
        self.assertEqual(stopped.status_code, 200)
        self.assertIsNone(stopped.json["transaction"]["recurrence_frequency"])
        self.assertIsNone(stopped.json["transaction"]["recurrence_next_date"])

    def test_transactions_are_isolated_between_members(self):
        body = {
            "description": "Member expense",
            "category": "Food & dining",
            "type": "expense",
            "amount": 120,
            "date": "2026-12-09",
        }
        created = self.client.post("/api/transactions", json=body)
        self.assertEqual(created.status_code, 201)
        transaction = created.json["transaction"]
        path = f"/api/transactions/{transaction['id']}"

        other_member = self.app.test_client()
        registered = other_member.post("/api/register", json={
            "name": "Other Member",
            "email": "other@example.test",
            "password": "secure-test-password",
        })
        self.assertEqual(registered.status_code, 201)
        self.assertEqual(other_member.get("/api/transactions").json["transactions"], [])

        responses = {
            "GET": other_member.get(path),
            "PUT": other_member.put(path, json=dict(body, amount=240)),
            "DELETE": other_member.delete(path),
        }
        for method, response in responses.items():
            with self.subTest(method=method):
                self.assertEqual(response.status_code, 404)
                self.assertIn("error", response.json)

        self.assertEqual(self.client.get(path).json["transaction"], transaction)

    def test_budget_create_duplicate_update_delete(self):
        body = {"category": "Food & dining", "period": "2026-12", "amount": 4000}
        created = self.client.post("/api/budgets", json=body)
        duplicate = self.client.post("/api/budgets", json=body)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(duplicate.status_code, 409)
        identifier = created.json["budget"]["id"]
        updated = self.client.put(f"/api/budgets/{identifier}", json=dict(body, amount=4500))
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json["budget"]["amount"], 4500)
        deleted = self.client.delete(f"/api/budgets/{identifier}")
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(self.client.get("/api/budgets?period=2026-12").json["budgets"], [])

    def test_budget_spending_matches_member_category_month_and_expense_type(self):
        other_client = self.app.test_client()
        self.assertEqual(other_client.post("/api/register", json={
            "name": "Other Member", "email": "other@example.test",
            "password": "another-test-password",
        }).status_code, 201)
        for client, description, category, kind, amount, day in (
            (self.client, "December lunch", "Food & dining", "expense", 120, "2026-12-10"),
            (self.client, "December snack", "Food & dining", "expense", 30, "2026-12-11"),
            (self.client, "Lunch refund", "Food & dining", "income", 50, "2026-12-11"),
            (self.client, "November lunch", "Food & dining", "expense", 80, "2026-11-30"),
            (self.client, "December fare", "Transport", "expense", 40, "2026-12-11"),
            (other_client, "Other member lunch", "Food & dining", "expense", 999, "2026-12-11"),
        ):
            response = client.post("/api/transactions", json={
                "description": description, "category": category, "type": kind,
                "amount": amount, "date": day,
            })
            self.assertEqual(response.status_code, 201, response.json)

        body = {"category": "Food & dining", "period": "2026-12", "amount": 4000}
        created = self.client.post("/api/budgets", json=body)
        self.assertEqual(created.status_code, 201)
        budget = created.json["budget"]
        self.assertEqual(budget["spent"], 150)
        url = f'/api/budgets/{budget["id"]}'
        listed = self.client.get("/api/budgets?period=2026-12")
        self.assertEqual(len(listed.json["budgets"]), 1)
        self.assertEqual(listed.json["budgets"][0]["id"], budget["id"])
        self.assertEqual(listed.json["budgets"][0]["spent"], 150)

        self.assertEqual(other_client.put(url, json=body).status_code, 404)
        self.assertEqual(other_client.delete(url).status_code, 404)
        other_budget = other_client.post("/api/budgets", json=body)
        self.assertEqual(other_budget.status_code, 201)
        self.assertEqual(other_budget.json["budget"]["spent"], 999)

        updated = self.client.put(url, json=dict(body, period="2026-11"))
        self.assertEqual(updated.status_code, 200)
        self.assertEqual(updated.json["budget"]["spent"], 80)

        for client, expected in (
            (self.client, {"December lunch", "December snack", "Lunch refund",
                           "November lunch", "December fare"}),
            (other_client, {"Other member lunch"}),
        ):
            exported = client.get("/api/reports/export")
            self.assertEqual(exported.status_code, 200)
            rows = list(csv.DictReader(io.StringIO(exported.get_data(as_text=True))))
            self.assertCountEqual(
                [row["description"] for row in rows if row["date"] not in ("", "SUMMARY")],
                expected,
            )

    def test_budget_rejects_invalid_fields_and_summary_rejects_invalid_period(self):
        body = {"category": "Food & dining", "period": "2026-12", "amount": 4000}
        created = self.client.post("/api/budgets", json=body)
        self.assertEqual(created.status_code, 201)
        url = f'/api/budgets/{created.json["budget"]["id"]}'
        original_budgets = self.client.get("/api/budgets?period=2026-12").json["budgets"]
        for field, value in (
            ("category", "Income"), ("category", "Unknown"), ("period", "2026-13"),
            ("period", "2026-1"), ("amount", 0), ("amount", "bad"), ("amount", 10**400),
        ):
            with self.subTest(field=field, value=value):
                invalid = dict(body, **{field: value})
                for result in (
                    self.client.post("/api/budgets", json=invalid),
                    self.client.put(url, json=invalid),
                ):
                    self.assertEqual(result.status_code, 400)
                    self.assertIn("error", result.json)
        for endpoint in ("/api/budgets", "/api/summary"):
            response = self.client.get(endpoint, query_string={"period": "2026-13"})
            self.assertEqual(response.status_code, 400)
            self.assertIn("error", response.json)
        self.assertEqual(
            self.client.get("/api/budgets?period=2026-12").json["budgets"],
            original_budgets,
        )

    def test_monthly_summary_includes_expense_categories_and_handles_no_income(self):
        for description, kind, category, amount, day in (
            ("Allowance", "income", "Income", 500, "2026-12-01"),
            ("Lunch", "expense", "Food & dining", 100, "2026-12-02"),
            ("Fare", "expense", "Transport", 50, "2026-12-03"),
            ("Prior fare", "expense", "Transport", 25, "2026-11-30"),
        ):
            response = self.client.post("/api/transactions", json={
                "description": description, "category": category, "type": kind,
                "amount": amount, "date": day,
            })
            self.assertEqual(response.status_code, 201, response.json)
        for month, income, expenses, balance, savings, totals, count in (
            ("2026-12", 500, 150, 350, 70, {"Food & dining": 100, "Transport": 50}, 3),
            ("2026-11", 0, 25, -25, 0, {"Transport": 25}, 1),
        ):
            with self.subTest(month=month):
                response = self.client.get("/api/summary", query_string={"period": month})
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json, {
                    "period": month, "income": income, "expenses": expenses,
                    "balance": balance, "savings_rate": savings, "category_totals": totals,
                    "transaction_count": count,
                })

    def test_csv_import_runs_pipeline_and_rejects_invalid_row_atomically(self):
        valid_csv = (
            b"date,type,category,description,amount,recurring\n"
            b"2026-12-09,expense,Food & dining,Coffee,95,false\n"
            b"SUMMARY,,,,,\n,,,Income,95.00,\n"
        )
        response = self.client.post(
            "/api/transactions/import",
            data={"file": (io.BytesIO(valid_csv), "transactions.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["imported"], 1)
        invalid_csv = b"description,category,type,amount,date\nBad,Food & dining,expense,-1,2026-12-09\n"
        rejected = self.client.post(
            "/api/transactions/import",
            data={"file": (io.BytesIO(invalid_csv), "bad.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("no records were saved", rejected.json["error"])
        runs = self.client.get("/api/pipeline/runs").json["runs"]
        self.assertEqual(runs[0]["status"], "failed")
        self.assertEqual(runs[0]["stages"][0]["stage_name"], "Validate")
        transactions = self.client.get("/api/transactions").json["transactions"]
        self.assertEqual(len(transactions), 1)

    def test_csv_import_stores_recurring_schedule(self):
        csv_content = (
            "description,category,type,amount,date,recurring,recurrence_frequency\n"
            f"Monthly rent,Housing,expense,1000,{date.today().isoformat()},true,monthly\n"
        ).encode()
        response = self.client.post(
            "/api/transactions/import",
            data={"file": (io.BytesIO(csv_content), "recurring.csv")},
            content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 201, response.json)
        transaction = self.client.get("/api/transactions").json["transactions"][0]
        self.assertEqual(transaction["recurrence_frequency"], "monthly")
        self.assertIsNotNone(transaction["recurrence_next_date"])

    def test_csv_import_accepts_exactly_500_records_at_one_megabyte_boundary(self):
        header = "description,category,type,amount,date,recurring,padding\n"
        row_template = "Boundary {index},Food & dining,expense,{amount},2026-12-09,false,"
        rows = [
            row_template.format(index=index, amount=index + 0.01)
            for index in range(499)
        ]
        rows.append("Boundary 499,Food & dining,expense,499.01,2026-12-09,false,")
        csv_text = header + "\n".join(rows) + "\n"
        padding_length = 1_000_000 - len(csv_text.encode("utf-8"))
        self.assertGreaterEqual(padding_length, 0)
        padding_per_row, padding_remainder = divmod(padding_length, len(rows))
        padded_rows = [
            row + (" " * padding_per_row)
            for row in rows
        ]
        padded_rows[-1] += " " * padding_remainder
        exact_csv = (header + "\n".join(padded_rows) + "\n").encode("utf-8")
        self.assertEqual(len(exact_csv), 1_000_000)

        response = self.client.post(
            "/api/transactions/import",
            data={"file": (io.BytesIO(exact_csv), "boundary.csv")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["imported"], 500)
        self.assertEqual(len(self.client.get("/api/transactions").json["transactions"]), 500)

    def test_csv_import_rejects_more_than_500_records_atomically(self):
        lines = ["description,category,type,amount,date,recurring"]
        lines.extend(
            f"Boundary {index},Food & dining,expense,{index + 1},2026-12-09,false"
            for index in range(501)
        )
        oversized_csv = ("\n".join(lines) + "\n").encode("utf-8")

        response = self.client.post(
            "/api/transactions/import",
            data={"file": (io.BytesIO(oversized_csv), "too-many.csv")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 413)
        self.assertIn("at most 500", response.json["error"])
        self.assertEqual(self.client.get("/api/transactions").json["transactions"], [])

    def test_csv_import_rejects_content_over_one_megabyte(self):
        csv_text = (
            b"description,category,type,amount,date\n"
            + b"Boundary,Food & dining,expense,1,2026-12-09,"
            + (b"x" * 1_000_000)
        )

        response = self.client.post(
            "/api/transactions/import",
            data={"file": (io.BytesIO(csv_text), "oversized.csv")},
            content_type="multipart/form-data",
        )

        self.assertEqual(response.status_code, 413)
        self.assertIn("smaller than 1 MB", response.json["error"])
        self.assertEqual(self.client.get("/api/transactions").json["transactions"], [])

    @patch("app.requests.get")
    def test_exchange_service_fetches_and_caches_rate(self, request_get):
        response = Mock()
        response.json.return_value = {"rates": {"PHP": 57.25}}
        request_get.return_value = response
        result = self.client.get("/api/exchange-rate?amount=10")
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json["converted"], 572.5)
        self.assertFalse(result.json["cached"])
        cached = self.client.get("/api/exchange-rate?amount=2")
        self.assertTrue(cached.json["cached"])
        self.assertEqual(cached.json["converted"], 114.5)
        request_get.assert_called_once()

    @patch("app.requests.get", side_effect=requests.Timeout)
    def test_exchange_service_failure_is_friendly(self, _request_get):
        result = self.client.get("/api/exchange-rate?amount=10")
        self.assertEqual(result.status_code, 503)
        self.assertIn("error", result.json)

    @patch("app.requests.get", side_effect=requests.Timeout)
    def test_exchange_service_uses_saved_rate_when_refresh_fails(self, _request_get):
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        database = sqlite3.connect(self.app.config["DATABASE_PATH"])
        database.execute(
            """INSERT INTO exchange_cache (base, quote, rate, fetched_at)
               VALUES ('USD', 'PHP', ?, ?)""",
            (58.5, yesterday),
        )
        database.commit()
        database.close()

        result = self.client.get("/api/exchange-rate?amount=2")

        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json["rate"], 58.5)
        self.assertEqual(result.json["converted"], 117)
        self.assertTrue(result.json["cached"])
        self.assertIn("last saved rate", result.json["notice"])

    def test_export_and_pipeline_history(self):
        today = date.today().isoformat()
        created = self.client.post("/api/transactions", json={
            "description": "Allowance", "category": "Income", "type": "income",
            "amount": 500, "date": today,
        })
        self.assertEqual(created.status_code, 201)
        expense = self.client.post("/api/transactions", json={
            "description": "Lunch", "category": "Food & dining", "type": "expense",
            "amount": 125, "date": today,
        })
        self.assertEqual(expense.status_code, 201)
        export = self.client.get("/api/reports/export")
        history = self.client.get("/api/pipeline/runs")
        self.assertEqual(export.status_code, 200)
        self.assertIn("text/csv", export.content_type)
        content = export.get_data(as_text=True)
        rows = list(csv.DictReader(io.StringIO(content)))
        transaction_rows = [row for row in rows if row["date"] not in ("", "SUMMARY")]
        self.assertCountEqual([row["description"] for row in transaction_rows], ["Allowance", "Lunch"])
        self.assertEqual(
            {row["description"]: row["recurring"] for row in transaction_rows},
            {"Allowance": "No", "Lunch": "No"},
        )
        summary = {
            row[3]: row[4]
            for row in csv.reader(io.StringIO(content))
            if len(row) >= 5 and row[3] in ("Income", "Expenses", "Available Balance")
        }
        self.assertEqual(summary, {"Income": "500.00", "Expenses": "125.00", "Available Balance": "375.00"})
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json["runs"][0]["status"], "done")

    def test_report_export_reads_postgres_dict_rows_by_column_name(self):
        open_database = app_module.open_database
        exported_row = {
            "date": date.today().isoformat(),
            "type": "income",
            "category": "Income",
            "description": "Allowance",
            "amount": 500,
            "recurring": 1,
        }

        class DictRowDatabase:
            def __init__(self, database):
                self.database = database

            def execute(self, query, parameters=()):
                if "SELECT date, type, category, description, amount, recurring" in query:
                    return Mock(fetchall=lambda: [exported_row])
                return self.database.execute(query, parameters)

            def close(self):
                self.database.close()

        with patch.object(
            app_module,
            "open_database",
            side_effect=lambda target: DictRowDatabase(open_database(target)),
        ):
            response = self.client.get("/api/reports/export")

        rows = list(csv.DictReader(io.StringIO(response.get_data(as_text=True))))
        self.assertEqual(response.status_code, 200)
        transaction_rows = [row for row in rows if row["date"] not in ("", "SUMMARY")]
        self.assertEqual([row["description"] for row in transaction_rows], ["Allowance"])
        self.assertEqual(transaction_rows[0]["recurring"], "Yes")
        summary = {
            row[3]: row[4]
            for row in csv.reader(io.StringIO(response.get_data(as_text=True)))
            if len(row) >= 5 and row[3] in ("Income", "Expenses", "Available Balance")
        }
        self.assertEqual(summary, {"Income": "500.00", "Expenses": "0.00", "Available Balance": "500.00"})

    def test_report_export_omits_duplicate_header_records(self):
        user = self.client.get("/api/session").json["user"]
        database = sqlite3.connect(self.app.config["DATABASE_PATH"])
        database.execute("PRAGMA ignore_check_constraints = ON")
        database.execute(
            """INSERT INTO transactions
               (user_id, description, category, type, amount, date, recurring)
               VALUES (?, 'description', 'category', 'type', 'amount', 'date', 'recurring')""",
            (user["id"],),
        )
        database.commit()
        database.close()

        response = self.client.get("/api/reports/export")
        rows = list(csv.reader(io.StringIO(response.get_data(as_text=True))))

        self.assertEqual(rows[0], ["date", "type", "category", "description", "amount", "recurring"])
        self.assertEqual(
            {row[3]: row[4] for row in rows if len(row) >= 5 and row[3] in ("Income", "Expenses", "Available Balance")},
            {"Income": "0.00", "Expenses": "0.00", "Available Balance": "0.00"},
        )


if __name__ == "__main__":
    unittest.main()
