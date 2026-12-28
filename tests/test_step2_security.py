"""Step 2 unit tests for permissions, price_manager, and email_notifier."""

from __future__ import annotations

import base64
import json
import os
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import price_manager
from config_loader import BASE_DIR, load_settings, save_settings
from database import DatabaseManager
from email_notifier import EmailNotifier, generate_monthly_charts
from permissions import (
    AuthService,
    PermissionDeniedError,
    get_effective_permissions,
    hash_pin,
    has_permission,
    require_permission,
    verify_pin,
)
from price_manager import PriceIntegrityError, PriceManager, compute_prices_hmac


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


class _StubInvalidToken(Exception):
    pass


class _StubFernet:
    """Deterministic reversible stub used only when cryptography is not installed."""

    def __init__(self, key: bytes) -> None:
        self.key = key

    def encrypt(self, data: bytes) -> bytes:
        return base64.urlsafe_b64encode(self.key[:8] + b"::" + data)

    def decrypt(self, token: bytes) -> bytes:
        raw = base64.urlsafe_b64decode(token)
        prefix, payload = raw.split(b"::", 1)
        if prefix != self.key[:8]:
            raise _StubInvalidToken("bad key")
        return payload


class _StubKDF:
    def __init__(self, algorithm, length: int, salt: bytes, iterations: int) -> None:
        self.salt = salt

    def derive(self, secret: bytes) -> bytes:
        return (secret + self.salt).ljust(32, b"0")[:32]


class _FakeSMTP:
    sent_messages: list = []

    def __init__(self, host: str, port: int, timeout: int = 10) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout

    def starttls(self) -> None:
        return None

    def login(self, user: str, password: str) -> None:
        self.user = user
        self.password = password

    def send_message(self, msg) -> None:
        _FakeSMTP.sent_messages.append(msg)

    def __enter__(self) -> _FakeSMTP:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        return None


