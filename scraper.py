#!/usr/bin/env python3
"""Uganda football arbitrage scanner (pre-match, all leagues, all markets, after 15% tax)."""

import os, re, json, time, html, tempfile, logging, struct, uuid, math
from datetime import datetime, timezone, timedelta
from difflib import SequenceMatcher
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup

env = os.getenv
TAX_RATE = float(env("TAX_RATE", "0.15"))
MIN_PROFIT = float(env("MIN_PROFIT", "0.5"))
PROB_LIMIT = float(env("PROB_LIMIT", "0.998"))
MIN_PROB = float(env("MIN_PROB", "0.10"))
ODD_LIMIT = float(env("ODD_LIMIT", "15.0"))
TIMEOUT = int(env("TIMEOUT", "20"))
MAX_THREADS = int(env("MAX_THREADS", "16"))
TOTAL_STAKE = int(env("TOTAL_STAKE", "10000"))
STAKE_STEP = int(env("STAKE_STEP", "50"))
MAX_ARBS = int(env("MAX_ARBS", "500"))
NAME_MATCH = float(env("NAME_MATCH", "0.85"))
KICKOFF_GAP = int(env("KICKOFF_GAP", "900"))
MAX_PAGES = int(env("MAX_PAGES", "100"))  # cap for all-region pagination

TELEGRAM_BOT_TOKEN = env("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = env("TELEGRAM_CHAT_ID")
EVENTS_FILE = env("EVENTS_FILE", "events.json")
ARBS_FILE = env("ARBS_FILE", "current_opportunities.json")
STATUS_FILE = env("STATUS_FILE", "scanner_status.json")
HISTORY_FILE = env("HISTORY_FILE", "arb_history.json")
HTML_FILE = env("HTML_FILE", "index.html")

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")
logger = logging.getLogger("arb-scanner")

USER_AGENT = (
    "Mozilla/5.0 (Linux; Android 14; TECNO BG6m Build/UP1A.231005.007; wv) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 "
    "Chrome/159.0.8154.107 Mobile Safari/537.36"
)

HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}


# ---------------- normalization ----------------

def canonical_outcome(label):
    s = str(label or "").strip().lower()
    if s in ("1", "home", "w1", "win1", "team1", "h"):
        return "1"
    if s in ("x", "draw", "tie"):
        return "X"
    if s in ("2", "away", "w2", "win2", "team2", "a"):
        return "2"
    if s in ("over", "o", "o+"):
        return "over"
    if s in ("under", "u", "u+"):
        return "under"
    if s in ("yes", "gg", "y", "bttsyes"):
        return "yes"
    if s in ("no", "ng", "n", "bttsno"):
        return "no"
    if s in ("1x", "home or draw", "home/draw", "1orx", "1x2_dc_1x"):
        return "1X"
    if s in ("12", "home or away", "home/away", "12_dc_12"):
        return "12"
    if s in ("x2", "draw or away", "draw/away", "2orx"):
        return "X2"
    return s


def canonical_market(name, specifier=""):
    """
    Convert arbitrary market names/specifiers into a canonical market id.
    Returns None if market cannot be represented as a simple 2- or 3-way market.
    """
    n = str(name or "").lower()
    sp = str(specifier or "").lower()
    joined = f"{n} {sp}"

    # 1X2 / Match Result
    if any(k in n for k in ("1x2", "match result", "full time result", "match winner", "result")):
        # exclude half-time / corners / bookings
        if not any(x in joined for x in ("ht", "half", "corner", "booking", "card", "1st", "2nd")):
            return "1x2"

    # BTTS
    if "both teams to score" in n or "btts" in n or "gg/ng" in n or "gg ng" in n:
        if "ht" not in joined and "half" not in joined:
            return "btts"

    # Double Chance
    if "double chance" in n or n.strip() == "dc":
        if not any(x in joined for x in ("ht", "half", "corner")):
            return "dc"

    # Over/Under totals (full time)
    if "total" in n or "over/under" in n or re.search(r"\bou\b", n):
        if any(x in joined for x in ("ht", "half", "corner", "booking", "card")):
            return None
        m = re.search(r"(\d+(?:\.\d+)?)", sp or n)
        if m:
            line = m.group(1).replace(".", "")
            return f"ou{line}"
        return "ou_unknown"

    return None


def clean_odd(value):
    try:
        if isinstance(value, str):
            value = value.strip().replace(",", ".")
        odd = float(value)
    except (TypeError, ValueError):
        return None
    return round(odd, 4) if 1.01 <= odd <= 1000 else None


def to_epoch(value):
    try:
        ts = float(value)
    except (TypeError, ValueError):
        return None
    if ts > 1e11:
        ts /= 1000
    return int(ts) if ts > 1e9 else None


def iso_epoch(text, utc_offset=0):
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone(timedelta(hours=utc_offset)))
    return int(dt.timestamp())


# ---------------- event creation ----------------

def make_event(book, league, home, away, market, odds, kickoff=None):
    """
    Accept any canonical market with >=2 canonical outcomes.
    Does NOT drop unknown markets - keeps them if they have at least 2 valid odds.
    """
    if not home or not away:
        return None

    norm_odds = {}
    for k, v in (odds or {}).items():
        ck = canonical_outcome(k)
        cv = clean_odd(v)
        if ck and cv:
            norm_odds[ck] = cv

    if len(norm_odds) < 2:
        return None

    kickoff = to_epoch(kickoff)
    if re.search(r"e-?soccer|virtual|simulat|\bsrl\b", f"{league} {home} {away}", re.I):
        return None
    if kickoff and kickoff <= time.time():
        return None

    return {
        "bookmaker": book,
        "league": league or "",
        "home": home,
        "away": away,
        "market": market,
        "odds": norm_odds,
        "kickoff": kickoff,
    }


def normalize(name):
    name = re.sub(r"[^a-z0-9\s]", " ", str(name or "").lower())
    name = re.sub(r"\bunited\b", "utd", name)
    name = re.sub(r"\brovers\b", "rvs", name)
    name = re.sub(r"\b(football club|fc|sc|cf|club)\b", "", name)
    return " ".join(name.split())


