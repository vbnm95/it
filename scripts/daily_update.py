from __future__ import annotations

import argparse

from collectors import add_new_listings, purge_expired, sync_prices
from dart_client import DARTClient
from db import finish_sync_run, get_conn, start_sync_run
from krx_client import KRXClient
from price_plan import plan_prices, trading_day_on_or_before
from settings import TRACK_MARKETS
from utils import KRXAPIError, dumps_pretty, log, parse_date, previous_business_day


def positive_days(value: str) -> int:
    days = int(value)
    if days <= 0:
        raise argparse.ArgumentTypeError("일수는 1 이상이어야 합니다.")
    return days


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="IPO Trace daily update")
    parser.add_argument("--as-of", help="기준일 YYYY-MM-DD 또는 YYYYMMDD (기본값은 한국 시간 직전 거래일)")
    parser.add_argument("--price-days", type=positive_days, metavar="N",
                        help="최근 N거래일만 강제 재수집 (생략하면 상장일부터 누락된 시세만 수집)")
    parser.add_argument("--new-listing-lookback-days", type=positive_days, metavar="N",
                        help="신규 상장 조회 기간을 최근 N일로 고정")
    checks = parser.add_mutually_exclusive_group()
    checks.add_argument("--plan", action="store_true", help="등록된 기업의 시세 수집 계획만 조회 (DB 읽기 전용, API 호출 없음)")
    checks.add_argument("--check-krx", action="store_true", help="DB 변경 없이 기준일의 KRX 종목과 시세만 점검 (요청별 1회)")
    parser.add_argument("--verbose", action="store_true")
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    bas_dd = parse_date(args.as_of) if args.as_of else previous_business_day()
    if not bas_dd:
        raise RuntimeError("잘못된 날짜 형식입니다.")

    if not (args.check_krx and args.as_of):
        trading_day = trading_day_on_or_before(bas_dd)
        if trading_day != bas_dd:
            log(f"[KRX] {bas_dd} 휴장으로 {trading_day} 기준으로 조회합니다.", verbose=True)
        bas_dd = trading_day

    if args.plan:
        with get_conn(autocommit=False) as conn:
            conn.execute("set transaction read only")
            plan = plan_prices(conn, bas_dd=bas_dd, price_days=args.price_days)
            print(dumps_pretty(plan.summary(show_codes=args.verbose)))
        return

    if args.check_krx:
        krx = KRXClient(verbose=args.verbose, attempts=1)
        for market in TRACK_MARKETS:
            base_count = len(krx.fetch_base_info(market, bas_dd=bas_dd))
            trade_count = len(krx.fetch_daily_trade(market, bas_dd=bas_dd))
            print(f"[KRX] {bas_dd} {market} 종목 {base_count}건, 시세 {trade_count}건")
            if not base_count or not trade_count:
                raise KRXAPIError(f"{bas_dd} {market} 데이터가 비어 있습니다. 휴장일 또는 데이터 제공 시점을 확인하세요.")
        return

    krx = KRXClient(verbose=args.verbose)
    dart = DARTClient(verbose=args.verbose)

    with get_conn(autocommit=False) as conn:
        sync_run_id = start_sync_run(conn, job_name="daily", run_date=bas_dd)
        # 수집 실패로 롤백하더라도 실행 기록은 남긴다.
        conn.commit()
        try:
            stats = {
                "new_listings": add_new_listings(
                    conn,
                    krx=krx,
                    dart=dart,
                    bas_dd=bas_dd,
                    lookback_days=args.new_listing_lookback_days,
                    verbose=args.verbose,
                ),
                "prices": sync_prices(
                    conn,
                    krx=krx,
                    bas_dd=bas_dd,
                    price_days=args.price_days,
                    verbose=args.verbose,
                ),
                "purge": purge_expired(conn, bas_dd=bas_dd),
            }
            unavailable = len(stats["prices"]["unavailable"])
            errors = sum(len(stage["errors"]) for stage in stats.values())
            if unavailable or errors:
                message = f"시세 미확인 {unavailable}건, 처리 오류 {errors}건. 정상 처리한 데이터는 저장했습니다."
                finish_sync_run(conn, sync_run_id=sync_run_id, status="FAILED", stats=stats, error_message=message)
            else:
                finish_sync_run(conn, sync_run_id=sync_run_id, status="SUCCESS", stats=stats)
            conn.commit()
        except Exception as exc:  # noqa: BLE001
            conn.rollback()
            with get_conn(autocommit=True) as log_conn:
                finish_sync_run(log_conn, sync_run_id=sync_run_id, status="FAILED", stats={}, error_message=str(exc))
            raise
    print(dumps_pretty(stats))
    if unavailable or errors:
        raise SystemExit(f"[일부 미완료] {message}")


if __name__ == "__main__":
    try:
        main()
    except KRXAPIError as exc:
        raise SystemExit(f"[KRX 오류] {exc}") from None
