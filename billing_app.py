"""Anamay Commerce Billing: items, stock, GST bill, credit. Data: billing.db
Run: py billing_app.py
"""
import base64, threading, sys, hashlib, hmac, secrets, gzip, json, os, sqlite3, time, webbrowser, ipaddress
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

def num(x):
    v = float(x)
    if not -1e9 <= v <= 1e9:   # nan aur inf bhi yahin ruk jate hain
        raise ValueError("Invalid number")
    return v

def today():   # hamesha India ki date, server kahin bhi ho
    return datetime.now(timezone(timedelta(hours=5, minutes=30))).date()

LOCAL = threading.local()   # each request works on its own shop's file

def db():
    c = sqlite3.connect(getattr(LOCAL, "path", "billing.db"))
    c.row_factory = sqlite3.Row
    return c

def init():
    with db() as c:
        c.executescript("""
    create table if not exists items(id integer primary key, name text unique, price real, cost real, stock real);
    create table if not exists bills(id integer primary key, day text, customer text, phone text,
            lines text, gst real, total real, paid real, profit real);
    create table if not exists shop(id integer primary key, info text);
    create table if not exists recovery(uid text primary key, salt text, hash text);
        """)
        c.execute("create table if not exists expenses(id integer primary key, day text, what text, amount real)")
        c.execute("create table if not exists users(uid text primary key, name text, contact text, role text, salt text, hash text)")
        # Business OS 2.0: additive tables; existing billing data is retained.
        c.executescript("""
        create table if not exists suppliers(id integer primary key, name text not null, contact text default '', phone text default '', gstin text default '', address text default '', opening_balance real default 0, created_at text default current_timestamp);
        create table if not exists customers(id integer primary key, name text not null, phone text default '', email text default '', address text default '', created_at text default current_timestamp, unique(phone));
        create table if not exists purchases(id integer primary key, day text not null, supplier_id integer, supplier_name text default '', invoice_no text default '', taxable real default 0, gst real default 0, total real default 0, paid real default 0, notes text default '', created_at text default current_timestamp);
        create table if not exists purchase_lines(id integer primary key, purchase_id integer not null, item_id integer, name text not null, hsn text default '', qty real not null, cost real not null, gst real default 0, taxable real default 0, tax real default 0, total real default 0);
        create table if not exists stock_moves(id integer primary key, day text not null, item_id integer, item_name text not null, movement text not null, qty real not null, reference text default '', note text default '', created_at text default current_timestamp);
        create table if not exists audit_logs(id integer primary key, day text not null, user text default '', action text not null, detail text default '', created_at text default current_timestamp);
        create table if not exists os_records(
            id integer primary key, kind text not null, title text not null, day text not null,
            status text default 'Open', payload text not null default '{}',
            created_at text default current_timestamp, updated_at text default current_timestamp
        );
        create index if not exists idx_os_records_kind_day on os_records(kind, day desc);
        create index if not exists idx_bills_day on bills(day);
        create index if not exists idx_purchases_day on purchases(day);
        create index if not exists idx_stock_moves_item on stock_moves(item_id, id desc);
        """)
        c.execute("create table if not exists login_events(id integer primary key, day text not null, uid text default '', event text not null, ip text default '', created_at text default current_timestamp)")
        for t, col in (("bills","staff text default ''"), ("items","barcode text default ''"), ("bills","mode text default 'Cash'"),
                       ("bills","discount real default 0"), ("bills","time text default ''"), ("items","hsn text default ''"), ("items","gst real default 0"),
                       ("bills","cancelled int default 0"), ("bills","tax text default ''"), ("items","active integer not null default 1"),
                       ("users","active integer not null default 1")):
            if col.split()[0] not in [r["name"] for r in c.execute(f"pragma table_info({t})")]:
                c.execute(f"alter table {t} add column {col}")

    with db() as c:   # purane items ko bhi barcode do
        c.execute("update items set barcode=printf('AC%05d', id) where coalesce(barcode,'')=''")

init()

def save_item(c, d):
    if not d["name"].strip() or min(num(d["price"]), num(d["cost"])) < 0:
        raise ValueError("Enter a name and a valid price")
    if d.get("id"):   # item ka naam badalna
        if c.execute("select 1 from items where name=? and id<>?", (d["name"].strip(), d["id"])).fetchone():
            raise ValueError("An item with this name already exists")
        c.execute("update items set name=? where id=?", (d["name"].strip(), d["id"]))
    c.execute("""insert into items(name,price,cost,stock) values(?,?,?,?)
        on conflict(name) do update set price=excluded.price, cost=excluded.cost, stock=excluded.stock, active=1""",
        (d["name"].strip(), num(d["price"]), num(d["cost"]), num(d["stock"])))
    if not 0 <= num(d["gst"]) <= 40:
        raise ValueError("Invalid GST %")
    c.execute("update items set hsn=?, gst=? where name=?",
              (d["hsn"].strip(), num(d["gst"]), d["name"].strip()))
    row = c.execute("select id from items where name=?", (d["name"].strip(),)).fetchone()
    code = d["barcode"].strip() or f"AC{row['id']:05d}"
    if c.execute("select 1 from items where barcode=? and id<>?", (code, row["id"])).fetchone():
        raise ValueError("This barcode belongs to another item")
    c.execute("update items set barcode=? where id=?", (code, row["id"]))

def save_bill(c, d):
    lines, sub, cost, tax = [], 0, 0, 0
    off = lambda base, v, kind: base * v / 100 if kind == "%" else v
    before = 0
    for l in d["lines"]:
        gross, v = num(l["qty"]) * num(l["rate"]), num(l.get("disc") or 0)
        if not 0 <= off(gross, v, l.get("dk", "%")) <= gross + 1e-6:
            raise ValueError("Invalid item discount")
        l["net"] = gross - off(gross, v, l.get("dk", "%"))
        before += l["net"]
    amount = off(before, num(d["discount"]), d.get("dk", "%"))
    if not 0 <= amount <= before + 1e-6:
        raise ValueError("Invalid total discount")
    disc = amount / before * 100 if before else 0
    for l in d["lines"]:
        item = c.execute("select * from items where id=?", (l["id"],)).fetchone()
        qty, rate = num(l["qty"]), num(l["rate"])
        if not item or qty <= 0 or rate < 0:
            raise ValueError("Invalid item, quantity or rate")
        rate = l["net"] / qty * (1 - disc / 100)
        if c.execute("update items set stock=stock-? where id=? and stock>=?",
                     (qty, item["id"], qty)).rowcount == 0:
            raise ValueError(f"{item['name']} does not have enough stock")
        c.execute("insert into stock_moves(day,item_id,item_name,movement,qty,reference,note) values(?,?,?,?,?,?,?)",
                  (today().isoformat(), item["id"], item["name"], "SALE", -qty, "BILL", "Stock deducted on sale"))
        lines.append(dict(id=item["id"], name=item["name"], hsn=item["hsn"], gst=item["gst"],
                          qty=qty, rate=rate))
        sub += qty * rate
        tax += qty * rate * item["gst"] / 100
        cost += qty * item["cost"]
    if not lines:
        raise ValueError("The bill is empty")
    total = round(sub + tax, 2)
    paid = total if d["paid"] == "" else num(d["paid"])
    if not 0 <= paid <= total:
        raise ValueError("Paid amount must be between 0 and the total")
    if paid < total and not d["customer"].strip():
        raise ValueError("Customer name is required for unpaid amounts")
    c.execute("insert into bills(day,customer,phone,lines,gst,total,paid,profit,tax) values(?,?,?,?,0,?,?,?,?)",
              (today().isoformat(), d["customer"].strip(), d["phone"].strip(),
               json.dumps(lines), total, paid, round(sub - cost, 2), "IGST" if d["igst"] else "CGST"))
    c.execute("update bills set mode=?, discount=? where id=last_insert_rowid()", (d["mode"], round(disc, 2)))
    ist = datetime.now(timezone(timedelta(hours=5, minutes=30)))
    c.execute("update bills set time=?, day=? where id=last_insert_rowid()",
              (ist.strftime("%I:%M %p"), ist.date().isoformat()))
    c.execute("update bills set staff=? where id=last_insert_rowid()", (d.get("by", ""),))
    if d["customer"].strip():
        phone = d["phone"].strip()
        if phone:
            c.execute("insert into customers(name,phone) values(?,?) on conflict(phone) do update set name=excluded.name",
                      (d["customer"].strip(), phone))
        elif not c.execute("select 1 from customers where name=? limit 1", (d["customer"].strip(),)).fetchone():
            c.execute("insert into customers(name) values(?)", (d["customer"].strip(),))
    log_action(c, "Bill created", f"Bill total ₹{total:.2f}", d.get("by", ""))

def cancel(c, d):
    b = c.execute("select * from bills where id=? and cancelled=0", (d["id"],)).fetchone()
    if not b:
        raise ValueError("Bill not found or already cancelled")
    for l in json.loads(b["lines"]):
        if "id" in l:
            c.execute("update items set stock=stock+? where id=?", (l["qty"], l["id"]))
            c.execute("insert into stock_moves(day,item_id,item_name,movement,qty,reference,note) values(?,?,?,?,?,?,?)",
                      (today().isoformat(), l["id"], l.get("name", "Item"), "SALE_REVERSAL", l["qty"], f"BILL-{b['id']}", "Cancelled bill"))
    c.execute("update bills set cancelled=1 where id=?", (b["id"],))

def save_shop(c, d):
    old = c.execute("select info from shop").fetchone()
    info = {**json.loads(old["info"] if old else "{}"), **d}
    logo = info.get("logo", "")
    if logo and (not logo.startswith("data:image/") or len(logo) > 300000):
        raise ValueError("Logo must be a small image")
    c.execute("insert or replace into shop values(1,?)", (json.dumps(info),))

def add_expense(c, d):
    if not d["what"].strip() or num(d["amount"]) <= 0:
        raise ValueError("Enter a valid expense and amount")
    c.execute("insert into expenses values(null,?,?,?)",
              (today().isoformat(), d["what"].strip(), num(d["amount"])))

def log_action(c, action, detail="", user="Owner"):
    c.execute("insert into audit_logs(day,user,action,detail) values(?,?,?,?)",
              (today().isoformat(), str(user)[:120], str(action)[:80], str(detail)[:500]))

def save_supplier(c, d):
    name = str(d.get("name", "")).strip()
    if not name:
        raise ValueError("Supplier name is required")
    vals = (name, str(d.get("contact", "")).strip(), str(d.get("phone", "")).strip(),
            str(d.get("gstin", "")).strip(), str(d.get("address", "")).strip(), num(d.get("opening_balance") or 0))
    if d.get("id"):
        c.execute("update suppliers set name=?,contact=?,phone=?,gstin=?,address=?,opening_balance=? where id=?", vals + (int(d["id"]),))
    else:
        c.execute("insert into suppliers(name,contact,phone,gstin,address,opening_balance) values(?,?,?,?,?,?)", vals)
    log_action(c, "Supplier saved", name)

def save_os_record(c, d):
    allowed = {
        "reorder", "return", "warranty", "batch", "task", "quotation", "bundle",
        "price_audit", "credit_limit", "day_close", "promo", "supplier_followup", "service_request"
    }
    kind = str(d.get("kind", "")).strip()
    title = str(d.get("title", "")).strip()
    status = str(d.get("status", "Open")).strip()[:40] or "Open"
    day = str(d.get("day", today().isoformat())).strip() or today().isoformat()
    payload = d.get("payload", {})
    if kind not in allowed:
        raise ValueError("Unknown advanced record type")
    if not title or len(title) > 180:
        raise ValueError("Enter a title (maximum 180 characters)")
    if not isinstance(payload, (dict, list)) or len(json.dumps(payload, ensure_ascii=False)) > 30000:
        raise ValueError("Invalid or oversized record details")
    if d.get("delete") and d.get("id"):
        row = c.execute("select id from os_records where id=?", (int(d["id"]),)).fetchone()
        if not row:
            raise ValueError("Record not found")
        c.execute("delete from os_records where id=?", (int(d["id"]),))
        log_action(c, "Advanced record deleted", f"{kind}: {title}")
        return {"deleted": int(d["id"])}
    encoded = json.dumps(payload, ensure_ascii=False)
    if d.get("id"):
        rid = int(d["id"])
        cur = c.execute("update os_records set kind=?,title=?,day=?,status=?,payload=?,updated_at=current_timestamp where id=?",
                        (kind, title, day, status, encoded, rid))
        if not cur.rowcount:
            raise ValueError("Record not found")
    else:
        cur = c.execute("insert into os_records(kind,title,day,status,payload) values(?,?,?,?,?)",
                        (kind, title, day, status, encoded))
        rid = cur.lastrowid
    log_action(c, "Advanced record saved", f"{kind}: {title} ({status})")
    return {"id": rid, "kind": kind, "title": title, "status": status}

def adjust_stock(c, d):
    item = c.execute("select * from items where id=?", (int(d["id"]),)).fetchone()
    qty = num(d.get("qty"))
    if not item or qty == 0:
        raise ValueError("Choose an item and a non-zero adjustment")
    new_stock = item["stock"] + qty
    if new_stock < 0:
        raise ValueError("Stock cannot become negative")
    c.execute("update items set stock=? where id=?", (new_stock, item["id"]))
    c.execute("insert into stock_moves(day,item_id,item_name,movement,qty,reference,note) values(?,?,?,?,?,?,?)",
              (today().isoformat(), item["id"], item["name"], "ADJUSTMENT", qty, "MANUAL", str(d.get("note", ""))[:300]))
    log_action(c, "Stock adjusted", f"{item['name']}: {qty:+g}")

def save_customer(c, d):
    name = str(d.get("name", "")).strip(); phone = str(d.get("phone", "")).strip()
    if not name:
        raise ValueError("Customer name is required")
    if phone:
        c.execute("insert into customers(name,phone,email,address) values(?,?,?,?) on conflict(phone) do update set name=excluded.name,email=excluded.email,address=excluded.address",
                  (name, phone, str(d.get("email", "")).strip(), str(d.get("address", "")).strip()))
    else:
        c.execute("insert into customers(name,email,address) values(?,?,?)", (name, str(d.get("email", "")).strip(), str(d.get("address", "")).strip()))
    log_action(c, "Customer saved", name)

def backup():
    os.makedirs("backup", exist_ok=True)
    src, dst = db(), sqlite3.connect(f"backup/{os.path.basename(LOCAL.path if hasattr(LOCAL, "path") else "billing.db")[:-3]}-{today()}.db")
    src.backup(dst)
    src.close(); dst.close()

def receive(c, d):
    amt = num(d["amount"])
    if amt <= 0 or c.execute("update bills set paid=paid+? where cancelled=0 and id=? and paid+?<=total+0.001",
                             (amt, d["id"], amt)).rowcount == 0:
        raise ValueError("Amount is invalid or more than the balance")

