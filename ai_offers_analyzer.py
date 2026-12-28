"""AI Market-Basket & Bundle Pricing Analyzer using pandas, numpy, and scikit-learn."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP
from itertools import combinations
from typing import Any

import numpy as np
import pandas as pd
from sklearn.metrics.pairwise import cosine_similarity

from database import DatabaseManager

TWO_PLACES = Decimal("0.01")


def _round_attractive_price(raw_price: float) -> Decimal:
    """Round suggested bundle price cleanly (nearest 50 for >=200, else nearest 10)."""
    if raw_price >= 200:
        rounded = round(raw_price / 50.0) * 50.0
    elif raw_price >= 20:
        rounded = round(raw_price / 10.0) * 10.0
    else:
        rounded = round(raw_price, 2)
    return Decimal(str(max(1.0, rounded))).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def analyze_baskets_for_offers(
    baskets: list[list[str]],
    product_prices: dict[str, Decimal | float],
    min_support: float = 0.03,
    top_n: int = 8,
) -> list[dict[str, Any]]:
    """Analyze co-purchased invoice baskets and recommend priced combo offers."""
    cleaned_baskets = [list(dict.fromkeys(b)) for b in baskets if len(set(b)) >= 2]
    total_baskets = len(baskets)
    if total_baskets == 0 or not cleaned_baskets:
        return []

    all_items = sorted({item for b in baskets for item in b if item in product_prices})
    if len(all_items) < 2:
        return []

    # Build binary transaction matrix (rows = invoices, cols = products)
    matrix = np.zeros((total_baskets, len(all_items)), dtype=np.float32)
    col_idx = {name: idx for idx, name in enumerate(all_items)}
    for r_idx, basket in enumerate(baskets):
        for item in basket:
            if item in col_idx:
                matrix[r_idx, col_idx[item]] = 1.0

    df = pd.DataFrame(matrix, columns=all_items)
    item_supports = df.mean(axis=0).to_dict()

    # Cosine similarity across product columns via scikit-learn
    sim_matrix = cosine_similarity(df.T.values)
    sim_df = pd.DataFrame(sim_matrix, index=all_items, columns=all_items)

    candidates: list[dict[str, Any]] = []

    # Evaluate 2-item and 3-item frequent bundles
    for k in (2, 3):
        for combo in combinations(all_items, k):
            co_mask = df[list(combo)].all(axis=1)
            co_count = int(co_mask.sum())
            support = co_count / total_baskets
            if support < min_support or co_count < 2:
                continue

            # Expected independent support vs observed support -> Lift
            expected = 1.0
            for it in combo:
                expected *= max(item_supports.get(it, 0.0), 1e-6)
            lift = support / expected

            # Average pairwise cosine similarity & max confidence
            pair_sims = [float(sim_df.loc[a, b]) for a, b in combinations(combo, 2)]
            avg_sim = float(np.mean(pair_sims))
            confidences = [support / max(item_supports[it], 1e-6) for it in combo]
            avg_confidence = float(np.mean(confidences))

            orig_total = sum(
                Decimal(str(product_prices[it])) for it in combo
            ).quantize(TWO_PLACES)
            if orig_total <= Decimal("0.00"):
                continue

            # Higher lift/similarity justifies 12%–18% bundle discount to boost basket size
            discount_pct = min(0.18, max(0.10, 0.10 + 0.04 * min(avg_sim, 1.0) + 0.02 * min(lift - 1.0, 2.0)))
            suggested_price = _round_attractive_price(float(orig_total) * (1.0 - discount_pct))
            if suggested_price >= orig_total:
                suggested_price = (orig_total * Decimal("0.90")).quantize(TWO_PLACES)
            savings = (orig_total - suggested_price).quantize(TWO_PLACES)

            score = round(support * 40.0 + avg_sim * 35.0 + min(lift, 3.0) * 8.0, 2)
            candidates.append(
                {
                    "offer_name": "عرض: " + " + ".join(combo),
                    "items": list(combo),
                    "co_occurrence_count": co_count,
                    "support_pct": round(support * 100.0, 1),
                    "confidence_pct": round(avg_confidence * 100.0, 1),
                    "lift": round(lift, 2),
                    "cosine_similarity": round(avg_sim, 3),
                    "original_total": orig_total,
                    "suggested_offer_price": suggested_price,
                    "savings_amount": savings,
                    "score": score,
                    "reason": (
                        f"تكرر بيع هذه الأصناف معاً {co_count} مرة "
                        f"(دعم {support * 100:.1f}%، ارتباط Lift={lift:.2f})؛ "
                        f"يُقترح خصم {savings:.2f} لتشجيع الطلب المجمع."
                    ),
                }
            )

    candidates.sort(key=lambda c: (c["score"], c["co_occurrence_count"]), reverse=True)
    return candidates[:top_n]


class OffersAnalyzer:
    """Reads PostgreSQL invoice history and generates AI-backed bundle offer proposals."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def fetch_completed_baskets(
        self, days: int = 90
    ) -> tuple[list[list[str]], dict[str, Decimal]]:
        """Load completed invoice baskets and active product catalog prices."""
        since = datetime.now() - timedelta(days=days)
        with self.db.transaction() as cur:
            cur.execute(
                """
                SELECT product_name, unit_price
                FROM products
                WHERE is_available = TRUE
                """
            )
            product_prices = {r[0]: Decimal(str(r[1])) for r in cur.fetchall()}

            cur.execute(
                """
                SELECT ii.invoice_id, ii.custom_item_name
                FROM invoice_items ii
                JOIN invoices i ON i.invoice_id = ii.invoice_id
                WHERE i.status = 'مكتملة' AND i.created_at >= %s
                ORDER BY ii.invoice_id
                """,
                (since,),
            )
            grouped: dict[int, list[str]] = {}
            for inv_id, item_name in cur.fetchall():
                grouped.setdefault(int(inv_id), []).append(item_name)

        return list(grouped.values()), product_prices

    def suggest_offers(
        self, days: int = 90, min_support: float = 0.03, top_n: int = 8
    ) -> list[dict[str, Any]]:
        """Analyze recent invoice baskets and return ranked bundle offer recommendations."""
        baskets, prices = self.fetch_completed_baskets(days=days)
        return analyze_baskets_for_offers(
            baskets=baskets,
            product_prices=prices,
            min_support=min_support,
            top_n=top_n,
        )

    def publish_offer(self, actor_user_id: int, suggestion: dict[str, Any]) -> int:
        """Persist a recommended offer to the database so it appears in the POS Offers tab."""
        items_payload = [{"name": name, "quantity": 1} for name in suggestion["items"]]
        return self.db.save_offer(
            actor_user_id=actor_user_id,
            offer_name=suggestion["offer_name"],
            bundle_price=suggestion["suggested_offer_price"],
            original_total=suggestion["original_total"],
            items=items_payload,
            description=suggestion.get("reason", ""),
        )
