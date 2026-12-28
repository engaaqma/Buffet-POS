"""Tkinter Supervisor Control (5 tabs: Prices, Users, AI Offers, Settings/Email, Audit) and Credit Customers."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Callable

from ai_offers_analyzer import OffersAnalyzer
from config_loader import BASE_DIR, save_settings
from email_notifier import EmailNotifier
from permissions import ROLE_PERMISSIONS, has_permission, require_permission
from price_manager import PriceManager
from product_images import PRODUCT_IMAGES, apply_window_icon


class CreditCustomersWindow:
    """Screen 2.5: Credit customers (Supervisor adds customers; Cashiers can only collect repayments)."""

    def __init__(
        self,
        parent: Any,
        controller: Any,
        on_data_changed: Callable[[], None] | None = None,
    ) -> None:
        user = controller.current_user
        if not (
            has_permission(user, "can_manage_credit_customers")
            or has_permission(user, "can_receive_credit_payment")
        ):
            require_permission(user, "can_manage_credit_customers")

        import tkinter as tk
        from tkinter import messagebox, simpledialog, ttk

        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self.simpledialog = simpledialog
        self.ctrl = controller
        self.db = controller.db
        self.user = user
        self.on_data_changed = on_data_changed

        self.win = tk.Toplevel(parent)
        self.win.title("إدارة حسابات الآجل والعملاء")
        self.win.geometry("900x580")
        apply_window_icon(self.win, controller.settings.get("project_icon_path"))
        self._customers: list[dict[str, Any]] = []
        self._build_ui()
        self.refresh()

    def _build_ui(self) -> None:
        tk, ttk = self.tk, self.ttk

        # Adding new credit customers is strictly restricted to Supervisor
        if has_permission(self.user, "can_manage_credit_customers"):
            add_frame = ttk.LabelFrame(self.win, text="تسجيل عميل آجل جديد (مشرف فقط)", padding=8)
            add_frame.pack(fill=tk.X, padx=8, pady=6)

            self.name_var = tk.StringVar()
            self.phone_var = tk.StringVar()
            self.limit_var = tk.StringVar(value="10000.00")

            ttk.Label(add_frame, text="الاسم:").pack(side=tk.RIGHT, padx=4)
            ttk.Entry(add_frame, textvariable=self.name_var, width=22).pack(side=tk.RIGHT, padx=4)
            ttk.Label(add_frame, text="الهاتف:").pack(side=tk.RIGHT, padx=4)
            ttk.Entry(add_frame, textvariable=self.phone_var, width=16).pack(side=tk.RIGHT, padx=4)
            ttk.Label(add_frame, text="الحد الائتماني:").pack(side=tk.RIGHT, padx=4)
            ttk.Entry(add_frame, textvariable=self.limit_var, width=14).pack(side=tk.RIGHT, padx=4)
            ttk.Button(add_frame, text="إضافة عميل", command=self._add_customer).pack(side=tk.LEFT, padx=6)

        cols = ("id", "name", "phone", "limit", "balance", "remaining")
        self.tree = ttk.Treeview(self.win, columns=cols, show="headings", height=13)
        for c, t, w in [
            ("id", "رقم", 60),
            ("name", "اسم العميل", 200),
            ("phone", "الهاتف", 130),
            ("limit", "الحد الائتماني", 120),
            ("balance", "الرصيد المستحق", 120),
            ("remaining", "المتاح", 120),
        ]:
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="center")
        self.tree.pack(fill=tk.BOTH, expand=True, padx=8, pady=4)

        pay_frame = ttk.LabelFrame(self.win, text="استلام دفعة سداد للعميل المحدد", padding=8)
        pay_frame.pack(fill=tk.X, padx=8, pady=6)

        self.pay_amount_var = tk.StringVar()
        self.pay_method_var = tk.StringVar(value="نقد")
        self.pay_notes_var = tk.StringVar()

        ttk.Label(pay_frame, text="المبلغ:").pack(side=tk.RIGHT, padx=4)
        ttk.Entry(pay_frame, textvariable=self.pay_amount_var, width=14).pack(side=tk.RIGHT, padx=4)
        ttk.Label(pay_frame, text="الطريقة:").pack(side=tk.RIGHT, padx=4)
        ttk.Combobox(
            pay_frame,
            textvariable=self.pay_method_var,
            values=["نقد", "تحويل"],
            width=10,
            state="readonly",
        ).pack(side=tk.RIGHT, padx=4)
        ttk.Label(pay_frame, text="ملاحظات:").pack(side=tk.RIGHT, padx=4)
        ttk.Entry(pay_frame, textvariable=self.pay_notes_var, width=22).pack(side=tk.RIGHT, padx=4)

        if has_permission(self.user, "can_receive_credit_payment"):
            ttk.Button(pay_frame, text="استلام وطباعة إيصال", command=self._receive_payment).pack(
                side=tk.LEFT, padx=4
            )
        if has_permission(self.user, "can_override_credit_limit"):
            ttk.Button(pay_frame, text="تعديل الحد الائتماني", command=self._edit_limit).pack(
                side=tk.LEFT, padx=4
            )

    def refresh(self) -> None:
        self._customers = self.db.list_active_customers()
        self.tree.delete(*self.tree.get_children())
        for c in self._customers:
            remaining = max(Decimal("0.00"), c["credit_limit"] - c["credit_balance"])
            self.tree.insert(
                "",
                "end",
                values=(
                    c["customer_id"],
                    c["customer_name"],
                    c["phone"],
                    f"{c['credit_limit']:.2f}",
                    f"{c['credit_balance']:.2f}",
                    f"{remaining:.2f}",
                ),
            )
        if self.on_data_changed is not None:
            self.on_data_changed()

    def _selected_customer(self) -> dict[str, Any] | None:
        sel = self.tree.selection()
        if not sel:
            return None
        return self._customers[self.tree.index(sel[0])]

    def _add_customer(self) -> None:
        require_permission(self.user, "can_manage_credit_customers")
        try:
            self.db.create_customer(
                actor_user_id=self.user["user_id"],
                customer_name=self.name_var.get(),
                phone=self.phone_var.get(),
                credit_limit=self.limit_var.get() or "0.00",
            )
            self.name_var.set("")
            self.phone_var.set("")
            self.refresh()
            self.messagebox.showinfo("تم", "تم تسجيل العميل بنجاح.")
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _edit_limit(self) -> None:
        require_permission(self.user, "can_override_credit_limit")
        cust = self._selected_customer()
        if cust is None:
            self.messagebox.showwarning("تنبيه", "اختر عميلاً أولاً.")
            return
        new_limit = self.simpledialog.askstring(
            "تعديل الحد الائتماني",
            f"الحد الجديد للعميل ({cust['customer_name']}):",
            initialvalue=str(cust["credit_limit"]),
        )
        if new_limit is None:
            return
        try:
            self.db.update_customer_credit_limit(
                self.user["user_id"], cust["customer_id"], new_limit
            )
            self.refresh()
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _receive_payment(self) -> None:
        require_permission(self.user, "can_receive_credit_payment")
        cust = self._selected_customer()
        if cust is None:
            self.messagebox.showwarning("تنبيه", "اختر عميلاً أولاً.")
            return
        if self.ctrl.active_shift_id is None:
            self.messagebox.showerror("خطأ", "لا توجد وردية نشطة.")
            return
        try:
            amount = Decimal(self.pay_amount_var.get().strip())
            payment_id = self.db.record_customer_payment(
                customer_id=cust["customer_id"],
                shift_id=self.ctrl.active_shift_id,
                received_by_user_id=self.user["user_id"],
                amount_paid=amount,
                payment_method=self.pay_method_var.get(),
                notes=self.pay_notes_var.get().strip() or None,
            )
            remaining = max(Decimal("0.00"), cust["credit_balance"] - amount)
            receipt_text = self.ctrl.printer.format_payment_receipt(
                {
                    "payment_id": payment_id,
                    "shift_id": self.ctrl.active_shift_id,
                    "customer_name": cust["customer_name"],
                    "payment_method": self.pay_method_var.get(),
                    "amount_paid": amount,
                    "remaining_balance": remaining,
                    "received_by_name": self.user["full_name"],
                }
            )
            self.ctrl.printer.print_text(receipt_text, prefix=f"pay_{payment_id}")
            self.pay_amount_var.set("")
            self.pay_notes_var.set("")
            self.refresh()
            self.messagebox.showinfo("تم", f"تم تسجيل الدفعة #{payment_id} وطباعة الإيصال.")
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))


class SupervisorWindow:
    """Screen 2.4: Absolute Supervisor Control (Prices, Users, AI Offers, Settings & Email, Audit)."""

    def __init__(
        self,
        parent: Any,
        controller: Any,
        on_data_changed: Callable[[], None] | None = None,
    ) -> None:
        require_permission(controller.current_user, "can_edit_master_prices")
        import tkinter as tk
        from tkinter import filedialog, messagebox, simpledialog, ttk

        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self.simpledialog = simpledialog
        self.filedialog = filedialog
        self.ctrl = controller
        self.db = controller.db
        self.auth = controller.auth
        self.user = controller.current_user
        self.settings = controller.settings
        self.price_mgr = PriceManager(db=self.db)
        self.analyzer = OffersAnalyzer(db=self.db)
        self.on_data_changed = on_data_changed

        pin = simpledialog.askstring(
            "تحقق المشرف",
            f"أعد إدخال الرمز السري للمشرف ({self.user['username']}):",
            show="*",
            parent=parent,
        )
        if not pin or self.auth.authenticate(self.user["username"], pin) is None:
            messagebox.showerror("رفض الوصول", "فشل التحقق من كلمة سر المشرف.")
            return

        self.win = tk.Toplevel(parent)
        self.win.title("لوحة المشرف والتحكم المطلق")
        self.win.geometry("1080x700")
        apply_window_icon(self.win, self.settings.get("project_icon_path"))

        self._products: list[dict[str, Any]] = []
        self._users: list[dict[str, Any]] = []
        self._ai_suggestions: list[dict[str, Any]] = []
        self._active_offers: list[dict[str, Any]] = []
        self._build_ui()
        self.refresh_all()

    def _build_ui(self) -> None:
        tk, ttk = self.tk, self.ttk
        notebook = ttk.Notebook(self.win)
        notebook.pack(fill=tk.BOTH, expand=True, padx=8, pady=8)

        tab_prices = ttk.Frame(notebook, padding=6)
        notebook.add(tab_prices, text="الأسعار والأصناف")
        self._build_prices_tab(tab_prices)

        tab_users = ttk.Frame(notebook, padding=6)
        notebook.add(tab_users, text="الموظفون والصلاحيات")
        self._build_users_tab(tab_users)

        tab_offers = ttk.Frame(notebook, padding=6)
        notebook.add(tab_offers, text="العروض والذكاء الاصطناعي")
        self._build_offers_tab(tab_offers)

        tab_settings = ttk.Frame(notebook, padding=6)
        notebook.add(tab_settings, text="إعدادات النظام وفحص البريد")
        self._build_settings_tab(tab_settings)

        tab_audit = ttk.Frame(notebook, padding=6)
        notebook.add(tab_audit, text="سجل التدقيق")
        self._build_audit_tab(tab_audit)

    def _build_prices_tab(self, parent: Any) -> None:
        tk, ttk = self.tk, self.ttk
        form = ttk.LabelFrame(parent, text="إضافة صنف جديد", padding=6)
        form.pack(fill=tk.X, pady=(0, 6))

        self.p_name_var = tk.StringVar()
        self.p_cat_var = tk.StringVar(value="مشروبات")
        self.p_price_var = tk.StringVar()

        ttk.Label(form, text="اسم الصنف:").pack(side=tk.RIGHT, padx=4)
        ttk.Entry(form, textvariable=self.p_name_var, width=22).pack(side=tk.RIGHT, padx=4)
        ttk.Label(form, text="القسم:").pack(side=tk.RIGHT, padx=4)
        ttk.Combobox(
            form,
            textvariable=self.p_cat_var,
            values=["مشروبات", "أكل سريع", "مخبوزات", "ساندويتشات", "العروض"],
            width=14,
        ).pack(side=tk.RIGHT, padx=4)
        ttk.Label(form, text="السعر:").pack(side=tk.RIGHT, padx=4)
        ttk.Entry(form, textvariable=self.p_price_var, width=10).pack(side=tk.RIGHT, padx=4)
        ttk.Button(form, text="إضافة وحفظ في prices.enc", command=self._add_product).pack(side=tk.LEFT, padx=4)

        self.prod_tree = ttk.Treeview(
            parent, columns=("id", "name", "cat", "price", "avail", "img"), show="headings", height=14
        )
        for c, t in [
            ("id", "رقم"),
            ("name", "الصنف"),
            ("cat", "القسم"),
            ("price", "السعر الأساسي"),
            ("avail", "متاح"),
            ("img", "مسار الصورة"),
        ]:
            self.prod_tree.heading(c, text=t)
            self.prod_tree.column(c, width=120, anchor="center")
        self.prod_tree.pack(fill=tk.BOTH, expand=True)

        btns = ttk.Frame(parent, padding=4)
        btns.pack(fill=tk.X)
        ttk.Button(btns, text="تعديل سعر / توفر الصنف", command=self._edit_product).pack(side=tk.RIGHT, padx=4)
        ttk.Button(btns, text="تعيين صورة للصنف", command=self._assign_product_image).pack(side=tk.RIGHT, padx=4)
        ttk.Button(btns, text="التحقق من نزاهة prices.enc", command=self._verify_prices).pack(side=tk.LEFT, padx=4)

    def _build_users_tab(self, parent: Any) -> None:
        tk, ttk = self.tk, self.ttk
        form = ttk.LabelFrame(parent, text="إضافة موظف", padding=6)
        form.pack(fill=tk.X, pady=(0, 6))

        self.u_name_var = tk.StringVar()
        self.u_full_var = tk.StringVar()
        self.u_role_var = tk.StringVar(value="cashier")
        self.u_pin_var = tk.StringVar()

        ttk.Label(form, text="المستخدم:").pack(side=tk.RIGHT, padx=3)
        ttk.Entry(form, textvariable=self.u_name_var, width=14).pack(side=tk.RIGHT, padx=3)
        ttk.Label(form, text="الاسم الكامل:").pack(side=tk.RIGHT, padx=3)
        ttk.Entry(form, textvariable=self.u_full_var, width=18).pack(side=tk.RIGHT, padx=3)
        ttk.Label(form, text="الدور:").pack(side=tk.RIGHT, padx=3)
        ttk.Combobox(
            form,
            textvariable=self.u_role_var,
            values=["cashier", "supervisor", "accountant"],
            width=12,
            state="readonly",
        ).pack(side=tk.RIGHT, padx=3)
        ttk.Label(form, text="PIN:").pack(side=tk.RIGHT, padx=3)
        ttk.Entry(form, textvariable=self.u_pin_var, show="*", width=10).pack(side=tk.RIGHT, padx=3)
        ttk.Button(form, text="إنشاء حساب", command=self._add_user).pack(side=tk.LEFT, padx=4)

        self.users_tree = ttk.Treeview(
            parent, columns=("id", "username", "full", "role", "active"), show="headings", height=14
        )
        for c, t in [
            ("id", "رقم"),
            ("username", "اسم المستخدم"),
            ("full", "الاسم الكامل"),
            ("role", "الدور"),
            ("active", "نشط"),
        ]:
            self.users_tree.heading(c, text=t)
            self.users_tree.column(c, width=130, anchor="center")
        self.users_tree.pack(fill=tk.BOTH, expand=True)

        btns = ttk.Frame(parent, padding=4)
        btns.pack(fill=tk.X)
        ttk.Button(btns, text="إعادة تعيين PIN", command=self._reset_user_pin).pack(side=tk.RIGHT, padx=4)
        ttk.Button(btns, text="تخصيص الصلاحيات", command=self._edit_user_permissions).pack(side=tk.RIGHT, padx=4)
        ttk.Button(btns, text="تفعيل / تعطيل الحساب", command=self._toggle_user).pack(side=tk.LEFT, padx=4)

    def _build_offers_tab(self, parent: Any) -> None:
        tk, ttk = self.tk, self.ttk
        top = ttk.Frame(parent, padding=4)
        top.pack(fill=tk.X)
        ttk.Button(top, text="تحليل المبيعات بالذكاء الاصطناعي واقتراح عروض", command=self._run_ai_analysis).pack(side=tk.RIGHT, padx=4)
        ttk.Button(top, text="تفعيل العرض المقترح في قسم العروض", command=self._publish_selected_ai_offer).pack(side=tk.LEFT, padx=4)

        ttk.Label(parent, text="العروض المقترحة بالذكاء الاصطناعي (Support / Lift / Cosine Similarity):", font=("Arial", 10, "bold")).pack(anchor="e", pady=2)
        self.ai_tree = ttk.Treeview(
            parent, columns=("name", "count", "lift", "orig", "suggested", "savings"), show="headings", height=7
        )
        for c, t in [
            ("name", "العرض المقترح"),
            ("count", "مرات التكرار"),
            ("lift", "معامل الارتباط Lift"),
            ("orig", "السعر الأصلي"),
            ("suggested", "السعر المقترح"),
            ("savings", "الخصم"),
        ]:
            self.ai_tree.heading(c, text=t)
            self.ai_tree.column(c, width=130, anchor="center")
        self.ai_tree.pack(fill=tk.BOTH, expand=True, pady=(0, 8))

        ttk.Label(parent, text="العروض النشطة حالياً في شاشة الكاشير:", font=("Arial", 10, "bold")).pack(anchor="e", pady=2)
        self.offers_tree = ttk.Treeview(
            parent, columns=("id", "name", "price", "orig", "desc"), show="headings", height=6
        )
        for c, t in [
            ("id", "رقم"),
            ("name", "اسم العرض"),
            ("price", "سعر العرض"),
            ("orig", "السعر الأصلي"),
            ("desc", "الوصف"),
        ]:
            self.offers_tree.heading(c, text=t)
            self.offers_tree.column(c, width=130, anchor="center")
        self.offers_tree.pack(fill=tk.BOTH, expand=True)
        ttk.Button(parent, text="إلغاء تفعيل العرض المحدد", command=self._deactivate_offer).pack(anchor="w", pady=4)

    def _build_settings_tab(self, parent: Any) -> None:
        tk, ttk = self.tk, self.ttk
        s = self.settings
        printer = s.get("printer", {})
        smtp = s.get("smtp_config", {})
        auto = s.get("automation_rules", {})
        db_cfg = s.get("database", {})

        self.cfg_vars: dict[str, Any] = {
            "project_name": tk.StringVar(value=str(s.get("project_name", ""))),
            "project_icon_path": tk.StringVar(value=str(s.get("project_icon_path", ""))),
            "currency": tk.StringVar(value=str(s.get("currency", "ر.ي"))),
            "tax_rate": tk.StringVar(value=str(s.get("tax_rate", 0.0))),
            "printer_name": tk.StringVar(value=str(printer.get("printer_name", "POS-80"))),
            "paper_width_mm": tk.StringVar(value=str(printer.get("paper_width_mm", 80))),
            "receipt_footer": tk.StringVar(value=str(printer.get("receipt_footer", ""))),
            "auto_print_on_save": tk.BooleanVar(value=bool(printer.get("auto_print_on_save", True))),
            "admin_notification_email": tk.StringVar(value=str(s.get("admin_notification_email", ""))),
            "smtp_server": tk.StringVar(value=str(smtp.get("smtp_server", "smtp.gmail.com"))),
            "smtp_port": tk.StringVar(value=str(smtp.get("smtp_port", 587))),
            "sender_email": tk.StringVar(value=str(smtp.get("sender_email", ""))),
            "notify_on_admin_login": tk.BooleanVar(value=bool(auto.get("notify_on_admin_login", True))),
            "monthly_report_day": tk.StringVar(value=str(auto.get("monthly_report_day", 1))),
            "monthly_report_hour": tk.StringVar(value=str(auto.get("monthly_report_hour", "08:00"))),
            "include_charts": tk.BooleanVar(value=bool(auto.get("include_charts_in_monthly_report", True))),
            "db_host": tk.StringVar(value=str(db_cfg.get("host", "localhost"))),
            "db_port": tk.StringVar(value=str(db_cfg.get("port", 5432))),
            "db_name": tk.StringVar(value=str(db_cfg.get("dbname", "buffet_pos_db"))),
        }

        grid = ttk.Frame(parent, padding=6)
        grid.pack(fill=tk.BOTH, expand=True)

        fields = [
            ("اسم المشروع:", "project_name", 0, 0),
            ("مسار الشعار (.ico):", "project_icon_path", 0, 2),
            ("العملة:", "currency", 1, 0),
            ("نسبة الضريبة:", "tax_rate", 1, 2),
            ("اسم الطابعة:", "printer_name", 2, 0),
            ("عرض الورق (80/58):", "paper_width_mm", 2, 2),
            ("تذييل الفاتورة:", "receipt_footer", 3, 0),
            ("بريد المشرف:", "admin_notification_email", 3, 2),
            ("خادم SMTP:", "smtp_server", 4, 0),
            ("منفذ SMTP:", "smtp_port", 4, 2),
            ("بريد المرسل:", "sender_email", 5, 0),
            ("يوم التقرير الشهري:", "monthly_report_day", 5, 2),
            ("ساعة التقرير (HH:MM):", "monthly_report_hour", 6, 0),
            ("مضيف قاعدة البيانات:", "db_host", 6, 2),
            ("منفذ قاعدة البيانات:", "db_port", 7, 0),
            ("اسم قاعدة البيانات:", "db_name", 7, 2),
        ]
        for label, key, row, col in fields:
            ttk.Label(grid, text=label).grid(row=row, column=col + 1, sticky="e", padx=6, pady=4)
            ttk.Entry(grid, textvariable=self.cfg_vars[key], width=28).grid(row=row, column=col, sticky="ew", padx=6, pady=4)

        checks = ttk.Frame(parent, padding=4)
        checks.pack(fill=tk.X)
        ttk.Checkbutton(checks, text="طباعة تلقائية عند الحفظ", variable=self.cfg_vars["auto_print_on_save"]).pack(side=tk.RIGHT, padx=8)
        ttk.Checkbutton(checks, text="إرسال تنبيه دخول المشرف", variable=self.cfg_vars["notify_on_admin_login"]).pack(side=tk.RIGHT, padx=8)
        ttk.Checkbutton(checks, text="تضمين المخططات بالتقرير الشهري", variable=self.cfg_vars["include_charts"]).pack(side=tk.RIGHT, padx=8)

        # Action bar + Email Verification Status Card
        bar = ttk.Frame(parent, padding=6)
        bar.pack(fill=tk.X)
        ttk.Button(bar, text="حفظ الإعدادات في settings.json", command=self._save_settings_ui).pack(side=tk.RIGHT, padx=6)
        ttk.Button(bar, text="فحص وإرسال بريد اختباري الآن", command=self._test_email_now).pack(side=tk.LEFT, padx=6)

        self.email_status_lbl = tk.Label(
            parent,
            text="حالة البريد: اضغط (فحص وإرسال بريد اختباري الآن) للتحقق من الإرسال الفعلي.",
            bg="#E2E8F0",
            fg="#1E293B",
            font=("Arial", 10, "bold"),
            padx=12,
            pady=10,
            anchor="e",
        )
        self.email_status_lbl.pack(fill=tk.X, padx=6, pady=6)

    def _build_audit_tab(self, parent: Any) -> None:
        tk, ttk = self.tk, self.ttk
        ttk.Button(parent, text="تحديث السجل", command=self.refresh_all).pack(anchor="w", pady=4)
        self.audit_tree = ttk.Treeview(
            parent, columns=("id", "time", "user", "action", "table", "details"), show="headings"
        )
        for c, t in [
            ("id", "رقم"),
            ("time", "الوقت"),
            ("user", "المستخدم"),
            ("action", "الإجراء"),
            ("table", "الجدول"),
            ("details", "التفاصيل"),
        ]:
            self.audit_tree.heading(c, text=t)
            self.audit_tree.column(c, width=130, anchor="center")
        self.audit_tree.pack(fill=tk.BOTH, expand=True)

    def refresh_all(self) -> None:
        self._products = self.price_mgr.fetch_products_from_db()
        self.prod_tree.delete(*self.prod_tree.get_children())
        for p in self._products:
            self.prod_tree.insert(
                "",
                "end",
                values=(
                    p["product_id"],
                    p["product_name"],
                    p["category"],
                    f"{p['unit_price']:.2f}",
                    "نعم" if p["is_available"] else "لا",
                    PRODUCT_IMAGES.get(p["product_name"], "افتراضي (تلقائي)"),
                ),
            )

        self._users = self.auth.list_all_users(self.user)
        self.users_tree.delete(*self.users_tree.get_children())
        for u in self._users:
            self.users_tree.insert(
                "",
                "end",
                values=(
                    u["user_id"],
                    u["username"],
                    u["full_name"],
                    u["role"],
                    "نعم" if u["is_active"] else "لا",
                ),
            )

        self._active_offers = self.db.list_active_offers()
        self.offers_tree.delete(*self.offers_tree.get_children())
        for o in self._active_offers:
            self.offers_tree.insert(
                "",
                "end",
                values=(
                    o["offer_id"],
                    o["offer_name"],
                    f"{o['bundle_price']:.2f}",
                    f"{o['original_total']:.2f}",
                    o["description"],
                ),
            )

        logs = self.db.get_recent_audit_logs(100)
        self.audit_tree.delete(*self.audit_tree.get_children())
        for log in logs:
            self.audit_tree.insert(
                "",
                "end",
                values=(
                    log["log_id"],
                    str(log["created_at"])[:19],
                    log["username"],
                    log["action_type"],
                    log["target_table"],
                    str(log["details"]),
                ),
            )
        if self.on_data_changed is not None:
            self.on_data_changed()

    def _add_product(self) -> None:
        try:
            self.price_mgr.add_product(
                self.user,
                self.p_name_var.get(),
                self.p_cat_var.get(),
                self.p_price_var.get(),
            )
            self.p_name_var.set("")
            self.p_price_var.set("")
            self.refresh_all()
            self.messagebox.showinfo("تم", "تمت إضافة الصنف وتحديث prices.enc.")
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _edit_product(self) -> None:
        sel = self.prod_tree.selection()
        if not sel:
            return
        prod = self._products[self.prod_tree.index(sel[0])]
        new_price = self.simpledialog.askstring(
            "تعديل السعر", f"السعر الجديد لـ ({prod['product_name']}):", initialvalue=str(prod["unit_price"])
        )
        if new_price is None:
            return
        avail = self.messagebox.askyesno("التوفر", "هل الصنف متاح للبيع حالياً؟")
        try:
            self.price_mgr.update_product_price(self.user, prod["product_id"], new_price, avail)
            self.refresh_all()
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _assign_product_image(self) -> None:
        sel = self.prod_tree.selection()
        if not sel:
            self.messagebox.showwarning("تنبيه", "اختر صنفاً من الجدول أولاً.")
            return
        prod = self._products[self.prod_tree.index(sel[0])]
        file_path = self.filedialog.askopenfilename(
            title=f"اختر صورة للصنف ({prod['product_name']})",
            filetypes=[("Images", "*.png *.jpg *.jpeg *.webp *.ico")],
        )
        if not file_path:
            return
        PRODUCT_IMAGES[prod["product_name"]] = file_path
        self.refresh_all()
        self.messagebox.showinfo("تم", "تم ربط الصورة بالصنف.")

    def _verify_prices(self) -> None:
        try:
            self.price_mgr.verify_db_against_snapshot()
            self.messagebox.showinfo("سليم", "أسعار قاعدة البيانات متطابقة تماماً مع التوقيع في prices.enc.")
        except Exception as exc:
            self.messagebox.showerror("تحذير نزاهة", str(exc))

    def _add_user(self) -> None:
        try:
            self.auth.create_user(
                self.user,
                self.u_name_var.get(),
                self.u_full_var.get(),
                self.u_role_var.get(),
                self.u_pin_var.get(),
            )
            self.u_name_var.set("")
            self.u_full_var.set("")
            self.u_pin_var.set("")
            self.refresh_all()
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _reset_user_pin(self) -> None:
        sel = self.users_tree.selection()
        if not sel:
            return
        target = self._users[self.users_tree.index(sel[0])]
        new_pin = self.simpledialog.askstring("PIN جديد", f"أدخل PIN جديد لـ {target['username']}:", show="*")
        if not new_pin:
            return
        try:
            self.auth.reset_pin(self.user, target["user_id"], new_pin)
            self.messagebox.showinfo("تم", "تم تحديث الرمز السري.")
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _edit_user_permissions(self) -> None:
        sel = self.users_tree.selection()
        if not sel:
            return
        target = self._users[self.users_tree.index(sel[0])]
        base_role_perms = dict(ROLE_PERMISSIONS.get(target["role"], {}))
        custom = target.get("custom_permissions") or {}
        effective = {**base_role_perms, **custom}

        dlg = self.tk.Toplevel(self.win)
        dlg.title(f"صلاحيات: {target['full_name']}")
        dlg.geometry("380x480")
        apply_window_icon(dlg, self.settings.get("project_icon_path"))

        vars_map: dict[str, Any] = {}
        for perm_key, current_val in effective.items():
            var = self.tk.BooleanVar(value=bool(current_val))
            vars_map[perm_key] = var
            self.ttk.Checkbutton(dlg, text=perm_key, variable=var).pack(anchor="w", padx=16, pady=3)

        def _save() -> None:
            updated = {k: bool(v.get()) for k, v in vars_map.items()}
            self.auth.update_user_custom_permissions(self.user, target["user_id"], updated)
            dlg.destroy()
            self.refresh_all()
            self.messagebox.showinfo("تم", "تم تحديث الصلاحيات المخصصة.")

        self.ttk.Button(dlg, text="حفظ الصلاحيات", command=_save).pack(pady=12)

    def _toggle_user(self) -> None:
        sel = self.users_tree.selection()
        if not sel:
            return
        target = self._users[self.users_tree.index(sel[0])]
        try:
            self.auth.set_user_active(self.user, target["user_id"], not target["is_active"])
            self.refresh_all()
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _run_ai_analysis(self) -> None:
        try:
            self._ai_suggestions = self.analyzer.suggest_offers(days=90, min_support=0.02, top_n=10)
            self.ai_tree.delete(*self.ai_tree.get_children())
            for sug in self._ai_suggestions:
                self.ai_tree.insert(
                    "",
                    "end",
                    values=(
                        sug["offer_name"],
                        sug["co_occurrence_count"],
                        sug["lift"],
                        f"{sug['original_total']:.2f}",
                        f"{sug['suggested_offer_price']:.2f}",
                        f"{sug['savings_amount']:.2f}",
                    ),
                )
            if not self._ai_suggestions:
                self.messagebox.showinfo("تحليل AI", "لا توجد بيانات فواتير كافية لاقتراح عروض بعد.")
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _publish_selected_ai_offer(self) -> None:
        sel = self.ai_tree.selection()
        if not sel:
            self.messagebox.showwarning("تنبيه", "اختر عرضاً مقترحاً من الجدول أولاً.")
            return
        sug = self._ai_suggestions[self.ai_tree.index(sel[0])]
        try:
            offer_id = self.analyzer.publish_offer(self.user["user_id"], sug)
            self.refresh_all()
            self.messagebox.showinfo("تم", f"تم تفعيل العرض #{offer_id} في قسم العروض بالكاشير.")
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _deactivate_offer(self) -> None:
        sel = self.offers_tree.selection()
        if not sel:
            return
        offer = self._active_offers[self.offers_tree.index(sel[0])]
        self.db.toggle_offer(self.user["user_id"], offer["offer_id"], False)
        self.refresh_all()

    def _apply_form_to_settings(self) -> dict[str, Any]:
        s = self.settings
        s["project_name"] = self.cfg_vars["project_name"].get().strip()
        s["project_icon_path"] = self.cfg_vars["project_icon_path"].get().strip()
        s["currency"] = self.cfg_vars["currency"].get().strip()
        s["tax_rate"] = float(self.cfg_vars["tax_rate"].get() or 0.0)
        s["admin_notification_email"] = self.cfg_vars["admin_notification_email"].get().strip()

        s["printer"]["printer_name"] = self.cfg_vars["printer_name"].get().strip()
        s["printer"]["paper_width_mm"] = int(self.cfg_vars["paper_width_mm"].get() or 80)
        s["printer"]["receipt_footer"] = self.cfg_vars["receipt_footer"].get().strip()
        s["printer"]["auto_print_on_save"] = bool(self.cfg_vars["auto_print_on_save"].get())

        s["smtp_config"]["smtp_server"] = self.cfg_vars["smtp_server"].get().strip()
        s["smtp_config"]["smtp_port"] = int(self.cfg_vars["smtp_port"].get() or 587)
        s["smtp_config"]["sender_email"] = self.cfg_vars["sender_email"].get().strip()

        s["automation_rules"]["notify_on_admin_login"] = bool(self.cfg_vars["notify_on_admin_login"].get())
        s["automation_rules"]["monthly_report_day"] = int(self.cfg_vars["monthly_report_day"].get() or 1)
        s["automation_rules"]["monthly_report_hour"] = self.cfg_vars["monthly_report_hour"].get().strip()
        s["automation_rules"]["include_charts_in_monthly_report"] = bool(self.cfg_vars["include_charts"].get())

        s["database"]["host"] = self.cfg_vars["db_host"].get().strip()
        s["database"]["port"] = int(self.cfg_vars["db_port"].get() or 5432)
        s["database"]["dbname"] = self.cfg_vars["db_name"].get().strip()
        return s

    def _save_settings_ui(self) -> None:
        try:
            updated = self._apply_form_to_settings()
            save_settings(updated, BASE_DIR / "settings.json")
            self.messagebox.showinfo("تم الحفظ", "تم حفظ الإعدادات بنجاح في settings.json.")
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _test_email_now(self) -> None:
        updated = self._apply_form_to_settings()
        notifier = EmailNotifier(db=self.db, settings=updated)
        result = notifier.send_test_email()
        if result["ok"]:
            self.email_status_lbl.configure(
                text=f"نجاح الإرسال الفعلي ({result['timestamp']}): {result['message']}",
                bg="#DCFCE7",
                fg="#166534",
            )
        else:
            self.email_status_lbl.configure(
                text=f"فشل الإرسال ({result['timestamp']}): {result['message']}",
                bg="#FEE2E2",
                fg="#991B1B",
            )
