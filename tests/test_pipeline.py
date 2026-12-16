import sqlite3
import tempfile
import unittest
from pathlib import Path

from database import initialize_database
from pipeline.run import PipelineError, acquire, analyze, clean, run_pipeline, validate


class TestTransactionPipeline(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "pipeline.sqlite"
        initialize_database(self.database_path)
        self.database = sqlite3.connect(self.database_path)
        self.database.row_factory = sqlite3.Row
        self.database.execute(
            "INSERT INTO users (name, email, password_hash) VALUES ('Test', 'pipeline@test.local', 'hash')"
        )
        self.user_id = self.database.execute("SELECT id FROM users").fetchone()["id"]
        self.record = {
            "description": "  Bus fare  ",
            "category": "Transport",
            "type": "expense",
            "amount": 42.238,
            "date": "2026-12-09",
            "recurring": False,
        }

    def tearDown(self):
        self.database.close()
        self.temporary_directory.cleanup()

    def test_acquire_copies_supported_records(self):
        acquired = acquire([self.record])
        self.assertEqual(acquired, [self.record])
        self.assertIsNot(acquired[0], self.record)

    def test_acquire_rejects_non_list_input(self):
        with self.assertRaises(TypeError):
            acquire("not a record list")

    def test_validate_accepts_positive_boundary_amount(self):
        record = dict(self.record, amount=0.01)
        self.assertEqual(validate([record]), [record])

    def test_validate_rejects_nonpositive_amount(self):
        with self.assertRaises(PipelineError):
            validate([dict(self.record, amount=0)])

    def test_validate_rejects_invalid_date(self):
        with self.assertRaises(PipelineError):
            validate([dict(self.record, date="not-a-date")])

    def test_clean_trims_text_and_removes_duplicate_records(self):
        duplicates = [dict(self.record), dict(self.record)]
        result = clean(duplicates)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["description"], "Bus fare")

    def test_clean_keeps_distinct_records(self):
        result = clean([self.record, dict(self.record, amount=50)])
        self.assertEqual(len(result), 2)

    def test_analyze_rounds_amount_and_normalizes_recurring_flag(self):
        result = analyze([self.record])
        self.assertEqual(result[0]["amount"], 42.24)
        self.assertIs(result[0]["recurring"], False)

    def test_run_pipeline_stores_records_and_stage_logs(self):
        identifiers = run_pipeline([self.record], self.user_id, self.database)
        self.database.commit()
        self.assertEqual(len(identifiers), 1)
        transaction = self.database.execute(
            "SELECT description, amount FROM transactions WHERE id = ?", identifiers
        ).fetchone()
        self.assertEqual(transaction["description"], "Bus fare")
        self.assertEqual(transaction["amount"], 42.24)
        stages = self.database.execute(
            "SELECT stage_name, status FROM pipeline_stage_logs ORDER BY id"
        ).fetchall()
        self.assertEqual([row["stage_name"] for row in stages], [
            "Acquire", "Validate", "Clean", "Analyze", "Store",
        ])
        self.assertTrue(all(row["status"] == "done" for row in stages))

    def test_failed_pipeline_writes_rejection_log_without_transaction(self):
        with self.assertRaises(PipelineError):
            run_pipeline([dict(self.record, amount=-1)], self.user_id, self.database)
        self.database.commit()
        run = self.database.execute("SELECT status FROM pipeline_runs").fetchone()
        stage = self.database.execute(
            """SELECT stage_name, status, error_message FROM pipeline_stage_logs
               WHERE status = 'failed'"""
        ).fetchone()
        count = self.database.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]
        self.assertEqual(run["status"], "failed")
        self.assertEqual(stage["stage_name"], "Validate")
        self.assertEqual(stage["status"], "failed")
        self.assertIn("greater than zero", stage["error_message"])
        self.assertEqual(count, 0)


if __name__ == "__main__":
    unittest.main()
