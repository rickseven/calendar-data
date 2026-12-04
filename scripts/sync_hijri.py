#!/usr/bin/env python3
"""Sync official Indonesian Hijri month starts into the calendar data files.

Source: https://sihat.kemenag.go.id/kalender-hijriah. The page has no API; it
embeds the month-start table of the "Kalender Hijriah Indonesia" (Ditjen Bimas
Islam) in one of its JavaScript chunks, e.g. {"1448-7":"2026-12-10", ...}.

What this script does:
  1. Scrape that table (or read it from --source-file) and validate it.
  2. Merge it into hijri-month-starts.json, the master list. Months that drop
     out of the scraped window are kept; entries marked "locked" are never
     overwritten (use that for manual isbat corrections).
  3. For every holidays-{year}.json, write config.hijri:
       - monthStarts: the official month starts around that year
         (read by app versions that understand it).
       - offsetRules: day offsets against Umm al-Qura derived from the same
         data, for older app versions that only understand offsetRules.

Nothing is written when scraping or validation fails; the script exits
non-zero so the scheduled workflow fails loudly instead of publishing bad data.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from hijridate import Gregorian, Hijri

PAGE_URL = "https://sihat.kemenag.go.id/kalender-hijriah"
SOURCE_ID = "kemenag-sihat"
MASTER_FILE = "hijri-month-starts.json"
USER_AGENT = "Mozilla/5.0 (compatible; calendar-data-sync/1.0)"
FETCH_ATTEMPTS = 3
FETCH_BACKOFF_SECONDS = 10  # waits 10s, then 20s

CHUNK_RE = re.compile(r"/_next/static/chunks/[A-Za-z0-9_.-]+\.js")
TABLE_RE = re.compile(r'\{"\d{4}-\d{1,2}":"\d{4}-\d{2}-\d{2}"(?:,"\d{4}-\d{1,2}":"\d{4}-\d{2}-\d{2}")+\}')

# A month view shows up to 6 days of the previous month and 13 of the next,
# so each year file carries the month starts a little beyond its own year.
YEAR_MARGIN_BEFORE = dt.timedelta(days=62)
YEAR_MARGIN_AFTER = dt.timedelta(days=62)

# Offsets tried for older apps, in order of preference.
CANDIDATE_OFFSETS = (0, -1, 1, -2, 2)


class SyncError(Exception):
    pass


# --------------------------------------------------------------------------
# Hijri helpers
# --------------------------------------------------------------------------

Key = tuple[int, int]  # (hijri year, hijri month)


def next_key(key: Key) -> Key:
    year, month = key
    return (year + 1, 1) if month == 12 else (year, month + 1)


def uaq(date: dt.date) -> tuple[int, int, int]:
    h = Gregorian(date.year, date.month, date.day).to_hijri()
    return (h.year, h.month, h.day)


def uaq_month_start(key: Key) -> dt.date:
    return Hijri(key[0], key[1], 1).to_gregorian()


def parse_date(value: str) -> dt.date:
    return dt.date.fromisoformat(value)


def parse_table(raw: dict[str, str]) -> dict[Key, dt.date]:
    table: dict[Key, dt.date] = {}
    for key, value in raw.items():
        year, month = (int(p) for p in key.split("-"))
        if not 1 <= month <= 12:
            raise SyncError(f"invalid Hijri month in key {key!r}")
        table[(year, month)] = parse_date(value)
    return table


def validate_table(table: dict[Key, dt.date], *, min_entries: int) -> None:
    if len(table) < min_entries:
        raise SyncError(f"only {len(table)} month starts found, expected at least {min_entries}")

    keys = sorted(table)
    for prev, cur in zip(keys, keys[1:]):
        if next_key(prev) != cur:
            continue  # a gap is allowed (master list may have holes); no length check
        length = (table[cur] - table[prev]).days
        if length not in (29, 30):
            raise SyncError(f"{prev[0]}-{prev[1]} would last {length} days (starts {table[prev]}, next {table[cur]})")

    for key in keys:
        try:
            expected = uaq_month_start(key)
        except Exception as exc:  # outside the Umm al-Qura table
            raise SyncError(f"{key[0]}-{key[1]} is outside the supported range: {exc}") from exc
        drift = (table[key] - expected).days
        if abs(drift) > 2:
            raise SyncError(f"{key[0]}-{key[1]} starts {table[key]}, {drift} days from Umm al-Qura ({expected})")


class KemenagCalendar:
    """Resolves Gregorian dates against a table of official month starts.

    A month ends the day before the next known start. For the last known month
    the official end is not published yet, so it ends where Umm al-Qura starts
    the following month, kept to 29 or 30 days. Dates outside the table return
    None. The app implements the same rule.
    """

    def __init__(self, table: dict[Key, dt.date]):
        self._months = []
        keys = sorted(table)
        for i, key in enumerate(keys):
            start = table[key]
            following = next_key(key)
            if i + 1 < len(keys) and keys[i + 1] == following:
                end = table[following] - dt.timedelta(days=1)
            else:
                length = (uaq_month_start(following) - start).days
                end = start + dt.timedelta(days=min(max(length, 29), 30) - 1)
            self._months.append((key, start, end))

    def resolve(self, date: dt.date) -> tuple[int, int, int] | None:
        for (year, month), start, end in self._months:
            if start <= date <= end:
                return (year, month, (date - start).days + 1)
        return None


# --------------------------------------------------------------------------
# Scraping
# --------------------------------------------------------------------------


def fetch(url: str, *, attempts: int = FETCH_ATTEMPTS, sleep=time.sleep) -> str:
    """GETs url, retrying connection resets, timeouts and 5xx responses.

    The site sometimes drops connections; a 4xx is not retried because it
    will not go away by itself.
    """
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(1, attempts + 1):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code < 500 or attempt == attempts:
                raise
            error: Exception = exc
        except OSError as exc:  # URLError, connection reset, timeout
            if attempt == attempts:
                raise
            error = exc
        delay = FETCH_BACKOFF_SECONDS * attempt
        print(f"warning: {url}: {error}; retrying in {delay}s ({attempt}/{attempts})", file=sys.stderr)
        sleep(delay)
    raise AssertionError("unreachable")


def scrape() -> dict[str, str]:
    page = fetch(PAGE_URL)
    candidates = [page]
    for chunk in sorted(set(CHUNK_RE.findall(page))):
        candidates.append(fetch("https://sihat.kemenag.go.id" + chunk))

    tables = []
    for text in candidates:
        for match in TABLE_RE.findall(text):
            tables.append(json.loads(match))
    if not tables:
        raise SyncError(f"month-start table not found on {PAGE_URL}; the page layout may have changed")
    # If the site ever ships more than one table, the largest is the calendar.
    return max(tables, key=len)


# --------------------------------------------------------------------------
# Master list
# --------------------------------------------------------------------------


def load_master(path: Path) -> dict[Key, dict]:
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return {(e["year"], e["month"]): e for e in data["monthStarts"]}


def merge(master: dict[Key, dict], scraped: dict[Key, dt.date]) -> tuple[dict[Key, dict], list[str]]:
    merged = dict(master)
    changes = []
    for key, start in sorted(scraped.items()):
        old = merged.get(key)
        if old and old.get("locked"):
            if old["start"] != start.isoformat():
                changes.append(f"kept locked {key[0]}-{key[1]} = {old['start']} (source says {start})")
            continue
        if old is None:
            changes.append(f"added {key[0]}-{key[1]} = {start}")
        elif old["start"] != start.isoformat():
            changes.append(f"changed {key[0]}-{key[1]}: {old['start']} -> {start}")
        merged[key] = {"year": key[0], "month": key[1], "start": start.isoformat()}
    return merged, changes


def dump_json(data: dict) -> str:
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def master_document(master: dict[Key, dict]) -> dict:
    return {
        "source": PAGE_URL,
        "description": "Awal bulan Hijriah resmi Indonesia (Kalender Hijriah Indonesia, Ditjen Bimas Islam Kemenag).",
        "monthStarts": [master[k] for k in sorted(master)],
    }


# --------------------------------------------------------------------------
# Per-year config
# --------------------------------------------------------------------------


def month_starts_for_year(table: dict[Key, dt.date], year: int) -> list[dict]:
    lower = dt.date(year, 1, 1) - YEAR_MARGIN_BEFORE
    upper = dt.date(year, 12, 31) + YEAR_MARGIN_AFTER
    return [
        {"year": k[0], "month": k[1], "start": table[k].isoformat()}
        for k in sorted(table)
        if lower <= table[k] <= upper
    ]


def best_offset(date: dt.date, official: tuple[int, int, int]) -> tuple[int, bool]:
    """Offset that makes Umm al-Qura(date + offset) show the official date.

    Returns (offset, exact). When no offset is exact (e.g. the official month
    has a 30th day that Umm al-Qura lacks), picks the offset that stays in the
    official month with the nearest day.
    """
    for offset in CANDIDATE_OFFSETS:
        if uaq(date + dt.timedelta(days=offset)) == official:
            return offset, True
    best = (0, False)
    best_gap = None
    for offset in CANDIDATE_OFFSETS:
        y, m, d = uaq(date + dt.timedelta(days=offset))
        if (y, m) != official[:2]:
            continue
        gap = abs(d - official[2])
        if best_gap is None or gap < best_gap:
            best, best_gap = (offset, False), gap
    return best


def offset_rules_for_year(calendar: KemenagCalendar, year: int) -> tuple[list[dict], list[dt.date]]:
    rules: list[dict] = []
    inexact: list[dt.date] = []
    date = dt.date(year, 1, 1)
    current = None  # [start, end, offset]
    while date.year == year:
        official = calendar.resolve(date)
        offset = 0
        if official is not None:
            offset, exact = best_offset(date, official)
            if not exact:
                inexact.append(date)
        if offset != 0 and current and current[2] == offset and current[1] == date - dt.timedelta(days=1):
            current[1] = date
        elif offset != 0:
            current = [date, date, offset]
            rules.append(current)  # type: ignore[arg-type]
        date += dt.timedelta(days=1)
    return (
        [
            {"startDate": s.isoformat(), "endDate": e.isoformat(), "offsetDays": o, "source": SOURCE_ID}
            for s, e, o in rules
        ],
        inexact,
    )


def update_year_file(path: Path, table: dict[Key, dt.date], calendar: KemenagCalendar) -> tuple[str, str, list[dt.date]]:
    original = path.read_text(encoding="utf-8")
    data = json.loads(original)
    year = int(data["year"])

    starts = month_starts_for_year(table, year)
    if not starts:
        return original, original, []
    rules, inexact = offset_rules_for_year(calendar, year)

    config = data.setdefault("config", {})
    hijri = config.setdefault("hijri", {})
    hijri["source"] = PAGE_URL
    hijri["monthStarts"] = starts
    hijri["offsetRules"] = rules
    return original, dump_json(data), inexact


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent,
                        help="repository root (default: parent of scripts/)")
    parser.add_argument("--source-file", type=Path,
                        help="read the month-start table from a JSON file instead of scraping")
    parser.add_argument("--no-scrape", action="store_true",
                        help="only regenerate year files from hijri-month-starts.json")
    parser.add_argument("--check", action="store_true",
                        help="write nothing; exit 1 if files would change")
    parser.add_argument("--min-entries", type=int, default=6,
                        help="minimum month starts a scrape must return (default: 6)")
    args = parser.parse_args(argv)

    root: Path = args.root
    master_path = root / MASTER_FILE

    try:
        master = load_master(master_path)
        changes: list[str] = []
        if not args.no_scrape:
            raw = (json.loads(args.source_file.read_text(encoding="utf-8"))
                   if args.source_file else scrape())
            scraped = parse_table(raw)
            validate_table(scraped, min_entries=args.min_entries)
            master, changes = merge(master, scraped)

        table = {k: parse_date(e["start"]) for k, e in master.items()}
        if not table:
            raise SyncError(f"{MASTER_FILE} is empty and nothing was scraped")
        validate_table(table, min_entries=1)
        calendar = KemenagCalendar(table)

        outputs: list[tuple[Path, str, str]] = []
        old_master = master_path.read_text(encoding="utf-8") if master_path.exists() else ""
        outputs.append((master_path, old_master, dump_json(master_document(master))))
        for year_file in sorted(root.glob("holidays-*.json")):
            old, new, inexact = update_year_file(year_file, table, calendar)
            outputs.append((year_file, old, new))
            for day in inexact:
                print(f"note: {year_file.name}: offsetRules cannot show the official date on {day} "
                      "(older apps will be one day off there)")
    except (SyncError, OSError, ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    for line in changes:
        print(line)

    changed = [(p, new) for p, old, new in outputs if old != new]
    for path, _ in changed:
        print(f"{'would update' if args.check else 'updated'} {path.name}")
    if args.check:
        return 1 if changed else 0
    for path, new in changed:
        path.write_text(new, encoding="utf-8", newline="\n")
    if not changed:
        print("no changes")
    return 0


if __name__ == "__main__":
    sys.exit(main())
