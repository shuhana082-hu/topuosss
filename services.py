"""সব বিজনেস লজিক। টাকা/স্টক বদলানো প্রতিটা কাজ একটা অ্যাটমিক ট্রানজেকশনে হয়।"""
import json
import re
import secrets
from decimal import Decimal, InvalidOperation

import db
from config import settings
from db import now, q, q1, scalar, today, tx

MAX_QTY = 50
OPEN_STATUSES = ("pending", "processing", "review")


class BotError(Exception):
    """ব্যবহারকারীকে দেখানোর মতো বাংলা এরর বার্তা।"""


# ----------------------------------------------------------------- টাকা
def to_cents(v) -> int:
    try:
        d = Decimal(str(v).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        raise BotError("সংখ্যাটি সঠিক নয়")
    return int((d * 100).to_integral_value())


def fmt(c: int) -> str:
    sign = "-" if c < 0 else ""
    c = abs(int(c))
    return f"{sign}{c // 100:,}.{c % 100:02d}"


def money(c: int) -> str:
    return f"{settings.currency}{fmt(c)}"


def new_api_key() -> str:
    return "sk_" + secrets.token_urlsafe(24)


# ----------------------------------------------------------------- ইউজার
def get_user(user_id: int) -> dict | None:
    return q1("SELECT * FROM users WHERE id=?", (user_id,))


def get_user_by_tg(tg_id: int) -> dict | None:
    return q1("SELECT * FROM users WHERE tg_id=?", (tg_id,))


def get_user_by_key(api_key: str) -> dict | None:
    if not api_key:
        return None
    return q1("SELECT * FROM users WHERE api_key=?", (api_key,))


def signup_user(tg_id, name, username, access_hash=None, role=None) -> tuple[dict, bool]:
    """নতুন ইউজার বানায়, থাকলে তথ্য হালনাগাদ করে। role=None দিলে আগের রোল অক্ষুণ্ণ থাকে।"""
    with tx() as c:
        r = c.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,)).fetchone()
        if r is None:
            c.execute(
                "INSERT INTO users(tg_id,access_hash,name,username,role,api_key,created_at)"
                " VALUES(?,?,?,?,?,?,?)",
                (tg_id, access_hash, name or "", username or "", role or "user",
                 new_api_key(), now()),
            )
            created = True
        else:
            created = False
            sql = "UPDATE users SET name=?, username=?, access_hash=COALESCE(?,access_hash)"
            args = [name or "", username or "", access_hash]
            if role:
                sql += ", role=?"
                args.append(role)
            sql += " WHERE tg_id=?"
            args.append(tg_id)
            c.execute(sql, tuple(args))
        row = c.execute("SELECT * FROM users WHERE tg_id=?", (tg_id,)).fetchone()
        return dict(row), created


def touch_user(tg_id, name, username, access_hash) -> None:
    with tx() as c:
        c.execute(
            "UPDATE users SET name=?, username=?, access_hash=COALESCE(?,access_hash)"
            " WHERE tg_id=?",
            (name or "", username or "", access_hash, tg_id),
        )


def create_panel_user(name: str, role: str = "user", tg_id: int | None = None) -> dict:
    if role not in ("user", "reseller"):
        raise BotError("রোল ভুল")
    name = (name or "").strip()
    if not name:
        raise BotError("নাম দিন")
    try:
        with tx() as c:
            cur = c.execute(
                "INSERT INTO users(tg_id,name,role,api_key,created_at) VALUES(?,?,?,?,?)",
                (tg_id, name, role, new_api_key(), now()),
            )
            return dict(c.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone())
    except Exception as e:  # unique tg_id
        if "UNIQUE" in str(e):
            raise BotError("এই Telegram ID আগেই আছে")
        raise


def set_role(user_id: int, role: str) -> None:
    if role not in ("user", "reseller"):
        raise BotError("রোল ভুল")
    with tx() as c:
        c.execute("UPDATE users SET role=? WHERE id=?", (role, user_id))


def set_banned(user_id: int, flag: bool) -> None:
    with tx() as c:
        c.execute("UPDATE users SET banned=? WHERE id=?", (1 if flag else 0, user_id))


def set_note(user_id: int, note: str) -> None:
    with tx() as c:
        c.execute("UPDATE users SET note=? WHERE id=?", (note[:500], user_id))


def regen_api_key(user_id: int) -> str:
    key = new_api_key()
    with tx() as c:
        c.execute("UPDATE users SET api_key=? WHERE id=?", (key, user_id))
    return key


def _apply_balance(c, user_id: int, delta: int, kind: str, ref: str = "", note: str = "") -> int:
    row = c.execute("SELECT balance FROM users WHERE id=?", (user_id,)).fetchone()
    if row is None:
        raise BotError("ইউজার পাওয়া যায়নি")
    nb = row["balance"] + delta
    if nb < 0:
        raise BotError(
            f"ব্যালেন্স যথেষ্ট নয়। আছে {money(row['balance'])}, লাগবে {money(-delta)}"
        )
    c.execute("UPDATE users SET balance=? WHERE id=?", (nb, user_id))
    c.execute(
        "INSERT INTO txns(user_id,kind,amount,balance_after,ref,note,created_at)"
        " VALUES(?,?,?,?,?,?,?)",
        (user_id, kind, delta, nb, ref, note, now()),
    )
    return nb


