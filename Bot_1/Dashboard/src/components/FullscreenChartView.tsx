"use client";

import { useEffect, useState } from "react";
import { X } from "lucide-react";
import { TradingViewPositionChart } from "@/components/TradingViewPositionChart";
import { BOT_STATUS_META, formatInr, formatUsdSmart } from "@/lib/envMeta";
import type { BotDocument, ExecutionPoint, MarketQuote, PositionLot } from "@/lib/types";

interface Props {
  bot: BotDocument;
  liveQuote?: MarketQuote;
  openLots: PositionLot[];
  executionPoints: ExecutionPoint[];
  onClose: () => void;
}

export function FullscreenChartView({
  bot,
  liveQuote,
  openLots,
  executionPoints,
  onClose,
}: Props) {
  const [chartHeight, setChartHeight] = useState(560);

  useEffect(() => {
    const updateH = () => {
      setChartHeight(Math.max(420, window.innerHeight - 285));
    };
    updateH();
    window.addEventListener("resize", updateH);
    return () => window.removeEventListener("resize", updateH);
  }, []);

  const ltp = liveQuote?.ltp || bot.last_observed_ltp_usd || bot.center_point_usd;
  const statusMeta = BOT_STATUS_META[bot.status] || {
    label: bot.status,
    badgeClass: "bg-slate-50 text-slate-700 border-slate-200",
  };

  return (
    <section className="overflow-hidden rounded-xl border border-slate-200 bg-white">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 bg-slate-900 px-4 py-2.5 text-slate-100">
        <div className="flex flex-wrap items-center gap-2.5">
          <span className="text-sm font-bold tracking-wide text-white">{bot.symbol}</span>
          <span className="text-xs font-medium text-slate-400">{bot.name}</span>
          <span className={`rounded border px-2 py-0.5 text-[11px] font-semibold ${statusMeta.badgeClass}`}>
            {statusMeta.label}
          </span>
          <div className="hidden flex-wrap items-center gap-3 font-mono-num text-xs text-slate-300 md:flex">
            <span>LTP: <strong className="text-white">{formatUsdSmart(ltp)}</strong></span>
            <span>Center C: <strong className="text-blue-400">{formatUsdSmart(bot.center_point_usd)}</strong></span>
            <span>Next Buy: <strong className="text-emerald-400">{bot.next_buy_price_usd ? formatUsdSmart(bot.next_buy_price_usd) : "Paused"}</strong></span>
            <span>Next Sell: <strong className="text-amber-400">{bot.next_sell_price_usd ? formatUsdSmart(bot.next_sell_price_usd) : "0 Held"}</strong></span>
            <span>Held: <strong className="text-white">+{bot.exchange_net_position.net_contracts} cts</strong></span>
            <span>PnL: <strong className="text-emerald-400">{formatInr(bot.stats_inr.net_realized_pnl_inr, true)}</strong></span>
          </div>
        </div>

        <button
          onClick={onClose}
          className="flex items-center gap-1 rounded border border-slate-600 bg-white px-3 py-1 text-xs font-semibold text-slate-900 hover:bg-slate-100"
        >
          <X className="h-3.5 w-3.5" /> Close
        </button>
      </div>

      <div className="p-3.5">
        <TradingViewPositionChart
          bot={bot}
          openLots={openLots}
          executionPoints={executionPoints}
          liveLtp={ltp}
          height={chartHeight}
          variant="fullscreen"
        />
      </div>
    </section>
  );
}