PAGE = r"""<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Anamay Commerce</title>
<script src="https://cdn.jsdelivr.net/npm/jsbarcode@3.11.6/dist/JsBarcode.all.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/qrcodejs/1.0.0/qrcode.min.js"></script>
<script src="https://cdnjs.cloudflare.com/ajax/libs/html5-qrcode/2.3.8/html5-qrcode.min.js"></script>
<style>
:root{--ink:#17214d;--gold:#f2a900;--bg:#eef1f8;--line:#d5dbea;--due:#b3261e}
*{box-sizing:border-box}body{margin:0;display:flex;min-height:100vh;background:var(--bg);color:var(--ink);font:15px Mukta,'Segoe UI',sans-serif}
nav{background:var(--ink);width:170px;padding:14px 8px;flex:none}nav h1{color:var(--gold);font-size:19px;margin:0 8px 14px}
nav button{display:block;width:100%;text-align:left;background:none;border:0;color:#fff}nav button.on{background:var(--gold);color:var(--ink);font-weight:700}
main{flex:1;padding:18px;min-width:0;overflow-x:auto}
button,input,select{font:inherit;padding:8px 12px;margin:3px;border:1px solid var(--line);border-radius:6px;background:#fff;color:var(--ink)}
button{cursor:pointer}.go{background:var(--ink);color:#fff}#scan{width:100%;font-size:20px;border:3px solid var(--gold)}
table{width:100%;border-collapse:collapse;background:#fff;margin:10px 0}th{background:var(--ink);color:#fff}td,th{padding:8px;text-align:left;border-bottom:1px solid var(--line)}
.cards{display:flex;flex-wrap:wrap;gap:12px}.cards div{background:#fff;border-left:5px solid var(--gold);padding:12px 18px;min-width:160px}.cards b{display:block;font-size:26px}
.total{font-size:32px;font-weight:700}.due{color:var(--due)}#inv{background:#fff;padding:20px;max-width:720px}#inv.thermal{width:80mm;padding:2mm;font-size:11px}
.labels{display:flex;flex-wrap:wrap;gap:6px}.labels div{background:#fff;text-align:center;padding:4px;width:52mm;font-size:12px;break-inside:avoid}.labels svg{max-width:100%}
@media(max-width:700px){body{display:block}nav{width:auto;display:flex;overflow-x:auto}nav h1{display:none}}
@media print{nav,.noprint{display:none}body{display:block;background:#fff}main{padding:0}}

body.night{--bg:#0f1220;--ink:#e8ebff;--line:#333a5c}.night nav{background:#080a14}
.night button,.night input,.night select,.night table,.night .cards div,.night .labels div,.night #inv{background:#1a1f36;color:var(--ink)}
.night th,.night .go{background:var(--gold);color:#111}.night nav button{background:none;color:#fff}.night nav button.on{background:var(--gold);color:#111}
@media print{body.night,.night #inv,.night table,.night .labels div{background:#fff;color:#000}}
@keyframes up{from{opacity:0;transform:translateY(10px)}}.anim>*{animation:up .25s ease-out}.cards div{transition:transform .15s}.cards div:hover{transform:translateY(-4px)}
button{transition:transform .1s,filter .15s}button:hover{filter:brightness(1.12)}button:active{transform:scale(.95)}
@media(prefers-reduced-motion:reduce){*{animation:none!important;transition:none!important}}
nav small{display:block;color:#aab;padding:10px 8px;font-size:11px}

nav{background:linear-gradient(170deg,#17214d,#3b2a78 60%,#17214d);background-size:100% 300%;animation:flow 12s ease infinite}
@keyframes flow{50%{background-position:0 100%}}
nav button{transition:transform .2s,background .2s}nav button:hover{transform:translateX(6px);background:#ffffff22}
table{border-radius:10px;overflow:hidden;box-shadow:0 4px 14px #17214d1a}tbody tr{transition:background .2s}tr:hover td{background:#f2a90022}
.go{background:linear-gradient(90deg,#17214d,#4b36a8);box-shadow:0 4px 12px #4b36a855}button:hover{transform:translateY(-2px)}
input:focus,select:focus{outline:none;box-shadow:0 0 0 4px #f2a90055;transition:box-shadow .2s}
.total{animation:pop .3s}@keyframes pop{50%{transform:scale(1.04)}}
.hit td{animation:hit 1s}@keyframes hit{from{background:#f2a900}}
.toast{position:fixed;top:16px;right:16px;background:#17663a;color:#fff;padding:12px 18px;border-radius:8px;z-index:9;animation:up .25s}
.cambox{position:fixed;right:12px;bottom:12px;width:min(340px,90vw);background:#000;padding:8px;border:3px solid var(--gold);border-radius:12px;z-index:8;animation:up .3s}
@media print{.toast,.cambox{display:none}}

body::before,body::after{content:"";position:fixed;width:45vmax;height:45vmax;border-radius:50%;filter:blur(80px);opacity:.22;z-index:-1;animation:drift 16s ease-in-out infinite alternate}
body::before{background:#7c5cff;top:-12vmax;right:-8vmax}body::after{background:#f2a900;bottom:-15vmax;left:5vmax;animation-delay:-8s}
@keyframes drift{to{transform:translate(-12vmax,10vmax) scale(1.3)}}
button{position:relative;overflow:hidden;border-radius:10px}input,select{border-radius:10px}
.rip{position:absolute;width:12px;height:12px;margin:-6px;border-radius:50%;background:#f2a900;pointer-events:none;animation:rip .6s ease-out forwards}
@keyframes rip{to{transform:scale(20);opacity:0}}
.anim>table,.anim>.cards>div{animation:fly .5s cubic-bezier(.2,1.4,.4,1) both}.cards div:nth-child(2n){animation-delay:.08s}.cards div:nth-child(3n){animation-delay:.16s}
@keyframes fly{from{opacity:0;transform:perspective(600px) rotateX(-25deg) translateY(30px)}}
.cards div{border-radius:16px;box-shadow:0 8px 24px #17214d22}
.go::after{content:"";position:absolute;top:0;left:-60%;width:40%;height:100%;background:linear-gradient(90deg,transparent,#fff6,transparent);animation:shine 3s infinite}
@keyframes shine{60%,100%{left:130%}}
nav h1{animation:glow 2.5s ease-in-out infinite alternate}@keyframes glow{to{text-shadow:0 0 16px var(--gold)}}
.bit{position:fixed;top:-12px;width:9px;height:14px;z-index:20;pointer-events:none;animation:fall 1.8s ease-in forwards}
@keyframes fall{to{transform:translateY(105vh) rotate(720deg)}}
@media print{body::before,body::after,.bit,.rip{display:none}}
@media(prefers-reduced-motion:reduce){body::before,body::after,*::after{animation:none!important}.bit,.rip{display:none}}

body{background:linear-gradient(125deg,#eef1ff,#fff6e5,#f3ecff,#e9fbff);background-size:400% 400%;animation:sky 18s ease infinite}body.night{background:linear-gradient(125deg,#0b0e1d,#1a1440,#0d1b33,#0b0e1d);background-size:400% 400%}
@keyframes sky{50%{background-position:100% 100%}}
nav{position:sticky;top:0;height:100vh;overflow-y:auto;box-shadow:6px 0 30px #17214d33}nav button::before{content:attr(data-i);display:inline-block;width:26px;transition:transform .3s}nav button:hover::before{transform:scale(1.4) rotate(-12deg)}
nav button.on,nav button.on:hover{background:var(--gold);color:#17214d}
h2,h3,.total{background:linear-gradient(90deg,#4b36a8,#e0479e,#f2a900,#4b36a8);background-size:300%;-webkit-background-clip:text;background-clip:text;color:transparent;animation:flow 6s linear infinite}
table,.cards div,#inv{backdrop-filter:blur(10px)}#tiles{display:grid;grid-template-columns:repeat(auto-fill,minmax(135px,1fr));gap:10px;margin:10px 0;max-height:300px;overflow:auto;padding:4px}
.tile{display:flex;flex-direction:column;align-items:flex-start;text-align:left;margin:0;border:0;box-shadow:0 4px 14px #17214d22;border-bottom:4px solid var(--gold);}.anim .tile{animation:pop3 .35s cubic-bezier(.2,1.5,.4,1) both}
.tile span{font-size:20px;font-weight:700}.tile:hover{transform:translateY(-6px) scale(1.04);box-shadow:0 14px 28px #4b36a844}.tile.out{opacity:.45}
.tile:nth-child(3n){animation-delay:.05s}.tile:nth-child(3n+1){animation-delay:.1s}@keyframes pop3{from{opacity:0;transform:scale(.6)}}
.still *,.still::before,.still::after,.still{animation:none!important;transition:none!important}
@media(max-width:700px){nav{height:auto;z-index:5}}
@media print{body,body.night{background:#fff;animation:none}nav{position:static}#tiles{display:none}h2,h3{color:#000;background:none}}

.hero{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;padding:18px 22px;margin-bottom:12px;border-radius:18px;color:#fff;background:linear-gradient(110deg,#17214d,#5b36b8,#d6458f,#17214d);background-size:300%;animation:flow 9s ease infinite;box-shadow:0 10px 30px #4b36a855}
.hero b{display:block;font-size:22px}.hero small{opacity:.85}
@media print{.hero{display:none}}

th{white-space:nowrap}td{vertical-align:top}
#inv,body.night #inv,body.night #inv table{background:#fff;color:#111}#inv{border-radius:14px;box-shadow:0 12px 40px #0004;--line:#ddd}
#inv h2,#inv h3{color:#111;background:none;animation:none}#inv table{box-shadow:none;border-radius:0;table-layout:auto}#inv th,body.night #inv th{background:#f2a900;color:#111}
#inv #inv,#inv th,#inv td{overflow-wrap:normal!important;word-break:keep-all}#inv th:not(:first-child),#inv td:not(:first-child){white-space:nowrap;text-align:right;width:1%}
#inv td:first-child{overflow-wrap:break-word!important;word-break:normal}#inv .sub{display:none;opacity:.7}#inv.narrow .opt{display:none}#inv.narrow .sub{display:block}#inv.narrow th,#inv.narrow td{padding:3px 2px}
.psize{margin:6px 0}.chart{display:flex;gap:6px;height:170px;align-items:stretch;padding:10px;border-radius:14px;background:#4b36a814}.chart div{flex:1;display:flex;flex-direction:column;justify-content:flex-end;text-align:center}
.chart i{display:block;min-height:3px;border-radius:6px 6px 0 0;background:linear-gradient(#e0479e,#4b36a8);animation:grow .7s ease-out}@keyframes grow{from{height:0}}
h2{font-size:28px;margin:6px 0 14px}input,select{min-height:42px}input:hover,select:hover{border-color:var(--gold)}main{max-width:1250px}
@media print{#inv,body.night #inv{box-shadow:none;border-radius:0}.psize,.chart{display:none}}

:root{--ink:#10172d;--gold:#d9a441;--bg:#f3f5fb;--line:#dce2ef;--violet:#6557c8;--panel:#ffffff}
body{background:radial-gradient(ellipse at 85% 0%,#e9e5ff 0,transparent 34%),linear-gradient(135deg,#f5f6fb,#eef1f8);font-family:Inter,Segoe UI,sans-serif}
nav{width:218px;padding:22px 12px;background:linear-gradient(180deg,#10172d,#211b49 70%,#10172d);box-shadow:12px 0 35px #10172d18}
nav h1{font-size:18px;letter-spacing:.5px;color:#f0c56d;padding:8px 10px 18px;border-bottom:1px solid #ffffff20}
nav button{border-radius:10px;padding:11px 13px;margin:3px 0;font-size:13px;color:#d8def1}
nav button.on{background:linear-gradient(100deg,#d9a441,#f1d18a);color:#171b2e;box-shadow:0 8px 18px #d9a44133}
main{max-width:none;padding:26px 30px}
.hero{background:linear-gradient(110deg,#111a35,#30265f 65%,#6a56bb);border:1px solid #ffffff25;box-shadow:0 14px 34px #1a1b4430}
.cards div,.panel20{background:#fff;border:1px solid #e7eaf2;border-left:4px solid #d9a441;border-radius:16px;box-shadow:0 8px 24px #17214d0b}
.cards b{font-size:24px;color:#171d35}.grid20{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:8px;margin:10px 0}.grid20 input,.grid20 select{width:calc(100% - 6px)}
.panel20{padding:18px;margin:12px 0 24px}.panel20 h3{margin-top:0}
button,input,select{border-radius:10px}input,select{border-color:#dce2ef;background:#fff}button.go{background:linear-gradient(110deg,#171f3b,#5547a4);color:white}
table{border-radius:12px;overflow:hidden}th{background:#171f3b;color:#f6f7fc;font-weight:600}td,th{padding:10px 12px}
@media(max-width:700px){nav{width:auto;padding:8px;position:sticky;top:0;height:auto;display:flex;flex-wrap:nowrap}nav h1{display:none}nav button{white-space:nowrap;width:auto;flex:none}main{padding:14px}}

/* BUSINESS OS 2.0 — NEON MOTION SKIN */
:root{
 --ink:#17152f;--gold:#ffbd4a;--bg:#f4f2ff;--line:#e3def4;--due:#ff5470;
 --violet:#7657ff;--pink:#f15bb5;--cyan:#46d9ff;
}
body{font-family:Inter,ui-sans-serif,system-ui,"Segoe UI",sans-serif;letter-spacing:.08px}
body:after,body:before{opacity:.28;filter:blur(95px);mix-blend-mode:screen}
nav{
 background:linear-gradient(155deg,#100e25 0%,#21164a 48%,#3a1d66 100%);
 border-right:1px solid #ffffff18;box-shadow:12px 0 50px #25145a30;
}
nav h1{font-size:20px;letter-spacing:.5px;text-shadow:0 0 18px #ffbd4a66}
nav small{color:#bdb4e9;letter-spacing:1.5px;text-transform:uppercase}
nav button{margin:4px 0;padding:12px 13px;border:1px solid transparent;border-radius:13px;color:#eeeaff}
nav button.on{background:linear-gradient(100deg,#ffbd4a,#ff8e72);color:#1a1238;box-shadow:0 8px 25px #ffad4a55;border-color:#fff6}
nav button:hover{background:#ffffff16;box-shadow:0 8px 25px #08051c55}
main{padding:clamp(16px,2.4vw,34px);animation:mainEnter .7s cubic-bezier(.2,.8,.2,1)}
@keyframes mainEnter{from{opacity:0;transform:translateY(18px) scale(.99)}to{opacity:1;transform:none}}
.cards{gap:16px}
.cards>div{
 position:relative;overflow:hidden;isolation:isolate;
 border:1px solid #ffffffb8;border-left:4px solid var(--violet);
 background:linear-gradient(145deg,#ffffffed,#f7f2ffed);
 box-shadow:0 12px 32px #33205c16, inset 0 1px #fff;
 backdrop-filter:blur(16px);transition:transform .35s cubic-bezier(.2,1.5,.4,1),box-shadow .35s;
}
.cards>div:before{content:"";position:absolute;width:130px;height:130px;right:-55px;top:-65px;border-radius:50%;background:radial-gradient(circle,#a78bfa55,transparent 70%);z-index:-1;transition:transform .5s}
.cards>div:hover{transform:translateY(-8px) rotateX(3deg) scale(1.025);box-shadow:0 22px 45px #39216e30}
.cards>div:hover:before{transform:scale(2.2)}
.cards b{font-variant-numeric:tabular-nums;letter-spacing:-1px}
button{border-radius:12px;transition:transform .22s cubic-bezier(.2,1.6,.4,1),box-shadow .25s,filter .25s}
button:hover{box-shadow:0 8px 22px #7657ff30;filter:saturate(1.25)}
button:active{transform:scale(.94)}
.go{background:linear-gradient(110deg,#21164a,#6746d9 55%,#a14bd6);box-shadow:0 8px 24px #6844c944}
input,select{border-radius:12px;border:1px solid #ded8f2;background:#ffffffdc;transition:border .2s,box-shadow .25s,transform .2s}
input:focus,select:focus{border-color:#8b69ff;box-shadow:0 0 0 4px #8b69ff24,0 8px 22px #7657ff18;transform:translateY(-1px)}
table{border-radius:16px;border:1px solid #e8e2f7;box-shadow:0 14px 34px #2b1c5412}
th{background:linear-gradient(100deg,#21164a,#51348f);letter-spacing:.4px}
tbody tr:nth-child(even) td{background:#f8f6ff}
tbody tr:hover td{background:#eee8ff}
#inv{border-radius:18px;box-shadow:0 18px 45px #25144a18}
.total{background:linear-gradient(100deg,#5d43d5,#d34da4);background-clip:text;-webkit-background-clip:text;color:transparent}
.toast{border:1px solid #ffffff66;box-shadow:0 16px 40px #130b3544;backdrop-filter:blur(16px)}
.cambox{box-shadow:0 16px 50px #0008}
@keyframes neonPulse{0%,100%{box-shadow:0 0 0 #8d63ff00}50%{box-shadow:0 0 24px #8d63ff2c}}
#scan{border:2px solid #8a69ff;background:linear-gradient(90deg,#fff,#f5f0ff);animation:neonPulse 2.8s infinite}
.labels div{border:1px dashed #b9a9e9;border-radius:10px}
@media(max-width:700px){
 nav{position:sticky;z-index:30;top:0;height:auto;padding:8px;background:linear-gradient(90deg,#100e25,#39216b)}
 nav button{white-space:nowrap;width:auto;display:inline-block;margin:2px 4px}
 main{padding:14px}
}
@media(prefers-reduced-motion:reduce){
 main{animation:none}.cards>div,.cards>div:before,button,input,select{transition:none}
}

/* AUTH EXPERIENCE — cinematic premium entrance */
body.auth-mode{display:block!important;min-height:100vh;overflow-x:hidden;background:#080816!important;color:#f7f4ff!important}
body.auth-mode::before,body.auth-mode::after{content:"";position:fixed;inset:auto;width:58vw;height:58vw;max-width:850px;max-height:850px;border-radius:50%;filter:blur(90px);opacity:.42;z-index:0;pointer-events:none;animation:authFloat 13s ease-in-out infinite alternate}
body.auth-mode::before{left:-15vw;top:-24vw;background:radial-gradient(circle,#813cff 0%,#4016a8 38%,transparent 70%)}
body.auth-mode::after{right:-18vw;bottom:-30vw;background:radial-gradient(circle,#ff3f9b 0%,#7228bd 38%,transparent 72%);animation-delay:-5s}
@keyframes authFloat{0%{transform:translate3d(-2vw,-1vh,0) scale(.9)}100%{transform:translate3d(4vw,5vh,0) scale(1.16)}}
body.auth-mode nav{display:none!important}
body.auth-mode main{position:relative;z-index:1;min-height:100vh;display:grid;place-items:center;padding:28px;overflow:visible}
body.auth-mode #v{width:min(1120px,100%);min-height:min(720px,calc(100vh - 56px));display:grid;grid-template-columns:1.04fr .96fr;overflow:hidden;border:1px solid #ffffff25;border-radius:32px;background:linear-gradient(135deg,#17132bdb,#0d1025e8 60%,#211032e8);box-shadow:0 35px 120px #0009,0 0 90px #7b36ff20;backdrop-filter:blur(24px);animation:authEnter .9s cubic-bezier(.16,1,.3,1) both}
@keyframes authEnter{from{opacity:0;transform:translateY(34px) scale(.965);filter:blur(12px)}to{opacity:1;transform:none;filter:none}}
.auth-visual{position:relative;isolation:isolate;overflow:hidden;padding:58px 48px;display:flex;flex-direction:column;justify-content:space-between;background:radial-gradient(ellipse at 20% 20%,#8b4dff77,transparent 52%),radial-gradient(ellipse at 85% 80%,#ff429955,transparent 48%),linear-gradient(145deg,#211545,#10162d 65%,#301342)}
.auth-visual:before,.auth-visual:after{content:"";position:absolute;z-index:-1;border:1px solid #ffffff20;border-radius:50%;width:440px;height:440px;right:-170px;top:15%;animation:orbit 24s linear infinite}
.auth-visual:after{width:560px;height:560px;right:-230px;top:4%;animation-duration:36s;animation-direction:reverse;border-style:dashed}
@keyframes orbit{to{transform:rotate(360deg)}}
.auth-brand{font-size:14px;letter-spacing:.22em;text-transform:uppercase;color:#d9caff;font-weight:800}
.auth-brand span{display:inline-grid;place-items:center;width:42px;height:42px;margin-right:12px;border-radius:14px;background:linear-gradient(135deg,#a56aff,#ff4b9d);box-shadow:0 0 32px #a56aff80;color:white;font-size:20px;letter-spacing:0}
.auth-headline{font-size:clamp(38px,5vw,65px);line-height:1.02;letter-spacing:-.055em;font-weight:900;margin:35px 0 18px;max-width:520px}
.auth-headline em{font-style:normal;background:linear-gradient(90deg,#c7a4ff,#ff83bc,#ffc477);background-size:200% auto;background-clip:text;-webkit-background-clip:text;color:transparent;animation:authShine 5s linear infinite}
@keyframes authShine{to{background-position:200% center}}
.auth-sub{max-width:390px;color:#c8c0df;font-size:16px;line-height:1.7}
.auth-orbit{position:absolute;width:240px;height:240px;border-radius:50%;right:10%;top:38%;background:radial-gradient(circle at 35% 30%,#ffffff80,#a66bff44 18%,#682cff12 55%,transparent 70%);filter:drop-shadow(0 0 55px #9c5cff88);animation:orbPulse 4s ease-in-out infinite}
@keyframes orbPulse{50%{transform:scale(1.18);filter:drop-shadow(0 0 85px #ff52b788)}}
.auth-foot{color:#a79cbd;font-size:12px;letter-spacing:.06em}
.auth-form{padding:52px clamp(25px,5vw,66px);display:flex;flex-direction:column;justify-content:center;min-width:0}
.auth-kicker{color:#bb9aff;text-transform:uppercase;letter-spacing:.18em;font-size:11px;font-weight:800}
.auth-form h2{font-size:35px;letter-spacing:-.04em;margin:10px 0 8px;color:#fff}
.auth-form .auth-desc{color:#aaa4c0;margin:0 0 25px;line-height:1.5}
.auth-form input{width:100%;padding:14px 15px;margin:7px 0;border-radius:13px;border:1px solid #ffffff20;background:#ffffff0b;color:#fff;outline:none;transition:.25s}
.auth-form input::placeholder{color:#8d87a3}
.auth-form input:focus{border-color:#b68cff;box-shadow:0 0 0 4px #9b5cff25,0 0 25px #9b5cff22;transform:translateY(-1px)}
.auth-form button{border-radius:13px;padding:14px 18px;font-weight:800;letter-spacing:.02em}
.auth-form .go,.auth-primary{width:100%;margin:18px 0 10px!important;border:0!important;color:white!important;background:linear-gradient(100deg,#7845ed,#bd48ca 55%,#f04e9d)!important;box-shadow:0 12px 35px #a13bdb45!important;position:relative;overflow:hidden}
.auth-form .go:before,.auth-primary:before{content:"";position:absolute;inset:0;transform:translateX(-120%);background:linear-gradient(100deg,transparent,#ffffff55,transparent);animation:authSweep 3.2s ease-in-out infinite}
@keyframes authSweep{55%,100%{transform:translateX(120%)}}
.auth-switch{background:transparent!important;border:1px solid #ffffff24!important;color:#ded4f5!important}
.auth-switch:hover{background:#ffffff12!important}
.auth-form label{display:block;color:#c9c1dd;font-size:12px;margin:8px 0 2px}
.auth-form #ok{width:100%}
.auth-form .auth-error{color:#ff9cb9}
.auth-form .auth-small{font-size:12px;color:#8f89a7;line-height:1.6}
.auth-progress{height:4px;border-radius:10px;background:#ffffff17;overflow:hidden;margin:18px 0 22px}
.auth-progress span{display:block;height:100%;width:50%;border-radius:10px;background:linear-gradient(90deg,#8b5cff,#ff59ad);box-shadow:0 0 18px #b75cff;transition:width .4s}
@media(max-width:800px){body.auth-mode main{padding:12px}body.auth-mode #v{grid-template-columns:1fr;min-height:0;border-radius:24px}.auth-visual{padding:25px 28px;min-height:230px}.auth-headline{font-size:38px;margin:25px 0 10px}.auth-sub{font-size:13px}.auth-orbit{width:150px;height:150px;right:8%;top:22%}.auth-foot{display:none}.auth-form{padding:30px 25px 36px}}
@media(prefers-reduced-motion:reduce){body.auth-mode *,body.auth-mode *:before,body.auth-mode *:after{animation:none!important;transition:none!important}}


.scan-review{padding:14px 16px;margin:16px 0;border:1px solid #b58aff55;border-radius:14px;background:#a879ff12}
.scan-review p{font-size:13px;line-height:1.55;color:var(--muted,#aaa)}
#pr details{padding:12px;border:1px solid #ffffff20;border-radius:12px}
#pr summary{cursor:pointer;font-weight:700}
#pr pre{font-size:12px;line-height:1.5;background:#080816;padding:12px;border-radius:10px}

/* ANAMAY COMMERCE BUSINESS OS 2.3 — ORANGE / GRAPHITE EDITION */
:root{--ink:#20201e!important;--gold:#ff8a1f!important;--bg:#f7f3ed!important;--line:#e9ddd0!important;--violet:#e36b12!important;--pink:#ff8a1f!important;--panel:#fffaf4!important;--due:#bd352b!important}
body{font-family:Inter,Segoe UI,system-ui,sans-serif!important;background:radial-gradient(ellipse at 85% 0%,#ffe6ca 0,transparent 35%),linear-gradient(135deg,#faf5ee,#f0ebe3)!important;color:#28231f!important;letter-spacing:0!important}
body::before{background:#ff9b35!important;opacity:.12!important}body::after{background:#c75a16!important;opacity:.10!important}
nav{width:256px!important;min-width:256px!important;padding:18px 12px 22px!important;background:linear-gradient(180deg,#191919 0%,#252321 58%,#171615 100%)!important;border-right:1px solid #ffffff12!important;box-shadow:14px 0 42px #24170c24!important;animation:none!important}
nav h1{font-size:19px!important;letter-spacing:.4px!important;color:#ffad55!important;text-shadow:0 0 22px #ff8a1f38!important;padding:10px 10px 18px!important;border-bottom:1px solid #ffffff1c!important;animation:none!important}
nav small{color:#b6aaa0!important;letter-spacing:.8px!important;text-transform:none!important;line-height:1.7!important}
nav .nav-group{margin:13px 0 0;border:1px solid #ffffff12;border-radius:15px;background:#ffffff08;overflow:hidden}
nav .nav-group summary{cursor:pointer;list-style:none;padding:12px 12px;color:#ffc17d;font-size:10px;font-weight:900;letter-spacing:1.5px;text-transform:uppercase}
nav .nav-group summary::-webkit-details-marker{display:none}
nav .nav-group summary:after{content:'⌄';float:right;color:#ff9a3d;font-size:15px}
nav .nav-group[open] summary{border-bottom:1px solid #ffffff12;background:#ff8a1f12}
nav .nav-group button{display:flex!important;align-items:center;width:calc(100% - 12px)!important;margin:4px 6px!important;padding:10px 11px!important;border:1px solid transparent!important;border-radius:10px!important;background:transparent!important;color:#f2ece6!important;text-align:left!important;font-size:12px!important;transition:background .2s,border .2s,transform .2s!important}
nav .nav-group button:before{width:26px!important;flex:none!important}
nav .nav-group button:hover{background:#ffffff12!important;transform:translateX(3px)!important;box-shadow:none!important}
nav .nav-group button.on{background:linear-gradient(100deg,#ff9a36,#ffd08c)!important;color:#21170e!important;font-weight:900!important;border-color:#fff4!important;box-shadow:0 8px 22px #ff8a1f24!important}
nav>.demo-nav-banner{margin:8px 6px;padding:10px;border:1px solid #ff9a3d55;border-radius:12px;background:#ff8a1f17;color:#ffc17d;font-size:11px;font-weight:900;line-height:1.5}
nav .nav-footer{padding:12px 8px 4px}
main{padding:clamp(16px,2.2vw,32px)!important;max-width:none!important;overflow-x:hidden!important}
h2,h3{background:none!important;color:#29231e!important;-webkit-text-fill-color:initial!important;animation:none!important;letter-spacing:-.025em!important}
h2{font-size:clamp(24px,3vw,34px)!important;font-weight:900!important}h3{font-size:18px!important;font-weight:850!important}
.hero{background:linear-gradient(112deg,#20201e 0%,#3b2b1d 58%,#d96b17 100%)!important;border:1px solid #ffffff20!important;box-shadow:0 18px 40px #54290f2a!important;border-radius:22px!important;padding:24px 26px!important}
.hero b{font-size:clamp(21px,2.4vw,28px)!important}.hero small{color:#f7e5d5!important}
.cards{gap:14px!important}.cards>div{background:linear-gradient(145deg,#fffdfa,#fff4e8)!important;border:1px solid #efdfce!important;border-left:4px solid #f28a2b!important;border-radius:18px!important;box-shadow:0 10px 28px #39210d12!important;color:#40352c!important}
.cards>div:before{background:radial-gradient(circle,#ffb15e35,transparent 70%)!important}.cards>div:hover{box-shadow:0 20px 36px #8b4c1e22!important}
.cards b{color:#27221d!important;font-size:25px!important}
button{border-radius:11px!important;font-weight:750!important}
button:hover{box-shadow:0 8px 22px #c96c2430!important}
.go,.auth-form .go{background:linear-gradient(105deg,#e76f15,#ff9d3d 58%,#ffc477)!important;color:#24170d!important;border:1px solid #ffcb8e!important;box-shadow:0 10px 25px #d36a1e35!important}
input,select,textarea{border:1px solid #e5d5c4!important;background:#fffdfa!important;color:#2b2520!important;border-radius:11px!important}
input:focus,select:focus,textarea:focus{border-color:#ef8b32!important;box-shadow:0 0 0 4px #f3943b26!important}
table{border:1px solid #eadbca!important;border-radius:15px!important;box-shadow:0 10px 26px #39210d10!important;background:#fffdfa!important}
th{background:linear-gradient(100deg,#302821,#75401d)!important;color:#fff8f1!important}
tbody tr:nth-child(even) td{background:#fff8f0!important}tbody tr:hover td{background:#ffecd8!important}
.total{background:none!important;color:#d96512!important;-webkit-text-fill-color:#d96512!important}
#scan{border:2px solid #ef8b32!important;background:#fffaf3!important;animation:none!important}
.tile{border:1px solid #f0ddca!important;border-bottom:4px solid #ef8b32!important;background:#fffdfa!important}
.tile span{color:#c95a0a!important}
.panel20,.auth-demo-callout,.feature-panel{background:linear-gradient(145deg,#fffdfa,#fff6ed)!important;border:1px solid #eedcc8!important;border-left:4px solid #f18a2d!important;border-radius:18px!important;box-shadow:0 12px 30px #47280f10!important;padding:18px!important;margin:12px 0 20px!important}
.grid20{gap:10px!important}
.toast{background:#2b2925!important;border:1px solid #ffaf64!important;color:#fff7ee!important}
.chart{background:#f7e8d8!important}.chart i{background:linear-gradient(#ffbd70,#db6817)!important}
#inv th{background:#ffe4c7!important;color:#271d13!important}
/* Authentication: the demo button is deliberately above the signup/login form, always in the first viewport. */
body.auth-mode{background:#141312!important;color:#fff!important}
body.auth-mode:before{background:radial-gradient(circle,#e47720 0%,#74380f 38%,transparent 72%)!important;opacity:.42!important}
body.auth-mode:after{background:radial-gradient(circle,#ffb65e 0%,#854314 36%,transparent 72%)!important;opacity:.32!important}
body.auth-mode #v{background:linear-gradient(135deg,#201d19ed,#171615f0 60%,#302015ed)!important;border:1px solid #ffffff20!important;box-shadow:0 35px 120px #000b,0 0 90px #f18a1f22!important}
.auth-visual{background:radial-gradient(ellipse at 20% 20%,#f18a1f55,transparent 52%),radial-gradient(ellipse at 85% 80%,#d55b1455,transparent 48%),linear-gradient(145deg,#302116,#171615 65%,#3a2415)!important}
.auth-brand{color:#ffd4a5!important}.auth-brand span{background:linear-gradient(135deg,#f48a2a,#ffc679)!important;color:#2b1808!important;box-shadow:0 0 32px #f18a1f66!important}
.auth-headline em{background:linear-gradient(90deg,#ffd49f,#ff9a3d,#ffe0b0)!important;background-clip:text!important;-webkit-background-clip:text!important}
.auth-orbit{background:radial-gradient(circle at 35% 30%,#ffffff80,#ffad4e4a 18%,#e36a1514 55%,transparent 70%)!important;filter:drop-shadow(0 0 55px #f08a2c55)!important}
.auth-kicker{color:#ffb66c!important}.auth-form{overflow-y:auto!important;max-height:calc(100vh - 56px)!important;padding-top:26px!important;padding-bottom:26px!important}
.auth-form input{border-color:#ffffff26!important;background:#ffffff0b!important;color:#fff!important}.auth-form input::placeholder{color:#b8a99a!important}
.auth-form input:focus{border-color:#ffad5e!important;box-shadow:0 0 0 4px #ff9b3d24!important}
.auth-form .go,.auth-primary{background:linear-gradient(100deg,#e9781d,#ff9d3f 60%,#ffc477)!important;color:#24170d!important;box-shadow:0 12px 35px #ec801f35!important}
.auth-switch{border:1px solid #ffffff2a!important;color:#f1e5d9!important}.auth-progress span{background:linear-gradient(90deg,#ed7e24,#ffc477)!important;box-shadow:0 0 18px #f18a2f!important}
.auth-form h2{color:#fff7ee!important;-webkit-text-fill-color:#fff7ee!important}.auth-form .auth-desc{color:#d1c0ae!important}.auth-form .auth-kicker{color:#ffb66c!important}.auth-demo-callout{margin:0 0 24px!important;padding:14px!important;border:1px solid #ffad5e66!important;border-radius:16px!important;background:linear-gradient(120deg,#ff922b24,#ffe0b00d)!important;box-shadow:0 12px 35px #e47c1f20!important;display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap}
.auth-demo-callout strong{display:block;color:#ffe0bc!important;font-size:15px!important}.auth-demo-callout small{display:block;color:#cdb9a5!important;font-size:11px!important;line-height:1.45!important;margin-top:3px}
.auth-demo-callout button{display:flex!important;align-items:center;justify-content:space-between;gap:16px;min-height:52px;padding:14px 18px!important;border:1px solid #ffd2a2!important;border-radius:13px!important;background:linear-gradient(105deg,#ec7418,#ff9d3d 62%,#ffc477)!important;color:#26170b!important;font-size:14px!important;font-weight:950!important;letter-spacing:.3px!important;box-shadow:0 12px 28px #ec801f4a!important;cursor:pointer!important}
.auth-demo-callout button span{font-size:20px}.auth-demo-callout button:hover{transform:translateY(-2px)!important;filter:brightness(1.06)!important}
.auth-pills{display:flex;flex-wrap:wrap;gap:8px;margin-top:22px}.auth-pills span{padding:7px 10px;border:1px solid #ffffff20;border-radius:100px;color:#edc9a7;font-size:9px;font-weight:900;letter-spacing:1px;background:#ffffff08}
/* Purchase Scan workspace */
.scan-layout{display:grid;grid-template-columns:minmax(280px,.78fr) minmax(420px,1.22fr);gap:16px;align-items:start}
.scan-drop{display:flex;min-height:165px;align-items:center;justify-content:center;text-align:center;padding:22px;border:2px dashed #ee984b;border-radius:18px;background:linear-gradient(135deg,#fff6eb,#fffdfa);cursor:pointer;font-weight:850;color:#8e4a14}
.scan-drop:hover{background:#ffeedb;border-color:#d86b17}.scan-preview{width:100%;max-height:340px;object-fit:contain;background:#2d2925;border-radius:14px;margin-top:12px}
.scan-meta{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}.scan-row{display:grid;grid-template-columns:minmax(150px,2fr) repeat(5,minmax(82px,.8fr)) 44px;gap:6px;align-items:center;padding:8px;margin:6px 0;border:1px solid #eadbc9;border-radius:12px;background:#fffdfa}
.scan-row input{width:100%;min-width:0;margin:0;padding:9px 8px;font-size:12px}.scan-row .scan-product{min-width:140px}.scan-row-head{display:grid;grid-template-columns:minmax(150px,2fr) repeat(5,minmax(82px,.8fr)) 44px;gap:6px;padding:8px 10px;color:#80502b;font-size:10px;font-weight:900;text-transform:uppercase}
.scan-flag{font-size:10px;font-weight:900;color:#a14c0b}.scan-good{color:#27764b}.scan-warn{padding:12px 14px;border:1px solid #f2c08e;border-radius:13px;background:#fff2e2;color:#7b4316;line-height:1.5}
.scan-summary{display:grid;grid-template-columns:repeat(auto-fit,minmax(145px,1fr));gap:9px;margin:12px 0}.scan-summary>div{padding:12px;border:1px solid #ebddce;border-radius:13px;background:#fffaf4}.scan-summary b{display:block;font-size:18px;color:#b95711}
/* Grouped feature cards */
.feature-section{margin:20px 0 24px}.feature-section>p{color:#8b7663;margin:4px 0 12px}.feature-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(205px,1fr));gap:12px}
.feature-card{min-height:126px;padding:16px;border:1px solid #ead9c7;border-radius:16px;background:linear-gradient(145deg,#fffdfa,#fff5e9);box-shadow:0 8px 22px #45260f10;text-align:left;color:#35291e;display:flex;flex-direction:column;align-items:flex-start;gap:7px}
.feature-card .ic{font-size:25px}.feature-card strong{font-size:14px}.feature-card small{font-size:11px;color:#8d7864;line-height:1.5}.feature-card:hover{border-color:#ec994d;transform:translateY(-3px)}
.alert-pill{display:inline-block;padding:5px 9px;border-radius:999px;background:#fff0df;color:#9b4f12;font-size:11px;font-weight:900}
.kpi-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin:14px 0 22px}.kpi-card{padding:16px;border-radius:16px;border:1px solid #e9d9c9;background:linear-gradient(145deg,#fffdfa,#fff2e5);box-shadow:0 9px 22px #3d200e0d}.kpi-card span{display:block;color:#8f7762;font-size:11px;font-weight:750}.kpi-card b{display:block;margin-top:7px;color:#27211c;font-size:23px;font-weight:950;font-variant-numeric:tabular-nums}
@media(max-width:900px){.scan-layout{grid-template-columns:1fr}.auth-form{max-height:none!important}}
@media(max-width:700px){body{display:block!important}nav{width:100%!important;min-width:0!important;height:auto!important;position:sticky!important;top:0!important;padding:9px!important;z-index:30!important}nav h1{font-size:16px!important;padding:4px 8px 10px!important}nav .nav-group{display:inline-block;vertical-align:top;min-width:170px;max-width:70vw;margin:4px!important}nav .nav-footer{display:block}main{padding:12px!important}.scan-row,.scan-row-head{grid-template-columns:1fr 1fr 1fr;}.scan-row .scan-product{grid-column:span 2}.scan-meta{grid-template-columns:1fr}.auth-form{max-height:none!important}}
@media print{nav,.noprint,.feature-card,.auth-demo-callout{display:none!important}body{background:#fff!important}}


/* FINAL 2.3.1 VISIBILITY + NIGHT-MODE CONTRAST FIX */
.feature-panel,.panel20,.feature-card,.kpi-card{color:#30261e!important;opacity:1!important;filter:none!important}
.feature-panel h3,.feature-panel b,.feature-panel strong,.kpi-card b{color:#30251b!important;-webkit-text-fill-color:#30251b!important}
.feature-panel p,.feature-panel small,.feature-panel label,.feature-panel .muted,.feature-section>p{color:#76614d!important;-webkit-text-fill-color:#76614d!important;opacity:1!important}
.feature-panel table,.feature-panel table td,.feature-panel table th{opacity:1!important}
.feature-panel td{color:#382d24!important}
.feature-panel button:not(.go){background:#fff0df!important;color:#784515!important;border:1px solid #ebc59f!important}
.feature-panel button.go{color:#25170c!important}
.feature-panel input,.feature-panel select,.feature-panel textarea{color:#30261e!important;background:#fffdfa!important}
.feature-panel .alert-pill{color:#8d4a0d!important;background:#ffe8cf!important}
.feature-panel .scan-warn{color:#7b4316!important}
.feature-panel pre{color:#fff2e4!important;background:#2a211a!important}
.feature-card strong{color:#30251b!important}.feature-card small{color:#76614d!important}
.kpi-card span{color:#806a54!important}.hero{color:#fff7ee!important}
/* Dark mode keeps cards readable instead of applying pale text to pale surfaces. */
body.night .feature-panel,body.night .panel20,body.night .feature-card,body.night .kpi-card{background:linear-gradient(145deg,#28231e,#211c18)!important;border-color:#5b4534!important;color:#fff0df!important}
body.night .feature-panel h3,body.night .feature-panel b,body.night .feature-panel strong,body.night .kpi-card b,body.night .feature-card strong{color:#fff0df!important;-webkit-text-fill-color:#fff0df!important}
body.night .feature-panel p,body.night .feature-panel small,body.night .feature-panel label,body.night .feature-panel .muted,body.night .feature-card small,body.night .kpi-card span{color:#d4bda7!important;-webkit-text-fill-color:#d4bda7!important}
body.night .feature-panel table,body.night .feature-panel td{background:#2d2721!important;color:#f7eadc!important}
body.night .feature-panel input,body.night .feature-panel select,body.night .feature-panel textarea{background:#1d1915!important;color:#fff0df!important;border-color:#71543b!important}
body.night .feature-panel button:not(.go){background:#4a3020!important;color:#ffe1c1!important;border-color:#8b5b32!important}
body.night .feature-panel .scan-summary>div{background:#30271f!important;color:#f5dfc9!important;border-color:#624a35!important}
body.night .feature-panel .scan-summary b{color:#ffb66b!important}
body.night .feature-panel .alert-pill{background:#51331e!important;color:#ffd6a5!important}
@media(max-width:700px){.feature-grid{grid-template-columns:1fr}.feature-panel{padding:14px!important}.scan-row{grid-template-columns:repeat(2,minmax(0,1fr))!important}.scan-row .scan-product{grid-column:span 2}}

/* ===== 2.3.1 NAVY + ORANGE PREMIUM THEME ===== */
:root{--ink:#eaf2ff!important;--gold:#ff922e!important;--bg:#07182d!important;--line:#274664!important;--violet:#ff922e!important;--pink:#ff922e!important;--panel:#0d2948!important;--due:#ff746d!important;--ac-navy:#07182d;--ac-blue:#0d2948;--ac-blue2:#12385f;--ac-orange:#ff922e;--ac-orange2:#ffb45d;--ac-text:#eaf2ff;--ac-muted:#a9bfd7}
html{color-scheme:dark}
body,body.night{background:radial-gradient(ellipse at 90% 0%,#163b60 0,transparent 35%),radial-gradient(ellipse at 10% 100%,#122b49 0,transparent 38%),linear-gradient(135deg,#061529,#0a2039 58%,#07182d)!important;color:var(--ac-text)!important;font-family:Inter,Segoe UI,system-ui,sans-serif!important}
body:before{background:#ff922e!important;opacity:.10!important}body:after{background:#1d5c91!important;opacity:.15!important}
nav{background:linear-gradient(180deg,#061326 0%,#0a2340 58%,#07182d 100%)!important;border-right:1px solid #254765!important;box-shadow:14px 0 42px #020b17aa!important}
nav h1{color:#ffb45d!important;text-shadow:0 0 22px #ff922e44!important;border-bottom-color:#ffffff20!important}
nav small{color:#9bb4cf!important}
nav .nav-group{background:#0c2948!important;border-color:#244766!important;box-shadow:inset 0 1px #ffffff08!important}
nav .nav-group summary{color:#ffb45d!important}
nav .nav-group summary:after{color:#ff922e!important}
nav .nav-group[open] summary{background:#ff922e15!important;border-bottom-color:#244766!important}
nav .nav-group button{color:#dce9f7!important}
nav .nav-group button:hover{background:#183b5d!important}
nav .nav-group button.on{background:linear-gradient(100deg,#f47c18,#ffb45d)!important;color:#15253a!important;border-color:#ffd19c!important;box-shadow:0 8px 24px #ff922e3b!important}
nav>.demo-nav-banner{background:#ff922e18!important;border-color:#ffad5d66!important;color:#ffd09b!important}
main{color:var(--ac-text)!important}
h1,h2,h3,h4,h5,h6,p,label,small,.muted,.feature-section>p{color:var(--ac-text)!important}
h2,h3{background:none!important;color:#f0f6ff!important;-webkit-text-fill-color:#f0f6ff!important}
.hero{background:linear-gradient(112deg,#0b2542 0%,#12375d 58%,#b85c17 100%)!important;border:1px solid #ffffff20!important;box-shadow:0 18px 42px #020b1780!important;color:#fff!important}
.hero small{color:#d3e1ef!important}
.cards>div,.panel20,.feature-panel,.feature-card,.kpi-card{background:linear-gradient(145deg,#123456,#0b2542)!important;border:1px solid #2b4d6d!important;border-left:4px solid var(--ac-orange)!important;color:#eaf2ff!important;box-shadow:0 12px 30px #020d1c70,inset 0 1px #ffffff08!important}
.cards>div:before{background:radial-gradient(circle,#ffad5730,transparent 70%)!important}
.cards>div:hover,.feature-card:hover{border-color:#e58b3a!important;box-shadow:0 20px 38px #020b178a!important}
.cards b,.kpi-card b,.feature-panel h3,.feature-panel b,.feature-panel strong,.feature-card strong{color:#fff3e4!important;-webkit-text-fill-color:#fff3e4!important}
.cards b,.kpi-card b,.total{font-variant-numeric:tabular-nums}
.kpi-card span,.feature-card small,.feature-panel p,.feature-panel small,.feature-panel label,.feature-panel .muted,.feature-section>p{color:#afc3d9!important;-webkit-text-fill-color:#afc3d9!important;opacity:1!important}
button{border-radius:11px!important;font-weight:750!important;color:#eaf2ff!important}
button:not(.go):not(.auth-primary):not(.auth-demo-callout button){background:linear-gradient(145deg,#153958,#0d2948)!important;border:1px solid #345979!important;color:#eaf2ff!important}
button:not(.go):hover{border-color:#ffad5d!important;box-shadow:0 8px 22px #ff922e24!important}
.go,.auth-form .go,.auth-primary{background:linear-gradient(105deg,#ed7818,#ff9c3e 58%,#ffc16f)!important;color:#17273b!important;border:1px solid #ffd09b!important;box-shadow:0 10px 28px #ff922e38!important}
input,select,textarea{border:1px solid #2c4c6b!important;background:#091f38!important;color:#edf5ff!important;border-radius:11px!important}
input::placeholder,textarea::placeholder{color:#90a9c3!important}
input:focus,select:focus,textarea:focus{border-color:#ff9c3e!important;box-shadow:0 0 0 4px #ff922e2a!important}
option{background:#0c2948!important;color:#edf5ff!important}
table{border:1px solid #2b4b6b!important;border-radius:15px!important;box-shadow:0 10px 26px #020b1760!important;background:#0b2542!important;color:#e8f1fb!important}
th{background:linear-gradient(100deg,#102f50,#1b446c)!important;color:#ffe1c1!important}
td,th{border-bottom:1px solid #294968!important;color:#e2edf9!important}
tbody tr:nth-child(even) td{background:#102f50!important}tbody tr:hover td{background:#1a3b5d!important}
.total{background:none!important;color:#ffad55!important;-webkit-text-fill-color:#ffad55!important}
.tile{border:1px solid #2b4d6d!important;border-bottom:4px solid #ff922e!important;background:linear-gradient(145deg,#123456,#0b2542)!important;color:#eaf2ff!important}
.tile span{color:#ffb45d!important}
.panel20,.auth-demo-callout,.feature-panel{border-left-color:#ff922e!important}
.toast{background:#0b2948!important;border:1px solid #ffad64!important;color:#fff7ee!important}
.chart{background:#102e4c!important}.chart i{background:linear-gradient(#ffc16f,#ed7417)!important}
.alert-pill{background:#4c321e!important;color:#ffd6a5!important}
.scan-drop{border-color:#ff9d45!important;background:linear-gradient(135deg,#143658,#0b2542)!important;color:#ffd29e!important}
.scan-drop:hover{background:#1a4168!important;border-color:#ffc16f!important}
.scan-preview{background:#020d1b!important}
.scan-row{background:#0e2b4b!important;border-color:#315574!important}
.scan-row-head{color:#ffc27b!important}
.scan-row input{background:#071d35!important}
.scan-summary>div{background:#123455!important;border-color:#315574!important;color:#eaf2ff!important}
.scan-summary b{color:#ffb45d!important}
.scan-warn{background:#4b321f!important;border-color:#bd783e!important;color:#ffdfbf!important}
.scan-review{background:#183858!important;border-color:#42698f!important}
.scan-review p{color:#c2d4e7!important}
#pr details{border-color:#345675!important;background:#0e2a48!important;color:#edf5ff!important}
#pr pre{background:#06172a!important;color:#ffdfbf!important}
.auth-demo-callout{background:linear-gradient(120deg,#ff922e20,#123456)!important;border-color:#ffad5d88!important}
.auth-demo-callout strong{color:#ffe0bc!important}.auth-demo-callout small{color:#b6c9dc!important}
.auth-demo-callout button{background:linear-gradient(105deg,#ed7818,#ff9c3e 62%,#ffc16f)!important;color:#17273b!important;border-color:#ffd09b!important}
/* Login / signup keeps the same signature navy + orange identity. */
body.auth-mode{background:radial-gradient(circle at 85% 15%,#174b76 0%,transparent 36%),linear-gradient(135deg,#061529,#0b2542 62%,#07182d)!important;color:#edf5ff!important}
body.auth-mode:before{background:radial-gradient(circle,#ff922e 0%,#9e4c13 38%,transparent 72%)!important;opacity:.28!important}
body.auth-mode:after{background:radial-gradient(circle,#1f6095 0%,#12385e 38%,transparent 72%)!important;opacity:.35!important}
body.auth-mode #v{background:linear-gradient(135deg,#0d2948ed,#071a30f5 60%,#123657ed)!important;border:1px solid #ffffff24!important;box-shadow:0 35px 120px #000b,0 0 90px #1d609544!important}
.auth-visual{background:radial-gradient(ellipse at 20% 20%,#ff922e44,transparent 52%),radial-gradient(ellipse at 85% 80%,#1d609555,transparent 48%),linear-gradient(145deg,#12385e,#07182d 65%,#0d2948)!important}
.auth-brand{color:#ffdbb2!important}.auth-brand span{background:linear-gradient(135deg,#f48a2a,#ffc679)!important;color:#17273b!important;box-shadow:0 0 32px #f18a1f55!important}
.auth-headline em{background:linear-gradient(90deg,#ffdbad,#ff9a3d,#ffcb83)!important;background-clip:text!important;-webkit-background-clip:text!important}
.auth-orbit{background:radial-gradient(circle at 35% 30%,#ffffff80,#ffad4e38 18%,#1a5b8b25 55%,transparent 70%)!important;filter:drop-shadow(0 0 55px #f08a2c44)!important}
.auth-kicker{color:#ffb66c!important}.auth-form h2{color:#fff7ee!important;-webkit-text-fill-color:#fff7ee!important}.auth-form .auth-desc{color:#b9cce0!important}.auth-form .auth-kicker{color:#ffb66c!important}
.auth-form input{border-color:#ffffff2b!important;background:#061b32b8!important;color:#fff!important}.auth-form input::placeholder{color:#9eb4ca!important}
.auth-form input:focus{border-color:#ffad5e!important;box-shadow:0 0 0 4px #ff9b3d24!important}
.auth-switch{border:1px solid #ffffff2a!important;color:#e2edf8!important;background:#102e4c!important}
.auth-progress{background:#ffffff20!important}.auth-progress span{background:linear-gradient(90deg,#ed7e24,#ffc477)!important;box-shadow:0 0 18px #f18a2f!important}
.auth-pills span{border-color:#ffffff25!important;color:#f3d4b4!important;background:#ffffff08!important}
#inv,#inv table,#inv td,#inv h2,#inv h3{background:#fff!important;color:#111!important}
#inv th{background:#ffe4c7!important;color:#271d13!important}
body.night nav{background:linear-gradient(180deg,#030d1c,#07182d)!important}
body.night .cards>div,body.night .panel20,body.night .feature-panel,body.night .feature-card,body.night .kpi-card{background:linear-gradient(145deg,#0b213a,#081a30)!important;border-color:#284766!important;color:#edf5ff!important}
@media(max-width:700px){nav .nav-group{background:#0c2948!important}}
@media print{body,body.night{background:#fff!important;color:#000!important}nav{display:none!important}#inv,#inv table,#inv td,#inv th{background:#fff!important;color:#000!important}}

/* Contrast polish for scan instructions and empty invoice fields */
.scan-layout p,.scan-review p,.scan-row-head,.scan-flag,.feature-section>p{color:#d2e2f2!important}
input:disabled,select:disabled,textarea:disabled{background:#173553!important;color:#c3d6e8!important;opacity:1!important;-webkit-text-fill-color:#c3d6e8!important;border-color:#355b7e!important}
input:disabled::placeholder,textarea:disabled::placeholder{color:#c3d6e8!important;opacity:1!important}
.scan-meta input{background:#0a213b!important;color:#edf5ff!important}


/* 2.5 visual system: dark navy + orange, with a fully readable day mode */
:root{--ac-bg:#06182d;--ac-surface:#0b2340;--ac-surface2:#102d4c;--ac-text:#edf5ff;--ac-muted:#afc4d9;--ac-line:#294a68;--ac-orange:#ff922e;--ac-orange2:#ffc078}
body,body.night{background:radial-gradient(ellipse at 90% 0%,#163a5c 0,transparent 35%),linear-gradient(135deg,#05162a,#09213b 58%,#061629)!important;color:var(--ac-text)!important}
body:not(.night){--ac-bg:#edf3f8;--ac-surface:#ffffff;--ac-surface2:#e4edf5;--ac-text:#17314a;--ac-muted:#5e7489;--ac-line:#cad8e5;background:linear-gradient(135deg,#edf3f8,#f8fbfd)!important;color:var(--ac-text)!important}
nav{background:linear-gradient(180deg,#041426,#082541)!important;border-right:1px solid #1b3e5c!important}
nav h1{color:#ff9c43!important}nav button.on{background:linear-gradient(100deg,#ff922e,#ffc078)!important;color:#14263a!important}
#v{color:var(--ac-text)!important}
#v h1,#v h2,#v h3,#v h4,#v strong,#v b{color:var(--ac-text)!important;-webkit-text-fill-color:var(--ac-text)!important;background:none!important}
#v p,#v small,#v label,#v .muted,#v .feature-panel p,#v .feature-panel small,#v .kpi-card span{color:var(--ac-muted)!important;-webkit-text-fill-color:var(--ac-muted)!important}
#v input,#v select,#v textarea{background:var(--ac-surface2)!important;color:var(--ac-text)!important;border:1px solid var(--ac-line)!important}
#v input::placeholder,#v textarea::placeholder{color:var(--ac-muted)!important;opacity:1!important}
#v table{background:var(--ac-surface)!important;color:var(--ac-text)!important;border-color:var(--ac-line)!important}
#v th{background:#102c49!important;color:#ffd3a7!important;-webkit-text-fill-color:#ffd3a7!important}
#v td{background:var(--ac-surface)!important;color:var(--ac-text)!important;border-color:var(--ac-line)!important}
#v tr:hover td{background:var(--ac-surface2)!important}
#v .cards>div,#v .panel20,#v .feature-panel,#v .feature-card,#v .kpi-card{background:linear-gradient(145deg,var(--ac-surface),var(--ac-surface2))!important;border:1px solid var(--ac-line)!important;color:var(--ac-text)!important}
#v .hero{background:linear-gradient(105deg,#06192e,#0c3152 65%,#a84e18)!important;border:1px solid #345876!important;color:#fff!important}
#v .hero b,#v .hero small{color:#fff!important;-webkit-text-fill-color:#fff!important}
#v button.go,#v .go,#v button.primary{background:linear-gradient(110deg,#f27d20,#ffad55)!important;color:#1b2b3c!important;border-color:#ffbd80!important;font-weight:800}
#v button:not(.go){background:var(--ac-surface2)!important;color:var(--ac-text)!important;border-color:var(--ac-line)!important}
#v button:disabled{opacity:.55!important}
#v .total{color:#ffad55!important;-webkit-text-fill-color:#ffad55!important;background:none!important}
#v .alert-pill{background:#573217!important;color:#ffcf9f!important;border:1px solid #a65c25!important}
#v .scan-warn{background:#4b321e!important;color:#ffd9ad!important}
#v .stock-actions{display:flex;gap:5px;flex-wrap:wrap;align-items:center}
#v .stock-actions button{font-size:12px;padding:7px 9px}
#acAppHeader25{position:sticky;top:0;z-index:25;display:flex;align-items:center;justify-content:space-between;gap:12px;padding:13px 16px;margin:0 0 16px;border-radius:16px;background:linear-gradient(100deg,#06182d,#0d2d4c 75%,#7d3b17);border:1px solid #31516d;box-shadow:0 10px 28px #0003}
#acAppHeader25 .shop-title{font-size:18px;font-weight:900;letter-spacing:.2px;color:#fff!important;line-height:1.25}
#acAppHeader25 .software-tag{font-size:11px;letter-spacing:1.1px;text-transform:uppercase;color:#ffc184!important;margin-top:4px}
#acAppHeader25 .header-actions{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
#acAppHeader25 button{border-radius:11px;padding:9px 13px;background:#173755!important;color:#fff!important;border:1px solid #42617d!important}
#acAppHeader25 button.theme-control{background:linear-gradient(110deg,#f27d20,#ffb15f)!important;color:#14263a!important;border:0!important;font-weight:900}
body:not(.night) #acAppHeader25{background:linear-gradient(100deg,#06182d,#0d2d4c 75%,#7d3b17)!important}
body.auth-mode::before{background:radial-gradient(circle,#ff922e 0%,#ad531d 38%,transparent 70%)!important}
body.auth-mode::after{background:radial-gradient(circle,#143e62 0%,#0a203a 45%,transparent 72%)!important}
body.auth-mode .auth-visual{background:radial-gradient(ellipse at 20% 20%,#ff922e55,transparent 52%),radial-gradient(ellipse at 85% 80%,#164b7355,transparent 48%),linear-gradient(145deg,#06182d,#0b2947 65%,#102f4b)!important}
body.auth-mode .auth-progress span{background:linear-gradient(90deg,#ed7e24,#ffc477)!important}
body.auth-mode .auth-form button.go{background:linear-gradient(110deg,#f27d20,#ffb15f)!important;color:#14263a!important}
body.night #v .feature-panel h3,body.night #v .feature-panel strong,body.night #v .feature-card strong{color:#edf5ff!important;-webkit-text-fill-color:#edf5ff!important}
body:not(.night) #v h1,body:not(.night) #v h2,body:not(.night) #v h3,body:not(.night) #v h4,body:not(.night) #v strong,body:not(.night) #v b{color:#17314a!important;-webkit-text-fill-color:#17314a!important}
body:not(.night) #v p,body:not(.night) #v small,body:not(.night) #v label,body:not(.night) #v .muted{color:#5e7489!important;-webkit-text-fill-color:#5e7489!important}
body:not(.night) #v th{background:#102c49!important;color:#ffd3a7!important;-webkit-text-fill-color:#ffd3a7!important}
body:not(.night) #v .hero b,body:not(.night) #v .hero small{color:#fff!important;-webkit-text-fill-color:#fff!important}
@media(max-width:700px){#acAppHeader25{position:relative;align-items:flex-start}#acAppHeader25 .shop-title{font-size:16px}}

</style><nav></nav><main id="v"></main><script>
let D,tab='Bill',cart=[],q='',per='Day',last='';
try{if(localStorage.theme=='night')document.body.className='night'}catch(e){}
function theme(){const n=document.body.classList.toggle('night');try{localStorage.theme=n?'night':'day'}catch(e){}}
const dmy=d=>d.split('-').reverse().join('/');
const $=id=>document.getElementById(id),R=n=>'₹'+Number(n).toFixed(2);
const E=s=>String(s??'').replace(/[&<>"']/g,c=>'&#'+c.charCodeAt(0)+';');
const inp=(id,ph,t='text',val='')=>`<input id="${id}" placeholder="${ph}" aria-label="${ph}" type="${t}" value="${E(val)}">`;
const btn=(n,f,c='')=>`<button class="${c}" onclick="${E(f)}">${n}</button>`;
const table=(h,rows)=>'<table><tr>'+h.map(x=>'<th>'+x).join('')+rows.map(r=>'<tr>'+r.map(x=>'<td>'+x).join('')).join('')+'</table>';
const val=ids=>Object.fromEntries(ids.map(k=>[k,$(k).value]));
async function load(){D=await (await fetch('/data')).json()}
async function send(path,body){if(demoMode){toast('Demo mode is read-only. No changes are saved.');return false}const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-AC-CSRF':D?.csrf||''},body:JSON.stringify(body)});
 if(!r.ok){alert(await r.text());return false}await load();return true}
const live=()=>D.bills.filter(b=>!b.cancelled),sum=(a,f)=>a.reduce((x,y)=>x+f(y),0);
function nav(){document.querySelector('nav').innerHTML=`<h1>${E(D.shop.name||'My Shop')}</h1>`+['Bill','Stock','Labels','History','Expenses','Dashboard','Reports','Shop'].map(t=>btn(t,`tab='${t}';q='';draw()`,t==tab?'on':'')).join('')+btn('Day / Night','theme()')+'<small>Software by Anamay Commerce<br>Help: Team@anamaycommerce.in</small>'}
function draw(){nav();const v=$('v');v.className=last!=tab?'anim':'';last=tab;
if(tab=='Reports')reports();
if(tab=='Bill'){const k={cu:'',ph:'',dc:'0',pd:'',md:'Cash',dk:'%',st:D.shop.defpay||'Full'};if(!$('md'))k.md=D.shop.defmode||'Cash';for(const i in k)if($(i))k[i]=$(i).value;
 v.innerHTML=inp('scan','Scan a barcode or type an item name, then Enter')+`<datalist id="dl">${D.items.map(i=>`<option value="${E(i.name)}">`).join('')}</datalist>`+
 table(['Item','Qty','Rate','Discount','GST %','Amount',''],cart.map((l,n)=>[E(l.name),`<input type="number" style="width:75px" value="${l.qty}" onchange="cart[${n}].qty=+this.value;draw()">`,
 `<input type="number" style="width:100px" value="${l.rate}" onchange="cart[${n}].rate=+this.value;draw()">`,`<input type="number" style="width:80px" value="${l.disc||0}" onchange="cart[${n}].disc=+this.value;draw()"><select onchange="cart[${n}].dk=this.value;draw()">${opt(['%','₹'],l.dk||'%')}</select>`,l.gst,R(net(l)),btn('✕',`cart.splice(${n},1);draw()`)]))+
 inp('cu','Customer name','text',k.cu)+inp('ph','Phone','tel',k.ph)+inp('dc','Total discount','number',k.dc)+`<select id="dk">${opt(['%','₹'],k.dk)}</select><select id="st">${opt(['Full','Partial','Unpaid'],k.st)}</select>`+inp('pd','Partial amount','number',k.pd)+
 `<select id="md">${['Cash','UPI','Card','Bank'].map(m=>`<option ${m==k.md?'selected':''}>${m}</option>`).join('')}</select><label><input type="checkbox" id="ig"> IGST (other state)</label><div class="total" id="t"></div>`+btn('Save bill (F2)','saveBill()','go')+btn('Clear','cart=[];draw()');
 const s=$('scan');s.setAttribute('list','dl');s.onkeydown=e=>{if(e.key=='Enter')add(s.value.trim())};$('dc').oninput=tot;$('dk').onchange=tot;$('st').onchange=()=>$('pd').hidden=$('st').value!='Partial';$('st').onchange();tot();s.focus()}
if(tab=='Stock'){eid=null;v.innerHTML='<div class="hero"><div><b>Stock & Inventory</b><small>Manage products or scan supplier purchase bills.</small></div>'+btn('📸 Scan purchase bill',"tab='Purchase';draw()",'go')+'</div>'+inp('name','Item name')+inp('barcode','Barcode (blank = auto)')+inp('price','Selling price','number')+inp('cost','Cost price','number')+inp('stock','Stock','number')+inp('hsn','HSN')+inp('gst','GST %','number','0')+btn('Save item','saveItem()','go')+'<br>'+inp('find','Search','text',q)+btn('Stock CSV','csv("stock")')+'<div id="list"></div>';
 $('find').oninput=e=>{q=e.target.value;list()};list()}
if(tab=='Labels')v.innerHTML='<div class="noprint">'+`<select id="li">${D.items.map(i=>`<option value="${i.id}">${E(i.name)}</option>`).join('')}</select>`+inp('ln','Number of labels','number','12')+inp('lt','Top line','text',D.shop.name||'')+inp('lx','Bottom line (size, MRP...)')+['Name','Price'].map(x=>`<label><input type="checkbox" id="c${x}" checked>${x}</label>`).join('')+btn('Create','makeLabels()','go')+btn('Print','print()')+'</div><div class="labels" id="lb"></div>';
if(tab=='History'){v.innerHTML=inp('find','Customer, phone or bill no.','text',q)+btn('Bills CSV','csv("bills")')+'<div id="list"></div>';$('find').oninput=e=>{q=e.target.value;list()};list()}
if(tab=='Expenses')v.innerHTML=inp('what','Expense (rent, packing...)')+inp('amount','Amount','number')+btn('Add','send("/expense",val(["what","amount"])).then(o=>o&&draw())','go')+table(['Date','Expense','Amount'],D.expenses.map(x=>[x.day,E(x.what),R(x.amount)]));
if(tab=='Dashboard'){const L=live(),T=L.filter(b=>b.day==D.today),M=L.filter(b=>b.day.startsWith(D.today.slice(0,7))),ex=sum(D.expenses,x=>x.amount),top={};
 L.forEach(b=>JSON.parse(b.lines).forEach(l=>top[l.name]=(top[l.name]||0)+l.qty));
 v.innerHTML='<div class="cards">'+[['Today’s sales',R(sum(T,b=>b.total))],['This month',R(sum(M,b=>b.total))],['Receivables',R(sum(L,b=>b.total-b.paid))],['Gross profit',R(sum(L,b=>b.profit))],['Expense',R(ex)],['Net profit',R(sum(L,b=>b.profit)-ex)],['Stock value',R(sum(D.items,i=>i.cost*i.stock))],['Bills today',T.length]].map(([n,x])=>`<div>${n}<b>${x}</b></div>`).join('')+'</div><h3>Top sellers</h3>'+table(['Item','Qty'],Object.entries(top).sort((a,b)=>b[1]-a[1]).slice(0,5).map(([n,c])=>[E(n),c]))+'<h3>Low stock</h3>'+table(['Item','Left'],D.items.filter(i=>i.stock<(+D.shop.low||3)).map(i=>[E(i.name),i.stock]))}
if(tab=='Shop')v.innerHTML=Object.entries(F).map(([k,n])=>`<p>${n}<br>${inp(k,n,'text',D.shop[k]||'')}</p>`).join('')+btn('Save details','send("/shop",val(Object.keys(F))).then(o=>o&&alert("Saved"))','go')}
function key(d){const x=new Date(d+'T00:00:00Z');if(per=='Day')return d;if(per=='Month')return d.slice(0,7);
 if(per=='Quarter')return d.slice(0,4)+'-Q'+Math.ceil(+d.slice(5,7)/3);x.setUTCDate(x.getUTCDate()-(x.getUTCDay()+6)%7);return x.toISOString().slice(0,10)}
function reports(){const g={},get=k=>g[k]||(g[k]={n:0,s:0,p:0,x:0});
 live().forEach(b=>{const r=get(key(b.day));r.n++;r.s+=b.total;r.p+=b.profit});D.expenses.forEach(e=>get(key(e.day)).x+=e.amount);
 const ks=Object.keys(g).sort().reverse(),show=k=>per=='Day'?dmy(k):per=='Week'?'Week '+dmy(k):k;
 $('v').innerHTML=['Day','Week','Month','Quarter'].map(x=>btn(x,`per='${x}';draw()`,x==per?'go':'')).join('')+btn('GST report CSV','gstcsv()')+
 table(['Period','Bill','Sale','Gross profit','Expense','Net P&L','Sale growth'],ks.map((k,i)=>{const r=g[k],o=g[ks[i+1]];return[show(k),r.n,R(r.s),R(r.p),R(r.x),R(r.p-r.x),o&&o.s?((r.s/o.s-1)*100).toFixed(1)+'%':'-']}))+
 `<div class="cards"><div>Stock (at cost)<b>${R(sum(D.items,i=>i.cost*i.stock))}</b></div><div>Receivables<b>${R(sum(live(),b=>b.total-b.paid))}</b></div></div>`}
function gstcsv(){const out=[['Date','Bill','Customer','GST %','Taxable','CGST','SGST','IGST']];
 live().forEach(b=>{const g={};JSON.parse(b.lines).forEach(l=>{const r=l.gst??b.gst;g[r]=(g[r]||0)+l.qty*l.rate});
 for(const[r,a]of Object.entries(g)){const t=a*r/100,i=b.tax=='IGST';out.push([dmy(b.day),b.id,b.customer,r,a.toFixed(2),i?0:(t/2).toFixed(2),i?0:(t/2).toFixed(2),i?t.toFixed(2):0])}});
 save('gst-report.csv',out)}
function save(name,rows){const c=x=>'"'+String(x??'').replace(/^[=+\-@]/,"'$&").replace(/"/g,'""')+'"',a=document.createElement('a');
 a.href=URL.createObjectURL(new Blob([rows.map(r=>r.map(c).join(',')).join('\n')]));a.download=name;a.click()}
const F={name:'Shop name',address:'Address',phone:'Phone',gstin:'GSTIN',upi:'UPI ID (QR on bill)',note:'Note at bottom of bill'};
function list(){const m=s=>String(s).toLowerCase().includes(q.toLowerCase());
 $('list').innerHTML=tab=='Stock'?table(['Item','Barcode','Rate','Cost','GST %','Stock',''],D.items.filter(i=>m(i.name+i.barcode)).map(i=>[E(i.name),E(i.barcode),R(i.price),R(i.cost),i.gst,`<span class="${i.stock<(+D.shop.low||3)?'due':''}">${i.stock}</span>`,btn('Edit',`edit(${i.id})`)])):
 table(['Bill','Date','Customer','Mode','Total','Balance',''],D.bills.filter(b=>m(b.id+' '+b.customer+' '+b.phone)).map(b=>{const due=b.total-b.paid;return[btn('#'+b.id,`show(${b.id})`),dmy(b.day)+' '+E(b.time)+(b.cancelled?' (cancel)':''),E(b.customer||'Cash'),E(b.mode),R(b.total),`<span class="${due>0.001?'due':''}">${R(due)}</span>`,due>0.001&&!b.cancelled?btn('Take payment',`pay(${b.id})`):'']}))}
let eid=null;function edit(id){eid=id;const i=D.items.find(x=>x.id==id);for(const k of ['name','barcode','price','cost','stock','hsn','gst'])$(k).value=i[k];scrollTo(0,0)}
const saveItem=()=>send('/item',{id:eid,...val(['name','barcode','price','cost','stock','hsn','gst'])}).then(o=>{if(o){eid=null;draw()}});
function add(code){const i=D.items.find(x=>x.barcode==code||x.name.toLowerCase()==code.toLowerCase());if(!i)return alert('Item not found: '+code);
 const l=cart.find(x=>x.id==i.id);l?l.qty++:cart.push({id:i.id,name:i.name,qty:1,rate:i.price,gst:i.gst});$('scan').value='';draw()}
const opt=(a,x)=>a.map(o=>`<option ${o==x?'selected':''}>${o}</option>`).join('');
const net=l=>l.qty*l.rate-((l.dk||'%')=='%'?l.qty*l.rate*(l.disc||0)/100:(l.disc||0));
const total=()=>{const s=sum(cart,net),v=+$('dc').value||0,f=s?($('dk').value=='%'?1-v/100:1-v/s):1;return sum(cart,l=>net(l)*(1+l.gst/100))*f};
let tot=()=>$('t').textContent='Total '+R(total());
let busy=false;async function saveBill(){if(busy||!cart.length)return;busy=true;const b={customer:$('cu').value,phone:$('ph').value,discount:$('dc').value||0,dk:$('dk').value,paid:{Full:'',Unpaid:0,Partial:$('pd').value||0}[$('st').value],mode:$('md').value,igst:$('ig').checked,lines:cart};
 if(await send('/bill',b)){cart=[];$('v').innerHTML='';show(D.bills[0].id)}busy=false}
onkeydown=e=>{if(e.key=='F2'&&tab=='Bill'&&$('scan')){e.preventDefault();saveBill()}};
function show(id){const b=D.bills.find(x=>x.id==id),S=D.shop;let sub=0;
 const rows=JSON.parse(b.lines).map(l=>{const a=l.qty*l.rate;sub+=a;return[E(l.name),E(l.hsn),l.qty,R(l.rate),(l.gst??b.gst)+'%',R(a)]}),tax=b.total-sub,due=b.total-b.paid;
 $('v').innerHTML=`<div id="inv"><h2>${E(S.name||'Anamay Commerce')}</h2><p>${E(S.address)}<br>${E(S.phone)}${S.gstin?'<br>GSTIN: '+E(S.gstin):''}</p><p><b>${S.gstin?'Tax Invoice':'Bill'} #${b.id}</b> ${b.cancelled?'<b class="due">CANCELLED</b>':''}<br>${dmy(b.day)} ${E(b.time)}<br>${E(b.customer||'Cash')} ${E(b.phone)}</p>`+
 table(['Item','HSN','Qty','Rate','GST','Amount'],rows)+`<p>${b.discount?'Discount '+b.discount+'% included in rate<br>':''}Taxable: ${R(sub)}<br>${tax<0.005?'':b.tax=='IGST'?'IGST: '+R(tax):'CGST: '+R(tax/2)+'<br>SGST: '+R(tax/2)}</p><h3>Total: ${R(b.total)}</h3><p>Paid (${E(b.mode)}): ${R(b.paid)} | Balance: ${R(due)}</p><div id="qr"></div><p>${E(S.note)}</p><small>Software by Anamay Commerce</small></div><div class="noprint">`+
 btn('Print / PDF','print()','go')+btn('WhatsApp',`wa(${id})`)+btn('New bill',"tab='Bill';draw()")+(b.cancelled?'':btn('Cancel / return',`drop(${id})`,'due'))+'</div>';
 if(S.upi&&due>0.001&&!b.cancelled&&window.QRCode)new QRCode($('qr'),{text:`upi://pay?pa=${encodeURIComponent(S.upi)}&pn=${encodeURIComponent(S.name||'Shop')}&am=${due.toFixed(2)}&cu=INR`,width:120,height:120})}
function wa(id){const b=D.bills.find(x=>x.id==id),p=b.phone.replace(/\D/g,'');open(`https://wa.me/${p.length==10?'91'+p:p}?text=`+encodeURIComponent(`${D.shop.name||'Anamay Commerce'}\nBill #${b.id}: ${R(b.total)}\nBalance: ${R(b.total-b.paid)}\nThank you`))}
function makeLabels(){const i=D.items.find(x=>x.id==$('li').value);if(!i)return;if(!window.JsBarcode)return alert('Internet required');
 $('lb').innerHTML=`<div>${E($('lt').value)}<br>${$('cName').checked?E(i.name):''}<br><svg class="bc"></svg><br><b>${$('cPrice').checked?R(i.price):''}</b> ${E($('lx').value)}</div>`.repeat(Math.min(+$('ln').value||1,200));JsBarcode('.bc',i.barcode,{height:40,width:1.5,fontSize:12,margin:0})}
async function drop(id){if(confirm('Cancel the whole bill? Stock will be added back.')&&await send('/cancel',{id}))show(id)}
function pay(id){const a=prompt('Amount received?');if(a)send('/pay',{id,amount:a}).then(o=>o&&list())}
function csv(k){const rows=k=='stock'?D.items:D.bills.map(({lines,...r})=>r);if(!rows.length)return;
 const c=x=>'"'+String(x??'').replace(/^[=+\-@]/,"'$&").replace(/"/g,'""')+'"';
 const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([[Object.keys(rows[0]),...rows.map(Object.values)].map(r=>r.map(c).join(',')).join('\n')]));a.download=k+'.csv';a.click()}
const od=draw,on=nav,os_=show;
nav=function(){on();const n=document.querySelector('nav');if(D.me.role=='staff')n.querySelectorAll('button').forEach(b=>{if(!['Bill','Day / Night'].includes(b.textContent))b.remove()});
 else n.querySelector('small').insertAdjacentHTML('beforebegin',btn('Purchase scan',"tab='Purchase';draw()")+btn('Staff',"tab='Staff';draw()"));
 n.querySelector('small').insertAdjacentHTML('beforebegin',`<small>${E(D.me.name)} (${D.me.uid})</small>`+btn('Logout','send("/logout",{}).then(()=>location.reload())'))};
draw=function(){if(D.me.role=='staff')tab='Bill';od();const v=$('v');
 if(tab=='Staff')v.innerHTML=inp('name','Name')+inp('surname','Surname')+inp('contact','Contact')+inp('password','Password (8+)','password')+btn('Add staff','addStaff()','go')+table(['ID','Name','Contact',''],D.users.map(u=>[u.uid,E(u.name),E(u.contact),u.role=='staff'?btn('Remove',`send('/delstaff',{uid:'${u.uid}'}).then(()=>draw())`,'due'):'Owner']));
 if(tab=='Shop')v.insertAdjacentHTML('beforeend','<p>Logo (up to 200KB)<br><input type="file" accept="image/*" onchange="file(this).then(x=>send(\'/shop\',{logo:x})).then(o=>o&&alert(\'Logo save\'))"></p>');
 if(tab=='Reports'){const g={};live().forEach(b=>{const k=key(b.day)+'|'+(b.staff||'-'),r=g[k]||(g[k]={n:0,s:0,i:{}});r.n++;r.s+=b.total;JSON.parse(b.lines).forEach(l=>r.i[l.name]=(r.i[l.name]||0)+l.qty)});
  v.insertAdjacentHTML('beforeend','<h3>Staff wise</h3>'+table(['Period','Staff','Bill','Sale','Items sold'],Object.keys(g).sort().reverse().map(k=>{const[p,s]=k.split('|'),r=g[k];return[per=='Day'?dmy(p):p,E(s),r.n,R(r.s),Object.entries(r.i).map(([n,q])=>E(n)+' × '+q).join(', ')]})))}};
show=function(id){os_(id);if(D.shop.logo)$('inv').insertAdjacentHTML('afterbegin',`<img src="${E(D.shop.logo)}" style="max-height:70px">`);
 if(D.me.role=='staff')document.querySelectorAll('button.due').forEach(b=>b.remove())};
const file=el=>new Promise(ok=>{const f=el.files[0];if(!f)return;if(f.size>(el.id=='f'?5e6:2e5))return alert('File is too large');const r=new FileReader();r.onload=()=>ok(r.result);r.readAsDataURL(f)});
async function addStaff(){const r=await post('/staff',val(['name','surname','contact','password']));if(r){alert('Staff ID: '+r);await load();draw()}}
async function post(path,body){const r=await fetch(path,{method:'POST',headers:{'Content-Type':'application/json','X-AC-CSRF':D?.csrf||''},body:JSON.stringify(body)});const t=await r.text();if(!r.ok){alert(t);return null}return JSON.parse(t)}
let rows=[];async function readInv(){const data=await file($('f'));$('pr').textContent='Reading...';rows=await post('/scan',{data})||[];
 $('pr').innerHTML=table(['Item','Qty','Cost','Selling price'],rows.map((r,i)=>['name','qty','cost','price'].map(k=>`<input value="${E(r[k]??'')}" onchange="rows[${i}].${k}=this.value">`)))+(rows.length?btn('Checked, add to stock',"send('/purchase',{rows}).then(o=>{if(o){alert('Stock added');tab='Stock';draw()}})",'go'):'')}
function authScreen(has){
 document.body.classList.add('auth-mode');
 document.querySelector('nav').innerHTML='';
 const shell=(content)=>$('v').innerHTML=`<section class="auth-visual"><div class="auth-brand"><span>AC</span> ANAMAY COMMERCE</div><div><div class="auth-orbit"></div><div class="auth-headline">Run your shop.<br><em>Own your growth.</em></div><p class="auth-sub">A smarter business workspace for billing, inventory, purchases and everyday decisions.</p><div class="auth-pills"><span>SMART BILLING</span><span>INVENTORY CONTROL</span><span>BUSINESS INTELLIGENCE</span></div></div><div class="auth-foot">ANAMAY COMMERCE · BUSINESS OS</div></section><section class="auth-form"><div class="auth-demo-callout"><div><strong>Just exploring?</strong><small>Open the live sample workspace. No account, no setup, no password.</small></div><button id="demoEntry" type="button" onclick="enterDemo()">⚡ OPEN DEMO VIEW <span>↗</span></button></div>${content}</section>`;
 const login=()=>{shell(`<div class="auth-kicker">Welcome back</div><h2>Sign in to your shop</h2><p class="auth-desc">Your business, right where you left it.</p><div id="authFields">${inp('uid','Seller / Staff ID or mobile number')}${inp('password','Password','password')}</div><button class="go" id="ok">Continue to dashboard →</button><button class="auth-switch" id="switch">New to Anamay? Create account</button><p class="auth-small">Secure access for owners and staff · Help: Team@anamaycommerce.in</p>`);
 $('uid').placeholder='Seller / Staff ID or mobile number';$('password').onkeydown=e=>{if(e.key==='Enter')$('ok').click()};
 $('ok').onclick=async()=>{const r=await post('/login',val(['uid','password']));if(r)location.reload()};
 $('switch').onclick=()=>signupStart();
 };
 const signupStart=()=>{shell(`<div class="auth-kicker">Create your workspace · Step 1 of 2</div><h2>Let’s get started</h2><p class="auth-desc">First, create your owner login.</p><div class="auth-progress"><span></span></div>${inp('name','First name')}${inp('surname','Surname')}${inp('contact','10-digit mobile number','tel')}${inp('address','Owner address')}${inp('password','Create password (8+ characters)','password')}<button class="go" id="next">Continue →</button><button class="auth-switch" id="switch">Already have an account? Login</button><p class="auth-small">Your Seller ID will be generated after setup.</p>`);
 $('switch').onclick=login;
 $('next').onclick=()=>{const d=val(['name','surname','contact','address','password']);if(!d.name||!d.surname||!d.address||!/^\d{10}$/.test(d.contact)||d.password.length<8)return alert('Please enter all details, a valid 10-digit mobile number and an 8+ character password.');shopSetup(d)};
 };
 const shopSetup=(owner)=>{shell(`<div class="auth-kicker">Create your workspace · Step 2 of 2</div><h2>Set up your shop</h2><p class="auth-desc">A few business details and you’re ready to go.</p><div class="auth-progress"><span style="width:100%"></span></div>${inp('shop','Shop / business name')}${inp('saddress','Shop address')}${inp('gstin','GSTIN (optional)')}${inp('code','Server setup code','password')}<label>Shop logo (optional)</label><input type="file" id="lg" accept="image/*"><button class="go" id="finish">Create my shop ✦</button><button class="auth-switch" id="back">← Back</button><p class="auth-small">Your existing shop data is not affected by this new-account flow.</p>`);
 let logo='';$('lg').onchange=async e=>logo=await file(e.target);
 $('back').onclick=()=>signupStart();
 $('finish').onclick=async()=>{const d={...owner,...val(['shop','saddress','gstin','code']),logo};if(!d.shop||!d.saddress)return alert('Enter shop name and shop address.');const r=await post('/signup',d);if(r){alert('Your Seller ID: '+r+'\nPlease save it safely.');location.reload()}};
 };
 if(has)login();else signupStart();
}
load=async function(){const r=await fetch('/data');if(r.status==401){authScreen(...Object.values(await r.json()));return false}D=await r.json();return true};
const od2=draw;let cam=null,lastCode='',lastAt=0;
draw=function(){if(tab!='Bill')stopCam();od2();if(tab!='Bill')return;
 $('scan').insertAdjacentHTML('afterend',btn('📷 Open / close scanner','toggleCam()','go'));
 document.querySelectorAll('#v table tr').forEach((tr,n)=>{if(!n)return;const i=tr.cells[1].querySelector('input');
  i.insertAdjacentHTML('beforebegin',btn('−',`qty(${n-1},-1)`));i.insertAdjacentHTML('afterend',btn('+',`qty(${n-1},1)`));
  if(cart[n-1].hit){tr.className='hit';cart[n-1].hit=0}})};
function qty(n,d){cart[n].qty=Math.max(1,+cart[n].qty+d);draw()}
function toast(m){const t=document.createElement('div');t.className='toast';t.textContent=m;document.body.append(t);setTimeout(()=>t.remove(),1800)}
add=function(code){const i=D.items.find(x=>x.barcode==code||x.name.toLowerCase()==code.toLowerCase());if(!i)return toast('Item not found: '+code);
 let l=cart.find(x=>x.id==i.id);l?l.qty++:cart.push(l={id:i.id,name:i.name,qty:1,rate:i.price,gst:i.gst});l.hit=1;$('scan').value='';draw();toast(i.name+' × '+l.qty)};
function onCode(code){const t=Date.now(),held=code==lastCode&&t-lastAt<1500;lastCode=code;lastAt=t;if(!held&&tab=='Bill')add(code)}
function stopCam(){const c=cam;if(!c)return;cam=null;c.ready.then(()=>c.s.stop()).catch(()=>{}).finally(()=>c.box.remove())}
function toggleCam(){if(cam)return stopCam();if(!window.Html5Qrcode)return alert('Scanner did not load: check your internet');
 const box=document.createElement('div');box.className='cambox noprint';box.innerHTML='<div id="cam"></div>'+btn('✕ Close scanner','stopCam()');document.body.append(box);
 const sc=new Html5Qrcode('cam',startFast()),c={s:sc,box};cam=c;
 c.ready=sc.start({facingMode:'environment'},{fps:30,qrbox:{width:300,height:130},disableFlip:true},onCode);
 c.ready.catch(e=>{if(cam===c)cam=null;box.remove();alert('Camera did not open. Please allow it. '+e)})}
const SIZES={'A4':[210,14],'A5':[148,13],'80mm':[80,11],'58mm':[58,9],'Custom':[0,12]};
const os2=show;show=function(id){stopCam();os2(id);let z='A4',w=100;try{z=localStorage.size||z;w=+localStorage.cw||w}catch(e){}
 $('inv').nextElementSibling.insertAdjacentHTML('afterbegin',`Bill size <select id="sz">${opt(Object.keys(SIZES),z)}</select><input id="cw" type="number" value="${w}" style="width:90px" aria-label="width mm" title="Width mm"><span id="hw"> × <input id="ch" type="number" style="width:90px" aria-label="height mm" title="Height mm"> mm </span> `);
 try{$('ch').value=localStorage.ch||200}catch(e){$('ch').value=200}
 const set=()=>{const n=$('sz').value;let[mm,f,h]=SIZES[n];$('cw').hidden=$('hw').hidden=n!='Custom';if(n=='Custom')h=Math.min(1000,Math.max(30,+$('ch').value||200));if(!mm)mm=Math.min(210,Math.max(40,+$('cw').value||100));
  let st=$('ps');if(!st){st=document.createElement('style');st.id='ps';document.head.append(st)}
  const page=['A3','A4','A5','A6','letter','legal'].includes(n)?n:mm+'mm '+(h||297)+'mm';
  st.textContent=`@page{size:${page};margin:${mm<100?2:10}mm}#inv{width:${mm}mm;max-width:100%;font-size:${f}px;padding:${mm<100?2:8}mm}#inv td,#inv th{padding:${mm<100?2:6}px;overflow-wrap:anywhere}@media print{#inv{padding:0;width:auto}}`;
  try{localStorage.size=n;localStorage.cw=$('cw').value;localStorage.ch=$('ch').value}catch(e){}};
 $('sz').onchange=$('cw').oninput=$('ch').oninput=set;set()};
addEventListener('pointerdown',e=>{const b=e.target.closest('button');if(!b)return;const r=b.getBoundingClientRect(),d=document.createElement('span');
 d.className='rip';d.style.left=e.clientX-r.left+'px';d.style.top=e.clientY-r.top+'px';b.append(d);setTimeout(()=>d.remove(),600)});
function party(){for(let i=0;i<60;i++){const c=document.createElement('i');c.className='bit';c.style.cssText=`left:${Math.random()*100}vw;background:hsl(${Math.random()*360},85%,55%);animation-delay:${Math.random()*.5}s`;document.body.append(c);setTimeout(()=>c.remove(),2500)}}
const send0=send;send=async function(path,body){const ok=await send0(path,body);if(ok&&path=='/bill'){party();toast('Bill saved ✓')}return ok};
const od3=draw;draw=function(){od3();if(tab=='Dashboard'&&$('v').className)document.querySelectorAll('.cards b').forEach(el=>{const t=el.textContent,n=parseFloat(t.replace('₹',''));if(!n)return;
 let k=0;const step=()=>{k++;el.textContent=k>=25?t:(t[0]=='₹'?R(n*k/25):Math.round(n*k/25));if(k<25)requestAnimationFrame(step)};step()})};
Object.assign(SIZES,{A3:[297,16],A6:[105,11],letter:[216,14],legal:[216,14],'112mm':[112,12],'76mm':[76,11],'57mm':[57,9],'44mm':[44,8]});
const ICON={Bill:'🧾',Stock:'📦',Labels:'🏷️',History:'🕘',Expenses:'💸',Dashboard:'📊',Reports:'📈',Shop:'🏪',Settings:'⚙️','Purchase scan':'📸',Staff:'👥','Day / Night':'🌓',Logout:'🚪'};
const nv=nav;nav=function(){nv();const n=document.querySelector('nav');if(D.me.role!='staff')n.querySelector('small').insertAdjacentHTML('beforebegin',btn('Settings',"tab='Settings';draw()",tab=='Settings'?'on':''));
 n.querySelectorAll('button').forEach(b=>b.dataset.i=ICON[b.textContent]||'')};
const SET=[['defpay','Default payment status',['Full','Partial','Unpaid']],['defmode','Default payment mode',['Cash','UPI','Card','Bank']],['low','Low stock alert (below)'],['defgst','Default GST % for new items'],['beep','Beep on scan',['on','off']],['anim','Animation',['on','off']],['autoprint','Auto print after save',['off','on']]];
function beep(){if(D.shop.beep=='off')return;try{const a=beep.a||(beep.a=new AudioContext()),o=a.createOscillator(),g=a.createGain();g.gain.value=.08;o.frequency.value=1100;o.connect(g).connect(a.destination);o.start();o.stop(a.currentTime+.08)}catch(e){}}
const ad=add;add=function(code){const n=sum(cart,l=>l.qty);ad(code);if(sum(cart,l=>l.qty)>n)beep()};
function tiles(){const t=$('scan').value.toLowerCase();$('tiles').innerHTML=D.items.filter(i=>(i.name+i.barcode).toLowerCase().includes(t)).slice(0,60).map(i=>`<button class="tile ${i.stock<=0?'out':''}" data-c="${E(i.barcode)}"><b>${E(i.name)}</b><span>${R(i.price)}</span><small>stock ${i.stock}</small></button>`).join('')}
function change(){const g=+$('got').value;$('back').textContent=g?(g>=total()?'Return change: '+R(g-total()):'Short by: '+R(total()-g)):''}
function cash(n){$('got').value=n||Math.ceil(total());change()}
const tt=tot;tot=function(){tt();if($('got'))change()};
const d7=draw;draw=function(){const had=$('got')?$('got').value:'';document.body.classList.toggle('still',D.shop.anim=='off');d7();const v=$('v');
 if(tab=='Bill'){const s=$('scan');s.insertAdjacentHTML('afterend','<div id="tiles"></div>');tiles();$('tiles').onclick=e=>{const b=e.target.closest('.tile');if(b)add(b.dataset.c)};
  s.removeAttribute('list');s.placeholder='Scan or search item, then Enter  (F4)';s.oninput=tiles;
  s.onkeydown=e=>{if(e.key=='Escape'){s.value='';tiles()}if(e.key!='Enter'||!s.value.trim())return;const c=s.value.trim(),exact=D.items.some(i=>i.barcode==c||i.name.toLowerCase()==c.toLowerCase()),first=$('tiles').querySelector('.tile');add(!exact&&first?first.dataset.c:c)};
  $('t').insertAdjacentHTML('afterend',`<div>${inp('got','Cash received','number',cart.length?had:'')}${btn('Exact','cash()')}${btn('₹500','cash(500)')}${btn('₹2000','cash(2000)')} <b id="back"></b></div>`);$('got').oninput=change;change()}
 if(tab=='Stock'&&D.shop.defgst)$('gst').value=D.shop.defgst;
 if(tab=='Settings'){let z='A4';try{z=localStorage.size||z}catch(e){}
  v.innerHTML='<h2>Settings</h2>'+SET.map(([k,n,o])=>`<p>${n}<br>${o?`<select id="${k}">${opt(o,D.shop[k]||o[0])}</select>`:inp(k,n,'number',D.shop[k]||(k=='low'?3:0))}</p>`).join('')+`<p>Default bill size (this computer)<br><select id="dsz">${opt(Object.keys(SIZES),z)}</select></p>`+btn('Save settings','saveSet()','go')}
 if(tab=='Purchase'){v.innerHTML=`<div class="hero"><div><b>📸 Purchase Scan</b><small>Upload your supplier purchase bill here — this is not the customer billing screen.</small></div><div>OCR · Review · Save</div></div><div class="panel20"><h3>1. Upload purchase bill</h3><p>Upload a sharp, full-frame photo (JPG/PNG/WebP). Keep all four bill corners visible, camera parallel to paper, bright even light, no shadows or folds. Printed English invoices scan best; handwritten or low-resolution slips need manual correction. OCR compares several enhanced versions and always asks you to verify.</p><label class="purchase-upload" for="f" style="display:flex;align-items:center;justify-content:center;gap:12px;min-height:120px;padding:22px;border:2px dashed #a879ff;border-radius:18px;background:#a879ff12;cursor:pointer;font-weight:800">📤 Click here to upload / take a bill photo<input type="file" id="f" accept="image/jpeg,image/png,image/webp" capture="environment" style="display:none"></label><p id="fileName" class="muted">No purchase bill selected yet.</p><h3>2. Set default selling margin</h3>${inp('mg','Suggested margin %','number','35')}<small>You can edit each product's selling price after OCR reads the bill.</small><div id="pr"></div></div>`;rows=[];$('f').onchange=()=>{const f=$('f').files[0];$('fileName').textContent=f?'Selected: '+f.name:'No purchase bill selected yet.';if(f)readInv()}}};
function saveSet(){try{localStorage.size=$('dsz').value}catch(e){}send('/shop',val(SET.map(x=>x[0]))).then(o=>{if(o){draw();toast('Settings saved ✓')}})}
const sb=saveBill;saveBill=async function(){const n=D.bills.length;await sb();if(D.bills.length>n&&D.shop.autoprint=='on')setTimeout(print,600)};
addEventListener('keydown',e=>{if(e.key=='F4'&&$('scan')){e.preventDefault();$('scan').focus()}});
function parseInv(text){const out=[];for(const line of text.split('\n')){if(/total|gst|invoice|date|phone|amount|qty/i.test(line))continue;
 const m=line.trim().replace(/[|₹]/g,' ').replace(/(\d),(?=\d{3})/g,'$1').match(/^(?:\d{1,3}[.)]?\s+)?(.*?[A-Za-z].*?)\s+(?:\d{4,8}\s+)?(\d+(?:\.\d+)?)\s*(?:pcs?|nos|sets?|mtr)?\s+(\d+(?:\.\d+)?)(?:\s+\d+(?:\.\d+)?)?$/i);
 if(m)out.push({name:m[1].trim(),qty:+m[2],cost:+m[3]})}return out}
function rowsUI(){$('pr').innerHTML=table(['Item','Qty','Cost','Selling price',''],rows.map((r,i)=>[...['name','qty','cost','price'].map(k=>`<input value="${E(r[k]??'')}" onchange="rows[${i}].${k}=this.value">`),btn('✕',`rows.splice(${i},1);rowsUI()`)]))+btn('+ Add line','rows.push({name:"",qty:1,cost:0,price:0});rowsUI()')+(rows.length?btn('Checked, add to stock','addRows()','go'):'')}
function addRows(){send('/purchase',{rows}).then(o=>{if(o){toast('Stock added ✓');tab='Stock';draw()}})}
readInv=async function(){const f=$('f').files[0];if(!f)return;$('pr').textContent='Reading... the first time takes a while';
 try{if(!window.Tesseract)await new Promise((ok,no)=>{const s=document.createElement('script');s.src='https://cdn.jsdelivr.net/npm/tesseract.js@5.1.1/dist/tesseract.min.js';s.onload=ok;s.onerror=no;document.head.append(s)});
  const{data}=await Tesseract.recognize(f,'eng');rows=parseInv(data.text).map(r=>({...r,price:Math.ceil(r.cost*(1+(+$('mg').value||0)/100))}));rowsUI();if(!rows.length)toast('No lines found, add them by hand')}
 catch(e){$('pr').textContent='Scan failed. Check the internet and the photo.'}};
Object.assign(SIZES,{'58×40 mm':[58,8,40],'80×80 mm':[80,10,80],'80×200 mm':[80,11,200],'100×100 mm':[100,11,100],'100×150 mm':[100,11,150],'3×5 inch':[76,10,127],'4×6 inch':[102,11,152]});
// Invoice line: find three numbers where qty x price = amount, so column order stays reliable
parseInv=function(text){const out=[];for(let line of text.split('\n')){line=line.replace(/[|\[\]{}₹_]/g,' ').replace(/(\d),(?=\d{3})/g,'$1').replace(/(\d)\.(?!\d)/g,'$1 ').replace(/\s+/g,' ').trim();
 if(/total|invoice|gstin|phone|date|amount in|reference/i.test(line))continue;
 const gst=+((line.match(/(\d{1,2}(?:\.\d+)?)\s*%/)||[])[1]||0),n=[...line.matchAll(/(?<![\w.])\d+(?:\.\d+)?(?![\w.%])/g)].map(m=>({v:+m[0],t:m[0],at:m.index}));
 for(let i=0;i+2<n.length;i++){const[q,p,a]=[n[i],n[i+1],n[i+2]];if(!q.v||!p.v||Math.abs(q.v*p.v-a.v)>1)continue;
  const h=n[i-1]&&/^(\d{4}|\d{6}|\d{8})$/.test(n[i-1].t)?n[i-1]:null;
  const name=line.slice(0,(h||q).at).replace(/^\d{1,3}\s*[.,)]?\s+/,'').replace(/[\s!:;~\-]+$/,'').trim();
  if(/[A-Za-z]{2}/.test(name))out.push({name,hsn:h?h.t:'',qty:q.v,cost:p.v,gst});break}}
 return out};
// remove table borders before reading, they confuse OCR
async function clean(f){const b=await createImageBitmap(f),z=Math.min(3,Math.max(1,2800/b.width)),c=document.createElement('canvas');c.width=b.width*z;c.height=b.height*z;
 const x=c.getContext('2d');x.drawImage(b,0,0,c.width,c.height);const im=x.getImageData(0,0,c.width,c.height),d=im.data,W=c.width,H=c.height,dark=new Uint8Array(W*H),kill=new Uint8Array(W*H);
 for(let i=0;i<W*H;i++)dark[i]=(d[4*i]*.3+d[4*i+1]*.6+d[4*i+2]*.1)<150;
 const run=(len,outer,inner,at)=>{for(let a=0;a<outer;a++){let s=0;for(let k=0;k<=inner;k++){if(k<inner&&dark[at(a,k)])continue;if(k-s>len)for(let m=s;m<k;m++)kill[at(a,m)]=1;s=k+1}}};
 run(80*z,H,W,(y,k)=>y*W+k);run(30*z,W,H,(col,k)=>k*W+col);
 for(let i=0;i<W*H;i++){const v=kill[i]||!dark[i]?255:0;d[4*i]=d[4*i+1]=d[4*i+2]=v}x.putImageData(im,0,0);return c}
let purchaseOCRText='',purchaseOCRConfidence=0;
async function makeScanVariants(file){
 const bmp=await createImageBitmap(file),scale=Math.min(3.2,Math.max(1.6,3000/bmp.width));
 const w=Math.round(bmp.width*scale),h=Math.round(bmp.height*scale),out=[];
 for(const mode of ['gray','contrast','threshold']){
  const c=document.createElement('canvas');c.width=w;c.height=h;const x=c.getContext('2d',{willReadFrequently:true});
  x.fillStyle='#fff';x.fillRect(0,0,w,h);x.drawImage(bmp,0,0,w,h);
  const im=x.getImageData(0,0,w,h),d=im.data;
  for(let p=0;p<d.length;p+=4){
   let v=.299*d[p]+.587*d[p+1]+.114*d[p+2];
   if(mode==='contrast')v=Math.max(0,Math.min(255,(v-128)*1.65+128));
   if(mode==='threshold')v=v>168?255:0;
   d[p]=d[p+1]=d[p+2]=v;
  }
  x.putImageData(im,0,0);out.push(c);
 }
 return out;
}
function parseInvoiceLines(text){
 const out=[],seen=new Set();
 const lines=text.split(/\r?\n/).map(s=>s.replace(/[|[\]{}₹]/g,' ').replace(/(\d),(?=\d{3})/g,'$1').replace(/\s+/g,' ').trim()).filter(Boolean);
 for(const line of lines){
  if(/^(total|grand total|sub.?total|taxable|cgst|sgst|igst|round.?off|discount|invoice|bill no|date|gstin|phone|address|amount in words)/i.test(line))continue;
  const nums=[...line.matchAll(/(?<![A-Za-z])\d+(?:\.\d{1,2})?/g)].map(m=>({v:+m[0],at:m.index,raw:m[0]}));
  if(nums.length<2)continue;
  // Prefer explicit quantity × rate = line amount; do not guess if arithmetic doesn't reconcile.
  let pick=null;
  for(let a=0;a<nums.length-2;a++){
   for(let b=a+1;b<nums.length-1;b++){
    for(let c=b+1;c<nums.length;c++){
     const q=nums[a].v,rate=nums[b].v,amt=nums[c].v;
     if(q>0&&rate>0&&Math.abs(q*rate-amt)<=Math.max(1.5,amt*.012)){pick={q,rate,amt,first:a};break}
    }if(pick)break;
   }if(pick)break;
  }
  let name='',qty=1,cost=0,hsn='';
  if(pick){
   qty=pick.q;cost=pick.rate;
   const before=line.slice(0,nums[pick.first].at).trim();
   const hm=before.match(/\b(\d{4,8})\b/);if(hm)hsn=hm[1];
   name=before.replace(/^\s*\d+[.)-]?\s*/,'').replace(/\b\d{4,8}\b/g,'').trim();
  }else{
   // Fallback: item description + quantity + rate. Marked for human confirmation below.
   const last=nums.slice(-2);qty=last[0].v;cost=last[1].v;
   const before=line.slice(0,last[0].at).trim();
   const hm=before.match(/\b(\d{4,8})\b/);if(hm)hsn=hm[1];
   name=before.replace(/^\s*\d+[.)-]?\s*/,'').replace(/\b\d{4,8}\b/g,'').trim();
  }
  name=name.replace(/[\s:;,.~-]+$/,'').trim();
  if(!/[A-Za-z]{2}/.test(name)||qty<=0||cost<=0||name.length<2)continue;
  const key=(name+'|'+qty+'|'+cost).toLowerCase();if(seen.has(key))continue;seen.add(key);
  const gst=+((line.match(/(\d{1,2}(?:\.\d+)?)\s*%/)||[])[1]||0);
  out.push({name,hsn,qty,cost,gst,price:Math.ceil(cost*(1+(+$('mg')?.value||0)/100)),_review:!pick});
 }
 return out;
}
readInv=async function(){
 const f=$('f').files[0];if(!f)return;
 if(f.size>15*1024*1024){$('pr').textContent='File is over 15 MB. Please choose a smaller or compressed photo.';return}
 $('pr').innerHTML='<b>Preparing bill…</b><p>Improving clarity, straightening is recommended. We will compare multiple OCR passes. Keep this page open.</p>';
 try{
  if(!window.Tesseract)await new Promise((ok,no)=>{const s=document.createElement('script');s.src='https://cdn.jsdelivr.net/npm/tesseract.js@5.1.1/dist/tesseract.min.js';s.onload=ok;s.onerror=()=>no(Error('OCR engine could not load. Check internet.'));document.head.append(s)});
  const worker=await Tesseract.createWorker('eng');let best={text:'',confidence:0,rows:[]};
  const variants=await makeScanVariants(f);
  for(let vi=0;vi<variants.length;vi++){
   $('pr').innerHTML=`<b>Reading bill… ${vi+1}/${variants.length}</b><p>Analysing different image enhancements for better recognition.</p>`;
   for(const psm of ['6','11']){
    await worker.setParameters({tessedit_pageseg_mode:psm,preserve_interword_spaces:'1'});
    const res=await worker.recognize(variants[vi]);
    const txt=res.data.text||'',conf=+res.data.confidence||0,parsed=parseInvoiceLines(txt);
    const score=parsed.length*20+conf;
    if(score>best.score||!best.text)best={text:txt,confidence:conf,rows:parsed,score};
   }
  }
  // One original-image pass helps with faded/low-contrast bills.
  await worker.setParameters({tessedit_pageseg_mode:'6',preserve_interword_spaces:'1'});
  const orig=await worker.recognize(f),orows=parseInvoiceLines(orig.data.text||'');
  if(orows.length*20+(+orig.data.confidence||0)>(best.score||0))best={text:orig.data.text||'',confidence:+orig.data.confidence||0,rows:orows,score:orows.length*20+(+orig.data.confidence||0)};
  await worker.terminate();
  purchaseOCRText=best.text;purchaseOCRConfidence=best.confidence;
  rows=best.rows;
  rowsUI();
  if(!rows.length)toast('No reliable product rows found. Use Add line and enter details manually.');
 }catch(e){$('pr').innerHTML='<b>Scan could not complete.</b><p>'+E(e.message||'Check internet and try a sharper photo.')+'</p><button onclick="readInv()">Try scan again</button>'}
};
rowsUI=function(){
 const F=['name','hsn','qty','cost','gst','price'];
 $('pr').innerHTML=`<div class="scan-review"><b>Scan review</b><p>OCR confidence: ${purchaseOCRConfidence.toFixed(0)}%. Please compare every line with the original bill. No OCR system can guarantee exact reading on every print, photo or handwritten parcha.</p><p>Rows marked ⚠ need extra checking.</p></div>`+
 table(['Product name','HSN','Qty','Purchase price','GST %','Selling price',''],rows.map((r,i)=>[...F.map(k=>`<input style="width:${k=='name'?220:85}px" value="${E(r[k]??'')}" onchange="rows[${i}].${k}=this.value">`),btn('✕',`rows.splice(${i},1);rowsUI()`)]).map((r,i)=>{if(rows[i]._review)r[0]='⚠ '+r[0];return r}))+
 `<p>${rows.length} lines. Taxable ${R(sum(rows,r=>r.qty*r.cost))}, with GST ${R(sum(rows,r=>r.qty*r.cost*(1+(+r.gst||0)/100)))}. Compare these figures with your invoice total before saving.</p>`+
 btn('+ Add line','rows.push({name:"",hsn:"",qty:1,cost:0,gst:0,price:0});rowsUI()')+
 (rows.length?btn('Checked, add to stock','addRows()','go'):'')+
 `<details style="margin-top:16px"><summary>View OCR text captured from the bill</summary><pre style="white-space:pre-wrap;max-height:300px;overflow:auto">${E(purchaseOCRText||'No text captured')}</pre></details>`;
};
// scanner: more frames, fewer formats, native detector when the browser has one
startFast=function(){const F=window.Html5QrcodeSupportedFormats;return{experimentalFeatures:{useBarCodeDetectorIfSupported:true},...(F?{formatsToSupport:[F.CODE_128,F.EAN_13,F.EAN_8,F.UPC_A,F.CODE_39]}:{})}};
// recover account
const au=authScreen;authScreen=function(has){au(has);if(!has)return;$('uid').placeholder='Seller/Staff ID or mobile number';
 $('v').insertAdjacentHTML('beforeend','<br>'+btn('Show password',"$('password').type=$('password').type=='password'?'text':'password'")+btn('Forgot ID or password?','forgot()'));
 $('password').onkeydown=e=>{if(e.key=='Enter')$('ok').click()}};
function forgot(){$('v').innerHTML='<h2>Recover account</h2><p>Owner: use your mobile number and recovery code. Staff: ask the owner to reset it from the Staff page.</p>'+inp('contact','Mobile number')+inp('code','Recovery code')+inp('password','New password (8+)','password')+btn('Reset','recover()','go')+btn('Back','location.reload()')}
async function recover(){const r=await post('/recover',val(['contact','code','password']));if(r){alert('Your ID: '+r.uid+'\nNew recovery code (write it down): '+r.code);location.reload()}}
async function newCode(){const r=await post('/newcode',{});if(r)alert('Recovery code (write it down, shown once): '+r)}
async function resetStaff(uid){const p=prompt('New password for '+uid+' (8+ characters)');if(p&&await post('/resetstaff',{uid,password:p}))toast('Password changed')}
// more settings
SET.push(['accent','Theme colour',['Gold','Green','Pink','Blue','Orange']],['text','Text size',['Normal','Large','Extra large']],['tiles','Item tiles on bill screen',['on','off']],['confirm','Ask before saving a bill',['off','on']],['hsn','Show HSN on bill',['on','off']],['sign','Signature line on bill',['off','on']]);
const COL={Gold:'#f2a900',Green:'#19b36b',Pink:'#ff4d94',Blue:'#2f9bff',Orange:'#ff7a1a'};
const d8=draw;draw=function(){const S=D.shop;document.body.style.setProperty('--gold',COL[S.accent]||COL.Gold);document.body.style.zoom={Large:1.1,'Extra large':1.22}[S.text]||1;d8();
 if(tab=='Settings')$('v').insertAdjacentHTML('beforeend','<h3>Account</h3>'+btn('Create recovery code','newCode()'));
 if(tab=='Staff')document.querySelectorAll('#v table tr').forEach((tr,i)=>{const u=D.users[i-1];if(u&&u.role=='staff')tr.cells[3].insertAdjacentHTML('afterbegin',btn('Reset password',`resetStaff('${u.uid}')`))});
 if(tab=='Bill'){if(S.tiles=='off')$('tiles').hidden=true;const t=live().filter(b=>b.day==D.today),h=new Date().getHours();
  $('v').insertAdjacentHTML('afterbegin',`<div class="hero"><div><b>${h<12?'Good morning':h<17?'Good afternoon':'Good evening'}, ${E(D.me.name)} 👋</b><small>${dmy(D.today)}</small></div><div><b>${R(sum(t,b=>b.total))}</b><small>${D.me.role=='staff'?'your sales':'sales'} today · ${t.length} bills</small></div></div>`)}};
const sh=show;show=function(id){sh(id);const S=D.shop;if(S.hsn=='off')$('inv').querySelectorAll('tr').forEach(r=>r.cells[1].remove());if(S.sign=='on')$('inv').insertAdjacentHTML('beforeend','<p style="text-align:right;margin-top:40px">____________<br>Authorised signatory</p>')};
const s8=saveBill;saveBill=async function(){if(D.shop.confirm=='on'&&cart.length&&!confirm('Save this bill for '+R(total())+'?'))return;await s8()};
function tone(f,at){const a=beep.a||(beep.a=new AudioContext()),o=a.createOscillator(),g=a.createGain(),t=a.currentTime+at;a.resume();g.gain.value=.15;o.type='square';o.frequency.value=f;o.connect(g).connect(a.destination);o.start(t);o.stop(t+.11)}
beep=function(){if(D.shop.beep!='off')try{tone(1200,0)}catch(e){}};
const errBeep=()=>{if(D.shop.beep!='off')try{tone(300,0);tone(300,.2)}catch(e){}};
const a9=add;add=function(code){if(!D.items.some(i=>i.barcode==code||i.name.toLowerCase()==code.toLowerCase()))errBeep();a9(code)};
function words(n){const o=' One Two Three Four Five Six Seven Eight Nine Ten Eleven Twelve Thirteen Fourteen Fifteen Sixteen Seventeen Eighteen Nineteen'.split(' '),t='  Twenty Thirty Forty Fifty Sixty Seventy Eighty Ninety'.split(' ');
 const two=x=>x<20?o[x]:t[x/10|0]+(x%10?' '+o[x%10]:''),w=x=>[[1e7,'Crore'],[1e5,'Lakh'],[1e3,'Thousand'],[100,'Hundred']].reduce((s,[v,l])=>{if(x>=v){s+=(v==1e7?w(x/v|0):two(x/v|0))+' '+l+' ';x%=v}return s},'')+two(x);
 const p=Math.round(n*100),r=p/100|0;return ('Rupees '+(w(r).trim()||'Zero')+(p%100?' and '+two(p%100)+' Paise':'')+' Only').replace(/\s+/g,' ')}
// invoice: every value on one line, font shrinks until it fits
function fit(){const v=$('inv');if(!v)return;const t=v.querySelector('table');v.style.fontSize='';v.classList.toggle('narrow',v.offsetWidth<420);
 const cs=getComputedStyle(v),room=v.clientWidth-parseFloat(cs.paddingLeft)-parseFloat(cs.paddingRight);let f=parseFloat(cs.fontSize);while(t.offsetWidth>room+1&&f>5)v.style.fontSize=(f-=.5)+'px'}
const s9=show;show=function(id){s9(id);const v=$('inv'),b=D.bills.find(x=>x.id==id),t=v.querySelector('table'),H=[...t.rows[0].cells].map(c=>c.textContent),h=H.indexOf('HSN'),g=H.indexOf('GST');
 [...t.rows].forEach((r,n)=>{[h,g].forEach(i=>{if(i>0)r.cells[i].classList.add('opt')});if(n)r.cells[0].insertAdjacentHTML('beforeend',`<small class="sub">${h>0?'HSN '+r.cells[h].innerHTML+' · ':''}GST ${r.cells[g].innerHTML}</small>`)});
 t.insertAdjacentHTML('afterend',`<p><i>${words(b.total)}</i></p>`);$('sz').addEventListener('change',fit);$('cw').addEventListener('input',fit);fit()};
onbeforeprint=fit;
// print size can be chosen on the bill screen too
function sizeBox(){let z='A4',w=100,h=200;try{z=localStorage.size||z;w=localStorage.cw||w;h=localStorage.ch||h}catch(e){}
 return `<div class="psize">Print size <select id="bsz">${opt(Object.keys(SIZES),z)}</select><span id="bc" ${z=='Custom'?'':'hidden'}> <input id="bw" type="number" value="${w}" style="width:80px" aria-label="width mm"> × <input id="bh" type="number" value="${h}" style="width:80px" aria-label="height mm"> mm</span></div>`}
function keepSize(){try{localStorage.size=$('bsz').value;localStorage.cw=$('bw').value;localStorage.ch=$('bh').value}catch(e){}$('bc').hidden=$('bsz').value!='Custom'}
// hold and resume bills
let held=[];try{held=JSON.parse(localStorage.held||'[]')}catch(e){}
const keepHeld=()=>{try{localStorage.held=JSON.stringify(held)}catch(e){}};
function hold(){if(!cart.length)return toast('Bill is empty');held.push({cu:$('cu').value,ph:$('ph').value,cart});cart=[];$('cu').value=$('ph').value='';keepHeld();draw()}
function resume(i){if(cart.length)return toast('Save or hold the current bill first');const h=held.splice(i,1)[0];cart=h.cart;keepHeld();draw();$('cu').value=h.cu;$('ph').value=h.ph}
function repeat(id){cart=JSON.parse(D.bills.find(b=>b.id==id).lines).map(l=>{const i=D.items.find(x=>x.id==l.id);return i&&{id:i.id,name:i.name,qty:l.qty,rate:i.price,gst:i.gst}}).filter(Boolean);tab='Bill';draw()}
const s10=show;show=function(id){s10(id);$('inv').nextElementSibling.insertAdjacentHTML('beforeend',btn('Repeat this bill',`repeat(${id})`))};
// owner tools
const since=n=>{const d=new Date(D.today+'T00:00:00Z');d.setUTCDate(d.getUTCDate()-n);return d.toISOString().slice(0,10)};
const sold=days=>{const m={};live().filter(b=>b.day>since(days)).forEach(b=>JSON.parse(b.lines).forEach(l=>{const x=m[l.id]||(m[l.id]={q:0,s:0});x.q+=l.qty;x.s+=l.qty*l.rate}));return m};
function customers(){const m={};live().forEach(b=>{const k=b.phone||b.customer;if(!k)return;const c=m[k]||(m[k]={name:b.customer,phone:b.phone,n:0,s:0,due:0,last:''});c.n++;c.s+=b.total;c.due+=b.total-b.paid;if(b.day>c.last)c.last=b.day});return Object.values(m).sort((a,b)=>b.due-a.due||b.s-a.s)}
function remind(i){const c=customers()[i],p=c.phone.replace(/\D/g,'');open(`https://wa.me/${p.length==10?'91'+p:p}?text=`+encodeURIComponent(`Dear ${c.name||'customer'}, ${R(c.due)} is pending at ${D.shop.name||'our shop'}. Kindly pay. Thank you.`))}
function reorder(){const m=sold(30);return D.items.map(i=>({i,need:Math.ceil(Math.max((m[i.id]?.q||0)/2,+D.shop.low||3)-i.stock)})).filter(x=>x.need>0)}
function orderText(){open('https://wa.me/?text='+encodeURIComponent('Order:\n'+reorder().map(x=>`${x.i.name} x ${x.need}`).join('\n')))}
async function bulk(){const p=+$('bp').value;if(!p||p<=-90||!confirm(`Change ALL selling prices by ${p}%?`))return;for(const i of [...D.items])if(!await send('/item',{...i,price:Math.round(i.price*(1+p/100)*100)/100}))break;draw();toast('Prices updated')}
function backupData(){const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify({shop:D.shop,items:D.items,bills:D.bills,expenses:D.expenses},null,1)]));a.download='backup-'+D.today+'.json';a.click()}
function insights(){const days=[...Array(14)].map((_,i)=>since(13-i)),val=days.map(d=>sum(live().filter(b=>b.day==d),b=>b.total)),max=Math.max(...val,1),m=sold(30),t=live().filter(b=>b.day==D.today),modes={};
 t.forEach(b=>modes[b.mode]=(modes[b.mode]||0)+b.paid);
 return `<h2>Insights</h2><h3>Sales, last 14 days</h3><div class="chart">${days.map((d,i)=>`<div title="${dmy(d)}: ${R(val[i])}"><i style="height:${val[i]/max*100}%"></i><small>${d.slice(8)}</small></div>`).join('')}</div>
 <h3>Day closing (bills made today)</h3>`+table(['Mode','Collected'],Object.entries(modes).map(([k,v])=>[E(k),R(v)]).concat([['Unpaid',R(sum(t,b=>b.total-b.paid))]]))+btn('Print day closing','print()')+
 '<h3>Reorder list</h3>'+table(['Item','Stock','Order qty'],reorder().map(x=>[E(x.i.name),x.i.stock,x.need]))+btn('Send on WhatsApp','orderText()','go')+
 '<h3>Item profit, last 30 days</h3>'+table(['Item','Sold','Sales','Profit'],D.items.filter(i=>m[i.id]).sort((a,b)=>m[b.id].s-m[a.id].s).map(i=>[E(i.name),m[i.id].q,R(m[i.id].s),R(m[i.id].s-m[i.id].q*i.cost)]))+
 '<h3>Not sold in 30 days</h3>'+table(['Item','Stock','Money stuck'],D.items.filter(i=>!m[i.id]&&i.stock>0).map(i=>[E(i.name),i.stock,R(i.stock*i.cost)]))+
 '<h3>Tools</h3>Change all prices by % '+inp('bp','e.g. 5 or -10','number')+btn('Apply','bulk()')+btn('Download data backup','backupData()')}
Object.assign(ICON,{Customers:'🤝',Insights:'💡'});
const n9=nav;nav=function(){n9();if(D.me.role=='staff')return;const n=document.querySelector('nav'),small=n.querySelector('small');['Customers','Insights'].forEach(x=>{small.insertAdjacentHTML('beforebegin',btn(x,`tab='${x}';draw()`,tab==x?'on':''));small.previousElementSibling.dataset.i=ICON[x]})};
const d9=draw;draw=function(){d9();const v=$('v');
 if(tab=='Customers')v.innerHTML='<h2>Customers</h2>'+table(['Name','Phone','Bills','Total','Due','Last visit',''],customers().map((c,i)=>[E(c.name),E(c.phone),c.n,R(c.s),R(c.due),dmy(c.last),c.due>0.01&&c.phone?btn('Remind',`remind(${i})`):'']));
 if(tab=='Insights')v.innerHTML=insights();
 if(tab=='Bill'){$('t').insertAdjacentHTML('beforebegin',sizeBox());$('bsz').onchange=$('bw').oninput=$('bh').oninput=keepSize;
  $('v').insertAdjacentHTML('beforeend',btn('Hold bill','hold()')+held.map((h,i)=>btn(`▶ ${E(h.cu||'Held')} (${h.cart.length})`,`resume(${i})`)).join(''));
  $('ph').onchange=()=>{const b=D.bills.find(x=>x.phone&&x.phone==$('ph').value);if(b&&!$('cu').value){$('cu').value=b.customer;toast('Customer found: '+b.customer)}}}};
// all sign up details are required (GSTIN and logo only if you have them)
const au9=authScreen;authScreen=function(has){au9(has);if(has)return;['name','surname','contact','address','password'].forEach(k=>{const el=$(k);if(el)el.placeholder+=' *'});if($('contact'))$('contact').type='tel'};
SET.push(['support','Allow Anamay Commerce support to view this shop',['off','on']]);
const n10=nav;nav=function(){n10();document.querySelectorAll('nav button').forEach(b=>{if(b.textContent=='Purchase scan')b.remove()})};
const d10=draw;draw=function(){d10();if(tab=='Settings')$('v').insertAdjacentHTML('beforeend','<h3>Support access history</h3>'+((D.shop.supportlog||[]).map(E).join('<br>')||'Nobody from support has opened this shop.'))};
const au10=authScreen;authScreen=function(has,multi){au10(has);if(has&&multi)$('v').insertAdjacentHTML('beforeend',btn('Create a new shop account','au10(false);au9x()'))};
// sign-up screen for another shop, with the same required-field checks
function au9x(){['name','surname','contact','address','shop','saddress','password'].forEach(k=>$(k).placeholder+=' *');const go=$('ok').onclick;$('ok').onclick=()=>{const miss=['name','surname','contact','address','shop','saddress','password'].find(k=>!$(k).value.trim());if(miss)return alert('Please fill all details marked *');go()}}
// BUSINESS OS 2.0 premium modules (additive to the original application)
const baseNav20=nav;
nav=function(){baseNav20();const n=document.querySelector('nav');const extras=D.me.role==='staff'?[]:[['Purchases','🧾'],['Suppliers','🚚'],['Customers','👤'],['Stock Ledger','📚'],['Activity Log','🛡️']];extras.forEach(([t,ic])=>{if(![...n.querySelectorAll('button')].some(b=>b.textContent===t))n.insertAdjacentHTML('beforeend',`<button class="${tab===t?'on':''}" onclick="tab='${t}';draw()" data-i="${ic}">${t}</button>`)});};
const baseDraw20=draw;
draw=function(){baseDraw20();const v=$('v');
 if(tab==='Purchases'){
  v.innerHTML=`<div class="hero"><div><b>Purchase Management</b><small>Record supplier invoices and update inventory automatically.</small></div><div>Business OS 2.0</div></div><div class="panel20"><h3>New purchase entry</h3><div class="grid20">${inp('psupplier','Supplier name')}${inp('pinvoice','Supplier invoice no.')}${inp('pname','Product name')}${inp('phsn','HSN')}${inp('pqty','Quantity','number','1')}${inp('pcost','Purchase rate','number','0')}${inp('pgst','GST %','number','5')}${inp('pprice','Selling price','number','0')}</div>${btn('Add line','addPurchaseLine20()') }<div id="purchaseDraft20"></div><p>${btn('Save purchase & update stock','savePurchase20()','go')}</p></div><h3>Purchase register</h3>${table(['Purchase','Date','Supplier','Invoice','Taxable','GST','Total'],(D.purchases||[]).map(x=>[x.id,dmy(x.day),E(x.supplier_name),E(x.invoice_no),R(x.taxable),R(x.gst),R(x.total)]))}`;
  window.purchaseDraft20=window.purchaseDraft20||[];renderPurchaseDraft20();
 }
 if(tab==='Suppliers'){
  v.innerHTML=`<div class="hero"><div><b>Supplier Directory</b><small>Maintain vendor contacts and GST details.</small></div></div><div class="grid20">${inp('sname','Supplier / vendor name')}${inp('scontact','Contact person')}${inp('sphone','Phone')}${inp('sgstin','GSTIN')}${inp('saddress','Address')}${inp('sopening','Opening balance','number','0')}</div>${btn('Save supplier','saveSupplier20()','go')}<div id="supplierList20"></div>`;
  $('supplierList20').innerHTML=table(['Name','Contact','Phone','GSTIN','Address','Opening balance'],(D.suppliers||[]).map(x=>[E(x.name),E(x.contact),E(x.phone),E(x.gstin),E(x.address),R(x.opening_balance)]));
 }
 if(tab==='Customers'){
  const cs=D.customers||[];v.innerHTML=`<div class="hero"><div><b>Customer Relationship Management</b><small>Customer directory, sales history and outstanding balances.</small></div></div><div class="panel20"><h3>Add customer</h3><div class="grid20">${inp('cname20','Customer name')}${inp('cphone20','Phone')}${inp('cemail20','Email')}${inp('caddress20','Address')}</div>${btn('Save customer','saveCustomer20()','go')}</div><div class="cards"><div>Customers<b>${cs.length}</b></div><div>Outstanding<b>${R(sum(live(),b=>b.total-b.paid))}</b></div></div>${table(['Customer','Phone','Bills','Sales','Outstanding'],cs.map(x=>{const bs=live().filter(b=>(x.phone&&b.phone===x.phone)||(!x.phone&&b.customer===x.name));return[E(x.name),E(x.phone),bs.length,R(sum(bs,b=>b.total)),R(sum(bs,b=>b.total-b.paid))]}))}`;
 }
 if(tab==='Stock Ledger'){
  v.innerHTML=`<div class="hero"><div><b>Stock Movement Ledger</b><small>Purchases, sales and manual adjustments in one timeline.</small></div></div><div class="grid20"> <select id="adjitem">${D.items.map(i=>`<option value="${i.id}">${E(i.name)} — stock ${i.stock}</option>`).join('')}</select>${inp('adjqty','Adjustment quantity (+/-)','number')}${inp('adjnote','Reason / reference')}</div>${btn('Post stock adjustment','adjustStock20()','go')}<div style="overflow:auto">${table(['Date','Item','Movement','Quantity','Reference','Note'],(D.stock_moves||[]).map(x=>[dmy(x.day),E(x.item_name),E(x.movement),x.qty,E(x.reference),E(x.note)]))}</div>`;
 }
 if(tab==='Activity Log'){v.innerHTML=`<div class="hero"><div><b>Security & Activity Log</b><small>Recent operational actions recorded in this shop.</small></div></div>${table(['Date','User','Action','Details'],(D.audit_logs||[]).map(x=>[dmy(x.day),E(x.user),E(x.action),E(x.detail)]))}`;}
};
window.purchaseDraft20=[];
function renderPurchaseDraft20(){const el=$('purchaseDraft20');if(!el)return;el.innerHTML=table(['Product','Qty','Cost','GST','Selling price',''],window.purchaseDraft20.map((x,i)=>[E(x.name),x.qty,R(x.cost),x.gst+'%',R(x.price),btn('Remove',`window.purchaseDraft20.splice(${i},1);renderPurchaseDraft20()`)]));}
function addPurchaseLine20(){const name=$('pname').value.trim();if(!name)return alert('Enter product name');window.purchaseDraft20.push({name,hsn:$('phsn').value,qty:+$('pqty').value,cost:+$('pcost').value,gst:+$('pgst').value,price:+$('pprice').value});renderPurchaseDraft20();}
async function savePurchase20(){if(!window.purchaseDraft20.length)return alert('Add purchase lines first');const ok=await send('/purchase',{supplier_name:$('psupplier').value,invoice_no:$('pinvoice').value,rows:window.purchaseDraft20});if(ok){window.purchaseDraft20=[];toast('Purchase saved and stock updated');draw()}}
async function saveSupplier20(){const ok=await send('/supplier',{name:$('sname').value,contact:$('scontact').value,phone:$('sphone').value,gstin:$('sgstin').value,address:$('saddress').value,opening_balance:$('sopening').value});if(ok){toast('Supplier saved');draw()}}
async function saveCustomer20(){const ok=await send('/customer',{name:$('cname20').value,phone:$('cphone20').value,email:$('cemail20').value,address:$('caddress20').value});if(ok){toast('Customer saved');draw()}}
async function adjustStock20(){const ok=await send('/adjust',{id:$('adjitem').value,qty:$('adjqty').value,note:$('adjnote').value});if(ok){toast('Stock adjustment posted');draw()}}

/* DEMO MODE: client-side sample data only; every write request is blocked. */
let demoMode=false;
function enterDemo(){
 demoMode=true;
 const day=new Date().toISOString().slice(0,10),yesterday=new Date(Date.now()-86400000).toISOString().slice(0,10);
 D={
  me:{uid:'DEMO1',name:'Demo Owner',contact:'9999999999',role:'owner'},
  today:day,
  shop:{name:'ANAMAY Demo Store',address:'Demo Market, India',phone:'9999999999',gstin:'09ABCDE1234F1Z5',defgst:5,defpay:'Full',defmode:'Cash',accent:'Orange',tiles:'on',confirm:'off',hsn:'on',sign:'off',upi:'demo@upi',note:'This is sample demo data only.'},
  items:[
   {id:1,name:'Cotton Kurti',barcode:'890100000001',price:699,cost:360,stock:24,hsn:'6204',gst:5},
   {id:2,name:'Printed Saree',barcode:'890100000002',price:1199,cost:650,stock:16,hsn:' saree',gst:5},
   {id:3,name:'Men Shirt',barcode:'890100000003',price:799,cost:420,stock:31,hsn:'6205',gst:5},
   {id:4,name:'3 Piece Suit',barcode:'890100000004',price:1499,cost:820,stock:9,hsn:'6204',gst:5}
  ],
  bills:[
   {id:1004,day:day,time:'11:42 AM',customer:'Rahul Sharma',phone:'9876543210',lines:JSON.stringify([{id:3,name:'Men Shirt',hsn:'6205',qty:2,rate:799,gst:5}]),gst:5,total:1677.9,paid:1677.9,profit:758,discount:0,mode:'UPI',tax:'CGST/SGST',cancelled:0,staff:'Demo Owner (DEMO1)'},
   {id:1003,day:yesterday,time:'04:18 PM',customer:'Priya Verma',phone:'9876501234',lines:JSON.stringify([{id:1,name:'Cotton Kurti',hsn:'6204',qty:1,rate:699,gst:5}]),gst:5,total:733.95,paid:400,profit:339,discount:0,mode:'Cash',tax:'CGST/SGST',cancelled:0,staff:'Demo Owner (DEMO1)'}
  ],
  expenses:[{id:1,day:day,what:'Shop rent',amount:500},{id:2,day:yesterday,what:'Packaging',amount:120}],
  users:[{uid:'DEMO1',name:'Demo Owner',contact:'9999999999',role:'owner'}],
  suppliers:[{id:1,name:'Demo Textile Supplier',phone:'9999999999',contact:'Demo Sales',gstin:'09ABCDE1234F1Z5',address:'Textile Market, India',opening_balance:0}],
  purchases:[{id:501,day:yesterday,supplier_id:1,supplier_name:'Demo Textile Supplier',invoice_no:'DEMO-501',taxable:10100,gst:505,total:10605,paid:10605}],
  customers:[{id:1,name:'Rahul Sharma',phone:'9876543210',email:'rahul@example.com',address:'Demo City'},{id:2,name:'Priya Verma',phone:'9876501234',email:'priya@example.com',address:'Demo City'}],
  stock_moves:[{id:1,day:yesterday,item_id:1,item_name:'Cotton Kurti',movement:'PURCHASE',qty:20,reference:'PUR-501',note:'Demo opening stock'}],
  audit_logs:[{id:1,day:day,user:'Demo Owner',action:'Demo session opened',detail:'Sample data'}]
 };
 tab='Dashboard';cart=[];q='';document.body.classList.remove('auth-mode');draw();
 toast('Demo mode: changes will not be saved');
}
const authBeforeDemo=authScreen;
authScreen=function(has){
 authBeforeDemo(has);
 const host=$('v');
 if(!host)return;
 const panel=host.querySelector('.auth-form')||host;
 if(panel.querySelector('#demoEntry'))return;
 const wrap=document.createElement('div');
 wrap.id='demoEntryWrap';
 wrap.style.cssText='display:block;width:100%;margin:18px 0 10px;position:relative;z-index:20;clear:both';
 wrap.innerHTML=`<button id="demoEntry" type="button" style="display:block!important;visibility:visible!important;opacity:1!important;width:100%;min-height:54px;padding:16px 18px;border-radius:14px;font-size:16px;font-weight:900;letter-spacing:.5px;color:#24170d!important;border:1px solid #ffd2a2!important;background:linear-gradient(100deg,#e9781d,#ff9d3d 60%,#ffc477)!important;box-shadow:0 8px 28px #ec801f55;cursor:pointer">⚡ OPEN DEMO VIEW — NO ACCOUNT NEEDED</button><p style="display:block!important;text-align:center;margin:9px 0 0;font-size:12px;opacity:.85">Explore instantly · No login · No signup · No shop setup</p>`;
 panel.appendChild(wrap);
 $('demoEntry').addEventListener('click',function(e){e.preventDefault();e.stopPropagation();enterDemo()});
};
const sendBeforeDemo=send;
send=async function(path,body){
 if(demoMode){toast('Demo only — changes are not saved');return false}
 return sendBeforeDemo(path,body);
};
const navBeforeDemo=nav;
nav=function(){navBeforeDemo();if(demoMode){const n=document.querySelector('nav');n.insertAdjacentHTML('afterbegin','<div style="padding:8px 12px;margin:8px;border-radius:10px;background:#ffb86b22;color:#ffcf8e;font-weight:800">DEMO MODE · NO DATA SAVED</div>');n.insertAdjacentHTML('beforeend',btn('Exit demo','location.reload()'))}};


/* ===== ANAMAY COMMERCE BUSINESS OS 2.3: SMART WORKSPACE ===== */
COL.Pink='#ff8a1f';COL.Orange='#ff8a1f';COL.Gold='#ff8a1f';COL.Blue='#17436d';COL.Green='#3b9b79';
const accentSetting23=SET.find(x=>x[0]==='accent');if(accentSetting23)accentSetting23[2]=['Orange','Amber','Copper','Graphite'];COL.Amber='#ffb765';COL.Copper='#d46c21';COL.Graphite='#4b4035';
let purchaseMeta23={supplier:'',invoice:'',date:'',gstin:'',grand:''};
let cashFloat23=0;
const money23=n=>'₹'+(Number(n)||0).toLocaleString('en-IN',{minimumFractionDigits:2,maximumFractionDigits:2});
const safeDate23=d=>{try{return new Date(d+'T00:00:00').toLocaleDateString('en-IN')}catch(e){return d||'—'}};
const ageDays23=d=>Math.max(0,Math.floor((new Date(D.today+'T00:00:00')-new Date((d||D.today)+'T00:00:00'))/86400000));
const live23=()=>live().filter(b=>!b.cancelled);
function marginHint23(cost){cost=Number(cost)||0;if(Math.abs(cost-500)<.005)return null;return cost<500?35:28}
function suggestedSell23(cost){const m=marginHint23(cost);return m===null?0:Math.ceil(cost*(1+m/100))}
function parseInvoiceMeta23(text){
 const lines=String(text||'').split(/\r?\n/).map(x=>x.trim()).filter(Boolean),all=String(text||'');
 const invoice=(all.match(/invoice\s*(?:no\.?|number|#)\s*[:#-]?\s*([A-Z0-9][A-Z0-9./_-]{2,})/i)||[])[1]||'';
 const date=(all.match(/(?:invoice\s*)?date\s*[:#-]?\s*(\d{1,2}[/-]\d{1,2}[/-]\d{2,4})/i)||[])[1]||'';
 const gstins=[...all.matchAll(/\b[0-9O][0-9A-Z]{13,14}\b/gi)].map(m=>m[0].replace(/O/g,'0').toUpperCase());
 let supplier='';const ix=lines.findIndex(x=>/supplier\s*\(?seller\)?\s*details/i.test(x));
 if(ix>=0){for(let j=ix+1;j<Math.min(lines.length,ix+5);j++){const v=lines[j].replace(/^[|\s]+/,'').trim();if(v&&!/buyer|gstin|phone|email|address|details/i.test(v)&&/[A-Za-z]{3}/.test(v)){supplier=v.split(/\s+ANAMAY\s+COMMERCE/i)[0].trim();break}}}
 const totalLine=all.match(/(?:grand\s*total|net\s*amount|invoice\s*value|total\s*payable)\s*[:=|\-]?\s*(?:₹|rs\.?\s*)?([0-9,]+(?:\.\d{1,2})?)/i);
 const grand=totalLine?Number(totalLine[1].replace(/,/g,'')):'';
 return {supplier,invoice,date,gstin:gstins[0]||'',grand};
}
function parseInvoiceLines(text){
 const out=[],seen=new Set();
 const lines=String(text||'').split(/\r?\n/).map(x=>x.replace(/[|\[\]{}₹]/g,' ').replace(/\s+/g,' ').trim()).filter(Boolean);
 const unitRE=/\b(pcs?|pieces?|nos?\.?|sets?|mtrs?|meters?|metres?|kgs?|grams?|pairs?|boxes?|units?|dozens?)\b/i;
 const skipRE=/^(?:total|grand total|sub.?total|taxable|cgst|sgst|igst|round.?off|discount|invoice|bill no|invoice date|date|gstin|phone|address|amount in words|terms|payment status|payment mode|s\.no|sno|description|product description|hsn code)/i;
 const cleanNum=x=>Number(String(x).replace(/,/g,'').replace(/[Oo]/g,'0'));
 for(let raw of lines){
  if(skipRE.test(raw)||/(?:gstin|phone|email|invoice|invoice date|buyer|seller|supplier|address|grand\s*total|total taxable|cgst|sgst|igst|terms|payment status|payment mode)/i.test(raw)||/amount in words|total taxable|grand total|tax amount/i.test(raw))continue;
  let line=raw.replace(/[₹]/g,' ').replace(/\s+/g,' ').trim();
  // OCR sometimes reads the serial number as a short alphabetic token (e.g. "a5").
  line=line.replace(/^\s*(?:\d{1,3}|[a-z]{1,2}\d{1,3})[.)-]?\s+(?=[A-Za-z])/i,'');
  const percent=[...line.matchAll(/(\d{1,2}(?:\.\d{1,2})?)\s*%/g)].map(m=>Number(m[1]));
  const gst=percent.length?percent[0]:0;
  const hMatches=[...line.matchAll(/\b(\d{4,8})\b/g)];
  let hsnMatch=null;
  for(const h of hMatches){const before=line.slice(0,h.index);if(/[A-Za-z]{2}/.test(before)&&h[1].length>=4){hsnMatch=h;break}}
  let hsn=hsnMatch?hsnMatch[1]:'';
  let name='',qty=0,cost=0,confidence=0,source='';
  const extractTokens=(start)=>[...line.slice(start).matchAll(/(\d[\d,]*(?:\.\d{1,2})?)(\s*%)?/g)].map(m=>({v:cleanNum(m[1]),pct:!!m[2]?.trim(),at:start+m.index,raw:m[1]})).filter(t=>Number.isFinite(t.v));
  if(hsnMatch){
   name=line.slice(0,hsnMatch.index).replace(/[\s:;,.~-]+$/,'').trim();
   // A short OCR token left in front of a proper product name is usually a damaged S.No.
   name=name.replace(/^(?:[a-z]{1,3}\d{1,3}|[a-z]{1,3})\s+(?=[A-Z])/,'').trim();
   const afterStart=hsnMatch.index+hsnMatch[0].length,unit=line.slice(afterStart).match(unitRE);
   const tokens=extractTokens(afterStart).filter(t=>!t.pct);
   if(unit){
    const unitAt=afterStart+unit.index;
    const beforeUnit=tokens.filter(t=>t.at<unitAt),afterUnit=tokens.filter(t=>t.at>unitAt);
    if(beforeUnit.length){
     // Layout A: HSN → Qty → UOM → Rate → Taxable amount.
     qty=beforeUnit[beforeUnit.length-1].v;
     if(afterUnit.length>=2){cost=afterUnit[0].v;const taxable=afterUnit[1].v;confidence=Math.abs(qty*cost-taxable)<=Math.max(3,taxable*.035)?.95:.48}
     else if(afterUnit.length){cost=afterUnit[0].v;confidence=.45;source='qty × unit rate only; verify line total'}
    }else if(afterUnit.length>=3){
     // Layout B: HSN → UOM → Qty → Rate → Taxable amount.
     qty=afterUnit[0].v;cost=afterUnit[1].v;const taxable=afterUnit[2].v;
     confidence=Math.abs(qty*cost-taxable)<=Math.max(3,taxable*.035)?.95:.48;
    }else if(afterUnit.length===2){
     // Ambiguous two-number row: prefer Qty + Rate when the first value is
     // a plausible small quantity; otherwise infer quantity from Rate/Taxable.
     const a=afterUnit[0].v,b=afterUnit[1].v;
     if(a>0&&a<=100&&b>=a){qty=a;cost=b;confidence=.42;source='quantity and rate detected; verify line total'}
     else if(a>0&&b>0&&Math.abs(b/a-Math.round(b/a))<.03){cost=a;qty=Math.round(b/a);confidence=.68;source='qty inferred from taxable ÷ rate'}
     else{qty=a;cost=b;confidence=.35;source='ambiguous two-number row; verify'}
    }else if(afterUnit.length){qty=1;cost=afterUnit[0].v;confidence=.30;source='single rate detected; verify quantity'}
   }else{
    // Some printers omit the unit word. Look for the QTY × RATE = TAXABLE sequence.
    let pick=null;
    for(let a=0;a<tokens.length-2;a++)for(let b=a+1;b<tokens.length-1;b++)for(let c=b+1;c<tokens.length;c++){
     const q=tokens[a].v,r=tokens[b].v,amt=tokens[c].v;
     if(q>0&&q<=10000&&r>0&&amt>0&&Math.abs(q*r-amt)<=Math.max(3,amt*.035)){const score=(c===tokens.length-1?4:0)+(q<=500?2:0)-(a*.15);if(!pick||score>pick.score)pick={q,r,score}}
    }
    if(pick){qty=pick.q;cost=pick.r;confidence=.9}else if(tokens.length>=2){cost=tokens[0].v;const taxable=tokens[1].v;if(cost>0&&taxable>0&&Math.abs(taxable/cost-Math.round(taxable/cost))<.03){qty=Math.round(taxable/cost);confidence=.68;source='qty inferred from taxable ÷ rate'}}
   }
  }else{
   // Fallback for invoices without HSN: find an arithmetic-consistent QTY × RATE = TAXABLE triplet.
   const tokens=extractTokens(0).filter(t=>!t.pct);let pick=null;
   for(let a=0;a<tokens.length-2;a++)for(let b=a+1;b<tokens.length-1;b++)for(let c=b+1;c<tokens.length;c++){
    const q=tokens[a].v,r=tokens[b].v,amt=tokens[c].v;
    if(q>0&&q<=10000&&r>0&&amt>0&&Math.abs(q*r-amt)<=Math.max(3,amt*.035)){
     const before=line.slice(0,tokens[a].at).replace(/^[\s\d.)-]+/,'').trim();if(!/[A-Za-z]{2}/.test(before))continue;
     const score=(c===tokens.length-1?5:0)+(q<=500?2:0)-a*.2;if(!pick||score>pick.score)pick={q,r,score,name:before};
    }
   }
   if(pick){qty=pick.q;cost=pick.r;name=pick.name;confidence=.83}
   else continue;
  }
  name=name.replace(/^[\s\d.)-]+/,'').replace(/[\s:;,.~-]+$/,'').trim();
  if(!/[A-Za-z]{2}/.test(name)||name.length<2||qty<=0||cost<=0||cost>1e8)continue;
  if(name.length>90)name=name.slice(0,90).trim();
  const key=(name+'|'+qty+'|'+cost).toLowerCase();if(seen.has(key))continue;seen.add(key);
  const mark=marginHint23(cost),price=mark===null?0:Math.ceil(cost*(1+mark/100));
  out.push({name,hsn,qty,cost,gst,price,_confidence:confidence,_review:confidence<.85||mark===null,_source:source});
 }
 return out;
}
function purchaseTotal23(){return rows.reduce((a,r)=>a+(Number(r.qty)||0)*(Number(r.cost)||0)*(1+(Number(r.gst)||0)/100),0)}
rowsUI=function(){
 const el=$('pr');if(!el)return;
 const computed=purchaseTotal23(),stated=Number($('scanGrand')?.value||0),difference=stated?computed-stated:0;
 const rowHTML=rows.map((r,i)=>`<div class="scan-row">
  <input class="scan-product" aria-label="Product name" value="${E(r.name||'')}" onchange="rows[${i}].name=this.value;rowsUI()" placeholder="Product name">
  <input aria-label="HSN" value="${E(r.hsn||'')}" onchange="rows[${i}].hsn=this.value" placeholder="HSN">
  <input aria-label="Quantity" type="number" step="0.001" value="${E(r.qty??1)}" onchange="rows[${i}].qty=+this.value;rowsUI()" placeholder="Qty">
  <input aria-label="Purchase rate" type="number" step="0.01" value="${E(r.cost??0)}" onchange="rows[${i}].cost=+this.value;rows[${i}].price=suggestedSell23(+this.value);rowsUI()" placeholder="Rate">
  <input aria-label="GST percent" type="number" step="0.01" value="${E(r.gst??0)}" onchange="rows[${i}].gst=+this.value;rowsUI()" placeholder="GST %">
  <input aria-label="Selling price" type="number" step="0.01" value="${E(r.price??0)}" onchange="rows[${i}].price=+this.value" placeholder="Sell price">
  <button type="button" title="Remove row" onclick="rows.splice(${i},1);rowsUI()">✕</button>
  <small class="scan-flag ${r._review?'':'scan-good'}">${r._review?'⚠ VERIFY':'✓ MATCHED'} ${r._source?' · '+E(r._source):''}</small>
 </div>`).join('');
 el.innerHTML=`<div class="scan-warn"><b>Human verification is required.</b> OCR reads what it can see; it does not understand an invoice like an accountant. Confirm every product, HSN, quantity, purchase rate and GST against the original photo. Rows marked VERIFY need extra attention.</div>
  <div class="scan-summary"><div>OCR text confidence<b>${purchaseOCRConfidence.toFixed(0)}%</b></div><div>Product rows<b>${rows.length}</b></div><div>Calculated invoice total<b>${money23(computed)}</b></div><div>Supplier grand total<b>${stated?money23(stated):'Not detected'}</b></div></div>
  ${stated&&Math.abs(difference)>Math.max(5,stated*.02)?`<div class="scan-warn">⚠ Calculated total differs from the printed grand total by ${money23(Math.abs(difference))}. Recheck missing/incorrect rows, GST and quantities before saving.</div>`:''}
  <div class="scan-row-head"><span>Product</span><span>HSN</span><span>Qty</span><span>Purchase rate</span><span>GST %</span><span>Selling price</span><span>Remove</span></div>
  ${rowHTML||'<p>No product lines confidently detected. Use “Add product line” and type the invoice details manually.</p>'}
  <div class="feature-panel"><b>Suggested pricing rule</b><p>Auto suggestion uses 35% markup below ₹500 and 28% above ₹500. Exactly ₹500 is deliberately left blank for manual pricing.</p><button type="button" onclick="rows.push({name:'',hsn:'',qty:1,cost:0,gst:0,price:0,_review:true});rowsUI()">＋ Add product line</button> <button type="button" onclick="recheckScan23()">↻ Recheck OCR</button> ${rows.length?btn('APPROVE ROWS & UPDATE STOCK','addRows()','go'):''}</div>
  <details><summary>Open raw OCR text for troubleshooting</summary><pre style="white-space:pre-wrap;max-height:300px;overflow:auto">${E(purchaseOCRText||'No OCR text captured')}</pre></details>`;
};
function recheckScan23(){if($('f')?.files?.[0])readInv()}
readInv=async function(){
 const f=$('f')?.files?.[0];if(!f)return;
 if(!/^image\/(jpeg|png|webp)$/i.test(f.type)){toast('Please upload a JPG, PNG or WebP invoice photo.');return}
 if(f.size>15*1024*1024){$('pr').textContent='File is over 15 MB. Please choose a smaller image.';return}
 $('pr').innerHTML='<div class="feature-panel"><b>Preparing invoice scan…</b><p>Improving sharpness, contrast and document readability. The app will compare different OCR layouts instead of trusting the first result.</p><div class="alert-pill">DO NOT CLOSE THIS PAGE</div></div>';
 let worker=null;
 try{
  if(!window.Tesseract)await new Promise((ok,no)=>{const sc=document.createElement('script');sc.src='https://cdn.jsdelivr.net/npm/tesseract.js@5.1.1/dist/tesseract.min.js';sc.onload=ok;sc.onerror=()=>no(Error('OCR engine could not load. Check internet access.'));document.head.append(sc)});
  worker=await Tesseract.createWorker('eng');let best={text:'',confidence:0,rows:[],score:-1};
  const variants=await makeScanVariants(f),passes=[...variants,f];
  for(let vi=0;vi<passes.length;vi++){
   $('pr').innerHTML=`<div class="feature-panel"><b>Analysing invoice ${vi+1}/${passes.length}</b><p>Comparing table-aware OCR layouts: single column, uniform block and sparse text.</p></div>`;
   for(const psm of ['4','6','11']){
    await worker.setParameters({tessedit_pageseg_mode:psm,preserve_interword_spaces:'1'});
    const result=await worker.recognize(passes[vi]);const txt=result.data.text||'',parsed=parseInvoiceLines(txt),conf=Number(result.data.confidence)||0;
    const rowQuality=parsed.reduce((a,r)=>a+(r._confidence||0),0);
    const score=parsed.length*35+rowQuality*12+conf*.16;
    if(score>best.score)best={text:txt,confidence:conf,rows:parsed,score};
   }
  }
  purchaseOCRText=best.text;purchaseOCRConfidence=best.confidence;rows=best.rows;
  purchaseMeta23=parseInvoiceMeta23(best.text);
  if($('scanSupplier')&&!$('scanSupplier').value)$('scanSupplier').value=purchaseMeta23.supplier;
  if($('scanInvoice')&&!$('scanInvoice').value)$('scanInvoice').value=purchaseMeta23.invoice;
  if($('scanDate')&&!$('scanDate').value)$('scanDate').value=purchaseMeta23.date;
  if($('scanGrand')&&!$('scanGrand').value&&purchaseMeta23.grand)$('scanGrand').value=purchaseMeta23.grand;
  rowsUI();if(!rows.length)toast('No safe product rows detected. You can still add the rows manually.');
 }catch(e){$('pr').innerHTML=`<div class="scan-warn"><b>Scan could not complete.</b><p>${E(e.message||'Check internet and retry with a clearer photo.')}</p><button onclick="readInv()">Try again</button></div>`}
 finally{if(worker)try{await worker.terminate()}catch(e){}}
};
function addRows(){
 if(!rows.length)return toast('Add at least one product row first.');
 const invalid=rows.find((r)=>!String(r.name||'').trim()||!(Number(r.qty)>0)||!(Number(r.cost)>=0)||!(Number(r.price)>0)||Number(r.gst)<0||Number(r.gst)>40);
 if(invalid)return alert('Please correct every product row. Product name, positive quantity, purchase rate, selling price and GST (0–40%) are required.');
 const supplier=$('scanSupplier').value.trim(),invoice=$('scanInvoice').value.trim(),duplicate=(D.purchases||[]).find(p=>supplier&&invoice&&String(p.supplier_name||'').toLowerCase()===supplier.toLowerCase()&&String(p.invoice_no||'').toLowerCase()===invoice.toLowerCase());
 if(duplicate&&!confirm(`Possible duplicate invoice detected: Purchase #${duplicate.id} has the same supplier and invoice number. Save another copy anyway?`))return;
 const computed=purchaseTotal23(),stated=Number($('scanGrand').value||0);
 if(stated&&Math.abs(computed-stated)>Math.max(5,stated*.02)&&!confirm(`Invoice totals do not match. Calculated ${money23(computed)} vs printed ${money23(stated)}. Save only after you have checked all rows?`))return;
 if(rows.some(r=>r._review)&&!confirm('Some OCR fields need verification. Have you checked each marked row against the invoice photo?'))return;
 send('/purchase',{supplier_name:supplier,invoice_no:invoice,notes:`Invoice date: ${$('scanDate').value||'Not detected'}; Supplier GSTIN detected: ${purchaseMeta23.gstin||'Not detected'}; Printed grand total: ${stated||'Not detected'}`,rows,allow_duplicate:!!duplicate}).then(ok=>{if(ok){rows=[];purchaseMeta23={supplier:'',invoice:'',date:'',gstin:'',grand:''};toast('Purchase saved · stock updated');tab='Purchases';draw()}});
}
function purchaseScreen23(){
 const v=$('v');rows=[];purchaseMeta23={supplier:'',invoice:'',date:'',gstin:'',grand:''};
 v.innerHTML=`<div class="hero"><div><b>📸 Intelligent Purchase Scanner</b><small>Supplier invoice → product rows → verified inventory entry</small></div><div><span class="alert-pill">OCR + TABLE LAYOUT ANALYSIS</span></div></div>
  <div class="scan-layout"><div>
   <div class="feature-panel"><h3>01 · Invoice photo</h3><p>Use one clear photo. Keep all four corners inside the frame, keep the camera parallel to the paper and avoid shadows, folds and glare. Printed English invoices scan best.</p>
    <label class="scan-drop" for="f"> <span>📷<br><b>UPLOAD / TAKE PURCHASE BILL PHOTO</b><br><small>JPG · PNG · WEBP · up to 15 MB</small></span><input type="file" id="f" accept="image/jpeg,image/png,image/webp" capture="environment" style="display:none"></label>
    <p id="fileName" class="muted">No invoice selected.</p><img id="scanPreview" class="scan-preview" hidden alt="Selected invoice preview">
   </div>
   <div class="feature-panel"><h3>02 · Invoice details</h3><div class="scan-meta">${inp('scanSupplier','Supplier / seller name')}${inp('scanInvoice','Invoice number')}${inp('scanDate','Invoice date (DD/MM/YYYY)')}${inp('scanGrand','Printed grand total','number')}</div>
    <p class="muted">OCR suggestions are editable. Supplier GSTIN is retained in the purchase note when detected.</p>
   </div>
   <div class="feature-panel"><h3>03 · Selling price suggestion</h3>${inp('mg','Default markup % (manual fallback)','number','35')}<p>Automatic rule: purchase cost below ₹500 → 35% markup; above ₹500 → 28%; exactly ₹500 → manual decision.</p></div>
   <div class="feature-panel"><h3>How the scanner reads a product row</h3><details open><summary>Column mapping & accuracy tips</summary><p><b>Product description</b> → Product name</p><p><b>HSN / SAC</b> → HSN code</p><p><b>Qty + UOM</b> → Quantity (PCS, SET, NOS, etc.)</p><p><b>Rate / Unit price</b> → Purchase cost per unit, not the line total</p><p><b>GST %</b> → GST rate. Tax amount and line total are used only for cross-checks.</p><p><b>Selling price</b> → Suggested by your markup rule; supplier invoices usually do not provide your retail selling price.</p><p>Make sure the full table and its column headings are inside the photo. If a field is uncertain, edit it in the product table before approval.</p></details></div>
  </div><div><div class="feature-panel"><h3>04 · Extracted product lines</h3><p>Product, HSN, quantity, purchase rate, GST and suggested selling price will appear here. The scanner checks common invoice table layouts and flags uncertain fields.</p><div id="pr"><div class="scan-warn">Upload a supplier invoice to start. For a reliable result, compare the detected taxable value and grand total with the original bill before approving.</div></div></div></div></div>`;
 $('f').onchange=()=>{const f=$('f').files[0];$('fileName').textContent=f?`Selected: ${f.name} · ${(f.size/1024/1024).toFixed(2)} MB`:'No invoice selected.';if(f){const url=URL.createObjectURL(f);$('scanPreview').src=url;$('scanPreview').hidden=false;readInv()}};
}

/* ===== 12 practical business features ===== */
function goTab23(name){tab=name;draw()}
function moduleCard23(icon,title,desc,name){return `<button class="feature-card" onclick="goTab23('${name}')"><span class="ic">${icon}</span><strong>${title}</strong><small>${desc}</small></button>`}
function featureSection23(title,desc,cards){return `<section class="feature-section"><h3>${title}</h3><p>${desc}</p><div class="feature-grid">${cards.join('')}</div></section>`}
function dashboard23(){
 const sales=live23(),todaySales=sales.filter(b=>b.day===D.today),month=sales.filter(b=>b.day.startsWith(D.today.slice(0,7))),todayCollected=sum(todaySales,b=>b.paid),due=sum(sales,b=>b.total-b.paid),costValue=sum(D.items,i=>i.cost*i.stock),profit=sum(todaySales,b=>b.profit),low=D.items.filter(i=>i.stock<=(+D.shop.low||3));
 $('v').innerHTML=`<div class="hero"><div><small>ANAMAY COMMERCE · BUSINESS OPERATING SYSTEM 2.3</small><b>Control the shop. Grow the numbers.</b><small>${safeDate23(D.today)} · Good ${new Date().getHours()<12?'morning':new Date().getHours()<17?'afternoon':'evening'}, ${E(D.me.name||'Owner')}</small></div><div><span class="alert-pill">${demoMode?'DEMO WORKSPACE · SAFE SAMPLE DATA':'LIVE WORKSPACE'}</span></div></div>
  <div class="kpi-grid"><div class="kpi-card"><span>SALES TODAY</span><b>${money23(sum(todaySales,b=>b.total))}</b></div><div class="kpi-card"><span>THIS MONTH</span><b>${money23(sum(month,b=>b.total))}</b></div><div class="kpi-card"><span>COLLECTED TODAY</span><b>${money23(todayCollected)}</b></div><div class="kpi-card"><span>OUTSTANDING</span><b>${money23(due)}</b></div><div class="kpi-card"><span>STOCK AT COST</span><b>${money23(costValue)}</b></div><div class="kpi-card"><span>GROSS PROFIT TODAY</span><b>${money23(profit)}</b></div></div>
  ${low.length?`<div class="scan-warn"><b>⚠ ${low.length} low-stock product(s).</b> Open Smart Ops for reorder suggestions.</div>`:''}
  ${featureSection23('Sales & customer desk','Billing, collections and customer relationships in one place.',[moduleCard23('🧾','New Bill','Barcode billing, discounts, hold/resume and payment modes.','Bill'),moduleCard23('🕘','Invoice History','Find invoices, receive due payments and repeat bills.','History'),moduleCard23('🤝','Customer Loyalty','VIP, repeat, new and at-risk customer segments.','Loyalty'),moduleCard23('📊','Sales Analytics','Top products, sales trend, basket size and peak hours.','Sales Analytics')])}
  ${featureSection23('Purchase & inventory command','Supplier invoices, stock movement, reorder and price control.',[moduleCard23('📸','Smart Purchase Scan','Extract product lines from supplier bills with manual verification.','Purchase'),moduleCard23('🧾','Purchase Register','Record supplier purchases and see purchase history.','Purchases'),moduleCard23('🧠','Smart Stock Ops','Reorder radar, dead stock, ageing, stock take and margin alerts.','Smart Ops'),moduleCard23('🚚','Supplier Intel','Compare purchase rates and vendor buying history.','Supplier Intel'),moduleCard23('📚','Stock Ledger','Track every purchase, sale and manual adjustment.','Stock Ledger')])}
  ${featureSection23('Finance & owner control','Cash closing, pricing, compliance and exports.',[moduleCard23('💰','Daily Cashbook','Cash/UPI/card collection summary and shift closing.','Cashbook'),moduleCard23('🧮','Price Lab','Markup calculator and bulk price guard.','Price Lab'),moduleCard23('📈','Reports & GST','P&L, periodic sales, GST CSV and staff sales.','Reports'),moduleCard23('📦','Data Vault','Download full business backup and clean CSV exports.','Data Vault'),moduleCard23('🛡️','Activity Log','Review operational changes and audit history.','Activity Log')])}`;
}
function smartOps23(){
 const sold30=sold(30),sold60=sold(60),moves=D.stock_moves||[],today=new Date(D.today+'T00:00:00');
 const reorderRows=D.items.map(i=>{const velocity=(sold30[i.id]?.q||0)/30,lead=7,safety=Math.ceil(velocity*lead),target=Math.ceil(velocity*(lead+14)),need=Math.max(0,target-i.stock);return{i,velocity,safety,target,need}}).filter(x=>x.need>0).sort((a,b)=>b.need-a.need);
 const dead=D.items.filter(i=>i.stock>0&&!(sold30[i.id]?.q||0)).sort((a,b)=>b.cost*b.stock-a.cost*a.stock);
 const ageing=D.items.filter(i=>i.stock>0).map(i=>{const m=moves.find(x=>x.item_id===i.id),day=m?.day||'';return{i,day,age:day?ageDays23(day):null,value:i.stock*i.cost}}).sort((a,b)=>(b.age??999)-(a.age??999));
 const risky=D.items.filter(i=>i.cost>0&&(i.price<=i.cost||((i.price-i.cost)/i.price*100)<15));
 $('v').innerHTML=`<div class="hero"><div><b>🧠 Smart Stock Operations</b><small>Inventory signals based on your sales, stock and movement ledger.</small></div><span class="alert-pill">7-DAY LEAD TIME MODEL</span></div>
  <div class="kpi-grid"><div class="kpi-card"><span>REORDER ALERTS</span><b>${reorderRows.length}</b></div><div class="kpi-card"><span>DEAD STOCK ITEMS</span><b>${dead.length}</b></div><div class="kpi-card"><span>DEAD STOCK VALUE</span><b>${money23(sum(dead,x=>x.cost*x.stock))}</b></div><div class="kpi-card"><span>MARGIN RISKS</span><b>${risky.length}</b></div></div>
  <div class="feature-panel"><h3>⚡ Reorder Radar</h3><p>Uses the last 30 days’ sales pace, a 7-day replenishment lead time and a further 14-day buffer. Treat as a recommendation—not an automatic purchase order.</p>${table(['Product','On hand','Avg daily sales','Suggested buy'],reorderRows.map(x=>[E(x.i.name),x.i.stock,x.velocity.toFixed(2),`<b>${x.need}</b>`]))}</div>
  <div class="feature-panel"><h3>🧊 Dead Stock Detector</h3><p>Products with current stock but zero recorded sales in the last 30 days. “Money stuck” is estimated at current cost × stock.</p>${table(['Product','Stock','Cost value','30-day sales','Signal'],dead.map(x=>[E(x.name),x.stock,money23(x.cost*x.stock),sold30[x.id]?.q||0,'No sales']))}</div>
  <div class="feature-panel"><h3>⏳ Stock Ageing</h3>${table(['Product','Last movement','Age (days)','Stock value'],ageing.slice(0,50).map(x=>[E(x.i.name),x.day?safeDate23(x.day):'No movement recorded',x.age===null?'Unknown':x.age,money23(x.value)]))}</div>
  <div class="feature-panel"><h3>🛡️ Profit Guard</h3><p>Flags items priced at or below cost, or with less than 15% gross margin before overheads.</p>${table(['Product','Cost','Selling price','Gross margin','Alert'],risky.map(i=>[E(i.name),money23(i.cost),money23(i.price),i.price?(((i.price-i.cost)/i.price)*100).toFixed(1)+'%':'—',i.price<=i.cost?'Loss / break-even':'Low margin']))}</div>
  <div class="feature-panel"><h3>📋 Quick Stock Take</h3><p>Enter the physical quantity. The app posts only the difference to the stock ledger and keeps a reason for the adjustment.</p><div class="grid20"><select id="takeItem23">${D.items.map(i=>`<option value="${i.id}">${E(i.name)} · system stock ${i.stock}</option>`).join('')}</select>${inp('takeCount23','Physical count','number')}${inp('takeReason23','Reason / reference','text','Physical stock count')}</div>${btn('POST STOCK VARIANCE','postStockTake23()','go')}</div>`;
}
async function postStockTake23(){const i=D.items.find(x=>x.id==$('takeItem23').value),count=Number($('takeCount23').value);if(!i||!Number.isFinite(count)||count<0)return alert('Enter a valid physical stock count.');const delta=count-i.stock;if(!delta)return toast('No stock difference found.');if(!confirm(`${i.name}: system ${i.stock}, physical ${count}, adjustment ${delta>0?'+':''}${delta}. Post it?`))return;const ok=await send('/adjust',{id:i.id,qty:delta,note:$('takeReason23').value||'Physical stock count'});if(ok){toast('Stock take variance posted');draw()}}
function loyaltyRows23(){
 const map=new Map();for(const b of live23()){const key=b.phone||b.customer;if(!key)continue;const c=map.get(key)||{name:b.customer||'Customer',phone:b.phone||'',bills:0,sales:0,due:0,last:''};c.bills++;c.sales+=b.total;c.due+=b.total-b.paid;if(b.day>c.last)c.last=b.day;map.set(key,c)}
 return [...map.values()].map(c=>({...c,days:ageDays23(c.last),segment:c.bills>=4||c.sales>=10000?'VIP':c.bills>=2?'Repeat':ageDays23(c.last)>45?'At risk':'New'})).sort((a,b)=>b.sales-a.sales);
}
function whatsapp23(phone,name,due){const p=String(phone||'').replace(/\D/g,'');if(p.length<10)return toast('A valid customer mobile number is not available.');const msg=due>0?`Hello ${name||'Customer'}, ${money23(due)} is pending at ${D.shop.name||'our shop'}. Please let us know if you need the invoice copy. Thank you.`:`Hello ${name||'Customer'}, thank you for shopping with ${D.shop.name||'us'}! We appreciate your support.`;open('https://wa.me/'+(p.length===10?'91'+p:p)+'?text='+encodeURIComponent(msg))}
function loyaltyScreen23(){const a=loyaltyRows23(),groups=['VIP','Repeat','New','At risk'];$('v').innerHTML=`<div class="hero"><div><b>🤝 Customer Loyalty Desk</b><small>Simple RFM-style segments derived from invoice history—not a third-party score.</small></div></div><div class="kpi-grid">${groups.map(g=>`<div class="kpi-card"><span>${g.toUpperCase()}</span><b>${a.filter(x=>x.segment===g).length}</b></div>`).join('')}</div><div class="feature-panel"><h3>Customer relationship list</h3><p>VIP: frequent/high-value · Repeat: 2+ bills · New: one recent bill · At risk: last bill more than 45 days ago.</p>${table(['Customer','Phone','Segment','Bills','Sales','Due','Last visit','Action'],a.map(c=>[E(c.name),E(c.phone),`<span class="alert-pill">${c.segment}</span>`,c.bills,money23(c.sales),money23(c.due),safeDate23(c.last),c.phone?btn(c.due>0?'WhatsApp due':'Thank customer',`whatsapp23('${E(c.phone)}','${E(c.name)}',${c.due})`):'No phone']))}</div>`}
function cashbook23(){
 const list=live23().filter(b=>b.day===D.today),by={Cash:0,UPI:0,Card:0,Bank:0,Other:0};list.forEach(b=>by[by[b.mode]!==undefined?b.mode:'Other']+=Number(b.paid)||0);
 const exp=(D.expenses||[]).filter(e=>e.day===D.today),expense=sum(exp,e=>e.amount),cash=by.Cash,all=sum(Object.values(by),x=>x),expected=cash+cashFloat23;
 $('v').innerHTML=`<div class="hero"><div><b>💰 Daily Cashbook & Shift Close</b><small>Collection summary for ${safeDate23(D.today)}. Expected cash is calculated from recorded cash payments.</small></div></div>
  <div class="feature-panel"><h3>Opening cash float</h3><div class="grid20">${inp('cashFloatInput23','Opening cash in drawer','number',cashFloat23)}</div>${btn('Set opening float','setCashFloat23()')}</div>
  <div class="kpi-grid"><div class="kpi-card"><span>OPENING FLOAT</span><b>${money23(cashFloat23)}</b></div><div class="kpi-card"><span>CASH RECEIVED</span><b>${money23(cash)}</b></div><div class="kpi-card"><span>EXPECTED DRAWER CASH</span><b>${money23(expected)}</b></div><div class="kpi-card"><span>ALL MODE COLLECTION</span><b>${money23(all)}</b></div><div class="kpi-card"><span>EXPENSES RECORDED TODAY</span><b>${money23(expense)}</b></div><div class="kpi-card"><span>BILLS TODAY</span><b>${list.length}</b></div></div>
  <div class="feature-panel"><h3>Payment mode settlement</h3>${table(['Mode','Collected / paid'],Object.entries(by).map(([k,v])=>[k,money23(v)]))}</div>
  <div class="feature-panel"><h3>Expenses today</h3>${table(['Expense','Amount'],exp.map(e=>[E(e.what),money23(e.amount)]))}</div>
  <p class="muted">Note: Expense records are not tagged to a payment method, so this screen does not subtract all expenses from drawer cash automatically. Count the physical drawer and compare manually before closing.</p>${btn('Download day-close CSV','downloadCashClose23()','go')} ${btn('Print closing summary','print()')}`;
}
function setCashFloat23(){const n=Number($('cashFloatInput23').value);if(!Number.isFinite(n)||n<0)return alert('Opening cash must be zero or higher.');cashFloat23=n;draw();toast('Opening float updated for this session.')}
function downloadCashClose23(){const lines=[['Metric','Amount'],['Date',D.today],['Opening float',cashFloat23],['Expected cash drawer',cashFloat23+sum(live23().filter(b=>b.day===D.today&&b.mode==='Cash'),b=>b.paid)],['Total collections',sum(live23().filter(b=>b.day===D.today),b=>b.paid)],['Expenses recorded',sum((D.expenses||[]).filter(e=>e.day===D.today),e=>e.amount)]];save('ANAMAY-Cashbook-'+D.today+'.csv',lines)}
function priceLab23(){const items=D.items||[];$('v').innerHTML=`<div class="hero"><div><b>🧮 Price Lab & Margin Guard</b><small>Model your markup, selling price and GST-inclusive invoice price.</small></div></div><div class="feature-panel"><h3>Pricing calculator</h3><p>Markup is calculated on cost. GST is shown separately and is not treated as revenue.</p><div class="grid20">${inp('plCost23','Purchase cost (₹)','number','500')}${inp('plMarkup23','Markup %','number','35')}${inp('plGst23','GST %','number','5')}</div><div class="scan-summary"><div>Selling price before GST<b id="plSell23">—</b></div><div>Customer price incl. GST<b id="plFinal23">—</b></div><div>Gross profit per unit<b id="plProfit23">—</b></div><div>Gross margin<b id="plMargin23">—</b></div></div>${btn('Calculate','calcPriceLab23()','go')}</div>
  <div class="feature-panel"><h3>Suggested price for existing products</h3><p>Business rule: cost below ₹500 → 35% markup; above ₹500 → 28%; exactly ₹500 requires a manual decision.</p>${table(['Product','Cost','Current price','Suggestion','Action'],items.map(i=>{const m=marginHint23(i.cost),p=suggestedSell23(i.cost);return[E(i.name),money23(i.cost),money23(i.price),m===null?'Manual at ₹500':money23(p),m===null?'Manual':btn('Apply',`applyPrice23(${i.id},${p})`)]}))}</div>
  <div class="feature-panel"><h3>Bulk price adjustment</h3>${inp('bulkAdjust23','Change selling prices by % (e.g. 5 or -3)','number')}${btn('Preview & apply all prices','applyBulkPrice23()')}</div>`;calcPriceLab23()}
function calcPriceLab23(){const c=Number($('plCost23').value)||0,m=Number($('plMarkup23').value)||0,g=Number($('plGst23').value)||0;if(c<0||m<-90||m>1000||g<0||g>40)return;const sell=Math.ceil(c*(1+m/100)*100)/100,final=sell*(1+g/100);$('plSell23').textContent=money23(sell);$('plFinal23').textContent=money23(final);$('plProfit23').textContent=money23(sell-c);$('plMargin23').textContent=(sell?((sell-c)/sell*100):0).toFixed(1)+'%'}
async function applyPrice23(id,price){const i=D.items.find(x=>x.id===id);if(!i||!confirm(`Set ${i.name} selling price to ${money23(price)} before GST?`))return;const ok=await send('/item',{...i,price});if(ok){toast('Price updated');draw()}}
async function applyBulkPrice23(){const p=Number($('bulkAdjust23').value);if(!Number.isFinite(p)||p<=-90||p>500)return alert('Enter a valid adjustment percentage.');if(!confirm(`Apply ${p>0?'+':''}${p}% to all ${D.items.length} product selling prices?`))return;for(const i of [...D.items]){const ok=await send('/item',{...i,price:Math.round(i.price*(1+p/100)*100)/100});if(!ok)return}toast('Bulk price update complete');draw()}
function supplierIntel23(){
 const pur=D.purchases||[],lines=D.purchase_lines||[],stats=new Map();for(const p of pur){const k=p.supplier_name||'Unassigned supplier',x=stats.get(k)||{name:k,count:0,buy:0,paid:0,due:0,last:''};x.count++;x.buy+=p.total||0;x.paid+=p.paid||0;x.due+=(p.total||0)-(p.paid||0);if(p.day>x.last)x.last=p.day;stats.set(k,x)}
 const prices=new Map();for(const l of lines){const k=l.name||'Unknown',a=prices.get(k)||[];a.push(l);prices.set(k,a)}
 const priceRows=[...prices.entries()].map(([name,a])=>{const rates=a.map(x=>Number(x.cost)||0).filter(Boolean),min=Math.min(...rates),max=Math.max(...rates),latest=a[0];return{name,count:a.length,min,max,latest:latest?.cost,supplier:latest?.supplier_name,spread:max-min}}).sort((a,b)=>b.spread-a.spread);
 $('v').innerHTML=`<div class="hero"><div><b>🚚 Supplier Intelligence</b><small>Compare supplier purchase volumes, payable amounts and product rate variations.</small></div></div><div class="kpi-grid"><div class="kpi-card"><span>SUPPLIERS</span><b>${stats.size}</b></div><div class="kpi-card"><span>RECORDED PURCHASES</span><b>${pur.length}</b></div><div class="kpi-card"><span>TOTAL PURCHASE VALUE</span><b>${money23(sum(pur,p=>p.total))}</b></div><div class="kpi-card"><span>SUPPLIER DUE</span><b>${money23(sum(pur,p=>(p.total||0)-(p.paid||0)))}</b></div></div>
  <div class="feature-panel"><h3>Supplier scorecard</h3>${table(['Supplier','Invoices','Purchase value','Paid','Outstanding','Last purchase'],[...stats.values()].sort((a,b)=>b.buy-a.buy).map(x=>[E(x.name),x.count,money23(x.buy),money23(x.paid),money23(x.due),safeDate23(x.last)]))}</div>
  <div class="feature-panel"><h3>Purchase rate comparison</h3><p>Shows the recorded min/max unit cost per product in available purchase line history. Check quantity/unit consistency before comparing.</p>${table(['Product','Recorded buys','Lowest rate','Highest rate','Latest rate','Latest supplier','Rate spread'],priceRows.map(x=>[E(x.name),x.count,money23(x.min),money23(x.max),money23(x.latest),E(x.supplier||'—'),money23(x.spread)]))}</div>`;
}
function salesAnalytics23(){
 const bills=live23(),days=[...Array(14)].map((_,i)=>{const d=new Date(D.today+'T00:00:00');d.setDate(d.getDate()-(13-i));return d.toISOString().slice(0,10)}),vals=days.map(d=>sum(bills.filter(b=>b.day===d),b=>b.total)),max=Math.max(1,...vals),items={};let units=0;
 bills.forEach(b=>{JSON.parse(b.lines||'[]').forEach(l=>{const x=items[l.name]||(items[l.name]={qty:0,sales:0});x.qty+=l.qty;x.sales+=l.qty*l.rate;units+=l.qty})});
 const top=Object.entries(items).sort((a,b)=>b[1].qty-a[1].qty),hours={};bills.forEach(b=>{const h=(String(b.time||'').match(/^(\d{1,2})/)||[])[1];if(h)hours[h]=(hours[h]||0)+b.total});
 const avg=bills.length?sum(bills,b=>b.total)/bills.length:0;
 $('v').innerHTML=`<div class="hero"><div><b>📈 Sales Intelligence</b><small>14-day sales curve, product velocity, bill value and busiest recorded hour.</small></div></div><div class="kpi-grid"><div class="kpi-card"><span>BILLS IN RECORD</span><b>${bills.length}</b></div><div class="kpi-card"><span>AVERAGE BILL VALUE</span><b>${money23(avg)}</b></div><div class="kpi-card"><span>UNITS SOLD</span><b>${units}</b></div><div class="kpi-card"><span>TOP PRODUCT</span><b>${E(top[0]?.[0]||'—')}</b></div></div>
  <div class="feature-panel"><h3>Sales trend · Last 14 days</h3><div class="chart">${days.map((d,i)=>`<div title="${safeDate23(d)} · ${money23(vals[i])}"><i style="height:${Math.max(3,vals[i]/max*100)}%"></i><small>${d.slice(8)}</small></div>`).join('')}</div></div>
  <div class="feature-panel"><h3>Best-selling products</h3>${table(['Product','Units sold','Sales value'],top.map(([name,x])=>[E(name),x.qty,money23(x.sales)]))}</div>
  <div class="feature-panel"><h3>Peak invoice hour</h3>${table(['Hour','Sales value'],Object.entries(hours).sort((a,b)=>b[1]-a[1]).map(([h,v])=>[h+':00',money23(v)]))}</div>`;
}
function dataVault23(){
 const exportData={product:'ANAMAY COMMERCE Business OS',version:'2.3',exported_at:new Date().toISOString(),data:D};
 $('v').innerHTML=`<div class="hero"><div><b>📦 Data Vault</b><small>Take a local backup of your current shop data and export operational sheets.</small></div></div><div class="feature-panel"><h3>Full business backup</h3><p>Exports the data currently loaded in this workspace as JSON. Keep the downloaded file in a secure place. It does not include passwords or database internals.</p>${btn('DOWNLOAD FULL JSON BACKUP','downloadVault23()','go')}</div><div class="feature-panel"><h3>Quick exports</h3><div class="feature-grid">${btn('Stock CSV','exportCsv23("stock")')}${btn('Sales / bills CSV','exportCsv23("bills")')}${btn('Purchase register CSV','exportCsv23("purchases")')}${btn('Purchase lines CSV','exportCsv23("purchase_lines")')}${btn('Customers CSV','exportCsv23("customers")')}${btn('Suppliers CSV','exportCsv23("suppliers")')}${btn('Expenses CSV','exportCsv23("expenses")')}${btn('Stock movement CSV','exportCsv23("stock_moves")')}</div></div><div class="feature-panel"><h3>Backup checklist</h3><p>Download the JSON backup regularly. Store a second copy on a separate drive or secure cloud folder. Never share the file publicly because it contains business/customer information.</p><span class="alert-pill">LOCAL EXPORT · OWNER CONTROLLED</span></div>`;
}
function downloadVault23(){const blob=new Blob([JSON.stringify({product:'ANAMAY COMMERCE Business OS',version:'2.3',exported_at:new Date().toISOString(),data:D},null,2)],{type:'application/json'}),a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=`ANAMAY-COMMERCE-Backup-${D.today}.json`;a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)}
function exportCsv23(which){const data=D[which]||[];if(!data.length)return toast('No '+which+' data to export.');const keys=[...new Set(data.flatMap(x=>Object.keys(x)))];save('ANAMAY-'+which+'-'+D.today+'.csv',[keys,...data.map(x=>keys.map(k=>typeof x[k]==='object'?JSON.stringify(x[k]):x[k]))])}

/* Grouped, collapsible navigation so similar tools live together. */
const previousNav23=nav;
nav=function(){
 previousNav23();const n=document.querySelector('nav');if(!n||!D)return;
 const owner=D.me.role!=='staff';
 const groups=[
  ['WORKSPACE',[['Dashboard','📊'],['Bill','🧾'],['Stock','📦']]],
  ['SALES & CUSTOMERS',[['History','🕘'],...(owner?[['Customers','🤝'],['Loyalty','💎']]:[])]],
  ['PURCHASE & INVENTORY',owner?[['Purchase','📸'],['Purchases','🧾'],['Suppliers','🚚'],['Supplier Intel','📉'],['Stock Ledger','📚'],['Smart Ops','🧠']]:[['Labels','🏷️']]],
  ['FINANCE & INSIGHTS',owner?[['Expenses','💸'],['Cashbook','💰'],['Reports','📈'],['Insights','💡'],['Sales Analytics','📊'],['Price Lab','🧮']]:[['Reports','📈']]],
  ['TOOLS & CONTROL',owner?[['Labels','🏷️'],['Shop','🏪'],['Staff','👥'],['Settings','⚙️'],['Activity Log','🛡️'],['Data Vault','📦']]:[]]
 ].filter(g=>g[1].length);
 n.innerHTML=`<h1>ANAMAY<br>COMMERCE</h1>${demoMode?'<div class="demo-nav-banner">⚡ DEMO MODE<br>Sample workspace · changes are not saved</div>':''}`+
 groups.map(([title,items])=>`<details class="nav-group" ${items.some(([t])=>t===tab)?'open':''}><summary>${title}</summary>${items.map(([t,ic])=>`<button class="${tab===t?'on':''}" onclick="tab='${t}';q='';draw()" data-i="${ic}">${t}</button>`).join('')}</details>`).join('')+
 `<div class="nav-footer"><button onclick="theme()">🌓 Day / Night</button>${demoMode?btn('Exit demo','location.reload()'):''}<small>ANAMAY COMMERCE<br>Billing · Inventory · Intelligence<br>Help: Team@anamaycommerce.in</small></div>`;
};

/* Preserve the original renderer for legacy pages; upgrade selected screens. */
const previousDraw23=draw;
draw=function(){
 previousDraw23();if(!D)return;
 if(tab==='Dashboard'){dashboard23();return}
 if(tab==='Purchase'){purchaseScreen23();return}
 if(tab==='Smart Ops'){smartOps23();return}
 if(tab==='Loyalty'){loyaltyScreen23();return}
 if(tab==='Cashbook'){cashbook23();return}
 if(tab==='Price Lab'){priceLab23();return}
 if(tab==='Supplier Intel'){supplierIntel23();return}
 if(tab==='Sales Analytics'){salesAnalytics23();return}
 if(tab==='Data Vault'){dataVault23();return}
};
/* Replace the old post-form demo injection with a safe presence check. */
const authEnsureDemo23=authScreen;
authScreen=function(has,multi){try{authEnsureDemo23(has,multi)}catch(e){console.warn('Optional auth enhancement skipped:',e)}const b=$('demoEntry');if(b){b.style.display='flex';b.style.visibility='visible';b.style.opacity='1';b.type='button';b.onclick=e=>{e.preventDefault();e.stopPropagation();enterDemo()}}};
/* Demo payload contains no live database references and remains read-only. */
const oldEnterDemo23=enterDemo;
enterDemo=function(){oldEnterDemo23();D.purchase_lines=[
 {id:1,purchase_id:501,item_id:1,name:'Cotton Kurti',hsn:'6204',qty:20,cost:350,gst:5,supplier_name:'Demo Textile Supplier',day:D.today,invoice_no:'DEMO-501'},
 {id:2,purchase_id:501,item_id:2,name:'Printed Saree',hsn:'5407',qty:12,cost:620,gst:5,supplier_name:'Demo Textile Supplier',day:D.today,invoice_no:'DEMO-501'}
 ];D.stock_moves=(D.stock_moves||[]).concat([{id:2,day:D.today,item_id:2,item_name:'Printed Saree',movement:'SALE',qty:-2,reference:'BILL-1004',note:'Demo sale'}]);draw()};


/* ===== BUSINESS OS 2.4 · ADVANCED OPERATIONS SUITE =====
   Purchase OCR has been deliberately paused. These 18 modules use saved ledgers,
   transparent calculations, or owner-controlled persisted records. */
const osRecordKinds26={
  reorder:'reorder',returns:'return',warranty:'warranty',batches:'batch',tasks:'task',
  quotations:'quotation',bundles:'bundle',priceaudit:'price_audit',creditlimits:'credit_limit',
  dayclose:'day_close',promos:'promo',supplierfollowups:'supplier_followup'
};
function osRecords26(kind){return (D.os_records||[]).filter(x=>x.kind===kind).map(x=>({...x,payload:typeof x.payload==='string'?safeJSON26(x.payload):x.payload||{}}))}
function safeJSON26(v){try{return JSON.parse(v)}catch(e){return {}}}
function money26(v){return '₹'+(Number(v)||0).toLocaleString('en-IN',{minimumFractionDigits:2,maximumFractionDigits:2})}
function age26(day){if(!day)return null;const a=new Date(day+'T00:00:00'),b=new Date(D.today+'T00:00:00');return Math.max(0,Math.floor((b-a)/86400000))}
function liveBills26(){return (D.bills||[]).filter(b=>!b.cancelled)}
function saleLines26(){const m={};liveBills26().forEach(b=>{let a=[];try{a=JSON.parse(b.lines||'[]')}catch(e){}a.forEach(l=>{const k=l.id||l.name,x=m[k]||(m[k]={id:l.id,name:l.name,qty:0,sales:0,cost:0,profit:0});x.qty+=Number(l.qty)||0;x.sales+=(Number(l.qty)||0)*(Number(l.rate)||0);const it=(D.items||[]).find(i=>i.id===l.id);x.cost+=(Number(l.qty)||0)*(Number(it?.cost)||0);x.profit+=((Number(l.rate)||0)-(Number(it?.cost)||0))*(Number(l.qty)||0)})});return Object.values(m)}
async function saveRecord26(kind,title,payload,status='Open',day=D.today,id=null){if(demoMode)return toast('Demo mode is read-only. No record was saved.');const ok=await send('/os-record',{kind,title,payload,status,day,id});if(ok){toast('Record saved ✓');draw()}return ok}
async function updateRecord26(r,status){return saveRecord26(r.kind,r.title,r.payload,status,r.day,r.id)}
async function deleteRecord26(r){if(!confirm('Delete this record?'))return;const ok=await send('/os-record',{kind:r.kind,title:r.title,payload:r.payload,status:r.status,day:r.day,id:r.id,delete:true});if(ok){toast('Record deleted');draw()}}
function recordRows26(kind,extra=[]){return osRecords26(kind).map(r=>[E(r.title),E(r.day),E(r.status),...extra.map(fn=>fn(r)),btn('Delete',`deleteRecord26(${JSON.stringify(r).replace(/'/g,"&#39;")})`)])}
function pageHead26(icon,title,desc){return `<div class="hero"><div><small>ANAMAY COMMERCE · ADVANCED OPERATIONS</small><b>${icon} ${title}</b><small>${desc}</small></div><span class="alert-pill">OWNER CONTROL</span></div>`}
function featurePanel26(title,body){return `<div class="feature-panel"><h3>${title}</h3>${body}</div>`}
function featureCards26(items){return `<div class="feature-grid">${items.map(([ic,n,d,t])=>`<button class="feature-card" onclick="tab='${t}';draw()"><span class="ic">${ic}</span><strong>${n}</strong><small>${d}</small></button>`).join('')}</div>`}
function drawAdvancedHub26(){
 const modules=[
 ['🧭','Reorder Planner','Lead-time based replenishment suggestions.','Reorder Planner'],['🧊','Dead Stock & Ageing','Find dormant stock and trapped inventory value.','Dead Stock'],['🏆','ABC Analysis','Classify products by recorded sales contribution.','ABC Analysis'],['🔮','Demand Forecast','Estimate near-term demand from sales velocity.','Demand Forecast'],['⏳','Receivables Aging','Age unpaid customer invoices.','Receivables Aging'],['🧬','Customer RFM','Recency, frequency and monetary segmentation.','Customer RFM'],['↩️','Returns Desk','Track customer return requests and decisions.','Returns Desk'],['🛡️','Warranty Registry','Register serials, warranty dates and claims.','Warranty Registry'],['📦','Batch & Expiry','Track manually-entered lots and expiry dates.','Batch & Expiry'],['✅','Task & Follow-up','Create owners’ tasks, due dates and priorities.','Task Manager'],['🧾','Quotation Studio','Create and track estimates / proforma records.','Quotation Studio'],['🧩','Bundle Studio','Save product bundle recipes and price totals.','Bundle Studio'],['📝','Price Audit','Record and review product price changes.','Price Audit'],['🚦','Credit Risk','Set customer credit limits and view exposure.','Credit Risk'],['🧮','Day Closing','Save cash count and daily reconciliation.','Day Closing'],['⚖️','GST Reconciliation','Compare recorded output and input GST totals.','GST Reconciliation'],['🎯','Margin Guard','Find low-margin, loss-making or risky SKUs.','Margin Guard'],['🏷️','Promotion Simulator','Model discount offers without changing billing prices.','Promotion Simulator'],['📬','Supplier Follow-ups','Schedule and track supplier calls / pending items.','Supplier Follow-ups']
 ];
 $('v').innerHTML=pageHead26('⚡','Advanced Operations Suite','19 advanced modules built around your existing sales, purchase, stock and customer records.')+
 `<div class="kpi-grid"><div class="kpi-card"><span>ADVANCED MODULES</span><b>19</b></div><div class="kpi-card"><span>SAVED OPERATING RECORDS</span><b>${(D.os_records||[]).length}</b></div><div class="kpi-card"><span>OPEN TASKS</span><b>${osRecords26('task').filter(x=>x.status!=='Done').length}</b></div><div class="kpi-card"><span>PENDING RETURNS</span><b>${osRecords26('return').filter(x=>!['Closed','Rejected'].includes(x.status)).length}</b></div></div>`+
 featureCards26(modules)+featurePanel26('Data integrity note','<p>Operational analytics are derived from bills, stock movements, expenses and recorded purchases. Manual registries do not silently change stock or accounting ledgers. Returns need an owner decision before stock is adjusted; batch quantities are tracked separately from available stock; forecasts are estimates, not guarantees.</p>');
}
function reorderPlanner26(){
 const lead=Math.max(1,Number($('lead26')?.value||7)),buffer=Math.max(0,Number($('buffer26')?.value||7));
 const sold={};liveBills26().forEach(b=>{if(age26(b.day)>29)return;safeJSON26(b.lines||'[]').forEach(l=>{sold[l.id]=(sold[l.id]||0)+(Number(l.qty)||0)})});
 const rows=(D.items||[]).map(i=>{const avg=(sold[i.id]||0)/30,target=Math.ceil(avg*(lead+buffer)),need=Math.max(0,target-(Number(i.stock)||0));return{i,avg,target,need,value:need*(Number(i.cost)||0)}}).filter(x=>x.need>0).sort((a,b)=>b.value-a.value);
 $('v').innerHTML=pageHead26('🧭','Reorder Planner','Suggested replenishment from last 30 days’ sold quantity. Set your lead time and buffer.')+featurePanel26('Planning assumptions',`<div class="grid20">${inp('lead26','Supplier lead time · days','number','7')}${inp('buffer26','Extra stock buffer · days','number','7')}</div>${btn('Recalculate','reorderPlanner26()','go')}`)+featurePanel26('Suggested replenishment',`<p>Recommendation formula: average daily units sold × (lead time + buffer days) − current stock. This is a planning estimate, not an automatic purchase order.</p>${table(['Product','On hand','Avg/day','Target stock','Suggested units','Est. buy value','Action'],rows.map(x=>[E(x.i.name),x.i.stock,x.avg.toFixed(2),x.target,x.need,money26(x.value),btn('Save reorder draft',`saveReorder26(${x.i.id},${x.need},${x.value})`)]))}`);
}
async function saveReorder26(id,qty,value){const i=D.items.find(x=>x.id===id);if(!i)return;await saveRecord26('reorder',`Reorder · ${i.name}`,{item_id:id,product:i.name,quantity:qty,estimated_value:value},'Draft')}
function deadStock26(){
 const moves=D.stock_moves||[],sold={};liveBills26().forEach(b=>{if(age26(b.day)>59)return;safeJSON26(b.lines||'[]').forEach(l=>sold[l.id]=(sold[l.id]||0)+(Number(l.qty)||0))});
 const rows=(D.items||[]).filter(i=>i.stock>0).map(i=>{const last=moves.find(m=>m.item_id===i.id),age=last?age26(last.day):null;return{i,last,age,value:i.stock*i.cost,sales:sold[i.id]||0}}).filter(x=>x.sales===0).sort((a,b)=>b.value-a.value);
 $('v').innerHTML=pageHead26('🧊','Dead Stock & Stock Ageing','Spot stock with no recorded sales in the last 60 days and estimate capital tied up.')+featurePanel26('Dormant stock exposure',`<div class="kpi-grid"><div class="kpi-card"><span>ITEMS WITH NO SALES · 60D</span><b>${rows.length}</b></div><div class="kpi-card"><span>VALUE AT COST</span><b>${money26(rows.reduce((a,x)=>a+x.value,0))}</b></div></div>${table(['Product','Available','Cost value','Last movement','Age since movement'],rows.map(x=>[E(x.i.name),x.i.stock,money26(x.value),x.last?E(x.last.day):'No movement record',x.age===null?'Unknown':x.age+' days']))}<p>“No movement record” means the available stock ledger has no event for this item; it does not prove the item is old.</p>`);
}
function abcAnalysis26(){
 const rows=saleLines26().sort((a,b)=>b.sales-a.sales),total=rows.reduce((a,x)=>a+x.sales,0);let run=0;
 const classified=rows.map(x=>{const share=total?x.sales/total*100:0;run+=share;return{...x,share,cum:run,grade:run<=80?'A':run<=95?'B':'C'}});
 $('v').innerHTML=pageHead26('🏆','ABC Inventory Analysis','Classify products using recorded sales value contribution. A=first 80%, B=next 15%, C=remaining 5%.')+featurePanel26('ABC classification',table(['Class','Products','Sales value'],['A','B','C'].map(k=>[k,classified.filter(x=>x.grade===k).length,money26(classified.filter(x=>x.grade===k).reduce((a,x)=>a+x.sales,0))])))+featurePanel26('Product ranking',table(['Product','Units','Sales value','Contribution','Cumulative','Class'],classified.map(x=>[E(x.name),x.qty,money26(x.sales),x.share.toFixed(1)+'%',x.cum.toFixed(1)+'%',`<b>${x.grade}</b>`])));
}
function demandForecast26(){
 const days=[...Array(30)].map((_,i)=>{const d=new Date(D.today+'T00:00:00');d.setDate(d.getDate()-29+i);return d.toISOString().slice(0,10)}),by={};liveBills26().forEach(b=>{if(age26(b.day)>29)return;safeJSON26(b.lines||'[]').forEach(l=>by[l.id]=(by[l.id]||0)+(Number(l.qty)||0))});
 const rows=(D.items||[]).map(i=>{const d=(by[i.id]||0)/30;return{i,d,next7:d*7,cover:d?i.stock/d:null}}).sort((a,b)=>b.next7-a.next7);
 $('v').innerHTML=pageHead26('🔮','Demand Forecast','Simple 30-day unit velocity projected into the next 7 days. Sparse history makes estimates less reliable.')+featurePanel26('Forecast overview',table(['Product','Current stock','Sold · 30d','Avg/day','Est. next 7d demand','Stock cover'],rows.map(x=>[E(x.i.name),x.i.stock,(by[x.i.id]||0).toFixed(1),x.d.toFixed(2),x.next7.toFixed(1),x.cover===null?'No sales data':x.cover.toFixed(1)+' days'])))+featurePanel26('Method','<p>Forecast = units sold in the last 30 calendar days ÷ 30 × 7. It does not account for seasonality, promotions, stockouts, market growth or future supplier delays.</p>');
}
function receivablesAging26(){
 const buckets={'0–30 days':0,'31–60 days':0,'61–90 days':0,'90+ days':0},rows=liveBills26().filter(b=>(b.total-b.paid)>.01).map(b=>{const a=age26(b.day),due=b.total-b.paid,k=a<=30?'0–30 days':a<=60?'31–60 days':a<=90?'61–90 days':'90+ days';buckets[k]+=due;return{b,a,due}}).sort((a,b)=>b.a-a.a);
 $('v').innerHTML=pageHead26('⏳','Receivables Aging','Age unpaid customer bills from invoice date; balance is invoice total minus recorded payments.')+featurePanel26('Outstanding by age',table(['Age bucket','Outstanding'],Object.entries(buckets).map(([k,v])=>[k,money26(v)])))+featurePanel26('Open invoices',table(['Bill','Date','Customer','Invoice total','Received','Due','Age'],rows.map(x=>[`#${x.b.id}`,E(x.b.day),E(x.b.customer||'Cash'),money26(x.b.total),money26(x.b.paid),money26(x.due),x.a+' days'])));
}
function customerRfm26(){
 const rows=(D.customers||[]).map(c=>{const bs=liveBills26().filter(b=>(c.phone&&b.phone===c.phone)||(!c.phone&&b.customer===c.name));const spend=bs.reduce((a,b)=>a+(b.total||0),0),last=bs.map(b=>b.day).sort().reverse()[0],rec=last?age26(last):null;let seg=!bs.length?'No recorded bills':rec>90?'At risk':bs.length>=3&&spend>=5000?'VIP':bs.length>=2?'Repeat':'New / occasional';return{c,bs,spend,last,rec,seg}}).sort((a,b)=>b.spend-a.spend);
 $('v').innerHTML=pageHead26('🧬','Customer RFM Intelligence','Segments use recency, bill frequency and recorded spend; thresholds are simple owner-friendly rules.')+featurePanel26('Customer segments',table(['Segment','Customers'],['VIP','Repeat','New / occasional','At risk','No recorded bills'].map(k=>[k,rows.filter(x=>x.seg===k).length])))+featurePanel26('Customer portfolio',table(['Customer','Phone','Bills','Spend','Last bill','Days since','Segment'],rows.map(x=>[E(x.c.name),E(x.c.phone||'—'),x.bs.length,money26(x.spend),x.last||'—',x.rec===null?'—':x.rec,E(x.seg)])));
}
function returnsDesk26(){
 const rows=osRecords26('return');$('v').innerHTML=pageHead26('↩️','Returns & Claims Desk','Record return requests and approve/reject them manually. This register does not automatically reverse a bill or add stock.')+featurePanel26('New return request',`${inp('retBill26','Bill number')}${inp('retCustomer26','Customer name')}${inp('retPhone26','Customer phone')}${inp('retItem26','Product / SKU')}${inp('retQty26','Quantity','number','1')}${inp('retAmount26','Claim amount ₹','number','0')}<select id="retReason26"><option>Damaged</option><option>Wrong item</option><option>Size / fit issue</option><option>Quality issue</option><option>Other</option></select>${inp('retNote26','Inspection notes')}${btn('Register return','createReturn26()','go')}`)+featurePanel26('Return register',table(['Request','Date','Status','Bill','Customer','Product','Qty','Claim','Action'],rows.map(r=>[E(r.title),r.day,E(r.status),E(r.payload.bill||''),E(r.payload.customer||''),E(r.payload.item||''),r.payload.qty||'',money26(r.payload.amount),btn('Close',`closeRecord26(${r.id},'Closed')`)])));
}
async function createReturn26(){const q=Number($('retQty26').value),a=Number($('retAmount26').value);if(!$('retItem26').value.trim()||q<=0||a<0)return alert('Enter a product, positive quantity and valid claim amount.');await saveRecord26('return',`Return · ${$('retItem26').value.trim()}`,{bill:$('retBill26').value,customer:$('retCustomer26').value,phone:$('retPhone26').value,item:$('retItem26').value,qty:q,amount:a,reason:$('retReason26').value,note:$('retNote26').value})}
async function closeRecord26(id,status){const r=(D.os_records||[]).find(x=>x.id===id);if(!r)return;await updateRecord26({...r,payload:safeJSON26(r.payload)},status)}
function warrantyRegistry26(){
 const rows=osRecords26('warranty');$('v').innerHTML=pageHead26('🛡️','Warranty & Serial Registry','Manually register product serials, customer details and warranty end dates.')+featurePanel26('Register a warranty',`${inp('warSerial26','Serial / IMEI / SKU reference')}${inp('warProduct26','Product name')}${inp('warCustomer26','Customer name')}${inp('warPhone26','Customer phone')}${inp('warStart26','Warranty start','date',D.today)}${inp('warEnd26','Warranty end','date')}${inp('warNote26','Notes / proof reference')}${btn('Save warranty','saveWarranty26()','go')}`)+featurePanel26('Warranty book',table(['Serial','Product','Customer','Phone','End date','Status','Action'],rows.map(r=>{const p=r.payload,expired=p.end&&p.end<D.today;return[E(p.serial),E(p.product),E(p.customer),E(p.phone),E(p.end),expired?'Expired':p.end?'Active':'Date missing',btn('Delete',`deleteRecord26(${JSON.stringify(r).replace(/'/g,"&#39;")})`)]})));
}
async function saveWarranty26(){if(!$('warSerial26').value.trim()||!$('warProduct26').value.trim())return alert('Serial and product are required.');await saveRecord26('warranty','Warranty · '+$('warSerial26').value.trim(),{serial:$('warSerial26').value,product:$('warProduct26').value,customer:$('warCustomer26').value,phone:$('warPhone26').value,start:$('warStart26').value,end:$('warEnd26').value,note:$('warNote26').value})}
function batchExpiry26(){
 const rows=osRecords26('batch').map(r=>({...r,p:r.payload,days:r.payload.expiry?Math.ceil((new Date(r.payload.expiry+'T00:00:00')-new Date(D.today+'T00:00:00'))/86400000):null})).sort((a,b)=>(a.days??99999)-(b.days??99999));
 $('v').innerHTML=pageHead26('📦','Batch & Expiry Control','Track manually entered lots and expiry dates. This does not allocate or deduct saleable stock by batch.')+featurePanel26('Add batch / lot',`${inp('batchItem26','Product / SKU')}${inp('batchLot26','Batch / lot number')}${inp('batchQty26','Batch quantity','number','1')}${inp('batchExpiry26','Expiry date','date')}${inp('batchCost26','Unit cost','number','0')}${btn('Save batch','saveBatch26()','go')}`)+featurePanel26('Expiry register',table(['Product','Lot','Qty','Expiry','Days left','Status','Action'],rows.map(x=>[E(x.p.product),E(x.p.lot),x.p.qty||0,x.p.expiry||'—',x.days===null?'—':x.days,x.days===null?'No date':x.days<0?'Expired':x.days<=30?'Expiring soon':'OK',btn('Delete',`deleteRecord26(${JSON.stringify(x).replace(/'/g,"&#39;")})`)])));
}
async function saveBatch26(){const q=Number($('batchQty26').value),c=Number($('batchCost26').value);if(!$('batchItem26').value.trim()||q<=0||c<0)return alert('Enter product, positive quantity and valid unit cost.');await saveRecord26('batch',`Batch · ${$('batchLot26').value||$('batchItem26').value}`,{product:$('batchItem26').value,lot:$('batchLot26').value,qty:q,expiry:$('batchExpiry26').value,cost:c})}
function taskManager26(){
 const rows=osRecords26('task').sort((a,b)=>(a.payload.due||'').localeCompare(b.payload.due||''));$('v').innerHTML=pageHead26('✅','Task & Follow-up Manager','Owner task register with due dates, priorities and completion tracking.')+featurePanel26('Create task',`${inp('taskTitle26','Task title')}${inp('taskOwner26','Assigned to','text',D.me.name||'Owner')}${inp('taskDue26','Due date','date',D.today)}<select id="taskPriority26"><option>High</option><option selected>Medium</option><option>Low</option></select>${inp('taskNote26','Description / next action')}${btn('Create task','saveTask26()','go')}`)+featurePanel26('Task board',table(['Task','Due','Owner','Priority','Status','Action'],rows.map(r=>[E(r.title),r.payload.due||'—',E(r.payload.owner||''),E(r.payload.priority||''),E(r.status),r.status==='Done'?'✓':btn('Mark done',`closeRecord26(${r.id},'Done')`)])));
}
async function saveTask26(){const t=$('taskTitle26').value.trim();if(!t)return alert('Enter a task title.');await saveRecord26('task',t,{owner:$('taskOwner26').value,due:$('taskDue26').value,priority:$('taskPriority26').value,note:$('taskNote26').value})}
function quotationStudio26(){
 const rows=osRecords26('quotation');$('v').innerHTML=pageHead26('🧾','Quotation & Proforma Studio','Create an estimate record. It is not a tax invoice and does not reserve or deduct inventory.')+featurePanel26('New quotation',`${inp('quoteNo26','Quotation reference')}${inp('quoteCustomer26','Customer name')}${inp('quotePhone26','Customer phone')}${inp('quoteItems26','Items summary')}${inp('quoteQty26','Total quantity','number','1')}${inp('quoteValue26','Quoted value (before GST)','number','0')}${inp('quoteValid26','Valid until','date')}${inp('quoteNote26','Terms / notes')}${btn('Save quotation','saveQuote26()','go')}`)+featurePanel26('Quotation register',table(['Reference','Date','Customer','Summary','Value','Valid until','Status'],rows.map(r=>[E(r.title),r.day,E(r.payload.customer||''),E(r.payload.items||''),money26(r.payload.value),r.payload.valid||'—',E(r.status)])));
}
async function saveQuote26(){const v=Number($('quoteValue26').value);if(!$('quoteCustomer26').value.trim()||v<0)return alert('Enter customer and a valid quote value.');const title=$('quoteNo26').value.trim()||'Quote · '+$('quoteCustomer26').value.trim()+' · '+Date.now();await saveRecord26('quotation',title,{customer:$('quoteCustomer26').value,phone:$('quotePhone26').value,items:$('quoteItems26').value,qty:Number($('quoteQty26').value)||0,value:v,valid:$('quoteValid26').value,note:$('quoteNote26').value})}
function bundleStudio26(){
 const rows=osRecords26('bundle');$('v').innerHTML=pageHead26('🧩','Bundle & Kit Studio','Save bundle recipes and model their combined price/cost. Bundle templates do not create stock SKUs or change the billing cart.')+featurePanel26('Create bundle template',`<label>Products</label><select id="bundleIds26" multiple size="5" style="min-height:130px">${(D.items||[]).map(i=>`<option value="${i.id}">${E(i.name)} · ${money26(i.price)}</option>`).join('')}</select>${inp('bundleName26','Bundle name')}${inp('bundleQty26','Bundle quantity','number','1')}${btn('Save bundle recipe','saveBundle26()','go')}<p>Select multiple products using Ctrl / Command. The calculation uses their current individual prices and costs.</p>`)+featurePanel26('Saved recipes',table(['Bundle','Components','Combined price','Combined cost','Margin'],rows.map(r=>[E(r.title),E((r.payload.names||[]).join(' + ')),money26(r.payload.price),money26(r.payload.cost),Number(r.payload.margin||0).toFixed(1)+'%'])));
}
async function saveBundle26(){const ids=[...$('bundleIds26').selectedOptions].map(x=>Number(x.value)),items=(D.items||[]).filter(i=>ids.includes(i.id));if(!$('bundleName26').value.trim()||!items.length)return alert('Enter a bundle name and select at least one product.');const price=items.reduce((a,i)=>a+i.price,0),cost=items.reduce((a,i)=>a+i.cost,0);await saveRecord26('bundle',$('bundleName26').value,{ids,names:items.map(i=>i.name),price,cost,margin:price?(price-cost)/price*100:0,quantity:Number($('bundleQty26').value)||1})}
function priceAudit26(){const rows=osRecords26('price_audit');$('v').innerHTML=pageHead26('📝','Product Price Audit','Owner-maintained history of price changes made through the Price Lab or logged manually.')+featurePanel26('Log price decision',`<select id="paItem26">${(D.items||[]).map(i=>`<option value="${i.id}">${E(i.name)}</option>`).join('')}</select>${inp('paOld26','Previous price ₹','number')}${inp('paNew26','New price ₹','number')}${inp('paReason26','Reason for change')}${btn('Save audit entry','savePriceAudit26()','go')}`)+featurePanel26('Change history',table(['Product / reference','Date','Previous','New','Reason'],rows.map(r=>[E(r.title),r.day,money26(r.payload.old),money26(r.payload.new),E(r.payload.reason||'—')])))}
async function savePriceAudit26(){const i=D.items.find(x=>x.id===Number($('paItem26').value)),a=Number($('paOld26').value),b=Number($('paNew26').value);if(!i||a<0||b<=0)return alert('Enter valid old and new prices.');await saveRecord26('price_audit',i.name,{old:a,new:b,reason:$('paReason26').value})}
function creditRisk26(){
 const limits=osRecords26('credit_limit'),dueMap=new Map();liveBills26().forEach(b=>{const due=Math.max(0,b.total-b.paid);if(due){const k=b.phone||b.customer||'Unknown';const x=dueMap.get(k)||{key:k,name:b.customer||k,phone:b.phone||'',due:0};x.due+=due;dueMap.set(k,x)}});
 const rows=[...dueMap.values()].map(x=>{const l=limits.find(r=>r.payload.phone===x.phone||r.payload.customer===x.name),limit=Number(l?.payload.limit)||0;return{...x,limit,excess:limit?Math.max(0,x.due-limit):null}}).sort((a,b)=>b.due-a.due);
 $('v').innerHTML=pageHead26('🚦','Customer Credit Risk','Compare current unpaid bills against owner-defined credit limits. This is an alert, not a credit bureau score.')+featurePanel26('Set customer credit limit',`${inp('clName26','Customer name')}${inp('clPhone26','Customer phone')}${inp('clLimit26','Maximum outstanding ₹','number','0')}${btn('Save credit limit','saveCreditLimit26()','go')}`)+featurePanel26('Exposure monitor',table(['Customer','Phone','Outstanding','Credit limit','Utilisation / risk'],rows.map(x=>[E(x.name),E(x.phone||'—'),money26(x.due),x.limit?money26(x.limit):'Not set',x.limit?(x.excess?'Over by '+money26(x.excess):((x.due/x.limit*100).toFixed(0)+'% used')):'No limit'])));
}
async function saveCreditLimit26(){const l=Number($('clLimit26').value);if(!$('clName26').value.trim()||l<=0)return alert('Enter a customer and a positive limit.');await saveRecord26('credit_limit',$('clName26').value.trim(),{customer:$('clName26').value,phone:$('clPhone26').value,limit:l})}
function dayClosing26(){
 const saved=osRecords26('day_close'),cash=liveBills26().filter(b=>b.day===D.today&&b.mode==='Cash').reduce((a,b)=>a+(b.paid||0),0),allPaid=liveBills26().filter(b=>b.day===D.today).reduce((a,b)=>a+(b.paid||0),0);
 $('v').innerHTML=pageHead26('🧮','Daily Cash Closing','Record physical drawer cash and compare it with cash-mode collections. Expenses are not subtracted because the app does not know which were paid in cash.')+featurePanel26('Today’s reconciliation',`<div class="kpi-grid"><div class="kpi-card"><span>CASH COLLECTIONS</span><b>${money26(cash)}</b></div><div class="kpi-card"><span>ALL PAYMENT COLLECTIONS</span><b>${money26(allPaid)}</b></div></div>${inp('dcOpen26','Opening cash float ₹','number','0')}${inp('dcCount26','Physical cash counted ₹','number','0')}${inp('dcNote26','Closing notes')}${btn('Save day closing','saveDayClose26()','go')}`)+featurePanel26('Saved closings',table(['Date','Opening float','Cash collections','Expected cash','Counted','Variance','Notes'],saved.map(r=>{const p=r.payload;return[r.day,money26(p.opening),money26(p.cashSales),money26(p.expected),money26(p.counted),money26(p.variance),E(p.note||'')]})));
}
async function saveDayClose26(){const o=Number($('dcOpen26').value),c=Number($('dcCount26').value),sales=liveBills26().filter(b=>b.day===D.today&&b.mode==='Cash').reduce((a,b)=>a+(b.paid||0),0);if(o<0||c<0)return alert('Cash values cannot be negative.');const expected=o+sales;await saveRecord26('day_close','Cash closing · '+D.today,{opening:o,cashSales:sales,expected,counted:c,variance:c-expected,note:$('dcNote26').value},'Closed')}
function gstReconciliation26(){
 const output=liveBills26().reduce((a,b)=>{let lines=[];try{lines=JSON.parse(b.lines||'[]')}catch(e){}return a+lines.reduce((t,l)=>t+(Number(l.qty)||0)*(Number(l.rate)||0)*(Number(l.gst??b.gst)||0)/100,0)},0),input=(D.purchases||[]).reduce((a,p)=>a+(Number(p.gst)||0),0);
 $('v').innerHTML=pageHead26('⚖️','GST Reconciliation','Compare GST recorded on sales bills with GST entered in purchase records. This is an operational estimate, not a statutory return.')+featurePanel26('Recorded GST comparison',`<div class="kpi-grid"><div class="kpi-card"><span>OUTPUT GST · SALES</span><b>${money26(output)}</b></div><div class="kpi-card"><span>INPUT GST · PURCHASES</span><b>${money26(input)}</b></div><div class="kpi-card"><span>NET DIFFERENCE</span><b>${money26(output-input)}</b></div></div><p>Input GST here is the sum of purchase records stored in the app; output GST is estimated from bill lines. This view does not validate ITC eligibility, credit notes, reverse charge, place of supply or filing-period adjustments. Reconcile with source invoices and your tax professional before filing.</p>${btn('Download comparison CSV','save("gst-reconciliation.csv",[["Metric","Amount"],["Output GST",output.toFixed(2)],["Input GST",input.toFixed(2)],["Difference",(output-input).toFixed(2)]])','go')}`);
}
function marginGuard26(){
 const rows=(D.items||[]).map(i=>{const margin=i.price?((i.price-i.cost)/i.price*100):0,markup=i.cost?((i.price-i.cost)/i.cost*100):0;return{i,margin,markup,signal:i.price<=i.cost?'LOSS / NO PROFIT':margin<15?'LOW MARGIN':margin<25?'WATCH':'HEALTHY'}}).sort((a,b)=>a.margin-b.margin);
 $('v').innerHTML=pageHead26('🎯','Margin Guard','Inspect gross margin before overheads and GST. Uses current item cost and selling price.')+featurePanel26('Margin exposure',`<div class="kpi-grid"><div class="kpi-card"><span>LOSS / ZERO PROFIT</span><b>${rows.filter(x=>x.i.price<=x.i.cost).length}</b></div><div class="kpi-card"><span>BELOW 15% MARGIN</span><b>${rows.filter(x=>x.margin<15).length}</b></div><div class="kpi-card"><span>LOW-MARGIN STOCK VALUE</span><b>${money26(rows.filter(x=>x.margin<15).reduce((a,x)=>a+x.i.cost*x.i.stock,0))}</b></div></div>${table(['Product','Cost','Selling price','Gross profit/unit','Margin','Stock value','Signal'],rows.map(x=>[E(x.i.name),money26(x.i.cost),money26(x.i.price),money26(x.i.price-x.i.cost),x.margin.toFixed(1)+'%',money26(x.i.cost*x.i.stock),`<b>${x.signal}</b>`]))}<p>Gross margin excludes rent, salaries, shipping, payment gateway charges, discounts outside item price and other operating overhead.</p>`);
}
function promotionSimulator26(){
 $('v').innerHTML=pageHead26('🏷️','Promotion Simulator','Model discount offers and see the effect on contribution per unit. This does not change live checkout prices.')+featurePanel26('Discount scenario',`<select id="promoItem26">${(D.items||[]).map(i=>`<option value="${i.id}">${E(i.name)}</option>`).join('')}</select>${inp('promoDisc26','Discount %','number','10')}${inp('promoQty26','Expected units','number','10')}<div class="scan-summary"><div>Sale price/unit<b id="promoPrice26">—</b></div><div>Profit/unit<b id="promoProfit26">—</b></div><div>Total contribution<b id="promoTotal26">—</b></div></div>${btn('Calculate offer','calculatePromotion26()','go')} ${btn('Save scenario','savePromotion26()')}`)+featurePanel26('Saved scenarios',table(['Scenario','Date','Product','Discount','Expected units','Contribution'],osRecords26('promo').map(r=>[E(r.title),r.day,E(r.payload.product),r.payload.discount+'%',r.payload.qty,money26(r.payload.contribution)])));
}
function calculatePromotion26(){const i=D.items.find(x=>x.id===Number($('promoItem26').value));if(!i)return;const d=Number($('promoDisc26').value),q=Number($('promoQty26').value);if(d<0||d>90||q<0)return alert('Discount must be 0–90% and quantity cannot be negative.');const p=i.price*(1-d/100),u=p-i.cost;$('promoPrice26').textContent=money26(p);$('promoProfit26').textContent=money26(u);$('promoTotal26').textContent=money26(u*q)}
async function savePromotion26(){const i=D.items.find(x=>x.id===Number($('promoItem26').value)),d=Number($('promoDisc26').value),q=Number($('promoQty26').value);if(!i||d<0||d>90||q<0)return alert('Check product, discount and quantity.');const p=i.price*(1-d/100),contribution=(p-i.cost)*q;await saveRecord26('promo',`${i.name} · ${d}% offer`,{product:i.name,item_id:i.id,discount:d,qty:q,salePrice:p,contribution})}
function supplierFollowups26(){
 const rows=osRecords26('supplier_followup');$('v').innerHTML=pageHead26('📬','Supplier Follow-up Board','Track rate confirmations, dispatch promises, samples, payment and pending supplier questions.')+featurePanel26('Add supplier follow-up',`${inp('sfSupplier26','Supplier name')}${inp('sfTopic26','Follow-up subject')}${inp('sfDue26','Next follow-up date','date',D.today)}<select id="sfType26"><option>Rate confirmation</option><option>Dispatch / delivery</option><option>Payment</option><option>Quality / replacement</option><option>Sample / catalogue</option><option>Other</option></select>${inp('sfNote26','Details / next action')}${btn('Save follow-up','saveSupplierFollowup26()','go')}`)+featurePanel26('Follow-up list',table(['Supplier','Subject','Type','Next date','Status','Action'],rows.map(r=>[E(r.payload.supplier),E(r.title),E(r.payload.type),r.payload.due||'—',E(r.status),r.status==='Done'?'✓':btn('Complete',`closeRecord26(${r.id},'Done')`)])));
}
async function saveSupplierFollowup26(){if(!$('sfSupplier26').value.trim()||!$('sfTopic26').value.trim())return alert('Supplier and subject are required.');await saveRecord26('supplier_followup',$('sfTopic26').value,{supplier:$('sfSupplier26').value,due:$('sfDue26').value,type:$('sfType26').value,note:$('sfNote26').value})}

/* Wrap existing price updates to add an audit-trail entry on successful changes. */
const applyPriceBase26=applyPrice23;
applyPrice23=async function(id,price){const item=(D.items||[]).find(x=>x.id===id),old=item?Number(item.price):null;await applyPriceBase26(id,price);if(item&&old!==Number(price)&&!demoMode)await send('/os-record',{kind:'price_audit',title:item.name,day:D.today,status:'Logged',payload:{old,new:Number(price),reason:'Updated from Price Lab'}})};
/* Pause the unreliable OCR path at navigation and screen level. */
const navBeforeHold26=nav;
nav=function(){navBeforeHold26();const n=document.querySelector('nav');if(!n||!D)return;const groups=[
 ['WORKSPACE',[['Dashboard','📊'],['Bill','🧾'],['Stock','📦']]],
 ['SALES & CUSTOMERS',[['History','🕘'],['Customers','🤝'],['Loyalty','💎'],['Customer RFM','🧬'],['Receivables Aging','⏳'],['Returns Desk','↩️'],['Quotation Studio','🧾']]],
 ['PURCHASE & INVENTORY',[['Purchases','🧾'],['Purchase Scan · On Hold','⏸️'],['Suppliers','🚚'],['Supplier Intel','📉'],['Stock Ledger','📚'],['Smart Ops','🧠'],['Reorder Planner','🧭'],['Dead Stock','🧊'],['ABC Analysis','🏆'],['Demand Forecast','🔮'],['Batch & Expiry','📦'],['Warranty Registry','🛡️'],['Bundle Studio','🧩']]],
 ['FINANCE & INSIGHTS',[['Expenses','💸'],['Cashbook','💰'],['Day Closing','🧮'],['Reports','📈'],['Insights','💡'],['Sales Analytics','📊'],['Price Lab','🧮'],['Price Audit','📝'],['Margin Guard','🎯'],['Promotion Simulator','🏷️'],['Credit Risk','🚦'],['GST Reconciliation','⚖️'],['Supplier Follow-ups','📬']]],
 ['TOOLS & CONTROL',[['Task Manager','✅'],['Labels','🏷️'],['Shop','🏪'],['Staff','👥'],['Settings','⚙️'],['Activity Log','🛡️'],['Data Vault','📦'],['Advanced Suite','⚡']]]
 ];
 const staff=D.me.role==='staff';const filtered=staff?[['WORKSPACE',[['Dashboard','📊'],['Bill','🧾'],['Stock','📦'],['History','🕘'],['Reports','📈']]]]:groups;
 n.innerHTML=`<h1>ANAMAY<br>COMMERCE</h1>${demoMode?'<div class="demo-nav-banner">⚡ DEMO MODE<br>Sample workspace · changes are not saved</div>':''}`+filtered.map(([title,items])=>`<details class="nav-group" ${items.some(([t])=>t===tab)?'open':''}><summary>${title}</summary>${items.map(([t,ic])=>`<button class="${tab===t?'on':''}" onclick="tab='${t}';q='';draw()" data-i="${ic}">${t}</button>`).join('')}</details>`).join('')+`<div class="nav-footer"><button onclick="theme()">🌓 Day / Night</button>${demoMode?btn('Exit demo','location.reload()'):''}<small>ANAMAY COMMERCE<br>Advanced Business OS<br>Help: Team@anamaycommerce.in</small></div>`;
};
const drawBeforeHold26=draw;
draw=function(){if(tab==='Purchase')tab='Purchase Scan · On Hold';drawBeforeHold26();if(!D)return;
 if(tab==='Purchase Scan · On Hold'){$('v').innerHTML=pageHead26('⏸️','Purchase Scan temporarily on hold','This scanner has been disabled because extracted invoice data has not been reliable enough for safe inventory updates.')+featurePanel26('Why it is paused','<p>Purchase scanning will remain unavailable until its product-row extraction and invoice validation are rebuilt and tested against real supplier invoices. This avoids accidental stock and cost corruption.</p><span class="alert-pill">OCR DISABLED · NO STOCK WILL BE WRITTEN</span>')+featurePanel26('Use manual purchase entry for now','<p>Use the existing Purchase Register to record supplier purchases and verified product rows. Check quantities, unit rates, GST and totals against the original invoice before saving.</p>'+btn('Open Purchase Register',"tab='Purchases';draw()",'go'))+featurePanel26('Scanner status','<p>Rebuild pending: multi-format invoice layouts, row-to-column mapping, UOM handling, GST reconciliation and duplicate / total validation. No OCR upload control is available in this release.</p>');return;}
 if(tab==='Advanced Suite'){drawAdvancedHub26();return}
 if(tab==='Reorder Planner'){reorderPlanner26();return}
 if(tab==='Dead Stock'){deadStock26();return}
 if(tab==='ABC Analysis'){abcAnalysis26();return}
 if(tab==='Demand Forecast'){demandForecast26();return}
 if(tab==='Receivables Aging'){receivablesAging26();return}
 if(tab==='Customer RFM'){customerRfm26();return}
 if(tab==='Returns Desk'){returnsDesk26();return}
 if(tab==='Warranty Registry'){warrantyRegistry26();return}
 if(tab==='Batch & Expiry'){batchExpiry26();return}
 if(tab==='Task Manager'){taskManager26();return}
 if(tab==='Quotation Studio'){quotationStudio26();return}
 if(tab==='Bundle Studio'){bundleStudio26();return}
 if(tab==='Price Audit'){priceAudit26();return}
 if(tab==='Credit Risk'){creditRisk26();return}
 if(tab==='Day Closing'){dayClosing26();return}
 if(tab==='GST Reconciliation'){gstReconciliation26();return}
 if(tab==='Margin Guard'){marginGuard26();return}
 if(tab==='Promotion Simulator'){promotionSimulator26();return}
 if(tab==='Supplier Follow-ups'){supplierFollowups26();return}
 if(tab==='Stock'){const b=[...document.querySelectorAll('#v button')].find(x=>x.textContent.includes('Scan purchase bill'));if(b){b.textContent='⏸️ Purchase Scan · On Hold';b.disabled=true;b.style.opacity='.65';b.style.cursor='not-allowed';b.onclick=()=>{tab='Purchase Scan · On Hold';draw()}}}
};
const dashboardBase26=dashboard23;
dashboard23=function(){dashboardBase26();const el=$('v');if(el){el.innerHTML=el.innerHTML.replace(/Smart Purchase Scan/g,'Purchase Scan · On Hold').replace(/Extract product lines from supplier bills with manual verification\./g,'Temporarily disabled until scan accuracy is rebuilt.');el.insertAdjacentHTML('beforeend',featureSection23('Advanced command centre','New owner tools for forecasting, controls, follow-ups and business governance.',[moduleCard23('⚡','Advanced Operations Suite','Open 19 specialist tools in one place.','Advanced Suite')]))}};


/* ========== v2.5 UI and service workflows ========== */
try{if(!localStorage.getItem('theme'))localStorage.setItem('theme','night');document.body.classList.toggle('night',localStorage.getItem('theme')!=='day')}catch(e){document.body.classList.add('night')}
function theme(){const night=!document.body.classList.contains('night');document.body.classList.toggle('night',night);try{localStorage.setItem('theme',night?'night':'day')}catch(e){};updateThemeButton25()}
function updateThemeButton25(){const b=$('acThemeBtn25');if(b)b.textContent=document.body.classList.contains('night')?'☀️ Day Mode':'🌙 Night Mode'}
function removeStock26(id){const i=(D.items||[]).find(x=>x.id===id);if(!i)return;const q=Number(prompt(`Current stock of ${i.name}: ${i.stock}\nHow many units should be removed?`));if(!Number.isFinite(q)||q<=0)return toast('Enter a valid quantity.');if(q>Number(i.stock))return alert('Quantity exceeds current stock.');const note=prompt('Reason (damage, missing, personal use, correction...)','Manual stock removal');if(note===null)return;send('/adjust',{id,qty:-q,note:'Stock removed: '+note}).then(ok=>{if(ok){toast('Stock reduced and ledger updated ✓');draw()}})}
function archiveItem26(id){const i=(D.items||[]).find(x=>x.id===id);if(!i)return;if(Number(i.stock)>0)return alert('Stock must be zero before archive.');if(!confirm('Archive '+i.name+' from active inventory? Historical bills and purchase records will remain safe.'))return;send('/item-archive',{id}).then(ok=>{if(ok){toast('Product archived. History preserved.');draw()}})}
const listCore25=list;
list=function(){if(tab!=='Stock')return listCore25();const m=s=>String(s).toLowerCase().includes(q.toLowerCase());$('list').innerHTML=table(['Product','Barcode','Selling','Cost','GST %','Available stock','Actions'],(D.items||[]).filter(i=>m(i.name+' '+i.barcode)).map(i=>[E(i.name),E(i.barcode),R(i.price),R(i.cost),i.gst,`<b class="${i.stock<(+D.shop.low||3)?'due':''}">${i.stock}</b>`,D.me.role==='owner'?`<div class="stock-actions">${btn('Edit',`edit(${i.id})`)}${btn('− Remove stock',`removeStock26(${i.id})`)}${Number(i.stock)<=0.0001?btn('Archive',`archiveItem26(${i.id})`):'<small>Reduce stock to 0 to archive</small>'}</div>`:'<small>Owner-managed stock</small>']))};
const navCore25=nav;
nav=function(){navCore25();const n=document.querySelector('nav');if(!n||!D)return;const owner=D.me.role!=='staff';const groups=[
 ['WORKSPACE',[['Dashboard','📊'],['Bill','🧾'],['Stock','📦']]],
 ['SALES & CUSTOMERS',[['History','🕘'],...(owner?[['Customers','🤝'],['Loyalty','💎'],['Customer RFM','🧬'],['Receivables Aging','⏳'],['Returns Desk','↩️'],['Quotation Studio','🧾']]:[])]],
 ['PURCHASE & INVENTORY',[['Purchases','🧾'],['Purchase Scan · On Hold','⏸️'],...(owner?[['Suppliers','🚚'],['Supplier Intel','📉'],['Stock Ledger','📚'],['Smart Ops','🧠'],['Reorder Planner','🧭'],['Dead Stock','🧊'],['ABC Analysis','🏆'],['Demand Forecast','🔮'],['Batch & Expiry','📦'],['Warranty Registry','🛡️'],['Bundle Studio','🧩']]:[])]],
 ['FINANCE & INSIGHTS',owner?[['Expenses','💸'],['Cashbook','💰'],['Day Closing','🧮'],['Reports','📈'],['Insights','💡'],['Sales Analytics','📊'],['Price Lab','🧮'],['Price Audit','📝'],['Margin Guard','🎯'],['Promotion Simulator','🏷️'],['Credit Risk','🚦'],['GST Reconciliation','⚖️'],['Supplier Follow-ups','📬']]:[['Reports','📈']]],
 ['SERVICES & SUPPORT',[['Services','🚀']]],
 ['TOOLS & CONTROL',owner?[['Task Manager','✅'],['Labels','🏷️'],['Shop','🏪'],['Staff','👥'],['Settings','⚙️'],['Activity Log','🛡️'],['Data Vault','📦'],['Advanced Suite','⚡']]:[['Labels','🏷️']]]
 ];
 const granted=D.subscription?.features||['Dashboard','Bill','Stock','History','Reports','Services','Labels','Shop'];const hasFeature=t=>granted.includes('ALL')||granted.includes(t)||(t==='Settings'&&granted.includes('Shop'));groups.forEach(g=>g[1]=g[1].filter(([t])=>hasFeature(t)));const visible=groups.filter(g=>g[1].length);n.innerHTML=`<h1>${E(D.shop.name||'My Shop')}</h1><small style="display:block;color:#ffc184;margin:0 8px 12px">ANAMAY COMMERCE BILLING OS</small><small class="plan-tag25">${E(D.subscription?.plan||'Free')} PLAN · ${E(D.subscription?.status||'')}</small>${demoMode?'<div class="demo-nav-banner">⚡ DEMO MODE<br>Sample workspace · changes are not saved</div>':''}`+visible.map(([title,items])=>`<details class="nav-group" ${items.some(([t])=>t===tab)?'open':''}><summary>${title}</summary>${items.map(([t,ic])=>`<button class="${tab===t?'on':''}" onclick="tab='${t}';q='';draw()" data-i="${ic}">${t}</button>`).join('')}</details>`).join('')+`<div class="nav-footer">${demoMode?btn('Exit demo','location.reload()'):''}<small>ANAMAY COMMERCE<br>Billing OS · Services<br>Plan upgrades: Team@anamaycommerce.in<br>Help: Team@anamaycommerce.in</small></div>`;
};
function servicesScreen25(){const req=(D.os_records||[]).filter(x=>x.kind==='service_request').map(x=>({...x,payload:typeof x.payload==='string'?safeJSON26(x.payload):x.payload||{}}));
 $('v').innerHTML=pageHead26('🚀','ANAMAY COMMERCE Services','Business services for your shop. Submit a request and our executive team will follow up.')+
 `<div class="service-grid25">
 <section class="service-card25"><div class="service-icon25">🚚</div><h2>Book Shipment</h2><p>Request courier pickup and delivery assistance through ANAMAY COMMERCE logistics desk.</p><div class="service-form25"><h3>Product details</h3>${inp('shipProduct25','Product / goods description')}${inp('shipQty25','Quantity / packages','number','1')}<div class="two25">${inp('shipWeight25','Approx. weight (kg)','number')}${inp('shipValue25','Declared goods value ₹','number')}</div><h3>Pickup details</h3>${inp('shipPickupName25','Pickup contact name')}${inp('shipPickupPhone25','Pickup mobile','tel')}${inp('shipPickupPin25','Pickup PIN code','text')}<textarea id="shipPickupAddress25" placeholder="Pickup full address"></textarea><h3>Delivery details</h3>${inp('shipReceiver25','Receiver name')}${inp('shipReceiverPhone25','Receiver mobile','tel')}${inp('shipDeliveryPin25','Delivery PIN code','text')}<textarea id="shipDeliveryAddress25" placeholder="Delivery full address"></textarea><textarea id="shipNotes25" placeholder="Special handling / shipment notes"></textarea>${btn('SEND SHIPMENT REQUEST','submitService25("shipment")','go')}</div></section>
 <section class="service-card25"><div class="service-icon25">🛍️</div><h2>Purchase Wholesale</h2><p>Choose a product category and ask ANAMAY COMMERCE for a wholesale quotation.</p><div class="service-form25"><h3>Select category</h3><select id="whCategory25"><option value="">Select wholesale category</option><option>Sarees</option><option>Kurtis & Suits</option><option>Men's Shirts</option><option>Women's Wear</option><option>Kids Wear</option><option>Fabrics</option><option>Ethnic Wear</option><option>Other</option></select>${inp('whProduct25','Product / design / quality details')}${inp('whQty25','Required quantity','number','1')}${inp('whBudget25','Target budget per piece ₹ (optional)','number')}${inp('whCity25','Delivery city / PIN code')}${inp('whPhone25','Contact mobile','tel')}${btn('ASK QUOTE FOR WHOLESALE PRICE','submitService25("wholesale_quote")','go')}</div></section>
 <section class="service-card25"><div class="service-icon25">🤝</div><h2>Partner with us</h2><p>Partner your whole business with ANAMAY COMMERCE. Tell us about your current operation and expansion plans.</p><div class="service-form25"><h3>Partnership enquiry</h3>${inp('partnerBusiness25','Business / shop name')}${inp('partnerType25','Business type (retail, wholesale, distribution...)')}${inp('partnerCity25','City / operating area')}${inp('partnerVolume25','Monthly order / shipment volume (optional)')}${inp('partnerContact25','Contact person')}${inp('partnerPhone25','Mobile number','tel')}<textarea id="partnerDetails25" placeholder="Tell us how you want to partner with ANAMAY COMMERCE"></textarea>${btn('SEND PARTNERSHIP REQUEST','submitService25("business_partner")','go')}</div></section></div>`+
 `<div class="feature-panel"><h3>My service requests</h3><p>Track the latest requests submitted from this shop.</p>${table(['Request','Date','Status','Details'],req.map(x=>[E(x.title),E(x.day),`<span class="alert-pill">${E(x.status)}</span>`,E(x.payload.admin_note||'Awaiting executive update')]))}</div>`+
 `<div class="feature-panel"><h3>Support Center · My tickets</h3><p>Send a question to ANAMAY COMMERCE and read the executive response here.</p>${table(['Ticket','Subject','Priority','Status','Last reply'],(D.support_tickets||[]).map(t=>[t.id,E(t.subject),E(t.priority),E(t.status),E(t.reply||'Awaiting support response')]))}<div class="service-form25"><h3>Raise a support ticket</h3>${inp('custTicketSubject25','Subject / issue title')}<select id="custTicketPriority25"><option value="Normal">Normal priority</option><option value="Low">Low priority</option><option value="High">High priority</option></select><textarea id="custTicketMessage25" placeholder="Describe the issue or question"></textarea>${btn('SEND SUPPORT TICKET','submitSupportTicket25()','go')}</div></div>`;
}
async function submitSupportTicket25(){const subject=$('custTicketSubject25').value.trim(),priority=($('custTicketPriority25').value||'Normal').trim(),message=$('custTicketMessage25').value.trim();if(!subject||!message)return alert('Enter a subject and describe the issue.');const ok=await send('/support-ticket',{subject,priority,message});if(ok){toast('Support ticket submitted. You can read replies here.');tab='Services';draw()}}
async function submitService25(kind){let title='',payload={};
 if(kind==='shipment'){payload={product:$('shipProduct25').value,quantity:$('shipQty25').value,weight_kg:$('shipWeight25').value,declared_value:$('shipValue25').value,pickup_name:$('shipPickupName25').value,pickup_phone:$('shipPickupPhone25').value,pickup_pincode:$('shipPickupPin25').value,pickup_address:$('shipPickupAddress25').value,receiver_name:$('shipReceiver25').value,receiver_phone:$('shipReceiverPhone25').value,delivery_pincode:$('shipDeliveryPin25').value,delivery_address:$('shipDeliveryAddress25').value,notes:$('shipNotes25').value};if(!payload.product||!payload.quantity||!payload.pickup_phone||!payload.pickup_pincode||!payload.pickup_address||!payload.receiver_name||!payload.receiver_phone||!payload.delivery_pincode||!payload.delivery_address)return alert('Please complete product, quantity, pickup and delivery details.');if(!/^\d{6}$/.test(payload.pickup_pincode)||!/^\d{6}$/.test(payload.delivery_pincode))return alert('Enter valid 6-digit pickup and delivery PIN codes.');title='Shipment booking · '+payload.product;}
 if(kind==='wholesale_quote'){payload={category:$('whCategory25').value,product_details:$('whProduct25').value,quantity:$('whQty25').value,budget_per_piece:$('whBudget25').value,city:$('whCity25').value,phone:$('whPhone25').value};if(!payload.category||!payload.phone)return alert('Select a category and enter a contact mobile number.');title='Wholesale quote · '+payload.category;}
 if(kind==='business_partner'){payload={business:$('partnerBusiness25').value,business_type:$('partnerType25').value,city:$('partnerCity25').value,monthly_volume:$('partnerVolume25').value,contact:$('partnerContact25').value,phone:$('partnerPhone25').value,details:$('partnerDetails25').value};if(!payload.business||!payload.city||!payload.phone)return alert('Enter business name, city and contact mobile.');title='Business partnership · '+payload.business;}
 const ok=await send('/service-request',{kind,title,payload});if(ok){toast('Request sent to ANAMAY COMMERCE. An executive will get in touch shortly.');tab='Services';draw()}}
const loadCore25=load;
load=async function(){const ok=await loadCore25();return ok};
const drawCore25=draw;
draw=function(){drawCore25();if(!D||document.body.classList.contains('auth-mode'))return;if(tab==='Services')servicesScreen25();const v=$('v');if(!v)return;let head=$('acAppHeader25');if(head)head.remove();const header=`<header id="acAppHeader25"><div><div class="shop-title">${E(D.shop?.name||'My Shop')}</div><div class="software-tag">ANAMAY COMMERCE Billing OS</div></div><div class="header-actions"><span style="color:#ffe0c2;font-size:11px">${demoMode?'DEMO WORKSPACE':'SHOP WORKSPACE'}</span><button id="acThemeBtn25" class="theme-control" onclick="theme()">☀️ Day Mode</button></div></header>`;v.insertAdjacentHTML('afterbegin',header);updateThemeButton25()};


/* 2.5.1 FULL INVOICE LAYOUT FIX: keep every invoice field readable in both themes. */
const invoiceCss25=document.createElement('style');
invoiceCss25.textContent=`
#v #inv,#v #inv *{box-sizing:border-box!important;color:#171717!important;-webkit-text-fill-color:#171717!important;text-shadow:none!important;opacity:1!important;}
#v #inv{display:block!important;background:#fff!important;color:#171717!important;width:100%;max-width:760px;min-height:0;height:auto;padding:18px!important;border:1px solid #d9dee7;border-radius:12px;box-shadow:0 8px 28px #0002;font-family:Arial,Segoe UI,sans-serif!important;font-size:12px!important;line-height:1.4!important;overflow:visible!important;backdrop-filter:none!important}
#v #inv h2,#v #inv h3,#v #inv p,#v #inv small,#v #inv span,#v #inv strong,#v #inv b,#v #inv div{background:transparent!important;color:#171717!important;-webkit-text-fill-color:#171717!important;animation:none!important}
#v #inv .invoice-brand25{display:flex;align-items:flex-start;justify-content:space-between;gap:12px;border-bottom:2px solid #ed8a2e;padding-bottom:10px;margin-bottom:10px}
#v #inv .invoice-brand25 h2{font-size:20px!important;font-weight:800!important;margin:0 0 4px!important;letter-spacing:.2px}
#v #inv .invoice-brand25 .invoice-tag25{font-size:10px!important;color:#555!important;text-transform:uppercase;letter-spacing:1px}
#v #inv .invoice-logo25{max-width:76px;max-height:58px;object-fit:contain}
#v #inv .invoice-title25{font-size:15px!important;font-weight:800!important;text-align:center;border:1px solid #ddd;padding:5px;margin:8px 0;background:#fff8f0!important}
#v #inv .invoice-meta25{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin:8px 0}
#v #inv .invoice-box25{border:1px solid #ddd;border-radius:6px;padding:7px;min-width:0;overflow-wrap:anywhere}
#v #inv .invoice-box25 h3{font-size:10px!important;text-transform:uppercase;color:#9a551c!important;margin:0 0 4px!important;letter-spacing:.5px}
#v #inv .invoice-box25 p{margin:2px 0!important;font-size:11px!important;line-height:1.35!important}
#v #inv table{display:table!important;width:100%!important;border-collapse:collapse!important;table-layout:auto!important;margin:9px 0!important;background:#fff!important;box-shadow:none!important;border-radius:0!important;backdrop-filter:none!important;font-size:11px!important}
#v #inv th{background:#ffead7!important;color:#24180f!important;-webkit-text-fill-color:#24180f!important;font-weight:800!important;text-align:left!important;white-space:normal!important;border:1px solid #e3d3c4!important;padding:6px 4px!important}
#v #inv td{background:#fff!important;color:#171717!important;-webkit-text-fill-color:#171717!important;border:1px solid #e3e3e3!important;padding:6px 4px!important;white-space:normal!important;text-align:left!important;vertical-align:top!important;overflow-wrap:anywhere!important}
#v #inv td:not(:first-child),#v #inv th:not(:first-child){text-align:right!important}
#v #inv .invoice-summary25{width:min(100%,320px);margin:8px 0 8px auto;border-collapse:collapse}
#v #inv .invoice-summary25 td{border:0!important;border-bottom:1px dashed #ddd!important;padding:4px 2px!important}
#v #inv .invoice-summary25 tr:last-child td{font-size:15px!important;font-weight:900!important;border-top:2px solid #ed8a2e!important;border-bottom:0!important;padding-top:8px!important}
#v #inv .invoice-words25{border-top:1px solid #ddd;padding-top:7px;font-size:10px!important;font-style:italic}
#v #inv .invoice-footer25{border-top:1px dashed #bbb;margin-top:12px;padding-top:8px;display:flex;justify-content:space-between;gap:10px;font-size:10px!important}
#v #inv #qr{display:flex;justify-content:flex-end;margin-top:8px}
#v #inv #qr img,#v #inv #qr canvas{max-width:100px!important;max-height:100px!important}
#v #inv .sub{display:none!important}
@media(max-width:700px){#v #inv{max-width:100%;padding:10px!important}#v #inv .invoice-meta25{grid-template-columns:1fr 1fr}}
@media print{body,body.night{background:#fff!important;color:#000!important}body:before,body:after,nav,#acAppHeader25,.noprint,.psize{display:none!important}main,#v{display:block!important;width:100%!important;max-width:none!important;padding:0!important;margin:0!important;overflow:visible!important}#v #inv{display:block!important;max-width:none!important;width:100%!important;margin:0!important;padding:0!important;border:0!important;border-radius:0!important;box-shadow:none!important;overflow:visible!important;break-inside:auto!important}#v #inv tr{break-inside:avoid!important;page-break-inside:avoid!important}#v #inv th,#v #inv td{print-color-adjust:exact;-webkit-print-color-adjust:exact}}
`;
document.head.append(invoiceCss25);
function showFullInvoice25(id){
 const b=D.bills.find(x=>x.id==id);if(!b)return;const S=D.shop||{};let lines=[];try{lines=JSON.parse(b.lines||'[]')}catch(e){}
 const subtotal=lines.reduce((a,l)=>a+(+l.qty||0)*(+l.rate||0),0),discPct=Math.max(0,Math.min(99.99,+b.discount||0)),gross=discPct?subtotal/(1-discPct/100):subtotal,discount=Math.max(0,gross-subtotal),taxTotal=Math.max(0,(+b.total||0)-subtotal),due=Math.max(0,(+b.total||0)-(+b.paid||0));
 const taxGroups={};lines.forEach(l=>{const rate=+l.gst||0,k=String(rate);taxGroups[k]=(taxGroups[k]||0)+(+l.qty||0)*(+l.rate||0)*rate/100});
 const status=b.cancelled?'CANCELLED':due<=.005?'PAID':(+b.paid||0)>0?'PARTIALLY PAID':'UNPAID';
 const itemRows=lines.map((l,i)=>`<tr><td>${i+1}. ${E(l.name||'Item')}</td><td>${S.hsn==='off'?'—':E(l.hsn||'—')}</td><td>${(+l.qty||0).toLocaleString('en-IN')}</td><td>${R(l.rate||0)}</td><td>${(+l.gst||0)}%</td><td>${R((+l.qty||0)*(+l.rate||0))}</td></tr>`).join('');
 const shopLines=[S.address,S.phone?'Phone: '+S.phone:'',S.gstin?'GSTIN: '+S.gstin:''].filter(Boolean).map(E).join('<br>')||'Address / contact details not added';
 const customerLines=[b.customer||'Cash Customer',b.phone?'Phone: '+b.phone:''].filter(Boolean).map(E).join('<br>');
 const gstRows=Object.entries(taxGroups).sort((a,b)=>+a[0]-+b[0]).map(([rate,amount])=>{const cgst=Math.round(amount/2*100)/100,sgst=Math.round((amount-cgst)*100)/100;return `<tr><td>GST @ ${rate}%</td><td>${b.tax==='IGST'?'IGST':'CGST'}</td><td>${R(b.tax==='IGST'?amount:cgst)}</td></tr>${b.tax==='IGST'?'':`<tr><td></td><td>SGST</td><td>${R(sgst)}</td></tr>`}`}).join('');
 const logo=S.logo?`<img class="invoice-logo25" src="${E(S.logo)}" alt="Shop logo">`:'';
 const sign=S.sign==='on'?'<div style="text-align:right;margin-top:26px">________________________<br>Authorised Signatory</div>':'';
 $('v').innerHTML=`<section id="inv">
 <div class="invoice-brand25"><div><h2>${E(S.name||'ANAMAY COMMERCE')}</h2><div class="invoice-tag25">Retail · Billing · Tax Invoice</div><p style="margin:5px 0 0!important">${shopLines}</p></div>${logo}</div>
 <div class="invoice-title25">${S.gstin?'TAX INVOICE':'CASH / RETAIL INVOICE'} ${b.cancelled?'<strong style="color:#b3261e!important"> · CANCELLED</strong>':''}</div>
 <div class="invoice-meta25"><div class="invoice-box25"><h3>Bill details</h3><p><b>Invoice No:</b> #${E(b.id)}</p><p><b>Date:</b> ${E(dmy(b.day))}</p><p><b>Time:</b> ${E(b.time||'—')}</p><p><b>Payment:</b> ${E(b.mode||'Cash')}</p></div><div class="invoice-box25"><h3>Bill to</h3><p><b>${E(b.customer||'Cash Customer')}</b></p><p>${b.phone?'Phone: '+E(b.phone):'Phone: —'}</p><p><b>Status:</b> ${status}</p>${b.staff?`<p><b>Served by:</b> ${E(b.staff)}</p>`:''}</div></div>
 <table><thead><tr><th>Item description</th><th>HSN</th><th>Qty</th><th>Rate</th><th>GST</th><th>Amount</th></tr></thead><tbody>${itemRows||'<tr><td colspan="6">No line items recorded</td></tr>'}</tbody></table>
 <table class="invoice-summary25"><tbody><tr><td>Taxable value</td><td>${R(subtotal)}</td></tr>${discount>.005?`<tr><td>Discount (${discPct.toFixed(2)}%)</td><td>− ${R(discount)}</td></tr>`:''}${gstRows}<tr><td>Total invoice value</td><td>${R(b.total)}</td></tr><tr><td>Amount received</td><td>${R(b.paid)}</td></tr><tr><td>Balance due</td><td>${R(due)}</td></tr></tbody></table>
 <div class="invoice-words25">${E(words(b.total))}</div><div id="qr"></div>
 ${S.note?`<p><b>Note:</b> ${E(S.note)}</p>`:''}${sign}
 <div class="invoice-footer25"><span>Thank you for your business!<br>Software by ANAMAY COMMERCE Billing OS</span><span>${E(S.name||'')}</span></div></section>
 <div class="noprint" style="display:flex;gap:7px;align-items:center;flex-wrap:wrap;margin-top:10px"><label>Bill size</label><select id="sz">${opt(Object.keys(SIZES),(()=>{try{return localStorage.size||'A4'}catch(e){return 'A4'}})())}</select><input id="cw" type="number" value="${(()=>{try{return localStorage.cw||100}catch(e){return 100}})()}" style="width:80px" aria-label="width mm" title="Width mm"><span id="hw">× <input id="ch" type="number" value="${(()=>{try{return localStorage.ch||200}catch(e){return 200}})()}" style="width:80px" aria-label="height mm" title="Height mm"> mm</span>${btn('Print / Save PDF','print()','go')}${btn('WhatsApp',`wa(${id})`)}${btn('New bill',"tab='Bill';draw()")}${btn('Repeat this bill',`repeat(${id})`)}${b.cancelled?'':btn('Cancel / return',`drop(${id})`,'due')}</div>`;
 if(S.upi&&due>.001&&!b.cancelled&&window.QRCode)new QRCode($('qr'),{text:`upi://pay?pa=${encodeURIComponent(S.upi)}&pn=${encodeURIComponent(S.name||'Shop')}&am=${due.toFixed(2)}&cu=INR`,width:100,height:100});
 const set=()=>{const n=$('sz').value;let[mm,f,h]=SIZES[n];$('cw').hidden=$('hw').hidden=n!=='Custom';if(n==='Custom'){mm=Math.min(210,Math.max(40,+$('cw').value||100));h=Math.min(1000,Math.max(30,+$('ch').value||200))}const page=['A3','A4','A5','A6','letter','legal'].includes(n)?n:mm+'mm '+(h||297)+'mm';let st=$('invoicePageSize25');if(!st){st=document.createElement('style');st.id='invoicePageSize25';document.head.append(st)}st.textContent=`@page{size:${page};margin:${mm<100?2:8}mm}#v #inv{width:${mm}mm;max-width:100%;font-size:${f}px!important;padding:${mm<100?2:7}mm!important}@media print{#v #inv{width:100%!important;padding:0!important}}`;try{localStorage.size=n;localStorage.cw=$('cw').value;localStorage.ch=$('ch').value}catch(e){}};
 $('sz').onchange=$('cw').oninput=$('ch').oninput=set;set();
}
show=showFullInvoice25;

load().then(o=>o&&draw());
</script></html>
"""

