"use client";

import { useState } from "react";
import { Eye, EyeOff, KeyRound, Lock, Mail, ShieldCheck, Ticket, UserPlus, UserRound } from "lucide-react";
import { engineApi, getEngineHttpUrl, setEngineToken } from "@/lib/api";
import type { AuthSessionResponse } from "@/lib/types";

interface Props {
  health: Record<string, unknown> | null;
  initialError?: string | null;
  onAuthenticated: (session: AuthSessionResponse) => void;
}

export function AuthGate({ health, initialError = null, onAuthenticated }: Props) {
  const [mode, setMode] = useState<"login" | "register">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [displayName, setDisplayName] = useState("");
  const [inviteCode, setInviteCode] = useState("");
  const [showPassword, setShowPassword] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(initialError);

  const inviteRequired = health?.invite_required !== false;

  const switchMode = (next: "login" | "register") => {
    setMode(next);
    setError(null);
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);

    if (mode === "register") {
      if (!email.trim() || !password || !inviteCode.trim()) {
        setError("Email, password, and invite code are all required.");
        return;
      }
      if (password.length < 6) {
        setError("Password must be at least 6 characters.");
        return;
      }
      setBusy(true);
      try {
        const res = await engineApi.registerAccount({
          email: email.trim(),
          password,
          display_name: displayName.trim(),
          invite_code: inviteCode.trim(),
        });
        setEngineToken(res.token);
        onAuthenticated(res);
      } catch (err) {
        setError(err instanceof Error ? err.message : "Failed to create account");
      } finally {
        setBusy(false);
      }
      return;
    }

    if (!password) {
      setError("Enter your password (or administrator token).");
      return;
    }
    setBusy(true);
    try {
      const res = await engineApi.loginAccount({
        email: email.trim(),
        password,
      });
      setEngineToken(res.token);
      onAuthenticated(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Invalid email or password");
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="mx-auto mt-10 max-w-md overflow-hidden rounded-2xl border border-slate-200 bg-white shadow-sm">
      <div className="border-b border-slate-800 bg-slate-900 px-6 py-5 text-white">
        <div className="flex items-center gap-3">
          <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-emerald-500/20 text-emerald-400">
            <ShieldCheck className="h-5 w-5" />
          </div>
          <div>
            <h1 className="text-base font-bold tracking-wide">Bot_1 QUANT · Multi-Account</h1>
            <p className="text-[11px] text-slate-300">
              1 Login = 1 Isolated Delta Exchange India Account
            </p>
          </div>
        </div>
        <div className="mt-4 grid grid-cols-2 gap-1.5 rounded-xl bg-slate-800 p-1 text-xs font-semibold">
          <button
            type="button"
            onClick={() => switchMode("login")}
            className={`flex items-center justify-center gap-1.5 rounded-lg py-2 transition-colors ${
              mode === "login" ? "bg-white text-slate-900 shadow-sm" : "text-slate-300 hover:text-white"
            }`}
          >
            <Lock className="h-3.5 w-3.5" /> Sign In
          </button>
          <button
            type="button"
            onClick={() => switchMode("register")}
            className={`flex items-center justify-center gap-1.5 rounded-lg py-2 transition-colors ${
              mode === "register" ? "bg-white text-slate-900 shadow-sm" : "text-slate-300 hover:text-white"
            }`}
          >
            <UserPlus className="h-3.5 w-3.5" /> Create Account
          </button>
        </div>
      </div>

      <form onSubmit={handleSubmit} className="space-y-3.5 p-6">
        {mode === "register" && (
          <>
            {!inviteRequired && (
              <div className="rounded-lg border border-amber-200 bg-amber-50 px-3 py-2 text-[11px] font-medium text-amber-800">
                Signups are paused until the Administrator sets an Invite Code on the server.
              </div>
            )}
            <div>
              <label className="mb-1 block text-xs font-semibold text-slate-700">
                Invite Code <span className="text-red-500">*</span>
              </label>
              <div className="relative">
                <Ticket className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-slate-400" />
                <input
                  type="text"
                  value={inviteCode}
                  onChange={(e) => setInviteCode(e.target.value)}
                  placeholder="Enter invite code from admin"
                  required
                  className="w-full rounded-lg border border-slate-300 bg-slate-50 py-2 pl-9 pr-3 font-mono-num text-xs text-slate-900 focus:border-blue-500 focus:bg-white focus:outline-none"
                />
              </div>
            </div>

            <div>
              <label className="mb-1 block text-xs font-semibold text-slate-700">Name</label>
              <div className="relative">
                <UserRound className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-slate-400" />
                <input
                  type="text"
                  value={displayName}
                  onChange={(e) => setDisplayName(e.target.value)}
                  placeholder="Trader name (optional)"
                  className="w-full rounded-lg border border-slate-300 bg-slate-50 py-2 pl-9 pr-3 text-xs text-slate-900 focus:border-blue-500 focus:bg-white focus:outline-none"
                />
              </div>
            </div>
          </>
        )}

        <div>
          <label className="mb-1 block text-xs font-semibold text-slate-700">
            Email Address {mode === "register" && <span className="text-red-500">*</span>}
          </label>
          <div className="relative">
            <Mail className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-slate-400" />
            <input
              type="email"
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              placeholder={mode === "login" ? "you@domain.com (or admin@bot1.local)" : "you@domain.com"}
              required={mode === "register"}
              autoComplete="email"
              className="w-full rounded-lg border border-slate-300 bg-slate-50 py-2 pl-9 pr-3 text-xs text-slate-900 focus:border-blue-500 focus:bg-white focus:outline-none"
            />
          </div>
        </div>

        <div>
          <label className="mb-1 block text-xs font-semibold text-slate-700">
            Password <span className="text-red-500">*</span>
          </label>
          <div className="relative">
            <KeyRound className="pointer-events-none absolute left-3 top-2.5 h-4 w-4 text-slate-400" />
            <input
              type={showPassword ? "text" : "password"}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              placeholder={mode === "register" ? "Create password (min 6 chars)" : "Enter password"}
              required
              autoComplete={mode === "register" ? "new-password" : "current-password"}
              className="w-full rounded-lg border border-slate-300 bg-slate-50 py-2 pl-9 pr-9 text-xs text-slate-900 focus:border-blue-500 focus:bg-white focus:outline-none"
            />
            <button
              type="button"
              onClick={() => setShowPassword((v) => !v)}
              className="absolute right-2.5 top-2 text-slate-400 hover:text-slate-700"
              aria-label={showPassword ? "Hide password" : "Show password"}
            >
              {showPassword ? <EyeOff className="h-4 w-4" /> : <Eye className="h-4 w-4" />}
            </button>
          </div>
        </div>

        {error && (
          <div className="rounded-lg border border-red-200 bg-red-50 px-3 py-2 text-xs font-medium text-red-700">
            {error}
          </div>
        )}

        <button
          type="submit"
          disabled={busy}
          className="flex w-full items-center justify-center gap-2 rounded-lg bg-slate-900 px-4 py-2.5 text-xs font-semibold text-white hover:bg-slate-800 disabled:opacity-60"
        >
          {mode === "register" ? <UserPlus className="h-3.5 w-3.5" /> : <Lock className="h-3.5 w-3.5" />}
          {busy
            ? mode === "register"
              ? "Creating Isolated Account..."
              : "Signing In..."
            : mode === "register"
            ? "Create Account & Continue"
            : "Sign In to Dashboard"}
        </button>

        <div className="border-t border-slate-100 pt-3 text-[11px] leading-relaxed text-slate-500">
          {mode === "register" ? (
            <span>
              Next step: you will link your own Delta Exchange India API Key &amp; Secret so your funds, bots, and
              profits stay 100% private.
            </span>
          ) : (
            <span>
              Engine: <code className="font-mono-num text-slate-700">{getEngineHttpUrl()}</code>. Your bots keep
              running 24/7 even when logged out.
            </span>
          )}
        </div>
      </form>
    </div>
  );
}