def team_tags(name):
    return set(re.findall(r"\b(u\d{2}|women|w|ii|b|reserves?)\b", normalize(name)))


def same_team(a, b):
    if team_tags(a) != team_tags(b):
        return 0.0
    return SequenceMatcher(None, normalize(a), normalize(b)).ratio()


def match_score(a, b):
    if a["kickoff"] and b["kickoff"] and abs(a["kickoff"] - b["kickoff"]) > KICKOFF_GAP:
        return 0.0
    scores = []
    for side in ("home", "away"):
        x, y = a[side], b[side]
        score = same_team(x, y)
        words = sorted((set(normalize(x).split()), set(normalize(y).split())), key=len)
        if (a["kickoff"] and b["kickoff"] and team_tags(x) == team_tags(y)
                and len(words[0]) >= 2 and words[0] <= words[1]):
            score = max(score, 0.9)
        scores.append(score)
    return min(scores)


def atomic_write(path, content):
    fd, tmp = tempfile.mkstemp(prefix=".tmp_", dir=os.path.dirname(os.path.abspath(path)))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        os.unlink(tmp)
        raise


def write_json(path, data):
    atomic_write(path, json.dumps(data, indent=2, ensure_ascii=False))


def create_session():
    session = requests.Session()
    retry = Retry(
        total=3,
        backoff_factor=0.5,
        status_forcelist=(429, 500, 502, 503, 504),
        allowed_methods=frozenset(["GET", "POST"]),
        raise_on_status=False,
    )
    adapter = HTTPAdapter(max_retries=retry, pool_connections=MAX_THREADS, pool_maxsize=MAX_THREADS)
    session.mount("https://", adapter)
    session.headers.update(HEADERS)
    return session


# ---------------- protobuf decoding (BetPawa) ----------------

def _read_varint(buf, pos):
    result, shift = 0, 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
        if shift > 70:
            break
    raise ValueError("truncated varint")


def _parse_proto_fields(buf):
    fields, pos, end = [], 0, len(buf)
    while pos < end:
        try:
            tag, pos = _read_varint(buf, pos)
        except ValueError:
            break
        fn, wt = tag >> 3, tag & 0x07
        if fn == 0:
            break
        if wt == 0:
            val, pos = _read_varint(buf, pos)
            fields.append((fn, 0, val))
        elif wt == 1:
            if pos + 8 > end:
                break
            fields.append((fn, 1, buf[pos:pos + 8]))
            pos += 8
        elif wt == 2:
            length, pos = _read_varint(buf, pos)
            if pos + length > end:
                break
            fields.append((fn, 2, buf[pos:pos + length]))
            pos += length
        elif wt == 5:
            if pos + 4 > end:
                break
            fields.append((fn, 5, buf[pos:pos + 4]))
            pos += 4
        else:
            break
    return fields


def _proto_text(b):
    try:
        s = b.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if s and all(ch.isprintable() or ch in "\t\r\n" for ch in s):
        return s
    return None


def _proto_double(b):
    try:
        d = struct.unpack("<d", b)[0]
    except struct.error:
        return None
    return d if math.isfinite(d) else None


def _parse_betpawa_outcome(buf):
    label, odd = None, None
    for fn, wt, val in _parse_proto_fields(buf):
        if fn == 2 and wt == 2:
            t = _proto_text(val)
            if t:
                label = t
        elif fn == 8 and wt == 1:
            d = _proto_double(val)
            if d is not None and 1.01 <= d <= 1000:
                odd = round(d, 4)
    return (label, odd) if label and odd else None


def _parse_betpawa_market(buf):
    mid, mname = None, None
    outcomes = []
    for fn, wt, val in _parse_proto_fields(buf):
        if fn == 1 and wt == 2:
            t = _proto_text(val)
            if t:
                mid = t
        elif fn == 2 and wt == 2:
            t = _proto_text(val)
            if t:
                mname = t
        elif fn == 4 and wt == 2:
            oc = _parse_betpawa_outcome(val)
            if oc:
                outcomes.append(oc)
    return mid, mname, outcomes


def _parse_betpawa_event(buf):
    home = away = None
    kickoff = None
    league = country = sport = ""
    markets_bufs = []

    for fn, wt, val in _parse_proto_fields(buf):
        if fn == 2 and wt == 2:
            teams = []
            for tfn, twt, tval in _parse_proto_fields(val):
                if twt == 2:
                    name = None
                    for pfn, pwt, pval in _parse_proto_fields(tval):
                        if pfn == 2 and pwt == 2:
                            name = _proto_text(pval)
                    if name:
                        teams.append(name)
            if len(teams) >= 2:
                home, away = teams[0], teams[1]
        elif fn == 3 and wt == 0:
            kickoff = to_epoch(val)
        elif fn == 4 and wt == 2:
            for lfn, lwt, lval in _parse_proto_fields(val):
                if lwt == 2:
                    t = _proto_text(lval)
                    if t:
                        league = t
        elif fn == 5 and wt == 2:
            for cfn, cwt, cval in _parse_proto_fields(val):
                if cwt == 2:
                    t = _proto_text(cval)
                    if t:
                        country = t
        elif fn == 6 and wt == 2:
            for sfn, swt, sval in _parse_proto_fields(val):
                if swt == 2:
                    t = _proto_text(sval)
                    if t:
                        sport = t
        elif fn == 7 and wt == 2:
            markets_bufs.append(val)

    if not (home and away):
        return []

    lg = f"{country} - {league}".strip(" -") if (country and league) else (league or country or sport)
    events = []
    for mb in markets_bufs:
        mid, mname, outcomes = _parse_betpawa_market(mb)
        if not outcomes:
            continue
        odds = {}
        for lbl, val in outcomes:
            odds[lbl] = val
        market_code = canonical_market(mname or mid)
        if not market_code:
            # keep unknown market using raw name/id
            market_code = f"raw:{str(mname or mid).lower().strip()}"
        ev = make_event("BetPawa", lg, home, away, market_code, odds, kickoff)
        if ev:
            events.append(ev)
    return events


