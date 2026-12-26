"""ANAMAY COMMERCE Super Admin Control Center.
Local-first control plane for isolated shop SQLite databases.
"""
from __future__ import annotations
import os, json, time, hmac, hashlib, secrets, sqlite3, shutil, zipfile, tempfile, io, base64
from pathlib import Path
from datetime import datetime, timedelta, timezone

APP_DIR = Path(__file__).resolve().parent
CONTROL_DB = APP_DIR / "super_admin.db"
BACKUP_DIR = APP_DIR / "backups"
SESSIONS = {}  # token -> {username, csrf, expires}
ATTEMPTS = {} # local-IP -> [count, first timestamp, lock-until]


def ist_now():
    return datetime.now(timezone(timedelta(hours=5, minutes=30)))


def stamp():
    return ist_now().strftime("%Y-%m-%d %H:%M:%S")


def hash_password(password: str, salt: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), 310000).hex()


def control_db():
    c = sqlite3.connect(str(CONTROL_DB), timeout=20)
    c.row_factory = sqlite3.Row
    c.execute("pragma foreign_keys=on")
    return c


def init_control(app):
    BACKUP_DIR.mkdir(exist_ok=True)
    with control_db() as c:
        c.executescript("""
        create table if not exists admin_users(
          username text primary key, salt text not null, password_hash text not null,
          active integer not null default 1, created_at text not null, last_login text default ''
        );
        create table if not exists admin_attempts(
          ip text primary key, failures integer not null default 0,
          window_start real not null default 0, locked_until real not null default 0
        );
        create table if not exists shop_registry(
          shop_file text primary key, shop_id text not null, shop_name text default '',
          owner_name text default '', owner_mobile text default '', status text not null default 'Active',
          plan text not null default 'Growth', period text not null default 'Monthly',
          subscription_status text not null default 'Trial', expires_at text default '',
          notes text default '', support_access integer not null default 0,
          registered_at text default '', discovered_at text not null, updated_at text not null
        );
        create table if not exists admin_audit(
          id integer primary key, admin_id text not null, action text not null,
          shop_id text default '', detail text default '', result text default 'Success',
          ip text default '', created_at text not null
        );
        create table if not exists support_tickets(
          id integer primary key, shop_file text not null, shop_id text default '',
          subject text not null, message text default '', priority text default 'Normal',
          status text default 'Open', assigned_to text default '', internal_notes text default '',
          reply text default '', created_at text not null, updated_at text not null
        );
        create table if not exists ticket_events(
          id integer primary key, ticket_id integer not null, admin_id text not null,
          action text not null, status text default '', note text default '', created_at text not null
        );
        create table if not exists licenses(
          id integer primary key, shop_file text not null, shop_id text not null,
          key_hash text not null, key_mask text not null, plan text not null,
          expires_at text default '', status text default 'Active', created_at text not null
        );
        create table if not exists admin_settings(key text primary key, value text not null);
        create table if not exists backup_registry(
          id integer primary key, filename text not null, path text not null,
          created_at text not null, size_bytes integer not null, sha256 text not null,
          kind text not null default 'Full', verified integer not null default 1
        );
        create index if not exists idx_admin_audit_date on admin_audit(created_at desc);
        create index if not exists idx_support_status on support_tickets(status,priority);
        """)
        audit_columns = {r[1] for r in c.execute("pragma table_info(admin_audit)")}
        if "ip" not in audit_columns:
            c.execute("alter table admin_audit add column ip text default ''")
        # Safely migrate the previous v2.4 password-file setup into a PBKDF2 record.
        if app.ADMIN and not c.execute("select 1 from admin_users limit 1").fetchone():
            salt = secrets.token_hex(16)
            c.execute("insert into admin_users(username,salt,password_hash,created_at) values(?,?,?,?)",
                      ("admin", salt, hash_password(app.ADMIN, salt), stamp()))
        defaults = {"registration_enabled":"1", "maintenance_mode":"0", "support_email":"Team@anamaycommerce.in"}
        for k, v in defaults.items():
            c.execute("insert or ignore into admin_settings(key,value) values(?,?)", (k, v))
    sync_all_shops(app)
    with control_db() as c:
        return bool(c.execute("select 1 from admin_users where active=1 limit 1").fetchone())


def shop_files(app):
    try:
        return list(app.shops())
    except Exception:
        result = ["billing.db"]
        folder = APP_DIR / "shops"
        if folder.exists():
            result.extend(str(Path("shops") / p.name) for p in folder.glob("*.db"))
        return result


def read_shop_meta(path):
    full = APP_DIR / path
    if not full.exists():
        return None
    c = sqlite3.connect(str(full), timeout=10)
    c.row_factory = sqlite3.Row
    try:
        tabs = {r[0] for r in c.execute("select name from sqlite_master where type='table'")}
        if "users" not in tabs or "shop" not in tabs:
            return None
        owner = c.execute("select uid,name,contact from users where role='owner' order by rowid limit 1").fetchone()
        if not owner:
            return None
        row = c.execute("select info from shop limit 1").fetchone()
        info = json.loads(row["info"] if row else "{}")
        return {"shop_id": owner["uid"], "shop_name": str(info.get("name") or "Unnamed shop")[:160],
                "owner_name": owner["name"], "owner_mobile": owner["contact"]}
    except Exception:
        return None
    finally:
        c.close()


def sync_shop(path, app, is_new=False):
    meta = read_shop_meta(path)
    if not meta:
        return
    now = stamp()
    with control_db() as c:
        old = c.execute("select registered_at from shop_registry where shop_file=?", (path,)).fetchone()
        if not old:
            expiry = (ist_now().date() + timedelta(days=14)).isoformat()
            c.execute("""insert into shop_registry(shop_file,shop_id,shop_name,owner_name,owner_mobile,status,plan,period,
                      subscription_status,expires_at,registered_at,discovered_at,updated_at)
                      values(?,?,?,?,?,'Active','Growth','Monthly','Trial',?,?,?,?)""",
                      (path, meta["shop_id"], meta["shop_name"], meta["owner_name"], meta["owner_mobile"], expiry,
                       now if is_new else "", now, now))
        else:
            registered = now if is_new and not old["registered_at"] else old["registered_at"]
            c.execute("""update shop_registry set shop_id=?,shop_name=?,owner_name=?,owner_mobile=?,
                      registered_at=?,updated_at=? where shop_file=?""",
                      (meta["shop_id"],meta["shop_name"],meta["owner_name"],meta["owner_mobile"],registered,now,path))

def sync_all_shops(app):
    for path in shop_files(app):
        sync_shop(path, app, False)


def status_for_shop(path):
    with control_db() as c:
        row = c.execute("select status from shop_registry where shop_file=?", (path,)).fetchone()
    return row["status"] if row else "Active"


def is_registration_enabled():
    with control_db() as c:
        row = c.execute("select value from admin_settings where key='registration_enabled'").fetchone()
    return not row or row["value"] == "1"


PLAN_FEATURES = {
    "Free": {"Dashboard","Bill","Stock","History","Reports","Services","Labels","Shop"},
    "Starter": {"Dashboard","Bill","Stock","History","Reports","Services","Labels","Shop","Purchases","Suppliers","Customers","Expenses","Staff","Data Vault"},
    "Growth": {"Dashboard","Bill","Stock","History","Reports","Services","Labels","Shop","Purchases","Suppliers","Customers","Expenses","Staff","Data Vault","Advanced Suite","Smart Ops","Cashbook","Sales Analytics","Loyalty","Price Lab","Stock Ledger","Insights","Purchase Scan · On Hold","Reorder Planner","Dead Stock","ABC Analysis","Demand Forecast","Receivables Aging","Customer RFM","Returns Desk","Warranty Registry","Batch & Expiry","Task Manager","Quotation Studio","Bundle Studio","Price Audit","Credit Risk","Day Closing","GST Reconciliation","Margin Guard","Promotion Simulator","Supplier Follow-ups","Supplier Intel","Activity Log"},
    "Pro": {"ALL"}, "Enterprise": {"ALL"}
}


def subscription_for_shop(path):
    with control_db() as c:
        row=c.execute("select plan,period,subscription_status,expires_at from shop_registry where shop_file=?",(path,)).fetchone()
    if not row:return {"plan":"Free","period":"Monthly","status":"Inactive","expires_at":"","features":sorted(PLAN_FEATURES["Free"])}
    plan=row["plan"] if row["plan"] in PLAN_FEATURES else "Free"
    status=row["subscription_status"]
    expiry=row["expires_at"] or ""
    if expiry and expiry < ist_now().date().isoformat(): status="Expired"
    features=sorted(PLAN_FEATURES[plan] if status in ("Active","Trial") else PLAN_FEATURES["Free"])
    return {"plan":plan,"period":row["period"],"status":status,"expires_at":expiry,"features":features}


def feature_allowed(path, endpoint, data):
    sub=subscription_for_shop(path)
    features=set(sub["features"])
    if "ALL" in features:return True
    kind=str(data.get("kind", ""))
    if endpoint=="/service-request":return True
    if endpoint=="/purchase":return "Purchases" in features
    if endpoint=="/supplier":return "Suppliers" in features
    if endpoint=="/customer":return "Customers" in features
    if endpoint=="/expense":return "Expenses" in features
    if endpoint in ("/staff","/delstaff","/resetstaff"):return "Staff" in features
    if endpoint=="/os-record":return kind=="service_request" or "Advanced Suite" in features
    return True


def registration_enabled():
    return is_registration_enabled()


def maintenance_enabled():
    with control_db() as c:
        row=c.execute("select value from admin_settings where key='maintenance_mode'").fetchone()
    return bool(row and row["value"]=="1")


def audit(admin, action, shop_id="", detail="", result="Success", ip=""):
    with control_db() as c:
        c.execute("insert into admin_audit(admin_id,action,shop_id,detail,result,ip,created_at) values(?,?,?,?,?,?,?)",
                  (str(admin)[:100], str(action)[:100], str(shop_id)[:80], str(detail)[:800], str(result)[:60], str(ip)[:80], stamp()))


def safe_shop_path(path, app):
    return isinstance(path, str) and path in shop_files(app) and (APP_DIR / path).exists()


