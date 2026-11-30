# -*- coding: utf-8 -*-
"""doctor 新增两项自检（v3.56）回归测试。

覆盖：
  runtime-liveness —— 无状态文件 PASS；days 落后 >2 天 WARN；今日补跑仍失败 WARN；
                     海马体 >24 小时无新增 WARN；新 diag 文件 WARN
  failures         —— 空账 PASS；关键路径（backup/meta/lock…）出现即 WARN；
                     非关键路径少量记录 PASS

全部用隔离 HOME + BRAIN_CRON_STATE / APP_DSH 覆盖，绝不读真机 ~/.dsh 与真实记忆库。
跑法：python tests/test_doctor_runtime.py   （退出码 0 = 全过）
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BRAIN = ROOT / "scripts" / "brain.py"

FAILS: list[str] = []


def check(name: str, ok: bool, detail="") -> None:
    print(("PASS " if ok else "FAIL ") + name + (("  -> " + str(detail)) if detail else ""))
    if not ok:
        FAILS.append(name)


class Sandbox:
    """一次用例一套临时目录：记忆库 / cron 状态 / diag 同处其中。"""

    def __init__(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="lingshu-doctor-"))
        self.home = self.dir / "mem"
        self.dsh = self.dir / "dsh"
        self.home.mkdir()
        self.dsh.mkdir()

    @property
    def state(self) -> Path:
        return self.dsh / "lingshu-cron-state.json"

    def write_state(self, obj: dict) -> None:
        self.state.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")

    def env(self) -> dict:
        env = {k: v for k, v in os.environ.items()
               if k not in ("BRAIN_MEMORY_READONLY", "BRAIN_MEMORY_HOME")}
        env.update({
            "BRAIN_MEMORY_HOME": str(self.home),
            "BRAIN_CRON_STATE": str(self.state),
            "APP_DSH": str(self.dsh),
            "PYTHONIOENCODING": "utf-8",
        })
        return env

    def doctor(self) -> dict:
        r = subprocess.run([sys.executable, str(BRAIN), "doctor", "--json"],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", env=self.env(), timeout=180)
        try:
            data = json.loads(r.stdout or "{}")
        except ValueError:
            print("  doctor 输出不是 JSON：", (r.stdout or "")[:300], (r.stderr or "")[:300])
            return {}
        return {c.get("name"): c for c in data.get("checks", [])}

    def cleanup(self) -> None:
        shutil.rmtree(self.dir, ignore_errors=True)


TODAY = date.today()
STALE = (TODAY - timedelta(days=3)).isoformat()


def case_no_state() -> None:
    sb = Sandbox()
    try:
        c = sb.doctor().get("runtime-liveness") or {}
        check("无 cron 状态文件 → PASS", c.get("status") == "PASS", c.get("detail", ""))
    finally:
        sb.cleanup()


def case_stale_days() -> None:
    sb = Sandbox()
    try:
        sb.write_state({"turns": {"a": 9},
                        "days": {"daily": STALE, "backup": STALE, "drift": STALE}})
        c = sb.doctor().get("runtime-liveness") or {}
        ok = c.get("status") == "WARN" and "落后 3 天" in str(c.get("detail"))
        check("days 落后 3 天 → WARN", ok, c.get("detail", ""))
    finally:
        sb.cleanup()


def case_fresh_days() -> None:
    sb = Sandbox()
    try:
        sb.write_state({"turns": {"a": 9},
                        "days": {"daily": TODAY.isoformat(), "backup": TODAY.isoformat()}})
        c = sb.doctor().get("runtime-liveness") or {}
        check("days 是今天 → PASS", c.get("status") == "PASS", c.get("detail", ""))
    finally:
        sb.cleanup()


def case_retry_failed() -> None:
    sb = Sandbox()
    try:
        # cron 插件在"今天补跑过一次仍失败"时也会把 days 标成今天，只看 days 会漏
        sb.write_state({"days": {"backup": TODAY.isoformat()},
                        "retries": {"backup": {"date": TODAY.isoformat(), "count": 1}}})
        c = sb.doctor().get("runtime-liveness") or {}
        ok = c.get("status") == "WARN" and "补跑仍失败" in str(c.get("detail"))
        check("今日补跑仍失败 → WARN", ok, c.get("detail", ""))
    finally:
        sb.cleanup()


def case_diag_recent() -> None:
    sb = Sandbox()
    try:
        sb.write_state({"days": {"daily": TODAY.isoformat()}})
        (sb.dsh / "lingshu-diag.json").write_text('{"reason": "no brain.py"}', encoding="utf-8")
        c = sb.doctor().get("runtime-liveness") or {}
        ok = c.get("status") == "WARN" and "diag" in str(c.get("detail"))
        check("新 diag 文件 → WARN", ok, c.get("detail", ""))
    finally:
        sb.cleanup()


def case_hippocampus_stale() -> None:
    sb = Sandbox()
    try:
        sb.write_state({"days": {"daily": TODAY.isoformat()}})
        hip = sb.home / "hippocampus.jsonl"
        hip.write_text(json.dumps({"id": "m_1", "text": "内容"}) + "\n", encoding="utf-8")
        old = time.time() - 30 * 3600
        os.utime(hip, (old, old))
        c = sb.doctor().get("runtime-liveness") or {}
        ok = c.get("status") == "WARN" and "小时无新增" in str(c.get("detail"))
        check("海马体 30 小时无新增 → WARN", ok, c.get("detail", ""))
    finally:
        sb.cleanup()


def case_failures_empty() -> None:
    sb = Sandbox()
    try:
        c = sb.doctor().get("failures") or {}
        ok = c.get("status") == "PASS" and "没有" in str(c.get("detail"))
        check("failures 空账 → PASS", ok, c.get("detail", ""))
    finally:
        sb.cleanup()


def case_failures_critical() -> None:
    sb = Sandbox()
    try:
        rows = [{"ts": int(time.time()), "kind": "backup.sha", "level": "warn", "msg": "hash 不一致"}] * 3
        (sb.home / "failures.jsonl").write_text(
            "\n".join(json.dumps(r, ensure_ascii=False) for r in rows) + "\n", encoding="utf-8")
        c = sb.doctor().get("failures") or {}
        ok = c.get("status") == "WARN" and "3 条" in str(c.get("detail"))
        check("关键路径失败 3 条 → WARN", ok, c.get("detail", ""))
    finally:
        sb.cleanup()


def case_failures_noncritical() -> None:
    sb = Sandbox()
    try:
        row = {"ts": int(time.time()), "kind": "insights.scan", "level": "warn", "msg": "偶发"}
        (sb.home / "failures.jsonl").write_text(
            json.dumps(row, ensure_ascii=False) + "\n", encoding="utf-8")
        c = sb.doctor().get("failures") or {}
        ok = c.get("status") == "PASS" and "1 条" in str(c.get("detail"))
        check("非关键少量记录 → PASS", ok, c.get("detail", ""))
    finally:
        sb.cleanup()


def main() -> int:
    for fn in (case_no_state, case_stale_days, case_fresh_days, case_retry_failed,
               case_diag_recent, case_hippocampus_stale, case_failures_empty,
               case_failures_critical, case_failures_noncritical):
        try:
            fn()
        except Exception as exc:
            check(fn.__name__ + " 执行异常", False, f"{type(exc).__name__}: {exc}")
    print(f"\n{'全部通过' if not FAILS else '失败：' + '、'.join(FAILS)}")
    return 0 if not FAILS else 1


def _ensure_utf8_stdout() -> None:
    """stdout/stderr 切 UTF-8——Windows CI 是 cp1252，print 中文会直接崩。"""
    for _name in ("stdout", "stderr"):
        _s = getattr(sys, _name, None)
        _fn = getattr(_s, "reconfigure", None)
        if callable(_fn):
            try:
                _fn(encoding="utf-8", errors="replace")
                continue
            except (OSError, ValueError, AttributeError):
                pass
        try:
            import io
            _buf = getattr(_s, "buffer", None)
            if _buf is not None:
                setattr(sys, _name,
                        io.TextIOWrapper(_buf, encoding="utf-8", errors="replace",
                                         line_buffering=True))
        except Exception:
            pass


if __name__ == "__main__":
    _ensure_utf8_stdout()
    sys.exit(main())