def hostname(value):   # "https://Shop.example.com/" -> "shop.example.com"
    return value.strip().lower().split("://")[-1].split("/")[0].split(":")[0]

PUBLIC_DOMAIN = hostname(os.environ.get("RAILWAY_PUBLIC_DOMAIN", ""))   # set by Railway
DOMAIN = hostname(os.environ.get("DOMAIN", "")) or PUBLIC_DOMAIN
HOST = "0.0.0.0" if PUBLIC_DOMAIN else os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT") or "8080")
ALLOW_LAN = os.environ.get("ALLOW_LAN", "0") == "1"
PASSWORD = os.environ.get("APP_PASSWORD", "")
if DOMAIN and len(PASSWORD) < 10:
    raise SystemExit("Set APP_PASSWORD to at least 10 characters for the server")

SESS = {}
SESSION_EXPIRY = {}
APP_CSRF = {}
APP_LOGIN_ATTEMPTS = {}

def hashed(pw, salt):
    return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200000).hex()

def new_user(c, name, sur, contact, pw, role):
    pw, contact = pw.strip(), contact.strip()
    if not name.strip() or len(pw) < 8:
        raise ValueError("Enter a name and a password of at least 8 characters")
    r = lambda s: secrets.choice(s)
    while True:   # 5 akshar: naam, surname, 2 number, 1 letter
        uid = ((name.strip()[0] + (sur.strip() or "X")[0]).upper() + r("0123456789")
               + r("0123456789") + r("ABCDEFGHJKLMNPQRSTUVWXYZ"))
        if (not c.execute("select 1 from users where uid=?", (uid,)).fetchone() and not on_each_shop(
                lambda o, p: o.execute("select 1 from users where uid=?", (uid,)).fetchone())):
            break
    salt = secrets.token_hex(16)
    c.execute("insert into users(uid,name,contact,role,salt,hash,active) values(?,?,?,?,?,?,1)",
              (uid, f"{name} {sur}".strip(), contact, role, salt, hashed(pw, salt)))
    return uid