def shop_metrics(path):
    full = APP_DIR / path
    c = sqlite3.connect(str(full), timeout=10)
    c.row_factory = sqlite3.Row
    try:
        def scalar(sql, args=()):
            try:
                return c.execute(sql, args).fetchone()[0]
            except sqlite3.Error:
                return 0
        bill_count = scalar("select count(*) from bills")
        sales = scalar("select coalesce(sum(total),0) from bills where coalesce(cancelled,0)=0")
        purchases = scalar("select coalesce(sum(total),0) from purchases") if c.execute("select 1 from sqlite_master where name='purchases'").fetchone() else 0
        due = scalar("select coalesce(sum(total-paid),0) from bills where coalesce(cancelled,0)=0")
        items = scalar("select count(*) from items where coalesce(active,1)=1")
        stock_qty = scalar("select coalesce(sum(stock),0) from items where coalesce(active,1)=1")
        customers = scalar("select count(*) from customers") if c.execute("select 1 from sqlite_master where name='customers'").fetchone() else 0
        suppliers = scalar("select count(*) from suppliers") if c.execute("select 1 from sqlite_master where name='suppliers'").fetchone() else 0
        users = c.execute("select uid,name,contact,role,coalesce(active,1) active from users order by role,name").fetchall()
        staff = sum(1 for u in users if u["role"] == "staff")
        last = scalar("select max(day) from bills") or ""
        purchase_last = scalar("select max(day) from purchases") if c.execute("select 1 from sqlite_master where name='purchases'").fetchone() else ""
        login_last = scalar("select max(day) from login_events where event='SUCCESS'") if c.execute("select 1 from sqlite_master where name='login_events'").fetchone() else ""
        last = max([str(last or ""), str(purchase_last or ""), str(login_last or "")])
        return {"bill_count": int(bill_count or 0), "sales": round(float(sales or 0),2),
                "purchases":round(float(purchases or 0),2),"outstanding":round(float(due or 0),2),
                "products":int(items or 0),"stock_units":float(stock_qty or 0),"customers":int(customers or 0),
                "suppliers":int(suppliers or 0),"users":len(users),"staff":staff,"last_activity":last,
                "users_list":[dict(uid=u["uid"],name=u["name"],contact=u["contact"],role=u["role"],active=bool(u["active"])) for u in users]}
    finally:
        c.close()


def _open_shop(path):
    c = sqlite3.connect(str(APP_DIR / path), timeout=15)
    c.row_factory = sqlite3.Row
    return c


def shop_support_tickets(shop_file, app):
    """Return only customer-visible support fields for this shop."""
    if not safe_shop_path(shop_file, app):
        return []
    with control_db() as c:
        rows = c.execute("select id,subject,message,priority,status,reply,created_at,updated_at from support_tickets where shop_file=? order by id desc limit 100", (shop_file,)).fetchall()
    return [dict(r) for r in rows]


def create_shop_ticket(shop_file, me, body, app):
    if not safe_shop_path(shop_file, app):
        raise ValueError("Invalid shop")
    subject = str(body.get("subject", "")).strip()[:140]
    message = str(body.get("message", "")).strip()[:2500]
    priority = str(body.get("priority", "Normal"))
    if not subject or not message:
        raise ValueError("Enter a subject and describe the issue.")
    if priority not in ("Low", "Normal", "High"):
        raise ValueError("Invalid support priority")
    meta = read_shop_meta(shop_file)
    with control_db() as c:
        c.execute("insert into support_tickets(shop_file,shop_id,subject,message,priority,status,assigned_to,created_at,updated_at) values(?,?,?,?,?,'Open','ANAMAY COMMERCE Support',?,?)",
                  (shop_file, meta["shop_id"], subject, message, priority, stamp(), stamp()))
        ticket_id = c.execute("select last_insert_rowid()").fetchone()[0]
        c.execute("insert into ticket_events(ticket_id,admin_id,action,status,note,created_at) values(?,?,?,?,?,?)",
                  (ticket_id, "SHOP:" + str(meta["shop_id"]), "Customer ticket submitted", "Open", subject, stamp()))
    return {"ok": True, "ticket_id": ticket_id}


def admin_data(app):
    sync_all_shops(app)
    shops = []
    all_users = []
    service_requests = []
    shop_logins = []
    failed_shop_logins = 0
    total_bills = total_products = total_users = 0
    total_sales = total_purchases = total_due = 0.0
    total_storage = 0
    with control_db() as cc:
        reg = {r["shop_file"]:dict(r) for r in cc.execute("select * from shop_registry")}
        tickets = [dict(r) for r in cc.execute("select * from support_tickets order by id desc limit 100")]
        ticket_events = [dict(r) for r in cc.execute("select * from ticket_events order by id desc limit 150")]
        audit_rows = [dict(r) for r in cc.execute("select * from admin_audit order by id desc limit 100")]
        settings = {r["key"]:r["value"] for r in cc.execute("select * from admin_settings")}
        backups = [dict(r) for r in cc.execute("select id,filename,created_at,size_bytes,sha256,kind,verified from backup_registry order by id desc limit 30")]
        licenses = [dict(r) for r in cc.execute("select id,shop_file,shop_id,key_mask,plan,expires_at,status,created_at from licenses order by id desc limit 100")]
    month = ist_now().strftime("%Y-%m")
    month_new = 0
    trends = {}
    sales_trends = {}
    for path, metadata in reg.items():
        metrics = shop_metrics(path)
        try:
            size = (APP_DIR / path).stat().st_size
        except OSError:
            size = 0
        total_storage += size
        total_bills += metrics["bill_count"]
        total_products += metrics["products"]
        total_users += metrics["users"]
        total_sales += metrics["sales"]
        total_purchases += metrics["purchases"]
        total_due += metrics["outstanding"]
        if metadata.get("registered_at", "").startswith(month):
            month_new += 1
        if metadata.get("registered_at"):
            k = metadata["registered_at"][:7]
            trends[k] = trends.get(k,0)+1
        shops.append({**metadata, **metrics, "storage_bytes":size})
        all_users.extend([{**u,"shop_file":path,"shop_id":metadata["shop_id"],"shop_name":metadata["shop_name"]} for u in metrics["users_list"]])
        try:
            c = _open_shop(path)
            if c.execute("select 1 from sqlite_master where name='login_events'").fetchone():
                for ev in c.execute("select uid,event,ip,created_at from login_events order by id desc limit 200"):
                    shop_logins.append({"shop_name":metadata["shop_name"],"shop_id":metadata["shop_id"],"uid":ev["uid"],"event":ev["event"],"ip":ev["ip"],"created_at":ev["created_at"]})
                    if ev["event"]=="FAILED": failed_shop_logins += 1
            rows = c.execute("select id,title,day,status,payload,created_at from os_records where kind='service_request' order by id desc limit 100").fetchall()
            for r in rows:
                try: payload = json.loads(r["payload"] or "{}")
                except Exception: payload = {}
                service_requests.append({"record_id":r["id"],"shop_file":path,"shop_id":metadata["shop_id"],
                    "shop_name":metadata["shop_name"],"title":r["title"],"day":r["day"],"status":r["status"],"payload":payload,"created_at":r["created_at"]})
            for month_row in c.execute("select substr(day,1,7) month,count(*) count from bills where coalesce(cancelled,0)=0 group by substr(day,1,7)"):
                if month_row["month"]:
                    sales_trends[month_row["month"]] = sales_trends.get(month_row["month"],0) + int(month_row["count"])
            c.close()
        except Exception:
            pass
    shops.sort(key=lambda x:(x.get("registered_at") or x.get("discovered_at") or ""), reverse=True)
    active = sum(1 for s in shops if s["status"] == "Active")
    inactive = sum(1 for s in shops if s["status"] == "Inactive")
    suspended = sum(1 for s in shops if s["status"] == "Suspended")
    system = {"uptime_seconds":int(time.time()-getattr(app,"START_TIME",time.time())),"storage_bytes":total_storage,
              "shop_database_count":len(shops),"database_status":"Healthy"}
    try:
        with control_db() as c:
            check = c.execute("pragma quick_check").fetchone()[0]
        for shop_path in shop_files(app):
            if (APP_DIR/shop_path).exists():
                qc=sqlite3.connect(str(APP_DIR/shop_path),timeout=5)
                try:
                    if qc.execute("pragma quick_check").fetchone()[0] != "ok": check="error"
                finally: qc.close()
        if check != "ok": system["database_status"] = "Needs attention"
    except Exception:
        system["database_status"] = "Unavailable"
    try:
        disk = shutil.disk_usage(str(APP_DIR))
        system.update(disk_total=disk.total,disk_free=disk.free)
    except Exception: pass
    try:
        app_version = (APP_DIR / "VERSION.txt").read_text(encoding="utf-8").strip()
    except Exception: app_version = "2.5"
    with control_db() as c:
        failed_logins = c.execute("select coalesce(sum(failures),0) from admin_attempts").fetchone()[0]
    return {"stats":{"shops":len(shops),"active":active,"inactive":inactive,"suspended":suspended,
              "users":total_users,"bills":total_bills,"products":total_products,"new_this_month":month_new,
              "sales":round(total_sales,2),"purchases":round(total_purchases,2),"outstanding":round(total_due,2),
              "service_requests":len(service_requests)},
            "shops":shops,"users":all_users,"services":service_requests,"tickets":tickets,"ticket_events":ticket_events,
            "audit":audit_rows,"backups":backups,"licenses":licenses,"settings":settings,
            "registration_trends":dict(sorted(trends.items())),"billing_trends":dict(sorted(sales_trends.items())),
            "system":system,"failed_logins":int(failed_logins or 0)+failed_shop_logins,"shop_logins":shop_logins[:150],"version":app_version}


def session_from_request(h):
    cookies = {}
    for part in h.headers.get("Cookie", "").split(";"):
        if "=" in part:
            k,v=part.strip().split("=",1);cookies[k]=v
    token = cookies.get("ac_admin")
    sess = SESSIONS.get(token)
    if not sess:
        return None, None
    if sess["expires"] < time.time():
        SESSIONS.pop(token,None)
        return None,None
    sess["expires"] = time.time()+1800
    return token,sess


