"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  ChevronUp,
  Download,
  Maximize2,
  Pause,
  Play,
  Plus,
  RefreshCw,
  Shield,
  SlidersHorizontal,
  Square,
  Trash2,
} from "lucide-react";
import { downloadTradesCsv, engineApi } from "@/lib/api";
import { BOT_STATUS_META, formatInr, formatUsdSmart } from "@/lib/envMeta";
import { TradingViewPositionChart } from "@/components/TradingViewPositionChart";
import type {
  BotDocument,
  ExchangeOpenOrder,
  ExecutionPoint,
  HistorySummary,
  MarketQuote,
  OrderHistoryItem,
  PnlLedgerItem,
  PositionLot,
  TradeFillItem,
} from "@/lib/types";

type HistoryRangeKey = "since_bot" | "1h" | "6h" | "24h" | "7d";

function resolveHistoryStartTs(range: HistoryRangeKey, botCreatedAt?: string): string | undefined {
  if (range === "since_bot") return botCreatedAt;
  const now = Date.now();
  const deltaMs =
    range === "1h"
      ? 3600_000
      : range === "6h"
      ? 6 * 3600_000
      : range === "24h"
      ? 24 * 3600_000
      : 7 * 86400_000;
  return new Date(now - deltaMs).toISOString();
}

interface Props {
  bot: BotDocument;
  liveQuote?: MarketQuote;
  isExpanded: boolean;
  onExpand: () => void;
  onCollapse: () => void;
  onOpenFullscreen: (lots: PositionLot[], execPoints: ExecutionPoint[]) => void;
  onBotUpdated: () => void;
}