def _walk_betpawa_events(buf, depth=0):
    if depth > 8 or len(buf) < 12:
        return []
    evs = _parse_betpawa_event(buf)
    if evs:
        return evs
    out = []
    for fn, wt, val in _parse_proto_fields(buf):
        if wt == 2 and len(val) >= 12 and _proto_text(val) is None:
            out.extend(_walk_betpawa_events(val, depth + 1))
    return out


# ---------------- base bookmaker ----------------

class BaseBookmaker:
    name = "base"

    def __init__(self):
        self.session = create_session()

    def fetch(self):
        return []

    def get_json(self, url, **kwargs):
        r = self.session.get(url, timeout=TIMEOUT, **kwargs)
        r.raise_for_status()
        return r.json()

    def post_json(self, url, payload, **kwargs):
        r = self.session.post(url, json=payload, timeout=TIMEOUT, **kwargs)
        r.raise_for_status()
        return r.json()

    def event(self, league, home, away, market, odds, kickoff=None):
        return make_event(self.name, league, home, away, market, odds, kickoff)

    def safe_fetch(self):
        started = time.time()
        events, error = [], None
        try:
            events = [e for e in self.fetch() if e]
        except Exception as exc:
            error = str(exc)
        return {"bookmaker": self.name, "events": events, "error": error,
                "duration": round(time.time() - started, 2)}


# ---------------- bookmakers (all leagues + all markets) ----------------

class GSB(BaseBookmaker):
    name = "GSB"
    API = "https://gsb.ug/offering/sport/event/getevents"
    DAYS = int(env("GSB_DAYS", "14"))

    def _headers(self):
        return {
            "User-Agent": USER_AGENT,
            "Accept": "*/*, application/json",
            "Accept-Language": "en-US,en;q=0.9",
            "Content-Type": "application/json",
            "Origin": "https://gsb.ug",
            "Referer": "https://gsb.ug/",
            "ChannelId": "4",
            "Language": "en-US",
            "BrandId": "112",
            "Terminal": "gsb.ug",
        }

    def fetch(self):
        to_date = (datetime.now(timezone.utc) + timedelta(days=self.DAYS)).strftime("%Y-%m-%dT00:00:00.000Z")
        events, seen, skip = [], set(), 0
        while skip < 20000:
            body = self.get_json(self.API, headers=self._headers(), params={
                "betTypeIds": "-1", "take": 50, "statusId": "0", "eventTypeId": "0",
                "toDate": to_date, "skip": skip, "sportTypeIds": "31"})
            data = body.get("data") or []
            new = [m for m in data if m.get("id") not in seen]
            if not new:
                break
            seen.update(m.get("id") for m in new)
            events.extend(self.parse(new))
            skip += len(data)
            if skip >= body.get("tec", float("inf")):
                break
        return events

    def parse(self, data):
        events = []
        for ev in data:
            for market in ev.get("bts") or []:
                if market.get("s", 0) != 0:
                    continue
                mname = str(market.get("n", ""))
                prices = [p for p in market.get("odds", []) if p.get("s", 0) == 0]

                # Totals grouped by line
                if "under/over" in mname.lower() or "total" in mname.lower():
                    lines = {}
                    for p in prices:
                        line = str(p.get("l", "")).strip()
                        if not line:
                            continue
                        lines.setdefault(line, {})[str(p.get("n", "")).lower()] = p.get("p")
                    for line, odds in lines.items():
                        mc = canonical_market(mname, line)
                        if not mc:
                            mc = f"raw:total_{line.replace('.', '')}"
                        evt = self.event(ev.get("ln"), ev.get("h"), ev.get("a"), mc, odds, iso_epoch(ev.get("gt")))
                        if evt:
                            events.append(evt)
                    continue

                mc = canonical_market(mname)
                if not mc:
                    mc = f"raw:{mname.lower().strip()}"
                odds = {str(p.get("n", "")).lower(): p.get("p") for p in prices}
                evt = self.event(ev.get("ln"), ev.get("h"), ev.get("a"), mc, odds, iso_epoch(ev.get("gt")))
                if evt:
                    events.append(evt)
        return events


class TopBet(BaseBookmaker):
    name = "TopBet"
    BASE = "https://www.topbet.ug/restapi/offer/en/"
    QUERY = "annex=13&mobileVersion=2.47.4.6&locale=en"

    def fetch(self):
        data = self.get_json(f"{self.BASE}categories/sport/S/l?{self.QUERY}")
        leagues = {c["id"] for c in data.get("categories", [])
                   if c.get("type") == "LEAGUE" and c.get("count", 0) > 0 and c.get("id")}
        events = []
        with ThreadPoolExecutor(max_workers=MAX_THREADS) as pool:
            for fut in as_completed([pool.submit(self.fetch_league, lid) for lid in leagues]):
                try:
                    events.extend(fut.result())
                except Exception:
                    pass
        return events

    def fetch_league(self, league_id):
        data = self.get_json(f"{self.BASE}sport/S/league/{league_id}/mob?{self.QUERY}")
        events = []
        for m in data.get("esMatches", []):
            bets = m.get("betMap", {}) or {}
            # 1x2
            odds = {k: bets.get(n, {}).get("NULL", {}).get("ov")
                    for k, n in (("1", "1"), ("X", "2"), ("2", "3"))}
            evt = self.event(m.get("leagueName"), m.get("home"), m.get("away"), "1x2", odds, m.get("kickOffTime"))
            if evt:
                events.append(evt)
            # iterate any other markets in betMap
            for code, outcomes in bets.items():
                if str(code) in ("1", "2", "3"):
                    continue
                if not isinstance(outcomes, dict):
                    continue
                vals = {}
                for sv, item in outcomes.items():
                    if isinstance(item, dict) and clean_odd(item.get("ov")):
                        vals[sv] = item["ov"]
                if len(vals) < 2:
                    continue
                mc = f"code:{code}"
                evt = self.event(m.get("leagueName"), m.get("home"), m.get("away"), mc, vals, m.get("kickOffTime"))
                if evt:
                    events.append(evt)
        return events


