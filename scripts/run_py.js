// 跨平台 Python 启动器（R5-08）。
// npm 的 prepack/postpublish 里直接写 `python` 在 Linux/macOS 上可能不存在（只有 python3），
// 这里按平台依次探测解释器，并原样透传退出码，避免 CI/发布机静默失败。
import { spawnSync } from "node:child_process";

const args = process.argv.slice(2);
if (args.length === 0) {
  console.error("用法: node scripts/run_py.js <script.py> [args...]");
  process.exit(2);
}

const candidates = process.platform === "win32"
  ? ["python", "py", "python3"]
  : ["python3", "python"];

for (const bin of candidates) {
  const r = spawnSync(bin, args, { stdio: "inherit" });
  if (r.error && r.error.code === "ENOENT") continue;
  if (r.error) {
    console.error(`无法启动 ${bin}: ${r.error.message}`);
    process.exit(1);
  }
  process.exit(typeof r.status === "number" ? r.status : 1);
}

console.error("找不到可用的 Python 解释器（已尝试: " + candidates.join(", ") + "）");
process.exit(127);