export function BotWorkspaceCard({
  bot,
  liveQuote,
  isExpanded,
  onExpand,
  onCollapse,
  onOpenFullscreen,
  onBotUpdated,
}: Props) {
  const [detailTab, setDetailTab] = useState<"orders_lots" | "history" | "timeline" | "json">("orders_lots");
  const [historyRange, setHistoryRange] = useState<HistoryRangeKey>("since_bot");
  const [openLots, setOpenLots] = useState<PositionLot[]>([]);
  const [closedLots, setClosedLots] = useState<PositionLot[]>([]);
  const [execPoints, setExecPoints] = useState<ExecutionPoint[]>([]);
  const [trades, setTrades] = useState<TradeFillItem[]>([]);
  const [ordersHistory, setOrdersHistory] = useState<OrderHistoryItem[]>([]);
  const [historySummary, setHistorySummary] = useState<HistorySummary | null>(null);
  const [pnlLedger, setPnlLedger] = useState<PnlLedgerItem[]>([]);
  const [exchangeOrders, setExchangeOrders] = useState<ExchangeOpenOrder[]>([]);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [hasLoadedDetail, setHasLoadedDetail] = useState(false);

  const [busyAction, setBusyAction] = useState(false);
  const [confirmAction, setConfirmAction] = useState<"stop" | "delete" | null>(null);
  const [cancelOrderId, setCancelOrderId] = useState<string | null>(null);
  const [showAddMargin, setShowAddMargin] = useState(false);
  const [showEditParams, setShowEditParams] = useState(false);
  const [marginAmount, setMarginAmount] = useState("5000");

  const [editDipPct, setEditDipPct] = useState(String(Number(bot.strategy_config.buy_dip_pct) * 100));
  const [editSellPct, setEditSellPct] = useState(String(Number(bot.strategy_config.sell_profit_pct) * 100));
  const [editOrderSize, setEditOrderSize] = useState(bot.strategy_config.order_size_value);
  const [editLeverage, setEditLeverage] = useState(String(bot.strategy_config.leverage));
  const [editCeiling, setEditCeiling] = useState(bot.max_buy_price_usd || "");
  const [editTpMode, setEditTpMode] = useState(bot.strategy_config.tp_mode || "STRICT_GROSS_PCT");
  const [editWindowSize, setEditWindowSize] = useState(String(bot.strategy_config.grid_window_size || 5));
  const [editFollowFlatRally, setEditFollowFlatRally] = useState(
    bot.strategy_config.rally_trail_when_flat ?? true
  );

  const [actionMsg, setActionMsg] = useState<string | null>(null);
  const [actionErr, setActionErr] = useState<string | null>(null);

  const ltp = liveQuote?.ltp || bot.last_observed_ltp_usd || bot.center_point_usd;

  const statusMeta = BOT_STATUS_META[bot.status] || {
    label: bot.status,
    badgeClass: "bg-slate-50 text-slate-700 border-slate-200",
  };

  const loadDetail = useCallback(async (silent = false) => {
    if (!silent) setLoadingDetail(true);
    try {
      const startTs = resolveHistoryStartTs(historyRange, bot.created_at);
      const res = await engineApi.getBotDetail(bot.bot_id, { startTs, limit: 100 });
      setOpenLots(res.open_lots || []);
      setClosedLots(res.closed_lots || []);
      setExecPoints(res.execution_points || []);
      setTrades(res.trades || []);
      setOrdersHistory(res.orders_history || []);
      setHistorySummary(res.history_summary || null);
      setPnlLedger(res.pnl_ledger || []);
      setExchangeOrders(res.exchange_open_orders || []);
      setHasLoadedDetail(true);
    } catch (err) {
      if (!silent) {
        setActionErr(err instanceof Error ? err.message : "Failed to load bot details");
      }
    } finally {
      setLoadingDetail(false);
    }
  }, [bot.bot_id, bot.created_at, historyRange]);

  useEffect(() => {
    if (!isExpanded) return;
    loadDetail(false);
    const t = setInterval(() => loadDetail(true), 10000);
    return () => clearInterval(t);
  }, [isExpanded, loadDetail]);

  const execSig = `${bot.stats_inr?.total_buys_executed || 0}:${bot.stats_inr?.total_sells_completed || 0}:${bot.center_point_usd}`;
  const lastExecSigRef = useRef<string>("");
  useEffect(() => {
    if (!isExpanded) {
      lastExecSigRef.current = "";
      return;
    }
    if (!hasLoadedDetail) {
      lastExecSigRef.current = execSig;
      return;
    }
    if (lastExecSigRef.current === execSig) return;
    lastExecSigRef.current = execSig;
    void loadDetail(true);
  }, [isExpanded, hasLoadedDetail, execSig, loadDetail]);

  const handlePauseResume = async () => {
    setBusyAction(true);
    setActionMsg(null);
    setActionErr(null);
    try {
      if (bot.status === "PAUSED" || bot.status === "CONTRACT_SIZE_HALTED") {
        await engineApi.resumeBot(bot.bot_id);
        setActionMsg(bot.status === "CONTRACT_SIZE_HALTED" ? "Contract size acknowledged & bot restarted" : "Bot resumed");
      } else {
        await engineApi.pauseBot(bot.bot_id);
        setActionMsg("New buys paused (open sells stay active)");
      }
      onBotUpdated();
      if (isExpanded) await loadDetail();
    } catch (err) {
      setActionErr(err instanceof Error ? err.message : "Action failed");
    } finally {
      setBusyAction(false);
    }
  };

  const handleConfirmStop = async () => {
    setBusyAction(true);
    setActionMsg(null);
    setActionErr(null);
    try {
      await engineApi.stopBot(bot.bot_id, false);
      setConfirmAction(null);
      setActionMsg("Bot stopped and bot orders cancelled");
      onBotUpdated();
      if (isExpanded) await loadDetail();
    } catch (err) {
      setActionErr(err instanceof Error ? err.message : "Failed to stop bot");
    } finally {
      setBusyAction(false);
    }
  };

  const handleConfirmDelete = async () => {
    setBusyAction(true);
    setActionMsg(null);
    setActionErr(null);
    try {
      await engineApi.deleteBot(bot.bot_id, false);
      setConfirmAction(null);
      onCollapse();
      onBotUpdated();
    } catch (err) {
      setActionErr(err instanceof Error ? err.message : "Failed to delete bot");
      setBusyAction(false);
    }
  };

  const handleAddMargin = async () => {
    setBusyAction(true);
    setActionMsg(null);
    setActionErr(null);
    try {
      await engineApi.addMargin(bot.bot_id, marginAmount);
      setShowAddMargin(false);
      setActionMsg(`Added ₹${marginAmount} margin on Delta`);
      onBotUpdated();
    } catch (err) {
      setActionErr(err instanceof Error ? err.message : "Failed to add margin");
    } finally {
      setBusyAction(false);
    }
  };

  const handleSaveParams = async () => {
    setBusyAction(true);
    setActionMsg(null);
    setActionErr(null);
    try {
      await engineApi.adjustParams(bot.bot_id, {
        buy_dip_pct: String(Number(editDipPct) / 100),
        sell_profit_pct: String(Number(editSellPct) / 100),
        order_size_value: editOrderSize,
        leverage: Math.max(1, Number(editLeverage) || 1),
        max_buy_price_usd: editCeiling || "",
        strategy_mode: "RECORDED_POINT_GRID",
        exit_mode: "FIXED_LIMIT_BOOK",
        tp_mode: editTpMode,
        grid_window_size: Math.max(1, Math.min(5, Number(editWindowSize) || 5)),
        rally_trail_when_flat: editFollowFlatRally,
        trailing_tp_callback_pct: "0",
      });
      setShowEditParams(false);
      setActionMsg("Updated live fixed grid rules & synced exchange orders");
      onBotUpdated();
      if (isExpanded) await loadDetail();
    } catch (err) {
      setActionErr(err instanceof Error ? err.message : "Failed to update parameters");
    } finally {
      setBusyAction(false);
    }
  };

  const handleCancelExchangeOrder = async (orderId: string) => {
    setBusyAction(true);
    setActionMsg(null);
    setActionErr(null);
    try {
      await engineApi.cancelExchangeOrder(bot.bot_id, orderId);
      setCancelOrderId(null);
      setActionMsg(`Cancelled Delta order #${orderId}`);
      await loadDetail();
      onBotUpdated();
    } catch (err) {
      setActionErr(err instanceof Error ? err.message : "Failed to cancel exchange order");
    } finally {
      setBusyAction(false);
    }
  };

  const handleRefreshGridOrders = async () => {
    setBusyAction(true);
    setActionMsg(null);
    setActionErr(null);
    try {
      const res = await engineApi.refreshBotOrders(bot.bot_id);
      setActionMsg(
        `Refreshed ${bot.symbol} at C=${formatUsdSmart(res.new_center_usd)} · Cancelled ${res.cancelled_orders} · Placed ${res.placed_sells}S / ${res.placed_buys}B`
      );
      onBotUpdated();
      if (isExpanded) await loadDetail(true);
    } catch (err) {
      setActionErr(err instanceof Error ? err.message : "Failed to refresh bot orders");
    } finally {
      setBusyAction(false);
    }
  };

  const dipPct = (Number(bot.strategy_config.buy_dip_pct) * 100).toFixed(2);
  const sellPct = (Number(bot.strategy_config.sell_profit_pct) * 100).toFixed(2);
  const netRealized = Number(bot.stats_inr.net_realized_pnl_inr);
  const unRealized = Number(bot.exchange_net_position.exchange_unrealized_pnl_inr);
  const totalFeesAndGst =
    Number(bot.stats_inr.total_fees_inr || 0) + Number(bot.stats_inr.total_gst_inr || 0);

  const fmtTime = (val: unknown) => {
    if (!val) return "—";
    const d = new Date(String(val));
    return Number.isNaN(d.getTime()) ? String(val) : d.toLocaleString("en-IN");
  };

  return (
    <div className="overflow-hidden rounded-xl border border-slate-200 border-l-4 border-l-emerald-500 bg-white">
      {/* Top Row: Quant Terminal Header Strip & Expand/Collapse + Controls */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-200 bg-slate-900 px-3.5 py-2.5 text-slate-100">
        <div className="flex flex-wrap items-center gap-2">
          <span className="inline-flex items-center gap-1 rounded border border-emerald-500/40 bg-emerald-500/20 px-1.5 py-0.5 text-[10px] font-bold text-emerald-300">
            <span className="h-1.5 w-1.5 rounded-full bg-emerald-400" />
            LIVE
          </span>
          <span className="text-sm font-bold tracking-wide text-white">{bot.symbol}</span>
          <span className="text-xs font-medium text-slate-400">{bot.name}</span>
          <span className={`rounded border px-2 py-0.5 text-[11px] font-semibold ${statusMeta.badgeClass}`}>
            {statusMeta.label}
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-1.5 text-xs">
          {bot.status !== "STOPPED" && (
            <>
              {bot.status !== "CONTRACT_SIZE_HALTED" && (
                <button
                  onClick={handleRefreshGridOrders}
                  disabled={busyAction}
                  title="Cancel all active orders on Delta and re-place fresh Buy/Sell grid at current live price"
                  className="flex items-center gap-1 rounded border border-sky-400/40 bg-sky-500/20 px-2 py-1 text-[11px] font-medium text-sky-200 hover:bg-sky-500/30 disabled:opacity-50"
                >
                  <RefreshCw className={`h-3 w-3 ${busyAction ? "animate-spin" : ""}`} />
                  Refresh
                </button>
              )}
              <button
                onClick={handlePauseResume}
                disabled={busyAction}
                className="flex items-center gap-1 rounded border border-slate-700 bg-slate-800 px-2 py-1 text-[11px] font-medium text-slate-200 hover:bg-slate-700"
              >
                {bot.status === "PAUSED" || bot.status === "CONTRACT_SIZE_HALTED" ? (
                  <Play className="h-3 w-3 text-emerald-400" />
                ) : (
                  <Pause className="h-3 w-3 text-amber-400" />
                )}
                {bot.status === "CONTRACT_SIZE_HALTED" ? "Restart" : bot.status === "PAUSED" ? "Resume" : "Pause"}
              </button>
              <button
                onClick={() => setConfirmAction(confirmAction === "stop" ? null : "stop")}
                disabled={busyAction}
                className="flex items-center gap-1 rounded border border-amber-500/40 bg-amber-500/15 px-2 py-1 text-[11px] font-medium text-amber-300 hover:bg-amber-500/25"
              >
                <Square className="h-3 w-3" /> Stop
              </button>
            </>
          )}

          <button
            onClick={() => setConfirmAction(confirmAction === "delete" ? null : "delete")}
            disabled={busyAction}
            className="flex items-center gap-1 rounded border border-red-500/40 bg-red-500/15 px-2 py-1 text-[11px] font-medium text-red-300 hover:bg-red-500/25"
          >
            <Trash2 className="h-3 w-3" /> Delete
          </button>

          {isExpanded ? (
            <button
              onClick={onCollapse}
              className="flex items-center gap-1 rounded border border-blue-400 bg-blue-600 px-2.5 py-1 text-[11px] font-semibold text-white hover:bg-blue-500"
            >
              <ChevronUp className="h-3.5 w-3.5" /> Collapse
            </button>
          ) : (
            <button
              onClick={onExpand}
              className="flex items-center gap-1 rounded border border-slate-600 bg-white px-2.5 py-1 text-[11px] font-semibold text-slate-900 hover:bg-slate-100"
            >
              Expand
            </button>
          )}
        </div>
      </div>

      {/* Inline Stop / Delete Confirm */}
      {confirmAction && (
        <div className="mx-3.5 mt-2.5 flex flex-wrap items-center justify-between gap-2 rounded border border-red-200 bg-red-50 px-3 py-2 text-xs text-red-900">
          <span>
            {confirmAction === "stop"
              ? `Stop ${bot.symbol}? Cancels bot orders on Delta; held coins stay untouched.`
              : `Delete ${bot.symbol} permanently? Cancels bot orders on Delta; held coins stay untouched.`}
          </span>
          <div className="flex items-center gap-2">
            <button
              onClick={confirmAction === "stop" ? handleConfirmStop : handleConfirmDelete}
              disabled={busyAction}
              className="rounded border border-red-600 bg-red-600 px-3 py-1 font-semibold text-white hover:bg-red-700"
            >
              {busyAction ? "Working..." : confirmAction === "stop" ? "Confirm Stop" : "Confirm Delete"}
            </button>
            <button
              onClick={() => setConfirmAction(null)}
              disabled={busyAction}
              className="rounded border border-slate-300 bg-white px-2.5 py-1 font-medium text-slate-700"
            >
              Cancel
            </button>
          </div>
        </div>
      )}

      {/* Main Split Body: Left = Chart, Right = Bot Details & Trade Details in Short */}
      <div className="grid grid-cols-1 gap-3.5 p-3.5 lg:grid-cols-12">
        {/* Left: Chart */}
        <div className={isExpanded ? "lg:col-span-6" : "lg:col-span-5"}>
          <TradingViewPositionChart
            bot={bot}
            openLots={openLots}
            executionPoints={execPoints}
            liveLtp={ltp}
            height={isExpanded ? 320 : 210}
            variant={isExpanded ? "expanded" : "compact"}
            headerAction={
              isExpanded ? (
                <button
                  onClick={() => onOpenFullscreen(openLots, execPoints)}
                  className="flex items-center gap-1 rounded border border-blue-200 bg-blue-50 px-2 py-0.5 text-[10px] font-semibold text-blue-700 hover:bg-blue-100"
                >
                  <Maximize2 className="h-3 w-3" /> Full Screen
                </button>
              ) : undefined
            }
          />
        </div>

        {/* Right: Bot Details & Short Trade Details */}
        <div className={`flex flex-col justify-between space-y-3 ${isExpanded ? "lg:col-span-6" : "lg:col-span-7"}`}>
          {/* Rule Badges */}
          <div className="flex flex-wrap items-center gap-1.5 text-[11px] font-medium">
            <span className="rounded border border-blue-200 bg-blue-50 px-2 py-0.5 text-blue-700">
              Fixed Dip/Jump Grid
            </span>
            <span className="rounded border border-indigo-200 bg-indigo-50 px-2 py-0.5 font-mono-num text-indigo-700">
              Window: {(bot.active_sell_orders || []).length}S / {(bot.active_buy_orders || []).length}B (max {bot.strategy_config.grid_window_size || 5})
            </span>
            <span className="rounded border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-emerald-700">
              Dip: -{dipPct}%
            </span>
            <span className="rounded border border-amber-200 bg-amber-50 px-2 py-0.5 text-amber-700">
              Jump: +{sellPct}% ({bot.strategy_config.tp_mode === "NET_AFTER_FEES_GST_FUNDING" ? "+Fee/GST" : "Exact %"})
            </span>
            <span className="rounded border border-slate-200 bg-slate-50 px-2 py-0.5 text-slate-700">
              Size: {bot.strategy_config.order_size_value} {bot.strategy_config.order_size_mode.toLowerCase()} · {bot.strategy_config.leverage}x
            </span>
            {bot.max_buy_price_usd && (
              <span className="rounded border border-red-200 bg-red-50 px-2 py-0.5 text-red-700">
                Ceiling: {formatUsdSmart(bot.max_buy_price_usd)}
              </span>
            )}
            <span className="inline-flex items-center gap-1 rounded border border-slate-200 bg-white px-2 py-0.5 text-slate-600">
              <Shield className="h-3 w-3 text-emerald-600" /> Fixed · No Trailing · No SL
            </span>
          </div>

          {/* Key Live Metrics Grid */}
          <div className="grid grid-cols-2 gap-2.5 rounded border border-slate-100 bg-slate-50/60 p-2.5 text-xs sm:grid-cols-3">
            <div>
              <div className="text-[10px] text-slate-500">Live Price (LTP)</div>
              <div className="font-mono-num text-sm font-bold text-slate-900">{formatUsdSmart(ltp)}</div>
              <div className="text-[10px] text-slate-500">Delta Exchange Ticker</div>
            </div>
            <div>
              <div className="text-[10px] text-slate-500">Recorded Point (C)</div>
              <div className="font-mono-num text-sm font-bold text-blue-700">
                {formatUsdSmart(bot.center_point_usd)}
              </div>
              <div className="text-[10px] text-slate-500">Anchor for dip & jump</div>
            </div>
            <div>
              <div className="text-[10px] text-slate-500">Next Triggers & Active Window</div>
              <div className="font-mono-num text-xs font-semibold text-emerald-700">
                Buy: {bot.next_buy_price_usd ? formatUsdSmart(bot.next_buy_price_usd) : "Paused/Ceiling"}
              </div>
              {(bot.active_buy_orders || []).length > 1 && (
                <div className="truncate font-mono-num text-[10px] text-emerald-600">
                  {(bot.active_buy_orders || []).map((b) => `B${b.rung_index}:${formatUsdSmart(b.target_price_usd)}`).join(" · ")}
                </div>
              )}
              <div className="font-mono-num text-xs font-semibold text-amber-700">
                Sell: {bot.next_sell_price_usd ? formatUsdSmart(bot.next_sell_price_usd) : "0 Held"}
              </div>
              {(bot.active_sell_orders || []).length > 1 && (
                <div className="truncate font-mono-num text-[10px] text-amber-600">
                  {(bot.active_sell_orders || []).map((s) => `S${s.rung_index}:${formatUsdSmart(s.target_price_usd)}`).join(" · ")}
                </div>
              )}
            </div>
            <div>
              <div className="text-[10px] text-slate-500">Delta Position & Avg</div>
              <div className="font-mono-num font-semibold text-slate-900">
                +{bot.exchange_net_position.net_contracts} cts ({bot.stats_inr.open_lots_count} lots)
              </div>
              <div className="font-mono-num text-[10px] text-slate-500">
                {Number(bot.exchange_net_position.blended_avg_entry_usd) > 0
                  ? `Avg ${formatUsdSmart(bot.exchange_net_position.blended_avg_entry_usd)}`
                  : "Currently flat"}
              </div>
            </div>
            <div>
              <div className="text-[10px] text-slate-500">Margin Used / Liq</div>
              <div className="font-mono-num font-semibold text-slate-900">
                {formatInr(bot.margin_state_inr.used_margin_inr)}
              </div>
              <div className="font-mono-num text-[10px] text-slate-500">
                {Number(bot.exchange_net_position.liquidation_price_usd) > 0
                  ? `Liq ${formatUsdSmart(bot.exchange_net_position.liquidation_price_usd)}`
                  : "Liq —"}
              </div>
            </div>
            <div>
              <div className="text-[10px] text-slate-500">Net PnL / Short Trade Stats</div>
              <div
                className={`font-mono-num font-bold ${
                  netRealized >= 0 ? "text-emerald-700" : "text-red-700"
                }`}
              >
                {formatInr(netRealized, true)}{" "}
                <span className={`text-[10px] font-normal ${unRealized >= 0 ? "text-emerald-600" : "text-red-600"}`}>
                  (uPnL {formatInr(unRealized, true)})
                </span>
              </div>
              <div className="font-mono-num text-[10px] text-slate-600">
                {bot.stats_inr.total_buys_executed} Buys · {bot.stats_inr.total_sells_completed} Sells · Fee{" "}
                {formatInr(totalFeesAndGst)}
              </div>
            </div>
          </div>

          {/* Short Action Controls in Expanded View (View 2) */}
          {isExpanded && bot.status !== "STOPPED" && (
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <button
                onClick={() => {
                  if (!showEditParams) {
                    setEditDipPct(String(Number(bot.strategy_config.buy_dip_pct) * 100));
                    setEditSellPct(String(Number(bot.strategy_config.sell_profit_pct) * 100));
                    setEditOrderSize(bot.strategy_config.order_size_value);
                    setEditLeverage(String(bot.strategy_config.leverage));
                    setEditCeiling(bot.max_buy_price_usd || "");
                    setEditTpMode(bot.strategy_config.tp_mode || "STRICT_GROSS_PCT");
                    setEditWindowSize(String(bot.strategy_config.grid_window_size || 5));
                    setEditFollowFlatRally(bot.strategy_config.rally_trail_when_flat ?? true);
                  }
                  setShowEditParams((s) => !s);
                  setShowAddMargin(false);
                }}
                className="flex items-center gap-1 rounded border border-blue-200 bg-blue-50 px-2.5 py-1 font-medium text-blue-700 hover:bg-blue-100"
              >
                <SlidersHorizontal className="h-3.5 w-3.5" /> Edit Live Rules
              </button>
              <button
                onClick={() => {
                  setShowAddMargin((s) => !s);
                  setShowEditParams(false);
                }}
                className="flex items-center gap-1 rounded border border-slate-200 bg-white px-2.5 py-1 font-medium text-slate-700 hover:bg-slate-50"
              >
                <Plus className="h-3.5 w-3.5 text-emerald-600" /> Add Position Margin (₹)
              </button>
              {bot.status !== "CONTRACT_SIZE_HALTED" && (
                <button
                  onClick={handleRefreshGridOrders}
                  disabled={busyAction}
                  title="Cancel all active orders and place fresh Buy/Sell grid around current live price"
                  className="flex items-center gap-1 rounded border border-sky-200 bg-sky-50 px-2.5 py-1 font-medium text-sky-700 hover:bg-sky-100 disabled:opacity-50"
                >
                  <RefreshCw className={`h-3 w-3 ${busyAction ? "animate-spin" : ""}`} /> Refresh Orders
                </button>
              )}
            </div>
          )}

          {showAddMargin && isExpanded && (
            <div className="flex flex-wrap items-center gap-2 rounded border border-slate-200 bg-slate-50 p-2.5 text-xs">
              <span className="font-medium text-slate-700">Add Margin (₹ INR):</span>
              <input
                type="number"
                value={marginAmount}
                onChange={(e) => setMarginAmount(e.target.value)}
                className="w-28 rounded border border-slate-300 bg-white px-2 py-1 font-mono-num"
              />
              <button
                onClick={handleAddMargin}
                disabled={busyAction}
                className="rounded border border-blue-600 bg-blue-600 px-3 py-1 font-semibold text-white hover:bg-blue-700"
              >
                Confirm Add
              </button>
            </div>
          )}

          {showEditParams && isExpanded && (
            <div className="grid grid-cols-2 gap-2 rounded border border-blue-200 bg-blue-50/40 p-2.5 text-[11px] sm:grid-cols-4">
              <div>
                <label className="mb-0.5 block text-slate-600">Buy Dip %</label>
                <input
                  type="number"
                  step="0.1"
                  value={editDipPct}
                  onChange={(e) => setEditDipPct(e.target.value)}
                  className="w-full rounded border border-slate-300 bg-white px-2 py-1 font-mono-num"
                />
              </div>
              <div>
                <label className="mb-0.5 block text-slate-600">Sell Jump %</label>
                <input
                  type="number"
                  step="0.1"
                  value={editSellPct}
                  onChange={(e) => setEditSellPct(e.target.value)}
                  className="w-full rounded border border-slate-300 bg-white px-2 py-1 font-mono-num"
                />
              </div>
              <div>
                <label className="mb-0.5 block text-slate-600">Qty / Trade</label>
                <input
                  type="number"
                  value={editOrderSize}
                  onChange={(e) => setEditOrderSize(e.target.value)}
                  className="w-full rounded border border-slate-300 bg-white px-2 py-1 font-mono-num"
                />
              </div>
              <div>
                <label className="mb-0.5 block text-slate-600">Leverage</label>
                <input
                  type="number"
                  min={1}
                  max={20}
                  value={editLeverage}
                  onChange={(e) => setEditLeverage(e.target.value)}
                  className="w-full rounded border border-slate-300 bg-white px-2 py-1 font-mono-num"
                />
              </div>
              <div>
                <label className="mb-0.5 block text-slate-600">Buy Ceiling ($)</label>
                <input
                  type="text"
                  placeholder="Optional"
                  value={editCeiling}
                  onChange={(e) => setEditCeiling(e.target.value)}
                  className="w-full rounded border border-slate-300 bg-white px-2 py-1 font-mono-num"
                />
              </div>
              <div>
                <label className="mb-0.5 block text-slate-600">Sell Math</label>
                <select
                  value={editTpMode}
                  onChange={(e) => setEditTpMode(e.target.value)}
                  className="w-full rounded border border-slate-300 bg-white px-1.5 py-1"
                >
                  <option value="STRICT_GROSS_PCT">Exact Jump %</option>
                  <option value="NET_AFTER_FEES_GST_FUNDING">+Fee &amp; GST</option>
                </select>
              </div>
              <div>
                <label className="mb-0.5 block text-slate-600">Window (1–5)</label>
                <select
                  value={editWindowSize}
                  onChange={(e) => setEditWindowSize(e.target.value)}
                  className="w-full rounded border border-slate-300 bg-white px-1.5 py-1 font-mono-num"
                >
                  {[1, 2, 3, 4, 5].map((n) => (
                    <option key={n} value={String(n)}>
                      {n}x{n} Rungs
                    </option>
                  ))}
                </select>
              </div>
              <div className="flex items-center">
                <label className="flex cursor-pointer items-center gap-1.5 rounded border border-slate-200 bg-white px-2 py-1 text-[10px] text-slate-700">
                  <input
                    type="checkbox"
                    checked={editFollowFlatRally}
                    onChange={(e) => setEditFollowFlatRally(e.target.checked)}
                    className="h-3.5 w-3.5 rounded border-slate-300"
                  />
                  <span>Step C Up at 0 Held</span>
                </label>
              </div>
              <div className="flex items-end">
                <button
                  onClick={handleSaveParams}
                  disabled={busyAction}
                  className="w-full rounded border border-blue-600 bg-blue-600 py-1 font-semibold text-white hover:bg-blue-700"
                >
                  Apply & Sync
                </button>
              </div>
            </div>
          )}

          {(bot.last_safeguard_reason || actionErr || actionMsg) && (
            <div className="space-y-1 text-[11px]">
              {bot.last_safeguard_reason && (
                <div className="rounded border border-amber-200 bg-amber-50 px-2.5 py-1 font-medium text-amber-800">
                  Notice: {bot.last_safeguard_reason}
                </div>
              )}
              {actionErr && (
                <div className="rounded border border-red-200 bg-red-50 px-2.5 py-1 font-medium text-red-700">
                  {actionErr}
                </div>
              )}
              {actionMsg && (
                <div className="rounded border border-blue-200 bg-blue-50 px-2.5 py-1 font-medium text-blue-700">
                  {actionMsg}
                </div>
              )}
            </div>
          )}
        </div>
      </div>

      {/* View 2 Expanded Bottom Section: Active Position, Live Delta Orders & History */}
      {isExpanded && (
        <div className="border-t border-slate-200 bg-slate-50 p-3.5">
          <div className="rounded border border-slate-200 bg-white">
            <div className="flex flex-wrap items-center justify-between border-b border-slate-200 bg-slate-50 px-3">
              <div className="flex flex-wrap">
                {(
                  [
                    ["orders_lots", `Active Orders (${exchangeOrders.length}) & Position Lots (${openLots.length})`],
                    ["history", `Delta History (${trades.length}F · ${ordersHistory.length}O)`],
                    ["timeline", `Center (C) Timeline (${execPoints.length})`],
                    ["json", "Live State JSON"],
                  ] as const
                ).map(([tabKey, label]) => (
                  <button
                    key={tabKey}
                    onClick={() => setDetailTab(tabKey)}
                    className={`border-b-2 px-3 py-2 text-xs font-medium ${
                      detailTab === tabKey
                        ? "border-blue-600 text-blue-700"
                        : "border-transparent text-slate-600 hover:text-slate-900"
                    }`}
                  >
                    {label}
                  </button>
                ))}
              </div>
              <button
                onClick={() => loadDetail(false)}
                className="flex items-center gap-1 rounded border border-slate-200 bg-white px-2 py-1 text-[11px] text-slate-600 hover:bg-slate-50"
              >
                <RefreshCw className={`h-3 w-3 ${loadingDetail ? "animate-spin" : ""}`} /> Sync
              </button>
            </div>

            <div className="max-h-96 overflow-auto p-3 text-xs">
              {loadingDetail && !hasLoadedDetail ? (
                <div className="py-6 text-center text-slate-500">Syncing live Delta orders & history...</div>
              ) : detailTab === "orders_lots" ? (
                <div className="space-y-4">
                  {/* Sliding Window Rung Ladder (Up to 5x5 Active Orders Around C) */}
                  {((bot.active_sell_orders || []).length > 0 || (bot.active_buy_orders || []).length > 0) && (
                    <div className="rounded border border-slate-200 bg-slate-50/70 p-2.5">
                      <div className="mb-1.5 flex items-center justify-between text-[11px]">
                        <span className="font-semibold uppercase tracking-wide text-slate-600">
                          Sliding Window Rungs ({(bot.active_sell_orders || []).length}S / {(bot.active_buy_orders || []).length}B · Max {bot.strategy_config.grid_window_size || 5}/side)
                        </span>
                        <span className="font-mono-num text-blue-700">Center C: {formatUsdSmart(bot.center_point_usd)}</span>
                      </div>
                      <div className="grid gap-2 sm:grid-cols-2">
                        <div className="flex flex-wrap gap-1">
                          {(bot.active_sell_orders || []).map((s) => (
                            <span
                              key={`s-${s.rung_index}`}
                              className="inline-flex items-center gap-1 rounded border border-amber-200 bg-amber-50 px-1.5 py-0.5 font-mono-num text-[10px] text-amber-800"
                            >
                              <span className="font-semibold">S{s.rung_index}</span> {formatUsdSmart(s.target_price_usd)} ({s.size})
                              <span className="text-[9px] text-amber-600">· {s.state === "queued_band" ? "band" : s.exchange_order_id ? "live" : s.state}</span>
                            </span>
                          ))}
                        </div>
                        <div className="flex flex-wrap gap-1">
                          {(bot.active_buy_orders || []).map((b) => (
                            <span
                              key={`b-${b.rung_index}`}
                              className="inline-flex items-center gap-1 rounded border border-emerald-200 bg-emerald-50 px-1.5 py-0.5 font-mono-num text-[10px] text-emerald-800"
                            >
                              <span className="font-semibold">B{b.rung_index}</span> {formatUsdSmart(b.target_price_usd)} ({b.size})
                              <span className="text-[9px] text-emerald-600">· {b.state === "queued_band" ? "band" : b.exchange_order_id ? "live" : b.state}</span>
                            </span>
                          ))}
                        </div>
                      </div>
                    </div>
                  )}

                  {/* Live Placed Orders on Delta Exchange */}
                  <div>
                    <h3 className="mb-1.5 text-[11px] font-semibold uppercase tracking-wide text-slate-500">
                      Open Orders Currently on Delta Exchange ({exchangeOrders.length})
                    </h3>
                    {exchangeOrders.length === 0 ? (
                      <div className="rounded border border-slate-100 bg-slate-50 p-3 text-center text-slate-500">
                        No open orders on Delta Exchange for {bot.symbol} right now.
                      </div>
                    ) : (
                      <table className="w-full text-left">
                        <thead className="border-b border-slate-200 text-[11px] text-slate-500">
                          <tr>
                            <th className="py-1.5 pr-2">Source</th>
                            <th className="py-1.5 pr-2">Order ID</th>
                            <th className="py-1.5 pr-2">Side</th>
                            <th className="py-1.5 pr-2">Limit / Stop ($)</th>
                            <th className="py-1.5 pr-2">Size</th>
                            <th className="py-1.5 pr-2">Flags</th>
                            <th className="py-1.5">Action</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100 font-mono-num">
                          {exchangeOrders.map((o) => (
                            <tr key={o.id}>
                              <td className="py-1.5 pr-2 font-sans">
                                <span
                                  className={`rounded border px-1.5 py-0.5 text-[10px] font-bold ${
                                    o.is_bot_order
                                      ? "border-blue-200 bg-blue-50 text-blue-700"
                                      : "border-amber-200 bg-amber-50 text-amber-800"
                                  }`}
                                >
                                  {o.is_bot_order ? "BOT ORDER" : "MANUAL DELTA"}
                                </span>
                              </td>
                              <td className="py-1.5 pr-2 text-slate-700">#{o.id}</td>
                              <td
                                className={`py-1.5 pr-2 font-semibold ${
                                  String(o.side).toLowerCase() === "buy" ? "text-emerald-700" : "text-amber-700"
                                }`}
                              >
                                {String(o.side).toUpperCase()}
                              </td>
                              <td className="py-1.5 pr-2">
                                {o.limit_price ? formatUsdSmart(o.limit_price) : o.stop_price ? `Stop ${formatUsdSmart(o.stop_price)}` : "Market"}
                              </td>
                              <td className="py-1.5 pr-2">{o.unfilled_size}/{o.size}</td>
                              <td className="py-1.5 pr-2 font-sans text-[10px] text-slate-500">
                                {[o.reduce_only ? "reduce_only" : "", o.post_only ? "post_only" : ""].filter(Boolean).join(" · ") || o.order_type}
                              </td>
                              <td className="py-1.5 font-sans">
                                {cancelOrderId === o.id ? (
                                  <div className="flex items-center gap-1">
                                    <button
                                      onClick={() => handleCancelExchangeOrder(o.id)}
                                      disabled={busyAction}
                                      className="rounded border border-red-600 bg-red-600 px-2 py-0.5 text-[10px] font-semibold text-white"
                                    >
                                      Confirm
                                    </button>
                                    <button
                                      onClick={() => setCancelOrderId(null)}
                                      className="rounded border border-slate-300 bg-white px-2 py-0.5 text-[10px]"
                                    >
                                      No
                                    </button>
                                  </div>
                                ) : (
                                  <button
                                    onClick={() => setCancelOrderId(o.id)}
                                    className="rounded border border-red-200 bg-white px-2 py-0.5 text-[10px] font-medium text-red-700 hover:bg-red-50"
                                  >
                                    Cancel Order
                                  </button>
                                )}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    )}
                  </div>

                  {/* Active Tracked Position Lots */}
                  <div>
                    <h3 className="mb-1.5 text-[11px] font-semibold uppercase tracking-wide text-slate-500">
                      Open Position Lots ({openLots.length} lots · +{bot.exchange_net_position.net_contracts} contracts)
                    </h3>
                    {openLots.length === 0 ? (
                      <div className="rounded border border-slate-100 bg-slate-50 p-3 text-center text-slate-500">
                        0 open lots right now — waiting for dip trigger {bot.next_buy_price_usd ? `at ${formatUsdSmart(bot.next_buy_price_usd)}` : ""}.
                      </div>
                    ) : (
                      <table className="w-full text-left">
                        <thead className="border-b border-slate-200 text-[11px] text-slate-500">
                          <tr>
                            <th className="py-1.5 pr-2">Lot #</th>
                            <th className="py-1.5 pr-2">Entry ($)</th>
                            <th className="py-1.5 pr-2">Held</th>
                            <th className="py-1.5 pr-2">Profit Target ($)</th>
                            <th className="py-1.5 pr-2">Status</th>
                            <th className="py-1.5">Funding (₹)</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100 font-mono-num">
                          {openLots.map((l) => (
                            <tr key={l.lot_id}>
                              <td className="py-1.5 pr-2 font-semibold text-slate-900">#{l.sequence_no}</td>
                              <td className="py-1.5 pr-2 text-emerald-700">{formatUsdSmart(l.entry_price_usd)}</td>
                              <td className="py-1.5 pr-2">{l.remaining_contracts}</td>
                              <td className="py-1.5 pr-2 text-amber-700">{formatUsdSmart(l.target_sell_price_usd)}</td>
                              <td className="py-1.5 pr-2 text-slate-600">{l.status}</td>
                              <td className="py-1.5 text-slate-600">₹{l.accrued_funding_inr}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    )}
                  </div>
                </div>
              ) : detailTab === "history" ? (
                <div className="space-y-4">
                  <div className="flex flex-wrap items-center justify-between gap-2 rounded border border-slate-200 bg-slate-50 p-2">
                    <div className="flex flex-wrap items-center gap-1">
                      <span className="mr-1 text-[10px] font-semibold uppercase tracking-wide text-slate-500">
                        Delta Range:
                      </span>
                      {(
                        [
                          ["since_bot", "Since Bot Start"],
                          ["1h", "1H"],
                          ["6h", "6H"],
                          ["24h", "24H"],
                          ["7d", "7D"],
                        ] as const
                      ).map(([k, lbl]) => (
                        <button
                          key={k}
                          onClick={() => setHistoryRange(k)}
                          className={`rounded border px-2 py-0.5 text-[10px] font-semibold ${
                            historyRange === k
                              ? "border-slate-900 bg-slate-900 text-white"
                              : "border-slate-200 bg-white text-slate-600 hover:bg-slate-100"
                          }`}
                        >
                          {lbl}
                        </button>
                      ))}
                    </div>
                    <button
                      type="button"
                      onClick={() =>
                        void downloadTradesCsv({
                          botId: bot.bot_id,
                          environment: "INDIA_MAINNET",
                          startTs: resolveHistoryStartTs(historyRange, bot.created_at),
                        }).catch((err) =>
                          setActionErr(err instanceof Error ? err.message : "Failed to export CSV")
                        )
                      }
                      className="flex items-center gap-1 rounded border border-blue-200 bg-blue-50 px-2 py-0.5 text-[10px] font-semibold text-blue-700 hover:bg-blue-100"
                    >
                      <Download className="h-3 w-3" /> Export Coin CSV
                    </button>
                  </div>

                  {historySummary && (
                    <div className="grid grid-cols-2 gap-2 rounded border border-slate-200 bg-white p-2 font-mono-num text-[11px] sm:grid-cols-5">
                      <div>
                        <div className="font-sans text-[10px] text-slate-500">Buys / Sells</div>
                        <div className="font-semibold text-slate-900">
                          {historySummary.buys_count}B / {historySummary.sells_count}S
                        </div>
                      </div>
                      <div>
                        <div className="font-sans text-[10px] text-slate-500">Filled Orders</div>
                        <div className="font-semibold text-emerald-700">{historySummary.filled_orders_count}</div>
                      </div>
                      <div>
                        <div className="font-sans text-[10px] text-slate-500">Cancelled Orders</div>
                        <div className="font-semibold text-slate-700">{historySummary.cancelled_orders_count}</div>
                      </div>
                      <div>
                        <div className="font-sans text-[10px] text-slate-500">Fees + GST</div>
                        <div className="font-semibold text-slate-800">
                          {formatInr(
                            Number(historySummary.total_fees_inr || 0) + Number(historySummary.total_gst_inr || 0)
                          )}
                        </div>
                      </div>
                      <div>
                        <div className="font-sans text-[10px] text-slate-500">Delta Realized PnL</div>
                        <div
                          className={`font-semibold ${
                            Number(historySummary.realized_pnl_inr || 0) >= 0 ? "text-emerald-700" : "text-red-700"
                          }`}
                        >
                          {formatInr(historySummary.realized_pnl_inr, true)}
                        </div>
                      </div>
                    </div>
                  )}

                  <div>
                    <h3 className="mb-1.5 text-[11px] font-semibold uppercase tracking-wide text-slate-500">
                      Delta Executed Fills — {bot.symbol} ({trades.length})
                    </h3>
                    {trades.length === 0 ? (
                      <div className="rounded border border-slate-100 bg-slate-50 p-3 text-center text-slate-500">
                        No {bot.symbol} fills returned from Delta Exchange in this time window.
                      </div>
                    ) : (
                      <table className="w-full text-left">
                        <thead className="border-b border-slate-200 text-[11px] text-slate-500">
                          <tr>
                            <th className="py-1.5 pr-2">Source</th>
                            <th className="py-1.5 pr-2">Side</th>
                            <th className="py-1.5 pr-2">Price ($)</th>
                            <th className="py-1.5 pr-2">Qty</th>
                            <th className="py-1.5 pr-2">Role</th>
                            <th className="py-1.5 pr-2">Fee + 18% GST</th>
                            <th className="py-1.5 pr-2">PnL (₹)</th>
                            <th className="py-1.5">Executed At</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100 font-mono-num">
                          {trades.map((t) => (
                            <tr key={t.fill_id}>
                              <td className="py-1.5 pr-2 font-sans text-[10px]">
                                <span
                                  className={`rounded border px-1.5 py-0.5 font-semibold ${
                                    t.is_bot_order
                                      ? "border-blue-200 bg-blue-50 text-blue-700"
                                      : "border-slate-200 bg-slate-50 text-slate-600"
                                  }`}
                                >
                                  {t.is_bot_order ? "BOT" : "DELTA"}
                                </span>
                              </td>
                              <td className={`py-1.5 pr-2 font-semibold ${t.side === "buy" ? "text-emerald-700" : "text-amber-700"}`}>
                                {t.side.toUpperCase()}
                              </td>
                              <td className="py-1.5 pr-2">{formatUsdSmart(t.price_usd)}</td>
                              <td className="py-1.5 pr-2">{t.size}</td>
                              <td className="py-1.5 pr-2 text-slate-600">{t.role}</td>
                              <td className="py-1.5 pr-2">₹{t.fee_inr} + ₹{t.gst_inr}</td>
                              <td
                                className={`py-1.5 pr-2 font-semibold ${
                                  Number(t.realized_pnl_inr || 0) >= 0 ? "text-emerald-700" : "text-red-700"
                                }`}
                              >
                                {Number(t.realized_pnl_inr || 0) !== 0 ? formatInr(t.realized_pnl_inr, true) : "—"}
                              </td>
                              <td className="py-1.5 font-sans text-slate-500">{fmtTime(t.executed_at)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    )}
                  </div>

                  <div>
                    <h3 className="mb-1.5 text-[11px] font-semibold uppercase tracking-wide text-slate-500">
                      Delta Order History — {bot.symbol} ({ordersHistory.length})
                    </h3>
                    {ordersHistory.length === 0 ? (
                      <div className="rounded border border-slate-100 bg-slate-50 p-3 text-center text-slate-500">
                        No historical {bot.symbol} orders found in this time range on Delta Exchange.
                      </div>
                    ) : (
                      <table className="w-full text-left">
                        <thead className="border-b border-slate-200 text-[11px] text-slate-500">
                          <tr>
                            <th className="py-1.5 pr-2">Order ID</th>
                            <th className="py-1.5 pr-2">Side</th>
                            <th className="py-1.5 pr-2">State</th>
                            <th className="py-1.5 pr-2">Filled / Size</th>
                            <th className="py-1.5 pr-2">Limit ($)</th>
                            <th className="py-1.5 pr-2">Avg Fill ($)</th>
                            <th className="py-1.5">Time</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100 font-mono-num">
                          {ordersHistory.map((o) => (
                            <tr key={o.order_id}>
                              <td className="py-1.5 pr-2 text-slate-700">#{o.order_id}</td>
                              <td className={`py-1.5 pr-2 font-semibold ${o.side === "buy" ? "text-emerald-700" : "text-amber-700"}`}>
                                {o.side.toUpperCase()}
                              </td>
                              <td className="py-1.5 pr-2 font-sans text-[10px]">
                                <span
                                  className={`rounded border px-1.5 py-0.5 font-semibold ${
                                    o.state === "cancelled"
                                      ? "border-slate-200 bg-slate-100 text-slate-600"
                                      : "border-emerald-200 bg-emerald-50 text-emerald-700"
                                  }`}
                                >
                                  {o.state.toUpperCase()}
                                </span>
                              </td>
                              <td className="py-1.5 pr-2">
                                {o.filled_size}/{o.size}
                              </td>
                              <td className="py-1.5 pr-2">{o.limit_price_usd ? formatUsdSmart(o.limit_price_usd) : "—"}</td>
                              <td className="py-1.5 pr-2">{o.avg_fill_price_usd ? formatUsdSmart(o.avg_fill_price_usd) : "—"}</td>
                              <td className="py-1.5 font-sans text-slate-500">{fmtTime(o.updated_at || o.created_at)}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    )}
                  </div>

                  {closedLots.length > 0 && (
                    <div>
                      <h3 className="mb-1.5 text-[11px] font-semibold uppercase tracking-wide text-slate-500">
                        Session Realized Profit Closures ({closedLots.length} lots · {pnlLedger.length} events)
                      </h3>
                      <table className="w-full text-left">
                        <thead className="border-b border-slate-200 text-[11px] text-slate-500">
                          <tr>
                            <th className="py-1.5 pr-2">Lot #</th>
                            <th className="py-1.5 pr-2">Buy ($)</th>
                            <th className="py-1.5 pr-2">Sell ($)</th>
                            <th className="py-1.5 pr-2">Qty</th>
                            <th className="py-1.5">Net Profit (₹)</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-slate-100 font-mono-num">
                          {closedLots.map((l) => (
                            <tr key={l.lot_id}>
                              <td className="py-1.5 pr-2">#{l.sequence_no}</td>
                              <td className="py-1.5 pr-2">{formatUsdSmart(l.entry_price_usd)}</td>
                              <td className="py-1.5 pr-2">{formatUsdSmart(l.actual_exit_price_usd)}</td>
                              <td className="py-1.5 pr-2">{l.contracts}</td>
                              <td className={`py-1.5 font-semibold ${Number(l.net_realized_pnl_inr) >= 0 ? "text-emerald-700" : "text-red-700"}`}>
                                {formatInr(l.net_realized_pnl_inr, true)}
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  )}
                </div>
              ) : detailTab === "timeline" ? (
                <table className="w-full text-left">
                  <thead className="border-b border-slate-200 text-[11px] text-slate-500">
                    <tr>
                      <th className="py-1.5 pr-2">Action</th>
                      <th className="py-1.5 pr-2">Price ($)</th>
                      <th className="py-1.5 pr-2">New Center (C)</th>
                      <th className="py-1.5 pr-2">Next Buy</th>
                      <th className="py-1.5 pr-2">Net Held</th>
                      <th className="py-1.5 pr-2">Net PnL (₹)</th>
                      <th className="py-1.5">Time</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-slate-100 font-mono-num">
                    {execPoints.map((e) => (
                      <tr key={e.event_id}>
                        <td className="py-1.5 pr-2 font-semibold text-slate-800">{e.action}</td>
                        <td className="py-1.5 pr-2">{formatUsdSmart(e.execution_price_usd)}</td>
                        <td className="py-1.5 pr-2 text-blue-700">{formatUsdSmart(e.new_center_usd)}</td>
                        <td className="py-1.5 pr-2 text-emerald-700">
                          {e.next_buy_after_usd ? formatUsdSmart(e.next_buy_after_usd) : "—"}
                        </td>
                        <td className="py-1.5 pr-2">{e.net_contracts_after}</td>
                        <td className="py-1.5 pr-2 text-emerald-700">
                          {e.net_pnl_inr ? formatInr(e.net_pnl_inr, true) : "—"}
                        </td>
                        <td className="py-1.5 font-sans text-slate-500">{fmtTime(e.executed_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              ) : (
                <pre className="overflow-auto rounded border border-slate-200 bg-slate-50 p-3 font-mono-num text-[11px] text-slate-800">
                  {JSON.stringify({ bot, exchangeOrders, openLots, recentTrades: trades.slice(0, 10) }, null, 2)}
                </pre>
              )}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
