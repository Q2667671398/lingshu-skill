# -*- coding: utf-8 -*-
"""growth.py 的技能自编辑与自更新链（LS3-192，v6.29.4 从 growth.py 拆出）。

范围：技能注册表 / 本体自更新（npm / Gitee / GitHub 三源）/ 技能市场 /
     skill evolve / DSH 副本状态 / doctor 历史 / 成长阶段。

拆分约束（与 growth_parts.py 同一套，另加两条）：
  - **不 import growth / brain**（导入期）：一切对 growth 侧 helper 的引用
    都在**函数调用期**经 `_g()` 延迟解析（防导入环）；
  - **测试 monkeypatch 的名字（_panel_root/_skill_roots/dsh_lingshu_copy_state/
    load_knowledge）必须走 _g()**——tests 直接改 growth.<name> 属性，裸引用
    会绕过补丁（2026-12-09 实测踩过）；
  - _g('HOME') 派生常量由 recompute_home() 维护，growth._recompute_home() 调它。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path


def _brain():
    """调用期取 brain 模块（导入期 import 会环）。"""
    import brain
    return brain


def _g(name):
    """调用期从 growth 取名字（命名空间合并后 growth 里有全量名字）。"""
    import growth
    return getattr(growth, name)


__all__ = [
    "AGENTS_BLOCK_END",
    "AGENTS_BLOCK_START",
    "BROWSER_UA",
    "DOCTOR_HISTORY",
    "DSH_PROFILES_ROOT",
    "GITEE_API_BASE",
    "GITEE_BRANCH",
    "GITEE_ZIP_URL",
    "GITHUB_API_BASE",
    "GITHUB_BRANCH",
    "GITHUB_REPO",
    "NPM_MAX_BYTES",
    "NPM_META_TTL",
    "NPM_PACKAGE",
    "NPM_REGISTRY",
    "REMOTE_CACHE_TTL",
    "REMOTE_TIMEOUT",
    "SKILL_TAG_PREFIXES",
    "STAGES",
    "TIPS_FILENAME",
    "TIPS_MAX_CHARS",
    "TIPS_MIN_MEMORIES",
    "UPDATE_CACHE_FILE",
    "UPDATE_CACHE_TTL",
    "_COPY_HOOK",
    "_SELF_NAMES",
    "_TOKEN_HINT",
    "_accept_risk",
    "_agents_md",
    "_agents_rules",
    "_atomic_replace_dir",
    "_atomic_replace_dir_copy",
    "_atomic_write_text",
    "_cached_sha",
    "_cached_source",
    "_calculate_milestones",
    "_changelog_between",
    "_copy_version",
    "_count_skills",
    "_dh_path",
    "_diff_signature",
    "_dsh_lockfile_specifier",
    "_dsh_pkg_version",
    "_fetch_git_source",
    "_fetch_gitee_zip_source",
    "_fetch_tree_source",
    "_file_lock_probe",
    "_find_installed",
    "_install_via_source_module",
    "_is_lingshu",
    "_is_runtime_junk",
    "_legacy_global_dir",
    "_lingshu_npm_source",
    "_lingshu_remote_source",
    "_lingshu_remote_source_locked",
    "_load_update_cache",
    "_make_gist",
    "_mark_source",
    "_npm_meta_cache_path",
    "_readonly",
    "_real_drift",
    "_recent_failures",
    "_remote_api",
    "_remote_cache_dir",
    "_remote_head_info",
    "_remote_head_sha",
    "_remote_lock",
    "_remote_order",
    "_remote_timeout",
    "_remote_token",
    "_risk_accepted",
    "_rmtree_force",
    "_rollback_from_backup",
    "_safe_extract_tgz",
    "_safe_rmtree",
    "_save_update_cache",
    "_sha256_file",
    "_skill_dir_of",
    "_skill_path",
    "_skill_roots",
    "_skill_tags_of",
    "_tag_coverage",
    "_tip_line",
    "_tips_append",
    "_try_remote_chain",
    "_update_check_live",
    "_upgrade_hint",
    "_upsert_agents_block",
    "_ver_tuple",
    "_verify_source_before_exec",
    "add_skill_root",
    "apply_update",
    "borrow_skill",
    "check_skill",
    "cleanup_stale_staging",
    "create_skill",
    "doctor_history",
    "dsh_lingshu_copy_state",
    "edit_skill",
    "health_score",
    "install_skill",
    "installed_copies",
    "list_dsh_plugins",
    "list_installed",
    "list_skills",
    "load_registry",
    "locate_skill",
    "npm_latest",
    "read_skill",
    "recompute_home",
    "record_doctor_run",
    "release_drift",
    "remove_skill",
    "remove_skill_root",
    "repair_dsh_lingshu_copy",
    "resolve_source",
    "save_registry",
    "scan_skills",
    "search_dsh_plugins",
    "search_skills",
    "self_review",
    "set_skill_enabled",
    "skill_evolve",
    "skill_roots",
    "stage_state",
    "uninstall_skill",
    "update_check",
    "use_skill",
]


# ---------------------------------------------------------------- 技能自编辑

def load_registry() -> dict:
    if _g('SKILL_REG').exists():
        try:
            data = _g('_read_json')(_g('SKILL_REG'))
            if isinstance(data, dict):
                return data
        except Exception as _e:
            _g('log_event')("growth", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
    return {}


def save_registry(reg: dict) -> None:
    # 内部持锁 + 条目级合并写法：调用方传过来的是旧快照，但 update() 里已经改了要改的键。
    # 这里先 load 当前盘上的最新值，再按【每个技能条目内部】合并——只覆盖 reg 里明确
    # 提供的字段，其余字段（如并发 install 刚写入的 installed_at）保留盘上最新值，
    # 防止旧快照里的整条 entry 把新字段抹掉。
    with _brain()._locked(_g('SKILL_REG')):
        cur = load_registry()
        for name, entry in reg.items():
            if entry is None:
                # 删除语义：调用方 pop 掉的条目要真正从盘上清掉，
                # 否则"合并式"写法会让 remove_skill 的清档永远不生效
                cur.pop(name, None)
            elif isinstance(entry, dict) and isinstance(cur.get(name), dict):
                cur[name].update(entry)
            else:
                cur[name] = entry
        _brain().atomic_json(_g('SKILL_REG'), cur)


# 灵枢本体的所有可识别名字（旧中文名 + 新 kebab 名），用于风险确认与"这是我自己"判定
_SELF_NAMES = ("灵枢", "lingshu")


def _skill_path(name: str) -> Path:
    return _g('SKILLS_DIR') / _g('_require_slug')(name) / "SKILL.md"


def read_skill(name: str) -> dict:
    path = _skill_path(name)
    if not path.exists():
        raise KeyError(f"没有这个技能：{name}")
    name = _g('_require_slug')(name)   # 归一化，保证回写 frontmatter 与目录名一致
    text = path.read_text(encoding="utf-8")
    meta, body = _g('parse_frontmatter')(text)
    return {"name": name, "meta": meta, "body": body, "path": str(path), "raw": text}


def create_skill(name: str, description: str, body: str, overwrite: bool = False,
                 origin: str = "灵枢") -> dict:
    name = _g('_require_slug')(name)   # 含中文名折算成 slug，保证 frontmatter name 与目录名一致
    description = (description or "").strip()
    body = (body or "").strip()
    if len(description) < 12:
        raise ValueError("description 太短：要写清「什么时候该用这个技能」，至少 12 个字")
    if len(body) < 40:
        raise ValueError("正文太短：至少写清用途、步骤、注意事项")
    path = _skill_path(name)
    if path.exists() and not overwrite:
        raise FileExistsError(f"技能 {name} 已存在；要改内容用 skill edit，要覆盖用 --force")
    # 读-改-写整段加锁 + 原子写：并发 create/edit 后写者覆盖前者、崩溃留下半截
    # SKILL.md，都会让技能静默损坏——与 save_registry 同一把文件锁串行化。
    with _brain()._locked(_g('SKILL_REG')):
        created = _g('_today')()
        old = read_skill(name) if path.exists() else None
        version = int(old["meta"].get("version", 1)) + 1 if old else 1
        if old:
            created = old["meta"].get("created", created)
        path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(path, _g('_compose')(name, description, body, version, created, _g('_today')(), origin))

        reg = load_registry()
        old = reg.get(name) or {}
        reg[name] = {"description": description, "version": version,
                     "created": old.get("created", _brain().now_ts()),
                     "updated": _brain().now_ts()}
        # installed_at 不在重建条目里：save_registry 的 dict-update 分支只合并给出的键，
        # 漏写即保留盘上原值——避免把 install 刚写的安装时间覆盖回 None
        save_registry(reg)
    return {"name": name, "path": str(path), "version": version}


def _atomic_write_text(path: Path, text: str) -> None:
    """原子写文本文件：先写临时文件再 os.replace，崩溃不留半截文件。"""
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=path.name + ".")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def edit_skill(name: str, body: str | None = None, append: str | None = None,
               description: str | None = None) -> dict:
    name = _g('_require_slug')(name)   # 归一化后再回写 frontmatter，避免名字漂移
    cur = read_skill(name)
    meta = cur["meta"]
    new_body = (body if body is not None else cur["body"])
    if append:
        new_body = new_body.rstrip() + "\n\n" + append.strip()
    if len(new_body.strip()) < 40:
        raise ValueError("正文太短，技能至少要有用途、步骤、注意事项")
    # 与 create_skill 同锁同原子写：防并发 edit 互相覆盖、崩溃留半截文件
    with _brain()._locked(_g('SKILL_REG')):
        cur2 = read_skill(name)   # 锁内重读：拿到并发改动后的最新版本，别基于旧快照 +1
        meta2 = cur2["meta"]
        latest = (body if body is not None else cur2["body"])
        if append:
            latest = latest.rstrip() + "\n\n" + append.strip()
        version = int(meta2.get("version", 1)) + 1
        created = meta2.get("created") or _g('_today')()
        final_desc = description if description is not None else meta2.get("description", "")
        _atomic_write_text(Path(cur2["path"]),
                           _g('_compose')(name, final_desc, latest, version, created, _g('_today')(),
                                    meta2.get("origin", "灵枢")))
        reg = load_registry()
        reg[name] = {"description": final_desc, "version": version,
                     "created": (reg.get(name) or {}).get("created", _brain().now_ts()),
                     "updated": _brain().now_ts()}
        # 同 create：不重建 installed_at，保留盘上原值
        save_registry(reg)
    return {"name": name, "version": version, "path": cur2["path"]}


def _find_installed(name: str) -> Path:
    """在全局目录（多根：DSH/Trae）里找 name 技能的目录；找不到返回主目录下的默认路径。"""
    # 第一优先：当前进程自己所在的技能根（面板从哪跑就认哪）——
    # 面板跑在某个全局副本里时，检测/更新必须针对那个副本，而不是探测顺序的第一个根
    panel = _g('_panel_root')() / name
    if (panel / "SKILL.md").is_file():
        return panel
    for r in _g('_global_roots')():
        p = r / name
        if (p / "SKILL.md").is_file():
            return p
    return _g('GLOBAL_SKILLS') / name


def list_installed() -> list:
    """列出已装进全局技能目录的技能。

    DSH 的文件系统技能发现只认 kebab-case 的 name，中文名会被静默跳过，
    所以这里额外核对「目录名 == frontmatter name（kebab）」：不一致就标 ✗，
    让用户一眼看出为什么装了却不出现。多全局目录（DSH/Trae）都会扫。
    """
    out = []
    for root in _g('_global_roots')():
        if not root.exists():
            continue
        for d in sorted(root.iterdir()):
            p = d / "SKILL.md"
            if not p.is_file():
                continue
            try:
                meta, _ = _g('parse_frontmatter')(p.read_text(encoding="utf-8-sig"))
            except OSError:
                meta = {}
            name = (meta.get("name") or d.name).strip()
            try:
                ok = d.name == _g('_require_slug')(name)
            except ValueError:
                ok = False
            out.append({
                "dir": d.name,
                "root": str(root),
                "name": name,
                "version": _g('_ver')(meta.get("version", 1)),
                "ok": ok,
                "agents": (d / "AGENTS.md").exists(),
                "path": str(p),
            })
    return out


def _diff_signature(dir_path: Path) -> set:
    """目录内容的差异签名：相对路径 + 大小 + mtime 取整秒。
    用于对比"本地源目录"和"全局已装副本"是否一致，判断有没有可更新的内容。"""
    sig = set()
    if not dir_path.is_dir():
        return sig
    # 非交付物排除：开发仓库里混着的参考素材/CI/本地数据/临时产物不参与差异判定——
    # 不排除的话 dev 源（本地开发仓库）与任何已装副本的签名天然巨大差异，
    # 每次检查都误报 outdated（.tmp_refs/ 参考目录一进来就是两千多个文件）。
    _SKIP_PARTS = {".git", ".github", ".tmp_refs", "__pycache__", "data",
                   "node_modules", ".venv", "dist", "build", ".vscode", ".trae",
                   ".trae-cn", ".idea"}
    for f in dir_path.rglob("*"):
        if not f.is_file() or _SKIP_PARTS.intersection(f.parts):
            continue
        if f.name.startswith(".") or f.name.endswith((".tmp", ".pyc", ".lock", ".corrupt")):
            continue
        # AGENTS.md 是安装时重新生成的（区块化更新，含时间性内容），不参与差异判定
        # .lingshu-source 是远程缓存的来源标记（缓存元数据），副本里没有——
        # 不排除的话远程源签名永远比副本多一个文件，每次检查都误报 outdated
        # .lingshu-sha 是远程缓存的提交 SHA 标记，同属缓存元数据，一并排除
        if (f.name.endswith((".tmp", ".pyc", ".lock", ".corrupt"))
                or f.name in ("AGENTS.md", ".lingshu-source", ".lingshu-sha")):
            continue
        try:
            st = f.stat()
            sig.add((f.relative_to(dir_path).as_posix(), st.st_size, int(st.st_mtime)))
        except OSError:
            continue
    return sig


def _real_drift(src_sig: set, dst_sig: set) -> bool:
    """签名有差时判断是不是"真差异"（该提示更新的那种）。

    两类真差异，不依赖版本号就能认定：
    - 文件级差异：源有副本没有（副本残缺，换盘符场景）、或副本有源没有的文件；
    - 关键文件内容变了：SKILL.md / scripts / assets 下同名文件大小不同
      （mtime 单独抖动不算，安装复制本身就会带出新 mtime）。
    其余（同名同大小的纯 mtime 抖动）不算——交给版本号闸门兜底。
    """
    src_rels = {rel for rel, *_ in src_sig}
    dst_rels = {rel for rel, *_ in dst_sig}
    if src_rels != dst_rels:  # 有文件增删 = 残缺或多余，真差异
        return True
    src_by_rel = {rel: (size, mtime) for rel, size, mtime in src_sig}
    for rel, size, _ in dst_sig:
        if size != src_by_rel.get(rel, (size,))[0]:
            # 大小不同：SKILL.md/scripts/assets 是要紧东西，算真差异；
            # 其他零散文件（日志/缓存类）留给版本号闸门
            if rel == "SKILL.md" or rel.startswith(("scripts/", "assets/")):
                return True
    return False


def list_skills() -> list:
    reg = load_registry()
    out = []
    if _g('SKILLS_DIR').exists():
        for d in sorted(_g('SKILLS_DIR').iterdir()):
            p = d / "SKILL.md"
            if not p.is_file():
                continue
            try:
                meta, body = _g('parse_frontmatter')(p.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeError, ValueError):
                # SKILL.md 读不出来/解析失败（手改坏了、编码异常）：跳过，不能让列表整个崩
                _brain().log_event("growth", f"list_skills 跳过损坏技能 {d.name}", level="warn")
                continue
            name = meta.get("name") or d.name
            try:
                installed_dir = _find_installed(_g('_require_slug')(name))
            except ValueError:
                installed_dir = _find_installed(name)
            # 有更新检测：本地源与全局已装副本内容不一致（副本存在但内容有差异）。
            # 双保险 2.0：纯 mtime 抖动（同名同大小）必须版本号真变了才算过期；
            # 但副本残缺/关键文件内容变化（_real_drift）不依赖版本号就能认定——
            # 忘了升版本号时用户也不会卡死在损坏副本上。
            installed = (installed_dir / "SKILL.md").exists()
            outdated = False
            if installed and installed_dir.resolve() != d.resolve():
                try:
                    inst_meta, _ = _g('parse_frontmatter')((installed_dir / "SKILL.md").read_text(encoding="utf-8"))
                except OSError:
                    inst_meta = {}
                # 版本号相等时以版本号闸门为准：同版本就是没有新版本，
                # 不让内容差异（如参考素材混入）顶出版本闸门造成误报
                src_ver, inst_ver = _g('_ver')(meta.get("version", 1)), _g('_ver')(inst_meta.get("version", 1))
                if src_ver == inst_ver and not isinstance(src_ver, str):
                    outdated = False
                else:
                    src_sig, dst_sig = _diff_signature(d), _diff_signature(installed_dir)
                    outdated = (src_sig != dst_sig
                                and (_real_drift(src_sig, dst_sig)
                                     or src_ver != inst_ver))
            out.append({
                "name": name,
                "description": meta.get("description", ""),
                "version": _g('_ver')(meta.get("version", reg.get(name, {}).get("version", 1) or 1)),
                "lines": len(body.splitlines()),
                "updated": p.stat().st_mtime,
                "installed": installed,
                "outdated": outdated,
                "agents": (installed_dir / "AGENTS.md").exists(),
                "path": str(p),
            })
    return sorted(out, key=lambda x: x["updated"], reverse=True)


# ---- 远程拉取源（Gitee 优先，GitHub 兜底） --------------------------------
# 灵枢本体的更新源只走远程拉取：先试 Gitee（API → zip 归档），失败再试 GitHub
# API，都失败才降级为"源即副本"。纯标准库（urllib/zipfile，30s 超时），逐文件
# base64 拉取。Gitee 匿名 API 会触发 IP 风控（403），GitHub 匿名限额 60 次/小时
# 按 IP 共享易耗尽；可在 config.json 配 gitee_token / github_token 走认证
# （python scripts/_brain().py config set gitee_token <token>）。token 绝不写日志。
# npm 官方发布渠道：`npm i lingshu-skill`。CDN 快、有版本号与 shasum 可校验，
# 比 Gitee/GitHub 的 zip 下载稳（后者受匿名限额与网络波动影响）。
NPM_PACKAGE = "lingshu-skill"
NPM_REGISTRY = "https://registry.npmjs.org"
NPM_META_TTL = 600            # 版本信息缓存 10 分钟，别每次点都打 registry
NPM_MAX_BYTES = 60 * 1024 * 1024   # 包体上限（防被塞个巨大文件）

GITEE_API_BASE = "https://gitee.com/api/v5/repos/htmcwy_0/lingshu-skill"
GITEE_BRANCH = "main"
GITHUB_REPO = "Q2667671398/lingshu-skill"
GITHUB_API_BASE = f"https://api.github.com/repos/{GITHUB_REPO}"
GITHUB_BRANCH = "main"
GITEE_ZIP_URL = f"https://gitee.com/htmcwy_0/lingshu-skill/repository/archive/{GITEE_BRANCH}.zip"
REMOTE_TIMEOUT = 30  # 下载超时（秒）默认值，可被 config.json 的 remote_timeout 覆盖（弱网调大）


def _remote_timeout() -> float:
    """远程下载超时：优先读 config.json 里的 remote_timeout（秒），非法值回退默认。"""
    try:
        import core as _core_mod
        cfg = _core_mod.load_config()
        v = float(cfg.get("remote_timeout", REMOTE_TIMEOUT))
        if v > 0:
            return v
    except Exception as _e:
        _g('log_event')("growth", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    return float(REMOTE_TIMEOUT)


BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

import json as _json
# v6.28.5：urllib.request / urllib.parse 从模块顶层移除。urllib.request 会级联拖进
# http.client(17.6ms) + email(10.5ms) + ssl(3.3ms)，冷启动平白多 ~30ms，而只有
# 真正联网下载（_remote_api / _fetch_gitee_zip_source / _fetch_tree_source）时才需要。
# 三个函数各自按需导入，见各函数体内的 `import urllib.request as _urlreq`。


def _remote_cache_dir() -> Path:
    """远程拉取缓存的临时目录（系统 temp 下带仓库标识，进程存活期间复用）。

    Gitee 与 GitHub 两个远端共用一份会话缓存（拿到哪个就用哪个，内容等价）。
    """
    import tempfile
    d = Path(os.environ.get("TEMP") or os.environ.get("TMP") or tempfile.gettempdir())
    return d / "lingshu-gitee-src"


# 缓存时效：面板进程长期挂着时，旧缓存会让"检查更新"永远显示已最新。
# 超过 10 分钟自动重拉一次（点「更新」仍无条件 force）。
REMOTE_CACHE_TTL = 600.0

# 「检查更新」结果缓存：面板打开就自动查一次，若每次都同步拉远程会卡十几秒
# （还会因为用户中途关页面触发断连报错）。所以结果落盘复用：
#   自动检查（auto=1）→ 只读缓存，不联网；手动检查（refresh=1）→ 联网并刷新缓存。
# HOME 派生路径不能在导入期求值（此时 growth/brain 还没初始化完）——
# 拆分前它靠 growth 的模块级 HOME；现在改为调用期经 _g('HOME') 解析，
# recompute_home()（growth._recompute_home 末尾调）负责刷新模块级变量。
UPDATE_CACHE_FILE = None        # 导入期占位；recompute_home() 后即为真路径
UPDATE_CACHE_TTL = 6 * 3600.0   # 缓存 6 小时内视为可信


def _remote_token(host: str) -> str:
    """取可选的认证 token（gitee/github），未配置返回空串。绝不打日志。

    优先读环境变量（免改配置文件）：Gitee 用 GITEE_TOKEN / LINGSHU_GITEE_TOKEN，
    GitHub 用 GITHUB_TOKEN / LINGSHU_GITHUB_TOKEN / GH_TOKEN；都没有再回退到
    brain 配置文件里的 <host>_token 字段。
    """
    env_names = {
        "gitee": ("GITEE_TOKEN", "LINGSHU_GITEE_TOKEN"),
        "github": ("GITHUB_TOKEN", "LINGSHU_GITHUB_TOKEN", "GH_TOKEN"),
    }.get(host, ())
    for name in env_names:
        val = str(os.environ.get(name, "") or "").strip()
        if val:
            return val
    try:
        return str(_brain().load_config().get(f"{host}_token", "") or "").strip()
    except Exception:
        return ""


def _remote_api(url: str, host: str = "") -> object:
    """调 REST 接口，配置了 token 则带认证头，否则匿名。失败抛异常由调用方降级。

    瞬时网络错误自动重试（最多 3 次，间隔递增）：下载中途断流（IncompleteRead）、
    连接被掐、超时这类抖动重试一次通常就过。403/429 限流按 Retry-After（或递增
    退避）等一等再重试（最多 2 次）；但 GitHub 匿名配额耗尽（60 次/小时）等再久
    也没用，直接抛带 token 设置提示的友好错误。其余 4xx/5xx 属于远端明确拒绝
    （风控/权限），重试无意义，直接抛给上层走降级链路。
    """
    # v6.28.5：网络相关模块改为函数内按需导入（原来在模块顶层）。
    # urllib.request 会级联拖进 http.client + email + ssl ≈ 30ms 冷启动开销，
    # 只有真要联网时才需要。
    import http.client
    import urllib.request as _urlreq

    headers = {"User-Agent": "lingshu-updater", "Accept": "application/json"}
    token = _remote_token(host)
    if token and host == "gitee":
        headers["PRIVATE-TOKEN"] = token
    elif token and host == "github":
        headers["Authorization"] = f"Bearer {token}"
    last_exc: Exception = RuntimeError("unreachable")
    for attempt in range(3):
        req = _urlreq.Request(url, headers=headers)
        try:
            with _urlreq.urlopen(req, timeout=_remote_timeout()) as resp:
                body = resp.read()
                # HTML 风控页可能以 HTTP 200 返回（Gitee 匿名被风控的典型形态），
                # 在 JSON 解析前拦住，报带 token 提示的可读错误而不是难懂 KeyError。
                ctype = str((resp.headers or {}).get("Content-Type", "")).lower()
                head = body[:1].lstrip()
                if "text/html" in ctype or head == b"<":
                    raise RuntimeError(
                        f"{host or '远端'} 返回 HTML 风控页而非 JSON（HTTP 200）。"
                        "Gitee 匿名请求被风控，可设置 GITEE_TOKEN 环境变量绕过")
                return _json.loads(body.decode("utf-8"))
        except _urlreq.HTTPError as e:
            # GitHub 匿名配额耗尽：要等就得等一小时，重试无意义，给可操作提示
            if (e.code == 403 and host == "github"
                    and (e.headers or {}).get("X-RateLimit-Remaining") == "0"):
                raise RuntimeError(
                    "GitHub API 配额耗尽（匿名 60 次/小时），"
                    "可设置 GITHUB_TOKEN 环境变量提高配额") from e
            # 403/429 限流：按 Retry-After（秒）或递增退避等一等，最多重试 2 次
            if e.code in (403, 429) and attempt < 2:
                try:
                    wait = float((e.headers or {}).get("Retry-After") or 0)
                except (TypeError, ValueError):
                    wait = 0.0
                # 远端给的 Retry-After 可能大到离谱（如 GitHub 配额 3600s）：
                # 封顶 30 秒，超时就按退避上限等——不能被一个数字挂死调用方
                wait = min(wait, 30.0)
                time.sleep(wait if wait > 0 else 0.5 * (attempt + 1) * 2)
                last_exc = e
                continue
            raise   # 其余远端明确拒绝，重试无意义
        # IncompleteRead 是 HTTPException 子类，下载中途断流时 urlopen 抛出的
        # 是它而非 OSError/URLError，必须一并纳入重试，否则抖动一次就直接失败。
        except (OSError, _urlreq.URLError, http.client.IncompleteRead,
                http.client.HTTPException) as e:
            last_exc = e
            time.sleep(0.5 * (attempt + 1))
    raise last_exc


def cleanup_stale_staging(older_than: float = 3600.0) -> dict:
    """#21 清理被中断的更新留下的 staging 临时目录。

    更新流程会先建 `staging-*`（下载解压）或 `<技能>.apply-staging-*`
    （整目录替换的中转站），成功后 rename 走、失败时 finally 删。进程被强杀
    （关面板/关机/任务管理器结束）时两者会残留，越积越多且看不出用途。
    这里只清「超过 1 小时没动过」的——正在跑的更新不可能持有一个小时。
    """
    import shutil as _sh
    removed = []
    now = time.time()
    targets = []
    try:
        cache = _remote_cache_dir()
        if cache.is_dir():
            targets += [p for p in cache.glob("staging-*") if p.is_dir()]
    except OSError:
        pass
    try:
        for root in _g('_global_roots')() or []:
            parent = Path(root).parent
            if parent.is_dir():
                targets += [p for p in parent.glob("*.apply-staging-*") if p.is_dir()]
    except OSError:
        pass
    seen = set()
    for p in targets:
        key = str(p)
        if key in seen:
            continue
        seen.add(key)
        try:
            if now - p.stat().st_mtime < older_than:
                continue
            _sh.rmtree(p, ignore_errors=True)
            removed.append(p.name)
        except OSError:
            continue
    if removed:
        _g('log_event')("maintenance", f"清理遗留 staging 临时目录 {len(removed)} 个：{', '.join(removed[:5])}")
    return {"count": len(removed), "removed": removed}


def _fetch_gitee_zip_source() -> Path:
    """Gitee API 被 403 风控时的兜底：直下仓库 zip 归档（浏览器 UA）并解压。

    校验 zip 签名（PK\\x03\\x04）与 SKILL.md 存在，返回解压后真实根目录。
    失败（HTML 验证页/损坏归档/无 SKILL.md）抛异常，由调用方走下一链路。
    """
    import zipfile
    import tempfile
    from uuid import uuid4
    import urllib.request as _urlreq   # v6.28.5：按需导入，见 L1233 处说明
    cache = _remote_cache_dir()
    # staging 带进程+随机后缀：多进程（面板+CLI）同时拉取时互不踩踏，
    # 用完即删（成功时被 rename 走，失败时 finally 清理）
    staging = cache / f"staging-{os.getpid()}-{uuid4().hex[:8]}"
    staging.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(suffix=".zip", dir=str(cache))
    try:
        # 配置了 token 则优先走 HTTP header 认证（避免 token 进 URL query——
        # URL 会出现在 urllib 异常消息、代理日志与错误堆栈里，泄露面大）。
        # header 认证被远端拒绝（401/403 且带 token）时由调用方走匿名重试。
        zip_url = GITEE_ZIP_URL
        req_headers = {"User-Agent": BROWSER_UA, "Accept": "application/zip"}
        gitee_token = _remote_token("gitee")
        if gitee_token:
            req_headers["PRIVATE-TOKEN"] = gitee_token
        req = _urlreq.Request(zip_url, headers=req_headers)
        # fd 先包进 with：urlopen 失败时也能正确关闭，不泄漏文件描述符。
        # 分块写入落盘（resp.read() 全量进内存在仓库变大后峰值不可控），
        # 超过 50MB 认为指错仓库，主动中止。
        limit = 50 * 1024 * 1024
        with os.fdopen(fd, "wb") as f, \
                _urlreq.urlopen(req, timeout=REMOTE_TIMEOUT) as resp:
            total = 0
            while True:
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise RuntimeError("Gitee zip 归档超过 50MB 上限（可能指错仓库），已停止")
                f.write(chunk)
        with open(tmp, "rb") as f:
            if f.read(4) != b"PK\x03\x04":
                raise RuntimeError(
                    "Gitee zip 归档签名校验失败（拿到的是 HTML 风控页）。"
                    "Gitee 匿名下载被风控，可设置 GITEE_TOKEN 环境变量绕过；"
                    "稍后重试或用 --force 重拉")
        with zipfile.ZipFile(tmp) as zf:
            # 防 zip slip：归档里出现 ../ 或绝对路径的成员名一律拒绝解压
            for member in zf.namelist():
                p = (staging / member).resolve()
                if not p.is_relative_to(staging.resolve()):
                    raise RuntimeError(f"Gitee zip 归档含非法路径成员：{member}")
            zf.extractall(staging)
        # Gitee 归档带一层顶层目录，定位含 SKILL.md 的真实根。
        if (staging / "SKILL.md").is_file():
            real_root = staging
        else:
            real_root = next(
                (d for d in sorted(staging.iterdir())
                 if d.is_dir() and (d / "SKILL.md").is_file()), None)
        if real_root is None:
            raise RuntimeError("Gitee zip 归档解压后找不到 SKILL.md")
        # 全部校验通过后才替换正式缓存（防止半截解压被当成有效缓存复用）。
        if real_root is staging:
            _atomic_replace_dir(staging, cache / "extracted")
        else:
            _atomic_replace_dir(real_root, cache / "extracted")
        _mark_source(cache, "gitee")
        return cache / "extracted"
    except _urlreq.HTTPError as e:
        if e.code == 403:
            raise RuntimeError("Gitee 归档直下也被风控（403）") from e
        raise
    except _urlreq.URLError as e:
        # 兜底：异常链里的 URL 可能带认证信息，脱敏后再抛（token 绝不进日志）。
        # P6 #46：原来调用的 _sanitize_exc 全项目未定义，异常路径实际抛 NameError，
        # 把脱敏失败变成"Another exception occurred"——这里就地定义一个保守版本。
        raise RuntimeError(f"Gitee zip 归档下载失败：{_g('_sanitize_exc')(e)}") from None
    finally:
        shutil.rmtree(staging, ignore_errors=True)
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _fetch_git_source(repo_url: str, branch: str, source: str) -> Path:
    """用 git clone --depth 1 拉远程源（绕过 Gitee/GitHub REST API 匿名限流）。

    git smart-http 协议不限流，是 API/zip 都被风控时的可靠兜底。成功返回缓存
    目录，失败抛异常。
    """
    import subprocess
    from uuid import uuid4
    git = shutil.which("git")
    if not git:
        raise RuntimeError("未找到 git 命令，无法用 git 协议拉取")
    cache = _remote_cache_dir()
    staging = cache / f"staging-git-{os.getpid()}-{uuid4().hex[:8]}"
    staging.mkdir(parents=True, exist_ok=True)
    try:
        # --depth 1 浅克隆最快；--single-branch 只拉目标分支。
        # -c core.autocrlf=false：git clone 默认吃全局 autocrlf 配置，Windows 上
        # 会把工作区文件转成 CRLF——哈希比对依赖的源文件必须是仓库原始字节形态
        # （规范哈希虽能兜底，但按源头 LF 拉取最稳，也让缓存内容可复现）。
        # -c core.eol=lf 双保险。
        subprocess.run(
            [git, "-c", "core.autocrlf=false", "-c", "core.eol=lf",
             "clone", "--depth", "1", "--single-branch",
             "--branch", branch, repo_url, str(staging)],
            check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=_remote_timeout())
        if not (staging / "SKILL.md").is_file():
            raise RuntimeError("git 克隆后找不到 SKILL.md（仓库结构不符）")
        # 拿 HEAD SHA 写标记，供下次 SHA 快路径命中
        try:
            sha = subprocess.run(
                [git, "-C", str(staging), "rev-parse", "HEAD"],
                check=True, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15).stdout.strip()
        except Exception:
            sha = ""
        if sha:
            try:
                (staging / ".lingshu-sha").write_text(sha, encoding="utf-8")
            except OSError:
                pass
        _atomic_replace_dir(staging, cache / "extracted")
        _mark_source(cache, source)
        return cache / "extracted"
    except subprocess.CalledProcessError as e:
        msg = (e.stderr or e.stdout or "").strip().splitlines()[-1] if (e.stderr or e.stdout) else str(e)
        raise RuntimeError(f"git clone 失败：{msg}") from e
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _rmtree_force(path) -> None:
    """强制删除目录树：Windows 下 git 对象 pack 文件带只读位，普通 rmtree
    会报 Permission denied。ignore_errors=True 会吞掉 onerror 回调（3.12 起
    onerror 已弃用且与 ignore_errors 互斥），所以这里手动两段式：先常规删，
    失败就逐个摘掉只读位再删；删不干净的静默放弃（ignore_errors 语义）。"""
    if not path or not os.path.exists(path):
        return
    try:
        shutil.rmtree(path)
        return
    except OSError:
        pass
    import stat as _stat
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                os.chmod(os.path.join(root, name), _stat.S_IWRITE)
            except OSError:
                pass
    try:
        shutil.rmtree(path)
    except OSError:
        pass


def _atomic_replace_dir(src: Path, dst: Path) -> None:
    """把 staging 目录原子替换为正式缓存目录。

    Windows 的 Path.rename 不能覆盖已存在的目录，所以顺序是：先把旧目录挪到
    .old，再 rename staging 进来，最后清掉 .old。

    LS-131（v5.70）：真正原子与完整回滚！
    旧实现在 rename 重试里对 dst 执行 _rmtree_force（先删目标）、最终兜底
    "先删 dst 再 copytree"——复制中途失败留下空树/混合树，删除的可能是用户
    正在使用的副本。现在删除路径全部移除：非原子复制走"独立 staging 先复制、
    成功后才替换"的完整回滚流程，任何故障都不留混合树。
    """
    old = dst.parent / (dst.name + ".old")
    if old.exists():
        _rmtree_force(old)
    dst.parent.mkdir(parents=True, exist_ok=True)

    if not dst.exists():
        # dst 不存在：直接 rename（同卷原子）
        for _ in range(3):
            try:
                src.rename(dst)
                return
            except OSError:
                time.sleep(0.3)
        _atomic_replace_dir_copy(src, dst, old)
        return

    # dst 存在：先挪到 .old（绝不直接删用户副本）
    moved_old = False
    for _ in range(3):
        try:
            dst.rename(old)
            moved_old = True
            break
        except OSError:
            time.sleep(0.2)
    if not moved_old:
        # 挪不动（被占用）：走 staging 复制兜底，dst 保持原状
        _atomic_replace_dir_copy(src, dst, old)
        return

    # rename staging → dst
    for _ in range(3):
        try:
            src.rename(dst)
            _rmtree_force(old)
            return
        except OSError:
            time.sleep(0.3)
    # 重试耗尽：回滚（.old 挪回 dst），走复制兜底
    if old.exists():
        try:
            old.rename(dst)
        except OSError:
            pass
    _atomic_replace_dir_copy(src, dst, old)


def _atomic_replace_dir_copy(src: Path, dst: Path, old: Path) -> None:
    """非原子兜底：先复制到独立 staging，替换成功前 dst 绝不被触碰。

    LS-131（v5.70）：复制失败/替换失败都不留空树或混合树——staging 失败即清理，
    dst 原状保留；.old 挪回恢复原状。
    """
    staging = dst.parent / (dst.name + ".new-" + uuid.uuid4().hex[:8])
    try:
        shutil.copytree(src, staging, dirs_exist_ok=False)
    except OSError:
        _rmtree_force(staging)
        raise
    if dst.exists():
        try:
            dst.rename(old)
        except OSError:
            _rmtree_force(staging)
            raise
    try:
        staging.rename(dst)
    except OSError:
        # 回滚：清理 staging，.old 挪回 dst
        _rmtree_force(staging)
        if old.exists():
            try:
                old.rename(dst)
            except OSError:
                pass
        raise
    if old.exists():
        _rmtree_force(old)


# 测试注入点：非 None 时替代 shutil.copy2（参数：源, 目标, 已复制文件数）。
# test_apply_update.py 用它在第 N 个文件处抛异常，模拟复制中途被打断。
_COPY_HOOK = None


def _sha256_file(p: Path) -> str:
    """流式计算文件 SHA256（大文件也不吃内存）。"""
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            h.update(chunk)
    return h.hexdigest()


def _norm_sha(p: Path) -> str:
    """规范形态哈希（v6.29.4 从 apply_update 的嵌套函数提升为模块级）：
    与 make_manifest.py 生成侧完全一致——二进制取原始字节，文本 CRLF→LF + 剥 BOM。
    _verify_source_before_exec 复用同一口径（autocrlf=true 的检出上，
    原始字节哈希与 manifest 必然不符——2026-12-09 实测）。"""
    if p.suffix.lower() in {".png", ".ico", ".jpg", ".jpeg", ".webp", ".gif",
                            ".pdf", ".woff", ".woff2", ".ttf"}:
        return _sha256_file(p)
    h = hashlib.sha256()
    first = True
    tail = b""
    with open(p, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 16), b""):
            if first:
                first = False
                if chunk.startswith(b"\xef\xbb\xbf"):
                    chunk = chunk[3:]
            chunk = tail + chunk
            tail = chunk[-1:] if chunk.endswith(b"\r") else b""
            if tail:
                chunk = chunk[:-1]
            h.update(chunk.replace(b"\r\n", b"\n"))
    if tail:
        h.update(tail.replace(b"\r\n", b"\n"))
    return h.hexdigest()


def _is_runtime_junk(rel: str, name: str) -> bool:
    """运行期产物/缓存元数据：不参与部署、校验与「多余文件」归档判定。"""
    parts = Path(rel).parts
    if "__pycache__" in parts or ".git" in parts:
        return True
    return (name.endswith((".tmp", ".pyc", ".pyo", ".lock", ".corrupt"))
            or name in (".lingshu-source", ".lingshu-sha"))


def _rollback_from_backup(backup: Path, dst_dir: Path) -> None:
    """从备份完整回滚：把备份里的 previous 整树复制回目标目录。

    用复制而不是 _atomic_replace_dir（后者会把备份源目录 rename 走，回滚成功
    就没了退路——回滚本身也可能中途失败，必须保留备份）。回滚后再失败就抛出，
    绝不静默吞掉：宁可见到报错也不能留下半新半旧还假装成功。
    """
    prev = backup / "previous"
    if not prev.is_dir():
        return
    _rmtree_force(dst_dir)
    shutil.copytree(prev, dst_dir)


def apply_update(src_dir: Path, dst_dir: Path,
                 extra_files: dict | None = None) -> Path:
    """技能更新原子化 staging 部署：SHA256 校验 → 全量备份 → 原子替换 → 回滚兜底
    → 多余文件归档。

    流程（任一步失败都不允许出现半新半旧状态）：
    1. 把源目录清单内的文件完整复制到同卷 staging 目录，逐文件算 SHA256；
       源目录带 manifest.json 时，清单就是发布范围（未列入的文件不部署），
       且 staging 里的每个文件哈希必须与清单一致，有一处不符整个更新立即失败
       （什么都不动）。
    2. 部署前对目标目录做时间戳命名的全量备份：
       <dst 同级>/_lingshu-backups/apply-YYYYmmdd-HHMMSS/previous/
    3. _atomic_replace_dir 原子替换；替换抛出任何异常都从备份完整回滚。
    4. 部署完成后对比「staging 清单 vs 目标目录实际文件」：清单外文件移动到
       备份目录的 removed/ 子路径（只移动不删除），保证本地与清单严格一致。
    extra_files：额外注入的文本文件（rel 路径 → 内容），如区块化合并后的 AGENTS.md。
    返回目标目录 SKILL.md 路径；失败抛异常。
    """
    src_dir, dst_dir = Path(src_dir), Path(dst_dir)
    if not (src_dir / "SKILL.md").is_file():
        raise KeyError(f"更新源缺少 SKILL.md：{src_dir}")
    ts = time.strftime("%Y%m%d-%H%M%S")
    backup_root = dst_dir.parent / "_lingshu-backups"
    backup = backup_root / f"apply-{ts}"
    staging = dst_dir.parent / f"{dst_dir.name}.apply-staging-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True)
    # 源目录若带 manifest.json（发布时由 make_manifest.py 生成），取文件级哈希做校验基准
    src_manifest = None
    mf = src_dir / "manifest.json"
    if mf.is_file():
        # LS-033（v5.57）：清单存在但损坏/为空必须 **fail-closed**。
        # 旧实现把解析异常吞成 src_manifest=None，而 None 会让后面的
        # 「清单即发布范围」过滤（1649）和 SHA256 门禁（1664）**整段跳过**，
        # 于是损坏的清单反而变成"无校验、全量部署"——安全语义完全反了。
        try:
            _mf_doc = _g('_read_json')(mf)
        except (OSError, ValueError) as exc:
            raise ValueError(
                f"manifest.json 无法解析（已终止，目标目录未做任何改动）：{exc}") from exc
        if not isinstance(_mf_doc, dict):
            raise ValueError("manifest.json 顶层不是对象（已终止，目标目录未做任何改动）")
        _mf_files = _mf_doc.get("files")
        if not isinstance(_mf_files, dict) or not _mf_files:
            raise ValueError(
                "manifest.json 缺失 files 或为空（已终止，目标目录未做任何改动）——"
                "空清单会放行任意文件部署，必须 fail-closed")
        src_manifest = _mf_files
    staged: dict[str, str] = {}   # 相对路径 → staging 里实际文件的 SHA256
    try:
        for item in src_dir.rglob("*"):
            if not item.is_file():
                continue
            rel = item.relative_to(src_dir).as_posix()
            if _is_runtime_junk(rel, item.name) or rel == "manifest.json":
                continue
            # 清单即发布范围：源带 manifest.json 时只部署清单内的文件。
            # 测试脚本 / AstrBot 宿主插件等已被 make_manifest.py 排除，不会装进
            # 用户机器；插件目录（cordis-plugin/）在清单里，随技能一起更新。
            if src_manifest and rel not in src_manifest:
                continue
            target = staging / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            if _COPY_HOOK is not None:
                _COPY_HOOK(item, target, len(staged))
            else:
                shutil.copy2(item, target)
            staged[rel] = _sha256_file(target)
        for rel, text in (extra_files or {}).items():
            target = staging / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
            staged[rel] = _sha256_file(target)
        # SHA256 门禁：清单里有哈希的文件必须逐一匹配，不符即整体失败
        if src_manifest:
            # LS-130（v5.57）：**清单列了但 staging 里没有** → 立即终止。
            # 旧实现只遍历 staged 去核对哈希，清单里"根本不存在于源目录"的文件
            # 被静默跳过：于是「清单说有 113 个文件、实际只部署 100 个」也能成功，
            # 而第 3 步会用 staging 镜像覆盖目标目录 → **目标里那 13 个好文件被删掉**。
            # 这里先做集合比对，缺任何一项就整体失败、目标目录一动不动。
            _missing = [r for r in src_manifest if r not in staged
                        and not _is_runtime_junk(r, r.rsplit("/", 1)[-1])]
            if _missing:
                raise ValueError(
                    "清单列出但源目录缺失（已终止，目标目录未做任何改动）："
                    + ", ".join(sorted(_missing)[:8])
                    + (f" 等 {len(_missing)} 个" if len(_missing) > 8 else ""))
            def _norm_sha_local(p: Path) -> str:
                # v6.29.4：实现提升到模块级 _norm_sha（_verify_source_before_exec 也要用）；
                # 这里保留局部别名以免改动下方比对逻辑。
                return _norm_sha(p)
            bad = []
            for r, sha in staged.items():
                if r not in src_manifest:
                    continue
                expect = str(src_manifest[r].get("sha256", "")).lower()
                if expect == sha.lower():
                    continue
                if expect == _norm_sha(staging / r).lower():
                    continue
                bad.append(r)
            if bad:
                raise ValueError("SHA256 校验失败（已终止，目标目录未做任何改动）："
                                 + ", ".join(bad[:5]))
        # 全量备份（目标已存在时才需要回滚退路）
        backup.mkdir(parents=True, exist_ok=True)
        if dst_dir.exists():
            shutil.copytree(dst_dir, backup / "previous")
        try:
            _atomic_replace_dir(staging, dst_dir)
        except BaseException:
            _rollback_from_backup(backup, dst_dir)
            raise
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    shutil.rmtree(staging, ignore_errors=True)   # staging 已被 rename 走，清理是兜底
    # 多余文件归档：目标目录里不在本次清单内的文件 → 备份目录 removed/（只移动不删除）。
    # 注意 _atomic_replace_dir 是整目录镜像（旧目录整体挪走后删除），所以清单外文件
    # 要从备份的 previous/ 里捞出来归档——旧目录本体在替换后已被清掉。
    removed_dir = backup / "removed"
    removed: list[str] = []
    prev = backup / "previous"
    if prev.is_dir():
        for f in prev.rglob("*"):
            if not f.is_file():
                continue
            rel = f.relative_to(prev).as_posix()
            if rel in staged or _is_runtime_junk(rel, f.name):
                continue
            dest = removed_dir / rel
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(f), str(dest))
                removed.append(rel)
            except OSError:
                pass   # 被占用移不动：留在备份里，不影响本次部署有效性
    result = dst_dir / "SKILL.md"
    try:
        (backup / "apply-report.json").write_text(json.dumps({
            "ts": ts, "src": str(src_dir), "dst": str(dst_dir),
            "files": len(staged), "removed": removed,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    except (OSError, ValueError):
        pass
    return result


def _mark_source(cache: Path, source: str) -> None:
    """把远程缓存的实际来源写进标记文件，命中缓存时回读，来源显示不失真。"""
    try:
        (cache / "extracted" / ".lingshu-source").write_text(source, encoding="utf-8")
    except OSError:
        pass


def _cached_source(cache: Path) -> str:
    try:
        return (cache / "extracted" / ".lingshu-source").read_text(
            encoding="utf-8").strip() or "gitee"
    except OSError:
        return "gitee"


def _cached_sha(cache: Path) -> str:
    try:
        return (cache / "extracted" / ".lingshu-sha").read_text(
            encoding="utf-8").strip()
    except OSError:
        return ""


def _remote_head_info(api_base: str, branch: str, host: str) -> tuple[str, str]:
    """拿远端分支最新 commit 的 (SHA, 提交时间 ISO8601)（1 次轻量请求）。

    用途：① 检查更新时先比 SHA——远端没新提交就直接用缓存（秒回）；② 双远端
    互为镜像时按提交时间挑新的那个拉。时间拿不到时返回空串（调用方按优先级
    兜底）。失败返回 ("", "")（调用方退回原慢路径）。
    """
    try:
        info = _remote_api(f"{api_base}/branches/{branch}", host)
        c = info.get("commit") or {}
        sha = str(c.get("sha") or "")
        # Gitee v5 与 GitHub API 的分支接口都返回 commit.commit.author.date
        date = str((((c.get("commit") or {}).get("author")) or {}).get("date") or "")
        return sha, date
    except Exception:
        return "", ""


def _remote_head_sha(api_base: str, branch: str, host: str) -> str:
    """拿远端分支最新 commit SHA（_remote_head_info 的 SHA-only 便捷封装）。"""
    return _remote_head_info(api_base, branch, host)[0]


def _fetch_tree_source(api_base: str, branch: str, label: str, host: str,
                       expected_sha: str = "") -> Path:
    """从指定 REST 接口拉取分支全部文件到临时缓存目录，返回含 SKILL.md 的根。

    先取仓库目录树（recursive=1），再逐个取文本文件内容（base64 解码）。仓库
    规模小（几十个文件），总量可控。失败抛异常由调用方降级。
    expected_sha 非空时写入 .lingshu-sha 标记，供下次秒级缓存命中。
    """
    import base64
    import urllib.parse as _urlparse   # v6.28.5：按需导入，URL 编码用
    cache = _remote_cache_dir()
    cache.mkdir(parents=True, exist_ok=True)
    # staging 路径带进程唯一后缀：_remote_lock 只是线程锁，跨不了进程。两个
    # 面板进程同时检查更新会同时 rmtree/mkdir 同一个固定 staging 互相踩踏；
    # 改为每次新建、用完即删，避免跨进程互斥的复杂度。
    staging = cache / f"staging-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    staging.mkdir(parents=True)
    try:
        tree = _remote_api(f"{api_base}/git/trees/{branch}?recursive=1", host)
        entries = tree.get("tree") or []
        if not entries:
            raise RuntimeError(f"{label} 目录树为空")
        # 遍历树中所有文件条目（跳过目录），逐个取 base64 内容解码落盘
        for item in entries:
            if item.get("type") != "blob":
                continue
            rel = str(item.get("path") or "")
            if not rel:
                continue
            resp = _remote_api(f"{api_base}/contents/{_urlparse.quote(rel)}?ref={branch}", host)
            content = str(resp.get("content") or "")
            if not resp.get("encoding") == "base64" or not content:
                raise RuntimeError(f"{label} 文件内容异常：{rel}")
            data = base64.b64decode(content)
            dest = (staging / rel).resolve()
            # 防路径穿越：resolve 后必须仍在 staging 内
            if not str(dest).startswith(str(staging.resolve())):
                raise RuntimeError(f"{label} 树含非法路径条目：{rel}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        if not (staging / "SKILL.md").is_file():
            raise RuntimeError(f"{label} 拉取完成后找不到 SKILL.md")
        if expected_sha:
            (staging / ".lingshu-sha").write_text(expected_sha, encoding="utf-8")
        # 全部校验通过后才替换正式缓存（防止半截拉取被当成有效缓存复用）
        _atomic_replace_dir(staging, cache / "extracted")
        _mark_source(cache, host)
        return cache / "extracted"
    finally:
        # 用完即删自己的 staging（成功时已被 rename 走，exist_errors 兜底）
        shutil.rmtree(staging, ignore_errors=True)


# 远程拉取串行化：面板多线程同时点「检查更新/更新」时，两个线程会同时
# rmtree / mkdir / rename 同一个缓存目录互相踩踏，这里用模块级锁整体串行。
_remote_lock = threading.Lock()


def _lingshu_remote_source(force: bool = False) -> tuple[Path | None, str, str]:
    """获取远程源目录：先 Gitee，失败再 GitHub。返回 (路径, 来源, 错误说明)。

    成功时路径非 None，来源为 "gitee" 或 "github"，错误说明为空；两个远端都
    失败时路径为 None（调用方降级），错误说明是给用户看的可读信息。复用缓存
    目录里已拉取的源（10 分钟内有效，force=True 强制重新拉取——点「更新」
    时用，确保拿到最新代码）。缓存有效性以是否解压出 SKILL.md 为准；实际
    来源记录在 .lingshu-source 标记文件里。整个拉取过程持锁串行防互踩。
    """
    with _remote_lock:
        return _lingshu_remote_source_locked(force)


# 各链路失败时附带一行 token 设置建议（命中匿名风控/限流时用户可自救）
_TOKEN_HINT = "（提示：设置 GITEE_TOKEN / GITHUB_TOKEN 环境变量可绕过匿名风控与限流）"


def _remote_order() -> list[tuple[str, str, str]]:
    """探测两个远端的 head (SHA, 提交时间)，返回本次拉取顺序。

    Gitee 与 GitHub 互为镜像，但镜像同步可能有先后：按 commit 提交时间降序
    排（新的先拉，拉到谁就是谁）；某远端不可达或拿不到时间时，按原有固定
    优先级（Gitee → GitHub）兜底，行为不变。
    """
    probes = [("gitee", GITEE_API_BASE, GITEE_BRANCH, 0),
              ("github", GITHUB_API_BASE, GITHUB_BRANCH, 1)]
    ranked: list[tuple[str, str, str, float, int]] = []
    for host, base, branch, fallback in probes:
        sha, date = _remote_head_info(base, branch, host)
        ts: float | None = None
        if date:
            try:
                from datetime import datetime as _dt
                ts = _dt.fromisoformat(date.replace("Z", "+00:00")).timestamp()
            except ValueError:
                ts = None
        ranked.append((host, base, branch, ts if ts is not None else float("-inf"), fallback))
    # 时间新的在前；都拿不到时间（-inf）时保持原优先级（fallback 序稳定）
    ranked.sort(key=lambda t: (-t[3], t[4]))
    return [(host, base, branch) for host, base, branch, _ts, _fb in ranked]


def _try_remote_chain(expected_mark: bool = True) -> str:
    """走一遍完整拉取链路：双远端按"谁最新先拉谁"排序（默认 Gitee → GitHub），
    每个远端依次试 API → zip 归档 → git。

    成功直接返回源目录（内部 return）；全部失败返回空串对应的错误汇总文本。
    expected_mark=False（整体重试轮）时不写 SHA 标记，防止把重试轮拉到的
    内容误标成另一个 commit。
    git 协议兜底：REST API/zip 被匿名风控限流时，git smart-http 不限流，
    是最可靠的后备方案。
    """
    clones = {
        "gitee": "https://gitee.com/htmcwy_0/lingshu-skill.git",
        "github": f"https://github.com/{GITHUB_REPO}.git",
    }
    zips = {"gitee": _fetch_gitee_zip_source}
    labels = {"gitee": "Gitee", "github": "GitHub"}
    errs: list[str] = []
    order = _remote_order() if expected_mark else [(h, b, br) for h, b, br in
        (("gitee", GITEE_API_BASE, GITEE_BRANCH), ("github", GITHUB_API_BASE, GITHUB_BRANCH))]
    for host, base, branch in order:
        try:
            head_sha = _remote_head_sha(base, branch, host) if expected_mark else ""
            _fetch_tree_source(base, branch, labels[host], host, expected_sha=head_sha)
            return ""
        except Exception as e:
            errs.append(f"{labels[host]} 拉取失败：{e}{_TOKEN_HINT}")
        if host in zips:
            try:
                zips[host]()
                return ""
            except Exception as e:
                errs.append(f"{labels[host]} 归档兜底失败：{e}{_TOKEN_HINT}")
        try:
            _fetch_git_source(clones[host], branch, host)
            return ""
        except Exception as e:
            errs.append(f"{labels[host]} git 兜底失败：{e}")
    return "；".join(errs)


def _lingshu_remote_source_locked(force: bool) -> tuple[Path | None, str, str]:
    cache = _remote_cache_dir()
    cached = cache / "extracted"
    # SHA 快路径：远端最新 commit SHA 与缓存标记一致 ⇒ 远端没新提交，缓存必为
    # 最新，直接复用（1 次轻量请求秒回，跳过几十次逐文件下载）。仅非 force 且
    # 缓存完整时走；SHA 探测失败/拿不到标记则退回原 TTL 逻辑。
    if (cached / "SKILL.md").is_file() and not force:
        cached_sha = _cached_sha(cache)
        if cached_sha:
            for base, branch, host in ((GITEE_API_BASE, GITEE_BRANCH, "gitee"),
                                       (GITHUB_API_BASE, GITHUB_BRANCH, "github")):
                head = _remote_head_sha(base, branch, host)
                if not head:
                    continue  # 这个远端不可达，试下一个
                if head.startswith(cached_sha) or cached_sha.startswith(head):
                    return cached, _cached_source(cache), ""
                break  # 远端可达但 SHA 不同 ⇒ 真有新提交，走完整拉取
    if (cached / "SKILL.md").is_file() and not force:
        # 缓存时效：超期则视为失效，重新走一遍拉取链路（重拉失败会降级报错，
        # 但此时旧缓存还在——用旧缓存兜底而不是直接报"已最新"）。
        try:
            fresh = time.time() - cached.stat().st_mtime < REMOTE_CACHE_TTL
        except OSError:
            fresh = True
        if fresh:
            return cached, _cached_source(cache), ""
    err = ""
    # Gitee：API → zip 归档兜底（浏览器 UA）；再 GitHub。中间某一路失败但后续
    # 成功时静默（不打印失败日志），只有全部链路都失败才输出汇总错误。
    # 拉取前先探一次 head SHA，成功后写进缓存标记（供下次 SHA 快路径命中）。
    for attempt in range(2):
        err = _try_remote_chain(expected_mark=attempt == 0)
        if err == "":
            break
        # 全链路失败且不是最后一次：等 2 秒整体重试一遍（IncompleteRead/风控
        # 间歇抖动，重试常能过）。最后一次失败不再白等 2 秒。
        if attempt < 1:
            time.sleep(2.0)
    if err == "" and (cached / "SKILL.md").is_file():
        # 拉取成功：返回刚写入缓存的最新源
        return cached, _cached_source(cache), ""
    # 全链路失败：如果还有一份旧缓存（哪怕已超期），宁可用旧缓存也别硬报错。
    if (cached / "SKILL.md").is_file():
        print(f"[lingshu] 远程拉取失败，复用上次缓存的旧源（可能不是最新）。{err}",
              file=sys.stderr)
        # 把真实错误带回调用方：手动检查时前端能显示"为什么拉不到"（风控/限流），
        # 而不是笼统说"远程源不可用"。
        return cached, _cached_source(cache), err
    print(f"[lingshu] 远程拉取失败（Gitee 与 GitHub 均不可达），降级为本地副本源。{err}",
          file=sys.stderr)
    return None, "none", err


def _npm_meta_cache_path() -> Path:
    return _brain().HOME / "npm-meta.json"


def npm_latest(force: bool = False, timeout: int = 20, retries: int = 1) -> dict:
    """查 npm 上 lingshu-skill 的最新版本（只读，带缓存）。

    返回 {ok, version, tarball, shasum, unpacked, fetched_at} 或 {ok: False, error}。

    2026-11-25 加：
    - 限流重试（403/429 时 sleep 2s 重试 1 次）——npm registry 对匿名请求 1h 60 次，
      面板启动时后台 force_pull 写缓存 + 浏览器刷新 auto 读缓存，偶发撞限额是常态；
      重试一次能把"偶发 403"变成"真 403 才失败"，用户感知好一截。
    - User-Agent 带版本号 + 仓库地址——npm 能统计真实下载来源。
    """
    # v6.28.5：urllib.request 改为函数内按需导入（只在真发网络请求时才需要）
    import urllib.request

    cache_p = _npm_meta_cache_path()
    if not force:
        try:
            c = json.loads(cache_p.read_text(encoding="utf-8"))
            if isinstance(c, dict) and time.time() - float(c.get("fetched_at") or 0) < NPM_META_TTL:
                return {**c, "cached": True}
        except (OSError, ValueError, TypeError):
            pass
    url = f"{NPM_REGISTRY}/{NPM_PACKAGE}/latest"
    _ua = "lingshu-skill/5.13 (+https://github.com/Q2667671398/lingshu-skill)"
    last_err = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": _ua,
                "Accept": "application/json",
            })
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            dist = data.get("dist") or {}
            out = {"ok": True, "version": str(data.get("version") or ""),
                   "tarball": str(dist.get("tarball") or ""),
                   "shasum": str(dist.get("shasum") or ""),
                   "unpacked": int(dist.get("unpackedSize") or 0),
                   "fetched_at": int(time.time())}
            if not out["version"] or not out["tarball"]:
                return {"ok": False, "error": "npm 返回的版本信息不完整"}
            try:
                cache_p.parent.mkdir(parents=True, exist_ok=True)
                cache_p.write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
            return out
        except urllib.error.HTTPError as exc:  # noqa: F821
            last_err = f"HTTP {exc.code}: {exc.reason}"
            if exc.code in (403, 429, 502, 503) and attempt < retries:
                time.sleep(2)
                continue
            return {"ok": False, "error": last_err}
        except Exception as exc:  # noqa: BLE001
            last_err = f"{type(exc).__name__}: {exc}"
            if attempt < retries and any(k in last_err for k in ("URLError", "timed out", "Connection", "getaddrinfo")):
                time.sleep(2)
                continue
            return {"ok": False, "error": last_err}
    return {"ok": False, "error": last_err or "未知错误"}


def _safe_extract_tgz(tgz_path: Path, dest: Path) -> Path:
    """解包 npm tarball，只取 package/ 下的内容，且**逐条防路径穿越**。"""
    # v6.28.5：tarfile 改为函数内按需导入（模块顶层导入要多花 ~3ms 且大部分命令用不到）
    import tarfile

    dest.mkdir(parents=True, exist_ok=True)
    root = None
    with tarfile.open(tgz_path, "r:gz") as tf:
        for m in tf.getmembers():
            name = m.name.replace("\\", "/")
            if m.issym() or m.islnk():
                continue                      # 链接一律跳过（可指向包外）
            if name.startswith("/") or ".." in Path(name).parts:
                raise KeyError(f"npm 包内有可疑路径，已中止：{name}")
            if not (name == "package" or name.startswith("package/")):
                continue                      # 只解 package/ 前缀
            rel = name[len("package"):].lstrip("/")
            if not rel:
                continue
            target = dest / rel
            if m.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            if not m.isfile():
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            f = tf.extractfile(m)
            if f is None:
                continue
            with open(target, "wb") as out:
                shutil.copyfileobj(f, out)
            if root is None:
                root = dest
    return root or dest


def _lingshu_npm_source(force: bool = False) -> tuple[Path, str]:
    """下载并解出 npm 版灵枢，返回 (源目录, "npm")；失败抛 KeyError 带原因。

    2026-11-25：
    - tarball 下载加 1 次重试（网络抖动时 sleep 2s 重连）——大 tarball 下载中途断连
      是常见情况，重试一次能把"偶发网络抖动"变成"真失败才抛"；
    - User-Agent 与 npm_latest 统一（带版本号 + 仓库地址）。
    """
    # v6.28.5：urllib.request 改为函数内按需导入（只在真要下载 tarball 时才需要）
    import urllib.request

    meta = npm_latest(force=force)
    if not meta.get("ok"):
        raise KeyError(f"npm 版本查询失败：{meta.get('error')}")
    ver = str(meta["version"])
    dest = _brain().HOME / "sources" / f"npm-{NPM_PACKAGE}-{ver}"
    if (dest / "SKILL.md").is_file():
        return dest, "npm"                   # 已经下过这个版本，直接复用
    tmp_dir = dest.parent / f".npm-tmp-{ver}-{uuid.uuid4().hex[:8]}"
    tgz = tmp_dir.with_suffix(".tgz")
    _ua = "lingshu-skill/5.13 (+https://github.com/Q2667671398/lingshu-skill)"
    _last_err = None
    for _attempt in range(2):  # 1 次初始 + 1 次重试
        try:
            tmp_dir.parent.mkdir(parents=True, exist_ok=True)
            req = urllib.request.Request(meta["tarball"],
                                         headers={"User-Agent": _ua})
            h = hashlib.sha1()
            got = 0
            with urllib.request.urlopen(req, timeout=60) as r, open(tgz, "wb") as out:
                while True:
                    chunk = r.read(256 * 1024)
                    if not chunk:
                        break
                    got += len(chunk)
                    if got > NPM_MAX_BYTES:
                        raise KeyError(f"npm 包体超过上限（>{NPM_MAX_BYTES // (1024 * 1024)}MB），已中止")
                    h.update(chunk)
                    out.write(chunk)
            want = str(meta.get("shasum") or "")
            if want and h.hexdigest() != want:
                raise KeyError(f"npm 包校验失败（sha1 不符）：期望 {want[:12]}…，实得 {h.hexdigest()[:12]}…")
            _safe_extract_tgz(tgz, tmp_dir)
            if not (tmp_dir / "SKILL.md").is_file():
                raise KeyError("npm 包里没有 SKILL.md，可能不是灵枢技能包")
            break                               # 成功 → 跳出重试
        except (KeyError, OSError) as exc:
            # KeyError 是路径穿越 / 包体太大 / sha1 不符 / SKILL.md 缺失——这些是"包本身有问题"，
            # 重试没用，直接 re-raise 给 install_skill 让它抛异常。
            raise
        except Exception as exc:  # noqa: BLE001 — 网络抖动 / 超时 / 断连
            _last_err = f"{type(exc).__name__}: {exc}"
            if _attempt == 0:
                time.sleep(2)
                # 重试前先删掉半截 tarball（否则会走校验失败而不是重新下载）
                try: tgz.unlink(missing_ok=True)
                except OSError: pass
            else:
                raise KeyError(f"npm 包下载失败：{_last_err}")
    # 成功跳出循环后：把 tmp_dir 重命名为正式 dest、清理临时文件。
    # 这段在 for 循环外——不管循环里重试了几次，最后一次成功后统一走。
    if dest.exists():
        shutil.rmtree(dest, ignore_errors=True)
    tmp_dir.rename(dest)
    try:
        _brain().log_event("update", f"已从 npm 下载灵枢 v{ver}（{got // 1024} KB，sha1 校验通过）")
    except Exception as _e:
        _g('log_event')("growth", f"静默异常: {_e}", level="warn")  # LS3-OBS
        pass
    # 清理临时 tgz（已解包完成，留着占地）
    try: tgz.unlink()
    except OSError: pass
    return dest, "npm"


def _update_check_live(name: str = "lingshu", force_pull: bool = False) -> dict:
    """检查本地源与全局已装副本的差异，返回「更新了什么」明细。

    面板「检查更新」用：installed=False 表示没装过；outdated=False 表示已是最新；
    outdated=True 时 changed/added/removed 三个列表说明源里相对全局副本动了哪些文件。
    """
    # 更新源统一走 resolve_source（dev → remote → installed 单一入口）。
    # 面板跑在全局副本里时自身目录==已装目录，resolve_source 会转去拉远程源；
    # 远程全链路失败时降级为"源即副本"（显示已最新），不崩溃。
    src_md = None
    src_md_exists = False
    try:
        src_dir, out_src = resolve_source(name, force_pull=force_pull)
        src_md_exists = (src_dir / "SKILL.md").is_file()
        err = None if out_src != "installed" else "远程拉取失败，降级为已装副本源"
    except KeyError as e:
        err = str(e)
        src_dir = None
        out_src = "none"
        src_md_exists = False
    except ValueError:
        return {"name": name, "installed": False, "outdated": False}
    if not src_md_exists:
        if out_src == "none":
            # 远程源都拿不到：源就是已装副本本身，没有可比的"新版本"。
            # 不能拿副本目录自己比自己——副本一旦有残缺文件会误报 outdated: true
            # + 全量 changed/removed（朋友机器换盘符场景坐实过）。
            try:
                installed_dir = _find_installed(_g('_require_slug')(name))
                meta, _ = _g('parse_frontmatter')(
                    (installed_dir / "SKILL.md").read_text(encoding="utf-8"))
            except (OSError, ValueError, KeyError):
                meta = {}
                installed_dir = Path()
            return {"name": name, "installed": True, "outdated": False, "source": "none",
                    "error": err, "stale_source": False,
                    "version": _g('_ver')(meta.get("version", 1)),
                    "source_version": _g('_ver')(meta.get("version", 1)),
                    "installed_version": _g('_ver')(meta.get("version", 1)),
                    "checked_at": int(time.time()), "cached_at": 0,
                    "global_path": str(installed_dir)}
        return {"name": name, "installed": False, "outdated": False}
    src_md = src_dir / "SKILL.md"
    try:
        meta, _ = _g('parse_frontmatter')(src_md.read_text(encoding="utf-8"))
    except OSError:
        meta = {}
    try:
        installed_dir = _find_installed(_g('_require_slug')(name))
    except (ValueError, KeyError):
        installed_dir = Path()
    if not (installed_dir / "SKILL.md").exists():
        # 没装全局副本。若源是**本地开发仓库**（dev），"仓库 vs 空"毫无意义——
        # 这时和 **npm** 最新版比，更新按钮才有内容可给（否则永远"已是最新"）。
        _dev_ver = _g('_ver')(meta.get("version", 1))
        _base = {"name": name, "installed": False, "outdated": False,
                 "stale_source": False,
                 "version": _dev_ver, "source_version": _dev_ver,
                 "installed_version": "",
                 "checked_at": int(time.time()), "cached_at": 0,
                 "global_path": str(installed_dir)}
        if out_src == "dev":
            _base["source"] = "dev"
            _base["dev_repo"] = True
            try:
                _nm = npm_latest(force=force_pull)
            except Exception as exc:  # noqa: BLE001
                _nm = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if _nm.get("ok"):
                _nm_ver = str(_nm.get("version") or "")
                _base["npm"] = {"version": _nm_ver, "unpacked": _nm.get("unpacked")}
                try:
                    # 必须补零到三段再比：5.11 与 5.11.0 是同一版本，
                    # 但 (5,11,0) > (5,11) 为 True，会误报"有更新"。
                    _dv = tuple(([int(x) for x in str(_dev_ver).split(".")] + [0, 0, 0])[:3])
                    _nv = tuple(([int(x) for x in _nm_ver.split(".")] + [0, 0, 0])[:3])
                except (TypeError, ValueError):
                    _dv = _nv = None
                if _dv is not None and _nv is not None and _nv > _dv:
                    # 仓库比 npm 旧：提示可装 npm 上的新版
                    _base.update({"outdated": True, "source": "npm",
                                  "installed_version": _dev_ver,
                                  "source_version": _nm_ver, "version": _nm_ver})
            else:
                _base["npm_error"] = _nm.get("error") or "npm 版本查询失败"
        return _base

    src_sig = _diff_signature(src_dir)
    dst_sig = _diff_signature(installed_dir)
    # 已装版本：读全局副本 SKILL.md 的 frontmatter（对比基准，决定 changelog 截到哪）
    try:
        inst_meta, _ = _g('parse_frontmatter')((installed_dir / "SKILL.md").read_text(encoding="utf-8"))
    except OSError:
        inst_meta = {}
    # 双保险 2.0：纯 mtime 抖动（同名同大小）必须版本号真变了才算过期；
    # 副本残缺/关键文件内容变化（_real_drift）平时也不依赖版本号——
    # 但语义化版本解析成功且相等（src_v == inst_v）时以版本号闸门为准：
    # 同版本就是没有新版本。否则会出现「v2.87 → v2.87 还报有更新」的怪弹窗
    # （面板标题两个版本号一样，内容差异却让 outdated=true）。
    def _ver_tuple(v) -> tuple | None:
        """版本号 → **定长三段**元组。

        必须补零到三段：`"5.11"` 与 `"5.11.0"` 是同一个版本，但 Python 元组比较里
        (5, 11, 0) > (5, 11) 为 True——曾导致「仓库 5.11 / npm 5.11.0」误报有更新。
        """
        try:
            parts = [int(x) for x in str(v).strip().split(".")]
        except (TypeError, ValueError):
            return None
        if not parts:
            return None
        parts = (parts + [0, 0, 0])[:3]
        return tuple(parts)
    src_v, inst_v = _ver_tuple(meta.get("version", 1)), _ver_tuple(inst_meta.get("version", 1))
    same_version = (src_v is not None and inst_v is not None and src_v == inst_v)
    outdated = bool(src_sig != dst_sig) and not same_version and (
        _real_drift(src_sig, dst_sig)
        or _g('_ver')(meta.get("version", 1)) != _g('_ver')(inst_meta.get("version", 1)))
    # 版本守门：远程拉取全链路失败时会复用旧缓存兜底，那份缓存可能比已装版本还旧
    # （缓存停留在 v2.16、已装已升到 v2.18）。此时绝不能报 outdated——点了"更新"
    # 会把旧代码镜像同步回去，造成真倒退。版本号解析不出（非语义化）时保守放行，
    # 交给内容差异判断。
    stale_source = False
    # 严格小于才算"倒退"：版本相等只是"没有新版本"，不能报 stale_source
    # （否则本地源正常、缓存与已装同版本时也会误报远程不可用）。
    if outdated and src_v is not None and inst_v is not None and src_v < inst_v:
        outdated = False
        stale_source = True
    # 改进清单 #3：源版本严格大于已装版本 ⇒ 一律 outdated（不再受签名/漂移启发式
    # 干扰）。以前"installed 2.91 / source 2.94 却 outdated:false"就是因为
    # _real_drift 没抓到差异、判定被两道启发式闸门拦掉了。
    if src_v is not None and inst_v is not None and src_v > inst_v:
        outdated = True
    if stale_source and out_src in ("gitee", "github") and not force_pull:
        # 缓存源比已装还旧：说明刚才拉取全链路失败、复用的旧缓存。静默再 force
        # 拉一次（内部有整体重试），拿到真源就正常对比；仍失败才报 stale。
        remote, source, err2 = _lingshu_remote_source(force=True)
        if remote is not None:
            src_dir = remote
            out_src = source
            stale_source = False
            try:
                meta, _ = _g('parse_frontmatter')((src_dir / "SKILL.md").read_text(encoding="utf-8"))
            except OSError:
                meta = {}
            src_sig = _diff_signature(src_dir)
            src_v = _ver_tuple(meta.get("version", 1))
            outdated = bool(src_sig != dst_sig) and not (
                src_v is not None and inst_v is not None and src_v == inst_v) and (
                _real_drift(src_sig, dst_sig)
                or _g('_ver')(meta.get("version", 1)) != _g('_ver')(inst_meta.get("version", 1)))
            if outdated and src_v is not None and src_v < inst_v:
                outdated = False
                stale_source = True
    # 远程源的「文件写入本机缓存」时刻：手动 force 拉取后≈当前时间；远程拉取失败
    # 复用旧缓存时，它才是真实的缓存年龄。面板据此显示「远程缓存 v2.36（12 分钟前）」，
    # 避免用户把旧缓存版本误读成"有新版可装"。
    cached_at = 0
    if out_src in ("gitee", "github"):
        try:
            cached_at = int((src_dir / "SKILL.md").stat().st_mtime)
        except OSError:
            cached_at = 0
    # —— dev 模式：仓库即源，没有"已装副本"可比。这时和 **npm** 比才有意义，
    #    否则从仓库直接跑面板的人会看到一个永远"已是最新"的死按钮。
    dev_npm = None
    dev_npm_error = None
    if out_src == "dev" and src_v is not None:
        try:
            _nm = npm_latest(force=force_pull)
        except Exception as exc:  # noqa: BLE001
            _nm = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        if _nm.get("ok"):
            _nm_v = _ver_tuple(_nm.get("version"))
            dev_npm = {"version": _nm.get("version"),
                       "unpacked": _nm.get("unpacked")}
            if _nm_v is not None and _nm_v > src_v:
                outdated = True
        else:
            dev_npm_error = _nm.get("error") or "npm 版本查询失败"

    out = {
        "name": name,
        "installed": True,
        "outdated": outdated,
        "stale_source": stale_source,   # 源比已装还旧（旧缓存兜底）：已忽略这次检查
        "source": out_src,   # 更新来源：local=本地开发仓库 / gitee=Gitee 远程 / none=无源降级
        # version 沿用旧名（面板兼容），语义其实是「源里的版本」；source_version 是
        # 同一值的显式命名——排查「说有新版却装不上」时，绝不能把它当成已装版本。
        "version": _g('_ver')(meta.get("version", 1)),
        "source_version": _g('_ver')(meta.get("version", 1)),
        "installed_version": _g('_ver')(inst_meta.get("version", 1)),
        "checked_at": int(time.time()),
        "cached_at": cached_at,
        "global_path": str(installed_dir),
    }
    if dev_npm:
        # dev 模式下 npm 查询成功就必须设这两个字段——不管 npm 版本比本地新还是旧。
        out["dev_repo"] = True
        out["npm"] = dev_npm
        _nm_v = _ver_tuple(dev_npm.get("version"))
        # 只有当 npm 上的版本严格大于本地仓库版本（_nm_v > src_v）时，才算作来自 npm 的更新！
        # 若本地仓库版本比 npm 还新（如本地 5.36，npm 5.33.0），更新源是本地仓库(dev)，
        # 绝不能把 source_version 降级覆盖成 npm 上的旧版，否则会导致「v5.35 → v5.33.0」倒退更新假报警！
        if out.get("outdated") and _nm_v is not None and src_v is not None and _nm_v > src_v:
            # 仓库 vX → npm vY：明确"能装的版本在 npm 上"，别让人以为仓库自己会变
            out["source"] = "npm"
            out["installed_version"] = out["installed_version"] or out["version"]
            out["source_version"] = dev_npm.get("version") or out["source_version"]
            out["version"] = out["source_version"]
    elif dev_npm_error:
        # npm 查询失败（限流 / 网络 / npm 短暂挂掉），把原因透传给前端
        out["dev_repo"] = True
        out["npm_error"] = dev_npm_error
    if stale_source:
        detail = f"远程源不可用，缓存源版本（v{out['version']}）不比已装" \
                 f"（v{out['installed_version']}）新，已忽略这次检查，不倒退更新"
        if err:
            detail += f"。原因：{str(err).split('（提示：')[0].strip()}"
        out["error"] = detail
    if out["outdated"]:
        # 硬约束：面板更新说明只给人类可读正文，绝不把文件清单兜底显示给用户。
        # 所以 changed/added/removed 不进响应（前端兜底分支随之失效），
        # CHANGELOG 抽不到区间正文时只给一句通用文案。
        out["changelog"] = (
            _changelog_between(src_dir, out["installed_version"], out["version"])
            or "本次更新内容较多，详见 CHANGELOG.md。")
    return out


def _load_update_cache(prefer: str | None = None) -> dict | None:
    """读「检查更新」结果缓存；文件不存在/损坏返回 None。

    prefer 给了就做**来源一致性检查**：用户把 update_source 从 git 改成 npm 后，
    旧的 git 结果不能冒充新来源的已是最新，否则切了源还是看到旧结论。
    """
    try:
        if not _ucf().is_file():
            return None
        data = _g('_read_json')(_ucf())
        if not isinstance(data, dict):
            return None
        pref = str(prefer or "").strip().lower()
        if pref in ("npm", "git"):
            cached_src = str(data.get("source") or "").strip().lower()
            if cached_src and cached_src != pref:
                return None          # 来源换了：缓存作废，让调用方重新查
        return data
    except (OSError, ValueError):
        return None


def _save_update_cache(result: dict) -> None:
    """写「检查更新」结果缓存（只缓存真正查到东西的结果，只读模式跳过）。"""
    if _brain().READONLY:
        return
    if not result or result.get("source") in (None, "none"):
        return
    try:
        _ucf().parent.mkdir(parents=True, exist_ok=True)
        _brain().atomic_json(_ucf(), {"ts": int(time.time()),
                                   "source": str(result.get("source") or ""),
                                   "result": result})
    except (OSError, ValueError):
        pass


def update_check(name: str = "lingshu", force_pull: bool = False, auto: bool = False,
                 prefer: str | None = None) -> dict:
    """检查更新（带缓存）：auto=True 严格只读缓存绝不联网，force_pull=True 联网并刷新缓存。

    面板服务启动时后台用 force_pull=True 检测一次并写缓存；浏览器刷新面板
    用 auto=True（毫秒级返回，永不联网、永不阻塞页面），缓存不存在就返回
    cached=False 由前端自行降级。用户手动点「检查更新」才走 force_pull=True。
    """
    cache = _load_update_cache(prefer)
    if auto:
        if cache and isinstance(cache.get("result"), dict):
            res = dict(cache["result"])
            res["cached"] = True
            res["checked_at"] = int(cache.get("ts") or 0)
            res["dsh_copies"] = _g('dsh_lingshu_copy_state')()
            return res
        return {"cached": False, "dsh_copies": _g('dsh_lingshu_copy_state')()}
    if not force_pull and cache and isinstance(cache.get("result"), dict):
        try:
            fresh = time.time() - float(cache.get("ts") or 0) < UPDATE_CACHE_TTL
        except (TypeError, ValueError):
            fresh = False
        if fresh:
            res = dict(cache["result"])
            res["cached"] = True
            res["checked_at"] = int(cache.get("ts") or 0)
            res["dsh_copies"] = _g('dsh_lingshu_copy_state')()
            return res
    res = _update_check_live(name, force_pull=force_pull)
    _save_update_cache(res)
    res["dsh_copies"] = _g('dsh_lingshu_copy_state')()
    return res


def _changelog_between(src_dir: Path, old_ver: str, new_ver: str) -> str:
    """从源的 CHANGELOG.md 抽取 (old_ver, new_ver] 区间的更新说明（人类可读正文）。

    只保留一级版本标题（## vX.Y）到下一个一级版本标题之间的内容，去掉括号里的
    合并哈希注释行；old_ver 在源里找不到时返回 None（调用方给通用文案，不给文件清单）。
    """
    md = src_dir / "CHANGELOG.md"
    if not md.is_file():
        return None
    try:
        lines = md.read_text(encoding="utf-8").splitlines()
    except OSError:
        return None

    def _vnum(s: str) -> tuple | None:
        m = re.match(r"v?(\d+)(?:\.(\d+))?(?:\.(\d+))?", s.strip())
        return (int(m.group(1)), int(m.group(2) or 0), int(m.group(3) or 0)) if m else None

    start = _vnum(old_ver)
    end = _vnum(new_ver)
    if not end:
        return None
    out, picking = [], False
    for ln in lines:
        m = re.match(r"##\s+(v?[\d.]+)", ln)
        if m:
            v = _vnum(m.group(1))
            picking = bool(v and v > start and v <= end) if start else bool(v and v <= end)
            if picking:
                out.append(ln.split("—")[0].rstrip(" —-"))  # 标题行去掉破折号后的副标题哈希
            continue
        if picking:
            if ln.strip().startswith("（") or ln.strip().startswith("("):
                continue  # 合并哈希注释行
            out.append(ln)
    text = "\n".join(out).strip()
    return text or None


AGENTS_BLOCK_START = "<!-- lingshu:start -->"
AGENTS_BLOCK_END = "<!-- lingshu:end -->"


def _agents_rules(name: str, description: str, meta: dict, from_dir: str | None = None) -> str:
    """AGENTS.md 里由灵枢维护的规则正文（区块内部，不含标题与标记）。"""
    entry = ""
    src_dir = Path(from_dir).expanduser() if from_dir else (_g('SKILLS_DIR') / name)
    if (src_dir / "scripts").is_dir():
        scripts = sorted(p.name for p in (src_dir / "scripts").glob("*.py"))
        if scripts:
            entry = "、".join(f"`python scripts/{s}`" for s in scripts[:4])
    elif any(src_dir.glob("*.py")):
        entry = "、".join(f"`python {p.name}`" for p in sorted(src_dir.glob("*.py"))[:4])
    lines = [
        f"**何时用**：{description}",
        "",
        "**怎么用**：先读同目录 `SKILL.md`，按其中的步骤执行；有 `scripts/` 就直接调用。",
    ]
    if entry:
        lines.append(f"**入口**：{entry}")
    lines += [
        "",
        "## 上下文水位三级防线（任何对话都适用，不限于本技能话题）",
        "",
        "每轮回复前后自查水位，触发即执行（skill 目录的 `scripts/_brain().py`）：",
        "",
        "- **随时（即记即存）**：约定/承诺/情绪高点/里程碑，当时就 `remember` 或 `capture \"...\"`，不攒。",
        "- **≈60%**：`check-context --used 60` 清点本轮该记未记的，先补记。",
        "- **≈75%**：`dream --auto` 做梦整理（重放→压缩→巩固）。",
        "- **≈90%**：`capture \"原文\" --tag 逃生` 原样封存，先保命再压缩。",
        "",
        "**会话收尾（换任务/下班/水位已高）**：`check-context --handoff` 按提示填四段——"
        "状态 / 目标 / 死路及原因 / 下一步，自动写成交接笔记，下个会话开局自动带出来；"
        "别把细节硬背给新窗口。",
        "",
        "**知识要验证**：`knowledge verify <id> [--note 验证方式]` 记一次验证，证据等级"
        " E0→E4 只升不降（E4 封顶），验证过的结论检索时优先；发现某条知识是错的，"
        "直接改或废弃它，别让幻觉结论躺在库里。",
        "",
        "**AI 记忆与用户事实冲突**：这类新记忆会带「待裁决」标记（不静默覆盖旧说法），"
        "用户确认后才取代、废弃则旧说法继续有效——见到待审核列表里有冲突来源的条目，"
        "提醒用户裁决，别假装没看见。",
        "",
        "这条纪律在**所有宿主软件里都必须遵守**——记忆不记就会随窗口滚走，滚走的不会回来。",
        "",
        f"**来源**：{meta.get('origin', '灵枢')}　**版本**：{meta.get('version', 1)}",
    ]
    return "\n".join(lines)


def _agents_md(name: str, description: str, meta: dict, from_dir: str | None = None) -> str:
    """给全局技能生成 AGENTS.md：DSH/DeepSeek 生态的常驻入口。
    只写「何时用 / 怎么调 / 在哪」，不复制 SKILL.md 正文。
    生成内容用 <!-- lingshu:start/end --> 区块包裹：更新时只替换这个区块，
    区块之外的用户手写内容（如 DSH 只读保护、全局目录指回）永远保留。"""
    rules = _agents_rules(name, description, meta, from_dir)
    lines = [
        f"# {name}",
        "",
        "<!-- 常驻层：由灵枢在全局化时生成。两条注释标记之间的内容每次更新会整块替换；",
        "     标记之外的部分是你自己的，更新永不覆盖（可写 DSH 只读保护、全局目录指回等）。 -->",
        "",
        AGENTS_BLOCK_START,
        rules,
        AGENTS_BLOCK_END,
    ]
    return "\n".join(lines) + "\n"


def _upsert_agents_block(path: Path, generated: str) -> str:
    """区块化更新 AGENTS.md，返回 'written' / 'updated' / 'merged'。

    - 文件不存在：直接写生成版。
    - 有 <!-- lingshu:start/end --> 标记：只替换标记之间的内容，标记外原样保留。
    - 无标记但整份可识别为旧版生成文件：整体替换（里面没有用户内容）。
    - 无标记且含用户手写：把灵枢区块插到最前面，原内容整体保留在下方。
    """
    if not path.exists():
        _brain().write_text_atomic(path, generated)
        return "written"
    old = path.read_text(encoding="utf-8")
    i = old.find(AGENTS_BLOCK_START)
    if i >= 0:
        j = old.find(AGENTS_BLOCK_END, i + len(AGENTS_BLOCK_START))
        if j >= 0:
            block = generated[generated.find(AGENTS_BLOCK_START):]
            new = old[:i] + block.rstrip("\n") + old[j + len(AGENTS_BLOCK_END):]
            if new != old:
                _brain().write_text_atomic(path, new)
            return "updated"
        # 有 start 却没有 end（上次写到一半/用户删了标记）：补一个 end 闭合，
        # start 之后的内容原样保留到下方，绝不吞掉用户手写的东西，也不会叠出两个区块。
        # block 取自 generated（它自带 start…end），所以这里不要再补 end，否则会叠两个。
        block = generated[generated.find(AGENTS_BLOCK_START):].rstrip("\n")
        tail = old[i + len(AGENTS_BLOCK_START):].strip("\n")
        head = old[:i].rstrip("\n")
        parts = [p for p in (head, block, tail) if p]
        new = "\n\n".join(parts) + "\n"
        if new != old:
            _brain().write_text_atomic(path, new)
        return "updated"
    # 旧版无标记：整份都是生成的才整体替换；否则视为含用户手写，插在最前面
    if _g('_looks_generated')(old):
        _brain().write_text_atomic(path, generated)
        return "updated"
    _brain().write_text_atomic(path, generated.rstrip("\n") + "\n\n" + old.lstrip("\n"))
    return "merged"


def _is_lingshu(name: str, meta: dict, from_dir: str | None = None) -> bool:
    """判断这次装的是不是灵枢本体（会自动记忆/整理/自编辑的那一个）。

    只认名字叫「灵枢 / lingshu」的本体：AI 自己建的技能默认 origin 也是"灵枢"，
    不能因为来源字符串里带"灵枢"就被当成本体去走风险确认（否则每个自建技能都装不进去）。
    """
    is_name = (name or "").strip().lower() in _SELF_NAMES or \
        (meta.get("name") or "").strip().lower() in _SELF_NAMES
    if is_name:
        return True
    if from_dir:
        p = Path(from_dir).expanduser() / "SKILL.md"
        if p.exists():
            try:
                m2, _ = _g('parse_frontmatter')(p.read_text(encoding="utf-8-sig"))
                if (m2.get("name") or "").strip().lower() in _SELF_NAMES:
                    return True
            except OSError:
                pass
    return False


def _risk_accepted(name: str) -> bool:
    cfg = _brain().load_config()
    return bool((cfg.get("risk_accepted") or {}).get(name))


def _accept_risk(name: str) -> None:
    # 锁内重读盘上最新 config，只改自己的键再写回——旧快照整份回写会把
    # 并发写入的其它键（token、模式等）抹掉。
    with _brain()._locked(_brain().HOME / "config.json"):
        cfg = _brain().load_config()
        ra = dict(cfg.get("risk_accepted") or {})
        ra[name] = _brain().now_ts()
        cfg["risk_accepted"] = ra
        try:
            _brain().atomic_json(_brain().HOME / "config.json", cfg)
        except OSError:
            pass


def resolve_source(name: str = "lingshu", force_pull: bool = False,
                   prefer: str | None = None) -> tuple[Path, str]:
    """更新源解析的单一入口：dev → remote → installed，返回 (源目录, source_kind)。

    - dev：本地开发目录配置（config.json 里 sources.<name> 指向含 SKILL.md 的目录，
      或面板跑在开发仓库里——自身目录与已装副本不是同一个目录）。
    - remote：远程 manifest 拉取（灵枢本体专属，Gitee 优先 GitHub 兜底）；
      拉取失败抛出带原因的 KeyError。
    - installed：已安装本地版本（唯一保底，永远可解析）。

    `prefer`：显式指定远程源（"npm" / "git"）。给了就**跳过 dev 判断**——
    面板「从 npm 更新」与排障命令需要它，否则开发仓库里永远被 dev 抢先。

    update_check / install_skill / apply 流程统一从这里拿源，不再各写一套交织判断。
    """
    name = _g('_require_slug')(name)
    _prefer_in = str(prefer or "").strip().lower()
    if _prefer_in not in ("npm", "git"):
        _prefer_in = ""
    # 1) 本地开发目录配置（显式指定远程源时跳过，避免 dev 把 npm/git 抢掉）
    try:
        cfg = _g('_read_json')(_brain().HOME / "config.json")
        dev = str((cfg.get("sources") or {}).get(name) or "").strip()
        if (not _prefer_in and dev
                and (Path(dev).expanduser() / "SKILL.md").is_file()):
            return Path(dev).expanduser(), "dev"
    except (OSError, ValueError, AttributeError):
        pass
    # 2) 面板跑在开发仓库里：自身目录即源（且不是已装副本自己比自己）
    try:
        self_dir = Path(__file__).resolve().parent.parent
        if (not _prefer_in
                and (self_dir / "SKILL.md").is_file() and _is_lingshu(name, {}, None)
                and self_dir.resolve() != _find_installed(name).resolve()):
            return self_dir, "dev"
    except (OSError, ValueError, KeyError):
        pass
    # 3) 远程拉取（灵枢本体专属能力）
    #    优先 **npm**：官方发布渠道、CDN 快、有版本号与 shasum 可校验；
    #    Gitee/GitHub 的 zip 下载受匿名限额与网络波动影响（历史上"远程拉取失败"多卡在这）。
    if _is_lingshu(name, {}, None):
        _prefer = "auto"
        if _prefer_in:
            _prefer = _prefer_in          # 显式参数优先于配置
        else:
            try:
                _prefer = str((_g('_read_json')(_brain().HOME / "config.json")
                               .get("update_source") or "auto")).strip().lower()
            except (OSError, ValueError, AttributeError):
                _prefer = "auto"
        if _prefer not in ("auto", "npm", "git"):
            _prefer = "auto"
        _npm_err = None
        if _prefer in ("auto", "npm"):
            try:
                _dir, _kind = _lingshu_npm_source(force=force_pull)
                return _dir, _kind
            except KeyError as e:
                _npm_err = str(e)
                if _prefer == "npm":
                    raise KeyError(f"npm 下载失败：{_npm_err}") from e
        remote, source, err = _lingshu_remote_source(force=force_pull)
        if remote is not None:
            return remote, source if source in ("gitee", "github") else "remote"
        _parts = []
        if _npm_err:
            _parts.append(f"npm：{_npm_err}")
        _parts.append(f"Gitee/GitHub：{err}")
        raise KeyError("远程拉取更新源失败（" + "；".join(_parts) + "）")
    # 4) 已安装本地版本兜底
    installed = _find_installed(name)
    if (installed / "SKILL.md").is_file():
        return installed, "installed"
    raise KeyError(f"没有这个技能：{name}")


def _verify_source_before_exec(src_dir: Path) -> None:
    """LS-132（v5.57）：执行源目录里的代码**之前**先校验来源与哈希。

    为什么必须做：`_install_via_source_module` 会 `import growth` 从
    src_dir/scripts 起子进程——等于**执行源目录里的任意 Python 代码**。
    旧实现直接执行：一个被篡改/投毒的源目录（恶意 --from、被替换的下载包）
    当场拿到本机执行权限。这里先过 manifest.json 的 SHA256 门禁
    （与 apply_update 同一口径），任一不符即拒绝执行。

    只校验**会被执行的部分**（scripts/*.py 与 SKILL.md）；资产类文件哈希差异
    不该阻断——那是 apply_update 的职责。源目录没有可用清单视为"无法校验"
    → 同样拒绝（fail-closed）。
    """
    src_dir = Path(src_dir)
    mf = src_dir / "manifest.json"
    if not mf.is_file():
        raise KeyError(
            f"更新源缺少 manifest.json（拒绝执行其代码）：{src_dir}——"
            "无法校验来源，按 fail-closed 终止")
    try:
        doc = _g('_read_json')(mf)
    except (OSError, ValueError) as exc:
        raise KeyError(f"更新源 manifest.json 无法解析（拒绝执行其代码）：{exc}") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("files"), dict) or not doc["files"]:
        raise KeyError("更新源 manifest.json 缺 files 或为空（拒绝执行其代码）")
    files = doc["files"]
    must = [r for r in files
            if r == "SKILL.md" or (r.startswith("scripts/") and r.endswith(".py"))]
    if not must:
        raise KeyError("更新源 manifest 未列出任何脚本/入口文件（拒绝执行其代码）")
    bad, missing = [], []
    for rel in must:
        p = src_dir / rel
        if not p.is_file():
            missing.append(rel)
            continue
        expect = str((files.get(rel) or {}).get("sha256", "")).lower()
        if not expect:
            missing.append(rel)      # 清单没给哈希 = 无法校验
            continue
        # 双口径：原始字节（测试/同代安装器造的源）或归一化哈希（make_manifest 生成侧，
        # autocrlf=true 检出上文本文件的工作区字节是 CRLF）任一匹配即通过——
        # 与 apply_update 的比对逻辑同构（先 sha 再 norm）。
        if (_sha256_file(p).lower() != expect
                and _norm_sha(p).lower() != expect):
            bad.append(rel)
    if missing or bad:
        detail = []
        if missing:
            detail.append("缺文件/缺哈希：" + ", ".join(sorted(missing)[:6]))
        if bad:
            detail.append("哈希不符：" + ", ".join(sorted(bad)[:6]))
        raise KeyError("更新源校验失败（拒绝执行其代码）：" + "；".join(detail))


def _install_via_source_module(name: str, src_dir: Path, dst_dir: Path,
                               force: bool, accept_risk: bool) -> dict:
    """用源目录里的新版 growth.py 起子进程执行安装（鸡生蛋防线）。

    当前进程加载的可能是已装旧版模块，其校验逻辑不认识新版内容形态；子进程
    从源目录 scripts 运行，校验代码与被安装内容同代。子进程带 --from 指源目录
    （合法：灵枢本体目录在 --from 白名单里），JSON 输出结果原样返回。
    失败时带 stderr 抛错，绝不静默退化成旧逻辑——那等于没修。
    """
    # LS-132：执行任何源代码之前先校验来源与哈希（fail-closed）
    _verify_source_before_exec(src_dir)
    payload = json.dumps({"name": name, "from_dir": str(src_dir), "force": bool(force),
                          "accept_risk": bool(accept_risk)}, ensure_ascii=False)
    code = (
        "import json,sys\n"
        "sys.path.insert(0, r'''%s''')\n"
        "import growth\n"
        "req=json.loads(sys.argv[1])\n"
        "print('@@RESULT@@'+json.dumps(growth.install_skill("
        "req['name'], req['force'], req['from_dir'], req['accept_risk']), ensure_ascii=False))\n"
    ) % str(src_dir / "scripts")
    cmd = [sys.executable, "-c", code, payload]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           timeout=600, encoding="utf-8", errors="replace",
                           env={**os.environ, "PYTHONIOENCODING": "utf-8",
                                "PYTHONPATH": str(src_dir / "scripts")})
    except subprocess.TimeoutExpired:
        raise KeyError("更新子进程超时（10 分钟）——源目录可能损坏或磁盘过慢，已终止。")
    out = (r.stdout or "")
    marker = out.rfind("@@RESULT@@")
    if r.returncode == 0 and marker >= 0:
        try:
            return json.loads(out[marker + len("@@RESULT@@"):].strip().splitlines()[-1])
        except (ValueError, IndexError):
            pass
    err = ((r.stderr or "")[-600:] or out[-600:] or f"exit={r.returncode}")
    raise KeyError(f"新版安装器执行失败：{err}")


def install_skill(name: str, force: bool = False, from_dir: str | None = None,
                  accept_risk: bool = False) -> dict:
    """把技能整目录装进全局技能目录（不只是 SKILL.md）。

    带 scripts/assets 的技能必须整目录复制，否则全局化后只剩说明书、跑不起来。
    同时生成 AGENTS.md，供 DSH/DeepSeek 等以 AGENTS.md 为常驻约定的宿主读取。
    from_dir 允许从外部目录安装（例如把灵枢本体所在目录安装成全局技能）。

    装灵枢本体时先做风险告知：用户必须明确接受（accept_risk / --yes）才会继续。
    """
    name = _g('_require_slug')(name)
    if from_dir:
        src_dir = Path(from_dir).expanduser()
        # --from 收紧：只允许项目内目录（技能区 skills/、灵枢本体目录、临时下载区）。
        # 绝对路径指向系统目录 / HOME 外部敏感位置一律拒绝，防止任意目录被整包部署。
        try:
            _src_resolved = src_dir.resolve()
            _home_resolved = Path(_g('HOME')).resolve()
        except OSError:
            _src_resolved = src_dir.absolute()
            _home_resolved = Path(_g('HOME')).absolute()
        _allowed = [_g('SKILLS_DIR'), _home_resolved]
        # 白名单按审计要求收紧为 SKILLS_DIR + HOME；如需在本体目录外整包安装，
        # 在 config.json 配 install_from_allowlist（目录列表）显式放行。
        try:
            import core as _core_mod
            for extra in (_core_mod.load_config().get("install_from_allowlist") or []):
                try:
                    _allowed.append(Path(str(extra)).expanduser().resolve())
                except OSError:
                    pass
        except Exception as _e:
            _g('log_event')("growth", f"静默异常: {_e}", level="warn")  # LS3-OBS
            pass
        # 自身副本所在目录（面板/CLI 运行根）也算合法源——这是"更新本技能"的正路
        try:
            _allowed.append(Path(__file__).resolve().parent.parent)
        except OSError:
            pass
        if not any(_src_resolved.is_relative_to(a) for a in _allowed):
            raise KeyError(
                f"--from 只能指向项目内目录（技能区 {_g('SKILLS_DIR')}、灵枢本体所在目录或记忆库内部），"
                f"已拒绝外部路径：{src_dir}")
        src = src_dir / "SKILL.md"
        if not src.exists():
            raise KeyError(f"目录里没有 SKILL.md：{src_dir}")
    else:
        src_dir = _g('SKILLS_DIR') / name
        src = src_dir / "SKILL.md"
        if not src.exists():
            # 灵枢本体特判：源不在 skills/ 技能区，就在技能包自身目录（更新走远程拉取）。
            # 保持与 update_check 的特判一致——否则面板点"更新"会报"没有这个技能"。
            if _is_lingshu(name, {}, None):
                src_dir = Path(__file__).resolve().parent.parent
                if src_dir.resolve() == _find_installed(name).resolve():
                    # 更新源只走远程拉取：点「更新」时强制重新拉远程（force 跳过
                    # 缓存，确保拿到最新代码），先 Gitee 后 GitHub。拉不到报可读错误。
                    remote, source, err = _lingshu_remote_source(force=True)
                    if remote is not None:
                        src_dir = remote
                    else:
                        raise KeyError(f"远程拉取更新源失败（Gitee/GitHub 均不可用）：{err}")
                src = src_dir / "SKILL.md"
            if not src.exists():
                raise KeyError(f"没有这个技能：{name}")
    # 安装目标：默认主目录；但已装在别处（含面板自己所在根）时优先跟随——
    # 更新要落到用户实际在用的那份副本，不然"更新成功"了跑的还是旧的
    existing = _find_installed(name)
    dst_dir = existing if (existing / "SKILL.md").is_file() else (_g('GLOBAL_SKILLS') / name)
    dst = dst_dir / "SKILL.md"

    # 安装源防呆：下面几种情况轻则把目录复制进自己（爆盘/死循环），重则把整个记忆库
    # 塞进技能目录。宁可报错，也不要在用户机器上干这种"看起来在装技能"的事。
    try:
        _src_r = src_dir.resolve()
        _dst_r = dst_dir.resolve()
        _home_r = Path(_g('HOME')).resolve()
    except OSError:
        _src_r, _dst_r, _home_r = src_dir.absolute(), dst_dir.absolute(), Path(_g('HOME')).absolute()
    if (_src_r == _dst_r or _dst_r in _src_r.parents
            or _src_r in _dst_r.parents):
        raise KeyError("安装源就是目标目录（或在其内部）——会把自己反复复制进去，已停止。"
                       "若想更新全局副本，请直接 install --force，别把 --from 指向它。")
    if _src_r == _home_r or _src_r in _home_r.parents:
        raise KeyError(f"安装源是记忆数据目录或它的上级（{_g('HOME')}），"
                       "请指向技能目录（含 SKILL.md 的那个）。")
    if from_dir:
        _count = _size = 0
        for _f in src_dir.rglob("*"):
            if not _f.is_file():
                continue
            # 只数"会进技能目录"的文件：点开头的目录（.git/.tmp_refs/.github…）、
            # __pycache__、node_modules、垃圾桶，都不该被算进来，也不该被装进去。
            _parts = _f.relative_to(src_dir).parts[:-1]
            if any(_p.startswith(".") or _p in ("__pycache__", "node_modules", "垃圾桶", "备份")
                   for _p in _parts):
                continue
            _count += 1
            if _count > _g('MAX_INSTALL_FILES'):
                raise KeyError(f"安装源文件过多（>{_g('MAX_INSTALL_FILES')} 个），可能指错目录了，已停止。")
            try:
                _size += _f.stat().st_size
            except OSError:
                pass
            if _size > _g('MAX_INSTALL_BYTES'):
                raise KeyError(f"安装源过大（>{_g('MAX_INSTALL_BYTES') // (1024 * 1024)} MB），可能指错目录了，已停止。")

    meta, _ = _g('parse_frontmatter')(src.read_text(encoding="utf-8"))

    # 版本守门（双保险第二道）：面板有 stale_source 检查，但 CLI/其他入口也可能
    # 拿着旧缓存源来装。源版本 ≤ 已装版本时拒绝镜像，绝不倒退。
    if _is_lingshu(name, meta, from_dir) and (dst_dir / "SKILL.md").is_file():
        try:
            inst_meta, _ = _g('parse_frontmatter')((dst_dir / "SKILL.md").read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            inst_meta = {}

        def _vt(v) -> tuple | None:
            # 必须补零到三段再比（审计 growth.py:2872）：
            # "5.11" → (5,11)，"5.11.0" → (5,11,0)，而 (5,11) < (5,11,0) 为真
            # → 一个合法的更新会被误判成"倒退"而拒绝。
            try:
                parts = [int(x) for x in str(v).strip().split(".")]
            except (TypeError, ValueError):
                return None
            while len(parts) < 3:
                parts.append(0)
            return tuple(parts[:3])
        src_v, inst_v = _vt(meta.get("version")), _vt(inst_meta.get("version"))
        if src_v is not None and inst_v is not None and src_v < inst_v:
            raise KeyError(
                f"更新源版本（v{meta.get('version')}）比已装版本（v{inst_meta.get('version')}）还旧，"
                "疑似远程拉取失败复用了旧缓存——已拒绝倒退更新。稍后重试即可。")

    # 风险告知：灵枢会自动读写记忆、自动整理、能自编辑——用户得先知道并接受
    if _is_lingshu(name, meta, from_dir) and not accept_risk and not _risk_accepted(name):
        return {"name": name, "state": "risk_required", "risks": _g('LINGSHU_RISKS'),
                "path": str(dst), "accepted": False}

    # 鸡生蛋防线：跑校验/部署逻辑的是"当前进程加载的 growth.py"（通常是已装旧版），
    # 而被安装的是源里的新版。旧运行时可能不认识新文件形态（历史上 SHA 归一化
    # 修复就是这样迟迟落不下去的）。灵枢本体更新时改用源目录里的新版 scripts
    # 起干净子进程执行安装，保证校验代码永远和被安装内容同代。
    if _is_lingshu(name, meta, from_dir):
        # v6.29.4（LS3-192 拆分跟修）：same 判定原来是
        #   src_dir/scripts/growth.py == Path(__file__)
        # 拆分后安装器本体在 **growth_skills.py**，比较对象写错 → same 永远 False
        # → 每次"从源目录装灵枢本体"都起子进程，子进程里再判再起 → **无限递归**
        # （实测：install_skill 卡满 10 分钟超时，真 bug，test_selfupdate_egg 抓到）。
        # 修法：比较"源目录的安装器模块"与"自己"——安装器现在在 growth_skills.py；
        # 旧版源目录（拆分前发布的）没有 growth_skills.py 时回退比较 growth.py。
        self_scripts = Path(__file__).resolve()
        src_scripts = src_dir / "scripts" / "growth_skills.py"
        if not src_scripts.is_file():
            src_scripts = src_dir / "scripts" / "growth.py"   # 旧版源目录兜底
        try:
            same = src_scripts.resolve() == self_scripts.resolve()
        except OSError:
            same = str(src_scripts) == str(self_scripts)
        if src_scripts.is_file() and not same:
            return _install_via_source_module(name, src_dir, dst_dir, force, accept_risk)

    # 别的全局目录里已有同名副本（比如 Trae 那边也装过）：提醒，避免"更新了却没生效"的错觉
    stale = [str(r / name) for r in _g('_global_roots')()
             if (r / name) != dst_dir and (r / name / "SKILL.md").is_file()]

    if dst.exists() and not force:
        if dst.read_text(encoding="utf-8") == src.read_text(encoding="utf-8"):
            # 内容没变：也要修复/补齐 AGENTS.md（区块化更新，用户手写部分不动）。
            # 否则用户曾删掉或损坏 AGENTS.md 后，再 install 永远停在 "already"。
            agents = dst_dir / "AGENTS.md"
            generated = _agents_md(name, meta.get("description", ""), meta, from_dir)
            if not agents.exists():
                agents.write_text(generated, encoding="utf-8")
            else:
                _upsert_agents_block(agents, generated)
            return {"name": name, "state": "already", "path": str(dst), "agents": str(agents),
                    "legacy": _legacy_global_dir(name), "stale": stale}
        raise FileExistsError(f"全局技能目录已有同名技能 {name}；确认覆盖请加 --force")

    generated = _agents_md(name, meta.get("description", ""), meta, from_dir)
    # 原子化 staging 部署（apply_update）：SHA256 校验（源带 manifest 时）→ 全量
    # 备份 → 原子替换 → 失败回滚 → 清单外文件归档到备份 removed/。AGENTS.md 作为
    # extra_files 在 staging 里先做好，替换动作一步到位不留中间态。
    agents_rel = "AGENTS.md"
    if (dst_dir / agents_rel).exists():
        old_agents = (dst_dir / agents_rel).read_text(encoding="utf-8")
        # 区块化合并：拿到生成的完整区块文本后替换进旧文件
        buf_agents = generated
        i = old_agents.find(AGENTS_BLOCK_START)
        if i >= 0:
            j = old_agents.find(AGENTS_BLOCK_END, i + len(AGENTS_BLOCK_START))
            if j >= 0:
                buf_agents = (old_agents[:i]
                              + generated[generated.find(AGENTS_BLOCK_START):].rstrip("\n")
                              + old_agents[j + len(AGENTS_BLOCK_END):])
            else:
                buf_agents = (old_agents[:i].rstrip("\n") + "\n\n"
                              + generated[generated.find(AGENTS_BLOCK_START):].rstrip("\n")
                              + "\n\n" + old_agents[i + len(AGENTS_BLOCK_START):].strip("\n"))
        extra = {agents_rel: buf_agents}
    else:
        extra = {agents_rel: generated}
    apply_update(src_dir, dst_dir, extra_files=extra)
    agents = dst_dir / agents_rel

    reg = load_registry()
    reg.setdefault(name, {}).update({"installed_at": _brain().now_ts()})
    save_registry(reg)
    # 更新成功后必须让「检查更新」缓存失效：否则面板继续用旧缓存结果，表现为
    # "更新完还显示有更新、版本号停在旧版"（缓存里 outdated=True / 旧 source_version
    # 会一直供到 TTL 6 小时过期为止）。直接删缓存文件，下次检查重新联网判定。
    try:
        _ucf().unlink(missing_ok=True)
    except OSError:
        pass
    if _is_lingshu(name, meta, from_dir):
        _accept_risk(name)  # 记下：用户已明确接受灵枢的风险
    # P12：装完自动在桌面放「灵枢面板」快捷方式（幂等、可关、失败不影响安装）
    # LS-135（v5.70）：修正安装后快捷方式的面板脚本路径！
    # 旧代码从 `dst`（= dst_dir/"SKILL.md"，一个**文件**路径）下拼 "scripts/..."，
    # 得到 "<安装目录>/SKILL.md/scripts/panel_server.py" 这种不存在的路径，
    # is_file() 恒为 False → 快捷方式退回当前运行代码的 panel_server.py，
    # 指向的不是刚装好的目标副本。现在从安装目录（dst 的父目录）正确拼接。
    try:
        import desktop_shortcut as _ds
        _panel = Path(dst).parent / "scripts" / "panel_server.py"
        _ds.ensure(script=_panel if _panel.is_file() else None)
    except Exception as exc:  # noqa: BLE001
        _brain().log_event("shortcut", f"自动创建桌面快捷方式失败（不影响安装）：{exc}",
                        level="warn")
    return {"name": name, "state": "installed", "path": str(dst), "agents": str(agents),
            "legacy": _legacy_global_dir(name), "stale": stale}


def _legacy_global_dir(name: str) -> str | None:
    """该技能在全局目录（多根）里的旧中文名目录是否存在（存在则返回路径，供提示清理）。"""
    legacy = _g('_SLUG_TO_LEGACY_NAME').get(name)
    if legacy:
        for r in _g('_global_roots')():
            d = r / legacy
            if d.exists():
                return str(d)
    return None


def _safe_rmtree(d: Path, root: Path) -> bool:
    """只允许删 root 的直接子目录。

    技能名虽然已经过 _g('SLUG_RE') 校验，这里再按真实路径核一遍：防手滑、防将来放宽
    名字规则后把全局根目录本身（或根外面的东西）删掉。返回是否真的删了。
    """
    try:
        dres, rres = d.resolve(), root.resolve()
    except OSError:
        dres, rres = d.absolute(), root.absolute()
    if dres == rres or dres.parent != rres:
        return False
    shutil.rmtree(d)
    return True


def uninstall_skill(name: str, managed_only: bool = False) -> dict:
    name = _g('_require_slug')(name)
    # 面板传入 managed_only：只允许卸载灵枢自己装过/记录在案的技能。
    # 否则一个手滑（或恶意请求）就能把用户全局目录里别的插件删掉。
    if managed_only and name not in _SELF_NAMES and name not in load_registry():
        raise PermissionError(
            f"{name} 不在灵枢的安装记录里，面板不删它；确需删除请用命令行 `skill uninstall {name}`。")
    # 新 kebab 目录 + 旧版中文目录一起清：旧版安装把中文名当目录名，
    # 只删 lingshu 会留下"灵枢"空壳，DSH 仍会去扫它。多全局目录（DSH/Trae）都清。
    candidates = [name, _g('_SLUG_TO_LEGACY_NAME').get(name)]
    removed = []
    for root in _g('_global_roots')():
        for _n in candidates:
            if not _n:
                continue
            d = root / _n
            if d.exists() and _safe_rmtree(d, root):
                removed.append(str(d))
    if not removed:
        return {"name": name, "state": "absent"}
    reg = load_registry()
    if name in reg:
        reg[name]["installed_at"] = None
        save_registry(reg)
    return {"name": name, "state": "uninstalled", "removed": removed}


def remove_skill(name: str) -> bool:
    name = _g('_require_slug')(name)
    d = _g('SKILLS_DIR') / name
    if not d.exists():
        return False
    if not _safe_rmtree(d, _g('SKILLS_DIR')):
        return False
    reg = load_registry()
    reg.pop(name, None)
    save_registry({**reg, name: None})   # pop 之外再显式传 None：save_registry 的删除语义
    return True


def check_skill(name: str | None = None) -> list:
    items = [name] if name else [s["name"] for s in list_skills()]
    results = []
    for n in items:
        try:
            sk = read_skill(n)
        except (KeyError, ValueError) as exc:
            results.append({"name": n, "ok": False, "issues": [str(exc)]})
            continue
        meta, body = sk["meta"], sk["body"]
        issues = []
        if not meta:
            issues.append("缺少 YAML frontmatter")
        if meta.get("name") != n:
            issues.append(f"frontmatter name（{meta.get('name')}）与目录名（{n}）不一致")
        desc = meta.get("description", "")
        if len(desc) < 12:
            issues.append("description 太短，无法判断何时启用")
        if len(desc) > 500:
            issues.append("description 过长，建议压到 500 字内")
        if len(body.strip()) < 40:
            issues.append("正文过短")
        if not re.search(r"^#{1,3}\s", body, re.M):
            issues.append("正文没有标题结构")
        if not re.search(r"(步骤|用法|命令|when|usage|workflow)", body, re.I):
            issues.append("没有写明用法/步骤")
        # DeepSeek / DSH 兼容性：技能若带脚本，必须能在全局化后整目录复制过去
        d = _g('SKILLS_DIR') / n
        has_scripts = (d / "scripts").is_dir() or any(d.glob("*.py"))
        if has_scripts and "scripts/" not in body and "python " not in body:
            issues.append("带脚本但正文没写怎么调用（补一行 python scripts/... 用法）")
        if "\n---" in desc:
            issues.append("description 含多行/分隔符，宿主解析可能出错")
        results.append({"name": n, "ok": not issues, "issues": issues,
                        "lines": len(body.splitlines()), "path": sk["path"],
                        "has_scripts": has_scripts})
    return results


# ---------------------------------------------------------------- 技能自我总结（每 2-3 天一次）
# 用户要求"每隔 2-3 天就总结下自己的灵枢技能"：这里生成一份自省素材，
# 由 AI 写进成长笔记，并把 last_self_review 记到 config，注入包据此提醒。

# ---------------------------------------------------------------- 技能自我进化（P2-2）

TIPS_FILENAME = ".lingshu-tips.md"
SKILL_TAG_PREFIXES = ("skill:", "skill/")
TIPS_MIN_MEMORIES = 2      # 同一技能至少几条相关记忆才成"经验"
TIPS_MAX_CHARS = 150       # 单条贴士正文上限


def _skill_tags_of(m: dict) -> list:
    """一条记忆里标了哪些 skill（`skill:name` / `skill/name` 两种写法都认）。"""
    out = []
    for raw in (m.get("tags") or []):
        s = str(raw).strip()
        for pref in SKILL_TAG_PREFIXES:
            if s.lower().startswith(pref):
                name = s[len(pref):].strip()
                if name:
                    out.append(name)
    return out



def _skill_dir_of(name: str) -> Path | None:
    """已安装的技能目录；**多根搜索**（用项目原有的 _skill_roots，它返回 (标签, Path)）。
    v6.41.53：原来只查 SKILLS_DIR（~/.brain-memory/skills，实测空的），
    真实技能装在 ~/.trae-cn/skills —— 于是贴士永远「技能目录不存在」。
    """
    nm = str(name).strip()
    if not nm:
        return None
    try:
        roots = _skill_roots()
    except Exception:
        roots = []
    for item in roots:
        try:
            d = (item[1] if isinstance(item, (tuple, list)) and len(item) >= 2 else item)
            d = Path(d) / nm
            if (d / "SKILL.md").is_file():
                return d
        except (OSError, TypeError):
            continue
    return None


def _tip_line(m: dict) -> str:
    """把一条相关记忆压成一句"可能踩的坑"（引用索引原文，不自己编）。"""
    idx = str(m.get("index") or "").strip()
    if not idx:
        try:
            idx = _make_gist(str(m.get("text") or ""))
        except Exception:  # noqa: BLE001
            idx = str(m.get("text") or "")[:40]
    kind = str(m.get("kind") or "")
    tag = {"mistake": "踩过的坑", "correction": "被纠正过", "emotion": "情绪高点"}.get(kind, "相关记录")
    line = f"{tag}：{idx}"
    return line[:TIPS_MAX_CHARS]


def _make_gist(text: str, limit: int = 40) -> str:
    """极简取首句（growth 侧没有 memory 的 _make_index，这里就地实现一份）。"""
    s = " ".join(str(text or "").split())
    for ch in "。！？!?\n;；，,":
        i = s.find(ch)
        if 0 < i <= limit:
            return s[:i]
    return s[:limit]


def _tips_append(skill_dir: Path, lines: list, stamp: str) -> int:
    """追加贴士，按正文 sha256 去重。返回新写入条数。"""
    path = skill_dir / TIPS_FILENAME
    existing = ""
    if path.is_file():
        try:
            existing = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            existing = ""
    seen = set()
    for ln in existing.splitlines():
        ln = ln.strip()
        if ln.startswith("- "):
            seen.add(hashlib.sha256(ln[2:].strip().encode("utf-8")).hexdigest()[:12])
    fresh = []
    for ln in lines:
        key = hashlib.sha256(ln.strip().encode("utf-8")).hexdigest()[:12]
        if key in seen:
            continue
        seen.add(key)
        fresh.append(ln)
    if not fresh:
        return 0
    try:
        if not existing:
            head = ("# 灵枢给这个技能的贴士（自动追加，保留历史）\n\n"
                    "> 来源：记忆里标了 `skill:` 标签的真实经历。只引用索引原文，不臆造。\n")
            path.write_text(head, encoding="utf-8", newline="\n")
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(f"\n## {stamp}\n")
            for ln in fresh:
                f.write(f"- {ln}\n")
    except OSError:
        return 0
    return len(fresh)


def add_skill_tip(skill: str, text: str, source: str = "ai") -> dict:
    """给某个**已安装**技能追加一条贴士（TIPS.md）。

    Harness² 的「Propose」最小可用版：AI 执行完任务、踩过坑，主动把教训写进 harness，
    而不是等"同类记忆攒够 2 条"才自动生成（实测那个统计永远攒不够）。

    安全边界：技能必须已安装（_skill_dir_of 找到 SKILL.md）——绝不新建技能目录。
    """
    nm = str(skill or "").strip()
    tx = str(text or "").strip()
    if not nm:
        return {"ok": False, "reason": "缺少技能名"}
    if not tx:
        return {"ok": False, "reason": "缺少贴士内容"}
    if len(tx) > 300:
        tx = tx[:300] + "…"
    d = _skill_dir_of(nm)
    if d is None:
        try:
            avail = [p.parent.name for item in _skill_roots()
                     for p in Path(item[1] if isinstance(item, (tuple, list)) else item)
                     .glob("*/SKILL.md")]
        except Exception:
            avail = []
        return {"ok": False, "reason": "技能未安装：%s" % nm,
                "available": avail[:20]}
    line = "· %s（%s）" % (tx, source)
    written = _tips_append(d, [line], time.strftime("%Y-%m-%d"))
    return {"ok": True, "skill": nm, "written": written,
            "path": str(d / TIPS_FILENAME), "line": line}

