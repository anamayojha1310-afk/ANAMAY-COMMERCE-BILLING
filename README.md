# ANAMAY COMMERCE — Business OS 2.5.1 Super Admin · Dark Navy + Orange

A local-first billing, purchase, inventory and business intelligence workspace for ANAMAY COMMERCE.

## Version 2.5.1 — Full Invoice Layout Fix

The saved bill preview and print/PDF output now show the complete invoice details: shop identity and GSTIN, invoice number/date/time, customer name/mobile, item description, HSN, quantity, rate, GST, taxable value, discount, tax breakup (CGST/SGST or IGST), total, amount received, balance due, payment mode/status, amount in words, shop note and optional authorised signature. Invoice text is explicitly styled for a white paper background and remains readable in both Day and Night app themes. Supported paper sizes include A4, A5, A6, 3×5 inch, 4×6 inch, thermal sizes and custom dimensions. This is a frontend-only invoice update; no database migration is required.


## Version 2.5 — Shop Services & Super Admin

### Shop workspace updates
- The top header shows the registered shop name and the small “ANAMAY COMMERCE Billing OS” label.
- A Day / Night button is placed in the header. The choice persists on that browser. Day and Night styles use separate readable text, table, field, card and navigation contrast.
- Stock rows include **− Remove stock** to make a ledgered negative adjustment with a reason. A product can be archived only after its quantity reaches zero; historical sales and purchase lines remain intact. Archive hides it from active inventory; it does not delete transaction history.
- Services: Book Shipment captures product/package, weight/value, pickup and delivery contact/address/PIN details; Purchase Wholesale captures category, product/quantity and quote contact; Partner with us captures business/partner details. Requests are saved to the tenant shop database and visible in the Super Admin Services Queue. The app does not yet send email/SMS/WhatsApp notifications automatically; an executive must follow up from the queue.
- Purchase Scan remains **On Hold**. Use Purchase Register for verified manual purchase entry.

### Super Admin
- Open `http://127.0.0.1:8800/admin` on the same PC. The console is intentionally limited to loopback access in this desktop build.
- On first launch, create the Super Admin account with a unique password of at least 14 characters. If upgrading from an earlier release with `admin_password.txt` (or `ADMIN_PASSWORD`), the password is migrated to a PBKDF2 hash in `super_admin.db`; after confirming you can sign in, remove the old plaintext password file and unset the old environment variable.
- Dashboard, Shops, Users & Staff, Sales Overview, Inventory Overview, Subscriptions, License Management, Support Center, Services Queue, System Monitoring, Backup & Restore, Audit Logs, Security Settings, Software Settings and Admin Profile are available. Shop profiles display operational summaries only; detailed customer-level bills and product/cost lists are not exposed by default. Admin can download verified encrypted backups from the backup history table; downloads are audited with the admin IP and timestamp.
- Plans: Free, Starter, Growth, Pro and Enterprise. Plan assignment and expiry are manual; the app does not collect payments. Feature access is restricted by the plan on protected write endpoints and hidden from the navigation when not included.
- Backup & Restore requires the optional `cryptography` package. Install it with `py -m pip install -r requirements.txt`. Backups are encrypted with a password you choose, integrity checked, and restored only after typing `RESTORE`; a safety backup is created first. Keep the backup password separately.
- Admin login uses PBKDF2-HMAC-SHA256, rate limiting, CSRF validation, HttpOnly/SameSite cookies, a 30-minute idle timeout and an audit trail. Admin credentials/password hashes are never displayed.

### Important deployment/security limits
- This is a **single-PC / local-first control center**, not a production public SaaS deployment. The `/admin` route accepts loopback connections only. Do not expose port 8800 to the public internet. A future hosted multi-tenant deployment needs HTTPS/TLS termination, hardened secret management, database-at-rest protection, operational monitoring and an independently reviewed threat model.
- Two-factor authentication is not implemented yet. Automatic email/SMS/WhatsApp delivery, recurring backup scheduling, background jobs, a persistent application error log and online payment collection are not enabled in this local build.
- Existing tenant data is preserved by additive migrations (`active` flags and login event table); app data is not reset. Always run `backup_data.bat` before upgrading. Copy the old `billing.db` and complete `shops/` folder into this new folder before first startup. The new `super_admin.db` is separate and is created automatically.

