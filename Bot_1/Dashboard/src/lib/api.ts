function normalizeBaseUrl(url: string): string {
  return url.trim().replace(/\/+$/, "");
}

export const ENGINE_HTTP_URL = normalizeBaseUrl(
  process.env.NEXT_PUBLIC_ENGINE_HTTP_URL || "http://127.0.0.1:8001"
);

export const ENGINE_WS_URL = normalizeBaseUrl(
  process.env.NEXT_PUBLIC_ENGINE_WS_URL || "ws://127.0.0.1:8001"
);

const ENGINE_TOKEN_STORAGE_KEY = "bot1_engine_token";

export class ApiAuthError extends Error {
  status: number;
  constructor(message = "Engine authentication required", status = 401) {
    super(message);
    this.name = "ApiAuthError";
    this.status = status;
  }
}

export function getEngineToken(): string {
  if (typeof window === "undefined") return "";
  try {
    return window.localStorage.getItem(ENGINE_TOKEN_STORAGE_KEY) || "";
  } catch {
    return "";
  }
}

export function setEngineToken(token: string): void {
  if (typeof window === "undefined") return;
  try {
    const trimmed = token.trim();
    if (trimmed) {
      window.localStorage.setItem(ENGINE_TOKEN_STORAGE_KEY, trimmed);
    } else {
      window.localStorage.removeItem(ENGINE_TOKEN_STORAGE_KEY);
    }
  } catch {
    // ignore storage failures
  }
}

export function clearEngineToken(): void {
  if (typeof window === "undefined") return;
  try {
    window.localStorage.removeItem(ENGINE_TOKEN_STORAGE_KEY);
  } catch {
    // ignore storage failures
  }
}

function isPrivateLanHost(host: string): boolean {
  return (
    /^(10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.)/.test(host) ||
    host.endsWith(".local")
  );
}

export function getEngineHttpUrl(): string {
  if (typeof window === "undefined") return ENGINE_HTTP_URL;
  const host = window.location.hostname;
  if (
    window.location.protocol === "http:" &&
    host &&
    isPrivateLanHost(host) &&
    ENGINE_HTTP_URL.includes("127.0.0.1")
  ) {
    return normalizeBaseUrl(ENGINE_HTTP_URL.replace("127.0.0.1", host));
  }
  return ENGINE_HTTP_URL;
}

export function getEngineWsUrl(): string {
  if (typeof window === "undefined") return ENGINE_WS_URL;
  const host = window.location.hostname;
  if (
    window.location.protocol === "http:" &&
    host &&
    isPrivateLanHost(host) &&
    ENGINE_WS_URL.includes("127.0.0.1")
  ) {
    return normalizeBaseUrl(ENGINE_WS_URL.replace("127.0.0.1", host));
  }
  return ENGINE_WS_URL;
}

export function getStreamWsUrl(): string {
  const base = `${getEngineWsUrl()}/api/v1/stream`;
  const token = getEngineToken();
  if (!token) return base;
  return `${base}?token=${encodeURIComponent(token)}`;
}

async function apiFetch<T>(path: string, init?: RequestInit): Promise<T> {
  const baseUrl = getEngineHttpUrl();
  const token = getEngineToken();
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...(init?.headers as Record<string, string> | undefined),
  };
  if (token && !headers.Authorization) {
    headers.Authorization = `Bearer ${token}`;
  }
  let res: Response;
  try {
    res = await fetch(`${baseUrl}${path}`, {
      ...init,
      headers,
      cache: "no-store",
    });
  } catch {
    throw new Error(`Python Engine unreachable at ${baseUrl}`);
  }
  const text = await res.text();
  let data: unknown = {};
  try {
    data = text ? JSON.parse(text) : {};
  } catch {
    data = { detail: text };
  }
  if (!res.ok) {
    const errObj = data as { detail?: string };
    const message = errObj?.detail || `HTTP ${res.status}`;
    if (res.status === 401) {
      throw new ApiAuthError(message, res.status);
    }
    throw new Error(message);
  }
  return data as T;
}

export async function downloadTradesCsv(params?: {
  botId?: string;
  environment?: string;
  startTs?: string | null;
}): Promise<void> {
  const search = new URLSearchParams();
  search.set("environment", params?.environment || "INDIA_MAINNET");
  if (params?.botId) {
    search.set("bot_id", params.botId);
  }
  if (params?.startTs) {
    search.set("start_ts", params.startTs);
  }
  const baseUrl = getEngineHttpUrl();
  const token = getEngineToken();
  const headers: Record<string, string> = {};
  if (token) {
    headers.Authorization = `Bearer ${token}`;
  }
  let res: Response;
  try {
    res = await fetch(`${baseUrl}/api/v1/trades/export.csv?${search.toString()}`, {
      method: "GET",
      headers,
      cache: "no-store",
    });
  } catch {
    throw new Error(`Python Engine unreachable at ${baseUrl}`);
  }
  if (res.status === 401) {
    throw new ApiAuthError("Engine authentication required to export CSV", 401);
  }
  if (!res.ok) {
    const text = await res.text().catch(() => "");
    throw new Error(text || `CSV export failed (HTTP ${res.status})`);
  }
  const blob = await res.blob();
  const disposition = res.headers.get("content-disposition") || "";
  const match = /filename="?([^";]+)"?/i.exec(disposition);
  const fallbackName = params?.botId ? `trades_${params.botId}.csv` : "trades_all.csv";
  const filename = match?.[1] || fallbackName;
  const objectUrl = URL.createObjectURL(blob);
  try {
    const link = document.createElement("a");
    link.href = objectUrl;
    link.download = filename;
    document.body.appendChild(link);
    link.click();
    link.remove();
  } finally {
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 1000);
  }
}

