# Changelog

## 2.5 — Super Admin Control Center · Dark Navy + Orange
- Added a local-first Super Admin portal at `/admin` with first-run secure setup, hashed admin passwords, shops/users/plans/licenses/support/services/system/backup/audit/security/configuration management.
- Added additive tenant DB migrations for active product/user flags and login event history.
- Added subscription plan feature restrictions and plan-aware navigation.
- Added shop profile summaries and shop registry CSV export.
- Added Book Shipment, Purchase Wholesale and Partner with us service requests, stored in the shop database and visible to Super Admin.
- Added customer-facing Support Center tickets: shop users can raise a ticket and read the Super Admin reply/status in Services.
- Added shop name + “ANAMAY COMMERCE Billing OS” in the app header, persistent Day/Night selector, stock reduction and safe product archive.
- Purchase Scan remains On Hold.
- Encrypted full backups, hash/integrity verification, authenticated backup download and guarded restore (requires `cryptography`).
- Admin audit entries include source IP and timestamp; support ticket events are preserved in the ticket history.
- Limitations: local-only Super Admin, no 2FA, no HTTPS/public hosting, no automated notifications, no scheduled background backups, no persistent error log and no online payments.

# Changelog — ANAMAY COMMERCE Business OS

## 2.4 — Advanced Operations Suite
- Put Purchase Scan on hold and removed active OCR upload / stock posting from that screen.
- Added owner-only advanced records endpoint backed by SQLite.
- Added 18 advanced operational / analytical modules.
- Added persistent task, quote, return, warranty, batch, reorder, bundle, price audit, credit limit, daily closing, promotion and supplier follow-up records.
- Added live calculations for ABC, demand, receivables aging, customer RFM, GST comparison and margin guard.
- Demo mode remains read-only.

# ANAMAY COMMERCE — Business OS changelog

## 2.3.1 — Navy + Orange Premium UI
- Replaced the orange/graphite look with a deep navy and dark-blue base plus orange/amber accents.
- Applied the palette consistently to Login/Signup, Dashboard, grouped sidebar navigation, feature cards, tables, forms, and Purchase Scan.
- Improved scan-form text contrast and disabled-field readability.
- Preserved the instant Demo View flow and all 2.3 business features.

# Changelog

## 2.3 — Orange Intelligence

- Moved the no-account DEMO VIEW callout to the top of the Login / Signup panel.
- Reworked the visual palette to orange, amber, copper, cream and graphite.
- Grouped related sidebar actions and dashboard cards by workflow.
- Upgraded purchase invoice extraction with multiple OCR image/layout passes, supplier metadata, editable line rows, review flags, duplicate-invoice checks and invoice-total comparison.
- Added 12+ practical owner tools: reorder forecasting, dead-stock and ageing views, profit guard, physical stock take, customer segments, WhatsApp follow-up, cashbook, pricing lab, bulk price adjustment, supplier intelligence, sales analytics, data backup and CSV exports.
- Improved day/night card contrast and responsive purchase scan layout.
- Added a short in-app explanation of invoice column mapping.

## Known limitations

- Invoice OCR requires internet access to load Tesseract.js.
- Purchase Scan supports JPG, PNG and WebP photos, not PDF files.
- All OCR results require human review before approval.

## 2.5.1 — Full invoice details and visibility fix
- Rebuilt the saved bill preview to show shop name, address, phone, GSTIN, invoice number, date/time, customer details, payment mode/status, staff reference, complete item rows, HSN, quantity, rate, GST, taxable value, discount, CGST/SGST or IGST, total, received amount, balance, amount in words, shop note and signature line when configured.
- Fixed the CSS cascade that made invoice headings and descriptive text inherit the app's light/dark theme text colour on a white invoice, causing key bill details to appear invisible.
- Added a dedicated invoice-only print stylesheet so Day/Night mode never changes invoice readability.
- Kept A4, A5, A6, 3×5 inch, 4×6 inch, thermal and custom paper sizes; print and Save as PDF use the same full invoice layout.
- Added a consistent GST split rounding rule so CGST + SGST matches the recorded tax total to the paisa.
- No database schema or billing data migration is required for this invoice-only upgrade.
