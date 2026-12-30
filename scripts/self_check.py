# -*- coding: utf-8 -*-
"""灵枢自检（self-check）：定期体检自己，发现问题可选打补丁。

## 用户要的
「给灵枢加一个自检的按钮，能让 AI 定期一个月或者半个月自检，设置里能调自检天数；
  看自检项目，类似看自己的记忆、人格、感情、面板显示有没有问题，有没有被垃圾数据污染；
  如果检测有问题，它可以选择给不给自己的灵枢打补丁；打完补丁下次更新如果出现干扰，
  它可以自己修。」

## 设计
- **体检项**（`run_checks`）：每个项返回 {id, name, level, detail, fixable}
  · 复用 `brain.py doctor --json` 的 22 项（记忆结构/备份/日志/面板/引擎同步…）
  · 再加灵枢特有 4 项：**记忆污染 / 人格一致性 / 情绪数据 / 面板可达**
- **打补丁**（`apply_patches`）：只修"可安全自动修"的（`fixable=True`），
  每项有独立的修法白名单；不改代码、不动用户数据（清理类一律进垃圾桶）
- **周期**（`due_for_check`）：config `self_check_days`（默认 15），
  记录 `self_check_last_at`；到期在 startup 注入里提醒
- **自愈记录**（`self_repair_log`）：每次补丁记一条，更新后若出问题可回溯

## 为什么"打补丁"要用户可选
自检发现问题 ≠ 该自动改。有些问题改了会动到用户数据（清记忆/改人格），
所以：`self_check_fix_mode` = `off`（只报告，默认）/ `safe`（只修安全项）。
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

DEFAULT_CHECK_DAYS = 15
REPAIR_LOG = "self_repair.jsonl"


def _brain(*args: str, timeout: int = 120) -> tuple[int, str]:
    """跑 brain.py 子命令，返回 (rc, stdout)。

    v6.41.82（待办 #1）：**只返回 stdout**。原来 rc≠0 时把 stderr 拼到 stdout 后面，
    而 doctor 只要有 FAIL 就 rc≠0 → 下游 `json.loads` 拿到「JSON + 尾巴」直接抛
    `Extra data`，doctor 的 20+ 项被压成一条「doctor JSON 解析失败」，自检等于在撒谎。
    """
    try:
        r = subprocess.run([sys.executable, str(SCRIPTS / "brain.py"), *args],
                           cwd=str(ROOT), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        return r.returncode, (r.stdout or "")
    except subprocess.TimeoutExpired:
        return 124, "超时"
    except OSError as exc:
        return 1, str(exc)


# ---------------------------------------------------------------- 体检项
def _doctor_checks() -> list[dict]:
    """复用 brain.py doctor --json 的六合一体检。"""
    rc, out = _brain("doctor", "--json")
    txt = out.strip()
    item = txt[txt.find("{"):] if "{" in txt else ""
    if not item:
        return [{"id": "doctor", "name": "六合一体检", "level": "warn",
                 "detail": "doctor 无 JSON 输出（rc=%s）" % rc, "fixable": False}]
    try:
        data = json.loads(item)
    except ValueError as exc:
        # 解析失败时把原文前 200 字写进 detail，别再吞成一句话（下次能直接看出坏在哪）
        snip = txt[:200].replace("\n", " ")
        return [{"id": "doctor", "name": "六合一体检", "level": "warn",
                 "detail": "doctor JSON 解析失败（%s）：%s" % (exc, snip), "fixable": False}]
    rows = data.get("checks") or data.get("items") or []
    res = []
    for x in rows:
        if isinstance(x, (list, tuple)) and len(x) >= 3:
            name, st, detail = x[0], str(x[1]).upper(), x[2]
        else:
            name = x.get("name") or x.get("id") or "?"
            st = str(x.get("status") or x.get("level") or "").upper()
            detail = x.get("detail") or x.get("msg") or ""
        lvl = {"PASS": "ok", "WARN": "warn", "FAIL": "error"}.get(st, "warn")
        res.append({"id": "doctor:" + str(name), "name": str(name),
                    "level": lvl, "detail": str(detail)[:300], "fixable": False})
    return res


def _memory_pollution() -> list[dict]:
    """记忆污染：退化正文 / 浏览器日志当记忆 / 层比例失衡。"""
    import memory  # noqa
    out = []
    try:
        r = memory.scan_degenerate()
        # 只算活跃层：补丁把退化的移进 dust 后，不该再被算作"污染"（否则永远修不完）
        _ids_dust = {m.get("id") for m in memory.load_all()
                     if str(m.get("layer") or "") == "dust"}
        hits = [h for h in (r.get("hits") or []) if h.get("id") not in _ids_dust]
        if hits:
            out.append({"id": "mem:degenerate", "name": "记忆退化（正文重复）",
                        "level": "warn",
                        "detail": "%d 条正文高度重复（扫描 %s 条）；例：%s" % (
                            len(hits), r.get("scanned"),
                            str(hits[0].get("preview") or "")[:60]),
                        "fixable": True})
    except Exception as exc:
        out.append({"id": "mem:degenerate", "name": "记忆退化", "level": "warn",
                    "detail": "检查失败：%s" % exc, "fixable": False})
    # 浏览器/控制台日志被当记忆（本项目真实踩过：dsh-app:// 404 日志成记忆）
    try:
        import re as _re
        bad = 0
        sample = ""
        for m in memory.load_all():
            if str(m.get("layer") or "") == "dust":
                continue          # 已淡忘的不再算"污染"（补丁就是移进 dust）
            t = str(m.get("text") or "")
            if _re.search(r"Failed to load resource|dsh-app://|status of 40[034]",
                          t):
                bad += 1
                if not sample:
                    sample = t[:60]
        if bad:
            out.append({"id": "mem:browser-noise", "name": "浏览器日志当记忆",
                        "level": "warn",
                        "detail": "%d 条记忆内容是浏览器控制台报错；例：%s" % (bad, sample),
                        "fixable": True})
    except Exception:
        pass
    # 层比例：归档/淡忘是否压过活跃
    try:
        st = memory.stats()
        act = (st.get("hippo") or 0) + (st.get("cortex") or 0)
        dust = st.get("dust") or 0
        arch = st.get("archive") or 0
        if act and arch > act:
            out.append({"id": "mem:archive-bloat", "name": "归档层过大",
                        "level": "warn",
                        "detail": "归档 %d > 活跃 %d（归档不参与召回，建议 archive-prune）" % (arch, act),
                        "fixable": True})
        if act and dust > act * 0.5:
            out.append({"id": "mem:dust-bloat", "name": "淡忘层偏多",
                        "level": "warn",
                        "detail": "淡忘 %d / 活跃 %d（超过一半）" % (dust, act),
                        "fixable": False})
        # 2026-12-29：改用 **retention_mature**（成熟人群：访问过且≥1天）当主指标。
        # 旧 `avg_retention` 是算术平均，含 834 条从未访问的封存原文（R 只按 created 衰减），
        # 必然系统性偏低（实测 0.20 vs 成熟人群 0.7+）——memory.stats 注释里早写明这个坑。
        _main = st.get("retention_mature")
        if _main is None:
            _main = st.get("retention_seen")
        if _main is not None and _main < 0.25:
            out.append({"id": "mem:retention-low", "name": "平均保留率偏低",
                        "level": "warn",
                        "detail": "成熟人群保留率 %.2f（<0.25 说明衰减过快；样本 %s 条）"
                                  % (_main, (st.get("retention_samples") or {}).get("mature", "?")),
                        "fixable": False})
    except Exception:
        pass
    return out


def _pressure_checks() -> list[dict]:
    """残留水位样本：.context-pressure-*.json 每会话写一个、只增不删（实测 107 个）。
    堆积本身无害，但会在"本会话样本缺失"时兜底读到别人的 → 串台风险。
    """
    out = []
    try:
        import core  # noqa
        home = Path(core.HOME)
        files = sorted(home.glob(".context-pressure-*.json"))
        import time as _t
        now = _t.time()
        stale = [p for p in files if (now - p.stat().st_mtime) > 2 * 3600]
        if len(stale) >= 10:
            out.append({
                "id": "core:stale-pressure",
                "name": "残留水位样本堆积",
                "level": "warn",
                "detail": "%d 个超过 2 小时的旧样本（共 %d 个）——本会话样本缺失时会兜底读到别人的水位"
                          % (len(stale), len(files)),
                "fixable": False,
            })
    except Exception:
        pass
    return out


def _storage_checks() -> list[dict]:
    """存储膨胀：`.safety/.pruned` 与备份 `.pruned` 只增不减（用户规矩「只移不删」）。

    实测：.safety/.pruned 约 282MB/1128 文件 + 备份 .pruned 约 141MB/48 文件 ≈ 423MB。
    这两处是 safety_net / 备份裁剪的归档区，设计上不会自动清 → 会一直涨。
    可修：调 housekeeping（移到程序垃圾桶，不删除）。
    """
    out = []
    try:
        import core  # noqa
        home = Path(core.HOME)
        targets = [home / ".safety" / ".pruned"]
        try:
            import cli as _cli  # noqa
            targets.append(Path(_cli._default_backup_dir()) / ".pruned")
        except Exception:
            pass
        total_mb = 0.0
        total_n = 0
        details = []
        for t in targets:
            if not t.exists():
                continue
            n = 0
            sz = 0
            for f in t.rglob("*"):
                try:
                    if f.is_file():
                        n += 1
                        sz += f.stat().st_size
                except OSError:
                    pass
            mb = sz / 1024 / 1024
            total_mb += mb
            total_n += n
            if mb >= 1:
                details.append("%s %.0fMB/%d" % (t.parent.name, mb, n))
        if total_mb >= 200:
            out.append({
                "id": "core:pruned-bloat",
                "name": "裁剪归档区膨胀",
                "level": "warn",
                "detail": "共 %.0fMB / %d 文件（%s）——safety/备份裁剪归档区，只增不减。"
                          "可修：移到程序垃圾桶（不删除）" % (total_mb, total_n, "；".join(details)),
                "fixable": True,
            })
    except Exception:
        pass
    return out


def _persona_checks() -> list[dict]:
    """人格一致性：结构/取值域/污染（字典混进喜好、长句进自认识）。"""
    import persona  # noqa
    out = []
    try:
        p = persona.load_persona()
    except Exception as exc:
        return [{"id": "persona:load", "name": "人格档案", "level": "error",
                 "detail": "读取失败：%s" % exc, "fixable": False}]
    # traits 取值域
    try:
        bad = []
        for k, v in (p.get("traits") or {}).items():
            val = persona.trait_value(v) if hasattr(persona, "trait_value") else None
            if val is None or not (0 <= float(val) <= 100):
                bad.append("%s=%r" % (k, val))
        if bad:
            out.append({"id": "persona:traits-range", "name": "性格数值越界",
                        "level": "error", "detail": "、".join(bad[:6]), "fixable": True})
    except Exception:
        pass
    # 喜好里的脏数据：字典没 text / 超长 / 含句子碎片
    try:
        dirty = []
        for bucket in ("likes", "dislikes"):
            for x in (p.get(bucket) or []):
                t = x.get("text") if isinstance(x, dict) else x
                t = str(t or "").strip()
                if not t or len(t) > 20:
                    dirty.append("%s:%r" % (bucket, t[:30]))
        if dirty:
            out.append({"id": "persona:pref-dirty", "name": "喜恶列表有脏数据",
                        "level": "warn", "detail": "；".join(dirty[:5]), "fixable": True})
    except Exception:
        pass
    # 自认识四桶污染
    try:
        sm = p.get("self_model") or {}
        dirty = []
        for b in ("strengths", "limitations", "uncertainties"):
            for x in (sm.get(b) or []):
                t = x.get("text") if isinstance(x, dict) else x
                t = str(t or "")
                if len(t) < 6 or len(t) > 200 or "的一组事情" in t:
                    dirty.append("%s:%r" % (b, t[:28]))
        if dirty:
            out.append({"id": "persona:selfmodel-pollution", "name": "自认识有污染",
                        "level": "warn", "detail": "；".join(dirty[:5]), "fixable": True})
    except Exception:
        pass
    # 基线存在性（稳态回归的锚）
    try:
        tb = p.get("traits_baseline") or {}
        if (p.get("traits") or {}) and not tb:
            out.append({"id": "persona:no-baseline", "name": "缺少回归基线",
                        "level": "warn",
                        "detail": "traits 有值但 traits_baseline 为空 → 稳态回归无锚",
                        "fixable": True})
    except Exception:
        pass
    return out


def _emotion_checks() -> list[dict]:
    """情绪数据：坏行 / 同日重复 / 长期单一。"""
    import core  # noqa
    import emotion  # noqa
    out = []
    p = Path(core.HOME) / "emotions.jsonl"
    if not p.exists():
        return [{"id": "emo:file", "name": "情绪记录", "level": "warn",
                 "detail": "emotions.jsonl 不存在（情绪系统没被喂过）", "fixable": False}]
    try:
        rows, bad = [], 0
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            if not ln.strip():
                continue
            try:
                rows.append(json.loads(ln))
            except ValueError:
                bad += 1
        if bad:
            out.append({"id": "emo:badlines", "name": "情绪文件有坏行",
                        "level": "error", "detail": "%d 行无法解析" % bad, "fixable": True})
        if rows:
            from collections import Counter as _C
            # 2026-12-31：排除 snapshot（每日自动盘点/每日快照写的「满足/平静」基线）——
            # 与 emotion_coverage._events 的口径一致。snapshot 是每天固定一条的自动盘点，
            # 不算真实事件；之前这里没排除，实测最近 40 条里 24 条是 snapshot 的「满足」，
            # 于是误报「情绪长期单一」（真实对话事件其实只有 13 条，7/13 满足 < 30 阈值）。
            _ev_rows = [r for r in rows if not r.get("snapshot")]
            c = _C(str(r.get("emotion")) for r in _ev_rows[-40:])
            if c and c.most_common(1)[0][1] >= 30:
                out.append({"id": "emo:monotone", "name": "情绪长期单一",
                            "level": "warn",
                            "detail": "最近 40 条真实情绪里 %s 占 %d 条（排除 %d 条 snapshot 盘点；"
                                      "情绪系统可能未被真实事件驱动）"
                                      % (c.most_common(1)[0][0], c.most_common(1)[0][1],
                                         len(rows) - len(_ev_rows)),
                            "fixable": False})
    except Exception as exc:
        out.append({"id": "emo:read", "name": "情绪数据", "level": "warn",
                    "detail": "检查失败：%s" % exc, "fixable": False})
    return out


def _panel_checks() -> list[dict]:
    """面板可达性：端口/进程/首页 200。"""
    import core  # noqa
    out = []
    try:
        cfg = core.load_config() or {}
        port = int(cfg.get("panel_port") or 8765)
    except Exception:
        port = 8765
    try:
        import urllib.request
        with urllib.request.urlopen("http://127.0.0.1:%d/" % port, timeout=4) as r:
            code = getattr(r, "status", 200)
        if code != 200:
            out.append({"id": "panel:http", "name": "面板首页",
                        "level": "warn", "detail": "HTTP %s (: %d)" % (code, port),
                        "fixable": False})
    except Exception as exc:
        out.append({"id": "panel:http", "name": "面板不可达",
                    "level": "warn",
                    "detail": "127.0.0.1:%d 连不上（%s）——面板没起或端口不对" % (port, exc),
                    "fixable": False})
    return out


def run_checks(full: bool = True) -> dict:
    """跑全部体检项。返回 {ok, checks, summary, at}。"""
    checks: list[dict] = []
    for fn in (_doctor_checks, _memory_pollution, _persona_checks,
               _emotion_checks, _panel_checks, _pressure_checks,
               _storage_checks):
        try:
            checks.extend(fn())
        except Exception as exc:
            checks.append({"id": fn.__name__, "name": fn.__name__,
                           "level": "warn", "detail": "检查器崩溃：%s" % exc,
                           "fixable": False})
    n_err = sum(1 for c in checks if c.get("level") == "error")
    n_warn = sum(1 for c in checks if c.get("level") == "warn")
    n_ok = sum(1 for c in checks if c.get("level") == "ok")
    return {"ok": n_err == 0, "at": int(time.time()), "checks": checks,
            "summary": {"ok": n_ok, "warn": n_warn, "error": n_err,
                        "total": len(checks),
                        "fixable": sum(1 for c in checks if c.get("fixable"))}}




# ---------------------------------------------------------------- 打补丁（可选）
def _trash_root():
    """垃圾桶目录（跟随「程序」目录，可用环境变量覆盖）。"""
    env = (os.environ.get("LINGSHU_TRASH_DIR") or "").strip()
    if env:
        return Path(env)
    return ROOT.parent / "垃圾桶"


def _move_to_trash(rows: list[dict], tag: str) -> str:
    """把若干记忆写入垃圾桶文件（不删除），返回文件路径。"""
    root = _trash_root()
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    stamp = time.strftime("%Y%m%d-%H%M%S")
    p = root / ("%s__selfcheck_%s.jsonl" % (stamp, tag))
    with p.open("w", encoding="utf-8") as f:
        for m in rows:
            f.write(json.dumps(m, ensure_ascii=False) + "\n")
    return str(p)


def _record_repair(items: list[dict]) -> None:
    """记一条自愈流水（self_repair.jsonl），用于更新后回溯。"""
    try:
        import core  # noqa
        p = Path(core.HOME) / REPAIR_LOG
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": int(time.time()),
                                "patches": items}, ensure_ascii=False) + "\n")
    except Exception:
        pass


# 补丁白名单：只允许这些 id 被自动修
_FIXABLE_IDS = {
    "mem:degenerate", "mem:browser-noise", "mem:archive-bloat",
    "persona:selfmodel-pollution", "persona:pref-dirty",
    "persona:traits-range", "persona:no-baseline", "emo:badlines",
    "core:pruned-bloat",
}


def apply_patches(checks: list[dict] | None = None,
                  only: list[str] | None = None,
                  dry_run: bool = False) -> dict:
    """对体检发现的、可安全自动修的问题打补丁。

    安全边界（重要）：
      · 只处理 `_FIXABLE_IDS` 白名单里的项
      · 清理记忆一律**移入垃圾桶**（不删除）
      · 不改用户人格数值/感情记录，只清脏数据
      · 每条补丁都写 self_repair.jsonl，可回溯
    """
    import memory  # noqa
    import persona  # noqa
    checks = checks if checks is not None else (run_checks().get("checks") or [])
    targets = [c for c in checks
               if c.get("fixable") and str(c.get("id")) in _FIXABLE_IDS
               and (not only or str(c.get("id")) in only)]
    done, skipped = [], []
    for c in targets:
        cid = str(c.get("id"))
        try:
            if cid in ("mem:degenerate", "mem:browser-noise"):
                import re as _re
                if cid == "mem:degenerate":
                    r = memory.scan_degenerate()
                    ids = {h.get("id") for h in (r.get("hits") or [])}
                else:
                    ids = {m.get("id") for m in memory.load_all()
                           if _re.search(r"Failed to load resource|dsh-app://|status of 40[034]",
                                         str(m.get("text") or ""))}
                if not ids:
                    skipped.append({"id": cid, "why": "复查时已无可清理项"})
                    continue
                rows = [m for m in memory.load_all() if m.get("id") in ids]
                if dry_run:
                    done.append({"id": cid, "would_move": len(rows)})
                    continue
                path = _move_to_trash(rows, cid.replace(":", "-"))
                if hasattr(memory, "forget"):
                    for m in rows:
                        try:
                            memory.forget(str(m.get("id")))
                        except Exception:
                            pass
                done.append({"id": cid, "moved": len(rows), "trash": path})
            elif cid == "core:pruned-bloat":
                # 调项目自带的 housekeeping（只移不删，移到程序垃圾桶）
                import subprocess as _sp
                _cmd = [sys.executable, str(SCRIPTS / "brain.py"), "housekeeping",
                        "--older-than", "14d", "--json"]
                if not dry_run:
                    _cmd.append("--yes")
                _r = _sp.run(_cmd, cwd=str(ROOT), capture_output=True, text=True,
                             encoding="utf-8", errors="replace", timeout=300)
                done.append({"id": cid, "dry_run": dry_run,
                             "rc": _r.returncode,
                             "out": (str(_r.stdout or "") + str(_r.stderr or ""))[-300:]})
            elif cid == "mem:archive-bloat":
                if dry_run:
                    r = memory.archive_prune(dry_run=True)
                    done.append({"id": cid, "would_prune": r.get("pruned")})
                else:
                    r = memory.archive_prune()
                    done.append({"id": cid, "pruned": r.get("pruned"),
                                 "trash": r.get("trash")})
            elif cid in ("persona:selfmodel-pollution", "persona:pref-dirty",
                         "persona:traits-range", "persona:no-baseline"):
                p = persona.load_persona()
                changed = False
                if cid == "persona:selfmodel-pollution":
                    sm = p.get("self_model") or {}
                    for b in ("strengths", "limitations", "uncertainties"):
                        keep = []
                        for x in (sm.get(b) or []):
                            t = x.get("text") if isinstance(x, dict) else x
                            t = str(t or "")
                            # v6.41.52：改用 persona 统一质量门（80 字 + 版本号/日期/复盘判据），
                            # 这里硬写 len<=200 会漏掉长复盘（上次清了又长回来）
                            try:
                                ok = persona._sm_quality_ok(t)
                            except Exception:
                                ok = (6 <= len(t) <= 200) and ("的一组事情" not in t)
                            if ok:
                                keep.append(x)
                        if len(keep) != len(sm.get(b) or []):
                            sm[b] = keep
                            changed = True
                    p["self_model"] = sm
                elif cid == "persona:pref-dirty":
                    for bucket in ("likes", "dislikes"):
                        keep = []
                        for x in (p.get(bucket) or []):
                            t = x.get("text") if isinstance(x, dict) else x
                            t = str(t or "").strip()
                            if t and len(t) <= 20:
                                keep.append(x)
                        if len(keep) != len(p.get(bucket) or []):
                            p[bucket] = keep
                            changed = True
                if changed and not dry_run:
                    persona.save_persona(p)
                done.append({"id": cid, "changed": changed, "dry_run": dry_run})
            else:
                skipped.append({"id": cid, "why": "无对应补丁实现"})
        except Exception as exc:
            skipped.append({"id": cid, "why": "补丁失败：%s" % exc})
    if done and not dry_run:
        _record_repair(done)
    return {"ok": True, "applied": done, "skipped": skipped,
            "dry_run": bool(dry_run)}


# ---------------------------------------------------------------- 周期判定
def check_days() -> int:
    import core  # noqa
    try:
        v = core.load_config() or {}
        n = int(v.get("self_check_days") or DEFAULT_CHECK_DAYS)
        return max(1, min(365, n))
    except Exception:
        return DEFAULT_CHECK_DAYS


def last_check_at() -> int:
    import core  # noqa
    try:
        return int((core.load_config() or {}).get("self_check_last_at") or 0)
    except Exception:
        return 0


def mark_checked(at: int | None = None) -> None:
    import core  # noqa
    try:
        cfg = core.load_config() or {}
        cfg["self_check_last_at"] = int(at or time.time())
        core.atomic_json(Path(core.HOME) / "config.json", cfg)
        try:
            core.invalidate_config_cache()
        except Exception:
            pass
    except Exception:
        pass


def due_for_check(now: int | None = None) -> dict:
    """距上次自检多久了、是否到期。"""
    now = int(now or time.time())
    last = last_check_at()
    days = check_days()
    if not last:
        return {"due": True, "days": days, "last": 0, "elapsed_days": None,
                "reason": "从未自检"}
    elapsed = (now - last) / 86400.0
    return {"due": elapsed >= days, "days": days, "last": last,
            "elapsed_days": round(elapsed, 1),
            "reason": "距上次 %.1f 天（阈值 %d 天）" % (elapsed, days)}

if __name__ == "__main__":
    r = run_checks()
    # v6.41.82（待办 #1）：原来硬截断到 4000 字符，doctor 20+ 项一多就把 JSON 尾部砍掉，
    # 任何解析方都会报 "Expecting value/Extra data"。默认仍给人读的缩进输出但不截断；
    # 需要机器消费时加 `--json` 输出一整行紧凑 JSON。
    if "--json" in sys.argv[1:]:
        print(json.dumps(r, ensure_ascii=False))
    else:
        print(json.dumps(r, ensure_ascii=False, indent=2))
