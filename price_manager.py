"""Master price management and cryptographic integrity verification (prices.enc)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import tempfile
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from config_loader import BASE_DIR, resolve_secret
from database import DatabaseError, DatabaseManager
from permissions import require_permission

DEFAULT_PRICES_ENC_PATH = BASE_DIR / "prices.enc"
PBKDF2_ITERATIONS = 390_000


class PriceIntegrityError(DatabaseError):
    """Raised when prices.enc is tampered with or out of sync with PostgreSQL."""


def _canonical_products_payload(products: list[dict[str, Any]]) -> bytes:
    """Serialize product catalog deterministically for HMAC and encryption."""
    normalized = sorted(
        (
            {
                "product_id": int(p["product_id"]),
                "product_name": str(p["product_name"]),
                "category": str(p["category"]),
                "unit_price": str(
                    Decimal(str(p["unit_price"])).quantize(
                        Decimal("0.01"), rounding=ROUND_HALF_UP
                    )
                ),
                "is_available": bool(p["is_available"]),
            }
            for p in products
        ),
        key=lambda item: item["product_id"],
    )
    return json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


def compute_prices_hmac(products: list[dict[str, Any]], secret: str) -> str:
    """Compute hex HMAC-SHA256 signature over canonical product catalog."""
    payload = _canonical_products_payload(products)
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def _import_fernet() -> tuple[Any, Any, Any]:
    """Import cryptography Fernet and PBKDF2HMAC primitives."""
    try:
        from cryptography.fernet import Fernet, InvalidToken  # type: ignore
        from cryptography.hazmat.primitives import hashes  # type: ignore
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC  # type: ignore

        return Fernet, InvalidToken, (PBKDF2HMAC, hashes.SHA256)
    except ImportError as exc:
        raise RuntimeError(
            "cryptography package is required for prices.enc. Install via: pip install -r requirements.txt"
        ) from exc


def derive_fernet_key(secret: str, salt: bytes) -> bytes:
    """Derive a URL-safe base64 Fernet key from secret and salt via PBKDF2HMAC."""
    _, _, (PBKDF2HMAC, SHA256) = _import_fernet()
    kdf = PBKDF2HMAC(
        algorithm=SHA256(),
        length=32,
        salt=salt,
        iterations=PBKDF2_ITERATIONS,
    )
    return base64.urlsafe_b64encode(kdf.derive(secret.encode("utf-8")))


class PriceManager:
    """Synchronizes master prices in PostgreSQL with signed/encrypted prices.enc."""

    def __init__(
        self,
        db: DatabaseManager,
        enc_path: Path | str = DEFAULT_PRICES_ENC_PATH,
        secret_env_var: str = "PRICE_INTEGRITY_SECRET",
    ) -> None:
        self.db = db
        self.enc_path = Path(enc_path)
        self.secret_env_var = secret_env_var

    def _get_secret(self) -> str:
        return resolve_secret(self.secret_env_var, required=True)

    def fetch_products_from_db(self, cur: Any | None = None) -> list[dict[str, Any]]:
        """Read all products ordered by product_id from PostgreSQL."""
        query = """
            SELECT product_id, product_name, category, unit_price, is_available
            FROM products
            ORDER BY product_id
        """
        if cur is not None:
            cur.execute(query)
            rows = cur.fetchall()
        else:
            with self.db.transaction() as tx_cur:
                tx_cur.execute(query)
                rows = tx_cur.fetchall()

        return [
            {
                "product_id": int(r[0]),
                "product_name": r[1],
                "category": r[2],
                "unit_price": Decimal(str(r[3])).quantize(Decimal("0.01")),
                "is_available": bool(r[4]),
            }
            for r in rows
        ]

    def export_encrypted_snapshot(self, products: list[dict[str, Any]]) -> Path:
        """Encrypt and HMAC-sign products into prices.enc atomically."""
        Fernet, _, _ = _import_fernet()
        secret = self._get_secret()
        salt = os.urandom(16)
        fernet = Fernet(derive_fernet_key(secret, salt))

        payload = _canonical_products_payload(products)
        token = fernet.encrypt(payload).decode("ascii")
        signature = compute_prices_hmac(products, secret)

        envelope = {
            "version": 1,
            "salt": base64.b64encode(salt).decode("ascii"),
            "token": token,
            "hmac": signature,
        }
        serialized = json.dumps(envelope, separators=(",", ":")).encode("utf-8")

        self.enc_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.enc_path.parent), prefix=".prices.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(serialized)
            os.replace(tmp_name, self.enc_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.remove(tmp_name)
            raise
        return self.enc_path

    def load_encrypted_snapshot(self) -> list[dict[str, Any]]:
        """Decrypt prices.enc and verify its HMAC-SHA256 integrity signature."""
        if not self.enc_path.is_file():
            raise PriceIntegrityError(f"Encrypted price file not found: {self.enc_path}")

        Fernet, InvalidToken, _ = _import_fernet()
        secret = self._get_secret()
        try:
            envelope = json.loads(self.enc_path.read_text(encoding="utf-8"))
            salt = base64.b64decode(envelope["salt"])
            token = envelope["token"].encode("ascii")
            expected_hmac = envelope["hmac"]
        except (KeyError, ValueError, json.JSONDecodeError) as exc:
            raise PriceIntegrityError("Malformed prices.enc envelope.") from exc

        fernet = Fernet(derive_fernet_key(secret, salt))
        try:
            decrypted = fernet.decrypt(token)
            products = json.loads(decrypted.decode("utf-8"))
        except (InvalidToken, ValueError, json.JSONDecodeError) as exc:
            raise PriceIntegrityError("Failed to decrypt prices.enc.") from exc

        actual_hmac = compute_prices_hmac(products, secret)
        if not hmac.compare_digest(actual_hmac, expected_hmac):
            raise PriceIntegrityError("HMAC verification failed for prices.enc.")
        return products

    def verify_db_against_snapshot(self) -> bool:
        """Verify PostgreSQL products table matches signed prices.enc snapshot."""
        snapshot_products = self.load_encrypted_snapshot()
        db_products = self.fetch_products_from_db()
        if _canonical_products_payload(snapshot_products) != _canonical_products_payload(
            db_products
        ):
            raise PriceIntegrityError(
                "Database product prices differ from verified prices.enc snapshot."
            )
        return True

    def add_product(
        self,
        actor: dict[str, Any],
        product_name: str,
        category: str,
        unit_price: Decimal | float | str,
        is_available: bool = True,
    ) -> int:
        """Add a new product (supervisor only), log audit trail, and refresh prices.enc."""
        require_permission(actor, "can_edit_master_prices")
        price = Decimal(str(unit_price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if price < Decimal("0.00"):
            raise ValueError("unit_price cannot be negative.")

        with self.db.transaction() as cur:
            cur.execute(
                """
                INSERT INTO products (product_name, category, unit_price, is_available)
                VALUES (%s, %s, %s, %s)
                RETURNING product_id
                """,
                (product_name.strip(), category.strip(), price, is_available),
            )
            product_id = int(cur.fetchone()[0])
            self.db.log_audit(
                cur,
                user_id=actor["user_id"],
                action_type="PRODUCT_CREATE",
                target_table="products",
                target_id=product_id,
                details={
                    "product_name": product_name.strip(),
                    "category": category.strip(),
                    "unit_price": str(price),
                },
            )
            snapshot = self.fetch_products_from_db(cur)
        self.export_encrypted_snapshot(snapshot)
        return product_id

    def update_product_price(
        self,
        actor: dict[str, Any],
        product_id: int,
        new_price: Decimal | float | str,
        is_available: bool | None = None,
    ) -> None:
        """Update a product price/availability (supervisor only) and refresh prices.enc."""
        require_permission(actor, "can_edit_master_prices")
        price = Decimal(str(new_price)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if price < Decimal("0.00"):
            raise ValueError("new_price cannot be negative.")

        with self.db.transaction() as cur:
            cur.execute(
                "SELECT unit_price, is_available FROM products WHERE product_id = %s FOR UPDATE",
                (product_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise DatabaseError(f"Product {product_id} not found.")
            old_price = Decimal(str(row[0])).quantize(Decimal("0.01"))
            next_available = bool(row[1]) if is_available is None else bool(is_available)

            cur.execute(
                """
                UPDATE products
                SET unit_price = %s, is_available = %s, updated_at = CURRENT_TIMESTAMP
                WHERE product_id = %s
                """,
                (price, next_available, product_id),
            )
            self.db.log_audit(
                cur,
                user_id=actor["user_id"],
                action_type="PRICE_UPDATE",
                target_table="products",
                target_id=product_id,
                details={
                    "old_price": str(old_price),
                    "new_price": str(price),
                    "is_available": next_available,
                },
            )
            snapshot = self.fetch_products_from_db(cur)
        self.export_encrypted_snapshot(snapshot)