def skill_evolve(days: int = 7, dry_run: bool = False) -> dict:
    """扫描最近记忆里的 `skill:` 标记，给对应技能追加贴士（P2-2）。

    返回 {ok, skills: [{name, memories, tips, written, path}], total_written}。
    任何异常都不抛出：这是锦上添花的能力，不该让 self-review 挂掉。
    """
    try:
        import memory as _mem
        rows = [m for m in _mem.load_all() if isinstance(m, dict) and m.get("id")]
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"读记忆失败：{exc}", "skills": [],
                "total_written": 0}
    cutoff = _brain().now_ts() - max(1, int(days)) * _brain().DAY
    by_skill: dict[str, list] = {}
    for m in rows:
        try:
            if int(m.get("created") or 0) < cutoff:
                continue
        except (TypeError, ValueError):
            continue
        for name in _skill_tags_of(m):
            by_skill.setdefault(name, []).append(m)

    # v6.41.53（Harness² 借鉴）：**第二数据源 lessons**。
    # 实测 skill: 标签机制从未被使用 → 贴士永不生成；而 lessons 库已有沉淀好的教训
    # （tags 常带技能名如 laneai / DSH / provider）。让它们也能变成技能贴士。
    _lesson_skill: dict = {}
    try:
        import memory as _mem2
        for _les in (_mem2.load_lessons() or []):
            if not isinstance(_les, dict):
                continue
            for _tg in (_les.get("tags") or []):
                _nm = str(_tg).strip()
                if not _nm or len(_nm) > 40:
                    continue
                if _skill_dir_of(_nm) is None:
                    continue        # 不是已安装的技能名
                _lesson_skill.setdefault(_nm, []).append(_les)
    except Exception:
        pass

    stamp = time.strftime("%Y-%m-%d")
    out, total = [], 0
    # lessons 源单独处理（门槛 1 条：教训已被抽取过，不需要再凑两次）
    for _nm, _les_list in sorted(_lesson_skill.items()):
        _d = _skill_dir_of(_nm)
        if _d is None:
            continue
        _lines = []
        for _l in _les_list[:3]:
            _t = str(_l.get("text") or "").strip()
            if not _t:
                continue
            if len(_t) > 160:
                _t = _t[:160] + "…"
            _lines.append("· " + _t)
        if not _lines:
            continue
        _written = 0 if dry_run else _tips_append(_d, _lines, stamp)
        total += _written
        out.append({"name": _nm, "memories": len(_les_list), "tips": len(_lines),
                    "written": _written, "path": str(_d / TIPS_FILENAME),
                    "source": "lessons"})

    for name, mems in sorted(by_skill.items()):
        if len(mems) < TIPS_MIN_MEMORIES:
            continue
        d = _skill_dir_of(name)
        if d is None:
            out.append({"name": name, "memories": len(mems), "tips": 0,
                        "written": 0, "path": "", "skipped": "技能目录不存在"})
            continue
        # 优先 mistake / correction（那才是"坑"），再补其它，最多 5 条
        def _imp(_m: dict) -> float:
            try:
                return float(_m.get("importance") or 0.5)
            except (TypeError, ValueError):
                return 0.5

        ranked = sorted(mems, key=lambda m: (0 if str(m.get("kind")) in ("mistake", "correction") else 1,
                                             -_imp(m)))
        lines = [_tip_line(m) for m in ranked[:5]]
        lines = [ln for ln in lines if ln]
        written = 0 if dry_run else _tips_append(d, lines, stamp)
        total += written
        out.append({"name": name, "memories": len(mems), "tips": len(lines),
                    "written": written, "path": str(d / TIPS_FILENAME)})
    return {"ok": True, "skills": out, "total_written": total,
            "scanned": len(rows), "days": days, "dry_run": bool(dry_run)}


