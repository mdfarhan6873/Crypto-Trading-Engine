"use client";

import { useCallback, useEffect, useState } from "react";
import { KeyRound, Lock, RefreshCw, Terminal } from "lucide-react";
import { BotWorkspaceCard } from "@/components/BotWorkspaceCard";
import { CreateBotPanel } from "@/components/CreateBotPanel";
import { FullscreenChartView } from "@/components/FullscreenChartView";
import { LiveSystemHeader } from "@/components/LiveSystemHeader";
import {
  ApiAuthError,
  clearEngineToken,
  engineApi,
  getEngineHttpUrl,
  getEngineToken,
  getStreamWsUrl,
  setEngineToken,
} from "@/lib/api";
import { formatInr, formatUsdSmart } from "@/lib/envMeta";
import type { AccountOverview, BotDocument, ExecutionPoint, MarketQuote, PositionLot } from "@/lib/types";

export default function LiveGridCommandCenterPage() {
  const [health, setHealth] = useState<Record<string, unknown> | null>(null);
  const [account, setAccount] = useState<AccountOverview | null>(null);
  const [credInfo, setCredInfo] = useState<Record<string, unknown> | null>(null);
  const [bots, setBots] = useState<BotDocument[]>([]);
  const [quotes, setQuotes] = useState<Record<string, MarketQuote>>({});
  const [initialLoading, setInitialLoading] = useState(true);
  const [syncing, setSyncing] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const [authRequired, setAuthRequired] = useState(false);
  const [authLocked, setAuthLocked] = useState(false);
  const [tokenInput, setTokenInput] = useState("");
  const [authError, setAuthError] = useState<string | null>(null);
  const [unlocking, setUnlocking] = useState(false);

  // Wireframe 3-View Navigation State:
  // View 1 (Default): expandedBotId=null, fullscreenData=null -> 2-col Grid (Bots stack + Create Bot)
  // View 2 (Expanded): expandedBotId=<id>, fullscreenData=null -> Full-width Bot Panel + Active Orders/History
  // View 3 (Fullscreen Chart): fullscreenData={...} -> Fullscreen Chart below Top System Header
  const [expandedBotId, setExpandedBotId] = useState<string | null>(null);
  const [fullscreenData, setFullscreenData] = useState<{
    botId: string;
    lots: PositionLot[];
    execPoints: ExecutionPoint[];
  } | null>(null);

  const [showHoldingsStrip, setShowHoldingsStrip] = useState(false);
  const [attachSelection, setAttachSelection] = useState<{ symbol: string; seq: number } | null>(null);

  const loadAll = useCallback(async (forceRefresh = false, silent = false) => {
    if (!silent) setSyncing(true);
    try {
      const hRes = await engineApi.getHealth();
      setHealth(hRes);
      const needsAuth = Boolean(hRes?.auth_required);
      setAuthRequired(needsAuth);
      if (needsAuth && Boolean(hRes?.locked)) {
        const savedToken = getEngineToken();
        if (savedToken) {
          clearEngineToken();
          setAuthError("Invalid or expired dashboard token — please re-enter DASHBOARD_AUTH_TOKEN.");
        }
        setAuthLocked(true);
        setBots([]);
        setAccount(null);
        setCredInfo(null);
        setError(null);
        return;
      }

      const [bRes, aRes, cRes] = await Promise.all([
        engineApi.listBots("INDIA_MAINNET"),
        engineApi.getAccountOverview(forceRefresh).catch((err) => {
          if (err instanceof ApiAuthError) throw err;
          return null;
        }),
        engineApi.getCredentials().catch((err) => {
          if (err instanceof ApiAuthError) throw err;
          return null;
        }),
      ]);
      setAuthLocked(false);
      setAuthError(null);
      setBots(bRes.bots || []);
      if (aRes) setAccount(aRes);
      if (cRes && Array.isArray(cRes.profiles) && cRes.profiles.length > 0) {
        setCredInfo(cRes.profiles[0]);
      }
      setError(null);
    } catch (err) {
      if (err instanceof ApiAuthError) {
        clearEngineToken();
        setAuthRequired(true);
        setAuthLocked(true);
        setAuthError(err.message || "Invalid or missing dashboard auth token");
        setError(null);
      } else {
        setError(err instanceof Error ? err.message : `Unable to connect to Python Engine at ${getEngineHttpUrl()}`);
      }
    } finally {
      setInitialLoading(false);
      setSyncing(false);
    }
  }, []);

  useEffect(() => {
    void loadAll(false, false);
  }, [loadAll]);

  useEffect(() => {
    if (initialLoading || (authRequired && authLocked)) {
      return;
    }
    let ws: WebSocket | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let disposed = false;

    const connectWs = () => {
      if (disposed) return;
      try {
        ws = new WebSocket(getStreamWsUrl());
        ws.onmessage = (ev) => {
          try {
            const msg = JSON.parse(ev.data);
            if (msg.event === "market_quote" && msg.data?.symbol) {
              setQuotes((prev) => ({ ...prev, [msg.data.symbol]: msg.data }));
            } else if (
              msg.event === "lot_added" ||
              msg.event === "lot_subtracted_profit" ||
              msg.event === "bot_status_changed"
            ) {
              loadAll(true, true);
            }
          } catch {
            // ignore malformed frames
          }
        };
        ws.onclose = () => {
          if (!disposed) {
            reconnectTimer = setTimeout(connectWs, 3000);
          }
        };
      } catch {
        // polling handles fallback
      }
    };

    connectWs();
    const poll = setInterval(() => loadAll(false, true), 10000);
    return () => {
      disposed = true;
      clearInterval(poll);
      if (reconnectTimer) clearTimeout(reconnectTimer);
      if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
        ws.close();
      }
    };
  }, [loadAll, initialLoading, authRequired, authLocked]);

  const handleUnlockEngine = async (e: React.FormEvent) => {
    e.preventDefault();
    const cleaned = tokenInput.trim();
    if (!cleaned) {
      setAuthError("Please enter your DASHBOARD_AUTH_TOKEN.");
      return;
    }
    setUnlocking(true);
    setAuthError(null);
    setEngineToken(cleaned);
    await loadAll(true, false);
    setUnlocking(false);
  };

  const handleLockEngine = () => {
    clearEngineToken();
    setAuthLocked(true);
    setBots([]);
    setAccount(null);
    setCredInfo(null);
    setTokenInput("");
    setAuthError(null);
  };

  const handlePauseAll = async () => {
    try {
      await Promise.all(
        bots
          .filter((b) => b.status !== "PAUSED" && b.status !== "STOPPED" && b.status !== "CONTRACT_SIZE_HALTED")
          .map((b) => engineApi.pauseBot(b.bot_id))
      );
      await loadAll(true, false);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to pause bots");
    }
  };

  const handleResumeAll = async () => {
    try {
      await Promise.all(bots.filter((b) => b.status === "PAUSED").map((b) => engineApi.resumeBot(b.bot_id)));
      await loadAll(true, false);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to resume bots");
    }
  };

  const handleAttachCoin = (sym: string) => {
    setFullscreenData(null);
    setExpandedBotId(null);
    setAttachSelection((prev) => ({ symbol: sym, seq: (prev?.seq || 0) + 1 }));
    setShowHoldingsStrip(false);
  };

  const expandedBot = expandedBotId ? bots.find((b) => b.bot_id === expandedBotId) || null : null;
  const fullscreenBot = fullscreenData ? bots.find((b) => b.bot_id === fullscreenData.botId) || null : null;
  const holdings = account?.holdings || [];

  if (authRequired && authLocked) {
    return (
      <div className="mx-auto mt-14 max-w-md rounded-2xl border border-slate-200 bg-white p-6 shadow-sm">
        <div className="flex items-center gap-2.5 text-slate-900">
          <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-slate-900 text-amber-400">
            <Lock className="h-5 w-5" />
          </div>
          <div>
            <h1 className="text-base font-bold">Delta Live Engine Locked</h1>
            <p className="text-xs text-slate-500">
              Engine connected at <code className="font-mono-num text-slate-700">{getEngineHttpUrl()}</code>
            </p>
          </div>
        </div>

        <form onSubmit={handleUnlockEngine} className="mt-5 space-y-3">
          <div>
            <label className="mb-1 block text-xs font-semibold text-slate-700">
              Dashboard Auth Token (<code className="font-mono-num">DASHBOARD_AUTH_TOKEN</code>)
            </label>
            <div className="relative">
              <KeyRound className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-slate-400" />
              <input
                type="password"
                value={tokenInput}
                onChange={(e) => setTokenInput(e.target.value)}
                placeholder="Paste your engine bearer token..."
                autoFocus
                className="w-full rounded-lg border border-slate-300 bg-slate-50 py-2 pl-9 pr-3 font-mono-num text-xs text-slate-900 focus:border-blue-500 focus:bg-white focus:outline-none"
              />
            </div>
          </div>

          {authError && (
            <div className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs font-medium text-red-700">
              {authError}
            </div>
          )}

          <button
            type="submit"
            disabled={unlocking}
            className="flex w-full items-center justify-center gap-2 rounded-lg bg-slate-900 px-4 py-2 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-60"
          >
            <Lock className="h-3.5 w-3.5" />
            {unlocking ? "Verifying Token..." : "Unlock Live Dashboard"}
          </button>
        </form>

        <p className="mt-4 text-[11px] leading-relaxed text-slate-500">
          Your bots continue running 24/7 on the VPS Engine even while this browser UI is locked.
        </p>
      </div>
    );
  }

  return (
    <div className="space-y-3.5">
      {/* Shared Top System Panel Across All 3 Wireframe Views */}
      <LiveSystemHeader
        health={health}
        account={account}
        bots={bots}
        credInfo={credInfo}
        loading={syncing}
        showHoldings={showHoldingsStrip}
        authRequired={authRequired}
        onToggleHoldings={() => setShowHoldingsStrip((s) => !s)}
        onRefresh={() => loadAll(true, false)}
        onPauseAll={handlePauseAll}
        onResumeAll={handleResumeAll}
        onAttachCoin={handleAttachCoin}
        onLockEngine={handleLockEngine}
      />

      {error && (
        <div className="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-red-200 bg-red-50 px-4 py-2.5 text-xs text-red-700">
          <div>
            <strong>{error}</strong> — Ensure the Python Engine is running at{" "}
            <code className="rounded bg-white px-1.5 py-0.5 font-mono-num text-[11px] text-red-900">
              {getEngineHttpUrl()}
            </code>
          </div>
          <button
            onClick={() => loadAll(true, false)}
            className="flex items-center gap-1 rounded-md border border-red-300 bg-white px-2.5 py-1 text-[11px] font-semibold text-red-700 hover:bg-red-100"
          >
            <RefreshCw className="h-3 w-3" /> Retry Connection
          </button>
        </div>
      )}

      {/* VIEW 3: Fullscreen Chart View (Header remains visible above; Close returns to View 2) */}
      {fullscreenBot && fullscreenData ? (
        <FullscreenChartView
          bot={fullscreenBot}
          liveQuote={quotes[fullscreenBot.symbol]}
          openLots={fullscreenData.lots}
          executionPoints={fullscreenData.execPoints}
          onClose={() => setFullscreenData(null)}
        />
      ) : expandedBot ? (
        /* VIEW 2: Full-Width Expanded Bot Panel (Collapse returns to View 1; Full Screen opens View 3) */
        <BotWorkspaceCard
          bot={expandedBot}
          liveQuote={quotes[expandedBot.symbol]}
          isExpanded={true}
          onExpand={() => setExpandedBotId(expandedBot.bot_id)}
          onCollapse={() => setExpandedBotId(null)}
          onOpenFullscreen={(lots, execPoints) =>
            setFullscreenData({ botId: expandedBot.bot_id, lots, execPoints })
          }
          onBotUpdated={() => loadAll(true, true)}
        />
      ) : (
        /* VIEW 1: Main Component Grid Layout -> Left: Stacked Bot Cards / Holdings Blotter | Right: Create Bot */
        <div className="grid grid-cols-1 items-start gap-4 xl:grid-cols-12">
          <div className="space-y-4 xl:col-span-8">
            {initialLoading && bots.length === 0 ? (
              <div className="rounded-xl border border-slate-200 bg-white p-8 text-center text-xs text-slate-500">
                Connecting to Delta Exchange India Quant Engine...
              </div>
            ) : bots.length === 0 ? (
              <div className="overflow-hidden rounded-xl border border-slate-200 bg-white">
                <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 bg-slate-900 px-4 py-2.5 text-white">
                  <div className="flex items-center gap-2">
                    <Terminal className="h-4 w-4 text-emerald-400" />
                    <span className="text-xs font-bold tracking-wide uppercase">
                      Quant Position Blotter — No Active Coin Bots Running
                    </span>
                  </div>
                  <span className="font-mono-num text-[11px] text-slate-300">
                    {holdings.length} Open Delta Contracts Ready
                  </span>
                </div>

                <div className="p-4">
                  <p className="text-xs text-slate-600">
                    Launch a new grid bot on the right panel, or click <strong>Attach Bot →</strong> on any existing
                    Delta India position below to adopt held contracts and automate Buy-Dip / Sell-Jump cycles.
                  </p>

                  {holdings.length > 0 ? (
                    <div className="mt-3 overflow-auto rounded-lg border border-slate-200">
                      <table className="w-full text-left text-xs">
                        <thead className="border-b border-slate-200 bg-slate-100/80 text-[10px] font-semibold uppercase tracking-wide text-slate-600">
                          <tr>
                            <th className="px-3 py-2">Coin</th>
                            <th className="px-3 py-2">Held Qty</th>
                            <th className="px-3 py-2">Entry Price</th>
                            <th className="px-3 py-2">Live Mark</th>
                            <th className="px-3 py-2">Margin (₹)</th>
                            <th className="px-3 py-2">uPnL (₹)</th>
                            <th className="px-3 py-2">Delta Orders</th>
                            <th className="px-3 py-2 text-right">Action</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100 font-mono-num text-[11px]">
                          {holdings.map((h) => {
                            const liveMark = quotes[h.symbol]?.ltp || h.mark_price_usd;
                            return (
                              <tr key={h.symbol} className="hover:bg-slate-50/80">
                                <td className="px-3 py-2 font-bold text-slate-900">{h.symbol}</td>
                                <td className="px-3 py-2 font-semibold text-blue-700">+{h.size}</td>
                                <td className="px-3 py-2 text-slate-700">{formatUsdSmart(h.entry_price_usd)}</td>
                                <td className="px-3 py-2 font-medium text-slate-900">{formatUsdSmart(liveMark)}</td>
                                <td className="px-3 py-2 text-slate-700">{formatInr(h.margin_inr)}</td>
                                <td
                                  className={`px-3 py-2 font-semibold ${
                                    Number(h.unrealized_pnl_inr) >= 0 ? "text-emerald-700" : "text-red-700"
                                  }`}
                                >
                                  {formatInr(h.unrealized_pnl_inr, true)}
                                </td>
                                <td className="px-3 py-2 font-sans text-[10px] text-slate-600">
                                  {h.external_ro_sell_qty > 0 ? (
                                    <span className="rounded border border-amber-200 bg-amber-50 px-1.5 py-0.5 text-amber-800">
                                      {h.external_ro_sell_qty} manual sell lock
                                    </span>
                                  ) : h.open_orders_count > 0 ? (
                                    <span>{h.open_orders_count} open</span>
                                  ) : (
                                    <span className="font-semibold text-emerald-700">Ready</span>
                                  )}
                                </td>
                                <td className="px-3 py-2 text-right font-sans">
                                  <button
                                    onClick={() => handleAttachCoin(h.symbol)}
                                    className="rounded-md border border-slate-900 bg-slate-900 px-2.5 py-1 text-[10px] font-semibold text-white hover:bg-slate-800"
                                  >
                                    Attach Bot →
                                  </button>
                                </td>
                              </tr>
                            );
                          })}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <div className="mt-3 rounded-lg border border-dashed border-slate-200 bg-slate-50 p-4 text-center text-xs text-slate-500">
                      No open Delta Exchange positions currently held. Pick a coin on the right to start flat and wait
                      for your first dip.
                    </div>
                  )}
                </div>
              </div>
            ) : (
              bots.map((bot) => (
                <BotWorkspaceCard
                  key={bot.bot_id}
                  bot={bot}
                  liveQuote={quotes[bot.symbol]}
                  isExpanded={false}
                  onExpand={() => setExpandedBotId(bot.bot_id)}
                  onCollapse={() => setExpandedBotId(null)}
                  onOpenFullscreen={(lots, execPoints) =>
                    setFullscreenData({ botId: bot.bot_id, lots, execPoints })
                  }
                  onBotUpdated={() => loadAll(true, true)}
                />
              ))
            )}
          </div>

          {/* Right Column: Sticky Quant Bot Creator Panel */}
          <div className="xl:col-span-4 xl:sticky xl:top-3">
            <CreateBotPanel
              holdings={holdings}
              walletFreeInr={account?.wallet?.available_inr}
              attachSelection={attachSelection}
              onBotCreated={() => loadAll(true, false)}
            />
          </div>
        </div>
      )}
    </div>
  );
}
