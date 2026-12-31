#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一条命令发版：校验 → 同步 → 清单 → 推送 → npm publish → 打 tag → 升级本机副本。

## 为什么要有它

2026-12-15 实测踩了三次坑，全是"发版只做了一半"：

1. **推了 Gitee 却忘了 npm publish** —— npm 停在 6.33.15，本地已经 6.40.4，
   落后 26 个版本。
2. **npm publish 的退出码不可信** —— postpublish 里 autotag 推 GitHub 失败会让
   整条命令 exit 1，但 npm 其实**发成功了**。反过来也可能 exit 0 却没落地。
   **正确做法是查 registry 确认版本真的在**，不看退出码。
3. **publish 完不升级本机副本** —— DSH 跑的还是旧代码，
   "发布成功"只是 npm 上有，本机永远旧版（v6.31.x 时代吃过这个亏）。

## 顺序（顺序错了会漏东西）

    check-version → sync-engine → manifest → git commit+push → npm publish
      → 验 registry → 打 tag+推所有可用 remote → 同步 Trae CN 副本 → 重启面板

tag 必须在 publish **之后**打：tag 指向的提交要包含最终版本号。

## 用法

    python scripts/release.py --dry-run     # 只打印计划，不动任何东西
    python scripts/release.py               # 跑全流程
    python scripts/release.py --no-restart  # 不重启面板
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "package.json"
PANEL_PORT = 8765