def signup(c, d):
    if c.execute("select 1 from users").fetchone():
        raise ValueError("Owner already exists, please log in")
    if PASSWORD and not hmac.compare_digest(d["code"].encode(), PASSWORD.encode()):
        raise ValueError("Wrong setup code")
    if not all(str(d[k]).strip() for k in ("name", "surname", "contact", "address", "shop", "saddress", "password")):
        raise ValueError("Please fill all required details")
    if not (len(d["contact"].strip()) == 10 and d["contact"].strip().isdigit()):
        raise ValueError("Enter a 10 digit mobile number")
    uid = new_user(c, d["name"], d["surname"], d["contact"], d["password"], "owner")
    save_shop(c, dict(name=d["shop"], address=d["saddress"], gstin=d["gstin"],
                      logo=d["logo"], owner_address=d["address"], phone=d["contact"]))
    return uid

def add_staff(c, d):
    return new_user(c, d["name"], d["surname"], d["contact"], d["password"], "staff")

def del_staff(c, d):
    c.execute("delete from users where uid=? and role='staff'", (d["uid"],))
    for t in [t for t, u in SESS.items() if u == d["uid"]]:
        del SESS[t]

def purchase(c, d):
    rows = d.get("rows") or []
    if not rows:
        raise ValueError("Add at least one purchase line")
    supplier_id = int(d.get("supplier_id") or 0) or None
    supplier = c.execute("select name from suppliers where id=?", (supplier_id,)).fetchone() if supplier_id else None
    supplier_name = supplier["name"] if supplier else str(d.get("supplier_name", "")).strip()
    invoice_no = str(d.get("invoice_no", "")).strip()
    if supplier_name and invoice_no and not d.get("allow_duplicate"):
        duplicate = c.execute("select id from purchases where lower(supplier_name)=lower(?) and lower(invoice_no)=lower(?) limit 1",
                              (supplier_name, invoice_no)).fetchone()
        if duplicate:
            raise ValueError(f"Possible duplicate invoice: purchase #{duplicate['id']} already uses this supplier and invoice number. Verify the invoice or explicitly allow the duplicate.")
    taxable = tax_total = 0.0
    prepared = []
    for r in rows:
        name, qty, cost, price = str(r.get("name", "")).strip(), num(r["qty"]), num(r["cost"]), num(r["price"])
        gst = num(r.get("gst") or 0)
        if not name or qty <= 0 or cost < 0 or price <= 0 or not 0 <= gst <= 40:
            raise ValueError(f"'{name}': invalid quantity, cost, selling price or GST")
        base = qty * cost; tax = base * gst / 100
        taxable += base; tax_total += tax
        prepared.append((r, name, qty, cost, price, gst, base, tax))
    paid = num(d.get("paid") or 0)
    grand = round(taxable + tax_total, 2)
    if paid < 0 or paid > grand:
        raise ValueError("Purchase paid amount must be between zero and the invoice total")
    cur = c.execute("insert into purchases(day,supplier_id,supplier_name,invoice_no,taxable,gst,total,paid,notes) values(?,?,?,?,?,?,?,?,?)",
                    (today().isoformat(), supplier_id, supplier_name, str(d.get("invoice_no", "")).strip(),
                     round(taxable,2), round(tax_total,2), grand, paid, str(d.get("notes", "")).strip()))
    purchase_id = cur.lastrowid
    for r, name, qty, cost, price, gst, base, tax in prepared:
        c.execute("insert into items(name,price,cost,stock) values(?,?,?,?) on conflict(name) do update set stock=stock+excluded.stock,cost=excluded.cost,price=excluded.price",
                  (name, price, cost, qty))
        if r.get("hsn") or gst:
            c.execute("update items set hsn=?,gst=? where name=?", (str(r.get("hsn", "")).strip(), gst, name))
        item = c.execute("select id from items where name=?", (name,)).fetchone()
        c.execute("insert into purchase_lines(purchase_id,item_id,name,hsn,qty,cost,gst,taxable,tax,total) values(?,?,?,?,?,?,?,?,?,?)",
                  (purchase_id, item["id"], name, str(r.get("hsn", "")).strip(), qty, cost, gst, round(base,2), round(tax,2), round(base+tax,2)))
        c.execute("insert into stock_moves(day,item_id,item_name,movement,qty,reference,note) values(?,?,?,?,?,?,?)",
                  (today().isoformat(), item["id"], name, "PURCHASE", qty, f"PUR-{purchase_id}", supplier_name))
    c.execute("update items set barcode=printf('AC%05d', id) where coalesce(barcode,'')=''")
    log_action(c, "Purchase recorded", f"Purchase #{purchase_id} ₹{taxable+tax_total:.2f}")
    return {"id": purchase_id, "taxable": round(taxable,2), "gst": round(tax_total,2), "total": round(taxable+tax_total,2)}

