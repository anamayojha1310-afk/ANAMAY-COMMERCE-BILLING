# Testing Report — ANAMAY COMMERCE Business OS 2.5.1

## Passed
- Python compilation: `billing_app.py`
- Embedded application JavaScript syntax: `node --check`
- Existing smoke test: purchase creation, stock receipt, sale deduction, customer capture, stock ledger, stock adjustment and advanced records.
- Browser invoice rendering test using a representative GST invoice: shop name/address/phone/GSTIN, invoice number/date/time, customer, staff, two item rows, HSN, quantities, rates, GST, taxable value, discount, CGST/SGST, total, paid, balance, amount in words, note and signature were present in the rendered invoice.
- CSS computed-style check: invoice heading text rendered dark on white paper (`rgb(23, 23, 23)`), independent of app theme.
- GST split rounding checked so rounded CGST and SGST values add back to the line-tax amount.

## Not claimed
- No physical printer hardware test was performed.
- Browser Save as PDF was not verified on the user's PC/printer driver. Confirm paper size and scaling in the print dialog.
- This invoice-only update does not alter the database schema or perform a database migration.
