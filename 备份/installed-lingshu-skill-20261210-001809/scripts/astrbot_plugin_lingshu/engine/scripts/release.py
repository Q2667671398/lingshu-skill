#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灵枢发版自动化（把台账第四节的发布流程串成一条命令）。

子命令
------
  python scripts/release.py bump <X.Y> ["小节标题"]
      1) 校验新版本 > 当前版本；
      2) 改四处版本：SKILL.md / package.json(X.Y.0) / README.md / CHANGELOG 首节占位；
      3) 按依赖序重生成：sync_engine → make_checksums → make_manifest；
      4) 跑六项检查 + 行为基线 + 全量测试，全绿才成功。
      不做 git 提交/tag/push（用户明确不做 tag/push，提交仍按"一个版本一个提交"手工或另配）。
      注意：若有新代码文件（如本脚本自己）尚未 git add，manifest --check 会拒绝——
      这是既有门禁，先 git add 新文件再 bump，脚本不替你决定哪些文件入库。

  python scripts/release.py publish
      1) 校验版本四处一致（check_version）+ 六项检查全绿；
      2) npm whoami 确认登录；
      3) 确认包版本比线上大（避免 E409 重复发）；
      4) npm publish；
      5) 轮询 registry 直到 latest==本地版本（npm staged 窗口最多 ~17 分钟）。
      不构建 tgz、不打 tag、不推 git。

  python scripts/release.py status
      打印当前版本 / 线上 latest / 是否可发。
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
REGISTRY = "https://registry.npmjs.org"
PKG_NAME = "lingshu-skill"

CHECKS = [
    ("manifest", ["scripts/make_manifest.py", "--check"]),
    ("sync", ["scripts/sync_engine.py", "--check"]),
    ("panel", ["scripts/panel_build.py", "--check"]),
    ("checksums", ["scripts/astrbot_plugin_lingshu/make_checksums.py", "--check"]),
    ("version", ["scripts/check_version.py"]),
    ("pressure", ["scripts/check_pressure_sync.py"]),
]
GENERATE = [
    ["scripts/sync_engine.py"],
    ["scripts/astrbot_plugin_lingshu/make_checksums.py"],
    ["scripts/make_manifest.py"],
]


def _run(args: list, *, capture: bool = False, timeout: int = 120) -> tuple[int, str]:
    cmd = [PY] + args
    # LS-127（v5.64）：发布相关子进程必须设置超时，防止挂起进程卡死整条发布链
    r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    out = (r.stdout + r.stderr) if capture else ""
    if not capture:
        # 直接透传，用户能看见进度
        print(r.stdout, end="")
        if r.stderr:
            print(r.stderr, end="", file=sys.stderr)
    return r.returncode, out


def cur_version() -> str:
    t = (ROOT / "SKILL.md").read_text(encoding="utf-8-sig")
    m = re.search(r"^version:\s*([\d.]+)", t, re.M)
    return m.group(1) if m else ""


def _ver_tuple(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v))


def registry_latest(timeout: int = 15) -> str | None:
    # LS-126（v5.64）：区分"线上无版本"与"网络/解析故障"！
    # 网络失败绝不能静默返回 None（调用方会误以为"已发布成功"），而是抛出明确异常
    # 让调用方 fail-closed 停止发布流程。
    try:
        with urllib.request.urlopen(f"{REGISTRY}/{PKG_NAME}", timeout=timeout) as r:
            d = json.load(r)
    except Exception as exc:
        raise RuntimeError(
            f"registry 查询失败（无法确认线上状态，发布流程必须中止）：{exc}") from exc
    return str(d.get("dist-tags", {}).get("latest", "")) or None