def self_review(force: bool = False, days: int = 3) -> dict:
    cfg = _brain().load_config()
    now = _brain().now_ts()
    last = float(cfg.get("last_self_review", 0) or 0)
    due = force or (now - last >= days * _brain().DAY)
    material = _g('digest')(max(2, days))
    # 全局副本目录名随名字改过（灵枢 → lingshu），两个都看，先新后旧；多全局目录也看
    global_path = None
    for _root in _g('_global_roots')():
        for _n in ("lingshu", "灵枢"):
            _p = _root / _n / "SKILL.md"
            if _p.exists():
                global_path = _p
                break
        if global_path is not None:
            break
    if global_path is None:
        global_path = _g('GLOBAL_SKILLS') / "lingshu" / "SKILL.md"
    installed = global_path.exists()
    if installed:
        try:
            gmeta, _ = _g('parse_frontmatter')(global_path.read_text(encoding="utf-8-sig"))
            global_line = "全局副本已安装：{}（v{}，{}）".format(
                global_path, gmeta.get("version", "?"), time.strftime("%Y-%m-%d", time.localtime(global_path.stat().st_mtime)))
        except OSError:
            global_line = "全局副本已安装：{}".format(global_path)
    else:
        global_line = "全局副本未安装（可用 skill install lingshu --from <本技能目录> --yes 安装）"
    checks = [c for c in check_skill() if c["name"] in _SELF_NAMES]
    check_line = "✓ 技能自检通过" if (checks and checks[0]["ok"]) else \
        ("△ 技能自检提示：" + "；".join(checks[0]["issues"] if checks else ["本地技能库没有「灵枢」副本"])[:200])
    summary = "\n".join([
        f"# 灵枢自我总结 · {time.strftime('%Y-%m-%d %H:%M')}",
        "",
        f"距上次总结：{_g('_fmt_ago')(now - last) if last else '第一次总结'}（每 {days} 天一次）",
        global_line,
        check_line,
        "",
        "## 这轮素材（记忆 / 知识 / 笔记 / 技能 / 进化）",
        material.split("## 写复盘时回答这三个问题")[0].rstrip(),
        "",
        "## 写总结时回答这三个问题",
        "1. 这轮灵枢哪里让我更像人、更像自己？哪里还像工具？",
        "2. 我新长出了什么（习惯/洞见/偏好）？哪些设定该更新？",
        "3. 下一个想练的能力 / 想修的问题是什么？",
        "",
        "把答案写进成长笔记：",
        'python scripts/_brain().py note write "灵枢自我总结" --type growth --body "..." --tags 自我总结',
    ])
    if not force and not due:
        return {"due": False, "last": last, "days": days, "summary": summary, "saved": False}
    saved = False
    if not _readonly():
        try:
            with _brain()._locked(_brain().HOME / "config.json"):
                fresh = _brain().load_config()   # 锁内重读：别把旧快照整份回写抹掉并发改动
                fresh["last_self_review"] = now
                _brain().atomic_json(_brain().HOME / "config.json", fresh)
            saved = True
        except OSError:
            saved = False
    # v6.33.15：**自审必须进 doctor-history.jsonl**，否则成长阶段永远升不上去。
    # 事实：stage_state() 用 `sum(1 for r in hist if r["kind"]=="self-review")` 算自审次数，
    # 但这里原来只写 config.last_self_review、从不写 history —— 于是
    # 「自审 0 次」永远不变，幼体→少年（需 5 次）永远卡住，用户会觉得"功能没生效"。
    if not _readonly():
        try:
            import time as _t2
            _hist = _brain().HOME / "doctor-history.jsonl"
            _brain()._append_jsonl(_hist, {
                "ts": int(_t2.time()), "kind": "self-review",
                "due_days": days, "saved": bool(saved),
            })
        except Exception:  # noqa: BLE001
            pass
    # P2-2 技能自我进化：把这一轮的"踩坑经验"回灌到对应技能旁边。
    # 整段兜住——回灌失败绝不能让自我总结挂掉。
    try:
        _evolve = skill_evolve(days=max(2, days))
    except Exception as _exc:  # noqa: BLE001
        _evolve = {"ok": False, "error": str(_exc), "total_written": 0}
    return {
        "skill_evolve": _evolve,"due": True, "last": last, "days": days, "summary": summary, "saved": saved}