### Windows installation
1. In the old app folder, close the running app and run `backup_data.bat`.
2. Extract this ZIP into a new folder. Copy `billing.db` and the entire `shops/` directory from the old folder into the new folder, overwriting only the empty/no-data starter database if present. Keep a separate copy of the original backup.
3. Open Command Prompt in the new folder and run `py migrate_25.py`. It makes a pre-migration copy of each tenant database under `backup/pre-v2.5-migration-*` and applies only additive schema changes. For a fresh installation with no existing `billing.db`/`shops/*.db`, skip this step.
4. Run `py -m pip install -r requirements.txt` (needed for encrypted Super Admin backup/restore).
5. Double-click `run_billing.bat`, then use `http://127.0.0.1:8800` for the shop app and `http://127.0.0.1:8800/admin` for Super Admin. On first launch, create a Super Admin username and password of at least 14 characters if no legacy admin password was migrated.
6. Verify the shop name, products, sales and bills before removing or archiving the old folder.

## Start on Windows

1. Extract this ZIP into a new folder.
2. Double-click `run_billing.bat`.
3. Open the local address shown in the command window (normally `http://127.0.0.1:8800`).
4. On the first Login / Signup screen, use **⚡ OPEN DEMO VIEW** at the top of the right-hand panel. It opens the sample workspace without login, signup, password or shop setup.
5. To create a real shop later, exit demo and use the normal signup flow.

The launcher changes to its own folder before starting Python, so it runs the `billing_app.py` that was extracted beside the BAT file.

## Demo mode

- Uses only built-in sample shop, stock, customers, suppliers, bills and purchase history.
- Demo writes are blocked in the app's request wrapper; demo edits are not stored in the shop database.
- Use **Exit demo** in the sidebar to return to the Login / Signup screen.
- Demo is for exploring the app, not for entering real customer data.

## Shop services

- **Book Shipment:** customer enters goods, package quantity/weight/value, pickup and delivery contacts, addresses and six-digit PIN codes. The request is added to the Super Admin Services Queue.
- **Purchase Wholesale:** customer selects a product category, quantity and contact details to request a wholesale quote.
- **Partner with us:** customer shares their business type, location and contact details for a partnership enquiry.
- Service requests are persisted in each shop database and can be marked Contacted, In Progress or Closed by Super Admin. The app does not send automatic email/SMS/WhatsApp messages; executive follow-up is manual from the queue. Shops can also raise support tickets under Services → Support Center and read the Super Admin reply/status there.

## Purchase Scan — temporarily on hold

The unreliable Purchase Scan / OCR upload flow is disabled in version 2.4. It cannot add stock or create purchase entries. Use **Purchase Register** for manual, verified supplier purchase entry until the scanner has been rebuilt against real supplier invoices.

<!-- Previous scanner guidance retained below for engineering reference only. -->
## Previous Purchase Scan notes (not active in 2.4)

## Purchase Scan — how it reads an invoice

1. Open **Purchase & Inventory → Purchase**.
2. Upload or take one clear JPG, PNG or WebP invoice photo (up to 15 MB). Keep the full table, column headings and all four corners in frame.
3. The scanner enhances contrast and compares multiple OCR layouts. It tries to identify supplier, invoice number, date, supplier GSTIN, printed grand total and product rows.
4. Product mapping: description → product name; HSN/SAC → HSN; Qty + UOM → quantity; Rate/Unit price → per-unit purchase cost; GST % → GST rate. Tax amount and line total are used as cross-checks, not as unit cost.
5. Review every extracted row. Correct product name, HSN, quantity, purchase rate, GST and selling price. Rows marked **VERIFY** need extra attention. Use **Add product line** if a row is missing.
6. Compare the calculated amount with the supplier's printed grand total. A mismatch triggers a warning and confirmation. Do not approve until the source invoice has been checked.
7. Approving the rows records the purchase, adds stock, updates cost/selling price and writes purchase lines and stock ledger entries.

### Scan limitations

