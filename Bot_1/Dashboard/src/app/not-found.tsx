"use client";

import { useEffect } from "react";
import { useRouter } from "next/navigation";

export default function RedirectToWorkspaceNotFound() {
  const router = useRouter();

  useEffect(() => {
    router.replace("/");
  }, [router]);

  return (
    <div className="flex min-h-[60vh] items-center justify-center">
      <div className="rounded-lg border border-slate-200 bg-white px-5 py-4 text-center text-xs text-slate-600">
        Redirecting to Bot_1 Live Workspace...
      </div>
    </div>
  );
}
