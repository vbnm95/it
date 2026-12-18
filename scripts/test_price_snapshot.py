from __future__ import annotations

import io
import sqlite3
import unittest
from contextlib import closing, nullcontext, redirect_stdout
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import Mock, patch

import backfill_price_history as backfill
from collectors import sync_prices
from db import update_company_price_snapshot
from krx_client import KRXTradeRow


LATEST = date(2026, 12, 16)
OLDER = LATEST - timedelta(days=1)
NEWER = LATEST + timedelta(days=1)


class LocalCursor(sqlite3.Cursor):
    """운영 DB에 연결하지 않고 가격 저장 SQL을 실행하기 위한 매개변수 변환."""

    def execute(self, query, params=()):
        values = [str(v) if isinstance(v, (date, Decimal)) else v for v in params]
        return super().execute(query.replace("%s", "?"), values)


class PriceSnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)
        self.db.executescript("""
            attach database ':memory:' as public;
            create table public.companies (
                id text primary key, current_price numeric, current_price_date text, return_since_ipo numeric
            );
            create table public.price_daily (
                company_id text, date text, open numeric, high numeric, low numeric, close numeric not null,
                volume integer, unique (company_id, date)
            );
            insert into public.companies (id) values ('test');
        """)
        self.conn = Mock()
        self.conn.cursor.side_effect = lambda: closing(self.db.cursor(factory=LocalCursor))
        self.assertTrue(update_company_price_snapshot(
            self.conn, company_id="test", current_price=Decimal(12000),
            current_price_date=LATEST, return_since_ipo=Decimal(20),
        ))

    def snapshot(self):
        return self.db.execute(
            "select current_price, current_price_date, return_since_ipo from public.companies"
        ).fetchone()

    def sync(self, quotes):
        # 조회 후 다른 작업이 최신 가격을 저장한 경우에도 DB에 있는 기준일이 우선한다.
        company = {
            "id": "test", "stock_code": "123456", "company_name": "테스트",
            "market_type": "KOSDAQ", "listing_date": OLDER,
            "offering_price": Decimal(10000), "current_price_date": OLDER,
        }
        krx = Mock()
        krx.fetch_daily_trade.side_effect = lambda market, bas_dd: [
            KRXTradeRow("123456", bas_dd, None, None, None, Decimal(quotes[bas_dd]), 1, {})
        ]
        with patch("price_plan.fetch_active_companies", return_value=[company]):
            stats = sync_prices(self.conn, krx=krx, bas_dd=max(quotes), price_days=len(quotes))
        self.assertEqual(stats["mode"], "force")
        self.assertEqual(stats["errors"], [])
        self.assertEqual(stats["price_rows_saved"], len(quotes))
        return stats["snapshot_updated"], stats["snapshot_skipped_newer_existing"]

    def test_older_price_is_saved_and_corrected_without_rewinding_snapshot(self):
        self.assertEqual(self.sync({OLDER: 8000}), (0, 1))
        self.assertEqual(self.sync({OLDER: 8100}), (0, 1))
        self.assertEqual(self.snapshot(), (12000, LATEST.isoformat(), 20))
        history = self.db.execute("select date, close from public.price_daily").fetchall()
        self.assertEqual(history, [(OLDER.isoformat(), 8100)])

    def test_same_date_correction_updates_price_and_return(self):
        self.assertEqual(self.sync({LATEST: 11500}), (1, 0))
        self.assertEqual(self.snapshot(), (11500, LATEST.isoformat(), 15))

    def test_multi_day_run_only_advances_to_latest_price(self):
        self.assertEqual(self.sync({OLDER: 9000, LATEST: 11500, NEWER: 13000}), (1, 0))
        self.assertEqual(self.sync({OLDER: 8900, LATEST: 11400}), (0, 1))
        self.assertEqual(self.snapshot(), (13000, NEWER.isoformat(), 30))

    def test_incomplete_snapshot_cannot_clear_saved_values(self):
        for price, day in ((None, NEWER), (Decimal(13000), None)):
            with self.assertRaises(ValueError):
                update_company_price_snapshot(
                    self.conn, company_id="test", current_price=price,
                    current_price_date=day, return_since_ipo=None,
                )
        self.assertEqual(self.snapshot(), (12000, LATEST.isoformat(), 20))

    def test_backfill_counts_skips_even_if_the_initial_snapshot_was_stale(self):
        company = {
            "id": "test", "stock_code": "123456", "company_name": "테스트",
            "listing_date": OLDER, "offering_price": Decimal(10000), "current_price_date": OLDER,
        }
        trade = KRXTradeRow("123456", OLDER, None, None, None, Decimal(8100), 1, {})
        with (
            patch("sys.argv", ["backfill_price_history.py", "--as-of", OLDER.isoformat(), "--days", "1"]),
            patch.object(backfill, "get_conn", side_effect=lambda **kw: nullcontext(self.conn)),
            patch.object(backfill, "start_sync_run", return_value=1),
            patch.object(backfill, "finish_sync_run") as finish,
            patch.object(backfill, "fetch_active_companies", return_value=[company]),
            patch.object(backfill, "fetch_trade_map_for_date", return_value={"123456": trade}),
            redirect_stdout(io.StringIO()),
        ):
            backfill.main()
        stats = finish.call_args.kwargs["stats"]
        self.assertEqual(stats["errors"], [])
        self.assertEqual(stats["price_rows_saved"], 1)
        self.assertEqual(stats["snapshot_updated"], 0)
        self.assertEqual(stats["snapshot_skipped_newer_existing"], 1)
        self.assertEqual(self.snapshot(), (12000, LATEST.isoformat(), 20))


if __name__ == "__main__":
    unittest.main()
