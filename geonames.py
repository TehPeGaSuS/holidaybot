#!/usr/bin/env python3
"""Offline place -> timezone lookups, from GeoNames' free list of every place
with more than 500 inhabitants (https://www.geonames.org/, CC BY 4.0).

The list is downloaded once and turned into a small SQLite file in state/;
after that, lookups need no network and no API key.

Try it on its own:  python3 geonames.py lisbon "paris, texas" "porto portugal"
"""
from __future__ import annotations

import io
import json
import os
import sqlite3
import sys
import tempfile
import time
import unicodedata
import urllib.request
import zipfile
from contextlib import closing
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

BASE_URL = "https://download.geonames.org/export/dump/"
HERE = Path(__file__).resolve().parent
DB_PATH = HERE / "state" / "geonames.sqlite"
MAX_AGE = 30 * 86400  # seconds before a restart fetches the list again

# Names people use that differ from GeoNames' country list.
COUNTRY_ALIASES = {
    "US": ["usa", "united states of america", "america"],
    "GB": ["uk", "great britain", "britain"],
    "AE": ["uae"], "CF": ["car"], "CD": ["drc", "dr congo", "congo kinshasa"], "CG": ["congo", "congo brazzaville"],
    "CI": ["cote d'ivoire"], "CV": ["cape verde"], "CZ": ["czech republic"], "MK": ["macedonia"],
    "MM": ["burma"], "NL": ["holland", "netherlands"], "PS": ["palestine"], "SZ": ["swaziland"],
    "TL": ["east timor"], "TR": ["turkey", "turkiye"], "VA": ["vatican city"],
}

SCHEMA = """
CREATE TABLE country (code TEXT PRIMARY KEY, name TEXT);
CREATE TABLE country_name (key TEXT PRIMARY KEY, code TEXT) WITHOUT ROWID;
CREATE TABLE region (country TEXT, code TEXT, name TEXT, key TEXT, PRIMARY KEY (country, code)) WITHOUT ROWID;
CREATE INDEX region_key ON region (key);
CREATE TABLE place (id INTEGER PRIMARY KEY, name TEXT, country TEXT, region TEXT,
                    tz TEXT, population INTEGER, capital INTEGER);
CREATE TABLE place_name (key TEXT, place INTEGER, main INTEGER, PRIMARY KEY (key, place)) WITHOUT ROWID;
"""


class LookupFailed(Exception):
    """A place lookup failed; the message is safe to show in a channel."""


def key(text: str) -> str:
    """'São Paulo' -> 'sao paulo', "St. John's" -> 'st johns'."""
    text = unicodedata.normalize("NFKD", text.casefold())
    text = "".join(c for c in text if not unicodedata.combining(c) and c not in "'’`")
    return " ".join("".join(c if c.isalnum() else " " for c in text).split())


def _fetch(name: str) -> bytes:
    with urllib.request.urlopen(BASE_URL + name, timeout=30) as resp:
        return resp.read()


def build(path: Path = DB_PATH) -> None:
    """Download the list and (re)create the database."""
    countries = _fetch("countryInfo.txt").decode("utf-8")
    regions = _fetch("admin1CodesASCII.txt").decode("utf-8")
    with zipfile.ZipFile(io.BytesIO(_fetch("cities500.zip"))) as z:
        places = z.read("cities500.txt").decode("utf-8")

    path.parent.mkdir(parents=True, exist_ok=True)
    # Build aside and rename, so a half-written database is never used.
    fd, tmp = tempfile.mkstemp(prefix="tmp-geonames-", dir=path.parent)
    os.close(fd)
    try:
        with closing(sqlite3.connect(tmp)) as db:
            db.executescript(SCHEMA)
            for line in countries.splitlines():
                if line.startswith("#") or not line.strip():
                    continue
                f = line.split("\t")
                db.execute("INSERT INTO country VALUES (?, ?)", (f[0], f[4]))
                for name in [f[4], *COUNTRY_ALIASES.get(f[0], [])]:
                    db.execute("INSERT OR IGNORE INTO country_name VALUES (?, ?)", (key(name), f[0]))
            for line in regions.splitlines():
                code, name, ascii_name = line.split("\t")[:3]
                cc, _, admin = code.partition(".")
                db.execute("INSERT OR IGNORE INTO region VALUES (?, ?, ?, ?)", (cc, admin, name, key(ascii_name)))
            count = 0
            for line in places.split("\n"):
                if not line:
                    continue
                f = line.split("\t")
                pid, name, ascii_name, alternates = int(f[0]), f[1], f[2], f[3]
                db.execute("INSERT INTO place VALUES (?, ?, ?, ?, ?, ?, ?)",
                           (pid, name, f[8], f[10], f[17], int(f[14] or 0), f[7] == "PPLC"))
                main = {key(name), key(ascii_name)} - {""}
                other = {key(a) for a in alternates.split(",")} - main - {""}
                db.executemany("INSERT INTO place_name VALUES (?, ?, ?)",
                               [(k, pid, 1) for k in main] + [(k, pid, 0) for k in other])
                count += 1
            if count < 100_000:
                raise ValueError(f"the place list looks incomplete ({count} places)")
            db.commit()
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def update(path: Path = DB_PATH, attempts: int = 3) -> None:
    """Make sure there is a recent database. On failure, keep the old one."""
    if path.is_file() and time.time() - path.stat().st_mtime < MAX_AGE:
        return
    for attempt in range(1, attempts + 1):
        try:
            build(path)
            print("place list: downloaded from GeoNames", file=sys.stderr)
            return
        except Exception as exc:  # noqa: BLE001 - the bot works without lookups
            print(f"place list download failed ({attempt}/{attempts}): {exc}", file=sys.stderr)
            if attempt < attempts:
                time.sleep(3)


