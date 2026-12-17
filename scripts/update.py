#!/usr/bin/env python3
"""
ดึงข้อมูลกองทุนรวมจาก SEC Open API (ก.ล.ต.) แล้วสร้าง docs/data.js ให้หน้าเว็บ

ใช้แค่ไลบรารีมาตรฐานของ Python 3.9+ ไม่ต้องติดตั้งอะไรเพิ่ม
ต้องตั้งตัวแปรแวดล้อม SEC_API_KEY (Primary key จาก secopendata.sec.or.th)
ทางเลือก: SEC_API_KEY2 (Secondary key), SEC_BASE_URL (ใช้ตอนทดสอบ)

ไฟล์ที่ใช้/สร้าง:
  funds.json            รายชื่อกองและหมวด (แก้ได้)
  data/resolved.json    รหัสกอง -> proj_id + class (หาให้อัตโนมัติ เก็บไว้ใช้ซ้ำ)
  data/nav/<code>.csv   ประวัติ NAV รายวัน (ดึงย้อนหลัง 5 ปีครั้งแรก จากนั้นดึงเพิ่มทีละไม่กี่วัน)
  data/meta/<code>.json ค่าธรรมเนียม ความเสี่ยง ชื่อกอง ปันผล (ดึงใหม่ทุก 7 วัน)
  docs/data.js          ข้อมูลที่หน้าเว็บอ่าน
"""
import csv, datetime as dt, json, math, os, re, sys, time, urllib.error, urllib.parse, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = os.environ.get("SEC_BASE_URL", "https://api.sec.or.th").rstrip("/")
KEYS = [k for k in (os.environ.get("SEC_API_KEY", "").strip(), os.environ.get("SEC_API_KEY2", "").strip()) if k]
TODAY = dt.date.today()
HIST_YEARS = 5
META_MAX_AGE_DAYS = 7
CALLS = 0


def log(*a):
    print(*a, flush=True)


# ---------------------------------------------------------------- HTTP
class ApiError(Exception):
    def __init__(self, code, body):
        super().__init__(f"HTTP {code}: {body[:120]}")
        self.code = code


_last = [0.0]
_key_i = [0]


class Raw(str):
    """ค่าที่ encode มาแล้ว (ใช้กับชื่อ class ที่มี & ซึ่ง API ถอดรหัสซ้ำสองรอบ)"""


def class_variants(cls):
    if not cls:
        return [cls]
    out = [cls]
    if "&" in cls:
        q1 = urllib.parse.quote(cls, safe="")
        out.append(Raw(urllib.parse.quote(q1, safe="")))   # & -> %2526
    return out


def get(path, params=None):
    """GET หนึ่งหน้า คืน dict (หรือ None เมื่อ 204 ไม่มีข้อมูล)"""
    global CALLS
    q = {k: v for k, v in (params or {}).items() if v not in (None, "")}
    parts = [f"{k}={v}" if isinstance(v, Raw) else urllib.parse.urlencode({k: v}) for k, v in q.items()]
    url = BASE + path + ("?" + "&".join(parts) if parts else "")
    for attempt in range(6):
        wait = 0.08 - (time.time() - _last[0])
        if wait > 0:
            time.sleep(wait)
        req = urllib.request.Request(url, headers={
            "Ocp-Apim-Subscription-Key": KEYS[_key_i[0] % len(KEYS)],
            "Accept": "application/json",
            "User-Agent": "thai-fund-screener/1.0"})
        try:
            _last[0] = time.time()
            CALLS += 1
            with urllib.request.urlopen(req, timeout=60) as r:
                if r.status == 204:
                    return None
                body = r.read()
                return json.loads(body) if body.strip() else None
        except urllib.error.HTTPError as e:
            if e.code == 204:
                return None
            if e.code in (421, 429, 500, 502, 503, 504):
                ra = e.headers.get("Retry-After")
                delay = float(ra) if ra and ra.replace(".", "", 1).isdigit() else 2 ** attempt
                if e.code in (421, 429) and len(KEYS) > 1:
                    _key_i[0] += 1
                log(f"  HTTP {e.code} รอ {delay:.0f} วินาทีแล้วลองใหม่: {path}")
                time.sleep(min(delay, 60))
                continue
            if e.code in (401, 403):
                sys.exit(f"HTTP {e.code}: API key ไม่ถูกต้อง หรือยังไม่ได้ subscribe API นี้ ({path})")
            try:
                body = e.read().decode("utf-8", "replace")[:300]
            except Exception:
                body = ""
            log(f"  HTTP {e.code} {path} {q} -> {body}")
            raise ApiError(e.code, body)
        except (urllib.error.URLError, TimeoutError) as e:
            log(f"  เชื่อมต่อไม่ได้ ({e}) ลองใหม่")
            time.sleep(2 ** attempt)
    raise RuntimeError(f"เรียก API ไม่สำเร็จหลายครั้ง: {url}")


