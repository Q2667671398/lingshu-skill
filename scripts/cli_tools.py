# -*- coding: utf-8 -*-
"""灵枢 CLI · 运维工具子命令实现（v6.32.10 从 cli.py 拆出，LS3-190 第 3b 步）。

搬移来源：cli.py 的 _cmd_doctor、_cmd_channel、_cmd_check_context。
函数体**一字未改**——只搬位置；cli.py 末尾 `from cli_tools import *` 回灌，
`_main` 的分发调用面完全不变。

依赖约定：
  · 主体依赖走 `from core import *`（与 cli.py 相同，含 HOME/READONLY/
    now_ts/load_all/recall 等大多数名字）；
  · 少数来自业务模块的（persona/emotion/mind 的 API）通过 `_b("name")` 延迟取，
    经 brain 的合并命名空间解析——**禁止 import 期 import brain**（会成环）；
  · cli.py 自己的模块级辅助（_print_mem/_du/_file_sig 等）经 `_cli("name")` 延迟取。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

from core import *  # noqa: F401,F403


class _SkipCheck(Exception):
    """在 doctor 检查里「主动跳过」用：已 append 过 PASS 说明，不该被 except Exception 吞成 WARN。"""


def _dep_b(name):
    """从 brain 的合并命名空间取业务函数（persona/emotion/mind 等）。"""
    import brain
    return getattr(brain, name)


def _dep_cli(name):
    """从 cli 取本文件需要的模块级辅助（延迟解析，避免 import 环）。"""
    import cli
    return getattr(cli, name)


def _cmd_doctor(args) -> int:
    # 依赖转发（v6.32.10 拆分）：调用期解析，函数体未改动。
    HOME = _dep_b("HOME")
    LOG_FILE = _dep_b("LOG_FILE")
    Path = _dep_b("Path")
    _default_backup_dir = _dep_cli("_default_backup_dir")
    _du = _dep_cli("_du")
    _file_sig = _dep_cli("_file_sig")
    _home_writable = _dep_b("_home_writable")
    _newest_startup_ts = _dep_cli("_newest_startup_ts")
    _ping_panel = _dep_cli("_ping_panel")
    _plugin_verify_files = _dep_cli("_plugin_verify_files")
    audit = _dep_b("audit")
    core = _dep_b("core")
    diagnose = _dep_b("diagnose")
    json = _dep_b("json")
    lock_writers = _dep_b("lock_writers")
    log_event = _dep_b("log_event")
    os = _dep_b("os")
    re = _dep_b("re")
    sys = _dep_b("sys")
    time = _dep_b("time")

    """六合一体检（从 _main 抽出，LS3 巨石拆分 v6.19.1）。

    行为与原 if args.cmd == "doctor" 分支完全一致：
    返回 0=PASS / 1=仅 WARN / 2=有 FAIL。
    """
    # 六合一体检：已有实现直接复用，不重写逻辑；单项失败不影响其他项
    checks = []

    def _doctor_app_pin() -> tuple:
        """APP profile 里 lingshu 依赖声明 vs 实际安装 vs 当前源码（台账 #77）。"""
        import json as _json
        import os as _os
        import re as _re

        home = Path(_os.path.expanduser("~"))
        prof = None
        # 用 listdir 拿真实名字：这些目录名可能含"长得像 ASCII"的 Unicode 字符，
        # 直接拼字面路径会找不到（实测踩过 D:\APP / .app 这类坑）。
        try:
            for name in _os.listdir(home):
                cand = home / name / "profiles" / "desktop"
                try:
                    if (cand / "package.json").is_file():
                        prof = cand
                        break
                except OSError:
                    continue
        except OSError:
            prof = None
        if prof is None:
            return ("app-pin", "PASS", "没发现 APP profile（跳过）")

        try:
            data = _json.loads((prof / "package.json").read_text(encoding="utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            return ("app-pin", "WARN", f"读不了 APP package.json：{exc}")
        spec = str(((data.get("dependencies") or {}).get("lingshu-skill")) or "")

        installed = ""
        try:
            inst = prof / "node_modules" / "lingshu-skill" / "package.json"
            if inst.is_file():
                installed = str(_json.loads(
                    inst.read_text(encoding="utf-8-sig")).get("version") or "")
        except Exception:
            installed = ""

        src = ""
        try:
            root = Path(__file__).resolve().parent.parent
            m = _re.search(r"^version:\s*([\d.]+)",
                           (root / "SKILL.md").read_text(encoding="utf-8-sig"), _re.M)
            src = m.group(1) if m else ""
        except Exception:
            src = ""

        pinned = bool(_re.search(r"^github:.*#[0-9a-f]{7,}", spec))
        behind = bool(installed and src and installed != src)
        # 声明里的 X.Y（`^5.18` / `^5.18.0` / `~5.18` / `5.18.x` 都认）。
        # semver 范围在语义上"兼容"新版，但**商店/依赖视图读的是这个字符串**，
        # 声明停在 5.18 就一直显示 5.18.0（实测漂了 6 个版本没人发现）。
        m_decl = _re.search(r"(\d+)\.(\d+)", spec or "")
        decl_xy = f"{m_decl.group(1)}.{m_decl.group(2)}" if m_decl else ""
        src_xy = ""
        m_src = _re.match(r"(\d+)\.(\d+)", src or "")
        if m_src:
            src_xy = f"{m_src.group(1)}.{m_src.group(2)}"
        if decl_xy and src_xy and decl_xy != src_xy:
            return ("app-pin", "WARN",
                    f"APP 依赖声明是 \"{spec}\"（显示 v{decl_xy}），源码已 v{src_xy}——"
                    f"商店/依赖视图会一直显示旧版本。"
                    f"修：把 profile 的 package.json 改成 \"^{src}.0\"，"
                    f"再在该目录跑 pnpm install --no-frozen-lockfile")
        if pinned and behind:
            sha = spec.rsplit("#", 1)[-1][:8]
            return ("app-pin", "WARN",
                    f"APP 声明钉在旧 commit {sha}，实际装 v{installed}、源码 v{src}；"
                    f"商店会显示旧版、点重装还会降级。"
                    f"修：把 profile 的 package.json 改成 \"^{src}.0\" 后，"
                    f"在 profile 目录跑 pnpm install --no-frozen-lockfile（需你本人执行）")
        if pinned:
            sha = spec.rsplit("#", 1)[-1][:8]
            return ("app-pin", "PASS",
                    f"声明为 git pin（{sha}），实际 v{installed} = 源码 v{src}")
        return ("app-pin", "PASS", f"声明 {spec[:44] or '（无）'}，实际 v{installed}")

    def _doctor_runtime_liveness() -> tuple:
        """v3.56：插件"装着但不动"自检（v3.53：自动通道全停 6 小时，doctor 还全绿）。

        只读运行时证据，缺证据一律 PASS——防的是"装了 cron 插件却不干活"，
        不是要求每个人都装插件。路径可用 BRAIN_CRON_STATE / APP_DSH 覆盖，便于测试。
        """
        import datetime as _dt
        base = Path(os.environ.get("APP_DSH") or (Path.home() / ".dsh"))
        state_p = Path(os.environ.get("BRAIN_CRON_STATE")
                       or (base / "lingshu-cron-state.json"))
        diag_p = base / "lingshu-diag.json"
        if not state_p.is_file():
            return ("runtime-liveness", "PASS", "无 cron 状态文件（未装天级插件或从未触发）")
        try:
            st = json.loads(state_p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as e:
            return ("runtime-liveness", "WARN", f"状态文件读不了（{e}）：{state_p}")
        days = st.get("days") if isinstance(st, dict) else None
        if not isinstance(days, dict) or not days:
            return ("runtime-liveness", "WARN", f"状态文件里没有 days：{state_p}")

        # 按**小时**驱动的任务（如 backup）有独立的 hours 标记，不能拿 days 判落后：
        # days 里那条是改造前的旧残留，会让自检每天报一次假警（实测 backup 停在
        # 11-23，而 hours 标记一直是最新的）。
        hours_markers = st.get("hours") if isinstance(st, dict) else None
        hour_driven = set(hours_markers) if isinstance(hours_markers, dict) else set()

        today = _dt.date.today()
        lag: dict[str, int] = {}
        for task, last in days.items():
            if str(task) in hour_driven:
                continue      # 小时驱动：交给 hours 判定，跳过 days
            try:
                lag[str(task)] = max(0, (today - _dt.date.fromisoformat(str(last)[:10])).days)
            except ValueError:
                continue      # 脏日期不参与判定，不影响其他任务
        worst = max(lag.values(), default=0)
        worst_task = max(lag, key=lag.get) if lag else "?"

        # 注意：cron 插件在"今天补跑过一次仍失败"时也会把 days 标成今天
        # （plugin.js 的 fire()），所以还要看 retries，否则失败会被当成成功。
        retry_bad = []
        retries = st.get("retries") if isinstance(st, dict) else None
        if isinstance(retries, dict):
            for task, r in retries.items():
                try:
                    if str(r.get("date")) == today.isoformat() and int(r.get("count") or 0) >= 1:
                        retry_bad.append(str(task))
                except (AttributeError, TypeError, ValueError):
                    continue

        # 海马体停更：库非空且超过 24 小时没有新增
        hip_hours = None
        try:
            hip = Path(HOME) / "hippocampus.jsonl"
            if hip.is_file() and hip.stat().st_size > 0:
                hip_hours = (time.time() - hip.stat().st_mtime) / 3600.0
        except OSError:
            hip_hours = None
        try:
            seen = _dt.datetime.fromtimestamp(state_p.stat().st_mtime).strftime("%m-%d %H:%M")
        except OSError:
            seen = "?"

        parts = [f"天级任务最落后 {worst} 天（{worst_task}；状态 {seen} 更新）"]
        parts.append(f"记忆 {hip_hours:.0f} 小时无新增" if hip_hours is not None
                     else "记忆库暂无海马体数据")
        bad = worst > 2 or bool(retry_bad) or (hip_hours is not None and hip_hours > 24)
        if retry_bad:
            parts.append(f"今日补跑仍失败：{'、'.join(retry_bad[:4])}")
        if diag_p.is_file():
            try:
                diag_recent = (time.time() - diag_p.stat().st_mtime) < 7 * 86400
            except OSError:
                diag_recent = False
            if diag_recent:
                bad = True
                parts.append(f"diag 有新报错：{diag_p}")
        if bad:
            parts.append("排查：看 `logs` 与 `status`，必要时重跑 update_dsh_copy.ps1 后重启插件")
            return ("runtime-liveness", "WARN", "；".join(parts))
        return ("runtime-liveness", "PASS", "；".join(parts))

    def _doctor_swallowed() -> tuple:
        """近 7 天被吞掉的异常（写盘/摄取/回滚等关键路径）。"""
        try:
            import core as _c
            r = _c.swallow_report(7)
        except Exception as exc:  # noqa: BLE001
            return ("swallowed", "PASS", f"计数器不可用（跳过）：{exc}")
        total = int(r.get("total") or 0)
        by = r.get("by_kind") or {}
        if not total:
            return ("swallowed", "PASS", "近 7 天没有关键路径吞异常")
        top = "、".join(f"{k}×{v}" for k, v in
                        sorted(by.items(), key=lambda kv: -kv[1])[:3])
        # 阈值：单类 >10 或总量 >30 才算"有东西长期在静默失败"
        worst = max(by.values()) if by else 0
        level = "WARN" if (worst > 10 or total > 30) else "PASS"
        return ("swallowed", level, f"近 7 天吞了 {total} 次（{top}）")

    def _doctor_skill_evolve() -> tuple:
        """P2-2：技能贴士文件是否存在（有经验被回灌过）。只读，无贴士不算错误。"""
        try:
            import growth as _g_se
            dirs = []
            try:
                for d in _g_se.SKILLS_DIR.iterdir():
                    if (d / _g_se.TIPS_FILENAME).is_file():
                        dirs.append(d.name)
            except OSError:
                return ("skill-evolve", "PASS", "技能库不可读（跳过）")
            if dirs:
                return ("skill-evolve", "PASS",
                        f"{len(dirs)} 个技能已有贴士：{('、'.join(dirs[:3]))}")
            return ("skill-evolve", "PASS",
                    "暂无贴士（记忆里还没有 ≥2 条同一 `skill:` 标签的经历）")
        except Exception as exc:  # noqa: BLE001
            return ("skill-evolve", "WARN", f"检查失败：{exc}")

    def _doctor_desktop_shortcut() -> tuple:
        """桌面「灵枢面板」快捷方式还在不在。

        用户可能不小心删了/改名了/换了桌面目录。丢了不是错误，但**必须能被发现**——
        否则用户只会觉得"面板打不开了"，而 AI 也不知道从哪修。
        """
        try:
            import desktop_shortcut as _ds
        except Exception as exc:  # noqa: BLE001
            return ("desktop-shortcut", "WARN", f"检查失败：{exc}")
        try:
            exists = _ds.shortcut_exists()
        except Exception as exc:  # noqa: BLE001
            return ("desktop-shortcut", "WARN", f"检查失败：{exc}")
        if exists:
            return ("desktop-shortcut", "PASS", "桌面「灵枢面板」快捷方式在位")
        try:
            enabled = bool(core.load_config().get("desktop_shortcut", True))
        except Exception:
            enabled = True
        if not enabled:
            return ("desktop-shortcut", "PASS",
                    "快捷方式不在，但配置已关闭自动创建（desktop_shortcut=false）")
        return ("desktop-shortcut", "WARN",
                "桌面「灵枢面板」快捷方式不见了（被删/改名/换了桌面目录）。"
                "恢复：python scripts/brain.py shortcut --ensure")

    def _doctor_failures() -> tuple:
        """v3.56：被吞异常的可数账（failures.jsonl → 按类聚合，近七天）。

        fail-open 是设计，但从来看不见"吞了多少、吞了什么"就没法判断哪条路径坏了。
        关键路径（恢复/备份/元数据/锁/写盘）出现即 WARN；其余只在总量异常时提示。
        """
        import failures as _failures
        s = _failures.summarize(days=7, top=3)
        total = int(s.get("total") or 0)
        if total == 0:
            return ("failures", "PASS", "最近七天没有被吞异常的记录")
        kinds = s.get("by_kind") or {}
        brief = "、".join(f"{k}×{v}" for k, v in
                          sorted(kinds.items(), key=lambda kv: -kv[1])[:4])
        critical = sum(v for k, v in kinds.items()
                       if k.split(".")[0] in ("restore", "backup", "meta", "lock", "write", "save"))
        bad = critical > 0 or total >= 10
        tip = "；`failures` 看明细"
        if critical:
            tip += "；关键路径有失败"
        return ("failures", "WARN" if bad else "PASS",
                f"最近七天 {total} 条（{brief}）{tip}")

    def _doctor_auth_quota(days: int = 7) -> tuple:
        """B1（借鉴 QQ「大肥鱼」部署指南）：额度/认证失败的显式体检。

        为什么单独一项：401/402/403/quota/insufficient 这类失败，在界面上往往
        只表现为"突然不回复"。`swallowed`/`failures` 只统计"吞了几个"，
        不看"是不是被上游拒了"——于是用户不知道该充钱、换 key，还是修代码。
        这里把它们单独捞出来报。
        """
        import re as _re
        import time as _time
        pat = _re.compile(
            r"\b(401|402|403)\b|quota|insufficient|unauthorized"
            r"|invalid[ _-]?api[ _-]?key|余额|额度|认证失败|鉴权", _re.I)
        cutoff = _time.time() - days * 86400
        hits: list = []

        def _scan(p) -> None:
            try:
                if not p.is_file():
                    return
                for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
                    ln = ln.strip()
                    if not ln:
                        continue
                    # 尽量按 ts 过滤；没有 ts 的行（如 crash 摘要）也扫，但只取有命中的
                    ts = 0.0
                    try:
                        o = json.loads(ln)
                        ts = float(o.get("ts") or o.get("time") or 0)
                        blob = json.dumps(o, ensure_ascii=False)
                    except Exception:
                        blob = ln
                    if ts and ts < cutoff:
                        continue
                    m = pat.search(blob)
                    if m:
                        hits.append((m.group(0), blob[:140]))
            except Exception as _e:
                log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass

        for _n in ("lingshu.log", "failures.jsonl"):
            _scan(HOME / _n)
        try:
            for _c in sorted(HOME.glob("crash-*.log"))[-5:]:
                _scan(_c)
        except Exception as _e:
            log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass

        if not hits:
            return ("auth-quota", "PASS", f"最近 {days} 天没有额度/认证类失败")
        uniq = []
        for k, _b in hits:
            if k.lower() not in [u.lower() for u in uniq]:
                uniq.append(k)
        sample = hits[0][1][:80]
        return ("auth-quota", "WARN",
                f"最近 {days} 天 {len(hits)} 条额度/认证类失败（{ '、'.join(uniq[:4]) }）；"
                f"先确认是余额、key 还是 provider 配置。例：{sample}")

    # 1. audit 自查
    try:
        a = audit()
        c = a.get("counts", {})
        bad = sum(int(c.get(k, 0) or 0) for k in ("memories", "knowledge", "persona"))
        checks.append(("audit", "PASS" if bad == 0 else "WARN",
                       f"待审记忆 {c.get('memories', 0)} · 待审知识 {c.get('knowledge', 0)} · "
                       f"AI 改人格 {c.get('persona', 0)} · 疑似冲突 {c.get('conflicts', 0)}"))
    except Exception as e:
        checks.append(("audit", "FAIL", str(e)))
    # 2. persona check
    try:
        import persona as _persona
        pr = _persona.persona_check()
        # ⚠ 必须按 persona_check() 真实返回的键读（它返回 fails/warns/info）：
        # 原来读 issues/problems，这两个键从不出现 → issues 恒空 → 无论
        # NaN traits、evidence 非数组、数值越界，永远输出"人格完整"。
        # 这条检查的意义就是让故障暴露，结果自己静默失效。
        issues = list(pr.get("fails") or [])
        warns = list(pr.get("warns") or [])
        st = "FAIL" if issues else ("WARN" if warns else "PASS")
        detail = ("; ".join(map(str, issues)) or "; ".join(map(str, warns))
                  or "人格完整")
        if issues:
            detail += f"（{len(issues)} 处必须修）"
        checks.append(("persona", st, detail))
    except Exception as e:
        checks.append(("persona", "FAIL", str(e)))
    # 3. memory diagnose
    try:
        d = diagnose()
        warns = [f"{k}: {v}" for k, v in d.items()
                 if isinstance(v, (list, str)) and (v if isinstance(v, list) else [v])]
        checks.append(("diagnose", "PASS" if not warns else "WARN",
                       "; ".join(warns[:3]) or "记忆库结构正常"))
    except Exception as e:
        checks.append(("diagnose", "FAIL", str(e)))
    # 4. 数据目录写权限
    try:
        ok = _home_writable()
        checks.append(("writable", "PASS" if ok else "FAIL",
                       "可写" if ok else "只读降级中（检查磁盘/权限）"))
    except Exception as e:
        checks.append(("writable", "FAIL", str(e)))
    # 5. 备份副本 sha 对比（P7 #51：新旧两种备份机制都要认）
    #    旧：<记忆库>/backups/*.jsonl 与库内同名文件比 sha；
    #    新（当前）：跨卷目录 *.zip + 同名 *.sha256（"<hex>  <文件名>"）。
    #    原来只认旧格式，导致"手动备份 118 文件、sha 完全吻合"仍显示
    #    「无备份可对账」——口径过时的误报。
    try:
        import hashlib
        mismatch, notes = 0, []
        legacy = HOME / "backups"
        if legacy.exists():
            for bf in legacy.glob("*.jsonl"):
                src = HOME / bf.name
                if src.exists() and hashlib.sha256(bf.read_bytes()).hexdigest() != \
                        hashlib.sha256(src.read_bytes()).hexdigest():
                    mismatch += 1
        # 跨卷 zip 备份：以 sha256 记录为准核对 zip 本身是否完整
        try:
            zdir = _default_backup_dir()
        except Exception:
            zdir = None
        if zdir is not None and zdir.is_dir():
            zseen = 0
            for sf in sorted(zdir.glob("*.zip.sha256")):
                zseen += 1
                zf = zdir / sf.name[:-7]      # 去掉 ".sha256"
                try:
                    expected = sf.read_text(encoding="utf-8").split()[0].strip().lower()
                except Exception:
                    expected = ""
                if not zf.exists():
                    # 老版本轮转只移走 zip、没带走 .sha256 → 12-16 留下 8 个孤儿侧车文件，
                    # 被这里当「zip 缺失」报 WARN（假警报）。超过 2 天的孤儿按轮转遗留处理。
                    try:
                        _side_age = time.time() - sf.stat().st_mtime
                    except OSError:
                        _side_age = 0
                    if _side_age > 2 * 86400:
                        continue
                    notes.append(f"{zf.name} 缺失")
                    mismatch += 1
                elif expected and hashlib.sha256(zf.read_bytes()).hexdigest() != expected:
                    notes.append(f"{zf.name} sha 不符")
                    mismatch += 1
                elif zf.stat().st_size < 100:
                    # 22 字节的空 zip（PK\x05\x06）——记录里没有对应 sha 的失败残壳
                    notes.append(f"{zf.name} 仅 {zf.stat().st_size} 字节（疑似失败残壳）")
                    mismatch += 1
            if zseen:
                notes.append(f"跨卷 {zdir} 核对 {zseen} 份 zip")
        if mismatch:
            checks.append(("backup-sha", "WARN", "；".join(notes[:3]) or f"{mismatch} 份备份不一致"))
        elif notes:
            checks.append(("backup-sha", "PASS", "；".join(notes[:3])))
        elif legacy.exists() or (zdir is not None and zdir.is_dir()):
            checks.append(("backup-sha", "PASS", "备份目录无可对账文件（python scripts/brain.py backup 生成）"))
        else:
            checks.append(("backup-sha", "PASS", "无备份可对账（python scripts/brain.py backup 生成）"))
    except Exception as e:
        checks.append(("backup-sha", "FAIL", str(e)))
    # 6. lingshu.log **近 7 天** warn/error 计数
    #    原先统计的是"累计"，于是修好的旧错误会一直把它顶成 WARN（实测攒到 31 warn /
    #    7 error 还在报）。现在只看窗口内，累计值仅作附注。
    try:
        import time as _t
        _cut = _t.time() - 7 * 86400
        # 「确认历史噪声」：logs ack 记下时刻后，只统计它之后的条目。
        # 为什么需要：修好的旧错误会在 7 天窗口里持续把这项顶成 WARN，
        # 而它既不代表现状、又没法"修好"，只能显式确认一次。
        try:
            _ack = float((load_config() or {}).get("log_ack_ts") or 0)
            if _ack > 0:
                _cut = max(_cut, _ack)
        except Exception as _e:
            log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        wcnt = ecnt = wcnt_all = ecnt_all = 0
        if LOG_FILE.exists():
            for ln in LOG_FILE.read_text(encoding="utf-8-sig").splitlines():
                try:
                    _o = json.loads(ln)
                except Exception as _e:
                    log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
                    continue
                lv = str(_o.get("level", "")).lower()
                if lv not in ("warn", "warning", "error"):
                    continue
                # `inject` 是账单/预算类观测（指针替换导致的小差额、按预算整段丢弃等），
                # 属于"记账"而不是"异常"：预算该不该缩有 `context-stats` 专门看，
                # 不该靠日志条数间接表达。整类排除，否则历史条目会把 log-anomalies 长期顶红。
                if _o.get("kind") == "inject":
                    continue
                try:
                    _ts = float(_o.get("ts") or 0)
                except Exception:
                    _ts = 0.0
                _in = (not _ts) or _ts >= _cut   # 没有 ts 的行算窗口内（保守）
                if lv == "error":
                    ecnt_all += 1
                    if _in:
                        ecnt += 1
                else:
                    wcnt_all += 1
                    if _in:
                        wcnt += 1
        checks.append(("log-anomalies", "PASS" if (wcnt + ecnt) < 10 else "WARN",
                       f"近 7 天 warn {wcnt} 条 / error {ecnt} 条"
                       f"（累计 {wcnt_all}/{ecnt_all}）"))
    except Exception as e:
        checks.append(("log-anomalies", "FAIL", str(e)))
    # 7. v3.02 #14：三副本版本矩阵——SKILL.md / 根 package.json / 插件 metadata.yaml
    #    三处版本互相对账，谁落后一眼看出（engine 副本无版本文件，靠 sync --check 对内容）。
    try:
        import re as _re
        root = Path(__file__).resolve().parent.parent
        # 待办 #5：安装副本（~/.trae-cn/skills/lingshu）不带 scripts/astrbot_plugin_lingshu/，
        # 原来会把缺失的 metadata.yaml 报成 WARN 带用户进假故障。缺目录就跳过。
        if not (root / "scripts" / "astrbot_plugin_lingshu" / "metadata.yaml").is_file():
            checks.append(("version-matrix", "PASS", "无插件目录（安装副本），跳过三副本对账"))
            raise _SkipCheck()

        def _ver_of(p: Path, pat: str) -> str:
            try:
                m = _re.search(pat, p.read_text(encoding="utf-8-sig"))
                return m.group(1) if m else "?"
            except OSError:
                return "缺失"

        v_skill = _ver_of(root / "SKILL.md", r'version["\']?\s*[:=]\s*["\']?([0-9][0-9a-zA-Z.\-]*)')
        v_pkg = _ver_of(root / "package.json", r'"version"\s*:\s*"([^"]+)"')
        v_meta = _ver_of(root / "scripts/astrbot_plugin_lingshu/metadata.yaml", r'version:\s*([0-9][0-9a-zA-Z.\-]*)')
        vers = {"SKILL.md": v_skill, "package.json": v_pkg, "metadata.yaml": v_meta}

        def _norm_v(v: str) -> str:
            # 3.13 与 3.13.0 是同一版本；metadata.yaml 属 AstrBot 独立版本线，不参与相等比较
            parts = [p for p in v.split(".") if p != ""]
            while len(parts) > 2 and parts[-1] == "0":
                parts.pop()
            return ".".join(parts)

        body = [v for v in (v_skill, v_pkg) if v not in ("?", "缺失")]
        drift = len({_norm_v(v) for v in body}) > 1
        missing = [k for k, v in vers.items() if v in ("?", "缺失")]
        detail = " · ".join(f"{k}={v}" for k, v in vers.items())
        if drift:
            detail += "（本体版本漂移：SKILL.md 与 package.json 主.次版本不一致）"
        elif missing:
            detail += f"（缺版本文件：{', '.join(missing)}）"
        else:
            detail += "（metadata.yaml 独立版本线，不参与比较）"
        status = "WARN" if (drift or missing) else "PASS"
        checks.append(("version-matrix", status, detail))
    except _SkipCheck:
        pass
    except Exception as e:
        checks.append(("version-matrix", "FAIL", str(e)))

    # 8. #21 自动清理被中断的更新留下的 staging 临时目录（>1 小时没动才清）
    try:
        import growth as _growth
        cl = _growth.cleanup_stale_staging()
        checks.append(("staging", "PASS",
                       f"清理遗留临时目录 {cl['count']} 个" if cl["count"] else "无遗留临时目录"))
    except Exception as e:
        checks.append(("staging", "WARN", str(e)))
    # 9. #24 当前写入者：锁文件里记的 pid/主机（多机共享记忆库时能看见另一台）
    try:
        writers = lock_writers()
        if writers:
            checks.append(("writers", "PASS", " · ".join(
                f"{w['file']}@{w['host'] or '?'}:{w['pid']}{'' if w['alive'] else '(已退出)'}"
                for w in writers[:4])))
        else:
            checks.append(("writers", "PASS", "当前没有进行中的写入"))
    except Exception as e:
        checks.append(("writers", "WARN", str(e)))

    # 10. 第四轮#2：engine 副本一致性——scripts/ vs engine/（换行归一化后逐文件比对）
    #     AstrBot 宿主跑的是 engine 副本，漂了就是"同一记忆库、两个宿主行为不一致"。
    try:
        import subprocess as _sp
        root = Path(__file__).resolve().parent.parent
        # 待办 #5：无 scripts/astrbot_plugin_lingshu/ 时 sync_engine.py 必报漂移（安装副本），跳过。
        if not (root / "scripts" / "astrbot_plugin_lingshu").is_dir():
            checks.append(("engine-sync", "PASS", "无 AstrBot 插件目录（安装副本），跳过 engine 副本校验"))
            raise _SkipCheck()
        r = _sp.run([sys.executable, str(root / "scripts" / "sync_engine.py"), "--check"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        if r.returncode == 0:
            detail = (r.stdout or "").strip().splitlines()[-1:] or ["一致"]
            checks.append(("engine-sync", "PASS", detail[0].replace("[sync] ", "")))
        else:
            first = next((l for l in (r.stdout or "").splitlines() if "不一致" in l), "副本漂移")
            checks.append(("engine-sync", "FAIL", f"{first}（跑 python scripts/sync_engine.py 修平）"))
    except _SkipCheck:
        pass
    except Exception as e:
        checks.append(("engine-sync", "WARN", str(e)))

    # 11. 发布漂移：**本机已安装副本**的版本 vs 当前源码版本。
    #     这一项是补历史的洞：v3.45 的护栏/熔断写好了、本机跑的却还是 v3.44，
    #     而 doctor 只查包内三处版本互相对账，从不问"运行时用的是哪一版"。
    try:
        import growth as _growth
        rd = _growth.release_drift()
        detail = rd["message"]
        if rd["drift"]:
            detail += f"（共 {len(rd['copies'])} 个副本）"
        checks.append(("release-drift", "WARN" if rd["drift"] else "PASS", detail))
    except Exception as e:
        checks.append(("release-drift", "WARN", f"发布漂移自检失败：{e}"))

    # 11b. APP 里的依赖声明是否已陈旧（台账 #77）
    try:
        checks.append(_doctor_app_pin())
    except Exception as e:
        checks.append(("app-pin", "WARN", f"自检失败：{e}"))

    # 11c. v6.39.1：.git 三件套（HEAD/config/index）是否齐全。
    # 为什么值得单独一项：2026-12-14 一天内丢了 5 次，表现是 git status 报
    # "not a git repository"、git ls-files 返回空 → make_manifest 的发布清单
    # 从 134 个文件误变成 190 个（把临时文件全收进去）。根因未查明，
    # 但丢失的三个文件都是可重建的（objects/refs 从未丢），所以给一条能自愈的路。
    try:
        # 待办 #5：安装副本没有 .git（也没有 objects/refs），git-integrity 会反复
        # 报「修复后仍缺」并触发无意义重建。无 .git 就报 SKIP 而非 FAIL。
        # 待办 #9：git_doctor.py 不进 npm 包，所以先判 .git 再 import（否则安装副本会 ImportError）。
        _root = Path(__file__).resolve().parent.parent
        if not (_root / ".git").exists():
            checks.append(("git-integrity", "PASS", "无 .git（安装副本），跳过 git 完整性检查"))
            raise _SkipCheck()
        import git_doctor
        _gone = git_doctor.missing()
        if not _gone:
            checks.append(("git-integrity", "PASS", "HEAD/config/index 齐全"))
        else:
            # 顺手修：缺了就重建，别只报错等人
            _fixed, _acted = git_doctor.repair()
            _left = git_doctor.missing()
            if _left:
                checks.append(("git-integrity", "WARN",
                               f"缺失 {'/'.join(_gone)}，自动修复后仍缺 {'/'.join(_left)}"))
            else:
                checks.append(("git-integrity", "WARN",
                               f"缺失 {'/'.join(_gone)}，已自动重建（{'；'.join(_acted)[:90]}）"))
    except _SkipCheck:
        pass
    except Exception as e:
        checks.append(("git-integrity", "WARN", f"自检失败：{e}"))

    # 12. v3.56：被吞异常的可数账（failures.jsonl，近七天按类聚合）
    try:
        checks.append(_doctor_failures())
    except Exception as e:
        checks.append(("failures", "WARN", f"自检失败：{e}"))

    def _doctor_plugin_loaded() -> tuple:
        """B2：副本**真的被加载**了吗（不只是"版本号相同"）。

        背景：`scripts/update_app_copy.ps1` 只负责复制，末尾让人"关一次再开一次"；
        `release-drift` 只比版本号。于是"复制成功但没重载"完全看不见——
        2026-11-29 就因此让一个备份修复在副本里迟迟没生效。

        能离线验的三步（进程号/journal 需要宿主接口，本项不假装能验）：
          ① 副本与源码**逐字一致**（不一致 = 改了没同步）；
          ② 副本更新之后有过「会话开始，注入完成」（没有 = 还没重载）；
          ③ 面板 `/api/ping` 有响应（有 = 宿主/面板在跑）。
        """
        try:
            import growth as _g
            copies = _g.installed_copies()
        except Exception as e:  # noqa: BLE001
            return ("plugin-loaded", "WARN", f"无法枚举已安装副本：{e}")
        if not copies:
            return ("plugin-loaded", "PASS", "这台机器只跑源码，没有副本需要核对")

        src = Path(__file__).resolve().parent.parent
        verify_files = _plugin_verify_files()
        diffs, newest = [], 0.0
        for c in copies:
            d = Path(c.get("path") or "")
            if not d.is_dir():
                continue
            for rel in verify_files:
                s, cp = src / rel, d / rel
                if not (s.is_file() and cp.is_file()):
                    continue
                if _file_sig(s) != _file_sig(cp):
                    diffs.append(f"{c.get('label')}:{rel}")
                try:
                    newest = max(newest, cp.stat().st_mtime)
                except OSError:
                    pass

        startup_ts = float(_newest_startup_ts(HOME) or 0)
        parts, status = [], "PASS"
        if diffs:
            status = "WARN"
            parts.append(f"副本与源码不一致 {len(diffs)} 处（改了没同步）："
                         f"{'、'.join(diffs[:3])}"
                         + ("…" if len(diffs) > 3 else ""))
        if newest and startup_ts and newest > startup_ts:
            status = "WARN"
            parts.append("副本比最近一次「会话开始」新——插件还没重载，重载插件或重启 APP 后再验")
        elif newest and not startup_ts:
            parts.append("⚠ 没有任何启动记录可对照（插件可能从未跑起来）")
        port = _ping_panel()
        parts.append(f"面板{'在跑(:%d)' % port if port else '未响应 /api/ping（可能没开）'}")
        return ("plugin-loaded", status, "；".join(parts))

    # 12b. B1：额度/认证失败显式体检（"突然不回复"的常见真因）
    try:
        checks.append(_doctor_auth_quota())
    except Exception as e:
        checks.append(("auth-quota", "WARN", f"自检失败：{e}"))

    def _doctor_style() -> tuple:
        """B3：回复风格体检——"我说话的方式有没有跑偏"。

        `persona check` 只验结构、`persona drift` 只算特征幅度，都答不了这个问题。
        这里拿会话里真实的 assistant 文本算句长/标点/列表占比，与基线比对。
        """
        try:
            import style_check
            d = style_check.check()
        except Exception as e:  # noqa: BLE001
            return ("style", "WARN", f"自检失败：{e}")
        m = d.get("metrics") or {}
        st = d.get("state")
        if st == "no_samples":
            return ("style", "PASS", d.get("note") or "无回复样本")
        if st == "no_baseline":
            return ("style", "PASS",
                    f"{m.get('n', 0)} 条回复，平均句长 {m.get('avg_sent_len', 0)}；"
                    "还没有基线（`brain.py style --save` 建立）")
        devs = d.get("deviations") or {}
        if devs:
            brief = "、".join(f"{k}{v[2]:+.0f}%" for k, v in list(devs.items())[:3])
            return ("style", "WARN",
                    f"{m.get('n', 0)} 条回复；与基线偏离：{brief}（`style` 看明细）")
        return ("style", "PASS",
                f"{m.get('n', 0)} 条回复，平均句长 {m.get('avg_sent_len', 0)}，风格与基线一致")

    def _doctor_heartbeat() -> tuple:
        """B5：宿主心跳是否新鲜。

        只在**心跳文件存在但过期**时 WARN——"从未收到心跳"多半是插件还没升级到
        带心跳的版本，交给 `plugin-loaded`/`runtime-liveness` 报，不在这里重复喊。
        """
        try:
            import watchdog
            d = watchdog.check()
        except Exception as e:  # noqa: BLE001
            return ("host-heartbeat", "WARN", f"自检失败：{e}")
        st = d.get("state")
        if st == "missing":
            return ("host-heartbeat", "PASS", "还没有心跳文件（插件未升级到带心跳的版本）")
        mins = round((d.get("age_sec") or 0) / 60, 1)
        if st == "fresh":
            return ("host-heartbeat", "PASS", f"心跳 {mins} 分钟前（pid {d.get('pid')}）")
        return ("host-heartbeat", "WARN",
                f"心跳已 {mins} 分钟未更新（阈值 {d.get('max_age_min')} 分钟）——"
                "宿主可能掉线；重启 APP/插件后恢复。`watchdog` 看明细")

    def _doctor_disk_usage() -> tuple:
        """§7 #35：回滚快照/归档区只增不减，得有个容量视野。

        用户规矩是「只移不删」，所以这里**只告警不清理**——报出占了多少、
        超没超阈值、该用什么命令自己清。
        """
        try:
            n1, s1 = _du(HOME / ".safety")
            n2, s2 = _du(HOME / ".safety" / ".pruned")
            n3, s3 = _du(_default_backup_dir() / ".pruned")
        except Exception as e:  # noqa: BLE001
            return ("disk-usage", "WARN", f"自检失败：{e}")
        mb = lambda b: b / 1024 / 1024
        detail = (f"快照 {mb(s1):.1f}MB/{n1} 文件（其中 .pruned {mb(s2):.1f}MB/{n2}）、"
                  f"备份 .pruned {mb(s3):.1f}MB/{n3}")
        over = []
        if mb(s1) > 50:
            over.append("快照 >50MB")
        if mb(s2) > 30:
            over.append("快照 .pruned >30MB")
        if mb(s3) > 100:
            over.append("备份 .pruned >100MB")
        if over:
            return ("disk-usage", "WARN",
                    f"{detail}；{ '、'.join(over) }。按「只移不删」规矩不会自动清，"
                    "确认没用后可手动清空 `.safety/.pruned` 与备份目录的 `.pruned`")
        return ("disk-usage", "PASS", detail)

    def _doctor_inject_budget() -> tuple:
        """§7 #37：注入包是否还在预算内。

        为什么单列：`log-anomalies` 排除了 `kind=inject` 之后，"注入超预算"就没人
        盯着了（`context-stats` 只是命令，doctor 不跑）。这一项补回来：真跑一次
        装配，用**账单口径**的 token 与预算比。

        同时看两个预算：插件 startup 默认传 1400（实际运行时最常见的值），
        以及 config 的 `budget_tokens`（CLI/其他入口的默认）。
        """
        try:
            from memory import build_injection, load_config
            budgets = [1400]
            try:
                cfg_b = int((load_config() or {}).get("budget_tokens") or 0)
                if cfg_b > 0 and cfg_b != 1400:
                    budgets.append(cfg_b)
            except Exception as _e:
                log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
            worst = None
            for b in budgets:
                rep: dict = {}
                out = build_injection("", b, rep)
                tok = int(rep.get("total_tokens") or 0) or int(len(out) / 2)
                over = tok - b
                if worst is None or over > worst[1]:
                    worst = (b, over, tok, len(out))
            b, over, tok, chars = worst
            if over > 0:
                return ("inject-budget", "WARN",
                        f"注入包 {tok} token / 预算 {b}，超 {over}（{chars} 字符）；"
                        "`context-stats` 看分段，`brain.py inject` 看正文")
            return ("inject-budget", "PASS", f"注入包 {tok} token / 预算 {b}（{chars} 字符）")
        except Exception as e:  # noqa: BLE001
            return ("inject-budget", "WARN", f"自检失败：{e}")

    # 12c. B2：副本是否真的被加载（改完没重载 = 改了没生效）
    try:
        checks.append(_doctor_plugin_loaded())
    except Exception as e:
        checks.append(("plugin-loaded", "WARN", f"自检失败：{e}"))

    # 12d. B3：回复风格体检（句长/标点/列表占比 vs 基线）
    try:
        checks.append(_doctor_style())
    except Exception as e:
        checks.append(("style", "WARN", f"自检失败：{e}"))

    # 12e. B5：宿主心跳（掉线告警）
    try:
        checks.append(_doctor_heartbeat())
    except Exception as e:
        checks.append(("host-heartbeat", "WARN", f"自检失败：{e}"))

    # 12f. §7 #35：磁盘占用视野（只告警不清理）
    try:
        checks.append(_doctor_disk_usage())
    except Exception as e:
        checks.append(("disk-usage", "WARN", f"自检失败：{e}"))

    # 12g. §7 #37：注入包预算（补回被 log-anomalies 排除掉的盲区）
    try:
        checks.append(_doctor_inject_budget())
    except Exception as e:
        checks.append(("inject-budget", "WARN", f"自检失败：{e}"))

    # 13. v3.56：运行时活跃度——插件"装着但不动"（v3.53 事故：全停 6 小时仍全绿）
    try:
        checks.append(_doctor_runtime_liveness())
    except Exception as e:
        checks.append(("runtime-liveness", "WARN", f"自检失败：{e}"))

    # 13c. 关键路径被吞异常计数（让"最近七天吞了多少次"可见）
    try:
        checks.append(_doctor_swallowed())
    except Exception as e:
        checks.append(("swallowed", "WARN", f"自检失败：{e}"))

    # 13b. P2-2：技能贴士（自我进化的落点）
    try:
        checks.append(_doctor_skill_evolve())
    except Exception as e:
        checks.append(("skill-evolve", "WARN", f"自检失败：{e}"))

    # 14. 桌面快捷方式是否还在（用户可能不小心删了）
    try:
        checks.append(_doctor_desktop_shortcut())
    except Exception as e:
        checks.append(("desktop-shortcut", "WARN", f"自检失败：{e}"))

    # 15. LS3-186（v6.27.0）：记忆库目录权限自检——是否被其他用户可读。
    # 记忆库可能含私密对话/密钥痕迹（.env 的 key 名、token 片段、私人偏好）。
    # 共享机器上若 Everyone/Users 具「读取」权，等于内容对所有登录者开放。
    def _doctor_acl() -> tuple:
        """LS3-186（v6.27.0）：记忆库数据目录是否被其他用户可读。

        只在 Windows 上有实际意义——NTFS ACL 决定谁能读。用 icacls 取 ACL
        文本，识别「 Everyone / Users / Authenticated Users 」是否被授予读权。
        Linux/macOS 走 0o077 位掩码兜底。取不到 ACL（权限/环境受限）→ WARN 跳过，
        绝不因自检本身报错而误判。
        """
        import os as _os
        import subprocess as _sp
        try:
            data_dir = Path(HOME)
        except Exception as e:
            return ("data-acl", "WARN", f"取不到数据目录：{e}")
        if not data_dir.is_dir():
            return ("data-acl", "PASS", "数据目录不存在（跳过）")

        if _os.name != "nt":
            # POSIX：看 owner 之外是否给组/其他加了读位
            try:
                mode = data_dir.stat().st_mode
                group_others_read = bool(mode & 0o044)
                if group_others_read:
                    return ("data-acl", "WARN",
                            "目录对组/其他用户可读（chmod 700 收紧）")
                return ("data-acl", "PASS", "目录权限仅限当前用户（POSIX）")
            except OSError as e:
                return ("data-acl", "WARN", f"读不了 POSIX 权限：{e}")

        # Windows：用 icacls 列 ACL，识别「宽授权」的读类 ACE
        read_principals = ("Everyone", "Authenticated Users",
                           "BUILTIN\\Users", "NT AUTHORITY\\Users")
        try:
            proc = _sp.run(["icacls", str(data_dir)],
                           capture_output=True, text=True,
                           timeout=10, encoding="utf-8", errors="replace")
        except FileNotFoundError:
            return ("data-acl", "WARN", "icacls 不可用（跳过 Windows ACL 检查）")
        except Exception as e:
            return ("data-acl", "WARN", f"icacls 执行失败：{e}")

        if proc.returncode != 0:
            return ("data-acl", "WARN",
                    f"取 ACL 失败（exit {proc.returncode}），无法确认目录是否私密度足够")

        risky = []
        for raw in (proc.stdout or "").splitlines():
            line = raw.strip()
            if not line:
                continue
            # icacls 输出每行是「<目录路径> <主体>:(权限)」——**路径和主体同一行**，
            # 中间用空格隔开。所以不能直接 line.partition(":")：那会切在盘符
            # `C:` 上，把 principal 切成 "C"、导致永远匹配不到（实测踩过）。
            # 先把开头那段路径剥掉，再解析剩下的「主体:(权限)」。
            line = re.sub(r"^[A-Za-z]:\\.*?\s+(?=[^\s]+:)", "", line)
            if ":" not in line:
                continue
            principal, _, perms = line.partition(":")
            principal = principal.strip()
            perms_up = perms.upper()
            # 授予「读」的权限记号：(R) 读 / (RX) 读+执行 / (RD) 读数据 /
            # (F) 完全控制 / (M) 修改——后两者同样包含读，一并算进来。
            has_read = any(tok in perms_up
                           for tok in ("(R)", "(RX)", "(RD)", "(F)", "(M)"))
            if not has_read:
                continue
            for rp in read_principals:
                pu = principal.upper()
                if pu == rp.upper() or pu.endswith("\\" + rp.upper()):
                    risky.append(f"{principal}:{perms.strip()}")
                    break

        if risky:
            return ("data-acl", "WARN",
                    f"记忆库对「{'、'.join(risky[:3])}」可读"
                    "（含私密对话/密钥痕迹时等于对所有登录者开放；"
                    "用 icacls 收紧，去掉 Users/Everyone 的读权）")
        return ("data-acl", "PASS", "记忆库目录仅授权当前用户可读（Windows ACL）")

    try:
        checks.append(_doctor_acl())
    except Exception as e:
        checks.append(("data-acl", "WARN", f"权限自检失败：{e}"))

    # v5.12：把本次体检结果追加到 doctor-history.jsonl——灵枢自己的成长账本，
    # 面板"体检历史"页签和未来的健康度分数用它。append-only，单条 try/except 吞掉。
    # ⚠ 字段名必须与 growth.record_doctor_run() 一致（{kind,pass,warn,fail}）：
    # 原来这里写成 {fails,warns,passes}，同一个文件里两套字段名 → 面板按
    # passes/fails 求和时，由 record_doctor_run 写的那一半永远贡献 0，
    # 折线图恒平、成长阶段按双倍计数晋级。
    try:
        _dr = {
            "ts": int(time.time()),
            "kind": "doctor",
            "pass": sum(1 for _, s, _ in checks if s == "PASS"),
            "warn": sum(1 for _, s, _ in checks if s == "WARN"),
            "fail": sum(1 for _, s, _ in checks if s == "FAIL"),
            "checks": {n: s for n, s, _ in checks},
        }
        _brain = globals().get("brain") or sys.modules.get("brain")
        if _brain is not None:
            _dh_path = _brain.HOME / "doctor-history.jsonl"
            with open(_dh_path, "a", encoding="utf-8") as _fh:
                _fh.write(json.dumps(_dr, ensure_ascii=False) + "\n")
    except Exception as _e:
        # 写入失败绝不能反噬体检本身：先拿到模块句柄，取不到就静默。
        # （v5.34：原先这里裸用 brain.log_event，cli 作用域没有 brain 名字，
        # 写入失败时抛 NameError，整个 doctor 直接崩。）
        try:
            _b = globals().get("brain") or sys.modules.get("brain")
            if _b is not None:
                _b.log_event("doctor", f"doctor-history 追加失败：{_e}", level="warn")
        except Exception as _e:
            log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass

    fails = sum(1 for _, s, _ in checks if s == "FAIL")
    warns = sum(1 for _, s, _ in checks if s == "WARN")
    # P2-4：每次体检追加一条历史（成长阶段的"doctor 次数"就来自这里）
    try:
        import growth as _g_stage
        _g_stage.record_doctor_run(len(checks) - fails - warns, warns, fails,
                                   kind="doctor")
    except Exception:  # noqa: BLE001
        pass
    if args.json:
        print(json.dumps({"checks": [{"name": n, "status": s, "detail": dt} for n, s, dt in checks],
                          "summary": {"pass": len(checks) - fails - warns,
                                      "warn": warns, "fail": fails}},
                         ensure_ascii=False, indent=2))
    else:
        print("六合一体检：")
        for n, s, dt in checks:
            print(f"  [{s:^4}] {n}：{dt}")
        print(f"汇总：{len(checks) - fails - warns} PASS / {warns} WARN / {fails} FAIL")
    return 0 if fails == 0 else (1 if warns == 0 else 2)


def _cmd_channel(args) -> int:
    # 依赖转发（v6.32.10 拆分）：调用期解析，函数体未改动。
    HOME = _dep_b("HOME")
    PrivacyDenied = _dep_b("PrivacyDenied")
    _consented = _dep_b("_consented")
    _locked = _dep_b("_locked")
    _num = _dep_b("_num")
    _print_mem = _dep_cli("_print_mem")
    atomic_json = _dep_b("atomic_json")
    consent_capture_set = _dep_b("consent_capture_set")
    consent_grant = _dep_b("consent_grant")
    consent_revoke = _dep_b("consent_revoke")
    display_text = _dep_b("display_text")
    fmt_time = _dep_b("fmt_time")
    is_owner = _dep_b("is_owner")
    json = _dep_b("json")
    load_all = _dep_b("load_all")
    load_archive = _dep_b("load_archive")
    load_config = _dep_b("load_config")
    load_consent = _dep_b("load_consent")
    recall = _dep_b("recall")
    record_retrieval = _dep_b("record_retrieval")
    remember = _dep_b("remember")
    sys = _dep_b("sys")

    """从 _main 抽出的命令分支（LS3 巨石拆分 v6.19.1，行为与原地分支一致）。"""
    if not args.channel_cmd:
        print("用法：channel remember|recall|user|owner …（channel --help 查看）", file=sys.stderr)
        return 1

    if args.channel_cmd == "remember":
        text = " ".join(args.text).strip()
        if not text:
            print("记忆内容为空", file=sys.stderr)
            return 1
        rec, how = remember(text, args.kind, args.importance,
                            [t for t in args.tags.split(",") if t], [],
                            args.source, args.layer,
                            channel=args.channel,
                            group_id=args.group or None,
                            user=args.user or None)
        print(f"{'已合并' if how == 'merged' else '已写入'}：{rec['id']} ({rec['layer']}, 重要性 {rec['importance']})")
        print(f"  通道 {args.channel} / 群 {args.group or '私聊'} / 用户 {args.user or '未指定'}")
        print(f"  {rec['gist']}")
        return 0

    if args.channel_cmd == "recall":
        query = " ".join(args.query)
        target = (getattr(args, "target", "") or "").strip()
        asker = (getattr(args, "asker", "") or "").strip()
        try:
            results = recall(query, args.k,
                             channel=args.channel,
                             group_id=args.group or None,
                             user=args.user or None,
                             target_user=target or None,
                             asker=asker or None)
        except PrivacyDenied as exc:
            print(str(exc), file=sys.stderr)
            return 4
        record_retrieval(query, results, channel="channel_recall")
        if args.json:
            print(json.dumps([{"memory": m, "score": s, "parts": p}
                              for m, s, p in results], ensure_ascii=False, indent=2))
        else:
            print(f"回忆「{query}」（{args.channel} 群 {args.group or '私聊'}）→ {len(results)} 条\n")
            for m, s, parts in results:
                _print_mem(m, s, parts)
        return 0

    if args.channel_cmd == "user":
        # 隐私门控：带 --asker 即视为群内第三人查询场景。
        # owner/admin 对隐私查询刻意不豁免（与 forget/dream 等系统级命令不同）——
        # 主人可以管理记忆库，但不能替群友决定「关于我的记忆给谁看」。
        asker = (getattr(args, "asker", "") or "").strip()
        if asker and str(asker) != str(args.user).strip():
            # v3.75 安全修复：原来 _consented(args.user) 不带 group —— 只要目标
            # 在任何一个群 grant 过，就能读出他在所有群+私聊的聚合画像（跨群越权）。
            # 现在按 --group 做作用域校验；无群上下文从严，只认 "*" 全域授权。
            grant_group = (getattr(args, "group", "") or "").strip() or "*"
            if not _consented(args.user, grant_group):
                where = f"本群 {grant_group}" if getattr(args, "group", "") else "全域"
                print(f"[隐私保护] 关于 {args.user} 的记忆需要 {args.user} 本人在{where}同意"
                      f"或由其本人查询（对方可用 `lingshu 同意` 授权）。", file=sys.stderr)
                return 4
        # 跨群用户画像：user 标识匹配的所有记忆聚合（含归档），按时间倒序
        # LS-003（v5.58）：第三人查询时，即使目标已对某个群授权（或全域 * 授权），
        # 也绝不能越权读出目标在其他未授权群或私聊里的秘密记忆。
        # 若本人查询（asker == user 或本机无 asker 查询），可查看本人全部跨群画像；
        # 第三人查询：仅当目标在 grant_group 授权时，且只展示该群范围内的记忆！
        # 目标在 G1 授权，不能让 G1 的第三人窥见其在 G2、G3 或私聊中的记录。
        all_hits = [m for m in load_all() + load_archive()
                    if str(m.get("user") or "") == str(args.user)]
        if asker and str(asker) != str(args.user).strip():
            req_group = (getattr(args, "group", "") or "").strip()
            if req_group and req_group != "*":
                hits = [m for m in all_hits if str(m.get("group_id") or "") == req_group]
            else:
                # 全域查询第三人：要求目标授予全域 '*' 授权；此时仍严格排除私聊记录（群聊环境不可外泄私聊）
                hits = [m for m in all_hits if m.get("group_id") and str(m.get("group_id")) != "私聊"]
        else:
            hits = all_hits
        hits.sort(key=lambda m: _num(m.get("created"), 0), reverse=True)
        groups = sorted({str(m.get("group_id") or "私聊") for m in hits})
        print(f"用户 {args.user}：共 {len(hits)} 条记忆，出现在 {len(groups)} 个群（{'、'.join(groups)}）")
        if not hits:
            return 0
        print()
        for m in hits[: max(1, args.k)]:
            print(f"  [{fmt_time(m.get('created', 0))}] 群 {m.get('group_id') or '私聊'}"
                  f" · {m.get('kind')} · {display_text(m)[:80]}")
        if len(hits) > args.k:
            print(f"  …（其余 {len(hits) - args.k} 条省略）")
        return 0

    if args.channel_cmd == "privacy":
        # 只能操作「调用者自己」的授权。带 --user 即以该身份操作（宿主从消息事件
        # 提取 sender 填进来）；纯本机查 status 可以不带（本机默认信任）。
        u = (args.user or "").strip()
        if args.action in ("grant", "revoke", "capture-on", "capture-off") and not u:
            print(f"用法：channel privacy {args.action} --user <user>。"
                  "授权只能由本人执行，不能替别人操作。", file=sys.stderr)
            return 1
        if args.action == "grant":
            g = (getattr(args, "group", "") or "").strip()
            rec = consent_grant(u, getattr(args, "channel", "") or "", g,
                                getattr(args, "expires_days", 0) or 0)
            scope = f"仅群 {g}" if g else "全部群/私聊（全域）"
            exp = rec.get("expires")
            when = f"，有效期至 ts={exp}" if exp else "，永久有效"
            print(f"已授权对外分享关于 {u} 的记忆（范围：{scope}{when}，ts={rec['ts']}）。")
            print("第三人现在可以在授权范围内查询关于你的记忆；用 `channel privacy revoke` 可随时撤回。")
            return 0
        if args.action == "revoke":
            rec = consent_revoke(u)
            if rec is None:
                print(f"{u} 本来就没有授权记录。")
            else:
                print(f"已撤回 {u} 的授权（分享与自动写回一并撤回）：第三人再查关于你的记忆会被拒绝。")
            return 0
        if args.action in ("capture-on", "capture-off"):
            on = args.action == "capture-on"
            consent_capture_set(u, on)
            if on:
                print(f"已允许宿主自动记录 {u} 的发言（聊天原话将写入长期记忆，随时可用 capture-off 关闭）。")
            else:
                print(f"已禁止自动记录 {u} 的发言：已开启的自动写回不再写入你的消息。")
            return 0
        # status：带 --user 查自己的；纯本机不带 --user 则列出整张授权表
        if u:
            rec = load_consent().get(u) or {}
            groups = rec.get("groups")
            if rec.get("granted"):
                scope = ("、".join(sorted(str(k) for k in groups))
                         if isinstance(groups, dict) and groups else "全域")
                share = f"已授权（范围：{scope}）"
            else:
                share = "未授权"
            cap_st = "允许" if rec.get("capture") else "未允许（默认不记录）"
            print(f"{u}：分享授权={share}；自动写回={cap_st}")
        else:
            data = load_consent()
            granted = [k for k, v in data.items() if v.get("granted")]
            capturing = [k for k, v in data.items() if v.get("capture")]
            print(f"已授权对外分享记忆的用户：{'、'.join(granted) if granted else '（无）'}")
            print(f"已允许自动写回的用户：{'、'.join(capturing) if capturing else '（无）'}")
        return 0

    if args.channel_cmd == "owner":
        if args.action == "list":
            cfg = load_config()
            owners, admins = cfg.get("owners") or [], cfg.get("admins") or []
            print(f"owners（主人）：{'、'.join(str(x) for x in owners) if owners else '（空）'}")
            print(f"admins（管理员）：{'、'.join(str(x) for x in admins) if admins else '（空）'}")
            return 0
        if not args.user:
            print(f"用法：channel owner {args.action} <user>，如 qq:10001", file=sys.stderr)
            return 1
        # 门控：owner 管理只能本机（无 --caller）执行，或由已有 owner 在通道上下文执行；
        # admin 不行（防通道内自封 owner）。--caller 是调用者身份，位置参数 user 是操作目标。
        _ou = (getattr(args, "caller", "") or "").strip()
        _oc = (getattr(args, "caller_channel", "") or "").strip()
        if _ou and not is_owner(_ou):
            # owner 管理是 owner 专属（admin 也不行，防通道内自封 owner），
            # 不能走 _require_privileged 的 owner/admin 等权口径。
            print(f"[拒绝] owner 管理仅限本机或已有 owner 执行"
                  f"（当前身份 {_oc}:{_ou} 不是 owner）。", file=sys.stderr)
            return 3
        u = args.user.strip()
        with _locked(HOME / "config.json"):
            cfg = load_config()
            lst = [str(x) for x in (cfg.get("owners") or [])]
            if args.action == "add":
                if u not in lst:
                    lst.append(u)
                cfg["owners"] = lst
                atomic_json(HOME / "config.json", cfg)
                print(f"已加入 owner 白名单：{u}（当前：{'、'.join(lst)}）")
            else:
                if u in lst:
                    lst.remove(u)
                    cfg["owners"] = lst
                    atomic_json(HOME / "config.json", cfg)
                    print(f"已从 owner 白名单移除：{u}（当前：{'、'.join(lst) or '（空）'}）")
                else:
                    print(f"{u} 本来就不在 owner 白名单里。")
        return 0


# ---------------------------------------------------------------- 水位检查点（WP-D / LS3-269）
#
# 「上下文到达水位线就落实一条记忆」——原来 _cmd_check_context 只打印建议，全靠 AI 手动补记，
# 一旦被截断就丢了。这里在 review(60%) 及以上时真正落一条**检查点记忆**：只记「水位 + 该做什么」，
# 不擅自把未审核的大段内容写库（安全、非破坏）。开关 checkpoint_autosave（默认 true），
# 只读模式绝不写；同一档位 10 分钟内只落一次（config.last_checkpoint_at + last_checkpoint_level），
# 避免连续两次 63% 就刷出两条重复记忆。

_WATERMARK_LEVEL_LABEL = {
    "review": "清点",
    "dream": "做梦",
    "escape": "封存",
    "hard": "硬线",
    "force": "自救",
}

# 同一档位在这个时间窗内只落一次（秒）
_WATERMARK_IDEMPOTENT_SEC = 600

# 各档位「该做什么」——与原有 print 建议同一口径，写进检查点正文，压缩后也还能照着做
_WATERMARK_ADVICE = {
    "review": (
        "约定 / 稳定偏好 / 身份事实 → remember --kind preference|fact --importance 8",
        "情绪高点 / 关系推进 → remember --kind emotion --importance 6",
        "自己想明白的道理 → remember --kind insight --importance 7",
        '一次性过程细节怕丢 → capture "<原样粘贴>" --tag 会话',
    ),
    "dream": (
        "python scripts/brain.py dream --auto（压的是记忆库，不减 DSH 对话上下文）",
        "想真降对话上下文：开新会话，或等 DSH 自己触发 compaction",
    ),
    "escape": (
        'python scripts/brain.py capture "<把这一段上下文粘进来>" --tag 逃生 --kind episode',
    ),
    "hard": (
        "python scripts/brain.py dream --auto",
        "python scripts/brain.py auto-archive",
    ),
    "force": (
        "python scripts/brain.py auto-archive",
        "python scripts/brain.py memory diagnose",
        '让用户确认后 capture "<原文>" --tag 逃生 --kind episode',
    ),
}


def _cfg_flag(cfg, key: str, default: bool = True) -> bool:
    """读一个布尔开关：缺省回 default；"0/false/off/no/空串" 视为关（手改也不容易踩坑）。"""
    if not isinstance(cfg, dict) or key not in cfg:
        return default
    val = cfg.get(key)
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        s = val.strip().lower()
        if not s:
            return default
        return s not in ("0", "false", "off", "no", "none")
    return default


def _safe_int(v, default: int = 0) -> int:
    """把可能来自手改 config 的值安全转 int（坏值/None/bool 回 default，不抛）。"""
    try:
        if v is None or isinstance(v, bool):
            return default
        return int(float(v))
    except (TypeError, ValueError):
        return default


def _write_watermark_checkpoint(used: float, level: str, reason: str, action: str):
    """按水位档位落一条「检查点记忆」（幂等；只读/开关关闭时跳过）。

    返回 None = 未到线（无需落盘）；否则返回状态 dict：
      {status: written|skipped_readonly|skipped_switch|skipped_dup|failed, ...}
    本函数只写一条**轻量检查点**（水位 + 建议清单 + 时间），不动未审核的大段内容。
    """
    if not level or level == "none" or level not in _WATERMARK_LEVEL_LABEL:
        return None

    label = _WATERMARK_LEVEL_LABEL[level]

    # 只读模式绝不写库（与 remember 的只读闸一致，提前短路，别等它抛异常）
    if _dep_b("READONLY"):
        return {"status": "skipped_readonly", "label": label}

    load_config = _dep_b("load_config")
    cfg = load_config()

    # 开关：默认开，显式关就完全不动
    if not _cfg_flag(cfg, "checkpoint_autosave", True):
        return {"status": "skipped_switch", "label": label}

    # 幂等：同一档位 IDEMPOTENT_SEC 内只落一次（换档位则允许立即落——保命优先）
    now = _safe_int(_dep_b("now_ts")(), 0)
    last_level = str(cfg.get("last_checkpoint_level") or "").strip()
    last_at = _safe_int(cfg.get("last_checkpoint_at"), 0)
    if last_level == level and last_at and (now - last_at) < _WATERMARK_IDEMPOTENT_SEC:
        return {"status": "skipped_dup", "label": label,
                "remain": max(1, (_WATERMARK_IDEMPOTENT_SEC - (now - last_at)) // 60)}

    # 组正文：水位 + 判定 + 该做什么（时间用本地时区）
    when_str = time.strftime("%Y-%m-%d %H:%M:%S")
    lines = [
        f"【水位检查点·{label}】上下文 {used:.0f}%",
        f"时间：{when_str}",
        f"判定：{reason or (label + '档')}",
    ]
    advice = _WATERMARK_ADVICE.get(level) or (() if not action else (action,))
    if advice:
        lines.append("该做的：")
        lines.extend("  - " + a for a in advice)
    body = "\n".join(lines)

    try:
        rec, _mode = _dep_b("memory").remember(
            body, kind="episode", importance=0.5,
            tags=["水位检查点", f"checkpoint:{level}"], source="checkpoint")
    except Exception as exc:  # noqa: BLE001
        try:
            _dep_b("log_event")("cli", f"水位检查点落盘失败：{exc}", level="warn")  # LS3-OBS
        except Exception:
            pass
        return {"status": "failed", "label": label, "error": str(exc)}

    mem_id = ""
    if isinstance(rec, dict):
        mem_id = str(rec.get("id") or "")

    # 落盘成功才记幂等状态（锁内读改写，别覆盖别人刚写的 config）
    try:
        HOME = _dep_b("HOME")
        with _dep_b("_locked")(HOME / "config.json"):
            c2 = load_config()
            c2["last_checkpoint_at"] = now
            c2["last_checkpoint_level"] = level
            _dep_b("atomic_json")(HOME / "config.json", c2)
    except Exception as exc:  # noqa: BLE001
        try:
            _dep_b("log_event")("cli", f"水位检查点状态写入失败：{exc}", level="warn")
        except Exception:
            pass

    return {"status": "written", "label": label, "id": mem_id}


def _print_watermark_checkpoint(st: dict) -> None:
    """把检查点落盘结果说清楚——让用户知道到底落没落、为什么没落。"""
    if not isinstance(st, dict):
        return
    status = st.get("status")
    label = st.get("label") or "水位"
    if status == "written":
        mid = st.get("id") or "（id 未知）"
        print(f"  [检查点] 已自动落一条检查点记忆 {mid}（{label} 档，tags=水位检查点）")
    elif status == "skipped_readonly":
        print("  [检查点] 未落盘（只读模式，不写库）")
    elif status == "skipped_switch":
        print("  [检查点] 未落盘（开关 checkpoint_autosave 已关闭）")
    elif status == "skipped_dup":
        print(f"  [检查点] 未落盘（同一档位 {label} 10 分钟内已落过，幂等跳过，"
              f"约 {st.get('remain', 10)} 分钟后可再落）")
    elif status == "failed":
        print(f"  [检查点] 落盘失败：{st.get('error', '未知错误')}（原有手工建议仍然有效）")


def _cmd_check_context(args) -> int:
    # 依赖转发（v6.32.10 拆分）：调用期解析，函数体未改动。
    HOME = _dep_b("HOME")
    READONLY = _dep_b("READONLY")
    _cfg_num = _dep_b("_cfg_num")
    _locked = _dep_b("_locked")
    atomic_json = _dep_b("atomic_json")
    load_config = _dep_b("load_config")
    log_event = _dep_b("log_event")
    memory = _dep_b("memory")
    now_ts = _dep_b("now_ts")
    pressure_thresholds = _dep_b("pressure_thresholds")
    sys = _dep_b("sys")
    time = _dep_b("time")
    write_pressure = _dep_b("write_pressure")

    """从 _main 抽出的命令分支（LS3 巨石拆分 v6.19.1，行为与原地分支一致）。"""
    # 交接笔记（借鉴 dsh-auto-memory 的 handoff note）：水位上来时，把"状态/目标/
    # 死路及原因/下一步"四段写成结构化笔记存进 notes（kind=log），下个会话 startup
    # 就能注入——比把压缩前的原始上下文硬塞给下一轮省得多、也更有用。
    if getattr(args, "handoff", False):
        import growth
        sections = {}
        # 非交互优先：--section "键=值"（可多次），避免宿主环境 input() EOF 拿不到内容
        spec_sections = getattr(args, "section", None) or []
        for item in spec_sections:
            s = str(item).strip()
            if not s:
                continue
            key, sep, val = s.partition("=")
            if not sep:
                print(f"[错误] --section 需为 \"键=值\" 形式（键：状态/目标/死路及原因/下一步），收到：{item}",
                      file=sys.stderr)
                return 1
            if val:
                sections[key.strip()] = val.strip()
        if not sections:
            print("交接笔记 · 逐段输入（直接回车跳过该段；四段填完自动落盘）")
            for key, tip in (("状态", "现在做到哪了"),
                             ("目标", "这轮在干什么、要交付什么"),
                             ("死路及原因", "试过什么不行、为什么不行（最有价值的一段）"),
                             ("下一步", "下个会话第一件事做什么")):
                try:
                    val = input(f"  {key}（{tip}）：").strip()
                except (EOFError, KeyboardInterrupt):
                    val = ""
                if val:
                    sections[key] = val
        if not sections:
            print("（没输入任何内容，未写交接笔记）")
            return 0
        body = "\n".join(f"【{k}】{v}" for k, v in sections.items())
        rec, _ = growth.write_note("log", "交接笔记 · " + time.strftime("%m-%d %H:%M"), body,
                                   tags=["交接", "handoff"])
        print(f"交接笔记已落盘：{rec.get('id', '')}（notes 里 kind=log）")
        # ★ 同时落 handoffs/（v5.32 打通）：startup 注入读的是 dream.latest_handoff()，
        #   只写 notes 的话这份手工交接**永远进不了注入**——AI 在水位高时辛苦写的
        #   「状态/死路/下一步」下个会话看不到，而注入的是 dream 那套自动摘要（可能过时）。
        try:
            import dream as _dm
            _pts = [v for k, v in sections.items() if k in ("目标", "死路及原因")]
            _dm.save_handoff({
                "at": _dm.now_ts(),
                "mode": "manual",
                "replayed": 0,
                "状态": sections.get("状态") or f"手工交接（{len(sections)} 段）",
                "要点": _pts[:6],
                "未决": [sections["下一步"]] if sections.get("下一步") else [],
                "下一步": sections.get("下一步") or "先读 notes 里这条交接笔记，再从「状态」继续",
            })
            print("          同时写入 handoffs/：下次 startup 的注入包里会带出这份交接。")
        except Exception as _e:  # noqa: BLE001
            print(f"[警告] 写 handoffs/ 失败（notes 已存，不影响）：{_e}", file=sys.stderr)
        return 0
    cfg = load_config()
    # v3.86：--used 缺省时按优先级取真实水位——
    #   1) DSH tokenMeter 采集的 .context-pressure.json（准确、每轮更新）；
    #   2) 最近一次 check-context 手工记下的 last_session_pct；
    #   3) 都没有才报错要求显式给 --used（不再瞎猜）。
    _tp = memory.token_context_pressure()
    if args.used is not None:
        used = float(args.used)
    elif _tp:
        used = _tp["pct"]
        print(f"[水位] 来源：DSH tokenMeter（{_tp['pressure_tokens']}/{_tp['context_window']} tokens）")
    elif _cfg_num(cfg, "last_session_pct", -1) >= 0:
        used = _cfg_num(cfg, "last_session_pct", -1)
        print("[水位] 来源：最近一次手工 check-context（DSH tokenMeter 未采集到）")
    else:
        print("[错误] 拿不到上下文水位：请先让 DSH 跑一轮（tokenMeter 会采集），"
              "或显式传 --used <百分比>", file=sys.stderr)
        return 1
    # 记下本次水位：status --json / startup 水位提醒块的"最近一次 session 结束水位"
    if not READONLY:
        try:
            with _locked(HOME / "config.json"):
                cfg = load_config()
                cfg["last_session_pct"] = round(used, 1)
                cfg["last_session_pct_at"] = now_ts()   # v3.23：给 status 判 stale 用
                atomic_json(HOME / "config.json", cfg)
        except Exception as _e:
            log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
    review = _cfg_num(cfg, "review_threshold", 0.60) * 100
    dream_pct = _cfg_num(cfg, "dream_threshold", 0.75) * 100
    escape = _cfg_num(cfg, "escape_threshold", 0.90) * 100
    # v3.57 硬档（与 core.PRESSURE_DEFAULTS / 插件 pressureThresholds 同一口径）
    th = pressure_thresholds(cfg)
    hard_pct, force_pct = th["hard_at"], th["force_at"]

    print(f"上下文 {used:.0f}%（清点 {review:.0f}% / 做梦 {dream_pct:.0f}% / 封存 {escape:.0f}%"
          f" / 硬线 {hard_pct:.0f}% / 自救 {force_pct:.0f}%）")

    # 水位落盘：注入侧据此降档（budget×0.7 / ×0.45 + 省略可选块）
    write_pressure(used, "check-context")

    if args.unsaved and args.unsaved > 0:
        print(f"  还有约 {args.unsaved:.0f} 字没落盘——滚出窗口就找不回来了，先补记/封存。")

    if used >= force_pct:
        print(f"  [自救] 已过 {force_pct:.0f}% 强制线：现在只做下面三件事之一，不要再开新话题。")
        print("    1) python scripts/brain.py auto-archive          # 无破坏性：给可转正的记忆打标记")
        print("    2) python scripts/brain.py memory diagnose       # 只报告，不修复")
        print("    3) 让用户确认后封存：python scripts/brain.py capture \"<原文>\" --tag 逃生 --kind episode")
        print("  （注入已自动降到 minimal 档：省略技能库/人格自检等可选块，预算缩到 45%）")
    elif used >= hard_pct:
        print(f"  [硬线] 已过 {hard_pct:.0f}%：先压缩再继续，否则后面的内容很可能被截断。")
        print("    python scripts/brain.py dream --auto            # 机器自愈：重放→启发式合并→沉淀")
        print("    python scripts/brain.py auto-archive             # 顺手把可转正的记忆打归档标记")
    elif used >= escape:
        print("  [封存] 快满了，先原样保存再说压缩：")
        print("    python scripts/brain.py capture \"<把这一段上下文粘进来>\" --tag 逃生 --kind episode")
        print("  （capture 原文落盘 + 归档，100% 不丢；做完再考虑做梦压缩）")
    elif used >= dream_pct:
        # v6.33.8：这一段原来写"该压缩了 → dream --auto"，**严重误导**。
        # dream 压的是**灵枢记忆库**（碎片合并成长期记忆），一行都不减 DSH 对话 token；
        # 用户照着做完发现水位没降，白费功夫。现在把两者分开讲清楚。
        print("  [做梦] 记忆库该整理了（注意：这**不减** DSH 上下文）：")
        print("    1) python scripts/brain.py dream --auto            # 重放→碎片合并→沉淀（压的是记忆库）")
        print("    2) 或人工三步：dream --trigger context → 填 apply.json → dream --apply apply.json")
        print("")
        print("  想真降当前 %d%% 的对话上下文，只有两条路：" % int(used))
        print("    · 开新会话——上下文归零，灵枢 startup 会把人格/记忆/交接摘要带回来，信息不丢；")
        print("    · 等 DSH 自己触发 compaction（到它的阈值会压），灵枢无法代为触发。")
    elif used >= review:
        print("  [清点] 先补记，别急着压缩——清点本轮哪些该记没记：")
        print("    · 约定 / 稳定偏好 / 身份事实   → remember --kind preference|fact --importance 8")
        print("    · 情绪高点 / 关系推进           → remember --kind emotion --importance 6")
        print("    · 你自己想明白的道理           → remember --kind insight --importance 7")
        print("    · 一次性过程细节，怕丢          → capture \"<原样粘贴>\" --tag 会话")
    else:
        print("  还早。但即记即存：约定、情绪高点、里程碑当时就 remember，不攒到做梦。")

    # WP-D（LS3-269）：上面所有建议打印**全部保留**；这里只**追加**一个真正落盘的动作——
    # 水位达到 review(60%) 及以上时，用 autosave.should_checkpoint 判档并按档落一条检查点记忆
    # （幂等 / 只读安全 / 可开关）。落盘结果会明确打印，让用户知道到底做没做。
    if used >= review:
        try:
            import autosave as _autosave
            _judge = _autosave.should_checkpoint(pct=used)
            _level = str(_judge.get("level") or "none")
            _st = _write_watermark_checkpoint(
                used, _level, str(_judge.get("reason") or ""), str(_judge.get("action") or ""))
            if _st:
                _print_watermark_checkpoint(_st)
                # dream/75% 这一档：只**额外提示**可手动 dream，绝不自动跑
                #（dream 压的是记忆库、耗时且有风险，任务要求「不确定就别自动」）。
                # escape/hard/force 档原有 print 已是「先保命」的处置，不再叠加 dream 提示免混淆。
                if _level == "dream":
                    print("  [提示] 已达 dream 档：如需整理记忆库可手动 `dream --auto`；"
                          "此处不自动执行（压的是记忆库、耗时且有风险）。")
        except Exception as _e:  # noqa: BLE001
            # 落盘判定/写入的任何异常都不能影响原有水位提示，仅记一条告警。
            try:
                log_event("cli", f"水位检查点判定失败：{_e}", level="warn")  # LS3-OBS
            except Exception:
                pass
    return 0


__all__ = ['_cmd_doctor', '_cmd_channel', '_cmd_check_context']
