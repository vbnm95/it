from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Iterator

from db import (
    archive_company,
    fetch_company_map,
    fetch_expired_companies,
    last_listing_scan,
    replace_shareholder_ipo_base,
    update_company_price_snapshot,
    upsert_company,
    upsert_price_daily,
)
from krx_client import KRXBaseRow, KRXClient, KRXTradeRow
from price_plan import Company, plan_prices
from rules import is_excluded_security, is_seed_target
from settings import NEW_LISTING_LOOKBACK_DAYS, SEED_LOOKBACK_DAYS, TRACKING_YEARS, TRACK_MARKETS
from utils import KRXAPIError, calc_return_since_ipo, log


def _safe_tracking_expires_at(listing_date: date) -> date:
    try:
        return listing_date.replace(year=listing_date.year + TRACKING_YEARS)
    except ValueError:
        return listing_date + timedelta(days=365 * TRACKING_YEARS)


def _company_payload_from_row(
    *,
    row: KRXBaseRow,
    dart_snapshot: dict[str, Any],
    trade_row: KRXTradeRow | None,
) -> dict[str, Any]:
    current_price = trade_row.close if trade_row else None
    current_price_date = trade_row.date if trade_row else None
    offering_price = dart_snapshot.get("offering_price")
    return {
        "stock_code": row.stock_code,
        "company_name": row.company_name,
        "market_type": row.market_type,
        "listing_date": row.listing_date,
        "dart_corp_code": dart_snapshot.get("corp_code"),
        "offering_price": offering_price,
        "offering_price_source": dart_snapshot.get("offering_price_source"),
        "offering_price_source_rcept_no": dart_snapshot.get("offering_price_source_rcept_no"),
        "current_price": current_price,
        "current_price_date": current_price_date,
        "latest_disclosure_date": None,
        "key_shareholders_change_pct": Decimal("0"),
        "tracking_started_at": row.listing_date,
        "tracking_expires_at": _safe_tracking_expires_at(row.listing_date),
        "is_active": True,
    }


def _fetch_base_rows(krx: KRXClient, *, bas_dd: date) -> list[KRXBaseRow]:
    rows: list[KRXBaseRow] = []
    for market in TRACK_MARKETS:
        rows.extend(krx.fetch_base_info(market, bas_dd=bas_dd))
    return rows


def _fetch_trade_maps_by_date(krx: KRXClient, *, dates: list[date]) -> dict[date, dict[str, KRXTradeRow]]:
    out: dict[date, dict[str, KRXTradeRow]] = {}
    for target_date in dates:
        trade_map: dict[str, KRXTradeRow] = {}
        for market in TRACK_MARKETS:
            for row in krx.fetch_daily_trade(market, bas_dd=target_date):
                trade_map[row.stock_code] = row
        out[target_date] = trade_map
    return out


def _run_with_savepoint(conn, savepoint_name: str, job):
    with conn.cursor() as cur:
        cur.execute(f"SAVEPOINT {savepoint_name}")
    try:
        result = job()
    except Exception:
        with conn.cursor() as cur:
            cur.execute(f"ROLLBACK TO SAVEPOINT {savepoint_name}")
        raise
    else:
        with conn.cursor() as cur:
            cur.execute(f"RELEASE SAVEPOINT {savepoint_name}")
        return result


def _save_company_seed_bundle(
    conn,
    *,
    row: KRXBaseRow,
    dart,
    trade_row: KRXTradeRow | None,
    verbose: bool,
) -> dict[str, Any]:
    dart_snapshot = dart.fetch_ipo_snapshot(
        stock_code=row.stock_code,
        company_name=row.company_name,
        listing_date=row.listing_date,
    )

    if not dart_snapshot.get("ipo_filing"):
        return {"status": "skip_no_ipo_filing"}

    payload = _company_payload_from_row(
        row=row,
        dart_snapshot=dart_snapshot,
        trade_row=trade_row,
    )
    company_id = upsert_company(conn, payload=payload)

    if trade_row:
        upsert_price_daily(
            conn,
            company_id=company_id,
            row={
                "date": trade_row.date,
                "open": trade_row.open,
                "high": trade_row.high,
                "low": trade_row.low,
                "close": trade_row.close,
                "volume": trade_row.volume,
            },
        )

    ipo_holders = dart_snapshot.get("ipo_holders") or []
    if ipo_holders:
        replace_shareholder_ipo_base(conn, company_id=company_id, rows=ipo_holders)

    log(f"[SAVE][COMPANY] {row.stock_code} {row.company_name} / company_id={company_id}", verbose=verbose)

    return {
        "status": "saved",
        "company_id": company_id,
        "ipo_holders_count": len(ipo_holders),
    }


