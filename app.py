"""
MoneyFlow Ledger  -  Money-transfer business manager
-----------------------------------------------------
Roles
  * Admin    : sees everything, manages clients / employees, voids wrong entries
  * Employee : records payments made to clients, confirms cash received from admin

Money flow (all amounts in INR)
  CREDIT : amount that must be paid to a client            -> client "Due"
  A2C    : Admin pays client directly                      -> reduces client pending
  A2E    : Admin gives cash to an employee                 -> employee "cash in hand" increases
  E2C    : Employee pays client                            -> reduces client pending AND employee cash
  E2R    : Employee returns cash to admin                  -> reduces employee cash

Storage
  * Default  : local SQLite file (fine for testing; Streamlit Cloud wipes it on reboot!)
  * Live use : set DATABASE_URL in Streamlit secrets (free Supabase / Neon Postgres)
"""

import hashlib
import hmac
import secrets as pysecrets
from datetime import date, datetime, timedelta, timezone
from io import BytesIO

import pandas as pd
import streamlit as st
from sqlalchemy import (
    Boolean, Column, Date, DateTime, Float, Integer, MetaData, String, Table,
    Text, create_engine, func, insert, select, update,
)

# ----------------------------------------------------------------------------
# Page setup
# ----------------------------------------------------------------------------
st.set_page_config(
    page_title="MoneyFlow Ledger",
    page_icon="💸",
    layout="wide",
    initial_sidebar_state="expanded",
)

APP_NAME = "MoneyFlow Ledger"
DEFAULT_ADMIN_PASSWORD = "admin@123"

TYPES = {
    "CREDIT": "Client Credit - amount payable to client",
    "A2C": "Admin → Client (I paid client directly)",
    "A2E": "Admin → Employee (I gave cash to employee)",
    "E2C": "Employee → Client (employee paid client)",
    "E2R": "Employee → Admin (employee returned cash)",
}
SHORT = {
    "CREDIT": "Client Credit",
    "A2C": "Admin → Client",
    "A2E": "Admin → Employee",
    "E2C": "Employee → Client",
    "E2R": "Employee → Admin",
}

try:
    from zoneinfo import ZoneInfo
    IST = ZoneInfo("Asia/Kolkata")
except Exception:  # pragma: no cover
    IST = timezone(timedelta(hours=5, minutes=30))


def now_ist() -> datetime:
    return datetime.now(IST).replace(tzinfo=None)


def today_ist() -> date:
    return now_ist().date()


# ----------------------------------------------------------------------------
# Styling
# ----------------------------------------------------------------------------
CSS = """
<style>
.block-container {padding-top: 1.6rem; padding-bottom: 3rem; max-width: 1400px;}
#MainMenu {visibility: hidden;} footer {visibility: hidden;}
.hero {
    background: linear-gradient(120deg, #0f766e 0%, #1d4ed8 100%);
    color: #fff; padding: 22px 28px; border-radius: 18px; margin-bottom: 22px;
    box-shadow: 0 8px 24px rgba(29,78,216,.25);
}
.hero h1 {margin: 0; font-size: 1.7rem; color: #fff; padding: 0;}
.hero p {margin: 4px 0 0 0; opacity: .88; font-size: .95rem;}
.card {
    border: 1px solid rgba(128,128,128,.28); border-radius: 16px;
    padding: 16px 18px; background: rgba(128,128,128,.07); height: 100%;
}
.card .lbl {font-size: .78rem; text-transform: uppercase; letter-spacing: .06em; opacity: .7;}
.card .val {font-size: 1.65rem; font-weight: 700; margin-top: 4px;}
.card .sub {font-size: .8rem; opacity: .65; margin-top: 2px;}
.card.good {border-left: 6px solid #16a34a;}
.card.warn {border-left: 6px solid #f59e0b;}
.card.bad  {border-left: 6px solid #dc2626;}
.card.info {border-left: 6px solid #2563eb;}
.card.neutral {border-left: 6px solid #64748b;}
.section {font-size: 1.1rem; font-weight: 700; margin: 26px 0 8px 0;}
.login-wrap {max-width: 440px; margin: 6vh auto 0 auto;}
.badge {display:inline-block; padding:2px 10px; border-radius:20px; font-size:.75rem;
        background: rgba(37,99,235,.15); color:#2563eb; font-weight:600;}
</style>
"""
st.markdown(CSS, unsafe_allow_html=True)


def card(label: str, value: str, sub: str = "", tone: str = "neutral"):
    st.markdown(
        f'<div class="card {tone}"><div class="lbl">{label}</div>'
        f'<div class="val">{value}</div><div class="sub">{sub}</div></div>',
        unsafe_allow_html=True,
    )


def hero(title: str, subtitle: str = ""):
    st.markdown(f'<div class="hero"><h1>{title}</h1><p>{subtitle}</p></div>', unsafe_allow_html=True)


def section(title: str):
    st.markdown(f'<div class="section">{title}</div>', unsafe_allow_html=True)


def inr(x) -> str:
    """Format a number the Indian way: ₹1,23,456.00"""
    try:
        x = float(x or 0)
    except Exception:
        x = 0.0
    neg = x < 0
    whole, dec = f"{abs(x):.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts + [tail])
    return f"{'-' if neg else ''}₹{whole}.{dec}"


# ----------------------------------------------------------------------------
# Database
# ----------------------------------------------------------------------------
meta = MetaData()

users = Table(
    "users", meta,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("username", String(60), unique=True, nullable=False),
    Column("full_name", String(120), nullable=False),
    Column("role", String(20), nullable=False),  # admin | employee
    Column("password", String(300), nullable=False),
    Column("active", Boolean, nullable=False, default=True),
    Column("created_at", DateTime),
)