def _send(h, code, obj, cookie=None, clear_cookie=False):
    body = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False)
    h.send_response(code)
    h.send_header("Content-Type", "text/html; charset=utf-8" if isinstance(obj,str) else "application/json; charset=utf-8")
    h.send_header("Cache-Control", "no-store")
    h.send_header("X-Content-Type-Options", "nosniff")
    h.send_header("Referrer-Policy", "same-origin")
    h.send_header("Content-Security-Policy", "default-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'")
    if cookie:
        sec = "; Secure" if getattr(h.server,"secure_cookies",False) else ""
        h.send_header("Set-Cookie", f"ac_admin={cookie}; HttpOnly; SameSite=Strict; Path=/admin; Max-Age=1800{sec}")
    if clear_cookie:
        h.send_header("Set-Cookie", "ac_admin=; HttpOnly; SameSite=Strict; Path=/admin; Max-Age=0")
    raw = body.encode("utf-8")
    h.send_header("Content-Length", str(len(raw)))
    h.end_headers()
    h.wfile.write(raw)


def _audit_from_body(sess, action, body, result="Success"):
    audit(sess["username"], action, body.get("shop_id") or body.get("shop_file") or "", body.get("detail") or body.get("notes") or "", result, _ip(h))


def _admin_page():
    return ADMIN_PAGE


