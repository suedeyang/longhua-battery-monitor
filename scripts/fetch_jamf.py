"""從 Jamf School 抓全校 iPad 電量，算出需要追蹤的平板，輸出成監控後台用的 data.json。

龍華國小版：由石門國小開源專案 cagoooo/ipad-battery-monitor（MIT）改寫，
原版連 Jamf Pro（OAuth／帳密換 token），本版改連 Jamf School。

只用 Python 標準函式庫（GitHub Actions 不必安裝套件）。
憑證只從環境變數讀取（在 GitHub 放在 Secrets）：
  JAMF_BASE_URL      例：https://twboekaohsiung.jamfcloud.com/api
  JAMF_NETWORK_ID    Jamf School 的 Network ID（MDM Server URL 的 network= 值）
  JAMF_API_KEY       Jamf School API 金鑰（唯讀即可，本程式只做 GET）
  JAMF_LOCATION_ID   本校 Location ID（例：198）。市府租戶下有多校裝置，
                     程式抓完立刻依此過濾，非本校紀錄不保留、不寫入任何檔案。
  GCHAT_WEBHOOK      （選填）Google Chat 聊天室的 Webhook 網址，有新問題時推播

與 Jamf Pro 版的差異：
  - 認證：HTTP Basic（base64(NetworkID:APIKey)），並帶 X-Server-Protocol-Version: 3
  - 端點：GET /api/devices 一次取回租戶全部裝置，再依 locationId 過濾
  - 時間欄位：Jamf School 只有 lastCheckin，沒有 Pro 版分開的
    lastInventoryUpdateDate（電量回報）與 lastContactDate（連線）。
    本版 reportedAt 與 contactAt 都用 lastCheckin，因此原版「有連線但沒回報電量」
    與「失聯」的區分會合併成「多久沒回報」（門檻不變：72 小時淡色提醒、120 小時失聯）。
  - 金鑰唯讀：不呼叫 refresh（POST /api/devices/{udid}/refresh），
    電量新鮮度依平板自己的回報節奏。

輸出的 data.json 只放「裝置名稱、資產編號、電量、回報時間、機型、群組名稱」，
不放序號、UDID、使用者、網路資訊等。裝置 id 用 UDID 的 SHA-256 雜湊前 16 碼
（穩定對應歷史紀錄，但無法反推出 UDID）。
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hashlib
import json
import os
import re
import sys
import urllib.error
import urllib.request

UTC = dt.timezone.utc
HISTORY_MAX = 240          # 每台紀錄的保險上限
HISTORY_FULL_HOURS = 48    # 最近這段時間的紀錄全部保留（判斷規則只看這段）
HISTORY_BUCKET_HOURS = 3   # 更舊的紀錄每幾小時留一筆
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_config(path=None):
    """讀 config.json（學校名稱、分車、門檻），並設定下面會用到的全域值。"""
    global CFG, TPE, LOW, CRITICAL, NIGHT_FULL, STALE_HOURS, SOFT_STALE_HOURS, HISTORY_DAYS, NIGHT_START, NIGHT_END, CARTS, OTHER, CLASSIFY_ORDER, NAME_PATTERN, AUTO_CART_LABEL, AUTO_CART_KIND, TEACHER_KEYS, DYNAMIC_CARTS
    CFG = json.load(open(path or os.path.join(ROOT, "config.json"), encoding="utf-8"))
    th = CFG.get("thresholds", {})
    LOW = th.get("low", 50)                  # 低於這個百分比 → 需要追蹤
    CRITICAL = th.get("critical", 20)        # 低於這個百分比 → 危險
    NIGHT_FULL = th.get("nightFull", 80)     # 半夜還在充電車裡，電量應該要超過這個值
    SOFT_STALE_HOURS = th.get("softStaleHours", 72)   # 超過這麼久沒回報 → 畫面淡色提醒（還沒到失聯）
    STALE_HOURS = th.get("staleHours", 120)   # 超過這麼久沒回報（5 天，撐得過週末與連假）→ 失聯
    HISTORY_DAYS = CFG.get("historyDays", 14)
    TPE = dt.timezone(dt.timedelta(hours=CFG.get("utcOffsetHours", 8)))  # 學校所在時區
    hm = lambda s: tuple(int(x) for x in s.split(":"))
    NIGHT_START = hm(CFG.get("night", {}).get("start", "00:00"))
    NIGHT_END = hm(CFG.get("night", {}).get("end", "07:30"))
    # 分車規則：每台車可設定 prefix（比對裝置名稱／資產編號）與 group（比對 Jamf 群組名稱）
    CARTS = []
    for c in CFG.get("carts", []):
        CARTS.append({
            "prefix": (c.get("prefix") or "").upper(),
            "group": (c.get("group") or "").strip(),
            "key": str(c.get("key") or ""),
            "keyPrefix": str(c.get("keyPrefix") or ""),
            "keyPattern": c.get("keyPattern") or "",
            "label": c["label"],
            "kind": c.get("kind", "student"),
        })
    # 比對順序：group（Jamf 群組名稱）→ pattern（命名規則擷取）→ name（裝置名稱代號）→ assetTag（資產編號代號）
    CLASSIFY_ORDER = [s for s in CFG.get("classifyOrder", ["group", "pattern", "name", "assetTag"])
                      if s in ("group", "pattern", "name", "assetTag")]
    # 命名規則：regex 需含具名群組 key（分車鍵）與 slot（格號數字），例：111-A01
    pat = CFG.get("namePattern") or ""
    NAME_PATTERN = re.compile(pat) if pat else None
    OTHER = CFG.get("otherLabel", "其他")
    # 自動建車：pattern 擷取到鍵但 carts 未列時，用 autoCartLabel 產生標籤（如 A→A車）
    AUTO_CART_LABEL = CFG.get("autoCartLabel", "{key}車")
    AUTO_CART_KIND = CFG.get("autoCartKind", "student")
    TEACHER_KEYS = {str(k) for k in CFG.get("teacherKeys", [])}
    DYNAMIC_CARTS = {}
    return CFG


def log(*a):
    print(*a, file=sys.stderr, flush=True)


class JamfSchool:
    """Jamf School API（唯讀）：Basic 認證，GET /api/devices。"""

    def __init__(self, base_url: str, network_id: str, api_key: str):
        self.base = base_url.rstrip("/")
        token = base64.b64encode(f"{network_id}:{api_key}".encode()).decode()
        self.headers = {
            "Authorization": "Basic " + token,
            "X-Server-Protocol-Version": "3",
            "Accept": "application/json",
        }

    def devices(self, location_id=None):
        # 2026-12-19 實測：?location=198 可在伺服器端只回本校 837 台
        # （1.09 MB；不帶參數是全租戶 45,615 台、53.6 MB；?locationId= 無效）。
        # 客戶端 sanitize 仍會再依 locationId 過濾一次，雙重保險。
        path = "/devices"
        if location_id:
            path += f"?location={location_id}"
        req = urllib.request.Request(self.base + path, headers=self.headers)
        with urllib.request.urlopen(req, timeout=120) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        return extract_list(payload)


def extract_list(payload):
    """Jamf School 回傳可能是清單本身，或包在 devices/results/data/items 裡。"""
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for key in ("devices", "results", "data", "items"):
            if isinstance(payload.get(key), list):
                return payload[key]
    return []


def group_names(raw):
    """groups 欄位可能是字串清單，也可能是含 name 的物件清單；統一取出名稱。"""
    out = []
    if isinstance(raw, list):
        for g in raw:
            if isinstance(g, str) and g.strip():
                out.append(g.strip())
            elif isinstance(g, dict):
                name = g.get("name") or g.get("groupName") or ""
                if str(name).strip():
                    out.append(str(name).strip())
    return out


def sanitize(raw_devices, location_id):
    """過濾＋欄位白名單：只留本校、未刪除的裝置，且只留必要欄位。

    序號、UDID 原文、使用者（owner）、網路資訊等在此丟棄，之後的流程完全看不到。
    裝置 id 以 UDID 的 SHA-256 雜湊代替（對應歷史紀錄用，無法反推）。
    """
    out = []
    for x in raw_devices:
        if not isinstance(x, dict):
            continue
        if str(x.get("locationId")) != str(location_id):
            continue
        if x.get("inTrash") is True:
            continue
        udid = str(x.get("UDID") or "")
        did = hashlib.sha256(udid.encode()).hexdigest()[:16] if udid else ""
        bat = x.get("batteryLevel")
        if isinstance(bat, str):
            try:
                bat = float(bat)
            except ValueError:
                bat = None
        # Jamf School 的 batteryLevel 是 0–1 小數（1＝100%），換算成百分比
        if isinstance(bat, (int, float)) and 0 <= bat <= 1:
            bat = round(bat * 100)
        if isinstance(bat, float) and bat.is_integer():
            bat = int(bat)
        out.append({
            "id": did,
            "udid": udid,
            "name": str(x.get("name") or ""),
            "assetTag": str(x.get("assetTag") or ""),
            "model": model_name(x.get("model")),
            "battery": bat if isinstance(bat, (int, float)) else None,
            "lastCheckin": fix_checkin(x.get("lastCheckin")),
            "groups": group_names(x.get("groups")),
        })
    return out


def model_name(m):
    """Jamf School 的 model 是物件（{name, identifier, type}），取顯示名稱。"""
    if isinstance(m, dict):
        return str(m.get("name") or m.get("identifier") or "")
    return str(m or "")


def fix_checkin(s):
    """Jamf School 的 lastCheckin 是台灣本地時間卻帶 Z 後綴（實測：抓取當下出現
    未來時間）。把牆鐘時間視為台灣時間，換算成真正的 UTC ISO 字串。"""
    if not s:
        return s
    try:
        v = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return s
    local = v.replace(tzinfo=None).replace(tzinfo=TPE)
    return iso(local)


def parse_time(s):
    if s is None or s == "":
        return None
    if isinstance(s, (int, float)):  # epoch 秒或毫秒
        v = float(s) / 1000 if float(s) > 1e11 else float(s)
        try:
            return dt.datetime.fromtimestamp(v, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    try:
        value = dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def iso(t):
    return t.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ") if t else None


def _prefix_match(prefix, text):
    if not prefix:
        return False
    return re.search(rf"(^|[-_]){re.escape(prefix)}[-_]", (text or "").upper()) is not None


def _trailing_slot(*texts):
    for text in texts:
        m = re.search(r"-(\d+)\s*$", (text or "").upper())
        if m:
            return int(m.group(1))
    return None


def _pattern_key_slot(name: str):
    """用 config 的 namePattern 從裝置名稱擷取 (分車鍵, 格號)；不符合回傳 (None, None)。"""
    if not NAME_PATTERN:
        return None, None
    m = NAME_PATTERN.search(name or "")
    if not m:
        return None, None
    gd = m.groupdict()
    key = gd.get("key")
    slot = int(gd["slot"]) if gd.get("slot") else None
    return (str(key) if key is not None else None), slot


def _key_match(cart, key):
    if key is None:
        return False
    if cart["key"] and cart["key"] == key:
        return True
    if cart["keyPrefix"] and key.startswith(cart["keyPrefix"]):
        return True
    if cart["keyPattern"] and re.fullmatch(cart["keyPattern"], key):
        return True
    return False


def classify(name: str, asset_tag: str, groups):
    """分車：依 config 的 classifyOrder 依序比對。

    group：Jamf 群組名稱；pattern：namePattern 擷取的分車鍵
    （龍華命名「111-A01」＝班級 111、A 車 01 格，鍵為字母段 A）；
    name／assetTag：代號 prefix。格號優先取 pattern 擷取的數字，否則取名稱最後一段數字。
    pattern 有擷取到鍵但 config 未列該車時，依 autoCart 設定自動建車（標籤如「A車」）。
    比對不到歸「其他」。
    """
    pkey, pslot = _pattern_key_slot(name)
    slot = pslot if pslot is not None else _trailing_slot(name, asset_tag)
    for source in CLASSIFY_ORDER:
        for cart in CARTS:
            if source == "group" and cart["group"]:
                want = cart["group"].casefold()
                if any(want == g.casefold() or want in g.casefold() for g in groups):
                    return cart["prefix"] or cart["key"] or cart["label"], cart["label"], cart["kind"], slot
            elif source == "pattern" and _key_match(cart, pkey):
                return pkey, cart["label"], cart["kind"], slot
            elif source == "name" and _prefix_match(cart["prefix"], name):
                return cart["prefix"], cart["label"], cart["kind"], slot
            elif source == "assetTag" and _prefix_match(cart["prefix"], asset_tag):
                return cart["prefix"], cart["label"], cart["kind"], slot
    if pkey:
        kind = "teacher" if pkey in TEACHER_KEYS else AUTO_CART_KIND
        label = AUTO_CART_LABEL.replace("{key}", pkey)
        DYNAMIC_CARTS[pkey] = label
        return pkey, label, kind, slot
    return "OTHER", OTHER, "other", slot if pkey is not None else None


def is_night(t: dt.datetime):
    hm = t.astimezone(TPE).timetuple()[3:5]
    if NIGHT_START <= NIGHT_END:
        return NIGHT_START <= hm < NIGHT_END
    return hm >= NIGHT_START or hm < NIGHT_END  # 例如 22:00～06:00 跨過午夜


def night_date(t: dt.datetime):
    """這筆回報屬於哪一晚：跨午夜的時段（例如 22:00～06:00）算到隔天。"""
    local = t.astimezone(TPE)
    if NIGHT_START > NIGHT_END and local.timetuple()[3:5] >= NIGHT_START:
        local += dt.timedelta(days=1)
    return local.strftime("%Y-%m-%d")


def charged_since(hist, since_iso, rise=2):
    """從某次回報之後，電量有沒有比途中最低點高出 rise% 以上（代表有接上充電）。"""
    t0 = parse_time(since_iso)
    low = None
    for t, b in hist:
        if parse_time(t) < t0:
            continue
        if low is not None and b >= low + rise:
            return True
        low = b if low is None else min(low, b)
    return False


def thin_history(hist):
    """hist 已依時間排序。每 30 分鐘一筆全留的話幾天就爆量，所以舊紀錄抽樣，才能留滿 14 天。"""
    if not hist:
        return []
    full_from = parse_time(hist[-1][0]) - dt.timedelta(hours=HISTORY_FULL_HOURS)
    old, recent = {}, []
    for p in hist:
        t = parse_time(p[0])
        if t >= full_from:
            recent.append(p)
        else:
            old[int(t.timestamp() // (HISTORY_BUCKET_HOURS * 3600))] = p  # 同一時段只留最後一筆
    return (list(old.values()) + recent)[-HISTORY_MAX:]


def build(devs, prev, now):
    prev_by_id = {str(d["id"]): d for d in prev.get("devices", [])}
    cutoff = now - dt.timedelta(days=HISTORY_DAYS)
    out = []
    for x in devs:
        did = x["id"]
        name = x["name"]
        cart, cart_label, kind, slot = classify(name, x["assetTag"], x["groups"])
        bat = x["battery"]
        # Jamf School 只有 lastCheckin：回報時間與連線時間都用它
        rep = parse_time(x["lastCheckin"])
        contact = rep

        hist = [list(p) for p in prev_by_id.get(did, {}).get("history", [])]
        if rep and bat is not None and all(p[0] != iso(rep) for p in hist):
            hist.append([iso(rep), bat])
        # 依時間排好：偶爾會把「回報時間」倒回比較舊的一筆，不排序的話最新一筆會算錯
        uniq = {p[0]: p for p in hist if parse_time(p[0]) and parse_time(p[0]) >= cutoff}  # 同一時間只留一筆
        hist = thin_history(sorted(uniq.values(), key=lambda p: parse_time(p[0])))

        flags = []
        night_of = None  # 「半夜沒充飽」是哪一晚（台灣日期），每晚各提醒一次
        age_h = (now - rep).total_seconds() / 3600 if rep else None
        if bat is not None:
            if bat < CRITICAL:
                flags.append("critical")
            elif bat < LOW:
                flags.append("low")
        if age_h is None or age_h > STALE_HOURS:
            flags.append("stale")
        if kind == "student":
            # 半夜（預設 00:00–07:30）回報時電量還不到 80% → 很可能整晚沒充到電
            recent_night = [p for p in hist if is_night(parse_time(p[0]))
                            and (now - parse_time(p[0])).total_seconds() < 20 * 3600]
            # 但之後若已回升到 80% 以上，或半夜之後電量開始往上升（線重新插好、有在充），就不必再追
            if recent_night and recent_night[-1][1] < NIGHT_FULL and hist[-1][1] < NIGHT_FULL \
                    and not charged_since(hist, recent_night[-1][0]):
                flags.append("night")
                night_of = night_date(parse_time(recent_night[-1][0]))
            # 跟「至少 2 小時前」的那次回報比：兩次都低於 50%，而且沒有回升
            # （回報間隔不固定，所以找「至少 2 小時前」的那一筆來比，不只比相鄰兩次）
            if len(hist) >= 2:
                t2, b2 = parse_time(hist[-1][0]), hist[-1][1]
                older = [p for p in hist[:-1] if (t2 - parse_time(p[0])).total_seconds() >= 2 * 3600]
                if older:
                    b1 = older[-1][1]
                    if b1 < LOW and b2 < LOW and b2 <= b1 + 2:
                        flags.append("persist")
        trend = None
        if len(hist) >= 2 and rep and hist[-1][0] == iso(rep):
            trend = hist[-1][1] - hist[-2][1]

        out.append({
            "id": did, "udid": x.get("udid", ""), "name": name, "assetTag": x["assetTag"], "cart": cart, "cartLabel": cart_label,
            "kind": kind, "slot": slot, "model": x["model"], "battery": bat,
            "reportedAt": iso(rep), "contactAt": iso(contact), "trend": trend,
            "flags": flags, "nightOf": night_of, "history": hist,
        })
    return out


def summarize(devices):
    s = {"total": len(devices)}
    for f in ("critical", "low", "night", "persist", "stale"):
        s[f] = sum(1 for d in devices if f in d["flags"])
    s["needCheck"] = sum(1 for d in devices if d["kind"] == "student" and "stale" not in d["flags"] and
                         any(f in d["flags"] for f in ("critical", "low", "night", "persist")))
    return s


ALERT_FLAGS = ("critical", "night", "persist")


def alert_tags(d):
    """這台現在要通知的標記；「半夜沒充飽」帶上是哪一晚，例如 night@2026-11-27。"""
    tags = {f for f in d["flags"] if f in ALERT_FLAGS and f != "night"}
    if "night" in d["flags"]:
        tags.add("night@" + (d.get("nightOf") or ""))
    return tags


def notify(devices, prev, now):
    """同一台平板出現「新的」問題標記才推播。

    alerted 記的是每台「已經通知過的標記」，例如 {"a1b2…": "critical,night@2026-11-27"}。
    平板每小時回報一次也不會重複通知；某個標記解除後又出現，才會再通知。
    「半夜沒充飽」每晚各算一次：前一晚通知過、隔天半夜還是沒充飽，會再提醒一次。
    """
    hook = os.environ.get("GCHAT_WEBHOOK")
    by_id = {d["id"]: d for d in devices}
    known = {}
    for k, v in prev.get("alerted", {}).items():
        d = by_id.get(k)
        if not d:
            continue
        cur = alert_tags(d)
        if re.match(r"\d{4}-", str(v)):
            # 舊格式（記回報時間）：當作現在的標記都通知過了，避免改版後一次重推；
            # 「連續低電量」是這版才修好的判斷，第一次出現仍要通知
            known[k] = cur - {"persist"}
        else:
            old = set(filter(None, str(v).split(",")))
            if "night" in old:  # 沒有日期的舊寫法：當作這一晚已經通知過
                old = (old - {"night"}) | {t for t in cur if t.startswith("night@")}
            known[k] = old & cur  # 已解除的標記拿掉，之後再出現會再通知
    fresh = []
    for d in devices:
        if (d["kind"] == "student" and d["reportedAt"] and "stale" not in d["flags"]
                and alert_tags(d) - known.get(d["id"], set())):
            fresh.append(d)
    if hook and fresh:
        reason = {"critical": "電量危險", "night": "半夜沒充飽", "persist": "連續低電量"}
        batch = sorted(fresh, key=lambda d: (d["cart"], d["slot"] or 0))[:30]
        lines = [f"🔋 *平板電量警示*（{now.astimezone(TPE):%m/%d %H:%M}）本次列出 {len(batch)} 台需要檢查的平板："]
        for d in batch:
            tags = "、".join(reason[f] for f in d["flags"] if f in reason)
            lines.append(f"• {d['cartLabel']} {d['slot'] or ''} 號（{d['name']}）{d['battery']}%｜{tags}")
        site = os.environ.get("SITE_URL")
        if site:
            lines.append(f"👉 監控後台：{site}")
        try:
            req = urllib.request.Request(hook, method="POST", data=json.dumps({"text": chr(10).join(lines)}).encode(),
                                         headers={"Content-Type": "application/json; charset=UTF-8"})
            urllib.request.urlopen(req, timeout=20).read()
            for d in batch:  # 只記實際列出的平板；其餘留待下一輪推播
                known[d["id"]] = known.get(d["id"], set()) | alert_tags(d)
            log(f"已推播 {len(batch)} 台，另有 {len(fresh) - len(batch)} 台待下次推播")
        except Exception as e:  # 推播失敗不影響後台更新
            log("推播失敗：", type(e).__name__)
    # 只保留還有問題標記的平板，避免紀錄無限長大
    return {k: ",".join(sorted(v)) for k, v in known.items() if v}


def load_previous(path):
    """讀取並檢查上一輪資料；損壞或缺失時停止，避免以空資料覆蓋歷史。"""
    with open(path, encoding="utf-8") as f:
        prev = json.load(f)
    if not isinstance(prev, dict) or not parse_time(prev.get("generatedAt")):
        raise ValueError("上一輪資料缺少有效的產生時間")
    devices, alerted = prev.get("devices"), prev.get("alerted")
    if not isinstance(devices, list) or not isinstance(alerted, dict):
        raise ValueError("上一輪資料缺少裝置清單或通知狀態")
    if any(not isinstance(d, dict) or "id" not in d or not isinstance(d.get("history"), list) for d in devices):
        raise ValueError("上一輪裝置紀錄格式不正確")
    return prev


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prev", default="prev.json")
    ap.add_argument("--out", default="site/data.json")
    ap.add_argument("--config", default=None, help="預設是專案根目錄的 config.json")
    ap.add_argument("--mock", default=None, help="測試用：讀取本機 JSON 檔代替 Jamf School API 回傳")
    a = ap.parse_args()
    load_config(a.config)
    try:
        prev = load_previous(a.prev)
    except (OSError, ValueError, TypeError) as e:
        raise SystemExit(f"無法使用上一輪資料，為保護紀錄已停止更新：{e}") from e
    now = dt.datetime.now(UTC)

    location_id = os.environ.get("JAMF_LOCATION_ID") or CFG.get("jamfLocationId")
    if not location_id:
        raise SystemExit("缺少 JAMF_LOCATION_ID（本校 Location ID），為避免抓到其他學校資料已停止")
    if a.mock:
        payload = json.load(open(a.mock, encoding="utf-8"))
        raw = extract_list(payload)
        log(f"測試模式：讀取 {a.mock}，共 {len(raw)} 台原始裝置")
    else:
        jamf = JamfSchool(os.environ["JAMF_BASE_URL"], os.environ["JAMF_NETWORK_ID"],
                          os.environ["JAMF_API_KEY"])
        raw = jamf.devices(location_id)
        log(f"Jamf School 依 Location {location_id} 回傳 {len(raw)} 台裝置")
    devs = sanitize(raw, location_id)
    log(f"過濾後本校裝置 {len(devs)} 台（已排除其他學校與已刪除裝置）")
    if not devs:
        raise SystemExit("過濾後沒有本校裝置，請檢查 JAMF_LOCATION_ID 是否正確，已停止更新")

    devices = build(devs, prev, now)
    base_url = (os.environ.get("JAMF_BASE_URL") or CFG.get("jamfBaseUrl") or "").rstrip("/")
    console_url = base_url[:-4] if base_url.endswith("/api") else base_url
    data = {
        "generatedAt": iso(now),
        "school": CFG.get("school", {}),
        "thresholds": {"low": LOW, "critical": CRITICAL, "nightFull": NIGHT_FULL, "staleHours": STALE_HOURS, "softStaleHours": SOFT_STALE_HOURS,
                       "nightStart": "%02d:%02d" % NIGHT_START, "nightEnd": "%02d:%02d" % NIGHT_END},
        "carts": [c["label"] for c in CARTS] + [DYNAMIC_CARTS[k] for k in sorted(DYNAMIC_CARTS)] + [OTHER],
        # 詳情窗「到 Jamf 排查」按鈕用：只放主機網址（登入仍需網管自己輸入帳密），不放任何帳密
        "jamfUrl": (CFG.get("jamfConsoleUrl") or console_url).rstrip("/"),
        "summary": summarize(devices),
        "devices": devices,
        "alerted": notify(devices, prev, now),
        # Jamf School 版金鑰唯讀、不送 refresh 指令；保留欄位供前端相容（恆為 null）
        "inventoryCommandAt": None,
    }
    os.makedirs(os.path.dirname(a.out) or ".", exist_ok=True)
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
    log("完成：", json.dumps(data["summary"], ensure_ascii=False))


if __name__ == "__main__":
    main()