def admin_adjust(user_id: int, delta: int, note: str = "") -> int:
    if delta == 0:
        raise BotError("পরিমাণ ০ হতে পারে না")
    with tx() as c:
        return _apply_balance(c, user_id, delta, "admin_adjust", "", note[:200])


# ----------------------------------------------------------------- প্যাকেজ
_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_+.-]{0,30}$")


def list_packages(active_only: bool = False, kind: str | None = None) -> list[dict]:
    sql = "SELECT * FROM packages WHERE 1=1"
    args: list = []
    if active_only:
        sql += " AND active=1"
    if kind:
        sql += " AND kind=?"
        args.append(kind)
    sql += " ORDER BY sort, id"
    return q(sql, tuple(args))


def get_package(code: str) -> dict | None:
    return q1("SELECT * FROM packages WHERE lower(code)=lower(?)", (norm_code(code),))


def get_package_by_id(pid: int) -> dict | None:
    return q1("SELECT * FROM packages WHERE id=?", (pid,))


def save_package(data: dict, pkg_id: int | None = None) -> int:
    code = norm_code(data.get("code"))
    if not _CODE_RE.match(code):
        raise BotError("কোড শুধু ইংরেজি ছোট হরফ, সংখ্যা, - বা _ (যেমন uc80, lite)")
    title = (data.get("title") or "").strip()
    if not title:
        raise BotError("নাম দিন")
    kind = data.get("kind")
    if kind not in ("voucher", "shell"):
        raise BotError("ধরন voucher বা shell হতে হবে")
    pu = to_cents(data.get("price_user", 0))
    pr = to_cents(data.get("price_reseller", 0))
    cost = to_cents(data.get("cost", 0))
    if min(pu, pr, cost) < 0:
        raise BotError("দাম ঋণাত্মক হতে পারে না")
    row = (
        code, title, kind, (data.get("category") or "").strip(), pu, pr, cost,
        (data.get("supplier_code") or "").strip(),
        1 if str(data.get("active", "1")) in ("1", "on", "true", "True") else 0,
        int(data.get("sort") or 0),
    )
    try:
        with tx() as c:
            if pkg_id:
                c.execute(
                    "UPDATE packages SET code=?,title=?,kind=?,category=?,price_user=?,"
                    "price_reseller=?,cost=?,supplier_code=?,active=?,sort=? WHERE id=?",
                    row + (pkg_id,),
                )
                return pkg_id
            cur = c.execute(
                "INSERT INTO packages(code,title,kind,category,price_user,price_reseller,"
                "cost,supplier_code,active,sort) VALUES(?,?,?,?,?,?,?,?,?,?)", row,
            )
            return cur.lastrowid
    except BotError:
        raise
    except Exception as e:
        if "UNIQUE" in str(e):
            raise BotError("এই কোডে প্যাকেজ আগেই আছে")
        raise


def import_packages(text: str) -> tuple[int, list[str]]:
    """প্রতি লাইন: code,title,kind,price_user,price_reseller,cost,supplier_code,category"""
    ok, errs = 0, []
    for n, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        p = [x.strip() for x in line.split(",")]
        if len(p) < 6:
            errs.append(f"লাইন {n}: কমপক্ষে ৬টি ঘর লাগবে")
            continue
        d = dict(code=p[0], title=p[1], kind=p[2], price_user=p[3], price_reseller=p[4],
                 cost=p[5], supplier_code=p[6] if len(p) > 6 else "",
                 category=p[7] if len(p) > 7 else "", active="1")
        try:
            existing = get_package(p[0])
            save_package(d, existing["id"] if existing else None)
            ok += 1
        except BotError as e:
            errs.append(f"লাইন {n}: {e}")
    return ok, errs


# ----------------------------------------------------------------- সেটিংস ও প্রাইস-লিস্ট ইমপোর্ট
def norm_code(code: str) -> str:
    """ইউজার যা-ই টাইপ করুক: ছোট হাতের, আর × কে x ধরা হয় (800×1 = 800x1)।"""
    return (code or "").strip().lower().replace("×", "x")


def plain(c: int) -> str:
    """৭৩.০০ ধরনের দাম, হাজারের কমা ছাড়া (যেমন 1153.00)।"""
    c = int(c)
    return f"{c // 100}.{c % 100:02d}"


def get_setting(key: str, default: str = "") -> str:
    r = q1("SELECT value FROM settings WHERE key=?", (key,))
    return r["value"] if r else default