clients = Table(
    "clients", meta,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("name", String(150), unique=True, nullable=False),
    Column("phone", String(40)),
    Column("note", Text),
    Column("active", Boolean, nullable=False, default=True),
    Column("created_at", DateTime),
)

txns = Table(
    "transactions", meta,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("txn_date", Date, nullable=False),
    Column("ttype", String(10), nullable=False),
    Column("employee_id", Integer, nullable=False, default=0),
    Column("client_id", Integer, nullable=False, default=0),
    Column("amount", Float, nullable=False),
    Column("commission", Float, nullable=False, default=0.0),
    Column("reference", String(160)),
    Column("note", Text),
    Column("created_by", Integer, nullable=False),
    Column("created_at", DateTime),
    Column("confirmed", Boolean, nullable=False, default=True),
    Column("voided", Boolean, nullable=False, default=False),
    Column("void_reason", Text),
    Column("voided_by", Integer),
    Column("voided_at", DateTime),
)


def get_secret(key, default=None):
    try:
        return st.secrets[key]
    except Exception:
        return default


def using_external_db() -> bool:
    return bool(get_secret("DATABASE_URL"))


def hash_pw(pw: str, salt: str = None) -> str:
    salt = salt or pysecrets.token_hex(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode("utf-8"), bytes.fromhex(salt), 200_000).hex()
    return f"{salt}${h}"


def check_pw(pw: str, stored: str) -> bool:
    try:
        salt, _ = stored.split("$", 1)
        return hmac.compare_digest(hash_pw(pw, salt), stored)
    except Exception:
        return False


@st.cache_resource(show_spinner=False)
def get_engine():
    url = get_secret("DATABASE_URL")
    if url:
        url = str(url).strip()
        if url.startswith("postgres://"):
            url = "postgresql+psycopg2://" + url[len("postgres://"):]
        elif url.startswith("postgresql://"):
            url = "postgresql+psycopg2://" + url[len("postgresql://"):]
        engine = create_engine(url, pool_pre_ping=True, pool_recycle=300)
    else:
        engine = create_engine("sqlite:///money_ledger.db", connect_args={"check_same_thread": False})
    meta.create_all(engine)

    # first-run: create the admin account
    with engine.begin() as conn:
        has_admin = conn.execute(select(func.count()).select_from(users).where(users.c.role == "admin")).scalar()
        if not has_admin:
            conn.execute(insert(users).values(
                username=str(get_secret("ADMIN_USERNAME", "admin")).strip().lower(),
                full_name=str(get_secret("ADMIN_NAME", "Admin")),
                role="admin",
                password=hash_pw(str(get_secret("ADMIN_PASSWORD", DEFAULT_ADMIN_PASSWORD))),
                active=True,
                created_at=now_ist(),
            ))
    return engine


def fetch(stmt, cols) -> pd.DataFrame:
    with get_engine().connect() as conn:
        rows = conn.execute(stmt).mappings().all()
    return pd.DataFrame([dict(r) for r in rows], columns=cols)


def load_users() -> pd.DataFrame:
    cols = [c.name for c in users.columns]
    df = fetch(select(users).order_by(users.c.full_name), cols)
    if not df.empty:
        df["active"] = df["active"].fillna(True).astype(bool)
    return df


def load_clients() -> pd.DataFrame:
    cols = [c.name for c in clients.columns]
    df = fetch(select(clients).order_by(clients.c.name), cols)
    if not df.empty:
        df["active"] = df["active"].fillna(True).astype(bool)
    return df


def load_txns() -> pd.DataFrame:
    cols = [c.name for c in txns.columns]
    t = fetch(select(txns).order_by(txns.c.txn_date.desc(), txns.c.id.desc()), cols)
    extra = ["type", "employee", "client", "entered_by", "status"]
    if t.empty:
        return pd.DataFrame(columns=cols + extra)
    u = load_users()
    c = load_clients()
    umap = dict(zip(u["id"], u["full_name"]))
    cmap = dict(zip(c["id"], c["name"]))
    t["txn_date"] = pd.to_datetime(t["txn_date"]).dt.date
    t["amount"] = t["amount"].astype(float)
    t["commission"] = t["commission"].fillna(0).astype(float)
    t["voided"] = t["voided"].fillna(False).astype(bool)
    t["confirmed"] = t["confirmed"].fillna(True).astype(bool)
    t["employee_id"] = t["employee_id"].fillna(0).astype(int)
    t["client_id"] = t["client_id"].fillna(0).astype(int)
    t["type"] = t["ttype"].map(SHORT)
    t["employee"] = t["employee_id"].map(umap).fillna("")
    t["client"] = t["client_id"].map(cmap).fillna("")
    t["entered_by"] = t["created_by"].map(umap).fillna("")
    t["reference"] = t["reference"].fillna("")
    t["note"] = t["note"].fillna("")

    def status(r):
        if r["voided"]:
            return "❌ Voided"
        if r["ttype"] == "A2E" and not r["confirmed"]:
            return "⏳ Awaiting employee confirmation"
        return "✅ OK"

    t["status"] = t.apply(status, axis=1)
    return t


def add_txn(ttype, txn_date, amount, employee_id=0, client_id=0, commission=0.0,
            reference="", note="", created_by=0, confirmed=True):
    with get_engine().begin() as conn:
        conn.execute(insert(txns).values(
            txn_date=txn_date, ttype=ttype, employee_id=int(employee_id), client_id=int(client_id),
            amount=round(float(amount), 2), commission=round(float(commission or 0), 2),
            reference=(reference or "").strip(), note=(note or "").strip(),
            created_by=int(created_by), created_at=now_ist(), confirmed=bool(confirmed),
            voided=False,
        ))


# ----------------------------------------------------------------------------
# Business calculations
# ----------------------------------------------------------------------------
def _sum_by(a: pd.DataFrame, ttype: str, key: str) -> pd.Series:
    if a.empty:
        return pd.Series(dtype=float)
    return a[a["ttype"] == ttype].groupby(key)["amount"].sum()


