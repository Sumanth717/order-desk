"""
ORDER DESK - AI-assisted sales order intake for SAP DE1 (no GUI scripting)

What it is
  A local web application. The user signs in, pastes a customer request (or fills the
  fields), the assistant extracts and checks the VA01 fields, and one button starts the
  keyboard automation in SAP GUI. The app shows every step and the live SAP screen, and
  ends with the new order number and SAP's final screen (the order displayed in VA03).

Start
  python o2c_desk.py                 start the app (creates the first user on first start)
  python o2c_desk.py adduser NAME    add or reset an app user
  Open http://127.0.0.1:8770         (opens automatically)

Security
  - App passwords are stored only as salted PBKDF2 hashes (desk_users.json)
  - The SAP password is typed by the user for every run, kept in memory for the logon
    only, and never written to disk or to a log
  - The server listens on 127.0.0.1 only; production systems are blocked
  - The Claude API key is read from the ANTHROPIC_API_KEY environment variable only

AI
  With ANTHROPIC_API_KEY set, Claude extracts the order from free text and reviews it.
  Without a key (or without credits) a built-in offline assistant does the same job with
  fixed rules, so the app always works.

Rehearse without SAP:  set DESK_SIMULATE=1
Needs o2c_smoketest.py (the proven engine, imported read-only) in the same folder.
Python standard library only.
"""

import base64
import copy
import datetime as dt
import getpass
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from urllib.parse import unquote, urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import o2c_smoketest as eng  # noqa: E402  (read-only use of the proven engine)

PORT = int(os.environ.get("DESK_PORT", "8770"))
SIMULATE = os.environ.get("DESK_SIMULATE") == "1"
AI_MODEL = os.environ.get("DESK_MODEL", "claude-sonnet-5-5")
BASE_CONFIG = os.path.join(HERE, "o2c_config.json")
CFG_PATH = os.path.join(HERE, "desk_config.json")
USERS_PATH = os.path.join(HERE, "desk_users.json")
HISTORY_PATH = os.path.join(HERE, "desk_history_sim.json" if SIMULATE else "desk_history.json")
HTML_PATH = os.path.join(HERE, "desk.html")

ORDER_KEYS = ["order_type", "sales_org", "distr_channel", "division",
              "sold_to", "ship_to", "po_number"]

# Every input of the app and the SAP field it ends up in ("link" to the SAP system)
FIELDS = [
    {"key": "order_type", "label": "Order type", "sap": "VBAK-AUART", "max": 4, "required": True,
     "screen": "VA01, initial screen", "group": "area",
     "help": "Sales document type. YA2O is the spare parts order for third parties."},
    {"key": "sales_org", "label": "Sales organization", "sap": "VBAK-VKORG", "max": 4,
     "required": True, "screen": "VA01, initial screen", "group": "area",
     "help": "The selling company unit. 2770 is the organization used in DE1."},
    {"key": "distr_channel", "label": "Distribution channel", "sap": "VBAK-VTWEG", "max": 2,
     "required": True, "screen": "VA01, initial screen", "group": "area", "help": ""},
    {"key": "division", "label": "Division", "sap": "VBAK-SPART", "max": 2, "required": True,
     "screen": "VA01, initial screen", "group": "area", "help": ""},
    {"key": "sold_to", "label": "Sold-to party", "sap": "KUAGV-KUNNR", "max": 10,
     "required": True, "screen": "VA01, overview header", "group": "partner",
     "help": "Customer number of the company that orders."},
    {"key": "ship_to", "label": "Ship-to party", "sap": "KUWEV-KUNNR", "max": 10,
     "required": False, "screen": "VA01, overview header", "group": "partner",
     "help": "Leave empty to deliver to the sold-to party."},
    {"key": "po_number", "label": "Customer reference (PO number)", "sap": "VBKD-BSTKD",
     "max": 35, "required": True, "screen": "VA01, overview header", "group": "partner",
     "help": "The customer's purchase order number. Used to spot duplicate orders."},
]
ITEM_FIELDS = [
    {"key": "material", "label": "Material", "sap": "RV45A-MABNR", "max": 18},
    {"key": "quantity", "label": "Order quantity", "sap": "RV45A-KWMENG", "max": 13},
]

DESK_DEFAULTS = {
    "systems": [
        {"sid": "DE1", "sysname": "OSC DE1 Development", "client": "200", "role": "Development"},
        {"sid": "PE1", "sysname": "OSC PE1 Production", "client": "200", "role": "Production"},
    ],
    "protected_systems": ["PE1", "PE3"],
    "manual_minutes": 6,
    "logon_timeout": 40,
    "key_delay": 0.6,
    "side_by_side": True,
    "app_width_share": 0.38,
    "max_items": 5,
    "master_data": {
        "sales_areas": [{"sales_org": "2770", "distr_channel": "00", "division": "04"}],
        "order_types": [{"id": "YA2O", "name": "SP Order 3rd. Pty."}],
        "customers": [{"id": "1046414", "name": "LEWRAY INVESTMENTS PTY LTD",
                       "city": "Johannesburg"}],
        "materials": [{"id": "582813", "name": "Guide shoe I14 BFK 16"}],
    },
}

WM_CLOSE, SW_RESTORE, SW_MINIMIZE = 0x0010, 9, 6
IO_LOCK = threading.Lock()


def out(msg):
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# =========================================================================== #
#  Config, users, history
# =========================================================================== #
def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return copy.deepcopy(default)


def write_json(path, data):
    with IO_LOCK:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="ascii") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)


def ensure_config():
    """desk_config.json is this app's own copy - the engine's o2c_config.json is never changed."""
    if os.path.exists(CFG_PATH):
        return
    if not os.path.exists(BASE_CONFIG):
        sys.exit("o2c_config.json not found - keep Order Desk in the same folder as the "
                 "O2C smoke test files.")
    cfg = read_json(BASE_CONFIG, {})
    cfg.pop("report", None)
    cfg["evidence_folder"] = os.path.join(HERE, "desk_evidence")
    cfg["desk"] = copy.deepcopy(DESK_DEFAULTS)
    write_json(CFG_PATH, cfg)
    out("Created desk_config.json from o2c_config.json (including the learned keys)")


def load_config():
    cfg = read_json(CFG_PATH, {})
    desk = copy.deepcopy(DESK_DEFAULTS)
    desk.update(cfg.get("desk", {}))
    cfg["desk"] = desk
    return cfg


def hash_password(password, salt=None, rounds=200000):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt), rounds)
    return {"salt": salt, "hash": digest.hex(), "rounds": rounds}


def add_user(name, password, display="", sap_user=""):
    users = read_json(USERS_PATH, {"users": {}})
    rec = hash_password(password)
    rec["display"] = display or name
    rec["sap_user"] = sap_user
    users.setdefault("users", {})[name.lower()] = rec
    write_json(USERS_PATH, users)