ADMIN_PAGE = r'''<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ANAMAY COMMERCE · Super Admin</title>
<style>
:root{color-scheme:dark;--bg:#061629;--panel:#0b223b;--panel2:#102c49;--line:#23445f;--text:#edf5fc;--muted:#9db3c8;--orange:#ff922e;--orange2:#ffc078;--red:#ff6262;--green:#55d6a2}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 92% 0%,#163a5b 0,transparent 32%),linear-gradient(135deg,#061629,#081d34 55%,#061629);color:var(--text);font:14px Inter,Segoe UI,Arial,sans-serif;min-height:100vh}
button,input,select,textarea{font:inherit;border:1px solid var(--line);border-radius:10px;padding:10px 12px;background:#071b30;color:var(--text);outline:none}input:focus,select:focus,textarea:focus{border-color:var(--orange);box-shadow:0 0 0 3px #ff922e22}button{cursor:pointer;background:#102a45;transition:.18s}button:hover{border-color:var(--orange);transform:translateY(-1px)}button.primary{background:linear-gradient(110deg,#f47d20,#ffad52);border:0;color:#1d2630;font-weight:800}button.danger{border-color:#87444a;color:#ffb1b1}button.good{border-color:#2d735e;color:#92f3c8}
#auth{min-height:100vh;display:grid;place-items:center;padding:20px}.auth-card{width:min(460px,100%);padding:30px;border:1px solid #294a66;border-radius:22px;background:linear-gradient(145deg,#0c2744,#07192c);box-shadow:0 25px 90px #0008}.brand{color:var(--orange);font-weight:900;letter-spacing:2px}.auth-card h1{font-size:26px}.auth-card p{color:var(--muted);line-height:1.5}.auth-card input{display:block;width:100%;margin:10px 0}.auth-card button{width:100%;margin-top:10px}
#app{display:none;min-height:100vh}.side{position:fixed;inset:0 auto 0 0;width:245px;background:linear-gradient(180deg,#041426,#09223c);border-right:1px solid #1b3e5c;padding:18px 12px;overflow:auto}.side h2{font-size:18px;color:var(--orange);margin:4px 8px 2px}.side small{display:block;color:var(--muted);margin:0 8px 22px}.side button{display:block;text-align:left;width:100%;margin:4px 0;border-color:transparent;background:transparent;color:#c9d9e8}.side button.active{background:linear-gradient(90deg,#ff922e22,#ff922e08);border-color:#a85a25;color:#ffd2a5}.content{margin-left:245px;padding:0 26px 40px;min-width:0}.top{height:76px;display:flex;align-items:center;justify-content:space-between;border-bottom:1px solid #1b3b56;margin-bottom:22px}.top strong{font-size:17px}.top span{color:var(--muted)}.page{max-width:1500px;margin:auto}.page h1{font-size:26px;margin:0 0 8px}.sub{color:var(--muted);margin:0 0 20px}.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin:18px 0}.card{background:linear-gradient(145deg,#102d4b,#0a2038);border:1px solid var(--line);border-radius:16px;padding:17px;min-height:102px;box-shadow:0 12px 30px #0002}.card span{display:block;color:var(--muted);font-size:11px;font-weight:800;letter-spacing:.7px;text-transform:uppercase}.card b{display:block;font-size:26px;margin-top:10px}.card.orange{border-top:3px solid var(--orange)}
.panel{background:#0a2038;border:1px solid var(--line);border-radius:16px;padding:18px;margin:14px 0;overflow:auto}.panel h3{margin:0 0 14px;color:#ffd0a2}.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap}.row input,.row select{max-width:250px}.muted{color:var(--muted)}table{width:100%;border-collapse:collapse;min-width:760px}th,td{text-align:left;padding:11px 10px;border-bottom:1px solid #1c3c58;vertical-align:top}th{color:#ffcd9a;text-transform:uppercase;font-size:10px;letter-spacing:.7px;background:#102944;position:sticky;top:0}td{color:#e3edf6}tr:hover td{background:#ffffff08}.pill{display:inline-block;padding:4px 8px;border-radius:20px;font-size:11px;font-weight:800;background:#183b58;color:#cfe8ff}.pill.Active,.pill.Healthy,.pill.Open{background:#123c35;color:#9af0c9}.pill.Suspended,.pill.Inactive,.pill.Expired{background:#4a232a;color:#ffb5bc}.pill.Trial,.pill.Pending{background:#4b361f;color:#ffcf9a}.barrow{display:grid;grid-template-columns:90px 1fr 45px;gap:10px;align-items:center;margin:9px 0;color:var(--muted)}.bar{height:10px;background:#112e49;border-radius:20px;overflow:hidden}.bar i{display:block;height:100%;background:linear-gradient(90deg,#f47c20,#ffc078);border-radius:20px}.empty{padding:28px;text-align:center;color:var(--muted)}.grid2{display:grid;grid-template-columns:repeat(auto-fit,minmax(280px,1fr));gap:14px}.status{color:var(--green)}.actions{display:flex;gap:5px;flex-wrap:wrap}.actions button{padding:6px 8px;font-size:12px}.note{font-size:12px;color:var(--muted);line-height:1.5}.field{display:grid;gap:5px;margin:8px 0}.field label{font-size:11px;color:var(--muted);font-weight:800;text-transform:uppercase}.field input,.field select,.field textarea{width:100%}.toast{position:fixed;right:18px;bottom:18px;background:#153d35;border:1px solid #2d8669;border-radius:12px;padding:12px 16px;z-index:20}
body.admin-day{background:linear-gradient(135deg,#f4f7fb,#e9eff6 60%,#f9fafc);color:#14263b}body.admin-day .side{background:linear-gradient(180deg,#102a45,#183a5a);border-color:#c9d8e6}body.admin-day .content .top{border-color:#cbd7e2}body.admin-day .top span{color:#4f657a}body.admin-day .panel{background:#fff;border-color:#d5e0ea;color:#172b40;box-shadow:0 8px 22px #102a4510}body.admin-day .card{background:linear-gradient(145deg,#fff,#edf4fb);border-color:#d5e0ea;color:#172b40}body.admin-day .card span,body.admin-day .muted,body.admin-day .sub{color:#526b82}body.admin-day th{background:#e8f0f7;color:#17334e;border-color:#d5e0ea}body.admin-day td{color:#1c3044;border-color:#e0e8ef}body.admin-day tr:hover td{background:#f2f7fb}body.admin-day input,body.admin-day select,body.admin-day textarea{background:#fff;color:#172b40;border-color:#c8d5e1}body.admin-day button{background:#edf3f8;color:#18334e;border-color:#c8d5e1}body.admin-day button.primary{background:linear-gradient(110deg,#f47d20,#ffad52);color:#1d2630;border:0}body.admin-day .auth-card{background:linear-gradient(145deg,#fff,#eef4fa);color:#14263b;border-color:#d0dce7}body.admin-day .auth-card p{color:#50677d}body.admin-day .auth-card input{background:#fff;color:#14263b;border-color:#c8d5e1}body.admin-day .panel h3{color:#9a4c12}body.admin-day .bar{background:#e3edf5}body.admin-day .pill{background:#e4eef7;color:#284762}
@media(max-width:850px){.side{position:static;width:100%;height:auto;display:flex;flex-wrap:wrap;gap:4px;padding:10px}.side h2,.side small{width:100%;margin-bottom:4px}.side button{width:auto;display:inline-block;padding:8px}.content{margin:0;padding:0 12px 30px}.top{height:60px}.page h1{font-size:22px}}
</style></head><body>
<div id="auth"><div class="auth-card"><div class="brand">ANAMAY COMMERCE</div><h1 id="authTitle">SUPER ADMIN CONTROL CENTER</h1><p id="authHint">Secure owner-only management console.</p><form id="authForm"></form></div></div>
<div id="app"><aside class="side"><h2>ANAMAY COMMERCE</h2><small>SUPER ADMIN · CONTROL CENTER</small><div id="nav"></div></aside><main class="content"><header class="top"><strong id="topTitle">Overview</strong><div class="row"><span id="who">Secure session · 30 min idle timeout</span><button onclick="toggleAdminTheme()" id="adminThemeBtn">☀️ Day Mode</button></div></header><div id="page" class="page"></div></main></div><div id="toast" hidden class="toast"></div>
<script>
const $=id=>document.getElementById(id),esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])),fmt=v=>'₹'+Number(v||0).toLocaleString('en-IN',{maximumFractionDigits:2}),bytes=v=>{v=Number(v)||0;return v>1073741824?(v/1073741824).toFixed(2)+' GB':v>1048576?(v/1048576).toFixed(1)+' MB':(v/1024).toFixed(0)+' KB'};
let csrf='',DATA=null,TAB='Dashboard',ME=null;
async function raw(url,opt={}){let h=opt.headers||{};h['Content-Type']='application/json';if(csrf)h['X-AC-CSRF']=csrf;opt.headers=h;const r=await fetch(url,opt);let d;try{d=await r.json()}catch(e){d=await r.text()}if(!r.ok)throw new Error(typeof d==='string'?d:(d.error||'Request failed'));return d}
async function toast(s){$('toast').textContent=s;$('toast').hidden=false;setTimeout(()=>$('toast').hidden=true,3000)}
function showAuth(setup){$('auth').style.display='grid';$('app').style.display='none';$('authTitle').textContent=setup?'CREATE SUPER ADMIN':'SUPER ADMIN CONTROL CENTER';$('authHint').textContent=setup?'Create the first secure administrator account. Use a unique password with at least 14 characters.':'Sign in to manage registered shops, services, subscriptions and system security.';
 $('authForm').innerHTML=`<div class="field"><label>Admin username</label><input id="au" required minlength="3" value="${setup?'owner':'admin'}"></div><div class="field"><label>Password</label><input id="ap" type="password" required minlength="${setup?14:1}" autocomplete="${setup?'new-password':'current-password'}"></div>${setup?'<div class="field"><label>Confirm password</label><input id="ap2" type="password" required minlength="14"></div>':''}<button class="primary" type="submit">${setup?'Create secure admin account':'Sign in securely'}</button>`;
 $('authForm').onsubmit=async e=>{e.preventDefault();const username=$('au').value.trim(),password=$('ap').value;if(setup&&password!==$('ap2').value)return toast('Passwords do not match.');try{const d=await raw(setup?'/admin/setup':'/admin/login',{method:'POST',body:JSON.stringify({username,password})});csrf=d.csrf;ME=d.username;await enter()}catch(err){toast(err.message)}}}
async function boot(){try{const s=await raw('/admin/state');if(s.authenticated){csrf=s.csrf;ME=s.username;await enter()}else showAuth(s.setup_required)}catch(e){showAuth(true)}}
async function enter(){DATA=await raw('/admin/data');$('auth').style.display='none';$('app').style.display='block';$('who').textContent='Signed in as '+ME+' · 30 min idle timeout';render()}
const tabs=['Dashboard','Shops','Users & Staff','Sales Overview','Inventory Overview','Subscriptions','License Management','Support Center','Services Queue','System Monitoring','Backup & Restore','Audit Logs','Security Settings','Software Settings','Admin Profile'];
function nav(){ $('nav').innerHTML=tabs.map(t=>`<button class="${TAB===t?'active':''}" onclick="TAB='${t}';render()">${t}</button>`).join('') }
function card(label,value,extra=''){return `<div class="card orange"><span>${label}</span><b>${value}</b>${extra?`<small class="muted">${extra}</small>`:''}</div>`}
function panel(title,body){return `<section class="panel"><h3>${title}</h3>${body}</section>`}
function table(head,rows){return `<div style="overflow:auto"><table><thead><tr>${head.map(x=>`<th>${x}</th>`).join('')}</tr></thead><tbody>${rows.length?rows.map(r=>'<tr>'+r.map(x=>`<td>${x??''}</td>`).join('')+'</tr>').join(''):`<tr><td colspan="${head.length}" class="empty">No records yet.</td></tr>`}</tbody></table></div>`}
function bars(obj){const a=Object.entries(obj||{});const max=Math.max(1,...a.map(x=>x[1]));return a.length?a.map(([k,v])=>`<div class="barrow"><span>${esc(k)}</span><div class="bar"><i style="width:${v/max*100}%"></i></div><b>${v}</b></div>`).join(''):'<div class="empty">Trend data will appear as new registrations and billing activity are recorded.</div>'}
function render(){nav();$('topTitle').textContent=TAB;if($('adminThemeBtn'))$('adminThemeBtn').textContent=document.body.classList.contains('admin-day')?'🌙 Night Mode':'☀️ Day Mode';const s=DATA.stats||{},sh=DATA.shops||[],u=DATA.users||[];let h='';
 if(TAB==='Dashboard')h=`<h1>Super Admin Dashboard</h1><p class="sub">Multi-shop overview · operational summaries only · private shop records remain isolated.</p><div class="cards">${card('Registered shops',s.shops)}${card('Active shops',s.active)}${card('Inactive / suspended',s.inactive+' / '+s.suspended)}${card('Registered users',s.users)}${card('Bills generated',s.bills)}${card('Active products',s.products)}${card('New this month',s.new_this_month)}${card('Service requests',s.service_requests)}</div><div class="grid2">${panel('Registration trend',bars(DATA.registration_trends))}${panel('Billing activity',bars(DATA.billing_trends))}</div>${panel('System pulse',`<div class="cards">${card('System health',esc(DATA.system.database_status))}${card('Storage in use',bytes(DATA.system.storage_bytes))}${card('Shop databases',DATA.system.shop_database_count)}${card('Application version',esc(DATA.version))}</div>`)}${panel('Recently active shops',table(['Shop','Owner','Status','Bills','Last activity'],sh.slice().sort((a,b)=>(b.last_activity||'').localeCompare(a.last_activity||'')).slice(0,8).map(x=>[esc(x.shop_name),esc(x.owner_name),`<span class="pill ${esc(x.status)}">${esc(x.status)}</span>`,x.bill_count,esc(x.last_activity||'—')])))}${panel('Latest admin activities',table(['Time','Admin','Action','Shop','Result'],(DATA.audit||[]).slice(0,10).map(x=>[esc(x.created_at),esc(x.admin_id),esc(x.action),esc(x.shop_id),esc(x.result)])) )}`;
 if(TAB==='Shops'){h=`<h1>Shop Management</h1><p class="sub">Search, activate, deactivate, suspend and annotate isolated shop databases. Existing records are not deleted.</p><div class="row"><input id="shopSearch" placeholder="Search shop, owner, mobile or Seller ID" oninput="renderShops()"><button onclick="refresh()">Refresh</button><button onclick="exportShopsCsv()">Export shop list CSV</button></div><div id="shopTable"></div><div id="shopDetail"></div>`}
 if(TAB==='Users & Staff')h=`<h1>User & Staff Management</h1><p class="sub">Only account status and identity fields are shown. Passwords and hashes are never displayed.</p>${table(['Shop','Shop ID','Name','Mobile','User ID','Role','Status','Actions'],u.map(x=>[esc(x.shop_name),esc(x.shop_id),esc(x.name),esc(x.contact),esc(x.uid),esc(x.role),`<span class="pill ${x.active?'Active':'Inactive'}">${x.active?'Active':'Disabled'}</span>`,`<div class="actions"><button onclick="userAction('${esc(x.shop_file)}','${esc(x.uid)}','${x.active?'disable':'enable'}')">${x.active?'Disable':'Enable'}</button><button onclick="userAction('${esc(x.shop_file)}','${esc(x.uid)}','reset')">Force reset</button></div>`]))}`;
 if(TAB==='Sales Overview')h=`<h1>Sales Overview</h1><p class="sub">Aggregated totals across shop databases; no customer-level or invoice-level data is exposed here.</p><div class="cards">${card('Recorded sales',fmt(s.sales))}${card('Purchase value',fmt(s.purchases))}${card('Outstanding receivables',fmt(s.outstanding))}${card('Bill count',s.bills)}</div>${table(['Shop','Bills','Sales','Purchases','Outstanding'],sh.map(x=>[esc(x.shop_name),x.bill_count,fmt(x.sales),fmt(x.purchases),fmt(x.outstanding)]))}`;
 if(TAB==='Inventory Overview')h=`<h1>Inventory Overview</h1><p class="sub">Shop-wise stock counts and storage footprint. No item-level product or cost list is exposed by default.</p>${table(['Shop','Products','Total units','Customers','Suppliers','Storage'],sh.map(x=>[esc(x.shop_name),x.products,Number(x.stock_units||0).toLocaleString('en-IN'),x.customers,x.suppliers,bytes(x.storage_bytes)]))}`;
 if(TAB==='Subscriptions')h=`<h1>Subscriptions & Plans</h1><p class="sub">Manual plan assignment only. Real payment collection is not enabled.</p>${table(['Shop','Plan','Period','Status','Expiry','Actions'],sh.map(x=>[esc(x.shop_name),esc(x.plan),esc(x.period),`<span class="pill ${esc(x.subscription_status)}">${esc(x.subscription_status)}</span>`,esc(x.expires_at||'—'),`<div class="actions"><button onclick="editSubscription('${esc(x.shop_file)}','${esc(x.shop_id)}')">Manage plan</button></div>`]))}`;
 if(TAB==='License Management')h=`<h1>License Management</h1><p class="sub">License keys are shown only once at generation. Only their masked identifier and hash are stored.</p><div class="panel"><div class="row"><select id="licShop">${sh.map(x=>`<option value="${esc(x.shop_file)}">${esc(x.shop_name)} · ${esc(x.shop_id)}</option>`).join('')}</select><select id="licPlan"><option>Free</option><option>Starter</option><option>Growth</option><option>Pro</option><option>Enterprise</option></select><input id="licExpiry" type="date"><button class="primary" onclick="generateLicense()">Generate license</button></div><p class="note">A generated key is not a payment receipt. The subscription must be assigned separately.</p><div id="licenseResult"></div></div>${table(['Shop ID','Masked key','Plan','Expiry','Status','Created'],(DATA.licenses||[]).map(x=>[esc(x.shop_id),esc(x.key_mask),esc(x.plan),esc(x.expires_at||'—'),esc(x.status),esc(x.created_at)]))}`;
 if(TAB==='Support Center'||TAB==='Services Queue')h=`<h1>${TAB}</h1><p class="sub">Requests submitted from the shop's Services page appear here. Replies and status updates are stored in the owning shop database.</p>${table(['Shop','Request','Type / details','Date','Status','Actions'],(DATA.services||[]).slice().sort((a,b)=>(b.created_at||'').localeCompare(a.created_at||'')).map(x=>[esc(x.shop_name),esc(x.title),`<details><summary>View request</summary><pre style="white-space:pre-wrap;color:#cfe0ef">${esc(JSON.stringify(x.payload,null,2))}</pre></details>`,esc(x.day),`<span class="pill ${esc(x.status)}">${esc(x.status)}</span>`,`<div class="actions"><button onclick="serviceAction('${esc(x.shop_file)}',${x.record_id},'In Progress')">In progress</button><button class="good" onclick="serviceAction('${esc(x.shop_file)}',${x.record_id},'Contacted')">Contacted</button><button onclick="serviceAction('${esc(x.shop_file)}',${x.record_id},'Closed')">Close</button></div>`]))}${panel('Support tickets',`<input id="ticketSearch" placeholder="Search tickets by Shop ID" oninput="filterTickets(this.value)"><div id="ticketList">`+table(['ID','Shop ID','Subject','Priority','Status','Assigned','Actions'],(DATA.tickets||[]).map(x=>[x.id,esc(x.shop_id),esc(x.subject),esc(x.priority),esc(x.status),esc(x.assigned_to),`<button onclick="ticketEdit(${x.id})">Update</button>`]))+`</div>`)}${panel('Support history',table(['Time','Ticket','Admin','Action','Status','Note'],(DATA.ticket_events||[]).map(x=>[esc(x.created_at),x.ticket_id,esc(x.admin_id),esc(x.action),esc(x.status),esc(x.note)])))}<div class="panel"><h3>Create support ticket</h3><div class="row"><select id="ticketShop">${sh.map(x=>`<option value="${esc(x.shop_file)}">${esc(x.shop_name)}</option>`).join('')}</select><input id="ticketSubject" placeholder="Subject"><select id="ticketPriority"><option>Normal</option><option>High</option><option>Urgent</option><option>Low</option></select><input id="ticketMessage" placeholder="Customer message"><button class="primary" onclick="createTicket()">Create ticket</button></div></div>`;
 if(TAB==='System Monitoring')h=`<h1>System Monitoring</h1><p class="sub">Local server health and database/storage diagnostics for this installation.</p><div class="cards">${card('Database health',esc(DATA.system.database_status))}${card('Server uptime',Math.floor(DATA.system.uptime_seconds/3600)+'h '+Math.floor(DATA.system.uptime_seconds%3600/60)+'m')}${card('App storage',bytes(DATA.system.storage_bytes))}${card('Disk free',bytes(DATA.system.disk_free))}</div>${panel('System details',table(['Check','Value'],[['Application',esc(DATA.version)],['Shop databases',DATA.system.shop_database_count],['Disk capacity',bytes(DATA.system.disk_total)],['Available disk',bytes(DATA.system.disk_free)],['Failed admin login attempts',DATA.failed_logins],['Error log','No persistent application error log configured in this local build'],['Background jobs','No background worker configured; no jobs are running']]))}${panel('Diagnostic export',`<button class="primary" onclick="downloadDiagnostics()">Download system diagnostic JSON</button><p class="note">Contains version, health, counts and database file sizes—not customer invoices, passwords or password hashes.</p>`)}`;
 if(TAB==='Backup & Restore')h=`<h1>Backup & Restore Center</h1><p class="sub">Verified full-system backups include tenant databases and the control database. Restore automatically creates a safety snapshot first.</p>${panel('Create a backup',`<button class="primary" onclick="createBackup()">Create full backup now</button><p class="note">Backups are encrypted with a password you set. Keep the password separately; it cannot be recovered. Store a second copy on a separate drive. Do not share backup files.</p>`)}${panel('Backup history',table(['ID','File','Created','Size','SHA-256','Verified','Action'],(DATA.backups||[]).map(x=>[x.id,esc(x.filename),esc(x.created_at),bytes(x.size_bytes),esc(String(x.sha256).slice(0,16)+'…'),x.verified?'Yes':'No',`<button onclick="downloadBackup(${x.id})">Download</button><button onclick="restoreBackup(${x.id},'${esc(x.filename)}')">Restore</button>`])) )}`;
 if(TAB==='Audit Logs')h=`<h1>Audit Logs</h1><p class="sub">Sensitive admin actions are timestamped with administrator identity, affected shop and result.</p>${table(['Time','Admin ID','Action','Affected shop','Details','IP address','Result'],(DATA.audit||[]).map(x=>[esc(x.created_at),esc(x.admin_id),esc(x.action),esc(x.shop_id),esc(x.detail),esc(x.ip||'—'),esc(x.result)]))}`;
 if(TAB==='Security Settings')h=`<h1>Security Settings</h1><p class="sub">This local control center uses PBKDF2-HMAC-SHA256 password hashing, login throttling, CSRF tokens, HttpOnly/SameSite cookies and 30-minute idle expiry.</p>${panel('Security status',table(['Control','Status'],[['Password hashes','Never displayed'],['CSRF protection','Enabled for admin POST requests'],['Session cookies','HttpOnly · SameSite Strict'],['Idle timeout','30 minutes'],['Failed login throttling','5 attempts / 10 minutes'],['Two-factor authentication','Not implemented in this local release'],['TLS / HTTPS','Not enabled for loopback desktop use; required before public hosting']]))}${panel('Recent shop login history',table(['Time','Shop','Shop ID','User ID','Event','IP'],(DATA.shop_logins||[]).map(x=>[esc(x.created_at||x.day||'—'),esc(x.shop_name),esc(x.shop_id),esc(x.uid),esc(x.event),esc(x.ip)])))}<div class="row"><button class="danger" onclick="revokeSessions()">Revoke all other admin sessions</button></div>`;
 if(TAB==='Software Settings')h=`<h1>Software & Registration Settings</h1><p class="sub">Control new shop registrations, maintenance mode and the support contact shown in this installation.</p>${panel('Registration and maintenance',`<div class="row"><label><input type="checkbox" id="regEnabled" ${DATA.settings.registration_enabled==='1'?'checked':''}> Allow new shop registrations</label><label><input type="checkbox" id="maintenanceEnabled" ${DATA.settings.maintenance_mode==='1'?'checked':''}> Enable maintenance mode (blocks shop writes)</label><input id="supportEmail" value="${esc(DATA.settings.support_email||'')}" placeholder="Support email"><button class="primary" onclick="saveSoftwareSettings()">Save settings</button></div><p class="note">Maintenance mode is local to this application process. It does not stop the Super Admin console.</p>`)}`;
 if(TAB==='Admin Profile')h=`<h1>Admin Profile</h1><p class="sub">Change the Super Admin password. Existing password is never displayed.</p>${panel('Change password',`<div class="field"><label>Current password</label><input id="oldPass" type="password"></div><div class="field"><label>New password · 14+ characters</label><input id="newPass" type="password"></div><button class="primary" onclick="changePassword()">Update admin password</button>`)}${panel('Session',`<p>Signed in as <b>${esc(ME)}</b>.</p><button class="danger" onclick="logout()">Logout</button>`)}`;
 $('page').innerHTML=h; if(TAB==='Shops')renderShops();}
function renderShops(){const q=($('shopSearch')?.value||'').toLowerCase();const sh=(DATA.shops||[]).filter(x=>[x.shop_name,x.owner_name,x.owner_mobile,x.shop_id].join(' ').toLowerCase().includes(q));$('shopTable').innerHTML=table(['Shop','Owner','Mobile','Seller ID','Status','Staff','Bills','Registered','Last activity','Plan','Actions'],sh.map(x=>[esc(x.shop_name),esc(x.owner_name),esc(x.owner_mobile),esc(x.shop_id),`<span class="pill ${esc(x.status)}">${esc(x.status)}</span>`,x.staff||0,x.bill_count,esc(x.registered_at||'—'),esc(x.last_activity||'—'),esc(x.plan),`<div class="actions"><button class="good" onclick="shopAction('${esc(x.shop_file)}','Active')">Activate</button><button onclick="shopAction('${esc(x.shop_file)}','Inactive')">Deactivate</button><button class="danger" onclick="shopAction('${esc(x.shop_file)}','Suspended')">Suspend</button><button onclick="showShopProfile('${esc(x.shop_file)}')">Profile</button><button onclick="editNotes('${esc(x.shop_file)}','${esc(x.shop_id)}')">Notes</button><button onclick="editSubscription('${esc(x.shop_file)}','${esc(x.shop_id)}')">Plan</button></div>`]))}
function filterTickets(q){const root=$('ticketList');if(!root)return;const term=String(q||'').toLowerCase();root.querySelectorAll('tbody tr').forEach(tr=>{tr.style.display=tr.innerText.toLowerCase().includes(term)?'':'none'})}
function showShopProfile(file){const x=(DATA.shops||[]).find(z=>z.shop_file===file);if(!x)return;const box=$('shopDetail');box.innerHTML=`<section class="panel"><div class="row" style="justify-content:space-between"><h3>Shop profile · ${esc(x.shop_name)}</h3><button onclick="$('shopDetail').innerHTML=''">Close</button></div><div class="cards">${card('Shop ID',esc(x.shop_id))}${card('Owner',esc(x.owner_name))}${card('Mobile',esc(x.owner_mobile))}${card('Status',esc(x.status))}${card('Bills',x.bill_count)}${card('Products',x.products)}${card('Customers',x.customers)}${card('Suppliers',x.suppliers)}${card('Sales',fmt(x.sales))}${card('Purchases',fmt(x.purchases))}${card('Outstanding',fmt(x.outstanding))}${card('Staff accounts',x.staff||0)}${card('Software version',esc(DATA.version))}${card('Stock units',Number(x.stock_units||0).toLocaleString('en-IN'))}</div><p class="note">Registered: ${esc(x.registered_at||'Date not recorded for older shop')} · Last activity: ${esc(x.last_activity||'No bills/purchases recorded')} · Plan: ${esc(x.plan)} (${esc(x.subscription_status)}) · Storage: ${bytes(x.storage_bytes)}</p><div class="row"><button class="primary" onclick="createShopBackup('${esc(file)}','${esc(x.shop_name)}')">Create encrypted shop backup</button><button onclick="exportShopProfile('${esc(file)}')">Export shop profile JSON</button></div><p class="note">Privacy: this profile shows operational summaries only. Customer-level invoices, item costs and detailed transactions are not exposed here.</p></section>`;box.scrollIntoView({behavior:'smooth',block:'start'})}
function exportShopsCsv(){const cols=['shop_name','shop_id','owner_name','owner_mobile','status','plan','period','subscription_status','registered_at','last_activity','bill_count','sales','purchases','outstanding','products','customers','suppliers','storage_bytes'];const rows=[cols.join(','),...(DATA.shops||[]).map(x=>cols.map(k=>'"'+String(x[k]??'').replaceAll('"','""')+'"').join(','))];const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([rows.join('\n')],{type:'text/csv'}));a.download='ANAMAY-shop-registry.csv';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)}
async function createShopBackup(file,name){if(!confirm('Create an encrypted backup for '+name+' only?'))return;const password=prompt('Set backup encryption password (12+ characters). Keep it safe.');if(!password||password.length<12)return toast('Use a backup password with 12+ characters.');if(password!==prompt('Confirm backup password'))return toast('Backup passwords do not match.');await postAction('/admin/backup',{kind:'Shop',shop_file:file,password})}
function exportShopProfile(file){const x=(DATA.shops||[]).find(z=>z.shop_file===file);if(!x)return;const safe={shop_name:x.shop_name,shop_id:x.shop_id,owner_name:x.owner_name,owner_mobile:x.owner_mobile,status:x.status,plan:x.plan,period:x.period,subscription_status:x.subscription_status,expires_at:x.expires_at,registered_at:x.registered_at,last_activity:x.last_activity,staff:x.staff,bill_count:x.bill_count,sales:x.sales,purchases:x.purchases,outstanding:x.outstanding,products:x.products,customers:x.customers,suppliers:x.suppliers,storage_bytes:x.storage_bytes,software_version:DATA.version};const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(safe,null,2)],{type:'application/json'}));a.download='ANAMAY-shop-'+x.shop_id+'-profile.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)}
function toggleAdminTheme(){document.body.classList.toggle('admin-day');const day=document.body.classList.contains('admin-day');try{localStorage.setItem('ac_admin_theme',day?'day':'night')}catch(e){}$('adminThemeBtn').textContent=day?'🌙 Night Mode':'☀️ Day Mode'}
try{if(localStorage.getItem('ac_admin_theme')==='day')document.body.classList.add('admin-day')}catch(e){}
async function refresh(){DATA=await raw('/admin/data');render();toast('Control center refreshed')}
async function postAction(url,obj){await raw(url,{method:'POST',body:JSON.stringify(obj)});DATA=await raw('/admin/data');render();toast('Saved successfully')}
async function shopAction(file,status){if(!confirm('Set shop status to '+status+'?'))return;const s=DATA.shops.find(x=>x.shop_file===file);await postAction('/admin/shop-action',{shop_file:file,status,notes:s?.notes||''})}
async function editNotes(file,id){const s=DATA.shops.find(x=>x.shop_file===file);const notes=prompt('Internal admin note for '+id,s?.notes||'');if(notes===null)return;await postAction('/admin/shop-action',{shop_file:file,status:s?.status||'Active',notes})}
function editSubscription(file,id){const s=DATA.shops.find(x=>x.shop_file===file);const plan=prompt('Plan: Free / Starter / Growth / Pro / Enterprise',s?.plan||'Free');if(!plan)return;const period=prompt('Billing cycle: Monthly / Yearly',s?.period||'Monthly');if(!period)return;const expiry=prompt('Expiry date YYYY-MM-DD (blank = none)',s?.expires_at||'');const status=prompt('Subscription status: Trial / Active / Past Due / Cancelled / Expired',s?.subscription_status||'Trial');postAction('/admin/subscription',{shop_file:file,plan,period,expires_at:expiry,status})}
async function userAction(file,uid,action){if(!confirm(action+' account '+uid+'?'))return;const d=await raw('/admin/user-action',{method:'POST',body:JSON.stringify({shop_file:file,uid,action})});DATA=await raw('/admin/data');render();if(d.temporary_password)alert('One-time temporary password: '+d.temporary_password+'\nShare securely with the account owner. It is not stored in plain text.');toast('User action completed')}
async function serviceAction(file,id,status){const note=prompt('Internal note / executive update (optional):')||'';await postAction('/admin/service-action',{shop_file:file,record_id:id,status,note})}
async function createTicket(){await postAction('/admin/ticket-action',{action:'create',shop_file:$('ticketShop').value,subject:$('ticketSubject').value,message:$('ticketMessage').value,priority:$('ticketPriority').value})}
async function ticketEdit(id){const status=prompt('Status: Open / In Progress / Waiting / Resolved / Closed','In Progress');if(!status)return;const reply=prompt('Reply / customer update (optional):')||'';const note=prompt('Internal note (optional):')||'';await postAction('/admin/ticket-action',{action:'update',id,status,reply,internal_notes:note})}
async function generateLicense(){const d=await raw('/admin/license',{method:'POST',body:JSON.stringify({shop_file:$('licShop').value,plan:$('licPlan').value,expires_at:$('licExpiry').value})});$('licenseResult').innerHTML='<p class="status">Generated once: <b>'+esc(d.license_key)+'</b></p><p class="note">Copy and store securely. The full key will not be shown again.</p>';DATA=await raw('/admin/data');}
function downloadBackup(id){window.location.href='/admin/backup/download?id='+encodeURIComponent(id)}
async function createBackup(){if(!confirm('Create an encrypted full-system backup now?'))return;const password=prompt('Set a backup encryption password (minimum 12 characters). Keep it safe; it cannot be recovered.');if(!password||password.length<12)return toast('Use a backup password with 12+ characters.');const confirmPassword=prompt('Confirm backup password');if(password!==confirmPassword)return toast('Backup passwords do not match.');await postAction('/admin/backup',{kind:'Full',password})}
async function restoreBackup(id,name){const password=prompt('Enter the encryption password for '+name);if(!password)return;if(prompt('Restoring replaces current database files. A safety backup is created first. Type RESTORE to continue.\n'+name)!=='RESTORE')return;await postAction('/admin/restore',{id,confirm:'RESTORE',password})}
async function revokeSessions(){if(!confirm('Revoke every other active Super Admin session?'))return;await postAction('/admin/revoke-sessions',{})}
async function changePassword(){await raw('/admin/password',{method:'POST',body:JSON.stringify({old_password:$('oldPass').value,new_password:$('newPass').value})});toast('Password updated. Please sign in again.');await logout()}
async function logout(){try{await raw('/admin/logout',{method:'POST',body:'{}'})}catch(e){}csrf='';ME=null;DATA=null;showAuth(false)}
async function saveSoftwareSettings(){await raw('/admin/settings',{method:'POST',body:JSON.stringify({key:'registration_enabled',value:$('regEnabled').checked?'1':'0'})});await raw('/admin/settings',{method:'POST',body:JSON.stringify({key:'maintenance_mode',value:$('maintenanceEnabled').checked?'1':'0'})});await raw('/admin/settings',{method:'POST',body:JSON.stringify({key:'support_email',value:$('supportEmail').value})});DATA=await raw('/admin/data');render();toast('Software settings saved')};
function downloadDiagnostics(){const obj={version:DATA.version,system:DATA.system,stats:DATA.stats,shops:(DATA.shops||[]).map(x=>({shop_id:x.shop_id,shop_name:x.shop_name,status:x.status,storage_bytes:x.storage_bytes,bills:x.bill_count,products:x.products})),generated_at:new Date().toISOString()};const a=document.createElement('a');a.href=URL.createObjectURL(new Blob([JSON.stringify(obj,null,2)],{type:'application/json'}));a.download='ANAMAY-system-diagnostics.json';a.click();setTimeout(()=>URL.revokeObjectURL(a.href),1000)}
boot();
</script></body></html>'''


