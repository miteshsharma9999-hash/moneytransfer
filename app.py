"""
MoneyFlow Ledger  -  Money-transfer business manager
-----------------------------------------------------
Roles
  * Admin    : sees everything, manages clients / employees, voids wrong entries
  * Employee : records payments made to clients and cash returned (cash given by admin is final)

Money flow (all amounts in INR)
  CREDIT : amount that must be paid to a client            -> client "Due"
  A2C    : Admin pays client directly                      -> reduces client pending
  A2E    : Admin gives cash to an employee                 -> employee "cash in hand" increases
  E2C    : Employee pays client                            -> reduces client pending AND employee cash
  E2R    : Employee returns cash to admin                  -> reduces employee cash

Storage (first match wins)
  * DATABASE_URL set            : external Postgres (Supabase / Neon)
  * GITHUB_TOKEN + GITHUB_DATA_REPO set : data saved as commits in a PRIVATE GitHub repo
  * Neither                     : local SQLite file (testing only; wiped on every redeploy!)
"""

import base64
import hashlib
import html as htmllib
import hmac
import json
import os
import secrets as pysecrets
import tempfile
import threading
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from io import BytesIO

import pandas as pd
import requests
import streamlit as st
from sqlalchemy import (
    Boolean, Column, Date, DateTime, Float, Integer, MetaData, String, Table,
    Text, create_engine, delete, func, insert, inspect, select, update,
    text as sql_text,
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
    Column("password_plain", String(300)),  # employees only, so the admin can see it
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


# ----------------------------------------------------------------------------
# GitHub storage  (your data lives in a PRIVATE GitHub repo, one commit per save)
# ----------------------------------------------------------------------------
GITHUB_API = "https://api.github.com"
TABLES = (users, clients, txns)


def using_github() -> bool:
    return (not using_external_db()) and bool(get_secret("GITHUB_TOKEN")) and bool(get_secret("GITHUB_DATA_REPO"))


@st.cache_resource(show_spinner=False)
def get_lock():
    return threading.Lock()


@st.cache_resource(show_spinner=False)
def sync_state():
    return {"dirty": False, "error": "", "last": None, "sha": None, "private": None}


def _gh_cfg():
    return (
        str(get_secret("GITHUB_TOKEN")).strip(),
        str(get_secret("GITHUB_DATA_REPO")).strip().strip("/"),
        str(get_secret("GITHUB_DATA_BRANCH", "ledger-data")).strip(),
        str(get_secret("GITHUB_DATA_PATH", "ledger_data.json")).strip().strip("/"),
    )


def _gh_headers(token: str, raw: bool = False) -> dict:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _gh_err(r) -> str:
    try:
        msg = r.json().get("message", "")
    except Exception:
        msg = ""
    hint = ""
    if r.status_code in (401, 403):
        hint = " (token expired/wrong, or it lacks 'Contents: Read and write' permission)"
    elif r.status_code == 404:
        hint = " (repo name or branch is wrong, or the token has no access to that repo)"
    return f"GitHub error {r.status_code}: {msg}{hint}"


def gh_check_repo():
    """The repo must exist and be reachable (public or private both work)."""
    token, repo, branch, _ = _gh_cfg()
    r = requests.get(f"{GITHUB_API}/repos/{repo}", headers=_gh_headers(token), timeout=30)
    if r.status_code != 200:
        raise RuntimeError(_gh_err(r))
    info = r.json()
    sync_state()["private"] = bool(info.get("private"))

    gh_ensure_branch(info.get("default_branch", "main"))


def gh_ensure_branch(default: str = None):
    """Data lives on its own branch, so saving never touches (or restarts) the app's main branch.
    Creates the branch from the default branch when it is missing."""
    token, repo, branch, _ = _gh_cfg()
    rb = requests.get(f"{GITHUB_API}/repos/{repo}/branches/{branch}", headers=_gh_headers(token), timeout=30)
    if rb.status_code == 200:
        return
    if rb.status_code != 404:
        raise RuntimeError(_gh_err(rb))
    if not default:
        ri = requests.get(f"{GITHUB_API}/repos/{repo}", headers=_gh_headers(token), timeout=30)
        if ri.status_code != 200:
            raise RuntimeError(_gh_err(ri))
        default = ri.json().get("default_branch", "main")
    rr = requests.get(f"{GITHUB_API}/repos/{repo}/git/ref/heads/{default}", headers=_gh_headers(token), timeout=30)
    if rr.status_code != 200:
        raise RuntimeError(_gh_err(rr) + " - the repository needs at least one file (add a README).")
    mk = requests.post(f"{GITHUB_API}/repos/{repo}/git/refs", headers=_gh_headers(token), timeout=30,
                       json={"ref": f"refs/heads/{branch}", "sha": rr.json()["object"]["sha"]})
    if mk.status_code not in (200, 201, 422):  # 422 = it already exists (created a moment ago)
        raise RuntimeError(_gh_err(mk))


def gh_fetch():
    """Return (file_text, sha); (None, None) if the data file does not exist yet."""
    token, repo, branch, path = _gh_cfg()
    url = f"{GITHUB_API}/repos/{repo}/contents/{path}"
    r = requests.get(url, headers=_gh_headers(token), params={"ref": branch}, timeout=60)
    if r.status_code == 404:
        return None, None
    if r.status_code != 200:
        raise RuntimeError(_gh_err(r))
    j = r.json()
    if j.get("content"):
        text = base64.b64decode(j["content"]).decode("utf-8")
    else:  # files over 1 MB come back without inline content
        r2 = requests.get(url, headers=_gh_headers(token, raw=True), params={"ref": branch}, timeout=120)
        if r2.status_code != 200:
            raise RuntimeError(_gh_err(r2))
        text = r2.content.decode("utf-8")
    return text, j.get("sha")


def _gh_put(text: str):
    token, repo, branch, path = _gh_cfg()
    url = f"{GITHUB_API}/repos/{repo}/contents/{path}"
    state = sync_state()
    who = (st.session_state.get("user") or {}).get("full_name", "system")
    body = {
        "message": f"Ledger update by {who} - {now_ist():%d %b %Y %H:%M} IST",
        "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
        "branch": branch,
    }
    last = None
    healed = False
    for _ in range(4):
        b = dict(body)
        if state.get("sha"):
            b["sha"] = state["sha"]
        r = requests.put(url, headers=_gh_headers(token), json=b, timeout=90)
        if r.status_code in (200, 201):
            state["sha"] = r.json()["content"]["sha"]
            return
        last = r
        if r.status_code == 404 and not healed:  # data branch missing (deleted?) -> recreate it and retry
            gh_ensure_branch()
            state["sha"] = None
            healed = True
            continue
        if r.status_code in (409, 422):  # stale / missing sha -> refresh and retry
            _, state["sha"] = gh_fetch()
            continue
        break
    raise RuntimeError(_gh_err(last))


def _ser(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


def _deser(col, v):
    if v is None:
        return None
    if isinstance(col.type, DateTime):
        return datetime.fromisoformat(v)
    if isinstance(col.type, Date):
        return date.fromisoformat(v)
    return v


def dump_all(engine) -> dict:
    data = {}
    with engine.connect() as conn:
        for tbl in TABLES:
            data[tbl.name] = [
                {k: _ser(v) for k, v in row.items()}
                for row in conn.execute(select(tbl).order_by(tbl.c.id)).mappings()
            ]
    return data


def render_data(data: dict) -> str:
    """One record per line, so every GitHub commit diff shows exactly what changed."""
    parts = []
    for tbl in TABLES:
        rows = ",\n".join("  " + json.dumps(r, ensure_ascii=False) for r in data.get(tbl.name, []))
        parts.append(f'"{tbl.name}": [\n{rows}\n]' if rows else f'"{tbl.name}": []')
    saved = now_ist().isoformat(timespec="seconds")
    return '{\n"version": 1,\n"saved_at": "%s",\n%s\n}\n' % (saved, ",\n".join(parts))


def gh_load_into(engine) -> bool:
    """Fill the working database from GitHub. Returns False if GitHub has no data yet.
    Any error is raised on purpose: we must never start empty and overwrite real data."""
    gh_check_repo()
    text, sha = gh_fetch()
    sync_state()["sha"] = sha
    if not text or not text.strip():
        return False
    data = json.loads(text)
    with engine.begin() as conn:
        for tbl in TABLES:
            rows = [{c.name: _deser(c, r.get(c.name)) for c in tbl.columns} for r in data.get(tbl.name, [])]
            if rows:
                conn.execute(insert(tbl), rows)
    return True


def sync_to_github(engine=None) -> bool:
    if not using_github():
        return True
    state = sync_state()
    try:
        _gh_put(render_data(dump_all(engine or get_engine())))
        state.update(dirty=False, error="", last=now_ist())
        return True
    except Exception as e:  # keep the data locally and retry on the next save
        state.update(dirty=True, error=str(e)[:300])
        return False


@contextmanager
def db_write():
    """Every write goes through here: commit locally, then save to GitHub (one at a time)."""
    with get_lock():
        with get_engine().begin() as conn:
            yield conn
        sync_to_github()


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
    elif using_github():
        db_file = os.path.join(tempfile.mkdtemp(prefix="ledger_"), "ledger.db")
        engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    else:
        engine = create_engine("sqlite:///money_ledger.db", connect_args={"check_same_thread": False})
    meta.create_all(engine)
    if "password_plain" not in [c["name"] for c in inspect(engine).get_columns("users")]:
        with engine.begin() as conn:  # older databases: add the new column
            conn.execute(sql_text("ALTER TABLE users ADD COLUMN password_plain VARCHAR(300)"))
    github_mode = using_github()
    had_remote_data = gh_load_into(engine) if github_mode else True

    # cash given to employees is final: clear any old "awaiting confirmation" flags
    with engine.begin() as conn:
        conn.execute(update(txns).where(txns.c.confirmed == False).values(confirmed=True))  # noqa: E712

    # first-run: create the admin account
    created_admin = False
    with engine.begin() as conn:
        has_admin = conn.execute(select(func.count()).select_from(users).where(users.c.role == "admin")).scalar()
        if not has_admin:
            created_admin = True
            conn.execute(insert(users).values(
                username=str(get_secret("ADMIN_USERNAME", "admin")).strip().lower(),
                full_name=str(get_secret("ADMIN_NAME", "Admin")),
                role="admin",
                password=hash_pw(str(get_secret("ADMIN_PASSWORD", DEFAULT_ADMIN_PASSWORD))),
                active=True,
                created_at=now_ist(),
            ))

    # first run on GitHub: create the data file so nothing is ever only in memory
    if github_mode and (not had_remote_data or created_admin):
        if not sync_to_github(engine):
            raise RuntimeError(sync_state()["error"])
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
        return "✅ OK"

    t["status"] = t.apply(status, axis=1)
    return t


def add_txn(ttype, txn_date, amount, employee_id=0, client_id=0, commission=0.0,
            reference="", note="", created_by=0, confirmed=True):
    with db_write() as conn:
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
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    buf = BytesIO()
    with pd.ExcelWriter(buf, engine="openpyxl") as xw:
        for name, df in sheets.items():
            safe = name[:31]
            df.to_excel(xw, sheet_name=safe, index=False)
            ws = xw.sheets[safe]
            fill = PatternFill("solid", fgColor="0F766E")
            for cell in ws[1]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = fill
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            ws.freeze_panes = "A2"
            for i, col in enumerate(df.columns, start=1):
                series = df[col]
                width = max([len(str(col))] + [len(str(v)) for v in series.head(300)]) + 2
                ws.column_dimensions[get_column_letter(i)].width = min(max(width, 10), 45)
                if pd.api.types.is_float_dtype(series):
                    for row in range(2, len(df) + 2):
                        ws.cell(row=row, column=i).number_format = "#,##0.00"
            if len(df) and str(df.iloc[-1, 0]) == "TOTAL":  # bold the totals row
                for cell in ws[len(df) + 1]:
                    cell.font = Font(bold=True)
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
            with db_write() as conn:
                vals = {"password": hash_pw(new)}
                if user["role"] == "employee":
                    vals["password_plain"] = new
                conn.execute(update(users).where(users.c.id == user["id"]).values(**vals))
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
        note = st.text_area("Note (optional)", height=80)
        submit = st.form_submit_button("💾 Save entry", type="primary")

    if submit:
        if amount <= 0:
            st.error("Amount must be greater than zero.")
        else:
            add_txn(ttype, d, amount, emp_id, cli_id, commission, ref, note, user["id"], confirmed=True)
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
                    with db_write() as conn:
                        conn.execute(update(txns).where(txns.c.id == int(tid)).values(
                            voided=True, void_reason=reason.strip(), voided_by=user["id"], voided_at=now_ist()))
                    flash(f"Entry #{tid} voided.", "warning")
                    st.rerun()

    with st.expander("❌ Delete entries permanently (admin only)"):
        st.caption("Unlike voiding, this removes the entry completely and it cannot be recovered. "
                   "Tip: take a backup first (Reports & Backup). Use the filters above to find the entry.")
        if v.empty:
            st.write("No entries in this view.")
        else:
            dlab = {r["id"]: f"#{r['id']} · {r['txn_date']} · {r['type']} · {inr(r['amount'])} · "
                             f"{r['client'] or r['employee']}{' · (voided)' if r['voided'] else ''}"
                    for _, r in v.iterrows()}
            del_ids = st.multiselect("Select entries to delete", v["id"].tolist(), format_func=lambda i: dlab[i])
            sure = st.checkbox("I understand this cannot be undone", key="del_sure")
            if st.button("Delete selected entries", type="primary", key="del_btn"):
                if not del_ids:
                    st.error("Select at least one entry.")
                elif not sure:
                    st.error("Please tick the confirmation box.")
                else:
                    with db_write() as conn:
                        conn.execute(delete(txns).where(txns.c.id.in_([int(i) for i in del_ids])))
                    flash(f"{len(del_ids)} entr{'y' if len(del_ids) == 1 else 'ies'} deleted permanently.", "warning")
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
                with db_write() as conn:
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
                with db_write() as conn:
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
                with db_write() as conn:
                    conn.execute(insert(users).values(username=un_c, full_name=fn.strip(), role="employee",
                                                      password=hash_pw(pw), password_plain=pw,
                                                      active=True, created_at=now_ist()))
                flash(f"Employee '{fn.strip()}' created. Login: {un_c}")
                st.rerun()

    eb = employee_balances(t, u)
    if eb.empty:
        return
    section("Cash position")
    v = eb[["full_name", "username", "given", "paid_clients", "returned", "balance", "active"]].copy()
    v.columns = ["Employee", "User ID", "Received", "Paid to clients", "Returned", "Cash in hand", "Active"]
    show_df(v, money=["Received", "Paid to clients", "Returned", "Cash in hand"])

    section("🔑 Employee login details")
    pw_view = u[u["role"] == "employee"][["full_name", "username", "password_plain"]].copy()
    pw_view["password_plain"] = pw_view["password_plain"].fillna("").replace("", "(not saved - reset it below)")
    pw_view.columns = ["Employee", "User ID", "Password"]
    show_df(pw_view)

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
                vals["password_plain"] = npw
            with db_write() as conn:
                conn.execute(update(users).where(users.c.id == int(eid)).values(**vals))
            flash("Employee account updated.")
            st.rerun()


# ----------------------------------------------------------------------------
# Reports
# ----------------------------------------------------------------------------
def _sum(d: pd.DataFrame, types) -> float:
    return float(d[d["ttype"].isin(types)]["amount"].sum()) if len(d) else 0.0


def _money_cols(df: pd.DataFrame) -> list:
    return [c for c in df.columns if pd.api.types.is_float_dtype(df[c])]


def _with_total(df: pd.DataFrame) -> pd.DataFrame:
    if df.empty:
        return df
    total = {df.columns[0]: "TOTAL"}
    for col in df.columns[1:]:
        total[col] = float(df[col].sum()) if pd.api.types.is_float_dtype(df[col]) else ""
    return pd.concat([df, pd.DataFrame([total])], ignore_index=True)


def client_period_report(t: pd.DataFrame, c: pd.DataFrame, start: date, end: date) -> pd.DataFrame:
    """Ledger view per client: opening pending + new credit - payments = closing pending."""
    a = t[~t["voided"]] if not t.empty else t
    cols = ["Client", "Phone", "Opening Pending", "New Credit", "Paid by Me", "Paid by Employees",
            "Total Paid", "Closing Pending"]
    rows = []
    for _, cl in c.iterrows():
        x = a[a["client_id"] == cl["id"]] if len(a) else a
        before = x[x["txn_date"] < start] if len(x) else x
        within = x[(x["txn_date"] >= start) & (x["txn_date"] <= end)] if len(x) else x
        opening = _sum(before, ["CREDIT"]) - _sum(before, ["A2C", "E2C"])
        credit, pa, pe = _sum(within, ["CREDIT"]), _sum(within, ["A2C"]), _sum(within, ["E2C"])
        rows.append({"Client": cl["name"], "Phone": cl["phone"] if isinstance(cl["phone"], str) else "",
                     "Opening Pending": opening, "New Credit": credit, "Paid by Me": pa,
                     "Paid by Employees": pe, "Total Paid": pa + pe,
                     "Closing Pending": opening + credit - pa - pe})
    return _with_total(pd.DataFrame(rows, columns=cols))


def employee_period_report(t: pd.DataFrame, u: pd.DataFrame, start: date, end: date) -> pd.DataFrame:
    """Ledger view per employee: opening cash + received - paid - returned = closing cash."""
    a = t[~t["voided"]] if not t.empty else t
    cols = ["Employee", "User ID", "Opening Cash", "Received from Me", "Paid to Clients",
            "Returned to Me", "Closing Cash"]
    rows = []
    for _, e in u.iterrows():
        x = a[a["employee_id"] == e["id"]] if len(a) else a
        before = x[x["txn_date"] < start] if len(x) else x
        within = x[(x["txn_date"] >= start) & (x["txn_date"] <= end)] if len(x) else x
        opening = _sum(before, ["A2E"]) - _sum(before, ["E2C", "E2R"])
        rec, paid, ret = _sum(within, ["A2E"]), _sum(within, ["E2C"]), _sum(within, ["E2R"])
        rows.append({"Employee": e["full_name"], "User ID": e["username"], "Opening Cash": opening,
                     "Received from Me": rec, "Paid to Clients": paid, "Returned to Me": ret,
                     "Closing Cash": opening + rec - paid - ret})
    return _with_total(pd.DataFrame(rows, columns=cols))


def employee_client_matrix(view: pd.DataFrame) -> pd.DataFrame:
    """Rows = employees, columns = clients, cells = amount the employee paid to that client."""
    p = view[view["ttype"] == "E2C"] if len(view) else view
    if p.empty:
        return pd.DataFrame()
    m = p.pivot_table(index="employee", columns="client", values="amount", aggfunc="sum",
                      fill_value=0.0, margins=True, margins_name="TOTAL")
    m = m.reset_index().rename(columns={"employee": "Employee"})
    m.columns.name = None
    return m


def group_summary(view: pd.DataFrame, by: str) -> pd.DataFrame:
    """Totals per Date / Month / Client / Employee, split by transaction type."""
    if view.empty:
        return pd.DataFrame()
    d = view.copy()
    if by == "Date":
        d["Group"] = d["txn_date"].astype(str)
    elif by == "Month":
        d["Group"] = d["txn_date"].map(lambda x: x.strftime("%Y-%m"))
    elif by == "Client":
        d["Group"] = d["client"].replace("", "- (no client)")
    else:
        d["Group"] = d["employee"].replace("", "- (no employee)")
    piv = d.pivot_table(index="Group", columns="type", values="amount", aggfunc="sum", fill_value=0.0)
    for col in SHORT.values():
        if col not in piv.columns:
            piv[col] = 0.0
    piv = piv[list(SHORT.values())].astype(float)
    piv["Total Paid to Clients"] = piv["Admin → Client"] + piv["Employee → Client"]
    comm = d[d["ttype"] == "CREDIT"].groupby("Group")["commission"].sum()
    piv["Commission"] = comm.reindex(piv.index).fillna(0.0).astype(float)
    piv = piv.sort_index(ascending=(by != "Date")).reset_index()
    piv.columns.name = None
    return _with_total(piv.rename(columns={"Group": by}))


def build_html_report(title: str, period: str, filters: str, kpis: list, tables: dict, by: str) -> str:
    e = htmllib.escape

    def tbl(df: pd.DataFrame) -> str:
        if df is None or df.empty:
            return "<p class='muted'>No data for this period.</p>"
        money = set(_money_cols(df))
        head = "".join(f"<th class='{'num' if c in money else ''}'>{e(str(c))}</th>" for c in df.columns)
        body = []
        for _, r in df.iterrows():
            tds = []
            for c in df.columns:
                v = r[c]
                if c in money:
                    tds.append(f"<td class='num'>{inr(0.0 if pd.isna(v) else v)}</td>")
                else:
                    tds.append(f"<td>{e('' if v is None or (isinstance(v, float) and pd.isna(v)) else str(v))}</td>")
            cls = " class='tot'" if str(r.iloc[0]) == "TOTAL" else ""
            body.append(f"<tr{cls}>{''.join(tds)}</tr>")
        return f"<table><thead><tr>{head}</tr></thead><tbody>{''.join(body)}</tbody></table>"

    cards = "".join(f"<div class='k'><div class='kl'>{e(l)}</div><div class='kv'>{e(v)}</div></div>" for l, v in kpis)
    sections = "".join(f"<h2>{e(name)}</h2>{tbl(df)}" for name, df in tables.items())
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>{e(title)}</title>
<style>
@page {{ size: A4 landscape; margin: 12mm; }}
body {{ font-family: Segoe UI, Arial, sans-serif; color:#0f172a; margin: 24px; }}
.head {{ background: linear-gradient(120deg,#0f766e,#1d4ed8); color:#fff; padding:18px 24px; border-radius:12px; }}
.head h1 {{ margin:0; font-size:22px; }} .head p {{ margin:4px 0 0; opacity:.9; font-size:13px; }}
.kpis {{ display:grid; grid-template-columns:repeat(3,1fr); gap:10px; margin:16px 0; }}
.k {{ border:1px solid #cbd5e1; border-left:5px solid #1d4ed8; border-radius:8px; padding:10px 14px; }}
.kl {{ font-size:11px; text-transform:uppercase; letter-spacing:.05em; color:#64748b; }}
.kv {{ font-size:19px; font-weight:700; margin-top:2px; }}
h2 {{ font-size:15px; margin:22px 0 6px; padding-bottom:4px; border-bottom:2px solid #0f766e; }}
table {{ border-collapse:collapse; width:100%; font-size:12px; }}
th {{ background:#0f766e; color:#fff; text-align:left; padding:6px 8px; }}
td {{ padding:5px 8px; border-bottom:1px solid #e2e8f0; }}
tr:nth-child(even) td {{ background:#f8fafc; }}
.num {{ text-align:right; white-space:nowrap; }}
tr.tot td {{ font-weight:700; background:#e2e8f0 !important; border-top:2px solid #0f766e; }}
.muted {{ color:#64748b; font-size:12px; }}
.foot {{ margin-top:24px; font-size:11px; color:#64748b; }}
button {{ padding:8px 16px; margin-bottom:12px; border:0; border-radius:8px; background:#1d4ed8; color:#fff; cursor:pointer; }}
@media print {{ .noprint {{ display:none; }} body {{ margin:0; }} h2 {{ break-after:avoid; }} tr {{ break-inside:avoid; }} }}
</style></head><body>
<button class="noprint" onclick="window.print()">🖨️ Print / Save as PDF</button>
<div class="head"><h1>{e(title)}</h1><p>{e(period)}{(' · ' + e(filters)) if filters else ''}</p></div>
<div class="kpis">{cards}</div>
<h2>Summary by {e(by)}</h2>{tbl(tables.get('__group__'))}
{sections}
<div class="foot">Generated on {now_ist():%d %b %Y, %H:%M} IST · {e(APP_NAME)}</div>
</body></html>"""


def period_picker(key: str):
    today = today_ist()
    options = ["Today", "Yesterday", "Last 7 days", "Last 30 days", "This month", "Last month",
               "This financial year", "Custom"]
    choice = st.selectbox("Period", options, index=3, key=f"{key}_period")
    if choice == "Today":
        return today, today
    if choice == "Yesterday":
        y = today - timedelta(days=1)
        return y, y
    if choice == "Last 7 days":
        return today - timedelta(days=6), today
    if choice == "Last 30 days":
        return today - timedelta(days=29), today
    if choice == "This month":
        return today.replace(day=1), today
    if choice == "Last month":
        end = today.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end
    if choice == "This financial year":
        start = date(today.year, 4, 1) if today.month >= 4 else date(today.year - 1, 4, 1)
        return start, today
    r = st.date_input("From - To", value=(today - timedelta(days=30), today), key=f"{key}_custom")
    if isinstance(r, (tuple, list)) and len(r) == 2:
        return r[0], r[1]
    return None


def admin_reports(user):
    hero("📈 Reports", "Client, employee and day-wise reports · Excel & printable downloads")
    t, u, c = load_txns(), load_users(), load_clients()
    if t.empty:
        st.info("No data yet. Reports appear after you add entries.")
        return

    emps_all = u[u["role"] == "employee"]
    f1, f2, f3 = st.columns([1.1, 1.5, 1.5])
    with f1:
        rng = period_picker("rep")
    with f2:
        sel_c = st.multiselect("Clients (leave empty = all)", c["name"].tolist() if not c.empty else [])
    with f3:
        sel_e = st.multiselect("Employees (leave empty = all)", emps_all["full_name"].tolist())
    if rng is None:
        st.info("Pick both a start and an end date.")
        return
    start, end = rng
    c_f = c[c["name"].isin(sel_c)] if sel_c else c
    u_f = emps_all[emps_all["full_name"].isin(sel_e)] if sel_e else emps_all

    live = t[~t["voided"]]
    view = live[(live["txn_date"] >= start) & (live["txn_date"] <= end)]
    if sel_c:
        view = view[view["client"].isin(sel_c)]
    if sel_e:
        view = view[view["employee"].isin(sel_e)]

    cr = client_period_report(t, c_f, start, end) if not c_f.empty else pd.DataFrame()
    er = employee_period_report(t, u_f, start, end) if not u_f.empty else pd.DataFrame()
    mx = employee_client_matrix(view)
    det = txn_view(view)

    credits = _sum(view, ["CREDIT"])
    paid = _sum(view, ["A2C", "E2C"])
    given = _sum(view, ["A2E"])
    returned = _sum(view, ["E2R"])
    comm = float(view[view["ttype"] == "CREDIT"]["commission"].sum()) if len(view) else 0.0
    closing = float(cr[cr["Client"] == "TOTAL"]["Closing Pending"].iloc[0]) if not cr.empty else 0.0

    st.caption(f"📅 {start:%d %b %Y} to {end:%d %b %Y} · {len(view)} entries")
    k1, k2, k3 = st.columns(3)
    with k1:
        card("New credit (due to clients)", inr(credits), "In this period", "info")
    with k2:
        card("Paid to clients", inr(paid), "Direct + via employees", "good")
    with k3:
        card("Pending to pay (closing)", inr(closing), f"As on {end:%d %b %Y}", "bad" if closing > 0 else "good")
    st.write("")
    k4, k5, k6 = st.columns(3)
    with k4:
        card("Given to employees", inr(given), "Cash handed out", "warn")
    with k5:
        card("Returned by employees", inr(returned), "Cash back to you", "neutral")
    with k6:
        card("Commission earned", inr(comm), "On credits in this period", "good")

    st.write("")
    by = st.radio("Summary grouped by", ["Date", "Month", "Client", "Employee"], horizontal=True)
    gs = group_summary(view, by)

    kpi_rows = [("New credit (due to clients)", credits), ("Paid to clients", paid),
                ("Pending to pay (closing)", closing), ("Given to employees", given),
                ("Returned by employees", returned), ("Commission earned", comm)]
    sheets = {
        "Summary": pd.DataFrame(kpi_rows, columns=["Item", "Amount"]).astype({"Amount": float}),
        f"By {by}": gs, "Client-wise": cr, "Employee-wise": er, "Who paid whom": mx, "Detailed": det,
    }
    html_doc = build_html_report(
        f"{APP_NAME} - Report", f"{start:%d %b %Y} to {end:%d %b %Y}",
        ("Clients: " + ", ".join(sel_c) if sel_c else "") + (" · " if sel_c and sel_e else "") +
        ("Employees: " + ", ".join(sel_e) if sel_e else ""),
        [(l, inr(v)) for l, v in kpi_rows],
        {"__group__": gs, "Client-wise (opening → closing pending)": cr,
         "Employee-wise (opening → closing cash)": er,
         "Who paid whom (employee → client)": mx, "Detailed transactions": det}, by)

    d1, d2, _sp = st.columns([1, 1.3, 2])
    with d1:
        st.download_button("⬇️ Excel report", to_excel({k: v for k, v in sheets.items() if v is not None}),
                           file_name=f"report_{start}_to_{end}.xlsx", type="primary",
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    with d2:
        st.download_button("🖨️ Printable report (HTML → PDF)", html_doc.encode("utf-8"),
                           file_name=f"report_{start}_to_{end}.html", mime="text/html",
                           help="Open the file, then press Print / Save as PDF.")

    tab1, tab2, tab3, tab4, tab5 = st.tabs(
        [f"📅 By {by}", "🧾 Client-wise", "👷 Employee-wise", "🔀 Who paid whom", "📋 Detailed"])
    with tab1:
        if gs.empty:
            st.info("No entries in this period.")
        else:
            show_df(gs, money=_money_cols(gs))
    with tab2:
        st.caption("Opening = pending before the start date · Closing = pending on the end date "
                   "(always calculated from all entries).")
        if cr.empty:
            st.info("No clients.")
        else:
            show_df(cr, money=_money_cols(cr))
    with tab3:
        st.caption("Opening = cash in hand before the start date · Closing = cash in hand on the end date.")
        if er.empty:
            st.info("No employees.")
        else:
            show_df(er, money=_money_cols(er))
    with tab4:
        st.caption("How much each employee paid to each client in this period.")
        if mx.empty:
            st.info("No employee-to-client payments in this period.")
        else:
            show_df(mx, money=_money_cols(mx))
    with tab5:
        if det.empty:
            st.info("No entries in this period.")
        else:
            show_df(det, money=["Amount", "Commission"], height=460)

    section("💾 Full backup")
    st.caption("Everything, all dates. Download this regularly.")
    full = {
        "Transactions": txn_view(t),
        "Client balances": client_balances(t, c).drop(columns=["id"], errors="ignore") if not c.empty else pd.DataFrame(),
        "Employee balances": employee_balances(t, u).drop(columns=["id", "unconfirmed"], errors="ignore"),
    }
    st.download_button("⬇️ Download complete backup (Excel)", to_excel(full),
                       file_name=f"moneyflow_backup_{today_ist()}.xlsx",
                       mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


def admin_settings(user):
    hero("⚙️ Settings", "Account and storage")
    show_flash()
    section("Storage")
    if using_external_db():
        st.success("✅ Connected to an external database (DATABASE_URL). Your data survives restarts and redeploys.")
    elif using_github():
        _, repo, branch, path = _gh_cfg()
        s = sync_state()
        if s["dirty"]:
            st.error(f"⚠️ The last save to GitHub failed, so your newest changes are NOT backed up yet: {s['error']}")
        else:
            st.success(f"✅ Your data is stored in the private GitHub repo **{repo}** (file `{path}`, branch `{branch}`). "
                       "Every change is saved as a commit, so the full history is kept there.")
        if s.get("private") is False:
            st.warning("This GitHub repo is **public**: anyone on the internet can read your clients, amounts and "
                       "employee passwords, and could log in to this app with them.")
        if s["last"]:
            st.caption(f"Last saved to GitHub: {s['last']:%d %b %Y, %H:%M:%S} IST")
        if st.button("🔄 Save to GitHub now"):
            with get_lock():
                ok = sync_to_github()
            flash("Saved to GitHub." if ok else "Could not save to GitHub - see the message above.",
                  "success" if ok else "error")
            st.rerun()
    else:
        st.error("⚠️ Using a local SQLite file. On Streamlit Cloud this file is **erased** when the app restarts or "
                 "is redeployed. Add the GITHUB_* settings (or DATABASE_URL) in the app's Secrets before using "
                 "real business data.")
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


def setup_required_view():
    hero("⚠️ One-time setup needed", "Your data is not being saved permanently yet")
    st.error("Right now the app has **no permanent storage**. Anything you enter is erased every time the app "
             "restarts or you update the code on GitHub. That is why your earlier entries disappeared.")
    st.markdown(
        """
**Fix it in 3 steps (about 5 minutes):**

1. **Create a token** - GitHub → profile picture → Settings → Developer settings → Personal access tokens →
   *Fine-grained tokens* → Generate new token. Choose **Only select repositories** → your `moneytransfer` repo,
   then Repository permissions → **Contents: Read and write**. Copy the token.
2. **Paste it into Streamlit** - open your app → *Manage app* → *Settings* → *Secrets* and paste:
```
ADMIN_USERNAME = "yourname"
ADMIN_PASSWORD = "a-long-password"
ADMIN_NAME = "Owner"
GITHUB_TOKEN = "github_pat_xxxxxxxx"
GITHUB_DATA_REPO = "miteshsharma9999-hash/moneytransfer"
```
3. **Save and reboot the app.** Your data is stored on a separate branch called `ledger-data` in that repo
   (file `ledger_data.json`). It is created automatically, and saving never restarts your app.
        """
    )
    st.info("Why a token? GitHub only lets an app write into a repository if it proves who it is - even for a public repo.")
    if st.button("Continue in TEST mode (data will be erased)"):
        st.session_state["allow_local"] = True
        st.rerun()


def main():
    try:
        get_engine()
    except Exception as e:
        st.error("Could not open your data, so nothing was loaded or overwritten. "
                 "Check the GITHUB_* (or DATABASE_URL) values in your Streamlit Secrets.")
        st.code(str(e) or repr(e))
        st.stop()

    local_only = not using_external_db() and not using_github()
    if local_only and not st.session_state.get("allow_local") and not st.session_state.get("user"):
        setup_required_view()
        return

    user = st.session_state.get("user")
    if not user:
        login_view()
        return

    if local_only:
        st.error("⚠️ TEST MODE: nothing you enter here is saved permanently. It will all be erased when the app "
                 "restarts. Finish the GitHub setup (see Settings) before using real data.")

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
        if using_github() and sync_state()["dirty"]:
            st.error("⚠️ The last save to GitHub failed - your newest changes are not backed up yet. "
                     "Open Settings and press 'Save to GitHub now'. " + sync_state()["error"])

    pages[choice](user)


main()