def _readonly() -> bool:
    return _brain().READONLY


# ---------------------------------------------------------------- 技能检索与借鉴
# 技能是我的工具：先找有没有现成的，有就直接照着做，没有才自己造。

DSH_PROFILES_ROOT = Path.home() / ".dsh" / "profiles"


def list_dsh_plugins() -> list:
    """只读扫描 DSH（DeepSeek 桌面助手）各 profile 的插件清单。
    不修改任何插件文件——只把 name/description/AGENTS 摘出来给面板与检索看。"""
    out = []
    if not DSH_PROFILES_ROOT.exists():
        return out
    seen = set()
    for profile in sorted(DSH_PROFILES_ROOT.iterdir()):
        if not profile.is_dir():
            continue
        pkg = profile / "package.json"
        if not pkg.exists():
            continue
        try:
            meta = json.loads(pkg.read_text(encoding="utf-8-sig"))
        except Exception as _e:
            _g('log_event')("growth", f"静默异常: {_e}", level="warn")  # LS3-OBS
            continue
        bundles = ((meta.get("dsh") or {}).get("profile") or {}).get("bundles") or []
        nm_dir = profile / "node_modules"
        for b in bundles:
            key = (profile.name, b)
            if key in seen:
                continue
            seen.add(key)
            parts = b.split("/")
            pkg_dir = (nm_dir / parts[0] / parts[1]) if b.startswith("@") else (nm_dir / parts[0])
            if not pkg_dir.exists() or not (pkg_dir / "package.json").exists():
                continue
            try:
                pm = json.loads((pkg_dir / "package.json").read_text(encoding="utf-8-sig"))
            except Exception as _e:
                _g('log_event')("growth", f"静默异常: {_e}", level="warn")  # LS3-OBS
                continue
            desc = pm.get("description", "") or ""
            has_agents = False
            ag = pkg_dir / "AGENTS.md"
            if ag.exists():
                has_agents = True
                if not desc:
                    desc = "\n".join(l.strip() for l in
                                     ag.read_text(encoding="utf-8", errors="replace").splitlines()
                                     if l.strip())[:600]
            elif not desc and (pkg_dir / "README.md").exists():
                desc = "\n".join(l.strip() for l in
                                 (pkg_dir / "README.md").read_text(encoding="utf-8", errors="replace")
                                 .splitlines() if l.strip())[:300]
            out.append({
                "name": pm.get("name", b),
                "version": pm.get("version", "?"),
                "description": desc,
                "bundle": b,
                "profile": profile.name,
                "path": str(pkg_dir),
                "agents": has_agents,
            })
    out.sort(key=lambda x: (x["profile"], x["name"].lower()))
    return out