def set_password(c, uid, pw):
    if len(pw.strip()) < 8:
        raise ValueError("Password must be at least 8 characters")
    salt = secrets.token_hex(16)
    c.execute("update users set salt=?, hash=? where uid=?", (salt, hashed(pw.strip(), salt), uid))
    for t in [t for t, u in SESS.items() if u == uid]:
        del SESS[t]
        APP_CSRF.pop(t, None); SESSION_EXPIRY.pop(t, None); WHERE.pop(t, None)

def new_code(c, uid):
    code = "-".join(secrets.token_hex(2).upper() for _ in range(3))
    salt = secrets.token_hex(16)
    c.execute("insert or replace into recovery values(?,?,?)", (uid, salt, hashed(code, salt)))
    return code

def recover(c, d):
    code = d["code"].strip().upper()
    for u in c.execute("""select u.uid, r.salt, r.hash from users u join recovery r on r.uid=u.uid
                          where u.contact=? and u.role='owner'""", (d["contact"].strip(),)).fetchall():
        if hmac.compare_digest(hashed(code, u["salt"]), u["hash"]):
            set_password(c, u["uid"], d["password"])
            return dict(uid=u["uid"], code=new_code(c, u["uid"]))
    time.sleep(2)
    raise ValueError("Mobile number or recovery code is wrong")

