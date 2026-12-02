"use client";

import { useEffect, useMemo, useState } from "react";
import { PlayCircle, Sliders, X } from "lucide-react";
import { engineApi } from "@/lib/api";
import { formatUsdSmart } from "@/lib/envMeta";
import type { ExchangeHoldingItem, ProductSpec } from "@/lib/types";

interface Props {
  holdings: ExchangeHoldingItem[];
  walletFreeInr?: string;
  attachSelection?: { symbol: string; seq: number } | null;
  onBotCreated: () => void;
}

export function CreateBotPanel({
  holdings,
  walletFreeInr,
  attachSelection,
  onBotCreated,
}: Props) {
  const [products, setProducts] = useState<ProductSpec[]>([]);
  const [symbol, setSymbol] = useState("BTCUSD");
  const [name, setName] = useState("BTC Live Grid Bot");
  const [nameEdited, setNameEdited] = useState(false);
  const [ltpSource, setLtpSource] = useState<"AUTO_LIVE" | "MANUAL_START_LTP">("AUTO_LIVE");
  const [liveLtp, setLiveLtp] = useState("");
  const [manualLtp, setManualLtp] = useState("");
  const [maxBuyPrice, setMaxBuyPrice] = useState("");
  const [buyDipPct, setBuyDipPct] = useState("0.5");
  const [sellProfitPct, setSellProfitPct] = useState("0.5");
  const [tpMode, setTpMode] = useState<"STRICT_GROSS_PCT" | "NET_AFTER_FEES_GST_FUNDING">("STRICT_GROSS_PCT");
  const [followFlatRally, setFollowFlatRally] = useState(true);
  const [gridWindowSize, setGridWindowSize] = useState(5);
  const [leverage, setLeverage] = useState(1);
  const [orderSizeMode, setOrderSizeMode] = useState<"CONTRACTS" | "USD_NOTIONAL" | "INR_MARGIN_PER_STEP">("CONTRACTS");
  const [orderSizeValue, setOrderSizeValue] = useState("1");
  const [fundingCushionPct, setFundingCushionPct] = useState("5");
  const [simBudgetInr, setSimBudgetInr] = useState("50000");
  const [simBudgetEdited, setSimBudgetEdited] = useState(false);

  const [existingPreview, setExistingPreview] = useState<{
    existing_contracts: number;
    entry_price_usd: string;
    available_inr: string;
  } | null>(null);

  const [previewMode, setPreviewMode] = useState<"none" | "ladder" | "backtest">("none");
  const [simResult, setSimResult] = useState<Record<string, unknown> | null>(null);
  const [backtestResult, setBacktestResult] = useState<Record<string, unknown> | null>(null);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    engineApi
      .getProducts()
      .then((res) => setProducts(res.products || []))
      .catch(() => {});
  }, []);

  useEffect(() => {
    if (attachSelection?.symbol) {
      const sym = attachSelection.symbol;
      setSymbol(sym);
      setLiveLtp("");
      setManualLtp("");
      setError(null);
      setMsg(`Attached held position ${sym} — adjust dip/sell rules & click Launch`);
      if (!nameEdited) {
        setName(`${sym.replace("USD", "")} Live Grid Bot`);
      }
    }
  }, [attachSelection, nameEdited]);

  useEffect(() => {
    if (simBudgetEdited) return;
    const avail = Math.floor(Number(walletFreeInr || 0));
    if (avail >= 5000) {
      setSimBudgetInr(String(avail));
    }
  }, [walletFreeInr, simBudgetEdited]);

  useEffect(() => {
    let cancelled = false;
    const loadCoinMeta = async () => {
      try {
        const [ob, prev] = await Promise.all([
          engineApi.getOrderbook(symbol).catch(() => null),
          engineApi.getExchangePreview(symbol).catch(() => null),
        ]);
        if (cancelled) return;
        if (ob?.quote?.ltp) {
          setLiveLtp(ob.quote.ltp);
          setManualLtp((p) => p || ob.quote.ltp);
        }
        if (prev) {
          setExistingPreview({
            existing_contracts: prev.existing_contracts,
            entry_price_usd: prev.entry_price_usd,
            available_inr: prev.available_inr,
          });
        }
      } catch {
        // ignore transient preview error
      }
    };
    loadCoinMeta();
    return () => {
      cancelled = true;
    };
  }, [symbol]);

  const sortedProducts = useMemo(() => {
    const heldSet = new Set(holdings.map((h) => h.symbol));
    return [...products].sort((a, b) => {
      const aHeld = heldSet.has(a.symbol) ? 0 : 1;
      const bHeld = heldSet.has(b.symbol) ? 0 : 1;
      if (aHeld !== bHeld) return aHeld - bHeld;
      if (a.symbol === "BTCUSD") return -1;
      if (b.symbol === "BTCUSD") return 1;
      if (a.symbol === "ETHUSD") return -1;
      if (b.symbol === "ETHUSD") return 1;
      return a.symbol.localeCompare(b.symbol);
    });
  }, [products, holdings]);

  const selectedProduct = useMemo(
    () => products.find((p) => p.symbol === symbol),
    [products, symbol]
  );

  // Live pre-flight estimate of margin per dip step
  const estMarginPerStepInr = useMemo(() => {
    const refPx = Number((ltpSource === "MANUAL_START_LTP" ? manualLtp : liveLtp) || 0);
    const cv = Number(selectedProduct?.contract_value || (symbol === "BTCUSD" ? 0.001 : 0.01));
    const lev = Math.max(1, leverage);
    const val = Math.max(0, Number(orderSizeValue) || 0);
    const inrRate = 85;
    if (orderSizeMode === "INR_MARGIN_PER_STEP") return val;
    if (orderSizeMode === "USD_NOTIONAL") return (val / lev) * inrRate;
    if (refPx <= 0 || cv <= 0 || val <= 0) return 0;
    return ((val * cv * refPx) / lev) * inrRate;
  }, [symbol, selectedProduct, ltpSource, manualLtp, liveLtp, leverage, orderSizeMode, orderSizeValue]);

  const freeWalletNum = Number(walletFreeInr || existingPreview?.available_inr || 0);
  const insufficientForBuy = estMarginPerStepInr > 0 && freeWalletNum > 0 && freeWalletNum < estMarginPerStepInr;

  const buildStrategyConfig = () => ({
    strategy_mode: "RECORDED_POINT_GRID",
    buy_dip_pct: String(Number(buyDipPct) / 100),
    sell_profit_pct: String(Number(sellProfitPct) / 100),
    tp_mode: tpMode,
    exit_mode: "FIXED_LIMIT_BOOK",
    trailing_tp_callback_pct: "0",
    grid_window_size: gridWindowSize,
    leverage,
    order_size_mode: orderSizeMode,
    order_size_value: orderSizeValue,
    funding_cushion_pct: String(Number(fundingCushionPct) / 100),
    margin_budget_mode: "SHARED_WALLET",
    buy_until_funds_exhausted: true,
    allow_buy_above_lowest_open: true,
    rally_trail_when_flat: followFlatRally,
    startup_catchup_center: true,
  });

  const handleLaunchBot = async () => {
    setBusy(true);
    setError(null);
    setMsg(null);
    try {
      await engineApi.createBot({
        name,
        symbol,
        ltp_source: ltpSource,
        manual_start_ltp_usd: ltpSource === "MANUAL_START_LTP" ? manualLtp : null,
        max_buy_price_usd: maxBuyPrice || null,
        strategy_config: buildStrategyConfig(),
        start_immediately: true,
      });
      setMsg(`Launched live bot for ${symbol}`);
      onBotCreated();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to launch live bot");
    } finally {
      setBusy(false);
    }
  };

  const handleSimulate = async () => {
    setBusy(true);
    setError(null);
    try {
      const res = await engineApi.simulateDipLadder({
        symbol,
        start_price_usd: (ltpSource === "MANUAL_START_LTP" ? manualLtp : liveLtp) || "60000",
        wallet_inr: simBudgetInr || "50000",
        max_buy_price_usd: maxBuyPrice || null,
        strategy_config: buildStrategyConfig(),
      });
      setSimResult(res);
      setPreviewMode("ladder");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Simulation failed");
    } finally {
      setBusy(false);
    }
  };

  const handleBacktest = async () => {
    setBusy(true);
    setError(null);
    try {
      const res = await engineApi.runBacktest({
        symbol,
        resolution: "15m",
        lookback_days: 30,
        wallet_inr: simBudgetInr || "50000",
        max_buy_price_usd: maxBuyPrice || null,
        strategy_config: buildStrategyConfig(),
      });
      setBacktestResult(res);
      setPreviewMode("backtest");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Backtest failed");
    } finally {
      setBusy(false);
    }
  };

  const applyPreset = (preset: "btc" | "eth" | "alt") => {
    setNameEdited(true);
    if (preset === "btc") {
      setSymbol("BTCUSD");
      setName("BTC Live Grid Bot");
      setBuyDipPct("0.5");
      setSellProfitPct("0.5");
    } else if (preset === "eth") {
      setSymbol("ETHUSD");
      setName("ETH Live Grid Bot");
      setBuyDipPct("1.0");
      setSellProfitPct("1.25");
    } else {
      setName(`${symbol.replace("USD", "")} Alt Live Bot`);
      setBuyDipPct("1.5");
      setSellProfitPct("1.5");
    }
  };

  const heldMap = useMemo(() => new Map(holdings.map((h) => [h.symbol, h])), [holdings]);
  const simSteps = (simResult?.steps as Record<string, unknown>[] | undefined) || [];

  return (
    <aside className="overflow-hidden rounded-xl border border-slate-200 bg-white">
      <div className="flex items-center justify-between border-b border-slate-800 bg-slate-900 px-4 py-2.5 text-white">
        <div className="flex items-center gap-1.5">
          <Sliders className="h-4 w-4 text-blue-400" />
          <h2 className="text-xs font-bold tracking-wide uppercase">Create Live Bot</h2>
        </div>
        <span className="rounded border border-emerald-500/40 bg-emerald-500/20 px-2 py-0.5 text-[10px] font-bold text-emerald-300">
          REAL DELTA API
        </span>
      </div>

      <div className="p-3.5">
        {/* Presets */}
        <div className="flex flex-wrap gap-1.5 text-[11px]">
          <button
            onClick={() => applyPreset("btc")}
            className="rounded border border-slate-200 bg-slate-50 px-2 py-1 font-medium text-slate-700 hover:bg-slate-100"
          >
            BTC 0.5%/0.5%
          </button>
          <button
            onClick={() => applyPreset("eth")}
            className="rounded border border-slate-200 bg-slate-50 px-2 py-1 font-medium text-slate-700 hover:bg-slate-100"
          >
            ETH 1%/1.25%
          </button>
          <button
            onClick={() => applyPreset("alt")}
            className="rounded border border-slate-200 bg-slate-50 px-2 py-1 font-medium text-slate-700 hover:bg-slate-100"
          >
            Alt 1.5%/1.5%
          </button>
        </div>

        <div className="mt-2.5 space-y-2.5 text-xs">
          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className="mb-1 block text-[11px] font-medium text-slate-700">Coin Contract</label>
              <select
                value={symbol}
                onChange={(e) => {
                  const next = e.target.value;
                  setSymbol(next);
                  setLiveLtp("");
                  setManualLtp("");
                  if (!nameEdited) setName(`${next.replace("USD", "")} Live Grid Bot`);
                }}
                className="w-full rounded border border-slate-300 bg-white px-2 py-1.5 font-medium text-slate-900"
              >
                {sortedProducts.length > 0 ? (
                  sortedProducts.map((p) => {
                    const held = heldMap.get(p.symbol);
                    return (
                      <option key={p.symbol} value={p.symbol}>
                        {held ? `★ ${p.symbol} (+${held.size})` : p.symbol}
                      </option>
                    );
                  })
                ) : (
                  <>
                    <option value="BTCUSD">BTCUSD</option>
                    <option value="ETHUSD">ETHUSD</option>
                    <option value="SOLUSD">SOLUSD</option>
                  </>
                )}
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[11px] font-medium text-slate-700">Bot Name</label>
              <input
                value={name}
                onChange={(e) => {
                  setNameEdited(true);
                  setName(e.target.value);
                }}
                className="w-full rounded border border-slate-300 bg-white px-2 py-1.5 text-slate-900"
              />
            </div>
          </div>

          <div className="rounded border border-blue-200 bg-blue-50/70 px-2.5 py-1.5 text-[11px] font-medium text-blue-800">
            Fixed Dip / Jump Grid · Buy -Dip% &amp; Sell +Jump% around Center C (No Trailing · No Stop-Loss)
          </div>

          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className="mb-1 block text-[11px] font-medium text-slate-700">Start Recorded Point (C)</label>
              <select
                value={ltpSource}
                onChange={(e) => setLtpSource(e.target.value as "AUTO_LIVE" | "MANUAL_START_LTP")}
                className="w-full rounded border border-slate-300 bg-white px-2 py-1.5 text-slate-900"
              >
                <option value="AUTO_LIVE">
                  {liveLtp ? `Live LTP (${formatUsdSmart(liveLtp)})` : "Auto Live LTP"}
                </option>
                <option value="MANUAL_START_LTP">Custom Price ($)</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[11px] font-medium text-red-700">Buy Ceiling ($)</label>
              <input
                type="text"
                placeholder="Optional"
                value={maxBuyPrice}
                onChange={(e) => setMaxBuyPrice(e.target.value)}
                className="w-full rounded border border-red-200 bg-white px-2 py-1.5 font-mono-num text-slate-900"
              />
            </div>
          </div>

          {ltpSource === "MANUAL_START_LTP" && (
            <div>
              <label className="mb-1 block text-[11px] font-medium text-blue-700">Custom Start C ($)</label>
              <input
                type="number"
                value={manualLtp}
                onChange={(e) => setManualLtp(e.target.value)}
                className="w-full rounded border border-blue-200 bg-white px-2 py-1.5 font-mono-num text-slate-900"
              />
            </div>
          )}

          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className="mb-1 block text-[11px] font-medium text-emerald-700">Buy Dip % (- below C)</label>
              <input
                type="number"
                step="0.1"
                value={buyDipPct}
                onChange={(e) => setBuyDipPct(e.target.value)}
                className="w-full rounded border border-slate-300 bg-white px-2 py-1.5 font-mono-num text-slate-900"
              />
            </div>
            <div>
              <label className="mb-1 block text-[11px] font-medium text-amber-700">Sell Jump % (+ above C)</label>
              <input
                type="number"
                step="0.1"
                value={sellProfitPct}
                onChange={(e) => setSellProfitPct(e.target.value)}
                className="w-full rounded border border-slate-300 bg-white px-2 py-1.5 font-mono-num text-slate-900"
              />
            </div>
          </div>

          <div>
            <label className="mb-1 block text-[11px] font-medium text-slate-700">Sell Target Math</label>
            <select
              value={tpMode}
              onChange={(e) => setTpMode(e.target.value as "STRICT_GROSS_PCT" | "NET_AFTER_FEES_GST_FUNDING")}
              className="w-full rounded border border-slate-300 bg-white px-2 py-1.5 text-[11px] text-slate-900"
            >
              <option value="STRICT_GROSS_PCT">Exact Jump % (Symmetric with Dip %)</option>
              <option value="NET_AFTER_FEES_GST_FUNDING">Jump % + Maker Fee &amp; 18% GST Buffer</option>
            </select>
          </div>

          <div className="grid grid-cols-2 gap-2">
            <div>
              <label className="mb-1 block text-[11px] font-medium text-slate-700">Window (1–5 / side)</label>
              <select
                value={gridWindowSize}
                onChange={(e) => setGridWindowSize(Number(e.target.value))}
                className="w-full rounded border border-slate-300 bg-white px-2 py-1.5 font-mono-num text-slate-900"
              >
                {[1, 2, 3, 4, 5].map((n) => (
                  <option key={n} value={n}>
                    {n}x{n} Rungs
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[11px] font-medium text-slate-700">Leverage (1x)</label>
              <input
                type="number"
                min={1}
                max={20}
                value={leverage}
                onChange={(e) => setLeverage(Math.max(1, Number(e.target.value)))}
                className="w-full rounded border border-slate-300 bg-white px-2 py-1.5 font-mono-num text-slate-900"
              />
            </div>
          </div>

          <label className="flex cursor-pointer items-center gap-2 rounded border border-slate-200 bg-slate-50 px-2.5 py-1.5 text-[11px] text-slate-700">
            <input
              type="checkbox"
              checked={followFlatRally}
              onChange={(e) => setFollowFlatRally(e.target.checked)}
              className="h-3.5 w-3.5 rounded border-slate-300"
            />
            <span>Step C Up +Jump% when flat (0 contracts held)</span>
          </label>

          <div className="grid grid-cols-3 gap-2">
            <div>
              <label className="mb-1 block text-[11px] font-medium text-slate-700">Size Unit</label>
              <select
                value={orderSizeMode}
                onChange={(e) => setOrderSizeMode(e.target.value as "CONTRACTS" | "USD_NOTIONAL" | "INR_MARGIN_PER_STEP")}
                className="w-full rounded border border-slate-300 bg-white px-1.5 py-1.5 text-[11px] text-slate-900"
              >
                <option value="CONTRACTS">Contracts</option>
                <option value="USD_NOTIONAL">USD ($)</option>
                <option value="INR_MARGIN_PER_STEP">INR (₹)</option>
              </select>
            </div>
            <div>
              <label className="mb-1 block text-[11px] font-medium text-slate-700">Qty / Trade</label>
              <input
                type="number"
                value={orderSizeValue}
                onChange={(e) => setOrderSizeValue(e.target.value)}
                className="w-full rounded border border-slate-300 bg-white px-2 py-1.5 font-mono-num text-slate-900"
              />
            </div>
            <div>
              <label className="mb-1 block text-[11px] font-medium text-slate-700">Cushion %</label>
              <input
                type="number"
                value={fundingCushionPct}
                onChange={(e) => setFundingCushionPct(e.target.value)}
                className="w-full rounded border border-slate-300 bg-white px-2 py-1.5 font-mono-num text-slate-900"
              />
            </div>
          </div>

          {estMarginPerStepInr > 0 && (
            <div
              className={`rounded border px-2.5 py-1.5 font-mono-num text-[11px] ${
                insufficientForBuy
                  ? "border-amber-200 bg-amber-50 text-amber-800"
                  : "border-slate-200 bg-slate-50 text-slate-700"
              }`}
            >
              Est. Margin/Step: <strong>₹{Math.ceil(estMarginPerStepInr).toLocaleString("en-IN")}</strong> · Free Wallet:{" "}
              <strong>₹{Math.floor(freeWalletNum).toLocaleString("en-IN")}</strong>
              {insufficientForBuy && (
                <div className="mt-0.5 font-sans text-[10px]">
                  Note: Free INR covers sell-first on held coins; raise Leverage ≥ 2x for new dips.
                </div>
              )}
            </div>
          )}

          {existingPreview && existingPreview.existing_contracts > 0 && (
            <div className="rounded border border-blue-200 bg-blue-50 px-2.5 py-1.5 text-[11px] text-blue-800">
              <strong>Existing Delta Position:</strong> +{existingPreview.existing_contracts} {symbol} @{" "}
              {formatUsdSmart(existingPreview.entry_price_usd)}. Will auto-adopt and trade around C.
            </div>
          )}

          {error && <div className="rounded border border-red-200 bg-red-50 px-2.5 py-1.5 text-[11px] text-red-700">{error}</div>}
          {msg && <div className="rounded border border-emerald-200 bg-emerald-50 px-2.5 py-1.5 text-[11px] text-emerald-700">{msg}</div>}

          <button
            onClick={handleLaunchBot}
            disabled={busy}
            className="flex w-full items-center justify-center gap-1.5 rounded-md border border-emerald-600 bg-emerald-600 px-3 py-2 text-xs font-semibold text-white hover:bg-emerald-700 disabled:opacity-50"
          >
            <PlayCircle className="h-4 w-4" />
            {busy ? "Launching..." : `Launch Live ${symbol} Bot`}
          </button>

          <div className="grid grid-cols-3 gap-1.5 pt-0.5 text-[11px]">
            <div className="flex items-center rounded border border-slate-200 bg-slate-50 px-2">
              <span className="mr-1 text-[10px] text-slate-500">Sim ₹</span>
              <input
                type="number"
                value={simBudgetInr}
                onChange={(e) => {
                  setSimBudgetEdited(true);
                  setSimBudgetInr(e.target.value);
                }}
                className="w-full bg-transparent py-1 font-mono-num text-[11px] font-semibold text-slate-800 outline-none"
              />
            </div>
            <button
              onClick={handleSimulate}
              disabled={busy}
              className="rounded border border-slate-200 bg-slate-50 py-1.5 font-medium text-slate-700 hover:bg-slate-100"
            >
              Dip Ladder
            </button>
            <button
              onClick={handleBacktest}
              disabled={busy}
              className="rounded border border-blue-200 bg-blue-50 py-1.5 font-medium text-blue-700 hover:bg-blue-100"
            >
              30D Backtest
            </button>
          </div>

          {previewMode !== "none" && (
            <div className="rounded-lg border border-slate-200 bg-slate-50 p-2.5 text-[11px]">
              <div className="mb-1.5 flex items-center justify-between">
                <span className="font-semibold text-slate-800">
                  {previewMode === "ladder" ? "Dip Ladder Preview" : "30D Live Candle Backtest"}
                </span>
                <button onClick={() => setPreviewMode("none")} className="text-slate-500 hover:text-slate-800">
                  <X className="h-3.5 w-3.5" />
                </button>
              </div>
              {previewMode === "ladder" && simResult && (
                <div className="space-y-1.5">
                  <div className="font-mono-num text-slate-700">
                    Max Steps: <strong>{String(simResult.max_steps_affordable)}</strong> · Floor:{" "}
                    <strong>${String(simResult.exhaustion_price_usd)}</strong> (-{String(simResult.max_crash_covered_pct)}%)
                  </div>
                  {Boolean(simResult.diagnostic_note) && (
                    <div className="rounded border border-amber-200 bg-amber-50 px-2 py-1 text-[10px] text-amber-800">
                      {String(simResult.diagnostic_note)}
                    </div>
                  )}
                  <div className="max-h-36 overflow-auto rounded border border-slate-200 bg-white p-1.5">
                    <table className="w-full text-left font-mono-num text-[10px]">
                      <thead>
                        <tr className="text-slate-500">
                          <th>#</th>
                          <th>Buy</th>
                          <th>Sell</th>
                          <th>Margin</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-slate-100">
                        {simSteps.slice(0, 10).map((s) => (
                          <tr key={String(s.step)}>
                            <td>{String(s.step)}</td>
                            <td>${String(s.trigger_price_usd)}</td>
                            <td>${String(s.next_sell_usd)}</td>
                            <td>₹{String(s.batch_margin_inr)}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
              {previewMode === "backtest" && backtestResult && (
                <div className="space-y-1.5 font-mono-num text-slate-700">
                  <div className="grid grid-cols-2 gap-1.5">
                    <div>
                      Net PnL: <strong className="text-emerald-700">+₹{String(backtestResult.net_realized_profit_inr)}</strong>
                    </div>
                    <div>
                      APR: <strong className="text-blue-700">{String(backtestResult.annualized_apr_pct)}%</strong>
                    </div>
                    <div>
                      Buys/Sells:{" "}
                      <strong>
                        {String(backtestResult.total_buys)}/{String(backtestResult.completed_profitable_sells)}
                      </strong>
                    </div>
                    <div>
                      Bars/Lots:{" "}
                      <strong>
                        {String(backtestResult.bars_replayed)} / {String(backtestResult.max_open_lots)}
                      </strong>
                    </div>
                  </div>
                  {Boolean(backtestResult.diagnostic_note) && (
                    <div className="rounded border border-amber-200 bg-amber-50 px-2 py-1 font-sans text-[10px] text-amber-800">
                      {String(backtestResult.diagnostic_note)}
                    </div>
                  )}
                </div>
              )}
            </div>
          )}
        </div>
      </div>
    </aside>
  );
}
