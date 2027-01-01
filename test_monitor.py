import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import monitor
from hkex_calendar import HK, expected_date, is_session, session_on_or_before
from monitor import positions, reconcile, save_observation

DAY = date(2026, 11, 18)
INDEX = Decimal("23294.75")
EXPIRY = date(2026, 11, 20)
CONTRACT = ("HSI", EXPIRY, Decimal("23900"), "short_call")


def disclosure(strike, notional):
    return [f"Short  HSI WEEKLY OPTI {strike:,} Call Option", str(-notional),
            "-1%", str(strike), "2.6%", "11/20/2026", "2", "23,295"]


class HoldingsTest(unittest.TestCase):
    def test_weekend_and_holiday_publication_grace(self):
        self.assertEqual(expected_date(datetime(2026, 11, 21, 21, tzinfo=HK)), date(2026, 11, 19))
        self.assertEqual(expected_date(datetime(2026, 11, 23, 9, tzinfo=HK)), date(2026, 11, 19))
        self.assertEqual(expected_date(datetime(2026, 11, 23, 18, tzinfo=HK)), date(2026, 11, 20))
        self.assertFalse(is_session(date(2026, 4, 7)))
        self.assertEqual(expected_date(datetime(2026, 4, 8, 18, tzinfo=HK)), date(2026, 4, 2))

    def test_holiday_dated_holdings_archive_as_prior_session(self):
        self.assertEqual(session_on_or_before(date(2026, 12, 25)), date(2026, 12, 24))
        self.assertEqual(session_on_or_before(date(2027, 1, 1)), date(2026, 12, 31))
        index = Decimal("22697.41")
        holdings = [
            ["HSBC HOLDINGS PLC", "5 HK", "", "100", "1", "100", ""],
            ["CALL HSI OPTIONS 12/30/26 22,000", "", "", "1", "-1", "-50", ""],
        ]
        option_rows = [["Short HSI OPTIONS 22,000 Call Option", str(-index * 50),
                        "-1%", "22000", "2.6%", "12/30/2026", "5", "22,697"]]
        parsed = (date(2026, 12, 25), ["Name"] * 7, holdings, index, option_rows, None)
        with tempfile.TemporaryDirectory() as tmp, patch.object(monitor, "parse_page", return_value=parsed):
            data = Path(tmp)
            observed = save_observation(data, b"<html></html>", datetime(2026, 12, 28, tzinfo=timezone.utc))
            self.assertEqual(observed, date(2026, 12, 24))
            self.assertTrue((data / "holdings" / "2026-12-24.csv").exists())
            details = json.loads((data / "details" / "2026-12-24.json").read_text())
            self.assertEqual(details["date"], "2026-12-24")
            self.assertEqual(details["issuer_as_of"], "2026-12-25")
            self.assertIn("2026-12-24,", (data / "coverage.csv").read_text(encoding="utf-8-sig"))

    def test_swapped_option_notionals_fail_even_when_total_matches(self):
        other = ("HSI", EXPIRY, Decimal("24000"), "short_call")
        one = INDEX * 50
        holdings = {CONTRACT: 1, other: 2}
        self.assertEqual(reconcile(holdings, [disclosure(23900, one), disclosure(24000, 2 * one)], INDEX, DAY), 3 * one)
        with self.assertRaisesRegex(ValueError, "Option notional mismatch"):
            reconcile(holdings, [disclosure(23900, 2 * one), disclosure(24000, one)], INDEX, DAY)

    def test_index_etf_and_cash_classification(self):
        rows = [
            ["TRACKER FUND OF HONG KONG", "2800 HK", "", "20", "100", "2000", ""],
            ["GLOBAL X USD MM ETF", "3137 HK", "", "100", "10", "1000", ""],
            ["HSBC HOLDINGS PLC", "5 HK", "", "100", "1", "100", ""],
        ]
        totals, _ = positions(rows, DAY)
        self.assertEqual(totals["index_etf"], 2000)
        self.assertEqual(totals["cash"], 1000)
        self.assertEqual(totals["equity"], 100)
        with self.assertRaisesRegex(ValueError, "Unclassified fund"):
            positions([["UNKNOWN ETF", "2999 HK", "", "100", "1", "100", ""]], DAY)

    def test_bny_exact_share_classes_are_cash_only(self):
        rows = [
            ["BNYM-USD LIQ-ADVANT", "DRELIQP ID", "", "1", "10", "78.40", ""],
            ["BNYM-US TREASURY-ADVANT", "DREUSTP ID", "", "1", "20", "78.39", ""],
            ["HSBC HOLDINGS PLC", "5 HK", "", "100", "1", "100", ""],
        ]
        totals, options = positions(rows, DAY)
        self.assertEqual(totals["cash"], Decimal("156.79"))
        self.assertEqual(totals["equity"] + totals["index_etf"] + totals["futures"], 100)
        self.assertFalse(options)
        for ticker in ("DRELIQH ID", "DRELIQP US", ""):
            with self.subTest(ticker=ticker), self.assertRaisesRegex(ValueError, "Unclassified position"):
                positions([[rows[0][0], ticker, *rows[0][2:]]], DAY)
        for quantity, value in (("-1", "78.40"), ("10", "-1")):
            with self.subTest(quantity=quantity, value=value), self.assertRaisesRegex(ValueError, "Invalid long money market fund"):
                positions([[*rows[0][:4], quantity, value, ""]], DAY)



    def test_rights_entitlement_counts_as_equity(self):
        row = ["CHINA RESOURCES LAN-RIGHTS22JAN27", "NA", "", "4.94", "65,496", "323,550.24", "0.01%"]
        totals, options = positions([row], DAY)
        self.assertEqual(totals["equity"], Decimal("323550.24"))
        self.assertFalse(options)
        totals, _ = positions([[row[0], "", *row[2:]]], DAY)
        self.assertEqual(totals["equity"], Decimal("323550.24"))

    def test_na_ticker_without_rights_name_still_rejected(self):
        with self.assertRaisesRegex(ValueError, "Unclassified position"):
            positions([["SOME UNKNOWN SECURITY", "NA", "", "1", "10", "10", ""]], DAY)

    def test_negative_rights_position_rejected(self):
        row = ["CHINA RESOURCES LAN-RIGHTS22JAN27", "NA", "", "4.94", "65,496", "323,550.24", "0.01%"]
        for quantity, value in (("-1", "323,550.24"), ("65,496", "-1")):
            with self.subTest(quantity=quantity, value=value), self.assertRaisesRegex(ValueError, "Invalid long rights position"):
                positions([[*row[:4], quantity, value, ""]], DAY)


if __name__ == "__main__":
    unittest.main()