def create_service_request(c, d):
    kind = str(d.get("kind", "")).strip()
    allowed = {"shipment", "wholesale_quote", "business_partner"}
    if kind not in allowed:
        raise ValueError("Choose a valid ANAMAY COMMERCE service")
    payload = d.get("payload", {})
    if not isinstance(payload, dict) or len(json.dumps(payload, ensure_ascii=False)) > 12000:
        raise ValueError("Invalid service request details")
    title = str(d.get("title", "")).strip()[:180]
    if not title:
        raise ValueError("Please enter a request title")
    payload["request_type"] = kind
    payload["submitted_by"] = str(d.get("submitted_by", ""))[:120]
    payload["submitted_at"] = datetime.now(timezone(timedelta(hours=5, minutes=30))).isoformat()
    c.execute("insert into os_records(kind,title,day,status,payload) values('service_request',?,?,?,?)",
              (title, today().isoformat(), "New Request", json.dumps(payload, ensure_ascii=False)))
    log_action(c, "ANAMAY service request submitted", f"{kind}: {title}", d.get("submitted_by", "Shop user"))
    return {"id": c.execute("select last_insert_rowid()").fetchone()[0], "status": "New Request"}


def reset_staff(c, d):
    if not c.execute("select 1 from users where uid=? and role='staff'", (d["uid"],)).fetchone():
        raise ValueError("Staff not found")
    set_password(c, d["uid"], d["password"])

