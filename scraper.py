#!/usr/bin/env python3
"""Uganda football arbitrage scanner (pre-match only, after 15% winnings tax)."""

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
MAX_THREADS = int(env("MAX_THREADS", "10"))
TOTAL_STAKE = int(env("TOTAL_STAKE", "10000"))
STAKE_STEP = int(env("STAKE_STEP", "50"))
MAX_ARBS = int(env("MAX_ARBS", "500"))
NAME_MATCH = float(env("NAME_MATCH", "0.85"))
KICKOFF_GAP = int(env("KICKOFF_GAP", "900"))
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
    "Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Mobile Safari/537.36"
)

HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
}

MARKETS = {
    "1x2": (("1", "X", "2"), "1X2"),
    "over15": (("over", "under"), "Over 1.5"),
    "btts": (("yes", "no"), "BTTS"),
}


# ---------------- helpers ----------------

def utc_now():
    return datetime.now(timezone.utc).isoformat()


def clean_odd(value):
    try:
        if isinstance(value, str):
            value = value.strip().replace(",", ".")
        odd = float(value)
    except (TypeError, ValueError):
        return None
    return round(odd, 4) if 1.01 <= odd <= 1000 else None


def to_epoch(value):
    """Kickoff as UTC seconds. Accepts seconds or milliseconds."""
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


def make_event(book, league, home, away, market, odds, kickoff=None):
    outcomes = MARKETS[market][0]
    odds = {k: clean_odd(odds.get(k)) for k in outcomes}
    kickoff = to_epoch(kickoff)
    if not home or not away or not all(odds.values()):
        return None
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
        "odds": odds,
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
    adapter = HTTPAdapter(
        max_retries=retry,
        pool_connections=MAX_THREADS,
        pool_maxsize=MAX_THREADS,
    )
    session.mount("https://", adapter)
    session.headers.update(HEADERS)
    return session


# ---------------- protobuf wire helpers (BetPawa) ----------------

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


def parse_proto_fields(buf):
    fields = []
    pos, end = 0, len(buf)
    while pos < end:
        try:
            tag, pos = _read_varint(buf, pos)
        except ValueError:
            break
        field_num, wire_type = tag >> 3, tag & 0x07
        if field_num == 0:
            break
        if wire_type == 0:
            val, pos = _read_varint(buf, pos)
            fields.append((field_num, 0, val))
        elif wire_type == 1:
            if pos + 8 > end:
                break
            fields.append((field_num, 1, buf[pos:pos + 8]))
            pos += 8
        elif wire_type == 2:
            length, pos = _read_varint(buf, pos)
            if pos + length > end:
                break
            fields.append((field_num, 2, buf[pos:pos + length]))
            pos += length
        elif wire_type == 5:
            if pos + 4 > end:
                break
            fields.append((field_num, 5, buf[pos:pos + 4]))
            pos += 4
        else:
            break
    return fields


def _as_text(b):
    try:
        s = b.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if s and all(ch.isprintable() or ch in "\t\r\n" for ch in s):
        return s
    return None


def _as_double(b):
    try:
        d = struct.unpack("<d", b)[0]
    except struct.error:
        return None
    return d if math.isfinite(d) else None


def _betpawa_outcome_details(buf, depth=0):
    """Find (label, odd) inside an OutcomeDetails protobuf message."""
    if depth > 4 or len(buf) < 4:
        return None
    fields = parse_proto_fields(buf)
    label, odd = None, None
    for fn, wt, val in fields:
        if wt == 2:
            t = _as_text(val)
            if t in ("1", "X", "2") and fn in (2, 8):
                label = t
        elif wt == 1:
            d = _as_double(val)
            if d is not None and 1.01 <= d <= 1000:
                odd = round(d, 4)
    if label and odd:
        return label, odd
    for fn, wt, val in fields:
        if wt == 2 and _as_text(val) is None:
            res = _betpawa_outcome_details(val, depth + 1)
            if res:
                return res
    return None


def _betpawa_collect_outcomes(buf, odds, depth=0):
    if depth > 8 or len(buf) < 4:
        return
    # If this message itself is OutcomeDetails
    res = _betpawa_outcome_details(buf, depth)
    if res:
        odds[res[0]] = res[1]
        return
    for fn, wt, val in parse_proto_fields(buf):
        if wt == 2 and _as_text(val) is None:
            _betpawa_collect_outcomes(val, odds, depth + 1)


