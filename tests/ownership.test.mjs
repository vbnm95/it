import assert from "node:assert/strict";
import { test } from "node:test";
import { registerHooks } from "node:module";

registerHooks({
    resolve(specifier, context, nextResolve) {
        if (specifier === "server-only") {
            return { url: "data:text/javascript,export%20{}", shortCircuit: true };
        }
        if (specifier.startsWith("@/")) {
            return nextResolve(new URL(`../src/${specifier.slice(2)}.ts`, import.meta.url).href, context);
        }
        return nextResolve(specifier, context);
    },
});

const { getCompanies, getCompanyDetailByStockCode } = await import("../src/lib/it-data.ts");

process.env.NEXT_PUBLIC_SUPABASE_URL = "https://test.invalid";
process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY = "test";

function page(rows, start, total) {
    const range = total ? `${start}-${start + rows.length - 1}/${total}` : "*/0";
    return Response.json(rows, { headers: { "Content-Range": range } });
}

function company(id, percentages, count = percentages.length) {
    return {
        id,
        stock_code: id,
        key_shareholders_change_pct: 0,
        shareholder_ipo_base: percentages.map((base_pct) => ({ base_pct })),
        holder_stats: [{ count }],
    };
}

test("기업별로 합산하고 전체 주주가 1,000명을 넘어도 마지막 기업을 포함한다", async (t) => {
    const rows = Array.from({ length: 104 }, (_, i) => company(String(i), Array(10).fill("1.25")));
    const fetch = t.mock.method(globalThis, "fetch", async (url, { headers }) => {
        const query = new URL(url);
        assert.equal(query.pathname, "/rest/v1/companies");
        assert.match(query.searchParams.get("select"), /shareholder_ipo_base\(base_pct\)/);
        assert.equal(query.searchParams.get("is_active"), "eq.true");
        assert.equal(headers.get("Prefer"), "count=exact");
        return page(rows, 0, rows.length);
    });
    const companies = await getCompanies();
    assert.equal(fetch.mock.callCount(), 1);
    assert.equal(companies.length, 104);
    assert.equal(companies.at(-1).keyShareholdersChangePct, 12.5);
});

test("기업과 주주 모두 서버가 반환한 행 수만큼 다음 페이지로 이동한다", async (t) => {
    const offsets = [];
    t.mock.method(globalThis, "fetch", async (url) => {
        const { pathname, searchParams } = new URL(url);
        const offset = Number(searchParams.get("offset"));
        assert.ok(searchParams.has("order"));
        if (pathname.endsWith("/companies")) {
            const rows = [company("A", []), company("B", [0]), company("C", [46.49], 3)];
            return page(rows.slice(offset, offset + 2), offset, rows.length);
        }
        assert.equal(searchParams.get("company_id"), "eq.C");
        offsets.push(offset);
        const holders = [46.49, "10", "3.35"].map((base_pct) => ({ base_pct }));
        return page(holders.slice(offset, offset + 2), offset, holders.length);
    });
    const companies = await getCompanies();
    assert.deepEqual(offsets, [0, 2]);
    assert.deepEqual(companies.map((c) => c.keyShareholdersChangePct), [null, 0, 59.84]);
});

test("상세 화면도 동일한 지분율 합계를 반환한다", async (t) => {
    t.mock.method(globalThis, "fetch", async (url) => {
        const { pathname } = new URL(url);
        if (pathname.endsWith("/companies")) return Response.json([company("C", [])]);
        if (pathname.endsWith("/price_daily")) return page([], 0, 0);
        return page([{ base_pct: 46.49 }, { base_pct: "13.35" }], 0, 2);
    });
    const detail = await getCompanyDetailByStockCode("123456");
    assert.equal(detail.keyShareholdersChangePct, 59.84);
    assert.deepEqual(detail.priceHistory, []);
});

test("두 번째 페이지가 실패하거나 첫 페이지가 반복되면 일부 합계를 반환하지 않는다", async (t) => {
    const first = () => page([company("A", [10])], 0, 2);
    const fetch = t.mock.method(globalThis, "fetch", first);
    await assert.rejects(getCompanies(), /조회 범위/);
    fetch.mock.mockImplementation((url) =>
        new URL(url).searchParams.get("offset") === "0"
            ? first()
            : new Response("", { status: 503 }),
    );
    await assert.rejects(getCompanies(), /503/);
});