def employee_balances(t: pd.DataFrame, u: pd.DataFrame) -> pd.DataFrame:
    emp = u[u["role"] == "employee"][["id", "full_name", "username", "active"]].copy().set_index("id")
    a = t[~t["voided"]] if not t.empty else t
    emp["given"] = _sum_by(a, "A2E", "employee_id").reindex(emp.index).fillna(0.0)
    emp["paid_clients"] = _sum_by(a, "E2C", "employee_id").reindex(emp.index).fillna(0.0)
    emp["returned"] = _sum_by(a, "E2R", "employee_id").reindex(emp.index).fillna(0.0)
    emp["balance"] = emp["given"] - emp["paid_clients"] - emp["returned"]
    if a.empty:
        emp["unconfirmed"] = 0.0
    else:
        un = a[(a["ttype"] == "A2E") & (~a["confirmed"])].groupby("employee_id")["amount"].sum()
        emp["unconfirmed"] = un.reindex(emp.index).fillna(0.0)
    return emp.reset_index()


def client_balances(t: pd.DataFrame, c: pd.DataFrame) -> pd.DataFrame:
    cl = c[["id", "name", "phone", "active"]].copy().set_index("id")
    a = t[~t["voided"]] if not t.empty else t
    cl["due"] = _sum_by(a, "CREDIT", "client_id").reindex(cl.index).fillna(0.0)
    cl["paid_admin"] = _sum_by(a, "A2C", "client_id").reindex(cl.index).fillna(0.0)
    cl["paid_emp"] = _sum_by(a, "E2C", "client_id").reindex(cl.index).fillna(0.0)
    cl["paid"] = cl["paid_admin"] + cl["paid_emp"]
    cl["pending"] = cl["due"] - cl["paid"]
    return cl.reset_index()


def build_ledger(t: pd.DataFrame, kind: str, key_id: int) -> pd.DataFrame:
    a = t[~t["voided"]] if not t.empty else t
    if a.empty:
        return pd.DataFrame()
    if kind == "client":
        d = a[(a["client_id"] == key_id) & a["ttype"].isin(["CREDIT", "A2C", "E2C"])].copy()
        d = d.sort_values(["txn_date", "id"])
        d["Via"] = d.apply(lambda r: "—" if r["ttype"] == "CREDIT" else (r["employee"] if r["ttype"] == "E2C" else "Admin"), axis=1)
        d["Due (Credit)"] = d["amount"].where(d["ttype"] == "CREDIT", 0.0)
        d["Paid"] = d["amount"].where(d["ttype"] != "CREDIT", 0.0)
        d["Pending"] = (d["Due (Credit)"] - d["Paid"]).cumsum()
        out = d[["id", "txn_date", "type", "Via", "reference", "note", "Due (Credit)", "Paid", "Pending"]]
    else:
        d = a[(a["employee_id"] == key_id) & a["ttype"].isin(["A2E", "E2C", "E2R"])].copy()
        d = d.sort_values(["txn_date", "id"])
        d["Received"] = d["amount"].where(d["ttype"] == "A2E", 0.0)
        d["Paid / Returned"] = d["amount"].where(d["ttype"] != "A2E", 0.0)
        d["Cash in Hand"] = (d["Received"] - d["Paid / Returned"]).cumsum()
        out = d[["id", "txn_date", "type", "client", "reference", "note", "Received", "Paid / Returned", "Cash in Hand"]]
        out = out.rename(columns={"client": "Client"})
    return out.rename(columns={"id": "ID", "txn_date": "Date", "type": "Type", "reference": "Reference", "note": "Note"})


# ----------------------------------------------------------------------------
# UI helpers
# ----------------------------------------------------------------------------
def flash(msg: str, kind: str = "success"):
    st.session_state["_flash"] = (kind, msg)


def show_flash():
    f = st.session_state.pop("_flash", None)
    if f:
        getattr(st, f[0])(f[1])


def show_df(df: pd.DataFrame, money=(), height=None):
    cfg = {c: st.column_config.NumberColumn(c, format="₹ %.2f") for c in money if c in df.columns}
    kwargs = {"hide_index": True, "column_config": cfg}
    if height:  # newer Streamlit rejects height=None, so only pass it when set
        kwargs["height"] = height
    st.dataframe(df, **kwargs)


def txn_view(t: pd.DataFrame) -> pd.DataFrame:
    if t.empty:
        return pd.DataFrame(columns=["ID", "Date", "Type", "Employee", "Client", "Amount", "Commission",
                                     "Reference", "Note", "Status", "Entered by"])
    v = t[["id", "txn_date", "type", "employee", "client", "amount", "commission",
           "reference", "note", "status", "entered_by"]].copy()
    v.columns = ["ID", "Date", "Type", "Employee", "Client", "Amount", "Commission",
                 "Reference", "Note", "Status", "Entered by"]
    return v


def to_excel(sheets: dict) -> bytes:
    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        for name, df in sheets.items():
            df.to_excel(xw, sheet_name=name[:31], index=False)
    return buf.getvalue()


def date_range_input(label: str, key: str, default_days: int = 30):
    today = today_ist()
    r = st.date_input(label, value=(today - timedelta(days=default_days), today), key=key)
    if isinstance(r, (tuple, list)) and len(r) == 2:
        return r[0], r[1]
    return None


def change_password_box(user: dict):
    section("🔑 Change my password")
    with st.form("chg_pw", clear_on_submit=True):
        old = st.text_input("Current password", type="password")
        new = st.text_input("New password (min 6 characters)", type="password")
        new2 = st.text_input("Confirm new password", type="password")
        ok = st.form_submit_button("Update password", type="primary")
    if ok:
        u = load_users()
        row = u[u["id"] == user["id"]].iloc[0]
        if not check_pw(old, row["password"]):
            st.error("Current password is wrong.")
        elif len(new) < 6:
            st.error("New password must be at least 6 characters.")
        elif new != new2:
            st.error("New passwords do not match.")
        else:
            with get_engine().begin() as conn:
                conn.execute(update(users).where(users.c.id == user["id"]).values(password=hash_pw(new)))
            st.success("Password updated.")


