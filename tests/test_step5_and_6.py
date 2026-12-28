"""Step 5 and Step 6 tests for admin/customer DB operations and Flask Web Admin."""

from __future__ import annotations

import os
import unittest
from datetime import datetime
from decimal import Decimal
from unittest.mock import patch

from config_loader import BASE_DIR, load_settings
from database import DatabaseManager
from permissions import AuthService, get_effective_permissions, hash_pin
from web_admin.app import create_app


class _FakeCursor:
    def __init__(
        self,
        one_responses: list[tuple | None] | None = None,
        all_responses: list[list[tuple]] | None = None,
    ) -> None:
        self.queries: list[tuple[str, tuple | None]] = []
        self._ones = list(one_responses or [])
        self._alls = list(all_responses or [])

    def execute(self, sql: str, params: tuple | None = None) -> None:
        self.queries.append((" ".join(sql.split()), params))

    def fetchone(self) -> tuple | None:
        return self._ones.pop(0) if self._ones else None

    def fetchall(self) -> list[tuple]:
        return self._alls.pop(0) if self._alls else []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class _FakeConnection:
    def __init__(
        self,
        one_responses: list[tuple | None] | None = None,
        all_responses: list[list[tuple]] | None = None,
    ) -> None:
        self.cursor_obj = _FakeCursor(one_responses, all_responses)
        self.committed = False
        self.rolled_back = False

    def cursor(self) -> _FakeCursor:
        return self.cursor_obj

    def commit(self) -> None:
        self.committed = True

    def rollback(self) -> None:
        self.rolled_back = True

    def close(self) -> None:
        return None


class _StubNotifier:
    def __init__(self) -> None:
        self.alerts: list[tuple[str, str]] = []
        self.reports_triggered = 0

    def send_admin_login_alert(self, username: str, role: str) -> None:
        self.alerts.append((username, role))

    def send_monthly_comprehensive_report(self, force: bool = False) -> None:
        self.reports_triggered += 1


class _StubPriceManager:
    def __init__(self) -> None:
        self.products = [
            {
                "product_id": 1,
                "product_name": "شاي عدني",
                "category": "مشروبات",
                "unit_price": Decimal("250.00"),
                "is_available": True,
            }
        ]

    def fetch_products_from_db(self):
        return list(self.products)

    def add_product(self, actor, product_name, category, unit_price):
        self.products.append(
            {
                "product_id": 2,
                "product_name": product_name,
                "category": category,
                "unit_price": Decimal(str(unit_price)),
                "is_available": True,
            }
        )
        return 2

    def update_product_price(self, actor, product_id, new_price, is_available=True):
        for p in self.products:
            if p["product_id"] == product_id:
                p["unit_price"] = Decimal(str(new_price))
                p["is_available"] = is_available


class TestStep5And6(unittest.TestCase):
    def test_customer_creation_limit_update_and_audit_logs_query(self) -> None:
        fake_conn = _FakeConnection(
            one_responses=[(15,)],
            all_responses=[
                [
                    (
                        1,
                        datetime(2026, 12, 11, 11, 0),
                        "admin",
                        "CUSTOMER_CREATE",
                        "customers",
                        15,
                        {"customer_name": "شركة النور"},
                        "POS-PC",
                    )
                ]
            ],
        )
        db = DatabaseManager(
            settings=load_settings(BASE_DIR / "settings.json"),
            connection_factory=lambda: fake_conn,
        )
        cust_id = db.create_customer(
            actor_user_id=1,
            customer_name="شركة النور",
            phone="777123456",
            credit_limit="5000.00",
        )
        self.assertEqual(cust_id, 15)
        db.update_customer_credit_limit(1, 15, "7500.00")
        logs = db.get_recent_audit_logs(50)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["action_type"], "CUSTOMER_CREATE")

    def test_flask_web_admin_auth_permissions_and_routes(self) -> None:
        settings = load_settings(BASE_DIR / "settings.json")
        sup_pin = hash_pin("1234")
        acc_pin = hash_pin("5678")

        conns = [
            # 1) Supervisor login
            _FakeConnection(one_responses=[(1, "admin", "المشرف", "supervisor", sup_pin, {}, True)]),
            # 2) Dashboard: get_sales_report, get_credit_ledger_report (2 queries), get_item_movement_report
            _FakeConnection(all_responses=[[(10, datetime(2026, 12, 11, 9, 0), "أحمد", "نقد", "—", Decimal("500.00"), "مكتملة")]]),
            _FakeConnection(all_responses=[[(1, "خالد", "777", Decimal("1000.00"), Decimal("200.00"), True)], []]),
            _FakeConnection(all_responses=[[("شاي عدني", "مشروبات", 2, Decimal("500.00"))]]),
            # 3) Export CSV
            _FakeConnection(all_responses=[[(10, datetime(2026, 12, 11, 9, 0), "أحمد", "نقد", "—", Decimal("500.00"), "مكتملة")]]),
            # 4) Users list
            _FakeConnection(all_responses=[[(1, "admin", "المشرف", "supervisor", True, datetime(2026, 12, 1))]]),
            # 5) Audit logs
            _FakeConnection(all_responses=[[(1, datetime(2026, 12, 11, 10, 0), "admin", "LOGIN_SUCCESS", "users", 1, {}, "PC")]]),
            # 6) Accountant login (has can_view_reports, NOT can_edit_master_prices)
            _FakeConnection(one_responses=[(2, "acc", "المحاسب", "accountant", acc_pin, {}, True)]),
        ]
        db = DatabaseManager(settings=settings, connection_factory=lambda: conns.pop(0))
        notifier = _StubNotifier()
        price_mgr = _StubPriceManager()
        os.environ["FLASK_SECRET_KEY"] = "test-flask-secret"
        app = create_app(db=db, settings=settings, price_mgr=price_mgr, notifier=notifier)
        client = app.test_client()

        # Unauthenticated redirects to /login
        resp = client.get("/")
        self.assertEqual(resp.status_code, 302)

        # Supervisor login + dashboard
        resp = client.post("/login", data={"username": "admin", "pin": "1234"}, follow_redirects=True)
        self.assertEqual(resp.status_code, 200)
        self.assertIn("500.00", resp.get_data(as_text=True))
        self.assertEqual(notifier.alerts, [("admin", "supervisor")])

        # Price update route
        resp = client.post(
            "/prices/update/1",
            data={"unit_price": "300.00", "is_available": "on"},
            follow_redirects=False,
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(price_mgr.products[0]["unit_price"], Decimal("300.00"))

        # CSV export
        resp = client.get("/reports/export.csv")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp.content_type)

        # Users & audit views
        self.assertEqual(client.get("/users").status_code, 200)
        self.assertEqual(client.get("/audit").status_code, 200)

        # Accountant cannot access /prices -> 403
        client.get("/logout")
        client.post("/login", data={"username": "acc", "pin": "5678"})
        self.assertEqual(client.get("/prices").status_code, 403)


if __name__ == "__main__":
    unittest.main()