class ChampionBet(BaseBookmaker):
    name = "ChampionBet"
    BASE = "https://www.championbet.ug/restapi/offer/en/"
    SPORTS_API = "https://www.championbet.ug/restapi/translate/en/sports"
    QUERY = "mobileVersion=2.47.4.19&locale=en"
    HEADERS = {"Accept": "application/json, text/plain, */*", "User-Agent": USER_AGENT,
               "Referer": "https://www.championbet.ug/mob/"}

    def fetch(self):
        data = self.get_json(f"{self.BASE}top/mob?offset=30&{self.QUERY}", headers=self.HEADERS)
        matches = [m for m in data.get("esMatches", [])
                   if m.get("id") and not m.get("live", False)]
        events = []
        with ThreadPoolExecutor(max_workers=MAX_THREADS) as pool:
            for fut in as_completed([pool.submit(self.fetch_match, m) for m in matches[:100]]):
                try:
                    events.extend(fut.result())
                except Exception:
                    pass
        return events

    def fetch_match(self, m):
        detail = self.get_json(f"{self.BASE}match/{m['id']}?{self.QUERY}", headers=self.HEADERS)
        if detail.get("live"):
            return []
        bets = detail.get("betMap", {}) or {}
        home = m.get("home") or detail.get("home")
        away = m.get("away") or detail.get("away")
        league = m.get("leagueName") or detail.get("leagueName")
        kickoff = m.get("kickOffTime") or detail.get("kickOffTime")
        events = []
        # 1x2
        odds = {}
        for key, code in (("1", "1"), ("X", "2"), ("2", "3")):
            for item in (bets.get(code) or {}).values():
                if isinstance(item, dict) and clean_odd(item.get("ov")):
                    odds[key] = item["ov"]
                    break
        if all(odds.get(k) for k in ("1", "X", "2")):
            evt = self.event(league, home, away, "1x2", odds, kickoff)
            if evt:
                events.append(evt)
        # all other betMap codes
        for code, outcomes in bets.items():
            if str(code) in ("1", "2", "3"):
                continue
            if not isinstance(outcomes, dict):
                continue
            vals = {}
            for sv, item in outcomes.items():
                if isinstance(item, dict) and clean_odd(item.get("ov")):
                    vals[sv] = item["ov"]
            if len(vals) < 2:
                continue
            evt = self.event(league, home, away, f"code:{code}", vals, kickoff)
            if evt:
                events.append(evt)
        return events


class Bet22(BaseBookmaker):
    name = "22Bet"
    API = "https://22bet.ug/service-api/main-line-feed/v3/games1x2"
    PARAMS = {"count": "100", "country": "191", "lng": "en_GB", "cfView": "3"}
    HEADERS = {"Accept": "application/json", "User-Agent": USER_AGENT, "Referer": "https://22bet.ug/"}

    def fetch(self):
        events = []
        for page in range(1, 21):
            params = dict(self.PARAMS)
            params["page"] = str(page)
            try:
                r = self.session.get(self.API, params=params, headers=self.HEADERS, timeout=TIMEOUT)
                if r.status_code != 200:
                    break
                data = r.json()
            except Exception:
                break
            rows = data.get("Value") or data.get("Games") or data.get("Events") or []
            if not rows:
                break
            for m in rows:
                prices = {}
                for i in m.get("E", []) or []:
                    if not isinstance(i, dict):
                        continue
                    t = str(i.get("T", "")).upper()
                    c = clean_odd(i.get("C"))
                    if not c:
                        continue
                    if t in ("1", "2", "3"):
                        prices[{"1": "1", "2": "X", "3": "2"}[t]] = c
                    else:
                        prices[t] = c
                ev = self.event(m.get("L"), m.get("O1"), m.get("O2"), "1x2", prices, m.get("S"))
                if ev:
                    events.append(ev)
        return events


class Melbet(Bet22):
    name = "Melbet"
    API = "https://melbet-424658.top/service-api/main-line-feed/v3/games1x2"
    HEADERS = {"Accept": "application/json", "User-Agent": USER_AGENT,
               "Referer": "https://melbet-424658.top/"}


