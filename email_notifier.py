"""Asynchronous SMTP email alerts and monthly matplotlib chart reports."""

from __future__ import annotations

import logging
import smtplib
import socket
import tempfile
import threading
from datetime import datetime
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any, Callable

from config_loader import BASE_DIR, get_smtp_config, load_settings, save_settings
from database import DatabaseManager

logger = logging.getLogger(__name__)


def _previous_month_range(now: datetime) -> tuple[datetime, datetime]:
    """Return [start, end) timestamps covering the calendar month before `now`."""
    month_end = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if month_end.month == 1:
        month_start = month_end.replace(year=month_end.year - 1, month=12)
    else:
        month_start = month_end.replace(month=month_end.month - 1)
    return month_start, month_end


def generate_monthly_charts(
    category_sales: list[tuple[str, float]],
    payment_split: dict[str, float],
    output_dir: Path | str,
) -> list[Path]:
    """Render category sales bar chart and cash/credit split chart using matplotlib Agg."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    generated: list[Path] = []

    # 1. Category sales bar chart
    cat_file = out_path / "category_sales.png"
    fig, ax = plt.subplots(figsize=(6.5, 4.0))
    if category_sales:
        labels = [item[0] for item in category_sales]
        values = [float(item[1]) for item in category_sales]
    else:
        labels = ["No Sales"]
        values = [0.0]
    ax.bar(labels, values, color="#1B365D")
    ax.set_title("Monthly Sales by Category")
    ax.set_ylabel("Revenue")
    fig.tight_layout()
    fig.savefig(cat_file, dpi=140)
    plt.close(fig)
    generated.append(cat_file)

    # 2. Cash vs Credit pie chart
    pay_file = out_path / "payment_split.png"
    fig, ax = plt.subplots(figsize=(5.5, 4.0))
    cash_val = max(0.0, float(payment_split.get("نقد", 0.0)))
    credit_val = max(0.0, float(payment_split.get("آجل", 0.0)))
    if cash_val == 0.0 and credit_val == 0.0:
        ax.pie([1.0], labels=["No Data"], colors=["#CBD5E1"])
    else:
        ax.pie(
            [cash_val, credit_val],
            labels=["Cash", "Credit"],
            autopct="%1.1f%%",
            colors=["#2B547E", "#D97706"],
        )
    ax.set_title("Cash vs Credit Ratio")
    fig.tight_layout()
    fig.savefig(pay_file, dpi=140)
    plt.close(fig)
    generated.append(pay_file)

    return generated


class EmailNotifier:
    """Sends non-blocking supervisor alerts and scheduled monthly summary reports."""

    def __init__(
        self,
        db: DatabaseManager | None = None,
        settings: dict[str, Any] | None = None,
        settings_path: Path | str | None = None,
        smtp_factory: Callable[..., Any] = smtplib.SMTP,
    ) -> None:
        self.settings_path = (
            Path(settings_path) if settings_path else BASE_DIR / "settings.json"
        )
        self.settings = settings if settings is not None else load_settings(self.settings_path)
        self.db = db
        self.smtp_factory = smtp_factory

    def _send_mime_message(self, msg: MIMEMultipart, timeout: int = 10) -> None:
        smtp_cfg = get_smtp_config(self.settings, require_password=True)
        with self.smtp_factory(
            smtp_cfg["smtp_server"], int(smtp_cfg["smtp_port"]), timeout=timeout
        ) as server:
            server.starttls()
            server.login(smtp_cfg["sender_email"], smtp_cfg["sender_app_password"])
            server.send_message(msg)

    def send_test_email(self, recipient: str | None = None) -> dict[str, Any]:
        """Synchronously test SMTP connection, authentication, and send a formatted verification email."""
        target = (recipient or self.settings.get("admin_notification_email", "")).strip()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not target:
            return {
                "ok": False,
                "recipient": "",
                "message": "لم يتم تحديد بريد إلكتروني للمستلم.",
                "error": "missing_recipient",
                "timestamp": now_str,
            }
        try:
            smtp_cfg = get_smtp_config(self.settings, require_password=True)
            project_name = self.settings["project_name"]
            msg = MIMEMultipart("alternative")
            msg["Subject"] = f"[اختبار البريد] نجاح الإرسال الفعلي - {project_name}"
            msg["From"] = smtp_cfg["sender_email"]
            msg["To"] = target

            html = f"""
            <html dir="rtl">
            <body style="font-family: Arial, sans-serif; background:#F1F5F9; padding:20px; color:#1E293B;">
                <div style="max-width:560px; margin:auto; background:#FFFFFF; border-radius:10px; border:1px solid #CBD5E1; overflow:hidden;">
                    <div style="background:#0F766E; color:#FFFFFF; padding:16px 20px;">
                        <h2 style="margin:0; font-size:18px;">تم التحقق من إعدادات البريد الإلكتروني بنجاح</h2>
                    </div>
                    <div style="padding:20px; line-height:1.8;">
                        <p>هذه رسالة اختبار فعلية من نظام <strong>{project_name}</strong>.</p>
                        <p><strong>الخادم:</strong> {smtp_cfg['smtp_server']}:{smtp_cfg['smtp_port']}</p>
                        <p><strong>المرسل:</strong> {smtp_cfg['sender_email']}</p>
                        <p><strong>المستلم:</strong> {target}</p>
                        <p><strong>وقت الإرسال:</strong> {now_str}</p>
                        <p><strong>اسم الجهاز:</strong> {socket.gethostname()}</p>
                    </div>
                </div>
            </body>
            </html>
            """
            msg.attach(MIMEText(html, "html", "utf-8"))
            self._send_mime_message(msg, timeout=15)
            return {
                "ok": True,
                "recipient": target,
                "message": f"تم إرسال رسالة التحقق بنجاح إلى {target}",
                "error": None,
                "timestamp": now_str,
            }
        except Exception as exc:
            logger.warning("Test email verification failed: %s", exc)
            return {
                "ok": False,
                "recipient": target,
                "message": f"فشل إرسال البريد: {exc}",
                "error": str(exc),
                "timestamp": now_str,
            }

    def send_admin_login_alert(
        self,
        username: str,
        role: str = "supervisor",
        machine_name: str | None = None,
        blocking: bool = False,
    ) -> threading.Thread | None:
        """Notify admin via email on supervisor login without blocking the UI thread."""
        rules = self.settings.get("automation_rules", {})
        if not rules.get("notify_on_admin_login", True):
            return None

        machine = machine_name or socket.gethostname()
        now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        recipient = self.settings["admin_notification_email"]
        project_name = self.settings["project_name"]

        def _worker() -> None:
            try:
                smtp_cfg = get_smtp_config(self.settings, require_password=True)
                msg = MIMEMultipart("alternative")
                msg["Subject"] = f"[تنبيه أمني] دخول مشرف - {project_name}"
                msg["From"] = smtp_cfg["sender_email"]
                msg["To"] = recipient

                html = f"""
                <html dir="rtl">
                <body style="font-family: Arial, sans-serif; background:#F1F5F9; padding:20px; color:#1E293B;">
                    <div style="max-width:560px; margin:auto; background:#FFFFFF; border-radius:10px; border:1px solid #CBD5E1; overflow:hidden;">
                        <div style="background:#1B365D; color:#FFFFFF; padding:16px 20px;">
                            <h2 style="margin:0; font-size:18px;">تنبيه أمني: دخول لوحة المشرف</h2>
                        </div>
                        <div style="padding:20px; line-height:1.8;">
                            <p><strong>المشروع:</strong> {project_name}</p>
                            <p><strong>المستخدم:</strong> {username} ({role})</p>
                            <p><strong>الوقت:</strong> {now_str}</p>
                            <p><strong>اسم الجهاز:</strong> {machine}</p>
                        </div>
                    </div>
                </body>
                </html>
                """
                msg.attach(MIMEText(html, "html", "utf-8"))
                self._send_mime_message(msg)
            except Exception as exc:
                logger.warning("Admin login alert email failed: %s", exc)

        if blocking:
            _worker()
            return None

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        return thread

    def should_send_monthly_report(self, now: datetime | None = None) -> bool:
        """Return True if the scheduled monthly report is due (including startup catch-up)."""
        current = now or datetime.now()
        rules = self.settings.get("automation_rules", {})
        target_day = int(rules.get("monthly_report_day", 1))
        hour_str = str(rules.get("monthly_report_hour", "08:00"))
        hour, minute = (int(part) for part in hour_str.split(":", 1))

        scheduled_dt = current.replace(
            day=min(target_day, 28), hour=hour, minute=minute, second=0, microsecond=0
        )
        period_key = current.strftime("%Y-%m")
        last_sent = rules.get("last_monthly_report_sent")
        return current >= scheduled_dt and last_sent != period_key

    def _fetch_monthly_metrics(
        self, start_dt: datetime, end_dt: datetime
    ) -> dict[str, Any]:
        if self.db is None:
            raise RuntimeError("DatabaseManager is required to compile monthly metrics.")

        with self.db.transaction() as cur:
            cur.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN payment_type = 'نقد' THEN total_amount ELSE 0 END), 0),
                    COALESCE(SUM(CASE WHEN payment_type = 'آجل' THEN total_amount ELSE 0 END), 0),
                    COUNT(*)
                FROM invoices
                WHERE status = 'مكتملة' AND created_at >= %s AND created_at < %s
                """,
                (start_dt, end_dt),
            )
            totals_row = cur.fetchone() or (0, 0, 0)

            cur.execute(
                """
                SELECT COALESCE(p.category, 'أخرى') AS category,
                       COALESCE(SUM(ii.subtotal), 0) AS revenue
                FROM invoice_items ii
                JOIN invoices i ON i.invoice_id = ii.invoice_id
                LEFT JOIN products p ON p.product_id = ii.product_id
                WHERE i.status = 'مكتملة' AND i.created_at >= %s AND i.created_at < %s
                GROUP BY COALESCE(p.category, 'أخرى')
                ORDER BY revenue DESC
                """,
                (start_dt, end_dt),
            )
            cat_rows = [(r[0], float(r[1])) for r in cur.fetchall()]

        return {
            "cash_total": float(totals_row[0]),
            "credit_total": float(totals_row[1]),
            "invoice_count": int(totals_row[2]),
            "category_sales": cat_rows,
        }

    def send_monthly_comprehensive_report(
        self,
        force: bool = False,
        now: datetime | None = None,
        blocking: bool = False,
    ) -> threading.Thread | None:
        """Generate charts and send monthly summary email, updating last_monthly_report_sent."""
        current = now or datetime.now()
        if not force and not self.should_send_monthly_report(current):
            return None

        start_dt, end_dt = _previous_month_range(current)
        metrics = self._fetch_monthly_metrics(start_dt, end_dt)
        period_key = current.strftime("%Y-%m")
        report_label = start_dt.strftime("%Y-%m")
        currency = self.settings.get("currency", "ر.ي")
        project_name = self.settings["project_name"]
        recipient = self.settings["admin_notification_email"]
        include_charts = bool(
            self.settings.get("automation_rules", {}).get(
                "include_charts_in_monthly_report", True
            )
        )

        def _worker() -> None:
            try:
                smtp_cfg = get_smtp_config(self.settings, require_password=True)
                msg = MIMEMultipart("related")
                msg["Subject"] = f"التقرير الشهري ({report_label}) - {project_name}"
                msg["From"] = smtp_cfg["sender_email"]
                msg["To"] = recipient

                total_rev = metrics["cash_total"] + metrics["credit_total"]
                chart_html = ""
                chart_paths: list[Path] = []

                with tempfile.TemporaryDirectory() as tmp_dir:
                    if include_charts:
                        chart_paths = generate_monthly_charts(
                            metrics["category_sales"],
                            {"نقد": metrics["cash_total"], "آجل": metrics["credit_total"]},
                            tmp_dir,
                        )
                        chart_html = (
                            '<p><img src="cid:chart_0" alt="Category Sales"/></p>'
                            '<p><img src="cid:chart_1" alt="Payment Split"/></p>'
                        )

                    html = f"""
                    <html dir="rtl">
                    <body style="font-family: Arial, sans-serif;">
                        <h2 style="color: #1B365D;">التقرير الشهري الشامل - {report_label}</h2>
                        <table border="1" cellpadding="8" cellspacing="0" style="border-collapse: collapse;">
                            <tr><th>عدد الفواتير المكتملة</th><td>{metrics['invoice_count']}</td></tr>
                            <tr><th>إجمالي المبيعات النقدية</th><td>{metrics['cash_total']:.2f} {currency}</td></tr>
                            <tr><th>إجمالي المبيعات الآجلة</th><td>{metrics['credit_total']:.2f} {currency}</td></tr>
                            <tr><th>الإجمالي العام</th><td><strong>{total_rev:.2f} {currency}</strong></td></tr>
                        </table>
                        {chart_html}
                    </body>
                    </html>
                    """
                    msg.attach(MIMEText(html, "html", "utf-8"))

                    for idx, chart_path in enumerate(chart_paths):
                        img = MIMEImage(chart_path.read_bytes())
                        img.add_header("Content-ID", f"<chart_{idx}>")
                        img.add_header(
                            "Content-Disposition", "inline", filename=chart_path.name
                        )
                        msg.attach(img)

                self._send_mime_message(msg, timeout=20)
                self.settings["automation_rules"]["last_monthly_report_sent"] = period_key
                if self.settings_path.is_file():
                    save_settings(self.settings, self.settings_path)
            except Exception as exc:
                logger.warning("Monthly report email failed: %s", exc)

        if blocking:
            _worker()
            return None

        thread = threading.Thread(target=_worker, daemon=True)
        thread.start()
        return thread
