"""Thermal receipt formatting and printing (80mm / 58mm ESC/POS + file fallback)."""

from __future__ import annotations

import logging
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

from config_loader import BASE_DIR, load_settings

logger = logging.getLogger(__name__)
DEFAULT_RECEIPTS_DIR = BASE_DIR / "exports" / "receipts"


def _fmt_money(amount: Any, currency: str) -> str:
    val = Decimal(str(amount)).quantize(Decimal("0.01"))
    return f"{val:.2f} {currency}"


def _line(char: str = "-", width: int = 42) -> str:
    return char * width


def _center(text: str, width: int) -> str:
    return text.center(width)


class ReceiptPrinter:
    """Formats and prints sale, credit-payment, and shift-close receipts."""

    def __init__(
        self,
        settings: dict[str, Any] | None = None,
        receipts_dir: Path | str = DEFAULT_RECEIPTS_DIR,
        print_backend: Callable[[str, str], None] | None = None,
    ) -> None:
        self.settings = settings if settings is not None else load_settings()
        self.receipts_dir = Path(receipts_dir)
        self.print_backend = print_backend
        printer_cfg = self.settings.get("printer", {})
        self.printer_name = str(printer_cfg.get("printer_name", "POS-80"))
        paper_mm = int(printer_cfg.get("paper_width_mm", 80))
        self.width = 32 if paper_mm <= 58 else 44
        self.currency = str(self.settings.get("currency", "ر.ي"))
        self.project_name = str(self.settings.get("project_name", "Buffet POS"))
        self.footer = str(printer_cfg.get("receipt_footer", ""))

    def format_sale_receipt(
        self,
        invoice: dict[str, Any],
        cash_tendered: Decimal | float | str | None = None,
    ) -> str:
        """Render a formatted sale receipt for 80mm or 58mm thermal paper."""
        w = self.width
        created = invoice.get("created_at") or datetime.now()
        if isinstance(created, datetime):
            date_str = created.strftime("%Y-%m-%d %H:%M")
        else:
            date_str = str(created)

        lines = [
            _center(self.project_name, w),
            _line("=", w),
            f"فاتورة رقم: #{invoice['invoice_id']}",
            f"التاريخ: {date_str}",
            f"الكاشير: {invoice.get('cashier_name', '')}",
            f"الدفع: {invoice['payment_type']}",
        ]
        if invoice.get("customer_name"):
            lines.append(f"العميل: {invoice['customer_name']}")
        lines.append(_line("-", w))

        for item in invoice.get("items", []):
            name = str(item["custom_item_name"])
            qty = int(item["quantity"])
            unit_p = Decimal(str(item["unit_price"]))
            sub = item.get("subtotal")
            if sub is None:
                sub = unit_p * qty
            lines.append(name)
            lines.append(
                f"  {qty} x {unit_p:.2f} = {_fmt_money(sub, self.currency)}"
            )

        lines.append(_line("-", w))
        discount = Decimal(str(invoice.get("discount_amount", "0.00")))
        tax = Decimal(str(invoice.get("tax_amount", "0.00")))
        total = Decimal(str(invoice["total_amount"]))

        if discount > 0:
            lines.append(f"الخصم: -{_fmt_money(discount, self.currency)}")
        if tax > 0:
            lines.append(f"الضريبة: {_fmt_money(tax, self.currency)}")
        lines.append(f"الإجمالي النهائي: {_fmt_money(total, self.currency)}")

        if cash_tendered is not None and invoice["payment_type"] == "نقد":
            paid = Decimal(str(cash_tendered)).quantize(Decimal("0.01"))
            change = max(Decimal("0.00"), paid - total)
            lines.append(f"المدفوع: {_fmt_money(paid, self.currency)}")
            lines.append(f"الباقي: {_fmt_money(change, self.currency)}")

        lines.append(_line("=", w))
        if self.footer:
            lines.append(_center(self.footer, w))
        return "\n".join(lines) + "\n"

    def format_payment_receipt(self, payment: dict[str, Any]) -> str:
        """Render a customer credit repayment cash voucher."""
        w = self.width
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        lines = [
            _center(self.project_name, w),
            _center("إيصال استلام سداد آجل", w),
            _line("=", w),
            f"رقم السند: #{payment['payment_id']}",
            f"التاريخ: {now_str}",
            f"رقم الوردية: #{payment['shift_id']}",
            f"العميل: {payment['customer_name']}",
            f"طريقة السداد: {payment['payment_method']}",
            _line("-", w),
            f"المبلغ المستلم: {_fmt_money(payment['amount_paid'], self.currency)}",
            f"الرصيد المتبقي: {_fmt_money(payment['remaining_balance'], self.currency)}",
            f"المستلم: {payment.get('received_by_name', '')}",
            _line("=", w),
        ]
        if self.footer:
            lines.append(_center(self.footer, w))
        return "\n".join(lines) + "\n"

    def format_shift_close_receipt(self, summary: dict[str, Any]) -> str:
        """Render a shift closing & cash reconciliation summary."""
        w = self.width
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
        lines = [
            _center(self.project_name, w),
            _center("تقرير إغلاق الوردية والجرد", w),
            _line("=", w),
            f"رقم الوردية: #{summary['shift_id']}",
            f"الكاشير: {summary.get('cashier_name', '')}",
            f"تاريخ الإغلاق: {now_str}",
            _line("-", w),
            f"العُهدة الافتتاحية: {_fmt_money(summary['opening_cash'], self.currency)}",
            f"مبيعات النقد: {_fmt_money(summary['cash_sales'], self.currency)}",
            f"تحصيلات الآجل النقدية: {_fmt_money(summary['cash_repayments'], self.currency)}",
            f"المرتجعات النقدية: -{_fmt_money(summary['cash_refunds'], self.currency)}",
            _line("-", w),
            f"النقد المتوقع: {_fmt_money(summary['expected_closing_cash'], self.currency)}",
            f"النقد الفعلي: {_fmt_money(summary['actual_closing_cash'], self.currency)}",
            f"الفارق (عجز/زيادة): {_fmt_money(summary['cash_variance'], self.currency)}",
            _line("=", w),
        ]
        return "\n".join(lines) + "\n"

    def print_text(self, receipt_text: str, prefix: str = "receipt") -> dict[str, Any]:
        """Send receipt text to printer backend, falling back to saving a .txt file."""
        if self.print_backend is not None:
            self.print_backend(self.printer_name, receipt_text)
            return {"printed": True, "mode": "backend", "path": None}

        # Attempt Windows raw spooler if pywin32 is available
        try:
            import win32print  # type: ignore

            handle = win32print.OpenPrinter(self.printer_name)
            try:
                win32print.StartDocPrinter(handle, 1, ("POS Receipt", None, "RAW"))
                win32print.StartPagePrinter(handle)
                win32print.WritePrinter(handle, receipt_text.encode("utf-8"))
                win32print.EndPagePrinter(handle)
                win32print.EndDocPrinter(handle)
            finally:
                win32print.ClosePrinter(handle)
            return {"printed": True, "mode": "win32print", "path": None}
        except Exception as exc:
            logger.info("Physical printer unavailable (%s); saving receipt file.", exc)

        self.receipts_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        out_file = self.receipts_dir / f"{prefix}_{stamp}.txt"
        out_file.write_text(receipt_text, encoding="utf-8")
        return {"printed": False, "mode": "file_fallback", "path": str(out_file)}
