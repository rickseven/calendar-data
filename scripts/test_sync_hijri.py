"""Offline tests for sync_hijri.py. Run: python -m unittest discover scripts"""

import datetime as dt
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

import sync_hijri as s

D = dt.date

# Official 1447-1448 month starts as published on SIHAT (December 2026).
OFFICIAL = {
    "1447-1": "2025-06-27", "1447-2": "2025-07-26", "1447-3": "2025-08-25",
    "1447-4": "2025-09-23", "1447-5": "2025-10-23", "1447-6": "2025-11-22",
    "1447-7": "2025-12-21", "1447-8": "2026-01-20", "1447-9": "2026-02-19",
    "1447-10": "2026-03-21", "1447-11": "2026-04-19", "1447-12": "2026-05-18",
    "1448-1": "2026-06-16", "1448-2": "2026-07-16", "1448-3": "2026-08-14",
    "1448-4": "2026-09-13", "1448-5": "2026-10-12", "1448-6": "2026-11-11",
    "1448-7": "2026-12-10",
}


def old_app_hijri(rules, date):
    """What app versions that only read offsetRules show for a date."""
    offset = 0
    for rule in rules:
        if s.parse_date(rule["startDate"]) <= date <= s.parse_date(rule["endDate"]):
            offset = rule["offsetDays"]
            break
    return s.uaq(date + dt.timedelta(days=offset))


class ParseAndValidate(unittest.TestCase):
    def test_official_table_is_valid(self):
        s.validate_table(s.parse_table(OFFICIAL), min_entries=6)

    def test_rejects_month_of_31_days(self):
        bad = dict(OFFICIAL, **{"1448-7": "2026-12-12"})
        with self.assertRaises(s.SyncError):
            s.validate_table(s.parse_table(bad), min_entries=1)

    def test_rejects_too_few_entries(self):
        with self.assertRaises(s.SyncError):
            s.validate_table(s.parse_table({"1448-6": "2026-11-11", "1448-7": "2026-12-10"}), min_entries=6)

    def test_rejects_bad_month_key(self):
        with self.assertRaises(s.SyncError):
            s.parse_table({"1448-13": "2026-12-10"})


class Resolve(unittest.TestCase):
    def setUp(self):
        self.cal = s.KemenagCalendar(s.parse_table(OFFICIAL))

    def test_rajab_1448_starts_on_10_december(self):
        self.assertEqual(self.cal.resolve(D(2026, 12, 9)), (1448, 6, 29))
        self.assertEqual(self.cal.resolve(D(2026, 12, 10)), (1448, 7, 1))

    def test_thirtieth_day(self):
        self.assertEqual(self.cal.resolve(D(2026, 2, 18)), (1447, 8, 30))

    def test_outside_table(self):
        self.assertIsNone(self.cal.resolve(D(2025, 6, 26)))
        self.assertIsNone(self.cal.resolve(D(2027, 3, 1)))

    def test_last_month_ends_on_umm_al_qura(self):
        # Umm al-Qura starts Sya'ban 1448 on 2027-01-09, so Rajab has 30 days.
        self.assertEqual(self.cal.resolve(D(2027, 1, 8)), (1448, 7, 30))
        self.assertIsNone(self.cal.resolve(D(2027, 1, 9)))


class OffsetRules(unittest.TestCase):
    def test_old_apps_match_official_except_missing_thirtieths(self):
        table = s.parse_table(OFFICIAL)
        cal = s.KemenagCalendar(table)
        rules, inexact = s.offset_rules_for_year(cal, 2026)

        self.assertEqual(inexact, [D(2026, 2, 18), D(2026, 7, 15), D(2026, 9, 12)])
        date = D(2026, 1, 1)
        while date.year == 2026:
            official = cal.resolve(date)
            if official and date not in inexact:
                self.assertEqual(old_app_hijri(rules, date), official, date)
            date += dt.timedelta(days=1)

    def test_rules_do_not_overlap(self):
        rules, _ = s.offset_rules_for_year(s.KemenagCalendar(s.parse_table(OFFICIAL)), 2026)
        for a, b in zip(rules, rules[1:]):
            self.assertLess(a["endDate"], b["startDate"])
        for rule in rules:
            self.assertNotEqual(rule["offsetDays"], 0)


