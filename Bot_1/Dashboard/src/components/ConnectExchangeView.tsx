"use client";

import { useState } from "react";
import { CheckCircle2, Eye, EyeOff, KeyRound, LogOut, ShieldCheck } from "lucide-react";
import { engineApi } from "@/lib/api";
import type { AuthUser } from "@/lib/types";

interface Props {
  user: AuthUser | null;
  onConnected: () => void;
  onLogout: () => void;
}

export function ConnectExchangeView({ user, onConnected, onLogout }: Props) {
  const [apiKey, setApiKey] = useState("");
  const [apiSecret, setApiSecret] = useState("");
  const [showSecret, setShowSecret] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [verifiedMsg, setVerifiedMsg] = useState<string | null>(null);

  const handleConnect = async (e: React.FormEvent) => {
    e.preventDefault();
    const cleanedKey = apiKey.trim();
    const cleanedSecret = apiSecret.trim();
    if (!cleanedKey || !cleanedSecret) {
      setError("Both Delta Exchange API Key and API Secret are required.");
      return;
    }

    setBusy(true);
    setError(null);
    setVerifiedMsg(null);
    try {
      const test = await engineApi.testConnection({
        api_key: cleanedKey,
        api_secret: cleanedSecret,
      });
      await engineApi.updateCredentials({
        environment: "INDIA_MAINNET",
        api_key: cleanedKey,
        api_secret: cleanedSecret,
        set_active: true,
      });
      setVerifiedMsg(
        `Connected! Live Wallet Free: ₹${String(test.available_inr || "0")} / Equity: ₹${String(test.total_inr || "0")}`
      );
      setApiKey("");
      setApiSecret("");
      onConnected();
    } catch (err) {
      setError(
        err instanceof Error
          ? err.message
          : "Delta Exchange rejected these API credentials or the server IP is not whitelisted."
      );
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mx-auto mt-8 max-w-lg overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-slate-800 bg-slate-900 px-6 py-4 text-white">
        <div className="flex items-center gap-2.5">
          <div className="flex h-9 w-9 items-center justify-center rounded-xl bg-blue-500/20 text-blue-300">
            <KeyRound className="h-4 w-4" />
          </div>
          <div>
            <h1 className="text-sm font-bold">Connect Your Delta Exchange India Account</h1>
            <p className="text-[11px] text-slate-300">
              Signed in as <strong className="text-white">{user?.display_name || user?.email || "Trader"}</strong>{" "}
              {user?.email ? `(${user.email})` : ""}
            </p>
          </div>
        </div>
        <button
          type="button"
          onClick={onLogout}
          className="flex items-center gap-1 rounded-lg border border-slate-700 bg-slate-800 px-2.5 py-1.5 text-[11px] font-medium text-slate-200 hover:bg-slate-700"
        >
          <LogOut className="h-3 w-3" /> Sign Out
        </button>
      </div>

      <div className="space-y-4 p-6">
        <div className="rounded-xl border border-blue-200 bg-blue-50/70 p-3.5 text-xs text-slate-700">
          <div className="mb-1.5 flex items-center gap-1.5 font-semibold text-slate-900">
            <ShieldCheck className="h-4 w-4 text-blue-600" />
            Step 2 of 2: Link Your Dedicated Delta API Keys
          </div>
          <ol className="list-inside list-decimal space-y-1 text-[11px] text-slate-600">
            <li>Open Delta Exchange India → API Management → Create a new API key.</li>
            <li>
              Enable <strong>Read Data</strong> and <strong>Trading</strong> permissions (never enable Withdrawals).
            </li>
            <li>Whitelist your VPS IP if IP restriction is enabled, then paste Key + Secret below.</li>
          </ol>
        </div>

        <form onSubmit={handleConnect} className="space-y-3">
          <div>
            <label className="mb-1 block text-xs font-semibold text-slate-700">Delta India API Key</label>
            <input
              type="text"
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              placeholder="Paste your Delta Exchange Live API Key"
              required
              autoComplete="off"
              className="w-full rounded-lg border border-slate-300 bg-slate-50 px-3 py-2 font-mono-num text-xs text-slate-900 focus:border-blue-500 focus:bg-white focus:outline-none"
            />
          </div>

          <div>
            <label className="mb-1 block text-xs font-semibold text-slate-700">Delta India API Secret</label>
            <div className="relative">
              <input
                type={showSecret ? "text" : "password"}
                value={apiSecret}
                onChange={(e) => setApiSecret(e.target.value)}
                placeholder="Paste your Delta Exchange Live API Secret"
                required
                autoComplete="off"
                className="w-full rounded-lg border border-slate-300 bg-slate-50 py-2 pl-3 pr-9 font-mono-num text-xs text-slate-900 focus:border-blue-500 focus:bg-white focus:outline-none"
              />
              <button
                type="button"
                onClick={() => setShowSecret((s) => !s)}
                className="absolute right-2.5 top-2 text-slate-400 hover:text-slate-700"
                aria-label={showSecret ? "Hide secret" : "Show secret"}
              >
                {showSecret ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
              </button>
            </div>
          </div>

          {error && (
            <div className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs font-medium text-red-700">
              {error}
            </div>
          )}

          {verifiedMsg && (
            <div className="flex items-center gap-1.5 rounded-lg border border-emerald-200 bg-emerald-50 px-3 py-2 text-xs font-medium text-emerald-700">
              <CheckCircle2 className="h-4 w-4" /> {verifiedMsg}
            </div>
          )}

          <button
            type="submit"
            disabled={busy || !apiKey.trim() || !apiSecret.trim()}
            className="flex w-full items-center justify-center gap-2 rounded-lg bg-emerald-600 px-4 py-2.5 text-xs font-semibold text-white hover:bg-emerald-700 disabled:opacity-50"
          >
            <KeyRound className="h-3.5 w-3.5" />
            {busy ? "Verifying with Delta Exchange..." : "Verify & Connect Delta Account"}
          </button>
        </form>

        <p className="text-[11px] text-slate-500">
          Your credentials are encrypted with Fernet AES-128/HMAC before storage and are strictly isolated to your
          personal dashboard.
        </p>
      </div>
    </div>
  );
}