def _betpawa_is_1x2_market(buf):
    for fn, wt, val in parse_proto_fields(buf):
        if wt == 2:
            t = _as_text(val)
            if t and (t == "3743" or "1X2 - FT" in t):
                return True
    # unwrap single/multiple nested wrappers
    for fn, wt, val in parse_proto_fields(buf):
        if wt == 2 and _as_text(val) is None:
            if _betpawa_is_1x2_market(val):
                return True
    return False


def _betpawa_extract_1x2(market_wrapper_buf):
    """Recursively locate 3743 / 1X2 - FT market and extract 1/X/2 odds."""
    odds = {}

    def walk(buf, depth=0, inside_1x2=False):
        if depth > 7 or len(buf) < 4:
            return
        fields = parse_proto_fields(buf)
        is_1x2 = inside_1x2 or _betpawa_is_1x2_market(buf)
        if is_1x2 and not inside_1x2:
            # collect outcomes from children of this market message
            res = _betpawa_outcome_details(buf)
            if res:
                odds[res[0]] = res[1]
            for fn, wt, val in fields:
                if wt == 2 and _as_text(val) is None:
                    _betpawa_collect_outcomes(val, odds)
            return
        for fn, wt, val in fields:
            if wt == 2 and _as_text(val) is None:
                walk(val, depth + 1, inside_1x2)

    walk(market_wrapper_buf)
    return odds


def _walk_betpawa_events(buf, depth=0):
    if depth > 7 or len(buf) < 8:
        return []
    fields = parse_proto_fields(buf)
    title, kickoff, sport, country, league = None, None, "", "", ""
    market_buffers = []

    for fn, wt, val in fields:
        if fn == 2 and wt == 2:
            t = _as_text(val)
            if t and " - " in t and title is None:
                title = t
        elif fn == 6 and wt == 2:
            for kfn, kwt, kval in parse_proto_fields(val):
                if kwt == 0 and kval > 1e8:
                    kickoff = to_epoch(kval)
        elif fn == 6 and wt == 0:
            kickoff = to_epoch(val)
        elif fn == 10 and wt == 2:
            for sfn, swt, sval in parse_proto_fields(val):
                if swt == 2:
                    t = _as_text(sval)
                    if t:
                        sport = t
        elif fn == 11 and wt == 2:
            for sfn, swt, sval in parse_proto_fields(val):
                if swt == 2:
                    t = _as_text(sval)
                    if t:
                        country = t
        elif fn == 12 and wt == 2:
            for sfn, swt, sval in parse_proto_fields(val):
                if swt == 2:
                    t = _as_text(sval)
                    if t:
                        league = t
        elif fn == 7 and wt == 2:
            market_buffers.append(val)

    if title and market_buffers:
        odds = {}
        for mbuf in market_buffers:
            odds.update(_betpawa_extract_1x2(mbuf))
        if all(odds.get(k) for k in ("1", "X", "2")):
            home, away = [p.strip() for p in title.split(" - ", 1)]
            lg = f"{country} - {league}".strip(" -") if (country and league) else (league or country or sport)
            ev = make_event("BetPawa", lg, home, away, "1x2", odds, kickoff)
            return [ev] if ev else []

    results = []
    for fn, wt, val in fields:
        if wt == 2 and len(val) >= 16 and _as_text(val) is None:
            results.extend(_walk_betpawa_events(val, depth + 1))
    return results


# ---------------- bookmakers ----------------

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

    def threaded(self, func, items):
        events, failures, last = [], 0, None
        with ThreadPoolExecutor(max_workers=MAX_THREADS) as pool:
            for future in as_completed([pool.submit(func, i) for i in items]):
                try:
                    events.extend(future.result())
                except Exception as exc:
                    failures, last = failures + 1, exc
        if failures:
            logger.warning("%s: %d requests failed (%s)", self.name, failures, last)
            if failures == len(items):
                raise last
        return events

    def safe_fetch(self):
        started = time.time()
        events, error = [], None
        try:
            events = [e for e in self.fetch() if e]
        except Exception as exc:
            error = str(exc)
        return {
            "bookmaker": self.name,
            "events": events,
            "error": error,
            "duration": round(time.time() - started, 2),
        }


