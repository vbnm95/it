from __future__ import annotations

import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import Mock, call, patch

from collectors import add_new_listings, sync_prices
from krx_client import KRXBaseRow, KRXTradeRow
from price_plan import plan_prices, trading_day_on_or_before
from utils import KRXAPIError


FRI = date(2026, 12, 11)
MON = date(2026, 12, 14)
TUE = date(2026, 12, 15)
WED = date(2026, 12, 16)


def company(code, listed=FRI, market="KOSDAQ"):
    return {
        "id": code, "stock_code": code, "company_name": code,
        "listing_date": listed, "market_type": market, "offering_price": Decimal(10000),
    }


def quote(code, day, *, price=12000, volume=1):
    return KRXTradeRow(code, day, 0, 0, 0, Decimal(price) if price else None, volume, {})


class PricePlanTests(unittest.TestCase):
    def setUp(self):
        self.conn = Mock()
        self.krx = Mock()
        self.active = self.enterContext(patch("price_plan.fetch_active_companies"))
        self.active.return_value = [company("0013Y0")]
        self.saved = self.enterContext(patch("price_plan.fetch_price_dates", return_value={}))
        self.write = self.enterContext(patch("collectors.upsert_price_daily", return_value=True))
        self.snapshot = self.enterContext(patch("collectors.update_company_price_snapshot", return_value=True))
        self.enterContext(patch("collectors._run_with_savepoint", side_effect=lambda conn, name, job: job()))

    def test_two_missed_days_and_an_older_gap_share_one_request_per_market_and_date(self):
        self.active.return_value += [company("222222"), company("333333", MON, "KOSPI"), company("444444", WED)]
        self.saved.return_value = {"0013Y0": {FRI}, "222222": {MON, TUE}, "333333": {MON}}
        self.krx.fetch_daily_trade.side_effect = lambda market, bas_dd: [
            quote(code, bas_dd) for code in (["0013Y0", "222222"] if market == "KOSDAQ" else ["333333"])
        ]
        stats = sync_prices(self.conn, krx=self.krx, bas_dd=TUE)
        self.assertEqual(stats["planned_rows"], 4)
        self.assertEqual(stats["price_rows_saved"], 4)
        self.assertEqual(self.krx.fetch_daily_trade.call_args_list, [
            call("KOSDAQ", bas_dd=FRI), call("KOSDAQ", bas_dd=MON),
            call("KOSDAQ", bas_dd=TUE), call("KOSPI", bas_dd=TUE),
        ])
        self.assertEqual(
            [(c.kwargs["company_id"], c.kwargs["row"]["date"]) for c in self.write.call_args_list],
            [("222222", FRI), ("0013Y0", MON), ("0013Y0", TUE), ("333333", TUE)],
        )
        self.assertTrue(all(not c.kwargs["overwrite"] for c in self.write.call_args_list))
        self.assertEqual(self.snapshot.call_count, 3)

    def test_new_listing_has_no_history_and_other_stock_is_complete(self):
        self.active.return_value.append(company("222222", MON))
        self.saved.return_value = {"0013Y0": {FRI, MON, TUE}}
        plan = plan_prices(self.conn, bas_dd=TUE)
        self.assertEqual(plan.summary(show_codes=True)["stock_codes"], {
            MON.isoformat(): ["222222"], TUE.isoformat(): ["222222"],
        })
        self.saved.return_value["222222"] = {MON, TUE}
        self.assertEqual(sync_prices(self.conn, krx=self.krx, bas_dd=TUE)["planned_rows"], 0)
        self.krx.fetch_daily_trade.assert_not_called()
        self.write.assert_not_called()
        self.snapshot.assert_not_called()

    def test_holidays_and_manual_window(self):
        self.assertEqual(trading_day_on_or_before(date(2027, 1, 3)), date(2026, 12, 30))
        self.active.return_value = [company("123456", date(2026, 12, 1))]
        plan = plan_prices(self.conn, bas_dd=date(2026, 12, 28), price_days=2)
        self.assertEqual(list(plan.targets), [date(2026, 12, 24), date(2026, 12, 28)])
        self.saved.assert_not_called()
        self.assertTrue(plan.force)

    def test_unavailable_rows_remain_eligible_for_next_run(self):
        for rows in ([], [quote("0013Y0", MON)], [quote("0013Y0", FRI, price=None)],
                     [quote("0013Y0", FRI, volume=0)], [quote("222222", FRI)]):
            with self.subTest(rows=rows):
                self.krx.fetch_daily_trade.return_value = rows
                stats = sync_prices(self.conn, krx=self.krx, bas_dd=FRI)
                self.assertEqual(stats["unavailable"], [{"date": FRI.isoformat(), "stock_code": "0013Y0"}])
        self.write.assert_not_called()
        self.snapshot.assert_not_called()
        self.krx.fetch_daily_trade.return_value = [quote("0013Y0", FRI, volume=0), quote("222222", FRI)]
        self.assertEqual(sync_prices(self.conn, krx=self.krx, bas_dd=FRI)["price_rows_saved"], 1)
        self.assertEqual(self.write.call_args.kwargs["row"]["volume"], 0)

    def test_concurrent_insert_never_updates_snapshot_from_rejected_row(self):
        self.krx.fetch_daily_trade.return_value = [quote("0013Y0", FRI)]
        self.write.return_value = False
        stats = sync_prices(self.conn, krx=self.krx, bas_dd=FRI)
        self.assertEqual((stats["price_rows_saved"], stats["already_saved"]), (0, 1))
        self.snapshot.assert_not_called()

    def test_snapshot_error_aborts_transaction_so_history_can_be_retried(self):
        self.krx.fetch_daily_trade.return_value = [quote("0013Y0", FRI)]
        self.snapshot.side_effect = RuntimeError("snapshot update failed")
        with self.assertRaisesRegex(RuntimeError, "snapshot update failed"):
            sync_prices(self.conn, krx=self.krx, bas_dd=FRI)
        self.write.assert_called_once()

    @patch("collectors.last_listing_scan", return_value=date(2026, 12, 1))
    @patch("collectors.fetch_company_map", return_value={})
    @patch("collectors.upsert_company", return_value="new")
    def test_listing_window_after_two_weeks_and_manual_override(self, insert, existing, last_scan):
        self.krx.fetch_base_info.side_effect = lambda market, bas_dd: [
            KRXBaseRow("123456", "테스트", None, date(2026, 12, 2), market, None, None, None, None, None, {})
        ] if market == "KOSPI" else [
            KRXBaseRow("222222", "기존", None, date(2026, 11, 1), market, None, None, None, None, None, {})
        ]
        dart = Mock()
        dart.fetch_ipo_snapshot.return_value = {"ipo_filing": True}
        result = add_new_listings(self.conn, krx=self.krx, dart=dart, bas_dd=TUE)
        self.assertEqual(result["new_companies"], 1)
        self.assertEqual(result["listing_from"], "2026-12-02")
        self.assertIsNone(insert.call_args.kwargs["payload"]["current_price"])
        self.krx.fetch_daily_trade.assert_not_called()
        limited = add_new_listings(self.conn, krx=self.krx, dart=dart, bas_dd=TUE, lookback_days=7)
        self.assertEqual(limited["candidate_rows"], 0)
        last_scan.assert_called_once()

    def test_empty_base_data_does_not_advance_listing_scan(self):
        self.krx.fetch_base_info.return_value = []
        with self.assertRaises(KRXAPIError):
            add_new_listings(self.conn, krx=self.krx, dart=Mock(), bas_dd=TUE)


if __name__ == "__main__":
    unittest.main()
