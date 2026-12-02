"use client";

import type { ReactNode } from "react";
import { useEffect, useRef, useState } from "react";
import {
  ColorType,
  CrosshairMode,
  IChartApi,
  IPriceLine,
  ISeriesApi,
  LineStyle,
  SeriesMarker,
  Time,
  createChart,
} from "lightweight-charts";
import { Maximize2, RefreshCw } from "lucide-react";
import { engineApi } from "@/lib/api";
import { formatUsdSmart } from "@/lib/envMeta";
import type { BotDocument, ExecutionPoint, PositionLot } from "@/lib/types";

interface Props {
  bot: BotDocument;
  openLots?: PositionLot[];
  executionPoints?: ExecutionPoint[];
  liveLtp?: string | null;
  height?: number;
  variant?: "compact" | "expanded" | "fullscreen";
  headerAction?: ReactNode;
}

const RESOLUTIONS = ["1m", "5m", "15m", "1h", "4h", "1d"];

export function TradingViewPositionChart({
  bot,
  openLots = [],
  executionPoints = [],
  liveLtp,
  height = 240,
  variant = "expanded",
  headerAction,
}: Props) {
  const containerRef = useRef<HTMLDivElement | null>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const seriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const linesRef = useRef<IPriceLine[]>([]);
  const lastBarRef = useRef<{ time: Time; open: number; high: number; low: number; close: number } | null>(null);

  const isCompact = variant === "compact";
  const [resolution, setResolution] = useState(isCompact ? "15m" : "15m");
  const [showSellLines, setShowSellLines] = useState(true);
  const [showMarkers, setShowMarkers] = useState(true);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [ohlcReadout, setOhlcReadout] = useState<string>("");

  useEffect(() => {
    if (!containerRef.current) return;
    const chart = createChart(containerRef.current, {
      width: containerRef.current.clientWidth,
      height,
      layout: {
        background: { type: ColorType.Solid, color: "#FFFFFF" },
        textColor: "#334155",
        fontSize: isCompact ? 10 : 11,
      },
      grid: {
        vertLines: { color: "#F1F5F9" },
        horzLines: { color: "#F1F5F9" },
      },
      crosshair: { mode: CrosshairMode.Normal },
      rightPriceScale: { borderColor: "#E2E8F0" },
      timeScale: { borderColor: "#E2E8F0", timeVisible: true, secondsVisible: false },
    });

    const candleSeries = chart.addCandlestickSeries({
      upColor: "#059669",
      downColor: "#DC2626",
      borderVisible: false,
      wickUpColor: "#059669",
      wickDownColor: "#DC2626",
    });

    chart.subscribeCrosshairMove((param) => {
      if (!param.time || !param.seriesData) {
        setOhlcReadout("");
        return;
      }
      const bar = param.seriesData.get(candleSeries) as
        | { open: number; high: number; low: number; close: number }
        | undefined;
      if (bar) {
        setOhlcReadout(
          `O ${formatUsdSmart(bar.open)}  H ${formatUsdSmart(bar.high)}  L ${formatUsdSmart(bar.low)}  C ${formatUsdSmart(bar.close)}`
        );
      }
    });

    chartRef.current = chart;
    seriesRef.current = candleSeries;

    const ro = new ResizeObserver(() => {
      if (containerRef.current && chartRef.current) {
        chartRef.current.applyOptions({ width: containerRef.current.clientWidth });
      }
    });
    ro.observe(containerRef.current);

    return () => {
      ro.disconnect();
      chart.remove();
      chartRef.current = null;
      seriesRef.current = null;
      linesRef.current = [];
      lastBarRef.current = null;
    };
  }, [height, isCompact]);

  const loadCandles = async () => {
    setLoading(true);
    setError(null);
    try {
      const res = await engineApi.getCandles(bot.symbol, resolution);
      const barMap = new Map<number, { time: Time; open: number; high: number; low: number; close: number }>();
      for (const c of res.candles || []) {
        const t = Number(c.time);
        const o = Number(c.open);
        const h = Number(c.high);
        const l = Number(c.low);
        const cl = Number(c.close);
        if (Number.isFinite(t) && t > 0 && Number.isFinite(o) && Number.isFinite(h) && Number.isFinite(l) && Number.isFinite(cl)) {
          barMap.set(t, { time: t as Time, open: o, high: h, low: l, close: cl });
        }
      }
      const bars = Array.from(barMap.values()).sort((a, b) => Number(a.time) - Number(b.time));

      if (seriesRef.current) {
        if (bars.length > 0) {
          seriesRef.current.setData(bars);
          lastBarRef.current = bars[bars.length - 1];
        } else {
          const fallbackPx = Number(liveLtp || bot.center_point_usd || 60000);
          const nowSec = Math.floor(Date.now() / 1000) as Time;
          const fb = { time: nowSec, open: fallbackPx, high: fallbackPx, low: fallbackPx, close: fallbackPx };
          seriesRef.current.setData([fb]);
          lastBarRef.current = fb;
        }
        chartRef.current?.timeScale().fitContent();
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load candles");
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    loadCandles();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bot.symbol, resolution]);

  // Live tick candle tip pulse from WebSocket LTP
  useEffect(() => {
    const px = Number(liveLtp);
    const last = lastBarRef.current;
    if (!seriesRef.current || !last || !Number.isFinite(px) || px <= 0) return;
    const updated = {
      time: last.time,
      open: last.open,
      high: Math.max(last.high, px),
      low: Math.min(last.low, px),
      close: px,
    };
    lastBarRef.current = updated;
    try {
      seriesRef.current.update(updated);
    } catch {
      // ignore out-of-order edge updates
    }
  }, [liveLtp]);

  // Draw Horizontal Trigger Lines + Execution Markers
  useEffect(() => {
    const series = seriesRef.current;
    if (!series) return;

    for (const line of linesRef.current) {
      series.removePriceLine(line);
    }
    linesRef.current = [];

    const addLine = (
      price: number,
      color: string,
      lineStyle: LineStyle,
      title: string,
      lineWidth: 1 | 2 | 3 | 4 = 1
    ) => {
      if (!Number.isFinite(price) || price <= 0) return;
      linesRef.current.push(
        series.createPriceLine({
          price,
          color,
          lineWidth,
          lineStyle,
          axisLabelVisible: true,
          title,
        })
      );
    };

    // Center Point (C)
    addLine(Number(bot.center_point_usd), "#2563EB", LineStyle.Dashed, "C", 2);

    // 5x5 Sliding Window Buy Lines (B1..B5 below C)
    const buySlots = bot.active_buy_orders || [];
    if (buySlots.length > 0) {
      const limit = isCompact ? 3 : 5;
      buySlots.slice(0, limit).forEach((slot) => {
        const px = Number(slot.target_price_usd);
        addLine(
          px,
          slot.rung_index === 1 ? "#059669" : "#34D399",
          slot.rung_index === 1 ? LineStyle.Dashed : LineStyle.Dotted,
          isCompact ? `B${slot.rung_index}` : `B${slot.rung_index} (+${slot.size})`,
          slot.rung_index === 1 ? 2 : 1
        );
      });
    } else if (bot.next_buy_price_usd) {
      addLine(Number(bot.next_buy_price_usd), "#059669", LineStyle.Dashed, "BUY", 1);
    }

    // 5x5 Sliding Window Sell Lines (S1..S5 above C)
    if (showSellLines) {
      const sellSlots = bot.active_sell_orders || [];
      if (sellSlots.length > 0) {
        const limit = isCompact ? 3 : 5;
        sellSlots.slice(0, limit).forEach((slot) => {
          const px = Number(slot.target_price_usd);
          addLine(
            px,
            slot.rung_index === 1 ? "#D97706" : "#F59E0B",
            slot.rung_index === 1 ? LineStyle.Dashed : LineStyle.Dotted,
            slot.state === "queued_band"
              ? `S${slot.rung_index} (Q)`
              : isCompact
              ? `S${slot.rung_index}`
              : `S${slot.rung_index} (-${slot.size})`,
            slot.rung_index === 1 ? 2 : 1
          );
        });
      } else if (bot.next_sell_price_usd) {
        addLine(Number(bot.next_sell_price_usd), "#D97706", LineStyle.Dashed, "SELL", 2);
      }
    }

    // Upper Buy Ceiling
    if (bot.max_buy_price_usd) {
      addLine(Number(bot.max_buy_price_usd), "#DC2626", LineStyle.Dashed, "CEIL", 1);
    }

    // Open Lots (only show lot breakdown lines in expanded/fullscreen or top 3 in compact)
    const lotLimit = isCompact ? 3 : 20;
    for (const lot of openLots.filter((l) => l.remaining_contracts > 0).slice(0, lotLimit)) {
      addLine(
        Number(lot.entry_price_usd),
        "#10B981",
        LineStyle.Solid,
        `#${lot.sequence_no} (+${lot.remaining_contracts})`,
        1
      );
    }

    if (showMarkers && executionPoints.length > 0) {
      const sortedPts = executionPoints
        .filter((e) => e.action === "ADD_LONG" || e.action === "SUBTRACT_PROFIT" || e.action === "ADOPTED_HOLDINGS")
        .map((e) => {
          const rawTs = Math.floor(new Date(e.executed_at).getTime() / 1000);
          return { e, ts: Number.isFinite(rawTs) ? rawTs : Math.floor(Date.now() / 1000) };
        })
        .sort((a, b) => a.ts - b.ts);

      let prevTs = 0;
      const markers: SeriesMarker<Time>[] = sortedPts.map(({ e, ts }) => {
        const safeTs = ts <= prevTs ? prevTs + 1 : ts;
        prevTs = safeTs;
        const isBuy = e.action === "ADD_LONG" || e.action === "ADOPTED_HOLDINGS";
        return {
          time: safeTs as Time,
          position: isBuy ? "belowBar" : "aboveBar",
          color: e.action === "ADOPTED_HOLDINGS" ? "#2563EB" : isBuy ? "#059669" : "#D97706",
          shape: isBuy ? "arrowUp" : "arrowDown",
          text: isCompact
            ? isBuy
              ? `B+${e.contracts_delta}`
              : `S${e.contracts_delta}`
            : e.action === "ADOPTED_HOLDINGS"
            ? `Adopted +${e.contracts_delta} @ ${formatUsdSmart(e.execution_price_usd)}`
            : isBuy
            ? `B +${e.contracts_delta} @ ${formatUsdSmart(e.execution_price_usd)}`
            : `S ${e.contracts_delta} (+₹${e.net_pnl_inr || "0"})`,
        };
      });
      series.setMarkers(markers);
    } else {
      series.setMarkers([]);
    }
  }, [
    bot.center_point_usd,
    bot.max_buy_price_usd,
    bot.next_buy_price_usd,
    bot.next_sell_price_usd,
    bot.active_buy_orders,
    bot.active_sell_orders,
    openLots,
    executionPoints,
    showSellLines,
    showMarkers,
    isCompact,
  ]);

  const timeframes = isCompact ? ["5m", "15m", "1h"] : RESOLUTIONS;

  return (
    <div className="overflow-hidden rounded border border-slate-200 bg-white">
      <div className="flex flex-wrap items-center justify-between gap-1.5 border-b border-slate-200 bg-slate-50 px-2.5 py-1.5">
        <div className="flex flex-wrap items-center gap-1">
          {timeframes.map((tf) => (
            <button
              key={tf}
              onClick={() => setResolution(tf)}
              className={`rounded border px-1.5 py-0.5 text-[10px] font-semibold ${
                resolution === tf
                  ? "border-blue-300 bg-blue-50 text-blue-700"
                  : "border-slate-200 bg-white text-slate-600 hover:text-slate-900"
              }`}
            >
              {tf}
            </button>
          ))}
          <span className="ml-1 truncate font-mono-num text-[10px] text-slate-500">
            {ohlcReadout || `${bot.symbol} · ${formatUsdSmart(liveLtp || bot.center_point_usd)}`}
          </span>
        </div>

        <div className="flex items-center gap-1.5 text-[10px]">
          {!isCompact && (
            <>
              <label className="flex cursor-pointer items-center gap-1 text-slate-600">
                <input
                  type="checkbox"
                  checked={showSellLines}
                  onChange={(e) => setShowSellLines(e.target.checked)}
                  className="accent-amber-600"
                />
                <span>Sell</span>
              </label>
              <label className="flex cursor-pointer items-center gap-1 text-slate-600">
                <input
                  type="checkbox"
                  checked={showMarkers}
                  onChange={(e) => setShowMarkers(e.target.checked)}
                  className="accent-emerald-600"
                />
                <span>Markers</span>
              </label>
            </>
          )}
          <button
            onClick={() => chartRef.current?.timeScale().fitContent()}
            title="Fit chart"
            className="rounded border border-slate-200 bg-white p-1 text-slate-600 hover:bg-slate-100"
          >
            <Maximize2 className="h-3 w-3" />
          </button>
          <button
            onClick={loadCandles}
            title="Reload candles"
            className="rounded border border-slate-200 bg-white p-1 text-slate-600 hover:bg-slate-100"
          >
            <RefreshCw className={`h-3 w-3 ${loading ? "animate-spin" : ""}`} />
          </button>
          {headerAction}
        </div>
      </div>

      {error && (
        <div className="border-b border-red-200 bg-red-50 px-2.5 py-1 text-[10px] text-red-700">
          {error}
        </div>
      )}

      <div ref={containerRef} className="w-full" style={{ height }} />

      {!isCompact && (
        <div className="flex flex-wrap items-center gap-4 border-t border-slate-100 bg-white px-3 py-1.5 text-[10px] text-slate-600">
          <span className="flex items-center gap-1">
            <span className="inline-block h-0.5 w-3 bg-blue-600" /> Center (C)
          </span>
          <span className="flex items-center gap-1">
            <span className="inline-block h-0.5 w-3 bg-emerald-600" /> Next Buy / Open Lot
          </span>
          <span className="flex items-center gap-1">
            <span className="inline-block h-0.5 w-3 bg-amber-600" /> Next Sell Target
          </span>
          <span className="flex items-center gap-1">
            <span className="inline-block h-0.5 w-3 bg-red-600" /> Buy Ceiling
          </span>
        </div>
      )}
    </div>
  );
}