def seed_companies(conn, *, krx: KRXClient, dart, bas_dd: date, verbose: bool = False) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "base_rows_total": 0,
        "recent_rows": 0,
        "saved_companies": 0,
        "skipped_by_rules": 0,
        "skipped_no_ipo_filing": 0,
        "ipo_holders_saved_companies": 0,
        "price_rows_saved": 0,
        "archived_companies": 0,
        "errors": [],
    }

    for idx, company in enumerate(fetch_expired_companies(conn, as_of=bas_dd), start=1):
        def _archive_job() -> bool:
            archive_company(conn, company=company, deleted_on=bas_dd)
            return True

        try:
            _run_with_savepoint(conn, f"sp_archive_seed_{idx}", _archive_job)
            stats["archived_companies"] += 1
            log(f"[ARCHIVE] {company['stock_code']} {company['company_name']}", verbose=verbose)
        except Exception as exc:  # noqa: BLE001
            stats["errors"].append(
                {
                    "stock_code": str(company["stock_code"]),
                    "company_name": company["company_name"],
                    "stage": "archive",
                    "error": str(exc),
                }
            )

    base_rows = _fetch_base_rows(krx, bas_dd=bas_dd)
    trade_maps = _fetch_trade_maps_by_date(krx, dates=[bas_dd])
    today_trade_map = trade_maps.get(bas_dd, {})
    stats["base_rows_total"] = len(base_rows)

    for idx, row in enumerate(
        sorted(base_rows, key=lambda x: (x.listing_date, x.market_type, x.stock_code), reverse=True),
        start=1,
    ):
        ok, reason = is_seed_target(row, as_of=bas_dd)
        if not ok:
            stats["skipped_by_rules"] += 1
            log(f"[SKIP][RULE] {row.stock_code} {row.company_name} / {reason}", verbose=verbose)
            continue

        stats["recent_rows"] += 1

        def _job() -> dict[str, Any]:
            return _save_company_seed_bundle(
                conn,
                row=row,
                dart=dart,
                trade_row=today_trade_map.get(row.stock_code),
                verbose=verbose,
            )

        try:
            result = _run_with_savepoint(conn, f"sp_seed_{idx}", _job)

            if result["status"] == "skip_no_ipo_filing":
                stats["skipped_no_ipo_filing"] += 1
                continue

            stats["saved_companies"] += 1
            if today_trade_map.get(row.stock_code):
                stats["price_rows_saved"] += 1
            if result["ipo_holders_count"] > 0:
                stats["ipo_holders_saved_companies"] += 1

        except Exception as exc:  # noqa: BLE001
            stats["errors"].append(
                {
                    "stock_code": row.stock_code,
                    "company_name": row.company_name,
                    "stage": "seed_company",
                    "error": str(exc),
                }
            )
            log(f"[ERROR] {row.stock_code} {row.company_name} / {exc}", verbose=True)

    return stats