def check_user(name, password):
    rec = read_json(USERS_PATH, {"users": {}}).get("users", {}).get(name.lower())
    probe = rec or {"salt": "00" * 16, "hash": "", "rounds": 200000}
    got = hash_password(password, probe["salt"], int(probe.get("rounds", 200000)))["hash"]
    return rec if rec and hmac.compare_digest(got, rec["hash"]) else None


def prompt_new_user(name=""):
    print("")
    print("Create an Order Desk user (this is the app login, not the SAP login).")
    name = name or input("  User name: ").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.-]{3,30}", name or ""):
        sys.exit("User names are 3-30 characters: letters, digits, dot, dash, underscore.")
    display = input("  Full name (shown in the app): ").strip()
    sap_user = input("  SAP user name (pre-filled at the SAP sign-in, optional): ").strip()
    while True:
        p1 = getpass.getpass("  App password (min 8 characters, typing is hidden): ")
        if len(p1) < 8:
            print("  Too short.")
            continue
        if p1 == getpass.getpass("  Repeat the password: "):
            break
        print("  The passwords are different.")
    add_user(name, p1, display, sap_user)
    print(f"  User '{name}' saved.")
    print("")


def history():
    return read_json(HISTORY_PATH, {"runs": []}).get("runs", [])


def add_history(rec):
    data = read_json(HISTORY_PATH, {"runs": []})
    data.setdefault("runs", []).insert(0, rec)
    data["runs"] = data["runs"][:300]
    write_json(HISTORY_PATH, data)


def stats(cfg):
    runs = [r for r in history() if r.get("status") == "PASS" and r.get("order_number")]
    manual = float(cfg["desk"].get("manual_minutes", 6)) * 60
    secs = [float(r.get("seconds", 0)) for r in runs]
    return {"orders": len(runs),
            "avg_seconds": round(sum(secs) / len(secs)) if secs else 0,
            "saved_minutes": round(sum(max(0.0, manual - s) for s in secs) / 60),
            "manual_minutes": cfg["desk"].get("manual_minutes", 6)}


# =========================================================================== #
#  Sessions (app login)
# =========================================================================== #
SESSIONS, FAILS = {}, {}
SESSION_HOURS, MAX_FAILS, LOCK_SECONDS = 8, 5, 300


def login(name, password):
    name = (name or "").strip().lower()
    f = FAILS.get(name, {"n": 0, "until": 0})
    if f["until"] > time.time():
        mins = int((f["until"] - time.time()) / 60) + 1
        return None, f"Too many wrong attempts. Try again in {mins} minute(s)."
    rec = check_user(name, password or "")
    if not rec:
        f["n"] += 1
        if f["n"] >= MAX_FAILS:
            f = {"n": 0, "until": time.time() + LOCK_SECONDS}
        FAILS[name] = f
        return None, "User name or password is not correct."
    FAILS.pop(name, None)
    token = secrets.token_urlsafe(32)
    SESSIONS[token] = {"user": name, "display": rec.get("display") or name,
                       "sap_user": rec.get("sap_user", ""),
                       "exp": time.time() + SESSION_HOURS * 3600}
    return token, ""


def session_of(handler):
    c = SimpleCookie(handler.headers.get("Cookie", ""))
    tok = c["desk_session"].value if "desk_session" in c else ""
    s = SESSIONS.get(tok)
    if s and s["exp"] > time.time():
        return tok, s
    SESSIONS.pop(tok, None)
    return "", None


# =========================================================================== #
#  Assistant: extraction and checks (Claude when available, fixed rules otherwise)
# =========================================================================== #
def ai_key():
    return os.environ.get("ANTHROPIC_API_KEY", "").strip()


def claude(prompt, image_png=None, max_tokens=900):
    """Returns (text, error). The key comes from the environment only."""
    key = ai_key()
    if not key:
        return "", "No API key configured"
    content = []
    if image_png:
        content.append({"type": "image", "source": {
            "type": "base64", "media_type": "image/png",
            "data": base64.b64encode(image_png).decode("ascii")}})
    content.append({"type": "text", "text": prompt})
    body = json.dumps({"model": AI_MODEL, "max_tokens": max_tokens,
                       "messages": [{"role": "user", "content": content}]}).encode("utf-8")
    req = urllib.request.Request(
        "https://api.anthropic.com/v1/messages", data=body, method="POST",
        headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                 "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=45) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        raw = e.read()[:400].decode("utf-8", "replace")
        if "credit balance" in raw:
            return "", "The Claude API account has no credits"
        if e.code == 401:
            return "", "The Claude API key was rejected"
        return "", f"Claude API returned HTTP {e.code}"
    except Exception as e:
        return "", f"Claude API not reachable ({type(e).__name__})"
    return "".join(b.get("text", "") for b in data.get("content", [])
                   if b.get("type") == "text"), ""


def json_from(text):
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(0))
    except ValueError:
        return None


def clean_fields(raw):
    fields = {}
    for k in ORDER_KEYS:
        v = raw.get(k)
        if v not in (None, ""):
            v = str(v).strip()
            fields[k] = v.upper() if k == "order_type" else v
    items = []
    if isinstance(raw.get("items"), list):
        for i in raw["items"]:
            if isinstance(i, dict) and str(i.get("material", "")).strip():
                items.append({"material": str(i["material"]).strip(),
                              "quantity": str(i.get("quantity") or "1").strip()})
    return fields, items


