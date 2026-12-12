"""Barysh Sync — забирает аукционы WoW Forever из официального API Blizzard и готовит данные для аддона Barysh.

Запуск:
    python sync.py            один проход: скачать новые снимки, обновить историю, записать Live.lua
    python sync.py --loop     работать постоянно: проверять каждые 10 минут
    python sync.py --stats    показать, что накоплено
    python sync.py --cloud    один проход в GitHub Actions: ключи из переменных окружения, результат в out/
    python sync.py --pull     один раз забрать готовый Live.lua из облака (GitHub)

Если в config.ini заполнен раздел [cloud] repo, ПК сам API не опрашивает: сканирует GitHub Actions,
а --loop только забирает оттуда свежий Live.lua.

Настройки — в config.ini рядом с этим файлом. Только стандартная библиотека Python 3.9+.
"""
import base64
import configparser
import email.utils
import gzip
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(HERE, "barysh.db")
LOG_PATH = os.path.join(HERE, "sync.log")

# ID аукционных домов Forever (одинаковы для всех регионов): дом -> (правила, фракция)
HOUSES = {
    110: ("pvp", "Alliance"), 111: ("normal", "Alliance"), 112: ("hardcore", "Alliance"),
    113: ("pvp", "Horde"), 114: ("normal", "Horde"), 115: ("hardcore", "Horde"),
    116: ("pvp", "Neutral"), 117: ("normal", "Neutral"), 118: ("hardcore", "Neutral"),
    119: ("roleplay", "Alliance"), 120: ("roleplay", "Horde"), 121: ("roleplay", "Neutral"),
    123: ("roleplay-pvp", "Alliance"), 124: ("roleplay-pvp", "Horde"), 125: ("roleplay-pvp", "Neutral"),
}
RULESET_ID = {"pvp": 1, "normal": 2, "roleplay": 3, "hardcore": 4, "roleplay-pvp": 15}

# Минимальный остаток времени по полосе: лот, исчезнувший раньше, — продан (или снят продавцом)
BAND = {"SHORT": 0, "MEDIUM": 1, "LONG": 2, "VERY_LONG": 3}
BAND_MIN = {0: 0, 1: 1800, 2: 7200, 3: 43200}
MAX_GAP = 12 * 3600          # продажи меряем только между снимками с разницей до 12 ч
HOUR_GAP = 2 * 3600 + 900    # по часам суток пишем только интервалы до ~2 ч: после сна/пропуска час продажи неизвестен
MV_DAYS = 14
KEEP_DAYS = 60
# Почасовая история цен (для графика 24 ч / 7 дн.): только для этих домов и самых оборотных предметов,
# чтобы база и Live.lua не разрастались. Меняется переменной BARYSH_HIST_HOUSES или [export] hist_houses.
HIST_HOUSES = {111}
PH_TOP = 2500          # сколько предметов с почасовой историей отдавать в аддон (по обороту за 7 дней)
PH_HOURS = 7 * 24


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S ") + msg
    try:
        print(line, flush=True)
    except (UnicodeEncodeError, OSError, AttributeError):   # консоль без нужной кодировки или без окна
        pass
    with open(LOG_PATH, "a", encoding="utf-8") as f:
        f.write(line + "\n")


# ---------------------------------------------------------------------------
# Настройки
# ---------------------------------------------------------------------------
def set_hist_houses(s):
    global HIST_HOUSES
    v = {int(x) for x in s.replace(" ", "").split(",") if x.isdigit()}
    if v:
        HIST_HOUSES = v


def load_cloud_config():
    """GitHub Actions: ключи — из секретов репозитория (переменные окружения), результат — в out/."""
    c = {
        "client_id": os.environ.get("BNET_CLIENT_ID", "").strip(),
        "client_secret": os.environ.get("BNET_CLIENT_SECRET", "").strip(),
        "region": os.environ.get("BARYSH_REGION", "eu").strip().lower(),
        "houses": [int(x) for x in os.environ.get("BARYSH_HOUSES", "111,114,117").replace(" ", "").split(",") if x],
        "addon_dir": os.path.join(HERE, "out"),
        "export_days": int(os.environ.get("BARYSH_EXPORT_DAYS", "14")),
        "loop_minutes": 10,
        # когда истекает токен GitHub в задании cron-job.org (ГГГГ-ММ-ДД): аддон заранее напомнит в игре
        "cron_exp": os.environ.get("CRON_TOKEN_EXPIRES", "").strip(),
    }
    set_hist_houses(os.environ.get("BARYSH_HIST_HOUSES", ""))
    if not c["client_id"] or not c["client_secret"]:
        sys.exit("Не заданы секреты BNET_CLIENT_ID и BNET_CLIENT_SECRET (Settings → Secrets and variables → Actions)")
    return c


