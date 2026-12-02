import { existsSync, readdirSync, readFileSync, rmSync } from "node:fs";
import { spawnSync } from "node:child_process";
import { join } from "node:path";

const root = process.cwd();
const nextDir = join(root, ".next");
const buildIdFile = join(nextDir, "BUILD_ID");
const runtimeFile = join(nextDir, "server", "webpack-runtime.js");
const chunksDir = join(nextDir, "server", "chunks");
const docFile = join(nextDir, "server", "pages", "_document.js");

function hasValidProdBuild() {
  try {
    if (!existsSync(buildIdFile) || !existsSync(runtimeFile) || !existsSync(docFile) || !existsSync(chunksDir)) {
      return false;
    }
    const runtimeSrc = readFileSync(runtimeFile, "utf8");
    if (!runtimeSrc.includes("./chunks/")) {
      return false;
    }
    const chunks = readdirSync(chunksDir).filter((f) => f.endsWith(".js"));
    return chunks.length > 0;
  } catch {
    return false;
  }
}

if (!hasValidProdBuild()) {
  console.log("[Bot_1 Dashboard] Valid production .next build missing or stale — running clean next build...");
  rmSync(nextDir, { recursive: true, force: true });
  const nextBin = join(root, "node_modules", "next", "dist", "bin", "next");
  const res = spawnSync(process.execPath, [nextBin, "build"], { stdio: "inherit", cwd: root });
  if (res.status !== 0) {
    process.exit(res.status ?? 1);
  }
}
