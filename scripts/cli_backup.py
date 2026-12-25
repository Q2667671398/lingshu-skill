# -*- coding: utf-8 -*-
"""灵枢 CLI · 备份/恢复子命令实现（v6.40.0 从 cli.py 拆出，LS3-190 续步）。

搬移来源：cli.py 的 10 个函数（_default_backup_dir / vault 加解密 / zip 校验 /
备份演练 / cmd_backup / cmd_restore）。函数体**一字未改**——只搬位置。
cli.py 末尾 `from cli_backup import *` 回灌，_main 的分发调用面完全不变。

为什么先搬这一组：备份/恢复是**内聚最完整**的一块（只用 vault 加解密 + zip +
文件系统），不碰记忆库的读写路径，也不在 _main 的巨型分支链里。风险最低。

依赖约定（与 cli_memory.py 一致）：
  · 主体依赖走 `from core import *`（含 HOME/atomic_json/now_ts 等）；
  · cli.py 自己的模块级常量/辅助通过 `_cli(name)` 延迟取——禁止导入期 import cli（会成环）。
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import io
import io as _io
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

from core import *  # noqa: F401,F403

# star-import 不会带下划线名字，必须显式列进 __all__（本项目踩过的坑）
__all__ = [
    "_default_backup_dir", "_vault_keys", "_vault_crypt", "_vault_encrypt",
    "_vault_decrypt", "_open_backup_zip", "_latest_valid_backup", "_backup_drill",
    "cmd_backup", "cmd_restore",
]



def _cli(name):
    """从 cli 模块取它自己的模块级常量/辅助（调用期解析，避免导入成环）。

    v6.41.0 修（日志里 14 次假警报的根因）：
    原来直接 `sys.modules["cli"]` —— **cli 还没加载时抛 KeyError**。
    而调用点全在备份流程里，外层 `except` 一吞，`intact` 就变成 False
    → 日志报"testzip 校验失败，坏包已删除" → **把完全正常的备份包删掉**。
    实测证据：包本身 6.54 MB / 664 条目 / testzip=None（完好），却被判坏包。
    现在按三级降级：cli → core → 全局名，任何一级找到就返回，不再抛。
    """
    import sys as _s

    # ① 首选 cli（正常运行时它在）
    _m = _s.modules.get("cli")
    if _m is not None and hasattr(_m, name):
        return getattr(_m, name)

    # ② 回落 core（这些常量本来就定义在 core，cli 只是转出来）
    _core = _s.modules.get("core")
    if _core is not None and hasattr(_core, name):
        return getattr(_core, name)
    try:
        import core as _c2  # noqa: F401
        if hasattr(_c2, name):
            return getattr(_c2, name)
    except Exception:
        pass

    # ③ 最后看本模块全局（本文件自己也有同名常量）
    if name in globals():
        return globals()[name]

    raise AttributeError("_cli: 取不到 %r（cli/core/本模块都没有）" % name)


# v6.41.0：本文件自带的常量兜底。
# `_VAULT_MAGIC` 原本只定义在 cli.py（cli.py:83 = b"LSVAULT1"），
# 而 cli_backup 的所有函数都要用它。原来靠 `_vault_magic()` 运行期去
# sys.modules["cli"] 里取——**cli 没加载时必然失败**，异常被外层 except 吞掉后
# 备份被误判成坏包删掉（日志里 14 次 "testzip 校验失败" 全是这么来的）。
# 现在这里是权威定义，_cli 首选查 cli 保持兼容，取不到就用本值。
_VAULT_MAGIC_FALLBACK = b"LSVAULT1"


def _vault_magic() -> bytes:
    """取加密备份魔数：优先 cli 的（保持单一来源），回落到本文件常量。"""
    import sys as _s
    _m = _s.modules.get("cli")
    if _m is not None:
        v = getattr(_m, "_VAULT_MAGIC", None)
        if isinstance(v, (bytes, bytearray)):
            return bytes(v)
    return _VAULT_MAGIC_FALLBACK


# 注：不要用模块级 __getattr__（PEP 562）做延迟解析——它只对外部访问生效，
# 模块内部直接引用 _EXCLUDE_DIR_PARTS 时不会触发，实测反而在导入期炸出
# NameError: _DEFERRED。正确做法是各函数体内显式 `X = _cli("X")`（见下）。


# ---------------------------------------------------------------- 记录数口径
# LS3-263（v6.41.29）：**备份清单与 restore 输出必须同一套文件清单**。
#
# 症状：restore 打完只报「合计 5 条」，而 zip 里 _backup_manifest.json 的
# total_records 是 13 —— 用户看到"备份 13 条怎么只恢复 5 条"，以为丢数据。
# 根因：两处口径不同。manifest 数 7 个主文件 + 两类归档分片，restore 只数
# 4 个主文件（hippocampus/cortex/dust/archive），knowledge/notes/emotions
# 与 self_model_archive_*.jsonl / audit_archive_*.jsonl 全部漏掉。
#
# 现在两边共用下面这一套常量与 record_counts()：口径改一处两边同步。
REC_COUNT_MAIN_FILES = ("hippocampus.jsonl", "cortex.jsonl", "dust.jsonl",
                        "archive.jsonl", "knowledge.jsonl", "notes.jsonl",
                        "emotions.jsonl")
# 归档分片都在 HOME 根目录（persona.py / core.py 的 glob 口径一致）
REC_COUNT_ARCHIVE_PATTERNS = ("self_model_archive_*.jsonl", "audit_archive_*.jsonl")


def _count_jsonl_lines(path: Path) -> int:
    """数非空行；读不出来返回 -1（与 manifest 的既有约定一致）。"""
    try:
        with path.open(encoding="utf-8", errors="replace") as fh:
            return sum(1 for ln in fh if ln.strip())
    except OSError:
        return -1


def record_counts(home=None):
    """统计记忆库记录数，返回 ``(counts, main_names, shard_names)``。

    口径 = ``_backup_manifest.json`` 的 ``counts``：7 个主文件
    （``REC_COUNT_MAIN_FILES``）+ 两类归档分片（``REC_COUNT_ARCHIVE_PATTERNS``）。

    · ``counts`` 只收录**实际存在**的文件（name → 非空行数，读故障记 -1）；
    · ``main_names`` / ``shard_names`` 是命中的文件名列表，供输出注明分母
      （例如「合计 13 条（7 主文件 + 2 归档分片）」）。
    """
    base = Path(home) if home is not None else Path(HOME)
    counts: dict[str, int] = {}
    mains: list[str] = []
    shards: list[str] = []
    for name in REC_COUNT_MAIN_FILES:
        f = base / name
        if f.is_file():
            counts[name] = _count_jsonl_lines(f)
            mains.append(name)
    for pat in REC_COUNT_ARCHIVE_PATTERNS:
        try:
            found = sorted(base.glob(pat))
        except OSError:
            found = []
        for af in found:
            if not af.is_file():
                continue
            counts[af.name] = _count_jsonl_lines(af)
            shards.append(af.name)
    return counts, mains, shards


def _default_backup_dir() -> Path:
    """备份默认位置：显式环境变量 > **跨卷目录** > 记忆库内部 backups。

    旧默认是 `~/Documents/brain-memory-backups`，后来真出了事：用户的
    Documents 被整片清空，备份跟着一起没了，等于没备份。所以现在刻意避开
    桌面/文档这类用户内容目录，优先挑一块与记忆库**不同卷**的盘——
    同卷备份只是同一个炸弹上的第二个引信。

    BRAIN_MEMORY_BACKUP_DIR 显式指定时只认它；建不出来就明确报警并退回默认选址。
    """
    env_dir = os.environ.get("BRAIN_MEMORY_BACKUP_DIR", "").strip()
    if env_dir:
        d = Path(env_dir).expanduser()
        try:
            d.mkdir(parents=True, exist_ok=True)
            return d
        except Exception as exc:
            print(f"[警告] BRAIN_MEMORY_BACKUP_DIR 不可用：{d}（{exc}），改用默认选址",
                  file=sys.stderr)
    return safety.pick_backup_dir(HOME)




def _vault_keys(password: str, salt: bytes) -> tuple:
    _VAULT_KDF_ROUNDS = _cli("_VAULT_KDF_ROUNDS")

    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt,
                              _VAULT_KDF_ROUNDS, dklen=64)
    return key[:32], key[32:]




def _vault_crypt(key_enc: bytes, nonce: bytes, data: bytes) -> bytes:
    # 注：本函数只做异或流加密，不用 _VAULT_MAGIC。
    # 原来这里有一行 `_VAULT_MAGIC = _vault_magic()` 是死代码，
    # 却会在 cli 未加载时抛 KeyError（v6.41.0 已删）。
    out = bytearray(len(data))
    pos = counter = 0
    while pos < len(data):
        stream = hmac.new(key_enc, nonce + counter.to_bytes(8, "big"),
                          hashlib.sha256).digest()
        chunk = data[pos:pos + 32]
        out[pos:pos + len(chunk)] = bytes(a ^ b for a, b in zip(chunk, stream))
        pos += len(chunk)
        counter += 1
    return bytes(out)




def _vault_encrypt(data: bytes, password: str) -> bytes:
    # v6.40.4：搬进本文件后必须显式绑定 cli 的常量（本函数没有 docstring，
    # 上次按 docstring 定位的补丁脚本没能插进来，扫描器复查才发现还没绑上）。
    _VAULT_MAGIC = _vault_magic()
    salt, nonce = os.urandom(16), os.urandom(16)
    key_enc, key_mac = _vault_keys(password, salt)
    ct = _vault_crypt(key_enc, nonce, data)
    header = _VAULT_MAGIC + salt + nonce
    return header + ct + hmac.new(key_mac, header + ct, hashlib.sha256).digest()




def _vault_decrypt(blob: bytes, password: str) -> bytes:
    _VAULT_MAGIC = _vault_magic()   # v6.40.4：同上，必须显式绑定
    if not blob.startswith(_VAULT_MAGIC) or len(blob) < 8 + 32 + 32:
        raise ValueError("不是灵枢加密备份（或文件已损坏）")
    salt, nonce = blob[8:24], blob[24:40]
    key_enc, key_mac = _vault_keys(password, salt)
    expect = hmac.new(key_mac, blob[:-32], hashlib.sha256).digest()
    if not hmac.compare_digest(expect, blob[-32:]):
        raise ValueError("口令错误或备份已被篡改")
    return _vault_crypt(key_enc, nonce, blob[40:-32])




def _open_backup_zip(zp: Path, password: str | None):
    """打开备份 zip：加密备份（magic 头或 .enc 后缀）先用口令解密到内存再开。"""
    _VAULT_MAGIC = _vault_magic()
    # v6.40.4 修：**必须在这里绑 _VAULT_MAGIC**。
    # 上次把本函数搬进本文件时，只给 cmd_backup/cmd_restore/_vault_keys/_vault_crypt
    # 加了 _cli() 绑定，漏了这里。后果很严重而且极难查：
    #   cmd_backup 写完包 → testzip 前调本函数 → NameError → 被外层 except 吞掉
    #   → intact=False → 误报"testzip 校验失败"并**删掉完全正常的备份包**。
    # 实测：包本身 6.54 MB / 664 条目 / testzip=None（完好），却被判定为坏包删掉。
    # 日志里那 11 次 "backup testzip 校验失败" 全部是这个假警报，不是真的坏包。
    _VAULT_MAGIC = _vault_magic()
    blob_head = zp.read_bytes()[:len(_VAULT_MAGIC)]
    if blob_head == _VAULT_MAGIC or zp.name.endswith(".enc"):
        if not password:
            raise ValueError("这是加密备份，恢复需加 --password")
        return zipfile.ZipFile(io.BytesIO(_vault_decrypt(zp.read_bytes(), password)))
    return zipfile.ZipFile(zp)




def _latest_valid_backup(bad_path: Path, password: str | None = None) -> Path | None:
    """v3.02 #6 & LS-025（v5.60）：坏包回退——在坏包同目录找最近一份 testzip 通过的备份。
    支持将当前 password 传入，当损坏的新包出现时，能够正确解开并校验历史加密备份包（.zip.enc）。
    """
    try:
        cands = sorted(bad_path.parent.glob("brain-memory_*.zip*"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
    except Exception:
        return None
    for p in cands:
        if p == bad_path:
            continue
        if not p.is_file():
            continue
        try:
            with _open_backup_zip(p, password) as zf:
                if zf.testzip() is None:
                    return p
        except Exception as _e:
            log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
            continue
    return None




def _backup_drill(zip_path: Path, password: str | None,
                  expect_persona: bool | None = None) -> bool:
    """v3.02 #7：备份抽样恢复演练。

    从备份包抽关键文件解到临时目录验证：JSON 可 parse / jsonl 行数非 0。
    persona.json 是底线（丢了就是灾难），缺一个即 False；
    jsonl 层文件缺了不算失败——刚 init 的空库还没写过记忆，属正常形态，
    但只要在包里就必须内容非空。
    任何异常按演练失败处理但不抛——演练本身绝不能让备份命令崩溃。

    LS3-260（v6.41.28）：`expect_persona` 让"空库"不再假警报。
    `restore` 到空目录时会先给现状（空 home）自动打一份安全备份——那份包
    本来就没有 persona.json（从没 init 过），演练却按"persona.json 必在"
    判定失败 → 打印「备份抽样演练未通过」，把一次正常的安全备份说成坏包。
    现在默认按**当前库是否真有 persona.json** 推断这个前提；真正有 persona
    却丢了它（真故障）仍然判失败。
    """
    if expect_persona is None:
        try:
            expect_persona = (HOME / "persona.json").is_file()
        except OSError:
            expect_persona = True
    must_have = ("persona.json",) if expect_persona else ()
    check = list(must_have) + ["hippocampus.jsonl", "config.json"]
    # LS2-082（v5.86）：演练抽检扩展到 archive.jsonl——归档层首行 JSON 有效性
    check.append("archive.jsonl")
    try:
        with _open_backup_zip(zip_path, password) as zf:
            names = set(zf.namelist())
            missing = [x for x in must_have if x not in names]
            if missing:
                log_event("backup", f"演练失败：关键文件未入包 {missing}", level="warn")
                return False
            tmp = Path(__import__("tempfile").mkdtemp(prefix="lingshu-drill-"))
            try:
                for name in check:
                    if name not in names:
                        continue
                    data = zf.read(name)
                    if name.endswith(".json"):
                        json.loads(data.decode("utf-8-sig"))
                    else:  # jsonl：行数非 0
                        _lines = [l for l in data.decode("utf-8", "replace").splitlines() if l.strip()]
                        if not _lines:
                            log_event("backup", f"演练失败：{name} 为空", level="warn")
                            return False
                        # LS2-082：archive.jsonl 若存在且含元数据首行，校验其 schema 可解析
                        if name == "archive.jsonl":
                            _first = json.loads(_lines[0])
                            if not isinstance(_first, dict):
                                log_event("backup", "演练失败：archive.jsonl 首行不是 JSON 对象", level="warn")
                                return False
                return True
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
    except Exception as exc:
        log_event("backup", f"演练异常：{exc}", level="warn")
        return False




def cmd_backup(target: str | None = None, keep: int = 20, password: str | None = None,

               assume_yes: bool = False, note: str = "") -> int:
    """把整个记忆库打成 zip。保留最近 keep 份，旧的自动修剪。

    无口令备份是明文 zip（含全部记忆原文），交互环境下需显式确认；
    restore 前的自动备份、--yes / 非交互脚本传 assume_yes=True 跳过确认。
    """
    _EXCLUDE_DIR_PARTS = _cli("_EXCLUDE_DIR_PARTS")
    _VAULT_KDF_ROUNDS = _cli("_VAULT_KDF_ROUNDS")
    _VAULT_MAGIC = _vault_magic()
    _is_sensitive_file = _cli("_is_sensitive_file")
    _sanitize_config_json = _cli("_sanitize_config_json")
    # LS-002（v5.60）：给备份补上 HOME 安全护栏！
    # 严禁将盘符根、用户主目录、桌面/文档等危险目标当作 HOME 进行打包遍历。
    try:
        safety.assert_safe_home(HOME, action="备份")
    except (ValueError, safety.UnsafeHomeError) as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1
    if not HOME.exists():
        print(f"[错误] 记忆库还不存在：{HOME}（先运行 init）", file=sys.stderr)
        return 1
    if not password and not assume_yes:
        # 明文备份会扩大泄露面（备份文件与明文数据同盘甚至可能更分散）：显式确认
        if sys.stdin and sys.stdin.isatty():
            try:
                ans = input("本次备份不加口令，将生成含全部记忆原文的明文 zip。继续？[y/N] ")
            except EOFError:
                # **无法确认**（没有输入可读）≠ 用户说不。以前一律 return 0，
                # 于是自动化忘了 --yes 时会静默什么都不做却报成功（实测：按小时备份
                # 空转、state 照样推进）。这里必须报错退出，让调用方看得见。
                print("[错误] 无法确认（当前环境读不到输入）：请显式加 --yes，"
                      "或加 --password <口令> 生成加密备份。", file=sys.stderr)
                return 3
            except KeyboardInterrupt:
                print("已取消。加 --password <口令> 可生成加密备份（.zip.enc）。")
                return 0
            if ans.strip().lower() not in ("y", "yes"):
                print("已取消。加 --password <口令> 可生成加密备份（.zip.enc）。")
                return 0
    # LS2-085（v5.86）：备份前磁盘剩余空间预检——<500MB 时提前友好报错，
    # 杜绝因空间耗尽产出半截坏包（坏包会污染备份目录且浪费一次全库遍历）。
    try:
        import shutil as _sh
        _probe_dir = Path(target).expanduser() if target else _default_backup_dir()
        _probe_dir.mkdir(parents=True, exist_ok=True)
        _free = _sh.disk_usage(_probe_dir).free
        if _free < 500 * 1024 * 1024:
            print(f"[错误] 磁盘剩余空间不足（{_free / 1024 / 1024:.0f}MB < 500MB），"
                  f"备份已中止：请清理 {_probe_dir} 所在磁盘后重试。", file=sys.stderr)
            return 2
    except OSError as _de:
        log_event("backup", f"磁盘空间预检失败（不阻断备份）：{_de}", level="warn")

    out_dir = Path(target).expanduser() if target else _default_backup_dir()
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        print(f"[错误] 备份目录不可写：{out_dir}（{exc}）", file=sys.stderr)
        return 2
    # zip 名去重必须**原子**：`while zip_path.exists()` 是典型的 TOCTOU，
    # 两个备份并发跑会同时算出同一个文件名、互相覆盖（2026-11-29 压测实测：
    # 6 次备份全 rc=0，却只留下 4 个包）。用 os.open(O_EXCL) 把"检查+创建"合一步。
    zip_path = out_dir / f"brain-memory_{datetime.now().strftime('%Y%m%d_%H%M%S')}.zip"
    k = 1
    while True:
        try:
            _fd = os.open(zip_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(_fd)
            break
        except FileExistsError:
            k += 1
            zip_path = (out_dir
                        / f"brain-memory_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{k}.zip")
            continue
        except OSError as _e:
            print(f"[错误] 备份目录不可写：{out_dir}（{_e}）", file=sys.stderr)
            return 2
    n = 0
    skipped = 0
    vanished = 0
    try:
        # LS2-090（v5.92）：写缓冲 64KB→1MB，大库打包吞吐提升
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED,
                             compresslevel=6) as zf:
            # v6.35.4：清掉可能的旧密码，保证备份不加密。
            # 原写法 zf._file.passwd 用的是**私有属性**，Python 3.13 已移除
            # （实测每次备份都刷一条 "ZipFile object has no attribute '_file'" warn，
            # 7 天 25 条）。公开写法是 ZipFile.pwd；两种都试一遍兜底。
            for _attr in ("pwd", "_file"):
                try:
                    _t = getattr(zf, _attr, None)
                    if _t is None:
                        continue
                    if _attr == "pwd":
                        zf.pwd = None
                    else:
                        _t.passwd = None
                    break
                except Exception:
                    continue
            _bk_total = sum(1 for _x in HOME.rglob("*") if _x.is_file()) or 1
            _bk_i = 0
            for f in sorted(HOME.rglob("*")):
                # LS2-099（v5.90）：大库备份进度提示（每 500 个文件报一次）
                _bk_i += 1
                if _bk_i % 500 == 0:
                    # v6.41.0：分母 `_bk_total` 在递归遍历中会持续增长（先数到 3029，
                    # 继续走又发现更多文件），于是打出 "3500/3029（115%）"。
                    # 用 min() 夹住，并且百分比封顶 99（100% 留给"已备份"那行）。
                    print(f"  打包中 {_bk_i}/{_bk_total}"
                          f"（{min(99, _bk_i * 100 // max(1, _bk_total))}%）…")
                if f.is_dir() or "__pycache__" in f.parts:
                    continue
                if _EXCLUDE_DIR_PARTS & set(f.parts):
                    continue  # 见 _EXCLUDE_DIR_PARTS：回滚快照/归档/垃圾桶等内部目录
                if f.name.endswith(".tmp") or f.name == ".write-probe":
                    continue
                # 崩溃堆栈/诊断残留不属于记忆正文：留在 HOME 里供排查，但不进备份包
                #（实测备份包里混过 2 条 crash-*.log）。
                if f.name.startswith("crash-") and f.suffix == ".log":
                    continue
                # LS2-081（v5.88）：排除隐藏编辑器/IDE 本地配置（.vscode/.idea 等），
                # 开发者临时配置不进记忆备份包。
                if any(part in (".vscode", ".idea", ".cursor", ".trae", ".sublime")
                       for part in f.parts):
                    continue
                if f == zip_path:
                    continue  # 别把正在写的备份包自己打包进去（--out 指向记忆库自身时会踩到）
                # LS-013（v5.50）：阻止备份递归包含旧 .zip 及加密 .zip.enc 包！
                if "backups" in f.parts and (f.name.endswith(".zip") or f.name.endswith(".zip.enc")):
                    continue
                if _is_sensitive_file(f):
                    skipped += 1
                    continue  # 密钥/凭据不进备份包
                rel = f.relative_to(HOME).as_posix()
                # 单文件必须在自己的 try 里读：备份遍历 HOME 的同时，别的进程
                # （safety_net 修剪、dream、面板保存、cron 别的任务）会创建/移动/删除文件。
                # 实测 2026-11-29 08:23：备份 rglob 已列出 .safety 下某个快照，
                # 修剪恰好把该目录移进 .pruned → zf.write 抛 WinError 2
                # → **整个备份失败**（每 6 小时的备份全废）。一个文件消失不该毁掉整包。
                try:
                    if f.name == "config.json":
                        # config.json 里 panel.cloud 的 token 脱敏后再入包
                        data = _sanitize_config_json(f.read_bytes())
                        if not data:
                            skipped += 1
                            continue
                        zf.writestr(rel, data)
                    else:
                        zf.write(f, rel)
                    n += 1
                except OSError as exc:
                    # LS-015（v5.60）原逻辑：核心文件（cortex/hippo/persona/config）读故障就中止。
                    #
                    # v6.41.0 修（test_backup_robustness 长期失败的真因）：
                    # 原实现把 **「文件消失」和「文件读故障」混成一类**，于是 cortex.jsonl
                    # 在打包过程中被并发删掉/改名（FileNotFoundError）也会触发 raise，
                    # 整个备份标失败 rc=2 —— 而测试的意图恰恰是"单文件消失不该拖垮整包"。
                    # 这两件事该分开：
                    #   · FileNotFoundError = 文件不存在了 → **跳过**（它已不在库里，备份不含它是正确的）
                    #   · PermissionError / OSError(5/EIO) = 文件在但读不出来 → 核心文件才中止
                    #     （这类才是真故障：强行跳过会产出"看起来成功其实缺核心数据"的假备份）
                    _gone = isinstance(exc, FileNotFoundError) or getattr(exc, "errno", None) == 2
                    _is_critical = any(k in rel for k in ("cortex.jsonl", "hippocampus.jsonl", "persona.json", "config.json"))
                    if _is_critical and not _gone:
                        raise RuntimeError(f"备份核心记忆文件读取故障（已中止，不生成残缺包）：{rel} ({exc})") from exc
                    vanished += 1
                    if vanished == 1:
                        # v6.41.57：`.write-probe-*` 是 core.py 写的**临时写权限探针**
                        # （`HOME/.write-probe-<pid>-<ts>`），备份扫描期间被并发删掉属正常，
                        # 它不是用户数据。原来落 warn，日志里看着像故障（实测 1 条/次备份）。
                        # v6.41.64：`.lock` 锁文件并发窗口消失属正常（备份扫到锁
                        # 文件正被别的进程持有/轮换），不是数据故障，降 info 降噪。
                        _transient = any(_k in str(rel) for _k in
                                         ("handoffs", ".pruned", ".write-probe",
                                          ".restore-tmp-", ".syncing", ".lock"))
                        _lv = "info" if _transient else "warn"
                        log_event("backup",
                                  f"跳过 {rel}（并发写入/移动导致读不到）：{exc}",
                                  level=_lv)
            # 包内清单：把"这个包到底装了什么、有多少条"写进去，
            # 事后（以及面板恢复前）不必解包就能判断它是不是空壳。
            try:
                import json as _json
                # LS3-260（v6.41.28）：归档分片也要进统计（否则按年份裁出去的
                # self_model_archive_*.jsonl / audit_archive_*.jsonl 不进清单，
                # "总记录数"偏少，误以为备份不全）。
                # LS3-263（v6.41.29）：改走 record_counts()——**restore 打印用的是
                # 同一个函数**，两处口径从此不可能再漂移。
                _counts, _cnt_mains, _cnt_shards = record_counts(HOME)
                _ver = ""
                try:
                    for _ln in (HOME / "VERSION").read_text(encoding="utf-8").splitlines():
                        _ver = _ln.strip()
                        break
                except OSError:
                    pass
                zf.writestr("_backup_manifest.json", _json.dumps({
                    "created": datetime.now().isoformat(timespec="seconds"),
                    "files": n,
                    "counts": _counts,
                    "total_records": sum(v for v in _counts.values() if v > 0),
                    "version": _ver,
                    "home": str(HOME),
                }, ensure_ascii=False, indent=2))
            except Exception as exc:  # noqa: BLE001
                log_event("backup", f"包内清单写入失败（备份本身完好）：{exc}", level="warn")
    except Exception as exc:
        # 半截包留在原处 = 投毒：它会因为没有 .sha256 sidecar 而被一眼当成
        # "有效备份"，将来恢复时才发现是坏的。移入 .pruned/（不删除，且 .pruned
        # 已在 _EXCLUDE_DIR_PARTS 里，下次备份也不会把它打进去）。
        try:
            if zip_path.is_file():
                pruned = out_dir / ".pruned"
                pruned.mkdir(parents=True, exist_ok=True)
                zip_path.replace(pruned / f"{zip_path.name}.partial")
        except Exception as _e:
            log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        print(f"[错误] 备份失败：{exc}", file=sys.stderr)
        return 2
    if skipped:
        print(f"跳过 {skipped} 个敏感文件（密钥/凭据不进备份）")
    if vanished:
        print(f"跳过 {vanished} 个并发消失的文件（备份仍完整，见 lingshu.log）")
    # —— v3.02 #6：备份完整性自检 + sha256 sidecar ——
    # 写完立刻 testzip：防磁盘满/编码问题产出坏包却当成功；坏了删掉并报错。
    # .sha256 sidecar 让备份文件本身可被第三方对账（sha256sum -c）。
    # LS2-088（v5.89）：网络映射盘备份强制 fsync 落盘——跨网络驱动器的
    # write-behind 缓存在断网时丢数据，写完包后 flush 磁盘缓冲。
    try:
        _drive = zip_path.drive or ""
        if _drive and not _drive.startswith(("C:", "c:")):  # 非 C 盘视为可能网络盘
            # v6.33.13：**必须用可写句柄**。原来 `open(..., "rb")` 是只读句柄，
            # 在 Windows 上对只读 fd 调 os.fsync 会抛 EBADF →
            # 日志里那条 "fsync 落盘失败（不阻断备份）：[Errno 9] Bad file descriptor"。
            # 用 "rb+" 打开（存在即可写，不改内容），fsync 才真正落到设备。
            with open(zip_path, "rb+") as _f:
                _f.flush()
                os.fsync(_f.fileno())
            log_event("backup", f"网络盘备份已 fsync 落盘：{zip_path.name}")
    except OSError as _fe:
        log_event("backup", f"fsync 落盘失败（不阻断备份）：{_fe}", level="warn")
    intact = False
    try:
        with _open_backup_zip(zip_path, None) as zf:
            intact = zf.testzip() is None
    except Exception:
        intact = False
    if not intact:
        try:
            zip_path.unlink(missing_ok=True)
        except Exception as _e:
            log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        print("[错误] 备份包完整性校验失败（testzip 报坏/打不开），已删除坏包。"
              "请检查磁盘空间后重试。", file=sys.stderr)
        log_event("backup", "backup testzip 校验失败，坏包已删除", level="error")
        return 2
    # —— v3.02 #7：抽样恢复演练 ——
    # 抽最多 3 个关键文件解到临时目录验证：JSON 可 parse、行数非 0。
    # 关键件（persona.json/cortex.jsonl）没进包或解析失败 → 报 warn（下次注入/doctor 可见），
    # 不删备份：可解析说明当时的数据本身就有问题，删了更糟，人来裁决。
    drill_ok = _backup_drill(zip_path, password)
    if not drill_ok:
        print("[警告] 备份抽样演练未通过：包能打开，但关键文件缺失或解析失败。"
              "建议尽快重做一份备份并人工检查。", file=sys.stderr)
    if password:
        # LS-012（v5.60）：清理加密备份失败后的明文 ZIP！
        # 若加密过程抛出异常，明文 zip 绝不能遗留盘上，必须立即清理或隔离。
        try:
            enc_path = zip_path.with_name(zip_path.name + ".enc")
            enc_path.write_bytes(_vault_encrypt(zip_path.read_bytes(), password))
            zip_path.unlink(missing_ok=True)
            zip_path = enc_path
        except Exception as exc:
            try:
                zip_path.unlink(missing_ok=True)
            except Exception as _e:
                log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
            print(f"[错误] 备份加密失败，已清理明文包：{exc}", file=sys.stderr)
            return 2
    removed = 0
    # 分层保留（GFS，P11 #72）：小时内留最近 N 个、天内每天留 1 个、周内每周留 1 个，
    # 再叠加显式 keep（兼容旧行为）。既避免"只留 5 个"丢掉整周历史，也不会无限膨胀。
    # 只按**真备份文件**计数（P10 #69：glob 曾把 .sha256 也算进去）。
    try:
        # LS2-091（v5.86）：带 .rescue 标记的自救备份永不进入修剪候选
        _rescue_bases = {pr.name[:-len(".rescue")]
                         for pr in out_dir.glob("brain-memory_*.zip*.rescue")}
        existing = sorted(
            [p for p in out_dir.glob("brain-memory_*.zip*")
             if (p.name.endswith(".zip") or p.name.endswith(".zip.enc"))
             and p.name not in _rescue_bases],
            key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        existing = []
    if existing:
        try:
            cfg = load_config()
        except Exception:
            cfg = {}
        keep_h = int(cfg.get("backup_keep_hourly") or 0)
        keep_d = int(cfg.get("backup_keep_daily") or 0)
        keep_w = int(cfg.get("backup_keep_weekly") or 0)
        # ★ 各层各算"要保留哪些"，最后取**并集**（审计 cli.py:402）。
        #   原实现把 drop 当并集用：hourly 先 `drop.update(existing[keep_h:])`
        #   把第 keep_h 个之后全标废弃，daily/weekly 只能继续往 drop 里加、
        #   救不回来 → backup_keep_daily/weekly 完全失效，3 天前那份按天该留的
        #   备份照样被移进 .pruned。分层保留必须"任一层想留就留"。
        keep_set: set = set()
        # 语义分层（改错过一次，务必看清）：
        #   · **显式 keep>0 = 硬上限**：只保留最近 keep 个，GFS 三层不参与。
        #   · **keep<=0 = 交给 GFS**：三层各算保留集取并集，任一层想留就留。
        _explicit_keep = bool(keep and keep > 0)
        if _explicit_keep:
            keep_set.update(existing[:keep])
        elif keep_h > 0:
            keep_set.update(existing[:keep_h])          # 最近 N 个
        if not _explicit_keep and keep_d > 0:
            seen_days, kept_d = set(), 0
            for p in existing:
                day = datetime.fromtimestamp(p.stat().st_mtime).strftime("%Y%m%d")
                if day in seen_days:
                    continue
                seen_days.add(day)
                kept_d += 1
                if kept_d <= keep_d:
                    keep_set.add(p)                     # 每天的第一个
        if not _explicit_keep and keep_w > 0:
            seen_weeks, kept_w = set(), 0
            for p in existing:
                # LS2-083（v5.86）：跨年周数边界加固——"%G%V" 在跨年周（如 12-29 属
                # 下一年第 1 周）与 "%Y%W" 有歧义；改用 isocalendar() 显式取
                # (ISO year, ISO week) 元组，彻底消除跨年周的年份映射歧义。
                _iso = datetime.fromtimestamp(p.stat().st_mtime).isocalendar()
                wk = f"{_iso[0]}-W{_iso[1]:02d}"
                if wk in seen_weeks:
                    continue
                seen_weeks.add(wk)
                kept_w += 1
                if kept_w <= keep_w:
                    keep_set.add(p)                     # 每周的第一个
        # 最新那份永不删（否则备份完立刻把自己删了）
        keep_set.add(existing[0])
        drop = set(existing) - keep_set
        drop.discard(existing[0])
        # 修剪 = **移到 .pruned/**，不是删除（待办 L718 #2 + 用户"只移不删"规矩）。
        # 理由：备份策略误配（keep 设太小）时，被"修剪"的好备份还能从这里捞回来；
        # 直接 unlink 就真没了（此前已经因为修剪 bug 误删过真实备份）。
        # .pruned/ 不自动清理——由用户自己决定何时清空。
        pruned_dir = out_dir / ".pruned"
        for p in existing:
            if p not in drop:
                continue
            try:
                pruned_dir.mkdir(parents=True, exist_ok=True)
                dst = pruned_dir / p.name
                k = 1
                while dst.exists():
                    dst = pruned_dir / f"{p.stem}_{k}{p.suffix}"
                    k += 1
                p.replace(dst)
                side = p.with_name(p.name + ".sha256")
                if side.is_file():
                    side.replace(pruned_dir / (dst.name + ".sha256"))
                removed += 1
            except Exception as _e:
                log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
    size_mb = zip_path.stat().st_size / 1024 / 1024
    print(f"已备份 {n} 个文件 → {zip_path}（{size_mb:.1f} MB）{'（口令加密）' if password else ''}")
    # sha256 sidecar 在加密之后对最终产物计算（明文包会被 .enc 替换）
    try:
        import hashlib as _hl
        _sha = _hl.sha256(zip_path.read_bytes()).hexdigest()
        zip_path.with_name(zip_path.name + ".sha256").write_text(
            f"{_sha}  {zip_path.name}\n", encoding="ascii")
    except Exception as exc:
        log_event("backup", f"sha256 sidecar 写入失败（备份本身完好）：{exc}", level="warn")
        print(f"[警告] sha256 校验文件写入失败：{exc}", file=sys.stderr)
    if not password:
        print("[提示] 备份未加密，含全部记忆原文；加 --password 可生成加密备份。", file=sys.stderr)
    if removed:
        print(f"修剪旧备份 {removed} 个 → 已移入 {out_dir / '.pruned'}（未删除，可捞回；"
              f"分层保留：小时/天/周，最新一份永不删）")
    return 0


MAX_RESTORE_ENTRIES = 2000  # LS-014 (v5.60): 提高到 2000 项以对齐大库正常备份条目数，防大库恢复被拒
MAX_RESTORE_BYTES = 512 * 1024 * 1024  # 512 MB，防 zip 炸弹




def cmd_restore(zip_path: str, yes: bool = False, password: str | None = None,

                exact: bool = False) -> int:
    """从备份恢复记忆库。恢复前自动给现状打一份备份。

    默认合并语义：只覆盖 zip 内同名文件，备份之后新增的文件保留。
    exact=True 时先清空受管目录（backups/ 除外）再解包，真正回到备份时点。
    """
    _VAULT_KDF_ROUNDS = _cli("_VAULT_KDF_ROUNDS")
    _VAULT_MAGIC = _vault_magic()
    _is_sensitive_file = _cli("_is_sensitive_file")
    # LS-002（v5.60）：给恢复补上 HOME 安全护栏！
    # 严防 restore 向用户根目录、系统目录解压覆盖甚至在 exact 下清空整个盘符。
    try:
        safety.assert_safe_home(HOME, action="恢复")
    except (ValueError, safety.UnsafeHomeError) as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1
    zp = Path(zip_path).expanduser()
    # LS2-087（v5.88）：restore 支持 latest 别名——自动选择备份目录下
    # 最新一份带 .sha256 sidecar 或 mtime 最新的有效备份包。
    if zp.name.lower() == "latest" and not zp.exists():
        _cand_dir = zp.parent if zp.parent.name == "backups" else (HOME / "backups")
        _cands = [x for x in _cand_dir.glob("brain-memory_*.zip*")
                  if x.name.endswith((".zip", ".zip.enc"))]
        if _cands:
            zp = max(_cands, key=lambda x: x.stat().st_mtime)
            print(f"latest → {zp.name}")
    if not zp.exists():
        print(f"[错误] 找不到备份文件：{zp}", file=sys.stderr)
        return 1
    try:
        zf = _open_backup_zip(zp, password)
        # v3.02 #6：恢复前完整性校验——坏包绝不往库里写半截数据
        if zf.testzip() is not None:
            zf.close()
            bad = True
        else:
            bad = False
    except (ValueError, zipfile.BadZipFile) as exc:
        bad = True
        if isinstance(exc, ValueError):
            # LS2-084（v5.86）：加密包失败精准双重诊断——口令不匹配 vs 数据流损坏
            if "口令错误" in str(exc):
                print(f"[错误] 解密失败：口令不匹配（这条备份用了别的口令，或文件被篡改）。"
                      f"请核对口令后重试。", file=sys.stderr)
            elif "不是灵枢加密备份" in str(exc):
                print(f"[错误] 解密失败：文件头损坏（不是灵枢加密备份格式，"
                      f"或传输中被截断）。请换一份备份或重新传输。", file=sys.stderr)
            else:
                print(f"[错误] {exc}", file=sys.stderr)
    if bad:
        # v3.02 #6：坏包自动回退——尝试列表里最近一份通过校验的旧备份
        prev = _latest_valid_backup(zp, password)
        if prev:
            print(f"[错误] {zp.name} 是坏包，且发现上一份完好备份：{prev}",
                  file=sys.stderr)
            print(f"[提示] 请人工确认后改用：restore \"{prev}\"", file=sys.stderr)
        else:
            print("[错误] 该备份包损坏，且同目录找不到其他完好的备份。", file=sys.stderr)
        log_event("restore", f"restore 拒绝坏包：{zp.name}", level="error")
        return 2
    with zf:
        names = zf.namelist()
        illegal = [x for x in names
                   if x.startswith("/") or ".." in Path(x).parts or ":" in x]
        if illegal:
            print(f"[错误] 备份里包含非法路径，已拒绝：{illegal[:3]}", file=sys.stderr)
            return 1
        # 防 zip 炸弹：条目数、解压后总大小都要有上限
        if len(names) > MAX_RESTORE_ENTRIES:
            print(f"[错误] 备份条目过多（{len(names)} > {MAX_RESTORE_ENTRIES}），拒绝恢复", file=sys.stderr)
            return 1
        total_size = sum(i.file_size for i in zf.infolist() if not i.is_dir())
        if total_size > MAX_RESTORE_BYTES:
            print(f"[错误] 备份解压后过大（{total_size / 1024 / 1024:.0f} MB > {MAX_RESTORE_BYTES / 1024 / 1024:.0f} MB），拒绝恢复",
                  file=sys.stderr)
            return 1
        if not any(x in ("persona.json", "hippocampus.jsonl", "cortex.jsonl", "config.json") for x in names):
            print("[错误] 这不像灵枢的记忆备份（缺 persona.json / hippocampus.jsonl）", file=sys.stderr)
            return 1
        if not yes:
            # v3.52：统一走 safety.confirm_destructive —— 非交互必须 --yes，
            # 交互则先列影响面再问 y/N（默认 N）。
            extra = "（备份之后新增的文件会被删除）" if exact else "（备份之后新增的文件不会被删除）"
            impact = [f"把备份内容写回 {HOME}{extra}",
                      "恢复前会先在 <记忆库>/backups 里留一份现状备份",
                      "写入采用逐文件原子替换；中途失败可回滚"]
            if exact:
                impact.insert(0, "【--exact】先删除现有受管文件（认不出的文件保留）")
            hint = "脚本/宿主调用请加 --yes。"
            if exact:
                hint = "脚本/宿主调用请加 --yes；--exact 会删除受管文件。"
            if not safety.confirm_destructive("恢复", impact, hint=hint):
                return 1 if not safety.is_interactive() else 0
    if HOME.exists():
        # 恢复前先留现状备份；备份失败（如磁盘空间不足）必须中止恢复，避免既恢复失败又没有回滚点
        bk = cmd_backup(target=str(HOME / "backups"), keep=10, assume_yes=True)
        if bk != 0:
            print("[错误] 恢复前的现状备份失败（可能是磁盘空间不足或目录只读），已中止恢复。"
                  "请先清理磁盘空间或手工备份后重试。", file=sys.stderr)
            return 2
        # LS2-091（v5.86）：自救备份打 .rescue 标记——restore 前的这份现状备份
        # 是唯一的回滚点，必须永不被 GFS keep 修剪淘汰。GFS 修剪在发现
        # .rescue-named sidecar 时跳过对应备份包。
        try:
            for _rb in (HOME / "backups").glob("brain-memory_*.zip*"):
                if _rb.name.endswith(".rescue"):
                    continue
                _age = now_ts() - _rb.stat().st_mtime
                if _age < 120:   # 只给最近 2 分钟内的新备份打标（就是刚做的那份）
                    _rb.with_name(_rb.name + ".rescue").write_text(
                        f"restore 前自救备份（{datetime.now().isoformat(timespec='seconds')}）\n"
                        "此包是恢复操作的唯一回滚点，GFS 修剪永不淘汰。\n",
                        encoding="utf-8")
        except OSError:
            pass
    # 解压到临时目录，然后整包用 os.replace 原子替换——避免中途失败把目标文件写成半截。
    # 目录名带随机后缀：同秒并发恢复不会互撞；替换时逐文件持锁，
    # 防止与正在跑的面板/CLI 并发互相踩写（不再只锁 hippocampus/persona 两个文件）。
    tmp_dir = HOME / f".restore-tmp-{int(now_ts())}-{os.urandom(4).hex()}"
    _manifest_total = None   # 备份清单自报的记录数（LS3-263：与恢复后实测值对账）
    try:
        with _open_backup_zip(zp, password) as zf:
            tmp_dir.mkdir(parents=True, exist_ok=False)
            tmp_dir = tmp_dir.resolve()  # 8.3 短路径 HOME 下 resolve 会展开，逃逸判定两边必须同基准
            for info in zf.infolist():
                if info.is_dir():
                    continue
                rel = Path(info.filename)
                if rel.is_absolute() or ".." in rel.parts:
                    raise ValueError(f"备份里有非法路径：{info.filename}")
                # LS2-098（v5.88）：目录深渊防护——解压条目目录层级不得超过 12 层，
                # 防恶意构造超深嵌套（配合 MAX_RESTORE_ENTRIES/BYTES 三重上限）。
                if len(rel.parts) > 12:
                    raise ValueError(f"备份条目目录层级过深（{len(rel.parts)} > 12），拒绝恢复：{info.filename}")
                target = (tmp_dir / rel).resolve()
                if not target.is_relative_to(tmp_dir):
                    raise ValueError(f"备份条目标图逃出临时目录：{info.filename}")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            # LS3-263：顺手取备份包自报的 total_records，最后与"恢复后实测"对账。
            # 取不到就 None（老备份没有清单，或清单损坏）——只影响那行对账提示。
            try:
                if "_backup_manifest.json" in zf.namelist():
                    _mv = json.loads(zf.read("_backup_manifest.json").decode("utf-8", "replace"))
                    _mv = _mv.get("total_records") if isinstance(_mv, dict) else None
                    if isinstance(_mv, int) and not isinstance(_mv, bool) and _mv >= 0:
                        _manifest_total = _mv
            except Exception:
                _manifest_total = None
            if exact:
                # 先清空**灵枢自己管的**文件（保留 backups/ 与本次临时目录），再整包落回。
                # 只删白名单内的路径：记忆库里用户自己放进去的东西（草稿、导出包、
                # 参考笔记）一律保留并汇报——"清空受管文件"不该变成"清空这个目录"。
                kept: list[str] = []
                # LS-011（v5.59）：禁止 exact 恢复忽略受管文件删除失败！
                # 若受管文件删除抛出 OSError/PermissionError，绝不能静默 pass 并输出"已回到备份时点"。
                # 必须明确报错中止恢复流程。
                for f in sorted(HOME.rglob("*"), reverse=True):
                    if f.is_dir():
                        continue
                    if "backups" in f.parts or f.resolve().is_relative_to(tmp_dir):
                        continue
                    if f.suffix == ".lock" or f.name == ".write-probe":
                        continue
                    rel = f.relative_to(HOME)
                    if not safety.is_managed_relpath(rel):
                        kept.append(rel.as_posix())
                        continue
                    with _locked(f):
                        try:
                            f.unlink()
                        except OSError as unl_err:
                            raise RuntimeError(f"exact 恢复清理受管文件失败（{rel} 被占用或拒绝）：{unl_err}") from unl_err
                if kept:
                    head = "、".join(kept[:5]) + (" …" if len(kept) > 5 else "")
                    print(f"保留 {len(kept)} 个非灵枢文件（restore 只清自己的东西）：{head}")
                    # LS2-080（v5.92）：未收录文件警告——这些文件不在备份包里，
                    # exact 恢复后它们是"孤儿"，提示用户确认是否需要。
                    print("[提示] 以上文件不在本次备份包内（备份时点之后新建），"
                          "exact 恢复后将处于旧库上下文中；如属重要新文件请另行备份。")

            # LS-010（v5.59）：让恢复过程具备事务回滚能力！
            # 记录所有已替换文件的旧版本备份副本，一旦任意文件 os.replace 失败，
            # 立即逆序原子回滚所有已替换文件，绝不在磁盘留下新旧混合的脏库！
            restored_backups = []
            try:
                for extracted in tmp_dir.rglob("*"):
                    if extracted.is_dir():
                        continue
                    rel = extracted.relative_to(tmp_dir)
                    final = (HOME / rel).resolve()
                    final.parent.mkdir(parents=True, exist_ok=True)
                    bak_curr = None
                    if final.exists():
                        bak_curr = final.with_name(final.name + f".restore-bak-{os.getpid()}-{int(now_ts() * 1000) % 1000000}")
                        try:
                            shutil.copy2(final, bak_curr)
                        except Exception:
                            bak_curr = None
                    with _locked(final):
                        os.replace(str(extracted), str(final))
                    if bak_curr:
                        restored_backups.append((final, bak_curr))
            except BaseException as restore_err:
                for target_f, bak_f in reversed(restored_backups):
                    try:
                        with _locked(target_f):
                            os.replace(str(bak_f), str(target_f))
                    except Exception as _e:
                        log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
                        pass
                raise restore_err
            finally:
                for _, bak_f in restored_backups:
                    try:
                        if bak_f.exists():
                            os.unlink(bak_f)
                    except OSError:
                        pass
    except ValueError as exc:
        print(f"[错误] {exc}", file=sys.stderr)
        return 1
    except PermissionError as exc:
        print(f"[错误] 恢复被拒绝（当前环境可能只读）：{exc}", file=sys.stderr)
        return 1
    finally:
        # 无论成功还是失败，都清掉临时目录
        try:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)
        except Exception as _e:
            log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
    # LS2-100（v5.89）：恢复完成后清理 .syncing/.tmp 等遗留握手文件，
    # 确保数据目录干爽（备份包里可能带着中断时刻的临时文件）。
    try:
        for _tmp in HOME.rglob("*"):
            if not _tmp.is_file():
                continue
            if _tmp.name.endswith((".syncing", ".tmp", ".partial")) or _tmp.name == ".write-probe":
                _tmp.unlink(missing_ok=True)
    except OSError:
        pass
    # LS2-095（v5.90）：恢复成功后打印各层记录数增减差异
    # LS3-263（v6.41.29）：**口径改成与 _backup_manifest.json 完全一致**——
    # 旧实现只数 hippocampus/cortex/dust/archive 4 个主文件，而清单数的是
    # 7 主文件 + 两类归档分片。实测同一份包：清单 total_records=13，restore
    # 却打「合计 5 条」→ 用户以为"备份 13 条只恢复 5 条，数据丢了"。
    # 现在复用 record_counts()（备份清单用的同一个函数），并把分母写进输出。
    try:
        _counts, _mains, _shards = record_counts(HOME)
        _main_sum = sum(_counts[n] for n in _mains if _counts[n] > 0)
        _shard_sum = sum(_counts[n] for n in _shards if _counts[n] > 0)
        _total = _main_sum + _shard_sum
        _main_txt = "、".join(f"{n[:-6]}={_counts[n]}" for n in _mains)
        _shard_txt = "、".join(f"{n[:-6]}={_counts[n]}" for n in _shards)
        _cmp = ""
        if _manifest_total is not None:
            _cmp = ("，与备份清单一致" if _manifest_total == _total
                    else f"，⚠备份清单 total_records={_manifest_total}（不一致，请检查恢复结果）")
        # 分母写在等号后面：既给出总数，也说明"这个总数是怎么凑出来的"
        # （几个主文件几条 + 几个归档分片几条），别再让 5 和 13 对不上。
        _split = (f"{len(_mains)} 主文件 {_main_sum} 条 + {len(_shards)} 归档分片 {_shard_sum} 条"
                  if _shards else f"{len(_mains)} 主文件 {_main_sum} 条，无归档分片")
        print(f"恢复后记录数：{_main_txt}"
              + (f"、{_shard_txt}" if _shard_txt else "")
              + f"（合计 {_total} 条 = {_split}{_cmp}）")
    except Exception as _e:
        log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    print(f"已从 {zp.name} 恢复记忆库 → {HOME}{'（exact：已回到备份时点）' if exact else ''}")
    return 0


# ---------------------------------------------------------------- archive（冷热归档）
