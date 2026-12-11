import io
import sqlite3
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import requests

from app import create_app


class TestBudgetApi(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-key",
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
        invalid_create = self.client.post("/api/transactions", json=dict(body, amount=-1))
        self.assertEqual(invalid_create.status_code, 400)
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
        deleted = self.client.delete(f"/api/transactions/{identifier}")
        missing = self.client.put("/api/transactions/999", json=body)
        self.assertEqual(deleted.status_code, 204)
        self.assertEqual(missing.status_code, 404)

    def test_budget_create_duplicate_update_delete(self):
        body = {"category": "Food & dining", "period": "2026-12", "amount": 4000}
        created = self.client.post("/api/budgets", json=body)
        duplicate = self.client.post("/api/budgets", json=body)
        self.assertEqual(created.status_code, 201)
        self.assertEqual(duplicate.status_code, 409)
        identifier = created.json["budget"]["id"]
        updated = self.client.put(f"/api/budgets/{identifier}", json=dict(body, amount=4500))
        self.assertEqual(updated.status_code, 200)
        deleted = self.client.delete(f"/api/budgets/{identifier}")
        self.assertEqual(deleted.status_code, 204)

    def test_csv_import_runs_pipeline_and_rejects_invalid_row_atomically(self):
        valid_csv = b"description,category,type,amount,date,recurring\nCoffee,Food & dining,expense,95,2026-12-09,false\n"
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
        created = self.client.post("/api/transactions", json={
            "description": "Allowance", "category": "Income", "type": "income",
            "amount": 500, "date": "2026-12-09",
        })
        self.assertEqual(created.status_code, 201)
        export = self.client.get("/api/reports/export")
        history = self.client.get("/api/pipeline/runs")
        self.assertEqual(export.status_code, 200)
        self.assertIn("text/csv", export.content_type)
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.json["runs"][0]["status"], "done")


if __name__ == "__main__":
    unittest.main()
