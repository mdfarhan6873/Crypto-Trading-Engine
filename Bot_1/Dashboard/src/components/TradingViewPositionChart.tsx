"use client";

import type { ReactNode } from "react";
import { useCallback, useEffect, useRef, useState } from "react";
import {
  ColorType,
  CrosshairMode,
  IChartApi,
  IPriceLine,
  ISeriesApi,
  LineStyle,
  SeriesMarker,
  TickMarkType,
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
const RESOLUTION_SECONDS: Record<string, number> = {
  "1m": 60,
  "5m": 300,
  "15m": 900,
  "1h": 3600,
  "4h": 14400,
  "1d": 86400,
};

interface CandleBar {
  time: Time;
  open: number;
  high: number;
  low: number;
  close: number;
}

interface CandleExecBucket {
  barTime: number;
  buys: number;
  buyQty: number;
  adoptedOnly: boolean;
  sells: number;
  sellQty: number;
  pnlInr: number;
}

function toEpochMs(t: Time): number | null {
  if (typeof t === "number") return t * 1000;
  if (typeof t === "string") {
    const ms = Date.parse(t);
    return Number.isFinite(ms) ? ms : null;
  }
  if (t && typeof t === "object" && "year" in t && "month" in t && "day" in t) {
    return Date.UTC(t.year, t.month - 1, t.day);
  }
  return null;
}

function formatLocalTickMark(t: Time, tickMarkType: TickMarkType): string | null {
  const ms = toEpochMs(t);
  if (ms === null) return null;
  const d = new Date(ms);
  if (tickMarkType === TickMarkType.Year) {
    return String(d.getFullYear());
  }
  if (tickMarkType === TickMarkType.Month) {
    return d.toLocaleDateString("en-IN", { month: "short" });
  }
  if (tickMarkType === TickMarkType.DayOfMonth) {
    return d.toLocaleDateString("en-IN", { day: "2-digit", month: "short" });
  }
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${hh}:${mm}`;
}

function formatLocalCrosshairTime(t: Time): string {
  const ms = toEpochMs(t);
  if (ms === null) return String(t);
  const d = new Date(ms);
  const dd = d.toLocaleDateString("en-IN", { day: "2-digit", month: "short" });
  const hh = String(d.getHours()).padStart(2, "0");
  const mm = String(d.getMinutes()).padStart(2, "0");
  return `${dd} ${hh}:${mm}`;
}

function snapTimestampToBar(tsSec: number, bars: CandleBar[], resSecs: number): number | null {
  if (bars.length === 0) return null;
  const firstTs = Number(bars[0].time);
  const lastTs = Number(bars[bars.length - 1].time);
  if (!Number.isFinite(firstTs) || !Number.isFinite(lastTs)) return null;
  if (tsSec < firstTs || tsSec > lastTs + resSecs) return null;

  let lo = 0;
  let hi = bars.length - 1;
  let matched = firstTs;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const midTs = Number(bars[mid].time);
    if (midTs <= tsSec) {
      matched = midTs;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return matched;
}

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
  const barsRef = useRef<CandleBar[]>([]);
  const lastBarRef = useRef<CandleBar | null>(null);
  const execBucketsRef = useRef<Map<number, CandleExecBucket>>(new Map());
  const initialZoomDoneRef = useRef(false);

  const isCompact = variant === "compact";
  const [resolution, setResolution] = useState("15m");
  const [showSellLines, setShowSellLines] = useState(true);
  const [showMarkers, setShowMarkers] = useState(true);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [ohlcReadout, setOhlcReadout] = useState<string>("");
  const [barsRevision, setBarsRevision] = useState(0);

  const resolutionRef = useRef(resolution);
  resolutionRef.current = resolution;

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
      localization: {
        timeFormatter: formatLocalCrosshairTime,
      },
      rightPriceScale: { borderColor: "#E2E8F0" },
      timeScale: {
        borderColor: "#E2E8F0",
        timeVisible: true,
        secondsVisible: false,
        rightOffset: 3,
        tickMarkFormatter: formatLocalTickMark,
      },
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
        const base = `O ${formatUsdSmart(bar.open)} H ${formatUsdSmart(bar.high)} L ${formatUsdSmart(bar.low)} C ${formatUsdSmart(bar.close)}`;
        const tsNum = typeof param.time === "number" ? param.time : null;
        const exec = tsNum !== null ? execBucketsRef.current.get(tsNum) : undefined;
        if (exec) {
          const parts: string[] = [];
          if (exec.buys > 0) parts.push(`${exec.buys}B (+${exec.buyQty})`);
          if (exec.sells > 0) {
            const sign = exec.pnlInr >= 0 ? "+" : "";
            parts.push(`${exec.sells}S (${sign}₹${exec.pnlInr.toFixed(2)})`);
          }
          setOhlcReadout(`${base} · ${parts.join(" · ")}`);
        } else {
          setOhlcReadout(base);
        }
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
      barsRef.current = [];
      lastBarRef.current = null;
      initialZoomDoneRef.current = false;
    };
  }, [height, isCompact]);

  const loadCandles = useCallback(
    async (preserveViewport = false) => {
      if (!preserveViewport) {
        setLoading(true);
      }
      setError(null);
      try {
        const res = await engineApi.getCandles(bot.symbol, resolution);
        const barMap = new Map<number, CandleBar>();
        for (const c of res.candles || []) {
          const t = Number(c.time);
          const o = Number(c.open);
          const h = Number(c.high);
          const l = Number(c.low);
          const cl = Number(c.close);
          if (
            Number.isFinite(t) &&
            t > 0 &&
            Number.isFinite(o) &&
            Number.isFinite(h) &&
            Number.isFinite(l) &&
            Number.isFinite(cl)
          ) {
            barMap.set(t, { time: t as Time, open: o, high: h, low: l, close: cl });
          }
        }
        const bars = Array.from(barMap.values()).sort((a, b) => Number(a.time) - Number(b.time));

        if (!seriesRef.current) return;

        if (preserveViewport && barsRef.current.length > 0 && bars.length > 0 && lastBarRef.current) {
          const prevLastTs = Number(lastBarRef.current.time);
          for (const b of bars) {
            const bTs = Number(b.time);
            if (bTs >= prevLastTs) {
              if (bTs === prevLastTs) {
                barsRef.current[barsRef.current.length - 1] = b;
              } else {
                barsRef.current.push(b);
              }
              lastBarRef.current = b;
              try {
                seriesRef.current.update(b);
              } catch {
                // ignore out-of-order incremental updates
              }
            }
          }
          setBarsRevision((v) => v + 1);
          return;
        }

        if (bars.length > 0) {
          barsRef.current = bars;
          seriesRef.current.setData(bars);
          lastBarRef.current = bars[bars.length - 1];
          if (!initialZoomDoneRef.current || !preserveViewport) {
            if (bars.length > 84) {
              chartRef.current?.timeScale().setVisibleLogicalRange({
                from: bars.length - 84,
                to: bars.length + 3,
              });
            } else {
              chartRef.current?.timeScale().fitContent();
            }
            initialZoomDoneRef.current = true;
          }
        } else {
          const fallbackPx = Number(liveLtp || bot.center_point_usd || 60000);
          const nowSec = Math.floor(Date.now() / 1000) as Time;
          const fb: CandleBar = {
            time: nowSec,
            open: fallbackPx,
            high: fallbackPx,
            low: fallbackPx,
            close: fallbackPx,
          };
          barsRef.current = [fb];
          seriesRef.current.setData([fb]);
          lastBarRef.current = fb;
          chartRef.current?.timeScale().fitContent();
          initialZoomDoneRef.current = true;
        }
        setBarsRevision((v) => v + 1);
      } catch (err) {
        if (!preserveViewport) {
          setError(err instanceof Error ? err.message : "Failed to load candles");
        }
      } finally {
        if (!preserveViewport) {
          setLoading(false);
        }
      }
    },
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [bot.symbol, resolution]
  );

  useEffect(() => {
    initialZoomDoneRef.current = false;
    void loadCandles(false);
    const interval = window.setInterval(() => {
      void loadCandles(true);
    }, 60000);
    return () => window.clearInterval(interval);
  }, [loadCandles]);

  // Live tick candle pulse + automatic new bar rollover when timeframe crosses a boundary
  useEffect(() => {
    const px = Number(liveLtp);
    const last = lastBarRef.current;
    if (!seriesRef.current || !last || !Number.isFinite(px) || px <= 0) return;

    const resSecs = RESOLUTION_SECONDS[resolutionRef.current] ?? 900;
    const nowSec = Math.floor(Date.now() / 1000);
    const bucketTime = Math.floor(nowSec / resSecs) * resSecs;
    const lastTime = Number(last.time);

    if (bucketTime > lastTime) {
      const nextBar: CandleBar = {
        time: bucketTime as Time,
        open: last.close,
        high: Math.max(last.close, px),
        low: Math.min(last.close, px),
        close: px,
      };
      barsRef.current.push(nextBar);
      lastBarRef.current = nextBar;
      try {
        seriesRef.current.update(nextBar);
        setBarsRevision((v) => v + 1);
      } catch {
        // ignore out-of-order edge updates
      }
      return;
    }

    const updated: CandleBar = {
      time: last.time,
      open: last.open,
      high: Math.max(last.high, px),
      low: Math.min(last.low, px),
      close: px,
    };
    if (barsRef.current.length > 0) {
      barsRef.current[barsRef.current.length - 1] = updated;
    }
    lastBarRef.current = updated;
    try {
      seriesRef.current.update(updated);
    } catch {
      // ignore out-of-order edge updates
    }
  }, [liveLtp]);

  // Draw Decluttered Horizontal Trigger Lines + Per-Candle Aggregated Markers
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
      lineWidth: 1 | 2 | 3 | 4 = 1,
      axisLabelVisible = true
    ) => {
      if (!Number.isFinite(price) || price <= 0) return;
      linesRef.current.push(
        series.createPriceLine({
          price,
          color,
          lineWidth,
          lineStyle,
          axisLabelVisible,
          title,
        })
      );
    };

    const refPrice = Number(liveLtp || bot.center_point_usd || 0);

    // Center Point (C)
    addLine(Number(bot.center_point_usd), "#2563EB", LineStyle.Dashed, "C", 2, true);

    // 5x5 Sliding Window Buy Lines (full axis badge only on primary B1 to prevent Y-axis overlap)
    const buySlots = bot.active_buy_orders || [];
    if (buySlots.length > 0) {
      const limit = isCompact ? 1 : 5;
      buySlots.slice(0, limit).forEach((slot) => {
        const px = Number(slot.target_price_usd);
        const isPrimary = slot.rung_index === 1;
        addLine(
          px,
          isPrimary ? "#059669" : "#34D399",
          isPrimary ? LineStyle.Dashed : LineStyle.Dotted,
          isPrimary ? (isCompact ? "B1" : `B1 (+${slot.size})`) : "",
          isPrimary ? 2 : 1,
          isPrimary
        );
      });
    } else if (bot.next_buy_price_usd) {
      addLine(Number(bot.next_buy_price_usd), "#059669", LineStyle.Dashed, "BUY", 1, true);
    }

    // 5x5 Sliding Window Sell Lines (full axis badge only on primary S1)
    if (showSellLines) {
      const sellSlots = bot.active_sell_orders || [];
      if (sellSlots.length > 0) {
        const limit = isCompact ? 1 : 5;
        sellSlots.slice(0, limit).forEach((slot) => {
          const px = Number(slot.target_price_usd);
          const isPrimary = slot.rung_index === 1;
          addLine(
            px,
            isPrimary ? "#D97706" : "#F59E0B",
            isPrimary ? LineStyle.Dashed : LineStyle.Dotted,
            isPrimary
              ? slot.state === "queued_band"
                ? "S1 (Q)"
                : isCompact
                ? "S1"
                : `S1 (-${slot.size})`
              : "",
            isPrimary ? 2 : 1,
            isPrimary
          );
        });
      } else if (bot.next_sell_price_usd) {
        addLine(Number(bot.next_sell_price_usd), "#D97706", LineStyle.Dashed, "SELL", 2, true);
      }
    }

    // Upper Buy Ceiling (keep axis label hidden if far away from active price range)
    if (bot.max_buy_price_usd) {
      const ceilPx = Number(bot.max_buy_price_usd);
      const nearPrice = refPrice > 0 && Math.abs(ceilPx - refPrice) / refPrice <= 0.35;
      addLine(ceilPx, "#DC2626", LineStyle.Dashed, nearPrice ? "CEIL" : "", 1, nearPrice);
    }

    // Open Lots (clean entry horizontal guides without piling pills onto the price axis)
    if (!isCompact) {
      const activeOpenLots = openLots.filter((l) => l.remaining_contracts > 0);
      const lotLimit = variant === "fullscreen" ? 12 : 5;
      const showLotBadge = variant === "fullscreen" && activeOpenLots.length <= 3;
      for (const lot of activeOpenLots.slice(0, lotLimit)) {
        addLine(
          Number(lot.entry_price_usd),
          "#10B981",
          LineStyle.Solid,
          showLotBadge ? `#${lot.sequence_no}` : "",
          1,
          showLotBadge
        );
      }
    }

    // Aggregate execution markers per candle bar so high-frequency grids stay readable
    const resSecs = RESOLUTION_SECONDS[resolution] ?? 900;
    const bars = barsRef.current;
    const bucketMap = new Map<number, CandleExecBucket>();

    for (const e of executionPoints) {
      if (e.action !== "ADD_LONG" && e.action !== "SUBTRACT_PROFIT" && e.action !== "ADOPTED_HOLDINGS") {
        continue;
      }
      const rawTs = Math.floor(new Date(e.executed_at).getTime() / 1000);
      if (!Number.isFinite(rawTs)) continue;
      const barTime = snapTimestampToBar(rawTs, bars, resSecs);
      if (barTime === null) continue;

      let bucket = bucketMap.get(barTime);
      if (!bucket) {
        bucket = {
          barTime,
          buys: 0,
          buyQty: 0,
          adoptedOnly: true,
          sells: 0,
          sellQty: 0,
          pnlInr: 0,
        };
        bucketMap.set(barTime, bucket);
      }

      if (e.action === "ADD_LONG" || e.action === "ADOPTED_HOLDINGS") {
        bucket.buys += 1;
        bucket.buyQty += Math.abs(Number(e.contracts_delta) || 0);
        if (e.action !== "ADOPTED_HOLDINGS") {
          bucket.adoptedOnly = false;
        }
      } else {
        bucket.sells += 1;
        bucket.sellQty += Math.abs(Number(e.contracts_delta) || 0);
        bucket.pnlInr += Number(e.net_pnl_inr) || 0;
      }
    }

    execBucketsRef.current = bucketMap;

    if (showMarkers && bucketMap.size > 0) {
      const sortedBuckets = Array.from(bucketMap.values()).sort((a, b) => a.barTime - b.barTime);
      const markers: SeriesMarker<Time>[] = [];
      for (const b of sortedBuckets) {
        if (b.buys > 0) {
          markers.push({
            time: b.barTime as Time,
            position: "belowBar",
            color: b.adoptedOnly ? "#2563EB" : "#059669",
            shape: "arrowUp",
            size: 1,
            text: isCompact ? undefined : b.buys > 1 ? `B×${b.buys}` : "B",
          });
        }
        if (b.sells > 0) {
          markers.push({
            time: b.barTime as Time,
            position: "aboveBar",
            color: "#D97706",
            shape: "arrowDown",
            size: 1,
            text: isCompact ? undefined : b.sells > 1 ? `S×${b.sells}` : "S",
          });
        }
      }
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
    variant,
    resolution,
    barsRevision,
    liveLtp,
  ]);

  const timeframes = isCompact ? ["5m", "15m", "1h"] : RESOLUTIONS;

  return (
    <div className="overflow-hidden rounded border border-slate-200 bg-white">
      <div className="flex flex-wrap items-center justify-between gap-1.5 border-b border-slate-200 bg-slate-50 px-2.5 py-1.5">
        <div className="flex min-w-0 flex-1 flex-wrap items-center gap-1">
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
            title="Fit all loaded candles"
            className="rounded border border-slate-200 bg-white p-1 text-slate-600 hover:bg-slate-100"
          >
            <Maximize2 className="h-3 w-3" />
          </button>
          <button
            onClick={() => void loadCandles(false)}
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
        <div className="flex flex-wrap items-center justify-between gap-2 border-t border-slate-100 bg-white px-3 py-1.5 text-[10px] text-slate-600">
          <div className="flex flex-wrap items-center gap-4">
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
          <span className="text-[10px] text-slate-400">Hover any candle for B/S fill breakdown · Local time</span>
        </div>
      )}
    </div>
  );
}