class Merge(unittest.TestCase):
    def test_keeps_old_months_and_locked_entries(self):
        master = {
            (1446, 12): {"year": 1446, "month": 12, "start": "2025-05-28"},
            (1448, 7): {"year": 1448, "month": 7, "start": "2026-12-11", "locked": True},
        }
        merged, _ = s.merge(master, s.parse_table(OFFICIAL))
        self.assertIn((1446, 12), merged)
        self.assertEqual(merged[(1448, 7)]["start"], "2026-12-11")
        self.assertEqual(merged[(1448, 6)]["start"], "2026-11-11")


class EndToEnd(unittest.TestCase):
    def test_writes_files_and_keeps_other_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.json"
            source.write_text(json.dumps(OFFICIAL), encoding="utf-8")
            year = {"year": 2026, "holidays": [{"date": "2026-01-01"}],
                    "config": {"other": 1, "hijri": {"offsetRules": [], "keep": True}}}
            (root / "holidays-2026.json").write_text(json.dumps(year), encoding="utf-8")

            self.assertEqual(s.main(["--root", tmp, "--source-file", str(source)]), 0)
            out = json.loads((root / "holidays-2026.json").read_text(encoding="utf-8"))
            self.assertEqual(out["holidays"], [{"date": "2026-01-01"}])
            self.assertEqual(out["config"]["other"], 1)
            self.assertTrue(out["config"]["hijri"]["keep"])
            self.assertIn({"year": 1448, "month": 7, "start": "2026-12-10"}, out["config"]["hijri"]["monthStarts"])
            self.assertTrue((root / s.MASTER_FILE).exists())

            # Second run is a no-op, and --check agrees.
            self.assertEqual(s.main(["--root", tmp, "--source-file", str(source), "--check"]), 0)

    def test_bad_source_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.json"
            source.write_text(json.dumps({"1448-7": "2026-12-10"}), encoding="utf-8")
            original = json.dumps({"year": 2026})
            (root / "holidays-2026.json").write_text(original, encoding="utf-8")

            self.assertEqual(s.main(["--root", tmp, "--source-file", str(source)]), 2)
            self.assertEqual((root / "holidays-2026.json").read_text(encoding="utf-8"), original)
            self.assertFalse((root / s.MASTER_FILE).exists())


class _Response:
    def __init__(self, body: str):
        self._body = body.encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FetchRetryTest(unittest.TestCase):
    def _fetch(self, outcomes):
        calls, sleeps = [], []

        def fake_urlopen(request, timeout):
            calls.append(request.full_url)
            outcome = outcomes[len(calls) - 1]
            if isinstance(outcome, Exception):
                raise outcome
            return _Response(outcome)

        with mock.patch("urllib.request.urlopen", fake_urlopen):
            try:
                return s.fetch("https://example.test/", sleep=sleeps.append), calls, sleeps
            except Exception as exc:
                return exc, calls, sleeps

    @staticmethod
    def _http(code):
        return urllib.error.HTTPError("https://example.test/", code, "x", {}, None)

    def test_retries_connection_reset_then_succeeds(self):
        result, calls, sleeps = self._fetch([ConnectionResetError(10054, "reset"), "ok"])
        self.assertEqual(result, "ok")
        self.assertEqual(len(calls), 2)
        self.assertEqual(sleeps, [s.FETCH_BACKOFF_SECONDS])

    def test_retries_server_error(self):
        result, calls, _ = self._fetch([self._http(503), self._http(502), "ok"])
        self.assertEqual(result, "ok")
        self.assertEqual(len(calls), 3)

    def test_gives_up_after_last_attempt(self):
        result, calls, sleeps = self._fetch([TimeoutError()] * s.FETCH_ATTEMPTS)
        self.assertIsInstance(result, TimeoutError)
        self.assertEqual(len(calls), s.FETCH_ATTEMPTS)
        self.assertEqual(len(sleeps), s.FETCH_ATTEMPTS - 1)

    def test_does_not_retry_client_error(self):
        result, calls, sleeps = self._fetch([self._http(404)])
        self.assertIsInstance(result, urllib.error.HTTPError)
        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])


if __name__ == "__main__":
    unittest.main()
