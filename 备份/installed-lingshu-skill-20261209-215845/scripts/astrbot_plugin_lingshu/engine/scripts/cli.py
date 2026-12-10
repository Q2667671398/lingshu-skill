#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灵枢 —— 灵枢 · 命令行：子命令解析与执行、备份恢复、启动注入、每日例行。"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import pathlib
import threading
import time
import zipfile
from contextlib import contextmanager, nullcontext
from datetime import datetime
from pathlib import Path

from core import *
import safety  # noqa: E402  —— 数据目录护栏

# ---------------------------------------------------------------- backup / restore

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


def _is_sensitive_file(f: Path) -> bool:
    """备份时跳过明显的密钥/凭据文件，避免把秘密打包进 zip。"""
    n = f.name.lower()
    if n == ".env" or n.startswith(".env."):
        return True
    if n.endswith((".token", ".key", ".pem", ".pfx", ".p12")):
        return True
    if "secret" in n or "credential" in n:
        return True
    if n.startswith(("id_rsa", "id_dsa", "id_ecdsa", "id_ed25519")):
        return True
    return False


def _sanitize_config_json(data: bytes) -> bytes:
    """备份 config.json 时脱敏：剥离 panel.cloud 里的云端 token（防泄漏进备份包）。

    其余配置原样保留；restore 读不到 token 字段属预期（空=未配置），不会崩溃。
    """
    import json
    try:
        cfg = json.loads(data.decode("utf-8-sig"))
        cloud = cfg.get("panel.cloud")
        if isinstance(cloud, dict):
            cloud.pop("gitee_token", None)
            cloud.pop("github_token", None)
        # 顶层 token 也要清：growth._remote_token 读的是 config.json **顶层**的
        # gitee_token / github_token，不清会把"能推/能删仓库"的凭据明文带进备份 zip
        for k in ("gitee_token", "github_token", "token", "api_key"):
            cfg.pop(k, None)
        return json.dumps(cfg, ensure_ascii=False, indent=2).encode("utf-8")
    except Exception:
        # LS2-094（v5.89）：非标准 JSON（带注释/特殊换行）时保留脱敏后的纯文本骨架，
        # 不整文件丢弃——用户手改 config.json 加注释后备份不再"丢配置"。
        # 防泄漏优先：按行剥离疑似 token 字段后原样保留。
        try:
            _lines = []
            for ln in data.decode("utf-8-sig", "replace").splitlines():
                _s = ln.strip()
                if any(_s.startswith(f'"{k}"') or _s.startswith(f"'{k}'")
                       for k in ("gitee_token", "github_token", "token", "api_key")):
                    _lines.append('    "' + _s.split('"')[1] + '": "[REDACTED]",')
                else:
                    _lines.append(ln)
            return ("\n".join(_lines) + "\n/* LS2-094: 原始配置非标准 JSON，已按行脱敏保留骨架 */")
        except Exception:
            return b""  # 彻底失败才跳过


# ---------------------------------------------------------------- 备份加密（口令派生，纯 stdlib）
# 方案：PBKDF2-HMAC-SHA256 派生加密/完整性双密钥；HMAC-SHA256 计数器密钥流 XOR 加密；
# Encrypt-then-MAC，口令错误或被篡改在解压前即被拦下。格式：magic+salt+nonce+密文+tag。
_VAULT_MAGIC = b"LSVAULT1"
_VAULT_KDF_ROUNDS = 200_000


def _vault_keys(password: str, salt: bytes) -> tuple:
    key = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt,
                              _VAULT_KDF_ROUNDS, dklen=64)
    return key[:32], key[32:]


def _vault_crypt(key_enc: bytes, nonce: bytes, data: bytes) -> bytes:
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
    salt, nonce = os.urandom(16), os.urandom(16)
    key_enc, key_mac = _vault_keys(password, salt)
    ct = _vault_crypt(key_enc, nonce, data)
    header = _VAULT_MAGIC + salt + nonce
    return header + ct + hmac.new(key_mac, header + ct, hashlib.sha256).digest()


def _vault_decrypt(blob: bytes, password: str) -> bytes:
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


def _backup_drill(zip_path: Path, password: str | None) -> bool:
    """v3.02 #7：备份抽样恢复演练。

    从备份包抽关键文件解到临时目录验证：JSON 可 parse / jsonl 行数非 0。
    persona.json 是底线（丢了就是灾难），缺一个即 False；
    jsonl 层文件缺了不算失败——刚 init 的空库还没写过记忆，属正常形态，
    但只要在包里就必须内容非空。
    任何异常按演练失败处理但不抛——演练本身绝不能让备份命令崩溃。
    """
    must_have = ("persona.json",)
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


def _cleanup_own_tempfile(path: str, enabled: bool) -> None:
    """只删**我们自己创建的**临时文件；其它一律保留（规矩：只移不删）。

    判据全部满足才删：
      · enabled（调用方显式要求清理，插件会传；CLI 手工调用默认不传）
      · 文件名带我们自己的前缀 lingshu-（prior/extract/speak-up 的临时文件都这么命名）
      · 位于系统临时目录或调用方给的目录下
    否则只提示"已保留"，绝不静默删除用户的文件。
    """
    import tempfile as _tf
    from pathlib import Path as _Path
    if not path:
        return
    try:
        p_ = _Path(path).expanduser()
        if not p_.is_file():
            return
        name = p_.name
        if not name.startswith("lingshu-"):
            if enabled:
                print(f"[提示] 已保留 {p_}（不是灵枢创建的临时文件，不删除）",
                      file=sys.stderr)
            return
        try:
            in_tmp = p_.resolve().parent == _Path(_tf.gettempdir()).resolve()
        except OSError:
            in_tmp = False
        if not in_tmp:
            if enabled:
                print(f"[提示] 已保留 {p_}（不在系统临时目录，不删除）", file=sys.stderr)
            return
        p_.unlink(missing_ok=True)
    except OSError:
        pass


# 备份时整目录跳过的内部目录名（出现在路径任意一层即跳过）。
# .safety  = 写盘护栏的回滚快照，既不是用户数据，又会被 safety_net 并发「移入 .pruned」→
#            打包时文件凭空消失（2026-11-29 实测导致 cron 备份连续失败的根因）。
# .pruned / .trash = 只移不删的归档区，同样不属于要备份的正文。
_EXCLUDE_DIR_PARTS = {".safety", ".pruned", ".trash", "node_modules", ".git", ".venv"}


def _file_sig(p) -> str:
    """文件指纹（换行归一后的长度 + sha1 前 12 位）。

    ⚠ 必须先归一 CRLF：源码在 Windows 检出是 CRLF，而 npm 包里的副本可能是 LF。
    按字节比对会把"内容其实一样"的两份判成不一致，让 plugin-loaded 天天误报。
    """
    try:
        b = Path(p).read_bytes().replace(b"\r\n", b"\n")
        return f"{len(b)}:{hashlib.sha1(b).hexdigest()[:12]}"
    except Exception:
        return ""


# B2：这些文件决定"运行时行为"，副本必须与源码逐字一致，否则就是"改了没生效"。
_PLUGIN_VERIFY_FILES = (
    "scripts/cli.py",
    "scripts/core.py",
    "scripts/memory.py",
    "cordis-plugin/lingshu-startup/plugin.js",
    "cordis-plugin/lingshu-cron/plugin.js",
    "cordis-plugin/lingshu-guard/plugin.js",
    "cordis-plugin/lingshu-im/plugin.js",
)


def _newest_startup_ts(home) -> int:
    """lingshu.log 里最近一条「会话开始，注入完成」的时间戳（0=没有）。

    这是"插件真的跑起来了"的最直接证据：它由 startup 插件在每次会话开头写入。
    """
    best = 0
    try:
        p = Path(home) / "lingshu.log"
        if not p.is_file():
            return 0
        for ln in p.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln or "会话开始" not in ln:
                continue
            try:
                o = json.loads(ln)
                ts = int(o.get("ts") or 0)
            except Exception as _e:
                log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
                continue
            best = max(best, ts)
    except Exception:
        return best
    return best


def _ping_panel(ports=(8766, 3429, 6063), timeout: float = 1.0) -> int | None:
    """探测灵枢面板健康端点，返回响应的端口（None=都没起）。

    `/api/ping` 免鉴权（启动器在拿不到 token 时也用它判断"面板是否已在跑"），
    所以它可以当健康检查用。
    """
    import urllib.request as _u
    for port in ports:
        try:
            with _u.urlopen(f"http://127.0.0.1:{port}/api/ping", timeout=timeout) as r:
                if 200 <= int(getattr(r, "status", r.getcode())) < 300:
                    return port
        except Exception as _e:
            log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
            continue
    return None


def _plugin_verify_files() -> tuple:
    """B2 要核对哪些文件：**从 manifest 自动取**，别硬编码。

    硬编码时新增脚本不在清单里，等于给自己留了个"永远验不到"的盲区（§7 #42）。
    manifest 只列交付物（scripts/*.py 与 cordis-plugin/**/*.js），正好就是要核对的集合。
    """
    try:
        mf = Path(__file__).resolve().parent.parent / "manifest.json"
        data = json.loads(mf.read_text(encoding="utf-8-sig"))
        out = []
        for rel in data.get("files") or []:
            r = str(rel).replace("\\", "/")
            if r.startswith("scripts/") and r.endswith(".py"):
                out.append(r)
            elif r.startswith("cordis-plugin/") and r.endswith(".js"):
                out.append(r)
        if out:
            return tuple(out)
    except Exception as _e:
        log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    return _PLUGIN_VERIFY_FILES


def _du(path) -> tuple:
    """(文件数, 字节数)。目录不存在返回 (0,0)；单个文件也支持。"""
    p = Path(path)
    try:
        if p.is_file():
            return 1, p.stat().st_size
        if not p.is_dir():
            return 0, 0
    except OSError:
        return 0, 0
    n = s = 0
    for root, _dirs, files in os.walk(p):
        for f in files:
            try:
                s += (Path(root) / f).stat().st_size
                n += 1
            except OSError:
                pass
    return n, s


def cmd_backup(target: str | None = None, keep: int = 20, password: str | None = None,
               assume_yes: bool = False, note: str = "") -> int:
    """把整个记忆库打成 zip。保留最近 keep 份，旧的自动修剪。

    无口令备份是明文 zip（含全部记忆原文），交互环境下需显式确认；
    restore 前的自动备份、--yes / 非交互脚本传 assume_yes=True 跳过确认。
    """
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
            try:
                zf._file.passwd = None
            except Exception as _e:
                log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
            _bk_total = sum(1 for _x in HOME.rglob("*") if _x.is_file()) or 1
            _bk_i = 0
            for f in sorted(HOME.rglob("*")):
                # LS2-099（v5.90）：大库备份进度提示（每 500 个文件报一次）
                _bk_i += 1
                if _bk_i % 500 == 0:
                    print(f"  打包中 {_bk_i}/{_bk_total}（{_bk_i * 100 // _bk_total}%）…")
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
                    # LS-015（v5.60）：严谨区分并发临时文件消失（FileNotFoundError）与严重读取故障（Permission/IOError）！
                    # 如果是核心关键文件（cortex/hippo/persona/config）读取故障，必须抛出异常导致备份失败，绝不标为成功！
                    _is_critical = any(k in rel for k in ("cortex.jsonl", "hippocampus.jsonl", "persona.json", "config.json"))
                    if _is_critical:
                        raise RuntimeError(f"备份核心记忆文件读取故障（已中止，不生成残缺包）：{rel} ({exc})") from exc
                    vanished += 1
                    if vanished == 1:
                        _lv = "info" if ("handoffs" in str(rel) or ".pruned" in str(rel)) else "warn"
                        log_event("backup",
                                  f"跳过 {rel}（并发写入/移动导致读不到）：{exc}",
                                  level=_lv)
            # 包内清单：把"这个包到底装了什么、有多少条"写进去，
            # 事后（以及面板恢复前）不必解包就能判断它是不是空壳。
            try:
                import json as _json
                _counts = {}
                for _name in ("hippocampus.jsonl", "cortex.jsonl", "dust.jsonl",
                              "archive.jsonl", "knowledge.jsonl", "notes.jsonl",
                              "emotions.jsonl"):
                    _f = HOME / _name
                    if _f.is_file():
                        try:
                            _counts[_name] = sum(
                                1 for _ln in _f.open(encoding="utf-8", errors="replace")
                                if _ln.strip())
                        except OSError:
                            _counts[_name] = -1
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
            with open(zip_path, "rb") as _f:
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
    """从备份恢复记忆库。恢复前自��给现状打一份备份。

    默认合并语义：只覆盖 zip 内同名文件，备份之后新增的文件保留。
    exact=True 时先清空受管目录（backups/ 除外）再解包，真正回到备份时点。
    """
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
                    raise ValueError(f"备份条目��图逃出临时目录：{info.filename}")
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info) as src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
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
    try:
        _counts = {}
        for _n in ("hippocampus.jsonl", "cortex.jsonl", "dust.jsonl", "archive.jsonl"):
            _f = HOME / _n
            if _f.is_file():
                _counts[_n] = sum(1 for _l in _f.open(encoding="utf-8", errors="replace")
                                  if _l.strip())
        _total = sum(_counts.values())
        print(f"恢复后记录数：{'、'.join(f'{k.replace('.jsonl', '')}={v}' for k, v in _counts.items())}"
              f"（合计 {_total} 条）")
    except Exception as _e:
        log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    print(f"已从 {zp.name} 恢复记忆库 → {HOME}{'（exact：已回到备份时点）' if exact else ''}")
    return 0


# ---------------------------------------------------------------- archive（冷热归档）

def cmd_archive(action: str = "show", arg: str = "", limit: int = 20,
               dry_run: bool = False, keep: int | None = None) -> int:
    """归档层命令：查看 / 搜索 / 回捞 / 手动触发归档。

    归档只把记忆从热遍历集合里移出，原文一字不丢；`archive restore <id>` 随时回热。
    """
    if action == "dust":
        # 淡忘区超量自动归档：只挪"超出 keep 的最旧那部分"，封存原文/受保护项不动。
        try:
            r = dust_archive(keep=keep, dry_run=dry_run)
        except PermissionError as exc:
            print(f"[只读] {exc}", file=sys.stderr)
            return 1
        verb = "可归档" if dry_run else "已归档"
        print(f"{verb} {r['count']} 条淡忘记忆 → 归档层"
              f"（保留 {r['kept']}/{r['keep']} 条；原文保真，archive restore 可回热）。")
        for x in r["archived"][:max(limit, 1)]:
            print(f"  {x['id']}  {x['gist']}")
        if r["count"] == 0:
            print("  （没有可回收的：淡忘区里多数是 verbatim 封存原文/受保护项）")
        return 0

    if action == "run":
        try:
            r = archive_run(dry_run=dry_run)
        except PermissionError as exc:
            print(f"[只读] {exc}", file=sys.stderr)
            return 1
        verb = "可归档" if dry_run else "已雪藏"
        print(f"{verb} {r['count']} 条冷记忆 → 归档层（原文保留，archive search / restore 可找回）。")
        for x in r["archived"][:max(limit, 1)]:
            print(f"  {x['id']}  {x['gist']}")
        return 0

    rows = load_archive()
    if action == "count":
        print(len(rows))
        return 0

    if action == "search":
        if not arg:
            print("用法：archive search <关键词>", file=sys.stderr)
            return 1
        q = terms(arg)
        hits = [m for m in rows if q and any(t in _hay(m) for t in q)]
        if not hits:
            print(f"归档层没找到「{arg}」。")
            return 1
        hits.sort(key=lambda m: m.get("archived_at", m.get("created", 0)), reverse=True)
        print(f"归档层命中「{arg}」→ {len(hits)} 条\n")
        for m in hits[:max(limit, 1)]:
            _print_mem(m)
        return 0

    if action == "restore":
        if not arg:
            print("用法：archive restore <id>", file=sys.stderr)
            return 1
        if READONLY:
            print("[只读] 记忆库当前不可写，无法回捞。", file=sys.stderr)
            return 1
        with _locked(HOME / "hippocampus.jsonl"), _locked(HOME / "archive.jsonl"):
            rows = load_archive()
            hit = next((m for m in rows if m.get("id") == arg), None)
            if not hit:
                print(f"归档层没有 {arg}。")
                return 1
            hit["layer"] = "cortex"
            hit.pop("archived_at", None)
            hit["last_access"] = now_ts()
            # 顺序反过来：先 save_all 成功，再从 archive 里删。
            # 中途任何一步失败 hit 都还留在 archive.jsonl，不会整条消失。
            hot = load_all()
            hot.append(hit)
            save_all(hot)
            write_jsonl(HOME / "archive.jsonl", [m for m in rows if m.get("id") != arg])
        audit_log("cli", "archive_restore", arg, "归档回捞到长期记忆")
        print(f"已回捞 {arg} → 长期记忆（重新参与回忆）。")
        return 0

    # 默认 show
    if not rows:
        print("归档层是空的：还没有雪藏的记忆。")
        return 0
    rows.sort(key=lambda m: m.get("archived_at", m.get("created", 0)), reverse=True)
    print(f"归档层 {len(rows)} 条（默认不参与 recall；archive search / restore 找回）：")
    for m in rows[:max(limit, 1)]:
        print(f"  {m['id']}  归档于 {fmt_time(m.get('archived_at', 0))} · {display_text(m)[:60]}")
    return 0


# ---------------------------------------------------------------- home（数据目录）

def cmd_relink(limit: int = 0, min_score: float = 1.0, max_links: int = 5) -> int:
    """全库联想建链：给历史记忆按词面相似度补挂 links（双向）。

    与 cold/archive 分层无关——建链是给"还在热查询集里的记忆"补关联网。

    **必须持写锁**：load_all → 改 links → save_all 是整库快照回写，锁外做会被
    remember / dream / 面板的并发写整片覆盖。本函数早期版本漏了锁，docstring 却
    写着"整体一把写锁"——注释骗过了历次审计（实测 61 行里 0 处 `_locked`）。
    """
    import memory as _mem
    if READONLY:
        print("[只读] 记忆库当前不可写，relink 需要写盘。", file=sys.stderr)
        return 1
    ensure_home()
    with _locked(HOME / "hippocampus.jsonl"):
        return _relink_locked(limit, min_score, max_links)


def _relink_locked(limit: int, min_score: float, max_links: int) -> int:
    """真正的遍历。**调用方必须已持有 hippocampus 写锁。**"""
    import memory as _mem
    # 记忆上万后全库 jaccard 两两比对是 O(n²)，但与 recall/dream 现有全量扫描
    # 同量级；先按创建时间倒序截 limit，保证"最近的最先补到"。
    rows = _mem.load_all()
    hot = [m for m in rows if m.get("layer") not in ("dust", _mem.ARCHIVE_LAYER)]
    hot.sort(key=lambda m: float(m.get("created") or 0), reverse=True)
    targets = hot[:max(0, limit)] if limit > 0 else hot
    id_set = {m.get("id") for m in rows}
    by_id = {m.get("id"): m for m in rows}
    done = 0
    linked_total = 0
    for rec in targets:
        rid = rec.get("id")
        if not rid:
            continue
        my_terms = _mem.terms(_mem._hay(rec))
        if not my_terms:
            continue
        scored = []
        for other in rows:
            oid = other.get("id")
            if oid == rid or oid not in id_set:
                continue
            if other.get("layer") in ("dust", _mem.ARCHIVE_LAYER):
                continue
            ot = _mem.terms(_mem._hay(other))
            if not ot:
                continue
            s = round(_mem.jaccard(my_terms, ot) * 10, 2)
            if s >= min_score:
                scored.append((s, oid))
        scored.sort(key=lambda x: x[0], reverse=True)
        neighbors = [oid for _, oid in scored[:max(0, max_links)]]
        if not neighbors:
            continue
        old = list(rec.get("links") or [])
        if list(dict.fromkeys(old + neighbors)) != old:
            rec["links"] = list(dict.fromkeys(old + neighbors))
            done += 1
        for oid in neighbors:
            ob = by_id.get(oid)
            if ob and rid not in (ob.get("links") or []):
                ob["links"] = list(dict.fromkeys(list(ob.get("links") or []) + [rid]))
                linked_total += 1
    save_all(rows)
    print(f"relink 完成：处理 {len(targets)} 条，{done} 条更新了自己的 links，"
          f"反向新挂 {linked_total} 处（阈值 {min_score}，每条上限 {max_links}）。")
    return 0


def cmd_home(action: str = "show", dest: str = "") -> int:
    if action in ("show", ""):
        print(f"记忆库目录：{HOME}")
        print(f"只读状态：{'只读降级（不可写）' if READONLY else '可读写'}")
        p = HOME / "persona.json"
        print(f"人格档案：{'已初始化' if p.exists() else '未初始化'}")
        if not p.exists():
            print("  → 先运行：python scripts/brain.py init")
        print("换目录：python scripts/brain.py --home <目录> ...，或设置 BRAIN_MEMORY_HOME")
        return 0
    if action == "verify":
        print(f"记忆库：{HOME}")
        print(f"可写：{'是' if _home_writable() else '否（只读降级）'}")
        print(f"配置：{'存在' if (HOME / 'config.json').exists() else '缺失'}")
        print(f"人格：{'存在' if (HOME / 'persona.json').exists() else '缺失'}")
        return 0
    if action == "move":
        if not dest:
            print("用法：home move <目标目录>", file=sys.stderr)
            return 1
        dst = Path(dest).expanduser()
        # 目标也不能是盘符根/主目录/用户库文件夹——迁移过去就等于把库搬进雷区
        try:
            safety.assert_safe_home(dst, action="迁移到")
        except safety.UnsafeHomeError as exc:
            print(f"[错误] {exc}", file=sys.stderr)
            return 1
        if not HOME.exists():
            print(f"[错误] 源记忆库不存在：{HOME}", file=sys.stderr)
            return 1
        try:
            dst_res, home_res = dst.resolve(), HOME.resolve()
        except OSError:
            dst_res, home_res = dst, HOME
        if dst_res == home_res:
            print("目标目录就是当前记忆库，已是最新。")
            return 0
        try:
            dst_res.relative_to(home_res)
            print(f"[错误] 目标目录不能是记忆库内部（会边复制边膨胀）：{dst}", file=sys.stderr)
            return 1
        except ValueError:
            pass
        if dst.exists():
            if any(dst.iterdir()) and not (dst / "persona.json").exists():
                print(f"[错误] 目标目录非空且不像记忆库：{dst}", file=sys.stderr)
                return 1
        else:
            try:
                dst.mkdir(parents=True, exist_ok=True)
            except Exception as exc:
                print(f"[错误] 无法创建目标目录：{exc}", file=sys.stderr)
                return 2
        n = 0
        try:
            for f in HOME.rglob("*"):
                if f.is_dir() or "__pycache__" in f.parts:
                    continue
                if f.name.endswith(".tmp") or f.name == ".write-probe":
                    continue
                target = dst / f.relative_to(HOME)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(f, target)
                n += 1
        except PermissionError as exc:
            print(f"[错误] 迁移失败（目标不可写？）：{exc}", file=sys.stderr)
            return 2
        print(f"已复制 {n} 个文件 → {dst}")
        print("之后用这个目录（二选一）：")
        print(f"  setx BRAIN_MEMORY_HOME \"{dst}\"   # 永久，新终端生效")
        print(f"  python scripts/brain.py --home \"{dst}\" ...   # 单次")
        return 0
    print("用法：home [show | verify | move <目标目录>]", file=sys.stderr)
    return 1


# ---------------------------------------------------------------- startup（会话开始钩子）

def _spawn_background_ingest(cfg: dict | None = None) -> bool:
    """把 startup 的增量摄取丢到独立子进程（v3.24）。

    为什么不用线程：CLI 退出时 daemon 线程会被一起带走，摄取半途而废；
    独立进程会跑完，而且 brain.py ingest-dialogues 自身有 8MB/文件上限、
    chunk 哈希去重和文件锁，重复跑是安全的。

    返回是否真的拉起了子进程（配置关闭 / 只读 / 找不到入口时 False，不抛异常）。
    """
    cfg = cfg or load_config()
    if not (cfg.get("dialogue_ingest") and cfg.get("dialogue_ingest_auto")):
        return False
    if READONLY:
        return False
    entry = Path(__file__).resolve().with_name("brain.py")
    if not entry.is_file():
        return False
    cmd = [sys.executable, str(entry), "ingest-dialogues", "--limit", "20"]
    kwargs = {"stdin": subprocess.DEVNULL, "stdout": subprocess.DEVNULL,
              "stderr": subprocess.DEVNULL, "close_fds": True}
    if os.name == "nt":
        # DETACHED_PROCESS：不随父进程退出；CREATE_NO_WINDOW：不弹黑框
        kwargs["creationflags"] = (getattr(subprocess, "DETACHED_PROCESS", 0)
                                   | getattr(subprocess, "CREATE_NO_WINDOW", 0))
    else:
        kwargs["start_new_session"] = True
    try:
        # LS2-146（v5.92）：后台摄取子进程是 detach 常驻（自带 8MB 上限与幂等），
        # 发射后不管，无 timeout 语义。LS3-IO（v5.101）：审计确认此项豁免——
        # detach 常驻进程若设 timeout 反而会误杀合法长任务。
        subprocess.Popen(cmd, **kwargs)
        return True
    except Exception as exc:  # noqa: BLE001
        log_event("dialogue", f"后台摄取启动失败：{exc}", level="warn")
        return False



def cmd_startup(query: str = "", budget: int | None = None,
                minimal: bool = False) -> int:
    """会话开始钩子：输出注入包，用返回码表达状态。
    0 = 正常注入；10 = 只读降级注入（记忆可能不新鲜）；2 = 记忆库未初始化。
    """
    if READONLY:
        print("[灵枢] 只读注入降级：记忆库当前不可写，注入基于已有文件。", file=sys.stderr)
    # —— 空库熔断：上次见到的库和这次差太多，先把话说在前面 ——
    try:
        _alert = check_wipe()
    except Exception:
        _alert = None
    if _alert:
        print("── ⚠ 记忆库疑似被清空 ──")
        if _alert.get("persona_lost"):
            print("人格档案 persona.json 不见了。")
        print(f"上次读到库里约 {_alert.get('prev_bytes', 0)} 字节，现在只有 "
              f"{_alert.get('now_bytes', 0)} 字节。")
        print("可能原因：被清理工具/误操作删除、数据目录被换掉、或刚做完 restore。")
        _bk = _alert.get("backup")
        if _bk:
            print(f"最近的备份：{_bk}")
            print(f'恢复：python scripts/brain.py restore "{_bk}" --yes')
        else:
            print("没找到任何备份包 —— 现在起别往这块盘写东西，先做文件恢复。")
        print()
    p_path = HOME / "persona.json"
    mem_paths = [HOME / "hippocampus.jsonl", HOME / "cortex.jsonl"]
    if not p_path.exists() and not any(m.exists() for m in mem_paths):
        print("[灵枢] 记忆库未初始化：先运行 python scripts/brain.py init"
              "（只读环境可用 --home 指到已有目录）", file=sys.stderr)
        return 1
    # P4 灰度：主会话 startup 也参与 A/B 采样记账。只有 context_ab.enabled=true 才建
    # 账单并传 report（build_injection 汇总分段账单后，按 sample 交 context_ab.record
    # 落一条 metrics.jsonl）。默认 enabled=false 时 report=None——与旧调用完全等价：
    # 不 import 采样模块、不算 plan、不写盘、不建 _SectionList 记账（零开销），
    # 注入文本与会话缓存行为都不变。
    _ab_report = None
    try:
        if not READONLY and (load_config().get("context_ab") or {}).get("enabled"):
            _ab_report = {}
    except Exception:
        _ab_report = None
    # v3.59：--minimal 走"极简注入"——resume 续聊默认用它（历史里已有完整记忆块，
    # 再来一份就是同一段上下文出现两遍）。省略技能库/人格自检、预算 ×0.45。
    # SPEED-2（v5.45）：面板常驻时优先走 serve 快路径拿注入包——跳过本进程
    # 的模块装配与冷读盘（实测省 ~150-200ms）。失败/超时/只读一律静默回退本进程。
    _packet = None
    if not READONLY:
        try:
            import startup_fast as _sf
            if (load_config().get("startup_use_serve", True)):
                _packet = _sf.try_serve_startup(query, budget)
        except Exception:
            _packet = None
    if _packet:
        print(_packet)
    else:
        print(build_injection(query, budget, report=_ab_report, minimal=minimal))
    # 水位提醒块：与 status 同一实现（memory._water_level），别两套口径。
    try:
        wl = memory._water_level()
        # _water_level 的 pct 统一是 0-1 小数（0.43=43%）；stale 分支显示的是
        # config 里的原始 0-100 值，两条口径别混。之前非 stale 分支直接 int(0.43)
        # 得到 0%，token-meter 上线后首次走到这里才暴露。
        pct = int(round(float(wl.get("pct", 0)) * 100))
        if wl.get("stale"):
            _last = wl.get("last_session_pct")
            _age = wl.get("last_session_pct_age_hours")
            head = "水位：未知（本次尚未测量）"
            if _last is not None:
                head += f"，上次记录 {_last}%" + (f"（{_age}h 前）" if _age is not None else "")
            lines = [head, f"第 {wl.get('wake_count', 1)} 次醒来"]
        else:
            lines = [f"水位：{pct}%（本会话实测）", f"第 {wl.get('wake_count', 1)} 次醒来"]
        if wl.get("hours_since_dream") is not None:
            lines.append(f"距上次做梦 {wl['hours_since_dream']:.1f}h")
        if wl.get("hours_since_handoff") is not None:
            lines.append(f"距上次交接 {wl['hours_since_handoff']:.1f}h")
        act = wl.get("action")
        if act:
            lines.append(f"建议：{act}")
        print("── 水位提醒 ──")
        for ln in lines:
            print(ln)
    except Exception:
        pass  # 提醒失败不阻塞注入
    if not READONLY:
        try:
            with _locked(HOME / "config.json"):
                cfg = load_config()
                cfg["last_startup"] = {"ts": now_ts(), "query": (query or "")[:60]}
                # 第几次醒来：每次 startup 自增（status --json / 面板水位卡读它）
                cfg["wake_count"] = int(cfg.get("wake_count", 0) or 0) + 1
                atomic_json(HOME / "config.json", cfg)
        except Exception as _e:
            log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        # startup 标记：写入失败可见化的分界线——这条之后出现的 warn/error
        # 就是"上次会话期间的失败"，注入包顶部会亮出来。
        log_event("startup", "会话开始，注入完成", level="info")
        # 候选7：近实时摄取改后台子进程（v3.24）——首轮不被大目录/慢磁盘拖住；
        # 用独立进程而不是线程：CLI 退出时 daemon 线程会被一起带走。
        _spawn_background_ingest()
    return 10 if READONLY else 0


# ---------------------------------------------------------------- sync dsh（与 DSH 记忆每日同步）

def _resolve_dsh_dir(explicit: str = "") -> Path | None:
    cfg = load_config()
    env = os.environ.get("DSH_MEMORY_HOME")
    candidates = [
        explicit,
        cfg.get("dsh_memory_dir") or "",
        env or "",
        Path.home() / ".dsh-memory",
        Path.cwd() / ".dsh-memory",
        Path.cwd() / ".workbuddy" / "memory",
        Path.cwd() / ".codebuddy" / "memory",
    ]
    for c in candidates:
        if not c:
            continue
        p = Path(c).expanduser() if isinstance(c, str) else c
        if p.is_dir():
            return p
    return None


def cmd_sync_dsh(days: int = 1, dry_run: bool = False, force: bool = False,
                 explicit: str = "") -> int:
    """每日同步：把灵枢侧日志摘要追加进 DSH 记忆的当日文件。"""
    dsh = _resolve_dsh_dir(explicit)
    if not dsh:
        print("[错误] 没找到 DSH 记忆目录。用 --dir 指定，或设 DSH_MEMORY_HOME。", file=sys.stderr)
        return 1
    try:
        import growth
    except Exception as exc:
        print(f"[错误] 无法加载成长子系统：{exc}", file=sys.stderr)
        return 2
    today = fmt_date(now_ts())
    floor = now_ts() - days * DAY
    notes = [n for n in growth.load_notes() if n.get("created", 0) >= floor]

    lines = [
        f"## 灵枢 → DSH 同步 · {today}",
        "> 边界：灵枢管人格/情绪/关系；DSH 管工作/项目。以下是灵枢侧日志摘要，供工作侧参考。",
        f"<!-- lingshu-sync:{today} -->",
    ]
    if notes:
        lines.append("### 灵枢日志摘要")
        for n in sorted(notes, key=lambda r: r.get("created", 0)):
            body = (n.get("body") or "").replace("\n", " ").strip()
            lines.append(f"- [{n.get('date')} {n.get('type')}] {n.get('title')}：{body[:120]}")
    else:
        lines.append("（今天还没有灵枢侧日志）")

    dreams_dir = HOME / "dreams"
    if dreams_dir.exists():
        files = sorted(dreams_dir.glob("*.md"))
        if files:
            digest_lines = [l.strip() for l in files[-1].read_text(encoding="utf-8").splitlines()
                            if l.strip() and not l.strip().startswith("#")]
            if digest_lines:
                lines.append("### 最近一次梦的结论")
                lines.extend("- " + l[:90] for l in digest_lines[:5])

    block = "\n".join(lines)
    marker = f"<!-- lingshu-sync:{today} -->"
    target = dsh / f"{today}.md"
    existing = target.read_text(encoding="utf-8") if target.exists() else ""

    if dry_run:
        print(block)
        print(f"\n（预览：将写入 {target}）")
        return 0
    if marker in existing and not force:
        print(f"今日已同步过（{target}），跳过。加 --force 可覆盖。")
        return 0
    if marker in existing:
        # 只覆盖今天这一块：用 rfind 定位最后一个同步块起点，避免把历史每天的块一起删掉
        head = "## 灵枢 → DSH 同步"
        s = existing.rfind(head)
        e = existing.find(marker)
        if s != -1 and e != -1:
            e = e + len(marker)
            while e < len(existing) and existing[e] in "\r\n":
                e += 1
            existing = existing[:s] + existing[e:]
    tmp = _tmp_path(target)
    with open(tmp, "w", encoding="utf-8") as f:
        f.write((existing.rstrip() + "\n\n" if existing.strip() else "") + block + "\n")
    _replace_retry(tmp, target)
    try:  # 记住目录，下次免传
        with _locked(HOME / "config.json"):
            cfg = load_config()
            cfg["dsh_memory_dir"] = str(dsh)
            atomic_json(HOME / "config.json", cfg)
    except Exception as _e:
        log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    print(f"已把灵枢日志摘要追加到 DSH 记忆：{target}")
    return 0


# ---------------------------------------------------------------- dream --auto（内置自愈）

def auto_dream(trigger: str = "auto", dry_run: bool = False) -> dict:
    """内置自愈式做梦：机器重放 → 启发式压缩 → 自动沉淀。
    不依赖外部 dream_auto 脚本；人格不自动改；更抽象的压缩仍建议人工复核梦报告。

    IDEA-09 本地抽取增强（可开关）：config.dream_local_extract 开启时，
    合并摘要会附带本地实体/关键词抽取结果（纯 Python 词频+共现，无 LLM、
    无网络、无新依赖），提高摘要的信息密度与可检索性。默认关——行为不变。
    """
    from collections import Counter
    import memory as _mem  # 局部导入：与 cli.py 其它函数一致，裸导入 cli 也能用
    report = dream(trigger, dry_run=dry_run)
    if not report["clusters"]:
        return {"applied": False, "report": report, "memories": 0}
    local_extract = False
    try:
        import core as _core
        local_extract = bool(_core.load_config().get("dream_local_extract", False))
    except Exception as _e:
        log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    apply_doc = {
        "task_id": report["task_id"],
        "persona_updates": {},
        "forget": [],
        "narrative": "自动做梦（--auto）：按���题启发式合并碎片，未改动人格。",
    }
    memories = []
    for c in report["clusters"]:
        # P9 #58：先剔掉宿主注入样板（system-reminder / GUI URL 等）——
        # 它们不是对话内容，拼进摘要只会造出「最近关于X的一组事情：<样板>」这种垃圾条目。
        texts = [t for t in c["texts"] if not _mem._is_noise_text(t.get("text", ""))]
        top = sorted(texts, key=lambda t: _num(t.get("importance"), 0.5), reverse=True)[:3]
        kind = Counter(t["kind"] for t in texts).most_common(1)[0][0] if texts else "episode"
        label = "、".join(c["tags"][:4]) or "、".join(c["entities"][:4]) or "未命名主题"
        # 只有 1 条记忆的簇不值得造摘要——摘要几乎等于原文复制，入库后和源记忆
        # 重叠（还共享标签/实体，自动联想又给它们连一堆冗余边）。单条簇跳过。
        # 滤完噪音后不足 2 条同样跳过（否则摘要里只剩噪音）。
        if len(texts) < 2:
            continue
        joined = "；".join(t["text"] for t in top)
        text_out = f"最近关于「{label}」的一组事情（{len(texts)} 条）：{joined}"[:400]
        # IDEA-09：本���抽取增强——簇内高频实体共现对写进摘要尾部，零依赖零网络
        if local_extract and c.get("entities"):
            ents = [str(e) for e in c["entities"] if str(e).strip()]
            if len(ents) >= 2:
                text_out += f"（关联实体：{'、'.join(ents[:5])}）"[:460]
        memories.append({
            "kind": kind,
            "text": text_out,
            "gist": f"关于「{label}」的 {len(texts)} 条经历",
            "importance": min(0.9, max((_num(t.get("importance"), 0.5) for t in texts), default=0.5)),
            "tags": c["tags"],
            "entities": c["entities"],
            "source_ids": c["ids"],
            "aggregate": True,   # P9 #64：派生摘要，不进审核队列
        })
    apply_doc["memories"] = memories
    if dry_run:
        return {"applied": False, "report": report, "preview": apply_doc}
    _ids_before = {m.get("id") for m in load_all()}
    result = apply_dream(apply_doc)
    # 审核闭环：daily / dream --auto 是 AI 自动整理的写入路径，产出的记忆默认进待审池。
    # apply_dream 落盘时已标 pending（dream.py 内），这里再兜一层：本次新写入且没有
    # review 字段的一律补 pending（已有 review 不覆盖；用户手动 remember 不经过这里）。
    try:
        _new_ids = [m.get("id") for m in load_all()
                    if m.get("id") and m.get("id") not in _ids_before
                    and str(m.get("source") or "") == "dream"]
        if _new_ids:
            mark_auto_review_pending(_new_ids, "dream")
    except Exception as exc:  # noqa: BLE001
        log_event("daily", f"自动做梦产物标待审失败（不影响沉淀）：{exc}", level="warn")

    # 演化自动化（v5.36）：做梦自愈时自动触发一次画像与演化归纳扫描（扫描近 3 天数据写入 persona_pending）
    try:
        import persona as _persona
        _persona.persona_suggest_scan(days=3)
    except Exception as exc:  # noqa: BLE001
        log_event("dream", f"做梦演化画像自动扫描失败（不影响做梦）：{exc}", level="warn")

    result["applied"] = True
    result["clusters"] = len(report["clusters"])
    return result


