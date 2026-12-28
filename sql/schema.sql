-- Buffet POS Relational Schema (PostgreSQL v1.1)

CREATE TABLE IF NOT EXISTS users (
    user_id SERIAL PRIMARY KEY,
    username VARCHAR(50) UNIQUE NOT NULL,
    full_name VARCHAR(100) NOT NULL,
    role VARCHAR(20) NOT NULL CHECK (role IN ('supervisor', 'cashier', 'accountant')),
    pin_hash TEXT NOT NULL,
    custom_permissions JSONB NOT NULL DEFAULT '{}'::jsonb,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS products (
    product_id SERIAL PRIMARY KEY,
    product_name VARCHAR(100) NOT NULL,
    category VARCHAR(50) NOT NULL,
    unit_price DECIMAL(10, 2) NOT NULL CHECK (unit_price >= 0),
    is_available BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS customers (
    customer_id SERIAL PRIMARY KEY,
    customer_name VARCHAR(100) NOT NULL,
    phone VARCHAR(20),
    credit_limit DECIMAL(10, 2) NOT NULL DEFAULT 0.00 CHECK (credit_limit >= 0),
    credit_balance DECIMAL(10, 2) NOT NULL DEFAULT 0.00 CHECK (credit_balance >= 0),
    is_active BOOLEAN NOT NULL DEFAULT TRUE
);

CREATE TABLE IF NOT EXISTS shifts (
    shift_id SERIAL PRIMARY KEY,
    user_id INT NOT NULL REFERENCES users(user_id) ON DELETE RESTRICT,
    opened_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    closed_at TIMESTAMP,
    opening_cash DECIMAL(10, 2) NOT NULL DEFAULT 0.00 CHECK (opening_cash >= 0),
    expected_closing_cash DECIMAL(10, 2),
    actual_closing_cash DECIMAL(10, 2),
    cash_variance DECIMAL(10, 2) GENERATED ALWAYS AS (actual_closing_cash - expected_closing_cash) STORED,
    status VARCHAR(20) NOT NULL DEFAULT 'مفتوحة' CHECK (status IN ('مفتوحة', 'مغلقة'))
);

-- Prevent a user from holding more than one active open shift simultaneously
CREATE UNIQUE INDEX IF NOT EXISTS uq_one_open_shift_per_user
    ON shifts(user_id) WHERE status = 'مفتوحة';

CREATE TABLE IF NOT EXISTS invoices (
    invoice_id SERIAL PRIMARY KEY,
    shift_id INT NOT NULL REFERENCES shifts(shift_id) ON DELETE RESTRICT,
    user_id INT NOT NULL REFERENCES users(user_id) ON DELETE RESTRICT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    payment_type VARCHAR(20) NOT NULL CHECK (payment_type IN ('نقد', 'آجل')),
    customer_id INT REFERENCES customers(customer_id) ON DELETE RESTRICT,
    discount_amount DECIMAL(10, 2) NOT NULL DEFAULT 0.00 CHECK (discount_amount >= 0),
    tax_rate_applied DECIMAL(5, 4) NOT NULL DEFAULT 0.0000 CHECK (tax_rate_applied >= 0),
    tax_amount DECIMAL(10, 2) NOT NULL DEFAULT 0.00 CHECK (tax_amount >= 0),
    total_amount DECIMAL(10, 2) NOT NULL CHECK (total_amount >= 0),
    status VARCHAR(20) NOT NULL DEFAULT 'مكتملة' CHECK (status IN ('مكتملة', 'معلقة', 'مسترجعة')),
    hold_note VARCHAR(150),
    original_invoice_id INT REFERENCES invoices(invoice_id) ON DELETE RESTRICT,
    refund_shift_id INT REFERENCES shifts(shift_id) ON DELETE RESTRICT,
    refund_reason TEXT,
    CONSTRAINT chk_credit_requires_customer CHECK (payment_type <> 'آجل' OR customer_id IS NOT NULL)
);

CREATE TABLE IF NOT EXISTS invoice_items (
    item_detail_id SERIAL PRIMARY KEY,
    invoice_id INT NOT NULL REFERENCES invoices(invoice_id) ON DELETE CASCADE,
    product_id INT REFERENCES products(product_id) ON DELETE SET NULL,
    custom_item_name VARCHAR(100) NOT NULL,
    quantity INT NOT NULL CHECK (quantity > 0),
    unit_price DECIMAL(10, 2) NOT NULL CHECK (unit_price >= 0),
    subtotal DECIMAL(10, 2) GENERATED ALWAYS AS (quantity * unit_price) STORED
);

CREATE TABLE IF NOT EXISTS customer_payments (
    payment_id SERIAL PRIMARY KEY,
    customer_id INT NOT NULL REFERENCES customers(customer_id) ON DELETE RESTRICT,
    shift_id INT NOT NULL REFERENCES shifts(shift_id) ON DELETE RESTRICT,
    received_by_user_id INT NOT NULL REFERENCES users(user_id) ON DELETE RESTRICT,
    amount_paid DECIMAL(10, 2) NOT NULL CHECK (amount_paid > 0),
    payment_method VARCHAR(20) NOT NULL DEFAULT 'نقد' CHECK (payment_method IN ('نقد', 'تحويل')),
    paid_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS audit_logs (
    log_id SERIAL PRIMARY KEY,
    user_id INT REFERENCES users(user_id) ON DELETE SET NULL,
    action_type VARCHAR(50) NOT NULL,
    target_table VARCHAR(50),
    target_id INT,
    details JSONB,
    machine_name VARCHAR(100),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS offers (
    offer_id SERIAL PRIMARY KEY,
    offer_name VARCHAR(120) NOT NULL,
    description TEXT,
    bundle_price DECIMAL(10, 2) NOT NULL CHECK (bundle_price >= 0),
    original_total DECIMAL(10, 2) NOT NULL CHECK (original_total >= 0),
    items_json JSONB NOT NULL DEFAULT '[]'::jsonb,
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- Indexes for reporting and admin analytics
CREATE INDEX IF NOT EXISTS idx_invoices_shift ON invoices(shift_id);
CREATE INDEX IF NOT EXISTS idx_invoices_created ON invoices(created_at);
CREATE INDEX IF NOT EXISTS idx_invoices_customer ON invoices(customer_id);
CREATE INDEX IF NOT EXISTS idx_invoice_items_invoice ON invoice_items(invoice_id);
CREATE INDEX IF NOT EXISTS idx_customer_payments_shift ON customer_payments(shift_id);
CREATE INDEX IF NOT EXISTS idx_audit_logs_created ON audit_logs(created_at);
