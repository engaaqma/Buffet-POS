"""Flask Web Admin & Analytics application sharing Buffet POS core modules."""

from __future__ import annotations

import os
import secrets
from datetime import date
from functools import wraps
from io import StringIO
import csv
from typing import Any, Callable

from flask import (
    Flask,
    Response,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from ai_offers_analyzer import OffersAnalyzer
from config_loader import BASE_DIR, load_settings, save_settings
from database import DatabaseManager
from email_notifier import EmailNotifier
from permissions import AuthService, has_permission
from price_manager import PriceManager
from reports_window import ReportsService


def create_app(
    db: DatabaseManager | None = None,
    settings: dict[str, Any] | None = None,
    auth: AuthService | None = None,
    price_mgr: PriceManager | None = None,
    reports: ReportsService | None = None,
    notifier: EmailNotifier | None = None,
) -> Flask:
    """Create and configure the Flask Web Admin & Analytics application."""
    cfg = settings if settings is not None else load_settings()
    db_mgr = db or DatabaseManager(settings=cfg)
    auth_svc = auth or AuthService(db_mgr)
    price_svc = price_mgr or PriceManager(db_mgr)
    reports_svc = reports or ReportsService(db_mgr)
    notifier_svc = notifier or EmailNotifier(db=db_mgr, settings=cfg)

    app = Flask(__name__, template_folder="templates")
    app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)

    @app.context_processor
    def inject_globals() -> dict[str, Any]:
        return {
            "project_name": cfg.get("project_name", "Buffet POS"),
            "currency": cfg.get("currency", "ر.ي"),
            "current_user": session.get("user"),
            "has_permission": has_permission,
        }

    def login_required(perm: str | None = None) -> Callable:
        def decorator(fn: Callable) -> Callable:
            @wraps(fn)
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                user = session.get("user")
                if not user:
                    return redirect(url_for("login"))
                if perm and not has_permission(user, perm):
                    return ("غير مصرح لك بالوصول إلى هذه الصفحة.", 403)
                return fn(*args, **kwargs)

            return wrapper

        return decorator

    @app.route("/login", methods=["GET", "POST"])
    def login() -> Any:
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            pin = request.form.get("pin", "").strip()
            user = auth_svc.authenticate(username, pin)
            if user is None or not has_permission(user, "can_view_reports"):
                flash("بيانات الدخول غير صحيحة أو لا تملك صلاحية لوحة الإدارة.", "error")
                return render_template("login.html"), 401
            session["user"] = user
            if user["role"] == "supervisor":
                notifier_svc.send_admin_login_alert(user["username"], user["role"])
            return redirect(url_for("dashboard"))
        return render_template("login.html")

    @app.route("/logout")
    def logout() -> Any:
        session.clear()
        return redirect(url_for("login"))

    @app.route("/")
    @login_required("can_view_reports")
    def dashboard() -> Any:
        today = date.today()
        sales = reports_svc.get_sales_report(today, today)
        ledger = reports_svc.get_credit_ledger_report()
        top_items = reports_svc.get_item_movement_report(today, today)[:10]
        return render_template(
            "dashboard.html",
            today=today.isoformat(),
            sales=sales,
            ledger=ledger,
            top_items=top_items,
        )

    @app.route("/reports")
    @login_required("can_view_reports")
    def reports_view() -> Any:
        today_str = date.today().isoformat()
        start_str = request.args.get("start_date", today_str)
        end_str = request.args.get("end_date", today_str)
        pay_type = request.args.get("payment_type") or None
        start_d = date.fromisoformat(start_str)
        end_d = date.fromisoformat(end_str)

        sales = reports_svc.get_sales_report(start_d, end_d, payment_type=pay_type)
        items = reports_svc.get_item_movement_report(start_d, end_d)
        ledger = reports_svc.get_credit_ledger_report()
        return render_template(
            "reports.html",
            start_date=start_str,
            end_date=end_str,
            payment_type=pay_type or "",
            sales=sales,
            items=items,
            ledger=ledger,
        )

    @app.route("/reports/export.csv")
    @login_required("can_export_reports")
    def export_reports_csv() -> Response:
        today_str = date.today().isoformat()
        start_d = date.fromisoformat(request.args.get("start_date", today_str))
        end_d = date.fromisoformat(request.args.get("end_date", today_str))
        pay_type = request.args.get("payment_type") or None
        sales = reports_svc.get_sales_report(start_d, end_d, payment_type=pay_type)

        buf = StringIO()
        buf.write("\ufeff")
        writer = csv.writer(buf)
        writer.writerow(["رقم الفاتورة", "التاريخ", "الكاشير", "الدفع", "العميل", "الإجمالي", "الحالة"])
        for r in sales["rows"]:
            writer.writerow(
                [
                    r["invoice_id"],
                    str(r["created_at"]),
                    r["cashier_name"],
                    r["payment_type"],
                    r["customer_name"],
                    str(r["total_amount"]),
                    r["status"],
                ]
            )
        return Response(
            buf.getvalue(),
            mimetype="text/csv; charset=utf-8",
            headers={"Content-Disposition": "attachment; filename=sales_report.csv"},
        )

    @app.route("/reports/send-email", methods=["POST"])
    @login_required("can_view_reports")
    def send_report_email() -> Any:
        notifier_svc.send_monthly_comprehensive_report(force=True)
        flash("تم جدولة إرسال التقرير الشهري إلى بريد المشرف.", "success")
        return redirect(url_for("reports_view"))

    @app.route("/prices", methods=["GET"])
    @login_required("can_edit_master_prices")
    def prices_view() -> Any:
        products = price_svc.fetch_products_from_db()
        return render_template("prices.html", products=products)

    @app.route("/prices/add", methods=["POST"])
    @login_required("can_edit_master_prices")
    def add_price_product() -> Any:
        try:
            price_svc.add_product(
                actor=session["user"],
                product_name=request.form["product_name"],
                category=request.form["category"],
                unit_price=request.form["unit_price"],
            )
            flash("تمت إضافة الصنف وتحديث prices.enc بنجاح.", "success")
        except Exception as exc:
            flash(f"خطأ: {exc}", "error")
        return redirect(url_for("prices_view"))

    @app.route("/prices/update/<int:product_id>", methods=["POST"])
    @login_required("can_edit_master_prices")
    def update_price_product(product_id: int) -> Any:
        try:
            is_avail = request.form.get("is_available") == "on"
            price_svc.update_product_price(
                actor=session["user"],
                product_id=product_id,
                new_price=request.form["unit_price"],
                is_available=is_avail,
            )
            flash("تم تحديث السعر ومزامنة prices.enc.", "success")
        except Exception as exc:
            flash(f"خطأ: {exc}", "error")
        return redirect(url_for("prices_view"))

    @app.route("/users", methods=["GET"])
    @login_required("can_manage_users")
    def users_view() -> Any:
        users = auth_svc.list_all_users(session["user"])
        return render_template("users.html", users=users)

    @app.route("/users/create", methods=["POST"])
    @login_required("can_manage_users")
    def create_user_route() -> Any:
        try:
            auth_svc.create_user(
                actor=session["user"],
                username=request.form["username"],
                full_name=request.form["full_name"],
                role=request.form["role"],
                pin=request.form["pin"],
            )
            flash("تم إنشاء حساب الموظف.", "success")
        except Exception as exc:
            flash(f"خطأ: {exc}", "error")
        return redirect(url_for("users_view"))

    @app.route("/users/toggle/<int:target_user_id>", methods=["POST"])
    @login_required("can_manage_users")
    def toggle_user_route(target_user_id: int) -> Any:
        next_state = request.form.get("next_state") == "1"
        auth_svc.set_user_active(session["user"], target_user_id, next_state)
        flash("تم تحديث حالة الحساب.", "success")
        return redirect(url_for("users_view"))

    @app.route("/audit")
    @login_required("can_view_audit_logs")
    def audit_view() -> Any:
        logs = db_mgr.get_recent_audit_logs(100)
        return render_template("audit.html", logs=logs)

    @app.route("/offers", methods=["GET"])
    @login_required("can_edit_master_prices")
    def offers_view() -> Any:
        active_offers = db_mgr.list_active_offers()
        run_ai = request.args.get("analyze") == "1"
        suggestions = OffersAnalyzer(db_mgr).suggest_offers(min_support=0.02, top_n=8) if run_ai else []
        return render_template("offers.html", active_offers=active_offers, suggestions=suggestions)

    @app.route("/offers/publish", methods=["POST"])
    @login_required("can_edit_master_prices")
    def publish_offer_route() -> Any:
        try:
            items = [i.strip() for i in request.form["items"].split("|") if i.strip()]
            db_mgr.save_offer(
                actor_user_id=session["user"]["user_id"],
                offer_name=request.form["offer_name"],
                bundle_price=request.form["bundle_price"],
                original_total=request.form["original_total"],
                items=[{"name": n, "quantity": 1} for n in items],
                description=request.form.get("reason", ""),
            )
            flash("تم تفعيل العرض في شاشة الكاشير.", "success")
        except Exception as exc:
            flash(f"خطأ: {exc}", "error")
        return redirect(url_for("offers_view"))

    @app.route("/offers/toggle/<int:offer_id>", methods=["POST"])
    @login_required("can_edit_master_prices")
    def toggle_offer_route(offer_id: int) -> Any:
        db_mgr.toggle_offer(session["user"]["user_id"], offer_id, False)
        flash("تم إيقاف العرض.", "success")
        return redirect(url_for("offers_view"))

    @app.route("/settings", methods=["GET", "POST"])
    @login_required("can_edit_settings")
    def settings_view() -> Any:
        email_result = None
        if request.method == "POST":
            action = request.form.get("action", "save")
            cfg["project_name"] = request.form.get("project_name", cfg["project_name"]).strip()
            cfg["currency"] = request.form.get("currency", cfg["currency"]).strip()
            cfg["tax_rate"] = float(request.form.get("tax_rate", cfg["tax_rate"]) or 0.0)
            cfg["admin_notification_email"] = request.form.get(
                "admin_notification_email", cfg["admin_notification_email"]
            ).strip()
            cfg["printer"]["printer_name"] = request.form.get(
                "printer_name", cfg["printer"]["printer_name"]
            ).strip()
            cfg["printer"]["paper_width_mm"] = int(
                request.form.get("paper_width_mm", cfg["printer"]["paper_width_mm"]) or 80
            )
            cfg["smtp_config"]["smtp_server"] = request.form.get(
                "smtp_server", cfg["smtp_config"]["smtp_server"]
            ).strip()
            cfg["smtp_config"]["smtp_port"] = int(
                request.form.get("smtp_port", cfg["smtp_config"]["smtp_port"]) or 587
            )
            cfg["smtp_config"]["sender_email"] = request.form.get(
                "sender_email", cfg["smtp_config"]["sender_email"]
            ).strip()

            if action == "test_email":
                email_result = notifier_svc.send_test_email()
            else:
                save_settings(cfg, BASE_DIR / "settings.json")
                flash("تم حفظ الإعدادات بنجاح.", "success")
                return redirect(url_for("settings_view"))

        return render_template("settings.html", cfg=cfg, email_result=email_result)

    return app


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=5001, debug=False)