def do_bump(new_ver: str, title: str) -> int:
    new_ver = new_ver.strip().lstrip("v")
    if not re.fullmatch(r"\d+\.\d+", new_ver):
        print(f"[release] 版本格式应为 X.Y，收到 {new_ver!r}", file=sys.stderr)
        return 1
    # semver 不允许前导零：npm 会把 4.01.0 规范化成 4.1.0 发布出去，
    # 而本地 package.json 仍写 4.01.0，publish 轮询 registry 就永远等不到
    # 4.01.0（v4.01 就这么卡死过一次）。在这里挡掉。
    _bad = [seg for seg in new_ver.split(".")
            if len(seg) > 1 and seg.startswith("0") and seg.isdigit()]
    if _bad:
        fixed = ".".join(str(int(s)) if s.isdigit() else s for s in new_ver.split("."))
        print(f"[release] 版本号 {new_ver} 含前导零段 {_bad}（semver 不允许），"
              f"请改用 {fixed}", file=sys.stderr)
        return 1
    old = cur_version()
    if _ver_tuple(new_ver) <= _ver_tuple(old):
        print(f"[release] 新版本 {new_ver} 必须大于当前 {old}", file=sys.stderr)
        return 1

    # 1) 改四处版本（bytes，保 BOM/换行原样）
    # LS-124 / LS-125（v5.64）：增加预校验与事务回滚！
    # 旧实现直接原地改文件，若中途失败（磁盘满/权限/CHANGELOG 结构异常）会留下
    # 部分文件已改部分未改的混合状态。现在先备份原内容，任何一步失败立即逆序回滚。
    edits = [
        ("SKILL.md", f"version: {old}".encode(), f"version: {new_ver}".encode()),
        ("package.json", f'"version": "{old}.0"'.encode(), f'"version": "{new_ver}.0"'.encode()),
        ("README.md", f"**v{old}**".encode(), f"**v{new_ver}**".encode()),
    ]
    # 预校验：所有替换锚点必须存在，任何一项不匹配都提前拒绝，绝不半途改坏
    _pre = {}
    for rel, o, n in edits:
        p = ROOT / rel
        b = p.read_bytes()
        if o not in b:
            print(f"[release] {rel} 没找到版本标记 {o!r}，拒绝继续", file=sys.stderr)
            return 1
        _pre[rel] = b
    applied: list = []
    try:
        for rel, o, n in edits:
            p = ROOT / rel
            b = _pre[rel]
            nb = b.replace(o, n, 1)
            p.write_bytes(nb)
            applied.append((p, b))
        # 1b) SKILL-lite / SKILL-tiny 的 version 跟着走。
        # 它们不触发"必须升版"（裁剪文档，正文可能长期不动），但头部的 version 若十年不动，
        # 会让人误判"这份文档对得上引擎"。用字节级正则改，保 BOM 与原换行。
        for rel in ("SKILL-lite.md", "SKILL-tiny.md"):
            lp = ROOT / rel
            if not lp.is_file():
                continue
            b = lp.read_bytes()
            nb, cnt = re.subn(rb"^version:\s*[\d.]+",
                              f"version: {new_ver}".encode(), b, count=1, flags=re.M)
            if cnt:
                lp.write_bytes(nb)
                applied.append((lp, b))
                print(f"[release] {rel} version → {new_ver}")
    except BaseException as bump_err:
        # LS-125：回滚已应用的版本文件，绝不留下半改状态
        for p, old_b in reversed(applied):
            try:
                p.write_bytes(old_b)
            except Exception as _e:
                log_event("release", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
        print(f"[release] 版本文件写入失败，已回滚：{bump_err}", file=sys.stderr)
        return 1

    # 1c) CHANGELOG **新增**版本段而非改写旧段（LS-124）
    # 旧实现直接改写首个 `## vX.Y（date）` 标题，导致旧版本发布记录被永久覆盖丢失。
    # 现在保留旧标题并在其前插入新版本占位段，维护历史完整性。
    cl = ROOT / "CHANGELOG.md"
    t = cl.read_text(encoding="utf-8")
    first = re.search(r"^## v[\d.]+（[^）]*）", t, re.M)
    if not first:
        print("[release] CHANGELOG.md 找不到首节标题，拒绝继续", file=sys.stderr)
        return 1
    today = time.strftime("%Y-%m-%d")
    cl_old = t
    t = t[:first.start()] + f"## v{new_ver}（{today}）\n\n（占位：正文由维护者补齐）\n\n" + t[first.start():]
    try:
        cl.write_text(t, encoding="utf-8", newline="")
        applied.append((cl, cl_old.encode("utf-8")))
    except BaseException as cl_err:
        for p, old_b in reversed(applied):
            try:
                p.write_bytes(old_b)
            except Exception as _e:
                log_event("release", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
        print(f"[release] CHANGELOG 写入失败，已回滚版本文件：{cl_err}", file=sys.stderr)
        return 1

    # 2) 重生成派生文件
    print(f"[release] 版本 {old} → {new_ver}；重生成派生文件...")
    for gen in GENERATE:
        code, _ = _run(gen)
        if code != 0:
            print(f"[release] 生成失败：{gen}", file=sys.stderr)
            return 1

    # 3) 验证
    return do_verify()


def do_verify() -> int:
    bad = []
    for name, args in CHECKS:
        code, out = _run(args, capture=True)
        print(f"  {name}: {'OK' if code == 0 else 'FAIL'}")
        if code != 0:
            bad.append(name)
            tail = (out or "").strip().splitlines()[-3:]
            for ln in tail:
                print(f"     {ln}", file=sys.stderr)
    print("[release] 行为基线...")
    code, _ = _run(["scripts/behavior_baseline.py", "check"])
    print(f"  baseline: {'OK' if code == 0 else 'FAIL'}")
    if code != 0:
        bad.append("baseline")
    print("[release] 全量测试...")
    code, out = _run(["scripts/run_tests.py"], capture=True)
    print(out.rstrip()[-400:] if out else "")   # 透出末尾统计行
    print(f"  tests: {'OK' if code == 0 else 'FAIL'}")
    if code != 0:
        bad.append("tests")
        # 失败时必须点名：否则发版日志只说"tests: FAIL"，事后无法定位
        fails = [ln.strip() for ln in out.splitlines() if ln.strip().startswith("FAIL ")]
        for ln in fails[:10]:
            print(f"     {ln}", file=sys.stderr)
    if bad:
        print(f"[release] 验证失败：{', '.join(bad)}", file=sys.stderr)
        return 1
    print("[release] 全部验证通过 ✔")
    return 0


def _publish_preflight() -> int:
    """发布前置守卫（§4 二-B 流程固化）：发布物过期是最隐蔽的事故——
    registry 上能看到新版本号，装下来却是旧代码。

    两道检查都是只读的（`--check` 不写文件）：
      1. engine 副本（发布包里的派生脚本）
      2. 已安装副本（宿主实际加载的那份）
    """
    checks = (("scripts/sync_engine.py", "engine 副本"),
              ("scripts/_sync_trae_cn.py", "已安装副本"))
    for script, label in checks:
        try:
            rc, _ = _run([script, "--check"])
        except Exception as exc:  # noqa: BLE001
            print(f"[release] 守卫执行失败（{label}）：{exc}", file=sys.stderr)
            return 1
        if rc != 0:
            print(f"[release] 发布中止：{label}与源码不一致（差异见上）。"
                  "先跑对应同步脚本，再发布。", file=sys.stderr)
            return 1
    print("[release] 前置守卫通过：engine 副本与已安装副本都与源码一致")
    return 0


def do_publish(wait_minutes: int) -> int:
    # 发布前置守卫：副本过期就中止（只读检查，不写文件）
    if _publish_preflight() != 0:
        return 1
    # npm 版本是 X.Y.0（package.json），registry 的 latest 也是 X.Y.0——
    # 必须用这个格式比较；用 SKILL.md 的 X.Y 会永远匹配不上 staged 轮询目标。
    ver = json.loads((ROOT / "package.json").read_text(encoding="utf-8-sig"))["version"]
    if do_verify() != 0:
        return 1
    npm = shutil.which("npm") or shutil.which("npm.cmd")
    if not npm:
        print("[release] 找不到 npm 命令", file=sys.stderr)
        return 1
    who = subprocess.run([npm, "whoami"], cwd=ROOT, capture_output=True, text=True, timeout=60,
                         encoding="utf-8", errors="replace").stdout.strip()
    if not who:
        print("[release] npm 未登录（npm whoami 无输出）", file=sys.stderr)
        return 1
    online = registry_latest()
    if online and _ver_tuple(online) >= _ver_tuple(ver):
        print(f"[release] 线上 latest={online} >= 本地 {ver}，无需重复发布", file=sys.stderr)
        return 1
    print(f"[release] npm 发布 {PKG_NAME}@{ver}（登录用户 {who}；线上 {online or '无'}）...")
    r = subprocess.run([npm, "publish"], cwd=ROOT, timeout=600)
    if r.returncode != 0:
        print("[release] npm publish 失败", file=sys.stderr)
        return 1
    # staged 窗口轮询
    deadline = time.time() + wait_minutes * 60
    while time.time() < deadline:
        latest = registry_latest()
        if latest == ver:
            print(f"[release] 已可见：{PKG_NAME}@{latest}（latest）✔")
            return 0
        print(f"  staged 窗口：latest={latest}，等待可见（目标 {ver}）...")
        time.sleep(20)
    print(f"[release] 超时（{wait_minutes} 分钟）仍不可见，请手动查 registry", file=sys.stderr)
    return 1


def do_status() -> int:
    ver = cur_version()
    online = registry_latest()
    pkg = json.loads((ROOT / "package.json").read_text(encoding="utf-8-sig"))["version"]
    print(f"  本地 SKILL: {ver}  package.json: {pkg}")
    print(f"  线上 latest: {online or '查询失败'}")
    if online:
        print("  可发布:" , "是" if _ver_tuple(ver) > _ver_tuple(online) else "否（线上已 >= 本地）")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="灵枢发版自动化")
    sub = ap.add_subparsers(dest="action", required=True)
    p_bump = sub.add_parser("bump", help="升版本+重生成+验证")
    p_bump.add_argument("version", help="新版本 X.Y")
    p_bump.add_argument("title", nargs="?", default="", help="CHANGELOG 小节标题（可选）")
    p_pub = sub.add_parser("publish", help="校验后 npm publish 并等 staged 可见")
    p_pub.add_argument("--wait", type=int, default=20, help="staged 可见轮询最长分钟数（默认20）")
    # §4：bench --quick --check 接进发布流程（219s，只做可选深检，不默认跑）
    p_pub.add_argument("--deep", action="store_true",
                       help="发布前额外跑 bench --quick --check（约 3-4 分钟的性能基线比对）")
    sub.add_parser("status", help="查看本地/线上版本")
    args = ap.parse_args()
    if args.action == "bump":
        return do_bump(args.version, args.title)
    if args.action == "publish":
        # §4：可选的性能深检（bench --quick --check 约 3-4 分钟），失败即中止发布。
        # 不默认跑：219s 对每次发版太重，只在你想确认"没有性能回退"时加 --deep。
        if getattr(args, "deep", False):
            print("[release] --deep：先跑 bench --quick --check（性能基线比对）…")
            rc, _ = _run(["scripts/bench.py", "--quick", "--check"])
            if rc != 0:
                print("[release] bench --quick --check 未通过，已中止发布", file=sys.stderr)
                return 1
            print("[release] 性能基线 OK")
        return do_publish(getattr(args, "wait", 20))
    return do_status()


def _ensure_utf8_stdout() -> None:
    """把 stdout/stderr 切到 UTF-8，避免 Windows 控制台（cp1252/cp936）编不了中文就崩。

    CI 的 windows-latest stdout 是 cp1252：脚本一 print 中文就 UnicodeEncodeError
    直接退出（实测 sync_engine.py / make_checksums.py 都因此挂过，Ubuntu 同期正常）。
    这不是业务 bug，是"中文输出 + 非 UTF-8 控制台"的必然结果。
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
    sys.exit(main())