def _dsh_pkg_version(pkg_dir: Path) -> str:
    try:
        pm = json.loads((pkg_dir / "package.json").read_text(encoding="utf-8-sig"))
        return str(pm.get("version", ""))
    except Exception:
        return ""


def _dsh_lockfile_specifier(profile_dir: Path, name: str) -> str | None:
    """从 profile 的 pnpm-lock.yaml 里读出 name 的原始 specifier（如 github:xxx#sha）。

    市场把插件从 package.json 移除时通常不会清 lockfile，所以这里能捞回原始声明，
    恢复 dependencies 时与 lockfile 对齐，避免 pnpm 下次安装时解析失败。
    """
    lock = profile_dir / "pnpm-lock.yaml"
    if not lock.is_file():
        return None
    try:
        text = lock.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    # 匹配 name: 下一行的 specifier: xxx
    pat = re.compile(rf"^\s+{re.escape(name)}:\s*\n\s+specifier:\s*(\S+)", re.MULTILINE)
    m = pat.search(text)
    return m.group(1) if m else None


def _file_lock_probe(path: Path) -> dict:
    """Windows 文件占用检测（提案 C-①：按顺序探测，绝不给猜出来的 taskkill）。

    ① rename 探测：能改名 = 没被独占打开（Windows 独占句柄会锁 rename），
       探测完立刻改回来；② WMI 查 Win32_Process 的 CommandLine/ExecutablePath
       里是否引用了该路径；③ 都查不到就只给"完全退出宿主"引导。
    返回 {locked, pids: [{pid, name, cmd}], hint}
    """
    out = {"locked": False, "pids": [], "hint": ""}
    if sys.platform != "win32" or not path.exists():
        return out
    # ① rename 探测（最可靠、零依赖）：改名成功=没被独占
    probe = path.with_name(path.name + ".lspobe")
    try:
        path.rename(probe)
        probe.rename(path)
        return out  # 能改走又能改回：没被锁
    except OSError:
        out["locked"] = True
    except Exception:
        return out
    # ② WMI 找占用者（wmic 在新 Windows 被移除，优先 PowerShell Get-CimInstance）
    try:
        target = str(path).lower()
        ps = ("Get-CimInstance Win32_Process | Where-Object {($_.CommandLine -and "
              "$_.CommandLine.ToLower().Contains('" + target.replace("'", "''") + "')) -or "
              "($_.ExecutablePath -and $_.ExecutablePath.ToLower().Contains('" +
              target.replace("'", "''") + "'))} | "
              "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress")
        # ★ 用 Popen 而不是 subprocess.run（审计 growth.py:3430）：
        #   run() 返回的是 CompletedProcess，**没有 .pid 属性**（只有 args/returncode/
        #   stdout/stderr）。原来下面写 `if pid in (my_pid, r.pid)` 每进这个分支必抛
        #   AttributeError，又被外层 `except Exception: pass` 吞掉 → out["pids"] 恒为空，
        #   于是"占用者探测"只能回落到"查不到具体进程"，这项诊断等于没做。
        proc = subprocess.Popen(["powershell", "-NoProfile", "-Command", ps],
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        try:
            out_bytes, _ = proc.communicate(timeout=15)
        except subprocess.TimeoutExpired:
            proc.kill()
            out_bytes, _ = proc.communicate()
            raise
        ps_pid = proc.pid
        rows = json.loads((out_bytes or b"").decode("utf-8", "replace") or "[]")
        if isinstance(rows, dict):
            rows = [rows]
        my_pid = os.getpid()
        for row in rows or []:
            try:
                pid = int(row.get("ProcessId", 0))
                # 排除自己（探测进程的命令行里也含目标路径）和跑查询的 powershell 子进程
                if pid in (my_pid, ps_pid):
                    continue
                out["pids"].append({"pid": pid,
                                    "name": str(row.get("Name", "")),
                                    "cmd": str(row.get("CommandLine", ""))[:200]})
            except (TypeError, ValueError):
                continue
    except Exception:
        pass  # WMI 查不到不影响结论：rename 已判定 locked
    if out["locked"]:
        if out["pids"]:
            names = "、".join(f"{p['name']} (PID {p['pid']})" for p in out["pids"][:3])
            out["hint"] = (f"该目录被进程占用，疑似：{names}。请完全退出对应宿主"
                           f"（含其 pnpm 临时目录里的旧副本进程）后重试更新；"
                           f"确认进程身份后再手动结束，不要盲杀。")
        else:
            out["hint"] = ("该目录被某进程独占（rename 探测失败），但查不到具体进程"
                           "（可能是杀软/索引服务/已退出未释放句柄）。请完全退出宿主后重试，"
                           "或稍等片刻再更新。")
    return out


def dsh_lingshu_copy_state() -> list:
    """扫描所有 DSH profile 里 lingshu-skill 副本的健康状态。

    每个命中 profile 返回：
      - ok: package.json + SKILL.md 都在，且已声明在 bundles 里
      - empty: 目录存在但 0 个交付文件（被商店清空的残缺副本）
      - partial: 目录有文件但缺 package.json 或 SKILL.md
      - missing_bundle: 副本完好但不在 dsh.profile.bundles 里（DSH 启动不会加载）
      - missing_dep: 副本完好 + 在 bundles，但 dependencies 里没有声明
      - not_installed: 该 profile 既没目录也没声明
    """
    out = []
    if not DSH_PROFILES_ROOT.exists():
        return out
    for profile in sorted(DSH_PROFILES_ROOT.iterdir()):
        if not profile.is_dir():
            continue
        pkg = profile / "package.json"
        if not pkg.exists():
            continue
        try:
            meta = json.loads(pkg.read_text(encoding="utf-8-sig"))
        except Exception as _e:
            _g('log_event')("growth", f"静默异常: {_e}", level="warn")  # LS3-OBS
            continue
        bundles = ((meta.get("dsh") or {}).get("profile") or {}).get("bundles") or []
        deps = meta.get("dependencies") or {}
        nm_dir = profile / "node_modules"
        pkg_dir = nm_dir / "lingshu-skill"
        in_bundles = "lingshu-skill" in bundles
        in_deps = "lingshu-skill" in deps
        has_pkg_json = (pkg_dir / "package.json").is_file()
        has_skill_md = (pkg_dir / "SKILL.md").is_file()
        file_count = 0
        if pkg_dir.is_dir():
            try:
                file_count = sum(1 for f in pkg_dir.rglob("*") if f.is_file())
            except OSError:
                file_count = 0
        if not pkg_dir.exists():
            state = "not_installed"
        elif file_count == 0:
            state = "empty"
        elif not has_pkg_json or not has_skill_md:
            state = "partial"
        elif not in_bundles:
            state = "missing_bundle"
        elif not in_deps:
            state = "missing_dep"
        else:
            state = "ok"
        out.append({
            "profile": profile.name,
            "path": str(pkg_dir),
            "state": state,
            "in_bundles": in_bundles,
            "in_dependencies": in_deps,
            "has_package_json": has_pkg_json,
            "has_skill_md": has_skill_md,
            "file_count": file_count,
            "version": _dsh_pkg_version(pkg_dir),
        })
        # 文件占用检测（v3.01 C-①）：只对 empty/partial 残缺态探测——
        # 残缺十有八九是更新时目录被占用、pnpm 替换失败留下的；ok 态没必要白跑 rename/WMI
        if state in ("empty", "partial"):
            try:
                out[-1]["lock"] = _file_lock_probe(pkg_dir)
            except Exception as exc:
                _brain().log_event("growth", f"文件占用探测失败 {pkg_dir}: {exc}", level="warn")
    return out


# ---------------------------------------------------------------- 发布漂移自检

def _ver_tuple(v: str) -> tuple:
    """版本归一成可比较元组：3.46 / 3.46.0 / 3.44.1 → (3,46) / (3,46) / (3,44,1)。

    末尾的 0 去掉（3.46.0 与 3.46 是同一版本），非数字段直接丢（预发布后缀不参与比较）。
    读不出数字 → 空元组，调用方按"未知"处理，绝不猜。
    """
    parts = [p for p in re.split(r"[.\-+]", str(v or "").strip()) if p.isdigit()]
    while len(parts) > 2 and parts[-1] == "0":
        parts.pop()
    return tuple(int(p) for p in parts)


def _copy_version(d: Path) -> str:
    """读一个灵枢副本的版本：优先 SKILL.md 的 version（能力文件的契约），退回 package.json。"""
    try:
        m = re.search(r"^version:\s*([0-9][0-9a-zA-Z.\-]*)",
                      (d / "SKILL.md").read_text(encoding="utf-8-sig"), re.MULTILINE)
        if m:
            return m.group(1)
    except (OSError, UnicodeDecodeError):
        pass
    try:
        return str(json.loads((d / "package.json").read_text(encoding="utf-8-sig"))
                   .get("version", "") or "")
    except (OSError, ValueError):
        return ""


def installed_copies() -> list:
    """本机所有"已安装的灵枢副本"（不含当前源码目录）。

    两类来源：
      - DSH profile 的插件副本（node_modules/lingshu-skill）——宿主真正加载的那份；
      - 各全局技能目录里的 lingshu/ 副本——`skill install` 拷出去的那份。
    空壳/没装的状态跳过（那是"副本残缺"，doctor 的 dsh-repair 负责，不在这里重复判）。
    返回 [{kind, label, path, version}]。
    """
    out = []
    try:
        for st in _g('dsh_lingshu_copy_state')():
            if st.get("state") in (None, "empty", "not_installed"):
                continue
            d = Path(st.get("path") or "")
            out.append({
                "kind": "dsh",
                "label": f"DSH/{st.get('profile') or '?'}",
                "path": str(d),
                "version": _copy_version(d) or str(st.get("version") or ""),
            })
    except Exception as exc:  # noqa: BLE001 —— 自检失败降级为"查不到"，不能拖垮 doctor
        _brain().log_event("growth", f"扫描 DSH 副本失败：{exc}", level="warn")
    try:
        for label, root in _g('_skill_roots')():
            d = Path(root) / "lingshu"
            if (d / "SKILL.md").is_file():
                out.append({"kind": "skill", "label": f"技能/{label}",
                            "path": str(d), "version": _copy_version(d)})
    except Exception as exc:  # noqa: BLE001
        _brain().log_event("growth", f"扫描全局技能副本失败：{exc}", level="warn")
    return out


def _upgrade_hint(c: dict) -> str:
    """按副本种类给"怎么升级"的确切做法——给错命令比不给更糟。"""
    if c.get("kind") == "dsh":
        return ("面板「检查更新 → 修复 DSH 副本」或 "
                "powershell -ExecutionPolicy Bypass -File scripts\\update_dsh_copy.ps1")
    return 'python scripts/_brain().py skill install lingshu --from "<当前目录>" --force --yes'


# ---------------------------------------------------------------- 成长阶段（P2-4）

DOCTOR_HISTORY = "doctor-history.jsonl"
STAGES = ("蛋", "幼体", "少年", "成年", "传奇")


def _dh_path() -> Path:
    return _brain().HOME / DOCTOR_HISTORY


def record_doctor_run(passed: int, warned: int, failed: int,
                      kind: str = "doctor") -> None:
    """追加一条体检/自审历史。只增不改，失败静默（观测代码绝不能拖累体检本身）。"""
    try:
        path = _dh_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"ts": int(time.time()), "kind": str(kind or "doctor"),
               "pass": int(passed), "warn": int(warned), "fail": int(failed)}
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")
    except (OSError, ValueError, TypeError):
        pass


