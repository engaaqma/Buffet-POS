"""Step 1 foundation tests for config_loader, schema.sql, and database transactions."""

from __future__ import annotations

import os
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

from config_loader import (
    BASE_DIR,
    get_db_config,
    get_smtp_config,
    load_settings,
    save_settings,
)
from database import (
    CreditLimitExceededError,
    DatabaseError,
    DatabaseManager,
    InsufficientBalanceError,
    ShiftStateError,
)


class _FakeCursor:
    def __init__(self, responses: list[tuple] | None = None) -> None:
        self.queries: list[tuple[str, tuple | None]] = []
        self._responses = list(responses or [])

    def execute(self, sql: str, params: tuple | None = None) -> None:
        self.queries.append((" ".join(sql.split()), params))

    def fetchone(self) -> tuple | None:
        if not self._responses:
            return None
        return self._responses.pop(0)

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class _FakeConnection:
    def __init__(self, responses: list[tuple] | None = None) -> None:
        self.cursor_obj = _FakeCursor(responses)
        self.committed = False
        self.rolled_back = False
        self.closed = False

    def cursor(self) -> _FakeCursor:
        return self.cursor_obj

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        self.closed = True


class TestStep1Foundation(unittest.TestCase):
    def test_settings_json_and_env_resolution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env"
            env_path.write_text(
                "TEST_DB_PW=secret123\nTEST_SMTP_PW=apppass456\n", encoding="utf-8"
            )
            settings_path = Path(tmp) / "settings.json"
            original = load_settings(BASE_DIR / "settings.json", env_path)
            original["database"]["password_env_var"] = "TEST_DB_PW"
            original["smtp_config"]["password_env_var"] = "TEST_SMTP_PW"
            save_settings(original, settings_path)

            os.environ.pop("TEST_DB_PW", None)
            os.environ.pop("TEST_SMTP_PW", None)
            loaded = load_settings(settings_path, env_path)

            db_cfg = get_db_config(loaded, require_password=True)
            smtp_cfg = get_smtp_config(loaded, require_password=True)
            self.assertEqual(db_cfg["password"], "secret123")
            self.assertEqual(smtp_cfg["sender_app_password"], "apppass456")
            self.assertEqual(loaded["printer"]["paper_width_mm"], 80)

    def test_schema_sql_contains_all_v11_tables_and_constraints(self) -> None:
        sql_text = (BASE_DIR / "sql" / "schema.sql").read_text(encoding="utf-8")
        for table in (
            "users",
            "products",
            "customers",
            "shifts",
            "invoices",
            "invoice_items",
            "customer_payments",
            "audit_logs",
        ):
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {table}", sql_text)
        self.assertIn("credit_limit", sql_text)
        self.assertIn("uq_one_open_shift_per_user", sql_text)
        self.assertIn("chk_credit_requires_customer", sql_text)
        self.assertIn("refund_shift_id", sql_text)

    def test_credit_invoice_rejects_limit_exceeded_and_rolls_back(self) -> None:
        # customer credit_limit=100, credit_balance=80, active=True -> total 30 exceeds 100
        fake_conn = _FakeConnection(responses=[(Decimal("100.00"), Decimal("80.00"), True)])
        db = DatabaseManager(
            settings=load_settings(BASE_DIR / "settings.json"),
            connection_factory=lambda: fake_conn,
        )
        with self.assertRaises(CreditLimitExceededError):
            db.create_invoice(
                shift_id=1,
                user_id=2,
                payment_type="آجل",
                customer_id=5,
                items=[{"product_id": 1, "custom_item_name": "شاي", "quantity": 2, "unit_price": "15.00"}],
            )
        self.assertTrue(fake_conn.rolled_back)
        self.assertFalse(fake_conn.committed)
        self.assertTrue(fake_conn.closed)

    def test_credit_invoice_commits_and_updates_balance(self) -> None:
        # SELECT customer -> limit=500, balance=100, active=True; INSERT invoice RETURNING 42
        fake_conn = _FakeConnection(
            responses=[(Decimal("500.00"), Decimal("100.00"), True), (42,)]
        )
        db = DatabaseManager(
            settings=load_settings(BASE_DIR / "settings.json"),
            connection_factory=lambda: fake_conn,
        )
        invoice_id = db.create_invoice(
            shift_id=1,
            user_id=2,
            payment_type="آجل",
            customer_id=5,
            items=[{"product_id": 1, "custom_item_name": "شاي", "quantity": 2, "unit_price": "15.00"}],
        )
        self.assertEqual(invoice_id, 42)
        self.assertTrue(fake_conn.committed)
        update_q = [q for q in fake_conn.cursor_obj.queries if "UPDATE customers" in q[0]]
        self.assertEqual(len(update_q), 1)
        self.assertEqual(update_q[0][1], (Decimal("130.00"), 5))

    def test_customer_payment_rejects_overpayment(self) -> None:
        fake_conn = _FakeConnection(responses=[(Decimal("50.00"),)])
        db = DatabaseManager(
            settings=load_settings(BASE_DIR / "settings.json"),
            connection_factory=lambda: fake_conn,
        )
        with self.assertRaises(InsufficientBalanceError):
            db.record_customer_payment(
                customer_id=5,
                shift_id=1,
                received_by_user_id=2,
                amount_paid="75.00",
            )
        self.assertTrue(fake_conn.rolled_back)

    def test_close_shift_reconciliation_math(self) -> None:
        # 1) SELECT opening_cash, status -> (100.00, 'مفتوحة')
        # 2) cash_sales -> (250.00,)
        # 3) cash_refunds -> (20.00,)
        # 4) cash_repayments -> (50.00,)
        # Expected = 100 + 250 + 50 - 20 = 380.00; actual = 375.00 -> variance = -5.00
        fake_conn = _FakeConnection(
            responses=[
                (Decimal("100.00"), "مفتوحة"),
                (Decimal("250.00"),),
                (Decimal("20.00"),),
                (Decimal("50.00"),),
            ]
        )
        db = DatabaseManager(
            settings=load_settings(BASE_DIR / "settings.json"),
            connection_factory=lambda: fake_conn,
        )
        summary = db.close_shift(shift_id=1, closed_by_user_id=2, actual_closing_cash="375.00")
        self.assertEqual(summary["expected_closing_cash"], Decimal("380.00"))
        self.assertEqual(summary["cash_variance"], Decimal("-5.00"))
        self.assertTrue(fake_conn.committed)

    def test_open_shift_rejects_duplicate_open_shift(self) -> None:
        fake_conn = _FakeConnection(responses=[(9,)])
        db = DatabaseManager(
            settings=load_settings(BASE_DIR / "settings.json"),
            connection_factory=lambda: fake_conn,
        )
        with self.assertRaises(ShiftStateError):
            db.open_shift(user_id=2, opening_cash="100.00")
        self.assertTrue(fake_conn.rolled_back)

    def test_invoice_requires_items(self) -> None:
        db = DatabaseManager(settings=load_settings(BASE_DIR / "settings.json"))
        with self.assertRaises(DatabaseError):
            db.create_invoice(shift_id=1, user_id=2, payment_type="نقد", items=[])


if __name__ == "__main__":
    unittest.main()
