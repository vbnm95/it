import "server-only";

import type {
    Company,
    CompanyDetail,
    CompanyRow,
    PriceDailyRow,
    ShareholderIpoBaseRow,
} from "@/types/company";
import { normalizeStockCode } from "@/lib/utils";
import { supabaseSelectAll, supabaseSelectSingle } from "@/lib/supabase";

const COMPANY_COLUMNS = [
    "id",
    "stock_code",
    "company_name",
    "market_type",
    "listing_date",
    "offering_price",
    "current_price",
    "current_price_date",
    "return_since_ipo",
    "latest_disclosure_date",
    "key_shareholders_change_pct",
    "is_active",
].join(",");

type OwnershipRow = Pick<ShareholderIpoBaseRow, "base_pct">;

type CompanyWithOwnership = CompanyRow & {
    shareholder_ipo_base: OwnershipRow[];
    holder_stats: { count: number }[];
};

function coerceNumber(
    value: number | string | null | undefined,
): number | null {
    if (typeof value === "number" && Number.isFinite(value)) {
        return value;
    }

    if (typeof value === "string" && value.trim() !== "") {
        const parsed = Number(value);
        return Number.isFinite(parsed) ? parsed : null;
    }

    return null;
}

function computeReturnSinceIpo(
    offeringPrice: number | null,
    currentPrice: number | null,
): number | null {
    if (
        offeringPrice === null ||
        currentPrice === null ||
        offeringPrice <= 0
    ) {
        return null;
    }

    return ((currentPrice - offeringPrice) / offeringPrice) * 100;
}

function mapRowToCompany(row: CompanyRow): Company {
    const offeringPrice = coerceNumber(row.offering_price);
    const currentPrice = coerceNumber(row.current_price);
    const returnSinceIpo =
        coerceNumber(row.return_since_ipo) ??
        computeReturnSinceIpo(offeringPrice, currentPrice);

    return {
        id: row.id,
        companyName: row.company_name,
        stockCode: normalizeStockCode(row.stock_code),
        marketType: row.market_type,
        listingDate: row.listing_date,
        offeringPrice,
        currentPrice,
        returnSinceIpo,
        keyShareholdersChangePct: coerceNumber(row.key_shareholders_change_pct),
        latestDisclosureDate: row.latest_disclosure_date,
        industry: row.market_type,
        currentPriceDate: row.current_price_date,
        isActive: row.is_active,
    };
}

function sumOwnership(rows: OwnershipRow[]): number | null {
    if (!rows.length) return null;
    const sum = rows.reduce((total, row) => total + (coerceNumber(row.base_pct) ?? 0), 0);
    return Number(sum.toFixed(2));
}

function getShareholders<T>(companyId: string, select: string): Promise<T[]> {
    return supabaseSelectAll<T>("shareholder_ipo_base", new URLSearchParams({
        select,
        company_id: `eq.${companyId}`,
        order: "base_pct.desc,holder_name.asc,id.asc",
    }));
}

export async function getCompanies(): Promise<Company[]> {
    const params = new URLSearchParams({
        select: `${COMPANY_COLUMNS},shareholder_ipo_base(base_pct),holder_stats:shareholder_ipo_base(count)`,
        is_active: "eq.true",
        order: "listing_date.desc,stock_code.asc",
    });

    const rows = await supabaseSelectAll<CompanyWithOwnership>("companies", params);
    return Promise.all(rows.map(async (row) => {
        // 한 기업의 주주만으로 페이지 한도를 넘는 경우에도 일부 지분만 합산하지 않는다.
        const holders = row.shareholder_ipo_base.length === row.holder_stats[0]?.count
            ? row.shareholder_ipo_base
            : await getShareholders<OwnershipRow>(row.id, "base_pct");
        return {
            ...mapRowToCompany(row),
            keyShareholdersChangePct: sumOwnership(holders),
        };
    }));
}

export async function getCompanyDetailByStockCode(
    stockCode: string,
): Promise<CompanyDetail | null> {
    const normalizedStockCode = normalizeStockCode(stockCode);

    const companyParams = new URLSearchParams({
        select: COMPANY_COLUMNS,
        stock_code: `eq.${normalizedStockCode}`,
        is_active: "eq.true",
    });

    const companyRow = await supabaseSelectSingle<CompanyRow>(
        "companies",
        companyParams.toString(),
    );

    if (!companyRow) {
        return null;
    }

    const company = mapRowToCompany(companyRow);

    const priceParams = new URLSearchParams({
        select: "id,company_id,date,close",
        company_id: `eq.${company.id}`,
        order: "date.asc",
    });

    const [priceRows, shareholderRows] = await Promise.all([
        supabaseSelectAll<PriceDailyRow>("price_daily", priceParams),
        getShareholders<ShareholderIpoBaseRow>(
            company.id,
            "id,company_id,holder_key,holder_name,holder_role,base_pct",
        ),
    ]);

    const priceHistory = priceRows
        .map((row) => ({
            date: row.date,
            close: coerceNumber(row.close),
        }))
        .filter(
            (row): row is { date: string; close: number } =>
                typeof row.close === "number" && Number.isFinite(row.close),
        );

    const keyShareholders = shareholderRows.map((row) => ({
        id: row.holder_key,
        holderName: row.holder_name,
        holderRole: row.holder_role,
        ipoBasePct: coerceNumber(row.base_pct),
        latestPct: null,
        changePct: null,
    }));

    return {
        ...company,
        keyShareholdersChangePct: sumOwnership(shareholderRows),
        priceHistory,
        disclosures: [],
        keyShareholders,
    };
}
