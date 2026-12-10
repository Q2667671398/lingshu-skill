# -*- coding: utf-8 -*-
"""灵枢测试统一入口：**先隔离 HOME，再逐个跑**。

为什么需要它：测试都是纯标准库脚本，直接 `python tests/test_xxx.py` 跑时，
`BRAIN_MEMORY_HOME` 没设就是真实记忆库——有些用例（如 `test_release_drift` 里
模拟扫描失败的那条）会通过 `core.log_event` 往真实 `~/.brain-memory/lingshu.log`
写日志。2026-11-20 就因此在本机真库日志里留下两条假的「扫描 DSH 副本失败」，
排障时把我自己带偏过一次。

本入口做三件事：
  1. 把 `BRAIN_MEMORY_HOME` / `LINGSHU_GLOBAL_SKILLS` 指到临时目录（每个测试文件
     一个独立目录，互不干扰，跑完删掉）；
  2. 逐个运行 `tests/test_*.py`，失败时打印该文件最后 40 行输出；
  3. 汇总 `N/M 通过`，有失败则退出码 1。

用法：
    python scripts/run_tests.py            # 全量
    python scripts/run_tests.py restore    # 只跑文件名含 restore 的
    python scripts/run_tests.py -v         # 打印每个文件的 PASS 行
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import json
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"


def main(argv: list[str]) -> int:
    verbose = "-v" in argv or "--verbose" in argv
    keywords = [a for a in argv if not a.startswith("-")]
    # LS2-147（v5.88）：--failed-only 只重跑上次失败的用例——
    # 上次运行的结果记在 tests/.last_failed.json（文件名列表），敏捷迭代时省时间。
    failed_only = "--failed-only" in argv
    _last_failed_file = TESTS / ".last_failed.json"
    if failed_only:
        try:
            _prev = json.loads(_last_failed_file.read_text(encoding="utf-8"))
            _prev_names = [x for x in (_prev.get("failed") or []) if x]
        except Exception:
            _prev_names = []
        if not _prev_names:
            print("[提示] 没有上次失败记录（或记录为空）——全部通过，无事可做。")
            return 0
        keywords = [Path(n).stem for n in _prev_names]
    # 跑测前先把 engine 派生产物刷一遍（幂等）：否则"改了 scripts 忘了 sync"会让
    # engine-sync 相关的测试红灯，看起来像业务 bug，实际只是产物过期（2026-11-29 连踩 3 次）。
    # 失败不阻断：同步脚本自己缺失/出错时照常跑测试，只是多一条提示。
    _sync = ROOT / "scripts" / "sync_engine.py"
    if _sync.is_file():
        # LS-141（v5.70）：run_tests 必须检查 engine 预同步退出码！
        # 旧实现同步失败只打提示继续跑——engine-sync 相关测试会因产物过期红灯，
        # 或更糟：过期的 engine 副本让某些测试**假通过**。同步非零退出必须整体失败。
        try:
            _r = subprocess.run([sys.executable, str(_sync)], capture_output=True,
                                text=True, encoding="utf-8", errors="replace", timeout=120)
            _line = next((l for l in (_r.stdout or "").splitlines() if "[sync]" in l), "")
            if _line:
                print(_line)
            if _r.returncode != 0:
                _err = (_r.stderr or _r.stdout or "").strip()[-500:]
                print(f"[错误] engine 预同步失败（exit {_r.returncode}），中止测试：{_err}",
                      file=sys.stderr)
                return 2
        except Exception as _e:  # noqa: BLE001
            print(f"[错误] engine 预同步异常，中止测试：{_e}", file=sys.stderr)
            return 2
    files = sorted(TESTS.glob("test_*.py"))
    if keywords:
        files = [f for f in files if any(k in f.name for k in keywords)]
    if not files:
        print("[错误] 没有匹配的测试文件", file=sys.stderr)
        return 2

    print(f"共 {len(files)} 个测试文件（每个独立临时 HOME）")
    # LS3-PERF-12（v6.6.2）：--jobs N 并行分片——每个测试独立临时 HOME 本就互不干扰，
    # 串行 60+ 文件要 10 分钟+，并行能把墙钟时间压到 1/N。Windows 上进程创建较重，
    # 默认串行；显式传 --jobs 才并行。=0 或省略走串行（保持旧行为）。
    _jobs = 1
    for _i, _a in enumerate(argv):
        if _a == "--jobs" and _i + 1 < len(argv):
            try:
                _jobs = max(1, int(argv[_i + 1]))
            except ValueError:
                _jobs = 1
        elif _a.startswith("--jobs="):
            try:
                _jobs = max(1, int(_a.split("=", 1)[1]))
            except ValueError:
                _jobs = 1
    if _jobs > 1:
        print(f"并行模式：{_jobs} 路")
    failed: list[tuple[str, str]] = []
    ran = 0

    def _run_one(f):
        """跑单个测试文件，返回 (name, ok, tail)。独立临时 HOME，互不干扰。"""
        tmp = Path(tempfile.mkdtemp(prefix="ls-test-"))
        env = dict(os.environ)
        env["BRAIN_MEMORY_HOME"] = str(tmp / "home")
        env["LINGSHU_GLOBAL_SKILLS"] = str(tmp / "skills")
        # LS-145（v5.70）：隔离测试中的桌面快捷方式路径——重定向到临时目录，
        # 验证真实用户桌面不出现测试 .lnk。
        env["LINGSHU_TEST_DESKTOP_DIR"] = str(tmp / "desktop")
        env["PYTHONIOENCODING"] = "utf-8"
        (tmp / "home").mkdir(parents=True, exist_ok=True)
        (tmp / "skills").mkdir(parents=True, exist_ok=True)
        (tmp / "desktop").mkdir(parents=True, exist_ok=True)
        try:
            # LS-142（v5.70）：测试超时终止整个子进程树！
            # Windows 上用 CREATE_NEW_PROCESS_GROUP + taskkill /T；POSIX 用进程组 kill。
            # 超时的测试可能拉起面板/服务等后代进程——只杀直接子进程会留下孤儿占用端口，
            # 干扰后续重试。
            import subprocess as _sp
            _creation = _sp.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
            r = subprocess.run([sys.executable, str(f)], capture_output=True, text=True,
                               encoding="utf-8", errors="replace", timeout=1800, env=env,
                               creationflags=_creation if os.name == "nt" else 0,
                               start_new_session=(os.name != "nt"))
        except subprocess.TimeoutExpired as _te:
            # 超时后杀整棵进程树
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(_te.pid or 0)],
                                   capture_output=True, timeout=10)
                else:
                    import signal
                    os.killpg(os.getpgid(_te.pid), signal.SIGKILL)
            except Exception as _e:
                log_event("run_tests", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
            shutil.rmtree(tmp, ignore_errors=True)
            return f.name, False, "超时（>30 分钟）", None
        out = (r.stdout or "") + (r.stderr or "")
        shutil.rmtree(tmp, ignore_errors=True)
        if r.returncode == 0:
            return f.name, True, "", out
        tail = "\n".join(out.strip().splitlines()[-40:])
        return f.name, False, tail, out

    if _jobs > 1:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        with ThreadPoolExecutor(max_workers=_jobs) as _pool:
            _futs = {_pool.submit(_run_one, f): f for f in files}
            for _fu in as_completed(_futs):
                name, ok, tail, out = _fu.result()
                ran += 1
                if ok:
                    print(f"PASS {name}")
                    if verbose and out:
                        for line in out.splitlines():
                            if line.startswith(("PASS ", "FAIL ", "ERROR ", "   SKIP")):
                                print("     " + line)
                else:
                    failed.append((name, tail))
                    print(f"FAIL {name}{'（超时）' if tail.startswith('超时') else ''}")
    else:
        for f in files:
            ran += 1
            name, ok, tail, out = _run_one(f)
            if ok:
                print(f"PASS {name}")
                if verbose and out:
                    for line in out.splitlines():
                        if line.startswith(("PASS ", "FAIL ", "ERROR ", "   SKIP")):
                            print("     " + line)
            else:
                if tail.startswith("超时"):
                    failed.append((name, tail))
                    print(f"FAIL {name} 超时")
                else:
                    failed.append((name, tail))
                    print(f"FAIL {name}")

    # —— 失败重试一次（可见，不掩盖）——
    # 本机 360/索引器在 66 个测试文件连跑时会造成瞬时占用，个别测试（如
    # checkpoint 的 git 取证、behavior baseline 的读写）会偶发失败、单跑必过。
    # 这里对**失败的文件整体重跑一次**：过了就标 "PASS(重试后)"，仍不过才算失败。
    # 不做静默重试——重试过的事实必须打出来，否则等于用重试掩盖真回归。
    if failed:
        print()
        print("[重试] 对 %d 个失败文件各重跑一次..." % len(failed))
        still = []
        for name, detail in failed:
            f = next((x for x in files if x.name == name), None)
            if f is None:
                still.append((name, detail))
                continue
            tmp2 = Path(tempfile.mkdtemp(prefix="ls-retry-"))
            env2 = dict(os.environ)
            env2["BRAIN_MEMORY_HOME"] = str(tmp2 / "home")
            env2["LINGSHU_GLOBAL_SKILLS"] = str(tmp2 / "skills")
            env2["LINGSHU_TEST_DESKTOP_DIR"] = str(tmp2 / "desktop")
            env2["PYTHONIOENCODING"] = "utf-8"
            (tmp2 / "home").mkdir(parents=True, exist_ok=True)
            (tmp2 / "skills").mkdir(parents=True, exist_ok=True)
            (tmp2 / "desktop").mkdir(parents=True, exist_ok=True)
            try:
                r2 = subprocess.run([sys.executable, str(f)], capture_output=True, text=True,
                                    encoding="utf-8", errors="replace", timeout=1800, env=env2)
            except subprocess.TimeoutExpired:
                still.append((name, detail))
                shutil.rmtree(tmp2, ignore_errors=True)
                continue
            shutil.rmtree(tmp2, ignore_errors=True)
            if r2.returncode == 0:
                print(f"  PASS(重试后) {name}")
            else:
                out2 = (r2.stdout or "") + (r2.stderr or "")
                still.append((name, "\n".join(out2.strip().splitlines()[-40:])))
        failed = still

    # LS-143（v5.70）：将 .mjs 测试纳入统一测试与 CI！
    # 旧实现只跑 test_*.py——test_resilience.mjs / test_timectx_fold.mjs /
    # test_ls091_guard_lru.mjs 从未被统一门禁执行，回归发现不了。
    node_files = sorted(TESTS.glob("test_*.mjs"))
    node_ok = 0
    if node_files:
        _node = shutil.which("node")
        if _node is None:
            # LS-144（v5.70）：缺少 Node 时明确 SKIP/FAIL 而非静默 PASS！
            print("[SKIP] 未找到 node 可执行文件，跳过 %d 个 .mjs 测试"
                  "（JS 门禁未检查，发布前请安装 Node）" % len(node_files))
            failed.append((".mjs 测试（全部）", "缺少 node：JS 测试未执行（SKIP 不算通过）"))
        else:
            for mf in node_files:
                ran += 1
                try:
                    _env = dict(os.environ)
                    _env["BRAIN_MEMORY_HOME"] = str(tempfile.mkdtemp(prefix="ls-mjs-") + "/home")
                    rm = subprocess.run([_node, "--test", str(mf)], capture_output=True,
                                        text=True, encoding="utf-8", errors="replace",
                                        timeout=300, env=_env)
                    out_m = (rm.stdout or "") + (rm.stderr or "")
                    if rm.returncode == 0:
                        node_ok += 1
                        print(f"PASS {mf.name}")
                    else:
                        tail_m = "\n".join(out_m.strip().splitlines()[-30:])
                        failed.append((mf.name, tail_m))
                        print(f"FAIL {mf.name}（exit {rm.returncode}）")
                except subprocess.TimeoutExpired:
                    failed.append((mf.name, "超时（>5 分钟）"))
                    print(f"FAIL {mf.name} 超时")
                except Exception as _ne:  # noqa: BLE001
                    failed.append((mf.name, str(_ne)))
                    print(f"FAIL {mf.name}：{_ne}")

    print()
    if failed:
        for name, detail in failed:
            print("=" * 70)
            print(f"失败：{name}")
            print(detail)
        print()
        print(f"{ran - len(failed)}/{ran} 通过，{len(failed)} 个失败")
        # LS2-147（v5.88）：记录失败清单，供 --failed-only 敏捷重跑
        try:
            _last_failed_file.write_text(json.dumps(
                {"ts": time.time(), "failed": [n for n, _ in failed]},
                ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception as _e:
            log_event("run_tests", f"静默异常: {_e}", level="warn")  # LS3-OBS（v5.101）
            pass
        return 1
    # 全部通过：清掉失败记录
    try:
        _last_failed_file.unlink(missing_ok=True)
    except Exception as _e:
        log_event("run_tests", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    print(f"{ran}/{ran} 通过")
    return 0


def _ensure_utf8_stdout() -> None:
    """把 stdout/stderr 切到 UTF-8，避免 Windows 控制台（cp1252/cp936）编不了中文就崩。

    为什么必须有：CI 的 windows-latest stdout 是 cp1252，脚本一 print 中文就
    UnicodeEncodeError 直接退出（实测 sync_engine.py 因此挂掉，Ubuntu 同期正常）。
    这不是业务 bug，是"中文输出 + 非 UTF-8 控制台"的必然结果。

    reconfigure 不可用（3.6 及更早 / 被替换过的流）时静默跳过，绝不因此再崩。
    """
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        fn = getattr(stream, "reconfigure", None)
        if callable(fn):
            try:
                fn(encoding="utf-8", errors="replace")
                continue
            except (OSError, ValueError, AttributeError):
                pass
        # 退路：包一层 UTF-8 writer（errors=replace，坏字符变 ?，不打断程序）
        try:
            import io
            buf = getattr(stream, "buffer", None)
            if buf is not None:
                setattr(sys, name,
                        io.TextIOWrapper(buf, encoding="utf-8", errors="replace",
                                         line_buffering=True))
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    _ensure_utf8_stdout()
    sys.exit(main(sys.argv[1:]))
