from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date
from unittest.mock import ANY, MagicMock, patch

import requests

import daily_update
from krx_client import KRXClient
from utils import KRXAPIError


AS_OF = date(2026, 12, 17)


def response(body: bytes, status: int = 200) -> requests.Response:
    result = requests.Response()
    result.status_code = status
    result._content = body
    return result


@patch("krx_client.KRX_AUTH_KEY", "test-key")
class DailyUpdateTests(unittest.TestCase):
    @patch("sys.argv", ["daily_update.py", "--plan"])
    @patch("utils.kst_today", return_value=date(2026, 12, 28))
    @patch("daily_update.start_sync_run")
    @patch("daily_update.DARTClient")
    @patch("daily_update.KRXClient")
    @patch("daily_update.get_conn")
    def test_plan_uses_previous_krx_session_and_only_reads_db(self, get_conn, krx, dart, start, today):
        db = get_conn.return_value.__enter__.return_value
        db.cursor.return_value.__enter__.return_value.fetchall.return_value = []
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
            daily_update.main()
        result = json.loads(out.getvalue())
        self.assertEqual((result["as_of"], result["mode"], result["planned_rows"]), ("2026-12-24", "auto", 0))
        db.execute.assert_called_once_with("set transaction read only")
        db.commit.assert_not_called()
        start.assert_not_called()
        krx.assert_not_called()
        dart.assert_not_called()

    def test_invalid_window_is_rejected_before_any_collection(self):
        for flag in ("--price-days", "--new-listing-lookback-days"):
            with (
                self.subTest(flag=flag),
                patch("sys.argv", ["daily_update.py", flag, "0"]),
                redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as error,
            ):
                daily_update.parse_args()
            self.assertEqual(error.exception.code, 2)

    @patch("sys.argv", ["daily_update.py", "--price-days", "1", "--as-of", "20261217"])
    @patch("daily_update.purge_expired", return_value={"errors": []})
    @patch("daily_update.sync_prices", return_value={"errors": [], "unavailable": [{"stock_code": "123456"}]})
    @patch("daily_update.add_new_listings", return_value={"errors": []})
    @patch("daily_update.finish_sync_run")
    @patch("daily_update.start_sync_run", return_value=12)
    @patch("daily_update.get_conn")
    def test_incomplete_data_commits_valid_rows_but_reports_failure(self, get_conn, start, finish, add, sync, purge):
        db = get_conn.return_value.__enter__.return_value
        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(SystemExit, "시세 미확인 1건"):
            daily_update.main()
        self.assertEqual(sync.call_args.kwargs["price_days"], 1)
        self.assertEqual(sync.call_args.kwargs["bas_dd"], AS_OF)
        finish.assert_called_once()
        self.assertEqual(finish.call_args.kwargs["status"], "FAILED")
        self.assertEqual(db.commit.call_count, 2)
        db.rollback.assert_not_called()

    @patch("krx_client.sleep_retry")
    @patch("requests.Session.get")
    def test_transient_timeout_retries_same_query(self, get, sleep_retry):
        get.side_effect = [
            requests.ReadTimeout(),
            response(b'{"OutBlock_1":[{"ISU_SRT_CD":"123456","ISU_NM":"Test","LIST_DD":"20261216"}]}'),
        ]
        rows = KRXClient(attempts=2).fetch_base_info("KOSPI", bas_dd=AS_OF)
        self.assertEqual([row.stock_code for row in rows], ["123456"])
        self.assertEqual(get.call_args_list[0], get.call_args_list[1])
        self.assertEqual(get.call_args.kwargs["params"], {"basDd": "20261217"})
        sleep_retry.assert_called_once_with(1)

    @patch("requests.Session.get")
    def test_unauthorized_and_invalid_payload_are_not_empty_results(self, get):
        for result, expected in [(response(b"", 401), "401"), (response(b'{"error":"invalid"}'), "OutBlock_1")]:
            with self.subTest(expected=expected):
                get.reset_mock()
                get.return_value = result
                with self.assertRaisesRegex(KRXAPIError, expected):
                    KRXClient(attempts=3).fetch_base_info("KOSPI", bas_dd=AS_OF)
                get.assert_called_once()

    @patch("sys.argv", ["daily_update.py", "--as-of", AS_OF.isoformat(), "--check-krx", "--verbose"])
    @patch("daily_update.get_conn")
    @patch("requests.Session.get")
    def test_check_only_reads_krx(self, get, get_conn):
        get.return_value = response(b'{"OutBlock_1":[{"ISU_SRT_CD":"123456","ISU_NM":"Test","LIST_DD":"20261216"}]}')
        with redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            daily_update.main()
        self.assertEqual(get.call_count, 4)
        self.assertIn("KOSPI", out.getvalue())
        self.assertIn("KOSDAQ", out.getvalue())
        self.assertNotIn("test-key", err.getvalue())
        get_conn.assert_not_called()

    @patch("sys.argv", ["daily_update.py", "--as-of", AS_OF.isoformat(), "--check-krx"])
    @patch("daily_update.get_conn")
    @patch("requests.Session.get")
    def test_check_fails_on_first_timeout(self, get, get_conn):
        get.side_effect = requests.ReadTimeout()
        with self.assertRaisesRegex(KRXAPIError, r"stk_isu_base_info .*2026-12-17.*ReadTimeout"):
            daily_update.main()
        get.assert_called_once()
        get_conn.assert_not_called()

    @patch("sys.argv", ["daily_update.py", "--as-of", AS_OF.isoformat(), "--check-krx"])
    @patch("daily_update.get_conn")
    @patch("requests.Session.get")
    def test_check_reports_empty_data(self, get, get_conn):
        get.return_value = response(b'{"OutBlock_1":[]}')
        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(KRXAPIError, "비어 있습니다"):
            daily_update.main()
        get_conn.assert_not_called()

    @patch("sys.argv", ["daily_update.py", "--as-of", AS_OF.isoformat()])
    @patch("daily_update.finish_sync_run")
    @patch("daily_update.start_sync_run", return_value=12)
    @patch("daily_update.get_conn")
    @patch("requests.Session.get")
    def test_success_commits_collection_after_run_record(self, get, get_conn, start, finish):
        get.return_value = response(b'{"OutBlock_1":[{"ISU_SRT_CD":"123456","ISU_NM":"Test","LIST_DD":"20210101"}]}')
        db = get_conn.return_value.__enter__.return_value
        db.cursor.return_value.__enter__.return_value.fetchall.return_value = []
        db.cursor.return_value.__enter__.return_value.fetchone.return_value = {"last_scan": None}
        with redirect_stdout(io.StringIO()):
            daily_update.main()
        start.assert_called_once_with(db, job_name="daily", run_date=AS_OF)
        finish.assert_called_once_with(db, sync_run_id=12, status="SUCCESS", stats=ANY)
        self.assertEqual(finish.call_args.kwargs["stats"]["prices"]["mode"], "auto")
        self.assertEqual(get.call_count, 2)
        self.assertEqual(db.commit.call_count, 2)
        db.rollback.assert_not_called()

    @patch("sys.argv", ["daily_update.py", "--as-of", AS_OF.isoformat()])
    @patch("daily_update.finish_sync_run")
    @patch("daily_update.start_sync_run", return_value=12)
    @patch("daily_update.get_conn")
    @patch("krx_client.sleep_retry")
    @patch("requests.Session.get")
    def test_failed_batch_keeps_run_record(self, get, sleep_retry, get_conn, start, finish):
        conn, log_conn = MagicMock(), MagicMock()
        get_conn.side_effect = [conn, log_conn]
        get.side_effect = requests.ReadTimeout()
        with self.assertRaisesRegex(KRXAPIError, "ReadTimeout"):
            daily_update.main()
        db = conn.__enter__.return_value
        start.assert_called_once_with(db, job_name="daily", run_date=AS_OF)
        db.commit.assert_called_once()
        db.rollback.assert_called_once()
        db.cursor.assert_not_called()
        finish.assert_called_once_with(
            log_conn.__enter__.return_value, sync_run_id=12, status="FAILED", stats={}, error_message=ANY,
        )
        self.assertIn("ReadTimeout", finish.call_args.kwargs["error_message"])


if __name__ == "__main__":
    unittest.main()