class Betmaster(BaseBookmaker):
    name = "Betmaster"
    BASE = env("BETMASTER_BASE", "https://betmaster.com")
    HEADERS = {
        "Accept": "application/json, text/plain, */*", "Accept-Language": "en",
        "Content-Type": "application/json", "Origin": "https://betmaster.com",
        "Referer": "https://betmaster.com/", "User-Agent": USER_AGENT,
    }

    def fetch(self):
        now = datetime.now(timezone.utc)
        start = int((now - timedelta(hours=1)).timestamp())
        end = int((now + timedelta(days=14)).timestamp())
        candidates = [env("BETMASTER_EVENTS_URL", "")] or [
            f"{self.BASE}/api/feed/sr/events",
            f"{self.BASE}/api/feed/sr/schedule",
            f"{self.BASE}/api/feed/sr/matches",
        ]
        for url in [u for u in candidates if u]:
            for method, kw in (
                ("GET", {"params": {"sport_ids": "1", "start": start, "end": end}}),
                ("POST", {"json": {"sport_ids": [1], "start": start, "end": end}}),
            ):
                try:
                    r = self.session.get(url, headers=self.HEADERS, timeout=TIMEOUT, **kw) if method == "GET" \
                        else self.session.post(url, headers=self.HEADERS, timeout=TIMEOUT, **kw)
                    if r.status_code != 200:
                        continue
                    out = []
                    self._walk(r.json(), out, 0)
                    if out:
                        return out
                except Exception:
                    continue
        return []

    def _walk(self, obj, out, depth):
        if depth > 6:
            return
        if isinstance(obj, dict):
            ev = self._parse_event(obj)
            if ev:
                out.extend(ev)
            for v in obj.values():
                self._walk(v, out, depth + 1)
        elif isinstance(obj, list):
            for v in obj:
                self._walk(v, out, depth + 1)

    def _parse_event(self, d):
        home = away = None
        for k in ("home", "home_team", "homeTeam", "team1", "localteam", "home_name", "homeName"):
            if k in d and isinstance(d[k], str):
                home = d[k]
                break
        for k in ("away", "away_team", "awayTeam", "team2", "visitorteam", "away_name", "awayName"):
            if k in d and isinstance(d[k], str):
                away = d[k]
                break
        if not home or not away:
            return []
        kickoff = None
        for k in ("start_time", "startTime", "kickoff", "start", "start_timestamp", "time"):
            if k in d:
                kickoff = to_epoch(d[k])
                if kickoff:
                    break
        league = d.get("league") or d.get("tournament") or d.get("league_name") or ""
        out = []
        markets = d.get("markets") or d.get("market") or {}
        if isinstance(markets, dict):
            items = list(markets.items())
        elif isinstance(markets, list):
            items = [(str(m.get("id")), m) for m in markets if isinstance(m, dict)]
        else:
            items = []
        for mid, m in items:
            if not isinstance(m, dict):
                continue
            outcomes = m.get("outcomes") or m.get("odds") or m.get("prices") or []
            if isinstance(outcomes, dict):
                outcomes = list(outcomes.values())
            odds = {}
            for o in outcomes:
                if not isinstance(o, dict):
                    continue
                lbl = str(o.get("label") or o.get("name") or o.get("code") or o.get("id") or "").strip()
                val = clean_odd(o.get("odd") or o.get("odds") or o.get("price") or o.get("value") or o.get("decimal"))
                if lbl and val:
                    odds[lbl] = val
            if len(odds) < 2:
                continue
            mc = canonical_market(str(m.get("name", "")), str(mid))
            if not mc:
                mc = f"raw:{mid}"
            ev = self.event(league, home, away, mc, odds, kickoff)
            if ev:
                out.append(ev)
        return out