def find_login(c, who, pw):
    who = who.strip()
    for u in c.execute("select * from users where (upper(uid)=? or contact=?) and coalesce(active,1)=1", (who.upper(), who)).fetchall():
        for p in {pw, pw.strip()}:
            if hmac.compare_digest(hashed(p, u["salt"]), u["hash"]):
                return u["uid"]

def admin_password():
    if os.environ.get("ADMIN_PASSWORD"):
        return os.environ["ADMIN_PASSWORD"]
    # look next to this file too; Notepad often saves it as admin_password.txt.txt
    for folder in (os.path.dirname(os.path.abspath(__file__)), os.getcwd()):
        for name in ("admin_password.txt", "admin_password.txt.txt", "admin_password"):
            path = os.path.join(folder, name)
            if os.path.isfile(path):
                raw = open(path, "rb").read()
                enc = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig"
                return raw.decode(enc).strip()
    return ""

ADMIN = admin_password()
MULTI_SHOP_ENABLED = False
START_TIME = time.time()
if ADMIN and len(ADMIN) < 12:
    raise SystemExit("Admin password must be at least 12 characters")
WHERE = {}   # session token -> shop database

def shops():
    more = sorted(f"shops/{f}" for f in os.listdir("shops") if f.endswith(".db")) if os.path.isdir("shops") else []
    return ["billing.db"] + more

