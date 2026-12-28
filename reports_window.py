"""Shared reporting queries, CSV/Excel/PDF exports, and Tkinter ReportsWindow."""

from __future__ import annotations

import csv
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

from config_loader import BASE_DIR, load_settings
from database import DatabaseManager
from email_notifier import EmailNotifier
from permissions import has_permission, require_permission
from product_images import apply_window_icon

DEFAULT_EXPORTS_DIR = BASE_DIR / "exports"


class ReportsService:
    """Shared reporting queries and file export utilities for Tkinter & Flask."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def get_sales_report(
        self,
        start_date: date | datetime,
        end_date: date | datetime,
        cashier_user_id: int | None = None,
        payment_type: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        """Return filtered invoices and summary totals for [start_date, end_date]."""
        start_dt = (
            datetime.combine(start_date, datetime.min.time())
            if isinstance(start_date, date) and not isinstance(start_date, datetime)
            else start_date
        )
        end_dt = (
            datetime.combine(end_date + timedelta(days=1), datetime.min.time())
            if isinstance(end_date, date) and not isinstance(end_date, datetime)
            else end_date
        )

        clauses = ["i.created_at >= %s", "i.created_at < %s"]
        params: list[Any] = [start_dt, end_dt]

        if cashier_user_id is not None:
            clauses.append("i.user_id = %s")
            params.append(cashier_user_id)
        if payment_type:
            clauses.append("i.payment_type = %s")
            params.append(payment_type)
        if status:
            clauses.append("i.status = %s")
            params.append(status)

        where_sql = " AND ".join(clauses)
        with self.db.transaction() as cur:
            cur.execute(
                f"""
                SELECT i.invoice_id, i.created_at, u.full_name, i.payment_type,
                       COALESCE(c.customer_name, '—'), i.total_amount, i.status
                FROM invoices i
                JOIN users u ON u.user_id = i.user_id
                LEFT JOIN customers c ON c.customer_id = i.customer_id
                WHERE {where_sql}
                ORDER BY i.created_at DESC
                """,
                tuple(params),
            )
            rows = [
                {
                    "invoice_id": int(r[0]),
                    "created_at": r[1],
                    "cashier_name": r[2],
                    "payment_type": r[3],
                    "customer_name": r[4],
                    "total_amount": Decimal(str(r[5])),
                    "status": r[6],
                }
                for r in cur.fetchall()
            ]

        completed = [r for r in rows if r["status"] == "مكتملة"]
        cash_total = sum(
            (r["total_amount"] for r in completed if r["payment_type"] == "نقد"),
            Decimal("0.00"),
        )
        credit_total = sum(
            (r["total_amount"] for r in completed if r["payment_type"] == "آجل"),
            Decimal("0.00"),
        )
        return {
            "rows": rows,
            "completed_count": len(completed),
            "cash_total": cash_total,
            "credit_total": credit_total,
            "grand_total": cash_total + credit_total,
        }

    def get_item_movement_report(
        self,
        start_date: date | datetime,
        end_date: date | datetime,
    ) -> list[dict[str, Any]]:
        """Return item sales quantities and revenue ordered from highest to lowest."""
        start_dt = (
            datetime.combine(start_date, datetime.min.time())
            if isinstance(start_date, date) and not isinstance(start_date, datetime)
            else start_date
        )
        end_dt = (
            datetime.combine(end_date + timedelta(days=1), datetime.min.time())
            if isinstance(end_date, date) and not isinstance(end_date, datetime)
            else end_date
        )
        with self.db.transaction() as cur:
            cur.execute(
                """
                SELECT ii.custom_item_name,
                       COALESCE(p.category, 'مخصص'),
                       SUM(ii.quantity) AS total_qty,
                       SUM(ii.subtotal) AS total_revenue
                FROM invoice_items ii
                JOIN invoices i ON i.invoice_id = ii.invoice_id
                LEFT JOIN products p ON p.product_id = ii.product_id
                WHERE i.status = 'مكتملة'
                  AND i.created_at >= %s
                  AND i.created_at < %s
                GROUP BY ii.custom_item_name, COALESCE(p.category, 'مخصص')
                ORDER BY total_qty DESC, total_revenue DESC
                """,
                (start_dt, end_dt),
            )
            return [
                {
                    "item_name": r[0],
                    "category": r[1],
                    "total_qty": int(r[2]),
                    "total_revenue": Decimal(str(r[3])),
                }
                for r in cur.fetchall()
            ]

    def get_credit_ledger_report(self) -> dict[str, Any]:
        """Return all credit customers with balances, limits, and recent repayments."""
        with self.db.transaction() as cur:
            cur.execute(
                """
                SELECT customer_id, customer_name, phone, credit_limit, credit_balance, is_active
                FROM customers
                ORDER BY credit_balance DESC, customer_name
                """
            )
            customers = [
                {
                    "customer_id": int(r[0]),
                    "customer_name": r[1],
                    "phone": r[2] or "",
                    "credit_limit": Decimal(str(r[3])),
                    "credit_balance": Decimal(str(r[4])),
                    "remaining_limit": max(
                        Decimal("0.00"), Decimal(str(r[3])) - Decimal(str(r[4]))
                    ),
                    "is_active": bool(r[5]),
                }
                for r in cur.fetchall()
            ]

            cur.execute(
                """
                SELECT cp.payment_id, c.customer_name, cp.amount_paid,
                       cp.payment_method, cp.paid_at, u.full_name, cp.shift_id
                FROM customer_payments cp
                JOIN customers c ON c.customer_id = cp.customer_id
                JOIN users u ON u.user_id = cp.received_by_user_id
                ORDER BY cp.paid_at DESC
                LIMIT 100
                """
            )
            payments = [
                {
                    "payment_id": int(r[0]),
                    "customer_name": r[1],
                    "amount_paid": Decimal(str(r[2])),
                    "payment_method": r[3],
                    "paid_at": r[4],
                    "received_by": r[5],
                    "shift_id": int(r[6]),
                }
                for r in cur.fetchall()
            ]
        total_debt = sum((c["credit_balance"] for c in customers), Decimal("0.00"))
        return {"customers": customers, "payments": payments, "total_debt": total_debt}

    @staticmethod
    def export_to_csv(
        headers: list[str], rows: list[list[Any]], output_path: Path | str
    ) -> Path:
        """Export tabular data to UTF-8 BOM CSV for Excel compatibility."""
        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(headers)
            writer.writerows(rows)
        return path

    @staticmethod
    def export_to_excel(
        sheet_name: str,
        headers: list[str],
        rows: list[list[Any]],
        output_path: Path | str,
    ) -> Path:
        """Export tabular data to .xlsx using openpyxl."""
        try:
            import openpyxl  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "openpyxl is required for Excel export. Install via: pip install -r requirements.txt"
            ) from exc

        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = sheet_name[:31]
        ws.sheet_view.rightToLeft = True
        ws.append(headers)
        for row in rows:
            ws.append([str(v) if isinstance(v, Decimal) else v for v in row])
        wb.save(path)
        return path

    @staticmethod
    def export_to_pdf(
        title: str,
        headers: list[str],
        rows: list[list[Any]],
        output_path: Path | str,
    ) -> Path:
        """Export a simple tabular report to PDF using reportlab."""
        try:
            from reportlab.lib.pagesizes import A4  # type: ignore
            from reportlab.platypus import Paragraph, SimpleDocTemplate, Table  # type: ignore
            from reportlab.lib.styles import getSampleStyleSheet  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "reportlab is required for PDF export. Install via: pip install -r requirements.txt"
            ) from exc

        path = Path(output_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        doc = SimpleDocTemplate(str(path), pagesize=A4)
        styles = getSampleStyleSheet()
        table_data = [headers] + [[str(c) for c in row] for row in rows]
        doc.build([Paragraph(title, styles["Title"]), Table(table_data)])
        return path


class ReportsWindow:
    """Dedicated 4-tab Tkinter Reports & Analytics window."""

    def __init__(
        self,
        parent: Any,
        db: DatabaseManager,
        current_user: dict[str, Any],
        settings: dict[str, Any] | None = None,
    ) -> None:
        require_permission(current_user, "can_view_reports")
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk

        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self.filedialog = filedialog
        self.db = db
        self.current_user = current_user
        self.settings = settings if settings is not None else load_settings()
        self.service = ReportsService(db)
        self.notifier = EmailNotifier(db=db, settings=self.settings)

        self.win = tk.Toplevel(parent)
        self.win.title("شاشة التقارير والإحصائيات")
        self.win.geometry("980x640")
        apply_window_icon(self.win, self.settings.get("project_icon_path"))
        self._build_ui()
        self.refresh_all()

    def _build_ui(self) -> None:
        tk, ttk = self.tk, self.ttk

        filter_bar = ttk.Frame(self.win, padding=8)
        filter_bar.pack(fill=tk.X)

        today_str = date.today().isoformat()
        self.start_var = tk.StringVar(value=today_str)
        self.end_var = tk.StringVar(value=today_str)
        self.pay_filter_var = tk.StringVar(value="الكل")

        ttk.Button(filter_bar, text="تحديث", command=self.refresh_all).pack(side=tk.LEFT, padx=4)
        if has_permission(self.current_user, "can_export_reports"):
            ttk.Button(filter_bar, text="تصدير CSV", command=self._export_csv).pack(side=tk.LEFT, padx=4)
            ttk.Button(filter_bar, text="تصدير Excel", command=self._export_excel).pack(side=tk.LEFT, padx=4)

        ttk.Combobox(
            filter_bar,
            textvariable=self.pay_filter_var,
            values=["الكل", "نقد", "آجل"],
            width=10,
            state="readonly",
        ).pack(side=tk.RIGHT, padx=4)
        ttk.Label(filter_bar, text="الدفع:").pack(side=tk.RIGHT)
        ttk.Entry(filter_bar, textvariable=self.end_var, width=12).pack(side=tk.RIGHT, padx=4)
        ttk.Label(filter_bar, text="إلى:").pack(side=tk.RIGHT)
        ttk.Entry(filter_bar, textvariable=self.start_var, width=12).pack(side=tk.RIGHT, padx=4)
        ttk.Label(filter_bar, text="من:").pack(side=tk.RIGHT)

        self.notebook = ttk.Notebook(self.win)
        self.notebook.pack(fill=tk.BOTH, expand=True, padx=8, pady=6)

        # Tab 1: Sales
        self.tab_sales = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_sales, text="تقرير المبيعات")
        self.sales_summary_var = tk.StringVar()
        ttk.Label(self.tab_sales, textvariable=self.sales_summary_var, font=("Arial", 11, "bold")).pack(anchor="e", pady=4)
        self.sales_tree = self._make_tree(
            self.tab_sales,
            ("id", "date", "cashier", "pay", "customer", "total", "status"),
            ("رقم", "التاريخ", "الكاشير", "الدفع", "العميل", "الإجمالي", "الحالة"),
        )

        # Tab 2: Item movement
        self.tab_items = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_items, text="حركة الأصناف")
        self.items_tree = self._make_tree(
            self.tab_items,
            ("name", "cat", "qty", "rev"),
            ("الصنف", "القسم", "الكمية المباعة", "إجمالي الإيراد"),
        )

        # Tab 3: Credit ledger
        self.tab_credit = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_credit, text="حسابات الآجل")
        self.credit_summary_var = tk.StringVar()
        ttk.Label(self.tab_credit, textvariable=self.credit_summary_var, font=("Arial", 11, "bold")).pack(anchor="e", pady=4)
        self.credit_tree = self._make_tree(
            self.tab_credit,
            ("id", "name", "phone", "limit", "balance", "remaining"),
            ("رقم", "العميل", "الهاتف", "الحد الائتماني", "الرصيد المستحق", "المتبقي"),
        )

        # Tab 4: Charts & Email
        self.tab_charts = ttk.Frame(self.notebook)
        self.notebook.add(self.tab_charts, text="المخططات والإرسال")
        ttk.Button(
            self.tab_charts,
            text="إرسال التقرير الشهري الآن إلى بريد المشرف",
            command=self._send_report_now,
        ).pack(pady=10)
        self.chart_status_var = tk.StringVar(value="يمكنك إرسال التقرير الشهري مع المخططات مباشرة.")
        ttk.Label(self.tab_charts, textvariable=self.chart_status_var).pack(pady=6)

    def _make_tree(self, parent: Any, cols: tuple[str, ...], titles: tuple[str, ...]) -> Any:
        tree = self.ttk.Treeview(parent, columns=cols, show="headings")
        for c, t in zip(cols, titles):
            tree.heading(c, text=t)
            tree.column(c, width=120, anchor="center")
        tree.pack(fill=self.tk.BOTH, expand=True)
        return tree

    def _parse_dates(self) -> tuple[date, date]:
        return date.fromisoformat(self.start_var.get().strip()), date.fromisoformat(self.end_var.get().strip())

    def refresh_all(self) -> None:
        try:
            start_d, end_d = self._parse_dates()
        except ValueError:
            self.messagebox.showerror("خطأ", "صيغة التاريخ يجب أن تكون YYYY-MM-DD")
            return

        pay_type = None if self.pay_filter_var.get() == "الكل" else self.pay_filter_var.get()
        currency = self.settings.get("currency", "ر.ي")

        sales = self.service.get_sales_report(start_d, end_d, payment_type=pay_type)
        self.sales_tree.delete(*self.sales_tree.get_children())
        for r in sales["rows"]:
            self.sales_tree.insert(
                "",
                "end",
                values=(
                    r["invoice_id"],
                    str(r["created_at"])[:16],
                    r["cashier_name"],
                    r["payment_type"],
                    r["customer_name"],
                    f"{r['total_amount']:.2f}",
                    r["status"],
                ),
            )
        self.sales_summary_var.set(
            f"المكتملة: {sales['completed_count']} | النقد: {sales['cash_total']:.2f} {currency} | الآجل: {sales['credit_total']:.2f} {currency} | الإجمالي: {sales['grand_total']:.2f} {currency}"
        )
        self._last_sales_rows = sales["rows"]

        items = self.service.get_item_movement_report(start_d, end_d)
        self.items_tree.delete(*self.items_tree.get_children())
        for it in items:
            self.items_tree.insert(
                "",
                "end",
                values=(it["item_name"], it["category"], it["total_qty"], f"{it['total_revenue']:.2f}"),
            )

        ledger = self.service.get_credit_ledger_report()
        self.credit_tree.delete(*self.credit_tree.get_children())
        for c in ledger["customers"]:
            self.credit_tree.insert(
                "",
                "end",
                values=(
                    c["customer_id"],
                    c["customer_name"],
                    c["phone"],
                    f"{c['credit_limit']:.2f}",
                    f"{c['credit_balance']:.2f}",
                    f"{c['remaining_limit']:.2f}",
                ),
            )
        self.credit_summary_var.set(f"إجمالي ديون العملاء: {ledger['total_debt']:.2f} {currency}")

    def _export_csv(self) -> None:
        path = self.filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")])
        if not path:
            return
        headers = ["رقم الفاتورة", "التاريخ", "الكاشير", "الدفع", "العميل", "الإجمالي", "الحالة"]
        rows = [
            [r["invoice_id"], str(r["created_at"]), r["cashier_name"], r["payment_type"], r["customer_name"], str(r["total_amount"]), r["status"]]
            for r in getattr(self, "_last_sales_rows", [])
        ]
        self.service.export_to_csv(headers, rows, path)
        self.messagebox.showinfo("تم", "تم تصدير التقرير بنجاح.")

    def _export_excel(self) -> None:
        path = self.filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Excel", "*.xlsx")])
        if not path:
            return
        headers = ["رقم الفاتورة", "التاريخ", "الكاشير", "الدفع", "العميل", "الإجمالي", "الحالة"]
        rows = [
            [r["invoice_id"], str(r["created_at"]), r["cashier_name"], r["payment_type"], r["customer_name"], float(r["total_amount"]), r["status"]]
            for r in getattr(self, "_last_sales_rows", [])
        ]
        try:
            self.service.export_to_excel("المبيعات", headers, rows, path)
            self.messagebox.showinfo("تم", "تم تصدير ملف Excel بنجاح.")
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _send_report_now(self) -> None:
        self.notifier.send_monthly_comprehensive_report(force=True)
        self.chart_status_var.set("تم إرسال طلب التقرير بالبريد الإلكتروني في الخلفية.")