def _attempt_allowed(ip):
    now=time.time()
    with control_db() as c:
        row=c.execute("select failures,window_start,locked_until from admin_attempts where ip=?",(ip,)).fetchone()
        if row and row["locked_until"]>now:
            return False
        if row and now-row["window_start"]<600 and row["failures"]>=5:
            c.execute("update admin_attempts set locked_until=? where ip=?",(now+600,ip))
            return False
    return True


def _record_failed(ip):
    now=time.time()
    with control_db() as c:
        row=c.execute("select failures,window_start from admin_attempts where ip=?",(ip,)).fetchone()
        if not row or now-row["window_start"]>=600:
            c.execute("insert or replace into admin_attempts(ip,failures,window_start,locked_until) values(?,?,?,0)",(ip,1,now))
        else:
            failures=int(row["failures"])+1
            c.execute("update admin_attempts set failures=?,locked_until=? where ip=?",(failures,now+600 if failures>=5 else 0,ip))


def _ip(h):
    client_ip = getattr(h,"client_ip",None)
    return client_ip() if client_ip else getattr(h,"client_address",("local",))[0]


def _session_required(h, body):
    token,sess=session_from_request(h)
    if not sess:
        _send(h,401,{"error":"Admin session expired. Sign in again."})
        return None,None
    if h.headers.get("X-AC-CSRF","") != sess["csrf"]:
        _send(h,403,{"error":"CSRF validation failed. Refresh the admin page."})
        return None,None
    return token,sess