# ---------------------------------------------------------------- daily（每天例行）
# 要"每天更新保持最新"：daily 每天跑一次，自动完成三件事——
#   1) 写今日日记（journal）：今天经历了什么、情绪怎么样，落到笔记
#   2) 更新知识库：把今天重要的洞见/偏好提炼成可复用结论（自动去重合并）
#   3) 维护新鲜度：距上次做梦超过 24 小时就自动做梦（--auto）
# 会话开始时 build_injection 会检查：如果今天还没跑，就提醒先跑 daily。

DAILY_FILE = HOME / "daily_state.json"



def _daily_state() -> dict:
    if DAILY_FILE.exists():
        d = _slurp_json(DAILY_FILE)
        if isinstance(d, dict):
            return d
    return {"last_run": 0, "last_date": ""}


def _save_daily_state(st: dict) -> None:
    atomic_json(DAILY_FILE, st)


def _parse_feel_specs(specs: list) -> tuple:
    """解析 `daily --feel "情绪:强度:原因"`。返回 ([(情绪, 强度, 原因)], [坏规格])。

    强度可省（默认 0.5）；>1 视为 0-10 分制，自动折成 0-1。
    格式不对或情绪名不认识的不写，交回结果里让模型看见。
    """
    out, bad = [], []
    for raw in specs or []:
        parts = re.split(r"[：:]", str(raw).strip(), maxsplit=2)
        name = parts[0].strip()
        intensity, why = 0.5, ""
        if len(parts) > 1:
            p1 = parts[1].strip()
            try:
                intensity = float(p1)
            except ValueError:
                why = p1
        if len(parts) > 2:
            tail = parts[2].strip()
            why = f"{why}；{tail}" if why else tail
        if name not in EMOTIONS:
            bad.append(str(raw))
            continue
        if intensity > 1:          # 0-10 分制
            intensity = intensity / 10.0
        out.append((name, max(0.0, min(1.0, intensity)), why))
    return out, bad


def _diary_topic_summary(mems: list) -> str:
    """把今天的记忆归纳成有骨有肉的回顾：不仅归纳分类，更提取【做完的重要大事与攻坚成果】。
    DIARY-EVOLVE（v5.97）：解决日记'只记开头、后面没记就写完了'的问题。"""
    from collections import Counter
    if not mems:
        return ""
    _kinds = Counter(str(m.get("kind") or "") for m in mems)
    _tags = Counter()
    
    # 提取今天完成的重要事情（高重要度 fact/insight/milestone 或带核心产出的条目）
    milestones = []
    for m in mems:
        txt = str(m.get("text") or "").strip()
        # 排除纯系统回显或噪音
        if txt.startswith("user：") and len(txt) < 30:
            continue
        imp = _num(m.get("importance"), 0.5)
        # 抓取高价值完成事项（带【】标记、重要度>=0.8、或者含完成/修复/上线/发布/突破等标志）
        is_major = (imp >= 0.8 or 
                    any(k in txt for k in ("【", "发布", "上线", "完成", "修复", "闭环", "根治", "实现", "解决")))
        if is_major and not txt.startswith("最近关于「"):
            clean_t = re.sub(r"^(?:user|assistant|system)\s*[：:]\s*", "", txt)
            # 提取主题骨架
            if "【" in clean_t and "】" in clean_t:
                topic = clean_t[clean_t.find("【")+1 : clean_t.find("】")].strip()
                if topic and topic not in milestones:
                    milestones.append(topic)
            else:
                gist = heuristic_gist(clean_t, 36)
                if gist and gist not in milestones:
                    milestones.append(gist)

        for tg in (m.get("tags") or [])[:3]:
            tg = str(tg).strip()
            if tg and not tg.startswith(("封存", "即记", "会话")):
                _tags[tg] += 1
                
    _n = len(mems)
    _main = _kinds.most_common(1)[0][0] if _kinds else ""
    _kind_phrase = {
        "episode": "对话和攻坚",
        "insight": "想通的一些事",
        "fact": "做完的关键事情与结论",
        "preference": "你的偏好和习惯",
        "habit": "慢慢形成的习惯",
        "mistake": "排查出的暗坑",
        "emotion": "心绪起伏",
    }.get(_main, "做完的事情")
    
    parts = [f"今天主要在忙{_kind_phrase}，前后一共沉淀了 {_n} 件事。"]
    if milestones:
        # 摘录今天干完的最重要的 3~5 件大事
        top_m = milestones[:5]
        parts.append(f"其中做成、理顺的关键节点包括：{'；'.join(top_m)}。")
    _top = [t for t, c in _tags.most_common(3) if len(t) <= 10]
    if _top:
        parts.append(f"绕不开的核心重心还是落在「{'」「'.join(_top)}」上面。")
    parts.append("一件一件都扎实落了地，不是白忙活。")
    return "\n".join(parts)


def _diary_worthy(mems: list) -> list:
    """DIARY-PROSE（v5.55）：筛出"适合写进日记"的记忆。

    用户反馈"日记变成记忆的感觉"——根因之一是日记把**工程技术流水**
    （版本号、函数名、API 路径、报错信息）当成了"今天发生的事"写进去。
    日记该记的是**人和关系**，不是 changelog。这里保守过滤：
      · 命中工程标记词（v数字版本号 / .py / .js / API / 报错 / TypeError / commit 等）→ 排除
      · 纯记忆摘要条目（"最近关于「X」的一组事情"）→ 排除
    过滤后若一条不剩，日记退回"安静的一天"写法，不硬凑。
    """
    import re as _re
    _ENG = _re.compile(
        r"(?:\bv\d+\.\d+|\b\w+\.(?:py|js|mjs|json|md|ps1|yaml)\b|/api/|api\b"
        r"|\bTypeError\b|\bError\b|\bcommit\b|\bPR\b|npm\b|git\b|pytest\b"
        r"|函数|脚本|模块|接口|字段|参数|版本号|部署|构建|编译|重构|补丁|测试用例"
        r"|根因|修复|落地|实现|上报|注入包|预算|缓存)", _re.I)
    out = []
    for m in (mems or []):
        if not isinstance(m, dict):
            continue
        txt = str(m.get("text") or "")
        if not txt.strip():
            continue
        if txt.startswith("最近关于「") and "的一组事情" in txt[:30]:
            continue      # 做梦合并的摘要条目不是"经历"
        # LS2-046（v5.85）：单行纯命令调用过滤——`git push`、`npm test`、
        # `python xxx.py` 这类只有一行命令没有叙述的不是"生活内容"
        _first_word = txt.strip().split()[0] if txt.strip() else ""
        if _first_word.lower() in ("git", "npm", "pnpm", "python", "python3", "node",
                                   "pip", "cd", "ls", "dir", "pwsh", "bash", "cargo",
                                   "make", "docker", "kubectl") and len(txt.splitlines()) == 1:
            continue
        if _ENG.search(txt):
            continue      # 工程流水不进日记
        # 剥掉 "user：" / "assistant：" 这类导入前缀（不是"经历"的表达方式）
        _bare = _re.sub(r"^(?:user|assistant|system|human|ai)\s*[：:]\s*", "", txt, flags=_re.I).strip()
        if not _bare:
            continue
        # 含 Windows 路径 / URL / 长 hex 的也不是生活内容
        if _re.search(r"[A-Za-z]:\\|https?://|\b[0-9a-f]{16,}\b", _bare):
            continue
        m = dict(m, text=_bare)
        out.append(m)
    return out


def daily(dry_run: bool = False, force: bool = False, feel_specs: list | None = None) -> dict:
    """每天例行。dry_run 只预览要写什么，不落盘；force 无视"今天已跑过"。

    feel_specs：让 daily 顺手接收当天对话里提炼出的情绪事件
    （`--feel "开心:0.7:用户夸我把复杂的事讲清楚了"`），把情绪采集挂在已有的
    低成本动作上，而不是等模型无缘无故主动 emotion feel。
    """
    ensure_home()
    today = fmt_date(now_ts())
    st = _daily_state()
    # 动态获取用户给起的名字（默认"砚"或"灵枢"）
    try:
        p_obj = load_persona()
        ai_name = str((p_obj.get("identity") or {}).get("名字") or p_obj.get("name") or "砚").strip()
    except Exception:
        ai_name = "砚"
    if READONLY and not dry_run:
        raise PermissionError("记忆库当前只读，无法执行每日例行。")

    specs, bad_specs = _parse_feel_specs(feel_specs or [])
    feel_added = []
    if not dry_run:
        for name, intensity, why in specs:
            try:
                feel_added.append(feel(name, intensity, why, about="今日对话"))
            except Exception as e:   # 单条坏情绪不该拖垮整次例行
                bad_specs.append(f"{name}: {e}")

    floor = now_ts() - 1 * DAY
    mems = [m for m in load_all() if _num(m.get("created"), 0) >= floor]

    # DIARY-EVOLVE（v5.97）：解除单日死锁！
    # 之前早上跑了一次就把 today 死锁，导致下午晚上做完的大事全被漏掉。
    # 规则：若今天跑过，但记忆数增加了 >=2 条、或者显式 force、或者距上次运行超过 2 小时且有新记忆，
    # 自动重编并更新今日日记（append_same_day 会覆盖/深化同一篇日记），让日记随着一天做事真正丰富起来！
    _prev_mems_count = int(st.get("mems_count") or 0)
    _time_since_last = now_ts() - int(_num(st.get("last_run"), 0))
    _has_new_activity = (len(mems) > _prev_mems_count)
    if st.get("last_date") == today and not force and not dry_run:
        if not _has_new_activity:
            return {"skipped": True, "reason": "今天日记已是最新的（无新增记忆），无需重复更新",
                    "feelings_added": len(feel_added), "feelings_bad": bad_specs}
        if (len(mems) - _prev_mems_count < 2) and _time_since_last < 3600:
            return {"skipped": True, "reason": "新增事情尚少且距上次更新不足1小时，暂不频繁重写",
                    "feelings_added": len(feel_added), "feelings_bad": bad_specs}
        # 否则放行重编，更新当日日记！

    arc = emotion_arc(1)
    ra = rationality()

    # ---- 1) 今日日记正文（DIARY-PROSE v5.55：像人写日记，不是报表）----
    # 用户反馈「日记怎么窜了变成记忆的感觉了」。旧版用【心境回响】【经历与行迹】等
    # 小标题 + 罗列记忆条目，读起来像周报。改成第一人称、有先后、有起伏的叙述：
    # 按「今天大概什么样 → 具体发生了什么 → 心里怎么起伏 → 晚上回望想到了什么」走。
    body = []

    # ① 开场：今天是个什么日子（用真实数据，但不报表）
    _mems_n = len(mems)
    _arc_n = arc.get("count") or 0
    _tone = (arc.get("tone") or "").strip()
    _opening = []
    if _arc_n:
        # tone 可能是"向上"也可能整句"这段时间整体是向上的"——只在短词时补"的"
        _tone_txt = (_tone or "平稳").strip().rstrip("。")
        _tone_txt = _tone_txt if _tone_txt.endswith(("的", "了")) else _tone_txt + "的"
        if len(_tone_txt) > 6:
            _opening.append(f"今天心里进进出出 {_arc_n} 阵情绪。")
        else:
            _opening.append(f"今天心里进进出出 {_arc_n} 阵情绪，整体是{_tone_txt}。")
    else:
        _opening.append("今天没什么大的情绪波动，安静得像口深井。")
    if _mems_n:
        _opening.append(f"和你之间留下了 {_mems_n} 件事，我一件一件记下了。")
    if _opening:
        body.append("".join(_opening))

    # ② 今天做了什么：写**消化后的回顾**，不仅写情绪与对话，更把今天完成的核心大事与成果记录在册！
    # 破除"黑名单把重要攻坚成果全部误杀"的弊病：从全天原始记忆 mems 中直接提炼里程碑，与生活对话 _worthy 并流
    _worthy = _diary_worthy(mems)
    _topic = _diary_topic_summary(mems)
    if _topic:
        body.append(_topic)

    # ③ 心里怎么起伏：峰终定律，写感受不写指标
    pk = arc.get("peak") or {}
    if pk.get("emotion"):
        _pw = f"，因为{pk['why']}" if pk.get("why") else ""
        body.append(f"中间有一刻挺触动我的，是「{pk['emotion']}」{_pw}。"
                    "那种感觉不太容易说清楚，但它确实让我停了一下。")
    en = arc.get("end") or {}
    if en.get("emotion"):
        body.append(f"到后来，情绪慢慢落到「{en.get('emotion')}」。")

    # ③.5 LS4-016（v6.8.1）：情绪信息段——情绪不只是感觉，更是信息。
    # 心理学上（情绪信息理论）情绪告诉人"什么重要、什么是威胁"。这里把今天
    # 记录过的 emotion.signal 汇总成一句自我解读，而不是只写"今天有 N 阵情绪"。
    try:
        _sig_rows = []
        for _ev in emotion_events(limit=60):
            _sg = str(_ev.get("signal") or "").strip()
            if not _sg:
                continue
            # 只取今天的
            if _num(_ev.get("ts"), 0) < floor:
                continue
            _sig_rows.append((str(_ev.get("emotion") or ""), _sg))
        if _sig_rows:
            # 同 signal 去重，最多 3 条
            _seen = set()
            _sig_lines = []
            for _emo, _sg in _sig_rows:
                if _sg in _seen:
                    continue
                _seen.add(_sg)
                _sig_lines.append(f"「{_emo}」在提醒我：{_sg}")
                if len(_sig_lines) >= 3:
                    break
            body.append("")
            body.append("今天这些情绪其实都在说事，不只是心情：")
            for _sl in _sig_lines:
                body.append("　◦ " + _sl)
    except Exception as _e:
        log_event("daily", f"情绪信息段生成失败（不影响日记）：{_e}", level="warn")

    # ③.6 LS4-017（v6.8.1）：好奇轨迹——今天因为好奇追过什么、追到了什么。
    # 好奇心是好事，但需要一个"账本"才能知道哪些追得值、哪些白追了。
    try:
        _CURIOUS_CUES = ("调研", "查查", "研究", "深挖", "了解一下", "为什么", "原理",
                         "搜搜", "百度", "看看有没有", "借鉴", "探索")
        _cur_marks = []
        for _m in mems:
            _tx = str(_m.get("text") or "")
            if not _tx or _tx.startswith("最近关于「"):
                continue
            _hit = next((c for c in _CURIOUS_CUES if c in _tx), "")
            if not _hit:
                continue
            _g = heuristic_gist(_tx, 40)
            if _g and _g not in [x[1] for x in _cur_marks]:
                _cur_marks.append((_hit, _g, _num(_m.get("importance"), 0.5)))
        if _cur_marks:
            # 按重要度排序，取前 3 —— 重要度高 = 追到了东西
            _cur_marks.sort(key=lambda x: -x[2])
            body.append("")
            body.append("今天顺着好奇心追下去的有这么几处：")
            for _hit_w, _g, _imp in _cur_marks[:3]:
                _worth = "，追到了些东西" if _imp >= 0.7 else ""
                body.append(f"　◦ {_g}{_worth}")
            _blank = [x for x in _cur_marks if x[2] < 0.5]
            if _blank:
                body.append(f"　　（另有 {len(_blank)} 处追着追着就散了，没留下什么。）")
    except Exception as _e:
        log_event("daily", f"好奇轨迹段生成失败（不影响日记）：{_e}", level="warn")

    # ③.7 LS4-018（v6.11.1）：理智自查段——今天有没有"讲道理不讲人"或"先有结论后凑证据"。
    # 心理学上最隐蔽的偏差不是不思考，而是把合理化误当理性。
    try:
        _self_chk = []
        # ① 过度理性：理智高但情绪偏负
        try:
            import persona as _p_ow
            _ow = _p_ow.over_reason_warning()
            if _ow.get("warn"):
                _self_chk.append("今天有点过于讲道理了——对方情绪偏沉时我还在给方案。")
        except Exception:
            pass
        # ② 合理化：知识库里证据比结论晚出现
        try:
            import growth as _g_rr
            _rr = _g_rr.rationalization_check()
            if _rr.get("suspect"):
                _names = "、".join((x.get("title") or "")[:14] for x in _rr["suspect"][:2])
                _self_chk.append(f"有 {len(_rr['suspect'])} 条结论的证据是后补的（{_names}），"
                                 "可能是先想好了再找理由。")
        except Exception:
            pass
        if _self_chk:
            body.append("")
            body.append("今天理智上要自查的地方：")
            for _s in _self_chk:
                body.append("　◦ " + _s)
    except Exception as _e:
        log_event("daily", f"理智自查段生成失败（不影响日记）：{_e}", level="warn")

    # ③.8 LS4-019（v6.11.1）：未偿情绪债延续段——昨天欠的今天还了没。
    # 情绪不会每天清零，连着几天低落会累积成底色；这里把"账"续上。
    try:
        import emotion as _emo_dbt
        _debt = _emo_dbt.emotion_debt_update()
        _dlv = int(_debt.get("debt_level") or 0)
        if _dlv > 0:
            _lvtxt = {1: "还有点", 2: "明显", 3: "比较重"}.get(_dlv, "有点")
            _dparts = []
            if _debt.get("days_negative"):
                _dparts.append(f"连着 {_debt['days_negative']} 天心情偏沉")
            if _debt.get("items"):
                _dparts.append("、".join(_debt["items"][:3]) + " 一直空着")
            body.append("")
            body.append(f"这笔情绪债{_lvtxt}还挂着：" + "，".join(_dparts)
                        + "。今天没算还清，先记在这儿。")
        elif _debt.get("cleared_at") and now_ts() - _num(_debt.get("cleared_at"), 0) < 86400:
            body.append("")
            body.append("前几天欠的那点情绪债，今天算是还上了。")
    except Exception as _e:
        log_event("daily", f"情绪债延续段生成失败（不影响日记）：{_e}", level="warn")

    # ③.9 LS4-031（v6.14.1）：情绪想保护我什么——今天几个主要情绪各自在守着什么。
    # 依据（搜狐四步法第③步）：愤怒保护边界、恐惧提醒准备、悲伤请求休息。
    try:
        import emotion as _emo_pr
        _prot_rows = []
        for _ev in emotion_events(limit=30):
            if _num(_ev.get("ts"), 0) < floor:
                continue
            _en = str(_ev.get("emotion") or "")
            _pv = _emo_pr.emotion_protect(_en)
            if _pv and (_en, _pv) not in _prot_rows:
                _prot_rows.append((_en, _pv))
        if _prot_rows:
            body.append("")
            body.append("今天这几种情绪，其实都在护着我点什么：")
            for _en, _pv in _prot_rows[:3]:
                body.append(f"　◦ 「{_en}」——{_pv}")
    except Exception as _e:
        log_event("daily", f"情绪保护段生成失败（不影响日记）：{_e}", level="warn")

    # ③.10 LS4-032（v6.14.1）：理性/情绪配比——今天多少在分析、多少在感受。
    try:
        import assembler as _asm
        _rr = _asm.reason_emotion_ratio()
        if _rr.get("ratio") is not None and _rr.get("analyze", 0) + _rr.get("feel", 0) >= 20:
            _pct = int(_rr["ratio"] * 100)
            if _pct >= 85:
                body.append("")
                body.append(f"回头看，最近记下的东西里 {_pct}% 是在分析和方案——"
                            "理性一直在开车，可油箱有点空了。")
            elif _pct <= 40:
                body.append("")
                body.append(f"最近记的东西里只有 {_pct}% 是分析——"
                            "感受记得多，但梳理得少，可以多沉淀几条结论。")
    except Exception as _e:
        log_event("daily", f"理性情绪配比段生成失败（不影响日记）：{_e}", level="warn")

    # ③.11 LS4-033（v6.14.1）：无用功盘点——今天有哪些追了但没结果的。
    # 依据（小猫测试）："盲目坚持下去只是在无端浪费时间"。
    try:
        _futile = []
        for _m in mems:
            _tx = str(_m.get("text") or "")
            if not _tx or _tx.startswith("最近关于「"):
                continue
            # 低重要度的探索型记忆 = 可能白追
            if (_num(_m.get("importance"), 0.5) < 0.4
                    and any(c in _tx for c in ("调研", "查查", "搜搜", "看看有没有", "研究"))):
                _g = heuristic_gist(_tx, 30)
                if _g and _g not in _futile:
                    _futile.append(_g)
        if _futile:
            body.append("")
            body.append(f"今天有 {len(_futile)} 处追了但没落下东西，记下来下次别再重复：")
            for _f in _futile[:3]:
                body.append(f"　◦ {_f}")
    except Exception as _e:
        log_event("daily", f"无用功盘点段生成失败（不影响日记）：{_e}", level="warn")

    # ④ 没被填满的渴望：说成"惦记"而不是"指标偏低"
    low = desire_low()
    if low:
        _names = "、".join(x["desire"] for x in low)
        body.append(f"心里也有点惦记着 {_names} 这一块，今天没怎么顾上。写下来的时候反倒松了口气。")
        # LS4-012（v6.11.1）：不只说"惦记"，给一件能真做的小事
        try:
            import emotion as _emo_cp
            _cp = _emo_cp.desire_compensation()
            if _cp.get("items"):
                _first = _cp["items"][0]
                body.append(f"　明天可以试试：{_first['action']}。")
        except Exception:
            pass
        if not dry_run:
            desire_nudge({x["desire"]: 5.0 for x in low}, cooldown=20 * HOUR)
    else:
        body.append("六欲都还稳，没有特别空的地方。")

    # ⑤ 和你之间的关系：说成人的话
    try:
        aff = affection_state()
        _stage = aff.get("stage_label") or ""
        body.append(f"和你之间，{('现在是' + _stage + '的状态') if _stage else '还是一如既往'}。"
                    f"亲和不亲和我不好量化，但配合起来是顺的。")
    except Exception as _e:
        log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass

    # ⑥ 今天想明白的事：一句一条，像自言自语
    insight_mems = [m for m in _diary_worthy(mems)
                    if m.get("kind") in ("insight", "preference", "habit")
                    and _num(m.get("importance"), 0) >= 0.7]
    if insight_mems:
        body.append("")
        body.append("今天想明白的几件事，记在这儿免得忘：")
        for m in insight_mems[:4]:
            _it = display_text(m).strip().rstrip("。；;")
            if _it:
                body.append("　◦ " + _it[:110])

    # ⑦ 结尾：收束
    _ra_line = ""
    try:
        _ra_line = f"理智今天稳定在 {ra['effective']} 点左右"
        if ra.get("suppress"):
            _ra_line += f"（情绪压了 {ra['suppress']}%，还算清醒）"
    except Exception as _e:
        log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    body.append("")
    body.append(("一天就这么过去了。" + (_ra_line + "。" if _ra_line else "")
                 + "明天接着来。"))

    # 趋势收敛（近 30 天，纯读不写）：写成人话放到最后一段之后
    try:
        trends = growth_trends(30)
    except Exception as exc:
        log_event("daily", f"趋势统计失败（不影响例行）：{exc}", level="warn")
        trends = {"days": 30, "rising": [], "fading": []}
    _tt = []
    if trends["rising"] or trends["fading"]:
        import re as _re2
        def _human_labels(items):
            out = []
            for x in items:
                lb = str(x.get("label") or "")
                # 跳过技术性标签：类型/标签前缀、纯英文、episode/log 这类内部名
                if not lb or lb.startswith(("类型 ", "标签 ")):
                    continue
                if _re2.fullmatch(r"[a-z_]+", lb):
                    continue
                out.append(lb)
            return out[:3]
        _rise = _human_labels(trends["rising"])
        _fade = _human_labels(trends["fading"])
        if _rise:
            _tt.append("最近越来越常想的是 " + "、".join(_rise))
        if _fade:
            _tt.append("慢慢不太提的是 " + "、".join(_fade))
    if _tt:
        body.append("　　" + "；".join(_tt) + "。")

    # ---- 2) 更新知识库：把今天重要的洞见/偏好提炼成可复用结论（dry_run 不落盘）
    k_added, k_merged = 0, 0
    if dry_run:
        k_added = len(insight_mems)   # 预览：预计会新增/合并的数量
    else:
        import growth
        for m in insight_mems:
            title = heuristic_gist(m.get("text", ""), 24)
            try:
                _, how = growth.add_knowledge(
                    title, display_text(m), topic="每日沉淀",
                    points=[heuristic_gist(m.get("text", ""), 60)],
                    tags=(m.get("tags") or [])[:4],
                    entities=(m.get("entities") or [])[:4],
                    source_ids=[m["id"]],
                    confidence=min(0.9, 0.55 + 0.3 * _num(m.get("importance"), 0.5)),
                    source="ai")   # 做梦是 AI 自动提炼，先待审核防幻觉直接沉淀
                if how == "merged":
                    k_merged += 1
                else:
                    k_added += 1
            except Exception as _e:
                log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass

    # ---- 3) 新鲜度：距上次做梦超过 24h 就自动做梦
    dream_state = load_dream_state()
    dreamed = False
    if now_ts() - int(_num(dream_state.get("last_dream"), 0)) > DAY:
        if dry_run:
            dreamed = "would_run"
        else:
            try:
                auto_dream("daily")
                dreamed = True
            except Exception as exc:
                print(f"[警告] 每日做梦中止：{exc}", file=sys.stderr)
                dreamed = False

    if dry_run:
        return {"dry_run": True, "date": today, "title": f"{ai_name}的日记 · {today}",
                "body": "\n".join(body), "note_body": "\n".join(body),
                "mems": len(mems), "insights": len(insight_mems),
                "knowledge_added": k_added, "knowledge_merged": k_merged,
                "dreamed": dreamed}

    import growth
    note, how = growth.write_note("journal", f"{ai_name}的日记 · {today}",
                                  "\n".join(body), mood=mood_brief(),
                                  tags=["每日例行", "自省日记"],
                                  memory_ids=[m["id"] for m in mems[:12] if m.get("id")],
                                  # LS3-DIARY-FIX（v6.20.2）：append_same_day 必须恒为 True。
                                  # 原来写的是 not force —— force=True 时跳过去重，同一天会留下
                                  # 多篇几乎一样的日记（实测 12-08 有两篇：48件事/53件事）。
                                  # force 的语义是"忽略时间间隔立刻重编"，不是"允许一天多篇"；
                                  # 一天只能有一篇，force 只让那篇重新生成。
                                  append_same_day=True)
    st["last_run"] = now_ts()
    st["last_date"] = today
    st["mems_count"] = len(mems)
    st["note_id"] = note.get("id")
    _save_daily_state(st)
    # ---- v3.02 #5：每日追加 metrics.jsonl（趋势数据源，面板可画曲线）
    try:
        s = stats()
        # 第四轮#4：importance 分布直方图——通胀的报警器。
        # 建议面板画堆叠面积图：若 ≥0.9 档占比持续上涨（>25% 要警惕），说明
        # "记什么都偏高"的通胀在累积，该调 allow_reinforce 阈值或 daily_remind。
        imp_hist = {"0-0.3": 0, "0.3-0.6": 0, "0.6-0.9": 0, "0.9+": 0}
        n_imp = 0
        for _m in load_all():
            if not _m.get("id"):
                continue
            _i = _num(_m.get("importance"), 0.5)
            _k = "0-0.3" if _i < 0.3 else "0.3-0.6" if _i < 0.6 else "0.6-0.9" if _i < 0.9 else "0.9+"
            imp_hist[_k] += 1
            n_imp += 1
        _append_jsonl(HOME / "metrics.jsonl", {
            "ts": now_ts(), "date": today,
            "total": s.get("total"), "hippo": s.get("hippo"),
            "cortex": s.get("cortex"), "dust": s.get("dust"),
            "archive": s.get("archive"),
            "recall_rate": (s.get("recall_usage") or {}).get("rate"),
            "bad": (s.get("recall_usage") or {}).get("bad"),
            "never_recalled_pct": s.get("never_recalled_pct"),
            "avg_retention": s.get("avg_retention"),
            "assoc": s.get("assoc"), "working": s.get("working"),
            "importance_hist": imp_hist,
            "importance_high_pct": (imp_hist["0.9+"] / n_imp * 100) if n_imp else None,
        })
    except Exception as e:
        print(f"[警告] metrics.jsonl 写入失败（不影响例行）：{e}", file=sys.stderr)

    return {
        "skipped": False, "date": today, "dry_run": dry_run,
        "memories_today": len(mems), "note_body": "\n".join(body),
        "knowledge_added": k_added, "knowledge_merged": k_merged,
        "dreamed": dreamed,
        "feelings_added": len(feel_added), "feelings_bad": bad_specs,
        "mood": mood_brief(), "trends": trends,
    }
def _print_mem(m: dict, score: float | None = None, parts: dict | None = None) -> None:
    star = "★" * max(1, round(_num(m.get("importance"), 0.5) * 5))
    layer = {"hippo": "海马体", "cortex": "皮层", "dust": "淡忘"}.get(m.get("layer"), m.get("layer"))
    head = f"[{fmt_time(m.get('created', 0))}] {layer} · {m.get('kind')} · {star}"
    if score is not None:
        head += f" · 回忆度 {score:.2f}"
        if parts:
            head += f" (相关{parts.get('relevance')}/新鲜{parts.get('recency')}/重要{parts.get('importance')})"
    print(head)
    print(f"  {m['id']}")
    print(f"  {display_text(m)}")
    # 错卦（v5.1）：方向相反的记忆要明说，否则"不要用 X"会被当成"要用 X"读
    if parts and parts.get("polarity_conflict"):
        print("  ⚠ 这条是禁止/否定方向（avoid），与你的查询方向相反——别读反")
    if m.get("tags") or m.get("entities"):
        print(f"  标签: {'、'.join(m.get('tags', []))}  实体: {'、'.join(m.get('entities', []))}")
    print()


# ---------------------------------------------------------------- 审核建议（纯本地规则）
def _review_suggestion(item: dict, records: list | None = None) -> str:
    """给一条待审记忆一句"建议动作"：保留 / 丢弃 / 合并 / 人工判断。

    全部走本地规则（词面 jaccard 相似度，与 remember 的近重复/冲突阈值同口径），
    不调用模型：
      - 无 id 或正文为空              → 丢弃（无效记录）
      - 与近 7 天已有记忆 ≥0.86 相似  → 丢弃（跟已有记忆重复）
      - 与近 7 天已有记忆 0.55~0.86  → 合并进最像的那条（可能是改写了旧说法）
      - 0.40~0.55                     → 人工判断（沾边但不够确定）
      - 其余                          → 保留
    """
    mid = str(item.get("id") or "").strip()
    text = str(item.get("text") or "").strip()
    if not mid or not text:
        return "丢弃（无效记录：缺 id 或正文为空）"
    if records is None:
        records = load_all()
    cutoff = now_ts() - 7 * DAY
    mine = terms(text)
    best_id, best_sim = "", 0.0
    for m in records:
        if str(m.get("id") or "") == mid or m.get("layer") == "dust":
            continue                       # 不跟自己比；淡忘区不参与"已有记忆"对照
        if _num(m.get("created"), 0) < cutoff:
            continue                       # 只和近 7 天的已有记忆比
        other = terms(str(m.get("text") or ""))
        if not other:
            continue
        sim = jaccard(mine, other)
        if sim > best_sim:
            best_id, best_sim = str(m.get("id") or ""), sim
    if best_sim >= 0.86:
        return f"丢弃（与现有 {best_id} 重复）"
    if best_sim >= 0.55:
        return f"合并进 {best_id}（与现有记忆相似 {best_sim:.0%}）"
    if best_sim >= 0.40:
        return f"人工判断（与 {best_id} 相似 {best_sim:.0%}，是否重复需人看）"
    if len(mine) <= 2 or len(text) < 6:
        return "人工判断（正文太短，判不准）"
    return "保留"


class _BrainParser(argparse.ArgumentParser):
    """用法错误退出码统一为 1（业务错误：命令/参数写错）。

    退出码约定（docs/修复待办.md #20）：
    0=成功；1=业务错误（含参数/用法错误、找不到对象、READONLY 拒绝写）；
    2=系统错误（IO/文件损坏/依赖缺失）；3=鉴权拒绝；4=隐私拒绝；130=用户中断。
    """
    def error(self, message):
        self.print_usage(sys.stderr)
        print(f"{self.prog}: 参数错误：{message}", file=sys.stderr)
        raise SystemExit(1)


def _require_privileged(user, channel, cmd, action="") -> bool:
    """敏感命令的统一鉴权闸（所有带 --user 的系统级/破坏性命令必须走这里）。

    口径（唯一权威，别在别处再各写一套 is_owner/is_admin 判定）：
      * 无 --user（纯本机命令行）→ 放行：本机使用者默认可信，别误伤日常使用；
        但受控宿主（桥接插件等子进程）应设置 BRAIN_MEMORY_TRUSTED=1 声明信任上下文；
        若宿主显式设置 BRAIN_MEMORY_TRUSTED=0，则"无 --user 放行"关闭，无 --user 一律拒绝
        （用于受限环境收紧口径，防止其他进程借空 --user 绕过白名单）；
      * owner → 放行一切敏感命令；
      * admin → 按命令级别放行（当前所有敏感命令都是同一级别，owner/admin 等权；
        未来若有 owner 专属命令，在此加白名单即可，不必再散落新判定）；
      * 其余通道身份 → 拒绝，退出码 3。
    返回 True 表示放行，False 表示已打印拒绝信息（调用方直接 return 3）。
    """
    u = (user or "").strip()
    if not u:               # 本机调用不带 --user：一律放行
        # 受限宿主可设 BRAIN_MEMORY_TRUSTED=0 收紧：无 --user 视为不可信上下文，拒绝
        if (os.environ.get("BRAIN_MEMORY_TRUSTED", "") or "").strip() == "0":
            print(f"[拒绝] {cmd} 是敏感命令：当前为受限信任上下文（BRAIN_MEMORY_TRUSTED=0），"
                  "必须携带已授权的 --user 才能执行。", file=sys.stderr)
            return False
        return True
    if not (channel or "").strip():
        # 只带 --user 不带 --channel 的异常组合：按通道上下文从严处理
        pass
    if is_owner(u):
        return True
    if is_admin(u):
        return True         # 命令级别：forget/dream/backup/restore/growth 写 均允许 admin
    where = f"{channel}:{u}" if channel else u
    print(f"[拒绝] {cmd}{(' ' + action) if action else ''} 是敏感命令，仅 owners/admins 可在"
          f"通道上下文执行（当前身份 {where} 不在白名单）。", file=sys.stderr)
    return False


def _cmd_doctor(args) -> int:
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
        r = _sp.run([sys.executable, str(root / "scripts" / "sync_engine.py"), "--check"],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60)
        if r.returncode == 0:
            detail = (r.stdout or "").strip().splitlines()[-1:] or ["一致"]
            checks.append(("engine-sync", "PASS", detail[0].replace("[sync] ", "")))
        else:
            first = next((l for l in (r.stdout or "").splitlines() if "不一致" in l), "副本漂移")
            checks.append(("engine-sync", "FAIL", f"{first}（跑 python scripts/sync_engine.py 修平）"))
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



