"""PostgreSQL database layer and ACID transaction workflows for Buffet POS."""

from __future__ import annotations

import json
import socket
from contextlib import contextmanager
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any, Iterator

from config_loader import BASE_DIR, get_db_config, load_settings

DEFAULT_SCHEMA_PATH = BASE_DIR / "sql" / "schema.sql"
TWO_PLACES = Decimal("0.01")


def _quantize_money(value: Decimal | int | float | str) -> Decimal:
    """Normalize any numeric input to 2 decimal places."""
    return Decimal(str(value)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _import_pg_driver() -> tuple[str, Any]:
    """Load psycopg (v3) or psycopg2, raising a clear error if neither is installed."""
    try:
        import psycopg  # type: ignore

        return ("psycopg", psycopg)
    except ImportError:
        pass
    try:
        import psycopg2  # type: ignore

        return ("psycopg2", psycopg2)
    except ImportError as exc:
        raise RuntimeError(
            "PostgreSQL driver not found. Install dependencies with: pip install -r requirements.txt"
        ) from exc


class DatabaseError(Exception):
    """Base domain error for database and business-rule failures."""


class CreditLimitExceededError(DatabaseError):
    """Raised when a credit sale exceeds a customer's allowed credit_limit."""


class InsufficientBalanceError(DatabaseError):
    """Raised when a payment exceeds the customer's outstanding credit_balance."""


class ShiftStateError(DatabaseError):
    """Raised on invalid shift open/close transitions."""


class DatabaseManager:
    """Manages PostgreSQL connections, schema initialization, and ACID transactions."""

    def __init__(
        self,
        settings: dict[str, Any] | None = None,
        connection_factory: Any | None = None,
    ) -> None:
        self.settings = settings if settings is not None else load_settings()
        self._connection_factory = connection_factory

    def get_connection(self) -> Any:
        """Open a new PostgreSQL connection with autocommit disabled."""
        if self._connection_factory is not None:
            return self._connection_factory()

        driver_name, driver = _import_pg_driver()
        db_cfg = get_db_config(self.settings, require_password=True)
        conn = driver.connect(
            host=db_cfg["host"],
            port=int(db_cfg["port"]),
            dbname=db_cfg["dbname"],
            user=db_cfg["user"],
            password=db_cfg["password"],
        )
        if driver_name == "psycopg":
            conn.autocommit = False
        else:
            conn.autocommit = False
        return conn

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        """Provide a cursor inside an atomic COMMIT/ROLLBACK transaction."""
        conn = self.get_connection()
        try:
            with conn.cursor() as cur:
                yield cur
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize_schema(self, schema_path: Path | str = DEFAULT_SCHEMA_PATH) -> None:
        """Execute schema.sql idempotently inside a transaction."""
        sql_text = Path(schema_path).read_text(encoding="utf-8")
        with self.transaction() as cur:
            cur.execute(sql_text)

    def log_audit(
        self,
        cur: Any,
        user_id: int | None,
        action_type: str,
        target_table: str | None = None,
        target_id: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        """Insert an audit_logs entry using an active transaction cursor."""
        cur.execute(
            """
            INSERT INTO audit_logs (user_id, action_type, target_table, target_id, details, machine_name)
            VALUES (%s, %s, %s, %s, %s::jsonb, %s)
            """,
            (
                user_id,
                action_type,
                target_table,
                target_id,
                json.dumps(details or {}, ensure_ascii=False),
                socket.gethostname(),
            ),
        )

    def open_shift(
        self, user_id: int, opening_cash: Decimal | float | str = "0.00"
    ) -> int:
        """Open a new shift for user_id if they do not already have an open shift."""
        opening = _quantize_money(opening_cash)
        if opening < Decimal("0.00"):
            raise ShiftStateError("Opening cash cannot be negative.")

        with self.transaction() as cur:
            cur.execute(
                "SELECT shift_id FROM shifts WHERE user_id = %s AND status = 'مفتوحة'",
                (user_id,),
            )
            if cur.fetchone() is not None:
                raise ShiftStateError("User already has an active open shift.")

            cur.execute(
                """
                INSERT INTO shifts (user_id, opening_cash, status)
                VALUES (%s, %s, 'مفتوحة')
                RETURNING shift_id
                """,
                (user_id, opening),
            )
            shift_id = int(cur.fetchone()[0])
            self.log_audit(
                cur,
                user_id=user_id,
                action_type="SHIFT_OPEN",
                target_table="shifts",
                target_id=shift_id,
                details={"opening_cash": str(opening)},
            )
            return shift_id

    def create_invoice(
        self,
        shift_id: int,
        user_id: int,
        payment_type: str,
        items: list[dict[str, Any]],
        customer_id: int | None = None,
        discount_amount: Decimal | float | str = "0.00",
        tax_rate: Decimal | float | str | None = None,
        status: str = "مكتملة",
        hold_note: str | None = None,
        allow_credit_override: bool = False,
    ) -> int:
        """Atomically create an invoice + line items and update credit_balance if credit."""
        if not items:
            raise DatabaseError("Cannot create an invoice without at least one item.")
        if payment_type == "آجل" and customer_id is None:
            raise DatabaseError("Credit invoices ('آجل') require a customer_id.")

        effective_tax_rate = Decimal(
            str(self.settings["tax_rate"] if tax_rate is None else tax_rate)
        )
        discount = _quantize_money(discount_amount)
        gross_total = sum(
            _quantize_money(item["unit_price"]) * int(item["quantity"])
            for item in items
        )
        taxable_amount = max(Decimal("0.00"), gross_total - discount)
        tax_amount = _quantize_money(taxable_amount * effective_tax_rate)
        total_amount = _quantize_money(taxable_amount + tax_amount)

        with self.transaction() as cur:
            if payment_type == "آجل" and status == "مكتملة":
                cur.execute(
                    """
                    SELECT credit_limit, credit_balance, is_active
                    FROM customers
                    WHERE customer_id = %s
                    FOR UPDATE
                    """,
                    (customer_id,),
                )
                row = cur.fetchone()
                if row is None:
                    raise DatabaseError(f"Customer {customer_id} not found.")
                credit_limit, credit_balance, is_active = (
                    _quantize_money(row[0]),
                    _quantize_money(row[1]),
                    bool(row[2]),
                )
                if not is_active:
                    raise DatabaseError("Selected customer account is inactive.")
                projected = credit_balance + total_amount
                if projected > credit_limit and not allow_credit_override:
                    raise CreditLimitExceededError(
                        f"Projected balance {projected} exceeds credit limit {credit_limit}."
                    )
                cur.execute(
                    "UPDATE customers SET credit_balance = %s WHERE customer_id = %s",
                    (projected, customer_id),
                )

            cur.execute(
                """
                INSERT INTO invoices (
                    shift_id, user_id, payment_type, customer_id,
                    discount_amount, tax_rate_applied, tax_amount,
                    total_amount, status, hold_note
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING invoice_id
                """,
                (
                    shift_id,
                    user_id,
                    payment_type,
                    customer_id,
                    discount,
                    effective_tax_rate,
                    tax_amount,
                    total_amount,
                    status,
                    hold_note,
                ),
            )
            invoice_id = int(cur.fetchone()[0])

            for item in items:
                cur.execute(
                    """
                    INSERT INTO invoice_items (
                        invoice_id, product_id, custom_item_name, quantity, unit_price
                    )
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (
                        invoice_id,
                        item.get("product_id"),
                        item["custom_item_name"],
                        int(item["quantity"]),
                        _quantize_money(item["unit_price"]),
                    ),
                )

            self.log_audit(
                cur,
                user_id=user_id,
                action_type="INVOICE_CREATE",
                target_table="invoices",
                target_id=invoice_id,
                details={
                    "payment_type": payment_type,
                    "status": status,
                    "total_amount": str(total_amount),
                    "customer_id": customer_id,
                },
            )
            return invoice_id

    def record_customer_payment(
        self,
        customer_id: int,
        shift_id: int,
        received_by_user_id: int,
        amount_paid: Decimal | float | str,
        payment_method: str = "نقد",
        notes: str | None = None,
    ) -> int:
        """Atomically record a customer credit repayment linked to a shift."""
        amount = _quantize_money(amount_paid)
        if amount <= Decimal("0.00"):
            raise DatabaseError("Payment amount must be greater than zero.")

        with self.transaction() as cur:
            cur.execute(
                "SELECT credit_balance FROM customers WHERE customer_id = %s FOR UPDATE",
                (customer_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise DatabaseError(f"Customer {customer_id} not found.")
            balance = _quantize_money(row[0])
            if amount > balance:
                raise InsufficientBalanceError(
                    f"Payment {amount} exceeds current credit balance {balance}."
                )

            new_balance = _quantize_money(balance - amount)
            cur.execute(
                "UPDATE customers SET credit_balance = %s WHERE customer_id = %s",
                (new_balance, customer_id),
            )
            cur.execute(
                """
                INSERT INTO customer_payments (
                    customer_id, shift_id, received_by_user_id,
                    amount_paid, payment_method, notes
                )
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING payment_id
                """,
                (
                    customer_id,
                    shift_id,
                    received_by_user_id,
                    amount,
                    payment_method,
                    notes,
                ),
            )
            payment_id = int(cur.fetchone()[0])
            self.log_audit(
                cur,
                user_id=received_by_user_id,
                action_type="CUSTOMER_PAYMENT",
                target_table="customer_payments",
                target_id=payment_id,
                details={
                    "customer_id": customer_id,
                    "shift_id": shift_id,
                    "amount_paid": str(amount),
                    "payment_method": payment_method,
                },
            )
            return payment_id

    def refund_invoice(
        self,
        invoice_id: int,
        user_id: int,
        refund_shift_id: int,
        refund_reason: str,
    ) -> None:
        """Atomically mark a completed invoice as refunded and adjust customer balance if credit."""
        with self.transaction() as cur:
            cur.execute(
                """
                SELECT payment_type, customer_id, total_amount, status
                FROM invoices
                WHERE invoice_id = %s
                FOR UPDATE
                """,
                (invoice_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise DatabaseError(f"Invoice {invoice_id} not found.")
            payment_type, customer_id, total_amount, status = row
            if status != "مكتملة":
                raise DatabaseError(
                    f"Only completed invoices can be refunded (current status: {status})."
                )

            amount = _quantize_money(total_amount)
            if payment_type == "آجل" and customer_id is not None:
                cur.execute(
                    "SELECT credit_balance FROM customers WHERE customer_id = %s FOR UPDATE",
                    (customer_id,),
                )
                cust_row = cur.fetchone()
                if cust_row is not None:
                    new_balance = max(Decimal("0.00"), _quantize_money(cust_row[0]) - amount)
                    cur.execute(
                        "UPDATE customers SET credit_balance = %s WHERE customer_id = %s",
                        (new_balance, customer_id),
                    )

            cur.execute(
                """
                UPDATE invoices
                SET status = 'مسترجعة',
                    refund_shift_id = %s,
                    refund_reason = %s,
                    updated_at = CURRENT_TIMESTAMP
                WHERE invoice_id = %s
                """,
                (refund_shift_id, refund_reason, invoice_id),
            )
            self.log_audit(
                cur,
                user_id=user_id,
                action_type="INVOICE_REFUND",
                target_table="invoices",
                target_id=invoice_id,
                details={
                    "refund_shift_id": refund_shift_id,
                    "refund_reason": refund_reason,
                    "amount": str(amount),
                },
            )

    def _compute_shift_cash_totals(
        self, cur: Any, shift_id: int, opening_cash: Decimal
    ) -> dict[str, Decimal]:
        """Compute cash sales, repayments, refunds, and expected drawer cash for a shift."""
        cur.execute(
            """
            SELECT COALESCE(SUM(total_amount), 0)
            FROM invoices
            WHERE shift_id = %s
              AND payment_type = 'نقد'
              AND status IN ('مكتملة', 'مسترجعة')
            """,
            (shift_id,),
        )
        cash_sales = _quantize_money(cur.fetchone()[0])

        cur.execute(
            """
            SELECT COALESCE(SUM(total_amount), 0)
            FROM invoices
            WHERE refund_shift_id = %s
              AND payment_type = 'نقد'
              AND status = 'مسترجعة'
            """,
            (shift_id,),
        )
        cash_refunds = _quantize_money(cur.fetchone()[0])

        cur.execute(
            """
            SELECT COALESCE(SUM(amount_paid), 0)
            FROM customer_payments
            WHERE shift_id = %s AND payment_method = 'نقد'
            """,
            (shift_id,),
        )
        cash_repayments = _quantize_money(cur.fetchone()[0])

        expected = _quantize_money(
            opening_cash + cash_sales + cash_repayments - cash_refunds
        )
        return {
            "opening_cash": opening_cash,
            "cash_sales": cash_sales,
            "cash_repayments": cash_repayments,
            "cash_refunds": cash_refunds,
            "expected_closing_cash": expected,
        }

    def get_active_shift(self, user_id: int) -> dict[str, Any] | None:
        """Return the currently open shift for user_id, or None."""
        with self.transaction() as cur:
            cur.execute(
                """
                SELECT shift_id, opened_at, opening_cash
                FROM shifts
                WHERE user_id = %s AND status = 'مفتوحة'
                """,
                (user_id,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return {
                "shift_id": int(row[0]),
                "opened_at": row[1],
                "opening_cash": _quantize_money(row[2]),
            }

    def get_shift_preview(self, shift_id: int) -> dict[str, Any]:
        """Return live drawer cash breakdown before closing a shift."""
        with self.transaction() as cur:
            cur.execute(
                """
                SELECT s.opening_cash, s.opened_at, s.status, u.full_name
                FROM shifts s
                JOIN users u ON u.user_id = s.user_id
                WHERE s.shift_id = %s
                """,
                (shift_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise ShiftStateError(f"Shift {shift_id} not found.")
            opening_cash = _quantize_money(row[0])
            totals = self._compute_shift_cash_totals(cur, shift_id, opening_cash)
            return {
                "shift_id": shift_id,
                "opened_at": row[1],
                "status": row[2],
                "cashier_name": row[3],
                **totals,
            }

    def list_available_products(self) -> list[dict[str, Any]]:
        """Return available products ordered by category and name."""
        with self.transaction() as cur:
            cur.execute(
                """
                SELECT product_id, product_name, category, unit_price
                FROM products
                WHERE is_available = TRUE
                ORDER BY category, product_name
                """
            )
            return [
                {
                    "product_id": int(r[0]),
                    "product_name": r[1],
                    "category": r[2],
                    "unit_price": _quantize_money(r[3]),
                }
                for r in cur.fetchall()
            ]

    def list_active_customers(self) -> list[dict[str, Any]]:
        """Return active credit customers ordered by name."""
        with self.transaction() as cur:
            cur.execute(
                """
                SELECT customer_id, customer_name, phone, credit_limit, credit_balance
                FROM customers
                WHERE is_active = TRUE
                ORDER BY customer_name
                """
            )
            return [
                {
                    "customer_id": int(r[0]),
                    "customer_name": r[1],
                    "phone": r[2] or "",
                    "credit_limit": _quantize_money(r[3]),
                    "credit_balance": _quantize_money(r[4]),
                }
                for r in cur.fetchall()
            ]

    def list_held_invoices(self) -> list[dict[str, Any]]:
        """Return all held ('معلقة') invoices."""
        with self.transaction() as cur:
            cur.execute(
                """
                SELECT invoice_id, created_at, total_amount, hold_note, payment_type, customer_id
                FROM invoices
                WHERE status = 'معلقة'
                ORDER BY created_at DESC
                """
            )
            return [
                {
                    "invoice_id": int(r[0]),
                    "created_at": r[1],
                    "total_amount": _quantize_money(r[2]),
                    "hold_note": r[3] or "",
                    "payment_type": r[4],
                    "customer_id": r[5],
                }
                for r in cur.fetchall()
            ]

    def get_invoice_with_items(self, invoice_id: int) -> dict[str, Any]:
        """Load an invoice header and its line items."""
        with self.transaction() as cur:
            cur.execute(
                """
                SELECT i.invoice_id, i.shift_id, i.user_id, i.created_at,
                       i.payment_type, i.customer_id, i.discount_amount,
                       i.tax_rate_applied, i.tax_amount, i.total_amount,
                       i.status, i.hold_note, u.full_name, c.customer_name
                FROM invoices i
                JOIN users u ON u.user_id = i.user_id
                LEFT JOIN customers c ON c.customer_id = i.customer_id
                WHERE i.invoice_id = %s
                """,
                (invoice_id,),
            )
            inv = cur.fetchone()
            if inv is None:
                raise DatabaseError(f"Invoice {invoice_id} not found.")

            cur.execute(
                """
                SELECT product_id, custom_item_name, quantity, unit_price, subtotal
                FROM invoice_items
                WHERE invoice_id = %s
                ORDER BY item_detail_id
                """,
                (invoice_id,),
            )
            items = [
                {
                    "product_id": r[0],
                    "custom_item_name": r[1],
                    "quantity": int(r[2]),
                    "unit_price": _quantize_money(r[3]),
                    "subtotal": _quantize_money(r[4]),
                }
                for r in cur.fetchall()
            ]
            return {
                "invoice_id": int(inv[0]),
                "shift_id": int(inv[1]),
                "user_id": int(inv[2]),
                "created_at": inv[3],
                "payment_type": inv[4],
                "customer_id": inv[5],
                "discount_amount": _quantize_money(inv[6]),
                "tax_rate_applied": Decimal(str(inv[7])),
                "tax_amount": _quantize_money(inv[8]),
                "total_amount": _quantize_money(inv[9]),
                "status": inv[10],
                "hold_note": inv[11] or "",
                "cashier_name": inv[12],
                "customer_name": inv[13],
                "items": items,
            }

    def delete_held_invoice(self, invoice_id: int) -> None:
        """Delete a held invoice before replacing it or discarding it."""
        with self.transaction() as cur:
            cur.execute(
                "DELETE FROM invoices WHERE invoice_id = %s AND status = 'معلقة'",
                (invoice_id,),
            )

    def create_customer(
        self,
        actor_user_id: int,
        customer_name: str,
        phone: str = "",
        credit_limit: Decimal | float | str = "0.00",
    ) -> int:
        """Register a new credit customer and log creation in audit_logs."""
        name = customer_name.strip()
        if not name:
            raise DatabaseError("Customer name is required.")
        limit_val = _quantize_money(credit_limit)
        if limit_val < Decimal("0.00"):
            raise DatabaseError("Credit limit cannot be negative.")

        with self.transaction() as cur:
            cur.execute(
                """
                INSERT INTO customers (customer_name, phone, credit_limit)
                VALUES (%s, %s, %s)
                RETURNING customer_id
                """,
                (name, phone.strip(), limit_val),
            )
            customer_id = int(cur.fetchone()[0])
            self.log_audit(
                cur,
                user_id=actor_user_id,
                action_type="CUSTOMER_CREATE",
                target_table="customers",
                target_id=customer_id,
                details={"customer_name": name, "credit_limit": str(limit_val)},
            )
            return customer_id

    def update_customer_credit_limit(
        self,
        actor_user_id: int,
        customer_id: int,
        credit_limit: Decimal | float | str,
    ) -> None:
        """Update a customer's credit limit and record audit_logs."""
        limit_val = _quantize_money(credit_limit)
        if limit_val < Decimal("0.00"):
            raise DatabaseError("Credit limit cannot be negative.")

        with self.transaction() as cur:
            cur.execute(
                "UPDATE customers SET credit_limit = %s WHERE customer_id = %s",
                (limit_val, customer_id),
            )
            self.log_audit(
                cur,
                user_id=actor_user_id,
                action_type="CUSTOMER_LIMIT_UPDATE",
                target_table="customers",
                target_id=customer_id,
                details={"credit_limit": str(limit_val)},
            )

    def get_recent_audit_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        """Return latest audit_logs joined with actor username."""
        with self.transaction() as cur:
            cur.execute(
                """
                SELECT a.log_id, a.created_at, COALESCE(u.username, 'system'),
                       a.action_type, COALESCE(a.target_table, '—'),
                       a.target_id, a.details, COALESCE(a.machine_name, '')
                FROM audit_logs a
                LEFT JOIN users u ON u.user_id = a.user_id
                ORDER BY a.created_at DESC, a.log_id DESC
                LIMIT %s
                """,
                (int(limit),),
            )
            return [
                {
                    "log_id": int(r[0]),
                    "created_at": r[1],
                    "username": r[2],
                    "action_type": r[3],
                    "target_table": r[4],
                    "target_id": r[5],
                    "details": r[6] if isinstance(r[6], dict) else {},
                    "machine_name": r[7],
                }
                for r in cur.fetchall()
            ]

    def list_active_offers(self) -> list[dict[str, Any]]:
        """Return active promotional offers for the POS Offers tab."""
        with self.transaction() as cur:
            cur.execute(
                """
                SELECT offer_id, offer_name, description, bundle_price, original_total, items_json
                FROM offers
                WHERE is_active = TRUE
                ORDER BY offer_id DESC
                """
            )
            return [
                {
                    "offer_id": int(r[0]),
                    "offer_name": r[1],
                    "description": r[2] or "",
                    "bundle_price": _quantize_money(r[3]),
                    "original_total": _quantize_money(r[4]),
                    "items": r[5] if isinstance(r[5], list) else [],
                }
                for r in cur.fetchall()
            ]

    def save_offer(
        self,
        actor_user_id: int,
        offer_name: str,
        bundle_price: Decimal | float | str,
        original_total: Decimal | float | str,
        items: list[dict[str, Any]],
        description: str = "",
    ) -> int:
        """Create and activate a bundle offer and record audit_logs."""
        name = offer_name.strip()
        if not name:
            raise DatabaseError("Offer name is required.")
        b_price = _quantize_money(bundle_price)
        orig = _quantize_money(original_total)
        with self.transaction() as cur:
            cur.execute(
                """
                INSERT INTO offers (offer_name, description, bundle_price, original_total, items_json, is_active)
                VALUES (%s, %s, %s, %s, %s::jsonb, TRUE)
                RETURNING offer_id
                """,
                (
                    name,
                    description.strip(),
                    b_price,
                    orig,
                    json.dumps(items, ensure_ascii=False),
                ),
            )
            offer_id = int(cur.fetchone()[0])
            self.log_audit(
                cur,
                user_id=actor_user_id,
                action_type="OFFER_CREATE",
                target_table="offers",
                target_id=offer_id,
                details={"offer_name": name, "bundle_price": str(b_price)},
            )
            return offer_id

    def toggle_offer(self, actor_user_id: int, offer_id: int, is_active: bool) -> None:
        """Activate or deactivate an existing offer."""
        with self.transaction() as cur:
            cur.execute(
                "UPDATE offers SET is_active = %s WHERE offer_id = %s",
                (bool(is_active), offer_id),
            )
            self.log_audit(
                cur,
                user_id=actor_user_id,
                action_type="OFFER_TOGGLE",
                target_table="offers",
                target_id=offer_id,
                details={"is_active": bool(is_active)},
            )

    def close_shift(
        self,
        shift_id: int,
        closed_by_user_id: int,
        actual_closing_cash: Decimal | float | str,
    ) -> dict[str, Decimal]:
        """Reconcile expected vs actual drawer cash and close an active shift."""
        actual = _quantize_money(actual_closing_cash)
        if actual < Decimal("0.00"):
            raise ShiftStateError("Actual closing cash cannot be negative.")

        with self.transaction() as cur:
            cur.execute(
                """
                SELECT opening_cash, status
                FROM shifts
                WHERE shift_id = %s
                FOR UPDATE
                """,
                (shift_id,),
            )
            shift_row = cur.fetchone()
            if shift_row is None:
                raise ShiftStateError(f"Shift {shift_id} not found.")
            opening_cash = _quantize_money(shift_row[0])
            if shift_row[1] != "مفتوحة":
                raise ShiftStateError(f"Shift {shift_id} is already closed.")

            totals = self._compute_shift_cash_totals(cur, shift_id, opening_cash)
            expected = totals["expected_closing_cash"]
            variance = _quantize_money(actual - expected)

            cur.execute(
                """
                UPDATE shifts
                SET expected_closing_cash = %s,
                    actual_closing_cash = %s,
                    closed_at = CURRENT_TIMESTAMP,
                    status = 'مغلقة'
                WHERE shift_id = %s
                """,
                (expected, actual, shift_id),
            )
            self.log_audit(
                cur,
                user_id=closed_by_user_id,
                action_type="SHIFT_CLOSE",
                target_table="shifts",
                target_id=shift_id,
                details={
                    "opening_cash": str(totals["opening_cash"]),
                    "cash_sales": str(totals["cash_sales"]),
                    "cash_repayments": str(totals["cash_repayments"]),
                    "cash_refunds": str(totals["cash_refunds"]),
                    "expected_closing_cash": str(expected),
                    "actual_closing_cash": str(actual),
                    "cash_variance": str(variance),
                },
            )
            return {
                **totals,
                "actual_closing_cash": actual,
                "cash_variance": variance,
            }