def _fernet(password, salt):
    try:
        from cryptography.fernet import Fernet
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
        from cryptography.hazmat.primitives import hashes
    except ImportError as e:
        raise ValueError("Encrypted backups require cryptography. Run: py -m pip install cryptography") from e
    kdf=PBKDF2HMAC(algorithm=hashes.SHA256(),length=32,salt=salt,iterations=600000)
    key=base64.urlsafe_b64encode(kdf.derive(password.encode("utf-8")))
    return Fernet(key)


def _encrypt_bytes(data, password):
    if len(password)<12: raise ValueError("Backup password must be at least 12 characters")
    salt=secrets.token_bytes(16)
    return b"ACENC1"+salt+_fernet(password,salt).encrypt(data)


def _decrypt_bytes(data, password):
    if not data.startswith(b"ACENC1") or len(data)<22: raise ValueError("This is not a valid encrypted ANAMAY backup")
    salt=data[6:22]
    try: return _fernet(password,salt).decrypt(data[22:])
    except Exception as e: raise ValueError("Backup password is incorrect or the backup is damaged") from e


def _create_backup(app, kind="Full", password="", shop_file=None):
    import re
    kind = re.sub(r"[^A-Za-z0-9_-]+", "-", str(kind))[:30].strip("-_") or "Full"
    BACKUP_DIR.mkdir(exist_ok=True)
    ts=ist_now().strftime("%Y%m%d-%H%M%S")
    filename=f"ANAMAY-COMMERCE-{kind}-Backup-{ts}.acbackup"
    target=BACKUP_DIR/filename
    members={}
    tempdir=Path(tempfile.mkdtemp(prefix="ac-backup-"))
    try:
        zip_path=tempdir/"snapshot.zip"
        if shop_file is not None:
            if not safe_shop_path(shop_file, app): raise ValueError("Invalid shop backup target")
            sources=[shop_file]
        else:
            sources=list(shop_files(app))
            if CONTROL_DB.exists(): sources.append("super_admin.db")
        with zipfile.ZipFile(zip_path,"w",zipfile.ZIP_DEFLATED,compresslevel=6) as z:
            for rel in sources:
                src=APP_DIR/rel
                if not src.exists(): continue
                snap=tempdir/(hashlib.sha256(rel.encode()).hexdigest()+".snapshot")
                srcdb=sqlite3.connect(str(src));dst=sqlite3.connect(str(snap))
                try: srcdb.backup(dst)
                finally: dst.close();srcdb.close()
                data=snap.read_bytes();members[rel]={"sha256":hashlib.sha256(data).hexdigest(),"size":len(data)}
                z.writestr("databases/"+rel.replace("\\","/"),data)
            manifest={"product":"ANAMAY COMMERCE","kind":kind,"created_at":stamp(),"databases":members}
            z.writestr("manifest.json",json.dumps(manifest,indent=2))
        encrypted=_encrypt_bytes(zip_path.read_bytes(),password)
        target.write_bytes(encrypted)
        ok, verify_message = _verify_backup(target, password)
        if not ok:
            target.unlink(missing_ok=True)
            raise ValueError("Backup verification failed: "+verify_message)
        digest=hashlib.sha256(encrypted).hexdigest();size=len(encrypted)
        with control_db() as c:
            c.execute("insert into backup_registry(filename,path,created_at,size_bytes,sha256,kind,verified) values(?,?,?,?,?,?,1)",
                      (filename,str(target),stamp(),size,digest,kind))
            rid=c.execute("select last_insert_rowid()").fetchone()[0]
        return {"id":rid,"filename":filename,"size_bytes":size,"sha256":digest,"verified":True,"encrypted":True}
    finally:
        shutil.rmtree(tempdir,ignore_errors=True)


