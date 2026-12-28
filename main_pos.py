"""Desktop POS core controller and Tkinter UI (Login, Shift, Main POS, Shift Closing)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Callable

from config_loader import load_settings
from database import DatabaseError, DatabaseManager
from email_notifier import EmailNotifier
from permissions import AuthService, has_permission, require_permission
from product_images import apply_window_icon, get_product_tk_image
from receipt_printer import ReceiptPrinter

logger = logging.getLogger(__name__)
TWO_PLACES = Decimal("0.01")


def _money(val: Decimal | float | int | str) -> Decimal:
    return Decimal(str(val)).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def _is_descendant(widget: Any, ancestor: Any) -> bool:
    """Return True if widget is ancestor or resides inside ancestor."""
    cur = widget
    while cur is not None:
        if cur == ancestor:
            return True
        cur = getattr(cur, "master", None)
    return False


@dataclass
class CartItem:
    product_id: int | None
    custom_item_name: str
    quantity: int
    unit_price: Decimal
    category: str = ""

    @property
    def subtotal(self) -> Decimal:
        return (self.unit_price * self.quantity).quantize(TWO_PLACES)


class POSCart:
    """In-memory invoice cart supporting one-off item overrides and cash change math."""

    def __init__(self) -> None:
        self.items: list[CartItem] = []
        self.discount_amount: Decimal = Decimal("0.00")

    def add_item(
        self,
        product_id: int | None,
        name: str,
        unit_price: Decimal | float | str,
        qty: int = 1,
        category: str = "",
    ) -> None:
        price = _money(unit_price)
        if qty <= 0 or price < Decimal("0.00"):
            raise ValueError("Invalid quantity or unit price.")
        for existing in self.items:
            if (
                existing.product_id == product_id
                and existing.custom_item_name == name
                and existing.unit_price == price
            ):
                existing.quantity += qty
                return
        self.items.append(CartItem(product_id, name, qty, price, category))

    def increment(self, index: int) -> None:
        self.items[index].quantity += 1

    def decrement(self, index: int) -> None:
        if self.items[index].quantity <= 1:
            self.items.pop(index)
        else:
            self.items[index].quantity -= 1

    def remove(self, index: int) -> None:
        self.items.pop(index)

    def override_item_once(
        self, index: int, new_name: str, new_price: Decimal | float | str
    ) -> None:
        """Modify item name/price for the active invoice only without altering DB catalog."""
        cleaned_name = new_name.strip()
        price = _money(new_price)
        if not cleaned_name or price < Decimal("0.00"):
            raise ValueError("Invalid item override name or price.")
        self.items[index].custom_item_name = cleaned_name
        self.items[index].unit_price = price

    def set_discount(self, discount: Decimal | float | str) -> None:
        val = _money(discount)
        if val < Decimal("0.00"):
            raise ValueError("Discount cannot be negative.")
        self.discount_amount = val

    def totals(self, tax_rate: Decimal | float | str = "0.0") -> dict[str, Decimal]:
        gross = sum((item.subtotal for item in self.items), Decimal("0.00"))
        discount = min(self.discount_amount, gross)
        taxable = max(Decimal("0.00"), gross - discount)
        tax = (taxable * Decimal(str(tax_rate))).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        net = (taxable + tax).quantize(TWO_PLACES, rounding=ROUND_HALF_UP)
        return {"gross": gross, "discount": discount, "tax": tax, "net": net}

    def compute_change(
        self, cash_tendered: Decimal | float | str, tax_rate: Decimal | float | str = "0.0"
    ) -> Decimal:
        net = self.totals(tax_rate)["net"]
        paid = _money(cash_tendered)
        return max(Decimal("0.00"), (paid - net).quantize(TWO_PLACES))

    def to_payload(self) -> list[dict[str, Any]]:
        return [
            {
                "product_id": it.product_id,
                "custom_item_name": it.custom_item_name,
                "quantity": it.quantity,
                "unit_price": it.unit_price,
            }
            for it in self.items
        ]

    def clear(self) -> None:
        self.items.clear()
        self.discount_amount = Decimal("0.00")


class POSController:
    """Coordinates authentication, shift lifecycle, checkout, hold/recall, and refunds."""

    def __init__(
        self,
        db: DatabaseManager,
        settings: dict[str, Any] | None = None,
        auth: AuthService | None = None,
        notifier: EmailNotifier | None = None,
        printer: ReceiptPrinter | None = None,
    ) -> None:
        self.settings = settings if settings is not None else load_settings()
        self.db = db
        self.auth = auth or AuthService(db)
        self.notifier = notifier or EmailNotifier(db=db, settings=self.settings)
        self.printer = printer or ReceiptPrinter(settings=self.settings)
        self.cart = POSCart()
        self.current_user: dict[str, Any] | None = None
        self.active_shift_id: int | None = None
        self.loaded_held_invoice_id: int | None = None

    def login_and_open_shift(
        self,
        username: str,
        pin: str,
        opening_cash: Decimal | float | str = "0.00",
    ) -> dict[str, Any]:
        """Authenticate staff member and resume or open their shift."""
        user = self.auth.authenticate(username, pin)
        if user is None:
            raise DatabaseError("اسم المستخدم أو الرمز السري غير صحيح.")

        existing = self.db.get_active_shift(user["user_id"])
        if existing is not None:
            shift_id = existing["shift_id"]
            resumed = True
        else:
            shift_id = self.db.open_shift(user["user_id"], opening_cash)
            resumed = False

        self.current_user = user
        self.active_shift_id = shift_id
        self.cart.clear()
        self.loaded_held_invoice_id = None

        if user["role"] == "supervisor":
            self.notifier.send_admin_login_alert(user["username"], user["role"])

        return {"user": user, "shift_id": shift_id, "resumed": resumed}

    def override_cart_item(
        self, index: int, new_name: str, new_price: Decimal | float | str
    ) -> None:
        """Allow supervisor-only one-off modification of an active invoice line."""
        require_permission(self.current_user, "can_edit_invoice_item_once")
        self.cart.override_item_once(index, new_name, new_price)

    def checkout(
        self,
        payment_type: str,
        customer_id: int | None = None,
        cash_tendered: Decimal | float | str | None = None,
        print_receipt: bool = False,
        allow_credit_override: bool = False,
        status: str = "مكتملة",
        hold_note: str | None = None,
    ) -> dict[str, Any]:
        """Persist active cart as completed or held invoice and optionally print receipt."""
        if self.current_user is None or self.active_shift_id is None:
            raise DatabaseError("لا توجد وردية نشطة.")

        if status == "معلقة":
            require_permission(self.current_user, "can_hold_order")
        else:
            require_permission(self.current_user, "can_sell")

        if allow_credit_override:
            require_permission(self.current_user, "can_override_credit_limit")

        invoice_id = self.db.create_invoice(
            shift_id=self.active_shift_id,
            user_id=self.current_user["user_id"],
            payment_type=payment_type,
            items=self.cart.to_payload(),
            customer_id=customer_id,
            discount_amount=self.cart.discount_amount,
            tax_rate=self.settings.get("tax_rate", 0.0),
            status=status,
            hold_note=hold_note,
            allow_credit_override=allow_credit_override,
        )

        if self.loaded_held_invoice_id is not None and status == "مكتملة":
            self.db.delete_held_invoice(self.loaded_held_invoice_id)
            self.loaded_held_invoice_id = None

        print_result = None
        if print_receipt and status == "مكتملة":
            inv_data = self.db.get_invoice_with_items(invoice_id)
            text = self.printer.format_sale_receipt(inv_data, cash_tendered=cash_tendered)
            print_result = self.printer.print_text(text, prefix=f"inv_{invoice_id}")

        self.cart.clear()
        return {"invoice_id": invoice_id, "print_result": print_result}

    def load_held_invoice(self, invoice_id: int) -> dict[str, Any]:
        """Load a held ('معلقة') invoice into the active cart."""
        inv = self.db.get_invoice_with_items(invoice_id)
        if inv["status"] != "معلقة":
            raise DatabaseError("الفاتورة المختارة ليست معلقة.")
        self.cart.clear()
        for item in inv["items"]:
            self.cart.add_item(
                item["product_id"],
                item["custom_item_name"],
                item["unit_price"],
                item["quantity"],
            )
        self.cart.set_discount(inv["discount_amount"])
        self.loaded_held_invoice_id = invoice_id
        return inv

    def refund_invoice(self, invoice_id: int, reason: str) -> None:
        """Refund a completed invoice under the active shift."""
        if self.current_user is None or self.active_shift_id is None:
            raise DatabaseError("لا توجد وردية نشطة.")
        require_permission(self.current_user, "can_refund_invoice")
        self.db.refund_invoice(
            invoice_id=invoice_id,
            user_id=self.current_user["user_id"],
            refund_shift_id=self.active_shift_id,
            refund_reason=reason.strip() or "مرتجع كاشير",
        )

    def close_current_shift(
        self, actual_closing_cash: Decimal | float | str, print_receipt: bool = True
    ) -> dict[str, Any]:
        """Close the active shift, optionally print summary receipt, and clear session."""
        if self.current_user is None or self.active_shift_id is None:
            raise DatabaseError("لا توجد وردية مفتوحة لإغلاقها.")
        shift_id = self.active_shift_id
        cashier_name = self.current_user["full_name"]
        summary = self.db.close_shift(
            shift_id=shift_id,
            closed_by_user_id=self.current_user["user_id"],
            actual_closing_cash=actual_closing_cash,
        )
        full_summary = {"shift_id": shift_id, "cashier_name": cashier_name, **summary}
        print_result = None
        if print_receipt:
            text = self.printer.format_shift_close_receipt(full_summary)
            print_result = self.printer.print_text(text, prefix=f"shift_{shift_id}")

        self.current_user = None
        self.active_shift_id = None
        self.cart.clear()
        self.loaded_held_invoice_id = None
        return {"summary": full_summary, "print_result": print_result}


class BuffetPOSApp:
    """Styled Tkinter Desktop POS application shell."""

    def __init__(
        self,
        controller: POSController | None = None,
        supervisor_opener: Callable[[Any, POSController], None] | None = None,
        customers_opener: Callable[[Any, POSController], None] | None = None,
    ) -> None:
        import tkinter as tk
        from tkinter import messagebox, simpledialog, ttk

        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self.simpledialog = simpledialog
        self.supervisor_opener = supervisor_opener
        self.customers_opener = customers_opener

        if controller is None:
            settings = load_settings()
            db = DatabaseManager(settings=settings)
            controller = POSController(db=db, settings=settings)
        self.ctrl = controller
        self.settings = self.ctrl.settings

        self.root = tk.Tk()
        self.root.title(self.settings.get("project_name", "Buffet POS"))
        self.root.geometry("1320x800")
        self.root.configure(bg="#F1F5F9")
        apply_window_icon(self.root, self.settings.get("project_icon_path"))
        self._configure_styles()

        self._products: list[dict[str, Any]] = []
        self._offers: list[dict[str, Any]] = []
        self._customers: list[dict[str, Any]] = []
        self._active_category = "الكل"
        self._selected_cart_index: int | None = None
        self._selected_card_widget: Any | None = None
        self._cash_manually_edited = False

        self.root.bind("<Button-1>", self._handle_global_click, add="+")
        self._check_startup_tasks()
        self.show_login_screen()

    def _configure_styles(self) -> None:
        style = self.ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except Exception:
            pass
        style.configure("TFrame", background="#F1F5F9")
        style.configure("Card.TFrame", background="#FFFFFF", relief="solid", borderwidth=1)
        style.configure("TLabel", background="#F1F5F9", foreground="#1E293B", font=("Arial", 10))
        style.configure("TLabelframe", background="#FFFFFF")
        style.configure("TLabelframe.Label", background="#FFFFFF", foreground="#1B365D", font=("Arial", 10, "bold"))
        style.configure("Primary.TButton", background="#1B365D", foreground="#FFFFFF", font=("Arial", 10, "bold"), padding=6)
        style.map("Primary.TButton", background=[("active", "#2B547E")])
        style.configure("Success.TButton", background="#0F766E", foreground="#FFFFFF", font=("Arial", 11, "bold"), padding=8)
        style.map("Success.TButton", background=[("active", "#0D9488")])
        style.configure("Warn.TButton", background="#D97706", foreground="#FFFFFF", font=("Arial", 10, "bold"), padding=6)
        style.map("Warn.TButton", background=[("active", "#B45309")])
        style.configure("ActiveTab.TButton", background="#1B365D", foreground="#FFFFFF", font=("Arial", 10, "bold"), padding=5)
        style.configure("CatTab.TButton", background="#E2E8F0", foreground="#1E293B", font=("Arial", 10), padding=5)
        style.configure("ProdCard.TButton", background="#FFFFFF", foreground="#1E293B", font=("Arial", 10, "bold"), padding=8)
        style.map("ProdCard.TButton", background=[("active", "#EFF6FF")])

    def _check_startup_tasks(self) -> None:
        try:
            self.ctrl.notifier.send_monthly_comprehensive_report(force=False)
        except Exception as exc:
            logger.warning("Monthly report startup check skipped: %s", exc)

    def _clear_root(self) -> None:
        for child in self.root.winfo_children():
            child.destroy()

    def show_login_screen(self) -> None:
        self._clear_root()
        tk, ttk = self.tk, self.ttk

        card = tk.Frame(
            self.root, bg="#FFFFFF", bd=1, relief="solid", padx=36, pady=30,
            highlightbackground="#CBD5E1", highlightthickness=1
        )
        card.place(relx=0.5, rely=0.5, anchor="center")

        tk.Label(
            card,
            text=self.settings.get("project_name", "Buffet POS"),
            font=("Arial", 18, "bold"),
            fg="#1B365D",
            bg="#FFFFFF",
        ).pack(pady=(0, 8))
        tk.Label(
            card, text="تسجيل الدخول وفتح الوردية", font=("Arial", 12), fg="#475569", bg="#FFFFFF"
        ).pack(pady=(0, 18))

        users: list[dict[str, Any]] = []
        try:
            users = self.ctrl.auth.list_active_users()
        except Exception as exc:
            logger.warning("Could not load users list: %s", exc)

        user_names = [u["username"] for u in users]
        self.login_user_var = tk.StringVar(value=user_names[0] if user_names else "")
        self.login_pin_var = tk.StringVar()
        self.opening_cash_var = tk.StringVar(value="0.00")

        tk.Label(card, text="اسم المستخدم:", bg="#FFFFFF", font=("Arial", 10, "bold")).pack(anchor="e")
        ttk.Combobox(card, textvariable=self.login_user_var, values=user_names, width=30).pack(pady=(2, 10))

        tk.Label(card, text="الرمز السري (PIN):", bg="#FFFFFF", font=("Arial", 10, "bold")).pack(anchor="e")
        pin_entry = ttk.Entry(card, textvariable=self.login_pin_var, show="*", width=32)
        pin_entry.pack(pady=(2, 10))

        tk.Label(card, text="العُهدة الافتتاحية في الدرج:", bg="#FFFFFF", font=("Arial", 10, "bold")).pack(anchor="e")
        ttk.Entry(card, textvariable=self.opening_cash_var, width=32).pack(pady=(2, 14))

        ttk.Button(
            card, text="دخول وفتح الوردية", style="Success.TButton", command=self._handle_login
        ).pack(fill=tk.X)
        pin_entry.bind("<Return>", lambda _e: self._handle_login())

    def _handle_login(self) -> None:
        try:
            result = self.ctrl.login_and_open_shift(
                username=self.login_user_var.get(),
                pin=self.login_pin_var.get(),
                opening_cash=self.opening_cash_var.get() or "0.00",
            )
            if result["resumed"]:
                self.messagebox.showinfo(
                    "استئناف وردية", f"تم استئناف الوردية المفتوحة رقم #{result['shift_id']}"
                )
            self.show_main_pos_screen()
        except Exception as exc:
            self.messagebox.showerror("فشل الدخول", str(exc))

    def show_main_pos_screen(self) -> None:
        self._clear_root()
        tk, ttk = self.tk, self.ttk
        user = self.ctrl.current_user
        assert user is not None

        # Styled Top Header Bar
        top = tk.Frame(self.root, bg="#1B365D", padx=12, pady=10)
        top.pack(fill=tk.X)

        tk.Label(
            top,
            text=f"{self.settings['project_name']}   |   {user['full_name']}   |   وردية #{self.ctrl.active_shift_id}",
            font=("Arial", 12, "bold"),
            fg="#FFFFFF",
            bg="#1B365D",
        ).pack(side=tk.RIGHT, padx=8)

        self.clock_var = tk.StringVar()
        tk.Label(
            top, textvariable=self.clock_var, font=("Arial", 10), fg="#E2E8F0", bg="#1B365D"
        ).pack(side=tk.RIGHT, padx=14)
        self._tick_clock()

        ttk.Button(top, text="إغلاق الوردية", style="Warn.TButton", command=self._open_shift_close_dialog).pack(side=tk.LEFT, padx=3)
        if has_permission(user, "can_view_reports"):
            ttk.Button(top, text="التقارير", command=self._open_reports).pack(side=tk.LEFT, padx=3)
        if has_permission(user, "can_manage_credit_customers") or has_permission(user, "can_receive_credit_payment"):
            ttk.Button(top, text="حسابات الآجل", command=self._open_customers).pack(side=tk.LEFT, padx=3)
        if has_permission(user, "can_edit_master_prices"):
            ttk.Button(top, text="لوحة المشرف", command=self._open_supervisor).pack(side=tk.LEFT, padx=3)
        if has_permission(user, "can_refund_invoice"):
            ttk.Button(top, text="استرجاع فاتورة", command=self._open_refund_dialog).pack(side=tk.LEFT, padx=3)

        # Split main body: Left (Cart Cards) & Right (Product Cards)
        body = tk.Frame(self.root, bg="#F1F5F9", padx=10, pady=10)
        body.pack(fill=tk.BOTH, expand=True)

        left_frame = tk.Frame(body, bg="#FFFFFF", width=480, bd=1, relief="solid", padx=8, pady=8)
        left_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 8))

        right_frame = tk.Frame(body, bg="#FFFFFF", width=740, bd=1, relief="solid", padx=8, pady=8)
        right_frame.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True)

        self._build_cart_panel(left_frame)
        self._build_catalog_panel(right_frame)
        self._reload_catalog_and_customers()

    def _tick_clock(self) -> None:
        if not hasattr(self, "clock_var"):
            return
        self.clock_var.set(datetime.now().strftime("%Y-%m-%d  %H:%M:%S"))
        self.root.after(1000, self._tick_clock)

    def _build_cart_panel(self, parent: Any) -> None:
        tk, ttk = self.tk, self.ttk
        user = self.ctrl.current_user

        pay_frame = ttk.LabelFrame(parent, text="الدفع والعميل", padding=8)
        pay_frame.pack(fill=tk.X, pady=(0, 8))

        self.payment_type_var = tk.StringVar(value="نقد")
        self.customer_var = tk.StringVar()

        ttk.Radiobutton(
            pay_frame, text="نقد", variable=self.payment_type_var, value="نقد", command=self._toggle_customer_box
        ).pack(side=tk.RIGHT, padx=6)
        ttk.Radiobutton(
            pay_frame, text="آجل", variable=self.payment_type_var, value="آجل", command=self._toggle_customer_box
        ).pack(side=tk.RIGHT, padx=6)

        self.customer_combo = ttk.Combobox(pay_frame, textvariable=self.customer_var, width=28, state="disabled")
        self.customer_combo.pack(side=tk.LEFT, padx=4, fill=tk.X, expand=True)

        # Scrollable Cart Cards Area
        cart_box = tk.Frame(parent, bg="#F8FAFC", bd=1, relief="sunken")
        cart_box.pack(fill=tk.BOTH, expand=True)

        self.cart_canvas = tk.Canvas(cart_box, bg="#F8FAFC", highlightthickness=0)
        cart_scroll = ttk.Scrollbar(cart_box, orient="vertical", command=self.cart_canvas.yview)
        self.cart_cards_frame = tk.Frame(self.cart_canvas, bg="#F8FAFC")

        self.cart_cards_frame.bind(
            "<Configure>",
            lambda _e: self.cart_canvas.configure(scrollregion=self.cart_canvas.bbox("all")),
        )
        self._cart_window_id = self.cart_canvas.create_window(
            (0, 0), window=self.cart_cards_frame, anchor="nw"
        )
        self.cart_canvas.bind(
            "<Configure>",
            lambda e: self.cart_canvas.itemconfigure(self._cart_window_id, width=e.width),
        )
        self.cart_canvas.configure(yscrollcommand=cart_scroll.set)
        self.cart_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        cart_scroll.pack(side=tk.RIGHT, fill=tk.Y)

        if has_permission(user, "can_edit_invoice_item_once"):
            edit_bar = tk.Frame(parent, bg="#FFFFFF", pady=4)
            edit_bar.pack(fill=tk.X)
            ttk.Button(
                edit_bar, text="تعديل الصنف المحدد (مشرف)", command=self._override_selected_item
            ).pack(side=tk.RIGHT)

        # Totals & Quick cash
        totals_frame = ttk.LabelFrame(parent, text="الحساب والدفع السريع", padding=8)
        totals_frame.pack(fill=tk.X, pady=6)

        self.discount_var = tk.StringVar(value="0.00")
        self.cash_paid_var = tk.StringVar(value="0.00")
        self.net_total_var = tk.StringVar(value="0.00")
        self.change_var = tk.StringVar(value="الباقي: 0.00")

        row1 = tk.Frame(totals_frame, bg="#FFFFFF")
        row1.pack(fill=tk.X, pady=2)
        tk.Label(
            row1, textvariable=self.net_total_var, font=("Arial", 17, "bold"), fg="#1B365D", bg="#FFFFFF"
        ).pack(side=tk.LEFT)
        tk.Label(row1, text="الإجمالي النهائي:", font=("Arial", 12, "bold"), bg="#FFFFFF").pack(side=tk.RIGHT)

        row2 = tk.Frame(totals_frame, bg="#FFFFFF")
        row2.pack(fill=tk.X, pady=4)
        tk.Label(row2, text="الخصم:", bg="#FFFFFF").pack(side=tk.RIGHT)
        disc_entry = ttk.Entry(row2, textvariable=self.discount_var, width=9)
        disc_entry.pack(side=tk.RIGHT, padx=4)
        disc_entry.bind("<FocusOut>", lambda _e: self._refresh_cart_view())
        tk.Label(row2, text="المدفوع:", bg="#FFFFFF").pack(side=tk.RIGHT, padx=(10, 0))
        paid_entry = ttk.Entry(row2, textvariable=self.cash_paid_var, width=10)
        paid_entry.pack(side=tk.RIGHT, padx=4)
        paid_entry.bind("<KeyRelease>", self._on_manual_cash_edit)
        tk.Label(
            row2, textvariable=self.change_var, fg="#0F766E", bg="#FFFFFF", font=("Arial", 10, "bold")
        ).pack(side=tk.LEFT)

        denom_row = tk.Frame(totals_frame, bg="#FFFFFF")
        denom_row.pack(fill=tk.X, pady=3)
        for amount in (500, 1000, 2000, 5000):
            ttk.Button(
                denom_row, text=str(amount), width=7, command=lambda a=amount: self._set_quick_cash(a)
            ).pack(side=tk.RIGHT, padx=2)

        actions = tk.Frame(parent, bg="#FFFFFF", pady=4)
        actions.pack(fill=tk.X)
        ttk.Button(
            actions, text="حفظ وطباعة", style="Success.TButton", command=lambda: self._checkout(True)
        ).pack(side=tk.RIGHT, padx=3)
        ttk.Button(
            actions, text="حفظ", style="Primary.TButton", command=lambda: self._checkout(False)
        ).pack(side=tk.RIGHT, padx=3)
        ttk.Button(actions, text="تعليق الطلب", command=self._hold_order).pack(side=tk.LEFT, padx=3)
        ttk.Button(actions, text="طلبات معلقة", command=self._recall_held_order).pack(side=tk.LEFT, padx=3)

    def _build_catalog_panel(self, parent: Any) -> None:
        tk, ttk = self.tk, self.ttk
        search_bar = tk.Frame(parent, bg="#FFFFFF", pady=4)
        search_bar.pack(fill=tk.X)
        self.search_var = tk.StringVar()
        self.search_var.trace_add("write", lambda *_a: self._render_product_buttons())
        ttk.Entry(search_bar, textvariable=self.search_var, width=34).pack(side=tk.RIGHT, padx=6)
        tk.Label(search_bar, text="بحث بالاسم أو الرقم:", bg="#FFFFFF", font=("Arial", 10, "bold")).pack(side=tk.RIGHT)

        self.cat_bar = tk.Frame(parent, bg="#FFFFFF", pady=6)
        self.cat_bar.pack(fill=tk.X)

        grid_wrap = tk.Frame(parent, bg="#F8FAFC", bd=1, relief="sunken")
        grid_wrap.pack(fill=tk.BOTH, expand=True)
        self.cat_canvas = tk.Canvas(grid_wrap, bg="#F8FAFC", highlightthickness=0)
        cat_scroll = ttk.Scrollbar(grid_wrap, orient="vertical", command=self.cat_canvas.yview)
        self.products_grid = tk.Frame(self.cat_canvas, bg="#F8FAFC", padx=6, pady=6)
        self.products_grid.bind(
            "<Configure>",
            lambda _e: self.cat_canvas.configure(scrollregion=self.cat_canvas.bbox("all")),
        )
        self.cat_canvas.create_window((0, 0), window=self.products_grid, anchor="nw")
        self.cat_canvas.configure(yscrollcommand=cat_scroll.set)
        self.cat_canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        cat_scroll.pack(side=tk.RIGHT, fill=tk.Y)

    def _reload_catalog_and_customers(self) -> None:
        try:
            self._products = self.ctrl.db.list_available_products()
            self._customers = self.ctrl.db.list_active_customers()
            self._offers = self.ctrl.db.list_active_offers()
        except Exception as exc:
            logger.warning("Failed loading catalog/customers: %s", exc)
            self._products, self._customers, self._offers = [], [], []

        self.customer_combo["values"] = [
            f"{c['customer_id']} - {c['customer_name']} (رصيد: {c['credit_balance']}/{c['credit_limit']})"
            for c in self._customers
        ]
        self._render_category_tabs()
        self._render_product_buttons()

    def _render_category_tabs(self) -> None:
        for child in self.cat_bar.winfo_children():
            child.destroy()
        dynamic_cats = sorted({p["category"] for p in self._products if p["category"] != "العروض"})
        categories = ["الكل", "العروض"] + dynamic_cats
        for cat in categories:
            style_name = "ActiveTab.TButton" if cat == self._active_category else "CatTab.TButton"
            self.ttk.Button(
                self.cat_bar,
                text=cat,
                style=style_name,
                command=lambda c=cat: self._select_category(c),
            ).pack(side=self.tk.RIGHT, padx=3)

    def _select_category(self, category: str) -> None:
        self._active_category = category
        self._render_category_tabs()
        self._render_product_buttons()

    def _render_product_buttons(self) -> None:
        for child in self.products_grid.winfo_children():
            child.destroy()

        query = self.search_var.get().strip().lower() if hasattr(self, "search_var") else ""
        currency = self.settings.get("currency", "ر.ي")
        cols = 3
        cell_idx = 0

        # Render active bundle offers in "العروض" or "الكل"
        if self._active_category in ("الكل", "العروض"):
            for offer in self._offers:
                if query and query not in offer["offer_name"].lower():
                    continue
                img = get_product_tk_image(offer["offer_name"], category="العروض", size=(52, 52))
                btn = self.ttk.Button(
                    self.products_grid,
                    text=f"{offer['offer_name']}\n{offer['bundle_price']:.2f} {currency} (بدلاً من {offer['original_total']:.2f})",
                    image=img,
                    compound="top",
                    style="ProdCard.TButton",
                    width=22,
                    command=lambda o=offer: self._add_offer_to_cart(o),
                )
                btn.grid(row=cell_idx // cols, column=cell_idx % cols, padx=6, pady=6, sticky="nsew")
                cell_idx += 1

        if self._active_category != "العروض":
            filtered = [
                p
                for p in self._products
                if (self._active_category == "الكل" or p["category"] == self._active_category)
                and (not query or query in p["product_name"].lower() or query == str(p["product_id"]))
            ]
            for prod in filtered:
                img = get_product_tk_image(prod["product_name"], category=prod["category"], size=(52, 52))
                btn = self.ttk.Button(
                    self.products_grid,
                    text=f"{prod['product_name']}\n{prod['unit_price']:.2f} {currency}",
                    image=img,
                    compound="top",
                    style="ProdCard.TButton",
                    width=22,
                    command=lambda p=prod: self._add_product_to_cart(p),
                )
                btn.grid(row=cell_idx // cols, column=cell_idx % cols, padx=6, pady=6, sticky="nsew")
                cell_idx += 1

    def _add_product_to_cart(self, prod: dict[str, Any]) -> None:
        self.ctrl.cart.add_item(
            prod["product_id"], prod["product_name"], prod["unit_price"], 1, category=prod["category"]
        )
        self._refresh_cart_view()

    def _add_offer_to_cart(self, offer: dict[str, Any]) -> None:
        self.ctrl.cart.add_item(
            None, offer["offer_name"], offer["bundle_price"], 1, category="العروض"
        )
        self._refresh_cart_view()

    def _select_cart_card(self, idx: int) -> None:
        self._selected_cart_index = idx
        self._render_cart_cards()

    def _handle_global_click(self, event: Any) -> None:
        if self._selected_cart_index is None or self._selected_card_widget is None:
            return
        if not _is_descendant(event.widget, self._selected_card_widget):
            self._selected_cart_index = None
            self._selected_card_widget = None
            self._render_cart_cards()

    def _qty_step_at(self, idx: int, delta: int) -> None:
        if delta > 0:
            self.ctrl.cart.increment(idx)
            self._selected_cart_index = idx
        else:
            was_one = self.ctrl.cart.items[idx].quantity <= 1
            self.ctrl.cart.decrement(idx)
            self._selected_cart_index = None if was_one else idx
        self._refresh_cart_view()

    def _remove_at(self, idx: int) -> None:
        self.ctrl.cart.remove(idx)
        self._selected_cart_index = None
        self._selected_card_widget = None
        self._refresh_cart_view()

    def _override_selected_item(self) -> None:
        idx = self._selected_cart_index
        if idx is None or idx >= len(self.ctrl.cart.items):
            self.messagebox.showinfo("تنبيه", "اضغط على بطاقة الصنف داخل الفاتورة أولاً.")
            return
        item = self.ctrl.cart.items[idx]
        new_name = self.simpledialog.askstring("تعديل الصنف", "اسم الصنف:", initialvalue=item.custom_item_name)
        if not new_name:
            return
        new_price = self.simpledialog.askstring("تعديل السعر", "السعر:", initialvalue=str(item.unit_price))
        if new_price is None:
            return
        try:
            self.ctrl.override_cart_item(idx, new_name, new_price)
            self._refresh_cart_view()
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _render_cart_cards(self) -> None:
        tk = self.tk
        for child in self.cart_cards_frame.winfo_children():
            child.destroy()
        self._selected_card_widget = None

        currency = self.settings.get("currency", "ر.ي")
        if not self.ctrl.cart.items:
            tk.Label(
                self.cart_cards_frame,
                text="الفاتورة فارغة — اختر أصنافاً من القائمة",
                bg="#F8FAFC",
                fg="#64748B",
                font=("Arial", 11),
                pady=32,
            ).pack(fill=tk.X)
            return

        for idx, it in enumerate(self.ctrl.cart.items):
            is_sel = idx == self._selected_cart_index
            bg = "#EFF6FF" if is_sel else "#FFFFFF"
            border = "#1B365D" if is_sel else "#CBD5E1"
            card = tk.Frame(
                self.cart_cards_frame,
                bg=bg,
                highlightbackground=border,
                highlightthickness=2 if is_sel else 1,
                padx=8,
                pady=6,
            )
            card.pack(fill=tk.X, padx=6, pady=4)
            if is_sel:
                self._selected_card_widget = card

            thumb = get_product_tk_image(it.custom_item_name, category=it.category, size=(42, 42))
            img_lbl = tk.Label(card, image=thumb, bg=bg)
            img_lbl.pack(side=tk.RIGHT, padx=(6, 0))

            info = tk.Frame(card, bg=bg)
            info.pack(side=tk.RIGHT, fill=tk.X, expand=True, padx=6)
            title_lbl = tk.Label(
                info, text=it.custom_item_name, font=("Arial", 11, "bold"), fg="#1E293B", bg=bg, anchor="e"
            )
            title_lbl.pack(fill=tk.X)
            sub_lbl = tk.Label(
                info,
                text=f"الكمية: {it.quantity}  ×  {it.unit_price:.2f}  =  {it.subtotal:.2f} {currency}",
                font=("Arial", 10),
                fg="#475569",
                bg=bg,
                anchor="e",
            )
            sub_lbl.pack(fill=tk.X)

            if is_sel:
                ctrl_box = tk.Frame(card, bg=bg)
                ctrl_box.pack(side=tk.LEFT, padx=2)
                tk.Button(
                    ctrl_box, text="+", width=3, bg="#0F766E", fg="#FFFFFF", font=("Arial", 10, "bold"),
                    command=lambda i=idx: self._qty_step_at(i, 1)
                ).pack(side=tk.RIGHT, padx=2)
                tk.Button(
                    ctrl_box, text="-", width=3, bg="#2B547E", fg="#FFFFFF", font=("Arial", 10, "bold"),
                    command=lambda i=idx: self._qty_step_at(i, -1)
                ).pack(side=tk.RIGHT, padx=2)
                tk.Button(
                    ctrl_box, text="×", width=3, bg="#DC2626", fg="#FFFFFF", font=("Arial", 10, "bold"),
                    command=lambda i=idx: self._remove_at(i)
                ).pack(side=tk.RIGHT, padx=2)

            for w in (card, img_lbl, info, title_lbl, sub_lbl):
                w.bind("<Button-1>", lambda _e, i=idx: self._select_cart_card(i))

    def _refresh_cart_view(self) -> None:
        try:
            self.ctrl.cart.set_discount(self.discount_var.get() or "0.00")
        except Exception:
            self.ctrl.cart.set_discount("0.00")

        if self._selected_cart_index is not None and self._selected_cart_index >= len(self.ctrl.cart.items):
            self._selected_cart_index = None

        self._render_cart_cards()

        totals = self.ctrl.cart.totals(self.settings.get("tax_rate", 0.0))
        currency = self.settings.get("currency", "ر.ي")
        self.net_total_var.set(f"{totals['net']:.2f} {currency}")
        if not self._cash_manually_edited:
            self.cash_paid_var.set(f"{totals['net']:.2f}")
        self._update_change()

    def _on_manual_cash_edit(self, _event: Any = None) -> None:
        self._cash_manually_edited = True
        self._update_change()

    def _set_quick_cash(self, amount: int) -> None:
        self._cash_manually_edited = True
        self.cash_paid_var.set(f"{amount:.2f}")
        self._update_change()

    def _update_change(self) -> None:
        try:
            change = self.ctrl.cart.compute_change(
                self.cash_paid_var.get() or "0.00",
                self.settings.get("tax_rate", 0.0),
            )
            self.change_var.set(f"الباقي: {change:.2f}")
        except Exception:
            self.change_var.set("الباقي: 0.00")

    def _toggle_customer_box(self) -> None:
        state = "readonly" if self.payment_type_var.get() == "آجل" else "disabled"
        self.customer_combo.configure(state=state)

    def _selected_customer_id(self) -> int | None:
        if self.payment_type_var.get() != "آجل":
            return None
        val = self.customer_var.get().strip()
        if not val or " - " not in val:
            return None
        return int(val.split(" - ", 1)[0])

    def _reset_after_invoice(self) -> None:
        """Reset payment to Cash, category to All, search clear, and cash_paid to 0.00."""
        self.payment_type_var.set("نقد")
        self.customer_var.set("")
        self._toggle_customer_box()
        self.discount_var.set("0.00")
        self._cash_manually_edited = False
        self._selected_cart_index = None
        self._selected_card_widget = None
        self._active_category = "الكل"
        if hasattr(self, "search_var"):
            self.search_var.set("")
        self._refresh_cart_view()
        self._reload_catalog_and_customers()

    def _checkout(self, print_receipt: bool) -> None:
        try:
            res = self.ctrl.checkout(
                payment_type=self.payment_type_var.get(),
                customer_id=self._selected_customer_id(),
                cash_tendered=self.cash_paid_var.get() or None,
                print_receipt=print_receipt,
            )
            self._reset_after_invoice()
            self.messagebox.showinfo("تم", f"تم حفظ الفاتورة رقم #{res['invoice_id']}")
        except Exception as exc:
            self.messagebox.showerror("خطأ في الفاتورة", str(exc))

    def _hold_order(self) -> None:
        note = self.simpledialog.askstring("تعليق الطلب", "ملاحظة/رقم الطاولة (اختياري):")
        try:
            res = self.ctrl.checkout(
                payment_type=self.payment_type_var.get(),
                customer_id=self._selected_customer_id(),
                status="معلقة",
                hold_note=note,
            )
            self._reset_after_invoice()
            self.messagebox.showinfo("تم", f"تم تعليق الطلب رقم #{res['invoice_id']}")
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _recall_held_order(self) -> None:
        held = self.ctrl.db.list_held_invoices()
        if not held:
            self.messagebox.showinfo("الطلبات المعلقة", "لا توجد طلبات معلقة حالياً.")
            return
        options = "\n".join(
            f"#{h['invoice_id']} - {h['total_amount']:.2f} ({h['hold_note'] or 'بدون ملاحظة'})"
            for h in held
        )
        inv_id = self.simpledialog.askinteger("استدعاء طلب", f"أدخل رقم الفاتورة:\n{options}")
        if inv_id is None:
            return
        try:
            self.ctrl.load_held_invoice(inv_id)
            self._cash_manually_edited = False
            self._refresh_cart_view()
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _open_refund_dialog(self) -> None:
        inv_id = self.simpledialog.askinteger("استرجاع فاتورة", "رقم الفاتورة المراد استرجاعها:")
        if inv_id is None:
            return
        reason = self.simpledialog.askstring("سبب الاسترجاع", "اذكر سبب الاسترجاع:") or ""
        try:
            self.ctrl.refund_invoice(inv_id, reason)
            self._reload_catalog_and_customers()
            self.messagebox.showinfo("تم", f"تم استرجاع الفاتورة #{inv_id}")
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _open_shift_close_dialog(self) -> None:
        assert self.ctrl.active_shift_id is not None
        preview = self.ctrl.db.get_shift_preview(self.ctrl.active_shift_id)
        currency = self.settings.get("currency", "ر.ي")
        msg = (
            f"العُهدة الافتتاحية: {preview['opening_cash']:.2f} {currency}\n"
            f"مبيعات النقد: {preview['cash_sales']:.2f} {currency}\n"
            f"تحصيلات الآجل النقدية: {preview['cash_repayments']:.2f} {currency}\n"
            f"المرتجعات النقدية: {preview['cash_refunds']:.2f} {currency}\n"
            f"النقد المتوقع في الدرج: {preview['expected_closing_cash']:.2f} {currency}\n\n"
            "أدخل المبلغ الفعلي الموجود في الدرج:"
        )
        actual = self.simpledialog.askstring("إغلاق الوردية والجرد", msg)
        if actual is None:
            return
        try:
            res = self.ctrl.close_current_shift(actual_closing_cash=actual, print_receipt=True)
            s = res["summary"]
            self.messagebox.showinfo(
                "تم إغلاق الوردية",
                f"المتوقع: {s['expected_closing_cash']:.2f}\nالفعلي: {s['actual_closing_cash']:.2f}\nالفارق: {s['cash_variance']:.2f}",
            )
            self.show_login_screen()
        except Exception as exc:
            self.messagebox.showerror("خطأ", str(exc))

    def _open_reports(self) -> None:
        from reports_window import ReportsWindow

        ReportsWindow(self.root, self.ctrl.db, self.ctrl.current_user, self.settings)

    def _open_customers(self) -> None:
        if self.customers_opener is not None:
            self.customers_opener(self.root, self.ctrl)
        else:
            from admin_windows import CreditCustomersWindow

            CreditCustomersWindow(
                self.root, self.ctrl, on_data_changed=self._reload_catalog_and_customers
            )

    def _open_supervisor(self) -> None:
        if self.supervisor_opener is not None:
            self.supervisor_opener(self.root, self.ctrl)
        else:
            from admin_windows import SupervisorWindow

            SupervisorWindow(
                self.root, self.ctrl, on_data_changed=self._reload_catalog_and_customers
            )

    def run(self) -> None:
        self.root.mainloop()


if __name__ == "__main__":
    BuffetPOSApp().run()