def offline_extract(text, md):
    """Fixed rules: finds PO, customer, ship-to, sales area and items in free text."""
    t = " ".join(text.split())
    low = t.lower()
    f, items, notes = {}, [], []
    m = re.search(r"\b(?:p\.?o\.?|purchase order|order ref(?:erence)?|our ref(?:erence)?)"
                  r"(?:\s*(?:no\.?|number|nr\.?))?\s*[:#]?\s*([A-Za-z0-9][A-Za-z0-9/_.-]{2,34})", t, re.I)
    if m and re.search(r"\d", m.group(1)):
        f["po_number"] = m.group(1).rstrip(".,;")
    m = re.search(r"ship[- ]to(?:\s*party)?(?:\s*(?:no\.?|number))?\s*[:#]?\s*(\d{5,10})", t, re.I)
    if m:
        f["ship_to"] = m.group(1)
    m = re.search(r"(?:customer|sold[- ]to(?:\s*party)?|account)(?:\s*(?:no\.?|number))?"
                  r"\s*[:#]?\s*(\d{5,10})", t, re.I)
    if m:
        f["sold_to"] = m.group(1)
    else:
        for c in md.get("customers", []):
            word = c["name"].split()[0].lower()
            if len(word) >= 4 and word in low:
                f["sold_to"] = c["id"]
                notes.append(f"Recognised the customer name: {c['name']} is customer {c['id']}.")
                break
    m = re.search(r"order type\s*[:=]?\s*([A-Za-z0-9]{2,4})\b", t, re.I)
    if m:
        f["order_type"] = m.group(1).upper()
    m = re.search(r"sales org(?:ani[sz]ation)?\.?\s*[:=]?\s*(\d{4})\b", t, re.I)
    if m:
        f["sales_org"] = m.group(1)
    unit = r"(?:x|pcs?\.?|pieces?|units?|ea\.?|nos?\.?|off)"
    seen = set()
    for m in re.finditer(r"(\d{1,6})\s*" + unit + r"\s*(?:of\s+)?(?:the\s+)?"
                         r"(?:material|part|item|article)?\s*(?:no\.?|number)?\s*#?\s*(\d{5,18})\b",
                         t, re.I):
        if m.group(2) not in seen and m.group(2) != f.get("sold_to"):
            seen.add(m.group(2))
            items.append({"material": m.group(2), "quantity": m.group(1)})
    for m in re.finditer(r"(?:material|part|item|article)\s*(?:no\.?|number)?\s*[:#]?\s*(\d{5,18})\b"
                         r"[^.;\n]{0,30}?(?:qty|quantity|x)\s*[:=]?\s*(\d{1,6})", t, re.I):
        if m.group(1) not in seen:
            seen.add(m.group(1))
            items.append({"material": m.group(1), "quantity": m.group(2)})
    for mat in md.get("materials", []):
        if mat["id"] in seen:
            continue
        words = mat["name"].lower().split()
        name = " ".join(words[:2])
        pos = low.find(name)
        if pos < 0:
            continue
        before = t[max(0, pos - 30):pos]
        q = re.search(r"(\d{1,6})\s*" + unit + r"?\s*(?:of\s+)?(?:the\s+|new\s+)*$", before, re.I)
        items.append({"material": mat["id"], "quantity": q.group(1) if q else "1"})
        seen.add(mat["id"])
        notes.append(f"Recognised the part name: \"{mat['name']}\" is material {mat['id']}.")
    if not f and not items:
        notes.append("Nothing recognisable found. Mention a PO number, a customer and "
                     "the parts with quantities.")
    return f, items, notes


def extract(text, cfg):
    md = cfg["desk"]["master_data"]
    text = (text or "").strip()
    if not text:
        return {"error": "Paste the customer request or describe the order first."}
    engine, notes, fields, items, ai_error = "offline", [], {}, [], ""
    if ai_key():
        prompt = (
            "You prepare SAP sales orders (transaction VA01) from customer requests.\n"
            "Known master data of the SAP system (use it to resolve names to numbers):\n"
            + json.dumps(md) + "\n\n"
            "Extract the order from the request below. Reply with ONE JSON object only:\n"
            '{"order_type":"","sales_org":"","distr_channel":"","division":"","sold_to":"",'
            '"ship_to":"","po_number":"","items":[{"material":"","quantity":""}],'
            '"notes":["short remarks for the clerk"]}\n'
            "Rules: all values are strings. Leave a value empty when the request does not state "
            "it and it cannot be resolved from the master data. Never invent numbers. Put "
            "anything unclear, contradictory or missing into notes (max 4, one sentence each).\n\n"
            "Request:\n" + text[:6000])
        reply, ai_error = claude(prompt)
        raw = json_from(reply) if not ai_error else None
        if raw is not None:
            fields, items = clean_fields(raw)
            notes = [str(n)[:240] for n in raw.get("notes", []) if str(n).strip()][:4]
            engine = "claude"
        elif not ai_error:
            ai_error = "Claude's reply could not be read"
    if engine == "offline":
        fields, items, notes = offline_extract(text, md)
        if ai_error:
            notes.insert(0, f"{ai_error} - the built-in assistant was used instead.")
    return {"fields": fields, "items": items, "notes": notes, "engine": engine}


def lookup(rows, key):
    return next((r for r in rows if str(r.get("id", "")).upper() == str(key).upper()), None)


def local_checks(order, cfg):
    """Deterministic pre-flight rules. Every finding names the app field it belongs to."""
    md, issues = cfg["desk"]["master_data"], []

    def add(level, field, title, text=""):
        issues.append({"level": level, "field": field, "title": title, "text": text,
                       "source": "rules"})

    val = {k: str(order.get(k, "") or "").strip() for k in ORDER_KEYS}
    for fdef in FIELDS:
        k, v = fdef["key"], val[fdef["key"]]
        if fdef["required"] and not v:
            add("error", k, f"{fdef['label']} is missing",
                f"SAP field {fdef['sap']} is mandatory for this order.")
        elif len(v) > fdef["max"]:
            add("error", k, f"{fdef['label']} is too long",
                f"{fdef['sap']} holds {fdef['max']} characters at most.")
        elif v and not all(32 <= ord(ch) < 127 for ch in v):
            add("error", k, f"{fdef['label']} contains special characters",
                "Use plain letters, digits and punctuation only.")
    if val["order_type"]:
        ot = lookup(md.get("order_types", []), val["order_type"])
        if ot:
            add("ok", "order_type", f"Order type {ot['id']} is {ot['name']}")
        elif not re.fullmatch(r"[A-Za-z0-9]{2,4}", val["order_type"]):
            add("error", "order_type", "Order type has an invalid format",
                "Order types have 2 to 4 letters or digits.")
        else:
            add("warn", "order_type", f"Order type {val['order_type']} is not proven in DE1",
                "The automation was calibrated with YA2O. Another type can show other screens.")
    if val["sales_org"] and val["distr_channel"] and val["division"]:
        area = f"{val['sales_org']}/{val['distr_channel']}/{val['division']}"
        if any(a["sales_org"] == val["sales_org"] and a["distr_channel"] == val["distr_channel"]
               and a["division"] == val["division"] for a in md.get("sales_areas", [])):
            add("ok", "sales_org", f"Sales area {area} is valid in DE1")
        else:
            add("warn", "sales_org", f"Sales area {area} is not in the verified list",
                "SAP rejects an order type that is not assigned to the sales area.")
    for k in ("sold_to", "ship_to"):
        v = val[k]
        if not v:
            continue
        label = "Sold-to party" if k == "sold_to" else "Ship-to party"
        if not re.fullmatch(r"\d{1,10}", v):
            add("error", k, f"{label} must be a customer number", "Digits only, up to 10.")
            continue
        c = lookup(md.get("customers", []), v)
        if c:
            add("ok", k, f"{label} {v} is {c['name']}", c.get("city", ""))
        else:
            add("warn", k, f"{label} {v} is not in the verified customer list",
                "SAP checks the number when the order is created; an unknown customer stops the run.")
    if val["po_number"]:
        dup = next((r for r in history() if r.get("status") == "PASS" and r.get("order_number")
                    and str(r.get("po_number", "")).lower() == val["po_number"].lower()
                    and str(r.get("sold_to", "")) == val["sold_to"]), None)
        if dup:
            add("warn", "po_number", "This PO number was already used",
                f"Order {dup['order_number']} was created for it on {dup.get('date', '')}. "
                "Starting again creates a second order.")
        else:
            add("ok", "po_number", "PO number has not been used here before")
    items = [i for i in order.get("items", []) if isinstance(i, dict)
             and (str(i.get("material", "")).strip() or str(i.get("quantity", "")).strip())]
    if not items:
        add("error", "items", "Add at least one item", "An order needs a material and a quantity.")
    seen = set()
    for n, it in enumerate(items, start=1):
        mat, qty = str(it.get("material", "")).strip(), str(it.get("quantity", "")).strip()
        ref = f"item{n}"
        if not mat:
            add("error", ref, f"Item {n} has no material")
        elif len(mat) > 18 or not re.fullmatch(r"[A-Za-z0-9._/-]+", mat):
            add("error", ref, f"Item {n}: material number has an invalid format",
                "RV45A-MABNR takes up to 18 letters or digits.")
        else:
            m = lookup(md.get("materials", []), mat)
            if m:
                add("ok", ref, f"Item {n}: material {mat} is {m['name']}")
            else:
                add("warn", ref, f"Item {n}: material {mat} is not in the verified list",
                    "SAP checks the material when the item is entered.")
            if mat.upper() in seen:
                add("warn", ref, f"Item {n}: material {mat} appears twice",
                    "Combine the lines unless two lines are intended.")
            seen.add(mat.upper())
        try:
            q = float(qty.replace(",", "."))
            if q <= 0:
                raise ValueError
            if q > 999:
                add("warn", ref, f"Item {n}: quantity {qty} is unusually high",
                    "Check the quantity against the request.")
        except ValueError:
            add("error", ref, f"Item {n}: quantity must be a number above zero")
    limit = int(cfg["desk"].get("max_items", 5))
    if len(items) > limit:
        add("error", "items", f"At most {limit} items per order in this version")
    elif len(items) > 1:
        add("warn", "items", "More than one item",
            "The DE1 calibration run used one item. Watch the first multi-item run.")
    return issues


