#!/usr/bin/env python3
"""Shared core for the holiday-announcement IRC bots in this repo (pyxmasbot,
pynewyearbot): announces a given holiday as it arrives in each UTC offset.

A from-scratch reimplementation of https://github.com/TehPeGaSuS/xmasbot
(the original Go bot, Christmas-only) keeping the same user-facing behaviour
(commands, announcements, IRC colors) with far less code: no code-gen pipeline for the
timezone-abbreviation table (built at runtime from the stdlib's zoneinfo
database instead of a bundled CSV + generator), generalized to any
month/day + holiday name so it isn't Christmas-specific.

Commands (prefix configurable, default "!"; <cmd> is e.g. "xmas" or "newyear"):
    !next                  time until the next announcement
    !previous / !prev      time since the last one
    !remaining             how many timezones are left this cycle
    !<cmd> <place|TZ|UTC+N> holiday status for a location, tz abbreviation, or UTC offset
    !time <place|TZ|UTC+N>  current time for a location, tz abbreviation, or UTC offset
    !time                   current UTC time
    !help                   list commands
    !source                 link to this bot's source
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import io
import json
import os
import re
import shutil
import ssl
import sys
import tempfile
import threading
import time
import urllib.request
import zipfile
import zoneinfo
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import available_timezones, ZoneInfo

import geonames
from geonames import LookupFailed

try:
    import requests
except ImportError:
    requests = None

HERE = Path(__file__).resolve().parent
STATE_DIR = HERE / "state"  # downloaded timezone data, what was already announced
SOURCE_URL = "https://github.com/TehPeGaSuS/holidaybot"  # repo for both bots
ORIGINAL_URL = "https://github.com/TehPeGaSuS/xmasbot"  # the Go bot this ports

# mIRC color codes (https://modern.ircdocs.horse/formatting.html), matching
# what xmasbot (green, 03) and newyearsbot (blue, 02) use.
IRC_BOLD = "\x02"
IRC_BLUE = "02"
IRC_GREEN = "03"
IRC_RED = "04"
IRC_YELLOW = "08"  # closest mIRC code to "gold"
IRC_RESET = "\x0f"


def col(s: str, enabled: bool, code: str = IRC_GREEN) -> str:
    """Bold + color, like the original bots' `bot.col()` (mIRC formatting)."""
    return f"{IRC_BOLD}\x03{code}{s}{IRC_RESET}" if enabled else s


# ---------------------------------------------------------------------------
# Timezone rules: the latest IANA database, downloaded once at startup so the
# bot doesn't depend on how old the machine's own copy is.
# ---------------------------------------------------------------------------

TZDATA_URL = "https://pypi.org/pypi/tzdata/json"


def _fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=10) as resp:
        return resp.read()


def _saved_tzdata() -> list[Path]:
    """Downloaded versions, oldest first."""
    found = [d for d in STATE_DIR.glob("tzdata-*") if re.fullmatch(r"tzdata-\d+(\.\d+)*", d.name)]
    return sorted(found, key=lambda d: [int(n) for n in d.name[len("tzdata-"):].split(".")])


def _download_tzdata() -> Path:
    """Fetch the newest tzdata from PyPI (unless we have it), return its folder."""
    info = json.loads(_fetch(TZDATA_URL))
    version = info["info"]["version"]
    if not re.fullmatch(r"\d+(\.\d+)*", version):
        raise ValueError(f"unexpected tzdata version {version!r}")
    dest = STATE_DIR / f"tzdata-{version}"
    if dest.is_dir():
        return dest
    wheel = next(u for u in info["urls"] if u["packagetype"] == "bdist_wheel")
    data = _fetch(wheel["url"])
    if hashlib.sha256(data).hexdigest() != wheel["digests"]["sha256"]:
        raise ValueError("tzdata checksum mismatch")
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    # Unpack aside and rename, so a half-written copy is never used.
    tmp = Path(tempfile.mkdtemp(prefix="tmp-tzdata-", dir=STATE_DIR))
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            z.extractall(tmp, [n for n in z.namelist() if n.startswith("tzdata/zoneinfo/")])
        try:
            (tmp / "tzdata").rename(dest)
        except OSError:
            if not dest.is_dir():  # otherwise the other bot just saved it
                raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return dest