class GeoNames:
    """Same tz_for() as holidaybot.Geocoder, from the local database."""

    def __init__(self, path: Path = DB_PATH):
        self.path = path

    def tz_for(self, query: str) -> tuple[ZoneInfo, str] | None:
        if not self.path.is_file():
            raise LookupFailed("the place list isn't loaded yet, try again in a bit")
        with closing(sqlite3.connect(f"{self.path.as_uri()}?mode=ro", uri=True)) as db:
            row = self._announced(query, exact=True) or self._find(db, query) or self._announced(query)
        if not row:
            return None
        name, region, country, tz = row[:4]
        address = ", ".join(dict.fromkeys(p for p in (name, region, country) if p))
        try:
            return ZoneInfo(tz), address
        except ZoneInfoNotFoundError:
            raise LookupFailed(f"unknown timezone {tz} for {address}") from None

    def _find(self, db, query: str):
        parts = [k for k in map(key, query.split(",")) if k]
        if not parts:
            return None
        if len(parts) > 1:  # "paris, texas"
            return self._city_or_region(db, parts[0], parts[1:])
        whole = parts[0]
        row = self._country(db, whole) or self._city_or_region(db, whole, [])
        if row:
            return row
        words = whole.split()  # "paris texas"
        for i in range(len(words) - 1, 0, -1):
            row = self._city_or_region(db, " ".join(words[:i]), [" ".join(words[i:])])
            if row:
                return row
        code = whole.upper()  # "pt", "tx"
        return self._biggest(db, "p.country = ?", [code]) or \
            self._biggest(db, "p.country = 'US' AND p.region = ?", [code])

    def _announced(self, query: str, exact: bool = False):
        """Look in the bot's own list. It has places too small for GeoNames,
        like Kiritimati or Baker Island. exact: only "city, country"."""
        wanted = key(query)
        for p in json.loads((HERE / "tz.json").read_text(encoding="utf-8")):
            city, country = p.get("city", ""), p["country"]
            names = [key(f"{city} {country}")] if city else []
            if not exact:
                names += [key(city), key(country)]
            if wanted and wanted in names:
                return city or country, None, country, p["tz"]
        return None

    SELECT = """SELECT p.name, r.name, c.name, p.tz, p.population FROM place p
                LEFT JOIN region r ON r.country = p.country AND r.code = p.region
                LEFT JOIN country c ON c.code = p.country """

    def _biggest(self, db, where: str, args: list):
        """The capital if there is one among the matches, else the biggest."""
        return db.execute(f"{self.SELECT} WHERE {where} ORDER BY p.capital DESC, p.population DESC LIMIT 1",
                          args).fetchone()

    def _country(self, db, name: str):
        found = db.execute("SELECT code FROM country_name WHERE key = ?", [name]).fetchone()
        return self._biggest(db, "p.country = ?", [found[0]]) if found else None

    # One qualifier after a name: a region (or its code, like "tx") or a country.
    WITHIN = """ AND (r.key = ? OR p.country = ? OR (p.region = ? AND p.region GLOB '[A-Z]*')
                 OR p.country = (SELECT code FROM country_name WHERE key = ?))"""

    def _within(self, within: list[str]) -> tuple[str, list[str]]:
        return self.WITHIN * len(within), [a for w in within for a in (w, w.upper(), w.upper(), w)]

    def _city_or_region(self, db, name: str, within: list[str]):
        city, region = self._city(db, name, within), self._region(db, name, within)
        # "texas" is the state, not the village in Mexico; "quebec" is the city.
        if region and (not city or region[-1] > 10 * city[-1]):
            return region
        return city

    def _region(self, db, name: str, within: list[str]):
        """A state or region: its biggest city."""
        where, args = self._within(within)
        return db.execute(f"{self.SELECT} WHERE r.key = ?{where} ORDER BY p.population DESC LIMIT 1",
                          [name, *args]).fetchone()

    def _city(self, db, name: str, within: list[str]):
        """Biggest city with that name, inside every region/country in
        `within`. A city's main name counts for more than its nicknames."""
        where, args = self._within(within)
        return db.execute(f"""{self.SELECT} JOIN place_name n ON n.place = p.id WHERE n.key = ?{where}
                              ORDER BY p.population * (CASE n.main WHEN 1 THEN 10 ELSE 1 END) DESC LIMIT 1""",
                          [name, *args]).fetchone()


def main(queries: list[str]) -> None:
    if not queries:
        sys.exit('usage: python3 geonames.py <place> [<place> ...]   e.g. lisbon "paris, texas"')
    update()
    geo = GeoNames()
    for q in queries:
        try:
            found = geo.tz_for(q)
        except LookupFailed as exc:
            sys.exit(str(exc))
        if found:
            tz, address = found
            print(f"{q}: {address} | {tz.key} | {datetime.now(tz):%a %b %d %H:%M %z}")
        else:
            print(f"{q}: not found")


if __name__ == "__main__":
    main(sys.argv[1:])