def add_new_listings(
    conn,
    *,
    krx: KRXClient,
    dart,
    bas_dd: date,
    lookback_days: int | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    stats: dict[str, Any] = {
        "base_rows_total": 0,
        "candidate_rows": 0,
        "new_companies": 0,
        "skipped_existing": 0,
        "skipped_excluded": 0,
        "skipped_no_ipo_filing": 0,
        "ipo_holders_saved_companies": 0,
        "errors": [],
    }

    base_rows = _fetch_base_rows(krx, bas_dd=bas_dd)
    for market in TRACK_MARKETS:
        if not any(row.market_type == market for row in base_rows):
            raise KRXAPIError(f"{bas_dd} {market} 종목 기본정보가 비어 있습니다.")

    if lookback_days is None:
        lookback_days = NEW_LISTING_LOOKBACK_DAYS
        last_scan = last_listing_scan(conn, as_of=bas_dd)
        if last_scan:
            missed_days = min((bas_dd - last_scan).days, SEED_LOOKBACK_DAYS)
            lookback_days = max(lookback_days, missed_days)
    lower_bound = bas_dd - timedelta(days=max(lookback_days, 1) - 1)
    stats["listing_from"] = lower_bound.isoformat()
    stats["base_rows_total"] = len(base_rows)
    company_map = fetch_company_map(conn)

    for idx, row in enumerate(
        sorted(base_rows, key=lambda x: (x.listing_date, x.market_type, x.stock_code), reverse=True),
        start=1,
    ):
        if not (lower_bound <= row.listing_date <= bas_dd):
            continue

        excluded, reason = is_excluded_security(row)
        if excluded:
            stats["skipped_excluded"] += 1
            log(f"[SKIP][EXCLUDED] {row.stock_code} {row.company_name} / {reason}", verbose=verbose)
            continue

        stats["candidate_rows"] += 1
        if row.stock_code in company_map:
            stats["skipped_existing"] += 1
            continue

        def _job() -> dict[str, Any]:
            return _save_company_seed_bundle(
                conn,
                row=row,
                dart=dart,
                # 신규 기업도 등록 직후 sync_prices에서 상장일부터 함께 수집한다.
                trade_row=None,
                verbose=verbose,
            )

        try:
            result = _run_with_savepoint(conn, f"sp_new_{idx}", _job)

            if result["status"] == "skip_no_ipo_filing":
                stats["skipped_no_ipo_filing"] += 1
                continue

            stats["new_companies"] += 1
            if result["ipo_holders_count"] > 0:
                stats["ipo_holders_saved_companies"] += 1

            company_map[row.stock_code] = {"id": result["company_id"], "stock_code": row.stock_code}

        except Exception as exc:  # noqa: BLE001
            stats["errors"].append(
                {
                    "stock_code": row.stock_code,
                    "company_name": row.company_name,
                    "stage": "new_listing",
                    "error": str(exc),
                }
            )
            log(f"[ERROR][NEW] {row.stock_code} {row.company_name} / {exc}", verbose=True)

    return stats


def _planned_trades(
    krx: KRXClient, day: date, markets: dict[str, list[Company]],
) -> Iterator[tuple[Company, KRXTradeRow | None]]:
    for market, companies in markets.items():
        rows = krx.fetch_daily_trade(market, bas_dd=day)
        trades = {
            row.stock_code: row for row in rows
            if row.date == day and row.close is not None and row.close > 0
        }
        # 시장 전체가 거래량·시고저가 0인 응답은 보류한다. 개별 거래정지는 허용한다.
        if trades and all(
            row.volume == 0 and row.open == row.high == row.low == 0
            for row in trades.values()
        ):
            trades.clear()
        for company in companies:
            yield company, trades.get(str(company["stock_code"]))


def sync_prices(
    conn,
    *,
    krx: KRXClient,
    bas_dd: date,
    price_days: int | None = None,
    verbose: bool = False,
) -> dict[str, Any]:
    plan = plan_prices(conn, bas_dd=bas_dd, price_days=price_days)
    stats: dict[str, Any] = {
        **plan.summary(),
        "price_rows_saved": 0,
        "already_saved": 0,
        "unavailable": [],
        "snapshot_updated": 0,
        "snapshot_skipped_newer_existing": 0,
        "errors": [],
    }

    log(f"[PRICE] {stats['mode']} / {len(plan.targets)}거래일 / {stats['planned_rows']}건", verbose=verbose)
    latest_trade_by_company: dict[str, KRXTradeRow] = {}

    for target_date, markets in plan.targets.items():
        for idx, (company, trade_row) in enumerate(_planned_trades(krx, target_date, markets), start=1):
            stock_code = str(company["stock_code"])
            if trade_row is None:
                stats["unavailable"].append({"date": target_date.isoformat(), "stock_code": stock_code})
                log(f"[SKIP][PRICE] {target_date} {stock_code} 유효한 시세 없음", verbose=verbose)
                continue

            def _job() -> bool:
                return upsert_price_daily(
                    conn,
                    company_id=str(company["id"]),
                    overwrite=plan.force,
                    row={
                        "date": trade_row.date,
                        "open": trade_row.open,
                        "high": trade_row.high,
                        "low": trade_row.low,
                        "close": trade_row.close,
                        "volume": trade_row.volume,
                    },
                )

            try:
                if not _run_with_savepoint(conn, f"sp_price_{target_date:%Y%m%d}_{idx}", _job):
                    stats["already_saved"] += 1
                    continue
                stats["price_rows_saved"] += 1
                # 계획은 과거부터 순회하므로 마지막으로 저장한 시세가 가장 최신이다.
                latest_trade_by_company[str(company["id"])] = trade_row
            except Exception as exc:  # noqa: BLE001
                stats["errors"].append(
                    {
                        "stock_code": stock_code,
                        "company_name": company["company_name"],
                        "date": target_date.isoformat(),
                        "stage": "price_daily",
                        "error": str(exc),
                    }
                )

    for company in plan.companies:
        latest_trade = latest_trade_by_company.get(str(company["id"]))
        if not latest_trade:
            continue

        # 이력만 커밋하면 다음 자동 실행에서 누락을 감지할 수 없으므로 갱신 오류는 롤백한다.
        updated = update_company_price_snapshot(
            conn,
            company_id=str(company["id"]),
            current_price=latest_trade.close,
            current_price_date=latest_trade.date,
            return_since_ipo=calc_return_since_ipo(company.get("offering_price"), latest_trade.close),
        )
        if updated:
            stats["snapshot_updated"] += 1
        else:
            stats["snapshot_skipped_newer_existing"] += 1
            log(
                f"[SKIP][SNAPSHOT] {company['stock_code']} {company['company_name']} / "
                f"기존 현재가가 {latest_trade.date} 시세보다 최신입니다.",
                verbose=verbose,
            )

    return stats


def purge_expired(conn, *, bas_dd: date) -> dict[str, Any]:
    stats = {"archived_companies": 0, "errors": []}

    expired = fetch_expired_companies(conn, as_of=bas_dd)
    for idx, company in enumerate(expired, start=1):
        def _job() -> bool:
            archive_company(conn, company=company, deleted_on=bas_dd)
            return True

        try:
            _run_with_savepoint(conn, f"sp_archive_daily_{idx}", _job)
            stats["archived_companies"] += 1
        except Exception as exc:  # noqa: BLE001
            stats["errors"].append(
                {
                    "stock_code": str(company["stock_code"]),
                    "company_name": company["company_name"],
                    "stage": "purge_expired",
                    "error": str(exc),
                }
            )

    return stats