def ai_review(order, text, cfg):
    """Claude compares the request text with the fields. Returns (issues, error)."""
    prompt = (
        "You review an SAP sales order (VA01) before it is created by an automation.\n"
        "Compare the customer's request with the entered fields and the master data.\n"
        "Report only real problems: values that contradict the request, things the request "
        "asks for that the fields do not cover (delivery date, address, pricing, notes), "
        "ambiguous quantities or references. Do not repeat format checks.\n"
        'Reply with ONE JSON object only: {"issues":[{"level":"warn|error|ok","field":"'
        'one of order_type,sales_org,distr_channel,division,sold_to,ship_to,po_number,items,'
        'general","title":"max 10 words","text":"one sentence"}]} with at most 5 issues. '
        "If everything matches, return one ok issue with field general.\n\n"
        "Master data: " + json.dumps(cfg["desk"]["master_data"]) + "\n"
        "Entered fields: " + json.dumps(order) + "\n"
        "Customer request:\n" + ((text or "").strip()[:6000] or "(no text given)"))
    reply, err = claude(prompt, max_tokens=700)
    if err:
        return [], err
    raw = json_from(reply) or {}
    result = []
    for i in raw.get("issues", [])[:5]:
        if isinstance(i, dict) and i.get("title"):
            lvl = i.get("level") if i.get("level") in ("ok", "warn", "error") else "warn"
            result.append({"level": lvl, "field": str(i.get("field", "general")),
                           "title": str(i["title"])[:120], "text": str(i.get("text", ""))[:300],
                           "source": "claude"})
    return result, ""


def explain_failure(step_name, detail, title):
    d, s = (detail or "").lower(), (step_name or "").lower()
    if "sign in" in s or "logon" in d:
        return ("SAP did not reach the start screen. The usual reasons are a wrong password, "
                "a locked user, a password that must be changed, or a pop-up about another "
                "active logon. Sign in to SAP once by hand to see the message, then start again. "
                "Mind that several wrong passwords lock the SAP user.")
    if "not accepted" in d or "initial screen" in d:
        return ("SAP rejected the order type or sales area on the first VA01 screen. Check "
                "that the order type is allowed for this sales organization, distribution "
                "channel and division.")
    if "previous order" in d or "not saved" in d:
        return ("The order was not saved, so VA03 still showed the older order. SAP stopped "
                "at a message or pop-up that this version does not know yet - the screenshot "
                "of the save step shows it.")
    if "timed out" in d:
        return (f"SAP stayed on the screen \"{title}\" and did not continue. Most often a "
                "value was rejected (unknown customer or material) or a new pop-up appeared. "
                "The screenshot shows the message in the status bar.")
    if "front" in d:
        return ("Another window took the keyboard focus while the automation was typing. "
                "Start again and keep hands off the mouse and keyboard until it finishes.")
    return "The step did not finish as expected. The screenshot shows where SAP stopped."


# =========================================================================== #
#  Automation run (real SAP) with live status
# =========================================================================== #
PLAN = [
    {"name": "Sign in to SAP", "what": "Open SAP Logon, pass your user and password, wait for the start screen"},
    {"name": "Open VA01 and set the order type", "what": "Transaction VA01: order type and sales area"},
    {"name": "Enter customer, PO and items", "what": "Sold-to party, customer reference, materials and quantities"},
    {"name": "Save the order", "what": "Save and confirm SAP's follow-up screens"},
    {"name": "Verify the order in VA03", "what": "Open the new order and read its number from SAP"},
]

if eng.IS_WIN:                       # one GDI capture at a time (step shots + live view)
    _CAPTURE_LOCK = threading.Lock()
    _capture_raw = eng.capture_window

    def _capture_locked(hwnd, path):
        with _CAPTURE_LOCK:
            _capture_raw(hwnd, path)

    eng.capture_window = _capture_locked


class RunBase:
    def init_status(self, meta):
        self.meta = meta
        self.current = None
        self.state = "running"            # running | done | failed
        self.message = "Starting"
        self.overall = ""
        self.t0 = time.time()
        self.seconds = 0
        self.live_seq = 0
        self.live_title = ""
        self.explanation = ""
        self.ai_summary = ""
        self.ai_screen = None

    def conclude(self):
        failed = next((x for x in self.steps if x["status"] == "FAIL"), None)
        dry = bool(self.a.dry_run)
        self.overall = "FAIL" if failed or not self.steps else "PASS"
        self.seconds = round(time.time() - self.t0)
        if failed:
            self.state = "failed"
            self.message = f"Stopped at step {failed['no']}: {failed['name']}"
            self.explanation = explain_failure(failed["name"], failed.get("detail", ""),
                                               failed.get("title", ""))
        else:
            self.state = "done"
            self.message = ("Trial run finished - nothing was saved" if dry
                            else f"Sales order {self.order_number} created")
        o = self.cfg["va01"]["order"]
        add_history({
            "id": self.run_id, "date": dt.datetime.now().strftime("%d.%m.%Y %H:%M"),
            "app_user": self.meta.get("app_user", ""), "sap_user": self.cfg["system"]["user"],
            "system": self.cfg["system"]["sid"], "status": self.overall,
            "order_number": self.order_number if not dry else "",
            "po_number": o.get("po_number", ""), "sold_to": o.get("sold_to", ""),
            "items": o.get("items", []), "seconds": self.seconds, "dry_run": dry,
            "failed_step": failed["name"] if failed else "",
            "evidence": os.path.basename(self.outdir) if getattr(self, "outdir", "") else ""})


