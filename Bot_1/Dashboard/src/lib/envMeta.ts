import type { BotStatus, EnvironmentProfile } from "./types";

export interface EnvMeta {
  code: EnvironmentProfile;
  shortLabel: string;
  label: string;
  description: string;
  badgeClass: string;
  dotClass: string;
  cardBorderClass: string;
}

export const ENV_META: Record<EnvironmentProfile, EnvMeta> = {
  INDIA_MAINNET: {
    code: "INDIA_MAINNET",
    shortLabel: "LIVE",
    label: "DELTA INDIA LIVE",
    description: "Live trading via Delta Exchange India API key",
    badgeClass: "border-emerald-300 bg-emerald-50 text-emerald-700",
    dotClass: "bg-emerald-500",
    cardBorderClass: "border-l-4 border-l-emerald-500",
  },
};

export function getEnvMeta(env: string | undefined | null): EnvMeta {
  if (env && env in ENV_META) {
    return ENV_META[env as EnvironmentProfile];
  }
  return ENV_META.INDIA_MAINNET;
}

export const BOT_STATUS_META: Record<BotStatus, { label: string; badgeClass: string }> = {
  HOLDING_ACTIVE: {
    label: "Live · Trading",
    badgeClass: "bg-emerald-50 text-emerald-700 border-emerald-200",
  },
  ARMED_FLAT: {
    label: "Ready · Waiting Dip",
    badgeClass: "bg-blue-50 text-blue-700 border-blue-200",
  },
  UPPER_LIMIT_SELL_ONLY: {
    label: "Ceiling · Sell Only",
    badgeClass: "bg-amber-50 text-amber-700 border-amber-200",
  },
  FUNDS_EXHAUSTED_HOLDING: {
    label: "Low Margin · Sell Only",
    badgeClass: "bg-red-50 text-red-700 border-red-200",
  },
  COOLDOWN_VELOCITY: {
    label: "Active",
    badgeClass: "bg-emerald-50 text-emerald-700 border-emerald-200",
  },
  FUNDING_FREEZE: {
    label: "High Funding Pause",
    badgeClass: "bg-amber-50 text-amber-700 border-amber-200",
  },
  PAUSED: {
    label: "Buys Paused",
    badgeClass: "bg-slate-100 text-slate-700 border-slate-300",
  },
  CONTRACT_SIZE_HALTED: {
    label: "Halted · Contract Changed",
    badgeClass: "bg-red-50 text-red-700 border-red-300",
  },
  STOPPED: {
    label: "Stopped",
    badgeClass: "bg-slate-100 text-slate-500 border-slate-200",
  },
  WAITING_TRIGGER: {
    label: "Waiting Trigger",
    badgeClass: "bg-indigo-50 text-indigo-700 border-indigo-200",
  },
};

export function formatUsdSmart(value: string | number | null | undefined): string {
  if (value === null || value === undefined || value === "") return "—";
  const num = Number(value);
  if (!Number.isFinite(num)) return String(value);
  if (num === 0) return "$0";
  const abs = Math.abs(num);
  if (abs >= 1000) return `$${num.toLocaleString("en-US", { maximumFractionDigits: 2 })}`;
  if (abs >= 1) return `$${num.toFixed(4).replace(/\.?0+$/, "")}`;
  return `$${num.toFixed(6).replace(/\.?0+$/, "")}`;
}

export function formatInr(value: string | number | null | undefined, signed = false): string {
  if (value === null || value === undefined || value === "") return "—";
  const num = Number(value);
  if (!Number.isFinite(num)) return String(value);
  const absFormatted = Math.abs(num).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (num < 0) return `-₹${absFormatted}`;
  if (signed && num > 0) return `+₹${absFormatted}`;
  return `₹${absFormatted}`;
}
