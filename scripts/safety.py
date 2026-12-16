#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灵枢 —— 数据目录与破坏性操作的护栏。

为什么要有这一层（真实事故）：用户的用户目录被某个未知进程整片清空，
灵枢记忆库 `~/.brain-memory` 一起没了；事后翻备份才发现，那阵子的备份
默认落在 `~/Documents/brain-memory-backups` —— 备份和用户内容在同一个
目录、同一块盘，被同一次事故一起端掉，等于没有备份。最后只能靠更早的
一块独立盘（D:）上的旧备份把人格救回来。

三条规则，写死在代码里，不靠自觉：

1. **不能把记忆库放在「会被清理的东西」里**。盘符根、用户主目录本体、
   用户库文件夹（桌面/文档/下载/图片/视频/音乐/OneDrive）、系统目录，
   一律拒绝当记忆库。`not set` 也不行，必须是「一个自己的目录」。
2. **删整库之前先证明这确实是灵枢库**。靠标记文件判断，不靠路径长得像；
   认不出来的文件一律不删（restore --exact 也保留）。
3. **备份尽量跨卷**。同卷备份 = 同一个炸弹上的两个引信。

所有函数都不写盘（除了 `pick_backup_dir` 会 mkdir 备份目录），
可以在只读降级下安全调用。
"""
from __future__ import annotations

import os
import string
import sys
from pathlib import Path

__all__ = [
    "UnsafeHomeError",
    "dangerous_reason",
    "assert_safe_home",
    "is_managed_home",
    "assert_managed_home",
    "is_managed_relpath",
    "same_volume",
    "backup_dir_candidates",
    "pick_backup_dir",
    "is_interactive",
    "confirm_destructive",
    "MANAGED_TOP_FILES",
    "MANAGED_TOP_DIRS",
]

# 用户库文件夹的**磁盘真名**（Windows 本地化只影响显示名，落盘永远是这些英文名）。
# 刻意不收中文「文档/下载」：中文目录名太常见，会误伤 D:\文档\xxx 这种正常布局。
LIBRARY_FOLDER_NAMES = frozenset({
    "desktop", "documents", "downloads", "pictures", "videos", "movies", "music",
    "onedrive", "favorites", "saved games", "searches", "links", "contacts",
})

# 明确不能当记忆库的系统目录（小写、绝对路径前缀）。
# 注意不要写 "c:\\users"：用户自己的数据本来就住在 C:\Users\<name>\ 下面。
_SYSTEM_PREFIXES = (
    "c:\\windows", "c:\\program files", "c:\\program files (x86)",
    "c:\\programdata", "c:\\$recycle.bin",
    "/etc", "/usr", "/bin", "/sbin", "/var", "/boot", "/dev", "/proc", "/sys",
)

# 判定「这像不像灵枢库」的标记文件：任意一个存在即认为像。
MARKER_FILES = ("_meta.json", "persona.json", "config.json",
                "hippocampus.jsonl", "cortex.jsonl")

# 灵枢自己管理的顶层文件（restore --exact 允许删除的白名单）。
MANAGED_TOP_FILES = frozenset({
    "_meta.json", "config.json", "persona.json",
    "hippocampus.jsonl", "cortex.jsonl", "dust.jsonl", "archive.jsonl",
    "assoc.jsonl", "topics.jsonl", "working.jsonl", "emotions.jsonl",
    "desires.json", "desire_history.jsonl", "notes.jsonl", "knowledge.jsonl",
    "evolution.jsonl", "audit.jsonl", "consent.json", "daily_state.json",
    "dream_state.json", "last_retrieval.json", "recall_usage.jsonl",
    "metrics.jsonl", "failures.jsonl", "persona_pending.jsonl",
    "persona_snapshots.jsonl", "skills.json", "update_check.json",
    "lingshu.user.md", "lingshu.log", "session_rag.db",
    "session_rag.db-shm", "session_rag.db-wal",
})

# 灵枢自己管理的顶层目录。
MANAGED_TOP_DIRS = frozenset({
    "dreams", "dream-snapshots", "persona_snapshots", "skills", "verbatim",
    "knowledge", "extensions", "panels", "backups", "handoffs", "sessions",
    "downloads",
})


class UnsafeHomeError(RuntimeError):
    """记忆库指向了一个不该被当作记忆库的目录。"""


def _expand(p: Path | str) -> Path:
    return Path(p).expanduser()


def _resolved(p: Path | str) -> Path:
    try:
        return _expand(p).resolve()
    except OSError:  # 目录还不存在 / 短路径解析失败时退回字面路径
        return _expand(p)


def _is_drive_root(p: Path) -> bool:
    """盘符根（C:\\、D:\\）或 POSIX 的 /。"""
    if p.parent == p:          # "/" 或 "C:\\"
        return True
    anchor = p.anchor               # "C:\\" / "/" / "\\\\server\\share\\"
    try:
        return p == Path(anchor) or str(p) in (anchor, anchor.rstrip("\\/"))
    except Exception:
        return False


def _is_home_dir(p: Path) -> bool:
    try:
        return p == Path.home().resolve()
    except OSError:
        return False


def dangerous_reason(home: Path | str) -> str | None:
    """这个路径为什么不能当记忆库？返回中文原因，安全则返回 None。"""
    raw = _expand(home)
    r = _resolved(home)
    if _is_drive_root(r):
        return "盘符根目录不能当记忆库（会把整盘的文件当成自己的）"
    if _is_home_dir(r):
        return "用户主目录本体不能当记忆库（restore --exact 会清空整个用户目录）"
    low = str(r).lower().replace("/", "\\") if sys.platform == "win32" else str(r).lower()
    # LS-001（v5.71）：修复 POSIX 危险路径子目录绕过！
    # 旧写法在所有平台都追加 "\\" 做前缀分隔——POSIX 路径分隔符是 "/"，
    # `/etc/passwd`、`/usr/share/x` 等子目录永远匹配不上前缀，整个系统目录树
    # 在 Linux/macOS 上漏判。分隔符必须跟随平台。
    _sep = "\\" if sys.platform == "win32" else "/"
    for pref in _SYSTEM_PREFIXES:
        if low == pref or low.startswith(pref.rstrip("\\/") + _sep):
            return f"系统目录不能当记忆库：{raw}"
    # 所有用户的父目录（C:\Users 本身）
    try:
        if r.name.lower() == "users" and r.parent == Path(r.anchor):
            return "用户根目录（所有账户的父目录）不能当记忆库"
    except OSError:
        pass
    # 用户库文件夹及其内部：~/Documents、~/Desktop/brain-memory …
    # 按「相对主目录的第一段」比，且**不区分大小写**：
    #   - Windows 的路径比较本来就不区分大小写，旧写法 `r == user_home / name` 在那边没问题；
    #   - 但 POSIX 区分大小写，而 macOS 的真实目录名是 ~/Documents、Linux 上也常是大写 D，
    #     旧写法只认全小写名 → 整个用户库文件夹在 Linux/macOS 上漏判（v3.48 的 CI 红）。
    # 这条规则是"别把记忆库放在会被整片清理的地方"，大小写只是写法，不该影响判定。
    try:
        user_home = Path.home().resolve()
    except OSError:
        user_home = Path.home()
    try:
        rel_parts = r.relative_to(user_home).parts
    except ValueError:
        rel_parts = ()
    if rel_parts and rel_parts[0].lower() in LIBRARY_FOLDER_NAMES:
        return (f"路径落在用户库文件夹「{rel_parts[0]}」里 —— 这类目录最容易被清理、"
                f"重装或误删整片带走，备份也会跟着一起没")
    return None


def assert_safe_home(home: Path | str, action: str = "使用") -> None:
    """危险路径直接抛异常；`BRAIN_MEMORY_ALLOW_UNSAFE_HOME=1` 可强行越过。

    越过时会往 stderr 打一行醒目的警告 —— 允许，但不装作没发生。
    """
    reason = dangerous_reason(home)
    if not reason:
        return
    if os.environ.get("BRAIN_MEMORY_ALLOW_UNSAFE_HOME") == "1":
        print(f"[警告] {action}记忆库的路径选择不安全：{reason}\n"
              f"       已按 BRAIN_MEMORY_ALLOW_UNSAFE_HOME=1 强制继续，风险自负。",
              file=sys.stderr)
        return
    raise UnsafeHomeError(
        f"拒绝{action}记忆库：{reason}\n"
        f"       路径：{_expand(home)}\n"
        f"       换一个独立目录，例如：{_suggest_safe_home()}\n"
        f"       （万不得已要强行使用，设 BRAIN_MEMORY_ALLOW_UNSAFE_HOME=1）"
    )


def _suggest_safe_home() -> str:
    return str(Path.home() / ".brain-memory")


def is_managed_home(home: Path | str) -> bool:
    """目录里有没有灵枢的标记文件 —— 有才敢对它做整库删除。"""
    r = _resolved(home)
    try:
        return any((r / name).exists() for name in MARKER_FILES)
    except OSError:
        return False


def assert_managed_home(home: Path | str) -> None:
    """整库删除前的第二道闸：不像灵枢库就拒绝。"""
    if is_managed_home(home):
        return
    raise UnsafeHomeError(
        f"拒绝整库删除：{_expand(home)} 里找不到任何灵枢标记文件"
        f"（{ '、'.join(MARKER_FILES) }）。\n"
        f"       目录不像记忆库时，清空它只会毁掉别的数据。"
    )


def is_managed_relpath(rel: Path | str) -> bool:
    """rel 是相对记忆库根的路径：这个路径归灵枢管吗？

    True = 可删可覆盖；False = 用户自己放进去的东西，任何“清空/恢复”都不许碰。
    """
    rel = Path(rel)
    parts = rel.parts
    if not parts:
        return False
    # 灵枢自己的临时件与锁文件
    name = parts[-1]
    if name.startswith(".restore-tmp-") or name == ".write-probe":
        return True
    if name.endswith((".lock", ".tmp")):
        return True
    if len(parts) == 1:
        return name in MANAGED_TOP_FILES or name in MANAGED_TOP_DIRS
    return parts[0] in MANAGED_TOP_DIRS


def same_volume(a: Path | str, b: Path | str) -> bool:
    """两个路径是不是同一块卷（Windows 按盘符，POSIX 按 st_dev）。"""
    try:
        ra, rb = _resolved(a), _resolved(b)
    except OSError:
        return True
    if sys.platform == "win32":
        return (ra.drive or "").lower() == (rb.drive or "").lower()
    try:
        return ra.stat().st_dev == rb.stat().st_dev
    except OSError:
        return True


def _windows_drives() -> list[Path]:
    drives = []
    for letter in string.ascii_uppercase:
        root = Path(f"{letter}:\\")
        try:
            if root.exists():
                drives.append(root)
        except OSError:
            continue
    return drives


def backup_dir_candidates(home: Path | str) -> list[Path]:
    """备份目录候选，**跨卷优先**。

    顺序：别卷根 → 记忆库同级盘上的固定名 → 记忆库内部（最后兜底）。
    刻意不再用 ~/Documents 和 ~/Desktop：那正是会被整片清掉的地方。
    """
    home = _expand(home)
    # 2026-12-16：显式覆盖 + 临时 home 隔离
    # ① BRAIN_BACKUP_DIR：测试/运维可把备份指到指定目录（最高优先）
    # ② home 位于系统临时目录时，一律落在 home/backups——防止测试产物写进真实
    #    备份盘（曾实测 8 个「0 条目」空备份污染 D:\brain-memory-backups，
    #    还会顺带触发保留策略误删真备份）
    forced = (os.environ.get("BRAIN_BACKUP_DIR") or "").strip()
    if forced:
        return [Path(forced)]
    # 2026-12-16：面板「备份位置」设置（config.json 的 backup_dir）优先于自动选址
    try:
        import json as _json
        _cfg = _json.loads((home / "config.json").read_text(encoding="utf-8"))
        _bd = str(_cfg.get("backup_dir") or "").strip()
        if _bd:
            return [Path(_bd)]
    except Exception:
        pass
    try:
        import tempfile as _tf
        _tmp = Path(_tf.gettempdir()).resolve()
        # Windows 8.3 短名（ADMINI~1）与长名（Administrator）必须规范化后再比，
        # 否则同一个目录会被判成两个不同路径，隔离失效（实测踩过）
        _home_r = Path(home).resolve()
        if _tmp == _home_r or _tmp in _home_r.parents:
            return [home / "backups"]
    except Exception:
        pass

    out: list[Path] = []
    if sys.platform == "win32":
        for root in _windows_drives():
            if same_volume(root, home):
                continue
            out.append(root / "brain-memory-backups")
    else:
        for root in (Path("/mnt"), Path("/media"), Path("/Volumes")):
            if root.is_dir():
                for child in sorted(root.iterdir()):
                    if child.is_dir() and not same_volume(child, home):
                        out.append(child / "brain-memory-backups")
    out.append(home / "backups")
    seen: set[str] = set()
    uniq: list[Path] = []
    for p in out:
        key = str(p).lower()
        if key not in seen:
            seen.add(key)
            uniq.append(p)
    return uniq


def pick_backup_dir(home: Path | str) -> Path:
    """挑一个能建的备份目录并 mkdir；全都建不了就退回 `<home>/backups`。

    返回的目录保证**已经存在且可写**（除极端情况）。
    """
    import core  # LS3-247: 惰性导入（避免 core<->safety 循环导入）
    home = _expand(home)
    for cand in backup_dir_candidates(home):
        try:
            cand.mkdir(parents=True, exist_ok=True)
            probe = cand / ".write-probe"
            probe.write_text("ok", encoding="ascii")
            probe.unlink()
            return cand
        except Exception as _e:
            core.log_event("safety", f"静默异常: {_e}", level="warn")  # LS3-OBS
            continue
    fallback = home / "backups"
    try:
        fallback.mkdir(parents=True, exist_ok=True)
    except Exception as _e:
        core.log_event("safety", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    return fallback


# ---------------------------------------------------------------------------
# 破坏性操作的统一确认（v3.52）
#
# 之前 restore 自己写了一套 input() 询问、purge 用 --confirm 令牌，两套规则并存：
# 同一种"会覆盖/删除数据"的操作，在不同命令上要求不同的确认方式，用户和宿主都难记。
# 现在统一走 confirm_destructive()：
#
#   1. **先打印影响面**（动哪个目录、会不会删备份之后新增的文件），无论是否交互；
#   2. `--yes` → 直接放行（脚本/宿主/CI 用）；
#   3. 不是终端（管道、AI 调用、计划任务）→ **拒绝**，并说清必须加 --yes；
#   4. 是终端 → 问 y/N，默认 N。
#
# 例外：`backup` 不加口令时只**提示**不拦截——它不销毁数据，只是生成明文 zip；
# 且 restore 前的自动备份传 assume_yes=True，不能被这条规则挡住。
# ---------------------------------------------------------------------------


def is_interactive() -> bool:
    """当前 stdin 是不是终端。宿主/AI 调用、管道、计划任务里通常是 False。"""
    try:
        return bool(sys.stdin is not None and sys.stdin.isatty())
    except Exception:
        return False


def require_token(action: str, given: str, expected: str, *, hint: str = "") -> None:
    """破坏性操作的一次性确认码校验（与 confirm_destructive 同属 safety 的一套原语）。

    为什么不并进 y/N：这类操作要能被**程序 / AI 调用时强制显式写下指纹**，
    而那种场合 stdin 不是终端，交互提示根本不会出现。
    这样说清分工，比"两套逻辑各写各的"更难出错：
      · confirm_destructive —— 有终端时的人机确认（--yes 或 y）
      · require_token       —— 任何场合都必须匹配的指纹

    不匹配抛 ValueError（调用方负责转成退出码）。
    """
    if not expected:
        raise ValueError(f"[{action}] 缺少确认码基准（内部错误）")
    if not given or str(given) != str(expected):
        msg = (f"[{action}] 需显式确认：确认码不匹配"
               f"（应为目标 id 的前 {len(str(expected))} 位）")
        if hint:
            msg += f"。{hint}"
        raise ValueError(msg)


def confirm_destructive(action: str, impact: str | list[str], *,
                        assume_yes: bool = False,
                        hint: str = "",
                        stream=None,
                        token: str = "",
                        expect_token: str = "") -> bool:
    """破坏性操作的统一确认。返回 True＝可以继续，False＝调用方应中止（或被取消）。

    参数：
        action   ：操作名，如 "恢复"、"生成明文备份"、"物理删除记忆"
        impact   ：影响面清单（一条字符串或字符串列表），会逐行打印
        assume_yes：对应 `--yes`；True 时跳过询问（但仍打印影响面）
        hint     ：拒绝/取消时给用户的下一步建议（可选）
        stream   ：影响面输出位置，默认 stdout（测试可传 io.StringIO）
    """
    out = stream if stream is not None else sys.stdout
    lines = [impact] if isinstance(impact, str) else list(impact)
    print(f"[{action}] 影响面：", file=out)
    for line in lines:
        print(f"  - {line}", file=out)

    # 指纹校验放在最前：设了 expect_token 就必须匹配，--yes 也绕不过。
    # 这样"确认码"与"影响面提示"是同一处代码，不会出现某个入口忘了校验。
    if expect_token:
        require_token(action, token, expect_token, hint=hint)

    if assume_yes:
        print(f"[{action}] 已通过 --yes 确认。", file=out)
        if hint:
            print(f"        {hint}", file=out)
        return True

    if not is_interactive():
        print(f"[错误] 非交互环境下{action}会改动或覆盖数据，必须显式加 --yes 确认。",
              file=sys.stderr)
        if hint:
            print(f"        {hint}", file=sys.stderr)
        return False

    try:
        ans = input(f"确认执行{action}？[y/N] ")
    except (EOFError, KeyboardInterrupt):
        ans = ""
    if ans.strip().lower() in ("y", "yes"):
        return True
    print("已取消。", file=out)
    if hint:
        print(f"        {hint}", file=out)
    return False


# ---------------------------------------------------------------- 六期（6.13.1）
# LS4-021：好奇心驱动的"不可逆操作"防护。
# 依据（小猫测试）：好奇心过重会"不听劝阻去做一些具有危害性的事情"。
# 这不是体验问题，是安全缺口：purge/restore/覆盖写在好奇探索中被触发，
# 可能造成真实数据损失。这里提供统一判据 + 提示文案。

_IRREVERSIBLE_ACTIONS = {
    "purge": "物理删除记忆（不可恢复）",
    "restore": "从备份恢复（会覆盖当前库）",
    "truncate": "清空文件内容",
    "wipe": "清空记忆库",
    "delete": "删除文件",
    "overwrite": "覆盖写入已有文件",
}

# 判定用的关键词（命令/参数名）
_IRREVERSIBLE_CUES = ("purge", "restore", "truncate", "wipe", "rmtree", "unlink",
                      "rm -", "del ", "--force", "cleanup-retired", "overwrite")


def irreversible_guard(action: str, target: str = "",
                       reason: str = "") -> dict:
    """在好奇驱动/自动探索触发不可逆操作前调用。
    返回 {"block": bool, "level": str, "line": str}

    · level="irreversible"：明确不可逆，必须用户显式确认
    · level="caution"：可能不可逆，先列后果
    · level="ok"：无需干预
    """
    act = str(action or "").strip().lower()
    desc = _IRREVERSIBLE_ACTIONS.get(act)
    if not desc:
        # 从提示或目标里猜
        joined = (act + " " + str(target or "")).lower()
        for cue in _IRREVERSIBLE_CUES:
            if cue in joined:
                desc = "可能不可逆的操作（命中关键词 {}）".format(cue)
                break
    if not desc:
        return {"block": False, "level": "ok", "line": ""}

    line = ("[动手前停一下] 这次要动的是「{}」{}——不可逆或难以回滚。"
            "先回答两个问题，再动手：\n"
            "  1) 最坏后果是什么？\n"
            "  2) 能回滚吗？如果不能，先做一份可恢复的快照。").format(
                desc, ("（目标：{}）".format(str(target)[:60]) if target else ""))
    if reason:
        line += "\n  触发原因：{}".format(str(reason)[:100])
    # 好奇心驱动 + 不可逆 = 需要显式确认
    level = "irreversible" if act in ("purge", "wipe", "truncate", "restore") else "caution"
    return {"block": level == "irreversible", "level": level, "line": line,
            "action": act, "target": str(target)[:120]}
