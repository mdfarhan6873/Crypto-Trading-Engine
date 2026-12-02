import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Bot_1 — Delta Exchange India Live Grid Workspace",
  description:
    "Live Delta Exchange India Quant Grid Workspace with Recorded-Point Engine, Interactive Charts & Account Sync",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body className="min-h-screen bg-slate-50/70 text-slate-900">
        <main className="mx-auto max-w-[1640px] px-3 py-3 sm:px-5 sm:py-4">{children}</main>
      </body>
    </html>
  );
}