class GSB(BaseBookmaker):
    name = "GSB"
    API = "https://gsb.ug/offering/sport/event/getevents"
    DAYS = int(env("GSB_DAYS", "7"))

    def __init__(self):
        super().__init__()
        self._warmed = False

    def _api_headers(self):
        return {
            "User-Agent": USER_AGENT,
            "Accept": "*/*, application/json",
            "Accept-Language": "en-US,en;q=0.9",
            "Content-Type": "application/json",
            "Origin": "https://gsb.ug",
            "Referer": "https://gsb.ug/",
            "BrandId": "112",
            "ChannelId": "4",
            "Language": "en-US",
            "Terminal": "gsb.ug",
        }

    def fetch(self):
        if not self._warmed:
            try:
                self.session.get(
                    "https://gsb.ug/",
                    headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
                    timeout=TIMEOUT,
                )
            except Exception:
                pass
            self._warmed = True

        to_date = (datetime.now(timezone.utc) + timedelta(days=self.DAYS)
                   ).strftime("%Y-%m-%dT00:00:00.000Z")
        events, seen, skip = [], set(), 0
        while skip < 5000:
            body = self.get_json(
                self.API,
                headers=self._api_headers(),
                params={
                    "betTypeIds": "-1",
                    "take": 20,
                    "skip": skip,
                    "statusId": "0",
                    "eventTypeId": "0",
                    "sportTypeIds": "31",
                    "toDate": to_date,
                },
            )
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
                name = str(market.get("n", "")).lower()
                prices = [p for p in market.get("odds", []) if p.get("s", 0) == 0]
                if name == "ft 1x2":
                    code, keys = "1x2", {"1": "1", "x": "X", "2": "2"}
                elif name == "under/over":
                    code, keys = "over15", {"over": "over", "under": "under"}
                    prices = [p for p in prices if str(p.get("l")) == "1.5"]
                elif name == "gg/ng":
                    code, keys = "btts", {"yes": "yes", "no": "no"}
                else:
                    continue
                if market.get("s", 0) != 0:
                    continue
                odds = {keys.get(str(p.get("n", "")).lower()): p.get("p") for p in prices}
                events.append(
                    self.event(ev.get("ln"), ev.get("h"), ev.get("a"), code, odds, iso_epoch(ev.get("gt")))
                )
        return events


class TopBet(BaseBookmaker):
    name = "TopBet"
    BASE = "https://www.topbet.ug/restapi/offer/en/"
    QUERY = "annex=13&mobileVersion=2.47.4.6&locale=en"

    def fetch(self):
        data = self.get_json(f"{self.BASE}categories/sport/S/l?{self.QUERY}")
        leagues = {
            c["id"]
            for c in data.get("categories", [])
            if c.get("type") == "LEAGUE" and c.get("count", 0) > 0 and c.get("id")
        }
        return self.threaded(self.fetch_league, list(leagues))

    def fetch_league(self, league_id):
        data = self.get_json(f"{self.BASE}sport/S/league/{league_id}/mob?{self.QUERY}")
        events = []
        for m in data.get("esMatches", []):
            bets = m.get("betMap", {})
            odds = {
                k: bets.get(n, {}).get("NULL", {}).get("ov")
                for k, n in (("1", "1"), ("X", "2"), ("2", "3"))
            }
            events.append(
                self.event(m.get("leagueName"), m.get("home"), m.get("away"), "1x2", odds, m.get("kickOffTime"))
            )
        return events


class ChampionBet(BaseBookmaker):
    name = "ChampionBet"
    BASE = "https://www.championbet.ug/restapi/offer/en/"
    QUERY = "annex=13&mobileVersion=2.47.4.3&locale=en"

    def fetch(self):
        data = self.get_json(f"{self.BASE}top/mob?offset=30&{self.QUERY}")
        matches = [
            m
            for m in data.get("esMatches", [])
            if m.get("id") and "soccer" in str(m.get("sportToken", "")).lower()
        ]
        return self.threaded(self.fetch_match, matches)

    def fetch_match(self, m):
        bets = self.get_json(f"{self.BASE}match/{m['id']}?{self.QUERY}").get("betMap", {})
        odds = {}
        for key, code in (("1", "1"), ("X", "2"), ("2", "3")):
            for item in (bets.get(code) or {}).values():
                if isinstance(item, dict) and clean_odd(item.get("ov")):
                    odds[key] = item["ov"]
                    break
        return [
            self.event(m.get("leagueName"), m.get("home"), m.get("away"), "1x2", odds, m.get("kickOffTime"))
        ]