export const engineApi = {
  getHealth: () => apiFetch<Record<string, unknown>>("/api/v1/health"),
  getAccountOverview: (refresh = false) => {
    const q = new URLSearchParams({ environment: "INDIA_MAINNET" });
    if (refresh) q.set("refresh", "true");
    return apiFetch<import("./types").AccountOverview>(`/api/v1/account/overview?${q.toString()}`);
  },
  getDiagnostics: () => apiFetch<Record<string, unknown>>("/api/v1/system/diagnostics"),
  getAuditLogs: () => apiFetch<{ items: Record<string, unknown>[] }>("/api/v1/system/audit-logs"),

  getProducts: (refresh = false) =>
    apiFetch<{ products: import("./types").ProductSpec[] }>(
      `/api/v1/markets/products?refresh=${refresh}`
    ),
  getCandles: (symbol: string, resolution = "15m", start?: number, end?: number) => {
    const q = new URLSearchParams({ symbol, resolution });
    if (start) q.set("start", String(start));
    if (end) q.set("end", String(end));
    return apiFetch<{ candles: Record<string, unknown>[] }>(`/api/v1/markets/candles?${q.toString()}`);
  },
  getOrderbook: (symbol: string) =>
    apiFetch<{ quote: import("./types").MarketQuote; orderbook: Record<string, unknown> | null }>(
      `/api/v1/markets/orderbook/${symbol}`
    ),

  listBots: (environment: string | undefined = "INDIA_MAINNET") => {
    const qs = environment ? `?environment=${encodeURIComponent(environment)}` : "";
    return apiFetch<{ bots: import("./types").BotDocument[] }>(`/api/v1/bots${qs}`);
  },
  getExchangePreview: (symbol: string) => {
    const q = new URLSearchParams({ symbol, environment: "INDIA_MAINNET" });
    return apiFetch<{
      environment: string;
      symbol: string;
      wallet_connected: boolean;
      available_inr: string;
      total_inr: string;
      existing_contracts: number;
      entry_price_usd: string;
      unrealized_pnl_inr: string;
    }>(`/api/v1/bots/exchange-preview?${q.toString()}`);
  },
  getBotDetail: (botId: string, opts?: { startTs?: string; endTs?: string; limit?: number }) => {
    const q = new URLSearchParams();
    if (opts?.startTs) q.set("start_ts", opts.startTs);
    if (opts?.endTs) q.set("end_ts", opts.endTs);
    if (opts?.limit) q.set("limit", String(opts.limit));
    const qs = q.toString();
    return apiFetch<import("./types").BotDetailResponse>(`/api/v1/bots/${botId}${qs ? `?${qs}` : ""}`);
  },
  getBotHistory: (botId: string, opts?: { startTs?: string; endTs?: string; limit?: number }) => {
    const q = new URLSearchParams();
    if (opts?.startTs) q.set("start_ts", opts.startTs);
    if (opts?.endTs) q.set("end_ts", opts.endTs);
    if (opts?.limit) q.set("limit", String(opts.limit));
    const qs = q.toString();
    return apiFetch<{
      source: string;
      symbol: string;
      trades: import("./types").TradeFillItem[];
      orders_history: import("./types").OrderHistoryItem[];
      summary: import("./types").HistorySummary;
    }>(`/api/v1/bots/${botId}/history${qs ? `?${qs}` : ""}`);
  },

  createBot: (payload: Record<string, unknown>) =>
    apiFetch<{ bot: import("./types").BotDocument }>("/api/v1/bots", {
      method: "POST",
      body: JSON.stringify({ ...payload, environment: "INDIA_MAINNET" }),
    }),
  simulateDipLadder: (payload: Record<string, unknown>) =>
    apiFetch<Record<string, unknown>>("/api/v1/bots/simulate-dip-ladder", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  runBacktest: (payload: Record<string, unknown>) =>
    apiFetch<Record<string, unknown>>("/api/v1/bots/backtest", {
      method: "POST",
      body: JSON.stringify(payload),
    }),

  pauseBot: (botId: string) =>
    apiFetch<{ bot: import("./types").BotDocument }>(`/api/v1/bots/${botId}/pause`, { method: "POST" }),
  resumeBot: (botId: string) =>
    apiFetch<{ bot: import("./types").BotDocument }>(`/api/v1/bots/${botId}/resume`, { method: "POST" }),
  addMargin: (botId: string, amountInr: string) =>
    apiFetch<{ bot: import("./types").BotDocument }>(`/api/v1/bots/${botId}/add-margin`, {
      method: "POST",
      body: JSON.stringify({ amount_inr: amountInr }),
    }),
  adjustParams: (botId: string, payload: Record<string, unknown>) =>
    apiFetch<{ bot: import("./types").BotDocument }>(`/api/v1/bots/${botId}/adjust-params`, {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  refreshBotOrders: (botId: string) =>
    apiFetch<{
      bot: import("./types").BotDocument;
      cancelled_orders: number;
      placed_buys: number;
      placed_sells: number;
      new_center_usd: string;
    }>(`/api/v1/bots/${botId}/refresh-orders`, { method: "POST" }),
  cancelBot: (botId: string, closePositionsAtMarket = false) =>
    apiFetch<{ bot: import("./types").BotDocument }>(`/api/v1/bots/${botId}/cancel`, {
      method: "POST",
      body: JSON.stringify({ close_positions_at_market: closePositionsAtMarket }),
    }),
  stopBot: (botId: string, closePositionsAtMarket = false) =>
    apiFetch<{ bot: import("./types").BotDocument }>(`/api/v1/bots/${botId}/stop`, {
      method: "POST",
      body: JSON.stringify({ close_positions_at_market: closePositionsAtMarket }),
    }),
  deleteBot: (botId: string, purgeHistory = false) =>
    apiFetch<{ deleted: boolean; bot_id: string }>(
      `/api/v1/bots/${botId}?purge_history=${purgeHistory}`,
      { method: "DELETE" }
    ),
  cancelExchangeOrder: (botId: string, orderId: string) =>
    apiFetch<{ cancelled_order_id: string; bot: import("./types").BotDocument }>(
      `/api/v1/bots/${botId}/exchange-orders/${orderId}`,
      { method: "DELETE" }
    ),

  getTradesHistory: (
    botId?: string,
    environment = "INDIA_MAINNET",
    opts?: { symbol?: string; startTs?: string; endTs?: string }
  ) => {
    const q = new URLSearchParams();
    if (botId) q.set("bot_id", botId);
    if (environment) q.set("environment", environment);
    if (opts?.symbol) q.set("symbol", opts.symbol);
    if (opts?.startTs) q.set("start_ts", opts.startTs);
    if (opts?.endTs) q.set("end_ts", opts.endTs);
    const qs = q.toString();
    return apiFetch<{
      source?: string;
      trades: import("./types").TradeFillItem[];
      orders_history?: import("./types").OrderHistoryItem[];
      pnl_ledger: import("./types").PnlLedgerItem[];
    }>(`/api/v1/trades/history${qs ? `?${qs}` : ""}`);
  },
  getCredentials: () =>
    apiFetch<{ active_environment: string; profiles: Record<string, unknown>[] }>(
      "/api/v1/settings/credentials"
    ),
  updateCredentials: (payload: Record<string, unknown>) =>
    apiFetch<Record<string, unknown>>("/api/v1/settings/credentials", {
      method: "PUT",
      body: JSON.stringify({ ...payload, environment: "INDIA_MAINNET", set_active: true }),
    }),
  testConnection: (creds?: { api_key?: string; api_secret?: string }) =>
    apiFetch<Record<string, unknown>>("/api/v1/settings/test-connection?environment=INDIA_MAINNET", {
      method: "POST",
      ...(creds?.api_key && creds?.api_secret
        ? { body: JSON.stringify({ environment: "INDIA_MAINNET", ...creds }) }
        : {}),
    }),

  registerAccount: (payload: {
    email: string;
    password: string;
    display_name?: string;
    invite_code: string;
  }) =>
    apiFetch<import("./types").AuthSessionResponse>("/api/v1/auth/register", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  loginAccount: (payload: { email: string; password: string }) =>
    apiFetch<import("./types").AuthSessionResponse>("/api/v1/auth/login", {
      method: "POST",
      body: JSON.stringify(payload),
    }),
  getMe: () => apiFetch<import("./types").AuthMeResponse>("/api/v1/auth/me"),
  getAdminInviteCode: () => apiFetch<import("./types").AdminInviteInfo>("/api/v1/auth/admin/invite-code"),
  setAdminInviteCode: (inviteCode: string) =>
    apiFetch<{ status: string } & import("./types").AdminInviteInfo>("/api/v1/auth/admin/invite-code", {
      method: "PUT",
      body: JSON.stringify({ invite_code: inviteCode }),
    }),
  getAdminUsers: () =>
    apiFetch<{ users: import("./types").AdminUserSummary[]; count: number }>("/api/v1/auth/admin/users"),
  setAdminUserStatus: (userId: string, disabled: boolean) =>
    apiFetch<{ status: string; user: import("./types").AuthUser }>(`/api/v1/auth/admin/users/${userId}/status`, {
      method: "PUT",
      body: JSON.stringify({ disabled }),
    }),
};
