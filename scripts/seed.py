import getpass
import os
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from pathlib import Path

from werkzeug.security import generate_password_hash

from app import CATEGORIES, create_app


def seed_database(database_path, password):
    if len(password) < 8:
        raise ValueError("The demo password must be at least 8 characters.")
    app = create_app({"DATABASE_PATH": database_path})
    today = date.today()
    password_hash = generate_password_hash(password)
    with closing(sqlite3.connect(app.config["DATABASE_PATH"])) as database:
        database.execute("PRAGMA foreign_keys = ON")
        for account_number in range(1, 21):
            email = f"demo{account_number:02d}@budget.local"
            existing = database.execute(
                "SELECT id FROM users WHERE email = ?", (email,)
            ).fetchone()
            if existing:
                continue
            cursor = database.execute(
                "INSERT INTO users (name, email, password_hash, role) VALUES (?, ?, ?, 'member')",
                (f"Demo Member {account_number:02d}", email, password_hash),
            )
            user_id = cursor.lastrowid
            examples = (
                ("Monthly allowance", "Income", "income", 18000.00, 0),
                ("Part-time pay", "Income", "income", 4500.00, 0),
                ("Market groceries", "Food & dining", "expense", 1250.50, 0),
                ("Bus and jeepney fare", "Transport", "expense", 185.00, 0),
                ("Internet plan", "Utilities", "expense", 799.00, 1),
                ("Course materials", "Education", "expense", 560.00, 0),
                ("Lunch with friends", "Food & dining", "expense", 320.00, 0),
                ("Household contribution", "Housing", "expense", 2500.00, 1),
                ("Pharmacy essentials", "Health", "expense", 240.00, 0),
                ("Weekend film", "Entertainment", "expense", 350.00, 0),
                ("Reusable water bottle", "Shopping", "expense", 420.00, 0),
                ("Electricity share", "Utilities", "expense", 630.00, 0),
                ("Mobile load", "Utilities", "expense", 150.00, 0),
                ("Ride to campus", "Transport", "expense", 105.00, 0),
                ("Notebook and pens", "Education", "expense", 185.00, 0),
                ("Vegetables and rice", "Food & dining", "expense", 480.00, 0),
                ("Dental checkup", "Health", "expense", 700.00, 0),
                ("Laundry", "Other", "expense", 180.00, 0),
                ("Freelance design", "Income", "income", 1250.00, 0),
                ("Savings jar", "Other", "expense", 500.00, 0),
            )
            for index, (description, category, kind, amount, recurring) in enumerate(examples):
                transaction_date = today - timedelta(days=(index * 2) % 25)
                database.execute(
                    """INSERT INTO transactions
                       (user_id, description, category, type, amount, date, recurring)
                       VALUES (?, ?, ?, ?, ?, ?, ?)""",
                    (
                        user_id, description, category, kind, amount,
                        transaction_date.isoformat(), recurring,
                    ),
                )
            expense_categories = [category for category in CATEGORIES if category != "Income"]
            for index in range(20):
                month = today.replace(day=1) - timedelta(days=(index // len(expense_categories)) * 32)
                period = month.strftime("%Y-%m")
                category = expense_categories[index % len(expense_categories)]
                database.execute(
                    """INSERT INTO budgets (user_id, category, period, amount)
                       VALUES (?, ?, ?, ?)""",
                    (user_id, category, period, 1500 + (index % 5) * 500),
                )
        database.commit()
        return {
            "users": database.execute("SELECT COUNT(*) FROM users").fetchone()[0],
            "transactions": database.execute("SELECT COUNT(*) FROM transactions").fetchone()[0],
            "budgets": database.execute("SELECT COUNT(*) FROM budgets").fetchone()[0],
        }


def main():
    database_path = os.getenv("DATABASE_PATH", str(Path("instance") / "budget_tracker.sqlite"))
    password = os.getenv("DEMO_PASSWORD") or getpass.getpass(
        "Set a password (8+ characters) for the demo accounts: "
    )
    counts = seed_database(database_path, password)
    print("Sample database is ready.")
    print(f"Users: {counts['users']} · Transactions: {counts['transactions']} · Budgets: {counts['budgets']}")
    print("Demo sign-in: demo01@budget.local (use the password you just provided).")


if __name__ == "__main__":
    main()
