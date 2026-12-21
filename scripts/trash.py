# -*- coding: utf-8 -*-
"""程序目录「垃圾桶」：AI 不删除文件，只把待删的移进来，由用户自己清空。

用户定的长期规矩（`lingshu.user.md` 里也记了一条）：
  要删的文件一律放进程序目录的 垃圾桶/，不要直接删除。
所以本模块**只做 move，绝不做 unlink/rmtree**——连"清空垃圾桶"都不提供，
那是用户自己的事。
"""
from __future__ import annotations

import os
import shutil
import time
from pathlib import Path

TRASH_DIRNAME = "垃圾桶"


def trash_root() -> Path:
    """垃圾桶位置：程序目录（本文件所在 scripts/ 的上一级）下的 垃圾桶/。

    BRAIN_TRASH_DIR 可覆盖——**测试必须用它指到临时目录**，否则跑一次回归
    就往用户真实垃圾桶里丢一堆测试文件（已踩过）。
    """
    env = os.environ.get("BRAIN_TRASH_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    # v6.41.50：**默认放到"程序目录"而不是仓库内部**（用户规矩：
    # 「要删的文件一律放进程序目录的垃圾桶」）。
    # 本文件在 <程序>/灵枢-skill/scripts/trash.py：
    #   parents[0]=scripts, [1]=灵枢-skill, [2]=程序  → 垃圾桶在程序下。
    # 放仓库外的好处：不会被 git/打包碰到，也不会跟着仓库迁移丢文件。
    # 若 <程序>/垃圾桶 不可写（比如灵枢装在别处），退回仓库内垃圾桶。
    _prog = Path(__file__).resolve().parent.parent.parent / TRASH_DIRNAME
    try:
        _prog.parent.mkdir(parents=True, exist_ok=True)
        return _prog
    except OSError:
        return Path(__file__).resolve().parent.parent / TRASH_DIRNAME


def _safe_target(p: Path) -> Path:
    """禁止把垃圾桶自己或程序目录整体搬进去（防手滑把仓库搬空）。"""
    root = trash_root().resolve()
    p = p.resolve()
    if p == root or root in p.parents:
        raise ValueError("目标已经在垃圾桶里")
    if p == root.parent:
        raise ValueError("不能把程序目录本身搬进垃圾桶")
    if not p.exists():
        raise FileNotFoundError(f"找不到：{p}")
    return p




def build_html_index() -> Path | None:
    """LS2-097（v5.90）：垃圾桶 HTML 快速浏览索引——每次移入后刷新
    index.html，用户双击即可在浏览器里可视化找回。失败不影响主流程。"""
    try:
        root = trash_root()
        root.mkdir(parents=True, exist_ok=True)
        rows = []
        for item in sorted(root.rglob("*"), key=lambda x: -x.stat().st_mtime):
            if item.is_file() and item.name not in ("index.html", "来源说明.txt") \
                    and not item.name.startswith("."):
                rel = item.relative_to(root)
                sz = item.stat().st_size
                sz_h = f"{sz / 1024:.0f}KB" if sz < 1024 * 1024 else f"{sz / 1024 / 1024:.1f}MB"
                mt = time.strftime("%Y-%m-%d %H:%M", time.localtime(item.stat().st_mtime))
                rows.append(f"<tr><td>{mt}</td><td>{sz_h}</td>"
                            f"<td><code>{rel}</code></td></tr>")
        html = ("<!DOCTYPE html><html><head><meta charset='utf-8'>"
                "<title>灵枢垃圾桶索引</title>"
                "<style>body{font-family:monospace;max-width:900px;margin:2em auto}"
                "table{border-collapse:collapse;width:100%}"
                "td,th{border:1px solid #ccc;padding:4px 8px;text-align:left}"
                "code{background:#f5f5f5;padding:1px 4px}</style></head><body>"
                "<h2>灵枢 · 垃圾桶索引（只移不删，自行判断后清空）</h2>"
                "<table><tr><th>时间</th><th>大小</th><th>路径</th></tr>"
                + "".join(rows[:500]) + "</table></body></html>")
        idx_file = root / "index.html"
        idx_file.write_text(html, encoding="utf-8")
        return idx_file
    except Exception:
        return None
def move_to_trash(paths: list[str], why: str = "") -> dict:
    """把文件/目录移进垃圾桶，返回搬了哪些、搬到哪。

    命名带时间戳避免重名；同时在垃圾桶里写一条 `.来源.txt` 记原路径与原因，
    方便用户判断该不该留、以及想找回时移回哪里。
    """
    root = trash_root()
    root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    moved, failed = [], []
    notes = []
    for raw in paths:
        try:
            src = _safe_target(Path(str(raw)).expanduser())
        except (ValueError, FileNotFoundError) as exc:
            failed.append({"path": str(raw), "error": str(exc)})
            continue
        dst = root / f"{stamp}_{src.name}"
        k = 1
        while dst.exists():
            dst = root / f"{stamp}_{k}_{src.name}"
            k += 1
        try:
            shutil.move(str(src), str(dst))
        except OSError as exc:
            failed.append({"path": str(src), "error": str(exc)})
            continue
        moved.append({"from": str(src), "to": str(dst)})
        notes.append(f"{src}\n  → 垃圾桶/{dst.name}")
    if moved:
        (root / f"{stamp}.来源.txt").write_text(
            "以下是本次移入垃圾桶的文件，原路径：\n\n"
            + "\n".join(notes)
            + (f"\n\n原因：{why}\n" if why else "")
            + "\n想找回：把文件移回上面的原路径即可。\n",
            encoding="utf-8")
    return {"ok": not failed, "moved": moved, "failed": failed,
            "trash_dir": str(root)}


def list_trash() -> dict:
    """看垃圾桶里有什么（给用户自己判断要不要清）。"""
    root = trash_root()
    items = []
    if root.is_dir():
        for p in sorted(root.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            try:
                st = p.stat()
            except OSError:
                continue
            items.append({
                "name": p.name,
                "is_dir": p.is_dir(),
                "size": st.st_size if p.is_file() else 0,
                "mtime": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
            })
    return {"dir": str(root), "exists": root.is_dir(), "items": items,
            "count": len(items)}