class DeskRun(RunBase, eng.SmokeTest):
    def __init__(self, cfg, args, password, meta):
        eng.SmokeTest.__init__(self, cfg, args)
        self.init_status(meta)
        self.password = password
        self.browser_hwnd = meta.get("browser_hwnd")

    def step(self, name, func):
        self.current = {"no": len(self.steps) + 1, "name": name, "started": time.time()}
        self.message = name
        try:
            return eng.SmokeTest.step(self, name, func)
        finally:
            self.current = None

    # ---- step 1: the SAP logon is the credential check ---------------------
    def logon(self):
        s, desk = self.cfg["system"], self.cfg["desk"]
        exe = next((p for p in eng.SAPSHCUT_CANDIDATES if os.path.exists(p)), None)
        if not exe:
            raise RuntimeError("sapshcut.exe not found on this PC (SAP GUI installation)")
        if not self.password:
            raise RuntimeError("No SAP password entered")
        side = bool(self.meta.get("side_by_side"))
        cmd = (f'"{exe}" -system={s["sid"]} -sysname="{s["sysname"]}" -client={s["client"]} '
               f'-user={s["user"]} -language={s.get("language", "EN")}')
        cmd += "" if side else " -maxgui"
        cmd += f' -pw="{self.password}"' if '"' not in self.password else f" -pw={self.password}"
        before = set(eng.sap_windows())
        eng.subprocess.Popen(cmd)
        self.password = None                 # forget the password immediately
        cmd = None
        self.hwnd = eng.wait_until(
            lambda: next((h for h in eng.sap_windows() if h not in before), None),
            40, "the SAP window to open")
        threading.Thread(target=self.live_loop, daemon=True).start()
        end = time.time() + float(desk.get("logon_timeout", 40))
        while time.time() < end:
            if eng.window_title(self.hwnd).startswith("SAP Easy Access"):
                time.sleep(0.8)
                if side:
                    self.arrange()
                return f"SAP accepted the sign-in: {s['sid']}, client {s['client']}, user {s['user']}"
            time.sleep(0.5)
        raise RuntimeError("SAP logon was not accepted (wrong user or password, locked user, "
                           "password change required, or a logon pop-up)")

    def arrange(self):
        """Put this app on the left and SAP on the right so both are visible."""
        try:
            u, wt, ct = eng.user32, eng.wt, eng.ctypes
            area = wt.RECT()
            u.SystemParametersInfoW(0x0030, 0, ct.byref(area), 0)       # SPI_GETWORKAREA
            w, h = area.right - area.left, area.bottom - area.top
            share = min(0.5, max(0.25, float(self.cfg["desk"].get("app_width_share", 0.38))))
            bw = int(w * share)
            b = self.browser_hwnd
            if b and u.IsWindow(b) and eng.window_class(b) != eng.SAP_CLASS:
                u.ShowWindow(b, SW_RESTORE)
                u.SetWindowPos(b, 0, area.left, area.top, bw, h, 0x0004 | 0x0010)
            u.ShowWindow(self.hwnd, SW_RESTORE)
            u.SetWindowPos(self.hwnd, 0, area.left + bw, area.top, w - bw, h, 0x0004)
            time.sleep(1.0)
        except Exception as e:
            eng.log(f"         (window arrangement skipped: {e})")

    def live_loop(self):
        """Copy the SAP window into live.png about every 1.5 s for the browser."""
        tmp = os.path.join(self.outdir, "live_tmp.png")
        dst = os.path.join(self.outdir, "live.png")
        while self.state == "running":
            try:
                self.live_title = eng.window_title(self.hwnd)
                eng.capture_window(self.hwnd, tmp)
                os.replace(tmp, dst)
                self.live_seq += 1
            except Exception:
                pass
            time.sleep(1.5)

    # ---- step 4: save, including SAP's follow-up screens --------------------
    def va01_save(self):
        """Ctrl+S, then deal with every screen SAP shows until VA01's initial screen is back.

        Screens are told apart by the window title:
          Availability Overview  -> F3 (back to the Availability Control screen)
          Availability Control   -> ENTER, then F3 if ENTER did not leave it (keys configurable:
                                    desk.availability_keys in desk_config.json)
          Save Incomplete Document pop-up -> the configured keys (Save)
          the order overview again -> Ctrl+S again (at most 4 saves)
        Every screen change is recorded, so a stop says exactly where SAP stayed.
        """
        v, desk = self.cfg["va01"], self.cfg.get("desk", {})
        initial = v["initial_screen_title"].lower()
        popup = v.get("save_popup_title", "Incomplete").lower()
        popup_keys = v.get("save_popup_keys", [{"key": "TAB", "mods": ["SHIFT"]}, {"key": "ENTER"}])
        avail_keys = desk.get("availability_keys", [[{"key": "ENTER"}], [{"key": "F3"}]])
        limit = float(desk.get("save_timeout", 120))
        trail, tried = [], {}

        def kind(title):
            t = title.lower()
            if initial in t:
                return "initial"
            if "availability overview" in t:
                return "avail_overview"
            if "availability" in t:
                return "avail_control"
            if "overview" in t:
                return "order"
            return "other"

        def keys(seq):
            eng.focus(self.hwnd)
            for st in seq:
                eng.press(st["key"], *st.get("mods", []))
                time.sleep(0.5)

        def note(text):
            if not trail or trail[-1] != text:
                trail.append(text)
                eng.log(f"         {text}")

        def settle(old, wait=6):
            end = time.time() + wait
            while time.time() < end and eng.window_title(self.hwnd) == old:
                time.sleep(0.4)
            time.sleep(0.6)

        saves, popups, t0 = 0, 0, time.time()
        while time.time() - t0 < limit:
            title = eng.window_title(self.hwnd)
            k = kind(title)
            fg = eng.user32.GetForegroundWindow()
            fg_title = eng.window_title(fg) if fg else ""
            if k == "initial" and saves:
                time.sleep(0.8)
                done = [x for x in trail if not x.startswith("screen:")]
                return "Order saved - SAP returned to the VA01 initial screen" + (f" ({'; '.join(done)})" if done else "")
            if fg and fg != self.hwnd and popup in fg_title.lower():
                if popups >= 3:
                    raise RuntimeError(f"The pop-up '{fg_title}' stays open after Save was pressed 3 times")
                time.sleep(0.5)
                note("Save Incomplete Document: Save")
                for st in popup_keys:
                    eng.press(st["key"], *st.get("mods", []))
                    time.sleep(0.4)
                popups += 1
                time.sleep(1.5)
                continue
            if k == "avail_overview":
                note("Availability Overview: F3 back")
                keys([{"key": "F3"}])
                settle(title)
                continue
            if k == "avail_control":
                n = tried.get("avail", 0)
                if n >= 2 * len(avail_keys):
                    raise RuntimeError("SAP stays on the Availability Control screen. Set the keys that leave it in "
                                       "desk_config.json, desk.availability_keys")
                seq = avail_keys[n % len(avail_keys)]
                tried["avail"] = n + 1
                note("Availability Control: " + "+".join(st["key"] for st in seq))
                keys(seq)
                settle(title)
                continue
            if k in ("order", "initial") or (k == "other" and saves == 0):
                if saves >= 4:
                    raise RuntimeError(f"Save was pressed 4 times and SAP stays on '{title}'")
                note(f"screen: {title} -> Ctrl+S")
                keys([{"key": "S", "mods": ["CTRL"]}])
                saves += 1
                settle(title, 8)
                continue
            note(f"screen: {title}")
            time.sleep(0.5)
        raise TimeoutError(f"Order not saved within {int(limit)}s. Screens: " + " > ".join(trail[-6:]))

    def va03_verify(self):
        detail = eng.SmokeTest.va03_verify(self)
        if self.order_number in self.meta.get("known_orders", ()):
            raise RuntimeError(f"VA03 shows order {self.order_number}, which already existed "
                               "before this run - the new order was not saved")
        return detail

    def execute(self):
        self.values = eng.Values({k: str(x) for k, x in self.cfg["va01"]["order"].items()
                                  if not isinstance(x, list)})
        try:
            if not self.step(PLAN[0]["name"], self.logon):
                if self.hwnd:
                    eng.user32.PostMessageW(self.hwnd, WM_CLOSE, 0, 0)
                return
            ok = self.step(PLAN[1]["name"], self.va01_initial)
            ok = ok and self.step(PLAN[2]["name"], self.va01_fill)
            if self.a.dry_run:
                self.skip(PLAN[3]["name"], "trial run - nothing is saved")
                self.skip(PLAN[4]["name"], "trial run - nothing is saved")
            elif ok:
                if self.step(PLAN[3]["name"], self.va01_save):
                    self.step(PLAN[4]["name"], self.va03_verify)
                else:
                    self.skip(PLAN[4]["name"], "the order was not saved")
            else:
                self.skip(PLAN[3]["name"], "an earlier step failed")
                self.skip(PLAN[4]["name"], "an earlier step failed")
        except Exception as e:
            self.steps.append({"no": len(self.steps) + 1, "name": "Unexpected error",
                               "time": time.strftime("%H:%M:%S"), "status": "FAIL",
                               "detail": str(e), "title": "", "duration": 0.0, "screenshot": ""})
        finally:
            self.password = None
            try:
                self.finish()                # engine's HTML evidence report
            except Exception as e:
                eng.log(f"         (evidence report not written: {e})")
            self.conclude()
            self.ai_after()
            self.to_front()

    def ai_after(self):
        if self.overall != "PASS" or self.a.dry_run or not ai_key():
            return
        o = self.cfg["va01"]["order"]
        if self.meta.get("ai_screens"):
            try:
                shot = next(s["screenshot"] for s in reversed(self.steps) if s.get("screenshot"))
                with open(os.path.join(self.outdir, shot), "rb") as f:
                    png = f.read()
                reply, err = claude(
                    "This is a screenshot of SAP GUI showing a sales order in VA03. Reply with "
                    'ONE JSON object only: {"order_number":"","sold_to":"","po_number":"",'
                    '"first_material":"","remarks":"one sentence"} using what is visible.',
                    image_png=png, max_tokens=300)
                raw = json_from(reply) if not err else None
                if raw:
                    seen = {k: str(raw.get(k, "")) for k in
                            ("order_number", "sold_to", "po_number", "first_material", "remarks")}
                    seen["matches"] = (seen["order_number"] == str(self.order_number)
                                       and (not seen["sold_to"] or seen["sold_to"].lstrip("0")
                                            == str(o.get("sold_to", "")).lstrip("0")))
                    self.ai_screen = seen
            except Exception:
                pass
        reply, err = claude(
            "Write two plain sentences for a business user that confirm this SAP sales order "
            "was created by an automation. No greeting, no markdown. Facts: "
            + json.dumps({"order": self.order_number, "system": self.cfg["system"]["sid"],
                          "sold_to": o.get("sold_to"), "po": o.get("po_number"),
                          "items": o.get("items"), "seconds": self.seconds}), max_tokens=160)
        if not err:
            self.ai_summary = reply.strip()[:500]

    def to_front(self):
        try:
            if not self.meta.get("side_by_side") and self.hwnd:
                eng.user32.ShowWindow(self.hwnd, SW_MINIMIZE)
            elif self.browser_hwnd:
                eng.user32.SetForegroundWindow(self.browser_hwnd)
        except Exception:
            pass