def set_setting(key: str, value: str) -> None:
    with tx() as c:
        c.execute("INSERT INTO settings(key,value) VALUES(?,?)"
                  " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


_ARROW = r"(?:➪|➔|➜|➝|➞|→|=>|->|:)"
_ITEM_RE = re.compile(
    r"^\s*[☞👉▪•▸►➤✅\-\*]*\s*(?P<label>.+?)\s*" + _ARROW +
    r"\s*(?P<price>\d[\d,]*(?:\.\d+)?)\s*(?:bdt|tk|taka|টাকা|৳)?\s*$", re.I)
_SEP_RE = re.compile(r"^[\s━─—\-_=*~•·.]{5,}$")


def parse_price_design(text: str) -> dict:
    """পেস্ট করা প্রাইস-লিস্ট ভেঙে দেখে: হেডার, ক্যাটাগরি, প্যাকেজ-লাইন, ফুটার।
    প্যাকেজ-লাইন: ☞ <কোড> <বাকি নাম> ➪ <দাম> BDT   (প্রথম শব্দটাই প্যাকেজ-কোড)
    ক্যাটাগরি: ━━━ লাইনের মাঝখানের লেখা।"""
    import unicodedata
    def _clean(ln: str) -> str:
        # টেলিগ্রামের কোট ("> ") চিহ্ন, অদৃশ্য অক্ষর ও নন-ব্রেকিং স্পেস বাদ
        ln = ln.replace("\u200b", "").replace("\ufeff", "").replace("\xa0", " ")
        ln = re.sub(r"^\s*(?:[>＞|]\s?)+", "", ln)
        return ln.rstrip()

    lines = [_clean(ln) for ln in (text or "").replace("\r", "").split("\n")]
    kinds = []
    for ln in lines:
        st = ln.strip()
        if not st:
            kinds.append("blank")
        elif _SEP_RE.match(st):
            kinds.append("sep")
        elif _ITEM_RE.match(st):
            kinds.append("item")
        else:
            kinds.append("text")
    nb = [i for i, k in enumerate(kinds) if k != "blank"]
    pos = {i: n for n, i in enumerate(nb)}
    header_lines, items, errors = [], [], []
    category = ""
    last_item = -1
    seen_sep = False
    for i, k in enumerate(kinds):
        if k == "sep":
            seen_sep = True
        elif k == "text":
            n = pos[i]
            prev_sep = n > 0 and kinds[nb[n - 1]] == "sep"
            next_sep = n + 1 < len(nb) and kinds[nb[n + 1]] == "sep"
            if prev_sep and next_sep:
                category = lines[i].strip()
            elif not seen_sep:
                header_lines.append(lines[i].strip())
            elif "➪" in lines[i]:
                errors.append(lines[i].strip())
        elif k == "item":
            m = _ITEM_RE.match(lines[i].strip())
            label = m.group("label").strip()
            tok = unicodedata.normalize("NFKC", label).split()[0] if label.split() else ""
            code = re.sub(r"[^a-z0-9_+.\-]", "", norm_code(tok))
            if not code or not _CODE_RE.match(code):
                errors.append(lines[i].strip())
                continue
            items.append({"category": category, "label": label, "code": code,
                          "price": m.group("price").replace(",", "")})
            last_item = i
    footer = ""
    if last_item >= 0:
        footer = "\n".join(lines[last_item + 1:]).strip("\n").rstrip()
    return {"header": "\n".join(header_lines), "footer": footer, "items": items, "errors": errors}


def import_price_design(text: str, kind: str = "shell", mode: str = "user",
                        save_texts: bool = True) -> dict:
    """কোড আগেই থাকলে নাম/ক্যাটাগরি/ক্রম/দাম হালনাগাদ হয় (ক্রয়মূল্য, সচল-অবস্থা ইত্যাদি অক্ষুণ্ণ)।
    mode='user'    : দামটা সাধারণ কাস্টমারের দাম
    mode='reseller': দামটা রিসেলারের দাম"""
    if kind not in ("voucher", "shell"):
        raise BotError("ধরন shell (UID টপআপ) বা voucher (কোড) বাছুন")
    if mode not in ("user", "reseller"):
        raise BotError("কার দাম, সেটা বাছুন")
    p = parse_price_design(text)
    if not p["items"]:
        raise BotError("কোনো প্যাকেজ-লাইন পাওয়া যায়নি। প্রতিটা লাইন এমন হতে হবে: ☞ 100 💎 ➪ 73.00 BDT (লাইনের দামের আগে ➪ বা -> বা : চিহ্ন লাগবে)")
    created = updated = 0
    with tx() as c:
        for idx, it in enumerate(p["items"]):
            cents = to_cents(it["price"])
            if cents < 0:
                raise BotError("দাম ঋণাত্মক হতে পারে না")
            sort = (idx + 1) * 10
            ex = c.execute("SELECT id FROM packages WHERE code=?", (it["code"],)).fetchone()
            if ex:
                col = "price_user" if mode == "user" else "price_reseller"
                c.execute(f"UPDATE packages SET title=?, category=?, sort=?, {col}=?, active=1 WHERE id=?",
                          (it["label"], it["category"], sort, cents, ex["id"]))
                updated += 1
            else:
                c.execute(
                    "INSERT INTO packages(code,title,kind,category,price_user,price_reseller,cost,"
                    "supplier_code,active,sort) VALUES(?,?,?,?,?,?,0,'',1,?)",
                    (it["code"], it["label"], kind, it["category"], cents,
                     cents if mode == "reseller" else 0, sort))
                created += 1
        if save_texts:
            for key, val in (("price_header", p["header"]), ("price_footer", p["footer"])):
                if val:
                    c.execute("INSERT INTO settings(key,value) VALUES(?,?)"
                              " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, val))
    return {"created": created, "updated": updated, "total": len(p["items"]), "errors": p["errors"]}


# ----------------------------------------------------------------- কমান্ডের নাম (প্যানেল থেকে বদলানো/যোগ করা যায়)
CMD_VERSION = 0
CMD_ACTIONS = [
    # (কাজ, গ্রুপ, বর্ণনা, ডিফল্ট নাম)
    ("rate", "customer", "প্রাইস লিস্ট দেখা", ["srate"]),
    ("bal", "customer", "ব্যালেন্স দেখা", ["sbal"]),
    ("buy", "customer", "ভাউচার কোড কেনা:  <কমান্ড> <প্যাকেজ> [সংখ্যা]", ["sbuy"]),
    ("tp", "customer", "UID-তে টপআপ:  <কমান্ড> <UID> <প্যাকেজ> [সংখ্যা]", ["stp"]),
    ("dep", "customer", "টাকা জমার TrxID জানানো:  <কমান্ড> <TrxID>", ["sdep"]),
    ("orders", "customer", "শেষ ৫টি অর্ডার দেখা", ["sorders"]),
    ("api", "customer", "নিজের API key দেখা", ["sapi"]),
    ("help", "customer", "কমান্ডের তালিকা (অফিসিয়াল বটে start রাখুন)", ["shelp", "start"]),
    ("signup", "admin", "ইউজারকে সাইনআপ করানো", ["ssignup"]),
    ("special", "admin", "রিসেলার হিসেবে সাইনআপ", ["sspecialsignup"]),
    ("addbal", "admin", "ব্যালেন্স যোগ/কাটা:  <কমান্ড> 500  বা  -50", ["saddbal"]),
    ("ban", "admin", "ইউজার বন্ধ (ban)", ["sban"]),
    ("unban", "admin", "ইউজার চালু (unban)", ["sunban"]),
    ("user", "admin", "ইউজারের তথ্য", ["suser"]),
    ("stock", "admin", "কোডের স্টক", ["sstock"]),
    ("done", "admin", "অর্ডার সম্পন্ন:  <কমান্ড> <অর্ডার-নম্বর>", ["sdone"]),
    ("refund", "admin", "অর্ডারের টাকা ফেরত:  <কমান্ড> <অর্ডার-নম্বর>", ["srefund"]),
]
ADMIN_ACTIONS = {a for a, g, _, _ in CMD_ACTIONS if g == "admin"}
_CMD_NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,24}$")


def _seed_commands() -> None:
    with tx() as c:
        if c.execute("SELECT COUNT(*) FROM commands").fetchone()[0]:
            return
        for action, _g, _l, names in CMD_ACTIONS:
            for n in names:
                c.execute("INSERT OR IGNORE INTO commands(name,action) VALUES(?,?)", (n, action))


def get_command_names() -> dict[str, list[str]]:
    _seed_commands()
    out: dict[str, list[str]] = {a: [] for a, *_ in CMD_ACTIONS}
    for r in q("SELECT name, action FROM commands ORDER BY id"):
        out.setdefault(r["action"], []).append(r["name"])
    return out


def get_command_map() -> dict[str, str]:
    _seed_commands()
    return {r["name"]: r["action"] for r in q("SELECT name, action FROM commands")}


def cn(action: str) -> str:
    """একটি কাজের প্রথম (মূল) কমান্ড-নাম, মেসেজে দেখানোর জন্য।"""
    names = get_command_names().get(action) or []
    if names:
        return names[0]
    return next((d[0] for a, _g, _l, d in CMD_ACTIONS if a == action), action)


def save_commands(raw: dict[str, str]) -> None:
    """raw: কাজ -> "srate, price" ধরনের লেখা।"""
    global CMD_VERSION
    plan: list[tuple[str, str]] = []
    seen: dict[str, str] = {}
    for action, _g, label, _d in CMD_ACTIONS:
        names = []
        for n in re.split(r"[,\s]+", raw.get(action, "").lower()):
            n = n.strip().lstrip("/!.")
            if not n or n in names:
                continue
            if not _CMD_NAME_RE.match(n):
                raise BotError(f"'{n}' কমান্ডের নাম হতে পারে না (ইংরেজি ছোট হরফে শুরু, শুধু হরফ/সংখ্যা/_, ২-২৫ অক্ষর)")
            if n in seen and seen[n] != action:
                raise BotError(f"'{n}' দুই জায়গায় দেওয়া হয়েছে")
            seen[n] = action
            names.append(n)
        if not names:
            raise BotError(f"'{label.split(':')[0]}'-এর জন্য কমপক্ষে একটা কমান্ড-নাম দিন")
        plan += [(n, action) for n in names]
    with tx() as c:
        c.execute("DELETE FROM commands")
        c.executemany("INSERT INTO commands(name,action) VALUES(?,?)", plan)
    CMD_VERSION += 1


def reset_commands() -> None:
    global CMD_VERSION
    with tx() as c:
        c.execute("DELETE FROM commands")
    CMD_VERSION += 1
    _seed_commands()


def delete_package(pkg_id: int) -> str:
    used = scalar("SELECT COUNT(*) FROM orders WHERE package_id=?", (pkg_id,)) or 0
    stock = scalar("SELECT COUNT(*) FROM vouchers WHERE package_id=?", (pkg_id,)) or 0
    with tx() as c:
        if used or stock:
            c.execute("UPDATE packages SET active=0 WHERE id=?", (pkg_id,))
            return "deactivated"
        c.execute("DELETE FROM packages WHERE id=?", (pkg_id,))
        return "deleted"


def unit_price(pkg: dict, user: dict) -> int:
    if user["role"] == "reseller" and pkg["price_reseller"] > 0:
        return pkg["price_reseller"]
    return pkg["price_user"]


# ----------------------------------------------------------------- ভাউচার স্টক
def add_vouchers(package_id: int, text: str) -> tuple[int, int]:
    pkg = get_package_by_id(package_id)
    if not pkg or pkg["kind"] != "voucher":
        raise BotError("ভাউচার-ধরনের প্যাকেজ বেছে নিন")
    codes = [c.strip().replace("`", "") for c in re.split(r"[\n,;]+", text or "") if c.strip()]
    added = dup = 0
    with tx() as c:
        for code in codes:
            cur = c.execute(
                "INSERT OR IGNORE INTO vouchers(package_id,code,added_at) VALUES(?,?,?)",
                (package_id, code, now()),
            )
            if cur.rowcount:
                added += 1
            else:
                dup += 1
    return added, dup


def void_voucher(voucher_id: int) -> bool:
    with tx() as c:
        cur = c.execute(
            "UPDATE vouchers SET status='void' WHERE id=? AND status='available'", (voucher_id,)
        )
        return cur.rowcount > 0


def stock_summary() -> list[dict]:
    return q(
        "SELECT p.id, p.code, p.title, p.active, p.cost, p.price_user, p.price_reseller,"
        " COALESCE(SUM(v.status='available'),0) AS available,"
        " COALESCE(SUM(v.status='sold'),0) AS sold,"
        " COALESCE(SUM(v.status='void'),0) AS void"
        " FROM packages p LEFT JOIN vouchers v ON v.package_id=p.id"
        " WHERE p.kind='voucher' GROUP BY p.id ORDER BY p.category, p.sort, p.id"
    )


def available_count(package_id: int) -> int:
    return scalar(
        "SELECT COUNT(*) FROM vouchers WHERE package_id=? AND status='available'", (package_id,)
    ) or 0


# ----------------------------------------------------------------- অর্ডার
def _check_qty(qty) -> int:
    try:
        qty = int(qty)
    except (TypeError, ValueError):
        raise BotError("সংখ্যা সঠিক নয়")
    if qty < 1 or qty > MAX_QTY:
        raise BotError(f"সংখ্যা ১ থেকে {MAX_QTY}-এর মধ্যে হতে হবে")
    return qty


def get_order(order_id: int) -> dict | None:
    return q1("SELECT * FROM orders WHERE id=?", (order_id,))


def _existing_by_ref(c, user_id: int, client_ref: str | None):
    if not client_ref:
        return None
    return c.execute(
        "SELECT * FROM orders WHERE user_id=? AND client_ref=?", (user_id, client_ref)
    ).fetchone()


def buy_voucher(user_id: int, code: str, qty=1, source: str = "bot",
                client_ref: str | None = None) -> dict:
    """একই ট্রানজেকশনে: স্টক আছে কিনা দেখা → কোড তোলা → ব্যালেন্স কাটা → অর্ডার লেখা।"""
    qty = _check_qty(qty)
    with tx() as c:
        ex = _existing_by_ref(c, user_id, client_ref)
        if ex:
            o = dict(ex)
            o["duplicate"] = True
            o["codes"] = json.loads(o["codes"] or "[]")
            o["balance"] = c.execute("SELECT balance FROM users WHERE id=?", (user_id,)).fetchone()[0]
            return o
        user = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if user is None:
            raise BotError("ইউজার পাওয়া যায়নি")
        if user["banned"]:
            raise BotError("আপনার অ্যাকাউন্ট বন্ধ আছে")
        pkg = c.execute(
            "SELECT * FROM packages WHERE lower(code)=lower(?) AND active=1 AND kind='voucher'",
            (norm_code(code),),
        ).fetchone()
        if pkg is None:
            raise BotError("এই নামে কোনো সচল ভাউচার প্যাকেজ নেই")
        price = unit_price(dict(pkg), dict(user))
        if price <= 0:
            raise BotError("এই প্যাকেজের দাম এখনো ঠিক করা হয়নি")
        rows = c.execute(
            "SELECT id, code FROM vouchers WHERE package_id=? AND status='available'"
            " ORDER BY id LIMIT ?", (pkg["id"], qty),
        ).fetchall()
        if len(rows) < qty:
            raise BotError(f"স্টকে মাত্র {len(rows)}টি আছে")
        codes = [r["code"] for r in rows]
        total = price * qty
        ts = now()
        cur = c.execute(
            "INSERT INTO orders(user_id,package_id,kind,qty,done_qty,amount,cost,status,source,"
            "client_ref,codes,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, pkg["id"], "voucher", qty, qty, total, pkg["cost"] * qty, "completed",
             source, client_ref, json.dumps(codes), ts, ts),
        )
        oid = cur.lastrowid
        c.executemany(
            "UPDATE vouchers SET status='sold', order_id=?, sold_at=? WHERE id=?",
            [(oid, ts, r["id"]) for r in rows],
        )
        nb = _apply_balance(c, user_id, -total, "purchase", f"order:{oid}", f"{pkg['code']} x{qty}")
        o = dict(c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone())
        o["codes"] = codes
        o["balance"] = nb
        o["package"] = dict(pkg)
        return o


