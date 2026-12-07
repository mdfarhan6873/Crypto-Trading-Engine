"use client";

import { useCallback, useEffect, useState } from "react";
import {
  Activity,
  BarChart3,
  CheckCircle2,
  Coins,
  Download,
  KeyRound,
  Lock,
  Pause,
  Play,
  RefreshCw,
  ShieldCheck,
  X,
} from "lucide-react";
import { downloadTradesCsv, engineApi } from "@/lib/api";
import { formatInr, formatUsdSmart } from "@/lib/envMeta";
import type { AccountOverview, BotDocument, PnlLedgerItem, TradeFillItem } from "@/lib/types";

type HeaderDrawer = "none" | "api" | "holdings" | "ledger" | "diagnostics";

interface Props {
  health: Record<string, unknown> | null;
  account: AccountOverview | null;
  bots: BotDocument[];
  credInfo: Record<string, unknown> | null;
  loading: boolean;
  showHoldings: boolean;
  authRequired?: boolean;
  onToggleHoldings: () => void;
  onRefresh: () => void;
  onPauseAll: () => void;
  onResumeAll: () => void;
  onAttachCoin: (symbol: string) => void;
  onLockEngine?: () => void;
}

export function LiveSystemHeader({
  health,
  account,
  bots,
  credInfo,
  loading,
  showHoldings,
  authRequired = false,
  onToggleHoldings,
  onRefresh,
  onPauseAll,
  onResumeAll,
  onAttachCoin,
  onLockEngine,
}: Props) {
  const [activeDrawer, setActiveDrawer] = useState<HeaderDrawer>("none");

  // Live API key drawer state
  const [apiKey, setApiKey] = useState("");
  const [apiSecret, setApiSecret] = useState("");
  const [apiBusy, setApiBusy] = useState(false);
  const [apiMsg, setApiMsg] = useState<string | null>(null);
  const [apiErr, setApiErr] = useState<string | null>(null);

  // Account-wide ledger drawer state (replaces /trades page)
  const [ledgerLoading, setLedgerLoading] = useState(false);
  const [ledgerErr, setLedgerErr] = useState<string | null>(null);
  const [ledgerTab, setLedgerTab] = useState<"fills" | "pnl">("fills");
  const [trades, setTrades] = useState<TradeFillItem[]>([]);
  const [pnlLedger, setPnlLedger] = useState<PnlLedgerItem[]>([]);

  // System diagnostics drawer state (replaces /health page)
  const [diagLoading, setDiagLoading] = useState(false);
  const [diagErr, setDiagErr] = useState<string | null>(null);
  const [diagTab, setDiagTab] = useState<"all" | "redis" | "delta" | "quotes" | "bots" | "audit" | "events">("all");
  const [diagData, setDiagData] = useState<Record<string, unknown> | null>(null);
  const [auditLogs, setAuditLogs] = useState<Record<string, unknown>[]>([]);

  // Keep parent showHoldings prop synced if user clicks Attach from parent
  useEffect(() => {
    if (showHoldings) {
      setActiveDrawer("holdings");
    } else if (activeDrawer === "holdings") {
      setActiveDrawer("none");
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [showHoldings]);

  const toggleDrawer = (target: Exclude<HeaderDrawer, "none">) => {
    if (target === "holdings") {
      onToggleHoldings();
      return;
    }
    if (showHoldings) {
      onToggleHoldings();
    }
    setActiveDrawer((curr) => (curr === target ? "none" : target));
  };

  const loadLedger = useCallback(async () => {
    setLedgerLoading(true);
    setLedgerErr(null);
    try {
      const res = await engineApi.getTradesHistory(undefined, "INDIA_MAINNET");
      setTrades(res.trades || []);
      setPnlLedger(res.pnl_ledger || []);
    } catch (err) {
      setLedgerErr(err instanceof Error ? err.message : "Failed to load account ledger");
    } finally {
      setLedgerLoading(false);
    }
  }, []);

  const loadDiagnostics = useCallback(async () => {
    setDiagLoading(true);
    setDiagErr(null);
    try {
      const [d, a] = await Promise.all([engineApi.getDiagnostics(), engineApi.getAuditLogs()]);
      setDiagData(d);
      setAuditLogs(a.items || []);
    } catch (err) {
      setDiagErr(err instanceof Error ? err.message : "Failed to load diagnostics");
    } finally {
      setDiagLoading(false);
    }
  }, []);

  useEffect(() => {
    if (activeDrawer === "ledger") {
      loadLedger();
    } else if (activeDrawer === "diagnostics") {
      loadDiagnostics();
    }
  }, [activeDrawer, loadLedger, loadDiagnostics]);

  const isLoadingHealth = health === null;
  const isOffline = health?.status === "offline";
  const redis = (health?.redis as Record<string, unknown> | undefined) || {};
  const redisOk = Boolean(redis.connected);
  const redisLatency = redis.latency_ms != null ? `${String(redis.latency_ms)}ms` : "";
  const wsHealth = (health?.delta_ws as Record<string, unknown> | undefined) || {};
  const pubWsOk = Boolean(wsHealth.public_connected);
  const privWsOk = Boolean(wsHealth.private_connected);
  const hasLeader = Boolean(health?.leader_lock);
  const uptimeSec = Number(health?.uptime_seconds || 0);
  const uptimeLabel =
    uptimeSec >= 3600
      ? `${Math.floor(uptimeSec / 3600)}h ${Math.floor((uptimeSec % 3600) / 60)}m`
      : `${Math.floor(uptimeSec / 60)}m ${uptimeSec % 60}s`;
  const rateRem = health?.rate_limit_remaining;

  const wallet = account?.wallet;
  const holdings = account?.holdings || [];

  const hasApiCreds = Boolean(credInfo?.has_credentials);
  const maskedKey = String(credInfo?.api_key_masked || (hasApiCreds ? "API Key Configured" : "Not Set"));

  const totalRealized = bots.reduce((acc, b) => acc + Number(b.stats_inr.net_realized_pnl_inr || 0), 0);
  const overallRealized = bots.length > 0 ? totalRealized : Number(account?.overall_realized_pnl_inr ?? 0);
  const realized24h = account?.realized_24h_pnl_inr !== undefined ? Number(account.realized_24h_pnl_inr) : null;
  const realized24hTrades = account?.realized_24h_trades_count ?? 0;
  const totalOpenLots = bots.reduce((acc, b) => acc + Number(b.stats_inr.open_lots_count || 0), 0);
  const activeBotsCount = bots.filter((b) => b.status !== "STOPPED").length;

  const handleSaveApiKey = async () => {
    if (!apiKey.trim() || !apiSecret.trim()) {
      setApiErr("Both API Key and API Secret are required.");
      return;
    }
    setApiBusy(true);
    setApiMsg(null);
    setApiErr(null);
    try {
      await engineApi.updateCredentials({
        environment: "INDIA_MAINNET",
        api_key: apiKey.trim(),
        api_secret: apiSecret.trim(),
        set_active: true,
      });
      const test = await engineApi.testConnection();
      setApiKey("");
      setApiSecret("");
      setApiMsg(`Live Delta Key verified! Free INR: ₹${String(test.available_inr || "0")}`);
      onRefresh();
    } catch (err) {
      setApiErr(err instanceof Error ? err.message : "Failed to verify Delta Live API Key");
    } finally {
      setApiBusy(false);
    }
  };

  const handleTestOnly = async () => {
    setApiBusy(true);
    setApiMsg(null);
    setApiErr(null);
    try {
      const test = await engineApi.testConnection();
      setApiMsg(
        `Verified! Live Wallet Free: ₹${String(test.available_inr || "0")} / Equity: ₹${String(test.total_inr || "0")}`
      );
      onRefresh();
    } catch (err) {
      setApiErr(err instanceof Error ? err.message : "Connection test failed");
    } finally {
      setApiBusy(false);
    }
  };

  const fmtTime = (val: unknown) => {
    if (!val) return "—";
    const d = new Date(String(val));
    return Number.isNaN(d.getTime()) ? String(val) : d.toLocaleString("en-IN");
  };

  const diagPayload =
    diagTab === "redis"
      ? diagData?.redis
      : diagTab === "delta"
      ? diagData?.delta_exchange
      : diagTab === "quotes"
      ? diagData?.live_quotes
      : diagTab === "bots"
      ? diagData?.bots_summary
      : diagTab === "audit"
      ? auditLogs
      : diagTab === "events"
      ? diagData?.recent_system_events
      : diagData;

  return (
    <header className="overflow-hidden rounded-xl border border-slate-200 bg-white">
      {/* Row 1: Dark Quant Terminal Control Strip */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 bg-slate-900 px-3.5 py-2.5 text-slate-100 sm:px-4">
        <div className="flex flex-wrap items-center gap-2">
          <div className="flex items-center gap-1.5 pr-1">
            <ShieldCheck className="h-4 w-4 text-emerald-400" />
            <span className="text-sm font-bold tracking-wide text-white">Bot_1 QUANT</span>
            <span className="inline-flex items-center gap-1 rounded border border-emerald-500/40 bg-emerald-500/20 px-2 py-0.5 text-[10px] font-bold text-emerald-300">
              <span className={`h-1.5 w-1.5 rounded-full ${isOffline ? "bg-red-400" : "bg-emerald-400"}`} />
              DELTA INDIA LIVE
            </span>
          </div>

          <span
            className={`rounded border px-2 py-0.5 font-mono-num text-[11px] font-medium ${
              isLoadingHealth
                ? "border-slate-700 bg-slate-800 text-slate-400"
                : isOffline
                ? "border-red-500/40 bg-red-500/20 text-red-300"
                : redisOk
                ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-300"
                : "border-amber-500/40 bg-amber-500/15 text-amber-300"
            }`}
          >
            {isOffline
              ? "Engine Offline (Port 8001)"
              : `Redis: ${isLoadingHealth ? "..." : redisOk ? `OK ${redisLatency}` : "Memory Fallback"}`}
          </span>

          {!isOffline && (
            <>
              <span
                title={typeof wsHealth.last_error === "string" && wsHealth.last_error ? wsHealth.last_error : "Delta Exchange Live WebSocket"}
                className={`rounded border px-2 py-0.5 font-mono-num text-[11px] font-medium ${
                  pubWsOk && privWsOk
                    ? "border-emerald-500/40 bg-emerald-500/15 text-emerald-300"
                    : pubWsOk
                    ? "border-blue-500/40 bg-blue-500/15 text-blue-300"
                    : "border-amber-500/40 bg-amber-500/15 text-amber-300"
                }`}
              >
                WS: {pubWsOk ? "Pub Live" : "Pub Off"} · {privWsOk ? "Priv Auth" : "Priv Off"}
              </span>

              <span className="hidden rounded border border-slate-700 bg-slate-800 px-2 py-0.5 font-mono-num text-[11px] text-slate-300 md:inline-block">
                {hasLeader ? "Leader Active" : "Standby"} · {uptimeLabel}
                {rateRem != null ? ` · Quota ${String(rateRem)}` : ""}
              </span>
            </>
          )}

          <button
            onClick={() => toggleDrawer("api")}
            className={`flex items-center gap-1 rounded border px-2.5 py-0.5 text-[11px] font-semibold transition-colors ${
              activeDrawer === "api"
                ? "border-blue-400 bg-blue-600 text-white"
                : account?.wallet_connected
                ? "border-blue-400/50 bg-blue-500/20 text-blue-200 hover:bg-blue-500/30"
                : "border-red-400/50 bg-red-500/20 text-red-200 hover:bg-red-500/30"
            }`}
          >
            <KeyRound className="h-3 w-3" />
            {account?.wallet_connected ? `Live Key (${maskedKey})` : "Connect Delta API Key"}
          </button>
        </div>

        <div className="flex flex-wrap items-center gap-1.5 text-xs">
          <button
            onClick={() => toggleDrawer("holdings")}
            className={`flex items-center gap-1 rounded border px-2.5 py-1 font-medium transition-colors ${
              activeDrawer === "holdings"
                ? "border-blue-400 bg-blue-600 text-white"
                : "border-slate-700 bg-slate-800 text-slate-200 hover:bg-slate-700"
            }`}
          >
            <Coins className="h-3.5 w-3.5 text-blue-400" /> Holdings ({holdings.length})
          </button>
          <button
            onClick={() => toggleDrawer("ledger")}
            className={`flex items-center gap-1 rounded border px-2.5 py-1 font-medium transition-colors ${
              activeDrawer === "ledger"
                ? "border-blue-400 bg-blue-600 text-white"
                : "border-slate-700 bg-slate-800 text-slate-200 hover:bg-slate-700"
            }`}
          >
            <BarChart3 className="h-3.5 w-3.5 text-emerald-400" /> Ledger & CSV
          </button>
          <button
            onClick={() => toggleDrawer("diagnostics")}
            className={`flex items-center gap-1 rounded border px-2.5 py-1 font-medium transition-colors ${
              activeDrawer === "diagnostics"
                ? "border-blue-400 bg-blue-600 text-white"
                : "border-slate-700 bg-slate-800 text-slate-200 hover:bg-slate-700"
            }`}
          >
            <Activity className="h-3.5 w-3.5 text-slate-300" /> Health JSON
          </button>
          <button
            onClick={onPauseAll}
            disabled={isOffline || bots.length === 0}
            className="flex items-center gap-1 rounded border border-slate-700 bg-slate-800 px-2.5 py-1 font-medium text-amber-300 hover:bg-slate-700 disabled:opacity-40"
          >
            <Pause className="h-3 w-3" /> Pause All
          </button>
          <button
            onClick={onResumeAll}
            disabled={isOffline || bots.length === 0}
            className="flex items-center gap-1 rounded border border-slate-700 bg-slate-800 px-2.5 py-1 font-medium text-emerald-300 hover:bg-slate-700 disabled:opacity-40"
          >
            <Play className="h-3 w-3" /> Resume All
          </button>
          <button
            onClick={onRefresh}
            className="flex items-center gap-1 rounded border border-slate-700 bg-slate-800 px-2.5 py-1 font-medium text-slate-200 hover:bg-slate-700"
          >
            <RefreshCw className={`h-3 w-3 ${loading ? "animate-spin" : ""}`} /> Sync
          </button>
          {authRequired && onLockEngine && (
            <button
              onClick={onLockEngine}
              title="Lock Dashboard Session"
              className="flex items-center gap-1 rounded border border-amber-500/40 bg-amber-500/15 px-2.5 py-1 font-medium text-amber-200 hover:bg-amber-500/25"
            >
              <Lock className="h-3 w-3" /> Lock
            </button>
          )}
        </div>
      </div>

      {/* Row 2: Live Account Balance, Equity, Margin, uPnL, Bots, Realized Profit */}
      <div className="grid grid-cols-2 gap-3 p-3.5 sm:grid-cols-3 sm:px-4 lg:grid-cols-6">
        <div>
          <div className="text-[11px] text-slate-500">Live Free Balance</div>
          <div className="font-mono-num text-base font-bold text-emerald-700">
            {wallet ? formatInr(wallet.available_inr) : "—"}
          </div>
          <div className="font-mono-num text-[10px] text-slate-500">
            {wallet ? `$${wallet.available_usd}` : isOffline ? "Engine offline" : account?.error || "Syncing..."}
          </div>
        </div>

        <div>
          <div className="text-[11px] text-slate-500">Total Account Equity</div>
          <div className="font-mono-num text-base font-bold text-slate-900">
            {wallet ? formatInr(wallet.total_inr) : "—"}
          </div>
          <div className="font-mono-num text-[10px] text-slate-500">
            {wallet ? `$${wallet.total_usd}` : ""}
          </div>
        </div>

        <div>
          <div className="text-[11px] text-slate-500">Position Margin Used</div>
          <div className="font-mono-num text-base font-semibold text-slate-900">
            {wallet ? formatInr(wallet.used_margin_inr) : "—"}
          </div>
          <div className="font-mono-num text-[10px] text-slate-500">
            {holdings.length} coins held on Delta
          </div>
        </div>

        <div>
          <div className="text-[11px] text-slate-500">Live Account uPnL</div>
          <div
            className={`font-mono-num text-base font-bold ${
              Number(wallet?.unrealized_pnl_inr || 0) >= 0 ? "text-emerald-700" : "text-red-700"
            }`}
          >
            {wallet ? formatInr(wallet.unrealized_pnl_inr, true) : "—"}
          </div>
          <div className="text-[10px] text-slate-500">Across open positions</div>
        </div>

        <div>
          <div className="text-[11px] text-slate-500">Live Bots Running</div>
          <div className="font-mono-num text-base font-semibold text-slate-900">
            {activeBotsCount} <span className="text-xs font-normal text-slate-500">/ {bots.length} total</span>
          </div>
          <div className="font-mono-num text-[10px] text-slate-500">{totalOpenLots} virtual lots</div>
        </div>

        <div>
          <div className="text-[11px] text-slate-500">Bot Net Realized Profit</div>
          <div className="flex flex-wrap items-baseline gap-1.5">
            <span
              className={`font-mono-num text-base font-bold ${
                overallRealized >= 0 ? "text-emerald-700" : "text-red-700"
              }`}
            >
              {formatInr(overallRealized, true)}
            </span>
            <span className="text-[10px] font-medium text-slate-400">Overall</span>
          </div>
          <div className="mt-0.5 flex flex-wrap items-center gap-1 font-mono-num text-[11px]">
            <span className="text-slate-500">24h:</span>
            <span
              className={`font-semibold ${
                realized24h === null
                  ? "text-slate-500"
                  : realized24h >= 0
                  ? "text-emerald-700"
                  : "text-red-700"
              }`}
            >
              {realized24h !== null ? formatInr(realized24h, true) : "—"}
            </span>
            <span className="text-[10px] text-slate-400">
              {realized24hTrades > 0 ? `(${realized24hTrades} closes)` : "After fees + GST"}
            </span>
          </div>
        </div>
      </div>

      {/* Inline Drawer 1: Live Delta India API Key Configuration */}
      {activeDrawer === "api" && (
        <div className="mx-3.5 mb-3.5 rounded-lg border border-blue-200 bg-blue-50/40 p-3 text-xs sm:mx-4">
          <div className="mb-2 flex items-center justify-between">
            <div>
              <span className="font-semibold text-slate-900">
                Delta Exchange India LIVE API Key (<code>https://api.india.delta.exchange</code>)
              </span>
              <span className="ml-2 rounded border border-emerald-200 bg-white px-2 py-0.5 text-[10px] font-bold text-emerald-700">
                {hasApiCreds ? `Key: ${maskedKey}` : "No Key Configured"}
              </span>
            </div>
            <button onClick={() => setActiveDrawer("none")} className="text-slate-500 hover:text-slate-800">
              <X className="h-4 w-4" />
            </button>
          </div>
          <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
            <input
              type="password"
              placeholder="Paste Delta India Live API Key"
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              className="rounded-md border border-slate-300 bg-white px-2.5 py-1.5 font-mono-num text-slate-900"
            />
            <input
              type="password"
              placeholder="Paste Delta India Live API Secret"
              value={apiSecret}
              onChange={(e) => setApiSecret(e.target.value)}
              className="rounded-md border border-slate-300 bg-white px-2.5 py-1.5 font-mono-num text-slate-900"
            />
            <div className="flex flex-wrap gap-2">
              <button
                onClick={handleSaveApiKey}
                disabled={apiBusy || !apiKey || !apiSecret}
                className="rounded-md border border-emerald-600 bg-emerald-600 px-3 py-1.5 font-semibold text-white hover:bg-emerald-700 disabled:opacity-50"
              >
                {apiBusy ? "Connecting..." : "Encrypt & Connect"}
              </button>
              <button
                onClick={handleTestOnly}
                disabled={apiBusy}
                className="rounded-md border border-slate-300 bg-white px-3 py-1.5 font-medium text-slate-700 hover:bg-slate-50"
              >
                Test Connection
              </button>
            </div>
          </div>
          {apiMsg && (
            <div className="mt-2 flex items-center gap-1 text-[11px] font-medium text-emerald-700">
              <CheckCircle2 className="h-3.5 w-3.5" /> {apiMsg}
            </div>
          )}
          {apiErr && <div className="mt-2 text-[11px] font-medium text-red-700">{apiErr}</div>}
        </div>
      )}

      {/* Inline Drawer 2: Delta Open Holdings */}
      {activeDrawer === "holdings" && (
        <div className="mx-3.5 mb-3.5 overflow-auto rounded-lg border border-slate-200 bg-slate-50 p-3 sm:mx-4">
          <div className="mb-2 flex items-center justify-between text-xs">
            <span className="font-semibold text-slate-800">
              Open Futures Positions on Delta Exchange India ({holdings.length} Coins)
            </span>
            <button onClick={() => onToggleHoldings()} className="text-slate-500 hover:text-slate-800">
              <X className="h-4 w-4" />
            </button>
          </div>
          {holdings.length === 0 ? (
            <div className="rounded border border-slate-200 bg-white py-4 text-center text-xs text-slate-500">
              No open futures positions on Delta Exchange India right now.
            </div>
          ) : (
            <table className="w-full text-left text-xs">
              <thead className="border-b border-slate-200 text-[10px] text-slate-500">
                <tr>
                  <th className="py-1.5 pr-2">Coin</th>
                  <th className="py-1.5 pr-2">Qty</th>
                  <th className="py-1.5 pr-2">Entry</th>
                  <th className="py-1.5 pr-2">Mark</th>
                  <th className="py-1.5 pr-2">Margin (₹)</th>
                  <th className="py-1.5 pr-2">uPnL (₹)</th>
                  <th className="py-1.5 pr-2">Delta Orders</th>
                  <th className="py-1.5">Action</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-200/70 font-mono-num text-[11px]">
                {holdings.map((h) => (
                  <tr key={h.symbol}>
                    <td className="py-1.5 pr-2 font-semibold text-slate-900">{h.symbol}</td>
                    <td className="py-1.5 pr-2 text-blue-700">+{h.size}</td>
                    <td className="py-1.5 pr-2">{formatUsdSmart(h.entry_price_usd)}</td>
                    <td className="py-1.5 pr-2">{formatUsdSmart(h.mark_price_usd)}</td>
                    <td className="py-1.5 pr-2">{formatInr(h.margin_inr)}</td>
                    <td
                      className={`py-1.5 pr-2 font-semibold ${
                        Number(h.unrealized_pnl_inr) >= 0 ? "text-emerald-700" : "text-red-700"
                      }`}
                    >
                      {formatInr(h.unrealized_pnl_inr, true)}
                    </td>
                    <td className="py-1.5 pr-2 font-sans text-[10px] text-slate-600">
                      {h.external_ro_sell_qty > 0
                        ? `⚠ ${h.external_ro_sell_qty} manual TP/SL lock`
                        : h.open_orders_count > 0
                        ? `${h.open_orders_count} open`
                        : "Clear"}
                    </td>
                    <td className="py-1.5 font-sans">
                      {h.managed_bot_id ? (
                        <span className="rounded border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-[10px] font-semibold text-emerald-700">
                          Managed
                        </span>
                      ) : (
                        <button
                          onClick={() => onAttachCoin(h.symbol)}
                          className="rounded border border-blue-200 bg-blue-50 px-2.5 py-0.5 text-[10px] font-semibold text-blue-700 hover:bg-blue-100"
                        >
                          Attach Bot →
                        </button>
                      )}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}

      {/* Inline Drawer 3: Account-Wide Trade Executions & INR Profit Ledger */}
      {activeDrawer === "ledger" && (
        <div className="mx-3.5 mb-3.5 rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs sm:mx-4">
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <span className="font-semibold text-slate-900">Account Trade Executions & INR Profit Ledger</span>
              <div className="flex gap-1 text-[11px]">
                <button
                  onClick={() => setLedgerTab("fills")}
                  className={`rounded border px-2 py-0.5 font-medium ${
                    ledgerTab === "fills"
                      ? "border-slate-900 bg-slate-900 text-white"
                      : "border-slate-200 bg-white text-slate-600"
                  }`}
                >
                  Fills ({trades.length})
                </button>
                <button
                  onClick={() => setLedgerTab("pnl")}
                  className={`rounded border px-2 py-0.5 font-medium ${
                    ledgerTab === "pnl"
                      ? "border-slate-900 bg-slate-900 text-white"
                      : "border-slate-200 bg-white text-slate-600"
                  }`}
                >
                  Realized INR ({pnlLedger.length})
                </button>
              </div>
            </div>
            <div className="flex items-center gap-2">
              <button
                type="button"
                onClick={() =>
                  void downloadTradesCsv({ environment: "INDIA_MAINNET" }).catch((err) =>
                    setLedgerErr(err instanceof Error ? err.message : "Failed to export CSV")
                  )
                }
                className="flex items-center gap-1 rounded border border-blue-200 bg-blue-50 px-2.5 py-1 text-[11px] font-semibold text-blue-700 hover:bg-blue-100"
              >
                <Download className="h-3 w-3" /> Export CSV
              </button>
              <button
                onClick={loadLedger}
                className="flex items-center gap-1 rounded border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-600 hover:bg-slate-50"
              >
                <RefreshCw className={`h-3 w-3 ${ledgerLoading ? "animate-spin" : ""}`} /> Refresh
              </button>
              <button onClick={() => setActiveDrawer("none")} className="text-slate-500 hover:text-slate-800">
                <X className="h-4 w-4" />
              </button>
            </div>
          </div>

          {ledgerErr && (
            <div className="mb-2 rounded border border-red-200 bg-red-50 px-2.5 py-1.5 text-[11px] text-red-700">
              {ledgerErr}
            </div>
          )}

          <div className="max-h-72 overflow-auto rounded border border-slate-200 bg-white p-2">
            {ledgerLoading ? (
              <div className="py-6 text-center text-slate-500">Loading live fills & INR profits...</div>
            ) : ledgerTab === "fills" ? (
              trades.length === 0 ? (
                <div className="py-6 text-center text-slate-500">No live execution fills recorded yet.</div>
              ) : (
                <table className="w-full text-left font-mono-num text-[11px]">
                  <thead className="border-b border-slate-200 font-sans text-[10px] text-slate-500">
                    <tr>
                      <th className="py-1.5 pr-2">Coin</th>
                      <th className="py-1.5 pr-2">Side</th>
                      <th className="py-1.5 pr-2">Price ($)</th>
                      <th className="py-1.5 pr-2">Qty</th>
                      <th className="py-1.5 pr-2">Role</th>
                      <th className="py-1.5 pr-2">Fee + 18% GST</th>
                      <th className="py-1.5">Timestamp</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100">
                    {trades.slice(0, 100).map((t, i) => (
                      <tr key={`${t.fill_id}_${i}`}>
                        <td className="py-1.5 pr-2 font-semibold">{t.symbol}</td>
                        <td className={`py-1.5 pr-2 font-semibold ${t.side === "buy" ? "text-emerald-700" : "text-amber-700"}`}>
                          {t.side.toUpperCase()}
                        </td>
                        <td className="py-1.5 pr-2">{formatUsdSmart(t.price_usd)}</td>
                        <td className="py-1.5 pr-2">{t.size}</td>
                        <td className="py-1.5 pr-2 text-slate-600">{t.role}</td>
                        <td className="py-1.5 pr-2">
                          {formatInr(t.fee_inr)} + {formatInr(t.gst_inr)}
                        </td>
                        <td className="py-1.5 font-sans text-slate-500">{fmtTime(t.executed_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )
            ) : pnlLedger.length === 0 ? (
              <div className="py-6 text-center text-slate-500">No closed INR profit events recorded yet.</div>
            ) : (
              <table className="w-full text-left font-mono-num text-[11px]">
                <thead className="border-b border-slate-200 font-sans text-[10px] text-slate-500">
                  <tr>
                    <th className="py-1.5 pr-2">Coin</th>
                    <th className="py-1.5 pr-2">Event</th>
                    <th className="py-1.5 pr-2">Net Amount (₹)</th>
                    <th className="py-1.5">Recorded At</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {pnlLedger.slice(0, 100).map((p, i) => (
                    <tr key={`${p.event_id}_${i}`}>
                      <td className="py-1.5 pr-2 font-semibold">{p.symbol}</td>
                      <td className="py-1.5 pr-2">{p.event_type}</td>
                      <td
                        className={`py-1.5 pr-2 font-semibold ${
                          Number(p.net_amount_inr || 0) >= 0 ? "text-emerald-700" : "text-red-700"
                        }`}
                      >
                        {formatInr(p.net_amount_inr, true)}
                      </td>
                      <td className="py-1.5 font-sans text-slate-500">{fmtTime(p.recorded_at)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </div>
        </div>
      )}

      {/* Inline Drawer 4: System Health & Raw Diagnostics JSON */}
      {activeDrawer === "diagnostics" && (
        <div className="mx-3.5 mb-3.5 rounded-lg border border-slate-200 bg-slate-50 p-3 text-xs sm:mx-4">
          <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1">
              <span className="mr-1 font-semibold text-slate-900">System Health & Raw Diagnostics:</span>
              {(
                [
                  ["all", "Full JSON"],
                  ["redis", "Docker Redis"],
                  ["delta", "Delta WS/REST"],
                  ["quotes", "Quotes"],
                  ["bots", "Bots"],
                  ["audit", `Audit (${auditLogs.length})`],
                  ["events", "Events"],
                ] as const
              ).map(([key, label]) => (
                <button
                  key={key}
                  onClick={() => setDiagTab(key)}
                  className={`rounded border px-2 py-0.5 text-[11px] font-medium ${
                    diagTab === key
                      ? "border-slate-900 bg-slate-900 text-white"
                      : "border-slate-200 bg-white text-slate-600 hover:bg-slate-50"
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>
            <div className="flex items-center gap-2">
              <button
                onClick={loadDiagnostics}
                className="flex items-center gap-1 rounded border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-600 hover:bg-slate-50"
              >
                <RefreshCw className={`h-3 w-3 ${diagLoading ? "animate-spin" : ""}`} /> Refresh
              </button>
              <button onClick={() => setActiveDrawer("none")} className="text-slate-500 hover:text-slate-800">
                <X className="h-4 w-4" />
              </button>
            </div>
          </div>

          {diagErr && (
            <div className="mb-2 rounded border border-red-200 bg-red-50 px-2.5 py-1.5 text-[11px] text-red-700">
              {diagErr}
            </div>
          )}

          <pre className="max-h-72 overflow-auto rounded border border-slate-200 bg-white p-3 font-mono-num text-[11px] text-slate-800">
            {diagLoading && !diagData ? "Fetching live diagnostics..." : JSON.stringify(diagPayload ?? {}, null, 2)}
          </pre>
        </div>
      )}
    </header>
  );
}