class SimulatedRun(RunBase):
    """Rehearsal without SAP (DESK_SIMULATE=1). SAP password 'wrong' shows a failed sign-in."""

    def __init__(self, cfg, args, password, meta):
        self.cfg, self.a = cfg, args
        self.steps, self.order_number, self.hwnd = [], "", None
        self.run_id = time.strftime("%Y%m%d_%H%M%S")
        self.outdir = ""
        self.fail_at = 1 if password == "wrong" else 0
        if "FAIL" in str(cfg["va01"]["order"].get("po_number", "")).upper():
            self.fail_at = 4
        self.init_status(meta)

    def execute(self):
        o, s = self.cfg["va01"]["order"], self.cfg["system"]
        last = str(self.cfg["va01"].get("last_order_number", "880000067"))
        number = str(int(last) + 1 + len(history())) if last.isdigit() else "880000100"
        mats = ", ".join(f"{i['material']} x {i['quantity']}" for i in o.get("items", []))
        script = [
            (3.0, "SAP Easy Access", f"SAP accepted the sign-in: {s['sid']}, client {s['client']}, user {s['user']}"),
            (2.5, "Create SP Order 3rd. Pty.: Overview",
             f"Type {o['order_type']}, sales area {o['sales_org']}/{o['distr_channel']}/{o['division']}"),
            (3.5, "Create SP Order 3rd. Pty.: Overview",
             f"Sold-to {o['sold_to']}, PO {o['po_number']}, items: {mats} | handled: Availability Control x1"),
            (2.5, "Create SP Order 3rd. Pty.: Overview", "Save confirmed - order number is verified in VA03"),
            (2.5, f"Display SP Order 3rd. Pty. {number}: Overview",
             f"New order {number} found and displayed in VA03 (previous run: {last})"),
        ]
        fails = {1: "SAP logon was not accepted (wrong user or password, locked user, "
                    "password change required, or a logon pop-up)",
                 4: "Timed out after 60s waiting for the order to be saved"}
        stop = False
        for i, (secs, title, detail) in enumerate(script, start=1):
            name = PLAN[i - 1]["name"]
            if stop or (self.a.dry_run and i >= 4):
                self.steps.append({"no": i, "name": name, "time": time.strftime("%H:%M:%S"),
                                   "status": "SKIPPED", "title": "", "duration": 0.0,
                                   "screenshot": "", "detail": "an earlier step failed" if stop
                                   else "trial run - nothing is saved"})
                continue
            self.current = {"no": i, "name": name, "started": time.time()}
            self.message = name
            self.live_title = "SAP Logon" if i == 1 else self.live_title
            time.sleep(secs * 0.55)
            self.live_title = title
            time.sleep(secs * 0.45)
            status = "FAIL" if self.fail_at == i else "PASS"
            self.steps.append({"no": i, "name": name, "time": time.strftime("%H:%M:%S"),
                               "status": status, "detail": fails[i] if status == "FAIL" else detail,
                               "title": title, "duration": secs, "screenshot": ""})
            self.current = None
            stop = status == "FAIL"
            if i == 5 and status == "PASS":
                self.order_number = number
        self.conclude()