_UID_RE = re.compile(r"^\d{5,15}$")


def create_shell_order(user_id: int, code: str, uid: str, qty=1, source: str = "bot",
                       client_ref: str | None = None, initial_status: str = "processing") -> dict:
    qty = _check_qty(qty)
    uid = (uid or "").strip()
    if not _UID_RE.match(uid):
        raise BotError("UID সঠিক নয় (৫-১৫ অঙ্কের সংখ্যা হতে হবে)")
    with tx() as c:
        ex = _existing_by_ref(c, user_id, client_ref)
        if ex:
            o = dict(ex)
            o["duplicate"] = True
            o["balance"] = c.execute("SELECT balance FROM users WHERE id=?", (user_id,)).fetchone()[0]
            return o
        user = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if user is None:
            raise BotError("ইউজার পাওয়া যায়নি")
        if user["banned"]:
            raise BotError("আপনার অ্যাকাউন্ট বন্ধ আছে")
        pkg = c.execute(
            "SELECT * FROM packages WHERE lower(code)=lower(?) AND active=1 AND kind='shell'",
            (norm_code(code),),
        ).fetchone()
        if pkg is None:
            raise BotError("এই নামে কোনো সচল টপআপ প্যাকেজ নেই")
        price = unit_price(dict(pkg), dict(user))
        if price <= 0:
            raise BotError("এই প্যাকেজের দাম এখনো ঠিক করা হয়নি")
        total = price * qty
        ts = now()
        cur = c.execute(
            "INSERT INTO orders(user_id,package_id,kind,qty,target_uid,amount,cost,status,source,"
            "client_ref,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (user_id, pkg["id"], "shell", qty, uid, total, pkg["cost"] * qty, initial_status,
             source, client_ref, ts, ts),
        )
        oid = cur.lastrowid
        nb = _apply_balance(c, user_id, -total, "purchase", f"order:{oid}", f"{pkg['code']} x{qty} uid:{uid}")
        o = dict(c.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone())
        o["balance"] = nb
        o["package"] = dict(pkg)
        return o