- OCR uses Tesseract.js and downloads its engine from a CDN, so internet access is needed during scanning.
- This version accepts JPG, PNG and WebP image files, not PDF invoices.
- Clear printed invoices (especially English text) work best. Handwriting, low-resolution photos, glare, skew, overlapping columns and unusual table layouts can still be misread. Always verify values manually before approval.
- The scanner does not invent a retail price from the supplier's invoice. It suggests your saved pricing rule: cost below ₹500 → 35% markup; cost above ₹500 → 28%; exactly ₹500 → manual selling price.

## What is new in 2.4

- Purchase Scan is disabled and visibly marked **On Hold**; no OCR flow or stock write can be triggered from the scanner screen.
- Added 19 advanced modules: Reorder Planner, Dead Stock & Stock Ageing, ABC Analysis, Demand Forecast, Receivables Aging, Customer RFM, Returns Desk, Warranty Registry, Batch & Expiry Control, Task & Follow-up Manager, Quotation Studio, Bundle Studio, Price Audit, Credit Risk, Day Closing, GST Reconciliation, Margin Guard, Promotion Simulator and Supplier Follow-ups.
- Persistent owner records for returns, warranty registrations, batches, tasks, quotations, bundles, price audit entries, credit limits, day closings, promotion scenarios, reorder drafts and supplier follow-ups.
- Live analytics derive from existing bills, customer, stock movement, purchase and expense data.
- Advanced records are included in the application data response and JSON backup. Staff accounts do not receive owner-only advanced records.
- Navy + orange branding and grouped navigation retained.

## What is new in 2.3.1

- Updated the entire interface to a premium deep-navy / dark-blue foundation with orange and amber accents.
- Dark-blue cards, grouped navigation, tables, forms, authentication, Purchase Scan and action buttons now use one consistent brand palette.
- Improved contrast on scanner guidance and inactive invoice fields.

## What is new in 2.3

- Demo View is placed at the top of the Login / Signup panel, before the account fields.
- Orange / amber / copper and graphite theme replaces the pink/purple emphasis.
- Similar options are grouped into collapsible sidebar sections; dashboard cards are grouped by workflow.
- Purchase Scan compares enhanced images and Tesseract page-layout passes, supports two common Qty/UOM column orders, extracts editable product rows and supplier metadata, flags uncertain rows and checks invoice totals.
- 12+ practical business intelligence tools: Reorder Radar, Dead Stock Detector, Stock Ageing, Profit Guard, Quick Stock Take, Customer Loyalty segments, WhatsApp due/thank-you actions, Daily Cashbook, Price Lab, bulk price adjustment, Supplier Intelligence, purchase-rate comparison, 14-day Sales Analytics, duplicate-invoice guard, JSON backup and CSV exports.
- New purchase-line data is included in the owner data response for supplier rate analysis.
- Day/night card contrast improvements and responsive Purchase Scan layouts.

## Existing business data and upgrades

Before replacing an older installation, close its command window and run `backup_data.bat` in the old folder. Keep the generated backup folder safe. When moving to a fresh folder, copy the existing `billing.db` and `shops/` folder (if present) from the old folder into the new folder before starting the new app. Do not delete the old folder until you have verified your shop, stock and bills in the new installation.

The app is local-first and stores its database files beside `billing_app.py` (including shop files where multi-shop mode is used). Keep those files private and back them up regularly.

## Previous-version validation notes (2.3; historical, not the 2.5 test report)

- Python compilation check.
- JavaScript syntax check.
- Existing purchase / stock / sale / customer / ledger / stock adjustment smoke test.
- Browser UI check: DEMO button visible and opens sample dashboard; grouped navigation opens Purchase Scan.
- OCR parser check against one clear sample invoice: 8 product rows plus supplier / invoice / date / GSTIN / grand-total metadata; two common Qty/UOM table orders also checked.

These checks do not guarantee OCR accuracy on every supplier invoice or installation environment.

## 2.5 validation notes

The build is checked with Python compilation, JavaScript syntax validation, the existing billing/stock/purchase/ledger smoke tests, and a local HTTP integration test of first-run Super Admin setup, sign-in, shop registration, shop status/plan changes, user actions, service requests, stock reduction/archive, audit records, and encrypted backup/restore. These checks do not constitute a third-party security audit or public SaaS readiness certification.