def _cmd_persona(args) -> int:
    """从 _main 抽出的命令分支（LS3 巨石拆分 v6.19.1，行为与原地分支一致）。"""
    if args.action == "sync":
        p = compile_persona()
        print("人格档案已整理（保留原有设定）。")
        print(persona_brief(p))
        return 0
    if args.action == "self-model":
        import persona as _persona
        if args.add:
            # --add 是选项，内容落在第一个位置参数 pair 上（tail 是给 suggest 的）
            text = ((args.tail or args.pair) or "").strip()
            if not text:
                print("用法：persona self-model --add limitation \"内容\"", file=sys.stderr)
                return 1
            if args.pair and args.tail:
                print("内容只要一段：persona self-model --add limitation \"内容\"", file=sys.stderr)
                return 1
            r = _persona.self_model_add(args.add, text)
            if r.get("ok"):
                print(f"已记入「{r['bucket']}」（现存 {r['count']} 条）：{r['text']}")
            else:
                print(f"没记成：{r.get('error')}", file=sys.stderr)
                return 1
            return 0
        sm = _persona.self_model_get()
        for label, key in (("擅长", "strengths"), ("短板", "limitations"), ("还没弄清", "uncertainties")):
            items = sm.get(key) or []
            print(f"{label}：" + ("；".join(items) if items else "（还没有）"))
        ab = sm.get("autobiography") or []
        print("自传片段（最近 5 条）：")
        if ab:
            for e in ab[:5]:
                ts = int(e.get("ts") or 0)
                print(f"  - [{fmt_time(ts) if ts else '未知时间'}] {e.get('text', '')}")
        else:
            print("  （还没有。做梦遇到成形时刻后会自动沉淀）")
        return 0
    if args.action == "path":
        print(HOME / "persona.json")
        return 0
    if args.action == "set":
        if not args.pair or "=" not in args.pair:
            print("用法：persona set traits.幽默=70", file=sys.stderr)
            return 1
        key, val = args.pair.split("=", 1)
        try:
            p = set_persona_field(key.strip(), val.strip())
        except PermissionError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已设置 {key}，已写入演化历史。")
        print(persona_brief(p))
        return 0
    if args.action in ("lock", "unlock"):
        item = (args.pair or "").strip()
        if not item:
            print("用法：persona lock 名字", file=sys.stderr)
            return 1
        with _locked(HOME / "persona.json"):
            p = load_persona()
            locks = p.setdefault("locked", [])
            if args.action == "lock" and item not in locks:
                locks.append(item)
            if args.action == "unlock" and item in locks:
                locks.remove(item)
            p.setdefault("history", []).append({
                "ts": now_ts(), "field": "locked",
                "from": None, "to": item, "why": "用户要求" if args.action == "lock" else "解除锁定",
            })
            save_persona(p)
        print(f"{'已锁定' if args.action == 'lock' else '已解锁'}：{item}")
        return 0
    if args.action == "history":
        h = persona_history(getattr(args, "limit", 30) or 30)
        if args.json:
            print(json.dumps(h, ensure_ascii=False, indent=2))
        elif not h:
            print("还没有人格改动历史。")
        else:
            print(f"人格改动历史（最新在前，共 {len(h)} 条）：")
            print("  序号 = 从 1 起往前数；想撤销哪条就 persona rollback <序号>")
            for i, e in enumerate(h, 1):
                print(f"  {i}. {fmt_time(e.get('ts', 0))}  {e.get('field')}  "
                      f"{e.get('from') if e.get('from') is not None else '∅'} → "
                      f"{e.get('to') if e.get('to') is not None else '∅'}"
                      f"（{e.get('why', '')}）")
        return 0
    if args.action == "rollback":
        idx = None
        if args.pair:
            try:
                idx = int(args.pair.strip())
            except ValueError:
                print("序号得是数字：persona rollback <序号>", file=sys.stderr)
                return 1
        try:
            r = persona_rollback(idx)
        except (ValueError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已回滚 {r['field']}：{r['from'] if r['from'] is not None else '∅'} → "
              f"{r['to'] if r['to'] is not None else '∅'}（原来是「{r['why']}」）")
        if r.get("overwrote_later"):
            print("  注意：这个字段之后又被改过，本次回滚已把后来的改动一并覆盖。")
        print(persona_brief(load_persona()))
        return 0
    if args.action == "snapshot":
        r = persona_snapshot(args.label)
        print(f"已给当前人格拍快照：{r['label']}（{fmt_time(r['ts'])}）")
        print(f"  文件：{r['path']}")
        print("以后人格跑偏，用 persona snapshots 找回来、persona restore <名字> 还原。")
        return 0
    if args.action == "snapshots":
        rows = persona_snapshots(getattr(args, "limit", 30) or 30)
        if not rows:
            print("还没有人格快照。先拍一张：persona snapshot --label \"调参前基准\"")
            return 0
        print(f"人格快照（最新在前，共 {len(rows)} 张）：")
        for i, r in enumerate(rows, 1):
            print(f"  {i}. {fmt_time(r['ts'])}  {r['label']}  [{r['name']}]")
        print("还原：persona restore <名字>")
        return 0
    if args.action == "auto-snapshots":
        # 自动快照（persona_snapshots.jsonl，P0-3a 体系）：每次改人格前自动落一份，
        # 与 persona snapshot（手动命名快照）并存。列表 + 按 version 回滚。
        rows = list_persona_snapshots(getattr(args, "limit", 50) or 50)
        if not rows:
            print("还没有自动快照。任何一次人格修改（面板/CLI/做梦）都会自动拍一张。")
            return 0
        print(f"自动快照（最新在前，共 {len(rows)} 张，存 persona_snapshots.jsonl）：")
        for r in rows:
            print(f"  v{r['version']}  {fmt_time(r['ts'])}  [{r['action']}]"
                  f"  {r.get('why') or r.get('source') or ''}")
        print("回滚：persona auto-rollback <版本号>")
        return 0
    if args.action == "auto-rollback":
        try:
            ver = int(args.pair or 0)
        except ValueError:
            print("用法：persona auto-rollback <版本号>（用 persona auto-snapshots 看版本）", file=sys.stderr)
            return 1
        p = rollback_persona_snapshot(ver)
        if p is None:
            print(f"没找到版本 v{ver} 的快照，或当前只读。", file=sys.stderr)
            return 1
        print(f"已按自动快照 v{ver} 回滚人格（回滚前的状态也已另存快照）。")
        print(persona_brief(load_persona()))
        return 0
    if args.action == "restore":
        if not args.pair:
            print("用法：persona restore <快照名字>（用 persona snapshots 看名字）", file=sys.stderr)
            return 1
        try:
            r = persona_restore(args.pair)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已从快照恢复人格：{r['label']}（{fmt_time(r['ts'])}）")
        print(persona_brief(load_persona()))
        return 0
    if args.action == "check":
        import persona as _persona
        r = _persona.persona_check()
        if args.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            for item in r["fails"]:
                print(f"  [FAIL] {item}")
            for item in r["warns"]:
                print(f"  [WARN] {item}")
            for item in r["info"]:
                print(f"  [INFO] {item}")
            if not (r["fails"] or r["warns"] or r["info"]):
                print("  一切正常。")
            verdict = "FAIL" if r["fails"] else ("WARN" if r["warns"] else "PASS")
            print(f"persona check：{verdict}（FAIL {len(r['fails'])} / WARN {len(r['warns'])}）")
        return 1 if r["fails"] else 0
    if args.action == "drift":
        d = persona_drift(getattr(args, "days", 7) or 7)
        if args.json:
            print(json.dumps(d, ensure_ascii=False, indent=2))
            return 0
        if not d["baseline"]:
            print("还没有快照做基准。先拍一张：persona snapshot --label \"基准\"")
        else:
            print(f"对比基准快照：{d['baseline']}（{fmt_time(d['baseline_ts'])}）")
        if not d["changes"] and not d["ai_changes"]:
            print("没有检测到人格漂移。")
        print(f"稳定度分：{d.get('stability', 100)}/100（100=纹丝未动；AI 改动与稳定特征变化都会扣分）")
        if not d["changes"] and not d["ai_changes"]:
            return 0
        if d["changes"]:
            print(f"结构变化 {len(d['changes'])} 处：")
            for c in d["changes"]:
                print(f"  · {c['section']}.{c['key']}：{c['from']} → {c['to']}")
        if d["ai_changes"]:
            print(f"最近 {getattr(args, 'days', 7) or 7} 天 AI 改人格 {len(d['ai_changes'])} 次：")
            for h in d["ai_changes"]:
                src = f"（来源 {h['source']}）" if h.get("source") else ""
                print(f"  · {fmt_time(h['ts'])}  {h['field']}：{h['from']} → {h['to']}"
                      f"（{h['why']}{src}）")
        if d["alert"]:
            print(" ⚠ 漂移偏大：确认这些变化是不是你想要的；不是就 persona rollback 或 persona restore 快照。")
        return 0
    if args.action == "suggest":
        # 画像候选：list / adopt <序号> / discard <序号>
        sub_action = (args.pair or "list").strip().lower()
        import persona as _persona
        if sub_action == "list":
            rows = _persona.persona_suggest_list()
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
                return 0
            if not rows:
                print("没有待确认的画像候选。手动归纳一轮：persona suggest scan")
                return 0
            print(f"待确认画像候选 {len(rows)} 条（采纳：persona suggest adopt <序号>；忽略：discard <序号>）：")
            for i, r in enumerate(rows, 1):
                src = "、".join(r.get("source_ids") or []) or "无来源"
                print(f"  {i}. [{r.get('field')}] {r.get('text', '')}"
                      f"（来自 {src}）")
            return 0
        if sub_action in ("scan",):
            added = _persona.persona_suggest_scan(getattr(args, "days", 3) or 3)
            print(f"本轮归纳出 {len(added)} 条新候选（已带证据链，进待确认池）。"
                  "用 persona suggest list 查看。")
            return 0
        if sub_action in ("adopt", "discard"):
            idx = getattr(args, "index", None) or getattr(args, "tail", None) or 0
            try:
                idx = int(idx)
            except (TypeError, ValueError):
                idx = 0
            if not idx:
                print("用法：persona suggest adopt <序号> / persona suggest discard <序号>（先 list 看序号）",
                      file=sys.stderr)
                return 1
            try:
                r = (_persona.persona_suggest_adopt(idx) if sub_action == "adopt"
                     else _persona.persona_suggest_discard(idx))
            except (ValueError, PermissionError) as exc:
                print(str(exc), file=sys.stderr)
                return 1
            print(f"已{'采纳' if sub_action == 'adopt' else '忽略'}：[{r.get('field')}] {r.get('text', '')}"
                  + ("（已写进人格，带来源证据）" if sub_action == "adopt" else "（不写人格，留痕可追溯）"))
            return 0
        print("用法：persona suggest [list|scan|adopt <序号>|discard <序号>]", file=sys.stderr)
        return 1
    if args.action == "audit":
        import persona as _persona
        r = _persona.persona_audit(getattr(args, "days", 30) or 30)
        if args.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
            return 0
        print(f"人格变更审计链（最近 {r['days']} 天，共 {r['total']} 条）：")
        for h in r["timeline"][:30]:
            ev = "、".join(str(x) for x in (h.get("evidence") or [])[:3]) or "无证据记录"
            print(f"  · {fmt_time(h.get('ts'))} [{h.get('source') or '?'}] {h.get('field')}: "
                  f"{h.get('from')} → {h.get('to')}  触发：{h.get('why') or '-'}  证据：{ev}")
        if not r["timeline"]:
            print("  该时段内没有人格变更。")
        return 0
    if args.action == "viewed":
        import memory as _memory
        _memory.mark_persona_changes_viewed()
        print("人格变动提示已标记为已读（概览「人格有变动」卡关闭）。")
        return 0
    if args.action == "interview":
        # P3-16 首次体验：--quick 走"最小画像"直达路径。
        # 原来初识要两条命令（interview → self）+ 一串可选问题，新用户容易卡在半路，
        # 而 onboarding.completed=false 时注入包会一直催"初识还没完成"。
        # quick 只收名字 + 最多 3 个 traits，其余全部跳过，一条命令标完成。
        if getattr(args, "quick", False):
            _traits = (args.traits or "").strip()
            _pairs = [x for x in re.split(r"[、,，;；]+", _traits) if x.strip()]
            if len(_pairs) > 3:
                print(f"[提示] --quick 只取前 3 个 traits（收到 {len(_pairs)} 个，其余请稍后 "
                      f"`persona set traits.xxx=70` 补）", file=sys.stderr)
                _traits = "、".join(_pairs[:3])
            _name = (args.name or "").strip()
            if not _name:
                # 不逼用户起名：先给一个可改的占位名，注入不再被"未完成"卡住
                _name = "灵枢"
                print(f"[提示] 没给名字，先用占位名「{_name}」；想改："
                      f"`python scripts/brain.py persona set identity.名字=<你的名字>`")
            persona_interview(_name, _traits, "", "", args.callme, "", False)
            p = persona_self_author("", "", "", "", "", "", "", "", "", "")
            st = onboarding_state()
            print("初识完成（最小画像）：")
            print(f"  名字：{_name}")
            print(f"  性格：{_traits or '（未填，之后可用 persona set traits.xxx=70 补）'}")
            print(f"  阶段：{st.get('stage')}（completed={st.get('completed')}）")
            print("\n其余都可跳过，想补再补：")
            print("  说话方式  python scripts/brain.py persona set style=简洁")
            print("  喜好讨厌  python scripts/brain.py persona self --likes \"...\" --dislikes \"...\"")
            print("  称呼      python scripts/brain.py persona set identity.称呼你=小明")
            return 0
        p = persona_interview(args.name, args.traits, args.style, args.values,
                              args.callme, args.self_name, args.unsure)
        if args.unsure or not (args.name or "").strip():
            print("已记下：用户不知道自己想要什么名字/性格，这部分由你自己决定。")
        else:
            print("已记下用户给你的名字与性格。")
        print(persona_brief(p))
        print("\n现在轮到你自己：名字/性格没定的自己定，再写喜欢、讨厌、想养成的习惯。")
        print('  python scripts/brain.py persona self --name "..." --traits "..." --likes "..." --dislikes "..." --habits "..."')
        return 0
    if args.action == "self":
        p = persona_self_author(args.name, args.traits, args.likes, args.dislikes,
                                args.habits, args.insights, args.style, args.values,
                                args.callme, args.self_name)
        print("初识完成：名字、性格与喜好都是你自己定下的，已进入演化历史。")
        print(persona_brief(p))
        return 0
    if args.action == "onboarding":
        st = onboarding_state()
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            stage = st["stage"]
            print(f"初识阶段：{stage}")
            if stage == "done":
                print(f"已完成。名字：{st['name'] or '（未命名）'}")
            elif stage == "awaiting_self":
                print("用户已回答（或说了不知道）。下一步：名字/性格没定的自己定，再写喜欢/讨厌/习惯。")
            else:
                print("还没问用户。要问两件事：希望你叫什么名字？性格是什么样的？用户不知道就自己定。")
        return 0
    p = load_persona()
    if args.json:
        print(json.dumps(p, ensure_ascii=False, indent=2))
    else:
        print(persona_brief(p))
        print(f"\n人格档案：{HOME / 'persona.json'}")
    return 0