def finalize_shell_order(order_id: int, done_qty: int, results: list | None = None,
                         duration: float | None = None, force_status: str | None = None) -> dict:
    """done_qty টি সফল ধরে অর্ডার শেষ করে; বাকিগুলোর টাকা ফেরত যায়। দু'বার চালালেও নিরাপদ।"""
    with tx() as c:
        o = c.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
        if o is None:
            raise BotError("অর্ডার পাওয়া যায়নি")
        if o["kind"] != "shell":
            raise BotError("এটি শেল অর্ডার নয়")
        if o["status"] not in OPEN_STATUSES:
            raise BotError(f"অর্ডার আগেই শেষ হয়েছে ({o['status']})")
        qty = o["qty"]
        done_qty = max(0, min(int(done_qty), qty))
        pkg = c.execute("SELECT * FROM packages WHERE id=?", (o["package_id"],)).fetchone()
        unit_cost = pkg["cost"] if pkg else 0
        refund = o["amount"] * (qty - done_qty) // qty
        if done_qty == qty:
            status = "completed"
        elif done_qty == 0:
            status = force_status or "failed"
        else:
            status = "partial"
        nb = None
        if refund > 0:
            nb = _apply_balance(c, o["user_id"], refund, "refund", f"order:{order_id}",
                                f"{qty - done_qty}টি ব্যর্থ")
        c.execute(
            "UPDATE orders SET status=?, done_qty=?, refunded=?, cost=?, result=?, duration=?,"
            " updated_at=? WHERE id=?",
            (status, done_qty, refund, unit_cost * done_qty,
             json.dumps(results if results is not None else json.loads(o["result"]),
                        ensure_ascii=False),
             duration, now(), order_id),
        )
        out = dict(c.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone())
        out["balance"] = nb if nb is not None else c.execute(
            "SELECT balance FROM users WHERE id=?", (o["user_id"],)).fetchone()[0]
        return out