RUN = {"run": None}
RUN_LOCK = threading.Lock()


def build_run_config(payload, cfg):
    desk = cfg["desk"]
    sysp = payload.get("system", {})
    sid = str(sysp.get("sid", "")).strip().upper()
    match = next((x for x in desk["systems"] if x["sid"].upper() == sid), None)
    if not match:
        raise ValueError(f"Unknown system {sid or '(empty)'}")
    if sid in [p.upper() for p in desk["protected_systems"]]:
        raise ValueError(f"{sid} is a production system. Order Desk only runs in development.")
    user = str(sysp.get("user", "")).strip()
    client = str(sysp.get("client", "")).strip() or match["client"]
    if not re.fullmatch(r"[A-Za-z0-9_]{1,12}", user):
        raise ValueError("Enter your SAP user name")
    if not re.fullmatch(r"\d{3}", client):
        raise ValueError("The client has three digits")
    cfg["system"] = {"sid": sid, "sysname": match["sysname"], "client": client,
                     "user": user, "language": "EN"}
    order = payload.get("order", {})
    errors = [i for i in local_checks(order, cfg) if i["level"] == "error"]
    if errors:
        raise ValueError("The order has open errors: " + errors[0]["title"])
    tgt = cfg["va01"]["order"]
    for k in ORDER_KEYS:
        tgt[k] = str(order.get(k, "") or "").strip()
    tgt["order_type"] = tgt["order_type"].upper()
    tgt["items"] = [{"material": str(i.get("material", "")).strip(),
                     "quantity": str(i.get("quantity", "")).strip().replace(",", ".")}
                    for i in order.get("items", []) if str(i.get("material", "")).strip()]
    return cfg


def known_orders():
    """Order numbers that existed before this run (from all tool configs in the folder)."""
    nums = set()
    for name in ("o2c_config.json", "o2c_ai_config.json", "desk_config.json"):
        n = str(read_json(os.path.join(HERE, name), {}).get("va01", {}).get("last_order_number", ""))
        if n:
            nums.add(n)
    return nums


def start_run(payload, session):
    with RUN_LOCK:
        cur = RUN["run"]
        if cur and cur.state == "running":
            raise RuntimeError("A run is already in progress")
        cfg = build_run_config(payload, load_config())
        password = str(payload.get("password", ""))
        payload["password"] = ""
        if not password:
            raise ValueError("Enter your SAP password")
        opts = payload.get("options", {})
        meta = {"app_user": session["user"], "known_orders": known_orders(),
                "side_by_side": bool(opts.get("side_by_side")),
                "ai_screens": bool(opts.get("ai_screens")), "browser_hwnd": None}
        if not SIMULATE:
            if not eng.IS_WIN:
                raise RuntimeError("The SAP automation runs on Windows only "
                                   "(set DESK_SIMULATE=1 to rehearse)")
            if eng.sap_windows():
                raise RuntimeError("Close all SAP windows first. Order Desk signs in itself "
                                   "and must not type into another session.")
            fg = eng.user32.GetForegroundWindow()
            meta["browser_hwnd"] = fg if fg and eng.window_class(fg) != eng.SAP_CLASS else None
        args = SimpleNamespace(step=False, dry_run=bool(opts.get("dry_run")),
                               use_open_session=False, fresh_logon=True, logoff=False,
                               no_open=True, timeout=60, sapshcut=None, config=CFG_PATH,
                               key_delay=float(cfg["desk"].get("key_delay", 0.6)))
        run = (SimulatedRun if SIMULATE else DeskRun)(cfg, args, password, meta)
        password = None
        RUN["run"] = run
        threading.Thread(target=run.execute, daemon=True).start()


def run_status():
    r = RUN["run"]
    if not r:
        return {"state": "idle"}
    run_dir = os.path.basename(r.outdir) if r.outdir else ""

    def url(name):
        return f"/evidence/{run_dir}/{name}" if name and run_dir else ""

    steps = [{"no": s["no"], "name": s["name"], "time": s["time"], "status": s["status"],
              "detail": s.get("detail", ""), "title": s.get("title", ""),
              "duration": round(s.get("duration", 0.0), 1),
              "screenshot": url(s.get("screenshot", ""))} for s in r.steps]
    final = next((s["screenshot"] for s in reversed(steps) if s["screenshot"]), "")
    done = r.state != "running"
    report = url("report.html") if done and run_dir and os.path.exists(
        os.path.join(r.outdir, "report.html")) else ""
    cur = dict(r.current, elapsed=round(time.time() - r.current["started"], 1)) if r.current else None
    o = r.cfg["va01"]["order"]
    return {"state": r.state, "message": r.message, "current": cur, "steps": steps,
            "plan": PLAN, "order_number": r.order_number, "overall": r.overall,
            "elapsed": r.seconds if done else round(time.time() - r.t0),
            "live_seq": r.live_seq, "live_title": r.live_title, "final_shot": final,
            "report": report, "explanation": r.explanation, "ai_summary": r.ai_summary,
            "ai_screen": r.ai_screen, "run_id": r.run_id, "dry_run": bool(r.a.dry_run),
            "system": r.cfg["system"], "simulated": SIMULATE,
            "side_by_side": bool(r.meta.get("side_by_side")),
            "order": {k: o.get(k, "") for k in ORDER_KEYS} | {"items": o.get("items", [])}}


def show_order_in_sap():
    """The 'link' from the result page into SAP: bring SAP to the front on the order in VA03."""
    r = RUN["run"]
    if SIMULATE:
        return "Simulation: SAP would now show the order in VA03."
    if not r or r.state == "running" or not r.hwnd or not eng.user32.IsWindow(r.hwnd):
        raise RuntimeError("The SAP window of the last run is not open any more. "
                           "Open VA03 in SAP and enter the order number.")

    def go():
        try:
            eng.user32.ShowWindow(r.hwnd, SW_RESTORE)
            eng.focus(r.hwnd)
            eng.goto_tcode(r.hwnd, "VA03")
            time.sleep(1.2)
            eng.press("ENTER")              # VA03 proposes the order created last
        except Exception as e:
            eng.log(f"         (show order: {e})")

    threading.Thread(target=go, daemon=True).start()
    return "SAP is coming to the front with the order in VA03."