def _verify_backup(path, password):
    try:
        encrypted=Path(path).read_bytes()
        zipdata=_decrypt_bytes(encrypted,password)
        with zipfile.ZipFile(io.BytesIO(zipdata),"r") as z:
            manifest=json.loads(z.read("manifest.json"))
            for rel,meta in manifest.get("databases",{}).items():
                if not (rel=="billing.db" or rel=="super_admin.db" or (rel.startswith("shops/") and rel.endswith(".db") and ".." not in Path(rel).parts)):
                    return False,"Unsafe database path in manifest"
                data=z.read("databases/"+rel)
                if hashlib.sha256(data).hexdigest()!=meta["sha256"]: return False,"Checksum mismatch: "+rel
                fd,tmp=tempfile.mkstemp(suffix=".db");os.close(fd)
                try:
                    Path(tmp).write_bytes(data);db=sqlite3.connect(tmp)
                    ok=db.execute("pragma quick_check").fetchone()[0]=="ok";db.close()
                    if not ok:return False,"SQLite integrity check failed: "+rel
                finally:
                    try:os.remove(tmp)
                    except OSError:pass
        return True,"All database checksums and SQLite integrity checks passed."
    except Exception as e:return False,str(e)


def _restore_backup(app, backup_id, password):
    with control_db() as c:
        row=c.execute("select * from backup_registry where id=?",(int(backup_id),)).fetchone()
    if not row: raise ValueError("Backup not found")
    path=Path(row["path"])
    if not path.exists(): raise ValueError("Backup file is missing")
    ok,msg=_verify_backup(path,password)
    if not ok: raise ValueError("Backup verification failed: "+msg)
    # Make an encrypted rollback point with the same user-supplied backup password.
    safety=_create_backup(app,"Pre-Restore-Safety",password)
    tempdir=Path(tempfile.mkdtemp(prefix="ac-restore-"))
    try:
        zipdata=_decrypt_bytes(path.read_bytes(),password)
        with zipfile.ZipFile(io.BytesIO(zipdata),"r") as z:
            manifest=json.loads(z.read("manifest.json"))
            staged=[]
            for rel in manifest["databases"]:
                data=z.read("databases/"+rel)
                dest=APP_DIR/rel
                dest.parent.mkdir(parents=True,exist_ok=True)
                tmp=tempdir/(hashlib.sha256(rel.encode()).hexdigest()+".db")
                tmp.write_bytes(data)
                staged.append((tmp,dest))
            for tmp,dest in staged:
                os.replace(tmp,dest)
    finally: shutil.rmtree(tempdir,ignore_errors=True)
    return {"restored":True,"safety_backup":safety["filename"]}

