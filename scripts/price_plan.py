from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from holidays import financial_holidays

from db import fetch_active_companies, fetch_price_dates


KRX_HOLIDAYS = financial_holidays("XKRX")
Company = dict[str, Any]


def trading_day_on_or_before(day: date) -> date:
    while day.weekday() >= 5 or day in KRX_HOLIDAYS:
        day -= timedelta(days=1)
    return day


@dataclass
class PricePlan:
    as_of: date
    force: bool
    companies: list[Company]
    targets: dict[date, dict[str, list[Company]]]

    def summary(self, *, show_codes: bool = False) -> dict[str, Any]:
        counts = {
            day.isoformat(): {market: len(group) for market, group in markets.items()}
            for day, markets in self.targets.items()
        }
        stats: dict[str, Any] = {
            "as_of": self.as_of.isoformat(),
            "mode": "force" if self.force else "auto",
            "target_companies": len(self.companies),
            "dates": list(counts),
            "planned_rows": sum(sum(markets.values()) for markets in counts.values()),
            "by_date": counts,
        }
        if show_codes:
            stats["stock_codes"] = {
                day.isoformat(): [c["stock_code"] for group in markets.values() for c in group]
                for day, markets in self.targets.items()
            }
        return stats


def plan_prices(conn, *, bas_dd: date, price_days: int | None = None) -> PricePlan:
    """기준일 현재 추적 중인 종목을 거래일과 시장별로 묶는다."""
    if price_days is not None and price_days < 1:
        raise ValueError("--price-days는 1 이상이어야 합니다.")

    companies = [
        c for c in fetch_active_companies(conn, as_of=bas_dd) if c["listing_date"] <= bas_dd
    ]
    plan = PricePlan(bas_dd, price_days is not None, companies, {})
    if not companies:
        return plan

    first_day = min(c["listing_date"] for c in companies)
    days = []
    day = trading_day_on_or_before(bas_dd)
    while day >= first_day:
        days.append(day)
        if len(days) == price_days or day == first_day:
            break
        day = trading_day_on_or_before(day - timedelta(days=1))

    saved = {}
    if not plan.force:
        saved = fetch_price_dates(conn, company_ids=[str(c["id"]) for c in companies], as_of=bas_dd)
    for day in reversed(days):
        for company in companies:
            if day < company["listing_date"] or day in saved.get(str(company["id"]), ()):
                continue
            plan.targets.setdefault(day, {}).setdefault(company["market_type"], []).append(company)
    return plan