def update_tzdata(attempts: int = 3) -> None:
    """Switch to the newest timezone rules: PyPI's, else the last download,
    else whatever this machine has. Call before using any ZoneInfo."""
    path = None
    for attempt in range(1, attempts + 1):
        try:
            path = _download_tzdata()
            break
        except Exception as exc:  # noqa: BLE001 - never keep the bot from starting
            print(f"timezone data download failed ({attempt}/{attempts}): {exc}", file=sys.stderr)
            if attempt < attempts:
                time.sleep(3)
    if path is None:
        saved = _saved_tzdata()
        path = saved[-1] if saved else None
    if path is None:
        print("WARNING: using this machine's own timezone data, which may be outdated", file=sys.stderr)
        return
    zoneinfo.reset_tzpath([str(path / "zoneinfo")])
    ZoneInfo.clear_cache()
    print(f"timezone data: {path.name}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Places to announce (tz.json, from the original project's list), plus a
# runtime-built abbreviation table (replaces the CSV + codegen tools).
# ---------------------------------------------------------------------------

@dataclass
class TZEntry:
    offset: float  # hours from UTC
    countries: list[dict]

    def label(self, colors: bool = False) -> str:
        parts = []
        for c in self.countries:
            cities = c.get("cities") or []
            name = f"{IRC_BOLD}{c['name']}{IRC_RESET}" if colors else c["name"]
            parts.append(f"{name} ({', '.join(cities)})" if cities else name)
        return ", ".join(parts)


def strip_json_comments(text: str) -> str:
    """Strip // and /* */ comments from JSONC-ish text, respecting strings."""
    out = []
    i, n, in_string = 0, len(text), False
    while i < n:
        c = text[i]
        if in_string:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == '"':
                in_string = False
            i += 1
            continue
        if c == '"':
            in_string = True
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "/":
            i = text.find("\n", i)
            i = n if i == -1 else i
            continue
        if c == "/" and i + 1 < n and text[i + 1] == "*":
            end = text.find("*/", i + 2)
            i = n if end == -1 else end + 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def load_jsonc(path: str):
    with open(path) as f:
        return json.loads(strip_json_comments(f.read()))


def load_zones(year: int, month: int, day: int) -> list[TZEntry]:
    """Group the places in tz.json by their UTC offset at that date's local
    midnight, earliest to reach it first."""
    groups: dict[float, dict[str, list[str]]] = {}
    for place in json.loads((HERE / "tz.json").read_text(encoding="utf-8")):
        try:
            tz = ZoneInfo(place["tz"])
        except zoneinfo.ZoneInfoNotFoundError:
            print(f"skipping {place}: unknown timezone", file=sys.stderr)
            continue
        offset = datetime(year, month, day, tzinfo=tz).utcoffset().total_seconds() / 3600
        cities = groups.setdefault(offset, {}).setdefault(place["country"], [])
        if place.get("city"):
            cities.append(place["city"])
    return [TZEntry(offset, [{"name": name, "cities": cities} for name, cities in groups[offset].items()])
            for offset in sorted(groups, reverse=True)]


# Several abbreviations are shared (CST: Chicago/Shanghai, IST: India/Israel/
# Ireland, PST: Los Angeles/Manila, ...): the first zone listed here wins.
PREFERRED_ZONES = [
    "America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles",
    "America/Anchorage", "Pacific/Honolulu", "America/Halifax", "America/St_Johns",
    "Europe/London", "Europe/Lisbon", "Europe/Paris", "Europe/Athens", "Europe/Moscow",
    "Asia/Kolkata", "Asia/Tokyo", "Asia/Seoul", "Asia/Hong_Kong", "Australia/Sydney",
]


def build_abbr_table() -> dict[str, int]:
    """abbr -> UTC offset in seconds, from the tz database's winter and summer
    abbreviations. Fixed order, so the answers don't change between runs."""
    table: dict[str, int] = {}
    year = datetime.now(timezone.utc).year
    names = available_timezones()
    for name in [z for z in PREFERRED_ZONES if z in names] + sorted(names):
        for month in (1, 7):
            try:
                local = datetime(year, month, 1, tzinfo=ZoneInfo(name))
                abbr = local.tzname()
            except Exception:  # noqa: BLE001 - skip a broken zone
                continue
            if abbr and abbr.isalpha():
                table.setdefault(abbr.upper(), int(local.utcoffset().total_seconds()))
    return table


_UTC_RE = re.compile(r"^(?:UTC|GMT)?\s*([+-])\s*(\d{1,2})(?::?(\d{2}))?$", re.IGNORECASE)


class TZParseError(ValueError):
    pass


def parse_utc_offset(text: str) -> int:
    """Parse 'UTC+5', 'GMT-3:30', '+05:00' -> offset in seconds."""
    m = _UTC_RE.match(text.strip())
    if not m:
        raise TZParseError(f"couldn't parse timezone: {text!r}")
    sign, hours, minutes = m.groups()
    hours, minutes = int(hours), int(minutes or 0)
    if hours > 14 or (hours == 14 and minutes > 0):
        raise TZParseError("timezone offset out of range")
    total = hours * 3600 + minutes * 60
    return -total if sign == "-" else total


def resolve_offset(query: str, abbrs: dict[str, int]) -> int:
    """Resolve a tz abbreviation or a UTC offset string to seconds."""
    key = query.strip().upper()
    if key in abbrs:
        return abbrs[key]
    return parse_utc_offset(query)


def human_duration(delta: timedelta) -> str:
    total = int(abs(delta.total_seconds()))
    weeks, rem = divmod(total, 7 * 86400)
    days, rem = divmod(rem, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, seconds = divmod(rem, 60)
    units = [("week", weeks), ("day", days), ("hour", hours), ("minute", minutes), ("second", seconds)]
    parts = [(n, v) for n, v in units if v > 0]
    parts = parts[:2] or [("second", 0)]
    return " ".join(f"{v} {n}{'s' if v != 1 else ''}" for n, v in parts)


def short_address(display_name: str) -> str:
    """LocationIQ's display_name (Nominatim-compatible) is a full admin hierarchy (city, county,
    region, historical region, postal code, country, ...). Keep city +
    state/region + country: enough to tell apart e.g. Paris, France vs.
    Paris, Texas, United States, without the verbose county/historical-region
    middle. Postal codes (or any numeric-only component) are skipped, since
    they disambiguate nothing and some countries put them right before the
    country name."""
    parts = [p.strip() for p in display_name.split(",")]
    country = parts[-1]
    rest = [p for p in parts[:-1] if not p.replace(" ", "").isdigit()]
    if not rest:
        return display_name
    if len(rest) == 1:
        return f"{rest[0]}, {country}"
    return f"{rest[0]}, {rest[-1]}, {country}"


def normalize(s: str) -> str:
    return " ".join(s.strip().lower().split())


def next_target(now: datetime, month: int, day: int) -> datetime:
    """This year's <month>/<day> 00:00 UTC while we're still on that UTC day
    or before it, otherwise next year's."""
    this_year = datetime(now.year, month, day, tzinfo=timezone.utc)
    year = now.year if now < this_year + timedelta(days=1) else now.year + 1
    return datetime(year, month, day, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# LocationIQ geocoding (Nominatim-compatible API, but with a usable free-tier
# rate limit instead of the public Nominatim instance's aggressive
# throttling), with a tiny in-memory cache. The alternative is geonames.py
# (--geocoder geonames), which works offline and needs no API key.
# ---------------------------------------------------------------------------

class Geocoder:
    # LocationIQ's free tier allows 2 req/sec; stay comfortably under that.
    MIN_INTERVAL = 0.6

    def __init__(self, api_key: str, server: str):
        self.api_key = api_key
        self.server = server.rstrip("/")
        self.cache: dict[str, dict | None] = {}
        self.tz_cache: dict[tuple[str, str], str | None] = {}
        self._last_request = 0.0
        self._lock = threading.Lock()  # lookups run in worker threads

    def _get(self, path: str, params: dict) -> dict | None:
        """GET a LocationIQ endpoint, rate-limited to MIN_INTERVAL between
        calls. Returns None on LocationIQ's "no match" 404, raises on other
        errors (429 gets a clear message instead of a raw HTTPError)."""
        if requests is None:
            raise LookupFailed("the 'requests' package is required for location lookups")
        wait = self.MIN_INTERVAL - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        try:
            resp = requests.get(
                f"{self.server}{path}",
                params={"key": self.api_key, **params},
                headers={"User-Agent": f"holidaybot: {SOURCE_URL}"},
                timeout=10,
            )
            if resp.status_code == 429:
                raise LookupFailed("LocationIQ is rate-limiting us right now, try again in a bit")
            if resp.status_code == 404:  # LocationIQ's "no match" response: {"error": "..."}
                return None
            resp.raise_for_status()
            return resp.json()
        except (requests.RequestException, ValueError) as exc:
            # requests puts the full URL, API key included, in its errors:
            # never let that text out, not even to the log. "from None" too.
            status = getattr(getattr(exc, "response", None), "status_code", None)
            print(f"LocationIQ request failed: {type(exc).__name__}"
                  f"{f' (HTTP {status})' if status else ''}", file=sys.stderr)
            raise LookupFailed("location lookup failed, try again in a bit") from None
        finally:
            self._last_request = time.monotonic()

    def lookup(self, place: str) -> dict | None:
        if place in self.cache:
            return self.cache[place]
        data = self._get("/search.php", {"q": place, "format": "json", "accept-language": "en", "limit": 1})
        result = data[0] if data else None
        self.cache[place] = result
        return result

    def timezone_for(self, lat: str, lon: str) -> str | None:
        """IANA tz id for a coordinate, via LocationIQ's /timezone endpoint."""
        key = (lat, lon)
        if key in self.tz_cache:
            return self.tz_cache[key]
        data = self._get("/timezone", {"lat": lat, "lon": lon})
        tzid = data["timezone"]["name"] if data else None
        self.tz_cache[key] = tzid
        return tzid

    def tz_for(self, place: str) -> tuple[ZoneInfo, str] | None:
        with self._lock:
            return self._tz_for(place)

    def _tz_for(self, place: str) -> tuple[ZoneInfo, str] | None:
        result = self.lookup(place)
        if not result:
            return None
        tzid = self.timezone_for(result["lat"], result["lon"])
        if not tzid:
            return None
        return ZoneInfo(tzid), short_address(result["display_name"])


# ---------------------------------------------------------------------------
# Minimal asyncio IRC client (single server/network — the original supported
# a YAML list of networks; if you need more than one, run another process).
# ---------------------------------------------------------------------------

def parse_line(line: str) -> tuple[str, str, list[str]]:
    """Split a raw IRC line into (source, command, params)."""
    if line.startswith("@"):  # message tags
        line = line.partition(" ")[2].lstrip()
    source = ""
    if line.startswith(":"):
        source, _, line = line[1:].partition(" ")
    head, sep, trailing = line.lstrip().partition(" :")
    words = head.split()
    if not words:
        return source, "", []
    return source, words[0].upper(), words[1:] + ([trailing] if sep else [])


def split_message(text: str, limit: int) -> list[str]:
    """Split text into parts of at most `limit` UTF-8 bytes, preferably
    between countries, else between cities, else between words."""
    parts = []
    while len(text.encode()) > limit:
        fit = text.encode()[:limit].decode("utf-8", "ignore")
        depth, country, city = 0, -1, -1
        for i, c in enumerate(fit):
            depth += (c == "(") - (c == ")")
            if fit.startswith(", ", i):
                if depth <= 0:
                    country = i + 2
                city = i + 2
        cut = next((c for c in (country, city, fit.rfind(" ") + 1) if c > 0), len(fit))
        parts.append(text[:cut].rstrip())
        text = text[cut:]
    return parts + [text]


class IRC:
    IDLE_TIMEOUT = 120  # seconds of silence before we check the server is alive
    REPLY_TIMEOUT = 60  # seconds it then has to answer
    MAX_PENDING = 10  # commands handled at once; more are ignored

    def __init__(self, host, port, nick, channels, ssl_on=True, password=None,
                 sasl_user=None, sasl_pass=None, bind=None, alt_nick=None):
        self.host, self.port, self.nick = host, port, nick
        self.alt_nick = alt_nick  # tried once if `nick` is taken, before nick_, nick__, nick___
        self.channels = channels
        self.ssl_on = ssl_on
        self.password = password
        self.sasl_user, self.sasl_pass = sasl_user, sasl_pass
        self.bind = bind  # local IPv4/IPv6 address to bind the outgoing connection to
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self._last_send = 0.0
        self._nick_choices: list[str] = []
        self._nick_index = 0
        self.joined = asyncio.Event()  # set once we've sent JOIN for all channels
        self._pong = asyncio.Event()
        self._send_lock = asyncio.Lock()
        self._handlers: set[asyncio.Task] = set()

    async def connect(self):
        ctx = ssl.create_default_context() if self.ssl_on else None
        local_addr = (self.bind, 0) if self.bind else None
        self.reader, self.writer = await asyncio.open_connection(
            self.host, self.port, ssl=ctx, local_addr=local_addr)
        if self.sasl_pass:
            self._raw("CAP REQ :sasl")
        if self.password:
            self._raw(f"PASS {self.password}")
        self._nick_choices = [self.nick] + ([self.alt_nick] if self.alt_nick else []) + \
            [self.nick + "_" * n for n in (1, 2, 3)]
        self._nick_index = 0
        self._raw(f"NICK {self._nick_choices[0]}")
        self._raw(f"USER {self._nick_choices[0]} 0 * :{self._nick_choices[0]}")

    def _raw(self, line: str):
        self.writer.write((line + "\r\n").encode("utf-8", "replace"))

    async def _send(self, line: str):
        # basic flood protection: at most ~1 line per 0.5s
        async with self._send_lock:
            wait = 0.5 - (time.monotonic() - self._last_send)
            if wait > 0:
                await asyncio.sleep(wait)
            self._raw(line)
            await self.writer.drain()
            self._last_send = time.monotonic()

    async def privmsg(self, target: str, text: str):
        # 512 bytes per line, minus CRLF and the ":nick!user@host" the server
        # puts in front (host up to 63, user up to 12).
        nick = max(map(len, self._nick_choices or [self.nick]))
        limit = 510 - len(f":{'n' * nick}!{'u' * 12}@{'h' * 63} PRIVMSG {target} :".encode())
        for line in text.split("\n"):
            for part in split_message(line, limit):
                await self._send(f"PRIVMSG {target} :{part}")

    async def confirm(self):
        """Wait until the server has processed everything sent so far, so a
        message written to a dead connection isn't taken for delivered."""
        self._pong.clear()
        await self._send("PING :holidaybot")
        try:
            await asyncio.wait_for(self._pong.wait(), self.REPLY_TIMEOUT)
        except asyncio.TimeoutError:
            raise ConnectionError("server stopped answering") from None

    async def _readline(self) -> str:
        try:
            line = await asyncio.wait_for(self.reader.readline(), self.IDLE_TIMEOUT)
        except asyncio.TimeoutError:
            self._raw("PING :holidaybot")
            try:
                line = await asyncio.wait_for(self.reader.readline(), self.REPLY_TIMEOUT)
            except asyncio.TimeoutError:
                raise ConnectionError("ping timeout") from None
        if not line:
            raise ConnectionError("disconnected")
        return line.decode("utf-8", "replace").rstrip("\r\n")

    async def close(self):
        """Drop the connection and any command still being answered."""
        self.joined.clear()
        for t in list(self._handlers):
            t.cancel()
        writer, self.reader, self.writer = self.writer, None, None
        if writer:
            writer.close()

    def _handle(self, coro):
        """Answer a command without holding up the read loop (and so PINGs)."""
        if len(self._handlers) >= self.MAX_PENDING:
            coro.close()
            return
        task = asyncio.create_task(coro)
        self._handlers.add(task)
        task.add_done_callback(self._handlers.discard)

    async def run(self, on_message):
        await asyncio.wait_for(self.connect(), 60)
        registered = False
        while True:
            source, command, params = parse_line(await self._readline())
            if command == "PING":
                self._raw(f"PONG :{params[-1] if params else ''}")
            elif command == "PONG":
                self._pong.set()
            elif command == "CAP" and self.sasl_pass and len(params) >= 3 and "sasl" in params[-1].split():
                if params[1].upper() == "ACK":
                    self._raw("AUTHENTICATE PLAIN")
                elif params[1].upper() == "NAK":
                    print(f"{self.host} doesn't offer SASL, connecting without it", file=sys.stderr)
                    self._raw("CAP END")
            elif command == "AUTHENTICATE" and self.sasl_pass:
                user = self.sasl_user or self.nick
                token = base64.b64encode(f"{user}\0{user}\0{self.sasl_pass}".encode()).decode()
                for i in range(0, len(token), 400):
                    self._raw("AUTHENTICATE " + token[i:i + 400])
                if len(token) % 400 == 0:
                    self._raw("AUTHENTICATE +")
            elif command in ("902", "903", "904", "905", "906") and not registered:
                if command != "903":
                    print(f"SASL login failed on {self.host} ({command}): {params[-1] if params else ''}", file=sys.stderr)
                self._raw("CAP END")
            elif command == "433" and not registered:  # ERR_NICKNAMEINUSE: try alt_nick, then nick_, nick__, nick___
                self._nick_index += 1
                if self._nick_index < len(self._nick_choices):
                    self._raw(f"NICK {self._nick_choices[self._nick_index]}")
                else:
                    print(f"all nicks taken on {self.host}, giving up on registering", file=sys.stderr)
            elif command == "001":  # RPL_WELCOME: registration complete, safe to join/send
                registered = True
                for ch in self.channels:
                    self._raw(f"JOIN {ch}")
                self.joined.set()
            elif command == "PRIVMSG" and "!" in source and len(params) == 2:
                sender = source.split("!")[0]
                target, text = params
                self._handle(on_message(sender, target if target.startswith("#") else sender, text))


# ---------------------------------------------------------------------------
# Remembers what was already announced, so a restart or reconnect doesn't
# repeat it.
# ---------------------------------------------------------------------------

class AnnounceState:
    """Per-channel position of the last countdown/closing message sent, kept in
    memory and in a small JSON file (one per bot + IRC host).

    A position is [year, step], which only ever grows: step is the zone's
    negated UTC offset for a countdown (-14 ... 12), that plus GREETED once
    the holiday was announced there, or DONE for "That's it".
    """
    GREETED = 0.1  # less than the 0.25 h between the closest zones
    DONE = 99

    def __init__(self, path: Path):
        self.path = path
        self.sent: dict[str, list] = self._read()

    def _read(self) -> dict[str, list]:
        try:
            data = json.loads(self.path.read_text())
            return {ch: [int(year), float(step)] for ch, (year, step) in data.items()}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            print(f"ignoring unreadable state file {self.path}: {exc}", file=sys.stderr)
            return {}

    def already_sent(self, channel: str, pos: list) -> bool:
        return self.sent.get(channel.lower(), [0, 0]) >= pos

    def started(self, channel: str, year: int) -> bool:
        """Whether this channel has had any announcement for that year."""
        return self.sent.get(channel.lower(), [0, 0])[0] == year

    def mark_sent(self, channel: str, pos: list) -> None:
        self.sent[channel.lower()] = pos
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Only touch this channel: another --config entry on the same host
            # may have saved its own channels since we started.
            merged = {**self._read(), channel.lower(): pos}
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(merged, indent=2) + "\n")
            tmp.replace(self.path)
        except OSError as exc:  # keep announcing; only restarts lose the memory
            print(f"can't save state file {self.path}: {exc}", file=sys.stderr)


# ---------------------------------------------------------------------------
# Bot logic
# ---------------------------------------------------------------------------

HELP_MSG = "Commands: '{p}{cmd} <location>', '{p}time <location>', '{p}next', '{p}previous', '{p}remaining', '{p}help', '{p}source'"


@dataclass
class Bot:
    irc: IRC
    prefix: str
    abbrs: dict[str, int]
    geocoder: Geocoder | geonames.GeoNames
    holiday: str  # e.g. "Merry Christmas", "Happy New Year"
    cmd: str  # e.g. "xmas", "newyear" -- the "!<cmd> <location>" command name
    month: int
    day: int
    state: AnnounceState
    colors: bool = False
    primary_color: str = IRC_GREEN  # the holiday label / greeting
    secondary_color: str = IRC_GREEN  # the countdown duration / accents
    target: datetime = None
    zones: list[TZEntry] = None
    index: int = 0

    def __post_init__(self):
        if self.target is None:
            self.target = next_target(datetime.now(timezone.utc), self.month, self.day)
        if self.zones is None:
            self.zones = load_zones(self.target.year, self.month, self.day)

    def zone_offset_seconds(self, z: TZEntry) -> int:
        return int(z.offset * 3600)

    def col_a(self, s: str) -> str:
        return col(s, self.colors, self.primary_color)

    def col_b(self, s: str) -> str:
        return col(s, self.colors, self.secondary_color)

    # How late a greeting missed while offline is still sent.
    CATCH_UP = timedelta(hours=1)

    async def announce_loop(self):
        await self.irc.joined.wait()
        while True:
            for i, z in enumerate(self.zones):
                self.index = i
                dur = timedelta(seconds=self.zone_offset_seconds(z))
                now = datetime.now(timezone.utc)
                greeting = f"{self.col_a(self.holiday)} in {z.label(self.colors)}"
                greeted = [self.target.year, -z.offset + AnnounceState.GREETED]
                if now + dur >= self.target:  # already there (e.g. bot restarted mid-way)
                    if now + dur - self.target < self.CATCH_UP:
                        await self.broadcast_once(greeted, greeting, late=True)
                    continue
                wait = (self.target - dur - now).total_seconds()
                hdur = self.col_b(human_duration(timedelta(seconds=wait)))
                label = self.col_a("First " + self.holiday) if i == 0 else (
                    self.col_a("Final " + self.holiday) if i == len(self.zones) - 1 else self.col_a("Next " + self.holiday))
                await self.broadcast_once([self.target.year, -z.offset],
                                          f"{label} in {hdur} in {z.label(self.colors)}")
                await asyncio.sleep(max(wait, 0))
                await self.broadcast_once(greeted, greeting)
            thats_it = self.col_a("That's it")
            year = self.col_b(str(self.target.year))
            aoe = self.col_b("Anywhere on Earth")
            await self.broadcast_once([self.target.year, AnnounceState.DONE],
                                      f"{thats_it}, {self.col_a(self.holiday)} {year} is here {aoe}")
            self.target = self.target.replace(year=self.target.year + 1)
            self.zones = load_zones(self.target.year, self.month, self.day)

    async def broadcast_once(self, pos: list, text: str, late: bool = False):
        """Send to every channel that didn't already get this message before a
        restart or reconnect. With late=True, only to channels we were already
        announcing in, so a first start doesn't open with old greetings."""
        for ch in self.irc.channels:
            if self.state.already_sent(ch, pos) or (late and not self.state.started(ch, pos[0])):
                continue
            await self.irc.privmsg(ch, text)
            await self.irc.confirm()
            self.state.mark_sent(ch, pos)

    async def on_message(self, sender: str, reply_to: str, text: str):
        content = normalize(text)
        p = self.prefix
        try:
            if content in (f"{p}help", f"{p}{self.cmd}"):
                await self.irc.privmsg(reply_to, HELP_MSG.format(p=p, cmd=self.cmd))
            elif content == f"{p}source":
                await self.irc.privmsg(reply_to, f"Source code: {SOURCE_URL}")
            elif content == f"{p}remaining":
                now = datetime.now(timezone.utc)
                # The target moves to next year once UTC-12 is done, but the
                # last places are still in the holiday until the UTC day ends.
                last = self.target.replace(year=self.target.year - 1)
                remaining = 0 if now < last + timedelta(days=1) else sum(
                    now + timedelta(seconds=self.zone_offset_seconds(z)) < self.target for z in self.zones)
                pct = (len(self.zones) - remaining) / len(self.zones) * 100
                s = "s" if remaining != 1 else ""
                await self.irc.privmsg(reply_to, f"{remaining} timezone{s} remaining. {pct:.2f}% are in the {self.col_a(self.holiday)} day")
            elif content.startswith(f"{p}next"):
                z = self.zones[self.index]
                now = datetime.now(timezone.utc)
                dur = timedelta(seconds=self.zone_offset_seconds(z))
                if now + dur >= self.target:
                    await self.irc.privmsg(reply_to, f"No more next, {self.col_a(self.holiday)} is here AoE")
                else:
                    hdur = self.col_b(human_duration(self.target - dur - now))
                    await self.irc.privmsg(reply_to, f"{self.col_a('Next ' + self.holiday)} in {hdur} in {z.label(self.colors)}")
            elif content.startswith(f"{p}prev") or content.startswith(f"{p}last"):
                prev_idx = self.index - 1 if self.index > 0 else len(self.zones) - 1
                z = self.zones[prev_idx]
                now = datetime.now(timezone.utc)
                dur = timedelta(seconds=self.zone_offset_seconds(z))
                target = self.target.replace(year=self.target.year - 1) if z.offset == -12 else self.target
                hdur = self.col_b(human_duration(now + dur - target))
                await self.irc.privmsg(reply_to, f"{self.col_a('Previous ' + self.holiday)} was {hdur} ago in {z.label(self.colors)}")
            elif content == f"{p}time":
                await self.irc.privmsg(reply_to, "Time is " + datetime.now(timezone.utc).strftime("%a %b %d %H:%M:%S +0000 UTC %Y"))
            elif content.startswith(f"{p}time "):
                await self.cmd_time(reply_to, content[len(p) + 5:])
            elif content.startswith(f"{p}{self.cmd} "):
                await self.cmd_holiday(reply_to, content[len(p) + len(self.cmd) + 1:])
        except LookupFailed as exc:
            await self.irc.privmsg(reply_to, str(exc))
        except (ConnectionError, OSError):
            pass  # the read loop notices too and reconnects
        except Exception as exc:  # noqa: BLE001 - keep the bot alive; details go to the log only
            print(f"error handling a command: {type(exc).__name__}: {exc}", file=sys.stderr)
            await self.irc.privmsg(reply_to, "sorry, something went wrong")

    async def cmd_time(self, reply_to: str, arg: str):
        try:
            offset = resolve_offset(arg, self.abbrs)
            tz = timezone(timedelta(seconds=offset))
            now = datetime.now(tz)
            await self.irc.privmsg(reply_to, f"Time in {arg.upper()} is {now.strftime('%a %b %d %H:%M:%S %z')}")
            return
        except TZParseError:
            pass
        result = await asyncio.to_thread(self.geocoder.tz_for, arg)
        if not result:
            await self.irc.privmsg(reply_to, "couldn't find that place")
            return
        tz, address = result
        now = datetime.now(tz)
        await self.irc.privmsg(reply_to, f"Time in {address} is {now.strftime('%a %b %d %H:%M:%S %z %Z')}")

    async def cmd_holiday(self, reply_to: str, arg: str):
        try:
            tz = timezone(timedelta(seconds=resolve_offset(arg, self.abbrs)))
            place = arg.upper()
        except TZParseError:
            result = await asyncio.to_thread(self.geocoder.tz_for, arg)
            if not result:
                await self.irc.privmsg(reply_to, "couldn't find that place")
                return
            tz, place = result
        await self.irc.privmsg(reply_to, self._holiday_msg(place, self._eta(tz)))

    def _eta(self, tz) -> timedelta:
        """Time until the holiday's local midnight there; negative while it is
        the holiday there. Uses the offset in force on the holiday itself."""
        now = datetime.now(timezone.utc)
        local = now.astimezone(tz)
        year = local.year
        if (local.month, local.day) > (self.month, self.day):
            year += 1
        return datetime(year, self.month, self.day, tzinfo=tz).astimezone(timezone.utc) - now

    def _holiday_msg(self, place: str, eta: timedelta) -> str:
        holiday = self.col_a(self.holiday)
        hdur = self.col_b(human_duration(eta))
        if eta.total_seconds() > 0:
            return f"{holiday} in {place} will happen in {hdur}"
        return f"{holiday} in {place} happened {hdur} ago"


@dataclass
class HolidaySpec:
    """What makes pyxmasbot.py and pynewyearbot.py different: everything else
    (IRC, geocoding, scheduling) is shared."""
    name: str  # e.g. "Merry Christmas"
    cmd: str  # e.g. "xmas" -> "!xmas <location>"
    month: int
    day: int
    prog: str  # argv[0] name, for --help
    primary_color: str = IRC_GREEN
    secondary_color: str = IRC_GREEN


async def run(args, spec: HolidaySpec):
    abbrs = build_abbr_table()
    if args.geocoder == "geonames":
        geocoder = geonames.GeoNames()
    else:
        geocoder = Geocoder(args.api_key, args.geocoder_url)
    irc = IRC(args.host, args.port, args.nick, args.channels, ssl_on=not args.no_ssl,
              password=args.password, sasl_user=args.sasl_nick, sasl_pass=args.sasl_pass,
              bind=args.bind, alt_nick=args.alt_nick)
    state = AnnounceState(STATE_DIR / f"{spec.cmd}-{args.host.lower().replace('/', '_')}.json")
    bot = Bot(irc=irc, state=state, prefix=args.prefix, abbrs=abbrs, geocoder=geocoder,
              holiday=spec.name, cmd=spec.cmd, month=spec.month, day=spec.day, colors=args.colors,
              primary_color=spec.primary_color, secondary_color=spec.secondary_color)

    while True:
        tasks = [asyncio.create_task(irc.run(bot.on_message)), asyncio.create_task(bot.announce_loop())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            for t in done:
                t.result()
        except Exception as exc:  # noqa: BLE001 - one network's trouble mustn't stop the others
            reason = str(exc) or type(exc).__name__
            print(f"{args.host}: {reason}; reconnecting in 30s", file=sys.stderr)
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await irc.close()
        await asyncio.sleep(30)


API_KEY_ENV_VAR = "LOCATIONIQ_API_KEY"


def load_dotenv(path: str = ".env") -> None:
    """Load KEY=VALUE lines from a .env file into os.environ (without
    overriding variables already set in the real environment). No new
    dependency for this -- same spirit as strip_json_comments()."""
    p = Path(path)
    if not p.is_file():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


def default_port(no_ssl: bool) -> int:
    return 6667 if no_ssl else 6697


def network_defaults() -> dict:
    """Re-read $LOCATIONIQ_API_KEY each call, so a .env file loaded after
    import (see load_dotenv) is picked up. "port" is deliberately absent:
    its default depends on no_ssl, resolved after merging (see
    network_args() and parse_args())."""
    return {
        "api_key": os.environ.get(API_KEY_ENV_VAR),
        "geocoder": "locationiq",
        "geocoder_url": "https://us1.locationiq.com/v1",
        "prefix": "!",
        "password": None,
        "sasl_nick": None,
        "sasl_pass": None,
        "no_ssl": False,
        "colors": True,
        "bind": None,
        "alt_nick": None,
    }


# Always required per network/CLI invocation. api_key is checked separately
# since it can also come from $LOCATIONIQ_API_KEY (see network_defaults()).
GEOCODERS = ("locationiq", "geonames")
NETWORK_REQUIRED = ("host", "nick", "channels")


def _check_required(values: dict) -> list[str]:
    missing = [f for f in NETWORK_REQUIRED if not values.get(f)]
    if values.get("geocoder") != "geonames" and not values.get("api_key"):
        missing.append("api_key")
    return missing


def network_args(config: dict, shared: dict | None = None) -> argparse.Namespace:
    """Build a per-network args namespace from a --config entry, applying
    (lowest to highest priority) the same defaults as the CLI flags, then
    the file's top-level shared settings (e.g. api_key), then the entry's
    own fields."""
    merged = {**network_defaults(), **(shared or {}), **config}
    merged.setdefault("port", default_port(merged.get("no_ssl", False)))
    missing = _check_required(merged)
    if missing:
        raise ValueError(f"network config missing required field(s): {', '.join(missing)}")
    if merged["geocoder"] not in GEOCODERS:
        raise ValueError(f"geocoder must be one of: {', '.join(GEOCODERS)}")
    return argparse.Namespace(**merged)


def load_config(path: str) -> tuple[dict, list[dict]]:
    """Load a --config file: either the plain `[{...}, {...}]` list of
    networks, or `{"api_key": "...", ..., "networks": [...]}` where any
    top-level field besides "networks" is shared by every entry unless that
    entry overrides it."""
    data = load_jsonc(path)
    if isinstance(data, list):
        return {}, data
    networks = data.pop("networks", [])
    return data, networks


def parse_args(spec: HolidaySpec):
    defaults = network_defaults()
    p = argparse.ArgumentParser(prog=spec.prog, description=f"{spec.name} IRC bot")
    p.add_argument("--config", help="JSON file with a list of network configs, to run several networks at once")
    p.add_argument("--host")
    p.add_argument("--port", type=int, default=None,
                    help="default: 6697, or 6667 if --no-ssl")
    p.add_argument("--nick")
    p.add_argument("--channels", nargs="+", help="e.g. --channels '#test' '#test2'")
    p.add_argument("--api-key", default=defaults["api_key"],
                    help=f"LocationIQ API key (default: ${API_KEY_ENV_VAR})")
    p.add_argument("--geocoder", choices=GEOCODERS, default=defaults["geocoder"],
                    help="where to look places up: LocationIQ (needs an API key) or a local GeoNames list")
    p.add_argument("--geocoder-url", default=defaults["geocoder_url"])
    p.add_argument("--prefix", default=defaults["prefix"])
    p.add_argument("--password", default=None)
    p.add_argument("--sasl-nick", default=None)
    p.add_argument("--sasl-pass", default=None)
    p.add_argument("--no-ssl", action="store_true")
    p.add_argument("--colors", action=argparse.BooleanOptionalAction, default=defaults["colors"],
                    help="use IRC bold/color formatting in messages (default: on)")
    p.add_argument("--bind", default=None, help="local IPv4/IPv6 address to bind the outgoing connection to")
    p.add_argument("--alt-nick", default=None, help="nick to try if --nick is taken, before nick_/nick__/nick___")
    args = p.parse_args()
    if args.config:
        network_flags = ["--host", "--port", "--nick", "--channels", "--api-key", "--geocoder", "--geocoder-url",
                          "--prefix", "--password", "--sasl-nick", "--sasl-pass", "--no-ssl",
                          "--colors", "--no-colors", "--bind", "--alt-nick"]
        used = [f for f in network_flags if f in sys.argv]
        if used:
            p.error(f"--config can't be combined with {', '.join(used)}; put per-network settings in the config file instead")
    else:
        if args.port is None:
            args.port = default_port(args.no_ssl)
        missing = _check_required(vars(args))
        if missing:
            p.error(f"the following arguments are required: {', '.join('--' + f.replace('_', '-') for f in missing)}"
                     f" (or set ${API_KEY_ENV_VAR} for api-key)")
    return args


async def main(spec: HolidaySpec):
    load_dotenv()
    args = parse_args(spec)
    if args.config:
        shared, networks = load_config(args.config)
        all_args = [network_args(n, shared) for n in networks]
    else:
        all_args = [args]
    update_tzdata()
    if any(a.geocoder == "geonames" for a in all_args):
        # In the background: building the place list mustn't delay announcements.
        threading.Thread(target=geonames.update, daemon=True).start()
    await asyncio.gather(*(run(a, spec) for a in all_args))