def admin_request(h, body=None, app=None):
    path=h.path.split("?",1)[0]
    # The admin console is local-only, except on Railway where it is served on the public domain.
    try:
        import ipaddress
        loopback=ipaddress.ip_address(h.client_address[0]).is_loopback
        on_railway=bool(getattr(app,"PUBLIC_DOMAIN",""))
        if not h.local() or not (loopback or on_railway):
            return _send(h,404,{"error":"Not found"})
        remote=_ip(h)
    except Exception:
        return _send(h,404,{"error":"Not found"})
    # First-run setup is never open to the internet, or any visitor could claim Super Admin.
    if path=="/admin/setup" and not loopback:
        return _send(h,403,{"error":"Set the ADMIN_PASSWORD variable (12+ characters) in Railway, redeploy, then sign in as admin."})
    if path in ("/admin","/admin/") and h.command=="GET":
        return _send(h,200,_admin_page())
    if path=="/admin/state" and h.command=="GET":
        _,sess=session_from_request(h)
        with control_db() as c: exists=bool(c.execute("select 1 from admin_users where active=1 limit 1").fetchone())
        return _send(h,200,{"setup_required":not exists,"authenticated":bool(sess),"username":sess["username"] if sess else "","csrf":sess["csrf"] if sess else ""})
    if body is None: body={}
    if not isinstance(body,dict): return _send(h,400,{"error":"Invalid request body"})
    ip=remote
    if path in ("/admin/setup","/admin/login") and h.command=="POST":
        if not _attempt_allowed(ip): return _send(h,429,{"error":"Too many attempts. Try again in 10 minutes."})
        username=str(body.get("username","")).strip()[:60]
        password=str(body.get("password", ""))
        with control_db() as c: exists=bool(c.execute("select 1 from admin_users limit 1").fetchone())
        if path=="/admin/setup":
            if exists:return _send(h,409,{"error":"Super Admin is already configured. Please sign in."})
            if len(username)<3 or len(password)<14:return _send(h,400,{"error":"Username must be 3+ characters and password must be at least 14 characters."})
            salt=secrets.token_hex(16)
            with control_db() as c:c.execute("insert into admin_users(username,salt,password_hash,created_at) values(?,?,?,?)",(username,salt,hash_password(password,salt),stamp()))
            audit(username,"Initial Super Admin account created",detail="First-run setup",ip=remote)
        else:
            if not exists:return _send(h,409,{"error":"First configure the Super Admin account."})
            with control_db() as c:
                row=c.execute("select * from admin_users where username=? and active=1",(username,)).fetchone()
                ok=bool(row and hmac.compare_digest(hash_password(password,row["salt"]),row["password_hash"]))
                if ok:c.execute("update admin_users set last_login=? where username=?",(stamp(),username));c.execute("delete from admin_attempts where ip=?",(ip,))
            if not ok:
                _record_failed(ip);return _send(h,401,{"error":"Invalid username or password."})
        token=secrets.token_urlsafe(32);csrf=secrets.token_urlsafe(32)
        SESSIONS[token]={"username":username,"csrf":csrf,"expires":time.time()+1800}
        if app is not None: app.MULTI_SHOP_ENABLED=True
        audit(username,"Super Admin login",ip=remote)
        return _send(h,200,{"ok":True,"username":username,"csrf":csrf},cookie=token)
    if path=="/admin/data" and h.command=="GET":
        token,sess=session_from_request(h)
        if not sess:return _send(h,401,{"error":"Sign in required"})
        return _send(h,200,admin_data(app))
    if path=="/admin/backup/download" and h.command=="GET":
        token,sess=session_from_request(h)
        if not sess:return _send(h,401,{"error":"Sign in required"})
        from urllib.parse import urlsplit, parse_qs
        try: backup_id=int(parse_qs(urlsplit(h.path).query).get("id",["0"])[0])
        except (TypeError,ValueError): return _send(h,400,{"error":"Invalid backup id"})
        with control_db() as c:
            row=c.execute("select * from backup_registry where id=? and verified=1",(backup_id,)).fetchone()
        if not row:return _send(h,404,{"error":"Verified backup not found"})
        backup_path=Path(row["path"]).resolve()
        try: backup_path.relative_to(BACKUP_DIR.resolve())
        except ValueError:return _send(h,403,{"error":"Backup path is not allowed"})
        if not backup_path.is_file():return _send(h,404,{"error":"Backup file is missing"})
        payload=backup_path.read_bytes()
        audit(sess["username"],"Encrypted backup downloaded",detail=row["filename"],ip=remote)
        h.send_response(200)
        h.send_header("Content-Type","application/octet-stream")
        h.send_header("Content-Disposition", "attachment; filename=\""+Path(row["filename"]).name+"\"")
        h.send_header("Content-Length",str(len(payload)))
        h.send_header("Cache-Control","no-store")
        h.send_header("X-Content-Type-Options","nosniff")
        h.end_headers()
        h.wfile.write(payload)
        return
    token,sess=_session_required(h,body)
    if not sess:return
    admin=sess["username"]
    try:
        if path=="/admin/logout":
            SESSIONS.pop(token,None);audit(admin,"Logout",ip=remote);return _send(h,200,{"ok":True},clear_cookie=True)
        if path=="/admin/shop-action":
            file=body.get("shop_file");status=str(body.get("status",""))
            if not safe_shop_path(file,app) or status not in ("Active","Inactive","Suspended"):raise ValueError("Invalid shop or status")
            with control_db() as c:c.execute("update shop_registry set status=?,notes=?,updated_at=? where shop_file=?",(status,str(body.get("notes",""))[:1000],stamp(),file))
            if status != "Active":
                for tok, shop_path in list(app.WHERE.items()):
                    if shop_path == file:
                        app.SESS.pop(tok, None); app.WHERE.pop(tok, None); app.APP_CSRF.pop(tok, None); app.SESSION_EXPIRY.pop(tok, None)
            audit(admin,"Shop status / note changed",read_shop_meta(file)["shop_id"],f"Status {status}",ip=remote)
            return _send(h,200,{"ok":True})
        if path=="/admin/subscription":
            file=body.get("shop_file");plan=str(body.get("plan","Free"));period=str(body.get("period","Monthly"));status=str(body.get("status","Trial"));expiry=str(body.get("expires_at", ""))
            if not safe_shop_path(file,app) or plan not in ("Free","Starter","Growth","Pro","Enterprise") or period not in ("Monthly","Yearly") or status not in ("Trial","Active","Past Due","Cancelled","Expired"):raise ValueError("Invalid subscription details")
            if expiry and (len(expiry)!=10 or expiry[4]!="-" or expiry[7]!="-"):raise ValueError("Expiry date must be YYYY-MM-DD")
            with control_db() as c:c.execute("update shop_registry set plan=?,period=?,subscription_status=?,expires_at=?,updated_at=? where shop_file=?",(plan,period,status,expiry,stamp(),file))
            audit(admin,"Subscription updated",read_shop_meta(file)["shop_id"],f"{plan} {period} {status} until {expiry}",ip=remote)
            return _send(h,200,{"ok":True})
        if path=="/admin/user-action":
            file=body.get("shop_file");uid=str(body.get("uid",""));action=str(body.get("action",""))
            if not safe_shop_path(file,app):raise ValueError("Invalid shop")
            c=_open_shop(file)
            try:
                if action in ("disable","enable"):
                    c.execute("update users set active=? where uid=?",(0 if action=="disable" else 1,uid))
                    if not c.total_changes:raise ValueError("User not found")
                    if action=="disable":
                        for t,u in list(app.SESS.items()):
                            if u==uid:
                                app.SESS.pop(t,None); app.WHERE.pop(t,None); app.APP_CSRF.pop(t,None); app.SESSION_EXPIRY.pop(t,None)
                    c.commit();result={"ok":True}
                elif action=="reset":
                    pw=secrets.token_urlsafe(12)
                    with c:c.execute("update users set active=1 where uid=?",(uid,));app.set_password(c,uid,pw)
                    result={"ok":True,"temporary_password":pw}
                else:raise ValueError("Unknown account action")
            finally:c.close()
            audit(admin,"User account action",read_shop_meta(file)["shop_id"],f"{uid}: {action}",ip=remote)
            return _send(h,200,result)
        if path=="/admin/service-action":
            file=body.get("shop_file");rid=int(body.get("record_id") or 0);status=str(body.get("status",""));note=str(body.get("note",""))[:1000]
            if not safe_shop_path(file,app) or status not in ("In Progress","Contacted","Closed","Open","Waiting"):raise ValueError("Invalid service request update")
            c=_open_shop(file)
            try:
                row=c.execute("select * from os_records where id=? and kind='service_request'",(rid,)).fetchone()
                if not row:raise ValueError("Service request not found")
                payload=json.loads(row["payload"] or "{}")
                if note:payload["admin_note"]=note
                payload["last_updated_by"]=admin;payload["last_updated_at"]=stamp()
                c.execute("update os_records set status=?,payload=?,updated_at=current_timestamp where id=?",(status,json.dumps(payload,ensure_ascii=False),rid));c.commit()
            finally:c.close()
            audit(admin,"Service request updated",read_shop_meta(file)["shop_id"],f"Record {rid}: {status}",ip=remote)
            return _send(h,200,{"ok":True})
        if path=="/admin/ticket-action":
            action=str(body.get("action",""))
            with control_db() as c:
                if action=="create":
                    file=body.get("shop_file")
                    if not safe_shop_path(file,app):raise ValueError("Invalid shop")
                    meta=read_shop_meta(file)
                    subject=str(body.get("subject","")).strip();message=str(body.get("message",""))[:2000];priority=str(body.get("priority","Normal"))
                    if not subject:raise ValueError("Ticket subject is required")
                    if priority not in ("Low","Normal","High","Urgent"):raise ValueError("Invalid priority")
                    c.execute("insert into support_tickets(shop_file,shop_id,subject,message,priority,status,assigned_to,created_at,updated_at) values(?,?,?,?,?,'Open',?,?,?)",(file,meta["shop_id"],subject,message,priority,admin,stamp(),stamp()))
                    tid=c.execute("select last_insert_rowid()").fetchone()[0]
                    c.execute("insert into ticket_events(ticket_id,admin_id,action,status,note,created_at) values(?,?,?,?,?,?)",(tid,admin,"Ticket created","Open",subject,stamp()))
                    affected_shop=meta["shop_id"]
                elif action=="update":
                    tid=int(body.get("id") or 0);status=str(body.get("status",""))
                    if status not in ("Open","In Progress","Waiting","Resolved","Closed"):raise ValueError("Invalid status")
                    old=c.execute("select shop_id from support_tickets where id=?",(tid,)).fetchone()
                    if not old:raise ValueError("Support ticket not found")
                    affected_shop=old["shop_id"]
                    reply=str(body.get("reply",""))[:2000];notes=str(body.get("internal_notes",""))[:2000]
                    c.execute("update support_tickets set status=?,reply=?,internal_notes=?,updated_at=? where id=?",(status,reply,notes,stamp(),tid))
                    c.execute("insert into ticket_events(ticket_id,admin_id,action,status,note,created_at) values(?,?,?,?,?,?)",(tid,admin,"Ticket updated",status,("Reply: "+reply+" | "+"Internal: "+notes).strip(" |"),stamp()))
                else:raise ValueError("Unknown ticket action")
            audit(admin,"Support ticket updated" if action=="update" else "Support ticket created",affected_shop, f"Ticket {tid}",ip=remote)
            return _send(h,200,{"ok":True,"ticket_id":tid})
        if path=="/admin/license":
            file=body.get("shop_file");plan=str(body.get("plan","Free"));expiry=str(body.get("expires_at",""))
            if not safe_shop_path(file,app) or plan not in ("Free","Starter","Growth","Pro","Enterprise"):raise ValueError("Invalid license assignment")
            meta=read_shop_meta(file);key="AC-"+"-".join(secrets.token_hex(3).upper() for _ in range(4));digest=hashlib.sha256(key.encode()).hexdigest();mask=key[:7]+"••••••••"+key[-4:]
            with control_db() as c:c.execute("insert into licenses(shop_file,shop_id,key_hash,key_mask,plan,expires_at,status,created_at) values(?,?,?,?,?,?,?,?)",(file,meta["shop_id"],digest,mask,plan,expiry,"Active",stamp()))
            audit(admin,"License generated",meta["shop_id"],f"{plan}, expiry {expiry}",ip=remote)
            return _send(h,200,{"ok":True,"license_key":key})
        if path=="/admin/license/validate":
            key=str(body.get("license_key",""));shop_id=str(body.get("shop_id",""))
            digest=hashlib.sha256(key.encode()).hexdigest()
            with control_db() as c:
                lic=c.execute("select * from licenses where key_hash=? and shop_id=? and status='Active' order by id desc limit 1",(digest,shop_id)).fetchone()
                sub=c.execute("select status,expires_at from shop_registry where shop_id=?",(shop_id,)).fetchone()
            valid=bool(lic)
            if lic and lic["expires_at"] and lic["expires_at"]<ist_now().date().isoformat():valid=False
            return _send(h,200,{"valid":valid,"plan":lic["plan"] if valid else None,"reason":"Valid" if valid else "Invalid, expired or inactive license"})
        if path=="/admin/backup":
            kind=str(body.get("kind","Full"))[:30]
            shop_file=body.get("shop_file") if kind=="Shop" else None
            result=_create_backup(app,kind,str(body.get("password","")),shop_file=shop_file)
            affected=read_shop_meta(shop_file)["shop_id"] if shop_file else ""
            audit(admin,"Encrypted shop backup created" if shop_file else "Encrypted full system backup created",affected,detail=result["filename"],ip=remote)
            return _send(h,200,result)
        if path=="/admin/restore":
            if body.get("confirm")!="RESTORE":raise ValueError("Explicit RESTORE confirmation is required")
            result=_restore_backup(app,body.get("id"),str(body.get("password","")));audit(admin,"Encrypted system restore completed",detail=json.dumps(result),ip=remote);return _send(h,200,result)
        if path=="/admin/revoke-sessions":
            for t in list(SESSIONS):
                if t!=token:SESSIONS.pop(t,None)
            audit(admin,"Other Super Admin sessions revoked",ip=remote)
            return _send(h,200,{"ok":True})
        if path=="/admin/password":
            old=str(body.get("old_password",""));new=str(body.get("new_password",""))
            if len(new)<14:raise ValueError("New password must be at least 14 characters")
            with control_db() as c:
                row=c.execute("select * from admin_users where username=?",(admin,)).fetchone()
                if not row or not hmac.compare_digest(hash_password(old,row["salt"]),row["password_hash"]):raise ValueError("Current password is incorrect")
                salt=secrets.token_hex(16);c.execute("update admin_users set salt=?,password_hash=? where username=?",(salt,hash_password(new,salt),admin))
            audit(admin,"Super Admin password changed",ip=remote)
            for t in list(SESSIONS):SESSIONS.pop(t,None)
            return _send(h,200,{"ok":True},clear_cookie=True)
        if path=="/admin/settings":
            key=str(body.get("key",""));value=str(body.get("value",""))
            if key not in ("registration_enabled","maintenance_mode","support_email"):raise ValueError("Unknown setting")
            if key in ("registration_enabled","maintenance_mode") and value not in ("0","1"):raise ValueError("Invalid toggle value")
            with control_db() as c:c.execute("insert or replace into admin_settings(key,value) values(?,?)",(key,value[:200]))
            audit(admin,"System setting changed",detail=f"{key}={value}",ip=remote);return _send(h,200,{"ok":True})
        return _send(h,404,{"error":"Admin endpoint not found"})
    except ValueError as e:
        return _send(h,400,{"error":str(e)})
    except Exception as e:
        audit(admin,"Admin action failed",detail=path,result="Error",ip=remote)
        return _send(h,500,{"error":"Operation failed. Check application logs and try again."})