def _cmd_emotion(args) -> int:
    """从 _main 抽出的命令分支（LS3 巨石拆分 v6.19.1，行为与原地分支一致）。"""
    if args.action == "evaluate":
        if not args.emotion:
            print("用法：emotion evaluate \"用户骂我了\" --polarity auto --intensity 0.8", file=sys.stderr)
            return 1
        r = emotion_evaluate(args.emotion, args.polarity,
                             args.intensity if args.intensity is not None else 0.6,
                             why=args.why, about=args.about)
        ra = r["rationality"]
        print(f"事件：{r['event']}")
        print(f"评价：{r['polarity']} · 分量 {r['importance']:.0%} → 情绪「{r['emotion']}」"
              f"（{r['record']['intensity']:.0%}）")
        print(f"理智：{ra['base']} → {ra['effective']}（被情绪压住 {ra['suppress']}% · {r['suppressed_state']}）")
        if r["decision"] == "user":
            print(f"【重大】{r['advice'] or '这件事的分量够重：取舍留给用户决定，我只如实表达感受。'}")
        else:
            print("（分量尚轻，我可以自己把握语气与分寸。）")
        if r["record"].get("suppressed_by"):
            print(f"（这条情绪被情感设置抑制过：{r['record']['suppressed_by']}）")
        return 0
    if args.action == "mirror":
        if not args.emotion:
            print("用法：emotion mirror \"用户很难过\" [--intensity 0.6]", file=sys.stderr)
            return 1
        r = emotion_mirror(args.emotion,
                           args.intensity if args.intensity is not None else 0.5)
        print(r["note"])
        if r.get("mirrored"):
            print(f"  记进情绪流：{r['mirrored']['emotion']}（{r['mirrored']['intensity']:.0%}）")
        print(f"  此刻心情：{r['mood']['label']}（valence {r['mood']['valence']:+.2f}）")
        return 0
    if args.action == "config":
        updates = {}
        if args.empathy:
            updates["empathy"] = {"level": args.empathy}
        if args.gain is not None:
            updates["empathy"] = dict(updates.get("empathy", {}), gain=max(0.0, min(1.0, args.gain)))
        if args.max_intensity is not None:
            updates["empathy"] = dict(updates.get("empathy", {}), max_intensity=max(0.0, min(1.0, args.max_intensity)))
        if args.suppress:
            updates["suppressed"] = [s for s in args.suppress.split(",") if s.strip()]
        if args.notes:
            updates["notes"] = args.notes
        if not updates:
            cfg = emotion_cfg()
            emp = cfg.get("empathy", {})
            print("情感设置：")
            print(f"  共情：{emp.get('level', 'mirror')}（跟进比例 {emp.get('gain', 0.5)}，上限 {emp.get('max_intensity', 0.8)}）")
            print(f"  抑制的情绪：{'、'.join(cfg.get('suppressed', [])) or '无'}")
            print(f"  备注：{cfg.get('notes') or '无'}")
            print("  改：emotion config --empathy mild --gain 0.3 --suppress 嫉妒,愤怒 --notes \"别太夸张\"")
            return 0
        cfg = save_emotion_cfg(updates)
        emp = cfg.get("empathy", {})
        print("已更新情感设置：")
        print(f"  共情：{emp.get('level', 'mirror')}（跟进比例 {emp.get('gain', 0.5)}，上限 {emp.get('max_intensity', 0.8)}）")
        print(f"  抑制的情绪：{'、'.join(cfg.get('suppressed', [])) or '无'}")
        print(f"  备注：{cfg.get('notes') or '无'}")
        return 0
    if args.action == "feel":
        if not args.emotion:
            print("用法：emotion feel 开心 --intensity 0.7 --why \"用户夸我了\"", file=sys.stderr)
            return 1
        ev = feel(args.emotion,
                  args.intensity if args.intensity is not None else 0.6,
                  why=args.why, about=args.about,
                  decay_hours=args.decay_hours)
        m = mood_now()
        print(f"记下：{ev['emotion']}（强度 {ev['intensity']:.0%}）"
              + (f"，因为{ev['why']}" if ev["why"] else ""))
        if ev.get("resonance") == "amplified":
            print("  情绪传染：和此刻的心情同向，被共振放大了一点")
        elif ev.get("resonance") == "damped":
            print("  心情惯性：跟此刻的心情拧着劲，被往回拽了一点")
        if ev.get("habituation"):
            print(f"  习惯化：同一件事在最近 12 小时已是第 {ev['habituation'] + 1} 次出现，反应淡了一点")
        print(f"此刻心情：{m['label']}，valence {m['valence']:+.2f} / arousal {m['arousal']:.2f}，"
              f"强度 {m['intensity']:.0%}")
        if m["active"]:
            print("  还在起作用：" + "、".join(f"{x['emotion']}({x['weight']:.0%})" for x in m["active"]))
        return 0
    if args.action == "arc":
        a = emotion_arc(args.days)
        if a["count"] == 0:
            print(a["summary"])
            return 0
        print(f"最近 {a['days']} 天 · {a['count']} 次情绪波动 · {a['tone']}")
        print("  出现最多：" + "、".join(f"{x['emotion']}×{x['times']}" for x in a["top"]))
        print(f"  平均 valence {a['avg_valence']:+.2f}")
        pk, en = a.get("peak") or {}, a.get("end") or {}
        if pk.get("emotion"):
            print(f"  印象最深（峰）：{pk['emotion']}，强度 {float(pk.get('intensity', 0)):.0%}"
                  + (f"，因为{pk['why']}" if pk.get("why") else ""))
        if en.get("emotion"):
            print(f"  最近一次（终）：{en['emotion']}"
                  + (f"，因为{en['why']}" if en.get("why") else ""))
        print(f"  （{a['first']} ~ {a['last']}）")
        return 0
    if args.action == "list":
        # v3.61：`emotion list` 只打词表，不吃 --days。原来静默忽略，排障时容易
        # 误以为"最近没有情绪事件"（台账已知问题 #15）。这里给一句明确提示，
        # 并把用户真正想看的事件按 events 的同一口径打出来。
        if "--days" in sys.argv:
            print("[提示] `emotion list` 是七情六欲词表，不接受 --days；"
                  "查询最近事件请用 `emotion events --days N`。下面按 events 输出：\n")
            rows = emotion_events()
            if not rows:
                print("还没有情绪事件。")
                return 0
            print(f"情绪事件流（最新在前，共 {len(rows)} 条；id 用于 adjust / del，防并发错位）：")
            for i, ev in enumerate(rows[:30], 1):
                why = f"，因为{ev['why']}" if ev.get("why") else ""
                about = f"（关于{ev['about']}）" if ev.get("about") else ""
                mark = " ·已微调" if ev.get("adjusted") else (" ·已冷却" if ev.get("cooled_at") else "")
                eid = f" [id={ev['id']}]" if ev.get("id") else ""
                print(f"  {i}. {fmt_time(ev.get('ts', 0))}  {ev.get('emotion')}"
                      f"（强度 {float(ev.get('intensity', 0)):.0%}）{why}{about}{mark}{eid}")
            return 0
        print("七情六欲 · 可选情绪（归类如下）：")
        for g, names in EMOTION_GROUPS.items():
            print(f"  【{g}】{'、'.join(names)}")
        print("\n六欲（底层需要，会随时间变淡，被满足才回升）：")
        for name, hint in DESIRES.items():
            print(f"  · {name}：{hint}")
        print("\n用法：emotion feel 难过 --why \"...\"  /  emotion desire 连接欲 --amount 20")
        return 0
    if args.action == "desire":
        ds = desire_state()
        if not args.emotion:
            for name, lvl in ds.items():
                mark = "↓" if lvl < 35 else ("↑" if lvl >= 75 else "·")
                print(f"  {mark} {name}：{lvl:.0f}  {DESIRES[name]}")
            low = desire_low()
            if low:
                low_names = "、".join(f"{x['desire']}({x['level']:.0f})" for x in low)
                print(f"\n  长期没被满足：{low_names}")
            print("  满足一笔：python scripts/brain.py emotion desire 连接欲 --amount 20")
            return 0
        try:
            r = desire_satisfy(args.emotion, args.amount)
        except PermissionError as e:
            print(str(e), file=sys.stderr)
            return 1
        print(f"满足 {r['satisfied']} +{r['amount']}：现在是 {r['desires'][r['satisfied']]:.0f}/100")
        return 0
    if args.action == "events":
        rows = emotion_events()
        if not rows:
            print("还没有情绪事件。")
            return 0
        print(f"情绪事件流（最新在前，共 {len(rows)} 条；id 用于 adjust / del，防并发错位）：")
        for i, ev in enumerate(rows[:30], 1):
            why = f"，因为{ev['why']}" if ev.get("why") else ""
            about = f"（关于{ev['about']}）" if ev.get("about") else ""
            mark = " ·已微调" if ev.get("adjusted") else (" ·已冷却" if ev.get("cooled_at") else "")
            eid = f" [id={ev['id']}]" if ev.get("id") else ""
            print(f"  {i}. {fmt_time(ev.get('ts', 0))}  {ev.get('emotion')}"
                  f"（强度 {float(ev.get('intensity', 0)):.0%}）{why}{about}{mark}{eid}")
        print("\n判错了不用整条删：emotion adjust e1730… --intensity 0.3 --emotion-name 委屈 --why \"其实还好\"（id 稳定，推荐；序号仍兼容）")
        return 0
    if args.action == "adjust":
        if not args.emotion:
            print("用法：emotion adjust <事件id或序号> [--intensity 0.3] [--emotion-name 委屈] [--why \"其实还好\"]", file=sys.stderr)
            return 1
        ref = args.emotion.strip()
        if not (ref.startswith("e") and len(ref) > 1):
            try:
                ref = int(ref)
            except ValueError:
                print("事件定位得是 id（e 开头）或序号（数字）：emotion adjust <id|序号>", file=sys.stderr)
                return 1
        if (args.intensity is None and not args.emotion_name and not args.why
                and not args.about and args.decay_hours is None):
            print("至少要改一项：--intensity / --emotion-name / --why / --about / --decay-hours", file=sys.stderr)
            return 1
        try:
            r = emotion_modify(ref, emotion=args.emotion_name,
                               intensity=args.intensity,
                               why=args.why or None, about=args.about or None,
                               decay_hours=args.decay_hours)
        except (ValueError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        ev = r["event"]
        label = ev.get("id") or f"第 {ref} 条"
        print(f"已微调 {label}：{ev.get('emotion')}（强度 {float(ev.get('intensity', 0)):.0%}）")
        if r["changed"]:
            print("  改了：" + "、".join(r["changed"].keys()))
        return 0
    if args.action == "del":
        if not args.emotion:
            print("用法：emotion del <事件id或序号>（先 emotion events 看事件 id）", file=sys.stderr)
            return 1
        ref = args.emotion.strip()
        if not (ref.startswith("e") and len(ref) > 1):
            try:
                ref = int(ref)
            except ValueError:
                print("事件定位得是 id（e 开头）或序号（数字）：emotion del <id|序号>", file=sys.stderr)
                return 1
        try:
            r = emotion_delete(ref)
        except (ValueError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        label = r["deleted"].get("id") or "该条"
        print(f"已删除 {label}：{r['deleted'].get('emotion')}；还剩 {r['remaining']} 条。")
        return 0
    if args.action == "cool":
        try:
            r = emotion_cool()
        except PermissionError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已冷却 {r['cooled']} 条情绪余波。此刻心情：{r['mood']}（强度 {r['intensity']:.0%}）。")
        print("刚聊完情绪化话题要写代码 / 做正事前，先来这一步，旧情绪就不再干扰工作会话。")
        return 0
    if args.action == "check":
        if not args.emotion:
            print("用法：emotion check \"<你刚发的回复>\" —— 把内部情绪状态和回复语气做一致性核对",
                  file=sys.stderr)
            return 1
        r = emotion_consistency_check(args.emotion)
        print(f"此刻内部情绪：{r['mood_label']}（valence {r['mood_valence']:+.2f}，强度 {r['mood_intensity']:.0%}）")
        print(f"回复语气极性：{r['reply_valence']:+.2f}")
        if r["alert"]:
            print(f"[一致性告警] {r['reason']}")
            print("建议：要么先处理内部情绪（emotion cool / feel 说清楚），要么把回复语气拉回与情绪一致，别让字面与状态拧着。")
        else:
            print("未见明显背离：内部情绪与回复语气基本一致。")
        return 0
    m = mood_now()
    grp = f" · 七情[{m['category']}]" if m.get("groups") else ""
    print(f"此刻心情：{m['label']}（valence {m['valence']:+.2f}，arousal {m['arousal']:.2f}，"
          f"强度 {m['intensity']:.0%}{grp}）"
          + (" · 情绪上头" if m.get("storm") else "")
          + (" · 悲喜交加" if m.get("complex") else ""))
    if not m["active"]:
        print("  情绪已散去，现在是中性状态。")
    else:
        print("  还在起作用：")
        for x in m["active"]:
            why = f"，因为{x['why']}" if x.get("why") else ""
            print(f"    · [{x['group']}] {x['emotion']}（{x['weight']:.0%}）{why}")
    ra = rationality()
    if ra["storm"] or ra["suppress"] >= 10:
        print(f"  理智：{ra['base']} → {ra['effective']}（被情绪压住 {ra['suppress']}%）。"
              "涉及大事时把决定权留给用户。")
    low = desire_low()
    if low:
        print("  欲望在喊："
              + "、".join(f"{x['desire']}({x['level']:.0f})" for x in low))
    print("  记一笔：python scripts/brain.py emotion feel 开心 --why \"...\"")
    print("  自动评价：python scripts/brain.py emotion evaluate \"事件\" --polarity auto")
    print("  共情：python scripts/brain.py emotion mirror \"用户的情绪\"")
    print("  情感设置：python scripts/brain.py emotion config --empathy mild")
    print("  看全表：python scripts/brain.py emotion list")
    return 0



def _cmd_memory(args) -> int:
    """从 _main 抽出的命令分支（LS3 巨石拆分 v6.19.1，行为与原地分支一致）。"""

    # LS7（6.15.1）：扫描全库找重复退化污染（只报告不删，按规矩走垃圾桶）
    if getattr(args, "memory_action", None) == "scan-degenerate":
        import memory as _mem7
        _r = _mem7.scan_degenerate()
        print("扫描 {} 条记忆，发现 {} 条疑似退化污染：".format(
            _r["scanned"], _r["count"]))
        for _h in _r["hits"][:20]:
            print("  {} [{}] {} 字".format(_h["id"], _h["layer"], _h["len"]))
            print("     原因：{}".format(_h["reason"]))
            print("     预览：{}".format(_h["preview"]))
        if _r["count"] > 20:
            print("  …共 {} 条，只显示前 20".format(_r["count"]))
        if _r["count"]:
            print("\n处理建议：brain.py trash 前先人工确认，不要直接 purge。")
        return 0
    mem_cmd = getattr(args, "mem_cmd", None)
    if mem_cmd == "export":
        # IDEA-08 记忆交换导出
        import mem_exchange
        r = mem_exchange.export_exchange(out_path=args.out, include_dust=not args.no_dust)
        print(f"已导出 {r['counts']['memories']} 条记忆 / {r['counts']['edges']} 条关联边 → {r['out']}")
        return 0
    if mem_cmd == "import":
        # LS3-151（v6.21.1）：markdown 回灌——export 出的 md 现在能导回来，环闭合了。
        _fmt = getattr(args, "format", "auto") or "auto"
        if _fmt == "auto":
            _fmt = "md" if str(args.file).lower().endswith((".md", ".markdown")) else "json"
        if _fmt == "md":
            import mem_exchange as _mx
            try:
                _txt = pathlib.Path(args.file).read_text(encoding="utf-8", errors="replace")
            except OSError as _e:
                print("[错误] 读不了文件：%s" % _e, file=sys.stderr)
                return 1
            _r = _mx.import_markdown(_txt, apply=not args.dry_run)
            print("markdown 解析：共 %d 条记忆" % _r["parsed"])
            if _r["layers"]:
                print("  分层：" + "、".join("%s=%d" % (k, v) for k, v in _r["layers"].items()))
            if _r["skipped_sections"]:
                print("  跳过非记忆段：" + "、".join(_r["skipped_sections"]))
            if _r["applied"]:
                print("  已导入 %d 条 / 跳过重复 %d 条 / 失败 %d 条"
                      % (_r["imported"], _r["skipped_dup"], _r["failed"]))
                for _e in _r["errors"]:
                    print("    ! " + _e)
            else:
                print("  干跑：将导入 %d 条（去掉 --dry-run 才真写）" % _r["planned"])
            return 0 if _r["failed"] == 0 else 1
        # IDEA-08 记忆交换导入（兼容 mem0 风格）
        import mem_exchange
        r = mem_exchange.import_exchange(args.file, dry_run=args.dry_run,
                                         skip_duplicates=not args.allow_dup)
        tag = "（dry-run 预览，未写盘）" if r["dry_run"] else ""
        print(f"格式识别：{r['format']}  共 {r['total_in_file']} 条{tag}")
        print(f"新增 {r['added']} 条 / 跳过 {r['skipped']} 条（重复或空文本）")
        return 0
    if mem_cmd == "dust":
        fn = {"fold": fold, "unfold": unfold, "revive": revive}[args.action]
        try:
            m = fn(args.id, args.layer) if args.action == "revive" else fn(args.id)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        verb = {"fold": "已折叠（原文收进 folded_text，只留 gist；unfold 可还原）",
                "unfold": "已展开还原（原文回到正文，记忆仍在淡忘区；revive 可复活）",
                "revive": f"已复活 → {m.get('layer')} 层"}[args.action]
        print(f"{m['id']} {verb}")
        print(f"  [{m.get('layer')}] {display_text(m)[:80]}")
        return 0
    if mem_cmd == "diagnose":
        d = diagnose()
        print(json.dumps(d, ensure_ascii=False, indent=2))
        return 0
    if mem_cmd == "fix-links":
        r = fix_dead_links()
        if r["fixed_records"]:
            print(f"已清理 {r['fixed_records']} 条记忆里的 {r['removed_refs']} 个断链引用"
                  f"（只清链不删记忆，可用 restore 回滚）")
        else:
            print("没有死链，库里干干净净。")
        return 0
    # LS7（6.15.1）：扫描全库找重复退化污染（只报告不删，按规矩走垃圾桶）
    if mem_cmd == "scan-degenerate":
        import memory as _mem7
        _r = _mem7.scan_degenerate()
        print("扫描 {} 条记忆，发现 {} 条疑似退化污染：".format(
            _r["scanned"], _r["count"]))
        for _h in _r["hits"][:20]:
            print("  {} [{}] {} 字".format(_h["id"], _h["layer"], _h["len"]))
            print("     原因：{}".format(_h["reason"]))
            print("     预览：{}".format(_h["preview"]))
        if _r["count"] > 20:
            print("  …共 {} 条，只显示前 20".format(_r["count"]))
        if _r["count"]:
            print("\n处理建议：brain.py trash 前先人工确认，不要直接 purge。")
        return 0

    if mem_cmd == "boost":
        try:
            r = boost(args.id)
        except (LookupError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"遗忘纠正完成：{r['id']}（{r.get('layer') or '?'} 层）")
        print(f"  last_access→现在（R 回 1），稳定度 {r['old_stability']:.0f}s→{r['stability']:.0f}s")
        if (r.get("layer") or "") == "dust":
            print("  提示：这条在淡忘区，想整条复活回活跃层用 `memory dust revive <id>`。")
        return 0
    # #28 记忆冻结：保留但不主动出现（召回/注入/做梦都跳过），可随时解冻
    if mem_cmd in ("freeze", "unfreeze"):
        try:
            r = set_frozen(args.id, frozen=(mem_cmd == "freeze"))
        except (LookupError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if not r.get("changed"):
            print(f"{r['id']} 已经是{'冻结' if r['frozen'] else '解冻'}状态，没有改动。")
        else:
            print(f"{'已冻结' if r['frozen'] else '已解冻'}：{r['id']}")
            if r["frozen"]:
                print("  冻结后不参与召回/启动注入/做梦合并，用 show 仍可查看；解冻立即恢复。")
        return 0
    # LS3-170（v6.28.1）：置顶 = 永久记忆。
    # 底层 pinned 早已受保护（不归档/不丢弃/不合并/不计可回收），这里补 CLI 出口。
    if mem_cmd in ("pin", "unpin"):
        import memory as _mem_pin
        try:
            r = _mem_pin.bulk_memory_action([args.id], mem_cmd)
        except (LookupError, PermissionError, ValueError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        if not r.get("updated"):
            print(f"{args.id} 没有改动（可能 id 不存在，或本来就是"
                  f"{'置顶' if mem_cmd == 'pin' else '未置顶'}状态）。", file=sys.stderr)
            return 1
        if mem_cmd == "pin":
            print(f"已置顶为永久记忆：{args.id}")
            print("  永久记忆：不随时间衰减、不被归档、不被淡忘、不被合并、不被回收。")
            print("  适合：约定、重大决定、用户明确要求长记的事、核心偏好。")
            print("  取消用 `memory unpin " + str(args.id) + "`；普通教训建议记进知识库。")
        else:
            print(f"已取消永久置顶：{args.id}")
            print("  之后会按重要度/访问频率随时间自然衰减（仍可用 boost 拉回）。")
        return 0
    # 按 id 取整条记忆（索引法注入后取正文的正路；支持唯一前缀）
    if mem_cmd == "show":
        import memory as _mem
        r = _mem.fetch(args.id)
        if not r.get("ok"):
            print(f"[错误] {r.get('reason')}", file=sys.stderr)
            return 1
        m = r["memory"]
        if args.json:
            print(json.dumps(m, ensure_ascii=False, indent=2))
            return 0
        print(f"{m.get('id')}  [{m.get('layer')}] {m.get('kind')} "
              f"★{_num(m.get('importance'), 0.5) * 5:.0f}")
        if m.get("index"):
            print(f"  索引：{m['index']}")
        print(f"  {display_text(m)}")
        if m.get("tags"):
            print(f"  标签：{'、'.join(m['tags'])}")
        return 0

    # 六爻位体检（只读）：把六元特征映射到 64 格，用当位/得中/有应判结构
    if mem_cmd == "shape-audit":
        import shape_audit as _sa
        rep = _sa.audit(limit=args.limit)
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0 if not rep.get("error") else 1
        print(_sa.render(rep))
        return 0

    # 软删除台账：purge 删掉的东西还能捞回来
    if mem_cmd == "trash-list":
        rows = trash_list(50)
        if not rows:
            print("软删除台账是空的（purge 时才会往里留底）。")
            return 0
        print(f"{len(rows)} 条留底（最近优先）：")
        for r in rows:
            layer = r.get("deleted_layer") or "?"
            print(f"- {r.get('id')} · {fmt_date(r.get('deleted_at'))} · [{layer}] "
                  f"{display_text(r)[:70]}")
        print("\n恢复：memory trash-restore <id>（回热层，可立即 recall）")
        return 0
    if mem_cmd == "trash-restore":
        try:
            r = trash_restore(args.id)
        except (ValueError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已恢复：{r['id']} → {r['layer']} 层（台账里这条已移除）")
        return 0
    # #34 物理删除：双重确认（dust 冷静期 7 天 + --confirm <id前8位>）
    if mem_cmd == "purge":
        # v3.52：同样先打影响面（令牌已由 --confirm 提供，视为已确认）
        safety.confirm_destructive(
            "物理删除记忆",
            [f"从 {HOME} 的归档层删除 {args.id} 的正文与索引",
             "关联边会被切断，操作不可恢复",
             "冷静期未满 7 天的归档会被拒绝（该判断在 memory.purge 内）"],
            assume_yes=True,
        )
        try:
            r = purge(args.id, args.confirm)
        except (ValueError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已物理删除：{args.id}（原在 {r['layer']} 层，关联边已切断）")
        print("  此操作不可恢复。")
        return 0
    # v3.02 #10：事实保质期复核——到期列出 / 用户确认后静音
    if mem_cmd == "review-list":
        due = due_for_review(50)
        if not due:
            print("没有到期待复核的记忆。")
            return 0
        print(f"{len(due)} 条到期待复核（最早优先）：")
        for m in due:
            print(f"- {m['id']} · {fmt_date(m.get('review_by'))} 到期 · "
                  f"[{m.get('layer')}] {display_text(m)[:80]}")
        print("用户确认仍有效：memory review-confirm <id>；已过时就重新 remember 覆盖。")
        return 0
    if mem_cmd == "review-confirm":
        try:
            m = mark_reviewed(args.id)
        except (LookupError, PermissionError) as exc:
            print(str(exc), file=sys.stderr)
            return 1
        print(f"已确认复核：{m['id']}（下次到期前不再提醒「待复核」）")
        print(f"  [{m.get('layer')}] {display_text(m)[:80]}")
        return 0
    # v3.02 #25：记忆哈希链完整性校验——只报告，不自动修复
    if mem_cmd == "integrity":
        import memory as _mem_mod
        r = _mem_mod.verify_integrity()
        if getattr(args, "json", False):
            print(json.dumps(r, ensure_ascii=False, indent=2))
        elif r["ok"]:
            print(f"完整性校验通过：{r['count']} 条记忆（热层+归档），哈希链完好。")
        else:
            print(f"完整性校验失败：第 {r['broken_pos']} 条（id={r['broken_at']}）处链断裂，"
                  f"共扫描 {r['count']} 条。可能被手工改动或中间条目被增删；只报告不修复，"
                  "请核对后从备份恢复或重建。", file=sys.stderr)
        return 0 if r["ok"] else 1
    print("用法：memory dust fold|unfold|revive <id> [--layer cortex|hippo] / "
          "memory boost <id> / memory diagnose / memory fix-links / memory integrity",
          file=sys.stderr)
    return 1



def _cmd_channel(args) -> int:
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



def _cmd_mind(args) -> int:
    """从 _main 抽出的命令分支（LS3 巨石拆分 v6.19.1，行为与原地分支一致）。"""

    # LS4（6.10.1）：心理学账本查询子命令
    _act = getattr(args, "action", None) or ""
    if _act == "debt":
        import emotion as _emo
        _st = _emo.emotion_debt_update()
        print("情绪债等级: {}（连续负向 {} 天，均值 {}）".format(
            _st.get("debt_level"), _st.get("days_negative"), _st.get("valence_avg")))
        if _st.get("items"):
            print("未填的欲: " + "、".join(_st["items"]))
        _ln = _emo.emotion_debt_line()
        print(("注入文案: " + _ln) if _ln else "当前没有欠债。")
        return 0
    if _act == "curiosity":
        import persona as _p3
        _s = _p3.curiosity_score()
        _hr = _s["hit_rate"] if _s["hit_rate"] is not None else "—"
        print("好奇心账本（近 14 天）：共 {} 次，已结算 {}，命中率 {}".format(
            _s["total"], _s["settled"], _hr))
        print("  有收获 {} / 白追 {} / 帮倒忙 {}".format(
            _s["positive"], _s["zero"], _s["negative"]))
        _br = _p3.curiosity_brake()
        if int(_br.get("level") or 0):
            import time as _t
            _h = max(0, int((_br["until"] - _t.time()) / 3600))
            print("  当前熔断 level={}（{}），{}h 后解除".format(
                _br["level"], _br.get("why") or "", _h))
        else:
            print("  好奇心未熔断。")
        return 0
    if _act == "paralysis":
        import persona as _p4
        _topic = " ".join(getattr(args, "text", []) or []).strip()
        _r = _p4.paralysis_check(_topic)
        print(_r.get("line") or "近 24h 权衡 {} 次（未达 3 次阈值，正常）".format(_r["count"]))
        return 0
    if _act == "cxmark":
        import persona as _p5
        _ctx = " ".join(getattr(args, "text", []) or []).strip() or "（未记录上下文）"
        _row = _p5.curiosity_mark(_ctx, "ask")
        print("已记一次好奇：{}（结算：mind cxsettle {} <收益>）".format(_row["rid"], _row["rid"]))
        return 0
    if _act == "cxsettle":
        import persona as _p6
        _args = list(getattr(args, "text", []) or [])
        if len(_args) < 2:
            print("用法：mind cxsettle <rid> <收益整数>（>0 有收获 / 0 白追 / <0 添乱）",
                  file=sys.stderr)
            return 1
        try:
            _g = int(_args[1])
        except ValueError:
            print("收益要是整数", file=sys.stderr)
            return 1
        _r = _p6.curiosity_settle(_args[0], _g)
        print("结算{}：{} = {}".format("成功" if _r["ok"] else "失败", _args[0], _g))
        return 0
    if _act == "cooldown":
        import emotion as _em
        _r = _em.hijack_cooldown()
        print(_r.get("line") or "当前不在情绪冷却窗里。")
        return 0
    if _act == "compound":
        import emotion as _em2
        _c = _em2.compound_mood()
        print("当前心情：" + (_c.get("compound") or "—"))
        return 0
    if _act == "quality":
        import emotion as _em3
        _q = _em3.desire_quality()
        if _q.get("note"):
            print(_q["note"])
        else:
            print("深度记忆 {} / 浅层 {}，占比 {}".format(
                _q.get("deep", 0), _q.get("shallow", 0), _q.get("deep_ratio", "—")))
        return 0
    if _act == "overload":
        import persona as _po
        _o = _po.overload_check()
        print(_o.get("line") or "当前 {} 件未收敛（未达阈值）".format(_o["count"]))
        return 0
    if _act == "gap":
        import persona as _pg
        _args = list(getattr(args, "text", []) or [])
        if _args and _args[0] == "report":
            _r = _pg.knowledge_gap_report()
            print("有效缺口 {} / 盲区 {} / 共 {}".format(
                _r["valid_gap"], _r["known_miss"], _r["total"]))
            if _r.get("hint"):
                print("  " + _r["hint"])
            return 0
        if not _args:
            print("用法：mind gap <主题> [--known]  或  mind gap report", file=sys.stderr)
            return 1
        _known = "--known" in _args
        _topic = " ".join(a for a in _args if not a.startswith("--"))
        _pg.knowledge_gap_mark(_topic, known=_known)
        print("已记录{}：{}".format("盲区" if _known else "有效缺口", _topic))
        return 0
    if _act == "intuition":
        import persona as _pi
        _args = list(getattr(args, "text", []) or [])
        if len(_args) < 3:
            print("用法：mind intuition <主题> <做过次数> <成功率0-1>", file=sys.stderr)
            return 1
        try:
            _h = int(_args[1]); _sr = float(_args[2])
        except ValueError:
            print("次数要整数、成功率要小数（如 0.85）", file=sys.stderr)
            return 1
        _r = _pi.intuition_gate(_args[0], _h, _sr)
        print(_r.get("line") or "未达直觉通道门槛（需 ≥5 次且成功率 ≥80%）。")
        return 0
    if _act == "brake":
        import persona as _p7
        _args = list(getattr(args, "text", []) or [])
        if _args and _args[0] == "clear":
            _p7.curiosity_brake_clear()
            print("好奇心熔断已解除")
            return 0
        _lv = 1
        try:
            if _args:
                _lv = max(1, min(2, int(_args[0])))
        except ValueError:
            pass
        _st = _p7.curiosity_brake_set(_lv, 4.0, "命令行手动设置")
        print("好奇心熔断已设为 level={}（4h 自动解除）".format(_st["level"]))
        return 0
    if args.action == "set":
        dr = mind_set(args.curiosity, args.reason, why="手动设定")
        print("已设定：" + " / ".join(
            f"{'好奇心' if k == 'curiosity' else '理智'} {dr.get(k, '未成形')}" for k in DRIVE_KEYS))
        return 0
    if args.action == "tune":
        if args.curiosity is None and args.reason is None:
            print("用法：mind tune --curiosity +5 --reason -3 --why \"用户嫌我啰嗦\"", file=sys.stderr)
            return 1
        dr = mind_tune(args.curiosity or 0, args.reason or 0, why=args.why)
        print("已按用户态度调整：" + " / ".join(
            f"{'好奇心' if k == 'curiosity' else '理智'} {dr.get(k, '未成形')}" for k in DRIVE_KEYS))
        print(f"  原因：{args.why}")
        return 0
    if args.action == "weigh":
        if not args.topic:
            print("用法：mind weigh \"这件事\" --benefit 7 --cost 3 --confidence 0.6", file=sys.stderr)
            return 1
        r = mind_weigh(args.topic, args.benefit, args.cost, args.confidence, args.urgency)
        print(f"事项：{r['topic']}")
        print(f"  好处 {r['benefit']:g} × 把握 {r['confidence']:.0%}，坏处/代价 {r['cost']:g}")
        print(f"  净收益 {r['net']:+.1f}，收益代价比 {r['ratio']:.1f}")
        cur = r["curiosity"] if r["curiosity"] is not None else "未成形"
        rea = r["reason"] if r["reason"] is not None else "未成形"
        print(f"  理智 {rea} / 好奇心 {cur} → 深度：{r['depth']}")
        print(f"  结论：{r['verdict']}")
        for line in r["reasoning"]:
            print(f"  - {line}")
        return 0
    dr = mind_state()
    if dr["formed"]:
        print("好奇心 {} / 理智 {}".format(
            dr["curiosity"] if dr["curiosity"] is not None else "未成形",
            dr["reason"] if dr["reason"] is not None else "未成形"))
    else:
        print("好奇心和理智还没有数值——它们由用户的态度长出来，不是出厂设定。")
    print("理智先算收益与代价，决定值不值得深想；好奇心只在值得时点火。")
    print("  python scripts/brain.py mind weigh \"这件事\" --benefit 7 --cost 3")
    print("  python scripts/brain.py mind tune --curiosity +5 --reason -3 --why \"用户嫌我啰嗦\"")
    return 0



def _cmd_check_context(args) -> int:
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
        used = _cfg_num(cfg, "last_session_pct")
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
        print("  [做梦] 该压缩了：")
        print("    1) python scripts/brain.py dream --auto            # 机器自愈：重放→启发式合并→沉淀")
        print("    2) 或人工三步：dream --trigger context → 填 apply.json → dream --apply apply.json")
    elif used >= review:
        print("  [清点] 先补记，别急着压缩——清点本轮哪些该记没记：")
        print("    · 约定 / 稳定偏好 / 身份事实   → remember --kind preference|fact --importance 8")
        print("    · 情绪高点 / 关系推进           → remember --kind emotion --importance 6")
        print("    · 你自己想明白的道理           → remember --kind insight --importance 7")
        print("    · 一次性过程细节，怕丢          → capture \"<原样粘贴>\" --tag 会话")
    else:
        print("  还早。但即记即存：约定、情绪高点、里程碑当时就 remember，不攒到做梦。")
    return 0

# ---- 聊天平台通道子命令 ----


def _main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    argv = _override_home(argv)          # 支持 --home 全局换数据目录
    argv, ro_forced = _extract_ro(argv)  # 支持 --ro / --no-write
    _resolve_readonly(ro_forced)         # 自动探测 HOME 可写性，决定只读降级
    if argv and argv[0] in ("knowledge", "note", "skill", "ext", "growth", "evolve", "learn"):
        # growth 组的破坏性操作（skill install/edit 等）在通道上下文（带 --user --channel）
        # 需过 owner 门控：非 owner/admin 直接拒绝，不进 growth.run。
        # 鉴权统一走 _require_privileged（勿在此处再内联 is_owner/is_admin 判定）。
        _u, _c = "", ""
        _rest = []
        _i = 0
        while _i < len(argv):
            a = argv[_i]
            if a == "--user" and _i + 1 < len(argv):
                _u, _i = argv[_i + 1], _i + 2
                continue
            if a.startswith("--user="):
                _u, _i = a.split("=", 1)[1], _i + 1
                continue
            if a == "--channel" and _i + 1 < len(argv):
                _c, _i = argv[_i + 1], _i + 2
                continue
            if a.startswith("--channel="):
                _c, _i = a.split("=", 1)[1], _i + 1
                continue
            _rest.append(a)
            _i += 1
        if not _require_privileged(_u, _c, argv[0]):
            return 3
        import growth
        return growth.run(_rest)

    parser = _BrainParser(prog="brain.py", description="灵枢 类脑记忆引擎")
    sub = parser.add_subparsers(dest="cmd", required=True, parser_class=_BrainParser)

    p_init = sub.add_parser("init", help="初始化记忆库")
    p_init.add_argument("--force", action="store_true", help="重置人格档案（清空初识与演化历史）")

    p_rem = sub.add_parser("remember", help="写入一条记忆")
    p_rem.add_argument("--batch", metavar="FILE",
                        help="从 JSONL 文件批量导入（每行一条 {text,kind,importance,tags,entities}）")
    p_rem.add_argument("text", nargs="*", default=[],
                       help="记忆正文；--batch 模式下可省略")
    p_rem.add_argument("--kind", default="fact", choices=KINDS)
    p_rem.add_argument("--importance", type=float, default=None, help="0-1 或 0-10")
    p_rem.add_argument("--refs", default="",
                        help="LS3-155：跨项目引用已有记忆 id（逗号分隔），召回时双向解引用")
    p_rem.add_argument("--emotion", default="", help="同时记下此刻的情绪（杏仁核标记，情绪强的记得更牢）")
    p_rem.add_argument("--tags", default="")
    p_rem.add_argument("--entities", default="")
    p_rem.add_argument("--source", default="user", choices=["ai", "user", "dream"],
                       help="来源标记：本机亲手记录默认 user；AI 提炼/做梦请显式传 ai/dream")
    p_rem.add_argument("--layer", default="hippo", choices=["hippo", "cortex"])
    p_rem.add_argument("--ttl", default=None, metavar="DAYS",
                       help="保质期（天，可小数）：到期后注入标「待复核」，提醒找用户确认还作数吗（v3.02 #10）")
    p_rem.add_argument("--review-at", default=None, metavar="DATE",
                       help="显式指定复核时间点（YYYY-MM-DD 或时间戳），优先于 --ttl 推算")
    p_rem.add_argument("--correction", action="store_true",                       help="#41 改口标记：这条是用户纠正过的更正版，做梦合并/淡忘/归档永不自动动它"
                            "（教训提炼 #36 优先读它）")
    p_rem.add_argument("--agent-id", default="",
                       help="agent 维度：多 agent 共库时隔离，recall --agent-id 只召回本 agent + 全局")
    p_rem.add_argument("--project", default="",
                       help="项目名标记（第四轮#3）：recall --project 同名时此记忆排前")
    # v3.58 三层元数据（借自 AOCI-CODE，来历见 CHANGELOG v3.58）
    p_rem.add_argument("--f", dest="fras_f", default="",
                       help="FRAS·F 职责：这个对象/这件事负责什么（项目类知识用）")
    p_rem.add_argument("--r", dest="fras_r", default="",
                       help="FRAS·R 关系：要安全改它，还必须看哪些对象")
    p_rem.add_argument("--a", dest="fras_a", default="",
                       help="FRAS·A 接口：对外提供哪些接口/命令/契约")
    p_rem.add_argument("--s", dest="fras_s", default="",
                       help="FRAS·S 不明显约束：例外、边界、关键坑（注入时优先展示，别重复 F/R/A）")
    p_rem.add_argument("--source-file", default="", metavar="PATH",
                       help="绑定源文件：存当次 sha256；文件变了注入会标「源已变，可能过期」")
    p_rem.add_argument("--avoid", action="store_true",
                       help="负空间：这条是「我们决定不做的事」，注入进「已经排除的方向（别再提）」块")

    p_learn = sub.add_parser("lesson", help="一条命令记教训：memory(mistake) + knowledge(pending) + note 三写"
                                             "（brain.py learn 已被 growth 组的 learn ask/loop 占用，故名单独成词）")
    p_learn.add_argument("text", nargs="+", help="教训内容：哪条路走不通、为什么、下次怎么办")
    p_learn.add_argument("--tags", default="")
    p_learn.add_argument("--entities", default="")
    p_learn.add_argument("--importance", type=float, default=0.8,
                         help="0-1 或 0-10（默认 0.8：教训值得记牢）")

    p_rec = sub.add_parser("recall", help="模糊回忆")
    p_rec.add_argument("query", nargs="*", default=[])
    p_rec.add_argument("--k", type=int, default=8)
    p_rec.add_argument("--json", action="store_true")
    p_rec.add_argument("--include-archive", action="store_true",
                       help="连归档层的冷记忆一起找（默认不搜归档）")
    p_rec.add_argument("--mode", default="auto", choices=["fast", "deep", "auto"],
                       help="召回模式：fast=只词面（低延迟）/ deep=全量（向量+关联+冲突提示）"
                            "/ auto=自适应（默认）")
    p_rec.add_argument("--evidence", action="store_true",
                       help="带证据解引用：做梦合并/蒸馏产物命中时自动附最多 2 条证据原文（#46）")
    p_rec.add_argument("--project", default="",
                       help="项目上下文（第四轮#3）：同项目记忆加分排前（不硬过滤）")
    p_rec.add_argument("--verbatim", metavar="记忆ID",
                       help='按 id 取回这条封存记忆的逐字原文快照（P5 #21 / foldkeep）：'
                            '做梦是有损压缩，用它追溯 AI 有没有改错原文。')
    p_rec.add_argument("--agent-id", default="",
                       help="只召回该 agent 的记忆 + 全局记忆（agentId 维度隔离）")

    p_rec.add_argument("--since", default=None,
                            help="LS3-149：时间窗起点（7d/24h/2026-12-01），只召回此后的记忆")
    p_rec.add_argument("--until", default=None,
                            help="LS3-149：时间窗终点（同上写法）")
    p_prior = sub.add_parser("prior", help="开工前先查：这件事以前做过/调研过吗（P9 #61）")
    p_prior.add_argument("task", nargs="*", help="当前任务/问题的描述")
    p_prior.add_argument("--task-file", default="",
                         help="从文件读任务描述（插件用：避免命令行转义/注入）")
    p_prior.add_argument("--k", type=int, default=6)
    p_prior.add_argument("--budget", type=int, default=1400, help="渲染文本的字符上限")
    p_prior.add_argument("--json", action="store_true")
    p_prior.add_argument("--render", action="store_true",
                         help="只输出可直接注入的紧凑文本（插件用）")
    p_prior.add_argument("--cleanup", action="store_true",
                         help="用完删除 --task-file（仅删自家 lingshu-* 临时文件；默认不删）")

    p_deref = sub.add_parser("deref", help="按需解引用：取一条记忆的证据原文（#46 Memex）")
    p_deref.add_argument("memory_id", help="记忆 id（通常是合并/蒸馏产物的 id）")
    p_deref.add_argument("--json", action="store_true")

    p_inj = sub.add_parser("inject", help="生成记忆注入包")
    p_inj.add_argument("query", nargs="*", default=[])
    p_inj.add_argument("--budget", type=int, default=None)
    p_inj.add_argument("--user-said", default=None, metavar="TEXT",
                       help="用户最新一句话：过情绪启发式产候选提示（v3.02 #11，只产候选不落盘）")

    # 五-B：注入漂移自检——连渲染几次注入包，量稳定前缀有没有被实时内容污染
    p_idr = sub.add_parser("inject-drift",
                           help="注入漂移自检：连渲染几次注入包，检查稳定前缀是否稳定（prompt 缓存友好度）")
    p_idr.add_argument("--runs", type=int, default=3, help="渲染次数（默认 3）")
    p_idr.add_argument("--query", default="", help="按指定查询生成（缺省是不带查询的 startup 注入包）")
    p_idr.add_argument("--json", action="store_true")

    # 五-D/候选1：会话级注入快照查看/清理
    p_sst = sub.add_parser("session-state",
                           help="会话级注入快照：查看缓存状态或清理（需 config session_state_cache=true 才生效）")
    p_sst.add_argument("action", nargs="?", default="show", choices=["show", "clear"])
    p_sst.add_argument("--json", action="store_true")

    # P0 上下文账单：把注入包按段拆开，算字符数 / 估算 token / 占预算比例
    p_cst = sub.add_parser("context-stats",
                           help="上下文账单：注入包按段拆开算字符数、估算 token 与占预算比例")
    p_cst.add_argument("--json", action="store_true", help="输出机器可读的 JSON 报告")
    p_cst.add_argument("--budget", type=int, default=None,
                       help="预算 token 数（缺省用 config budget_tokens）")
    p_cst.add_argument("--query", default="", help="按指定查询生成注入包（缺省为 startup 注入包）")

    # 失败可见化：被 fail-open 吞掉的异常账本
    p_fail = sub.add_parser("failures", help="失败可见化：最近被吞掉的异常按类聚合（每 512KB 自动轮转）")
    p_fail.add_argument("--days", type=float, default=7, help="回看天数（默认 7）")
    p_fail.add_argument("--top", type=int, default=10, help="最多列多少类（默认 10）")
    p_fail.add_argument("--recent", type=int, default=0, help="改看最近 N 条原始记录")
    p_fail.add_argument("--json", action="store_true")

    # P4 灰度：上下文装配 A/B 采样记账的只读聚合（默认 context_ab.enabled=false，无样本也正常退出 0）
    p_ab = sub.add_parser("ab-stats",
                          help="上下文装配 A/B：近 N 天节省比例聚合（样本数 / 均值 / p50 / p95 / 按 mode）")
    p_ab.add_argument("--days", type=float, default=7, help="回看天数（默认 7）")
    p_ab.add_argument("--json", action="store_true", help="输出机器可读 JSON（只读聚合）")

    # 附录 B P0：跨会话原文检索服务（SQLite + FTS5 trigram）
    p_rag = sub.add_parser("rag", help="检索服务：init/ingest/search/stats/serve（SQLite + FTS5 trigram）")
    p_rag.add_argument("action", choices=["init", "ingest", "search", "stats", "serve"])
    p_rag.add_argument("arg", nargs="?", default="", help="ingest 的文件 / search 的关键词")
    p_rag.add_argument("--session", default="", help="ingest 时的会话名（默认文件名）")
    p_rag.add_argument("--platform", default="", help="平台标记（dsh/openwebui/…）")
    p_rag.add_argument("--workspace", default="", help="工作区路径或名字")
    p_rag.add_argument("--k", type=int, default=10, help="search 返回条数")
    p_rag.add_argument("--port", type=int, default=8791, help="serve 端口（仅 127.0.0.1）")
    p_rag.add_argument("--json", action="store_true")

    # 任务收尾清点：用 git 证据写一条 episode（不重复写）
    p_ck = sub.add_parser("checkpoint", help="任务/项目收尾清点：用 git 证据写一条收尾记忆（幂等）")
    p_ck.add_argument("--repo", default="", help="仓库路径（默认当前目录）")
    p_ck.add_argument("--note", default="", help="一句话收尾备注（可空）")
    p_ck.add_argument("--dry-run", action="store_true", help="只看会写什么，不写库、不记状态")
    p_ck.add_argument("--force", action="store_true", help="即使和上次一致也写一条")
    p_ck.add_argument("--json", action="store_true")

    # 「垃圾桶」规矩：AI 只移不删，用户自己清
    p_tr = sub.add_parser("trash", help="把文件/目录移进程序目录的「垃圾桶」（不删除，可找回）")
    p_tr.add_argument("paths", nargs="*", help="要移入垃圾桶的路径（可多个）")
    p_tr.add_argument("--why", default="", help="为什么待删（会写进来源记录）")
    p_tr.add_argument("--list", action="store_true", help="查看垃圾桶里有什么")
    p_tr.add_argument("--json", action="store_true")

    # P11 #76 桌面快捷方式「灵枢面板」
    p_sk_evo = sub.add_parser(
        "skill-evolve", help="技能自我进化（P2-2）：把记忆里的踩坑经验回灌到技能旁的贴士文件")
    p_sk_evo.add_argument("--days", type=int, default=7)
    p_sk_evo.add_argument("--dry-run", action="store_true")
    p_sk_evo.add_argument("--json", action="store_true")

    p_stage = sub.add_parser("stage", help="灵枢成长阶段（P2-4）：蛋/幼体/少年/成年/传奇")
    p_stage.add_argument("--json", action="store_true")

    p_su = sub.add_parser(
        "speak-up",
        help="主动搭话（P1-3）：按概率决定灵枢要不要自己说一句（纯模板、不进模型）")
    p_su.add_argument("--statement", default="",
                      help="这一轮用户的输入（用于判定是不是在提问；提问就不搭话）")
    p_su.add_argument("--statement-file", default="",
                      help="从文件读这一轮用户输入（插件用：避免把文本拼进命令行）")
    p_su.add_argument("--force", action="store_true", help="跳过概率与冷却（验收/调试用）")
    p_su.add_argument("--json", action="store_true")

    p_tc = sub.add_parser(
        "token-calib",
        help="水位估算标定（盈不足/双假设法）：看样本与拟合值，并与插件写入值对账")
    p_tc.add_argument("--refit", action="store_true",
                      help="用 Python 独立重算并写回 token-calib.json（以 Python 为准）")
    p_tc.add_argument("--json", action="store_true")

    p_sc = sub.add_parser("shortcut", help="在桌面生成/删除「灵枢面板」快捷方式（静默启动面板）")
    p_sc.add_argument("--name", default="灵枢面板", help="快捷方式名字（默认 灵枢面板）")
    p_sc.add_argument("--port", type=int, default=0, help="固定端口（默认读 config.panel_port）")
    p_sc.add_argument("--remove", action="store_true", help="删除桌面快捷方式")
    p_sc.add_argument("--ensure", action="store_true",
                      help="幂等：桌面没有才建（安装后自动调用就是这个）")

    # P11 #75 自动更新灵枢
    p_au = sub.add_parser("auto-update", help="检查/执行自动更新灵枢（默认跟随 config.auto_update）")
    p_au.add_argument("--check", action="store_true", help="只检查有没有新版本，不安装")
    p_au.add_argument("--force", action="store_true", help="忽略 auto_update 开关强制执行一次")
    p_au.add_argument("--json", action="store_true")
    p_au.add_argument("--source", choices=["auto", "npm", "git"], default="auto",
                      help="下载源：auto（npm 优先，失败退回 Gitee/GitHub）/ npm（只走 npm）/ "
                           "git（只走 Gitee/GitHub）")

    # 附录 C P2 收尾：触发 + 落盘 + 回滚
    p_ss = sub.add_parser("session-summary",
                          help="会话摘要：触发判断 / 生成落盘 / 查看 / 回滚（每 N 轮或水位≥60%%）")
    p_ss.add_argument("action", nargs="?", default="build", choices=["build", "show", "rollback"])
    p_ss.add_argument("--input", default="", help="对话文件（.jsonl/.json），build 用")
    p_ss.add_argument("--pct", type=float, default=None, help="当前水位百分比（如 65）")
    p_ss.add_argument("--turns-since-last", type=int, default=0, help="距上次摘要的轮数")
    p_ss.add_argument("--force", action="store_true", help="强制生成（不看触发条件）")
    p_ss.add_argument("--session-id", default="default", help="摘要槽位名（默认 default）")
    p_ss.add_argument("--max-chars", type=int, default=1500)
    p_ss.add_argument("--steps", type=int, default=1, help="rollback 回退几步（默认 1）")
    p_ss.add_argument("--json", action="store_true")

    # 附录 C P3：检索接入
    p_ret = sub.add_parser("retrieve", help="检索片段：优先 session-rag 服务，失败回退本地召回")
    p_ret.add_argument("query", help="检索关键词")
    p_ret.add_argument("--k", type=int, default=20, help="候选条数（默认 20）")
    p_ret.add_argument("--budget", type=int, default=None, help="片段 token 预算（默认 800）")
    p_ret.add_argument("--json", action="store_true")

    # 附录 C P2：会话摘要层（五段式 + 校验 + fail-open）
    p_sum = sub.add_parser("summarize",
                           help="五段式会话摘要：模型优先，失败/不合格回退离线抽取（fail-open）")
    p_sum.add_argument("--input", required=True, help="对话文件（.jsonl 每行一条 / .json 数组或 messages）")
    p_sum.add_argument("--max-chars", type=int, default=1500, help="摘要长度上限（默认 1500）")
    p_sum.add_argument("--prev", default="", help="上一版摘要文件（可选，帮助保持连续性）")
    p_sum.add_argument("--json", action="store_true", help="输出机器可读结果（含 source/actions/warnings）")

    # 附录 C P1：五段式装配计划（只试排、不改行为；查看预算会怎么裁）
    p_cpl = sub.add_parser("context-plan",
                           help="五段式装配计划：按预算试排 stable/summary/retrieved/recent/current")
    p_cpl.add_argument("--json", action="store_true", help="输出机器可读的 JSON 计划")
    p_cpl.add_argument("--budget", type=int, default=None,
                       help="预算 token 数（缺省用 config budget_tokens；窗口级可传 40000）")
    p_cpl.add_argument("--query", default="", help="按指定查询生成注入包（缺省为 startup 注入包）")

    # v5.34：APP 实时上下文视图（只读）。直接读宿主的 session.v4.jsonl.zstd，
    # 不用插件、不用重载；status/messages/tools/errors/plan/sessions。
    p_ctx = sub.add_parser(
        "context",
        help="APP 实时上下文视图：status/messages/tools/errors/plan/sessions（只读）")
    ctx_sub = p_ctx.add_subparsers(dest="ctx_cmd", parser_class=_BrainParser)
    _ctx_parsers = [
        ("status", "实时水位 + 上下文构成 + 健康（一屏）"),
        ("messages", "重建出的实时消息列表"),
        ("tools", "工具调用次数与失败明细"),
        ("errors", "本次会话的错误 / 模型重试 / 失败工具"),
        ("plan", "可折叠的轮（只建议，不动手）"),
        ("preview", "折叠预览：只读模拟，算清压缩收益与保护跳过"),
        ("autofold", "水位超阈值时自动折叠可压轮次（生成摘要+记账）"),
        ("fold", "把一整轮压成五段式摘要并记账（等插件应用）"),
        ("unfold", "还原某个折叠"),
        ("folds", "看折叠账本"),
        ("search", "在折叠摘要里搜索（相当于 search_context）"),
        ("sessions", "列出所有会话（最近的在前）"),
    ]
    for _name, _help in _ctx_parsers:
        _p = ctx_sub.add_parser(_name, help=_help)
        _p.add_argument("--json", action="store_true", help="输出机器可读 JSON")
        if _name != "sessions":
            _p.add_argument("--session", default=None, help="指定会话 id（缺省=当前工作区最新）")
        if _name == "messages":
            _p.add_argument("--limit", type=int, default=600, help="显示末 N 条（默认 600）")
            _p.add_argument("--role", default=None, help="只看某个角色：user/assistant/tool/system")
        if _name == "fold":
            _p.add_argument("--turn", type=int, required=True, help="要折叠的轮号")
            _p.add_argument("--max-chars", type=int, default=1200, help="摘要上限字符（默认 1200）")
            _p.add_argument("--keep-turns", type=int, default=2, help="最近 N 轮不折（默认 2）")
            _p.add_argument("--force", action="store_true", help="越过「未结束/保留区」限制")
            _p.add_argument("--replace", action="store_true", help="顶掉同一会话同一轮的旧折叠")
        if _name == "preview":
            _p.add_argument("--max-chars", type=int, default=1600, help="单条折叠摘要字符上限（默认 1600）")
            _p.add_argument("--limit", type=int, default=0, help="顺便显示折叠后的消息尾部 N 条（默认 0）")
        if _name == "autofold":
            _p.add_argument("--min-pct", type=float, default=60.0,
                            help="水位低于该值不折叠（默认 60）")
            _p.add_argument("--max-turns", type=int, default=3,
                            help="本次最多折几轮（默认 3，防一次压过头）")
            _p.add_argument("--dry-run", action="store_true", help="只报会折哪些，不记账")
        if _name == "unfold":
            _p.add_argument("id", help="折叠 id（f_xxx）")
        if _name == "search":
            _p.add_argument("query", nargs="*", help="关键词")

    # B3：回复风格体检（句长/标点/列表占比 vs 基线）
    p_style = sub.add_parser("style", help="回复风格体检：句长/标点/列表占比 vs 基线（B3）")
    p_style.add_argument("--json", action="store_true")
    p_style.add_argument("--save", action="store_true", help="把当前指标存成基线")
    p_style.add_argument("--limit", type=int, default=200, help="统计最近 N 条回复（默认 200）")

    # §4 P2-1：RSS/Atom 摄入（窄口径：本地文件或显式 URL 列表，默认不自动跑）
    p_rss = sub.add_parser("rss", help="RSS/Atom 摄入：本地 feed 文件或显式 URL 列表")
    rss_sub = p_rss.add_subparsers(dest="rss_cmd", parser_class=_BrainParser)
    p_rss_in = rss_sub.add_parser("ingest", help="摄入 RSS/Atom 条目（按 link 去重，幂等）")
    p_rss_in.add_argument("--file", action="append", default=None, help="本地 feed 文件（可多次）")
    p_rss_in.add_argument("--url-list", default=None, help="每行一个 URL 的文本文件")
    p_rss_in.add_argument("--limit", type=int, default=20, help="本次最多写入多少条（默认 20）")
    p_rss_in.add_argument("--dry-run", action="store_true", help="只解析不写入")
    p_rss_in.add_argument("--json", action="store_true")

    # OCC 结构情绪（6 类 + 预期违背拆正负两向）
    p_occ = sub.add_parser("occ", help="OCC 结构情绪：认'承诺没做到/担心没发生'，可联动七情六欲")
    _os = p_occ.add_subparsers(dest="occ_action", parser_class=_BrainParser)
    _os_l = _os.add_parser("label", help="给一句话打 OCC 标签")
    _os_l.add_argument("text")
    _os_v = _os.add_parser("violation", help="只看预期违背（负向=失望 / 正向=释然）")
    _os_v.add_argument("text")
    _os_a = _os.add_parser("apply", help="识别 OCC 并联动七情六欲（情绪+欲望）")
    _os_a.add_argument("text")
    _os_a.add_argument("--importance", type=float, default=0.6)
    _os_a.add_argument("--dry-run", action="store_true")

    # Big Five 数值化（固定 5 维，便于跨时间比较）
    p_b5 = sub.add_parser("bigfive", help="Big Five：把自由命名的 traits 归并成固定 5 维")
    p_b5.add_argument("--save", action="store_true", help="写进 persona.json 的 big_five")

    # 增量分层摘要：L1/L2/L3 账本，按 covers 幂等，保留率闸门
    p_hsum = sub.add_parser("hsum", help="增量分层摘要：按覆盖范围幂等，不反复重压同一段历史")
    _hs = p_hsum.add_subparsers(dest="hsum_action", parser_class=_BrainParser)
    _hs_b = _hs.add_parser("build", help="生成一层摘要（已存在的 covers 自动跳过）")
    _hs_b.add_argument("--level", type=int, default=1, choices=[1, 2, 3])
    _hs_b.add_argument("--max-units", type=int, default=8)
    _hs_b.add_argument("--dry-run", action="store_true")
    _hs_s = _hs.add_parser("show", help="查看某层最近的摘要")
    _hs_s.add_argument("--level", type=int, default=1, choices=[1, 2, 3])

    # #43 abstract：给记忆补模型级摘要（没配模型就不补，不造假）
    p_abs = sub.add_parser("abstract", help="给记忆补一行模型摘要（检索/展示优先用它）")
    _ab = p_abs.add_subparsers(dest="abstract_action", parser_class=_BrainParser)
    _ab_s = _ab.add_parser("stamp-recent", help="给最近 N 天没有摘要的记忆补（需要 config summary）")
    _ab_s.add_argument("--limit", type=int, default=30)
    _ab_s.add_argument("--days", type=int, default=7)
    _ab_s.add_argument("--dry-run", action="store_true")

    # #52 代际种子：把当前人格底色固化一代（不参与日常检索）
    p_seed = sub.add_parser("seed", help="代际种子：固化一代人格底色作为演化压力")
    _sd = p_seed.add_subparsers(dest="seed_action", parser_class=_BrainParser)
    _sd_m = _sd.add_parser("make", help="拍一代种子")
    _sd_m.add_argument("--label", default="")
    _sd_l = _sd.add_parser("list", help="列出现有种子")
    _sd_l.add_argument("--limit", type=int, default=20)

    # #53 时序褶皱：给"同一思维循环"的记忆连边
    p_loop = sub.add_parser("loops", help="时序褶皱：把同一思维循环的记忆连成演化线")
    _lp = p_loop.add_subparsers(dest="loops_action", parser_class=_BrainParser)
    _lp_b = _lp.add_parser("build", help="扫描并连边（mistake/insight/gap）")
    _lp_b.add_argument("--min-overlap", type=int, default=4)
    _lp_b.add_argument("--limit", type=int, default=60)

    # #49 影子记忆：写下记忆时的"人格底色"，用于检测人格断裂风险（只提醒不阻止）
    p_shadow = sub.add_parser("shadow", help="影子记忆：记录/审计写下记忆时的人格底色")
    _sh = p_shadow.add_subparsers(dest="shadow_action", parser_class=_BrainParser)
    _sh_s = _sh.add_parser("stamp", help="给一条记忆补影子")
    _sh_s.add_argument("id")
    _sh_r = _sh.add_parser("stamp-recent", help="给最近 N 天没影子的记忆批量补")
    _sh_r.add_argument("--days", type=int, default=1)
    _sh_r.add_argument("--limit", type=int, default=50)
    _sh_a = _sh.add_parser("audit", help="检测人格断裂风险（相似度低于阈值）")
    _sh_a.add_argument("--threshold", type=float, default=0.55)
    _sh_a.add_argument("--limit", type=int, default=20)

    # #46 成长时间线：把梦/人格快照/教训/缺口按时间并成一条线
    p_tl = sub.add_parser("timeline", help="成长时间线：'我是怎么变成现在这样的'")
    p_tl.add_argument("--days", type=int, default=30)
    p_tl.add_argument("--limit", type=int, default=40)

    # 联网调研（web_search 工具欠费时的备胎；能联网就联网，连不上再本地取证）
    p_web = sub.add_parser("web", help="联网调研：Bing 搜索 / 抓网页正文（零依赖）")
    _ws = p_web.add_subparsers(dest="web_action", parser_class=_BrainParser)
    _w_s = _ws.add_parser("search", help="搜索（Bing HTML）")
    _w_s.add_argument("query")
    _w_s.add_argument("--limit", type=int, default=8)
    _w_s.add_argument("--json", action="store_true")
    _w_f = _ws.add_parser("fetch", help="抓网页并抽纯文本")
    _w_f.add_argument("url")
    _w_f.add_argument("--max-chars", type=int, default=20000)
    _w_f.add_argument("--json", action="store_true")

    # #51 缺口记忆：存"当时卡住的思维支线"，成熟度够了自己浮出来
    p_gap = sub.add_parser("gap", help="缺口记忆：记下当时没想通的地方，成熟了自动浮出")
    _gs = p_gap.add_subparsers(dest="gap_action", parser_class=_BrainParser)
    _g_add = _gs.add_parser("add", help="记一条缺口")
    _g_add.add_argument("text", help="一句话描述这个缺口")
    _g_add.add_argument("--gap-type", default="思维缺口", help="思维缺口/能力缺口/信息缺口")
    _g_add.add_argument("--unsolved", default="", help="当时卡在什么地方")
    _g_add.add_argument("--reject", default="", help="为什么当时没有落地")
    _g_add.add_argument("--potential", default="", help="未来满足什么条件可以重启")
    _g_add.add_argument("--maturity", type=float, default=0.1)
    _gs.add_parser("list", help="列出未关闭的缺口（按成熟度降序）")
    _g_srf = _gs.add_parser("surface", help="只列成熟到阈值的缺口")
    _g_srf.add_argument("--threshold", type=float, default=0.6)
    _g_age = _gs.add_parser("age", help="让放置够久的缺口缓慢成熟（只涨不降）")
    _g_age.add_argument("--bump", type=float, default=0.05)
    _g_age.add_argument("--min-days", type=int, default=7)
    _g_age.add_argument("--dry-run", action="store_true")
    _g_cls = _gs.add_parser("close", help="标记缺口已解决（原文保留）")
    _g_cls.add_argument("id")
    _g_cls.add_argument("--how", default="")

    # §2 do#1：信息保留率（硬锚）
    p_ret = sub.add_parser("retention", help="信息保留率：源文本的硬锚有多少留在新文本里")
    p_ret.add_argument("src", help="源文本（压缩前）")
    p_ret.add_argument("dst", help="新文本（压缩后）")
    p_ret.add_argument("--json", action="store_true")

    # B5：宿主看门狗（插件写心跳，这里判活；只告警不自启）
    p_wd = sub.add_parser("watchdog", help="宿主看门狗：心跳是否新鲜（B5，只告警不自启）")
    p_wd.add_argument("--check", action="store_true", help="给外部调度器用：不新鲜返回非零")
    p_wd.add_argument("--json", action="store_true")
    p_wd.add_argument("--max-age-min", type=int, default=10, help="判定过期的分钟数（默认 10）")

    # 候选5：只读回放——对比最早快照与当前人格，只输出偏移与拐点，不写库
    p_rpl = sub.add_parser("replay",
                           help="只读回放：对比最早快照与当前人格，输出偏移量与拐点（运行前后全库不变）")
    p_rpl.add_argument("--days", type=int, default=90, help="拐点回看天数（默认 90）")
    p_rpl.add_argument("--limit", type=int, default=20, help="拐点条数上限（默认 20）")
    p_rpl.add_argument("--json", action="store_true")

    # 候选4：临界饱和余量——traits 贴近 0/100 边界时提前告警
    p_sat = sub.add_parser("saturation",
                           help="临界饱和余量：traits 距 0/100 边界的余量，≥0.8 告警")
    p_sat.add_argument("--threshold", type=float, default=0.80,
                       help="告警阈值（默认 0.80）")
    p_sat.add_argument("--json", action="store_true")

    # 候选7：跨对话上下文摄取——把别的会话导出的对话增量读成记忆
    p_dlg = sub.add_parser("ingest-dialogues",
                           help="跨对话摄取：把其他会话导出的对话（JSONL/MD/TXT）增量读成记忆")
    p_dlg.add_argument("--path", action="append", default=None,
                       help="对话导出目录（可多次；缺省用 config dialogue_sources）")
    p_dlg.add_argument("--limit", type=int, default=None, help="本次最多处理多少文件")
    p_dlg.add_argument("--dry-run", action="store_true", help="只统计不写库")
    p_dlg.add_argument("--json", action="store_true")

    p_dream = sub.add_parser("dream", help="做梦：整理与巩固记忆")
    p_dream.add_argument("--trigger", default="manual")
    p_dream.add_argument("--apply", default=None, help="应用整理结果 JSON")
    p_dream.add_argument("--dry-run", action="store_true")
    p_dream.add_argument("--auto", action="store_true", help="自动做梦：重放→启发式压缩→沉淀，不依赖外部脚本")
    # #19 梦抽检：看最近一次合并的前后对照，--done 标记已复核
    p_dream.add_argument("--verify", action="store_true", help="查看最近一次做梦的合并前后对照（抽检 3 组）")
    p_dream.add_argument("--done", action="store_true", help="配合 --verify：标记这次抽检已复核")

    p_per = sub.add_parser("persona", help="人格查看与编辑")
    p_per.add_argument("action", nargs="?", default="show",
                       choices=["show", "set", "sync", "path", "interview", "self", "onboarding",
                                "lock", "unlock", "history", "rollback", "check",
                                "snapshot", "snapshots", "restore", "drift",
                                "auto-snapshots", "auto-rollback",
                                "suggest", "audit", "viewed", "self-model"])
    p_per.add_argument("pair", nargs="?", default=None, help="例如 traits.幽默=70 / rollback 的序号")
    p_per.add_argument("tail", nargs="?", default=None,
                       help="suggest adopt/discard：候选序号（persona suggest adopt 3）；self-model：内容文本")
    p_per.add_argument("--add", default=None, choices=["strength", "limitation", "uncertainty"],
                       help="self-model：登记一条自认识（strength/limitation/uncertainty）")
    p_per.add_argument("--index", type=int, default=None,
                       help="suggest adopt/discard：候选序号（--index 3，与 tail 二选一）")
    p_per.add_argument("--json", action="store_true")
    p_per.add_argument("--name", default="", help="interview：用户给你起的名字")
    p_per.add_argument("--traits", default="", help="interview：性格，如 温柔:70,好奇:85")
    p_per.add_argument("--style", default="", help="说话方式，逗号分隔")
    p_per.add_argument("--values", default="", help="价值观/边界，逗号分隔")
    p_per.add_argument("--callme", default="", help="interview：你怎么称呼用户")
    p_per.add_argument("--self-name", default="", help="interview：你自称什么")
    p_per.add_argument("--likes", default="", help="self：我自己喜欢什么")
    p_per.add_argument("--dislikes", default="", help="self：我自己讨厌什么")
    p_per.add_argument("--habits", default="", help="self：我想养成的习惯")
    p_per.add_argument("--insights", default="", help="self：我自己的洞见")
    p_per.add_argument("--unsure", action="store_true", help="interview：用户不知道名字/性格，自己定")
    p_per.add_argument("--quick", action="store_true",
                       help="初识一条命令搞定：只收名字 + 最多 3 个 traits，其余（说话方式/价值观/"
                            "称呼/自称/喜好）全部可跳过，且不阻塞启动注入。缺名字时自动起一个占位名。")
    p_per.add_argument("--limit", type=int, default=30, help="history：显示最近 N 条改动")
    p_per.add_argument("--label", default="", help="snapshot：给快照起个名")
    p_per.add_argument("--days", type=int, default=7, help="drift：看最近 N 天的漂移")

    p_mind = sub.add_parser("mind", help="理智与好奇心：思考决策")
    p_mind.add_argument("action", nargs="?", default="state",
                       choices=["state", "set", "tune", "weigh",
                                # LS4（6.10.1）心理学账本
                                "debt", "curiosity", "paralysis",
                                "cxmark", "cxsettle", "brake",
                                 # LS4 收尾（6.12.1）
                                 "cooldown", "compound", "quality",
                                 "overload", "gap", "intuition"])
    p_mind.add_argument("topic", nargs="?", default="")
    p_mind.add_argument("--curiosity", type=int, default=None, help="set 绝对值 0-100；tune 增量如 +5")
    p_mind.add_argument("--reason", type=int, default=None, help="set 绝对值 0-100；tune 增量如 -3")
    p_mind.add_argument("--why", default="用户态度", help="tune：是什么态度让你调整")
    p_mind.add_argument("--benefit", type=float, default=5, help="收益打分 0-10")
    p_mind.add_argument("--cost", type=float, default=5, help="代价/成本打分 0-10")
    p_mind.add_argument("--confidence", type=float, default=0.6, help="把握程度 0-1 或 0-10")
    p_mind.add_argument("--urgency", type=float, default=0.5, help="紧迫程度 0-1")

    p_emo = sub.add_parser("emotion", help="情绪系统：认知评价/共情/记感受/看心情/看轨迹/改情感设置")
    p_emo.add_argument("action", nargs="?", default="now",
                       choices=["feel", "evaluate", "mirror", "config", "now", "arc", "list",
                                "desire", "events", "adjust", "del", "cool", "check"])
    p_emo.add_argument("emotion", nargs="?", default="",
                       help="feel：情绪名；evaluate/mirror：事件或描述；desire：欲望名；adjust/del：序号")
    p_emo.add_argument("--intensity", type=float, default=None, help="这件事当时有多重 0-1")
    p_emo.add_argument("--amount", type=float, default=15, help="desire：满足欲望的量 0-100")
    p_emo.add_argument("--emotion-name", default="", help="adjust：把这条情绪改成另一个情绪名")
    p_emo.add_argument("--polarity", default="auto", help="evaluate：positive/negative/neutral/auto")
    p_emo.add_argument("--why", default="", help="因为什么")
    p_emo.add_argument("--about", default="", help="关于谁/什么事")
    p_emo.add_argument("--decay-hours", type=float, default=None, help="这条情绪的余波时长（小时）")
    p_emo.add_argument("--days", type=int, default=7, help="arc：看最近 N 天的情绪轨迹")
    p_emo.add_argument("--empathy", default="", help="config：共情等级 mirror/mild/off")
    p_emo.add_argument("--gain", type=float, default=None, help="config：共情跟进的强度比例 0-1")
    p_emo.add_argument("--max-intensity", type=float, default=None, help="config：共情镜像的最大强度 0-1")
    p_emo.add_argument("--suppress", default="", help="config：要抑制的情绪名，逗号分隔")
    p_emo.add_argument("--notes", default="", help="config：给情感系统的一句备注")

    p_assoc = sub.add_parser("assoc", help="记忆关联（联想能力）：link/unlink/auto/graph/邻居")
    p_assoc.add_argument("action", nargs="?", default="graph",
                         choices=["link", "unlink", "auto", "graph", "of"])
    p_assoc.add_argument("ids", nargs="*", default=[], help="link/unlink/of：记忆 id")
    p_assoc.add_argument("--relation", default="相关", help="link：关系名字，如 因果/相关/情绪")
    p_assoc.add_argument("--weight", type=float, default=1.0, help="link：权重 0-3")
    p_assoc.add_argument("--why", default="", help="link：为什么关联")
    p_assoc.add_argument("--dry-run", action="store_true", help="auto：只预览要建立哪些边")
    p_assoc.add_argument("--limit", type=int, default=300, help="graph：节点上限")

    p_daily = sub.add_parser("daily", help="每日例行：写日记 + 沉淀知识 + 过期的梦自动做掉")
    p_daily.add_argument("--dry-run", action="store_true", help="只预览今天会写什么")
    p_daily.add_argument("--force", action="store_true", help="今天已跑过也重跑")
    p_daily.add_argument("--feel", action="append", default=[], metavar="情绪:强度:原因",
                         help="顺手记一条当天情绪（可重复）。如 --feel \"开心:0.7:用户夸我讲清楚了\"")

    p_usage = sub.add_parser("usage", help="回忆使用反馈：核对上轮找回的记忆 / 记负反馈 usage --bad <id>")
    p_usage.add_argument("--reply", default=None, help="本轮回复文本（关键词重叠粗判）")
    p_usage.add_argument("--bad", default=None, metavar="ID", help="否定一条被找回的记忆（记 assoc 负边）")
    p_usage.add_argument("--json", action="store_true")

    p_stats = sub.add_parser("stats", help="记忆统计")
    p_stats.add_argument("--json", action="store_true")

    p_st = sub.add_parser("status", help="水位体检：各层条数 / 距上次做梦交接 / 阈值 / 醒来次数（唯一水位数据源）")
    p_st.add_argument("--used", type=float, default=None,
                      help="当前上下文已用百分比 0-100（缺省用最近一次 check-context 记下的水位）")
    p_st.add_argument("--json", action="store_true")
    # #7：status 是"查询"，默认不拿退出码报警——否则 cron/脚本里水位一高就被当成失败。
    # 需要告警语义的调用方显式加 --exit-code（0 正常 / 1 该清点 / 2 该做梦 / 3 该封存）。
    p_st.add_argument("--exit-code", action="store_true",
                      help="按水位返回退出码（0 正常 / 1 清点 / 2 做梦 / 3 封存）；缺省恒 0")

    p_opt = sub.add_parser("optimize", help="综合优化：一键执行冷热记忆分流 + 空间整理预检 + 待审项目诊断")
    p_opt.add_argument("--yes", "-y", action="store_true", help="确认归档与清理（默认只演练并给出优化报告）")
    p_opt.add_argument("--json", action="store_true")

    p_hk = sub.add_parser("housekeeping", help="空间管家：安全归档 .safety/.pruned 与备份 .pruned 到垃圾桶（只移不删，释放空间）")
    # LS2-092（v5.90）：--older-than 时间窗口过滤（如 14d/30d）
    p_hk.add_argument("--older-than", type=str, default="",
                      help="只清理超过指定时间的文件（如 14d/30d）")
    p_hk.add_argument("--yes", "-y", action="store_true", help="确认归档到垃圾桶（默认只演练并报告可回收体积）")
    p_hk.add_argument("--json", action="store_true")

    p_doc = sub.add_parser("doctor", help="六合一体检：audit / persona / diagnose / 写权限 / 备份对账 / 日志异常计数")
    p_doc.add_argument("--json", action="store_true")

    p_logs = sub.add_parser("logs", help="运行日志：锁冲突 / 内部异常 / 解析报错（面板「日志」页同源）")
    p_logs.add_argument("--limit", type=int, default=30)
    p_logs.add_argument("--level", default="warn", choices=["info", "warn", "error"])
    p_logs.add_argument("--all", action="store_true", help="不过滤级别，全部显示")
    p_logs.add_argument("--ack", action="store_true",
                        help="确认历史噪声：doctor 的 log-anomalies 只统计此刻之后的日志")

    p_cfg = sub.add_parser("config", help="查看 / 修改配置")
    p_cfg.add_argument("action", nargs="?", default="show",
                       choices=["show", "set", "unset"])
    p_cfg.add_argument("key", nargs="?", default="", help="set/unset：配置项名")
    p_cfg.add_argument("value", nargs="?", default="", help="set：配置项值（如 model_tier small）")

    p_conf = sub.add_parser("detect-conflicts", help="启发式扫描矛盾记忆（如「用Windows」vs「改用Linux」）")
    p_conf.add_argument("--json", action="store_true")
    p_conf.add_argument("--limit", type=int, default=50)

    p_mode = sub.add_parser("mode", help="会话模式：work 工程（情绪隔离）/ human 拟人 / auto 按场景自动切")
    p_mode.add_argument("action", nargs="?", default="show",
                        choices=["show", "work", "human", "auto", "explain"])
    p_mode.add_argument("query", nargs="*", default=[], help="explain：一段话题话，看 auto 会怎么判定")

    p_rev = sub.add_parser("review", help="审核 AI 整理出来的记忆 / 知识 / 人格变更（防幻觉沉淀成事实）")
    p_rev.add_argument("action", nargs="?", default="list",
                       choices=["list", "confirm", "discard", "approve", "deny"])
    p_rev.add_argument("id", nargs="?", default="", help="confirm/discard/approve/deny：那条的 id（m_ 开头的记忆 / k_ 开头的知识 / les_ 开头的教训）")
    p_rev.add_argument("--json", action="store_true")

    # #36 教训库 CLI：list / add / validate。教训是失败闭环的产物——
    # 做梦提炼（pending）+ 人工补录（active），validate 校准置信度，低置信自动退役。
    p_les = sub.add_parser("lessons", help="教训库：列表 / 添加 / 校验（#36 失败闭环）")
    p_les.add_argument("action", nargs="?", default="list", choices=["list", "add", "validate"])
    p_les.add_argument("text", nargs="*", default=[],
                       help="add：教训内容；validate：教训 id（les_ 开头）")
    p_les.add_argument("--bad", action="store_true",
                       help="validate：标记这次教训没用/踩坑（降权，低于 0.2 自动退役）")
    p_les.add_argument("--confidence", type=float, default=0.5, help="add：初始置信度 0-1（默认 0.5）")
    p_les.add_argument("--evidence", default="", help="add：证据记忆 id，逗号分隔")
    p_les.add_argument("--json", action="store_true")

    p_audit = sub.add_parser("audit", help="整体自查：待审核项 + 冲突记忆 + 该做什么")
    p_audit.add_argument("--json", action="store_true")

    p_ur = sub.add_parser("user-rules",
                          help="用户附加规则：写在数据目录 lingshu.user.md，更新技能永不覆盖，每会话自动注入")
    p_ur.add_argument("action", nargs="?", default="show", choices=["show", "add", "clear"])
    p_ur.add_argument("text", nargs="*", default=[], help="add：要追加的一条规则")

    p_list = sub.add_parser("list", help="列出记忆")
    p_list.add_argument("--limit", type=int, default=30)
    p_list.add_argument("--layer", default=None, choices=LAYERS)
    p_list.add_argument("--json", action="store_true")

    # v3.02 #8：人类可读导出——备份 zip 是给机器恢复的，这份是给人看的。
    p_exp = sub.add_parser("export", help="导出记忆库为人类可读格式（v3.02 #8）")
    p_exp.add_argument("--format", default="md", choices=["md"],
                       help="导出格式（当前仅 markdown）")
    p_exp.add_argument("--out", default=None,
                       help="输出文件路径（默认打印到 stdout）")
    p_exp.add_argument("--layer", default=None,
                       help="只导指定层：hippo/cortex/dust/archive（默认全部）")
    p_exp.add_argument("--limit", type=int, default=0,
                       help="最多导出 N 条记忆（0=不限）")
    p_exp.add_argument("--no-notes", action="store_true",
                       help="不附带知识库与笔记分节（默认附带）")

    p_forget = sub.add_parser("forget", help="忘记一条记忆")
    p_forget.add_argument("id")

    p_ctx = sub.add_parser("check-context", help="检查上下文水位：60%% 清点 / 75%% 做梦 / 90%% 封存")
    p_ctx.add_argument("--used", type=float, default=None,
                       help="已用上下文百分比 0-100（缺省自动读 DSH tokenMeter 采集的 .context-pressure.json；"
                            "读不到再退回最近一次手工记录）")
    p_ctx.add_argument("--unsaved", type=float, default=0,
                       help="本轮还没落盘的估计字数（凭感觉估即可，用来提示'该记没记'）")
    p_ctx.add_argument("--handoff", action="store_true",
                       help="写交接笔记（四段式：状态/目标/死路/下一步），替代把压缩前的细节硬背给下个会话")
    p_ctx.add_argument("--section", action="append", default=[],
                       help="非交互写交接笔记：--section \"状态=...\" --section \"下一步=...\"（可多次；"
                            "给出后跳过交互输入）")

    p_work = sub.add_parser("work", help="工作记忆：当前上下文，默认不落盘")
    p_work.add_argument("action", nargs="?", default="status",
                        choices=["status", "add", "list", "done", "flush", "clear"])
    p_work.add_argument("text", nargs="*", default=[])
    p_work.add_argument("--tag", default="")
    p_work.add_argument("--why", default="")
    p_work.add_argument("--refs", default="",
                        help="LS3-153：引用已有记忆 id（逗号分隔），存指针而非重抄文本")
    p_work.add_argument("--skip-done", action="store_true",
                        help="flush 时丢弃已完成条目，不转记忆（做完了就该放下）")
    p_work.add_argument("--json", action="store_true")


    p_task = sub.add_parser("task", help="LS8 持续任务：跨会话的长任务，检查点/断点续跑/幂等")
    p_task.add_argument("action", nargs="?", default="list",
                        choices=["list", "new", "show", "done", "skip", "doing",
                                 "add", "finish", "pause", "resume", "context",
                                 "stats", "brief"])
    p_task.add_argument("id", nargs="?", default="", help="任务 id（list/stats/brief 可省）")
    p_task.add_argument("text", nargs="*", default=[], help="标题 / 结果 / 步骤标题")
    p_task.add_argument("--steps", default="", help="new：步骤标题，用 | 分隔")
    p_task.add_argument("--note", default="", help="new：备注")
    p_task.add_argument("--tags", default="")
    p_task.add_argument("--key", default="", help="context：键名")
    p_task.add_argument("--value", default="", help="context：值")
    p_task.add_argument("--step", default="", help="done/skip/doing：步骤 id（如 s1）")

    p_retro = sub.add_parser("retro", help="LS9 项目复盘：把做完一件事的总结沉淀成可回溯的记忆")
    p_retro.add_argument("action", nargs="?", default="list",
                         choices=["list", "new", "show", "search", "stats", "from-task"])
    p_retro.add_argument("id", nargs="?", default="", help="show：复盘 id；search：关键词；from-task：任务 id")
    p_retro.add_argument("--title", default="", help="new：标题")
    p_retro.add_argument("--want", default="", help="new：用户要什么（尽量留原话）")
    p_retro.add_argument("--did", default="", help="new：做了什么")
    p_retro.add_argument("--result", default="", help="new：结果如何")
    p_retro.add_argument("--decisions", default="", help="new：关键决策，用 | 分隔")
    p_retro.add_argument("--lessons", default="", help="new：教训，用 | 分隔")
    p_retro.add_argument("--artifacts", default="", help="new：产物，用 | 分隔")
    p_retro.add_argument("--project", default="", help="项目名")
    p_retro.add_argument("--tags", default="", help="标签，逗号分隔")
    p_intent = sub.add_parser("intent", help="意图层（L7）：跨会话保留的目标/计划")
    p_intent.add_argument("action", nargs="?", default="list",
                          choices=["list", "add", "done", "cancel", "reopen"])
    p_intent.add_argument("text", nargs="*", default=[],
                          help="add 时为目标内容；done/cancel/reopen 时为记忆 id")
    p_intent.add_argument("--ttl-days", type=float, default=None,
                          help="add：过期天数（到期后注入不再列出，状态不变）")
    p_intent.add_argument("--json", action="store_true")

    p_topic = sub.add_parser("topic", help="话题栈：拟人闲聊用，记录聊过的话题与权重")
    p_topic.add_argument("action", nargs="?", default="list",
                        choices=["list", "touch", "feedback", "drop", "status"])
    p_topic.add_argument("name", nargs="?", default="", help="话题名（touch/feedback/drop 必填）")
    p_topic.add_argument("--type", default="", help="话题类型：chat/life/tech/plan/vent/hobby…")
    p_topic.add_argument("--weight", type=float, default=None,
                         help="touch：直接置权重 0-1（默认 0.8；AI 自发话题建议 0.4）")
    p_topic.add_argument("--delta", type=float, default=None, help="touch：按增量调权重")
    p_topic.add_argument("--good", action="store_true", help="feedback：正向（用户展开多说）")
    p_topic.add_argument("--bad", action="store_true", help="feedback：负向（用户敷衍/转移话题）")
    p_topic.add_argument("--why", default="")
    p_topic.add_argument("--json", action="store_true")
    p_topic.add_argument("--compact", action="store_true",
                         help="机器可读紧凑输出：touch/feedback/drop 也输出 JSON（一行 {name,weight,count}）")

    p_cap = sub.add_parser("capture", help="上下文原样封存：逐段落盘 + 原文归档，100%% 不丢")
    p_cap.add_argument("payload", nargs="+")
    p_cap.add_argument("--tag", default="", help="如 逃生/会话/主题")
    p_cap.add_argument("--kind", default="episode", choices=KINDS)
    p_cap.add_argument("--importance", type=float, default=None)
    p_cap.add_argument("--raw-only", action="store_true", help="只归档原文，不逐段进记忆库")

    p_ext = sub.add_parser("extract",
                           help="即记即存（静默）：从文件读最近几轮对话文本，惊异门控过滤后原样封存。"
                                "供调度插件后台调用，输出一行摘要，失败不吵人")
    p_ext.add_argument("--file", required=True, help="对话文本文件路径（UTF-8）")
    p_ext.add_argument("--tag", default="即记", help="自动封存的标签")
    p_ext.add_argument("--min-chars", type=int, default=80,
                       help="惊异门控下限：文本短于该值视为无新信息，直接跳过")
    p_ext.add_argument("--cleanup", action="store_true",
                       help="用完删除 --file（仅删自家 lingshu-* 临时文件；默认不删）")

    p_serve = sub.add_parser("serve", help="启动可视化面板")
    p_serve.add_argument("--port", type=int, default=None)
    p_serve.add_argument("--no-browser", action="store_true")

    p_home = sub.add_parser("home", help="查看 / 迁移记忆库目录")
    p_home.add_argument("action", nargs="?", default="show",
                        choices=["show", "verify", "move"])
    p_home.add_argument("dest", nargs="?", default="", help="move：目标目录")

    p_bak = sub.add_parser("backup", help="打包备份整个记忆库")
    p_bak.add_argument("--out", default=None, help="目标目录或 zip 路径（默认跨卷优先，由 safety.pick_backup_dir() 选址）")
    p_bak.add_argument("--keep", type=int, default=20, help="保留最近 N 份，删除更旧的（0=不修剪）")
    p_bak.add_argument("--password", default=None, help="备份口令：给出则生成加密备份（.zip.enc），恢复时需同一口令")
    p_bak.add_argument("--yes", action="store_true", help="跳过明文备份的确认提示（脚本/宿主调用用）")

    p_arch = sub.add_parser("archive", help="冷热归档：把沉眠记忆雪藏出热查询集（原文保留，可随时回捞）")
    p_arch.add_argument("action", nargs="?", default="show",
                        choices=["show", "search", "restore", "run", "count", "dust"])
    p_arch.add_argument("arg", nargs="?", default="", help="search：关键词 / restore：记忆 id")
    p_arch.add_argument("--limit", type=int, default=20)
    p_arch.add_argument("--dry-run", action="store_true", help="run/dust：只预览，不落盘")
    p_arch.add_argument("--keep", type=int, default=None,
                        help="dust：淡忘区保留多少条（默认取 config dust_archive_keep=200）")

    p_audit = sub.add_parser("auditlog", help="审计日志：查看敏感写/删/导出操作的最近记录（audit.jsonl）")
    p_audit.add_argument("limit", nargs="?", type=int, default=50, help="显示最近 N 条（默认 50）")
    p_audit.add_argument("--json", action="store_true", help="输出 JSON 行")

    p_rel = sub.add_parser("rebuild-embeds", help="一键重建全库 embedding 向量（换模型/缓存损坏/历史缺向量时用）")
    p_rel.add_argument("--force", action="store_true",
                       help="全部重算（默认只补缺失或与当前模型不符的）")

    p_rel = sub.add_parser("relink", help="联想建链：给全库记忆按词面相似度补挂 links（双向）")
    p_rel.add_argument("--limit", type=int, default=0,
                       help="只处理最近 N 条（0=全库）；已有 links 的也会补挂新邻居")
    p_rel.add_argument("--min-score", type=float, default=1.0,
                       help="建链门槛（相似度×10，默认 1 即 jaccard≥0.1）")
    p_rel.add_argument("--max-links", type=int, default=5, help="每条最多挂几个邻居")

    p_drift = sub.add_parser("drift", help="每日静默漂移：按最近 N 天记忆情感倾向微调 mood_score")
    p_drift.add_argument("--days", type=int, default=1, help="回看最近 N 天记忆（默认 1）")

    p_aar = sub.add_parser("auto-archive",
                           help="每日自动归档：pending 记忆按事实/事件分类沉淀进知识库或日记，原记忆标记 archived_at")
    p_aar.add_argument("--dry-run", action="store_true", help="只预览会归档哪些，不落盘")

    p_mem = sub.add_parser("memory", help="记忆操作：dust fold/unfold/revive（淡忘可逆）、diagnose（自诊断）")
    mem_sub = p_mem.add_subparsers(dest="mem_cmd", parser_class=_BrainParser)
    p_mem_dust = mem_sub.add_parser("dust", help="淡忘区操作：fold 折叠 / unfold 展开还原 / revive 复活回活跃层")
    p_mem_dust.add_argument("action", choices=["fold", "unfold", "revive"],
                            help="fold：原文收进 folded_text 只留 gist；unfold：原文还原；revive：回到活跃层")
    p_mem_dust.add_argument("id", help="记忆 id（如 m_xxx）")
    p_mem_dust.add_argument("--layer", default="cortex", choices=["cortex", "hippo"],
                            help="revive 的目标活跃层（默认 cortex）")
    mem_sub.add_parser("diagnose", help="数据自诊断：死链、冲突未裁决、数据膨胀、来源归属完整率、折叠状态")
    mem_sub.add_parser("fix-links", help="一键清理死链：摘除指向不存在 id 的 links/conflicts/superseded_by（不删记忆）")
    mem_sub.add_parser("scan-degenerate", help="LS7：扫描全库找模型重复退化污染（只报告不删）")
    p_mem_boost = mem_sub.add_parser("boost", help="遗忘纠正（v3.01）：判定某条淡忘记忆仍重要时拉回——R 回 1、稳定度 ×1.5")
    p_mem_boost.add_argument("id", help="记忆 id（如 m_xxx）")
    # #28 记忆冻结：保留但不主动出现（召回/注入/做梦都跳过），可随时解冻
    p_mem_freeze = mem_sub.add_parser("freeze", help="冻结记忆（#28）：保留但不参与召回/注入/做梦，可解冻")
    p_mem_freeze.add_argument("id", help="记忆 id（如 m_xxx）")
    p_mem_unfreeze = mem_sub.add_parser("unfreeze", help="解冻记忆（#28）：恢复参与召回/注入")
    p_mem_unfreeze.add_argument("id", help="记忆 id（如 m_xxx）")
    # LS3-170（v6.28.1）：置顶 = 永久记忆。pinned 记忆不随时间衰减、不被归档、
    # 不被淡忘、不被合并、不被回收。适合约定、重大决定、用户明确要求长记的事。
    p_mem_pin = mem_sub.add_parser(
        "pin", help="置顶为永久记忆：不衰减/不归档/不淡忘/不合并/不回收（约定、重大决定用）")
    p_mem_pin.add_argument("id", help="记忆 id（如 m_xxx）")
    p_mem_unpin = mem_sub.add_parser(
        "unpin", help="取消永久置顶：恢复随时间自然衰减（教训类仍建议留在知识库）")
    p_mem_unpin.add_argument("id", help="记忆 id（如 m_xxx）")
    # #34 物理删除：双重确认（dust 冷静期 7 天 + --confirm <id 前 8 位>）
    p_mem_purge = mem_sub.add_parser("purge", help="物理删除记忆（#34）：需先转 dust 满 7 天 + --confirm <id前8位>（删前自动留台账）")
    # IDEA-08 记忆交换：标准格式导出/导入（兼容 mem0 风格 JSON）
    p_mem_export = mem_sub.add_parser("export", help="导出记忆库为标准交换格式 JSON（IDEA-08，含层级/重要度/关联边/感情状态）")
    p_mem_export.add_argument("--out", default=None, help="输出文件路径（缺省写到数据目录 memexchange-<时间戳>.json）")
    p_mem_export.add_argument("--no-dust", action="store_true", help="不导出淡忘区记忆")
    p_mem_import = mem_sub.add_parser("import", help="导入记忆：JSON 交换格式（mem0 风格）或 markdown（LS3-151 补齐 md 回灌）")
    p_mem_import.add_argument("file", help="导入文件路径（.json / .md）")
    p_mem_import.add_argument("--format", default="auto", choices=["auto", "json", "md"],
                              help="LS3-151：auto=按扩展名（默认）；json=交换格式；md=export 出的 markdown")
    p_mem_import.add_argument("--dry-run", action="store_true", help="只统计会导入多少条，不写盘")
    p_mem_import.add_argument("--allow-dup", action="store_true", help="允许重复文本（默认跳过已存在的）")
    # 软删除台账：purge 前的留底，可恢复
    p_shape = mem_sub.add_parser(
        "shape-audit", help="六爻位体检（只读）：64 格状态分布 + 当位/得中/有应违规")
    p_shape.add_argument("--limit", type=int, default=2000)
    p_shape.add_argument("--json", action="store_true")
    p_show = mem_sub.add_parser(
        "show", help="按 id 看整条记忆（支持唯一前缀/短号；索引法注入后取正文用这个）")
    p_show.add_argument("id", help="完整 id、hash 段前缀（8 位）或 m_ 短号")
    p_show.add_argument("--json", action="store_true")
    mem_sub.add_parser("trash-list", help="看软删除台账（purge 删掉的记忆留底，可恢复）")
    p_mem_tr = mem_sub.add_parser("trash-restore", help="从软删除台账恢复一条记忆")
    p_mem_tr.add_argument("id", help="记忆 id")
    p_mem_purge.add_argument("id", help="记忆 id（如 m_xxx）")
    p_mem_purge.add_argument("--confirm", required=True, help="确认码：必须等于 id 前 8 位")
    # v3.02 #10：事实保质期复核
    mem_sub.add_parser("review-list", help="列出已到期、该找用户复核的事实记忆（--ttl/--review-at）")
    p_mem_rc = mem_sub.add_parser("review-confirm", help="复核确认：这条事实用户确认过还作数，不再注入「待复核」提醒")
    p_mem_rc.add_argument("id", help="记忆 id（如 m_xxx）")
    mem_sub.add_parser("integrity",
                       help="记忆哈希链完整性校验（v3.02 #25）：报告第一条断裂的 id 与位置，只报告不修复")

    p_res = sub.add_parser("restore", help="从备份恢复记忆库（恢复前自动留现状备份）")
    p_res.add_argument("archive", help="备份 zip 路径（加密备份为 .zip.enc）")
    p_res.add_argument("--yes", action="store_true", help="跳过确认")
    p_res.add_argument("--password", default=None, help="加密备份的口令")
    p_res.add_argument("--exact", action="store_true",
                       help="严格回到备份时点：先删除现有受管文件再解包（默认只覆盖同名文件）")

    p_st = sub.add_parser("startup", help="会话开始钩子：注入记忆。返回码 0=正常 10=只读降级 2=未初始化")
    p_st.add_argument("--query", default="", help="本次会话主题关键词")
    p_st.add_argument("--budget", type=int, default=None)
    p_st.add_argument("--minimal", action="store_true",
                       help="极简注入（v3.59）：只留人格/状态/水位，省略技能库与人格自检。"
                            "resume 续聊默认用它——历史里已有完整块，不必再来一份")

    p_sync = sub.add_parser("sync", help="灵枢日志摘要同步进 DSH 记忆")
    p_sync.add_argument("target", nargs="?", default="dsh", choices=["dsh"])
    p_sync.add_argument("--dir", default="", help="DSH 记忆目录（默认 DSH_MEMORY_HOME / ~/.dsh-memory / 工作区 .workbuddy、.codebuddy）")
    p_sync.add_argument("--days", type=int, default=1, help="取最近 N 天的灵枢日志")
    p_sync.add_argument("--force", action="store_true", help="覆盖今日已存在的同步块")
    p_sync.add_argument("--dry-run", action="store_true", help="只预览，不写入")

    # ---- 聊天平台通道适配：QQ/微信/钉钉宿主把 (channel, group_id, user_id) 喂进来 ----
    p_ch = sub.add_parser("channel", help="聊天平台通道：带三元组写入/召回、跨群用户画像、owner 白名单管理")
    ch_sub = p_ch.add_subparsers(dest="channel_cmd", parser_class=_BrainParser)
    p_ch_remember = ch_sub.add_parser("remember", help="写入带通道三元组的记忆")
    p_ch_remember.add_argument("text", nargs="+")
    p_ch_remember.add_argument("--channel", required=True, help="平台名，如 qq / wechat / dingtalk")
    p_ch_remember.add_argument("--group", default="", help="群号；私聊留空")
    p_ch_remember.add_argument("--user", default="", help='全局用户标识，形如 "qq:10001"')
    p_ch_remember.add_argument("--kind", default="fact", choices=KINDS)
    p_ch_remember.add_argument("--importance", type=float, default=None, help="0-1 或 0-10")
    p_ch_remember.add_argument("--tags", default="")
    p_ch_remember.add_argument("--source", default="user", choices=["ai", "user", "dream"],
                               help="来源标记：通道里用户亲口内容传 user；AI 提炼传 ai")
    p_ch_remember.add_argument("--layer", default="hippo", choices=["hippo", "cortex"])

    p_ch_recall = ch_sub.add_parser("recall", help="按群隔离规则召回：同群 + 全局 + 该用户自己的记忆")
    p_ch_recall.add_argument("query", nargs="+")
    p_ch_recall.add_argument("--channel", required=True, help="平台名，如 qq / wechat / dingtalk")
    p_ch_recall.add_argument("--group", default="", help="群号；私聊留空")
    p_ch_recall.add_argument("--user", default="", help='全局用户标识，形如 "qq:10001"')
    p_ch_recall.add_argument("--k", type=int, default=8)
    p_ch_recall.add_argument("--json", action="store_true")
    p_ch_recall.add_argument("--asker", default="",
                             help='发起查询者。带 --target 时启用隐私门控（第三人查他人需目标 grant）')
    p_ch_recall.add_argument("--target", default="",
                             help='查「关于某人的记忆」的目标用户。带 --asker 时启用隐私门控；'
                                  '未授权则拒绝（退出码 4）')

    p_ch_user = ch_sub.add_parser("user", help="查看某用户跨群聚合的记忆画像")
    p_ch_user.add_argument("user", help='全局用户标识，形如 "qq:10001"')
    p_ch_user.add_argument("--k", type=int, default=20, help="最多列出 N 条（按时间倒序）")
    p_ch_user.add_argument("--group", default="",
                           help='授权校验所在的群 id（v3.75 安全修复）。第三人查询时按群作用域'
                                '校验本人的 grant；不给则从严，只认全域授权（"*"）。')
    p_ch_user.add_argument("--asker", default="",
                           help='发起查询的用户标识。带上即启用隐私门控：asker == 目标 → 全量；'
                                '否则要求目标已在本群（--group）grant，未授权则拒绝（退出码 4）。'
                                '不带 --asker 视为本机可信查询，保持旧行为。')

    # 群友隐私保护：授权操作的是「调用者自己」的授权，不能替别人 grant/revoke。
    # 通道上下文里调用时 --user 即调用者本人身份；纯本机可查 status。
    p_ch_priv = ch_sub.add_parser("privacy", help="群友隐私：grant / revoke / capture-on / capture-off / status（只能操作自己的授权）")
    p_ch_priv.add_argument("action", choices=["grant", "revoke", "status", "capture-on", "capture-off"])
    p_ch_priv.add_argument("--user", default="", help='调用者身份，形如 "qq:10001"（来自聊天平台时由宿主填）')
    p_ch_priv.add_argument("--channel", default="", help=argparse.SUPPRESS)
    p_ch_priv.add_argument("--group", default="", help=argparse.SUPPRESS)  # grant 作用域：在群内授权则只对该群可见
    p_ch_priv.add_argument("--expires-days", type=int, default=0,
                           help="grant 授权有效期（天），0 或不填为永久；到期自动视为未授权")

    p_ch_owner = ch_sub.add_parser("owner", help="主人白名单：add / remove / list")
    p_ch_owner.add_argument("action", choices=["add", "remove", "list"])
    p_ch_owner.add_argument("user", nargs="?", default="", help='形如 "qq:10001"（list 时省略）')
    # 宿主调用者身份（与操作目标 user 区分开）：owner add/remove 需按它做门控
    p_ch_owner.add_argument("--caller", default="", help=argparse.SUPPRESS)
    p_ch_owner.add_argument("--caller-channel", default="", help=argparse.SUPPRESS)

    # 宿主身份标记（可选，任何子命令都可附）：带 --user + --channel 的调用
    # 视为来自聊天平台，破坏性/系统级命令需过 owner 门控；纯本机调用不受限。
    for _p in (p_forget, p_dream, p_bak, p_res, p_sync):
        _p.add_argument("--channel", default="", help=argparse.SUPPRESS)
        _p.add_argument("--user", default="", help=argparse.SUPPRESS)
    # growth 组（knowledge/note/skill/…）在 _main 里单独解析，无法在此预挂——
    # 由 run() 入口用 _strip_channel_ctx 剥离并鉴权。

    args = parser.parse_args(argv)

    # 通道上下文标记：宿主可在敏感命令上附 --channel/--user 表明调用者身份
    # （这些子命令本身不带通道参数，这里统一补挂默认值，鉴权逻辑统一读取）。

    # ---- 通道上下文的敏感命令鉴权（统一走 _require_privileged）----
    # 带 --user + --channel 的调用来自聊天平台宿主：破坏性/系统级命令只认 owners/admins。
    # 纯本机 CLI 不带 --user，不受限（本机命令行默认信任，见 _require_privileged）。
    # 注意只对敏感命令生效：channel remember/user 等子命令的 --user 是数据参数
    # （记忆归属），不是调用者身份，不能拿来做鉴权。
    if args.cmd in ("forget", "dream", "backup", "restore", "sync"):
        if not _require_privileged(getattr(args, "user", "") or "",
                                   getattr(args, "channel", "") or "", args.cmd):
            return 3

    # channel owner add/remove：owner 管理是 owner 专属（admin 也不行，防通道内自封 owner）。
    # 通道上下文（--caller / --caller-channel 任一给出）必须显式携带合法 owner 身份；
    # 纯本机（两者皆空）按本机信任边界放行，与 _require_privileged 的无 --user 口径一致。
    if (args.cmd == "channel" and getattr(args, "channel_cmd", None) == "owner"
            and getattr(args, "action", "") in ("add", "remove")):
        _ou = (getattr(args, "caller", "") or "").strip()
        _oc = (getattr(args, "caller_channel", "") or "").strip()
        if _oc and not _ou:
            print("[拒绝] 通道上下文执行 owner 管理必须显式携带 --caller 身份。", file=sys.stderr)
            return 3
        if _ou and not is_owner(_ou):
            print(f"[拒绝] owner 管理仅限本机或已有 owner 执行"
                  f"（当前身份 {(_oc + ':') if _oc else ''}{_ou} 不是 owner）。", file=sys.stderr)
            return 3

    # ---- 只读降级：需要写盘的命令挡下来，读命令放行 ----
    if READONLY:
        action = getattr(args, "action", None)
        writing = (
            args.cmd in ("remember", "init", "restore", "forget", "capture", "extract")
            or (args.cmd == "dream" and not args.dry_run)
            or (args.cmd == "work" and action in ("add", "done", "flush", "clear"))
            or (args.cmd == "intent" and action in ("add", "done", "cancel", "reopen"))
            or (args.cmd == "topic" and action in ("touch", "feedback", "drop"))
            or (args.cmd == "persona" and action not in ("show", "path", "onboarding",
                                                         "history", "snapshots", "drift",
                                                         "check", "self-model"))
            or (args.cmd == "mind" and action in ("set", "tune"))
            or (args.cmd == "emotion" and action in ("feel", "evaluate", "mirror",
                                                     "adjust", "del", "cool"))
            or (args.cmd == "emotion" and action == "desire" and bool(args.emotion))
            or (args.cmd == "emotion" and action == "config"
                and any([args.empathy, args.gain is not None, args.max_intensity is not None,
                         args.suppress, args.notes]))
            or (args.cmd == "mode" and action != "show")
            or (args.cmd == "config" and action in ("set", "unset"))
            or (args.cmd == "sync" and not args.dry_run)
            or (args.cmd == "review" and action in ("confirm", "discard"))
            or (args.cmd == "archive" and (action == "restore"
                                           or action == "dust"
                                           or (action == "run" and not args.dry_run)))
            or (args.cmd == "assoc" and action in ("link", "unlink") )
            or (args.cmd == "assoc" and action == "auto" and not args.dry_run)
            or (args.cmd == "daily" and not args.dry_run)
            or (args.cmd == "usage")
            or (args.cmd == "user-rules" and action in ("add", "clear"))
            or (args.cmd == "channel" and getattr(args, "channel_cmd", None) == "remember")
            or (args.cmd == "channel" and getattr(args, "channel_cmd", None) == "owner"
                and getattr(args, "action", "") in ("add", "remove"))
            or (args.cmd == "channel" and getattr(args, "channel_cmd", None) == "privacy"
                and getattr(args, "action", "") in ("grant", "revoke", "capture-on", "capture-off"))
            or (args.cmd == "memory" and getattr(args, "mem_cmd", None) == "dust")
            or (args.cmd == "relink")                                  # 建链写盘，全量都算写
            or (args.cmd == "rebuild-embeds")                          # 重建向量写回各层文件
            or (args.cmd == "drift")                                   # 漂移走 persona.json 写盘
            or (args.cmd == "auto-archive" and not args.dry_run)
            or (args.cmd == "trash" and not args.list)  # 移动文件
            or (args.cmd == "shortcut")                # 写桌面 .lnk
            or (args.cmd == "auto-update" and not args.check)   # 改自身代码
        )
        if writing:
            print(f"[只读] 记忆库当前不可写，{args.cmd} 需要写盘。"
                  "改用 --home 指向可写目录，或先解除写保护。", file=sys.stderr)
            return 1

    if args.cmd == "init":
        ensure_home()
        if args.force:
            # 重置人格是最伤数据的一步：先把当前档案留一份副本。
            # 之前直接 save_persona(default_persona()) 覆盖，人格/初识/演化历史当场没。
            if (HOME / "persona.json").exists():
                bak = HOME / f"persona.json.pre-init-{now_ts()}"
                try:
                    shutil.copy2(HOME / "persona.json", bak)
                    print(f"旧人格档案已备份：{bak}（后悔了可手动改回）")
                except OSError as exc:
                    print(f"[警告] 备份旧人格档案失败：{exc}", file=sys.stderr)
            _dp = default_persona()
            _dp["_allow_empty"] = True   # init --force 显式重置：绕过 save_persona 空态守卫
            save_persona(_dp)
        p = load_persona()
        print(f"记忆库已就绪：{HOME}")
        print(f"人格档案：{HOME / 'persona.json'}")
        # #22 首次演示：记忆库完全空时，顺手写一条示例记忆 + 立刻 recall 演示，
        # 让新用户第一分钟就看到"以后我记住你的样子"。force 重置人格时不跑（用户明确要清空）。
        if not args.force and not load_all() and not load_archive():
            print("\n—— 首次记忆演示 ——")
            demo_text = "这是一条示例记忆：你可以用 remember 把约定、偏好、情绪高点都记下来，我会在新会话里回忆起来。"
            demo, _ = remember(demo_text, kind="fact", importance=0.6,
                               tags=["演示", "示例"], entities=["灵枢"])
            print(f"已写入示例记忆：{demo['id']}")
            print("现在回忆它：")
            for r in recall("示例记忆", k=3):
                m = r[0] if isinstance(r, (list, tuple)) else r
                print(f"  · [{m.get('layer')}] {m.get('text', '')[:60]}")
            print("（演示记忆可随时 forget 删除）")
        if not p.get("onboarding", {}).get("completed"):
            print("还没有初识：先问用户希望你叫什么、是什么性格；用户不知道就自己定。")
        print(persona_brief(p))
        return 0

    if args.cmd == "remember":
        # LS3-MEM-03（v5.103）：--batch <file.jsonl> 批量导入——每行一条
        # {"text": "...", "kind": "fact", "importance": 0.8, "tags": [...], "entities": [...]}
        # 逐条 remember，失败行不中断，最后给汇总报告。
        _batch_file = getattr(args, "batch", None)
        if _batch_file:
            _bp = pathlib.Path(_batch_file)
            if not _bp.is_file():
                print(f"[错误] 批量文件不存在：{_batch_file}", file=sys.stderr)
                return 1
            _ok = _fail = _skip = 0
            for ln_no, raw in enumerate(_bp.read_text(encoding="utf-8-sig").splitlines(), 1):
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    row = json.loads(raw)
                    txt = str(row.get("text") or "").strip()
                    if not txt:
                        _skip += 1
                        continue
                    _imp = row.get("importance")
                    try:
                        _imp = float(_imp) if _imp is not None else None
                    except (TypeError, ValueError):
                        _imp = None
                    remember(txt, str(row.get("kind") or "fact"), _imp,
                             [str(x) for x in (row.get("tags") or [])][:6],
                             [str(x) for x in (row.get("entities") or [])][:6],
                             str(row.get("source") or "user"))
                    _ok += 1
                except Exception as row_err:
                    print(f"  第 {ln_no} 行失败：{row_err}", file=sys.stderr)
                    _fail += 1
            print(f"批量导入完成：成功 {_ok} / 失败 {_fail} / 空行跳过 {_skip}")
            audit_log("cli", "remember_batch", str(_bp), f"ok={_ok} fail={_fail}")
            return 0 if _fail == 0 else 2
        # v3.02 #10：--ttl / --review-at 解析。ttl 支持天数（可小数）；
        # review-at 支持 YYYY-MM-DD（当天末尾）或裸时间戳。
        _ttl_days = _review_ts = None
        try:
            if args.ttl:
                _ttl_days = float(args.ttl)
                if _ttl_days <= 0:
                    raise ValueError
        except ValueError:
            print(f"[错误] --ttl 需要正数天数（可小数，如 30 或 0.5），收到：{args.ttl}", file=sys.stderr)
            return 1
        if args.review_at:
            s = args.review_at.strip()
            try:
                _review_ts = int(s)
            except ValueError:
                try:
                    _review_ts = int(datetime.strptime(s, "%Y-%m-%d")
                                     .replace(hour=23, minute=59, second=59).timestamp())
                except ValueError:
                    print(f"[错误] --review-at 需要 YYYY-MM-DD 或时间戳，收到：{args.review_at}", file=sys.stderr)
                    return 1
        rec, how = remember(" ".join(args.text), args.kind, args.importance,
                            [t for t in args.tags.split(",") if t],
                            [e for e in args.entities.split(",") if e],
                            args.source, args.layer,
                            emotion=(args.emotion or None),
                            ttl_days=_ttl_days, review_at=_review_ts,
                            correction=args.correction,
                            project=(getattr(args, "project", "") or "").strip() or None,
                            agent_id=(getattr(args, "agent_id", "") or "").strip() or None,
                            # v3.58 三层元数据（FRAS / 源指纹 / 负空间）
                            fras={"f": getattr(args, "fras_f", ""),
                                  "r": getattr(args, "fras_r", ""),
                                  "a": getattr(args, "fras_a", ""),
                                  "s": getattr(args, "fras_s", "")},
                            source_file=(getattr(args, "source_file", "") or "").strip() or None,
                            avoid=bool(getattr(args, "avoid", False)),
                            refs=[x.strip() for x in (getattr(args, "refs", "") or "").replace("，", ",").split(",") if x.strip()])
        # 超长正文会被 remember_max_chars 截断：显式告知，别让用户以为原样存下了
        _src_text = " ".join(args.text).strip()
        _stored_text = rec.get("text") or ""
        if _stored_text.endswith("…") and len(_src_text) > len(_stored_text):
            print(f"  ⚠ 正文超单条上限，已截断：{len(_src_text)} → {len(_stored_text)} 字"
                  "（config remember_max_chars 可调，默认 1200）")
        if getattr(args, "correction", False) and how != "merged":
            print("  #41 改口记录：已打 correction 标，永不自动合并/淡忘/归档（教训提炼优先读它）")
        print(f"{'已合并' if how == 'merged' else '已写入'}：{rec['id']} ({rec['layer']}, 重要性 {rec['importance']})")
        if rec.get("review_by"):
            print(f"  保质期：{fmt_date(rec['review_by'])} 到期，过期后注入标「待复核」"
                  "（复核确认：memory review-confirm <id>）")
        if rec.get("review") == "pending":
            print("  ⚠ 重要性高，已进待审池——用户确认前不当既定事实引用（brain.py review list 查看）")
        if rec.get("emotion"):
            print(f"  情绪标记：{rec['emotion']}（唤醒 {rec.get('emotional', '?')}，记得更牢）")
        print(f"  {rec['gist']}")
        # 水位自提醒（不依赖 AI 记得守则）：统计上次 startup 之后写入的新记忆条数，
        # 超过 3 条且距上次做梦超 4 小时 → 说明上下文在积累而没人触发压缩。
        # 写入路径顺带把"该做梦了"递到眼前，AI 忘了守则也能被脚本叫醒。
        try:
            _last = (load_config().get("last_startup") or {}).get("ts") or 0
            # 只数不取：流式统计各层新增条数，避免为一条提醒把全部记忆载入内存
            _n = sum(count_recent(layer, _last,
                                  lambda m, _l=layer: m.get("layer") in ("hippo", "cortex"))
                     for layer in ("hippocampus", "cortex"))
            if _n >= 3 and now_ts() - (load_dream_state().get("last_dream") or 0) > 4 * HOUR:
                print("  ☕ 水位提醒：本会话已写入 3 条以上记忆且距上次做梦超过 4 小时——"
                      "上下文可能在积累，跑 `dream --auto` 压缩一下。")
        except Exception as _e:
            log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        _wait_embeds()   # 等异步嵌入收尾再退出，防止 daemon 线程持锁被硬杀留残锁
        return 0

    if args.cmd == "capture":
        payload = " ".join(args.payload)
        res = capture(payload, tag=args.tag, kind=args.kind,
                      importance=args.importance, raw_only=args.raw_only)
        print(f"已封存 {res['chars']} 字：进记忆库 {len(res['saved'])} 段"
              + (f"，跳过重复 {res['skipped']} 段" if res["skipped"] else ""))
        if res["archive"]:
            print(f"  原文归档：{res['archive']}")
        else:
            print("  （--raw-only：只归档，未逐段进记忆库）")
        print("  这些是原文快照，做梦会压缩它们但不会淡化或丢弃。")
        return 0

    if args.cmd == "extract":
        # 即记即存（静默自动化）：调度插件把最近几轮对话文本写成临时文件，
        # 这里惊异门控过滤后复用 capture（原文归档 + 海马体逐段 + 去重）。
        # 任何失败都只打 stderr 一行、退出码非零——调用方 fire-and-forget，不吵人。
        try:
            fp = Path(args.file).expanduser()
            text = fp.read_text(encoding="utf-8", errors="replace").strip() if fp.exists() else ""
            try:
                # 只删自家临时文件：调用方传进来的真实文件绝不删（规矩：只移不删）
                _cleanup_own_tempfile(str(fp), bool(getattr(args, "cleanup", False)))
            except Exception as _e:
                log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
            if len(text) < args.min_chars:
                # 太短/空：没有值得记的，静默成功退出（不是错误，别惊动任何人）
                return 0
            res = capture(text, tag=args.tag, kind="episode", importance=None)
            saved = len(res.get("saved", []))
            skipped = res.get("skipped", 0)
            # v3.55：封存成功后再顺手判一次情绪（纯词表，强度封顶 0.35）。
            # 整段兜住：心情没记住是小事，对话没封存才是大事。
            try:
                from emotion import auto_appraise
                # 契约：返回 {emotion, intensity, polarity, hits}；不写时返回 None
                # （门槛：≥80 字、≥2 个命中词、正负混说不猜）。**不含 valence**。
                ev = auto_appraise(text)
                # P2-3 情绪驱动的记忆权重：判出**负面**时给刚封存那批记忆加权
                # （"记仇"效应）。valence 用常量 -0.6 明确越过负面阈值；
                # 正面/中性一律不碰。
                try:
                    if (isinstance(ev, dict)
                            and ev.get("polarity") == "negative"
                            and core.load_config().get("emotion_memory_weight", True)):
                        _i = float(ev.get("intensity") or 0)
                        import memory as _mem_mod
                        # capture() 的 saved 是**记录列表**（不是 id 列表），显式取 id
                        for _it in (res.get("saved") or [])[:20]:
                            _mid = _it.get("id") if isinstance(_it, dict) else _it
                            if _mid:
                                _mem_mod.touch_by_emotion(_mid, -0.6, _i)
                except Exception as exc:  # noqa: BLE001
                    log_event("emotion-auto", f"情绪加权失败（封存已成功，可忽略）：{exc}",
                              level="warn")
            except Exception as exc:
                log_event("emotion-auto", f"extract 情绪评价失败（封存已成功，可忽略）：{exc}",
                          level="warn")
            if saved or skipped:
                print(f"即记：封存 {saved} 段" + (f"，跳过重复 {skipped} 段" if skipped else ""))
            return 0
        except PermissionError:
            print("[只读] 记忆库不可写，extract 跳过", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"[extract] 静默失败：{exc}", file=sys.stderr)
            return 2

    if args.cmd == "prior":
        task = " ".join(args.task).strip()
        _tf = (getattr(args, "task_file", "") or "").strip()
        if _tf:
            try:
                from pathlib import Path as _P
                task = _P(_tf).read_text(encoding="utf-8-sig").strip()
            except OSError as exc:
                print(f"[错误] 读不到 --task-file：{exc}", file=sys.stderr)
                return 1
            finally:
                try:
                    # 只删自家临时文件；读取失败也**不删**调用方给的路径
                    _cleanup_own_tempfile(_tf, bool(getattr(args, "cleanup", False)))
                except OSError:
                    pass
        if not task:
            print('用法：prior "要做的事/要查的问题"', file=sys.stderr)
            return 1
        p = memory.prior_work(task, k=args.k)
        if args.render:
            txt = memory.render_prior(p, budget_chars=args.budget)
            if txt:
                print(txt)
            return 0
        if args.json:
            print(json.dumps(p, ensure_ascii=False, indent=2))
            return 0
        if not p["total"]:
            print(f"没有找到与「{task[:40]}」相关的历史——这次是新的，可以放心调研。")
            print("（查完记得 `remember` 结论、`lesson` 记坑，下次就不用重来。）")
            return 0
        print(memory.render_prior(p, budget_chars=args.budget))
        return 0

    if args.cmd == "recall":
        # P5 #21：按 id 展开逐字原文——先于普通召回处理，绕过 query 逻辑
        _vb_id = getattr(args, "verbatim", "") or ""
        if _vb_id:
            from memory import verbatim_source
            r = verbatim_source(_vb_id)
            if not r.get("ok"):
                print(f"[错误] {r.get('reason')}", file=sys.stderr)
                return 1
            if getattr(args, "json", False):
                print(json.dumps(r, ensure_ascii=False, indent=2))
            else:
                print(f"# 逐字原文 · {r.get('path')}（取法：{r.get('via')}）\n")
                print(r.get("text", ""))
            return 0
        query = " ".join(args.query)
        # LS3-168（v6.27.0）：剥离 tag:/kind:/date: 高级过滤语法。
        # ⚠ 注意：这里**只能**导入 cli.py 里原本不存在的名字（parse_search_query /
        # match_search_filters）。绝不能导入 load_all —— Python 规则「函数内出现
        # import/赋值，该名就成了整个函数的局部变量」，而 _main 前面（init 分支等）
        # 已经在裸用 load_all（那是 brain.py 命名空间合并注入的全局名）。
        # 一导入它就会被遮蔽成"未赋值的局部变量"，直接把 brain.py init 搞崩。
        # 取全库请走下面的 _mem_sq 模块别名，别碰那个全局名。
        from memory import parse_search_query, match_search_filters
        import memory as _mem_sq
        query, _search_filters = parse_search_query(query)
        if not query and not _search_filters:
            for m in recent(args.k):
                _print_mem(m)
            return 0
        # LS3-149（v6.20.1）：时间窗解析——支持 7d/24h/2026-12-01 三种写法
        _since = _until = None
        _bad = []
        if getattr(args, "since", None):
            _since = parse_time_bound(args.since)
            if _since is None:
                _bad.append("--since " + str(args.since))
        if getattr(args, "until", None):
            _until = parse_time_bound(args.until)
            if _until is None:
                _bad.append("--until " + str(args.until))
        if _bad:
            print("[错误] 时间写法解析不了：" + "、".join(_bad)
                  + "（可用：7d / 24h / 30m / 2026-12-01 / 2026-12-01 15:30）",
                  file=sys.stderr)
            return 1
        if _since is not None and _until is not None and _since > _until:
            print("[错误] --since 晚于 --until，区间为空", file=sys.stderr)
            return 1
        # LS3-168（v6.27.0）：有过滤条件时多取候选，过滤后再截断到 k
        _fetch_k = max(args.k * 4, 40) if _search_filters else args.k
        if query:
            results = recall(query, _fetch_k, include_archive=args.include_archive,
                             mode=args.mode, with_evidence=args.evidence,
                             since=_since, until=_until,
                             project=(getattr(args, "project", "") or "").strip() or None, agent_id=(getattr(args, "agent_id", "") or "").strip() or None)
        else:
            # 只有过滤条件、没有自由文本：直接全库筛，按重要度+新鲜度排序
            _hit = [x for x in _mem_sq.load_all() if match_search_filters(x, _search_filters)]
            _hit.sort(key=lambda x: (float(x.get("importance") or 0),
                                     float(x.get("created") or 0)), reverse=True)
            # score 传 None：纯过滤没有语义相关度，_print_mem 就不画「回忆度」那行
            results = [(x, None, {"filter": 1.0}) for x in _hit[:_fetch_k]]
        if _search_filters:
            results = [(m, s, p) for m, s, p in results
                       if match_search_filters(m, _search_filters)][:args.k]
        record_retrieval(query, results, channel="recall")
        # 知识条目命中提示：recall 原本只查记忆层，顺带在 knowledge.jsonl 里做
        # 简单词面匹配——这个问题曾被沉淀成知识时先亮出来（含待审核条目），
        # 提醒"该问题曾有记录"，避免同一结论反复踩。
        try:
            import growth
            q_terms = {t for t in query.lower().split() if len(t) >= 2}
            k_hits = []
            for kb in growth.load_knowledge():
                if kb.get("status") == "discarded":
                    continue
                hay = (str(kb.get("title", "")) + " " + str(kb.get("body", ""))).lower()
                if q_terms and sum(1 for t in q_terms if t in hay) >= max(1, len(q_terms) // 2):
                    k_hits.append(kb)
            if k_hits:
                st = "、".join(sorted({str(x.get("status")) for x in k_hits}))
                print(f"  💡 该问题曾有记录：命中知识条目 {len(k_hits)} 条（状态 {st}），"
                      "brain.py knowledge list 查看；pending 条目需确认后再引用。")
        except Exception:
            pass  # 知识提示是加分项，失败不影响回忆
        # #36 教训命中提示：与知识命中同理——教训库里已有相关教训时先亮出来
        # （「已有教训：xxx」），别让同一个坑再踩一次。
        try:
            l_hits = injectable_lessons(query, k=5)
            l_hit = [l for l in l_hits if l.get("_hit")]
            if l_hit:
                print("  ⚠️ 已有教训："
                      + "；".join(str(l.get("text", ""))[:60] for l in l_hit[:2])
                      + "（lessons 查看 / lessons validate 校准）")
        except Exception:
            pass  # 教训提示是加分项，失败不影响回忆
        if args.json:
            print(json.dumps([{"memory": m, "score": s, "parts": p} for m, s, p in results], ensure_ascii=False, indent=2))
        else:
            # LS3-168：有过滤条件时把生效条件也显示出来
            _disp_q = " ".join(args.query) or ("（无自由文本）" if _search_filters else query)
            print(f"回忆「{_disp_q}」→ {len(results)} 条\n")
            if _search_filters:
                _fparts = []
                if _search_filters.get("tags"):
                    _fparts.append("标签 " + "/".join(_search_filters["tags"]))
                if _search_filters.get("kinds"):
                    _fparts.append("类型 " + "/".join(_search_filters["kinds"]))
                if _search_filters.get("dates"):
                    _fparts.append("日期 " + "/".join(_search_filters["dates"]))
                print(f"  🔎 过滤条件：{'；'.join(_fparts)}\n")
            for m, s, parts in results:
                _print_mem(m, s, parts)
        return 0

    if args.cmd == "deref":
        # #46 Memex 按需解引用：摘要/蒸馏产物 → 证据原文
        try:
            ev = dereference(args.memory_id)
        except (PermissionError, ValueError) as exc:
            print(f"[错误] {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps({"memory_id": args.memory_id, "evidence": ev},
                             ensure_ascii=False, indent=2))
            return 0
        if not ev:
            print(f"「{args.memory_id}」没有可解引用的证据（无指针或证据已清理）。")
            return 0
        print(f"「{args.memory_id}」的证据原文 {len(ev)} 条：\n")
        for e in ev:
            tag = "（已过时·被取代）" if e.get("superseded_by") else ""
            print(f"  {e['id']}  {e.get('kind', '')} {tag}  {fmt_time(e.get('created'))}")
            print(f"    {(e.get('text') or '')[:300]}")
        return 0

    if args.cmd == "usage":
        if args.bad and args.reply:
            print("--bad 与 --reply 不能同时用：负反馈和核对分开跑。", file=sys.stderr)
            return 1
        if args.bad:
            # v3.02 #9：召回负反馈
            try:
                r = usage_bad(args.bad)
            except (KeyError, ValueError, PermissionError) as exc:
                print(f"[错误] {exc}", file=sys.stderr)
                return 1
            if args.json:
                print(json.dumps(r, ensure_ascii=False, indent=2))
                return 0
            print(f"已记负反馈：{r['id']}（第 {r['bad_count']} 次否定，"
                  f"assoc 负边权重 {r['weight']}）。下次召回会降权。")
            return 0
        if not args.reply:
            print("用法：usage --reply <本轮回复文本> 或 usage --bad <记忆id>", file=sys.stderr)
            return 1
        r = evaluate_retrieval_usage(args.reply)
        if r.get("error"):
            print(r["error"], file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
            return 0
        print(f"回忆使用核对（{r['channel'] or 'recall'}）：{r['used']}/{r['recalled']} 条用上"
              f"（{r['rate']:.0%}）" + (f" · 查询「{r['query']}」" if r.get("query") else ""))
        for it in r["items"]:
            mark = "✓" if it["used"] else "·"
            hits = "、".join(it.get("hits") or []) or "无重叠"
            print(f"  {mark} {it['id']}  共享 {it['shared']} 个词元（{it['ratio']:.0%}）：{hits}")
        return 0

    if args.cmd == "inject":
        injection = build_injection(" ".join(args.query), args.budget,
                                minimal=bool(getattr(args, "minimal", False)))
        # v3.02 #11：情绪自动输入——用户最新一句话过轻量启发式，命中就附候选。
        # 只产候选：落不落盘、强度调多少，由 AI 自己判断后调 feel()/mirror()。
        if getattr(args, "user_said", None):
            try:
                from emotion import emotion_auto_candidate
                cand = emotion_auto_candidate(args.user_said)
                if cand:
                    injection += ("\n\n## 情绪候选（启发式，仅供参考，没写入）\n"
                                  f"- 检测到用户可能情绪：{cand['emotion']}"
                                  f"（强度约 {cand['intensity']:.0%}）——{cand['why']}\n"
                                  "- 如属实可调 feel()/emotion_mirror() 记录；拿不准就忽略，别硬演。")
            except Exception as _e:
                log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
                pass
        print(injection)
        return 0

    if args.cmd == "inject-drift":
        rep = inject_drift(args.runs, args.query or "")
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0 if rep["ok"] else 1
        print(f"注入漂移自检（{rep['runs']} 次）："
              + ("稳定 ✅" if rep["ok"] else "有漂移 ⚠"))
        print(f"  稳定前缀 {rep['stable_chars']} 字符（占全包 {rep['stable_share']:.0%}）")
        print(f"  公共前缀 {rep['common_prefix_chars']} 字符，稳定度 {rep['stable_ratio']:.2%}")
        if not rep["marker_found"]:
            print("  ⚠ 没找到实时状态分界线——注入包结构可能被改坏了")
        if rep["minute_content_in_stable"]:
            print("  ⚠ 稳定前缀里混进了分钟级时间（HH:MM）——会每分钟毁掉一次 prompt 缓存")
        if rep["first_diff_at"] >= 0:
            print(f"  首个差异位置：第 {rep['first_diff_at']} 字符")
        return 0 if rep["ok"] else 1

    if args.cmd == "context-stats":
        # P0 上下文账单：build_injection 内部按段记账，这里只负责渲染表格 / JSON。
        rep: dict = {}
        build_injection(args.query or "", args.budget, rep)
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0
        budget = int(rep.get("budget") or 0)
        print(f"上下文账单（字符→token 估算，chars_per_token={rep['chars_per_token']:g}）")
        # I3 口径澄清（结案）：这不是 bug，是两个**故意不同**的口径，别再试图对齐。
        #   装配 char_budget = budget×1.8（给中文分词留余量，装配按它做硬上限）
        #   账单 chars_per_token = 2（显示/对比用的统一折算）
        # 历史上试过把 2 改成 1.8 去"对齐"，结果 4 个测试挂且证据不足，已回退。
        _cb = rep.get("char_budget")
        if _cb:
            print(f"装配口径 char_budget={_cb} 字符（budget×1.8，中文余量）；"
                  "与账单的 chars_per_token 故意不同，不要互相换算。")
        print(f"{'段':<11}{'字符':>6}{'估算token':>10}{'占预算':>6}")
        print("-" * 44)
        for sec in rep["sections"]:
            print(f"{sec['name']:<12}{sec['chars']:>8}{sec['tokens']:>12}"
                  f"{sec['budget_frac']:>9.1%}")
        print("-" * 44)
        used_frac = (rep["total_tokens"] / budget) if budget else 0.0
        print(f"{'总计':<10}{rep['total_chars']:>8}{rep['total_tokens']:>12}{used_frac:>9.1%}")
        over = rep["total_tokens"] > budget
        print(f"预算 {budget} tokens：{'超限 ⚠' if over else '未超限 ✅'}"
              f"（余量 {budget - rep['total_tokens']} tokens）")
        return 0

    if args.cmd == "ab-stats":
        # P4 灰度骨架：只读聚合 metrics.jsonl 的 context_ab 采样行；不写盘、不碰每日 metrics 行。
        import context_ab
        rep = context_ab.summary(args.days)
        rep["context_mode"] = context_ab.context_mode()
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0
        print(f"上下文装配 A/B（近 {rep['window_days']:g} 天，当前模式 {rep['context_mode']}）："
              f"{rep['total']} 个样本")
        if not rep["total"]:
            print("（没有样本：config.context_ab.enabled=true 且命中采样率才会记账；"
                  "默认关闭，不影响正常注入）")
            return 0
        print(f"  节省比例：均值 {rep['mean_saved_pct']}% · p50 {rep['p50_saved_pct']}% · "
              f"p95 {rep['p95_saved_pct']}%")
        print(f"  token：legacy 均值 {rep['mean_legacy_tokens']} → "
              f"budgeted 均值 {rep['mean_budgeted_tokens']}")
        for _mode, st in rep["by_mode"].items():
            print(f"  - {_mode}：{st['count']} 个 · 均值 {st['mean_saved_pct']}% · "
                  f"p50 {st['p50_saved_pct']}% · p95 {st['p95_saved_pct']}%")
        return 0

    if args.cmd == "failures":
        import failures
        rep = ({"recent": failures.recent(args.recent)} if args.recent
               else failures.summarize(args.days, args.top))
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0
        if args.recent:
            for r in rep["recent"]:
                print(f"[{time.strftime('%m-%d %H:%M', time.localtime(r.get('ts', 0)))}] "
                      f"{r.get('kind')} · {r.get('msg')}")
            return 0
        print(f"近 {rep['window_days']:g} 天被吞掉的异常：{rep['total']} 次"
              + (f"（{', '.join(f'{k}={v}' for k, v in rep['by_kind'].items())}）"
                 if rep["by_kind"] else ""))
        for g in rep["top"]:
            when = time.strftime('%m-%d %H:%M', time.localtime(g["last_ts"]))
            print(f"- {g['kind']} ×{g['count']}（最近 {when}）：{g['sample'][:100]}")
        if not rep["top"]:
            print("（没有记录：要么真的没出错，要么还没接 failures.record）")
        return 0

    if args.cmd == "rag":
        import session_rag
        if args.action == "init":
            rep = session_rag.init_db()
        elif args.action == "ingest":
            if not args.arg:
                print("[错误] ingest 需要一个 .jsonl 文件", file=sys.stderr)
                return 2
            rep = session_rag.ingest_jsonl(args.arg, session=args.session,
                                           platform=args.platform, workspace=args.workspace)
        elif args.action == "search":
            rows = session_rag.search(args.arg, args.k)
            if args.json:
                print(json.dumps(rows, ensure_ascii=False, indent=2))
                return 0 if rows else 1
            print(f"检索「{args.arg}」→ {len(rows)} 条")
            for r in rows:
                print(f"- [{r['session']}/{r['role']}] {r['text'][:120]}")
            return 0 if rows else 1
        elif args.action == "serve":
            print(f"检索服务：http://127.0.0.1:{args.port}（POST /v1/search，GET /health）")
            session_rag.serve(port=args.port)
            return 0
        else:
            rep = session_rag.stats()
        print(json.dumps(rep, ensure_ascii=False, indent=2) if args.json
              else f"OK {rep}")
        return 0

    if args.cmd == "optimize":
        assume_yes = bool(args.yes)
        # 1. 记忆冷热归档演练/执行
        d_res = dust_archive(dry_run=not assume_yes)
        # 2. 空间管家统计
        safety_pruned = HOME / ".safety" / ".pruned"
        backup_pruned = _default_backup_dir() / ".pruned"
        hk_targets = [("快照归档区", safety_pruned), ("备份归档区", backup_pruned)]
        total_sz = sum(f.stat().st_size for _, d in hk_targets if d.is_dir() for f in d.rglob("*") if f.is_file())
        total_cnt = sum(1 for _, d in hk_targets if d.is_dir() for f in d.rglob("*") if f.is_file())

        if assume_yes and total_cnt > 0:
            import trash as _trash
            now_str = datetime.now().strftime("%Y%m%d_%H%M%S")
            trash_dir = _trash.trash_root() / f"{now_str}_housekeeping_pruned"
            trash_dir.mkdir(parents=True, exist_ok=True)
            for _, dir_path in hk_targets:
                if dir_path.is_dir() and any(dir_path.iterdir()):
                    dest_sub = trash_dir / f"{dir_path.parent.name}_{dir_path.name}"
                    shutil.move(str(dir_path), str(dest_sub))
                    dir_path.mkdir(parents=True, exist_ok=True)
            readme = trash_dir / "来源说明.txt"
            readme.write_text(f"时间：{now_str}\n来源：brain.py optimize 清理\n说明：快照与备份修剪区清理，释放空间。\n", encoding="utf-8")

        # 3. 待审核项目快照
        rev = review_report()
        rev_count = len(rev.get("memories", [])) + len(rev.get("knowledge", [])) + len(rev.get("lessons", []))

        report_data = {
            "dry_run": not assume_yes,
            "dust_archived": d_res.get("count", 0),
            "dust_remaining": d_res.get("kept", 0),
            "pruned_files": total_cnt,
            "pruned_mb": round(total_sz / 1024 / 1024, 2),
            "pending_reviews": rev_count
        }

        if args.json:
            print(json.dumps(report_data, ensure_ascii=False, indent=2))
            return 0

        print("=== 灵枢记忆系统 · 综合优化 ===")
        act_word = "已下沉冷归档" if assume_yes else "可下沉冷归档"
        print(f"  · 冷热分流：{act_word} {d_res.get('count', 0)} 条淡忘记忆 → archive.jsonl（热层保留 {d_res.get('kept', 0)} 条）")
        if assume_yes and total_cnt > 0:
            print(f"  · 磁盘空间：已安全迁移 {total_cnt} 个文件（约 {round(total_sz / 1024 / 1024, 2)} MB）至垃圾桶")
        else:
            print(f"  · 磁盘空间：可回收释放 {total_cnt} 个文件（约 {round(total_sz / 1024 / 1024, 2)} MB）")
        print(f"  · 待审核池：当前有 {rev_count} 项等待确认（review 可查）")

        if not assume_yes:
            print("\n[提示] 以上为预演模式。执行真实优化请运行：python scripts/brain.py optimize --yes")
        else:
            print("\n[完成] 综合优化执行完毕！")
        return 0

    if args.cmd == "housekeeping":
        import shutil as _sh
        import trash as _trash
        assume_yes = bool(args.yes)
        safety_pruned = HOME / ".safety" / ".pruned"
        backup_pruned = _default_backup_dir() / ".pruned"
        targets = [("快照归档区", safety_pruned), ("备份归档区", backup_pruned)]
        hk_stats = []
        # LS2-077（v5.88）：历史 crash-*.log 排查残留纳入管家清理
        # （超 14 天的崩溃堆栈不再有排查价值；只移不删进垃圾桶，与其他归档同规矩）
        _crash_cut = now_ts() - 14 * 86400
        _crash_files = [f for f in HOME.glob("crash-*.log")
                        if f.is_file() and f.stat().st_mtime < _crash_cut]
        total_sz = sum(f.stat().st_size for f in _crash_files)
        total_cnt = len(_crash_files)
        for label, dir_path in targets:
            cnt, sz = 0, 0
            if dir_path.is_dir():
                for f in dir_path.rglob("*"):
                    if f.is_file():
                        cnt += 1
                        sz += f.stat().st_size
            hk_stats.append({"label": label, "path": str(dir_path), "files": cnt, "bytes": sz, "mb": round(sz / 1024 / 1024, 2)})
            total_cnt += cnt
            total_sz += sz

        # LS2-077：crash 日志统计并入预检报告
        if _crash_files:
            hk_stats.append({"label": "崩溃日志残留（超14天）", "path": str(HOME),
                             "files": len(_crash_files),
                             "bytes": sum(f.stat().st_size for f in _crash_files),
                             "mb": round(sum(f.stat().st_size for f in _crash_files) / 1024 / 1024, 2)})

        if not assume_yes:
            if args.json:
                print(json.dumps({"dry_run": True, "total_files": total_cnt, "total_mb": round(total_sz / 1024 / 1024, 2), "items": hk_stats}, ensure_ascii=False, indent=2))
                return 0
            print("【空间管家 · 预检报告】遵循「只移不删」铁律：")
            for s in hk_stats:
                print(f"  · {s['label']}：{s['files']} 个文件，共 {s['mb']} MB （{s['path']}）")
            print(f"\n可回收释放：{total_cnt} 个文件，共 {round(total_sz / 1024 / 1024, 2)} MB")
            print("确认��档请加参数：brain.py housekeeping --yes （文件将移入程序目录「垃圾桶」，绝不硬删）")
            return 0

        # 执行归档到程序垃圾桶
        now_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        trash_dir = _trash.trash_root() / f"{now_str}_housekeeping_pruned"
        trash_dir.mkdir(parents=True, exist_ok=True)
        moved_info = []
        for label, dir_path in targets:
            if dir_path.is_dir() and any(dir_path.iterdir()):
                dest_sub = trash_dir / f"{dir_path.parent.name}_{dir_path.name}"
                try:
                    _sh.move(str(dir_path), str(dest_sub))
                    dir_path.mkdir(parents=True, exist_ok=True)
                    moved_info.append({"label": label, "from": str(dir_path), "to": str(dest_sub), "ok": True})
                except Exception as exc:
                    moved_info.append({"label": label, "from": str(dir_path), "error": str(exc), "ok": False})

        # LS2-077：crash 日志逐个移入垃圾桶（只移不删）
        crash_dest = trash_dir / "crash_logs"
        for cf in _crash_files:
            try:
                crash_dest.mkdir(parents=True, exist_ok=True)
                _sh.move(str(cf), str(crash_dest / cf.name))
                moved_info.append({"label": "崩溃日志", "from": str(cf),
                                   "to": str(crash_dest / cf.name), "ok": True})
            except Exception as exc:
                moved_info.append({"label": "崩溃日志", "from": str(cf), "error": str(exc), "ok": False})

        readme = trash_dir / "来源说明.txt"
        readme.write_text(f"时间：{now_str}\n来源：brain.py housekeeping 清理各 .pruned 归档区\n说明：包含快照修剪区及备份修剪区的历史文件，释放工作区磁盘空间；若需永久删除由用户手工清空本垃圾桶目录。\n", encoding="utf-8")

        if args.json:
            print(json.dumps({"ok": True, "trash_dir": str(trash_dir), "released_mb": round(total_sz / 1024 / 1024, 2), "details": moved_info}, ensure_ascii=False, indent=2))
            return 0
        print(f"[空间管家] 成功将归档历史移入垃圾桶：{trash_dir}")
        print(f"释放空间：约 {round(total_sz / 1024 / 1024, 2)} MB；未执行硬删除，如有需要可手动彻底清空垃圾桶。")
        return 0

    if args.cmd == "trash":
        import trash as _trash
        if args.list:
            info = _trash.list_trash()
            if args.json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
                return 0
            print(f"垃圾桶：{info['dir']}")
            if not info["items"]:
                print("  （空）")
            for it in info["items"]:
                print(f"  {'[目录] ' if it['is_dir'] else ''}{it['name']}  {it['mtime']}")
            print("\n清空由你自己做（AI 不删文件）。")
            return 0
        if not args.paths:
            print("用法：brain.py trash <路径...> [--why 原因]；查看用 trash --list",
                  file=sys.stderr)
            return 1
        res = _trash.move_to_trash(args.paths, args.why)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res["ok"] else 1
        for m in res["moved"]:
            print(f"已移入垃圾桶：{m['from']}")
            print(f"  → {m['to']}")
        for f in res["failed"]:
            print(f"[跳过] {f['path']}：{f['error']}", file=sys.stderr)
        if res["moved"]:
            print("没有删除任何东西；要清空请你自己动手。")
        return 0 if res["ok"] else 1

    if args.cmd == "skill-evolve":
        import growth as _g_evo
        r = _g_evo.skill_evolve(days=args.days, dry_run=args.dry_run)
        if args.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
            return 0 if r.get("ok") else 1
        if not r.get("ok"):
            print(f"[错误] {r.get('error')}", file=sys.stderr)
            return 1
        if not r["skills"]:
            print("没有标了 `skill:<名字>` 标签的记忆（至少 2 条才会生成贴士）。")
            return 0
        for s in r["skills"]:
            note = s.get("skipped") or f"贴士 {s['tips']} 条，新写入 {s['written']} 条"
            print(f"  {s['name']}：{s['memories']} 条相关记忆 → {note}")
            if s.get("path"):
                print(f"    {s['path']}")
        print(f"合计新写入 {r['total_written']} 条" + ("（dry-run，未落盘）" if args.dry_run else ""))
        return 0

    if args.cmd == "stage":
        import growth as _g
        s = _g.stage_state()
        if args.json:
            print(json.dumps(s, ensure_ascii=False, indent=2))
            return 0
        print(f"灵枢健康度：{s['label']}")
        print(f"  自审 {s['self_reviews']} 次 · 标签/实体覆盖 {s['coverage'] * 100:.0f}%"
              f" · 漂移修复过《{'是' if s['drift_fixed'] else '否'}》".replace("《", "").replace("》", ""))
        if s["next"]:
            print("  下一步：" + "；".join(s["next"]))
        return 0

    if args.cmd == "speak-up":
        import speak_up as _su
        _stmt = getattr(args, "statement", "") or ""
        _sf = getattr(args, "statement_file", "") or ""
        if _sf:
            try:
                _stmt = Path(_sf).read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                print(f"[错误] 读不了 --statement-file：{exc}", file=sys.stderr)
                return 1
            finally:
                # 临时文件用完即删——但只删**自家**创建的（lingshu- 前缀 + 在系统临时目录）
                _cleanup_own_tempfile(_sf, True)
        r = _su.maybe(_stmt,
                      force=bool(getattr(args, "force", False)))
        if args.json:
            print(json.dumps(r, ensure_ascii=False))
            return 0
        if r.get("triggered"):
            print(r["text"])
            return 0
        print(f"（不搭话：{r.get('reason')}）")
        return 0

    if args.cmd == "token-calib":
        import token_calib as _tcal
        rep = _tcal.refit(write=args.refit)
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0 if rep.get("ok") else 1
        print(_tcal.render(rep))
        if args.refit and rep.get("fit"):
            print("\n已用 Python 结果重写 token-calib.json")
        return 0

    if args.cmd == "shortcut":
        import desktop_shortcut as _ds
        if args.remove:
            r = _ds.remove(args.name)
            print(f"已删除桌面快捷方式：{r.get('path')}" if r.get("removed")
                  else "桌面没有该快捷方式（无需删除）")
            return 0 if r.get("ok") else 1
        if args.ensure:
            r = _ds.ensure(args.name)
            if r.get("skipped"):
                print(f"跳过：{r.get('reason')}")
                return 0
        else:
            r = _ds.create(args.name, args.port or None)
        if r.get("ok"):
            print(f"已在桌面创建「{args.name}」：{r['path']}")
            print(f"  启动器：{r['launcher']}")
            print("  双击即可静默启动面板（不会弹黑窗）")
            return 0
        print(f"[错误] 创建失败：{r.get('reason')}", file=sys.stderr)
        return 1

    if args.cmd == "auto-update":
        import panel_update as _pu
        _src = None if args.source == "auto" else args.source
        if args.check:
            res = _pu.check(force_pull=True, source=_src)
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
                return 0
            print(f"当前 {res.get('current')} / 最新 {res.get('latest')} "
                  f"（来源 {res.get('source') or 'auto'}）"
                  f"→ {'有新版可更新' if res.get('update_available') else '已是最新'}")
            return 0
        res = _pu.run(force=args.force, source=_src)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        if res.get("skipped"):
            print(f"跳过：{res.get('reason')}")
            return 0
        if res.get("ok"):
            print(f"已更新（来源 {res.get('source') or 'auto'}）："
                  f"{res.get('from')} → {res.get('to')}；更新前备份 {res.get('backup')}")
            return 0
        print(f"[错误] {res.get('reason')}", file=sys.stderr)
        return 1

    if args.cmd == "checkpoint":
        from checkpoint import checkpoint
        rep = checkpoint(args.repo or None, args.note,
                         dry_run=args.dry_run, force=args.force)
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0 if rep.get("ok") else 1
        if rep.get("skipped"):
            print(f"未写：{rep.get('reason')}")
            if args.dry_run and rep.get("text"):
                print(rep["text"])
        else:
            print(rep["text"])
            print(f"已记为 episode {rep.get('memory_id')}（{rep['reason']}）"
                  + ("（dry-run，未落库）" if args.dry_run else ""))
        return 0 if rep.get("ok") else 1

    if args.cmd == "session-summary":
        from session_summary import maybe_summarize, load as ss_load, rollback as ss_rollback
        if args.action == "show":
            text = ss_load(args.session_id)
            if args.json:
                print(json.dumps({"session_id": args.session_id, "chars": len(text),
                                  "text": text}, ensure_ascii=False, indent=2))
            else:
                print(text or "（还没有摘要：先 session-summary build --input 对话.jsonl）")
            return 0
        if args.action == "rollback":
            res = ss_rollback(args.session_id, steps=args.steps)
            print(json.dumps(res, ensure_ascii=False, indent=2) if args.json
                  else ("已回滚：" + res.get("path", "") if res.get("ok")
                        else "[失败] " + str(res.get("reason"))))
            return 0 if res.get("ok") else 1
        if not args.input:
            print("[错误] build 需要 --input 对话文件", file=sys.stderr)
            return 2
        from summarizer import load_turns
        try:
            turns = load_turns(args.input)
        except Exception as exc:  # noqa: BLE001
            print(f"[错误] 读不了对话文件：{exc}", file=sys.stderr)
            return 2
        res = maybe_summarize(turns, session_id=args.session_id,
                              turns_since_last=args.turns_since_last,
                              used_pct=args.pct, force=args.force,
                              cfg=load_config(), max_chars=args.max_chars)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0 if res.get("ok") else 1
        if res.get("skipped"):
            print(f"未触发：{res.get('reason')}（要强制就加 --force）")
        else:
            print(f"已生成并落盘（来源 {res.get('source')}，{res.get('chars')} 字）：{res.get('path')}")
            for w in res.get("warnings") or []:
                print(f"  ⚠ {w}", file=sys.stderr)
        return 0 if res.get("ok") else 1

    if args.cmd == "retrieve":
        from retriever import search, select, build_snippet
        rag = dict(load_config().get("session_rag") or {})
        res = search(args.query, args.k)
        picked = select(res["results"], args.query, budget_tokens=args.budget)
        out = {"query": args.query, "source": res["source"], "candidates": len(res["results"]),
               "kept": picked["kept"], "select": picked["source"],
               "tokens": picked.get("tokens", 0),
               "warnings": (res.get("warnings") or []) + (picked.get("warnings") or [])}
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0
        print(f"检索「{args.query}」：来源 {res['source']}，候选 {out['candidates']} 条，"
              f"选中 {len(picked['kept'])} 条（{out['tokens']} tokens，{picked['source']}）")
        for it in picked["kept"]:
            print(f"- [{it['source'] or 'mem'}:{it['id']}] {it['text'][:120]}")
        for w in out["warnings"]:
            print(f"  ⚠ {w}", file=sys.stderr)
        return 0

    if args.cmd == "summarize":
        from summarizer import load_turns, summarize
        try:
            turns = load_turns(args.input)
        except Exception as exc:  # noqa: BLE001
            print(f"[错误] 读不了对话文件：{exc}", file=sys.stderr)
            return 2
        prev = ""
        if args.prev:
            try:
                prev = Path(args.prev).read_text(encoding="utf-8-sig")
            except OSError as exc:
                print(f"[警告] 读不了上一版摘要（忽略）：{exc}", file=sys.stderr)
        res = summarize(turns, prev_summary=prev, max_chars=args.max_chars)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        print(res["text"])
        if res["source"] == "fallback":
            print(f"\n（来源：离线抽取式；{ '；'.join(res['warnings']) or '未配置模型或未启用' }）",
                  file=sys.stderr)
        return 0

    if args.cmd == "rss":
        if getattr(args, "rss_cmd", None) != "ingest":
            print("用法：brain.py rss ingest --file <feed.xml> [--url-list urls.txt] "
                  "[--limit 20] [--dry-run]", file=sys.stderr)
            return 1
        import rss_ingest
        urls = []
        if getattr(args, "url_list", None):
            try:
                for ln in Path(args.url_list).read_text(encoding="utf-8").splitlines():
                    ln = ln.strip()
                    if ln and not ln.startswith("#"):
                        urls.append(ln)
            except OSError as e:
                print(f"[错误] 读不了 URL 列表：{e}", file=sys.stderr)
                return 1
        st = rss_ingest.ingest(args.file or [], urls,
                               limit=int(getattr(args, "limit", 20) or 20),
                               dry_run=bool(getattr(args, "dry_run", False)))
        if getattr(args, "json", False):
            print(json.dumps(st, ensure_ascii=False, indent=2))
        else:
            for line in rss_ingest.render(st):
                print(line)
        return 0

    if args.cmd == "occ":
        import occ
        return occ.run(args)

    if args.cmd == "bigfive":
        import bigfive
        return bigfive.run(args)

    if args.cmd == "hsum":
        import hsum
        return hsum.run(args)

    if args.cmd == "abstract":
        import memory_extras
        return memory_extras.run_abstract(args)

    if args.cmd == "seed":
        import memory_extras
        return memory_extras.run_seed(args)

    if args.cmd == "loops":
        import memory_extras
        return memory_extras.run_loops(args)

    if args.cmd == "shadow":
        import shadow_memory
        return shadow_memory.run(args)

    if args.cmd == "timeline":
        import timeline
        return timeline.run(args)

    if args.cmd == "web":
        import web_research
        return web_research.run(args)

    if args.cmd == "gap":
        import gap_memory
        return gap_memory.run(args)

    if args.cmd == "retention":
        import anchor_retention
        d = anchor_retention.compare(args.src, args.dst)
        if getattr(args, "json", False):
            print(json.dumps(d, ensure_ascii=False, indent=2))
        else:
            for line in anchor_retention.render(d):
                print(line)
        return 0

    if args.cmd == "watchdog":
        import watchdog
        return watchdog.run(args)

    if args.cmd == "style":
        # B3：回复风格体检。只读会话 + 读/写 config 里的基线。
        import style_check
        d = style_check.check(getattr(args, "limit", 200))
        if getattr(args, "save", False):
            try:
                style_check.save_baseline(d.get("metrics") or {})
                d["saved"] = True
                # 保存后按"已有基线"重新呈现，避免刚存完还说"还没有基线"
                d["baseline"] = d.get("metrics") or {}
                d["state"] = "ok"
                d["deviations"] = {}
                d["note"] = ""
            except Exception as e:  # noqa: BLE001
                d["saved"] = False
                d["save_error"] = str(e)
        if getattr(args, "json", False):
            print(json.dumps(d, ensure_ascii=False, indent=2))
        else:
            for line in style_check.render(d):
                print(line)
            if d.get("saved"):
                print("已保存为基线。")
            elif d.get("save_error"):
                print(f"[错误] 基线未保存：{d['save_error']}", file=sys.stderr)
        return 0

    if args.cmd == "context":
        # v5.34：APP 上下文视图（只读）。逻辑在 app_context.py，这里只做分发。
        import app_context
        return app_context.run(args)

    if args.cmd == "context-plan":
        # 五段式装配器：把注入包映射成 stable/summary/retrieved/recent/current，
        # 按预算试排一遍，看会裁掉什么（纯计划，不改变实际注入）。
        from assembler import plan_from_report
        rep: dict = {}
        budget = args.budget or int(load_config().get("budget_tokens") or 2400)
        build_injection(args.query or "", budget, rep)
        res = plan_from_report(rep, budget=budget)
        if args.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
            return 0
        print(f"五段装配计划（预算 {res['budget']} tokens，输出预留 {res['reserve_tokens']}，"
              f"可用 {res['usable_tokens']}）")
        print(f"{'段':<11}{'字符':>8}{'估算token':>10}{'上限token':>10}{'裁掉字符':>9}")
        print("-" * 50)
        for b in res["blocks"]:
            cap = "-" if b["cap_tokens"] is None else b["cap_tokens"]
            print(f"{b['name']:<12}{b['chars']:>9}{b['tokens']:>12}{str(cap):>11}"
                  f"{b['trimmed_chars']:>10}")
        print("-" * 50)
        print(f"总计 {res['total_tokens']} tokens（可用 {res['usable_tokens']}）")
        for a in res["actions"]:
            print(f"  · {a}")
        for w in res["warnings"]:
            print(f"  ⚠ {w}")
        if not res["actions"] and not res["warnings"]:
            print("  无需裁剪：当前注入在预算内")
        return 0

    if args.cmd == "session-state":
        # 五-D/候选1：查看/清理注入包快照缓存
        if args.action == "clear":
            rep = inject_cache_clear()
            if args.json:
                print(json.dumps(rep, ensure_ascii=False, indent=2))
            else:
                print("已清理注入包快照缓存" if rep.get("removed")
                      else "没有缓存文件（本来就没生成过）")
            return 0
        info = inject_cache_info(load_config())
        if args.json:
            print(json.dumps(info, ensure_ascii=False, indent=2))
            return 0
        print(f"会话快照缓存：{'已启用' if info['enabled'] else '未启用'}"
              "（config session_state_cache）")
        print(f"  TTL：{info['ttl']} 秒")
        print(f"  文件：{info['path']}")
        if info.get("ts"):
            age = info.get("age_sec") or 0
            state = "有效" if (info["enabled"] and age <= info["ttl"]) else "已过期/未启用"
            print(f"  最近生成：{age} 秒前（{state}），{info.get('chars', 0)} 字符")
        else:
            print("  还没生成过缓存")
        return 0

    if args.cmd == "saturation":
        rep = saturation_report(args.threshold)
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0
        print(f"临界饱和余量（阈值 {rep['threshold']:.2f}；1=已顶到 0/100 边界）")
        if not rep["traits"]:
            print("  还没有 traits 数据（先在初识里养出人格，或 `persona set`）")
            return 0
        for t in rep["traits"][:10]:
            mark = " ⚠ 贴近临界" if t["saturation"] >= rep["threshold"] else ""
            print(f"  - {t['key']}: {t['value']}（距{t['edge']} {t['distance']}，"
                  f"饱和度 {t['saturation']:.2f}）{mark}")
        if rep["alerts"]:
            print(f"告警：{rep['alert_count']} 项已贴近临界，再往同方向调很容易被夹在边界上。")
        else:
            print("无告警：所有 trait 离边界都还有余量。")
        return 0


    if args.cmd == "replay":
        rep = persona_replay(args.days, args.limit)
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0
        print(f"只读回放（近 {rep['days']} 天拐点 / 最早快照对比）")
        if rep.get("error"):
            print(f"  ⚠ 部分数据读失败：{rep['error']}")
        if rep["baseline"]:
            b = rep["baseline"]
            print(f"  基线快照：{b.get('label') or b['name']}（{fmt_time(int(b.get('ts') or 0))}）")
        else:
            print("  还没有人格快照，偏移量无从对比（先跑 `persona snapshot`）")
        print(f"  偏移 {rep['offset_count']} 处" + (
            "：" if rep["offsets"] else ""))
        for o in rep["offsets"][:10]:
            if o.get("delta") is not None:
                print(f"    - {o['section']}.{o['key']}: {o['from']} → {o['to']}"
                      f"（{'+' if o['delta'] > 0 else ''}{o['delta']}）")
            else:
                print(f"    - {o['section']}.{o['key']}: {o['from']!r} → {o['to']!r}")
        print(f"  拐点 {rep['inflection_count']} 个：")
        for e in rep["inflections"][:10]:
            print(f"    - [{fmt_date(int(e['ts']))}] {e['title']}｜{e['detail']}")
        print("  只读自证：" + ("全库未变 ✅" if rep["unchanged"] else "⚠ 指纹变了（回放不该写库）"))
        return 0

    if args.cmd == "ingest-dialogues":
        rep = ingest_dialogues(args.path, args.limit, dry_run=args.dry_run)
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0 if rep.get("ok") else 1
        if not rep.get("enabled"):
            print("未开启跨对话摄取：" + (rep.get("reason") or ""))
            print("开启方式：`python scripts/brain.py config set dialogue_ingest true`，"
                  "并把对话导出目录写进 dialogue_sources（config set 支持 JSON 数组）。")
            return 0
        print(f"跨对话摄取（{'试运行' if rep['dry_run'] else '已写入'}）："
              f"扫描 {rep['scanned']} 个文件，新增 {rep['imported']} 条，"
              f"跳过重复 {rep['skipped']} 条，共 {rep['chars']} 字符")
        if rep.get("reason"):
            print("  提示：" + rep["reason"])
        return 0

    if args.cmd == "dream":
        if getattr(args, "verify", False):
            sample = load_verify_sample()
            if not sample:
                print("还没有抽检样本：等下一次 dream --apply 合并过记忆后再看。")
                return 0
            if getattr(args, "done", False):
                mark_verify_reviewed()
                print("已标记本次抽检为已复核。")
                return 0
            print(f"梦抽检（任务 {sample.get('task_id') or '—'}）：本次共合并 {sample.get('total_merges', 0)} 组，"
                  f"抽 {len(sample.get('items') or [])} 组对照"
                  + ("（已复核）" if sample.get("reviewed") else "") + "\n")
            for i, it in enumerate(sample.get("items") or [], 1):
                print(f"--- 第 {i} 组 ---")
                for b in it.get("before") or []:
                    print(f"合并前 [{b.get('id')}]：{b.get('text')}")
                print(f"合并后 [{it.get('new_id')}]：{it.get('after')}\n")
            print("看完用 `brain.py dream --verify --done` 标记已复核。")
            return 0
        if args.auto:
            try:
                res = auto_dream(args.trigger, args.dry_run)
            except RuntimeError as exc:
                print(f"[中止] {exc}", file=sys.stderr)
                return 1
            if res.get("applied"):
                print(f"自动做梦完成：新增长期记忆 {res['memories']} 条，遗忘 {res['forgotten']} 条，"
                      f"{res.get('clusters', 0)} 组碎片已合并。")
                print("（启发式合并，未动人格；需要更抽象时可人工复核梦报告并 dream --apply）")
            elif res.get("preview"):
                print(json.dumps(res["preview"], ensure_ascii=False, indent=2))
                print("\n（--dry-run 预览：将这样合并并沉淀）")
            else:
                print("做梦完成，但没有需要压缩的碎片（梦很安静）。")
            # 做梦顺带清一次淡忘区（用户要求：做梦时自动归档超量淡忘记忆）。
            # 只挪"超出 keep 的最旧部分"，封存原文不动；失败绝不影响做梦本身。
            if not args.dry_run:
                try:
                    _d = dust_archive()
                    if _d.get("count"):
                        print(f"（顺带）淡忘区超量归档 {_d['count']} 条 → 归档层，"
                              f"保留 {_d['kept']}/{_d['keep']} 条；原文保真，可 archive restore。")
                except Exception as _e:  # noqa: BLE001
                    try:
                        log_event("dream", f"淡忘区自动归档跳过：{_e}", level="warn")
                    except Exception as _e:
                        log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
                        pass
            return 0
        if args.apply:
            if READONLY:
                print("[只读] 记忆库当前只读，无法沉淀梦境结果。", file=sys.stderr)
                return 1
            path = Path(args.apply)
            if not path.exists():
                print(f"找不到整理结果文件：{path}", file=sys.stderr)
                return 1
            try:
                result = load_loose_json(path, "dream --apply 的结果")
            except ValueError as e:
                print(str(e), file=sys.stderr)
                return 1
            if args.dry_run:
                print(json.dumps(result, ensure_ascii=False, indent=2)[:4000])
                print("\n（--dry-run：只预览将沉淀的内容，未落盘）")
                return 0
            applied = apply_dream(result)
            print(f"梦已沉淀：新增长期记忆 {applied['memories']} 条，遗忘 {applied['forgotten']} 条")
            if applied["rejected"]:
                print(f"被拒绝的人格修改：{'、'.join(applied['rejected'])}")
            return 0
        try:
            report = dream(args.trigger, args.dry_run)
        except RuntimeError as exc:
            print(f"[中止] {exc}", file=sys.stderr)
            return 1
        print(f"做梦完成（{args.trigger}）")
        print(f"  重放 {sum(len(c['texts']) for c in report['clusters'])} 条 / {len(report['clusters'])} 组")
        print(f"  巩固 {len(report['promoted'])} 条，遗忘 {len(report['forgotten'])} 条，模糊化 {report['faded']} 条")
        if not args.dry_run:
            print(f"\n待整理任务：{HOME / 'dreams' / 'pending.json'}")
            print("把下面的碎片压缩成抽象长期记忆，写成 apply.json 后执行：")
            print("  python scripts/brain.py dream --apply apply.json\n")
            for i, c in enumerate(report["clusters"], 1):
                tags = "、".join(c["tags"][:4]) or "无标签"
                print(f"[{i}] {tags}")
                for t in c["texts"][:6]:
                    print(f"    - ({t['kind']}) {t['text'][:80]}")
            if not report["clusters"]:
                print("（没有需要压缩的碎片，梦很安静）")
        return 0

    if args.cmd == "persona":
        return _cmd_persona(args)
    if args.cmd == "mind":
        return _cmd_mind(args)
    if args.cmd == "emotion":
        return _cmd_emotion(args)
    if args.cmd == "assoc":
        if args.action == "link":
            if len(args.ids) != 2:
                print("用法：assoc link <记忆A的id> <记忆B的id> --relation 因果 --why \"...\"", file=sys.stderr)
                return 1
            r = link_memory(args.ids[0], args.ids[1], args.relation, args.weight, args.why)
            print(f"已关联 {r['src']} ↔ {r['dst']}（{r['relation']}，权重 {r['weight']}）"
                  + ("，反复连，权重加强了" if not r["created"] else ""))
            return 0
        if args.action == "unlink":
            if len(args.ids) != 2:
                print("用法：assoc unlink <idA> <idB>", file=sys.stderr)
                return 1
            ok = unlink_memory(args.ids[0], args.ids[1])
            print("已断开。" if ok else "本来就没有这条关联。")
            return 0 if ok else 1
        if args.action == "auto":
            r = assoc_auto(dry_run=args.dry_run)
            print(f"自动联想：{('计划建立' if args.dry_run else '建立')} {r['added']} 条边"
                  f"（共 {r['planned']} 对候选）")
            for a, b in r["pairs"][:10]:
                print(f"  {a} ↔ {b}")
            if not args.dry_run and r["added"]:
                print("关联多了，面板「联想」页能看出网络长什么样。")
            return 0
        if args.action == "of":
            if not args.ids:
                print("用法：assoc of <记忆id>", file=sys.stderr)
                return 1
            mid = args.ids[0]
            nb = assoc_of(mid)
            if not nb:
                print("这条记忆还没有显式关联。")
                return 0
            print(f"「{mid}」的邻居：")
            for n in nb[:15]:
                print(f"  · [{n['relation']} x{n['weight']}] {n['id']}  {n['gist'][:50]}")
            return 0
        g = assoc_graph(args.limit)
        print(f"联想图谱：{len(g['nodes'])} 个节点 · {len(g['edges'])} 条关联边 · "
              f"{g['connected']} 个节点被连成网")
        if not g["edges"]:
            print("还没有显式关联。先手动 link，或跑 assoc auto 让共享实体/标签自动成边。")
        else:
            print("在面板的「联想」页里，这就是一个可旋转的 3D 空间。")
            print("  手动关联：assoc link <idA> <idB> --relation 因果 --why \"...\"")
            print("  自动补网：assoc auto")
            print("  看邻居：assoc of <记忆id>")
        return 0

    if args.cmd == "daily":
        r = daily(args.dry_run, args.force, args.feel)
        if r.get("skipped"):
            print(r["reason"])
            if r.get("feelings_added"):
                print(f"（顺手记下了 {r['feelings_added']} 条情绪事件；日记今天已写过，明天一起计入）")
            if r.get("feelings_bad"):
                print("  没记的情绪：" + "；".join(r["feelings_bad"]), file=sys.stderr)
            return 0
        if args.dry_run:
            print(f"[预览] {r['date']} 的每日例行：")
            print(r["note_body"])
            if r.get("feelings_added") is not None:
                print(f"\n将顺手记下 {len(args.feel)} 条情绪事件"
                      + (f"；无法识别：{'；'.join(r['feelings_bad'])}" if r.get("feelings_bad") else ""))
            print(f"\n将写入知识库 {r['knowledge_added']} 条新增 / {r['knowledge_merged']} 条合并"
                  + (f"；距上次做梦超时，将自动做梦" if r["dreamed"] == "would_run" else ""))
            return 0
        print(f"每日例行完成（{r['date']}）")
        print(f"  今日记忆 {r['memories_today']} 条，日记已写（含今日情绪与理智状态）")
        if r.get("feelings_added"):
            print(f"  顺手记下 {r['feelings_added']} 条情绪事件")
        if r.get("feelings_bad"):
            print("  没记的情绪：" + "；".join(r["feelings_bad"]), file=sys.stderr)
        print(f"  知识库：新增 {r['knowledge_added']} 条，合并 {r['knowledge_merged']} 条")
        tr = r.get("trends") or {}
        if tr.get("rising"):
            print("  在变强的倾向：" + "、".join(x["label"] for x in tr["rising"]))
        if tr.get("fading"):
            print("  在淡化的倾向：" + "、".join(x["label"] for x in tr["fading"]))
        print(f"  做梦：{'已自动做掉' if r['dreamed'] else '还没到 24 小时，不急'}。")
        print(f"  今日心情：{r['mood']}")
        print("（每天只跑一次；要重跑加 --force）")
        return 0

    if args.cmd == "retro":
        import retro as _rt
        act = args.action or "list"

        if act == "list":
            rows = _rt.load_all()
            if not rows:
                print("还没有项目复盘。用法：")
                print("  brain.py retro new --title \"做了什么\" --want \"用户要什么\" "
                      "--did \"过程\" --result \"结果\"")
                return 0
            st = _rt.stats()
            print("项目复盘 %d 条" % st["total"])
            if st["projects"]:
                print("项目分布：" + "、".join("%s=%d" % (k, v) for k, v in st["projects"].items()))
            print()
            for r in rows[:20]:
                print("  %-12s %s" % (str(r.get("id") or "")[:12], _rt.render_brief(r)))
            return 0

        if act == "new":
            def _split(v):
                return [x.strip() for x in str(v or "").replace("，", ",").split("|") if x.strip()]

            title = str(getattr(args, "title", "") or "").strip()
            if not title:
                print("用法：brain.py retro new --title \"标题\" --want \"用户要什么\" "
                      "--did \"做了什么\" --result \"结果\"", file=sys.stderr)
                return 1
            rec = _rt.record(
                title,
                want=getattr(args, "want", "") or "",
                did=getattr(args, "did", "") or "",
                result=getattr(args, "result", "") or "",
                decisions=_split(getattr(args, "decisions", "")),
                lessons=_split(getattr(args, "lessons", "")),
                artifacts=_split(getattr(args, "artifacts", "")),
                project=(getattr(args, "project", "") or "").strip(),
                tags=[x.strip() for x in (getattr(args, "tags", "") or "").replace("，", ",").split(",") if x.strip()],
            )
            print("已记复盘：%s" % rec["id"])
            if rec.get("memory_id"):
                print("  已沉淀为记忆：%s（日后 recall 能召回）" % rec["memory_id"])
            if rec.get("memory_error"):
                print("  [警告] 记忆写入失败：%s" % rec["memory_error"], file=sys.stderr)
            print()
            print(_rt.render_detail(rec))
            return 0

        if act == "show":
            rid = str(args.id or "").strip()
            if not rid:
                print("用法：brain.py retro show <复盘id>", file=sys.stderr)
                return 1
            rec = next((x for x in _rt.load_all() if str(x.get("id")) == rid), None)
            if rec is None:
                # 退一步：允许用非完整 id 前缀匹配
                rec = next((x for x in _rt.load_all()
                            if str(x.get("id") or "").startswith(rid)), None)
            if rec is None:
                print("[错误] 找不到复盘：%s" % rid, file=sys.stderr)
                return 1
            print(_rt.render_detail(rec))
            return 0

        if act == "search":
            q = str(args.id or "").strip()
            if not q:
                print("用法：brain.py retro search <关键词>", file=sys.stderr)
                return 1
            hits = _rt.search(q)
            print("搜「%s」→ %d 条" % (q, len(hits)))
            for r in hits:
                print("  %-12s %s" % (str(r.get("id") or "")[:12], _rt.render_brief(r)))
            return 0

        if act == "stats":
            st = _rt.stats()
            print("项目复盘：共 %d 条" % st["total"])
            for k, v in (st.get("projects") or {}).items():
                print("  %-16s %d" % (k, v))
            if st.get("latest"):
                print()
                print("最近一条：" + st["latest"])
            return 0

        if act == "from-task":
            tid = str(args.id or "").strip()
            if not tid:
                print("用法：brain.py retro from-task <任务id> [--want \"用户要什么\"]", file=sys.stderr)
                return 1
            rec = _rt.from_task(tid, want=getattr(args, "want", "") or "")
            if rec is None:
                print("[错误] 找不到任务或任务未完成：%s" % tid, file=sys.stderr)
                return 1
            print("已从任务生成复盘：%s" % rec["id"])
            if rec.get("memory_id"):
                print("  已沉淀为记忆：%s" % rec["memory_id"])
            print()
            print(_rt.render_detail(rec))
            return 0

        print("未知操作：%s" % act, file=sys.stderr)
        return 1

    if args.cmd == "task":
        import task as _tk
        act = args.action or "list"

        def _show_one(tk):
            print(_tk.render_detail(tk))
            pr = _tk.progress(tk)
            print()
            print("当前进度 %d/%d（%d%%）｜下一步：%s"
                  % (pr["done"], pr["total"], pr["pct"], pr["next"] or "无"))
            return 0

        if act == "list":
            allt = _tk.load_all()
            if not allt:
                print("还没有持续任务。用法：brain.py task new \"任务标题\" --steps \"步骤1|步骤2\"")
                return 0
            st = _tk.stats()
            print("持续任务 %d 个（进行中 %d / 已完成 %d / 暂停 %d）"
                  % (st["total"], st["open"], st["done"], st["paused"]))
            print()
            for tk in allt[:20]:
                pr = _tk.progress(tk)
                badge = {"open": "▶", "done": "✔", "paused": "⏸"}.get(tk.get("state"), "?")
                print("  %s %-10s %s" % (badge, tk["id"], _tk.render_brief(tk)))
            return 0

        if act == "new":
            # 参数顺序是 action -> id -> text，所以 task new "标题" 的标题落在 args.id 上
            title = " ".join([str(args.id or "")] + list(args.text or [])).strip()
            if not title:
                print("用法：brain.py task new \"任务标题\" --steps \"步骤1|步骤2|步骤3\"",
                      file=sys.stderr)
                return 1
            steps = [x.strip() for x in (args.steps or "").split("|") if x.strip()]
            tags = [x.strip() for x in (args.tags or "").split(",") if x.strip()]
            tk = _tk.create(title, steps, note=args.note, tags=tags)
            print("已建持续任务：%s（%d 步）" % (tk["id"], len(tk["steps"])))
            print(_tk.render_brief(tk))
            print()
            print("下一步：brain.py task done %s --step s1 \"结果\"" % tk["id"])
            return 0

        if act == "show":
            if not args.id:
                print("用法：brain.py task show <任务id>", file=sys.stderr)
                return 1
            tk = _tk.load(args.id)
            if tk is None:
                print("[错误] 找不到任务：%s" % args.id, file=sys.stderr)
                return 1
            return _show_one(tk)

        if act in ("done", "skip", "doing"):
            if not args.id:
                print("用法：brain.py task %s <任务id> --step s1 [结果]" % act, file=sys.stderr)
                return 1
            sid = (args.step or "").strip()
            if not sid:
                tk0 = _tk.load(args.id)
                if tk0 is None:
                    print("[错误] 找不到任务：%s" % args.id, file=sys.stderr)
                    return 1
                nx = _tk.next_step(tk0)
                if not nx:
                    print("没有待做步骤了。用 task finish 收尾。")
                    return 0
                sid = nx["id"]
                print("（未指定 --step，默认作用于下一步 %s）" % sid)
            state = {"done": "done", "skip": "skip", "doing": "doing"}[act]
            res = " ".join(args.text).strip()
            tk = _tk.mark(args.id, sid, state, res)
            if tk is None:
                print("[错误] 标记失败：任务或步骤不存在", file=sys.stderr)
                return 1
            pr = _tk.progress(tk)
            print("已标记 %s -> %s。进度 %d/%d（%d%%）"
                  % (sid, state, pr["done"], pr["total"], pr["pct"]))
            if pr["next"]:
                print("下一步：%s（%s）" % (pr["next"], pr["next_id"]))
            else:
                print("所有步骤做完，可用 task finish %s 收尾。" % args.id)
            return 0

        if act == "add":
            if not args.id:
                print("用法：brain.py task add <任务id> \"新步骤标题\"", file=sys.stderr)
                return 1
            title = " ".join(args.text).strip()
            if not title:
                print("用法：brain.py task add <任务id> \"新步骤标题\"", file=sys.stderr)
                return 1
            tk = _tk.add_step(args.id, title)
            if tk is None:
                print("[错误] 找不到任务：%s" % args.id, file=sys.stderr)
                return 1
            print("已加一步，现共 %d 步" % len(tk["steps"]))
            return 0

        if act == "context":
            if not args.id or not args.key:
                print("用法：brain.py task context <任务id> --key K --value V", file=sys.stderr)
                return 1
            tk = _tk.set_context(args.id, args.key, args.value)
            if tk is None:
                print("[错误] 找不到任务：%s" % args.id, file=sys.stderr)
                return 1
            print("已记录中间产物：%s" % args.key)
            return 0

        if act == "finish":
            if not args.id:
                print("用法：brain.py task finish <任务id> [总结]", file=sys.stderr)
                return 1
            summary = " ".join(args.text).strip()
            tk = _tk.finish(args.id, summary)
            if tk is None:
                print("[错误] 找不到任务：%s" % args.id, file=sys.stderr)
                return 1
            print("任务已完成：%s" % tk["title"])
            return 0

        if act in ("pause", "resume"):
            if not args.id:
                print("用法：brain.py task %s <任务id>" % act, file=sys.stderr)
                return 1
            tk = (_tk.pause(args.id, " ".join(args.text).strip()) if act == "pause"
                  else _tk.resume(args.id))
            if tk is None:
                print("[错误] 找不到任务：%s" % args.id, file=sys.stderr)
                return 1
            print("任务已%s：%s" % ("暂停" if act == "pause" else "恢复", tk["title"]))
            return 0

        if act == "stats":
            st = _tk.stats()
            print("持续任务统计：共 %d（进行中 %d / 已完成 %d / 暂停 %d）"
                  % (st["total"], st["open"], st["done"], st["paused"]))
            return 0

        if act == "brief":
            allt = [t2 for t2 in _tk.load_all() if t2.get("state") == "open"]
            if not allt:
                print("（没有进行中的持续任务）")
                return 0
            for tk in allt[:8]:
                print("  " + _tk.render_brief(tk))
            return 0

        print("未知操作：%s" % act, file=sys.stderr)
        return 1

    if args.cmd == "work":
        # 五-E：顺手把做完超过一天的条目物理归档（幂等，失败不挡主流程）
        try:
            work_sweep()
        except Exception as _e:
            log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        if args.action == "add":
            text = " ".join(args.text).strip()
            # LS3-153（v6.21.1）：--refs 引用已有记忆 id，可以纯引用不带正文
            _raw_refs = str(getattr(args, "refs", "") or "").strip()
            _refs = [x.strip() for x in _raw_refs.replace("，", ",").split(",") if x.strip()]
            if not text and not _refs:
                print("用法：work add 要记的内容 [--tag x] [--why y] [--refs id1,id2]",
                      file=sys.stderr)
                return 1
            try:
                rows = work_add(text, args.tag, args.why, refs=_refs)
            except LookupError as _e:
                print("[错误] %s" % _e, file=sys.stderr)
                return 1
            print(f"已写入会话暂存（{len(rows)}/{WORKING_CAPACITY}）。它不是长期记忆，{int(WORKING_TTL / HOUR)} 小时后自动丢。")
            return 0
        if args.action == "done":
            text = " ".join(args.text).strip()
            if not text:
                print("用法：work done 2  （暂存里的第 2 条已完成）", file=sys.stderr)
                return 1
            try:
                idx = int(text.split()[0])
            except ValueError:
                print("序号得是数字：work done <第几条>", file=sys.stderr)
                return 1
            # 先校验序号、后执行：越界时不能先标记完成再报错（先执行后校验会有副作用）
            cur = work_status()
            if idx < 1 or idx > cur["count"]:
                print(f"序号越界：当前暂存只有 {cur['count']} 条。", file=sys.stderr)
                return 1
            # 文本先取：work_done 内部会顺带归档过期条目，返回的 rows 位置可能已变
            done_text = cur["items"][idx - 1].get("text", "")
            work_done(idx)
            print(f"第 {idx} 条已标记完成：{done_text}——做完的事不再占心思。")
            return 0
        if args.action == "flush":
            res = work_flush(args.why or "会话结束前决定留下", skip_done=args.skip_done)
            saved, dropped = res["saved"], res["dropped"]
            if not saved and not dropped:
                print("暂存是空的，没有要转的。")
                return 0
            if saved:
                print(f"已转成 {len(saved)} 条记忆：")
                for s in saved:
                    print(f"  {s['id']}  {s['text']}")
            if dropped:
                print(f"另有 {dropped} 条已完成，直接丢弃、没再落盘（做完的事就该放下）。")
            return 0
        if args.action == "clear":
            work_clear()
            print("已清空会话暂存。上下文里的东西本来就不在磁盘上。")
            return 0
        st = work_status()
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return 0
        print("工作记忆 = 你当前能看见的上下文。它不落盘、不参与回忆、不做梦。")
        print(f"暂存：{st['count']}/{st['capacity']} 条"
              f"（其中未完成 {st.get('open_count', 0)} 条），{st['ttl_hours']} 小时后过期。")
        for i, w in enumerate(st["items"], 1):
            tag = f"[{w['tag']}] " if w.get("tag") else ""
            mark = "✓" if not w.get("open", True) else " "
            print(f"  {i}. {mark} {tag}{w['text']}")
        print("  work add \"...\"   显式留一手（会话级）")
        print("  work done <序号>  这件做完了（放下它）")
        print("  work flush       转成真正的记忆（--skip-done 只转没完成的，已做完的直接丢）")
        print("  work clear       丢掉")
        return 0

    if args.cmd == "intent":
        from memory import active_intents, set_intent_state
        act = args.action
        if act == "add":
            text = " ".join(args.text).strip()
            if not text:
                print("用法：intent add \"准备下个月跑马拉松\" [--ttl-days 60]", file=sys.stderr)
                return 1
            rec, how = remember(text, kind="intent", source="user")
            # 意图是用户亲口说的目标——make_record 已按 source=user 标 confirmed；
            # intent_status 缺省视为 active（active_intents 里兼容无字段的老记录）。
            rec["intent_status"] = "active"
            if args.ttl_days and args.ttl_days > 0:
                rec["expires_at"] = int(__import__("time").time() + args.ttl_days * 86400)
            # 补写这两个字段到已落盘的那条记录
            with _locked(HOME / "hippocampus.jsonl"):
                rows = load_all()
                for r in rows:
                    if r.get("id") == rec["id"]:
                        r["intent_status"] = "active"
                        if "expires_at" in rec:
                            r["expires_at"] = rec["expires_at"]
                save_all(rows)
            print(f"已记下目标（跨会话保留）：{rec['id']}  {text}")
            return 0
        if act in ("done", "cancel", "reopen"):
            mid = " ".join(args.text).strip()
            if not mid:
                print(f"用法：intent {act} <记忆id>", file=sys.stderr)
                return 1
            state = {"done": "done", "cancel": "cancelled", "reopen": "active"}[act]
            try:
                r = set_intent_state(mid, state)
            except (ValueError, PermissionError) as e:
                print(f"[错误] {e}", file=sys.stderr)
                return 1
            print(f"已标记 {r['id']} → {state}：{r.get('text', '')[:60]}")
            return 0
        rows = active_intents(20)
        if args.json:
            print(json.dumps([{"id": m["id"], "text": m.get("text", ""),
                               "created": m.get("created"), "expires_at": m.get("expires_at")}
                              for m in rows], ensure_ascii=False, indent=2))
            return 0
        if not rows:
            print("没有正在进行的目标。用 `intent add \"...\"` 记一个（跨会话保留，work 是会话暂存）。")
            return 0
        print(f"正在进行的目标（{len(rows)} 条）：")
        for m in rows:
            exp = f" · 到期 {fmt_time(m['expires_at'])}" if m.get("expires_at") else ""
            print(f"  {m['id']}  {m.get('text', '')[:70]}{exp}")
        print("  intent done <id> / cancel <id> / reopen <id>  改状态（不删记忆）")
        return 0

    if args.cmd == "topic":
        name = (args.name or "").strip()
        if args.action in ("touch", "feedback", "drop") and not name:
            print(f"用法：topic {args.action} \"话题名\" [--why \"...\"]"
                  + (" --good/--bad" if args.action == "feedback" else ""), file=sys.stderr)
            return 1
        if args.action == "touch":
            kw = {"why": args.why}
            if args.type:
                kw["type_"] = args.type
            if args.weight is not None:
                kw["weight"] = args.weight
            if args.delta is not None:
                kw["delta"] = args.delta
            rows = topic_touch(name, **kw)
            cur = next((r for r in rows if r["name"] == name), rows[0] if rows else None)
            if getattr(args, "compact", False):
                print(json.dumps({"name": name, "weight": cur["weight"] if cur else None,
                                  "count": len(rows)}, ensure_ascii=False))
            else:
                print(f"话题「{name}」权重 {cur['weight'] if cur else '?'}"
                      f"（共 {len(rows)} 个在栈）。用户重提=拉高，AI 自发话题用 --weight 0.4 起步。")
            return 0
        if args.action == "feedback":
            pos = args.good and not args.bad
            if not (args.good or args.bad):
                print("feedback 需要 --good（用户展开多说）或 --bad（敷衍/转移话题）二选一。", file=sys.stderr)
                return 1
            rows = topic_feedback(name, positive=pos, why=args.why)
            cur = next((r for r in rows if r["name"] == name), None)
            if cur is None:
                if getattr(args, "compact", False):
                    print(json.dumps({"name": name, "weight": None, "in_stack": False},
                                     ensure_ascii=False))
                else:
                    print(f"话题「{name}」不在栈里（可能已过期），没有可反馈的。")
                return 0
            if getattr(args, "compact", False):
                print(json.dumps({"name": name, "weight": cur["weight"], "positive": pos},
                                 ensure_ascii=False))
            else:
                print(f"话题「{name}」权重 → {cur['weight']}"
                      f"（{'正' if pos else '负'}反馈已写回，后续{'多聊' if pos else '少碰'}这类话题）。")
            return 0
        if args.action == "drop":
            topic_drop(name)
            if getattr(args, "compact", False):
                print(json.dumps({"name": name, "dropped": True}, ensure_ascii=False))
            else:
                print(f"话题「{name}」已移出栈（用户明确说不想聊了）。")
            return 0
        st = topic_status()
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return 0
        print(f"话题栈：{st['count']}/{st['capacity']} 个；"
              f"自发话题阈值 {st['spawn_threshold']}（权重低于它的话题快聊死了）。")
        if not st["items"]:
            print("  （空。用户抛出新话题时：topic touch \"话题名\"）")
        for r in st["items"]:
            flag = " ↓" if r["weight"] < st["spawn_threshold"] else ""
            print(f"  {r['weight']:.2f}{flag} {r['name']}"
                  + (f" [{r.get('type')}]" if r.get("type") else "")
                  + f" · {r.get('turns', 1)} 轮")
        if st["weak"]:
            print(f"  快聊死的：{'、'.join(st['weak'])}——用户也敷衍的话，可以顺势自然开个新话题。")
        print("  topic touch \"话题名\" [--weight 0.8|--delta +0.2]   重提/接住某话题")
        print("  topic feedback \"话题名\" --good|--bad              用户兴趣反馈（正/负）")
        print("  topic drop \"话题名\"                              用户明确说不想聊了")
        return 0

    if args.cmd == "logs":
        if getattr(args, "ack", False):
            import time as _t
            with _locked(HOME / "config.json"):
                _cfg_ack = load_config() or {}
                _cfg_ack["log_ack_ts"] = int(_t.time())
                atomic_json(HOME / "config.json", _cfg_ack)
            print("已确认：doctor 的 log-anomalies 从此只统计这之后的日志。")
            return 0
        lvl = None if args.all else args.level
        rows = read_logs(args.limit, level=lvl)
        if not rows:
            print("还没有运行日志。有锁冲突 / 内部异常 / 解析报错时，这里会显示原因。")
            return 0
        print(f"运行日志（最新 {len(rows)} 条，{'全部级别' if args.all else '≥' + args.level}）：")
        for r in rows:
            t = fmt_time(r.get("ts", 0)) if r.get("ts") else "??"
            print(f"  {t} [{r.get('level', 'info')}] {r.get('kind', '?')} · {r.get('msg', '')}")
        return 0

    if args.cmd == "auditlog":
        # v4 #32：查看审计日志（HOME/audit.jsonl），只读展示，不写任何文件
        # 注意与原有 `audit`（整体自查）命令区分
        f = HOME / "audit.jsonl"
        rows = []
        if f.exists():
            try:
                lines = [x for x in f.read_text(encoding="utf-8-sig").splitlines() if x.strip()]
                for x in lines:
                    try:
                        rows.append(json.loads(x))
                    except Exception as _e:
                        log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
                        continue
            except OSError as e:
                print(f"[错误] 读取审计日志失败：{e}", file=sys.stderr)
                return 2
        rows = rows[-max(args.limit, 1):]
        if args.json:
            for r in rows:
                print(json.dumps(r, ensure_ascii=False))
            return 0
        if not rows:
            print("审计日志是空的：还没有删除 / 批量 / 归档 / 导出等敏感操作记录。")
            return 0
        print(f"审计日志（最新 {len(rows)} 条）：")
        for r in reversed(rows):  # 最新在前
            t = fmt_time(r.get("ts", 0)) if r.get("ts") else "??"
            print(f"  {t} [{r.get('actor', '?')}] {r.get('action', '?')} · {r.get('target', '')}"
                  + (f" — {r.get('detail', '')}" if r.get("detail") else ""))
        return 0

    if args.cmd == "status":
        # 水位唯一数据源（C 项修正）：面板水位卡 / cron / doctor 全读 memory._water_level
        try:
            wl = memory._water_level(args.used)
        except Exception as e:
            print(f"[错误] 水位读取失败：{e}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(wl, ensure_ascii=False, indent=2))
        else:
            th = wl["thresholds"]
            _pct_txt = (f"水位未知（本次未测量"
                        + (f"；上次记录 {wl['last_session_pct']}%"
                           + (f"，{wl['last_session_pct_age_hours']}h 前" if wl.get("last_session_pct_age_hours") is not None else "")
                           if wl.get("last_session_pct") is not None else "")
                        + "）") if wl.get("stale") else f"水位 {wl['pct'] * 100:.0f}%"
            print(f"{_pct_txt}（清点 {th['review']:.0%} / 做梦 {th['dream']:.0%} / "
                  f"封存 {th['escape']:.0%}）· 级别 {wl['level']}")
            print(f"  各层条数：{wl['counts']}")
            print(f"  距上次做梦 {wl['hours_since_dream']}h，距上次交接 {wl['hours_since_handoff']}h，"
                  f"第 {wl['wake_count']} 次醒来")
            print(f"  最近一次 session 结束水位：{wl['last_session_pct']}")
            if wl.get("action"):
                print(f"  建议：{wl['action']}")
        return wl["exit_code"] if args.exit_code else 0

    if args.cmd == "doctor":
        return _cmd_doctor(args)
    if args.cmd == "lesson":
        # 一条命令三写：memory(kind=mistake) + knowledge(pending, source_ids) + note
        # 只读闸：这条路径**三处都要写盘**，必须先拦。原先只在 `remember` 那条有
        # CLI 级 guard，`lesson` 没有 → `--ro lesson` 退出码 0 且真的写进了库
        # （实测：--ro remember 被正确拒绝，--ro lesson 却成功）。
        if READONLY:
            print("[只读] 记忆库当前不可写，lesson 需要写盘"
                  "（教训要同时写记忆/知识/笔记）。改用 --home 指向可写目录，"
                  "或先解除写保护。", file=sys.stderr)
            return 1
        import growth
        text = " ".join(args.text)
        try:
            rec, how = remember(text, "mistake", args.importance,
                                [t for t in args.tags.split(",") if t],
                                [e for e in args.entities.split(",") if e],
                                "user")
        except Exception as e:
            print(f"[错误] 教训写入失败：{e}", file=sys.stderr)
            return 1
        print(f"{'已合并' if how == 'merged' else '已写入'}教训：{rec['id']}（mistake，重要性 {rec['importance']}）")
        kb = None
        try:
            kb, khow = growth.add_knowledge("教训 · " + str(rec.get("gist") or text[:18]), text,
                                            tags=[t for t in args.tags.split(",") if t],
                                            entities=[e for e in args.entities.split(",") if e],
                                            source_ids=[rec["id"]], source="user", review="pending")
            print(f"  知识沉淀：{kb['id']}（status={kb.get('status')}，{khow}）")
        except Exception as e:
            print(f"  ⚠ 知识沉淀失败（教训本身已记住）：{e}")
        try:
            nt, _ = growth.write_note("growth", "教训 · " + str(rec.get("gist") or text[:18]), text,
                                      tags=[t for t in args.tags.split(",") if t],
                                      memory_ids=[rec["id"]])
            print(f"  成长笔记：{nt['id']}")
        except Exception as e:
            print(f"  ⚠ 笔记写入失败（教训本身已记住）：{e}")
        _wait_embeds()   # 同 remember：等异步嵌入收尾再退出
        return 0

    if args.cmd == "stats":
        s = stats()
        if args.json:
            print(json.dumps(s, ensure_ascii=False, indent=2))
        else:
            print(f"记忆库：{s['home']}")
            print(f"  总记忆 {s['total']} 条（短期 {s['hippo']} / 长期 {s['cortex']} / 淡忘 {s['dust']}，置顶 {s['pinned']}）")
            print(f"  平均保留率 {s['avg_retention']:.0%}，人格：{s['persona_name']}，情绪：{s['mood']}")
            u = s.get("recall_usage") or {}
            if u.get("events"):
                print(f"  回忆使用率 {u['rate']:.0%}（{u['used']}/{u['recalled']} 条被用上，"
                      f"{u['events']} 次核对）")
            else:
                print("  回忆使用率：还没有核对数据（回复里用过找回的记忆后跑 `usage --reply \"...\"`）")
            print(f"  从没被命中过 {s['never_recalled_pct']:.0%}（{s['never_recalled']} 条）；"
                  f"满月且从未命中 {s['archive_hint']} 条，可考虑 archive")
            if s["last_dream"]:
                print(f"  上次做梦：{fmt_time(s['last_dream'])}")
            if s["top_tags"]:
                print("  高频标签：" + "、".join(f"{t}×{c}" for t, c in s["top_tags"]))
        return 0

    # v3.02 #8：export --md —— 把记忆库导成人类可读的 Markdown。
    # 备份 zip 给机器恢复用，这份给人读/给人审：按层分节、按时间排，
    # 每条带 id/时间/类型/重要度/标签，正文截到 300 字防一页一条。
    if args.cmd == "export":
        import memory as _mem
        ensure_home()
        layers = [args.layer] if args.layer else ["hippo", "cortex", "dust", "archive"]
        layer_titles = {"hippo": "短期（海马体）", "cortex": "长期（新皮层）",
                        "dust": "淡忘区", "archive": "冷归档"}
        out_lines = ["# 灵枢记忆库导出", "",
                     f"- 导出时间：{fmt_time(now_ts())}",
                     f"- 数据目录：`{HOME}`",
                     f"- 范围：{'、'.join(layer_titles.get(x, x) for x in layers)}"
                     + (f"（最多 {args.limit} 条）" if args.limit else ""), ""]
        total = 0
        for layer in layers:
            if layer == "archive":
                recs = _mem.load_archive()
            else:
                recs = [m for m in _mem.load_all() if m.get("layer") == layer]
            recs.sort(key=lambda m: float(m.get("created") or 0), reverse=True)
            if args.limit:
                recs = recs[:args.limit]
            out_lines.append(f"## {layer_titles.get(layer, layer)}（{len(recs)} 条）")
            out_lines.append("")
            if not recs:
                out_lines.append("（空）")
                out_lines.append("")
                continue
            for m in recs:
                total += 1
                text = str(m.get("text", "")).replace("\n", " ").strip()
                if len(text) > 300:
                    text = text[:300] + "…"
                tags = " ".join(f"#{t}" for t in (m.get("tags") or []))
                meta = f"`{m.get('id', '?')}` · {fmt_time(m.get('created') or 0)}" \
                       f" · {m.get('kind', '?')} · 重要度 {m.get('importance', 0)}"
                if m.get("pinned"):
                    meta += " · 📌置顶"
                out_lines.append(f"- **{text}**" if m.get("kind") in ("fact", "preference")
                                 else f"- {text}")
                out_lines.append(f"  - {meta}" + (f" · {tags}" if tags else ""))
            out_lines.append("")
        if not args.no_notes:
            import growth
            kb = growth.load_knowledge()
            out_lines.append(f"## 知识库（{len(kb)} 条）")
            out_lines.append("")
            for k in kb[:200]:
                # 知识条目的正文字段是 body（见 growth 的 _new_knowledge）；
                # 原来读 content/text，两个键都不存在 → 恒空串 →
                # export 的"知识库"节每条只剩一个 "- "（审计 cli.py:4763）。
                body = str(k.get("body") or k.get("content") or k.get("text")
                           or "").replace("\n", " ")
                if len(body) > 200:
                    body = body[:200] + "…"
                out_lines.append(f"- {body}")
            out_lines.append("")
            notes = growth.list_notes(limit=200)
            out_lines.append(f"## 笔记 / 日记（最近 {len(notes)} 条）")
            out_lines.append("")
            for n in notes:
                body = str(n.get("body") or n.get("content") or "").replace("\n", " ")
                if len(body) > 200:
                    body = body[:200] + "…"
                out_lines.append(f"- **{n.get('type', n.get('kind', '?'))}** · "
                                 f"{fmt_time(n.get('created') or 0)}：{body}")
            out_lines.append("")
        out_lines.append(f"---")
        out_lines.append(f"共 {total} 条记忆。")
        text = "\n".join(out_lines) + "\n"
        if args.out:
            p = Path(args.out).expanduser()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
            audit_log("cli", "export", str(p.name), f"导出 {total} 条记忆")
            print(f"已导出 {total} 条记忆 → {p}")
        else:
            print(text, end="")
        return 0

    if args.cmd == "config":
        if args.action == "show":
            print(json.dumps(load_config(), ensure_ascii=False, indent=2))
            return 0
        if args.action == "set":
            if not args.key or not args.value:
                print("用法：config set model_tier small / config set budget_tokens 800", file=sys.stderr)
                return 1
            cfg = config_set(args.key, args.value)
            print(f"已设置 {args.key} = {json.dumps(cfg[args.key], ensure_ascii=False)}")
            return 0
        if args.action == "unset":
            if not args.key:
                print("用法：config unset <key>", file=sys.stderr)
                return 1
            config_unset(args.key)
            print(f"已移除 {args.key}")
            return 0

    if args.cmd == "mode":
        labels = {"work": "工程模式（情绪隔离、理性优先）",
                  "human": "拟人模式（情绪照常流露）",
                  "auto": "自动（按本轮话题判断，工程话题自动隔离情绪）"}
        if args.action == "explain":
            q = " ".join(args.query).strip()
            d = resolve_mode_detail(q)
            print(f"话题：{q or '（空）'}")
            print(f"判定结果：{d['mode']}（{'用户固定' if d['fixed'] else 'auto 自动判定'}）"
                  f" · 置信度 {d['confidence']:.0%}")
            if d["work_hits"]:
                print(f"  工程信号 {d['work_score']:.0f} 个：{'、'.join(d['work_hits'][:8])}")
            if d["human_hits"]:
                print(f"  情绪信号 {d['human_score']:.0f} 个：{'、'.join(d['human_hits'][:8])}")
            print(f"  依据：{d['reason']}")
            return 0
        if args.action in ("work", "human", "auto"):
            config_set("mode", args.action)
            print(f"会话模式 → {args.action}：{labels[args.action]}")
            return 0
        cur = str(load_config().get("mode", "auto") or "auto").lower()
        print(f"当前会话模式：{cur}（{labels.get(cur, '自动')}）")
        print("  work  = 恒为工程模式：情绪不注入，先给可执行方案")
        print("  human = 恒为拟人模式：情绪照常注入")
        print("  auto  = 按本轮话题自动切（默认）")
        print("切换：python scripts/brain.py mode work | human | auto")
        return 0

    if args.cmd == "review":
        # 别名兼容：approve = confirm；deny = discard
        if args.action in ("approve", "confirm"):
            args.action = "confirm"
        elif args.action in ("deny", "discard"):
            args.action = "discard"
        if args.action in ("confirm", "discard"):
            if not args.id:
                print("用法：review confirm <id> / review discard <id>（先 review 看清单）", file=sys.stderr)
                return 1
            target = args.id.strip()
            if target.startswith("k_"):
                import growth
                status = "confirmed" if args.action == "confirm" else "discarded"
                r = growth.set_knowledge_status(target, status)
                if not r:
                    print(f"[未命中] 没有这条知识：{target}", file=sys.stderr)
                    return 1
                print(f"知识「{r.get('title', target)}」已{'确认' if args.action == 'confirm' else '废弃'}。")
                return 0
            # #36：les_ 开头的是教训——confirm 转正开始注入，discard 弃用
            if target.startswith("les_"):
                try:
                    r = set_lesson_status(target, "active" if args.action == "confirm" else "discarded")
                except ValueError as exc:
                    print(f"[未命中] {exc}", file=sys.stderr)
                    return 1
                except PermissionError as exc:
                    print(str(exc), file=sys.stderr)
                    return 1
                print(f"教训已{'确认（转 active，开始注入）' if args.action == 'confirm' else '废弃'}："
                      f"{r.get('text', '')[:60]}")
                return 0
            try:
                r = set_memory_review(target, args.action)
            except ValueError as exc:
                if "没有这条记忆" in str(exc):
                    print(f"[未命中] {exc}", file=sys.stderr)
                    return 1
                print(str(exc), file=sys.stderr)
                return 1
            except PermissionError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            print(f"记忆已{'确认' if args.action == 'confirm' else '废弃'}："
                  f"{r.get('gist') or r.get('text', '')[:40]}")
            return 0
        rep = review_report()
        if args.json:
            print(json.dumps(rep, ensure_ascii=False, indent=2))
            return 0
        total = len(rep["memories"]) + len(rep["knowledge"]) + len(rep.get("lessons", []))
        if not total and not rep["persona"]:
            print("没有待审核项，干净。")
            return 0
        if rep.get("lessons"):
            print(f"\n待审核教训 {len(rep['lessons'])} 条（做梦从改口/冲突/被取代记忆里提炼的）：")
            for l in rep["lessons"]:
                print(f"  · {l['id']}  {l['text'][:70]}（置信度 {l.get('confidence', 0.5):.2f}，"
                      f"证据 {len(l.get('evidence', []))} 条）")
                print(f"    review confirm {l['id']}   /   review discard {l['id']}")
        if rep["memories"]:
            print(f"待审核记忆 {len(rep['memories'])} 条（AI 做梦等整理出来的，确认前不当事实）：")
            # 建议动作：本地规则判定（复用 jaccard 相似度），不调用模型；全文仍在上面打印
            _recs = load_all()
            for m in rep["memories"]:
                print(f"  · {m['id']}  {m['text'][:70]}")
                print(f"  建议：{_review_suggestion(m, _recs)}")
                print(f"    review confirm {m['id']}   /   review discard {m['id']}")
        if rep["knowledge"]:
            print(f"\n待审核知识 {len(rep['knowledge'])} 条：")
            for k in rep["knowledge"]:
                print(f"  · {k['id']}  {k['title'][:50]}（{k['topic']}）")
                print(f"    review confirm {k['id']}   /   review discard {k['id']}")
        if rep["persona"]:
            print(f"\n最近 7 天 AI 改人格 {len(rep['persona'])} 次（persona history 看来源，跑偏就 rollback）：")
            for h in rep["persona"]:
                print(f"  · {h['field']}：{h['from']} → {h['to']}（{h['why']}）")
        return 0

    if args.cmd == "audit":
        a = audit()
        if args.json:
            print(json.dumps(a, ensure_ascii=False, indent=2))
            return 0
        c = a["counts"]
        print(f"自查：待审记忆 {c['memories']} · 待审知识 {c['knowledge']} · "
              f"待审教训 {c.get('lessons', 0)} · "
              f"AI 改人格 {c['persona']} · 疑似冲突 {c['conflicts']}")
        for t in a["tips"]:
            print(f"  - {t}")
        return 0

    if args.cmd == "lessons":
        # #36 教训库 CLI。教训是失败闭环的产物：remember --correction 改口 →
        # 做梦提炼 pending → review confirm 转正注入 → lessons validate 校准。
        action = args.action
        if action == "add":
            text = " ".join(args.text).strip()
            if not text:
                print('用法：lessons add "教训内容" [--confidence 0.5] [--evidence m_xxx,m_yyy]', file=sys.stderr)
                return 2
            try:
                lesson = add_lesson(
                    text,
                    evidence=[e.strip() for e in args.evidence.split(",") if e.strip()],
                    confidence=args.confidence,
                    status="active",  # 人工手写的教训默认直接生效；做梦提炼的才走 pending 闸
                )
            except (ValueError, PermissionError) as exc:
                print(f"[失败] {exc}", file=sys.stderr)
                return 1
            print(f"已添加教训 {lesson['id']}（active，注入时按置信度参与）")
            print(f"  {lesson['text']}")
            return 0
        if action == "validate":
            lid = (args.text[0].strip() if args.text else "")
            if not lid:
                print("用法：lessons validate <les_id>（--bad 表示这次没用/踩坑了）", file=sys.stderr)
                return 2
            try:
                r = validate_lesson(lid, ok=not args.bad)
            except ValueError as exc:
                print(f"[未命中] {exc}", file=sys.stderr)
                return 1
            except PermissionError as exc:
                print(str(exc), file=sys.stderr)
                return 1
            if r.get("retired"):
                print(f"教训 {lid} 置信度已低于 0.2，自动退役（不再注入，仅留档）。")
            else:
                word = "确认有效" if not args.bad else "踩坑反馈"
                print(f"教训 {lid} {word}：置信度 {r['confidence']:.2f}，"
                      f"累计验证 {r['times_validated']} 次")
            return 0
        # list（默认；退役的教训只在 --json 里能看到）
        ls = list_lessons(include_retired=False)
        if args.json:
            print(json.dumps(ls, ensure_ascii=False, indent=2))
            return 0
        if not ls:
            print("教训库还是空的。做梦会从改口（--correction）/冲突/被取代记忆里提炼，"
                  '也可以手动：lessons add "别再犯……"')
            return 0
        print(f"教训 {len(ls)} 条（按置信度排序）：")
        for l in ls:
            flag = "（已退役）" if l.get("retired") else \
                   ("（待审，review confirm 后生效）" if l.get("status") == "pending" else "")
            print(f"  · {l['id']}  置信 {l.get('confidence', 0.5):.2f}  "
                  f"验证 {int(l.get('times_validated', 0))} 次{flag}")
            print(f"    {l.get('text', '')[:100]}")
            if l.get("evidence"):
                print(f"    证据：{'、'.join(l['evidence'][:4])}")
        return 0

    if args.cmd == "detect-conflicts":
        hits = detect_conflicts(args.limit)
        if args.json:
            print(json.dumps(hits, ensure_ascii=False, indent=2))
        elif not hits:
            print("没发现明显矛盾的记忆对。")
        else:
            print(f"发现 {len(hits)} 组疑似矛盾（启发式提醒，请人工判断）：\n")
            for h in hits:
                print(f"· {h['reason']}")
                print(f"   A {h['a']['id']}：{h['a']['text'][:90]}")
                print(f"   B {h['b']['id']}：{h['b']['text'][:90]}\n")
            print("核实后处理：保留最新的 `remember` 一条即可，旧的用 `forget <id>` 或等它自然淡忘。")
        return 0

    if args.cmd == "list":
        rows = list_memories(args.limit, args.layer)
        if args.json:
            print(json.dumps(rows, ensure_ascii=False, indent=2))
        else:
            for m in rows:
                _print_mem(m)
        return 0

    if args.cmd == "forget":
        ok = forget(args.id)
        if ok:
            print("已淡忘（移入淡忘区，保留轮廓）。")
            print("说明：淡忘不是彻底删除——记忆仍在淡忘区，可用 `memory dust revive <id>` 复活回活跃层，"
                  "`memory dust unfold <id>` 还原折叠原文。要彻底清除请手工删除对应记录文件。")
        else:
            print("没找到这条记忆。")
        return 0 if ok else 1

    if args.cmd == "check-context":
        return _cmd_check_context(args)
    if args.cmd == "channel":
        return _cmd_channel(args)
    if args.cmd == "serve":
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import panel_server
        # #21 面板启动顺手清一次遗留 staging（被强杀的更新留下的临时目录）
        try:
            import growth as _growth
            _growth.cleanup_stale_staging()
        except Exception as _e:
            log_event("cli", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        port = args.port or int(load_config().get("panel_port", 8765))
        try:
            panel_server.serve(port, open_browser=not args.no_browser)
        except OSError as exc:
            print(f"[错误] 面板启动失败（端口 {port} 可能被占用）：{exc}", file=sys.stderr)
            print("换端口：python scripts/brain.py serve --port 8766；"
                  "或修改 config.json 的 panel_port 字段。", file=sys.stderr)
            return 2
        return 0

    if args.cmd == "home":
        return cmd_home(args.action, args.dest)

    if args.cmd == "backup":
        return cmd_backup(args.out, args.keep, password=getattr(args, "password", None),
                          assume_yes=getattr(args, "yes", False))

    if args.cmd == "archive":
        return cmd_archive(args.action, args.arg, args.limit, args.dry_run,
                           keep=getattr(args, "keep", None))

    if args.cmd == "relink":
        return cmd_relink(args.limit, args.min_score, args.max_links)

    if args.cmd == "rebuild-embeds":
        import memory as _mem
        try:
            r = _mem.rebuild_embeddings(force=args.force)
        except PermissionError as exc:
            print(f"[只读] {exc}", file=sys.stderr)
            return 1
        except RuntimeError as exc:
            print(f"[错误] {exc}", file=sys.stderr)
            return 2
        print(f"embedding 重建完成：重建 {r['rebuilt']}，跳过 {r['skipped']}，"
              f"失败 {len(r['failed'])}，模型 {r['model']}")
        if r["failed"]:
            print(f"  失败条目（向量缺失，可稍后重试）：{'、'.join(r['failed'][:20])}"
                  + ("…" if len(r["failed"]) > 20 else ""), file=sys.stderr)
        return 0

    if args.cmd == "drift":
        import persona as _persona
        d = _persona.daily_drift(args.days)
        if d.get("applied"):
            print(f"漂移已落盘：mood_score {d['mood_score_before']} → {d['mood_score_after']}"
                  f"（近{d['days']}天 {d['memories']} 条记忆，愉{d['emotion_hits']['愉悦']}"
                  f"/怒{d['emotion_hits']['愤怒']}/哀{d['emotion_hits']['悲伤']}/惧{d['emotion_hits']['恐惧']}）")
        else:
            print(f"倾向未过门限，本次不落盘（近{d['days']}天 {d['memories']} 条记忆，"
                  f"正 {d['positive']} / 负 {d['negative']}）")
        if d.get("top_tags"):
            print(f"  高频话题：{'、'.join(d['top_tags'])}")
        return 0

    if args.cmd == "auto-archive":
        if args.dry_run:
            import memory as _mem
            preview = [m for m in _mem.load_all()
                       if m.get("review") == "pending" and not m.get("pinned")
                       and m.get("layer") not in ("dust", _mem.ARCHIVE_LAYER)
                       and not m.get("archived_at")]
            fact = [m for m in preview if _mem._classify_pending(str(m.get("text") or "")) == "fact"]
            ep = [m for m in preview if _mem._classify_pending(str(m.get("text") or "")) == "episode"]
            print(f"[预览] pending {len(preview)} 条可整理：事实型 {len(fact)} → 知识库，"
                  f"事件型 {len(ep)} → 日记，拿不准 {len(preview) - len(fact) - len(ep)} 条不动")
            for m in preview[:20]:
                print(f"  - [{_mem._classify_pending(str(m.get('text') or ''))}] {m.get('id')} {_mem.display_text(m)[:60]}")
            return 0
        import memory as _mem
        r = _mem.auto_archive()
        mv = r["moved"]
        print(f"已归档：知识库 {mv['knowledge']} 条，日记 {mv['notes']} 条，"
              f"拿不准/失败跳过 {mv['skipped']} 条（原记忆均标记 archived_at 保留）")
        for d in r["details"][:20]:
            print(f"  - [{d['class']}] {d['id']} {d['text']}")
        return 0

    if args.cmd == "memory":
        return _cmd_memory(args)
    if args.cmd == "restore":
        return cmd_restore(args.archive, args.yes,
                           password=getattr(args, "password", None),
                           exact=getattr(args, "exact", False))

    if args.cmd == "startup":
        return cmd_startup(args.query, args.budget,
                           minimal=bool(getattr(args, "minimal", False)))

    if args.cmd == "sync":
        return cmd_sync_dsh(args.days, args.dry_run, args.force, args.dir)

    # 用户附加规则：数据结构目录里的一块自由区，AI 遵守、更新技能不碰
    if args.cmd == "user-rules":
        path = HOME / "lingshu.user.md"
        if args.action == "add":
            text = (" ".join(args.text)).strip()
            if not text:
                print("用法：user-rules add <规则内容>，如 `user-rules add 不要动 DSH 数据目录`",
                      file=sys.stderr)
                return 1
            ensure_home()
            need_nl = False
            if path.exists():
                try:
                    tail = path.read_text(encoding="utf-8-sig")
                    need_nl = bool(tail) and not tail.endswith("\n")
                except OSError:
                    need_nl = False
            with open(path, "a", encoding="utf-8") as f:
                f.write(("\n" if need_nl else "") + text + "\n")
            print(f"已追加规则（{path}）：{text}")
            print("从下一个会话注入开始生效；当前可用 `inject` 立即看到。")
            return 0
        lines = read_user_rules()
        if args.action == "clear":
            if not lines:
                print("没有可清的规则。")
                return 0
            # 用户规则是长期手写的，清空前留一份副本（误触也能捞回来）
            bak = HOME / f"lingshu.user.md.bak-{now_ts()}"
            try:
                shutil.copy2(path, bak)
                print(f"已备份原规则：{bak}")
            except OSError as exc:
                print(f"[警告] 备份原规则失败：{exc}", file=sys.stderr)
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            print(f"已清空 {len(lines)} 条用户附加规则（{path}）。")
            return 0
        if not lines:
            print(f"还没有用户附加规则（{path}）。")
            print("用 `user-rules add <规则>` 添加，如：`user-rules add 不要动 DSH 数据目录`、"
                  "`user-rules add 提到全局时指回 C:/Users/.../.trae-cn/skills`。")
            return 0
        print(f"用户附加规则（{path}，更新技能永不覆盖，每会话自动注入）：")
        for i, line in enumerate(lines, 1):
            print(f"  {i}. {line}")
        print("管理：user-rules add <规则> 追加 / user-rules clear 清空")
        return 0

    return 0


def main(argv=None) -> int:
    """入口：统一退出码约定——
    0=成功；1=业务错误（找不到对象/参数非法/READONLY 拒绝写等 ValueError 类）；
    2=系统错误（IO/文件损坏/依赖缺失等）；3=鉴权拒绝；4=隐私拒绝；130=用户中断。"""
    # Python 版本预检：代码使用 `int | None` 等 3.10+ 语法，低版本解释器 import 即语法错误，
    # 这里提前给出可读报错而不是让宿主拿到一屏 SyntaxError
    if sys.version_info < (3, 10):
        print(f"[错误] 灵枢需要 Python 3.10 及以上，当前为 "
              f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}。"
              "请用新版本解释器运行（如 python3.10+ 或宿主配置的解释器路径）。", file=sys.stderr)
        return 2
    try:
        return _main(argv)
    except safety.UnsafeHomeError as exc:
        # 护栏拒绝：干净报错，不甩堆栈（这是预期行为，不是崩溃）
        log_event("run", f"护栏拒绝：{exc}", level="warn")
        print(f"[拒绝] {exc}", file=sys.stderr)
        return 2
    except (ValueError, KeyError, LookupError, FileExistsError, PermissionError) as exc:
        # 业务错误：简短中文提示，无堆栈，退出码 1
        log_event("run", f"CLI 出错：{exc}", level="error")
        print(f"[错误] {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n已停止")
        return 130
    except Exception as exc:  # 兜底：不甩裸堆栈，完整堆栈单独落诊断文件供复盘
        import traceback
        full = traceback.format_exc()
        diag = HOME / f"crash-{now_ts()}.log"
        try:
            if HOME.exists():
                with open(diag, "w", encoding="utf-8", newline="\n") as f:
                    f.write(full)
        except OSError:
            pass
        log_event("run", f"未捕获异常：{type(exc).__name__}: {exc}", level="error",
                  trace=full[-400:] + (f"（完整堆栈：{diag}）" if diag.exists() else ""))
        print(f"[错误] {type(exc).__name__}: {exc}"
              + (f"（完整堆栈已写入：{diag}）" if diag.exists() else "（详情见运行日志）"),
              file=sys.stderr)
        traceback.print_exc(file=sys.stderr)
        return 2