# Buffet POS

A desktop point-of-sale system for a buffet/restaurant, built in Python with a Tkinter interface and PostgreSQL storage, plus a Flask web admin panel.

## Features

- **Desktop POS (Tkinter):** cashier screen, shifts, product management, and admin windows (`main_pos.py`, `admin_windows.py`).
- **PostgreSQL backend:** schema in `sql/schema.sql`, data layer in `database.py` (psycopg).
- **Security:** role-based permissions (`permissions.py`), Argon2 PIN hashing, encrypted price snapshots with HMAC/Fernet (`price_manager.py`, `cryptography`).
- **Reports & printing:** charts and exports with matplotlib/openpyxl/reportlab (`reports_window.py`), ESC/POS receipt printing (`receipt_printer.py`).
- **Flask web admin:** dashboard, users, prices, offers, reports, audit, and settings (`web_admin/`).
- **Email notifications:** SMTP alerts and scheduled reports (`email_notifier.py`).
- **AI offers analyzer:** `ai_offers_analyzer.py` analyzes sales/offers data to suggest promotions.
- **Tests:** `tests/` covers foundation, security, POS flows, web admin, and editing updates.

## Tech stack

Python · Tkinter · PostgreSQL (psycopg) · Flask · matplotlib · openpyxl · reportlab · python-escpos · argon2-cffi · cryptography · Pillow

## Setup

1. Install dependencies:
   ```bash
   python -m venv venv
   venv\Scripts\activate   # Windows
   pip install -r requirements.txt
   ```
2. Create a PostgreSQL database and copy the example configuration:
   ```bash
   copy settings.example.json settings.json
   copy .env.example .env
   ```
   Edit `settings.json` (database host/name/user, SMTP server, notification email) and put real secrets only in `.env` (`DB_PASSWORD`, `SMTP_APP_PASSWORD`). Never commit `settings.json` or `.env`.
3. Initialize the database and create the first supervisor account (you choose the PIN; no default PIN is shipped):
   ```bash
   set BUFFET_ADMIN_PIN=your-own-pin
   python bootstrap.py --seed-sample
   ```
4. Run the POS:
   ```bash
   python main_pos.py
   ```
   Or start the web admin:
   ```bash
   python -m web_admin.app
   ```

## Notes

- Runtime files are intentionally not in this repository: `settings.json`, `.env`, the encrypted `prices.enc` snapshot, `exports/` (receipts/reports), and icon/image binaries. They are regenerated locally.
- `generate_test_data.py` creates sample data for development and testing.
