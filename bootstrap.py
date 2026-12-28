"""Database bootstrapper: initializes schema.sql, initial supervisor, and optional sample products."""

from __future__ import annotations

import argparse
import os
from decimal import Decimal

from config_loader import load_settings
from database import DatabaseManager
from permissions import hash_pin
from price_manager import PriceManager

SAMPLE_PRODUCTS = [
    ("شاي عدني", "مشروبات", Decimal("250.00")),
    ("قهوة تركية", "مشروبات", Decimal("350.00")),
    ("عصير مانجو", "مشروبات", Decimal("500.00")),
    ("ساندويتش شاورما", "ساندويتشات", Decimal("800.00")),
    ("ساندويتش فلافل", "ساندويتشات", Decimal("400.00")),
    ("كرواسون جبن", "مخبوزات", Decimal("300.00")),
    ("برجر دجاج", "أكل سريع", Decimal("1200.00")),
]


def bootstrap_system(
    admin_username: str = "admin",
    admin_full_name: str = "المشرف العام",
    admin_pin: str | None = None,
    seed_sample: bool = False,
) -> None:
    """Initialize PostgreSQL tables, default supervisor, and initial prices.enc snapshot."""
    if not admin_pin:
        raise SystemExit(
            "Set an initial admin PIN via --admin-pin or the BUFFET_ADMIN_PIN "
            "environment variable. No default PIN is shipped."
        )
    settings = load_settings()
    db = DatabaseManager(settings=settings)
    db.initialize_schema()

    with db.transaction() as cur:
        cur.execute("SELECT COUNT(*) FROM users")
        user_count = int(cur.fetchone()[0])
        if user_count == 0:
            cur.execute(
                """
                INSERT INTO users (username, full_name, role, pin_hash)
                VALUES (%s, %s, 'supervisor', %s)
                """,
                (admin_username, admin_full_name, hash_pin(admin_pin)),
            )
            print(f"Created initial supervisor account '{admin_username}'.")

        if seed_sample:
            cur.execute("SELECT COUNT(*) FROM products")
            prod_count = int(cur.fetchone()[0])
            if prod_count == 0:
                for name, cat, price in SAMPLE_PRODUCTS:
                    cur.execute(
                        """
                        INSERT INTO products (product_name, category, unit_price, is_available)
                        VALUES (%s, %s, %s, TRUE)
                        """,
                        (name, cat, price),
                    )
                print(f"Seeded {len(SAMPLE_PRODUCTS)} sample products.")

    pm = PriceManager(db=db)
    products = pm.fetch_products_from_db()
    try:
        pm.export_encrypted_snapshot(products)
        print("Exported signed/encrypted prices.enc snapshot.")
    except RuntimeError as exc:
        print(f"Skipped prices.enc export: {exc}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Bootstrap Buffet POS database")
    parser.add_argument("--admin-user", default="admin")
    parser.add_argument("--admin-name", default="المشرف العام")
    parser.add_argument("--admin-pin", default=os.environ.get("BUFFET_ADMIN_PIN"))
    parser.add_argument("--seed-sample", action="store_true")
    args = parser.parse_args()

    bootstrap_system(
        admin_username=args.admin_user,
        admin_full_name=args.admin_name,
        admin_pin=args.admin_pin,
        seed_sample=args.seed_sample,
    )
