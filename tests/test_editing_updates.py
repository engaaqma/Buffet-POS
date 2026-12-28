"""Tests for all edits requested in editing.docx."""

from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from ai_offers_analyzer import analyze_baskets_for_offers
from config_loader import BASE_DIR, load_settings
from create_desktop_shortcut import build_shortcut_spec
from database import DatabaseManager
from email_notifier import EmailNotifier
from generate_test_data import DEFAULT_PRODUCTS, build_synthetic_baskets, generate_test_invoices
from main_pos import POSController
from permissions import PermissionDeniedError, get_effective_permissions, hash_pin
from product_images import (
    PRODUCT_IMAGES,
    draw_default_product_image,
    ensure_shop_logo_files,
    get_product_pil_image,
)
from web_admin.app import create_app


class _FakeCursor:
    def __init__(
        self,
        one_responses: list[tuple | None] | None = None,
        all_responses: list[list[tuple]] | None = None,
        default_one: tuple | None = None,
    ) -> None:
        self.queries: list[tuple[str, tuple | None]] = []
        self._ones = list(one_responses or [])
        self._alls = list(all_responses or [])
        self._default_one = default_one

    def execute(self, sql: str, params: tuple | None = None) -> None:
        self.queries.append((" ".join(sql.split()), params))

    def fetchone(self) -> tuple | None:
        if self._ones:
            return self._ones.pop(0)
        return self._default_one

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
        default_one: tuple | None = None,
    ) -> None:
        self.cursor_obj = _FakeCursor(one_responses, all_responses, default_one)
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


class _GoodSMTP:
    sent = []

    def __init__(self, host: str, port: int, timeout: int = 10) -> None:
        return None

    def starttls(self) -> None:
        return None

    def login(self, user: str, password: str) -> None:
        return None

    def send_message(self, msg) -> None:
        _GoodSMTP.sent.append(msg)

    def __enter__(self) -> _GoodSMTP:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class _FailSMTP:
    def __init__(self, host: str, port: int, timeout: int = 10) -> None:
        raise OSError("SMTP unreachable")