def try_all(path, params=None, max_pages=5):
    """เหมือน get_all แต่ถ้า API ตอบ 4xx ให้คืนค่าว่าง (ใช้กับข้อมูลเสริม)"""
    try:
        return get_all(path, params, max_pages)
    except ApiError:
        return []


def get_all(path, params=None, max_pages=200):
    params = dict(params or {})
    params.setdefault("page_size", 100)
    items, cursor = [], ""
    for _ in range(max_pages):
        if cursor:
            params["next_cursor"] = cursor
        d = get(path, params)
        if not d:
            break
        items += d.get("items") or []
        cursor = d.get("next_cursor") or ""
        if not cursor:
            break
    return items


# ---------------------------------------------------------------- files
def jload(p, default):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def jsave(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)


def safe(code):
    return re.sub(r"[^A-Za-z0-9]+", "_", code).strip("_")


def num(v):
    if v is None:
        return None
    try:
        x = float(str(v).replace(",", "").replace("%", "").strip())
        return x if math.isfinite(x) else None
    except ValueError:
        return None


def d(s):
    return dt.date.fromisoformat(str(s)[:10])


# ---------------------------------------------------------------- resolve codes
def candidates(code):
    """K-USXNDQ-A(A) -> K-USXNDQ-A(A), K-USXNDQ-A, K-USXNDQ"""
    out, c = [code], code
    c2 = re.sub(r"\([^)]*\)$", "", c)
    if c2 != c:
        out.append(c2)
        c = c2
    while "-" in c:
        c = c.rsplit("-", 1)[0]
        if len(c) >= 2:
            out.append(c)
    return list(dict.fromkeys(out))


def nav_probe(pid, cls):
    """คืนค่า class ที่ใช้เรียก NAV ได้จริง (อาจเป็นแบบ encode ซ้ำ) หรือ None"""
    for v in class_variants(cls):
        items = try_all("/v2/fund/daily-info/nav", {"proj_id": pid, "fund_class_name": v,
                        "start_nav_date": (TODAY - dt.timedelta(days=60)).isoformat(),
                        "end_nav_date": TODAY.isoformat()}, 1)
        if items:
            return v
    return None


def resolve(code, overrides):
    if code in overrides:
        o = overrides[code]
        return {"proj_id": o["proj_id"], "cls": o.get("class") or None}
    norm = lambda x: re.sub(r"[\s\-_()]", "", (x or "").upper())
    C = norm(code)
    rows, seen = [], set()
    for q in candidates(code):
        for r in get_all("/v2/fund/general-info/profiles", {"project_info": q}, max_pages=10):
            k = (r.get("proj_id"), r.get("fund_class_name"))
            if k not in seen:
                seen.add(k)
                rows.append(r)
    rows.sort(key=lambda r: 0 if not (r.get("cancel_date") or "").strip() else 1)
    tries = []
    for r in rows:   # 1) ชื่อ class ตรงกับรหัสกอง
        if norm(r.get("fund_class_name")) == C:
            tries.append((r["proj_id"], r.get("fund_class_name")))
    for r in rows:   # 2) ชื่อย่อโครงการตรง → กองเดียว (main) หรือ class เดียว
        if norm(r.get("proj_abbr_name")) == C:
            cl = sorted({(x.get("fund_class_name") or "").strip() for x in rows if x["proj_id"] == r["proj_id"]} - {""})
            for c in (["main"] if not cl or "main" in cl else cl[:1] if len(cl) == 1 else []):
                tries.append((r["proj_id"], c))
    for pid, cls in dict.fromkeys(tries):
        v = nav_probe(pid, cls)
        if v:
            return {"proj_id": pid, "cls": str(v), "enc": isinstance(v, Raw)}
        log(f"  {code}: {pid}/{cls} ไม่มี NAV ช่วง 60 วันล่าสุด")
    if DEBUG:
        for r in rows[:15]:
            log(f"  [debug] profile {r.get('proj_id')} abbr={r.get('proj_abbr_name')} class={r.get('fund_class_name')} "
                f"status={r.get('fund_status')} cancel={r.get('cancel_date')}")
    return None