def mark_review(order_id: int, done_qty: int, results: list, duration: float | None) -> None:
    """সাপ্লায়ারের উত্তর অনিশ্চিত: টাকা আটকে রেখে অ্যাডমিনের যাচাইয়ের অপেক্ষায়।"""
    with tx() as c:
        c.execute(
            "UPDATE orders SET status='review', done_qty=?, result=?, duration=?, updated_at=?"
            " WHERE id=? AND status IN ('pending','processing')",
            (done_qty, json.dumps(results, ensure_ascii=False), duration, now(), order_id),
        )


def set_processing(order_id: int) -> None:
    with tx() as c:
        c.execute("UPDATE orders SET status='processing', updated_at=? WHERE id=? AND status='pending'",
                  (now(), order_id))


def recover_stuck_orders() -> int:
    """সার্ভার বন্ধ হওয়ার সময় 'processing' থেকে যাওয়া অর্ডার যাচাইয়ের জন্য তোলা হয়।"""
    with tx() as c:
        cur = c.execute("UPDATE orders SET status='review', updated_at=? WHERE status='processing'",
                        (now(),))
        return cur.rowcount


def list_orders(status: str = "", source: str = "", search: str = "", page: int = 1,
                per: int = 40) -> tuple[list[dict], int]:
    where, args = ["1=1"], []
    if status:
        where.append("o.status=?")
        args.append(status)
    if source:
        where.append("o.source=?")
        args.append(source)
    if search:
        s = search.strip().lstrip("#")
        where.append("(o.id=? OR o.target_uid LIKE ? OR u.name LIKE ? OR u.username LIKE ?"
                     " OR CAST(u.tg_id AS TEXT)=?)")
        args += [int(s) if s.isdigit() else -1, f"%{s}%", f"%{s}%", f"%{s}%", s]
    w = " AND ".join(where)
    total = scalar(f"SELECT COUNT(*) FROM orders o JOIN users u ON u.id=o.user_id WHERE {w}",
                   tuple(args)) or 0
    rows = q(
        "SELECT o.*, u.name AS user_name, u.username AS user_username, u.tg_id AS user_tg,"
        " p.code AS pkg_code, p.title AS pkg_title"
        f" FROM orders o JOIN users u ON u.id=o.user_id JOIN packages p ON p.id=o.package_id"
        f" WHERE {w} ORDER BY o.id DESC LIMIT ? OFFSET ?",
        tuple(args) + (per, (max(page, 1) - 1) * per),
    )
    return rows, total


