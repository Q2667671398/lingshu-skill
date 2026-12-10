#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""npm postpublish 自动打 tag 并推送（插件市场依赖 GitHub Release 更新版本说明）。

背景（2026-12-05 事故）：插件市场的「版本说明」读的是 GitHub Release，而 Release
只由 .github/workflows/release.yml 在**推送 tag** 时触发创建。v5.34-v5.71 从没
打过 tag，导致 npm 一直发新版、市场却永远停在旧版。

用法：package.json 里配
    "scripts": { "postpublish": "python scripts/autotag.py" }
npm publish 成功后自动执行：本地缺 tag 则补打，并推送 origin（GitHub）与 gitee。
GitHub 网络不稳时按退避重试；全程失败不阻断（tag 已在本地，下次可手推）。
"""
import subprocess
import sys
import time
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def cur_version() -> str:
    t = (ROOT / "SKILL.md").read_text(encoding="utf-8-sig")
    m = re.search(r"^version:\s*([\d.]+)", t, re.M)
    return m.group(1) if m else ""


def run(cmd: list, timeout: int = 60) -> tuple[int, str]:
    try:
        r = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        return r.returncode, ((r.stdout or "") + (r.stderr or ""))
    except Exception as exc:
        return 1, str(exc)


def main() -> int:
    ver = cur_version()
    if not ver:
        print("[autotag] SKILL.md 读不出 version，跳过", file=sys.stderr)
        return 0
    tag = f"v{ver}"
    # ① 本地已有 → 只补推；没有 → 创建 annotated tag
    rc, out = run(["git", "rev-parse", tag])
    if rc != 0:
        # LS2-150（v5.87）：打 tag 前强校验本地 HEAD 与远端 main 的提交一致性——
        # 防止在 main 尚未推送成功时抢先打出陈旧 tag（Release 会指向旧提交）。
        rc_l, head_sha = run(["git", "rev-parse", "HEAD"])
        rc_r, remote_sha = run(["git", "ls-remote", "origin", "refs/heads/main"], timeout=60)
        _remote_head = ""
        for _ln in (remote_sha or "").splitlines():
            if _ln.strip().endswith("refs/heads/main"):
                _remote_head = _ln.split("\t")[0].strip()
                break
        if rc_l == 0 and _remote_head and head_sha.strip() != _remote_head:
            print(f"[autotag] 警告：本地 HEAD {head_sha.strip()[:10]} 与远端 main "
                  f"{_remote_head[:10]} 不一致——先推送 main 再打 tag，避免 Release 指向旧提交",
                  file=sys.stderr)
            # 先补推 main：走退避重试。原来只试一次 —— GitHub 一抖动就放弃，
            # 结果 npm 发了 / Gitee 推了 / GitHub 却没 tag，Release 缺失只能手工补。
            _pushed_main = False
            for _att, _wait in enumerate((0, 15, 30, 45, 60, 90)):
                if _wait:
                    time.sleep(_wait)
                rc_p, out_p = run(["git", "push", "origin", "main"], timeout=120)
                if rc_p == 0:
                    _pushed_main = True
                    print("[autotag] main 已补推成功（第 %d 次）" % (_att + 1))
                    break
                print("[autotag] main 补推第 %d 次失败：%s" % (_att + 1, out_p.strip()[-70:]))
            if not _pushed_main:
                # 补推彻底失败：warn 但**不中止**——tag 建在本地，恢复后一条命令补推。
                # 原来直接 return，连本地 tag 都没有，后续只能凭记忆手工重建。
                print("[autotag] main 补推全部失败，tag 仍建在本地", file=sys.stderr)
        rc, out = run(["git", "tag", "-a", tag,
                       "-m", f"lingshu {tag}: auto-tagged by npm postpublish"])
        if rc != 0:
            print(f"[autotag] 创建 tag {tag} 失败：{out[:200]}", file=sys.stderr)
            return 1
        print(f"[autotag] 已创建本地 tag {tag}")
    else:
        print(f"[autotag] 本地 tag {tag} 已存在，只补推")
    # ② 推送到两个远端（GitHub 网络不稳：指数退避重试，最多 4 次）
    ok = []
    for remote in ("origin", "gitee"):
        pushed = False
        for attempt in range(4):
            rc, out = run(["git", "push", remote, tag], timeout=90)
            if rc == 0:
                pushed = True
                break
            wait = 8 * (attempt + 1)
            print(f"[autotag] push {remote} 第 {attempt + 1} 次失败，{wait}s 后重试："
                  f"{out.strip()[-120:]}", file=sys.stderr)
            time.sleep(wait)
        if pushed:
            ok.append(remote)
        else:
            print(f"[autotag] tag {tag} 推送 {remote} 全部重试失败——"
                  f"tag 留在本地，网络恢复后手推：git push {remote} {tag}",
                  file=sys.stderr)
    if ok:
        print(f"[autotag] tag {tag} 已推送：{', '.join(ok)}"
              f"（GitHub Actions 将自动创建 Release，市场版本说明随之更新）")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())