class TestEditingUpdates(unittest.TestCase):
    def test_permissions_restrict_credit_customer_and_item_edit_to_supervisor(self) -> None:
        for role in ("cashier", "accountant"):
            perms = get_effective_permissions(role)
            self.assertFalse(perms["can_manage_credit_customers"])
            self.assertFalse(perms["can_edit_invoice_item_once"])

        sup_perms = get_effective_permissions("supervisor")
        self.assertTrue(sup_perms["can_manage_credit_customers"])
        self.assertTrue(sup_perms["can_edit_invoice_item_once"])

        ctrl = POSController(db=DatabaseManager(settings=load_settings(BASE_DIR / "settings.json")))
        ctrl.current_user = {"user_id": 2, "username": "c1", "role": "cashier"}
        ctrl.cart.add_item(1, "شاي", "200.00", 1)
        with self.assertRaises(PermissionDeniedError):
            ctrl.override_cart_item(0, "شاي خاص", "150.00")

    def test_product_images_dictionary_fallback_and_shop_logo(self) -> None:
        ico, png = ensure_shop_logo_files()
        self.assertTrue(ico.is_file() and ico.stat().st_size > 0)
        self.assertTrue(png.is_file() and png.stat().st_size > 0)

        self.assertIn("شاي عدني", PRODUCT_IMAGES)
        fallback = draw_default_product_image("منتج غير موجود", "مشروبات", (48, 48))
        self.assertEqual(fallback.size, (48, 48))

        with tempfile.TemporaryDirectory() as tmp:
            custom_img_path = Path(tmp) / "custom.png"
            fallback.save(custom_img_path)
            loaded = get_product_pil_image(
                "صنف مخصص",
                size=(48, 48),
                custom_map={"صنف مخصص": str(custom_img_path)},
            )
            self.assertEqual(loaded.size, (48, 48))

    def test_generate_1000_invoices_and_ai_offers_analyzer(self) -> None:
        products = [
            {
                "product_id": idx + 1,
                "product_name": name,
                "category": cat,
                "unit_price": price,
            }
            for idx, (name, cat, price) in enumerate(DEFAULT_PRODUCTS)
        ]
        baskets = build_synthetic_baskets(products, count=1000, seed=42)
        self.assertEqual(len(baskets), 1000)

        basket_names = [[it["custom_item_name"] for it in b] for b in baskets]
        price_map = {p["product_name"]: p["unit_price"] for p in products}

        offers = analyze_baskets_for_offers(basket_names, price_map, min_support=0.05, top_n=5)
        self.assertGreater(len(offers), 0)
        top = offers[0]
        self.assertGreaterEqual(len(top["items"]), 2)
        self.assertLess(top["suggested_offer_price"], top["original_total"])
        self.assertGreater(top["savings_amount"], Decimal("0.00"))
        self.assertIn("تكرر بيع", top["reason"])

        # Also test generate_test_invoices DB writer with 1000 invoices
        fake_conn = _FakeConnection(
            one_responses=[
                (1,),   # user_id
                (10,),  # shift_id
            ],
            all_responses=[
                [(p["product_id"], p["product_name"], p["category"], p["unit_price"]) for p in products],
                [1, 2],  # customer_ids
            ],
            default_one=(999,),  # RETURNING invoice_id for 1000 inserts
        )
        fake_conn.cursor_obj._alls[1] = [(1,), (2,)]
        db = DatabaseManager(
            settings=load_settings(BASE_DIR / "settings.json"),
            connection_factory=lambda: fake_conn,
        )
        res = generate_test_invoices(db=db, count=1000, seed=42)
        self.assertEqual(res["invoices_created"], 1000)
        self.assertGreater(res["items_created"], 1000)
        self.assertTrue(fake_conn.committed)

    def test_send_test_email_verification(self) -> None:
        _GoodSMTP.sent.clear()
        settings = load_settings(BASE_DIR / "settings.json")
        settings["smtp_config"]["password_env_var"] = "TEST_EMAIL_PW"
        os.environ["TEST_EMAIL_PW"] = "app-pw"
        try:
            ok_res = EmailNotifier(settings=settings, smtp_factory=_GoodSMTP).send_test_email()
            self.assertTrue(ok_res["ok"])
            self.assertEqual(len(_GoodSMTP.sent), 1)

            fail_res = EmailNotifier(settings=settings, smtp_factory=_FailSMTP).send_test_email()
            self.assertFalse(fail_res["ok"])
            self.assertIn("SMTP unreachable", fail_res["error"])
        finally:
            os.environ.pop("TEST_EMAIL_PW", None)

    def test_desktop_shortcut_spec_and_flask_offers_settings_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            spec = build_shortcut_spec(desktop_dir=Path(tmp))
            self.assertTrue(spec["lnk_path"].endswith(".lnk"))
            self.assertIn("launch_pos.pyw", spec["arguments"])
            self.assertTrue(Path(spec["icon_path"]).is_file())

        settings = load_settings(BASE_DIR / "settings.json")
        sup_pin = hash_pin("1234")
        conns = [
            # login
            _FakeConnection(one_responses=[(1, "admin", "المشرف", "supervisor", sup_pin, {}, True)]),
            # /offers -> list_active_offers
            _FakeConnection(all_responses=[[(1, "عرض الشاي", "وصف", Decimal("450.00"), Decimal("550.00"), [{"name": "شاي عدني"}])]]),
            # /offers/publish -> save_offer
            _FakeConnection(one_responses=[(5,)]),
        ]
        db = DatabaseManager(settings=settings, connection_factory=lambda: conns.pop(0))
        app = create_app(db=db, settings=settings)
        client = app.test_client()

        client.post("/login", data={"username": "admin", "pin": "1234"})
        resp = client.get("/offers")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("عرض الشاي", resp.get_data(as_text=True))

        resp = client.post(
            "/offers/publish",
            data={
                "offer_name": "عرض كومبو",
                "bundle_price": "900.00",
                "original_total": "1100.00",
                "items": "شاي عدني|ساندويتش شاورما",
                "reason": "اختبار",
            },
        )
        self.assertEqual(resp.status_code, 302)

        resp = client.get("/settings")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(settings["admin_notification_email"], resp.get_data(as_text=True))

    def test_schema_includes_offers_table(self) -> None:
        sql = (BASE_DIR / "sql" / "schema.sql").read_text(encoding="utf-8")
        self.assertIn("CREATE TABLE IF NOT EXISTS offers", sql)


if __name__ == "__main__":
    unittest.main()