def load_config(need_keys=True):
    cfg = configparser.ConfigParser()
    cfg.read(os.path.join(HERE, "config.ini"), encoding="utf-8")
    c = {
        "repo": cfg.get("cloud", "repo", fallback="").strip().strip("/"),
        "gh_token": cfg.get("cloud", "token", fallback="").strip(),
        "client_id": cfg.get("battlenet", "client_id", fallback="").strip(),
        "client_secret": cfg.get("battlenet", "client_secret", fallback="").strip(),
        "region": cfg.get("battlenet", "region", fallback="eu").strip().lower(),
        "houses": [int(x) for x in cfg.get("auctions", "houses", fallback="111,114,117").replace(" ", "").split(",") if x],
        "addon_dir": cfg.get("export", "addon_dir", fallback="").strip(),
        "export_days": cfg.getint("export", "days", fallback=14),
        "loop_minutes": cfg.getint("export", "loop_minutes", fallback=10),
    }
    set_hist_houses(cfg.get("export", "hist_houses", fallback=""))
    if need_keys and not c["repo"] and (not c["client_id"] or not c["client_secret"]):
        sys.exit("В config.ini не заполнены client_id и client_secret")
    if not c["addon_dir"]:
        c["addon_dir"] = r"A:\World of Warcraft\_forever_\Interface\AddOns\Barysh"
    return c


# ---------------------------------------------------------------------------
# API Blizzard
# ---------------------------------------------------------------------------
class Api:
    def __init__(self, cfg):
        self.cfg = cfg
        self.token, self.token_exp = None, 0

    def _token(self):
        if self.token and time.time() < self.token_exp - 300:
            return self.token
        basic = base64.b64encode(f"{self.cfg['client_id']}:{self.cfg['client_secret']}".encode()).decode()
        req = urllib.request.Request("https://oauth.battle.net/token", data=b"grant_type=client_credentials",
                                     headers={"Authorization": "Basic " + basic,
                                              "Content-Type": "application/x-www-form-urlencoded"})
        d = json.load(urllib.request.urlopen(req, timeout=30))
        self.token, self.token_exp = d["access_token"], time.time() + d.get("expires_in", 3600)
        return self.token

    def get(self, path, since=None):
        """Возвращает (json или None при 304, время Last-Modified в секундах)."""
        r = self.cfg["region"]
        url = f"https://{r}.api.blizzard.com{path}?namespace=dynamic-forever-{r}"
        headers = {"Authorization": "Bearer " + self._token(), "Accept-Encoding": "gzip"}
        if since:
            headers["If-Modified-Since"] = email.utils.formatdate(since, usegmt=True)
        for attempt in range(4):
            try:
                resp = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=180)
                body = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                lm = resp.headers.get("Last-Modified")
                ts = int(email.utils.parsedate_to_datetime(lm).timestamp()) if lm else int(time.time())
                return json.loads(body), ts
            except urllib.error.HTTPError as e:
                if e.code == 304:
                    return None, since
                if e.code in (429, 500, 502, 503, 504) and attempt < 3:
                    time.sleep(5 * (attempt + 1))
                    continue
                raise


# ---------------------------------------------------------------------------
# База истории (SQLite рядом со скриптом)
# ---------------------------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta(house INTEGER PRIMARY KEY, last_ts INTEGER);
CREATE TABLE IF NOT EXISTS prev(house INTEGER, id INTEGER, item INTEGER, qty INTEGER, band INTEGER, PRIMARY KEY(house, id));
CREATE TABLE IF NOT EXISTS days(house INTEGER, item INTEGER, day INTEGER, min INTEGER, medsum REAL, qtysum REAL,
    sold INTEGER, obs INTEGER, sec INTEGER, PRIMARY KEY(house, item, day));
CREATE TABLE IF NOT EXISTS cur(house INTEGER, item INTEGER, t INTEGER, min INTEGER, med INTEGER, qty INTEGER, n INTEGER,
    dp TEXT, PRIMARY KEY(house, item));
CREATE TABLE IF NOT EXISTS prof(house INTEGER, item INTEGER, hp TEXT, PRIMARY KEY(house, item));
CREATE TABLE IF NOT EXISTS scans(house INTEGER, t INTEGER, auctions INTEGER, items INTEGER, idx REAL, turnover REAL,
    PRIMARY KEY(house, t));
CREATE TABLE IF NOT EXISTS act(house INTEGER, how INTEGER, value REAL, n INTEGER, PRIMARY KEY(house, how));
-- продажи по часам (местное время ПК): hidx = номер часа от 1970 по местному времени
CREATE TABLE IF NOT EXISTS hs(house INTEGER, item INTEGER, hidx INTEGER, sold INTEGER, psum REAL, PRIMARY KEY(house, item, hidx));
-- сколько секунд замеров пришлось на каждый час (чтобы считать продажи в час)
CREATE TABLE IF NOT EXISTS hobs(house INTEGER, hidx INTEGER, sec INTEGER, PRIMARY KEY(house, hidx));
-- через сколько после выставления лоты продаются: до 2 ч, 2–8 ч, дольше; exp — истекли непроданными
CREATE TABLE IF NOT EXISTS tts(house INTEGER, item INTEGER, hidx INTEGER, b2 INTEGER, b8 INTEGER, b24 INTEGER, exp INTEGER,
    PRIMARY KEY(house, item, hidx));