class Bet22(BaseBookmaker):
    name = "22Bet"
    API = "https://22bet.ug/service-api/main-line-feed/v3/games1x2"
    PARAMS = {
        "count": "50",
        "country": "191",
        "lng": "en_GB",
        "cfView": "3",
    }
    HEADERS = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "Referer": "https://22bet.ug/",
    }

    def rows(self):
        r = self.session.get(self.API, params=self.PARAMS, headers=self.HEADERS, timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json()
        for key in ("Value", "Games", "Events", "Data"):
            if isinstance(data.get(key), list):
                return data[key]
        return data if isinstance(data, list) else []

    def fetch(self):
        events = []
        for m in self.rows():
            prices = {}
            for i in m.get("E", []) or []:
                if not isinstance(i, dict):
                    continue
                t = str(i.get("T", "")).upper()
                c = clean_odd(i.get("C"))
                if not c:
                    continue
                if t in ("1", "2", "3"):
                    key = {"1": "1", "2": "X", "3": "2"}[t]
                elif t in ("1", "X", "2"):
                    key = t
                else:
                    continue
                prices[key] = c
            events.append(
                self.event(m.get("L"), m.get("O1"), m.get("O2"), "1x2", prices, m.get("S"))
            )
        return events


class Melbet(Bet22):
    name = "Melbet"
    API = "https://melbet-424658.top/service-api/main-line-feed/v3/games1x2"
    PARAMS = {
        "count": "50",
        "country": "191",
        "lng": "en_GB",
        "cfView": "3",
    }
    HEADERS = {
        "Accept": "application/json",
        "User-Agent": USER_AGENT,
        "Referer": "https://melbet-424658.top/",
    }
    OLD_API = "https://melbet-424658.top/service-api/LineFeed/GetTopGamesStatZip"
    OLD_PARAMS = {"lng": "en", "antisports": "66", "partner": "8"}

    def rows(self):
        try:
            return super().rows()
        except Exception:
            data = self.get_json(self.OLD_API, params=self.OLD_PARAMS)
            return [m for m in data.get("Value", []) if m.get("SI") == 1]


def _bm_text(v):
    if isinstance(v, str):
        return v
    if isinstance(v, dict):
        for k in ("en", "name", "title", "value"):
            if isinstance(v.get(k), str):
                return v[k]
    return None


def _bm_odds_from_market(m):
    odds = {}
    outcomes = m.get("outcomes") or m.get("odds") or m.get("prices") or []
    if isinstance(outcomes, dict):
        outcomes = list(outcomes.values())
    for o in outcomes:
        if not isinstance(o, dict):
            continue
        label = str(o.get("label") or o.get("name") or o.get("code") or o.get("id") or "").strip()
        price = o.get("odd") or o.get("odds") or o.get("price") or o.get("value") or o.get("decimal")
        price = clean_odd(price)
        if label in ("1", "X", "2") and price:
            odds[label] = price
        elif label in ("1", "2", "3") and price:
            odds[{"1": "1", "2": "X", "3": "2"}[label]] = price
    return odds


class Betmaster(BaseBookmaker):
    name = "Betmaster"
    BASE = env("BETMASTER_BASE", "https://betmaster.com")
    HEADERS = {
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "en",
        "Content-Type": "application/json",
        "Origin": "https://betmaster.com",
        "Referer": "https://betmaster.com/",
        "User-Agent": USER_AGENT,
    }

    def fetch(self):
        try:
            self.session.get(
                f"{self.BASE}/api/page_data",
                params={"page_id": "sport_all"},
                headers=self.HEADERS,
                timeout=TIMEOUT,
            )
        except Exception:
            pass
        try:
            self.session.post(
                f"{self.BASE}/api/feed/sr/markets",
                json={},
                headers=self.HEADERS,
                timeout=TIMEOUT,
            )
        except Exception:
            pass

        now = datetime.now(timezone.utc)
        start = int((now - timedelta(hours=1)).timestamp())
        end = int((now + timedelta(days=7)).timestamp())
        override = env("BETMASTER_EVENTS_URL", "")
        candidates = [override] if override else [
            f"{self.BASE}/api/feed/sr/events",
            f"{self.BASE}/api/feed/sr/schedule",
            f"{self.BASE}/api/feed/sr/matches",
        ]

        for url in candidates:
            if not url:
                continue
            for method, kw in (
                ("GET", {"params": {"sport_ids": "1", "market_ids": "1", "start": start, "end": end}}),
                ("POST", {"json": {"sport_ids": [1], "market_ids": [1], "start": start, "end": end}}),
            ):
                try:
                    r = (
                        self.session.get(url, headers=self.HEADERS, timeout=TIMEOUT, **kw)
                        if method == "GET"
                        else self.session.post(url, headers=self.HEADERS, timeout=TIMEOUT, **kw)
                    )
                    if r.status_code != 200:
                        continue
                    found = self.parse_generic(r.json())
                    if found:
                        return found
                except Exception:
                    continue
        return []

    def parse_generic(self, data):
        out = []
        self._walk(data, out, 0)
        return out

    def _walk(self, obj, out, depth):
        if depth > 6:
            return
        if isinstance(obj, dict):
            ev = self._parse_event(obj)
            if ev:
                out.append(ev)
            for v in obj.values():
                self._walk(v, out, depth + 1)
        elif isinstance(obj, list):
            for v in obj:
                self._walk(v, out, depth + 1)

    def _parse_event(self, d):
        home = away = None
        for k in ("home", "home_team", "homeTeam", "team1", "localteam", "home_name", "homeName"):
            if k in d:
                home = _bm_text(d[k])
                if home:
                    break
        for k in ("away", "away_team", "awayTeam", "team2", "visitorteam", "away_name", "awayName"):
            if k in d:
                away = _bm_text(d[k])
                if away:
                    break
        if not home or not away:
            return None

        kickoff = None
        for k in ("start_time", "startTime", "kickoff", "start", "start_timestamp", "time"):
            if k in d:
                kickoff = to_epoch(d[k])
                if kickoff:
                    break

        odds = {}
        markets = d.get("markets") or d.get("market") or d.get("odds") or {}
        if isinstance(markets, dict):
            m1 = markets.get("1")
            if isinstance(m1, dict):
                odds = _bm_odds_from_market(m1)
        elif isinstance(markets, list):
            for m in markets:
                if isinstance(m, dict) and str(m.get("id")) == "1":
                    odds = _bm_odds_from_market(m)
                    break
        if not odds:
            for k in ("1", "X", "2"):
                if k in d:
                    odds[k] = d[k]
        if not odds:
            return None

        league = d.get("league") or d.get("tournament") or d.get("league_name") or ""
        return self.event(league, home, away, "1x2", odds, kickoff)


class AbaBet(BaseBookmaker):
    name = "AbaBet"

    def fetch(self):
        r = self.session.get("https://www.ababet.ug/soccer/match_result?mobile=1", timeout=TIMEOUT)
        r.raise_for_status()
        events = []
        soup = BeautifulSoup(r.text, "html.parser")
        for table in soup.find_all("table"):
            rows = [
                [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
                for tr in table.find_all("tr")
            ]
            if len(rows) < 2:
                continue
            headers = [h.lower() for h in rows[0]]
            if "home" in headers and "away" in headers:
                for cells in rows[1:]:
                    if len(cells) < len(headers):
                        continue
                    row = dict(zip(headers, cells))
                    ev = self.event(
                        row.get("league"),
                        row.get("home"),
                        row.get("away"),
                        "1x2",
                        {"1": row.get("1"), "X": row.get("x"), "2": row.get("2")},
                    )
                    if ev:
                        events.append(ev)
            else:
                for cells in rows[1:]:
                    if len(cells) >= 5:
                        o1, ox, o2 = clean_odd(cells[-3]), clean_odd(cells[-2]), clean_odd(cells[-1])
                        if o1 and ox and o2:
                            ev = self.event("", cells[0], cells[1], "1x2", {"1": o1, "X": ox, "2": o2})
                            if ev:
                                events.append(ev)
        return events


class Fortebet(BaseBookmaker):
    name = "Fortebet"

    def fetch(self):
        data = self.get_json(
            "https://desktop.fortebet.ug/api/web/v1/offer/full-prematch-en"
        ).get("data", {})
        teams = data.get("competitors", {}) or {}
        events_map = data.get("event") or data.get("events") or {}
        markets_src = data.get("markets", {}) or {}

        by_event = {}
        if isinstance(markets_src, dict):
            for m in markets_src.values():
                if str(m.get("marketId")) == "1":
                    by_event.setdefault(str(m.get("eventId")), m)
        elif isinstance(markets_src, list):
            for m in markets_src:
                if isinstance(m, dict) and str(m.get("marketId")) == "1":
                    by_event.setdefault(str(m.get("eventId")), m)

        events = []
        for event_id, ev in events_map.items():
            comps = ev.get("competitors", []) or []
            market = by_event.get(str(event_id))
            if len(comps) < 2 or not market:
                continue

            def comp_name(c):
                if isinstance(c, dict):
                    return c.get("name")
                return (teams.get(str(c)) or {}).get("name")

            home, away = comp_name(comps[0]), comp_name(comps[1])
            odds_raw = market.get("odds", {})
            if isinstance(odds_raw, dict):
                odds_iter = list(odds_raw.values())
            else:
                odds_iter = odds_raw or []
            prices = sorted(
                (str(o.get("outcomeId")), clean_odd(o.get("odds")))
                for o in odds_iter
                if isinstance(o, dict) and clean_odd(o.get("odds"))
            )
            if len(prices) != 3:
                continue
            events.append(
                self.event(
                    ev.get("tournamentName"),
                    home,
                    away,
                    "1x2",
                    dict(zip(("1", "X", "2"), (p[1] for p in prices))),
                )
            )
        return events


class SportyBet(BaseBookmaker):
    name = "SportyBet"
    API_OLD = "https://www.sportybet.com/api/ug/factsCenter/wapConfigurableEventsByOrder"
    API_NEW = "https://www.sportybet.com/api/ug/factsCenter/pcUpcomingEvents"

    def fetch(self):
        events, seen = [], set()
        for page in range(1, 21):
            data = None
            try:
                data = self.post_json(
                    self.API_NEW,
                    {
                        "sportId": "sr:sport:1",
                        "marketId": "1,18",
                        "pageNum": page,
                        "pageSize": 20,
                        "option": 1,
                    },
                )
            except Exception:
                try:
                    data = self.post_json(
                        self.API_OLD,
                        {
                            "productId": 3,
                            "sportId": "sr:sport:1",
                            "order": 0,
                            "pageNum": page,
                            "pageSize": 20,
                            "withTwoUpMarket": True,
                            "withOneUpMarket": True,
                        },
                    )
                except Exception:
                    break

            tournaments = (data.get("data") or {}).get("tournaments") or []
            new = 0
            for t in tournaments:
                league_name = t.get("name")
                for ev in t.get("events", []) or []:
                    key = (ev.get("homeTeamName"), ev.get("awayTeamName"))
                    if key in seen:
                        continue
                    seen.add(key)
                    new += 1
                    events.extend(self.parse(league_name, ev))
            if not tournaments or new == 0:
                break
        return events

    def parse(self, league, ev):
        found = []
        for m in ev.get("markets", []) or []:
            market_id = str(m.get("id"))
            if market_id == "1":
                code, keys = "1x2", {"1": "1", "2": "X", "3": "2"}
            elif market_id == "18" and m.get("specifier") == "total=1.5":
                code, keys = "over15", {"12": "over", "13": "under"}
            else:
                continue
            odds = {keys.get(str(o.get("id"))): o.get("odds") for o in m.get("outcomes", [])}
            found.append(
                self.event(
                    league,
                    ev.get("homeTeamName"),
                    ev.get("awayTeamName"),
                    code,
                    odds,
                    ev.get("estimateStartTime"),
                )
            )
        return found


class Betway(BaseBookmaker):
    name = "Betway Uganda"
    BASE = env("BETWAY_BASE", "https://betway.com/g/api/sports/content/")
    COMMON = {
        "BrandId": 3,
        "LanguageId": 1,
        "TerritoryId": 224,
        "TerritoryCode": "UG",
        "ClientTypeId": 1,
        "JurisdictionId": 2,
        "ClientIntegratorId": 1,
    }

    def call(self, method, **extra):
        return self.post_json(self.BASE + method, {**self.COMMON, **extra})

    def fetch(self):
        up = self.call("getUpcoming", CategoryCName="soccer", PremiumOnly=False)
        ids = [
            e["EventId"]
            for e in up.get("EventSummaries", [])
            if "esoccer" not in e.get("EventTableKey", "")
        ]
        return self.threaded(self.fetch_chunk, [ids[i:i + 20] for i in range(0, len(ids), 20)])

    def fetch_chunk(self, ids):
        return self.parse(
            self.call("getEvents", ExternalIds=ids, MarketCName="win-draw-win", CategoryCName="soccer")
        )

    def parse(self, data):
        markets = {m["Id"]: m for m in data.get("Markets", [])}
        outcomes = {o["Id"]: o for o in data.get("Outcomes", [])}
        events = []
        for ev in data.get("Events", []):
            fmap = ev.get("FilterMarkets", {}) or {}
            market = markets.get(fmap.get("win-draw-win")) or next(iter(markets.values()), None)
            if (
                ev.get("IsVirtual")
                or ev.get("SubCategoryCName") == "esoccer"
                or ev.get("IsSuspended")
                or not market
                or market.get("IsSuspended")
            ):
                continue
            odds = {}
            groups = market.get("OutcomeGroups", {}) or {}
            for side, key in (("home", "1"), ("draw", "X"), ("away", "2"), ("1", "1"), ("X", "X"), ("2", "2")):
                grp = groups.get(side, {})
                ids = grp.get("outcomes") if isinstance(grp, dict) else None
                o = outcomes.get(ids[0]) if ids else None
                if o and o.get("IsActive") and o.get("IsDisplay"):
                    odds[key] = o.get("OddsDecimal")
                    break
            events.append(
                self.event(
                    f"{ev.get('SubCategoryName', '')} {ev.get('GroupName', '')}".strip(),
                    ev.get("HomeTeamName"),
                    ev.get("AwayTeamName"),
                    "1x2",
                    odds,
                    ev.get("Milliseconds") or ev.get("StartTime"),
                )
            )
        return events


class KBet(BaseBookmaker):
    name = "KBet"
    API = "https://kbet.ug/api/v1/events/upcoming"

    def fetch(self):
        variants = [
            {"sport": "football", "hours": 72, "limit": 50},
            {"sport": "football", "limit": 50},
            {"sport": "Football", "hours": 24, "limit": 50},
            {"page": 1},
        ]
        for params in variants:
            try:
                r = self.session.get(self.API, params=params, timeout=TIMEOUT)
                if r.status_code != 200:
                    continue
                return self.parse(r.json())
            except Exception:
                continue
        raise RuntimeError("KBet 422/params rejected")

    def parse(self, data):
        rows = data if isinstance(data, list) else (data.get("events") or data.get("data") or [])
        events = []
        for m in rows:
            if not isinstance(m, dict) or m.get("is_live"):
                continue
            odds = {
                o.get("label"): o.get("value")
                for o in m.get("odds", []) or []
                if o.get("market_type") == "match-result" and not o.get("suspended")
            }
            events.append(
                self.event(
                    m.get("league"),
                    (m.get("home_team") or {}).get("name") if isinstance(m.get("home_team"), dict) else m.get("home_team"),
                    (m.get("away_team") or {}).get("name") if isinstance(m.get("away_team"), dict) else m.get("away_team"),
                    "1x2",
                    odds,
                    iso_epoch(m.get("start_time"), 3),
                )
            )
        return events


class BetPawa(BaseBookmaker):
    name = "BetPawa"
    API = "https://www.betpawa.ug/api/sportsbook/v4/events/lists/by-queries"
    API_HEADERS = {
        "Accept": "application/x-protobuf",
        "deviceType": "smart_phone",
        "X-Device-Fingerprint": "4c9ed8d1ed6d28524f18367420986b81",
        "X-Device-Client-Env": "screen=360x806;viewport=360x644;dpr=2",
        "Content-Type": "application/x-protobuf",
        "X-Pawa-Brand": "betpawa-uganda",
        "X-Pawa-Language": "en",
        "User-Agent": USER_AGENT,
    }
    MARKET_TYPES = ["3743", "28000810", "28000850"]

    def fetch(self):
        events, seen = [], set()
        take = 20
        max_pages = int(env("BETPAWA_MAX_PAGES", "25"))
        for page in range(max_pages):
            payload = {
                "queries": [{
                    "query": {
                        "eventType": "UPCOMING",
                        "categories": ["2"],
                        "zones": {},
                        "hasOdds": True,
                    },
                    "view": {"marketTypes": self.MARKET_TYPES},
                    "skip": page * take,
                    "take": take,
                }]
            }
            headers = {**self.API_HEADERS, "traceId": str(uuid.uuid4())}
            r = self.session.get(
                self.API,
                params={"q": json.dumps(payload, separators=(",", ":"))},
                headers=headers,
                timeout=TIMEOUT,
            )
            r.raise_for_status()
            batch = _walk_betpawa_events(r.content)
            new = 0
            for ev in batch:
                key = (normalize(ev["home"]), normalize(ev["away"]), ev["kickoff"])
                if key not in seen:
                    seen.add(key)
                    events.append(ev)
                    new += 1
            if new == 0:
                break
        return events


BOOKMAKERS = [
    GSB(),
    TopBet(),
    Bet22(),
    Betmaster(),
    ChampionBet(),
    AbaBet(),
    Fortebet(),
    SportyBet(),
    Melbet(),
    Betway(),
    KBet(),
    BetPawa(),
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
    outcomes, label = MARKETS[market]
    best = {
        o: max(((e["odds"][o], e["bookmaker"]) for e in group), key=lambda x: x[0])
        for o in outcomes
    }
    if len({book for _, book in best.values()}) < 2:
        return None
    if any(odd > ODD_LIMIT for odd, _ in best.values()):
        return None
    prob = sum(1 / effective_odd(odd) for odd, _ in best.values())
    if not MIN_PROB <= prob < PROB_LIMIT:
        return None

    stakes = {
        o: int(round(TOTAL_STAKE / effective_odd(odd) / prob / STAKE_STEP) * STAKE_STEP)
        for o, (odd, _) in best.items()
    }
    total = sum(stakes.values())
    payouts = {o: round(stakes[o] * effective_odd(odd), 2) for o, (odd, _) in best.items()}
    profit = round((min(payouts.values()) - total) / total * 100, 2) if total else 0
    if profit < MIN_PROFIT:
        return None

    first = group[0]
    used = {book for _, book in best.values()}
    checked = all(e["kickoff"] for e in group if e["bookmaker"] in used)
    return {
        "match": f"{first['home']} vs {first['away']}",
        "league": first["league"],
        "market": label,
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
    when = (
        datetime.fromtimestamp(a["kickoff"], timezone.utc).strftime("%d %b %H:%M UTC")
        if a["kickoff"]
        else "kickoff unknown"
    )
    lines = [
        "ARBITRAGE FOUND",
        a["match"],
        f"{a['market']} | {a['league']} | {when}",
        f"Profit after tax: {a['profit']:.2f}% on UGX {a['total_stake']:,}",
    ]
    if not a["kickoff_verified"]:
        lines.append("CHECK: kickoff time not verified, confirm it is the same match")
    for o, (odd, book) in a["best_odds"].items():
        lines.append(
            f"{o}: {odd:.2f} @ {book} | Stake UGX {a['stakes'][o]:,}"
            f" | Returns UGX {a['payouts'][o]:,.0f}"
        )
    return "\n".join(lines)


def send_telegram(message):
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return
    try:
        requests.post(
            f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage",
            json={"chat_id": TELEGRAM_CHAT_ID, "text": message},
            timeout=10,
        ).raise_for_status()
    except requests.RequestException as exc:
        logger.warning("Telegram error: %s", type(exc).__name__)


def write_dashboard(arbs, status):
    cards = "".join(f"<pre>{html.escape(format_arb(a))}</pre>" for a in arbs)
    books = "".join(
        f"<li>{html.escape(n)}: {html.escape(s)}</li>" for n, s in status["books"].items()
    )
    atomic_write(
        HTML_FILE,
        f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Uganda Arbitrage Scanner</title>
<style>body{{background:#0b0f14;color:#e7edf5;font-family:Arial;padding:12px;max-width:900px;margin:auto}}
pre{{background:#111821;border:1px solid #24303d;border-radius:12px;padding:14px;white-space:pre-wrap}}</style>
</head><body><h1>Uganda Arbitrage Scanner</h1>
<p>Last scan: {status['finished_at']} | Events: {status['events']} | Arbs: {len(arbs)}</p>
{cards or '<p>No valid arbitrage in this scan.</p>'}
<h3>Bookmakers</h3><ul>{books}</ul></body></html>""",
    )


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
                books[r["bookmaker"]] = f"OK: {len(r['events'])} markets, {timed} with kickoff"

    events = [e for e in events if not e["kickoff"] or e["kickoff"] > time.time()]
    arbs = find_arbs(events)
    status = {
        "status": "complete",
        "finished_at": utc_now(),
        "events": len(events),
        "arbs": len(arbs),
        "duration": round(time.time() - started, 2),
        "books": books,
    }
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