# =========================================================================== #
#  HTTP server (127.0.0.1 only)
# =========================================================================== #
def boot_data(session):
    cfg = load_config()
    o, desk = cfg["va01"]["order"], cfg["desk"]
    protected = [p.upper() for p in desk["protected_systems"]]
    return {
        "user": {"name": session["user"], "display": session["display"],
                 "sap_user": session.get("sap_user") or cfg["system"].get("user", "")},
        "fields": FIELDS, "item_fields": ITEM_FIELDS,
        "defaults": {k: o.get(k, "") for k in ORDER_KEYS},
        "default_items": o.get("items", []),
        "systems": [dict(s, blocked=s["sid"].upper() in protected) for s in desk["systems"]],
        "master_data": desk["master_data"], "max_items": desk.get("max_items", 5),
        "side_by_side": bool(desk.get("side_by_side", True)),
        "ai": {"enabled": bool(ai_key()), "model": AI_MODEL},
        "simulated": SIMULATE, "stats": stats(cfg), "plan": PLAN,
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "OrderDesk/1.0"

    def log_message(self, fmt, *args):        # never log requests or bodies
        pass

    def send_bytes(self, data, ctype, code=200, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, obj, code=200, extra=None):
        self.send_bytes(json.dumps(obj).encode("utf-8"), "application/json", code, extra)

    def body(self):
        n = int(self.headers.get("Content-Length", "0") or 0)
        if n > 200000:
            raise ValueError("Request too large")
        return json.loads(self.rfile.read(n).decode("utf-8") or "{}") if n else {}

    def local_host(self):
        host = (self.headers.get("Host", "") or "").split(":")[0].lower()
        return host in ("127.0.0.1", "localhost")

    def do_GET(self):
        if not self.local_host():
            return self.send_json({"error": "Forbidden"}, 403)
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            with open(HTML_PATH, "rb") as f:
                return self.send_bytes(f.read(), "text/html; charset=utf-8")
        _, s = session_of(self)
        if path == "/api/me":
            if not s:
                return self.send_json({"authenticated": False, "simulated": SIMULATE})
            return self.send_json(dict(boot_data(s), authenticated=True))
        if not s:
            return self.send_json({"error": "Sign in first"}, 401)
        if path == "/api/status":
            return self.send_json(run_status())
        if path == "/api/history":
            return self.send_json({"runs": history()[:100], "stats": stats(load_config())})
        if path == "/api/live":
            r = RUN["run"]
            p = os.path.join(r.outdir, "live.png") if r and r.outdir else ""
            if p and os.path.exists(p):
                with open(p, "rb") as f:
                    return self.send_bytes(f.read(), "image/png")
            return self.send_bytes(b"", "image/png", 204)
        if path.startswith("/evidence/"):
            base = os.path.realpath(load_config().get("evidence_folder", ""))
            target = os.path.realpath(os.path.join(base, unquote(path[len("/evidence/"):])))
            if target.startswith(base + os.sep) and os.path.isfile(target):
                with open(target, "rb") as f:
                    return self.send_bytes(f.read(), mimetypes.guess_type(target)[0]
                                           or "application/octet-stream")
        return self.send_json({"error": "Not found"}, 404)

    def do_POST(self):
        if not self.local_host() or self.headers.get("X-Desk") != "1":
            return self.send_json({"error": "Forbidden"}, 403)
        path = urlparse(self.path).path
        try:
            data = self.body()
        except ValueError:
            return self.send_json({"error": "Bad request"}, 400)
        if path == "/api/login":
            token, err = login(data.get("user"), data.get("password"))
            if not token:
                time.sleep(0.6)
                return self.send_json({"error": err}, 401)
            cookie = f"desk_session={token}; HttpOnly; SameSite=Strict; Path=/"
            return self.send_json({"ok": True}, extra={"Set-Cookie": cookie})
        tok, s = session_of(self)
        if not s:
            return self.send_json({"error": "Sign in first"}, 401)
        try:
            if path == "/api/logout":
                SESSIONS.pop(tok, None)
                return self.send_json({"ok": True}, extra={
                    "Set-Cookie": "desk_session=; Max-Age=0; HttpOnly; SameSite=Strict; Path=/"})
            if path == "/api/extract":
                return self.send_json(extract(data.get("text", ""), load_config()))
            if path == "/api/check":
                cfg = load_config()
                issues = local_checks(data.get("order", {}), cfg)
                engine, note = "rules", ""
                if data.get("ai") and ai_key():
                    more, err = ai_review(data.get("order", {}), data.get("text", ""), cfg)
                    issues += more
                    engine, note = ("rules", err + " - only the fixed rules were applied.") \
                        if err else ("claude", "")
                return self.send_json({"issues": issues, "engine": engine, "note": note})
            if path == "/api/run":
                start_run(data, s)
                return self.send_json({"ok": True})
            if path == "/api/sap/show-order":
                return self.send_json({"ok": True, "message": show_order_in_sap()})
        except (ValueError, RuntimeError) as e:
            return self.send_json({"error": str(e)}, 400)
        except Exception as e:
            return self.send_json({"error": f"Unexpected error: {type(e).__name__}"}, 500)
        return self.send_json({"error": "Not found"}, 404)


def main():
    if len(sys.argv) > 1 and sys.argv[1] == "adduser":
        prompt_new_user(sys.argv[2] if len(sys.argv) > 2 else "")
        return
    ensure_config()
    if SIMULATE and os.environ.get("DESK_TEST_USER"):       # rehearsal/tests only
        n, _, p = os.environ["DESK_TEST_USER"].partition(":")
        add_user(n, p, "Demo User", "palagani")
    if not read_json(USERS_PATH, {"users": {}}).get("users"):
        if not sys.stdin or not sys.stdin.isatty():
            sys.exit("No app user yet. Run:  python o2c_desk.py adduser YOURNAME")
        prompt_new_user()
    if not os.path.exists(HTML_PATH):
        sys.exit("desk.html not found - keep it in the same folder as o2c_desk.py")
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    url = f"http://127.0.0.1:{PORT}"
    out(f"Order Desk is running at {url}   (Ctrl+C stops it)")
    out("Assistant: " + (f"Claude ({AI_MODEL})" if ai_key()
                         else "built-in offline rules (ANTHROPIC_API_KEY is not set)"))
    if SIMULATE:
        out("SIMULATION MODE - SAP is not touched")
    if not os.environ.get("DESK_NO_BROWSER"):
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        out("Stopped")


if __name__ == "__main__":
    main()