# ---------------------------------------------------------------- NAV history
def nav_path(code):
    return os.path.join(ROOT, "data", "nav", safe(code) + ".csv")


def load_nav(code):
    rows = {}
    try:
        with open(nav_path(code), encoding="utf-8") as f:
            for r in csv.DictReader(f):
                rows[r["date"]] = (num(r["nav"]), num(r["net_asset"]))
    except FileNotFoundError:
        pass
    return rows


def save_nav(code, rows):
    os.makedirs(os.path.dirname(nav_path(code)), exist_ok=True)
    with open(nav_path(code), "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "nav", "net_asset"])
        for k in sorted(rows):
            nav, na = rows[k]
            w.writerow([k, "" if nav is None else nav, "" if na is None else na])


CHUNK = {}  # ช่วงวันที่ต่อคำขอของแต่ละ endpoint (ลดลงเองถ้า API ไม่รับช่วงยาว)
DEBUG = os.environ.get("DEBUG") == "1"


def fetch_range(path, params, skey, ekey, start, end):
    """ดึงข้อมูลช่วงวันที่ยาวเป็นช่วงสั้น ๆ คืน list ของ items (None ถ้า API ไม่รับพารามิเตอร์วันที่เลย)"""
    out, s = [], start
    CHUNK.setdefault(path, 365)
    while s <= end:
        e = min(end, s + dt.timedelta(days=CHUNK[path] - 1))
        q = dict(params, **{skey: s.isoformat(), ekey: e.isoformat()})
        try:
            items = get_all(path, q)
        except ApiError as err:
            smaller = {365: 90, 90: 31, 31: 7}.get(CHUNK[path])
            if err.code == 400 and smaller:
                CHUNK[path] = smaller
                log(f"  {path}: ลดช่วงวันที่ต่อคำขอเหลือ {smaller} วัน")
                continue
            if err.code == 400:
                return None
            raise
        if DEBUG:
            ds = sorted(str(i.get("nav_date") or i.get("book_close_date") or "")[:10] for i in items)
            log(f"  [debug] {path} {s}..{e}: {len(items)} rows {ds[:1]}..{ds[-1:]}")
        out += items
        s = e + dt.timedelta(days=1)
    return out


def qcls(ref):
    c = ref.get("cls")
    if c and ref.get("enc"):
        return Raw(urllib.parse.quote(urllib.parse.quote(c, safe=""), safe=""))
    return c


def fetch_nav(ref, start, end):
    out = {}
    items = fetch_range("/v2/fund/daily-info/nav",
                        {"proj_id": ref["proj_id"], "fund_class_name": qcls(ref)},
                        "start_nav_date", "end_nav_date", start, end)
    if items is None:
        raise RuntimeError("API ไม่รับช่วงวันที่ของ NAV")
    for it in items:
        if ref["cls"] and (it.get("fund_class_name") or "").strip() not in ("", ref["cls"]):
            continue
        nav = num(it.get("last_val"))
        if nav and nav > 0:
            out[str(it["nav_date"])[:10]] = (nav, num(it.get("net_asset")))
    return out


def update_nav(code, ref):
    rows = load_nav(code)
    want_start = TODAY - dt.timedelta(days=365 * HIST_YEARS + 20)
    if rows and d(min(rows)) <= want_start + dt.timedelta(days=30):
        start = d(max(rows)) - dt.timedelta(days=10)
    elif rows:  # มีบ้างแต่ย้อนไม่ถึง 5 ปี: เติมช่วงต้น (กองอายุน้อยจะไม่มีอยู่แล้ว)
        rows.update(fetch_nav(ref, want_start, d(min(rows))))
        start = d(max(rows)) - dt.timedelta(days=10)
    else:
        start = want_start
    rows.update(fetch_nav(ref, start, TODAY))
    cutoff = (want_start - dt.timedelta(days=30)).isoformat()
    rows = {k: v for k, v in rows.items() if k >= cutoff}
    save_nav(code, rows)
    return rows


# ---------------------------------------------------------------- meta (fees, risk, profile, dividends)
def pick_latest(items):
    if not items:
        return []
    best = max((i.get("start_date") or "") for i in items)
    return [i for i in items if (i.get("start_date") or "") == best]


def fee_of(items, keys, bad=()):
    for it in items:
        desc = (it.get("fee_type_desc") or "")
        if any(k.lower() in desc.lower() for k in keys) and not any(b in desc for b in bad):
            v = num(it.get("actual_value"))
            return v if v is not None else num(it.get("rate"))
    return None


def update_meta(code, ref):
    p = os.path.join(ROOT, "data", "meta", safe(code) + ".json")
    m = jload(p, {})
    if m.get("fetched") and (TODAY - d(m["fetched"])).days < META_MAX_AGE_DAYS:
        return m
    pid, cls = ref["proj_id"], ref["cls"]
    prof = get_all("/v2/fund/general-info/profiles", {"project_info": pid}, max_pages=3)
    prof = [r for r in prof if r.get("proj_id") == pid]
    pr = next((r for r in prof if cls and (r.get("fund_class_name") or "").strip() == cls), prof[0] if prof else {})
    fees = pick_latest(try_all("/v2/fund/factsheet/fees", {"proj_id": pid, "fund_class_name": qcls(ref), "latest": "true"}, 3))
    if not fees:
        fees = try_all("/v2/fund/general-info/mutual-fund-fees", {"proj_id": pid, "fund_class_name": qcls(ref)}, 3)
    risk = pick_latest(try_all("/v2/fund/factsheet/risk-spectrum", {"proj_id": pid, "latest": "true"}, 2))
    rs = (risk[0].get("risk_spectrum") if risk else "") or ""
    mrisk = re.match(r"RS(\d)", rs)
    divs = try_all("/v2/fund/daily-info/dividend-history", {"proj_id": pid}, 10)
    cutoff = (TODAY - dt.timedelta(days=365 * HIST_YEARS + 60)).isoformat()
    divs = [x for x in divs if str(x.get("book_close_date") or x.get("dividend_date") or "")[:10] >= cutoff]
    if cls:
        divs = [x for x in divs if (x.get("class_abbr_name") or cls) in (cls, "main")]
    amc = (pr.get("comp_name_th") or pr.get("comp_name_en") or pr.get("unique_id") or "")
    amc = re.sub(r"^บริษัท(หลักทรัพย์จัดการกองทุน)?\s*|\s*จำกัด.*$", "", amc).strip()
    m = {
        "fetched": TODAY.isoformat(),
        "name": pr.get("proj_name_th") or pr.get("proj_name_en") or code,
        "amc": amc,
        "cat": pr.get("policy_desc") or "",
        "fe": pr.get("feederfund_master_fund") or "",
        "fx": pr.get("exchange_rate_protection_policy") or "",
        "tax": pr.get("fund_class_tax_incentive_type") or "",
        "risk": int(mrisk.group(1)) if mrisk else None,
        "risk_raw": rs,
        "ff": fee_of(fees, ["Front-end", "การขาย"], bad=("รับซื้อคืน",)),
        "mf": fee_of(fees, ["Management", "การจัดการ"]),
        "ter": fee_of(fees, ["Total Expense", "รวมทั้งหมด"]),
        "divs": sorted({(str(x.get("book_close_date") or x.get("dividend_date"))[:10], num(x.get("dividend_value")))
                        for x in divs if num(x.get("dividend_value"))}),
    }
    jsave(p, m)
    return m


# ---------------------------------------------------------------- metrics
def total_return_series(rows, divs):
    """ดัชนีผลตอบแทนรวม (นำปันผลกลับไปลงทุน) จาก NAV ต่อหน่วย"""
    dates = sorted(k for k, v in rows.items() if v[0])
    divs = sorted((a, b) for a, b in divs if a and b)
    out, tr, prev, j = [], 1.0, None, 0
    for k in dates:
        nav = rows[k][0]
        div = 0.0
        while j < len(divs) and divs[j][0] <= k:
            if prev is not None and divs[j][0] > prev[0]:
                div += divs[j][1]
            j += 1
        if prev is not None:
            tr *= (nav + div) / prev[1]
        out.append((k, tr))
        prev = (k, nav)
    return out


def at_or_before(series, day):
    lo, hi, best = 0, len(series) - 1, None
    while lo <= hi:
        mid = (lo + hi) // 2
        if series[mid][0] <= day:
            best, lo = mid, mid + 1
        else:
            hi = mid - 1
    return best


def metrics(series):
    m = {}
    if len(series) < 2:
        return m
    last_day = d(series[-1][0])
    last = series[-1][1]
    first_day = d(series[0][0])
    spans = {"3M": 91, "6M": 182, "1Y": 365, "3Y": 365 * 3, "5Y": 365 * 5}
    for k, days in spans.items():
        target = last_day - dt.timedelta(days=days)
        if first_day > target + dt.timedelta(days=10):
            m["r" + k] = None
            continue
        i = at_or_before(series, target.isoformat())
        i = 0 if i is None else i
        r = last / series[i][1]
        yrs = days / 365
        m["r" + k] = round(((r ** (1 / yrs)) - 1) * 100 if yrs > 1 else (r - 1) * 100, 2)
    ytd_i = at_or_before(series, dt.date(last_day.year - 1, 12, 31).isoformat())
    m["rYTD"] = round((last / series[ytd_i][1] - 1) * 100, 2) if ytd_i is not None else None
    for k, days in (("1Y", 365), ("3Y", 365 * 3), ("5Y", 365 * 5)):
        if m.get("r" + k) is None:
            m["sd" + k] = None
            continue
        start = (last_day - dt.timedelta(days=days)).isoformat()
        win = [v for day, v in series if day >= start]
        rets = [win[i] / win[i - 1] - 1 for i in range(1, len(win))]
        if len(rets) < 20:
            m["sd" + k] = None
            continue
        per_year = len(rets) / (days / 365)
        mu = sum(rets) / len(rets)
        var = sum((x - mu) ** 2 for x in rets) / (len(rets) - 1)
        m["sd" + k] = round(math.sqrt(var) * math.sqrt(per_year) * 100, 2)
    win_k = "3Y" if m.get("r3Y") is not None else "1Y"
    start = (last_day - dt.timedelta(days=365 * (3 if win_k == "3Y" else 1))).isoformat()
    peak, mdd = None, 0.0
    for day, v in series:
        if day < start:
            continue
        peak = v if peak is None or v > peak else peak
        mdd = min(mdd, v / peak - 1)
    m["mdd"] = round(mdd * 100, 2)
    m["mddP"] = win_k
    return m


# ---------------------------------------------------------------- main
def main():
    if not KEYS:
        sys.exit("ยังไม่ได้ตั้ง SEC_API_KEY (ดูวิธีใน README.md)")
    cfg = jload(os.path.join(ROOT, "funds.json"), None)
    if not cfg:
        sys.exit("อ่าน funds.json ไม่ได้")
    overrides = cfg.get("overrides") or {}
    res_p = os.path.join(ROOT, "data", "resolved.json")
    resolved = jload(res_p, {})
    funds, errors = [], []
    limit = int(os.environ.get("FUNDS_LIMIT") or 0)
    search = [x.strip() for x in (os.environ.get("SEARCH") or "").split(",") if x.strip()]
    if search:   # โหมดค้นหาชื่อกอง: พิมพ์รายการโครงการที่ตรงคำค้น แล้วจบ
        summ = os.environ.get("GITHUB_STEP_SUMMARY")
        out = ["| คำค้น | NAV | รหัส class | proj_id | ชื่อ |", "|---|---|---|---|---|"]
        for q in search:
            rows = get_all("/v2/fund/general-info/profiles", {"project_info": q}, max_pages=2)[:60]
            log(f"== ค้นหา '{q}': {len(rows)} แถว")
            seen = set()
            for r in rows:
                if (r.get("cancel_date") or "").strip():
                    continue
                k = (r.get("proj_id"), r.get("fund_class_name"))
                if k in seen:
                    continue
                seen.add(k)
                cls = (r.get("fund_class_name") or "").strip() or "main"
                ok = "NAV" if "&" not in cls and nav_probe(r["proj_id"], cls) else "-"
                log(f"   {ok:3} {r.get('proj_abbr_name')} | class={cls} | {r.get('proj_id')} | {(r.get('proj_name_th') or '')[:60]}")
                if ok == "NAV":
                    out.append(f"| {q} | ✓ | {cls} | {r.get('proj_id')} | {(r.get('proj_name_th') or '')[:60]} |")
        if summ:
            with open(summ, "a", encoding="utf-8") as fh:
                fh.write("\n".join(out) + "\n")
        return
    only = [x.strip() for x in (os.environ.get("CODES") or "").split(",") if x.strip()]
    groups = {"test": only} if only else cfg["groups"]
    for g, codes in groups.items():
        for code in (codes[:limit] if limit else codes):
            try:
                ref = resolved.get(code) if code not in overrides else None
                if not ref:
                    ref = resolve(code, overrides)
                    if not ref:
                        errors.append(f"{code}: หากองไม่เจอใน ก.ล.ต. (ใส่ proj_id ใน overrides ของ funds.json)")
                        log("!!", errors[-1])
                        continue
                    resolved[code] = ref
                    jsave(res_p, resolved)
                if DEBUG:
                    log(f"  [debug] {code} -> {ref}")
                rows = update_nav(code, ref)
                if not rows:
                    errors.append(f"{code}: ไม่มีข้อมูล NAV")
                    log("!!", errors[-1])
                    continue
                meta = update_meta(code, ref)
                series = total_return_series(rows, meta.get("divs") or [])
                last = max(rows)
                f = {"c": code, "g": g, "proj_id": ref["proj_id"],
                     "name": meta.get("name"), "amc": meta.get("amc"), "cat": meta.get("cat"),
                     "fe": meta.get("fe"), "fx": meta.get("fx"), "risk": meta.get("risk"),
                     "ff": meta.get("ff"), "mf": meta.get("mf"), "ter": meta.get("ter"),
                     "nav": rows[last][0], "aum": rows[last][1], "dt": last,
                     "hist": series[0][0] if series else None}
                f.update(metrics(series))
                funds.append(f)
                log(f"ok {code:18} NAV {f['nav']} ({last})  1Y {f.get('r1Y')}  3Y {f.get('r3Y')}")
            except Exception as e:  # กองเดียวพังไม่ให้ทั้งรอบพัง
                errors.append(f"{code}: {type(e).__name__}: {e}")
                log("!!", errors[-1])
    total = sum(min(len(v), limit) if limit else len(v) for v in groups.values())
    if limit or only:
        log(f"\nโหมดทดสอบ: {len(funds)}/{total} กอง ไม่เขียน docs/data.js")
        for f in funds:
            log(f"  {f['c']}: NAV {f['nav']} @ {f['dt']} ff={f['ff']} mf={f['mf']} ter={f['ter']} risk={f['risk']} 1Y={f.get('r1Y')} 3Y={f.get('r3Y')} sd3Y={f.get('sd3Y')} mdd={f.get('mdd')}")
        for e in errors:
            log("  -", e)
        return
    if len(funds) < max(1, total * 0.6):
        sys.exit(f"ได้ข้อมูลแค่ {len(funds)}/{total} กอง จึงไม่อัปเดตหน้าเว็บ\n" + "\n".join(errors))
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=7)))
    data = {"updated": now.strftime("%Y-%m-%d %H:%M"), "source": "สำนักงาน ก.ล.ต. (SEC Open API)",
            "funds": funds, "errors": errors}
    with open(os.path.join(ROOT, "docs", "data.js"), "w", encoding="utf-8") as fh:
        fh.write("window.FUND_DATA=" + json.dumps(data, ensure_ascii=False, separators=(",", ":")) + ";\n")
    log(f"\nเสร็จ: {len(funds)}/{total} กอง, เรียก API {CALLS} ครั้ง")
    for e in errors:
        log("  -", e)


if __name__ == "__main__":
    main()
