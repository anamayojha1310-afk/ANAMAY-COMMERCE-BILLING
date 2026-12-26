"""Isolated smoke test for ANAMAY COMMERCE Business OS 2.0."""
import os, sys, tempfile
from pathlib import Path
APP_DIR = Path(__file__).resolve().parent
with tempfile.TemporaryDirectory() as td:
    os.chdir(td)
    sys.path.insert(0, str(APP_DIR))
    import billing_app as app
    app.LOCAL.path = str(Path(td) / "smoke.db")
    app.init()
    with app.db() as c:
        c.execute("insert into items(name,price,cost,stock,hsn,gst,barcode) values(?,?,?,?,?,?,?)",
                  ("Smoke Shirt", 350, 200, 0, "6105", 5, "SMOKE001"))
        result = app.purchase(c, {"supplier_name":"Smoke Supplier","invoice_no":"S-001",
            "rows":[{"name":"Smoke Shirt","qty":10,"cost":200,"price":350,"gst":5,"hsn":"6105"}]})
        assert result["total"] == 2100
        app.save_bill(c, {"customer":"Smoke Customer","phone":"9999999999","discount":0,"dk":"%",
            "paid":"","mode":"Cash","igst":False,"lines":[{"id":1,"qty":2,"rate":350}], "by":"Smoke Test"})
        assert c.execute("select stock from items where id=1").fetchone()[0] == 8
        assert c.execute("select count(*) from purchases").fetchone()[0] == 1
        assert c.execute("select count(*) from stock_moves").fetchone()[0] == 2
        assert c.execute("select count(*) from customers").fetchone()[0] == 1
        rec = app.save_os_record(c, {"kind":"task","title":"Check stock","payload":{"due":"2026-12-27"},"status":"Open"})
        assert rec["id"] > 0
        assert c.execute("select count(*) from os_records where kind='task'").fetchone()[0] == 1
        app.adjust_stock(c, {"id":1,"qty":3,"note":"Smoke adjustment"})
        assert c.execute("select stock from items where id=1").fetchone()[0] == 11
print("PASS: purchase, stock update, sales deduction, customer capture, ledger, adjustment, and advanced records")