def _run(args, *, cwd=None, timeout=300, capture=True):
    """跑一条命令，返回 (rc, out, err)。绝不因为命令失败就抛异常。"""
    try:
        r = subprocess.run(args, cwd=str(cwd or ROOT), capture_output=capture,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=timeout)
        return r.returncode, (r.stdout or ""), (r.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 1, "", str(exc)


def _npm(*args, timeout=300):
    """调用 npm。

    Windows 上 `npm` 是 `npm.cmd` 批处理，subprocess 直接传 "npm" 找不到
    （实测返回空、无异常，看起来像"命令成功但没输出"，很难查）。
    这里显式解析可执行路径，解析不到再退回 .cmd。
    """
    exe = shutil.which("npm") or shutil.which("npm.cmd") or "npm.cmd"
    return _run([exe, *args], timeout=timeout)


def local_version() -> str:
    d = json.loads(PKG.read_text(encoding="utf-8-sig"))
    return str(d.get("version") or "")


def npm_version(pkg: str = "lingshu-skill") -> str:
    rc, out, _ = _npm("view", pkg, "version", timeout=90)
    return (out or "").strip().splitlines()[-1] if rc == 0 and out.strip() else ""


def npm_has(pkg: str, ver: str) -> bool:
    """registry 上是否真的有这个版本。**这才是发布的唯一可信判据**。"""
    rc, out, _ = _npm("view", "%s@%s" % (pkg, ver), "version", timeout=90)
    return rc == 0 and ver in (out or "")


def remotes() -> list[str]:
    rc, out, _ = _run(["git", "remote"])
    return [x.strip() for x in (out or "").splitlines() if x.strip()] if rc == 0 else []


def panel_running() -> bool:
    rc, out, _ = _run(["netstat", "-ano", "-p", "TCP"], timeout=60)
    return rc == 0 and (":%d " % PANEL_PORT) in (out or "") and "LISTENING" in (out or "")


def restart_panel(dry: bool) -> str:
    """重启面板，让新代码生效。失败只报告，不中断发版。"""
    if dry:
        return "（dry-run 跳过重启）"
    # 找到占用端口的 PID
    rc, out, _ = _run(["netstat", "-ano", "-p", "TCP"], timeout=60)
    pid = ""
    for ln in (out or "").splitlines():
        if (":%d " % PANEL_PORT) in ln and "LISTENING" in ln:
            parts = ln.split()
            if parts:
                pid = parts[-1]
    if pid:
        _run(["taskkill", "/PID", pid, "/F"], timeout=60)
        time.sleep(2)
    py = sys.executable
    try:
        subprocess.Popen([py, str(ROOT / "scripts" / "panel_server.py"), "--no-browser"],
                         cwd=str(ROOT), stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        time.sleep(5)
        return "已重启（新 PID）" if panel_running() else "重启后端口未监听"
    except OSError as exc:
        return "重启失败：%s" % exc


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="灵枢发版：一条命令跑完全流程")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划")
    ap.add_argument("--no-restart", action="store_true", help="不重启面板")
    ap.add_argument("--skip-npm", action="store_true", help="跳过 npm publish")
    a = ap.parse_args(argv)

    ver = local_version()
    if not ver:
        print("[失败] package.json 读不到 version", file=sys.stderr)
        return 1

    nv = npm_version()
    print("本地版本：%s     npm 最新：%s" % (ver, nv or "?"))
    if nv == ver and npm_has("lingshu-skill", ver):
        print("[跳过] npm 上已有 %s，不重复发布" % ver)

    steps: list[tuple[str, list[str]]] = [
        ("版本一致性校验", [sys.executable, "scripts/check_version.py"]),
        ("同步 engine 副本", [sys.executable, "scripts/sync_engine.py"]),
        # 待办 #10/#11：v6.41.78 发版漏重算 CHECKSUMS（24 个不一致）；SDK _mods
        # 也长期没人同步。把这两步并进发版流水线，任何一步 --check 不过就中止。
        ("同步 SDK _mods", [sys.executable, "scripts/sync_sdk_mods.py"]),
        ("重算插件 CHECKSUMS", [sys.executable, "scripts/astrbot_plugin_lingshu/make_checksums.py"]),
        ("生成发布清单", [sys.executable, "scripts/make_manifest.py"]),
    ]
    # v6.41.71（FIX-07）：未定义名静态检查进发布门禁——NameError 类问题
    # （历史崩溃日志里 p_recall/_cfg_num/brain.exc 等）在发布前就拦下。
    steps.insert(0, ("未定义名检查", [sys.executable, "scripts/check_undefined_names.py"]))
    # 2026-12-31：文档数字一致性进发布门禁。实测 v6.41.93 加了设置项/CLI 命令，
    # README 的「设置页 N 项 / N 个 CLI 命令」没跟着变，因为 release 不跑 check_docs，
    # 一直漏到发布后才被发现。这里纳入，任何数字对不上直接中止。
    steps.insert(0, ("文档数字一致性", [sys.executable, "scripts/check_docs.py"]))

    # R5-10：记忆质量回归。有 QA 集与基线才跑，跌幅 >5pp 由 mem_bench 返回 1 拦下。
    # 放在同步/清单之前——质量退化的版本不该继续生成派生产物。
    _bench_qa = ROOT / "测试" / "bench" / "qa.jsonl"
    _bench_base = ROOT / "测试" / "bench" / "baseline.json"
    if _bench_qa.exists() and _bench_base.exists():
        steps.insert(0, ("记忆质量回归", [
            sys.executable, "scripts/mem_bench.py", "run",
            "--qa", str(_bench_qa), "--compare", str(_bench_base),
        ]))
    else:
        print("[跳过] 记忆质量回归：缺 测试/bench/qa.jsonl 或 baseline.json（先建基线再纳入门禁）")

    # BUG-03 修复（v6.41.63）：单测套件是**本机发布硬门禁**。测试/ 不入库
    # （.gitignore），CI 只能 SKIP；发布机必须真跑 测试/run_tests.py --jobs 4，
    # 缺失或失败立即中止——别把"没跑测试"留到发布之后才发现。
    _run_tests = ROOT / "测试" / "run_tests.py"
    if not _run_tests.exists():
        print("[失败] 缺 测试/run_tests.py：单测是本机发布硬门禁，中止发布。"
              "（测试不入库属正常，但发布机工作区必须有它）", file=sys.stderr)
        return 1
    steps.insert(0, ("单测套件（本机门禁）", [
        sys.executable, "测试/run_tests.py", "--jobs", "4",
    ]))

    if a.dry_run:
        print("\n[dry-run] 将依次执行：")
        for name, _ in steps:
            print("  · " + name)
        print("  · git add/commit/push（全部 remote）")
        print("  · npm publish" if not a.skip_npm else "  · （跳过 npm publish）")
        print("  · 验证 registry 上有 %s" % ver)
        print("  · git tag v%s + 推所有 remote" % ver)
        print("  · skill install（同步 Trae CN 副本）")
        print("  · 重启面板" if not a.no_restart else "  · （不重启面板）")
        return 0

    # ⓪ v6.41.8：**先自愈 .git**。
    # 实测这个仓库的 HEAD/config/index 一天内能丢 10 次，每次发版都要人工先跑
    # git_doctor；漏跑就会出现「commit 显示成功但历史里没有」的静默丢提交。
    # 放在最前面，缺了就重建（重建只用人能推导的信息，objects/refs 从不丢）。
    try:
        import git_doctor
        _gone = git_doctor.missing()
        if _gone:
            _fixed, _acted = git_doctor.repair()
            print("[自愈] .git 缺 %s，已重建（%s）"
                  % ("/".join(_gone), "；".join(_acted)[:70]))
        else:
            print("[OK] .git 三件套齐全")
    except Exception as _ge:
        print("[警告] .git 自检失败（继续发版）：%s" % _ge, file=sys.stderr)

    # ⓪b v6.41.11：**发版前全量语法检查**（血泪教训）。
    # v6.41.10 发版时 cli_backup.py 有个 IndentationError（我前一天改注释时缩进改坏了），
    # 结果：npm 和 git 都把坏代码**推出去了**，只有最后一步 skill install 才报错，
    # 而整体 exit code 还是 0 —— 等于"静默发了个坏的"。
    # 所以必须在任何外部动作之前，把所有脚本 compile 一遍。
    _bad = []
    for _py in sorted((ROOT / "scripts").rglob("*.py")):
        try:
            compile(_py.read_text(encoding="utf-8"), str(_py), "exec")
        except SyntaxError as _se:
            _bad.append("%s:%s %s" % (_py.name, _se.lineno, _se.msg))
    if _bad:
        print("[中止] 有 %d 个脚本语法错误，**不发布**：" % len(_bad), file=sys.stderr)
        for _b in _bad[:6]:
            print("   " + _b, file=sys.stderr)
        return 1
    print("[OK] 全部脚本语法检查通过")

    # ① 校验/同步/清单：任一失败就停，别带着脏状态发版
    for name, cmd in steps:
        # v6.41.76：单测步骤耗时随测试数增长（177 例 ≈ 280s，已贴近旧 300s 上限，
        # 机器一忙就超时把发版拦下）。给测试步骤独立放宽到 1200s，其余保持 300s。
        # 2026-12-31：记忆质量回归同样要逐条 recall（30 题 × 多次召回），机器忙时也会超 300s
        # → 那一刻报的是 Command timeout 而非"跌幅超标"，误当代码问题。一并放宽。
        _step_to = 1200 if ("单测" in name or "测试" in name or "记忆质量" in name) else 300
        rc, out, err = _run(cmd, timeout=_step_to)
        tail = (out or err).strip().splitlines()
        print("[%s] %s %s" % ("OK" if rc == 0 else "失败", name,
                              tail[-1][:90] if tail else ""))
        if rc != 0:
            print("[中止] %s 失败，发版停下" % name, file=sys.stderr)
            return 1

    # ② 提交并推送
    # ⓪c v6.41.17：**提交前再验一次 manifest 一致性**（npm 6.41.15 事故）。
    # 事故经过：并发会话改了 app_context.py / memory.py / panel_server.py，
    # 但没重算 manifest.json，于是发出去的包里**清单哈希和文件对不上**。
    # `skill install` 的校验是 fail-closed 的（防止装坏包），
    # 结果用户装任何版本都被这 3 个文件拦下 → 整体拒绝。
    # 更难查的是：包里文件本身完全一致（从 npm 重新下载对比哈希也相同），
    # 只有 manifest 自己和他的文件不一致 —— 看着像用户环境问题，其实是发布缺陷。
    _run(["git", "add", "-A"])
    _rc_m, _out_m, _ = _run([sys.executable, "scripts/make_manifest.py", "--check"])
    if _rc_m != 0:
        print("[警告] manifest 与文件不一致，重新生成后复验", file=sys.stderr)
        _run([sys.executable, "scripts/make_manifest.py"])
        _run(["git", "add", "-A"])
        _rc_m, _out_m, _ = _run([sys.executable, "scripts/make_manifest.py", "--check"])
        if _rc_m != 0:
            print("[失败] manifest 复验仍不一致，**不发布**（会导致装包校验失败）：",
                  file=sys.stderr)
            for _ml in (_out_m or "").strip().splitlines()[-4:]:
                print("   " + _ml[:110], file=sys.stderr)
            return 1
        print("[OK] manifest 已重算并通过复验")
    else:
        print("[OK] manifest 与文件一致")
    # 待办 #10：提交前再验一次 CHECKSUMS 与 SDK _mods（v6.41.78 就是漏了 checksums）。
    _rc_c, _out_c, _ = _run([sys.executable, "scripts/sync_sdk_mods.py", "--check"])
    if _rc_c != 0:
        print("[失败] SDK _mods 与 scripts/ 不一致，**不发布**：", file=sys.stderr)
        for _cl in (_out_c or "").strip().splitlines()[-4:]:
            print("   " + _cl[:110], file=sys.stderr)
        return 1
    print("[OK] SDK _mods 与 scripts/ 一致")
    _rc_ck, _out_ck, _ = _run([sys.executable,
                               "scripts/astrbot_plugin_lingshu/make_checksums.py", "--check"])
    if _rc_ck != 0:
        print("[失败] 插件 CHECKSUMS 与文件不一致，**不发布**：", file=sys.stderr)
        for _cl in (_out_ck or "").strip().splitlines()[-4:]:
            print("   " + _cl[:110], file=sys.stderr)
        return 1
    print("[OK] 插件 CHECKSUMS 与文件一致")
    _run(["git", "add", "-A"])
    # ⓪d v6.41.48：**隐私闸（用户要求）**——提交/推送前先扫待提交内容，
    # 发现用户姓名/个人路径/凭据/不该入库的文件就**中止发版**（fail-closed）。
    # 实测历史泄漏：cli.py 里写死 `E:\<用户>\文档\程序\垃圾桶`、CHANGELOG 3 处
    # 个人路径 —— 推到上游就永久留存。显式放行：`--allow-privacy`（会打警告）。
    _privacy_ok = True
    if "--allow-privacy" in sys.argv:
        print("[隐私闸] ⚠ 已用 --allow-privacy 显式放行（跳过检查）", file=sys.stderr)
    else:
        _pg = _run([sys.executable, "scripts/privacy_guard.py"])
        if _pg[0] != 0:
            for _line in ((_pg[1] or "") + (_pg[2] or "")).strip().splitlines()[-6:]:
                print("   " + _line[:110], file=sys.stderr)
            print("[中止] 隐私检查未通过，**不提交/不推送**", file=sys.stderr)
            return 1
        print("[OK] 隐私检查通过（无姓名/个人路径/凭据泄漏）")
    rc, _, _ = _run(["git", "diff", "--cached", "--quiet"])
    if rc != 0:
        _run(["git", "commit", "-m", "release: v%s" % ver])
        # v6.41.5：**提交后自检**。实测 .git 损坏会让提交悄悄丢掉——
        # 6.41.4 发版时 commit 显示成功，但 .git 三件套随后损坏，
        # git reset 重建后 HEAD 回到上一个版本，那条提交从历史里消失了。
        # 所以 commit 之后必须立即验证 HEAD 消息里真的有这次版本号。
        rc_v, head_out, _ = _run(["git", "log", "--oneline", "-1"])
        if rc_v != 0 or ("v%s" % ver) not in (head_out or ""):
            print("[警告] 提交丢失（HEAD=%s），重试一次" % (head_out or "?").strip()[:40],
                  file=sys.stderr)
            _run(["git", "add", "-A"])
            _run(["git", "commit", "-m", "release: v%s（补交：上次提交被 .git 损坏吞掉）" % ver])
            rc_v, head_out, _ = _run(["git", "log", "--oneline", "-1"])
            if rc_v != 0 or ("v%s" % ver) not in (head_out or ""):
                print("[失败] 提交两次都没落到历史里，.git 可能已损坏。"
                      "先跑 python scripts/git_doctor.py 再发版", file=sys.stderr)
                return 1
        print("[OK] 已提交 release: v%s（HEAD 自检通过）" % ver)
    else:
        print("[OK] 无待提交改动")
    for rm in remotes():
        rc, _, err = _run(["git", "push", rm, "HEAD"], timeout=600)
        print("[%s] push %s %s" % ("OK" if rc == 0 else "失败", rm,
                                   "" if rc == 0 else (err or "").strip()[:80]))
    # v6.41.5：推送后**回读远端**确认真到位（本地以为推了、远端没收过也发生过）
    for rm in remotes():
        rc, out, _ = _run(["git", "ls-remote", rm, "HEAD"], timeout=120)
        rc2, local_sha, _ = _run(["git", "rev-parse", "HEAD"])
        if rc == 0 and rc2 == 0:
            remote_sha = (out or "").split()[0] if (out or "").split() else ""
            if remote_sha and remote_sha != local_sha.strip():
                print("[警告] %s 的远端 HEAD 与本地不一致（远端 %s，本地 %s）"
                      % (rm, remote_sha[:8], local_sha.strip()[:8]), file=sys.stderr)

    # ③ npm publish —— 退出码不可信；registry 查询也有延迟，两者都要看
    if not a.skip_npm:
        if npm_has("lingshu-skill", ver):
            print("[OK] npm 已有 %s，跳过发布" % ver)
        else:
            rc, out, err = _npm("publish", timeout=900)
            blob = ((out or "") + (err or ""))
            # v6.41.2 实测：npm 的 registry 索引**可能延迟十几分钟到几十分钟**。
            # 6.41.1 发布后 30 秒查是 404、20 分钟后才变成 latest；
            # 6.40.4 也是隔了几十分钟才查到。
            # 所以判据不能只靠"立刻查得到"，还要认这两条**发布确实提交了**的证据：
            #   ① 输出里有 `+ <pkg>@<ver>`（npm 成功提交的标准提示）
            #   ② E409 Cannot publish over previously staged（版本已被占住，
            #      说明上一次提交成功了，只是索引没刷新）
            _committed = ("+ %s@%s" % ("lingshu-skill", ver)) in blob
            _staged = ("e409" in blob.lower() or "cannot publish over" in blob.lower())
            if _committed or _staged:
                # 再给 registry 一点时间，但**不因为查不到就判失败**
                for _ in range(6):
                    if npm_has("lingshu-skill", ver):
                        print("[OK] npm 已发布 %s（registry 已确认）" % ver)
                        break
                    time.sleep(5)
                else:
                    why = "E409 版本已占位" if _staged else "publish 输出已确认提交"
                    print("[OK] npm 已提交 %s（%s；索引有延迟，稍后用 "
                          "`npm view lingshu-skill@%s version` 复查）" % (ver, why, ver))
            else:
                print("[失败] npm 没有接收 %s（publish rc=%s）" % (ver, rc), file=sys.stderr)
                for ln in blob.strip().splitlines()[-4:]:
                    print("   " + ln[:110], file=sys.stderr)
                return 1

    # ④ tag 必须在 publish 之后：指向包含最终版本号的提交
    tag = "v%s" % ver
    rc, _, _ = _run(["git", "rev-parse", "-q", "--verify", "refs/tags/" + tag])
    if rc != 0:
        _run(["git", "tag", "-a", tag, "-m", "lingshu %s" % tag])
    for rm in remotes():
        rc, _, err = _run(["git", "push", rm, tag], timeout=600)
        print("[%s] tag %s -> %s %s" % ("OK" if rc == 0 else "失败", tag, rm,
                                        "" if rc == 0 else (err or "").strip()[:80]))

    # ⑤ 升级本机副本（否则"发布成功"只存在于 npm 上）
    rc, out, err = _run([sys.executable, "scripts/brain.py", "skill", "install",
                         "lingshu", "--from", str(ROOT), "--force", "--yes"],
                        timeout=600)
    print("[%s] 同步本机副本 %s" % ("OK" if rc == 0 else "失败",
                                    ((out or err) or "").strip().splitlines()[-1][:80]
                                    if ((out or err) or "").strip() else ""))
    # v6.41.11：副本同步失败**必须让整条命令失败**。
    # v6.41.10 的教训：npm/git 都成功了，最后这步 IndentationError，
    # 但脚本仍 exit 0——看起来"发版完成"，实际运行时副本是坏的。
    # 发布是"全链到位"才算成功，最后一步失败就该红。
    if rc != 0:
        print("[失败] 本机副本同步失败，这次发版不算完成"
              "（npm/git 已推出，需要修好后重跑）", file=sys.stderr)
        return 1

    # ⑥ 重启面板
    if not a.no_restart:
        print("[面板] " + restart_panel(False))

    print("\n发版完成：v%s" % ver)
    return 0


if __name__ == "__main__":
    for _n in ("stdout", "stderr"):
        _s = getattr(sys, _n, None)
        _fn = getattr(_s, "reconfigure", None)
        if callable(_fn):
            try:
                _fn(encoding="utf-8")
            except Exception:
                pass
    sys.exit(main())