# ----------------------------------------------------------------------------
# Login
# ----------------------------------------------------------------------------
def authenticate(username: str, password: str):
    u = load_users()
    if u.empty:
        return None
    m = u[(u["username"].str.lower() == username.strip().lower()) & (u["active"])]
    if m.empty:
        return None
    row = m.iloc[0]
    if check_pw(password, row["password"]):
        return {"id": int(row["id"]), "username": row["username"], "full_name": row["full_name"], "role": row["role"]}
    return None


def login_view():
    st.markdown('<div class="login-wrap">', unsafe_allow_html=True)
    hero("💸 " + APP_NAME, "Every rupee tracked · Admin · Employees · Clients")
    st.session_state.setdefault("fails", 0)
    locked_until = st.session_state.get("locked_until")
    locked = bool(locked_until and now_ist() < locked_until)

    with st.form("login_form"):
        username = st.text_input("User ID")
        password = st.text_input("Password", type="password")
        go = st.form_submit_button("Sign in", type="primary", disabled=locked)
    if locked:
        mins = int((locked_until - now_ist()).total_seconds() // 60) + 1
        st.error(f"Too many wrong attempts. Try again in about {mins} minute(s).")
    if go and not locked:
        user = authenticate(username, password)
        if user:
            st.session_state["user"] = user
            st.session_state["fails"] = 0
            st.rerun()
        else:
            st.session_state["fails"] += 1
            if st.session_state["fails"] >= 5:
                st.session_state["locked_until"] = now_ist() + timedelta(minutes=5)
                st.session_state["fails"] = 0
            st.error("Wrong User ID or password.")
    st.markdown("</div>", unsafe_allow_html=True)


# ----------------------------------------------------------------------------
# ADMIN pages
# ----------------------------------------------------------------------------
def admin_dashboard(user):
    hero("📊 Admin Dashboard", f"Welcome, {user['full_name']} · {now_ist():%A, %d %b %Y}")
    t, u, c = load_txns(), load_users(), load_clients()
    a = t[~t["voided"]] if not t.empty else t

    total_due = a[a["ttype"] == "CREDIT"]["amount"].sum() if not a.empty else 0.0
    paid_admin = a[a["ttype"] == "A2C"]["amount"].sum() if not a.empty else 0.0
    paid_emp = a[a["ttype"] == "E2C"]["amount"].sum() if not a.empty else 0.0
    total_paid = paid_admin + paid_emp
    pending = total_due - total_paid
    given_emp = a[a["ttype"] == "A2E"]["amount"].sum() if not a.empty else 0.0
    returned = a[a["ttype"] == "E2R"]["amount"].sum() if not a.empty else 0.0
    cash_with_emp = given_emp - paid_emp - returned
    commission = a[a["ttype"] == "CREDIT"]["commission"].sum() if not a.empty else 0.0

    c1, c2, c3, c4 = st.columns(4)
    with c1:
        card("Total Due to Clients", inr(total_due), "All client credits", "info")
    with c2:
        card("Total Paid", inr(total_paid), f"Direct {inr(paid_admin)} · Via employees {inr(paid_emp)}", "good")
    with c3:
        card("Pending to Pay", inr(pending), "Due − Paid", "bad" if pending > 0 else "good")
    with c4:
        card("Cash With Employees", inr(cash_with_emp), f"Given {inr(given_emp)} · Returned {inr(returned)}", "warn")

    today = today_ist()
    td = a[a["txn_date"] == today] if not a.empty else a
    st.write("")
    d1, d2, d3, d4 = st.columns(4)
    with d1:
        card("Today's Entries", str(len(td)), f"{today:%d %b %Y}", "neutral")
    with d2:
        card("Paid to Clients Today", inr(td[td["ttype"].isin(["A2C", "E2C"])]["amount"].sum() if not td.empty else 0), "Direct + employees", "neutral")
    with d3:
        card("Given to Employees Today", inr(td[td["ttype"] == "A2E"]["amount"].sum() if not td.empty else 0), "Cash handed out", "neutral")
    with d4:
        card("Commission Earned", inr(commission), "Sum of commissions on credits", "good")

    eb = employee_balances(t, u)
    cb = client_balances(t, c)

    # alerts
    alerts = []
    if not eb.empty:
        for _, r in eb[eb["unconfirmed"] > 0].iterrows():
            alerts.append(f"⏳ **{r['full_name']}** has not yet confirmed receiving {inr(r['unconfirmed'])}.")
        for _, r in eb[eb["balance"] < -0.005].iterrows():
            alerts.append(f"🚨 **{r['full_name']}** has paid {inr(-r['balance'])} more than received from you - please check.")
    if not cb.empty:
        for _, r in cb[cb["pending"] < -0.005].iterrows():
            alerts.append(f"⚠️ Client **{r['name']}** is overpaid by {inr(-r['pending'])}.")
    if alerts:
        section("🔔 Alerts")
        for m in alerts:
            st.warning(m)

    left, right = st.columns(2)
    with left:
        section("👷 Employee-wise cash")
        if eb.empty:
            st.info("No employees yet. Add them in the Employees page.")
        else:
            v = eb[["full_name", "given", "paid_clients", "returned", "balance"]].copy()
            v.columns = ["Employee", "Received from me", "Paid to clients", "Returned to me", "Cash in hand"]
            show_df(v, money=v.columns[1:])
    with right:
        section("🧾 Client-wise pending")
        if cb.empty:
            st.info("No clients yet. Add them in the Clients page.")
        else:
            v = cb[["name", "due", "paid_admin", "paid_emp", "pending"]].sort_values("pending", ascending=False)
            v.columns = ["Client", "Due", "Paid by me", "Paid by employees", "Pending"]
            show_df(v, money=v.columns[1:])

    ch1, ch2 = st.columns(2)
    with ch1:
        section("Top pending clients")
        if not cb.empty and (cb["pending"] > 0).any():
            top = cb[cb["pending"] > 0].sort_values("pending", ascending=False).head(10)
            st.bar_chart(top.set_index("name")["pending"])
        else:
            st.caption("Nothing pending 🎉")
    with ch2:
        section("Paid to clients - last 14 days")
        if not a.empty:
            since = today - timedelta(days=13)
            p = a[a["ttype"].isin(["A2C", "E2C"]) & (a["txn_date"] >= since)]
            if not p.empty:
                piv = p.pivot_table(index="txn_date", columns="type", values="amount", aggfunc="sum", fill_value=0)
                piv.index = [d.strftime("%d %b") for d in piv.index]
                st.bar_chart(piv)
            else:
                st.caption("No payments in the last 14 days.")
        else:
            st.caption("No data yet.")

    section("🕒 Recent activity")
    show_df(txn_view(t.head(15)), money=["Amount", "Commission"])


def admin_new_entry(user):
    hero("➕ New Entry", "Record any money movement")
    show_flash()
    u, c, t = load_users(), load_clients(), load_txns()
    emps = u[(u["role"] == "employee") & (u["active"])]
    cls = c[c["active"]] if not c.empty else c

    ttype = st.radio("What happened?", list(TYPES.keys()), format_func=lambda k: TYPES[k], horizontal=False)

    emp_id, cli_id = 0, 0
    need_emp = ttype in ("A2E", "E2C", "E2R")
    need_cli = ttype in ("CREDIT", "A2C", "E2C")
    col1, col2 = st.columns(2)
    if need_emp:
        if emps.empty:
            st.warning("Add an employee first (Employees page).")
            return
        with col1:
            emp_id = st.selectbox("Employee", emps["id"].tolist(),
                                  format_func=lambda i: emps[emps["id"] == i]["full_name"].iloc[0])
    if need_cli:
        if cls.empty:
            st.warning("Add a client first (Clients page).")
            return
        with col2:
            cli_id = st.selectbox("Client", cls["id"].tolist(),
                                  format_func=lambda i: cls[cls["id"] == i]["name"].iloc[0])

    # live info
    if need_emp:
        eb = employee_balances(t, u)
        bal = float(eb[eb["id"] == emp_id]["balance"].iloc[0]) if not eb.empty else 0.0
        st.info(f"💼 Cash currently with this employee: **{inr(bal)}**")
    if need_cli:
        cb = client_balances(t, c)
        pend = float(cb[cb["id"] == cli_id]["pending"].iloc[0]) if not cb.empty else 0.0
        st.info(f"🧾 Pending to be paid to this client: **{inr(pend)}**")

    with st.form("entry_form", clear_on_submit=True):
        f1, f2 = st.columns(2)
        with f1:
            d = st.date_input("Date", value=today_ist())
            amount = st.number_input("Amount (₹)", min_value=0.0, step=100.0, format="%.2f")
        with f2:
            commission = 0.0
            if ttype == "CREDIT":
                commission = st.number_input("My commission / charge (₹)", min_value=0.0, step=10.0, format="%.2f")
            ref = st.text_input("Reference / UTR / Receipt no. (optional)")
            received = True
            if ttype == "A2E":
                received = st.checkbox("Employee has already received it", value=False,
                                       help="Leave unchecked - the employee will confirm from his login.")
        note = st.text_area("Note (optional)", height=80)
        submit = st.form_submit_button("💾 Save entry", type="primary")

    if submit:
        if amount <= 0:
            st.error("Amount must be greater than zero.")
        else:
            add_txn(ttype, d, amount, emp_id, cli_id, commission, ref, note, user["id"], confirmed=received)
            flash(f"Saved: {SHORT[ttype]} · {inr(amount)}")
            st.rerun()


def admin_transactions(user):
    hero("📒 All Transactions", "Search, filter, export or void entries")
    show_flash()
    t = load_txns()
    if t.empty:
        st.info("No transactions yet.")
        return
    f1, f2, f3, f4 = st.columns([1.4, 1.2, 1.2, 1.2])
    with f1:
        rng = date_range_input("Date range", "tx_rng", 30)
    with f2:
        types = st.multiselect("Type", list(SHORT.keys()), format_func=lambda k: SHORT[k])
    with f3:
        emp = st.multiselect("Employee", sorted([e for e in t["employee"].unique() if e]))
    with f4:
        cli = st.multiselect("Client", sorted([e for e in t["client"].unique() if e]))
    g1, g2 = st.columns([3, 1])
    with g1:
        q = st.text_input("Search reference / note")
    with g2:
        show_void = st.checkbox("Show voided", value=False)
    if rng is None:
        st.info("Pick both start and end date.")
        return
    v = t[(t["txn_date"] >= rng[0]) & (t["txn_date"] <= rng[1])]
    if types:
        v = v[v["ttype"].isin(types)]
    if emp:
        v = v[v["employee"].isin(emp)]
    if cli:
        v = v[v["client"].isin(cli)]
    if q:
        v = v[v["reference"].str.contains(q, case=False, na=False) | v["note"].str.contains(q, case=False, na=False)]
    if not show_void:
        v = v[~v["voided"]]

    live = v[~v["voided"]]
    m1, m2, m3 = st.columns(3)
    with m1:
        card("Entries", str(len(v)), "In this view", "neutral")
    with m2:
        card("Credits (Due)", inr(live[live["ttype"] == "CREDIT"]["amount"].sum()), "", "info")
    with m3:
        card("Paid to clients", inr(live[live["ttype"].isin(["A2C", "E2C"])]["amount"].sum()), "", "good")
    st.write("")
    out = txn_view(v)
    show_df(out, money=["Amount", "Commission"], height=460)
    st.download_button("⬇️ Download Excel", to_excel({"Transactions": out}),
                       file_name=f"transactions_{today_ist()}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    with st.expander("🗑️ Void a wrong entry (admin only)"):
        st.caption("Voided entries stay in the history for audit but are ignored in all balances.")
        opts = live["id"].tolist()
        if not opts:
            st.write("No entries to void in this view.")
        else:
            lab = {r["id"]: f"#{r['id']} · {r['txn_date']} · {r['type']} · {inr(r['amount'])} · {r['client'] or r['employee']}"
                   for _, r in live.iterrows()}
            tid = st.selectbox("Entry", opts, format_func=lambda i: lab[i])
            reason = st.text_input("Reason (required)")
            if st.button("Void entry", type="primary"):
                if not reason.strip():
                    st.error("Please give a reason.")
                else:
                    with get_engine().begin() as conn:
                        conn.execute(update(txns).where(txns.c.id == int(tid)).values(
                            voided=True, void_reason=reason.strip(), voided_by=user["id"], voided_at=now_ist()))
                    flash(f"Entry #{tid} voided.", "warning")
                    st.rerun()


def admin_clients(user):
    hero("🧾 Clients", "Master client list, balances and statements")
    show_flash()
    t, c = load_txns(), load_clients()

    with st.expander("➕ Add new client", expanded=c.empty):
        with st.form("add_client", clear_on_submit=True):
            a1, a2 = st.columns(2)
            with a1:
                name = st.text_input("Client name")
            with a2:
                phone = st.text_input("Phone (optional)")
            note = st.text_input("Note (optional)")
            ok = st.form_submit_button("Add client", type="primary")
        if ok:
            if not name.strip():
                st.error("Name is required.")
            elif not c.empty and name.strip().lower() in c["name"].str.lower().tolist():
                st.error("A client with this name already exists.")
            else:
                with get_engine().begin() as conn:
                    conn.execute(insert(clients).values(name=name.strip(), phone=phone.strip(), note=note.strip(),
                                                        active=True, created_at=now_ist()))
                flash(f"Client '{name.strip()}' added.")
                st.rerun()

    if c.empty:
        return
    cb = client_balances(t, c)
    section("All clients")
    v = cb[["name", "phone", "due", "paid_admin", "paid_emp", "pending", "active"]].copy()
    v.columns = ["Client", "Phone", "Due", "Paid by me", "Paid by employees", "Pending", "Active"]
    show_df(v, money=["Due", "Paid by me", "Paid by employees", "Pending"])

    section("📄 Client statement")
    cid = st.selectbox("Select client", c["id"].tolist(), format_func=lambda i: c[c["id"] == i]["name"].iloc[0])
    row = cb[cb["id"] == cid].iloc[0]
    s1, s2, s3 = st.columns(3)
    with s1:
        card("Total Due", inr(row["due"]), "", "info")
    with s2:
        card("Total Paid", inr(row["paid"]), f"Me {inr(row['paid_admin'])} · Employees {inr(row['paid_emp'])}", "good")
    with s3:
        card("Pending", inr(row["pending"]), "", "bad" if row["pending"] > 0 else "good")
    led = build_ledger(t, "client", int(cid))
    st.write("")
    if led.empty:
        st.info("No transactions for this client yet.")
    else:
        show_df(led, money=["Due (Credit)", "Paid", "Pending"], height=420)
        st.download_button("⬇️ Download statement (Excel)", to_excel({"Statement": led}),
                           file_name=f"statement_{row['name']}_{today_ist()}.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    with st.expander("✏️ Edit / deactivate client"):
        cur = c[c["id"] == cid].iloc[0]
        with st.form("edit_client"):
            e1, e2 = st.columns(2)
            with e1:
                nn = st.text_input("Name", value=cur["name"])
            with e2:
                ph = st.text_input("Phone", value=cur["phone"] or "")
            act = st.checkbox("Active (shows in entry forms)", value=bool(cur["active"]))
            sv = st.form_submit_button("Save changes", type="primary")
        if sv:
            other = c[(c["id"] != cid) & (c["name"].str.lower() == nn.strip().lower())]
            if not nn.strip():
                st.error("Name is required.")
            elif not other.empty:
                st.error("Another client already has this name.")
            else:
                with get_engine().begin() as conn:
                    conn.execute(update(clients).where(clients.c.id == int(cid)).values(
                        name=nn.strip(), phone=ph.strip(), active=act))
                flash("Client updated.")
                st.rerun()


def admin_employees(user):
    hero("👷 Employees", "Accounts, cash in hand and statements")
    show_flash()
    t, u = load_txns(), load_users()

    with st.expander("➕ Add new employee", expanded=(u[u["role"] == "employee"].empty)):
        with st.form("add_emp", clear_on_submit=True):
            a1, a2, a3 = st.columns(3)
            with a1:
                fn = st.text_input("Full name")
            with a2:
                un = st.text_input("User ID (login)")
            with a3:
                pw = st.text_input("Password (min 6)", type="password")
            ok = st.form_submit_button("Create employee", type="primary")
        if ok:
            un_c = un.strip().lower()
            if not fn.strip() or not un_c or len(pw) < 6:
                st.error("Name, User ID and a password of at least 6 characters are required.")
            elif un_c in u["username"].str.lower().tolist():
                st.error("This User ID already exists.")
            else:
                with get_engine().begin() as conn:
                    conn.execute(insert(users).values(username=un_c, full_name=fn.strip(), role="employee",
                                                      password=hash_pw(pw), active=True, created_at=now_ist()))
                flash(f"Employee '{fn.strip()}' created. Login: {un_c}")
                st.rerun()

    eb = employee_balances(t, u)
    if eb.empty:
        return
    section("Cash position")
    v = eb[["full_name", "username", "given", "paid_clients", "returned", "balance", "unconfirmed", "active"]].copy()
    v.columns = ["Employee", "User ID", "Received", "Paid to clients", "Returned", "Cash in hand", "Awaiting confirmation", "Active"]
    show_df(v, money=["Received", "Paid to clients", "Returned", "Cash in hand", "Awaiting confirmation"])

    section("📄 Employee statement")
    eid = st.selectbox("Select employee", eb["id"].tolist(), format_func=lambda i: eb[eb["id"] == i]["full_name"].iloc[0])
    led = build_ledger(t, "employee", int(eid))
    if led.empty:
        st.info("No transactions for this employee yet.")
    else:
        show_df(led, money=["Received", "Paid / Returned", "Cash in Hand"], height=380)
        nm = eb[eb["id"] == eid]["full_name"].iloc[0]
        st.download_button("⬇️ Download statement (Excel)", to_excel({"Statement": led}),
                           file_name=f"employee_{nm}_{today_ist()}.xlsx",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    with st.expander("🔐 Reset password / activate / deactivate"):
        cur = u[u["id"] == eid].iloc[0]
        with st.form("emp_manage"):
            npw = st.text_input("New password (leave empty to keep current)", type="password")
            act = st.checkbox("Account active (can log in)", value=bool(cur["active"]))
            sv = st.form_submit_button("Save", type="primary")
        if sv:
            vals = {"active": act}
            if npw:
                if len(npw) < 6:
                    st.error("Password must be at least 6 characters.")
                    return
                vals["password"] = hash_pw(npw)
            with get_engine().begin() as conn:
                conn.execute(update(users).where(users.c.id == int(eid)).values(**vals))
            flash("Employee account updated.")
            st.rerun()


def admin_reports(user):
    hero("📈 Reports & Backup", "Summaries and full data export")
    t, u, c = load_txns(), load_users(), load_clients()
    if t.empty:
        st.info("No data yet.")
    else:
        rng = date_range_input("Date range", "rep_rng", 30)
        if rng is None:
            st.info("Pick both start and end date.")
            return
        a = t[(~t["voided"]) & (t["txn_date"] >= rng[0]) & (t["txn_date"] <= rng[1])]
        if a.empty:
            st.info("No entries in this range.")
        else:
            section("Day-wise summary")
            piv = a.pivot_table(index="txn_date", columns="type", values="amount", aggfunc="sum", fill_value=0)
            piv["Commission"] = a[a["ttype"] == "CREDIT"].groupby("txn_date")["commission"].sum().reindex(piv.index).fillna(0)
            piv = piv.sort_index(ascending=False).reset_index().rename(columns={"txn_date": "Date"})
            show_df(piv, money=[x for x in piv.columns if x != "Date"])
            section("Totals for the range")
            tot = a.groupby("type")["amount"].agg(["count", "sum"]).reset_index()
            tot.columns = ["Type", "Entries", "Amount"]
            show_df(tot, money=["Amount"])

    section("💾 Full backup")
    st.caption("Download this regularly. It contains every transaction, client and employee balance.")
    sheets = {
        "Transactions": txn_view(t),
        "Client balances": client_balances(t, c).drop(columns=["id"], errors="ignore") if not c.empty else pd.DataFrame(),
        "Employee balances": employee_balances(t, u).drop(columns=["id"], errors="ignore"),
    }
    st.download_button("⬇️ Download complete backup (Excel)", to_excel(sheets),
                       file_name=f"moneyflow_backup_{today_ist()}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", type="primary")


def admin_settings(user):
    hero("⚙️ Settings", "Account and storage")
    section("Storage")
    if using_external_db():
        st.success("✅ Connected to an external database (DATABASE_URL). Your data survives restarts and redeploys.")
    else:
        st.error("⚠️ Using a local SQLite file. On Streamlit Cloud this file is **erased** when the app restarts or "
                 "is redeployed. Set DATABASE_URL in the app's Secrets before using for real business data "
                 "(see README).")
    change_password_box(user)


# ----------------------------------------------------------------------------
# EMPLOYEE pages
# ----------------------------------------------------------------------------
def employee_dashboard(user):
    hero(f"👋 Hello, {user['full_name']}", f"{now_ist():%A, %d %b %Y}")
    show_flash()
    t, u, c = load_txns(), load_users(), load_clients()
    eb = employee_balances(t, u)
    me = eb[eb["id"] == user["id"]]
    if me.empty:
        st.error("Account not found.")
        return
    me = me.iloc[0]
    c1, c2, c3, c4 = st.columns(4)
    with c1:
        card("Cash in my hand", inr(me["balance"]), "Received − paid − returned", "warn")
    with c2:
        card("Received from admin", inr(me["given"]), "", "info")
    with c3:
        card("Paid to clients", inr(me["paid_clients"]), "", "good")
    with c4:
        card("Returned to admin", inr(me["returned"]), "", "neutral")

    if not t.empty:
        pend = t[(~t["voided"]) & (t["ttype"] == "A2E") & (t["employee_id"] == user["id"]) & (~t["confirmed"])]
        if not pend.empty:
            section("⏳ Please confirm cash received")
            for _, r in pend.iterrows():
                a1, a2 = st.columns([4, 1])
                with a1:
                    st.warning(f"#{r['id']} · {r['txn_date']} · **{inr(r['amount'])}** from admin"
                               + (f" · {r['note']}" if r["note"] else ""))
                with a2:
                    if st.button("✅ I received it", key=f"cf_{r['id']}"):
                        with get_engine().begin() as conn:
                            conn.execute(update(txns).where((txns.c.id == int(r["id"])) &
                                                            (txns.c.employee_id == user["id"])).values(confirmed=True))
                        flash(f"Confirmed receipt of {inr(r['amount'])}.")
                        st.rerun()

    section("🧾 Client pending amounts")
    if c.empty:
        st.info("No clients yet.")
    else:
        cb = client_balances(t, c)
        cb = cb[cb["active"] & (cb["pending"] > 0.005)].sort_values("pending", ascending=False)
        if cb.empty:
            st.success("No pending payments 🎉")
        else:
            v = cb[["name", "phone", "due", "paid", "pending"]]
            v.columns = ["Client", "Phone", "Due", "Paid so far", "Pending"]
            show_df(v, money=["Due", "Paid so far", "Pending"])

    section("🕒 My recent entries")
    mine = t[(t["employee_id"] == user["id"])].head(10) if not t.empty else t
    show_df(txn_view(mine).drop(columns=["Employee", "Commission"]), money=["Amount"])


def employee_pay(user):
    hero("💳 Record Payment", "Payment made to a client, or cash returned to admin")
    show_flash()
    t, u, c = load_txns(), load_users(), load_clients()
    tab1, tab2 = st.tabs(["Pay a client", "Return cash to admin"])

    with tab1:
        cls = c[c["active"]] if not c.empty else c
        if cls.empty:
            st.warning("No clients available. Ask admin to add clients.")
        else:
            cid = st.selectbox("Client", cls["id"].tolist(), format_func=lambda i: cls[cls["id"] == i]["name"].iloc[0])
            cb = client_balances(t, c)
            pend = float(cb[cb["id"] == cid]["pending"].iloc[0])
            eb = employee_balances(t, u)
            bal = float(eb[eb["id"] == user["id"]]["balance"].iloc[0])
            i1, i2 = st.columns(2)
            with i1:
                card("Client pending", inr(pend), "", "bad" if pend > 0 else "good")
            with i2:
                card("My cash in hand", inr(bal), "", "warn")
            st.write("")
            with st.form("emp_pay", clear_on_submit=True):
                f1, f2 = st.columns(2)
                with f1:
                    d = st.date_input("Date", value=today_ist())
                    amount = st.number_input("Amount paid (₹)", min_value=0.0, step=100.0, format="%.2f")
                with f2:
                    ref = st.text_input("Reference / UTR / Receipt no.")
                    note = st.text_input("Note (optional)")
                go = st.form_submit_button("💾 Save payment", type="primary")
            if go:
                if amount <= 0:
                    st.error("Amount must be greater than zero.")
                else:
                    add_txn("E2C", d, amount, user["id"], cid, 0, ref, note, user["id"], confirmed=True)
                    msg = f"Payment of {inr(amount)} saved."
                    if amount > pend + 0.005:
                        msg += " ⚠️ Note: this is more than the client's pending amount."
                    if amount > bal + 0.005:
                        msg += " ⚠️ This is more than your cash in hand."
                    flash(msg)
                    st.rerun()

    with tab2:
        with st.form("emp_return", clear_on_submit=True):
            d = st.date_input("Date", value=today_ist(), key="ret_d")
            amount = st.number_input("Amount returned (₹)", min_value=0.0, step=100.0, format="%.2f", key="ret_a")
            note = st.text_input("Note (optional)", key="ret_n")
            go = st.form_submit_button("💾 Save return", type="primary")
        if go:
            if amount <= 0:
                st.error("Amount must be greater than zero.")
            else:
                add_txn("E2R", d, amount, user["id"], 0, 0, "", note, user["id"], confirmed=True)
                flash(f"Return of {inr(amount)} saved.")
                st.rerun()


def employee_statement(user):
    hero("📄 My Statement", "Everything received, paid and returned")
    t = load_txns()
    led = build_ledger(t, "employee", user["id"])
    if led.empty:
        st.info("No entries yet.")
        return
    show_df(led, money=["Received", "Paid / Returned", "Cash in Hand"], height=480)
    st.download_button("⬇️ Download (Excel)", to_excel({"Statement": led}),
                       file_name=f"my_statement_{today_ist()}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def employee_settings(user):
    hero("⚙️ Settings", "Your account")
    change_password_box(user)


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
ADMIN_PAGES = {
    "📊 Dashboard": admin_dashboard,
    "➕ New Entry": admin_new_entry,
    "📒 Transactions": admin_transactions,
    "🧾 Clients": admin_clients,
    "👷 Employees": admin_employees,
    "📈 Reports & Backup": admin_reports,
    "⚙️ Settings": admin_settings,
}
EMP_PAGES = {
    "🏠 My Dashboard": employee_dashboard,
    "💳 Record Payment": employee_pay,
    "📄 My Statement": employee_statement,
    "⚙️ Settings": employee_settings,
}


def main():
    try:
        get_engine()
    except Exception as e:
        st.error("Could not connect to the database. Check DATABASE_URL in your Streamlit secrets.")
        st.exception(e)
        st.stop()

    user = st.session_state.get("user")
    if not user:
        login_view()
        return

    pages = ADMIN_PAGES if user["role"] == "admin" else EMP_PAGES
    with st.sidebar:
        st.markdown(f"### 💸 {APP_NAME}")
        st.markdown(f"**{user['full_name']}**  \n<span class='badge'>{user['role'].upper()}</span>", unsafe_allow_html=True)
        st.divider()
        choice = st.radio("Menu", list(pages.keys()), label_visibility="collapsed")
        st.divider()
        if st.button("🚪 Log out"):
            st.session_state.clear()
            st.rerun()

    if user["role"] == "admin":
        row = load_users()
        me = row[row["id"] == user["id"]]
        if not me.empty and check_pw(DEFAULT_ADMIN_PASSWORD, me.iloc[0]["password"]):
            st.error("🔒 You are still using the default admin password. Change it now in Settings.")

    pages[choice](user)


main()
