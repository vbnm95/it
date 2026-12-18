import "server-only";

function getRequiredEnv(name: string, value: string | undefined): string {
    const normalized = value?.trim();

    if (!normalized) {
        throw new Error(`${name} 환경변수가 설정되지 않았습니다.`);
    }

    return normalized;
}

function normalizeProjectUrl(rawValue: string): string {
    const value = rawValue.trim().replace(/^['"]|['"]$/g, "");

    if (/^postgres(ql)?:\/\//i.test(value)) {
        throw new Error(
            "NEXT_PUBLIC_SUPABASE_URL에는 DB 연결 문자열이 아니라 Supabase Project URL을 넣어야 합니다.",
        );
    }

    if (value.includes("pooler.supabase.com")) {
        throw new Error(
            "NEXT_PUBLIC_SUPABASE_URL에 pooler 주소가 들어가 있습니다. Supabase 대시보드의 Project URL(예: https://프로젝트ID.supabase.co)로 바꿔주세요.",
        );
    }

    const withProtocol = /^https?:\/\//i.test(value) ? value : `https://${value}`;

    let parsed: URL;
    try {
        parsed = new URL(withProtocol);
    } catch {
        throw new Error(
            "NEXT_PUBLIC_SUPABASE_URL 형식이 올바르지 않습니다. 예: https://프로젝트ID.supabase.co",
        );
    }

    const cleanedPath = parsed.pathname
        .replace(/\/rest\/v1\/?$/i, "")
        .replace(/\/$/, "");

    return `${parsed.origin}${cleanedPath}`;
}

function getRestBaseUrl(): string {
    const rawProjectUrl = getRequiredEnv(
        "NEXT_PUBLIC_SUPABASE_URL",
        process.env.NEXT_PUBLIC_SUPABASE_URL,
    );

    const projectUrl = normalizeProjectUrl(rawProjectUrl);
    return `${projectUrl}/rest/v1`;
}

function getHeaders(): HeadersInit {
    const anonKey = getRequiredEnv(
        "NEXT_PUBLIC_SUPABASE_ANON_KEY",
        process.env.NEXT_PUBLIC_SUPABASE_ANON_KEY,
    );

    return {
        apikey: anonKey,
        Authorization: `Bearer ${anonKey}`,
        Accept: "application/json",
        "Content-Type": "application/json",
    };
}

function buildRestUrl(table: string, queryString: string): string {
    const baseUrl = getRestBaseUrl();
    const url = new URL(`${table}`, `${baseUrl}/`);
    url.search = queryString;
    return url.toString();
}

async function selectRows(
    table: string,
    queryString: string,
    count = false,
): Promise<Response> {
    const headers = new Headers(getHeaders());
    if (count) headers.set("Prefer", "count=exact");
    const response = await fetch(buildRestUrl(table, queryString), {
        headers,
        cache: "no-store",
    });

    if (!response.ok) {
        const message = await response.text();
        throw new Error(
            `Supabase 조회 실패 [${table}] (${response.status}): ${message}`,
        );
    }

    return response;
}

// 서버가 요청한 limit보다 적게 반환할 수 있으므로 실제 범위와 전체 건수를 확인한다.
export async function supabaseSelectAll<T>(
    table: string,
    params: URLSearchParams,
): Promise<T[]> {
    if (!params.has("order")) {
        throw new Error(`[${table}] 전체 조회에는 정렬 기준이 필요합니다.`);
    }
    const query = new URLSearchParams(params);
    query.set("limit", "1000");
    const rows: T[] = [];
    let total: number | undefined;
    do {
        query.set("offset", String(rows.length));
        const response = await selectRows(table, query.toString(), true);
        const range = response.headers.get("content-range");
        const page: T[] = await response.json();
        if (range === "*/0" && !page.length && !rows.length) return [];

        const match = range?.match(/^(\d+)-(\d+)\/(\d+)$/);
        if (
            !match || !page.length ||
            Number(match[1]) !== rows.length ||
            Number(match[2]) + 1 !== rows.length + page.length ||
            Number(match[2]) >= Number(match[3]) ||
            (total !== undefined && total !== Number(match[3]))
        ) {
            throw new Error(`[${table}] 조회 범위가 일치하지 않습니다 (${range}).`);
        }
        total = Number(match[3]);
        rows.push(...page);
    } while (rows.length < total);
    return rows;
}

export async function supabaseSelectSingle<T>(
    table: string,
    queryString: string,
): Promise<T | null> {
    const response = await selectRows(table, `${queryString}&limit=1`);
    const rows: T[] = await response.json();
    return rows[0] ?? null;
}