def doctor_history(limit: int = 0) -> list:
    """读体检历史（旧的在前）。limit>0 只取最近 N 条。"""
    path = _dh_path()
    if not path.is_file():
        return []
    rows = []
    try:
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    except OSError:
        return []
    return rows[-limit:] if limit and limit > 0 else rows


def _recent_failures(days: int = 7) -> int:
    """近 N 天的被吞异常条数（failures.jsonl）。拿不到返回 0。

    v6.33.14：**排除"所属能力已关闭"的失败**。
    背景：健康度阶段（蛋→幼体…）用"近 7 天 failures < 3"当门槛。实测有 3 条
    `summary.model` 的 403 把阶段从幼体压回蛋 —— 而那 3 条是灵枢试着用
    模型做摘要时产生的：本机 18791 是 DSH 自签中转，外部拿不到 key，注定 403。
    后来已把 `summary.enabled` 改成 false（改用 textrank 抽取式），
    这个能力**根本不运行了**，它的历史失败却还在拖低健康度 —— 会让用户以为
    系统在退化。同理，任何被配置关掉的能力都不该继续计分。
    """
    def _disabled_prefixes() -> set:
        try:
            cfg = _brain().load_config()
            out = set()
            summ = cfg.get("summary") or {}
            if not summ.get("enabled"):
                out.add("summary.")        # 摘要模型未启用
            return out
        except Exception:
            return set()
    _skip = _disabled_prefixes()

    def _keep(item) -> bool:
        if not _skip:
            return True
        kind = ""
        try:
            kind = str(item.get("kind") or item.get("where") or "")
        except Exception:
            return True
        return not any(kind.startswith(p) for p in _skip)

    try:
        import failures as _f
        # v6.33.14：**real 签名是 recent(n=20, *, home=None)**，不接受 days/limit。
        # 原来写 `_f.recent(days=days, limit=10000)` 必然 TypeError → 被 except 吞掉
        # → 静默退化到下面的"数全部行"兜底（按天过滤也失效）。这是长期存在的真 bug，
        # 与"能力已关闭的失败该不该计分"无关——先让参数对，过滤才有机会生效。
        rows = _f.recent(10000) or []
        cutoff = time.time() - days * 86400
        rows = [r for r in rows if float(r.get("ts") or 0) >= cutoff]
        return len([r for r in rows if _keep(r)])
    except Exception:  # noqa: BLE001
        pass
    try:
        path = _brain().HOME / "failures.jsonl"
        if not path.is_file():
            return 0
        cutoff = time.time() - days * 86400
        n = 0
        for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                if float(json.loads(line).get("ts") or 0) >= cutoff:
                    n += 1
            except (ValueError, TypeError):
                continue
        return n
    except OSError:
        return 0


