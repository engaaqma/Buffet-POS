"""Step 3 and Step 4 unit tests for receipt_printer, reports_window, and main_pos."""

from __future__ import annotations

import tempfile
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from config_loader import BASE_DIR, load_settings
from database import DatabaseManager
from main_pos import POSCart, POSController
from permissions import PermissionDeniedError, hash_pin
from receipt_printer import ReceiptPrinter
from reports_window import ReportsService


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

    def send_admin_login_alert(self, username: str, role: str) -> None:
        self.alerts.append((username, role))


class TestStep3And4(unittest.TestCase):
    def test_receipt_printer_formats_and_falls_back_to_file(self) -> None:
        settings = load_settings(BASE_DIR / "settings.json")
        with tempfile.TemporaryDirectory() as tmp:
            printer = ReceiptPrinter(settings=settings, receipts_dir=tmp)
            sale_text = printer.format_sale_receipt(
                {
                    "invoice_id": 101,
                    "created_at": datetime(2026, 12, 11, 10, 30),
                    "cashier_name": "أحمد",
                    "payment_type": "نقد",
                    "discount_amount": Decimal("50.00"),
                    "tax_amount": Decimal("0.00"),
                    "total_amount": Decimal("450.00"),
                    "items": [
                        {
                            "custom_item_name": "شاي عدني",
                            "quantity": 2,
                            "unit_price": Decimal("250.00"),
                            "subtotal": Decimal("500.00"),
                        }
                    ],
                },
                cash_tendered="500.00",
            )
            self.assertIn("فاتورة رقم: #101", sale_text)
            self.assertIn("المدفوع: 500.00", sale_text)
            self.assertIn("الباقي: 50.00", sale_text)

            pay_text = printer.format_payment_receipt(
                {
                    "payment_id": 12,
                    "shift_id": 3,
                    "customer_name": "خالد",
                    "payment_method": "نقد",
                    "amount_paid": Decimal("200.00"),
                    "remaining_balance": Decimal("300.00"),
                    "received_by_name": "أحمد",
                }
            )
            self.assertIn("إيصال استلام سداد آجل", pay_text)
            self.assertIn("الرصيد المتبقي: 300.00", pay_text)

            # File fallback when no physical printer exists
            result = printer.print_text(sale_text, prefix="inv_101")
            self.assertEqual(result["mode"], "file_fallback")
            self.assertTrue(Path(result["path"]).is_file())

    def test_reports_service_queries_and_csv_export(self) -> None:
        fake_conn = _FakeConnection(
            all_responses=[
                [
                    (1, datetime(2026, 12, 11, 9, 0), "أحمد", "نقد", "—", Decimal("300.00"), "مكتملة"),
                    (2, datetime(2026, 12, 11, 9, 15), "أحمد", "آجل", "سعيد", Decimal("200.00"), "مكتملة"),
                    (3, datetime(2026, 12, 11, 9, 30), "أحمد", "نقد", "—", Decimal("100.00"), "مسترجعة"),
                ],
                [("شاي", "مشروبات", 10, Decimal("2500.00"))],
                [(1, "سعيد", "777000111", Decimal("1000.00"), Decimal("200.00"), True)],
                [(5, "سعيد", Decimal("100.00"), "نقد", datetime(2026, 12, 11, 10, 0), "أحمد", 1)],
            ]
        )
        db = DatabaseManager(
            settings=load_settings(BASE_DIR / "settings.json"),
            connection_factory=lambda: fake_conn,
        )
        svc = ReportsService(db)
        sales = svc.get_sales_report(date(2026, 12, 11), date(2026, 12, 11))
        self.assertEqual(sales["completed_count"], 2)
        self.assertEqual(sales["cash_total"], Decimal("300.00"))
        self.assertEqual(sales["credit_total"], Decimal("200.00"))
        self.assertEqual(sales["grand_total"], Decimal("500.00"))

        items = svc.get_item_movement_report(date(2026, 12, 11), date(2026, 12, 11))
        self.assertEqual(items[0]["total_qty"], 10)

        ledger = svc.get_credit_ledger_report()
        self.assertEqual(ledger["total_debt"], Decimal("200.00"))
        self.assertEqual(ledger["customers"][0]["remaining_limit"], Decimal("800.00"))

        with tempfile.TemporaryDirectory() as tmp:
            csv_path = svc.export_to_csv(
                ["الصنف", "الكمية"], [["شاي", 10]], Path(tmp) / "report.csv"
            )
            self.assertTrue(csv_path.is_file())
            self.assertIn("شاي,10", csv_path.read_text(encoding="utf-8-sig"))

    def test_pos_cart_operations_and_one_off_override(self) -> None:
        cart = POSCart()
        cart.add_item(1, "شاي", "200.00", 2)
        cart.add_item(1, "شاي", "200.00", 1)
        self.assertEqual(len(cart.items), 1)
        self.assertEqual(cart.items[0].quantity, 3)

        cart.override_item_once(0, "شاي خاص", "250.00")
        cart.set_discount("50.00")
        totals = cart.totals("0.0")
        self.assertEqual(totals["gross"], Decimal("750.00"))
        self.assertEqual(totals["net"], Decimal("700.00"))
        self.assertEqual(cart.compute_change("1000.00", "0.0"), Decimal("300.00"))

    def test_pos_controller_login_checkout_hold_refund_and_close(self) -> None:
        pin_hash = hash_pin("4321")
        settings = load_settings(BASE_DIR / "settings.json")
        printed: list[tuple[str, str]] = []
        printer = ReceiptPrinter(
            settings=settings,
            print_backend=lambda name, text: printed.append((name, text)),
        )
        notifier = _StubNotifier()

        # Sequence of DB calls across the controller workflow:
        # 1) authenticate() -> user row
        # 2) get_active_shift() -> None
        # 3) open_shift() -> check existing None, INSERT RETURNING 11
        # 4) load_held_invoice(88) -> invoice header + items
        # 5) checkout(print_receipt=True) -> INSERT invoice RETURNING 99, delete_held_invoice, get_invoice_with_items(99)
        # 6) close_current_shift() -> opening_cash/status, cash_sales, cash_refunds, cash_repayments
        conns = [
            _FakeConnection(one_responses=[(1, "sup", "المشرف", "supervisor", pin_hash, {}, True)]),
            _FakeConnection(one_responses=[None]),
            _FakeConnection(one_responses=[None, (11,)]),
            _FakeConnection(
                one_responses=[
                    (88, 11, 1, datetime(2026, 12, 11, 8, 0), "نقد", None, Decimal("0.00"), Decimal("0.0000"), Decimal("0.00"), Decimal("300.00"), "معلقة", "طاولة 2", "المشرف", None)
                ],
                all_responses=[[(2, "ساندويتش", 1, Decimal("300.00"), Decimal("300.00"))]],
            ),
            _FakeConnection(one_responses=[(99,)]),
            _FakeConnection(),
            _FakeConnection(
                one_responses=[
                    (99, 11, 1, datetime(2026, 12, 11, 8, 10), "نقد", None, Decimal("0.00"), Decimal("0.0000"), Decimal("0.00"), Decimal("300.00"), "مكتملة", "", "المشرف", None)
                ],
                all_responses=[[(2, "ساندويتش", 1, Decimal("300.00"), Decimal("300.00"))]],
            ),
            _FakeConnection(
                one_responses=[
                    (Decimal("100.00"), "مفتوحة"),
                    (Decimal("300.00"),),
                    (Decimal("0.00"),),
                    (Decimal("0.00"),),
                ]
            ),
        ]
        db = DatabaseManager(settings=settings, connection_factory=lambda: conns.pop(0))
        ctrl = POSController(db=db, settings=settings, notifier=notifier, printer=printer)

        login_res = ctrl.login_and_open_shift("sup", "4321", "100.00")
        self.assertEqual(login_res["shift_id"], 11)
        self.assertEqual(notifier.alerts, [("sup", "supervisor")])

        ctrl.load_held_invoice(88)
        self.assertEqual(ctrl.loaded_held_invoice_id, 88)

        chk = ctrl.checkout(payment_type="نقد", cash_tendered="500.00", print_receipt=True)
        self.assertEqual(chk["invoice_id"], 99)
        self.assertEqual(len(printed), 1)
        self.assertIn("#99", printed[0][1])

        close_res = ctrl.close_current_shift("400.00", print_receipt=True)
        self.assertEqual(close_res["summary"]["cash_variance"], Decimal("0.00"))
        self.assertEqual(len(printed), 2)
        self.assertIsNone(ctrl.current_user)

    def test_cashier_cannot_refund_invoice(self) -> None:
        settings = load_settings(BASE_DIR / "settings.json")
        ctrl = POSController(db=DatabaseManager(settings=settings))
        ctrl.current_user = {"user_id": 3, "username": "cashier1", "role": "cashier"}
        ctrl.active_shift_id = 5
        with self.assertRaises(PermissionDeniedError):
            ctrl.refund_invoice(10, "خطأ")


if __name__ == "__main__":
    unittest.main()