# ----------------------------------------------------------------- ডিপোজিট / SMS
def parse_sms(sender: str, body: str) -> dict:
    low = f"{sender} {body}".lower()
    method = ""
    for m in ("bkash", "nagad", "rocket", "upay"):
        if m in low:
            method = m
            break
    m = re.search(r"(?:trx\s*id|txn\s*id|transaction\s*id)\s*[:\-]?\s*([A-Za-z0-9]{6,20})",
                  body, re.I)
    a = re.search(r"(?:tk|bdt|৳)\.?\s*([\d,]+(?:\.\d{1,2})?)", body, re.I)
    received = any(w in low for w in ("received", "cash in", "cash-in", "cashin"))
    return {
        "method": method,
        "trx_id": m.group(1).upper() if m else None,
        "amount": to_cents(a.group(1)) if a else 0,
        "received": received,
    }


def _credit_deposit(c, user_id: int, deposit_id: int, amount: int, trx_id: str) -> int:
    nb = _apply_balance(c, user_id, amount, "deposit", f"dep:{deposit_id}", trx_id)
    c.execute("UPDATE deposits SET status='completed', amount=?, completed_at=? WHERE id=?",
              (amount, now(), deposit_id))
    return nb


def ingest_sms(sender: str, body: str) -> dict:
    """ওয়েবহুক থেকে আসা SMS সেভ করে; ম্যাচ করে এমন অপেক্ষমাণ ডিপোজিট থাকলে অটো টাকা যোগ করে।"""
    body = (body or "").strip()
    if not body:
        raise BotError("খালি SMS")
    p = parse_sms(sender or "", body)
    ts = now()
    with tx() as c:
        if not p["received"] or not p["trx_id"] or p["amount"] <= 0:
            c.execute("INSERT INTO sms(sender,body,method,amount,status,received_at)"
                      " VALUES(?,?,?,?,?,?)", (sender, body, p["method"], p["amount"], "ignored", ts))
            return {"result": "ignored"}
        if c.execute("SELECT 1 FROM sms WHERE trx_id=?", (p["trx_id"],)).fetchone():
            return {"result": "duplicate"}
        cur = c.execute(
            "INSERT INTO sms(sender,body,method,trx_id,amount,status,received_at)"
            " VALUES(?,?,?,?,?,?,?)",
            (sender, body, p["method"], p["trx_id"], p["amount"], "unused", ts),
        )
        sms_id = cur.lastrowid
        dep = c.execute("SELECT * FROM deposits WHERE trx_id=?", (p["trx_id"],)).fetchone()
        if dep and dep["status"] == "pending":
            nb = _credit_deposit(c, dep["user_id"], dep["id"], p["amount"], p["trx_id"])
            c.execute("UPDATE sms SET status='used' WHERE id=?", (sms_id,))
            u = c.execute("SELECT * FROM users WHERE id=?", (dep["user_id"],)).fetchone()
            return {"result": "credited", "user": dict(u), "amount": p["amount"], "balance": nb,
                    "trx_id": p["trx_id"]}
        return {"result": "stored", "trx_id": p["trx_id"], "amount": p["amount"]}


def claim_deposit(user_id: int, method: str, trx_id: str) -> dict:
    trx_id = (trx_id or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9]{6,20}", trx_id):
        raise BotError("TrxID সঠিক নয়")
    method = (method or "").strip().lower()[:12]
    with tx() as c:
        user = c.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        if user is None or user["banned"]:
            raise BotError("অ্যাকাউন্ট বন্ধ আছে")
        dep = c.execute("SELECT * FROM deposits WHERE trx_id=?", (trx_id,)).fetchone()
        if dep:
            if dep["user_id"] != user_id:
                raise BotError("এই TrxID আগেই ব্যবহৃত হয়েছে")
            if dep["status"] == "completed":
                raise BotError("এই TrxID-র টাকা আগেই যোগ হয়ে গেছে")
            raise BotError("এই TrxID যাচাইয়ের অপেক্ষায় আছে")
        pend = c.execute("SELECT COUNT(*) FROM deposits WHERE user_id=? AND status='pending'",
                         (user_id,)).fetchone()[0]
        if pend >= 5:
            raise BotError("আপনার ৫টি ডিপোজিট যাচাইয়ের অপেক্ষায় আছে, একটু অপেক্ষা করুন")
        sms = c.execute("SELECT * FROM sms WHERE trx_id=? AND status='unused'", (trx_id,)).fetchone()
        cur = c.execute(
            "INSERT INTO deposits(user_id,method,trx_id,amount,status,created_at)"
            " VALUES(?,?,?,?,?,?)", (user_id, method or (sms["method"] if sms else ""), trx_id,
                                     0, "pending", now()),
        )
        dep_id = cur.lastrowid
        if sms:
            nb = _credit_deposit(c, user_id, dep_id, sms["amount"], trx_id)
            c.execute("UPDATE sms SET status='used' WHERE id=?", (sms["id"],))
            return {"result": "credited", "amount": sms["amount"], "balance": nb, "id": dep_id}
        return {"result": "pending", "id": dep_id}