class TestStep2Security(unittest.TestCase):
    def test_argon2_pin_hash_and_rbac_permissions(self) -> None:
        hashed = hash_pin("2580")
        self.assertTrue(verify_pin("2580", hashed))
        self.assertFalse(verify_pin("9999", hashed))

        cashier_perms = get_effective_permissions("cashier", {"can_view_reports": True})
        cashier = {"username": "ali", "role": "cashier", "permissions": cashier_perms}
        self.assertTrue(has_permission(cashier, "can_sell"))
        self.assertTrue(has_permission(cashier, "can_view_reports"))
        self.assertFalse(has_permission(cashier, "can_edit_master_prices"))

        with self.assertRaises(PermissionDeniedError):
            require_permission(cashier, "can_edit_master_prices")

    def test_auth_service_authenticates_valid_user_and_logs_audit(self) -> None:
        pin_hash = hash_pin("1234")
        fake_conn = _FakeConnection(
            one_responses=[(7, "supervisor1", "المشرف", "supervisor", pin_hash, {}, True)]
        )
        db = DatabaseManager(
            settings=load_settings(BASE_DIR / "settings.json"),
            connection_factory=lambda: fake_conn,
        )
        auth = AuthService(db)
        user = auth.authenticate("supervisor1", "1234")
        self.assertIsNotNone(user)
        self.assertEqual(user["user_id"], 7)
        self.assertTrue(has_permission(user, "can_edit_master_prices"))
        self.assertTrue(fake_conn.committed)

        # Invalid PIN returns None
        bad_conn = _FakeConnection(
            one_responses=[(7, "supervisor1", "المشرف", "supervisor", pin_hash, {}, True)]
        )
        auth_bad = AuthService(
            DatabaseManager(
                settings=load_settings(BASE_DIR / "settings.json"),
                connection_factory=lambda: bad_conn,
            )
        )
        self.assertIsNone(auth_bad.authenticate("supervisor1", "0000"))

    def test_price_manager_snapshot_hmac_and_db_sync(self) -> None:
        products = [
            {
                "product_id": 1,
                "product_name": "شاي عدني",
                "category": "مشروبات",
                "unit_price": Decimal("250.00"),
                "is_available": True,
            }
        ]
        sig1 = compute_prices_hmac(products, "secret-key")
        sig2 = compute_prices_hmac(products, "secret-key")
        self.assertEqual(sig1, sig2)

        with tempfile.TemporaryDirectory() as tmp:
            enc_path = Path(tmp) / "prices.enc"
            os.environ["TEST_PRICE_SECRET"] = "unit-test-secret"
            try:
                fake_conn = _FakeConnection(
                    one_responses=[(Decimal("250.00"), True)],
                    all_responses=[
                        [(1, "شاي عدني", "مشروبات", Decimal("300.00"), True)],
                        [(1, "شاي عدني", "مشروبات", Decimal("300.00"), True)],
                    ],
                )
                db = DatabaseManager(
                    settings=load_settings(BASE_DIR / "settings.json"),
                    connection_factory=lambda: fake_conn,
                )
                pm = PriceManager(
                    db=db, enc_path=enc_path, secret_env_var="TEST_PRICE_SECRET"
                )
                supervisor = {"user_id": 1, "username": "sup", "role": "supervisor"}

                with patch.object(
                    price_manager,
                    "_import_fernet",
                    return_value=(_StubFernet, _StubInvalidToken, (_StubKDF, object)),
                ):
                    pm.update_product_price(supervisor, product_id=1, new_price="300.00")
                    self.assertTrue(enc_path.is_file())
                    self.assertTrue(pm.verify_db_against_snapshot())

                    # Tampering with HMAC fails verification
                    envelope = json.loads(enc_path.read_text(encoding="utf-8"))
                    envelope["hmac"] = "0" * 64
                    enc_path.write_text(json.dumps(envelope), encoding="utf-8")
                    with self.assertRaises(PriceIntegrityError):
                        pm.load_encrypted_snapshot()
            finally:
                os.environ.pop("TEST_PRICE_SECRET", None)

    def test_email_notifier_login_alert_and_monthly_report_with_charts(self) -> None:
        _FakeSMTP.sent_messages.clear()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            settings_path = tmp_path / "settings.json"
            settings = load_settings(BASE_DIR / "settings.json")
            settings["smtp_config"]["password_env_var"] = "TEST_SMTP_PW"
            save_settings(settings, settings_path)
            os.environ["TEST_SMTP_PW"] = "dummy-app-password"

            try:
                # 1. Chart generation test using real matplotlib
                charts = generate_monthly_charts(
                    [("مشروبات", 1500.0), ("ساندويتشات", 2300.0)],
                    {"نقد": 3000.0, "آجل": 800.0},
                    tmp_path / "charts",
                )
                self.assertEqual(len(charts), 2)
                self.assertTrue(all(p.is_file() and p.stat().st_size > 0 for p in charts))

                # 2. Schedule & catch-up check
                fake_conn = _FakeConnection(
                    one_responses=[(Decimal("3000.00"), Decimal("800.00"), 25)],
                    all_responses=[[("مشروبات", Decimal("1500.00")), ("ساندويتشات", Decimal("2300.00"))]],
                )
                db = DatabaseManager(settings=settings, connection_factory=lambda: fake_conn)
                notifier = EmailNotifier(
                    db=db,
                    settings=settings,
                    settings_path=settings_path,
                    smtp_factory=_FakeSMTP,
                )

                # Before 08:00 on day 1 -> not due
                self.assertFalse(
                    notifier.should_send_monthly_report(datetime(2026, 12, 1, 7, 30))
                )
                # Catch-up on day 3 -> due
                dec3 = datetime(2026, 12, 3, 9, 0)
                self.assertTrue(notifier.should_send_monthly_report(dec3))

                notifier.send_admin_login_alert("admin", "supervisor", blocking=True)
                notifier.send_monthly_comprehensive_report(now=dec3, blocking=True)

                self.assertEqual(len(_FakeSMTP.sent_messages), 2)
                updated = load_settings(settings_path)
                self.assertEqual(
                    updated["automation_rules"]["last_monthly_report_sent"], "2026-12"
                )
                # Once sent for 2026-12, will not resend in same month
                self.assertFalse(notifier.should_send_monthly_report(dec3))
            finally:
                os.environ.pop("TEST_SMTP_PW", None)


if __name__ == "__main__":
    unittest.main()