-- почасовая история цены: hidx = час UTC (ts // 3600); amin — самый дешёвый лот, rmin — «реальный минимум»
-- (цена, по которой можно купить 5% выставленного, но не меньше половины первых 10 шт.), qty — выставлено
CREATE TABLE IF NOT EXISTS ph(house INTEGER, item INTEGER, hidx INTEGER, amin INTEGER, rmin INTEGER, qty INTEGER,
    PRIMARY KEY(house, item, hidx)) WITHOUT ROWID;
"""
HOUR_KEEP = 8 * 24     # продажи по часам храним 8 суток


def open_db():
    db = sqlite3.connect(DB_PATH)
    db.executescript(SCHEMA)
    db.execute("PRAGMA journal_mode=WAL")
    cols = [r[1] for r in db.execute("PRAGMA table_info(prev)")]
    if "unit" not in cols:
        db.execute("ALTER TABLE prev ADD COLUMN unit INTEGER")
    if "first" not in cols:
        db.execute("ALTER TABLE prev ADD COLUMN first INTEGER")
    db.commit()
    return db


def local_hidx(ts):
    """Номер часа по местному времени ПК (с учётом часового пояса и летнего времени)."""
    lt = time.localtime(ts)
    return int((ts + lt.tm_gmtoff) // 3600)


# ---------------------------------------------------------------------------
# Расчёты (повторяют Stats.lua аддона)
# ---------------------------------------------------------------------------
def snapshot(listings):
    """listings: [(unit, qty)] -> min, med, qty, n, depth"""
    listings.sort()
    total = sum(q for _, q in listings)
    cheap = max(1, int(total * 0.30 + 0.5))
    half, acc, med = cheap / 2, 0, listings[0][0]
    for p, q in listings:
        acc += q
        if acc >= half:
            med = p
            break
    depth = []
    for p, q in listings:
        if depth and depth[-1][0] == p:
            depth[-1][1] += q
        else:
            if len(depth) >= 12:
                break
            depth.append([p, q])
    return listings[0][0], med, total, len(listings), ";".join(f"{p}:{q}" for p, q in depth)


def sig3(v):
    """Округлить цену до 3 значащих цифр: графику медь не нужна, а одинаковые часы сжимаются в «=»."""
    if v is None or v < 1000:
        return v
    k = 10 ** (len(str(int(v))) - 3)
    return int(round(v / k) * k)


def real_min(lst, total):
    """lst отсортирован по цене. Цена, по которой набирается 5% выставленного (но не меньше половины первых 10 шт.):
    одиночный дешёвый лот её не сбивает."""
    need = max(-(-total * 5 // 100), -(-min(total, 10) // 2), 1)
    acc = 0
    for p, q in lst:
        acc += q
        if acc >= need:
            return p
    return lst[-1][0]


def market_value(rows, today):
    """rows: [(day, min, med, qty, sold, obs, sec)] по возрастанию дня"""
    recent = [r for r in rows if today - r[0] < MV_DAYS]
    if not recent:
        return rows[-1][2] if rows else None
    def med_of(vals):
        vals = sorted(vals)
        k = len(vals)
        return vals[k // 2] if k % 2 else (vals[k // 2 - 1] + vals[k // 2]) / 2
    m = med_of(r[2] for r in recent)
    mq = med_of(r[3] for r in recent)
    ws = vs = 0.0
    for r in recent:
        if m / 3 <= r[2] <= m * 3:
            # день с аномально малым предложением весит меньше
            w = (0.85 ** (today - r[0])) * min(r[5], 6) * min(1, (r[3] + 1) / (0.2 * mq + 1))
            ws += w
            vs += w * r[2]
    return vs / ws if ws else m


def profile_add(hp, hour, wd, ratio):
    if ratio <= 0 or ratio > 5:
        return hp
    r, c, wr, wc = [0.0] * 24, [0] * 24, [0.0] * 8, [0] * 8
    if hp:
        a, b, x, y = hp.split("|")
        r = [float(v) for v in a.split(",")]
        c = [int(v) for v in b.split(",")]
        wr = [0.0] + [float(v) for v in x.split(",")]
        wc = [0] + [int(v) for v in y.split(",")]
    for vals, cnts, k in ((r, c, hour), (wr, wc, wd)):
        n = min(cnts[k], 19)
        vals[k] = (vals[k] * n + ratio) / (n + 1)
        cnts[k] += 1
    return "|".join([",".join(f"{v:.3f}" for v in r), ",".join(map(str, c)),
                     ",".join(f"{v:.3f}" for v in wr[1:]), ",".join(map(str, wc[1:]))])


# ---------------------------------------------------------------------------
# Обработка одного снимка дома
# ---------------------------------------------------------------------------
def process_house(db, house, data_items, data_comm, ts):
    listings, current = {}, {}
    for a in (data_items or {}).get("auctions", []) + (data_comm or {}).get("auctions", []):
        item = a["item"]["id"]
        qty = a.get("quantity", 1) or 1
        if "unit_price" in a:
            unit = a["unit_price"]
        elif a.get("buyout"):
            unit = a["buyout"] // qty
        else:
            unit = None  # только ставка, без выкупа
        if unit:
            listings.setdefault(item, []).append((unit, qty))
        current[a["id"]] = [item, qty, BAND.get(a.get("time_left"), 3), unit or 0, 0]

    row = db.execute("SELECT last_ts FROM meta WHERE house=?", (house,)).fetchone()
    last_ts = row[0] if row else None
    elapsed = ts - last_ts if last_ts else None
    measured = elapsed is not None and 0 < elapsed <= MAX_GAP
    mid = ts - (elapsed or 0) // 2            # продажа случилась где-то между снимками: берём середину
    hidx = local_hidx(mid)

    # продажи: лот исчез раньше, чем мог истечь, или у товара уменьшилось количество
    sold = {}
    hsold = {}      # item -> [штук, сумма цен]
    tt = {}         # item -> [до 2 ч, 2–8 ч, дольше, истекло]
    events = []     # (item, штук, цена, корзина срока) — разбираются после расчёта рыночной цены
    prev_first = {}
    for aid, item, qty, band, unit, first in db.execute(
            "SELECT id, item, qty, band, unit, first FROM prev WHERE house=?", (house,)):
        prev_first[aid] = first or 0
        if not measured:
            continue
        cur = current.get(aid)
        gone = 0
        if cur is None:
            if BAND_MIN[band] > elapsed:
                gone = qty
            elif band == 0:
                tt.setdefault(item, [0, 0, 0, 0])[3] += 1      # истёк непроданным
        elif cur[1] < qty:
            gone = qty - cur[1]
        if gone > 0:
            sold[item] = sold.get(item, 0) + gone
            b = None
            if first:
                age = mid - first
                b = 0 if age < 2 * 3600 else 1 if age < 8 * 3600 else 2
            events.append((item, gone, unit, b))
    # время появления лота: известно, если его не было в прошлом снимке (выставлен между снимками)
    for aid, v in current.items():
        if aid in prev_first:
            v[4] = prev_first[aid]
        elif measured:
            v[4] = mid

    day = ts // 86400
    lt = time.localtime(ts)
    hour, wd = lt.tm_hour, lt.tm_wday + 1   # 1 = понедельник
    how = (wd - 1) * 24 + hour

    # история по дням нужна для рыночной цены
    hist = {}
    for item, d, mn, medsum, qtysum, s, obs, sec in db.execute(
            "SELECT item, day, min, medsum, qtysum, sold, obs, sec FROM days WHERE house=? AND day>?",
            (house, day - MV_DAYS)):
        hist.setdefault(item, []).append((d, mn, medsum / obs, qtysum / obs, s, obs, sec))
    profiles = dict(db.execute("SELECT item, hp FROM prof WHERE house=?", (house,)))

    # Продажи по часам и срок до продажи. Исчезнувший лот дороже 1.5× рыночной — скорее снят продавцом,
    # чем куплен: в цены и сроки его не берём (иначе снятые завышенные лоты выглядели бы дорогими продажами).
    mv_cache = {}
    for item, gone, unit, b in events:
        if item not in mv_cache:
            rows = sorted(hist.get(item, []))
            mv_cache[item] = market_value(rows, day) if rows else None
        mv = mv_cache[item]
        if mv and unit and unit > mv * 1.5:
            continue
        if unit:
            h = hsold.setdefault(item, [0, 0.0])
            h[0] += gone
            h[1] += gone * unit
        if b is not None:
            tt.setdefault(item, [0, 0, 0, 0])[b] += 1

    ratios, turnover = [], 0.0
    day_rows, cur_rows, prof_rows, ph_rows = [], [], [], []
    keep_ph = house in HIST_HOUSES
    ph_h = ts // 3600
    seen = set()
    for item, lst in listings.items():
        seen.add(item)
        mn, med, qty, n, dp = snapshot(lst)    # snapshot() сортирует lst по цене
        if keep_ph:
            ph_rows.append((house, item, ph_h, mn, real_min(lst, qty), qty))
        rows = sorted(hist.get(item, []))
        mv = market_value(rows, day) if rows else None
        if mv:
            if mv >= 100:
                ratios.append(mn / mv)
            if mv >= 1000:
                hp = profile_add(profiles.get(item), hour, wd, mn / mv)
                prof_rows.append((house, item, hp))
            turnover += sold.get(item, 0) * mv
        cur_rows.append((house, item, ts, mn, med, qty, n, dp))
        day_rows.append((house, item, day, mn, med, qty, sold.get(item, 0) if measured else 0, elapsed if measured else 0))

    # распроданные целиком: тоже учесть продажи
    for item, s in sold.items():
        if item not in seen:
            day_rows.append((house, item, day, None, None, 0, s, elapsed))

    with db:
        for h, item, d, mn, med, qty, s, sec in day_rows:
            ex = db.execute("SELECT min, medsum, qtysum, sold, obs, sec FROM days WHERE house=? AND item=? AND day=?",
                            (h, item, d)).fetchone()
            if mn is None:   # только продажи, цены нет
                if ex:
                    db.execute("UPDATE days SET sold=sold+?, sec=sec+? WHERE house=? AND item=? AND day=?", (s, sec, h, item, d))
                continue
            if ex:
                db.execute("UPDATE days SET min=MIN(min,?), medsum=medsum+?, qtysum=qtysum+?, sold=sold+?, obs=obs+1, sec=sec+? "
                           "WHERE house=? AND item=? AND day=?", (mn, med, qty, s, sec, h, item, d))
            else:
                db.execute("INSERT INTO days VALUES(?,?,?,?,?,?,?,1,?)", (h, item, d, mn, med, qty, s, sec))
        db.execute("UPDATE cur SET qty=0, n=0, dp='', t=? WHERE house=? AND qty>0", (ts, house))
        db.executemany("INSERT OR REPLACE INTO cur VALUES(?,?,?,?,?,?,?,?)", cur_rows)
        db.executemany("INSERT OR REPLACE INTO prof VALUES(?,?,?)", prof_rows)
        db.execute("DELETE FROM prev WHERE house=?", (house,))
        db.executemany("INSERT INTO prev(house, id, item, qty, band, unit, first) VALUES(?,?,?,?,?,?,?)",
                       ((house, aid, v[0], v[1], v[2], v[3], v[4]) for aid, v in current.items()))
        if measured and elapsed <= HOUR_GAP:
            db.execute("INSERT INTO hobs VALUES(?,?,?) ON CONFLICT(house, hidx) DO UPDATE SET sec=sec+excluded.sec",
                       (house, hidx, elapsed))
            db.executemany("INSERT INTO hs VALUES(?,?,?,?,?) ON CONFLICT(house, item, hidx) "
                           "DO UPDATE SET sold=sold+excluded.sold, psum=psum+excluded.psum",
                           ((house, item, hidx, v[0], v[1]) for item, v in hsold.items()))
            db.executemany("INSERT INTO tts VALUES(?,?,?,?,?,?,?) ON CONFLICT(house, item, hidx) "
                           "DO UPDATE SET b2=b2+excluded.b2, b8=b8+excluded.b8, b24=b24+excluded.b24, exp=exp+excluded.exp",
                           ((house, item, hidx, *v) for item, v in tt.items()))
        old = local_hidx(ts) - HOUR_KEEP
        for tbl in ("hs", "hobs", "tts"):
            db.execute(f"DELETE FROM {tbl} WHERE house=? AND hidx<?", (house, old))
        if keep_ph:
            # распроданные целиком в этот час: цены нет, количество 0
            ph_rows.extend((house, item, ph_h, None, None, 0) for item in sold if item not in seen)
            db.executemany("INSERT OR REPLACE INTO ph VALUES(?,?,?,?,?,?)", ph_rows)
        db.execute("DELETE FROM ph WHERE house=? AND hidx<?", (house, ph_h - HOUR_KEEP))
        ratios.sort()
        idx = ratios[(len(ratios) - 1) // 2] if ratios else None
        db.execute("INSERT OR REPLACE INTO scans VALUES(?,?,?,?,?,?)",
                   (house, ts, len(current), len(listings), idx, turnover if measured else None))
        if measured:
            ex = db.execute("SELECT value, n FROM act WHERE house=? AND how=?", (house, how)).fetchone()
            v = turnover / (elapsed / 3600)
            if ex:
                db.execute("UPDATE act SET value=value+?, n=n+1 WHERE house=? AND how=?", (v, house, how))
            else:
                db.execute("INSERT INTO act VALUES(?,?,?,1)", (house, how, v))
        db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (house, ts))
        db.execute("DELETE FROM days WHERE house=? AND day<?", (house, day - KEEP_DAYS))
    total_sold = sum(sold.values())
    log(f"дом {house}: {len(current)} лотов, {len(listings)} предметов, "
        + (f"продано ~{total_sold} шт. за {elapsed // 60} мин" if measured else "первый снимок (продажи со следующего)"))


# ---------------------------------------------------------------------------
# Экспорт в аддон: Barysh\Data\Live.lua
# ---------------------------------------------------------------------------
def house_key(cfg, house):
    rules, faction = HOUSES[house]
    return f"{cfg['region'].upper()}-{rules}-{faction}"


def cron_exp_field(cfg):
    s = cfg.get("cron_exp")
    if not s:
        return ""
    try:
        return f" cronExp = {int(time.mktime(time.strptime(s, '%Y-%m-%d')))},"
    except ValueError:
        return ""


def export_ph(db, house, now):
    """Почасовая история для аддона: {item: 'h0;e;e;...'}. h0 — час UTC первой записи, дальше по часу подряд:
    'amin,rmin,qty' (rmin пуст, если равен amin), '=' — как в прошлом часе, пусто — снимка не было.
    Только PH_TOP самых оборотных за 7 дней предметов."""
    if house not in HIST_HOUSES:
        return {}
    today = now // 86400
    top = [r[0] for r in db.execute(
        "SELECT item FROM days WHERE house=? AND day>? AND obs>0 GROUP BY item "
        "HAVING SUM(sold)>0 ORDER BY SUM(sold) * AVG(medsum / obs) DESC LIMIT ?", (house, today - 7, PH_TOP))]
    if not top:
        return {}
    keep = set(top)
    h_now = now // 3600
    first = h_now - PH_HOURS + 1
    rows = {}
    for item, h, a, r, q in db.execute("SELECT item, hidx, amin, rmin, qty FROM ph WHERE house=? AND hidx>=?",
                                       (house, first)):
        if item in keep:
            rows.setdefault(item, {})[h] = (sig3(a), sig3(r), q)
    out = {}
    for item, hm in rows.items():
        h0, h1 = min(hm), max(hm)
        parts, prev = [str(h0)], None
        for h in range(h0, h1 + 1):
            v = hm.get(h)
            if v is None:
                parts.append("")
                prev = None
            elif v == prev:
                parts.append("=")
            else:
                a, r, q = v
                parts.append(f"{a if a is not None else ''},{r if r is not None and r != a else ''},{q}")
                prev = v
        out[item] = ";".join(parts)
    return out


def export(db, cfg):
    path = os.path.join(cfg["addon_dir"], "Data", "Live.lua")
    today = int(time.time()) // 86400
    since = today - cfg["export_days"]
    out = ["-- Barysh: данные из API Blizzard. Создано Barysh Sync, не редактировать вручную.",
           f"BaryshLive = {{ generated = {int(time.time())}, source = \"Blizzard API\",{cron_exp_field(cfg)} houses = {{"]
    for house in cfg["houses"]:
        if house not in HOUSES:
            continue
        out.append(f'["{house_key(cfg, house)}"] = {{')
        scans = db.execute("SELECT t, auctions, items, idx, turnover FROM scans WHERE house=? ORDER BY t DESC LIMIT 400",
                           (house,)).fetchall()
        out.append("scans = {" + ",".join(
            "{t=%d,auctions=%d,items=%d%s%s}" % (t, a, i, f",idx={x:.4f}" if x is not None else "",
                                              f",turnover={tv:.0f}" if tv is not None else "")
            for t, a, i, x, tv in reversed(scans)) + "},")
        out.append("act = {" + ",".join(f"[{how}]={{{v:.0f},{n}}}" for how, v, n in
                                         db.execute("SELECT how, value, n FROM act WHERE house=?", (house,))) + "},")
        days = {}
        for item, d, mn, medsum, qtysum, s, obs, sec in db.execute(
                "SELECT item, day, min, medsum, qtysum, sold, obs, sec FROM days WHERE house=? AND day>=? ORDER BY item, day",
                (house, since)):
            days.setdefault(item, []).append(f"{d},{mn},{round(medsum / obs)},{round(qtysum / obs)},{s},{obs},{sec}")
        cur = {r[0]: r[1:] for r in db.execute("SELECT item, t, min, med, qty, n, dp FROM cur WHERE house=?", (house,))}
        prof = dict(db.execute("SELECT item, hp FROM prof WHERE house=?", (house,)))
        # продажи по часам суток: за последние сутки (1) и за неделю (7)
        now_h = local_hidx(int(time.time()))
        hours = {}   # item -> {1: [sold24, psum24], 7: [...]}
        for period in (1, 7):
            for item, hidx, s, ps in db.execute("SELECT item, hidx, sold, psum FROM hs WHERE house=? AND hidx>?",
                                                (house, now_h - 24 * period)):
                e = hours.setdefault(item, {}).setdefault(period, [[0] * 24, [0.0] * 24])
                e[0][hidx % 24] += s
                e[1][hidx % 24] += ps
        obs = {}
        for period in (1, 7):
            o = [0] * 24
            for hidx, sec in db.execute("SELECT hidx, sec FROM hobs WHERE house=? AND hidx>?", (house, now_h - 24 * period)):
                o[hidx % 24] += sec
            obs[period] = o
        out.append(f'o1="{",".join(map(str, obs[1]))}",')
        out.append(f'o7="{",".join(map(str, obs[7]))}",')
        ttsum = {}
        for period in (1, 7):
            for item, b2, b8, b24, ex in db.execute(
                    "SELECT item, SUM(b2), SUM(b8), SUM(b24), SUM(exp) FROM tts WHERE house=? AND hidx>? GROUP BY item",
                    (house, now_h - 24 * period)):
                ttsum.setdefault(item, {})[period] = (b2, b8, b24, ex)
        ph = export_ph(db, house, int(time.time()))
        out.append("items = {")
        for item in sorted(set(days) | set(cur) | set(hours) | set(ttsum) | set(ph)):
            parts = []
            if item in days:
                parts.append('d="' + ";".join(days[item]) + '"')
            c = cur.get(item)
            if c:
                t, mn, med, qty, n, dp = c
                parts.append(f"c={{{t},{mn},{med},{qty},{n}}}")
                if dp:
                    parts.append(f'dp="{dp}"')
            if item in prof:
                parts.append(f'hp="{prof[item]}"')
            for period, e in hours.get(item, {}).items():
                s, ps = e
                avg = [round(ps[h] / s[h]) if s[h] else 0 for h in range(24)]
                parts.append(f'h{period}="{",".join(map(str, s))}|{",".join(map(str, avg))}"')
            for period, v in ttsum.get(item, {}).items():
                parts.append(f't{period}="{",".join(str(int(x or 0)) for x in v)}"')
            if item in ph:
                parts.append(f'ph="{ph[item]}"')
            out.append(f"[{item}]={{{','.join(parts)}}},")
        out.append("}},")
    out.append("}}")
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(out) + "\n")
    os.replace(tmp, path)
    log(f"записано {path} ({os.path.getsize(path) / 1e6:.1f} МБ)")


# ---------------------------------------------------------------------------
def run_once(api, cfg):
    db = open_db()
    changed = False
    rid = None
    for house in cfg["houses"]:
        if house not in HOUSES:
            log(f"неизвестный дом {house}, пропуск")
            continue
        rid = RULESET_ID[HOUSES[house][0]]
        row = db.execute("SELECT last_ts FROM meta WHERE house=?", (house,)).fetchone()
        last = row[0] if row else None
        items, ts = api.get(f"/data/wow/ruleset/{rid}/auctions/{house}", since=last)
        if items is None or (last and ts <= last):
            continue
        comm, _ = api.get(f"/data/wow/ruleset/{rid}/auctions/{house}/commodities")
        process_house(db, house, items, comm, ts)
        changed = True
    if changed or not os.path.exists(os.path.join(cfg["addon_dir"], "Data", "Live.lua")):
        export(db, cfg)
    else:
        log("новых снимков нет")
    db.close()
    return changed


# ---------------------------------------------------------------------------
# Облако: ПК забирает готовый Live.lua из релиза «data» репозитория GitHub
# ---------------------------------------------------------------------------
PULL_STATE = os.path.join(HERE, "pull.state")


def gh_request(url, cfg, accept="application/vnd.github+json"):
    headers = {"Accept": accept, "User-Agent": "BaryshSync", "X-GitHub-Api-Version": "2022-11-28"}
    if cfg.get("gh_token"):
        headers["Authorization"] = "Bearer " + cfg["gh_token"]
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=120)


def pull(cfg):
    """Скачать Live.lua.gz из релиза data, если он новее уже полученного. Возвращает True, если обновлено."""
    rel = json.load(gh_request(f"https://api.github.com/repos/{cfg['repo']}/releases/tags/data", cfg))
    asset = next((a for a in rel.get("assets", []) if a["name"] == "Live.lua.gz"), None)
    if not asset:
        log("в облаке ещё нет Live.lua (ждём первого скана GitHub Actions)")
        return False
    stamp = f"{asset['id']} {asset['updated_at']}"
    old = open(PULL_STATE, encoding="utf-8").read().strip() if os.path.exists(PULL_STATE) else ""
    path = os.path.join(cfg["addon_dir"], "Data", "Live.lua")
    if stamp == old and os.path.exists(path):
        log("в облаке нового нет")
        return False
    if cfg.get("gh_token"):   # приватный репозиторий: файл отдаёт API по токену
        body = gh_request(asset["url"], cfg, accept="application/octet-stream").read()
    else:
        body = urllib.request.urlopen(urllib.request.Request(asset["browser_download_url"],
                                                             headers={"User-Agent": "BaryshSync"}), timeout=120).read()
    data = gzip.decompress(body)
    if not data.startswith(b"-- Barysh"):
        raise ValueError("получен не тот файл")
    tmp = path + ".tmp"
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    with open(PULL_STATE, "w", encoding="utf-8") as f:
        f.write(stamp)
    gen = re.search(rb"generated = (\d+)", data[:400])
    when = time.strftime("%d.%m %H:%M", time.localtime(int(gen.group(1)))) if gen else "?"
    log(f"из облака получен Live.lua ({len(data) / 1e6:.1f} МБ, создан {when}) → {path}")
    try:
        check_watch(cfg, data)
    except Exception as e:   # слежка не должна ломать загрузку
        log(f"слежка: ошибка {e!r}")
    return True


# ---------------------------------------------------------------------------
# Слежка за ценами: [watch] в config.ini, например
#   9264 = 1з74с Эликсир силы тьмы
# Когда самая низкая цена на аукционе поднимается до цели, Windows показывает уведомление.
# ---------------------------------------------------------------------------
WATCH_STATE = os.path.join(HERE, "watch.state")
WATCH_DROP = 0.05   # о падении сообщать, когда цена ушла на 5% ниже прошлого сообщённого минимума


def parse_money(s):
    s = s.strip().lower().replace(" ", "")
    if s.isdigit():
        return int(s)
    total, found = 0, False
    for units, mult in ((("з", "g"), 10000), (("с", "s"), 100), (("м", "c"), 1)):
        for u in units:
            m = re.search(r"(\d+)" + u, s)
            if m:
                total += int(m.group(1)) * mult
                found = True
                break
    return total if found else None


def money_text(c):
    g, s, m = c // 10000, c // 100 % 100, c % 100
    return f"{g}з {s:02d}с" if g else (f"{s}с {m:02d}м" if s else f"{m}м")


def load_watch():
    cfg = configparser.ConfigParser()
    cfg.read(os.path.join(HERE, "config.ini"), encoding="utf-8")
    out = {}
    if cfg.has_section("watch"):
        for key, val in cfg.items("watch"):
            if not key.isdigit():
                continue
            parts = val.split(None, 1)
            target = parse_money(parts[0]) if parts else None
            if target:
                out[int(key)] = (target, parts[1].strip() if len(parts) > 1 else f"#{key}")
    return out


def notify(text):
    """Всплывающее уведомление Windows без сторонних программ (через PowerShell)."""
    if os.name != "nt":
        return
    import subprocess
    ps = ("Add-Type -AssemblyName System.Windows.Forms; Add-Type -AssemblyName System.Drawing; "
          "$n = New-Object System.Windows.Forms.NotifyIcon; $n.Icon = [System.Drawing.SystemIcons]::Information; "
          "$n.Visible = $true; $n.ShowBalloonTip(20000, 'Barysh', $env:BARYSH_MSG, 'Info'); "
          "Start-Sleep -Seconds 21; $n.Dispose()")
    try:
        subprocess.Popen(["powershell", "-NoProfile", "-NonInteractive", "-WindowStyle", "Hidden", "-Command", ps],
                         env=dict(os.environ, BARYSH_MSG=text), creationflags=0x08000000)
    except OSError as e:
        log(f"уведомление не показано: {e!r}")


def check_watch(cfg, data=None, house_label="EU-normal-Alliance"):
    """Сверить цены из Live.lua с целями [watch]. Возвращает строки состояния; при пересечении цели — уведомление."""
    watch = load_watch()
    if not watch:
        return []
    if data is None:
        path = os.path.join(cfg["addon_dir"], "Data", "Live.lua")
        if not os.path.exists(path):
            return []
        data = open(path, "rb").read()
    text = data.decode("utf-8", "replace")
    i = text.find(f'["{house_label}"]')
    if i < 0:
        return []
    j = text.find('["EU-', i + 10)
    sect = text[i:j if j > 0 else len(text)]
    try:
        state = json.load(open(WATCH_STATE, encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    lines, alerts = [], []
    for item, (target, name) in watch.items():
        m = re.search(r"\n\[%d\]=\{[^\n]*?c=\{(\d+),(\d+),(\d+),(\d+),(\d+)\}" % item, sect)
        if not m:
            lines.append(f"{name}: нет на аукционе")
            continue
        mn, qty = int(m.group(2)), int(m.group(4))
        prev = state.get(str(item), {})
        above = qty > 0 and mn >= target
        arrow = ""
        if prev.get("min"):
            arrow = " ↑" if mn > prev["min"] else (" ↓" if mn < prev["min"] else " =")
        lines.append(f"{name}: от {money_text(mn)}{arrow}, {qty} шт. (цель {money_text(target)})")
        if above and not prev.get("above"):
            alerts.append(f"{name} отскочил: от {money_text(mn)} (цель {money_text(target)})")
        # падение: новый минимум на 5% ниже прошлого, о котором уже сообщали (первый замер — точка отсчёта)
        low = prev.get("low") or mn
        if mn >= low * 1.10:   # цена заметно отросла — следующее падение считаем от нового уровня
            low = mn
        if qty > 0 and mn <= low * (1 - WATCH_DROP):
            alerts.append(f"{name} падает: от {money_text(mn)} (было {money_text(low)}, цель {money_text(target)})")
            low = mn
        state[str(item)] = {"min": mn, "above": above, "low": low}
    with open(WATCH_STATE, "w", encoding="utf-8") as f:
        json.dump(state, f)
    for ln in lines:
        log("слежу: " + ln)
    if alerts:
        notify("\n".join(alerts))
    return lines


def show_stats():
    db = open_db()
    for house, t in db.execute("SELECT house, last_ts FROM meta"):
        n = db.execute("SELECT COUNT(*) FROM scans WHERE house=?", (house,)).fetchone()[0]
        d = db.execute("SELECT COUNT(DISTINCT day) FROM days WHERE house=?", (house,)).fetchone()[0]
        print(f"дом {house} {HOUSES.get(house)}: снимков {n}, дней истории {d}, последний {time.strftime('%d.%m %H:%M', time.localtime(t))}")


def main():
    if "--stats" in sys.argv:
        show_stats()
        return
    if "--cloud" in sys.argv:
        cfg = load_cloud_config()
        changed = run_once(Api(cfg), cfg)
        if changed:   # для workflow: выгружать базу и Live.lua только при новом снимке
            open(os.path.join(cfg["addon_dir"], "changed"), "w").close()
        return
    cfg = load_config()
    if "--watch" in sys.argv:   # показать состояние слежки по текущему Live.lua
        for ln in check_watch(cfg) or ["в config.ini нет раздела [watch]"]:
            print(ln)
        if "--test-notify" in sys.argv:
            notify("Barysh: проверка уведомления")
        return
    if "--pull" in sys.argv:
        if not cfg["repo"]:
            sys.exit("В config.ini не заполнен [cloud] repo")
        pull(cfg)
        return
    cloud = bool(cfg["repo"])
    api = None if cloud else Api(cfg)
    if "--loop" in sys.argv:
        # только один постоянный экземпляр (фоновая задача и окно .bat не мешают друг другу)
        global _lock
        _lock = open(os.path.join(HERE, "sync.lock"), "w")
        try:
            import msvcrt
            msvcrt.locking(_lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            print("Barysh Sync уже работает (в фоне или в другом окне).")
            return
        except ImportError:
            pass
        src = f"облако GitHub ({cfg['repo']})" if cloud else "API Blizzard"
        log(f"работаю постоянно: {src}, проверка каждые {cfg['loop_minutes']} мин. Остановить: закрыть окно или Ctrl+C")
        while True:
            try:
                if cloud:
                    pull(cfg)
                else:
                    run_once(api, cfg)
            except Exception as e:  # сеть, API: не падать, попробовать позже
                log(f"ошибка: {e!r}")
            time.sleep(cfg["loop_minutes"] * 60)
    elif cloud:
        pull(cfg)
    else:
        run_once(api, cfg)


if __name__ == "__main__":
    main()