def _tag_coverage() -> float:
    """记忆里"有标签或实体"的占比（0~1）。这是"被结构化过"的粗略度量。"""
    try:
        import memory as _m
        rows = [r for r in _m.load_all() if isinstance(r, dict) and r.get("id")]
    except Exception:  # noqa: BLE001
        return 0.0
    if not rows:
        return 0.0
    good = sum(1 for r in rows if (r.get("tags") or r.get("entities")))
    return good / len(rows)


def health_score(passed: int = 0, warned: int = 0, failed: int = 0,
                 failures_7d: int | None = None) -> dict:
    """健康度分数（0~100）+ 扣分明细与新鲜度（FEAT-03）。"""
    if failures_7d is None:
        failures_7d = _recent_failures(7)
    last_ts = None
    last_date = ""
    has_run = False
    if not (passed or warned or failed):
        hist = [r for r in doctor_history() if str(r.get("kind") or "doctor") == "doctor"]
        if hist:
            last = hist[-1]
            has_run = True
            passed = int(last.get("pass") or 0)
            warned = int(last.get("warn") or 0)
            failed = int(last.get("fail") or 0)
            last_ts = float(last.get("ts") or 0) if last.get("ts") else None
            last_date = str(last.get("date") or "")
    if not has_run and not (passed or warned or failed):
        # 从未体检过：兼容历史断言（score 给出初始 100 分，同时携带 never_checked: True 与 stale: True 供前端识别真实态）
        return {
            "score": 100, "never_checked": True, "pass": 0, "warn": 0, "fail": 0,
            "failures_7d": int(failures_7d), "stale": True, "last_date": "", "last_ts": None,
            "deduct": {"fail": 0, "warn": 0, "failures": int(failures_7d) // 5}
        }
    score = 100 - int(failed) * 10 - int(warned) * 3 - int(failures_7d) // 5
    score = max(0, min(100, score))
    # 体检数据超过 2 天未更新视为 stale 过期
    stale = (_brain().now_ts() - last_ts > 2 * _brain().DAY) if last_ts else False
    return {"score": score, "never_checked": False, "pass": int(passed), "warn": int(warned),
            "fail": int(failed), "failures_7d": int(failures_7d), "stale": stale,
            "last_date": last_date, "last_ts": last_ts,
            "deduct": {"fail": int(failed) * 10, "warn": int(warned) * 3,
                       "failures": int(failures_7d) // 5}}


def stage_state() -> dict:
    """算出当前成长阶段 + 依据（面板/CLI 都读它）。"""
    hist = doctor_history()
    doc_runs = sum(1 for r in hist if str(r.get("kind") or "doctor") == "doctor")
    self_reviews = sum(1 for r in hist if str(r.get("kind")) == "self-review")
    fails = _recent_failures(7)
    # 发布漂移"修过"：历史里出现过 fail>0，之后又出现 fail==0
    drift_fixed = False
    seen_bad = False
    for r in hist:
        try:
            f = int(r.get("fail") or 0)
        except (TypeError, ValueError):
            f = 0
        if f > 0:
            seen_bad = True
        elif seen_bad:
            drift_fixed = True
            break
    cov = _tag_coverage()

    stage = "蛋"
    if doc_runs >= 5 and fails < 3:
        stage = "幼体"
    if doc_runs >= 30 and fails < 10 and self_reviews >= 5:
        stage = "少年"
    if doc_runs >= 100 and fails < 20 and self_reviews >= 20 and drift_fixed:
        stage = "成年"
    if stage == "成年" and cov >= 0.45:
        stage = "传奇"

    # 下一阶段还差什么（面板上给人看，避免"为什么我不是成年"的困惑）
    need = []
    if stage == "蛋":
        # 别只说"去跑 doctor"——如果已经跑了很多次而是 failures 卡住，必须说清楚，
        # 否则用户看到"蛋"会以为系统没记录他的操作。
        if doc_runs < 5:
            need.append(f"doctor 还差 {5 - doc_runs} 次（≥5 次进幼体）")
        if fails >= 3:
            need.append(f"近 7 天 failures {fails} 条（需 <3 才能进幼体）")
    elif stage == "幼体":
        if doc_runs < 30:
            need.append(f"doctor 还差 {30 - doc_runs} 次")
        if fails >= 10:
            need.append(f"近 7 天 failures {fails} 条（需 <10）")
        if self_reviews < 5:
            need.append(f"self-review 还差 {5 - self_reviews} 次")
    elif stage == "少年":
        if doc_runs < 100:
            need.append(f"doctor 还差 {100 - doc_runs} 次")
        if fails >= 20:
            need.append(f"近 7 天 failures {fails} 条（需 <20）")
        if self_reviews < 20:
            need.append(f"self-review 还差 {20 - self_reviews} 次")
        if not drift_fixed:
            need.append("还没出现过「漂移被修复」的记录")
    elif stage == "成年":
        need.append(f"标签/实体覆盖率 {cov * 100:.0f}%（需 ≥45% 进传奇）")

    label = f"{stage}（doctor {doc_runs} 次 / failures {fails} 条）"
    # 跑了不少次却还在"蛋"：明说是被 failures 卡住，不是没在记录
    if stage == "蛋" and doc_runs >= 5:
        label += "·卡在 failures"
    try:
        _health = health_score(failures_7d=fails)
    except Exception:  # noqa: BLE001
        _health = None

    # IDEA-01: 成就系统 (Milestones) 自动计算
    achievements = _calculate_milestones(doc_runs, self_reviews, fails, cov)

    return {"stage": stage, "doctor_runs": doc_runs, "self_reviews": self_reviews,
            "failures_7d": fails, "coverage": round(cov, 3),
            "drift_fixed": drift_fixed, "next": need, "label": label,
            "health": _health, "achievements": achievements}


def _calculate_milestones(doc_runs: int, self_reviews: int, fails: int, cov: float) -> list:
    """计算系统心智成长里程碑奖章。"""
    try:
        import memory as _m
        mem_cnt = len(_m.load_all())
    except Exception:
        mem_cnt = 0
    try:
        skills_cnt = len(scan_skills())
    except Exception:
        skills_cnt = 0

    defs = [
        {"id": "first_words", "name": "初识啼鸣", "icon": "🌱", "desc": "初建记忆档案并开启相伴旅程", "unlocked": mem_cnt >= 1},
        {"id": "hundred_mems", "name": "百记聚沙", "icon": "📚", "desc": "记忆库积累超过 100 条生活与事实印记", "unlocked": mem_cnt >= 100},
        {"id": "five_hundred_mems", "name": "千丝成网", "icon": "🕸️", "desc": "记忆库超过 500 条，关联形成繁密思维网", "unlocked": mem_cnt >= 500},
        {"id": "doctor_master", "name": "千锤百炼", "icon": "🛡️", "desc": "执行健康体检与自查超过 30 次", "unlocked": doc_runs >= 30},
        {"id": "deep_reflection", "name": "深省明心", "icon": "🪞", "desc": "完成自我复盘与自省总结超过 3 次", "unlocked": self_reviews >= 3},
        {"id": "tool_collector", "name": "万象纳身", "icon": "⚙️", "desc": "发现并挂载跨宿主工具能力超过 10 项", "unlocked": skills_cnt >= 10},
        {"id": "high_order", "name": "秩序井然", "icon": "✨", "desc": "记忆结构化标签覆盖率达到 40% 以上", "unlocked": cov >= 0.40},
    ]
    return defs


def release_drift() -> dict:
    """发布漂移自检：**源码版本 vs 本机已安装副本**（doctor 用）。

    为什么要有这一项：v3.45 写好的护栏/空库熔断在本机根本没生效，装着的还是 v3.44——
    代码里有、运行时没有，却一路没人发现，因为 doctor 只查"包内自洽"（SKILL.md /
    package.json / metadata.yaml 三处互相对账），从不问"这台机器上跑的那份是哪一版"。

    返回 {source_version, copies, stale, ahead, unknown, drift, message}；
    doctor 只认 message 与 drift，其余给 --json 用。
    """
    src_ver = _copy_version(_g('_panel_root')()) or "未知"
    src_t = _ver_tuple(src_ver)
    copies = installed_copies()
    stale, ahead, unknown = [], [], []
    for c in copies:
        t = _ver_tuple(c.get("version"))
        if not t or not src_t:
            c["status"] = "unknown"
            unknown.append(c)
        elif t < src_t:
            c["status"] = "stale"
            stale.append(c)
        elif t > src_t:
            c["status"] = "ahead"
            ahead.append(c)
        else:
            c["status"] = "current"
    if not copies:
        msg = "未检测到已安装副本（这台机器只跑源码）"
    elif stale:
        c = stale[0]
        more = f" 等 {len(stale)} 个" if len(stale) > 1 else ""
        msg = (f"{c['label']} 装着 v{c['version']}、源码 v{src_ver}{more}——运行时用的是旧版；"
               f"升级：{_upgrade_hint(c)}")
    elif ahead:
        c = ahead[0]
        msg = (f"{c['label']} 装着 v{c['version']}，比源码 v{src_ver} 还新"
               f"（当前这份检出是旧的？确认一下在哪跑）")
    elif unknown:
        c = unknown[0]
        msg = (f"{c['label']} 版本读不出来（副本可能残缺）——"
               f"面板「检查更新 → 修复 DSH 副本」可补回交付物")
    else:
        msg = f"{len(copies)} 个已安装副本均为 v{src_ver}"
    return {
        "source_version": src_ver,
        "copies": copies,
        "stale": stale,
        "ahead": ahead,
        "unknown": unknown,
        "drift": bool(stale or ahead or unknown),
        "message": msg,
    }


def repair_dsh_lingshu_copy(profile_name: str | None = None,
                            force: bool = False) -> dict:
    """修复 DSH 里残缺的 lingshu-skill 副本（空壳目录 + 被移除的声明）。

    场景：dsh-market 在 DSH 运行时更新 lingshu-skill，pnpm 替换目录失败，
    商店把目录清空并从 bundles/dependencies 移除声明，只剩空壳目录被 DSH 占用。
    空目录可以直接写入（不触发占用锁），所以这里从面板所在的源仓库把交付物
    补写进去，并恢复 profile 的 bundles/dependencies 声明。DSH 下次启动就会
    自动加载，无需用户手动退出重装。

    返回 {ok, repaired, skipped, errors, updated_files}（force 模式下 updated_files 为各 profile 覆盖的文件数）
    """
    src = _g('_panel_root')()
    if not (src / "SKILL.md").is_file():
        return {"ok": False, "error": f"源目录缺少 SKILL.md：{src}",
                "repaired": [], "skipped": [], "errors": []}
    # 源版本号（dependencies 兜底值）
    try:
        src_pkg = json.loads((src / "package.json").read_text(encoding="utf-8-sig"))
        src_version = str(src_pkg.get("version", "0.0.0"))
    except Exception:
        src_version = "0.0.0"
    # 交付物清单：优先 manifest.json（发布范围），没有就全量复制
    manifest_files = None
    manifest_hashes = {}
    manifest_sizes = {}
    mf = src / "manifest.json"
    if mf.is_file():
        try:
            _mf = _g('_read_json')(mf).get("files") or {}
            manifest_files = set(_mf.keys())
            for _k, _v in _mf.items():
                manifest_hashes[_k] = _v.get("sha256")
                manifest_sizes[_k] = _v.get("size")
        except (OSError, ValueError):
            manifest_files = None

    def sha256_file(p: Path) -> str:
        """与 make_manifest 相同的规范形态哈希：CRLF→LF + 去 BOM（用于强制更新比对）。"""
        h = hashlib.sha256()
        size = 0
        first = True
        tail = b""
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                if first:
                    first = False
                    if chunk.startswith(b"\xef\xbb\xbf"):
                        chunk = chunk[3:]
                chunk = tail + chunk
                tail = chunk[-1:] if chunk.endswith(b"\r") else b""
                if tail:
                    chunk = chunk[:-1]
                chunk = chunk.replace(b"\r\n", b"\n")
                h.update(chunk)
                size += len(chunk)
        if tail:
            h.update(tail.replace(b"\r\n", b"\n"))
        return h.hexdigest()

    states = _g('dsh_lingshu_copy_state')()
    repaired, skipped, errors = [], [], []
    updated_files = {}
    for st in states:
        if profile_name and st["profile"] != profile_name:
            continue
        if st["state"] == "ok" and not force:
            skipped.append(st["profile"])
            continue
        if st["state"] == "not_installed":
            # 目录和声明都不存在 = 从来没装过，不是残缺，不修
            skipped.append(st["profile"])
            continue
        profile_dir = DSH_PROFILES_ROOT / st["profile"]
        pkg_dir = Path(st["path"])
        profile_pkg = profile_dir / "package.json"
        errs = []
        # 1) 补全/覆盖目录内容：
        #    普通修复（force=False）只处理 empty/partial，仅写缺失或 0 字节文件；
        #    强制更新（force=True）按 manifest 清单对所有文件做"内容不一致才覆盖"
        #    （sha256 相同跳过，避免无谓写锁），缺失照写，ok 状态也参与。
        copied = 0
        if force or st["state"] in ("empty", "partial"):
            try:
                pkg_dir.mkdir(parents=True, exist_ok=True)
                # 有 manifest 就直接遍历清单项（O(清单)，不扫 .git 等大目录）；
                # 没有 manifest 才 rglob 全仓，并跳过运行期垃圾目录。
                if manifest_files:
                    rels = sorted(manifest_files)
                else:
                    rels = []
                    skip_dirs = {".git", "__pycache__", "data", ".tmp_refs",
                                 ".screenshots", "node_modules"}
                    for item in src.rglob("*"):
                        if not item.is_file():
                            continue
                        rel = item.relative_to(src).as_posix()
                        if any(part in skip_dirs for part in Path(rel).parts):
                            continue
                        if _is_runtime_junk(rel, item.name):
                            continue
                        rels.append(rel)
                for rel in rels:
                    target = pkg_dir / rel
                    if not force and target.exists() and target.stat().st_size > 0:
                        continue
                    src_file = src / rel
                    if not src_file.is_file():
                        continue
                    if force and target.is_file():
                        try:
                            if (sha256_file(target) == manifest_hashes.get(rel)
                                    and target.stat().st_size
                                    == manifest_sizes.get(rel)):
                                continue  # 内容一致，跳过避免无谓写锁
                        except OSError:
                            pass  # 读取失败则直接覆盖
                    target.parent.mkdir(parents=True, exist_ok=True)
                    try:
                        shutil.copy2(src_file, target)
                        copied += 1
                    except OSError as e:
                        errs.append(f"{rel}: {e}")
                if copied == 0 and st["state"] == "empty" and not force:
                    errs.append("没有复制任何文件（可能全部被占用）")
            except Exception as e:
                errs.append(f"补全目录失败：{e}")
        if force:
            updated_files[st["profile"]] = copied
        # 2) 恢复 profile 的 bundles / dependencies 声明
        if st["state"] in ("empty", "partial", "missing_bundle", "missing_dep"):
            try:
                meta = json.loads(profile_pkg.read_text(encoding="utf-8-sig"))
                dsh = meta.setdefault("dsh", {})
                prof = dsh.setdefault("profile", {})
                bundles = list(prof.get("bundles") or [])
                changed = False
                if "lingshu-skill" not in bundles:
                    bundles.append("lingshu-skill")
                    prof["bundles"] = bundles
                    changed = True
                deps = meta.setdefault("dependencies", {})
                if "lingshu-skill" not in deps:
                    # 优先用 lockfile 里的原始 specifier（与 lockfile 对齐，pnpm 不会重解析）
                    spec = _dsh_lockfile_specifier(profile_dir, "lingshu-skill")
                    deps["lingshu-skill"] = spec or src_version
                    changed = True
                if changed:
                    _brain().atomic_json(profile_pkg, meta)
            except Exception as e:
                errs.append(f"恢复声明失败：{e}")
        if errs:
            errors.append({"profile": st["profile"], "errors": errs})
        else:
            repaired.append(st["profile"])
        _brain().log_event("growth",
                        f"DSH 副本修复 {st['profile']}: state={st['state']} "
                        f"→ {'ok' if not errs else 'errors'}")
    result = {"ok": not errors, "repaired": repaired, "skipped": skipped, "errors": errors}
    if force:
        result["updated_files"] = updated_files
    return result


def _skill_roots() -> list:
    """(来源标签, 目录) 列表：自己写的在最前，其余按宿主名标注。

    v6.41.53：补 `LINGSHU_SKILL_DIR` 环境变量根（便于测试与自定义装机位置）。
    注意 `_g()` 可能返回 (标签, Path) 元组 —— 统一取 Path。
    """
    def _p(v):
        if isinstance(v, Path):
            return v
        if isinstance(v, (tuple, list)):
            if len(v) == 2 and isinstance(v[1], Path):
                return v[1]
            for el in v:
                r = _p(el)
                if r is not None:
                    return r
        return None

    _base = _p(_g('SKILLS_DIR'))
    roots = [("自己", _base)] if _base is not None else []
    seen = {str(_base)} if _base is not None else set()

    # 环境变量优先（测试/自定义）
    _env = (os.environ.get("LINGSHU_SKILL_DIR") or "").strip()
    if _env:
        ep = Path(_env)
        if str(ep) not in seen:
            seen.add(str(ep))
            roots.append(("环境变量", ep))

    try:
        for r in _g('_global_roots')():
            if str(r) in seen:
                continue
            seen.add(str(r))
            roots.append((_g('_root_label')(r), r))
    except Exception:
        pass
    return roots


def _count_skills(root: Path) -> int:
    """目录下有多少个技能（子目录里有 SKILL.md）。"""
    try:
        return sum(1 for _ in root.glob("*/SKILL.md"))
    except OSError:
        return 0


def skill_roots() -> list:
    """所有技能根目录的清单：标签、路径、是否存在、是否自定义、技能数量。"""
    custom = {str(p) for p in _g('_config_roots')()}
    out = []
    for label, root in _g('_skill_roots')():
        out.append({
            "label": label,
            "path": str(root),
            "exists": root.is_dir(),
            "custom": str(root) in custom,
            "count": _count_skills(root) if root.is_dir() else 0,
            "writable": not _brain().READONLY,
        })
    return out


def add_skill_root(path: str) -> dict:
    """把用户手动指定的目录登记为技能根目录（写进 config.json 的 skill_roots）。"""
    raw = (path or "").strip().strip('"').strip("'")
    if not raw:
        raise ValueError("要给出一个目录路径")
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = (Path.cwd() / p)
    try:
        p = p.resolve()
    except OSError:
        pass
    if not p.is_dir():
        raise ValueError(f"目录不存在：{p}")
    roots = [str(x) for x in _g('_config_roots')()]
    if str(p) in roots:
        return {"path": str(p), "added": False, "reason": "已经在列表里了", "count": _count_skills(p)}
    roots.append(str(p))
    _brain().config_set("skill_roots", roots)
    _brain().log_event("skill", f"添加技能根目录 {p}")
    return {"path": str(p), "added": True, "count": _count_skills(p)}


def remove_skill_root(path: str) -> dict:
    """从配置里移除一个自定义技能根目录（不动磁盘上的文件）。"""
    raw = (path or "").strip()
    if not raw:
        raise ValueError("要给出一个目录路径")
    target = str(Path(raw).expanduser())
    try:
        target = str(Path(raw).expanduser().resolve())
    except OSError:
        pass
    roots = [str(x) for x in _g('_config_roots')()]
    keep = []
    hit = False
    for r in roots:
        same = r == target
        if not same:
            try:
                same = str(Path(r).resolve()) == target
            except OSError:
                same = False
        if same:
            hit = True
        else:
            keep.append(r)
    if not hit:
        raise KeyError(f"这个目录不在自定义列表里：{raw}")
    if keep:
        _brain().config_set("skill_roots", keep)
    else:
        _brain().config_unset("skill_roots")
    _brain().log_event("skill", f"移除技能根目录 {target}")
    return {"path": target, "removed": True, "remaining": len(keep)}


def scan_skills(root_filter: str | None = None) -> list:
    """扫描所有技能根目录，列出发现的技能（跨宿主可用）。"""
    want = (root_filter or "").strip()
    out, seen = [], set()
    reg = load_registry()
    for label, root in _g('_skill_roots')():
        if want and str(root) != want and label != want:
            continue
        if not root.is_dir():
            continue
        for p in sorted(root.glob("*/SKILL.md")):
            name = p.parent.name
            key = (name, str(root))
            if key in seen:
                continue
            seen.add(key)
            try:
                meta, body = _g('parse_frontmatter')(p.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeDecodeError):
                meta, body = {}, ""
            # 注册表键是 _require_slug 归一化后的（set_skill_enabled 写入口径），
            # 目录名含大写/下划线时按原文查会静默 miss（审计 P2：键名口径不一）。
            enabled = reg.get(_g('_require_slug')(name), {}).get("enabled", True)
            out.append({
                "name": meta.get("name") or name,
                "dir": name,
                "source": label,
                "root": str(root),
                "description": meta.get("description", ""),
                "version": str(meta.get("version") or ""),
                "path": str(p),
                "self": (name or "").lower() in _SELF_NAMES,
                "enabled": enabled,
            })
    return out


def set_skill_enabled(name: str, enabled: bool) -> dict:
    """开启或关闭一个技能（影响其是否被注入 context）。"""
    name = _g('_require_slug')(name)
    with _brain()._locked(_g('SKILL_REG')):
        reg = load_registry()
        old = reg.get(name) or {}
        # 注意：使用 update 模式以保留其他元数据
        reg[name] = {**old, "enabled": bool(enabled), "updated": _brain().now_ts()}
        save_registry(reg)
    return {"name": name, "enabled": bool(enabled)}

def search_skills(query: str, limit: int = 12) -> list:
    """在「我自己写的技能」和「全局技能目录」里找能用的工具。"""
    q = (query or "").strip().lower()
    words = [w for w in re.split(r"[\s,，、;；/]+", q) if len(w) >= 2]
    out = []
    for source, root in _g('_skill_roots')():
        if not root.exists():
            continue
        for p in sorted(root.glob("*/SKILL.md")):
            try:
                meta, body = _g('parse_frontmatter')(p.read_text(encoding="utf-8-sig"))
            except OSError:
                continue
            name = meta.get("name") or p.parent.name
            desc = meta.get("description", "")
            if not q:
                score = 1.0
            else:
                score = 0.0
                low = f"{name} {desc}".lower()
                if q in name.lower():
                    score += 3.0
                if q in desc.lower():
                    score += 2.0
                score += min(2.0, body.lower().count(q) * 0.4)
                score += sum(0.8 for w in words if w in low)
                if score <= 0:
                    continue
            out.append({
                "name": name,
                "source": source,
                "description": desc,
                "path": str(p),
                "score": round(score, 2),
                "self": (name or "").lower() in _SELF_NAMES,
            })
    out.sort(key=lambda x: (x["score"], x["source"] == "自己"), reverse=True)
    return out[:limit]


def search_dsh_plugins(query: str, limit: int = 12) -> list:
    """只读检索 DSH 插件（按名字/描述匹配）。用于「这个能力 DSH 里有没有现成的」。"""
    q = (query or "").strip().lower()
    words = [w for w in re.split(r"[\s,，、;；/]+", q) if len(w) >= 2]
    out = []
    for p in list_dsh_plugins():
        if not q:
            score = 1.0
        else:
            low = f"{p['name']} {p['description']}".lower()
            score = 0.0
            if q in p["name"].lower():
                score += 3.0
            if q in p["description"].lower():
                score += 2.0
            score += sum(0.8 for w in words if w in low)
            if score <= 0:
                continue
        item = dict(p)
        item["score"] = round(score, 2)
        out.append(item)
    out.sort(key=lambda x: x["score"], reverse=True)
    return out[:limit]


def locate_skill(name: str, root: str | None = None) -> dict:
    """按名字定位技能：先找自己写的，再找全局目录。root 可限定只在某个目录/标签里找。"""
    name = (name or "").strip()
    if not name:
        raise ValueError("要给出技能名")
    name = _g('_require_slug')(name)   # 归一化 + 防路径穿越，与 read_skill 保持一致
    want = (root or "").strip()
    for source, r in _g('_skill_roots')():
        if want and str(r) != want and source != want:
            continue
        p = r / name / "SKILL.md"
        if p.is_file():
            meta, body = _g('parse_frontmatter')(p.read_text(encoding="utf-8-sig"))
            return {"name": meta.get("name") or name, "source": source, "meta": meta,
                    "body": body, "path": str(p)}
    raise KeyError(f"没有这个技能：{name}")


def use_skill(name: str, max_chars: int = 6000, root: str | None = None) -> dict:
    """把别人的技能读出来直接用：给步骤、路径、原文。"""
    sk = locate_skill(name, root=root)
    body = sk["body"]
    clipped = body[:max_chars]
    return {"name": sk["name"], "source": sk["source"], "description": sk["meta"].get("description", ""),
            "path": sk["path"], "body": clipped,
            "truncated": len(body) > max_chars}


def borrow_skill(name: str, as_name: str = "", note: str = "", force: bool = False,
                 root: str | None = None) -> dict:
    """借鉴一个现成技能：把它变成自己的版本，写上出处，再记一条进化。"""
    sk = locate_skill(name, root=root)
    if sk["source"] == "自己":
        raise ValueError("这是你自己写的技能，直接用 skill edit 改就行，不用借鉴")
    target = (as_name or "").strip()
    if target:
        # 先用 create_skill 同一套归一化；特殊字符才退化成 hash 名，大小写/空格不该被杀
        try:
            target = _g('_require_slug')(target)
        except ValueError:
            target = "borrowed-" + hashlib.sha1(name.encode("utf-8")).hexdigest()[:6]
    else:
        target = _g('_require_slug')(name)
    desc = f"借鉴自 {name}：{sk['meta'].get('description', '')}".strip()
    body = sk["body"].rstrip()
    body += f"\n\n## 出处\n借鉴自技能 `{name}`（{sk['path']}）。"
    if note.strip():
        body += f"\n\n## 我为什么借它\n{note.strip()}"
    res = create_skill(target, desc, body, overwrite=force, origin=f"borrowed:{name}")
    _g('log_evolution')("skill", f"借鉴技能 {name}", f"生成了自己的版本 {target}；{note.strip() or '按原步骤改写'}",
                  [sk["path"], res["path"]])
    return res





# ---------------------------------------------------------------- HOME 派生路径


def _ucf():
    """UPDATE_CACHE_FILE 的调用期解析（导入期 _g('HOME') 不可用，占位 None）。

    v6.30.1 修复：原实现 `if _ucf() is None` 是无限递归（自己调自己），
    一旦走进分支必 RecursionError；此前只靠 recompute_home() 在导入后把
    模块级 UPDATE_CACHE_FILE 填成真路径才没炸。现改为检查模块级变量本身。
    """
    global UPDATE_CACHE_FILE
    if UPDATE_CACHE_FILE is None:
        UPDATE_CACHE_FILE = _g('HOME') / "update_check.json"
    return UPDATE_CACHE_FILE


def recompute_home() -> None:
    """HOME 切换后重算本模块的派生路径（growth._recompute_home 末尾调用）。"""
    global UPDATE_CACHE_FILE
    UPDATE_CACHE_FILE = _g('HOME') / "update_check.json"
    return UPDATE_CACHE_FILE
