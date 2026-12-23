"""Unit tests for skills/verification/scripts/_quintet_common.py."""

from __future__ import annotations

import ast
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sys
import unittest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "verification" / "scripts"
COMMON_PATH = SCRIPTS_DIR / "_quintet_common.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _quintet_common import format_utc_iso8601, parse_utc_iso8601  # noqa: E402


class TestUtcIso8601Helpers(unittest.TestCase):
    def test_parse_valid_z_and_lowercase_z(self) -> None:
        expected = datetime(2026, 12, 23, 15, 18, 26, tzinfo=timezone.utc)
        self.assertEqual(parse_utc_iso8601("2026-12-23T15:18:26Z"), expected)
        self.assertEqual(parse_utc_iso8601("2026-12-23T15:18:26z"), expected)
        self.assertEqual(parse_utc_iso8601("  2026-12-23T15:18:26Z \t\n"), expected)
        self.assertEqual(parse_utc_iso8601("2026-12-23 15:18:26z"), expected)
        self.assertEqual(
            parse_utc_iso8601("2026-12-23T15:18Z"),
            datetime(2026, 12, 23, 15, 18, 0, tzinfo=timezone.utc),
        )

    def test_parse_offsets_normalized_to_utc(self) -> None:
        dt_plus = parse_utc_iso8601("2026-12-23T05:30:00+05:30")
        self.assertEqual(dt_plus, datetime(2026, 12, 23, 0, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(dt_plus.tzinfo, timezone.utc)
        self.assertEqual(format_utc_iso8601(dt_plus), "2026-12-23T00:00:00Z")

        dt_minus = parse_utc_iso8601("2026-12-23T20:00:00-04:00")
        self.assertEqual(dt_minus, datetime(2026, 12, 24, 0, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(dt_minus.tzinfo, timezone.utc)
        self.assertEqual(format_utc_iso8601(dt_minus), "2026-12-24T00:00:00Z")

        dt_offset_sec = parse_utc_iso8601("2026-12-23T00:00:30+00:00:30")
        self.assertEqual(dt_offset_sec, datetime(2026, 12, 23, 0, 0, 0, tzinfo=timezone.utc))

        dt_offset_sec_max = parse_utc_iso8601("2026-12-23T05:30:59+05:30:59")
        self.assertEqual(dt_offset_sec_max, datetime(2026, 12, 23, 0, 0, 0, tzinfo=timezone.utc))

        dt_offset_plus_max = parse_utc_iso8601("2026-12-23T23:59:59+23:59:59")
        self.assertEqual(dt_offset_plus_max, datetime(2026, 12, 23, 0, 0, 0, tzinfo=timezone.utc))

        dt_offset_minus_max = parse_utc_iso8601("2026-12-23T00:00:00-23:59:59")
        self.assertEqual(dt_offset_minus_max, datetime(2026, 12, 23, 23, 59, 59, tzinfo=timezone.utc))

    def test_parse_fractional_seconds_1_to_9_digits(self) -> None:
        cases = [
            ("1", 100000),
            ("12", 120000),
            ("123", 123000),
            ("1234", 123400),
            ("12345", 123450),
            ("123456", 123456),
            ("1234567", 123456),
            ("12345678", 123456),
            ("123456789", 123456),
        ]
        for digits, expected_us in cases:
            with self.subTest(digits=digits):
                parsed = parse_utc_iso8601(f"2026-12-23T15:18:26.{digits}Z")
                self.assertEqual(
                    parsed,
                    datetime(2026, 12, 23, 15, 18, 26, expected_us, tzinfo=timezone.utc),
                )

    def test_parse_rejects_invalid_inputs(self) -> None:
        invalid_values = [
            # Naive timestamps
            "2026-12-23T00:00:00",
            "2026-12-23 00:00:00.123",
            # Date-only strings
            "2026-12-23",
            # Empty / whitespace
            "",
            "   \t\n ",
            # Non-string values
            123,
            True,
            None,
            [],
            # Invalid timezone / suffix forms
            "ZZ",
            "2026-12-23T00:00:00ZZ",
            "2026-12-23T00:00:00+00:00Z",
            "2026-12-23Z",
            "2026-12-23T00:00:00+05",
            "2026-12-23T05:30:00+05:30:60",
            "2026-12-23T05:30:00+05:30:99",
            "2026-12-23T05:30:00-05:30:60",
            "2026-12-23T05:30:00-05:30:99",
            "2026-12-23T05:30:00+05:60",
            "2026-12-23T05:30:00-05:60",
            "2026-12-23T05:30:00+24:00",
            "2026-12-23T05:30:00-24:00",
            "2026-12-23T00:00:00.Z",
            "2026-12-23T00:00.5Z",
            # Non-ISO / invalid calendar dates / basic format
            "tomorrow",
            "2026-13-01T00:00:00Z",
            "2026-02-30T00:00:00Z",
            "2026-12-23T24:00:00Z",
            "20261223T000000Z",
            "\u0662\u0660\u0662\u0666-12-23T00:00:00Z",
        ]
        for bad in invalid_values:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    parse_utc_iso8601(bad)  # type: ignore[arg-type]

    def test_format_utc_iso8601(self) -> None:
        ist = timezone(timedelta(hours=5, minutes=30))
        dt = datetime(2026, 12, 23, 5, 30, 0, 123456, tzinfo=ist)
        self.assertEqual(format_utc_iso8601(dt), "2026-12-23T00:00:00.123456Z")

        edt = timezone(timedelta(hours=-4))
        dt_edt = datetime(2026, 12, 23, 20, 0, 0, tzinfo=edt)
        self.assertEqual(format_utc_iso8601(dt_edt), "2026-12-24T00:00:00Z")

        dt_utc = datetime(2026, 12, 23, 0, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(format_utc_iso8601(dt_utc), "2026-12-23T00:00:00Z")

        for bad in (
            datetime(2026, 12, 23, 0, 0, 0),
            date(2026, 12, 23),
            "2026-12-23T00:00:00Z",
            None,
            123,
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    format_utc_iso8601(bad)  # type: ignore[arg-type]

    def test_python_38_ast_compatibility(self) -> None:
        source = COMMON_PATH.read_text(encoding="utf-8")
        ast.parse(source, filename=str(COMMON_PATH), feature_version=(3, 8))


if __name__ == "__main__":
    unittest.main()
