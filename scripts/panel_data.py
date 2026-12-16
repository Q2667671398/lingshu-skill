# -*- coding: utf-8 -*-
"""面板「数据」页后端：备份列表 / 立即备份 / 从备份恢复。

复用 CLI 已有的 cmd_backup / cmd_restore——它们已经做了：完整性校验、
恢复前自动备份、坏包回退、保留份数修剪。面板只负责触发与展示，
不另写一套打包逻辑（两套实现必然分叉）。
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import core


def _backup_dir() -> Path:
    """与 CLI 同源的备份目录选址（跨卷优先）。"""
    env = os.environ.get("BRAIN_MEMORY_BACKUP_DIR", "").strip()
    if env:
        return Path(env).expanduser()
    try:
        import safety
        return safety.pick_backup_dir(core.HOME)
    except Exception:
        return Path(core.HOME) / "backups"


def _manifest_of(path: Path) -> dict | None:
    """读备份包内的 _backup_manifest.json（拿记录数）；读不到返回 None。"""
    try:
        import zipfile
        with zipfile.ZipFile(path) as zf:
            if "_backup_manifest.json" not in zf.namelist():
                return None
            return json.loads(zf.read("_backup_manifest.json").decode("utf-8"))
    except Exception:
        return None


_COUNTABLE = ("hippocampus.jsonl", "cortex.jsonl", "dust.jsonl",
              "archive.jsonl", "knowledge.jsonl", "notes.jsonl")


def _count_in_zip(path: Path) -> int | None:
    """兜底：老备份没有清单，就从包里数各层行数（包很小，代价可接受）。"""
    try:
        import zipfile
        total = 0
        with zipfile.ZipFile(path) as zf:
            for n in zf.namelist():
                if not any(n.endswith(x) for x in _COUNTABLE):
                    continue
                try:
                    data = zf.read(n).decode("utf-8", "replace")
                except Exception as _e:
                    core.log_event("panel_data", f"静默异常: {_e}", level="warn")  # LS3-OBS
                    continue
                total += sum(1 for ln in data.splitlines() if ln.strip())
        return total
    except Exception:
        return None


def _current_records() -> int:
    """当前库的有效记录总数（用于判断某个备份"是否明显不全"）。"""
    total = 0
    for name in ("hippocampus.jsonl", "cortex.jsonl", "dust.jsonl",
                 "archive.jsonl", "knowledge.jsonl", "notes.jsonl"):
        p = core.HOME / name
        if not p.is_file():
            continue
        try:
            total += sum(1 for ln in p.open(encoding="utf-8", errors="replace") if ln.strip())
        except OSError:
            pass
    return total


def list_backups(limit: int = 30) -> dict:
    """列出备份目录里的 zip：大小/时间/sha/记录数/是否可疑。

    "疑似空壳"改成**按记录数**判定（P11 #73）：原来只看 size<1024，
    实测有个 3327 B、只有 2 条记录的测试包逃过检测，还因为最新而被当成
    "最新备份"——恢复它会直接把库打回 2 条。
    """
    d = _backup_dir()
    cur = _current_records()
    threshold = max(10, int(cur * 0.2))      # 不足当前库 20% 就标可疑
    items = []
    try:
        files = sorted(d.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        files = []
    for p in files[:limit]:
        try:
            st = p.stat()
        except OSError:
            continue
        sha_file = p.with_name(p.name + ".sha256")
        # LS-074（v5.69）：隔离损坏备份 manifest 的字段错误！
        # 单条记录的 manifest 读失败 / 字段类型错不再让它 abort 整个列表——
        # 按字段级容错，正常备份照常展示。
        man = None
        man_err = ""
        try:
            man = _manifest_of(p)
        except Exception as _me:  # noqa: BLE001
            man_err = str(_me)[:80]
        records = None
        if isinstance(man, dict):
            try:
                records = int(man.get("total_records") or 0)
            except (TypeError, ValueError):
                records = None
                man_err = "total_records 字段类型异常"
        if records is None:
            records = _count_in_zip(p)      # 老备份没清单：解包数一遍
        age_h = max(0.0, (time.time() - st.st_mtime) / float(core.HOUR))   # LS3-084（v6.26.0）
        # 可疑判定：空壳字节 / 记录数明显少于当前库
        bad_size = st.st_size < 2048
        bad_records = records is not None and records < threshold
        items.append({
            "name": p.name,
            "path": str(p),
            "size": st.st_size,
            "mtime": int(st.st_mtime),
            "mtime_text": time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
            "age_hours": round(age_h, 1),
            "records": records,
            "suspicious": bool(bad_size or bad_records),
            "suspicious_why": ("包体过小" if bad_size
                               else (f"记录数 {records} < 阈值 {threshold}" if bad_records else "")),
            "has_sha": sha_file.is_file(),
            "manifest_ok": bool(isinstance(man, dict) and not man_err),
            "manifest_error": man_err,
        })
    return {"dir": str(d), "dir_exists": d.is_dir(), "items": items,
            "count": len(items), "current_records": cur,
            "suspicious_threshold": threshold}


def make_backup(keep: int = 0) -> dict:
    """立即备份。复用 CLI 的 cmd_backup（assume_yes=True：面板是显式点击）。

    **keep 默认 0 = 不修剪**：手动点一下备份不该静默删掉历史备份——这是
    不可逆操作（cmd_backup 用 unlink，不进回收站）。要清理请显式传 keep。
    """
    if core.READONLY:
        raise PermissionError("记忆库当前只读，无法备份。")
    import cli
    before = {x["name"] for x in list_backups(limit=500)["items"]}
    code = cli.cmd_backup(target=None, keep=int(keep or 0), password=None,
                          assume_yes=True)
    after = list_backups(limit=200)["items"]
    new = [x for x in after if x["name"] not in before]
    return {"ok": code == 0, "code": code,
            "created": new[0] if new else None,
            "total": len(after), "dir": str(_backup_dir())}


def restore_backup(name: str, exact: bool = False) -> dict:
    """从指定备份恢复。只接受备份目录内的 .zip 文件名（防路径穿越）。

    cmd_restore 内部会：校验 zip 完整性 → 恢复前自动给现状打一份备份 →
    坏包回退提示。这里不重复实现，只做入参收敛。
    """
    if core.READONLY:
        raise PermissionError("记忆库当前只读，无法恢复。")
    safe = Path(str(name or "")).name           # 只取文件名，杜绝 ../ 穿越
    if not safe.lower().endswith(".zip"):
        raise ValueError("只支持 .zip 备份文件")
    d = _backup_dir()
    target = d / safe
    if not target.is_file():
        raise FileNotFoundError(f"备份目录里没有这个文件：{safe}")
    import cli
    code = cli.cmd_restore(str(target), yes=True, password=None, exact=bool(exact))
    return {"ok": code == 0, "code": code, "restored": safe, "exact": bool(exact)}


def data_stats() -> dict:
    """数据规模概览（给「数据」页顶部卡片）。"""
    home = core.HOME
    out = {"home": str(home), "layers": {}, "total_bytes": 0}
    for name in ("hippocampus.jsonl", "cortex.jsonl", "dust.jsonl",
                 "archive.jsonl", "knowledge.jsonl", "notes.jsonl"):
        p = home / name
        try:
            size = p.stat().st_size if p.is_file() else 0
            n = 0
            if p.is_file():
                n = sum(1 for ln in p.open(encoding="utf-8", errors="replace") if ln.strip())
        except OSError:
            size, n = 0, 0
        out["layers"][name.replace(".jsonl", "")] = {"count": n, "bytes": size}
        out["total_bytes"] += size
    return out


# ---------------------------------------------------------------- 旧路径管理
def list_legacy_dirs() -> list[dict]:
    """列出历史备份目录：改过「备份位置」后留下的旧目录。

    返回每项的：路径、是否存在、其中 zip 数量与总大小、是否与当前目录重复。
    """
    try:
        cfg = core.load_config() or {}
    except Exception:
        return []
    cur = ""
    try:
        cur = str(_backup_dir())
    except Exception:
        pass
    out = []
    for raw in (cfg.get("backup_dir_legacy") or []):
        p = Path(str(raw)).expanduser()
        item = {"path": str(p), "exists": p.is_dir(),
                "is_current": str(p) == cur, "count": 0, "size": 0}
        try:
            if p.is_dir():
                zips = list(p.glob("*.zip")) + list(p.glob("*.zip.enc"))
                item["count"] = len(zips)
                item["size"] = sum(z.stat().st_size for z in zips if z.is_file())
        except Exception:
            pass
        out.append(item)
    return out


def purge_legacy_dir(path: str) -> dict:
    """把旧备份目录**移入垃圾桶**（只移不删），并记一条说明。

    安全约束：拒绝移走当前正在用的备份目录；路径必须在历史清单里。
    """
    import shutil
    try:
        cfg = core.load_config() or {}
    except Exception:
        cfg = {}
    hist = [str(x) for x in (cfg.get("backup_dir_legacy") or [])]
    p = Path(str(path)).expanduser()
    if str(p) not in hist and str(Path(str(path))) not in hist:
        raise PermissionError("这个目录不在历史清单里，拒绝清理")
    try:
        if p.resolve() == _backup_dir().resolve():
            raise PermissionError("这是当前正在使用的备份目录，不能清理")
    except PermissionError:
        raise
    except Exception:
        pass
    if not p.is_dir():
        # 目录已不存在：只从历史里去掉
        _drop_legacy(str(p))
        return {"moved": 0, "removed_from_history": True}

    stamp = time.strftime("%Y%m%d_%H%M%S")
    trash = Path(core.HOME) / "trash"
    dst = trash / f"{stamp}_旧备份目录_{p.name}"
    moved = 0
    try:
        dst.parent.mkdir(parents=True, exist_ok=True)
        for f in p.iterdir():
            if f.is_file() and (f.name.endswith(".zip") or f.name.endswith(".zip.enc")
                                or f.name.endswith(".sha256")):
                dst.mkdir(parents=True, exist_ok=True)
                shutil.move(str(f), str(dst / f.name))
                moved += 1
        if dst.is_dir():
            (dst / "来源说明.txt").write_text(
                f"原位置：{p}\n清理时间：{stamp}\n原因：面板改过备份位置后清理旧目录\n"
                f"这是「只移不删」，需要可原样搬回。\n", encoding="utf-8")
    finally:
        pass
    _drop_legacy(str(p))
    return {"moved": moved, "trash": str(dst)}


def _drop_legacy(path: str) -> None:
    """把某个路径从历史清单里去掉。"""
    try:
        cfg = core.load_config() or {}
        hist = [str(x) for x in (cfg.get("backup_dir_legacy") or [])
                if str(x) != path]
        core.config_set("backup_dir_legacy", json.dumps(hist, ensure_ascii=False))
    except Exception:
        pass