def approve_deposit(deposit_id: int, amount: int) -> dict:
    if amount <= 0:
        raise BotError("পরিমাণ ০-এর বেশি হতে হবে")
    with tx() as c:
        dep = c.execute("SELECT * FROM deposits WHERE id=?", (deposit_id,)).fetchone()
        if dep is None or dep["status"] != "pending":
            raise BotError("ডিপোজিটটি অপেক্ষমাণ নয়")
        nb = _credit_deposit(c, dep["user_id"], deposit_id, amount, dep["trx_id"])
        u = c.execute("SELECT * FROM users WHERE id=?", (dep["user_id"],)).fetchone()
        return {"user": dict(u), "amount": amount, "balance": nb, "trx_id": dep["trx_id"]}


def reject_deposit(deposit_id: int) -> dict | None:
    with tx() as c:
        dep = c.execute("SELECT * FROM deposits WHERE id=?", (deposit_id,)).fetchone()
        if dep is None or dep["status"] != "pending":
            raise BotError("ডিপোজিটটি অপেক্ষমাণ নয়")
        c.execute("UPDATE deposits SET status='rejected', completed_at=? WHERE id=?",
                  (now(), deposit_id))
        u = c.execute("SELECT * FROM users WHERE id=?", (dep["user_id"],)).fetchone()
        return {"user": dict(u), "trx_id": dep["trx_id"]}


# ----------------------------------------------------------------- নোটিফিকেশন
def notify(tg_id: int | None, text: str) -> None:
    if not tg_id:
        return
    with tx() as c:
        c.execute("INSERT INTO notifications(tg_id,text,created_at) VALUES(?,?,?)",
                  (tg_id, text, now()))


def notify_admins(text: str, extra_ids=()) -> None:
    ids = set(settings.admin_ids) | set(extra_ids)
    for i in ids:
        notify(i, text)


def broadcast(text: str, role: str = "") -> int:
    sql = "SELECT tg_id FROM users WHERE tg_id IS NOT NULL AND banned=0"
    args: tuple = ()
    if role:
        sql += " AND role=?"
        args = (role,)
    ids = [r["tg_id"] for r in q(sql, args)]
    with tx() as c:
        c.executemany("INSERT INTO notifications(tg_id,text,created_at) VALUES(?,?,?)",
                      [(i, text, now()) for i in ids])
    return len(ids)


# ----------------------------------------------------------------- রিপোর্ট
def dashboard_stats() -> dict:
    d = today()
    month = d[:7]
    y, m = int(d[:4]), int(d[5:7])
    last_month = f"{y - 1}-12" if m == 1 else f"{y}-{m - 1:02d}"
    profit_sql = ("SELECT COALESCE(SUM(amount-refunded-cost),0) FROM orders"
                  " WHERE status IN ('completed','partial') AND substr(created_at,1,7)=?")
    return {
        "this_month_profit": scalar(profit_sql, (month,)),
        "last_month_profit": scalar(profit_sql, (last_month,)),
        "total_orders": scalar("SELECT COUNT(*) FROM orders WHERE status IN ('completed','partial')"),
        "today_orders": scalar("SELECT COUNT(*) FROM orders WHERE substr(created_at,1,10)=?", (d,)),
        "new_users_today": scalar("SELECT COUNT(*) FROM users WHERE substr(created_at,1,10)=?", (d,)),
        "total_users": scalar("SELECT COUNT(*) FROM users"),
        "open_orders": scalar("SELECT COUNT(*) FROM orders WHERE status IN ('pending','review')"),
        "pending_deposits": scalar("SELECT COUNT(*) FROM deposits WHERE status='pending'"),
        "user_balances": scalar("SELECT COALESCE(SUM(balance),0) FROM users"),
        "low_stock": [s for s in stock_summary() if s["active"] and s["available"] <= 3],
    }


def daily_profit(days: int = 30) -> list[dict]:
    return q(
        "SELECT substr(created_at,1,10) AS day, COUNT(*) AS orders,"
        " SUM(amount-refunded) AS revenue, SUM(cost) AS cost,"
        " SUM(amount-refunded-cost) AS profit FROM orders"
        " WHERE status IN ('completed','partial') GROUP BY day ORDER BY day DESC LIMIT ?",
        (days,),
    )


def list_txns(user_id: int | None = None, page: int = 1, per: int = 50) -> tuple[list[dict], int]:
    w, args = "1=1", []
    if user_id:
        w, args = "t.user_id=?", [user_id]
    total = scalar(f"SELECT COUNT(*) FROM txns t WHERE {w}", tuple(args)) or 0
    rows = q(
        "SELECT t.*, u.name AS user_name, u.username AS user_username FROM txns t"
        f" JOIN users u ON u.id=t.user_id WHERE {w} ORDER BY t.id DESC LIMIT ? OFFSET ?",
        tuple(args) + (per, (max(page, 1) - 1) * per),
    )
    return rows, total
