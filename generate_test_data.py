"""Test data generator: creates 1,000 realistic invoices with multi-item baskets."""

from __future__ import annotations

import argparse
import random
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from config_loader import load_settings
from database import DatabaseManager
from permissions import hash_pin

DEFAULT_PRODUCTS = [
    ("شاي عدني", "مشروبات", Decimal("250.00")),
    ("قهوة تركية", "مشروبات", Decimal("350.00")),
    ("عصير مانجو", "مشروبات", Decimal("500.00")),
    ("ساندويتش شاورما", "ساندويتشات", Decimal("800.00")),
    ("ساندويتش فلافل", "ساندويتشات", Decimal("400.00")),
    ("كرواسون جبن", "مخبوزات", Decimal("300.00")),
    ("برجر دجاج", "أكل سريع", Decimal("1200.00")),
    ("بطاطس مقلية", "أكل سريع", Decimal("450.00")),
]

DEFAULT_CUSTOMERS = [
    ("شركة الياسمين", "777100100", Decimal("500000.00")),
    ("مكتب النور", "777200200", Decimal("500000.00")),
    ("محمد علي", "777300300", Decimal("300000.00")),
    ("أحمد صالح", "777400400", Decimal("300000.00")),
]

# Weighted meal combos so AI market-basket analysis discovers real co-occurrences
COMBO_TEMPLATES = [
    (["ساندويتش شاورما", "عصير مانجو"], 0.28),
    (["برجر دجاج", "بطاطس مقلية", "عصير مانجو"], 0.22),
    (["شاي عدني", "كرواسون جبن"], 0.22),
    (["قهوة تركية", "كرواسون جبن"], 0.14),
    (["ساندويتش فلافل", "شاي عدني"], 0.14),
]


def build_synthetic_baskets(
    products: list[dict[str, Any]],
    count: int = 1000,
    seed: int = 42,
) -> list[list[dict[str, Any]]]:
    """Generate `count` realistic multi-item invoice baskets in memory."""
    rng = random.Random(seed)
    by_name = {p["product_name"]: p for p in products}
    names = list(by_name.keys())
    templates = [t[0] for t in COMBO_TEMPLATES]
    weights = [t[1] for t in COMBO_TEMPLATES]

    baskets: list[list[dict[str, Any]]] = []
    for _ in range(count):
        chosen: list[str] = []
        if rng.random() < 0.78:
            tpl = rng.choices(templates, weights=weights, k=1)[0]
            chosen.extend([n for n in tpl if n in by_name])
        if not chosen or rng.random() < 0.35:
            extra_count = rng.randint(1, min(2, len(names)))
            for extra in rng.sample(names, extra_count):
                if extra not in chosen:
                    chosen.append(extra)

        items = []
        for item_name in chosen:
            prod = by_name[item_name]
            items.append(
                {
                    "product_id": prod["product_id"],
                    "custom_item_name": prod["product_name"],
                    "quantity": rng.choices([1, 2, 3], weights=[0.75, 0.2, 0.05], k=1)[0],
                    "unit_price": Decimal(str(prod["unit_price"])),
                }
            )
        baskets.append(items)
    return baskets