def on_each_shop(fn):
    keep = getattr(LOCAL, "path", "billing.db")
    try:
        for path in shops():
            LOCAL.path = path
            c = db()
            try:
                found = fn(c, path)
            finally:
                c.close()
            if found:
                return found
    finally:
        LOCAL.path = keep

def route(url, d):   # which shop does this request belong to
    if url == "/login":
        return on_each_shop(lambda c, p: find_login(c, d["uid"], d["password"]) and p) or "billing.db"
    if url == "/recover":
        code = d["code"].strip().upper()
        def match(c, p):
            for r in c.execute("""select r.salt, r.hash from users u join recovery r on r.uid=u.uid
                                  where u.contact=? and u.role='owner'""", (d["contact"].strip(),)):
                if hmac.compare_digest(hashed(code, r["salt"]), r["hash"]):
                    return p
        return on_each_shop(match) or "billing.db"
    c = sqlite3.connect("billing.db")
    used = c.execute("select 1 from users").fetchone()
    c.close()
    if not used or not (ADMIN or DOMAIN or globals().get("MULTI_SHOP_ENABLED", False)):
        return "billing.db"
    os.makedirs("shops", exist_ok=True)
    LOCAL.path = f"shops/{secrets.token_hex(8)}.db"
    init()
    return LOCAL.path

def info_of(c):
    row = c.execute("select info from shop").fetchone()
    return json.loads(row["info"] if row else "{}")

def admin_list(c, path, out):
    o = c.execute("select uid,name,contact from users where role='owner'").fetchone()
    if o:
        i, b = info_of(c), c.execute("select count(*) n, max(day) d from bills").fetchone()
        out.append(dict(file=path, shop=i.get("name", ""), owner=o["name"], mobile=o["contact"], id=o["uid"],
                        bills=b["n"], last=b["d"] or "-", support=i.get("support") == "on"))

def admin_open(c, what):   # only with the owner's permission, and every look is recorded
    i = info_of(c)
    if i.get("support") != "on":
        raise ValueError("The shop owner has not turned on support access")
    log = [f"{datetime.now(timezone(timedelta(hours=5, minutes=30))):%d/%m/%Y %I:%M %p} - {what}"]
    with c:
        save_shop(c, dict(supportlog=(log + i.get("supportlog", []))[:30]))

def admin_shop(c):
    admin_open(c, "Support viewed shop data")
    rows = lambda q: [dict(r) for r in c.execute(q)]
    total = rows("""select count(*) bills, round(coalesce(sum(total),0),2) sales,
                    round(coalesce(sum(total-paid),0),2) due from bills where cancelled=0""")[0]
    return dict(total=total, staff=rows("select uid,name,contact,role from users"),
                items=rows("select name,barcode,price,stock,gst from items order by name"),
                recent=rows("select id,day,customer,total,paid,staff,cancelled from bills order by id desc limit 30"))

def admin_reset(c, uid):
    admin_open(c, f"Support reset the password of {uid}")
    if not c.execute("select 1 from users where uid=?", (uid,)).fetchone():
        raise ValueError("User not found")
    pw = secrets.token_urlsafe(9)
    with c:
        set_password(c, uid, pw)
    return pw

ADMIN_PAGE = r"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Admin - Anamay Commerce</title>
<style>body{font:15px 'Segoe UI',sans-serif;margin:0;background:#eef1f8;color:#17214d}header{background:#17214d;color:#f2a900;padding:14px 20px;font-size:20px}main{padding:16px;overflow-x:auto}
table{width:100%;border-collapse:collapse;background:#fff;margin:10px 0}td,th{padding:8px;border-bottom:1px solid #d5dbea;text-align:left}th{background:#17214d;color:#fff}button,input{font:inherit;padding:7px 12px;margin:2px}</style>
<header>Anamay Commerce - Admin</header><main><input id="q" placeholder="Search shop, owner, mobile or ID"><div id="list"></div><div id="one"></div></main><script>
let S=[];const $=i=>document.getElementById(i),E=s=>String(s??'').replace(/[&<>"']/g,c=>'&#'+c.charCodeAt(0)+';');
const table=(h,r)=>'<table><tr>'+h.map(x=>'<th>'+x).join('')+r.map(x=>'<tr>'+x.map(y=>'<td>'+y).join('')).join('')+'</table>';
async function post(url,b){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b)});const t=await r.json();if(!r.ok){alert(t);return null}return t}
function list(){const q=$('q').value.toLowerCase();$('list').innerHTML=table(['Shop','Owner','Mobile','Seller ID','Bills','Last bill',''],S.map((s,i)=>[s,i]).filter(([s])=>[s.shop,s.owner,s.mobile,s.id].join(' ').toLowerCase().includes(q))
 .map(([s,i])=>[E(s.shop),E(s.owner),E(s.mobile),E(s.id),s.bills,E(s.last),s.support?`<button onclick="view(${i})">Open dashboard</button>`:'Access off']))}
async function view(i){const s=S[i],d=await post('/admin/shop',{file:s.file});if(!d)return;$('one').innerHTML=`<h2>${E(s.shop)}</h2><p>Bills: <b>${d.total.bills}</b> | Sales: <b>₹${d.total.sales}</b> | Receivables: <b>₹${d.total.due}</b></p>`+
 table(['ID','Name','Mobile','Role',''],d.staff.map(u=>[E(u.uid),E(u.name),E(u.contact),E(u.role),`<button onclick="reset(${i},'${E(u.uid)}')">Reset password</button>`]))+
 '<h3>Items</h3>'+table(['Name','Barcode','Price','Stock','GST %'],d.items.map(x=>[x.name,x.barcode,x.price,x.stock,x.gst].map(E)))+
 '<h3>Last 30 bills</h3>'+table(['No','Date','Customer','Total','Paid','Staff','Cancelled'],d.recent.map(x=>[x.id,x.day,x.customer,x.total,x.paid,x.staff,x.cancelled?'Yes':''].map(E)));$('one').scrollIntoView()}
async function reset(i,uid){if(!confirm('Set a temporary password for '+uid+'?'))return;const p=await post('/admin/reset',{file:S[i].file,uid});if(p)prompt('Temporary password (give it to the user)',p)}
$('q').oninput=list;fetch('/admin/data').then(r=>r.json()).then(d=>{S=d;list()});
</script>"""

def admin_request(h, body=None):
    want = "Basic " + base64.b64encode(f"admin:{ADMIN}".encode()).decode()
    if not h.local():
        return h.reply(404, "Not found")
    if not ADMIN:
        return h.reply(503, "Admin panel is off. Create admin_password.txt (12+ characters) in this folder, "
                            "then restart the app: " + os.path.dirname(os.path.abspath(__file__)))
    if not hmac.compare_digest(h.headers.get("Authorization", "").encode(), want.encode()):
        time.sleep(1)
        h.send_response(401)
        h.send_header("WWW-Authenticate", 'Basic realm="Admin"')
        return h.end_headers()
    if h.path == "/admin":
        return h.reply(200, ADMIN_PAGE, "text/html")
    if h.path == "/admin/data":
        out = []
        on_each_shop(lambda c, p: admin_list(c, p, out))
        return h.reply(200, json.dumps(out), "application/json")
    if body is None or body.get("file") not in shops():
        return h.reply(404, json.dumps("Not found"), "application/json")
    LOCAL.path = body["file"]
    c = db()
    try:
        out = admin_reset(c, body["uid"]) if h.path == "/admin/reset" else admin_shop(c)
        h.reply(200, json.dumps(out), "application/json")
    except ValueError as e:
        h.reply(400, json.dumps(str(e)), "application/json")
    finally:
        c.close()

class App(BaseHTTPRequestHandler):
    def reply(self, code, body, kind="text/plain"):
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        data = body.encode()
        if len(data) > 1400 and "gzip" in self.headers.get("Accept-Encoding", ""):
            data = gzip.compress(data, 5)
            self.send_header("Content-Encoding", "gzip")
        self.end_headers()
        self.wfile.write(data)

    def local(self):
        host = self.headers.get("Host", "").split(":")[0].strip("[]")
        if host.lower() in ("127.0.0.1", "localhost", DOMAIN) or (PUBLIC_DOMAIN and host.lower() == PUBLIC_DOMAIN):
            return True
        if ALLOW_LAN:
            try:
                addr = ipaddress.ip_address(host)
                return addr.is_private or addr.is_loopback
            except ValueError:
                return False
        return False

    def client_ip(self):   # behind Railway's proxy every connection has the proxy's address
        return (PUBLIC_DOMAIN and self.headers.get("X-Real-IP")) or self.client_address[0]

    def user(self, c):
        cookie = dict(x.strip().split("=", 1) for x in self.headers.get("Cookie", "").split(";") if "=" in x)
        token = cookie.get("s")
        if not token or token not in SESS:
            return None
        if SESSION_EXPIRY.get(token, 0) < time.time():
            SESS.pop(token, None); WHERE.pop(token, None); APP_CSRF.pop(token, None); SESSION_EXPIRY.pop(token, None)
            return None
        SESSION_EXPIRY[token] = time.time() + 1800
        return c.execute("select uid,name,role from users where uid=? and coalesce(active,1)=1",
                         (SESS.get(token, ""),)).fetchone()

    def pick_shop(self):
        cookie = dict(x.strip().split("=", 1) for x in self.headers.get("Cookie", "").split(";") if "=" in x)
        LOCAL.path = WHERE.get(cookie.get("s"), "billing.db")

    def do_GET(self):
        self.pick_shop()
        if self.path.startswith("/admin"):
            import control_center
            return control_center.admin_request(self, app=sys.modules[__name__])
        if not self.local():
            return self.reply(403, "No")
        if self.path != "/data":
            return self.reply(200, PAGE, "text/html")
        c = db()
        rows = lambda q: [dict(r) for r in c.execute(q)]
        me = self.user(c)
        if not me:
            has = bool(rows("select 1 from users"))
            c.close()
            return self.reply(401, json.dumps({"has": has, "multi": bool(ADMIN or DOMAIN or globals().get("MULTI_SHOP_ENABLED", False))}), "application/json")
        tok = self.headers.get("Cookie", "").split("s=")[-1].split(";")[0] if "s=" in self.headers.get("Cookie", "") else ""
        out = dict(me=dict(me), csrf=APP_CSRF.get(tok, ""), today=today().isoformat(),
                   items=rows("select * from items where coalesce(active,1)=1 order by name"),
                   bills=rows("select * from bills order by id desc"),
                   expenses=rows("select * from expenses order by id desc"),
                   users=rows("select uid,name,contact,role,coalesce(active,1) active from users"),
                   suppliers=rows("select * from suppliers order by name"),
                   purchases=rows("select * from purchases order by id desc limit 500"),
                   purchase_lines=rows("select pl.*,p.day,p.supplier_name,p.invoice_no from purchase_lines pl join purchases p on p.id=pl.purchase_id order by pl.id desc limit 2000"),
                   customers=rows("select * from customers order by name"),
                   stock_moves=rows("select * from stock_moves order by id desc limit 500"),
                   audit_logs=rows("select * from audit_logs order by id desc limit 200"),
                   os_records=rows("select * from os_records order by id desc limit 1000"),
                   shop=json.loads((rows("select info from shop") or [{"info": "{}"}])[0]["info"]))
        if me["role"] == "staff":   # staff ko kharid rate, munafa, kharcha nahi
            mine = f"{me['name']} ({me['uid']})"
            out["shop"].pop("supportlog", None)
            out.update(expenses=[], users=[],
                items=[{k: v for k, v in i.items() if k != "cost"} for i in out["items"]],
                bills=[{k: v for k, v in b.items() if k != "profit"}
                       for b in out["bills"] if b["staff"] == mine],
                suppliers=[], purchases=[], purchase_lines=[], customers=[], stock_moves=[], audit_logs=[], os_records=[])
        try:
            import control_center
            out["subscription"] = control_center.subscription_for_shop(LOCAL.path)
            out["support_tickets"] = control_center.shop_support_tickets(LOCAL.path, sys.modules[__name__]) if me["role"] in ("owner", "staff") else []
        except Exception:
            out["subscription"] = {"plan":"Free","status":"Unknown","features":["Dashboard","Bill","Stock","History","Reports","Services","Labels","Shop"]}
            out["support_tickets"] = []
        c.close()
        self.reply(200, json.dumps(out), "application/json")

    def do_POST(self):
        self.pick_shop()
        size = int(self.headers.get("Content-Length") or 0)
        if not self.local() or self.headers.get("Content-Type") != "application/json" or size > 8_000_000:
            return self.reply(403, "No")
        if self.path.startswith("/admin"):
            try:
                import control_center
                return control_center.admin_request(self, json.loads(self.rfile.read(size)), app=sys.modules[__name__])
            except (ValueError, KeyError, AttributeError):
                return self.reply(400, json.dumps({"error":"Invalid data"}), "application/json")
        c, cookie, out = db(), None, "ok"
        attempted_login_uid = ""
        try:
            d = json.loads(self.rfile.read(size))
            if self.path == "/login": attempted_login_uid = str(d.get("uid", ""))[:80]
            if self.path in ("/login", "/signup", "/recover"):
                c.close()
                if self.path == "/signup":
                    import control_center
                    if not control_center.is_registration_enabled():
                        raise ValueError("New shop registration is temporarily closed. Please contact ANAMAY COMMERCE.")
                LOCAL.path = route(self.path, d)
                if self.path == "/login":
                    import control_center
                    status = control_center.status_for_shop(LOCAL.path)
                    if status != "Active":
                        raise ValueError("This shop account is currently " + status.lower() + ". Contact ANAMAY COMMERCE support.")
                c = db()
            me = self.user(c)
            if self.path not in ("/login", "/signup", "/recover"):
                tok = self.headers.get("Cookie", "").split("s=")[-1].split(";")[0] if "s=" in self.headers.get("Cookie", "") else ""
                if not me or not hmac.compare_digest(self.headers.get("X-AC-CSRF", ""), APP_CSRF.get(tok, "")):
                    return self.reply(403, "Session expired or CSRF token invalid. Please refresh and sign in again.")
                import control_center
                if control_center.maintenance_enabled() and self.path not in ("/logout", "/support-ticket"):
                    return self.reply(503, "ANAMAY COMMERCE is in scheduled maintenance mode. Please try again shortly.")
                if not control_center.feature_allowed(LOCAL.path, self.path, d):
                    return self.reply(402, "This feature is not included in the shop's current subscription. Contact the shop owner or ANAMAY COMMERCE to upgrade.")
            owner = {"/item": save_item, "/pay": receive, "/cancel": cancel, "/shop": save_shop,
                     "/expense": add_expense, "/staff": add_staff, "/delstaff": del_staff,
                     "/resetstaff": reset_staff, "/purchase": purchase, "/supplier": save_supplier,
                     "/customer": save_customer, "/adjust": adjust_stock, "/os-record": save_os_record}
            with c:
                if self.path in ("/login", "/signup"):
                    if self.path == "/signup":
                        uid = out = signup(c, d)
                    else:
                        ip = self.client_ip()
                        attempt = APP_LOGIN_ATTEMPTS.get(ip, [0, 0])
                        if attempt[1] > time.time():
                            raise ValueError("Too many login attempts. Try again in 10 minutes.")
                        uid = find_login(c, d["uid"], d["password"])
                        if not uid:
                            fails = attempt[0] + 1
                            APP_LOGIN_ATTEMPTS[ip] = [fails, time.time() + 600 if fails >= 5 else 0]
                            time.sleep(1)
                            raise ValueError("Wrong ID or password")
                        APP_LOGIN_ATTEMPTS.pop(ip, None)
                    token = secrets.token_urlsafe(32)
                    SESS[token], WHERE[token] = uid, LOCAL.path
                    APP_CSRF[token] = secrets.token_urlsafe(32)
                    SESSION_EXPIRY[token] = time.time() + 1800
                    cookie = f"s={token}; HttpOnly; SameSite=Strict; Path=/; Max-Age=1800" + ("; Secure" if DOMAIN else "")
                elif self.path == "/recover":
                    out = recover(c, d)
                elif not me:
                    return self.reply(401, "Please log in")
                elif self.path == "/logout":
                    tok = self.headers.get("Cookie", "").split("s=")[-1].split(";")[0]
                    SESS.pop(tok, None); WHERE.pop(tok, None); APP_CSRF.pop(tok, None); SESSION_EXPIRY.pop(tok, None)
                elif self.path == "/bill":
                    d["by"] = f"{me['name']} ({me['uid']})"
                    save_bill(c, d)
                elif self.path == "/service-request" and me["role"] in ("owner", "staff"):
                    d["submitted_by"] = f"{me['name']} ({me['uid']})"
                    out = create_service_request(c, d)
                elif self.path == "/support-ticket" and me["role"] in ("owner", "staff"):
                    import control_center
                    out = control_center.create_shop_ticket(LOCAL.path, me, d, sys.modules[__name__])
                elif me["role"] == "owner" and self.path == "/newcode":
                    out = new_code(c, me["uid"])
                elif me["role"] == "owner" and self.path == "/item-archive":
                    item = c.execute("select * from items where id=? and coalesce(active,1)=1", (int(d.get("id") or 0),)).fetchone()
                    if not item: raise ValueError("Product not found")
                    if float(item["stock"] or 0) > 0.0001: raise ValueError("Reduce stock to zero before archiving this product. Use the Remove Stock action first.")
                    c.execute("update items set active=0 where id=?", (item["id"],))
                    c.execute("insert into stock_moves(day,item_id,item_name,movement,qty,reference,note) values(?,?,?,?,?,?,?)", (today().isoformat(), item["id"], item["name"], "ARCHIVE", 0, "MANUAL", "Product archived from active inventory"))
                    log_action(c, "Product archived", item["name"], f"{me['name']} ({me['uid']})")
                elif me["role"] == "owner" and self.path in owner:
                    result = owner[self.path](c, d)
                    out = "ok" if result is None else result
                else:
                    return self.reply(403, "Permission denied")
            if self.path == "/signup":
                try:
                    import control_center
                    control_center.sync_shop(LOCAL.path, sys.modules[__name__], is_new=True)
                except Exception:
                    pass
            if self.path == "/login":
                try:
                    c2 = db()
                    with c2:
                        c2.execute("insert into login_events(day,uid,event,ip) values(?,?,?,?)", (today().isoformat(), uid, "SUCCESS", self.client_ip()))
                    c2.close()
                except Exception:
                    pass
            self.send_response(200)
            if cookie:
                self.send_header("Set-Cookie", cookie)
            self.end_headers()
            self.wfile.write(json.dumps(out).encode())
        except ValueError as e:
            if self.path == "/login":
                try:
                    c2 = db()
                    with c2:
                        c2.execute("insert into login_events(day,uid,event,ip) values(?,?,?,?)", (today().isoformat(), attempted_login_uid, "FAILED", self.client_ip()))
                    c2.close()
                except Exception:
                    pass
            self.reply(400, str(e))
        except (KeyError, TypeError, AttributeError, IndexError, sqlite3.Error):
            self.reply(400, "Invalid data")
        finally:
            c.close()

    def log_message(self, *a):
        pass

if __name__ == "__main__" and "reset" in sys.argv:
    with db() as c:
        o = c.execute("select uid from users where role='owner'").fetchone()
        set_password(c, o["uid"], input("New owner password (8+): "))
        print("Owner ID:", o["uid"], "- password changed. Restart the app.")
elif __name__ == "__main__":
    on_each_shop(lambda c, p: init() or backup())
    import control_center
    MULTI_SHOP_ENABLED = control_center.init_control(sys.modules[__name__])
    START_TIME = time.time()
    if os.name == "nt":   # Windows would otherwise let an old copy keep answering on the same port
        ThreadingHTTPServer.allow_reuse_address = False
    try:
        server = ThreadingHTTPServer((HOST, PORT), App)
    except OSError:
        raise SystemExit(f"Port {PORT} is busy: close the other black window running the app, then start again.")
    server.secure_cookies = bool(DOMAIN)
    url = f"https://{PUBLIC_DOMAIN}" if PUBLIC_DOMAIN else f"http://127.0.0.1:{PORT}"
    print(f"Listening on {HOST}:{PORT}")
    print(f"Super Admin Control Center: {url}/admin")
    print(f"Billing app: {url}  (press to stop: Ctrl+C)", flush=True)
    if ALLOW_LAN:
        print(f"LAN access is enabled. On the same Wi-Fi, open http://<this-PC-LAN-IP>:{PORT} on another device.")
    if not DOMAIN:
        webbrowser.open(f"http://127.0.0.1:{PORT}")
    server.serve_forever()