class AbaBet(BaseBookmaker):
    name = "AbaBet"

    def fetch(self):
        r = self.session.get("https://www.ababet.ug/soccer/match_result?mobile=1", timeout=TIMEOUT)
        r.raise_for_status()
        events = []
        soup = BeautifulSoup(r.text, "html.parser")
        for table in soup.find_all("table"):
            rows = [[c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
                    for tr in table.find_all("tr")]
            if len(rows) < 2:
                continue
            headers = [h.lower() for h in rows[0]]
            if "home" in headers and "away" in headers:
                for cells in rows[1:]:
                    if len(cells) < len(headers):
                        continue
                    row = dict(zip(headers, cells))
                    evt = self.event(row.get("league"), row["home"], row["away"], "1x2",
                                     {"1": row.get("1"), "X": row.get("x"), "2": row.get("2")})
                    if evt:
                        events.append(evt)
        return events


class Fortebet(BaseBookmaker):
    name = "Fortebet"

    def fetch(self):
        data = self.get_json("https://desktop.fortebet.ug/api/web/v1/offer/full-prematch-en").get("data", {})
        teams = data.get("competitors", {}) or {}
        events_map = data.get("event") or data.get("events") or {}
        markets_src = data.get("markets", {}) or {}
        events = []
        by_event = {}
        for m in (markets_src.values() if isinstance(markets_src, dict) else markets_src or []):
            if not isinstance(m, dict):
                continue
            eid = str(m.get("eventId"))
            by_event.setdefault(eid, []).append(m)
        for eid, ev in events_map.items():
            comps = ev.get("competitors", []) or []
            if len(comps) < 2:
                continue
            def cname(c):
                return c.get("name") if isinstance(c, dict) else (teams.get(str(c)) or {}).get("name")
            home, away = cname(comps[0]), cname(comps[1])
            league = ev.get("tournamentName") or ""
            for m in by_event.get(str(eid), []):
                odds_raw = m.get("odds", {})
                items = list(odds_raw.values()) if isinstance(odds_raw, dict) else odds_raw or []
                odds = {}
                for o in items:
                    if not isinstance(o, dict):
                        continue
                    lbl = str(o.get("outcomeId") or o.get("name") or "")
                    val = clean_odd(o.get("odds") or o.get("odd"))
                    if lbl and val:
                        odds[lbl] = val
                if len(odds) < 2:
                    continue
                mc = canonical_market(str(m.get("marketName", "")), str(m.get("marketId")))
                if not mc:
                    mc = f"raw:market_{m.get('marketId')}"
                evt = self.event(league, home, away, mc, odds)
                if evt:
                    events.append(evt)
        return events


class SportyBet(BaseBookmaker):
    name = "SportyBet"
    API = "https://www.sportybet.com/api/ug/factsCenter/pcUpcomingEvents"

    def fetch(self):
        events, seen = [], set()
        for page in range(1, MAX_PAGES + 1):
            try:
                data = self.post_json(self.API, {
                    "sportId": "sr:sport:1", "marketId": "", "pageNum": page,
                    "pageSize": 50, "option": 1})
            except Exception:
                break
            tournaments = (data.get("data") or {}).get("tournaments") or []
            new = 0
            for t in tournaments:
                league = t.get("name")
                for ev in t.get("events", []) or []:
                    key = (ev.get("homeTeamName"), ev.get("awayTeamName"))
                    if key in seen:
                        continue
                    seen.add(key)
                    new += 1
                    for m in ev.get("markets", []) or []:
                        mid = str(m.get("id"))
                        mname = str(m.get("name", ""))
                        spec = str(m.get("specifier", ""))
                        mc = canonical_market(mname, spec) or f"raw:{mid}"
                        odds = {}
                        for o in m.get("outcomes", []) or []:
                            lbl = str(o.get("name") or o.get("id") or "")
                            val = clean_odd(o.get("odds"))
                            if lbl and val:
                                odds[lbl] = val
                        evt = self.event(league, ev.get("homeTeamName"), ev.get("awayTeamName"),
                                         mc, odds, ev.get("estimateStartTime"))
                        if evt:
                            events.append(evt)
            if not tournaments or new == 0:
                break
        return events


class Betway(BaseBookmaker):
    name = "Betway Uganda"
    BASE = env("BETWAY_BASE", "https://betway.com/g/api/sports/content/")
    COMMON = {"BrandId": 3, "LanguageId": 1, "TerritoryId": 224, "TerritoryCode": "UG",
              "ClientTypeId": 1, "JurisdictionId": 2, "ClientIntegratorId": 1}

    def fetch(self):
        up = self.post_json(self.BASE + "getUpcoming", {**self.COMMON, "CategoryCName": "soccer", "PremiumOnly": False})
        ids = [e["EventId"] for e in up.get("EventSummaries", []) if "esoccer" not in e.get("EventTableKey", "")]
        events = []
        chunks = [ids[i:i + 20] for i in range(0, len(ids), 20)]
        with ThreadPoolExecutor(max_workers=MAX_THREADS) as pool:
            for fut in as_completed([pool.submit(self.fetch_chunk, c) for c in chunks]):
                try:
                    events.extend(fut.result())
                except Exception:
                    pass
        return events

    def fetch_chunk(self, ids):
        data = self.post_json(self.BASE + "getEvents", {**self.COMMON, "ExternalIds": ids, "CategoryCName": "soccer"})
        markets = {m["Id"]: m for m in data.get("Markets", [])}
        outcomes = {o["Id"]: o for o in data.get("Outcomes", [])}
        events = []
        for ev in data.get("Events", []):
            if ev.get("IsVirtual") or ev.get("SubCategoryCName") == "esoccer" or ev.get("IsSuspended"):
                continue
            for market in markets.values():
                if market.get("IsSuspended"):
                    continue
                odds = {}
                for grp in (market.get("OutcomeGroups") or {}).values():
                    if not isinstance(grp, dict):
                        continue
                    oids = grp.get("outcomes") or []
                    for oid in oids:
                        o = outcomes.get(oid)
                        if o and o.get("IsActive") and o.get("IsDisplay"):
                            lbl = str(o.get("Name") or o.get("Id") or "")
                            val = clean_odd(o.get("OddsDecimal"))
                            if lbl and val:
                                odds[lbl] = val
                if len(odds) < 2:
                    continue
                mc = canonical_market(str(market.get("Name", "")), str(market.get("Id")))
                if not mc:
                    mc = f"raw:{market.get('Id')}"
                evt = self.event(ev.get("SubCategoryName", ""), ev.get("HomeTeamName"),
                                 ev.get("AwayTeamName"), mc, odds, ev.get("Milliseconds") or ev.get("StartTime"))
                if evt:
                    events.append(evt)
        return events


class KBet(BaseBookmaker):
    name = "KBet"
    API = "https://kbet.ug/api/v1/events/upcoming"

    def fetch(self):
        events = []
        for params in ({"sport": "football", "hours": 168, "limit": 200},
                       {"sport": "football", "hours": 72, "limit": 100}):
            try:
                r = self.session.get(self.API, params=params, timeout=TIMEOUT)
                if r.status_code != 200:
                    continue
                data = r.json()
            except Exception:
                continue
            rows = data if isinstance(data, list) else data.get("events") or data.get("data") or []
            for m in rows:
                if not isinstance(m, dict) or m.get("is_live"):
                    continue
                by_mkt = {}
                for o in m.get("odds", []) or []:
                    if o.get("suspended"):
                        continue
                    mt = str(o.get("market_type") or "unknown")
                    lbl = str(o.get("label") or "")
                    val = clean_odd(o.get("value"))
                    if lbl and val:
                        by_mkt.setdefault(mt, {})[lbl] = val
                for mt, odds in by_mkt.items():
                    if len(odds) < 2:
                        continue
                    mc = canonical_market(mt) or f"raw:{mt}"
                    evt = self.event(m.get("league"),
                                     (m.get("home_team") or {}).get("name") if isinstance(m.get("home_team"), dict) else m.get("home_team"),
                                     (m.get("away_team") or {}).get("name") if isinstance(m.get("away_team"), dict) else m.get("away_team"),
                                     mc, odds, iso_epoch(m.get("start_time"), 3))
                    if evt:
                        events.append(evt)
            if events:
                break
        return events


class BetPawa(BaseBookmaker):
    name = "BetPawa"
    API_COMBO = "https://www.betpawa.ug/api/sportsbook/v1/combo-cards/list"
    API_V4 = "https://www.betpawa.ug/api/sportsbook/v4/events/lists/by-queries"
    API_HEADERS = {
        "Accept": "application/x-protobuf", "deviceType": "smart_phone",
        "X-Device-Fingerprint": "4c9ed8d1ed6d28524f18367420986b81",
        "X-Device-Client-Env": "screen=360x806;viewport=360x644;dpr=2",
        "Content-Type": "application/x-protobuf",
        "X-Pawa-Brand": "betpawa-uganda", "X-Pawa-Language": "en",
        "User-Agent": USER_AGENT,
    }

    def fetch(self):
        events = []
        try:
            events = self.fetch_combo()
        except Exception:
            pass
        if not events:
            try:
                events = self.fetch_v4()
            except Exception:
                pass
        return events

    def fetch_combo(self):
        events, seen = [], set()
        for page in range(MAX_PAGES):
            params = {"take": 16}
            if page > 0:
                params["skip"] = page * 16
            headers = {**self.API_HEADERS, "traceId": str(uuid.uuid4())}
            r = self.session.get(self.API_COMBO, params=params, headers=headers, timeout=TIMEOUT)
            if r.status_code != 200:
                break
            batch = _walk_betpawa_events(r.content)
            if not batch:
                break
            for ev in batch:
                key = (normalize(ev["home"]), normalize(ev["away"]), ev["market"], ev["kickoff"])
                if key not in seen:
                    seen.add(key)
                    events.append(ev)
        return events

    def fetch_v4(self):
        events, seen = [], set()
        payload = {"queries": [{
            "query": {"eventType": "UPCOMING", "categories": ["2"], "zones": {}, "hasOdds": True},
            "view": {"marketTypes": ["3743", "5000", "3795"]},
            "skip": 0, "take": 50,
        }]}
        headers = {**self.API_HEADERS, "traceId": str(uuid.uuid4())}
        r = self.session.get(self.API_V4, params={"q": json.dumps(payload, separators=(",", ":"))},
                             headers=headers, timeout=TIMEOUT)
        if r.status_code != 200:
            return []
        for ev in _walk_betpawa_events(r.content):
            key = (normalize(ev["home"]), normalize(ev["away"]), ev["market"], ev["kickoff"])
            if key not in seen:
                seen.add(key)
                events.append(ev)
        return events


class Betika(BaseBookmaker):
    name = "Betika"
    API = "https://api-ug.betika.com/v1/uo/matches"

    def fetch(self):
        events, seen = [], set()
        for page in range(1, MAX_PAGES + 1):
            params = {"page": page, "limit": 50, "tab": "", "sub_type_id": "",
                      "sport_id": "3", "sort_id": "1", "period_id": "-1", "esports": "false"}
            r = self.session.get(self.API, params=params, timeout=TIMEOUT)
            if r.status_code != 200:
                break
            data = r.json()
            rows = data.get("data") or []
            if not rows:
                break
            for m in rows:
                if m.get("is_esport") or m.get("is_srl"):
                    continue
                home, away = m.get("home_team"), m.get("away_team")
                if not home or not away:
                    continue
                kickoff = iso_epoch(m.get("start_time"), 3)
                league = " - ".join([p for p in (m.get("category"), m.get("competition_name")) if p])
                for market in m.get("odds") or []:
                    st = str(market.get("sub_type_id") or "")
                    mname = str(market.get("name") or st)
                    mc = canonical_market(mname, "") or f"raw:{st or mname}"
                    odds = {}
                    for o in market.get("odds") or []:
                        lbl = str(o.get("display") or o.get("odd_key") or "")
                        val = clean_odd(o.get("odd_value"))
                        if lbl and val:
                            odds[lbl] = val
                    evt = self.event(league, home, away, mc, odds, kickoff)
                    if evt:
                        events.append(evt)
                # fallback 1x2
                o1, ox, o2 = clean_odd(m.get("home_odd")), clean_odd(m.get("neutral_odd")), clean_odd(m.get("away_odd"))
                if o1 and ox and o2:
                    evt = self.event(league, home, away, "1x2", {"1": o1, "X": ox, "2": o2}, kickoff)
                    if evt:
                        events.append(evt)
            meta = data.get("meta") or {}
            total = int(meta.get("total") or 0)
            if len(rows) < 50 or (total and page * 50 >= total):
                break
        return events


class SapherBet(BaseBookmaker):
    name = "SapherBet"
    API = "https://fx.sapherb.com/v2/highlights/1"

    def fetch(self):
        events = []
        per_page = 50
        for page in range(1, MAX_PAGES + 1):
            params = {"lang": "en", "country_code": "ug", "page": page, "per_page": per_page,
                      "boosted": 0, "highlight_market_id": 0, "tournament_id": 0, "category_id": 0,
                      "upcoming": 0, "today": 0, "match_live_status": 0, "order_type": "priority"}
            r = self.session.get(self.API, params=params, timeout=TIMEOUT)
            if r.status_code != 200:
                break
            data = r.json()
            rows = data.get("data") or []
            if not rows:
                break
            for m in rows:
                if int(m.get("sport_id") or 0) != 1:
                    continue
                if int(m.get("status") or 0) != 0:
                    continue
                fs = m.get("fixture_status") or {}
                if fs.get("status_name") and fs.get("status_name") != "not_started":
                    continue
                home, away = m.get("home_team"), m.get("away_team")
                if not home or not away:
                    continue
                kickoff = iso_epoch(m.get("date"), 3)
                league = " - ".join([p for p in (m.get("country"), m.get("tournament")) if p])
                market = m.get("highlight_market") or {}
                odds = {}
                for o in market.get("outcomes") or []:
                    if not isinstance(o, dict) or int(o.get("active", 1)) != 1:
                        continue
                    alias = str(o.get("alias") or o.get("outcome_name") or "").strip().upper()
                    val = clean_odd(o.get("odds"))
                    if alias and val:
                        odds[alias] = val
                if len(odds) >= 2:
                    mc = canonical_market(str(market.get("market_name", ""))) or "1x2"
                    evt = self.event(league, home, away, mc, odds, kickoff)
                    if evt:
                        events.append(evt)
            last_page = int(data.get("last_page") or 0)
            if last_page and page >= last_page:
                break
        return events


BOOKMAKERS = [
    GSB(), TopBet(), ChampionBet(), Bet22(), Melbet(), Betmaster(),
    AbaBet(), Fortebet(), SportyBet(), Betway(), KBet(), BetPawa(),
    Betika(), SapherBet(),
]


# ---------------- arbitrage ----------------

def effective_odd(odd):
    return 1 + (odd - 1) * (1 - TAX_RATE)


def group_events(events):
    groups = {}
    for ev in sorted(events, key=lambda e: e["kickoff"] is None):
        candidates = groups.setdefault(ev["market"], [])
        best, best_score = None, NAME_MATCH
        for group in candidates:
            if any(e["bookmaker"] == ev["bookmaker"] for e in group):
                continue
            score = min(match_score(ev, e) for e in group)
            if score >= best_score:
                best, best_score = group, score
        if best is None:
            candidates.append([ev])
        else:
            best.append(ev)
    return [g for market in groups.values() for g in market]


def build_arb(group):
    market = group[0]["market"]
    # Collect all outcome keys present across the group
    all_keys = set()
    for e in group:
        all_keys.update(e["odds"].keys())
    if len(all_keys) < 2:
        return None
    # Only consider groups where every outcome has at least 2 valid quotes
    best = {}
    for k in all_keys:
        quotes = [(e["odds"][k], e["bookmaker"]) for e in group if k in e["odds"]]
        if len(quotes) < 1:
            continue
        best[k] = max(quotes, key=lambda x: x[0])
    if len(best) < 2:
        return None
    if len({book for _, book in best.values()}) < 2:
        return None
    if any(odd > ODD_LIMIT for odd, _ in best.values()):
        return None
    prob = sum(1 / effective_odd(odd) for odd, _ in best.values())
    if not MIN_PROB <= prob < PROB_LIMIT:
        return None

    stakes = {o: int(round(TOTAL_STAKE / effective_odd(odd) / prob / STAKE_STEP) * STAKE_STEP)
              for o, (odd, _) in best.items()}
    total = sum(stakes.values())
    if total <= 0:
        return None
    payouts = {o: round(stakes[o] * effective_odd(odd), 2) for o, (odd, _) in best.items()}
    profit = round((min(payouts.values()) - total) / total * 100, 2)
    if profit < MIN_PROFIT:
        return None

    first = group[0]
    used = {book for _, book in best.values()}
    checked = all(e["kickoff"] for e in group if e["bookmaker"] in used)
    return {
        "match": f"{first['home']} vs {first['away']}",
        "league": first["league"],
        "market": market,
        "kickoff": first["kickoff"],
        "kickoff_verified": checked,
        "profit": profit,
        "best_odds": best,
        "stakes": stakes,
        "payouts": payouts,
        "total_stake": total,
        "detected_at": utc_now(),
    }


def find_arbs(events):
    arbs = [a for a in (build_arb(g) for g in group_events(events) if len(g) > 1) if a]
    return sorted(arbs, key=lambda a: a["profit"], reverse=True)[:MAX_ARBS]


# ---------------- output ----------------

def format_arb(a):
    when = datetime.fromtimestamp(a["kickoff"], timezone.utc).strftime("%d %b %H:%M UTC") if a["kickoff"] else "kickoff unknown"
    lines = ["ARBITRAGE FOUND", a["match"], f"{a['market']} | {a['league']} | {when}",
             f"Profit after tax: {a['profit']:.2f}% on UGX {a['total_stake']:,}"]
    if not a["kickoff_verified"]:
        lines.append("CHECK: kickoff time not verified, confirm it is the same match")
    for o, (odd, book) in a["best_odds"].items():
        lines.append(f"{o}: {odd:.2f} @ {book} | Stake UGX {a['stakes'][o]:,} | Returns UGX {a['payouts'][o]:,.0f}")
    return "\n".join(lines)


def send_telegram(message):
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return
    try:
        requests.post(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
                      json={"chat_id": TELEGRAM_CHAT_ID, "text": message}, timeout=10).raise_for_status()
    except requests.RequestException as exc:
        logger.warning("Telegram error: %s", type(exc).__name__)


def write_dashboard(arbs, status):
    cards = "".join(f"<pre>{html.escape(format_arb(a))}</pre>" for a in arbs)
    books = "".join(f"<li>{html.escape(n)}: {html.escape(s)}</li>" for n, s in status["books"].items())
    atomic_write(HTML_FILE, f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Uganda Arbitrage Scanner</title>
<style>body{{background:#0b0f14;color:#e7edf5;font-family:Arial;padding:12px;max-width:900px;margin:auto}}
pre{{background:#111821;border:1px solid #24303d;border-radius:12px;padding:14px;white-space:pre-wrap}}</style>
</head><body><h1>Uganda Arbitrage Scanner</h1>
<p>Last scan: {status['finished_at']} | Events: {status['events']} | Arbs: {len(arbs)}</p>
{cards or '<p>No valid arbitrage in this scan.</p>'}
<h3>Bookmakers</h3><ul>{books}</ul></body></html>""")


def save_history(arbs):
    try:
        with open(HISTORY_FILE, encoding="utf-8") as f:
            history = json.load(f)
    except (OSError, ValueError):
        history = []
    if isinstance(history, dict):
        history = [history] if history else []
    elif not isinstance(history, list):
        history = []
    history.append({"timestamp": utc_now(), "count": len(arbs), "arbitrage": arbs})
    write_json(HISTORY_FILE, history[-100:])


def scan_once():
    started = time.time()
    events, books = [], {}
    write_json(STATUS_FILE, {"status": "running", "started_at": utc_now()})
    with ThreadPoolExecutor(max_workers=MAX_THREADS) as pool:
        for future in as_completed([pool.submit(b.safe_fetch) for b in BOOKMAKERS]):
            r = future.result()
            events.extend(r["events"])
            if r["error"]:
                books[r["bookmaker"]] = f"FAILED: {r['error'][:120]}"
            elif not r["events"]:
                books[r["bookmaker"]] = "EMPTY: no events parsed"
            else:
                timed = sum(1 for e in r["events"] if e["kickoff"])
                markets_count = len({e["market"] for e in r["events"]})
                books[r["bookmaker"]] = f"OK: {len(r['events'])} odds, {markets_count} markets, {timed} with kickoff"

    events = [e for e in events if not e["kickoff"] or e["kickoff"] > time.time()]
    arbs = find_arbs(events)
    status = {"status": "complete", "finished_at": utc_now(), "events": len(events),
              "arbs": len(arbs), "duration": round(time.time() - started, 2), "books": books}
    write_json(EVENTS_FILE, events)
    write_json(ARBS_FILE, arbs)
    write_json(STATUS_FILE, status)
    write_dashboard(arbs, status)
    save_history(arbs)

    print("\n=== BOOKMAKERS ===")
    for name, state in sorted(books.items()):
        print(f"{name:15} {state}")
    print(f"\n=== ARBS FOUND: {len(arbs)} ===")
    for a in arbs:
        text = format_arb(a)
        print("\n" + text)
        send_telegram(text)
    return arbs


if __name__ == "__main__":
    try:
        scan_once()
    except KeyboardInterrupt:
        logger.warning("Scanner interrupted.")