def generate_test_invoices(
    db: DatabaseManager | None = None,
    count: int = 1000,
    seed: int = 42,
) -> dict[str, int]:
    """Insert `count` realistic invoices (plus shifts/customers/products if empty) into PostgreSQL."""
    manager = db or DatabaseManager(settings=load_settings())
    rng = random.Random(seed)
    now = datetime.now()

    with manager.transaction() as cur:
        # Ensure at least 1 user exists
        cur.execute("SELECT user_id FROM users ORDER BY user_id LIMIT 1")
        user_row = cur.fetchone()
        if user_row is None:
            cur.execute(
                """
                INSERT INTO users (username, full_name, role, pin_hash)
                VALUES ('admin', 'المشرف العام', 'supervisor', %s)
                RETURNING user_id
                """,
                (hash_pin("1234"),),
            )
            user_id = int(cur.fetchone()[0])
        else:
            user_id = int(user_row[0])

        # Ensure products exist
        cur.execute(
            "SELECT product_id, product_name, category, unit_price FROM products ORDER BY product_id"
        )
        prod_rows = cur.fetchall()
        if not prod_rows:
            for pname, cat, price in DEFAULT_PRODUCTS:
                cur.execute(
                    """
                    INSERT INTO products (product_name, category, unit_price, is_available)
                    VALUES (%s, %s, %s, TRUE)
                    """,
                    (pname, cat, price),
                )
            cur.execute(
                "SELECT product_id, product_name, category, unit_price FROM products ORDER BY product_id"
            )
            prod_rows = cur.fetchall()

        products = [
            {
                "product_id": int(r[0]),
                "product_name": r[1],
                "category": r[2],
                "unit_price": Decimal(str(r[3])),
            }
            for r in prod_rows
        ]

        # Ensure sample customers exist
        cur.execute("SELECT customer_id FROM customers ORDER BY customer_id")
        cust_ids = [int(r[0]) for r in cur.fetchall()]
        if not cust_ids:
            for cname, phone, limit in DEFAULT_CUSTOMERS:
                cur.execute(
                    """
                    INSERT INTO customers (customer_name, phone, credit_limit)
                    VALUES (%s, %s, %s)
                    RETURNING customer_id
                    """,
                    (cname, phone, limit),
                )
                cust_ids.append(int(cur.fetchone()[0]))

        # Create a historical closed shift for synthetic test data
        cur.execute(
            """
            INSERT INTO shifts (user_id, opened_at, closed_at, opening_cash, expected_closing_cash, actual_closing_cash, status)
            VALUES (%s, %s, %s, 5000.00, 5000.00, 5000.00, 'مغلقة')
            RETURNING shift_id
            """,
            (user_id, now - timedelta(days=60), now - timedelta(minutes=5)),
        )
        shift_id = int(cur.fetchone()[0])

        baskets = build_synthetic_baskets(products, count=count, seed=seed)
        items_inserted = 0

        for idx, items in enumerate(baskets):
            created_at = now - timedelta(
                days=rng.randint(0, 59),
                hours=rng.randint(7, 22),
                minutes=rng.randint(0, 59),
            )
            is_credit = rng.random() < 0.2
            payment_type = "آجل" if is_credit else "نقد"
            cust_id = rng.choice(cust_ids) if is_credit else None
            total = sum(Decimal(str(it["unit_price"])) * int(it["quantity"]) for it in items)

            cur.execute(
                """
                INSERT INTO invoices (
                    shift_id, user_id, created_at, updated_at,
                    payment_type, customer_id, total_amount, status
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, 'مكتملة')
                RETURNING invoice_id
                """,
                (shift_id, user_id, created_at, created_at, payment_type, cust_id, total),
            )
            invoice_id = int(cur.fetchone()[0])

            if is_credit and cust_id is not None:
                cur.execute(
                    "UPDATE customers SET credit_balance = credit_balance + %s WHERE customer_id = %s",
                    (total, cust_id),
                )

            for it in items:
                cur.execute(
                    """
                    INSERT INTO invoice_items (
                        invoice_id, product_id, custom_item_name, quantity, unit_price
                    )
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (
                        invoice_id,
                        it["product_id"],
                        it["custom_item_name"],
                        it["quantity"],
                        it["unit_price"],
                    ),
                )
                items_inserted += 1

        manager.log_audit(
            cur,
            user_id=user_id,
            action_type="TEST_DATA_GENERATE",
            target_table="invoices",
            details={"invoices_created": count, "items_created": items_inserted},
        )
        return {"invoices_created": count, "items_created": items_inserted}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Generate synthetic POS test invoices")
    parser.add_argument("--count", type=int, default=1000, help="Number of invoices to generate")
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    result = generate_test_invoices(count=args.count, seed=args.seed)
    print(f"Generated {result['invoices_created']} invoices and {result['items_created']} items.")
