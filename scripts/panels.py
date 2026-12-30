#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""灵枢 自定义面板管理：目录扫描、manifest 校验、激活、本机市场、上传/安装/删除。

面板约定（规范详见 docs/panel-api.md）：
- 已安装目录：brain.HOME / "panels"，每个面板一个子目录 <面板名>/；
- 面板市场目录：brain.HOME / "panel-market"（本机共享库，拷贝目录即可流通，
  本项目无云端后端，市场 = 本机目录，不假装有真云市场）；
- 子目录必须含 panel.json（manifest）：{"name","title","version","entry","lingshu_api"}；
- 内置默认面板是 assets/panel.html，永远存在、不可删除（name = "default"）；
- 激活状态记在 config.json 的 "panel.active"（缺省 = 内置默认面板）；
- 前端外壳（默认面板）启动时拉 /api/panels，active 非 default 就用 iframe 热加载
  自定义面板，出错/超时自动回退——后端只负责如实报告面板状态，兜底在前端。

只依赖标准库 + brain（core），供 panel_server.py 转发调用。
"""

from __future__ import annotations

import io
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import brain  # noqa: E402  (core.py 的 re-export，含 HOME / load_config / atomic_json)

# 内置默认面板名：面板列表里排在最前，标记「内置」，不可删除/上传
DEFAULT_NAME = "default"
# 静态文件白名单扩展名：超出者 GET /api/panels/file 一律 403（防源码/凭据外带）
FILE_WHITELIST = {".html", ".htm", ".js", ".css", ".json", ".png", ".jpg", ".jpeg",
                  ".svg", ".ico", ".gif", ".webp", ".woff", ".woff2", ".ttf", ".map"}
# manifest name 规则：小写字母/数字/连字符/下划线/中文，1~32 字符
# 中文允许是产品决定：面板名直接当目录名，用户可见可读比纯 ASCII 更友好
_NAME_RE = re.compile(r"^[a-z0-9-_\u4e00-\u9fff]{1,32}$")
# 当前支持的 API 版本：manifest.lingshu_api 必须等于 1（未来不兼容时升版本号）
SUPPORTED_API = 1
# zip 解压防护：解压后总大小 ≤ 50MB、文件数 ≤ 500（zip bomb / 磁盘塞爆）
ZIP_MAX_TOTAL = 50 * 1024 * 1024
ZIP_MAX_FILES = 500


# ---------------------------------------------------------------- 目录与路径

def panels_dir() -> Path:
    """已安装面板根目录：brain.HOME/panels（懒创建，只读模式下不创建）。"""
    d = brain.HOME / "panels"
    if not brain.READONLY:
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    return d


def market_dir() -> Path:
    """面板市场（本机共享库）目录：brain.HOME/panel-market。

    流通方式：整目录拷贝 / zip 互相传——文档里写清楚，不假装有云端市场。
    """
    d = brain.HOME / "panel-market"
    if not brain.READONLY:
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    return d


# v6.41.76：插件商店的**外置推荐清单**目录。
# 为什么外置：_RECOMMENDED_PLUGINS 写死在 panels.py 里，灵枢一更新就被覆盖，
# 用户自己加/改的推荐插件会丢。放到 brain.HOME/plugin-store（用户数据目录）
# 后，发版不会动它；每次 list 时与本文件内置清单合并。
STORE_DIR_NAME = "plugin-store"


def store_dir() -> Path:
    """插件商店外置清单目录：brain.HOME/plugin-store（懒创建）。"""
    d = brain.HOME / STORE_DIR_NAME
    if not brain.READONLY:
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    return d


def _store_seed_dir() -> Path:
    """仓库自带的种子清单（data/plugin-store/）：用户数据目录为空时拷过去。"""
    return Path(__file__).resolve().parent.parent / "data" / "plugin-store"


def _seed_store_catalog() -> None:
    """用户数据目录里还没有任何清单时，用仓库种子初始化一次（之后归用户）。"""
    sd = store_dir()
    if brain.READONLY or not sd.is_dir():
        return
    src = _store_seed_dir()
    if not src.is_dir():
        return
    # v6.41.76 修：按「种子文件名是否已存在」逐个判断，而不是「目录里有没有任何
    # json」——否则一个坏 json 会永久挡住一次性 seed。已存在的文件绝不覆盖（归用户）。
    for f in sorted(src.glob("*.json")):
        dst = sd / f.name
        if dst.exists():
            continue
        tmp = dst.with_suffix(dst.suffix + ".seedtmp")
        try:
            # 原子写：先写临时文件再替换，进程被杀也不留半截文件
            tmp.write_text(f.read_text(encoding="utf-8-sig"), encoding="utf-8")
            os.replace(str(tmp), str(dst))
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass


def _load_store_entries() -> list:
    """读 brain.HOME/plugin-store/*.json 里的推荐插件条目。

    文件格式：JSON 数组（每条同 _RECOMMENDED_PLUGINS 的字段），或 {"plugins": [...]}。
    坏文件/坏条目一律跳过（商店页绝不能被用户手改坏的数据弄崩）。
    条目 id 一律**归一化为字符串**（dict/list/int 的 id 直接跳过或用 str），
    避免 `eid in seen` 抛 TypeError 把整个商店接口打崩。
    字段类型也做安全归一：tags/steps 非 list → 丢空；只保留已知字符串字段。
    """
    rows = []
    try:
        files = sorted(store_dir().glob("*.json"))
    except OSError:
        return rows

    def _norm_entry(it: dict) -> dict | None:
        raw_id = it.get("id")
        if raw_id is None or isinstance(raw_id, (dict, list)):
            return None           # 无 id / 复合类型 id：跳过
        eid = str(raw_id).strip()  # int/float 也转字符串
        if not eid:
            return None
        d = dict(it)
        d["id"] = eid
        # tags/steps 必须是 list，否则前端 .map 会 TypeError
        if "tags" in d and not isinstance(d["tags"], list):
            d["tags"] = []
        if "steps" in d and not isinstance(d["steps"], list):
            d["steps"] = []
        # 其余展示字段非字符串时丢弃（避免把 dict 塞进 HTML 转义函数）
        for k in ("name", "title", "url", "author", "license", "summary", "why", "install", "note"):
            if k in d and not isinstance(d[k], str):
                d.pop(k, None)
        return d

    for f in files:
        try:
            data = json.loads(f.read_text(encoding="utf-8-sig", errors="replace"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            data = data.get("plugins")
        if not isinstance(data, list):
            continue
        for it in data:
            if not isinstance(it, dict):
                continue
            ne = _norm_entry(it)
            if ne is not None:
                rows.append(ne)
    return rows


def _panel_path(root: Path, name: str) -> Path:
    """面板目录拼路径。name 已过正则校验，天然无路径分隔符，这里再防一层。"""
    if not _NAME_RE.match(name or ""):
        raise ValueError("非法面板名")
    return root / name


def _safe_rel(panel_root: Path, rel: str) -> Path:
    """相对路径规范化后必须仍在 panel_root 内（防 .. 逃逸），返回绝对路径。"""
    p = (panel_root / rel).resolve()
    if not (p == panel_root.resolve() or panel_root.resolve() in p.parents):
        raise PermissionError("路径越出面板目录")
    return p


# ---------------------------------------------------------------- manifest

def _load_manifest(panel_root: Path) -> dict:
    """读并校验 panel.json。任何问题抛 ValueError（调用方转为 invalid 状态）。"""
    mf = panel_root / "panel.json"
    if not mf.exists():
        raise ValueError("缺少 panel.json")
    try:
        data = json.loads(mf.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        raise ValueError(f"panel.json 解析失败：{exc}")
    if not isinstance(data, dict):
        raise ValueError("panel.json 必须是对象")
    name = str(data.get("name") or "")
    if not _NAME_RE.match(name):
        raise ValueError(f"name 不合法（小写字母/数字/-/_/中文，1~32 字符）：{name!r}")
    if name != panel_root.name:
        raise ValueError(f"name ({name}) 与目录名 ({panel_root.name}) 不一致")
    if not str(data.get("title") or "").strip():
        raise ValueError("缺少 title（展示名）")
    api_ver = data.get("lingshu_api")
    if api_ver != SUPPORTED_API:
        raise ValueError(f"lingshu_api 必须为 {SUPPORTED_API}，当前是 {api_ver!r}")
    entry = str(data.get("entry") or "index.html")
    if entry.startswith(("/", "\\")) or ".." in Path(entry).parts or Path(entry).is_absolute():
        raise ValueError(f"entry 不允许绝对路径或 ..：{entry!r}")
    if not (panel_root / entry).is_file():
        raise ValueError(f"entry 文件不存在：{entry}")
    return {
        "name": name,
        "title": str(data.get("title") or name),
        "version": str(data.get("version") or "0.0.0"),
        "author": str(data.get("author") or ""),
        "description": str(data.get("description") or ""),
        "entry": entry,
    }


def _scan_dir(root: Path, source: str) -> list:
    """扫描一个面板根目录（installed 或 market）→ 面板条目列表。

    坏面板 valid=False 照样列出（用户能看见并删除），绝不抛异常影响其他面板。
    """
    items: list = []
    if not root.exists():
        return items
    for d in sorted(root.iterdir()):
        if d.name.startswith(".") or not d.is_dir():
            continue  # 隐藏目录/文件、zip 都不按面板目录算
        try:
            mf = _load_manifest(d)
            items.append({**mf, "valid": True, "invalid_reason": "", "source": source,
                          "dir": str(d), "has_entry": True})
        except ValueError as exc:
            # 损坏面板：不参与加载，但留在管理列表里供用户删除/修复
            items.append({"name": d.name, "title": d.name, "version": "?", "author": "",
                          "description": "", "entry": "", "valid": False,
                          "invalid_reason": str(exc), "source": source,
                          "dir": str(d), "has_entry": False})
        except OSError:
            continue  # 目录读不了（权限/被占用）：跳过，不影响其他面板
    return items


def _scan_market_zips(root: Path) -> list:
    """市场目录里的 zip 也列出来（source=market-zip），安装时现场解压校验。"""
    items: list = []
    if not root.exists():
        return items
    for f in sorted(root.glob("*.zip")):
        try:
            # zip 名去扩展名当展示名；真实 name 安装时从包内 manifest 读
            items.append({"name": f.stem, "title": f.stem, "version": "?", "author": "",
                          "description": "zip 安装包（安装时解压校验）", "entry": "",
                          "valid": True, "invalid_reason": "", "source": "market-zip",
                          "dir": str(f), "has_entry": False, "zip": True})
        except OSError:
            continue
    return items


# ---------------------------------------------------------------- 列表/读取

def list_panels() -> dict:
    """GET /api/panels 的返回体：active + 已安装列表 + 目录路径。"""
    builtin = {
        "name": DEFAULT_NAME, "title": "内置默认面板", "version": "builtin",
        "author": "灵枢", "description": "随灵枢本体发布的默认面板（assets/panel.html）",
        "entry": "panel.html", "valid": True, "invalid_reason": "",
        "source": "builtin", "dir": "assets", "has_entry": True,
    }
    items = [builtin] + _scan_dir(panels_dir(), "installed")
    active = _active_name()
    return {
        "active": active or DEFAULT_NAME,
        "panels": items,
        "installed_dir": str(panels_dir()),
        "market_dir": str(market_dir()),
    }


def list_market() -> dict:
    """GET /api/panels/market 的返回体：本机市场目录扫描结果（无云端，纯本机）。"""
    root = market_dir()
    return {"market_dir": str(root), "panels": _scan_dir(root, "market"),
            "zips": _scan_market_zips(root)}


def _active_name() -> str | None:
    """当前激活的自定义面板名；未激活/激活的是默认面板 → None。"""
    try:
        v = brain.load_config().get("panel.active")
    except Exception:
        return None
    return str(v) if v else None


def check_entry(name: str) -> str:
    """activate 前预检：manifest+entry 都能过则返回 ""，否则返回错误原因。"""
    try:
        _load_manifest(_panel_path(panels_dir(), name))
        return ""
    except Exception as exc:
        return str(exc)


# ---------------------------------------------------------------- 动作

def _save_active(name: str | None) -> None:
    """把激活面板写进 config.json（加锁读改写，与 CLI 并发写安全）。"""
    with brain._locked(brain.HOME / "config.json"):
        cfg = brain.load_config()
        if name:
            cfg["panel.active"] = name
        else:
            cfg.pop("panel.active", None)
        brain.atomic_json(brain.HOME / "config.json", cfg)


def activate(name: str) -> None:
    """激活自定义面板（热切换：前端拉列表后换 iframe，服务进程不动）。"""
    if name in ("", DEFAULT_NAME, "None"):
        _save_active(None)
        return
    err = check_entry(name)
    if err:
        raise ValueError(f"面板无法加载：{err}")
    _save_active(name)


def deactivate() -> None:
    """回到内置默认面板。"""
    _save_active(None)


def delete(name: str, source: str) -> None:
    """删除 installed 或 market 里的面板目录；激活中的面板不允许删（400）。"""
    if name == DEFAULT_NAME:
        raise ValueError("内置默认面板不可删除")
    root = panels_dir() if source == "installed" else market_dir()
    d = _panel_path(root, name)
    if not d.exists():
        raise ValueError(f"面板不存在：{name}")
    if source == "installed" and _active_name() == name:
        raise ValueError("该面板正在使用中，请先切换回默认面板再删除")
    # 只移不删：面板目录整棵移进程序目录的「垃圾桶」，带时间戳，用户自己清。
    # （原先是 shutil.rmtree —— 违反「只移不删」的规矩，删了无法捞回。）
    trash_root = _panel_trash_dir()
    dst = trash_root / f"{time.strftime('%Y%m%d-%H%M%S')}_{d.name}"
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(d), str(dst))


def _panel_trash_dir() -> Path:
    """垃圾桶根目录：程序目录下的「垃圾桶/panels」。"""
    return Path(__file__).resolve().parent.parent / "垃圾桶" / "panels"


def upload(name: str) -> dict:
    """上传 = 把已安装面板「剪切移动」到市场目录（shutil.move）。

    目标已存在 → FileExistsError（server 层转 409，提示改名）。
    LS-072（v5.67）：禁止上传当前激活面板！
    """
    # LS-072: 激活面板不允许上传（移走后 config 指向不存在的目录）
    if _active_name() == name:
        raise ValueError("该面板正在使用中，请先切换回默认面板再上传")
    src = _panel_path(panels_dir(), name)
    if not src.exists():
        raise ValueError(f"已安装面板不存在：{name}")
    _load_manifest(src)  # 损坏面板不允许上传分享
    dst = _panel_path(market_dir(), name)
    if dst.exists():
        raise FileExistsError(f"市场里已有同名面板：{name}")
    shutil.move(str(src), str(dst))
    return {"ok": True, "market": str(dst)}


def install(name: str) -> dict:
    """从市场安装到已安装目录。

    市场里的分享源用「复制」保留（供本机其他用户/下次继续安装）；
    目标已存在 → FileExistsError（409）；zip 形式则现场解压校验后落位。
    """
    mroot = market_dir()
    mdir = _panel_path(mroot, name)
    if mdir.exists():
        mf = _load_manifest(mdir)  # 先校验再装：坏面板不落盘
        dst = _panel_path(panels_dir(), mf["name"])
        if dst.exists():
            raise FileExistsError(f"已安装目录里已有同名面板：{mf['name']}")
        shutil.copytree(mdir, dst)
        return {"ok": True, "name": mf["name"], "title": mf["title"],
                "version": mf["version"]}
    zpath = _panel_path(mroot, name)
    if not zpath.exists():
        zpath = mroot / f"{name}.zip"
    if zpath.suffix.lower() != ".zip" or not zpath.exists():
        raise ValueError(f"市场里没有该面板（目录或 zip）：{name}")
    # zip 安装：解到临时目录校验 manifest 通过后再落位（坏包不留垃圾）
    return _install_zip(zpath)


def _install_zip(zpath: Path) -> dict:
    """解压市场 zip 安装：总量/文件数/路径三重防护，manifest 校验后才落位。"""
    data = zpath.read_bytes()
    # LS-070（v5.67）：为每次面板安装使用独立临时目录！
    # 旧代码用固定 ".tmp-install"，并发安装会互删或交叉读取内容。
    import uuid
    tmp = panels_dir() / f".tmp-install-{uuid.uuid4().hex[:8]}"
    tmp.mkdir(parents=True)
    try:
        _extract_zip_safe(data, tmp)
        # 定位 zip 里的 panel.json：根目录/顶层目录都兼容
        for cand in [tmp, *sorted(tmp.iterdir())]:
            if (cand / "panel.json").is_file():
                try:
                    mf = _load_manifest(cand)
                except ValueError:
                    continue
                dst = _panel_path(panels_dir(), mf["name"])
                if dst.exists():
                    raise FileExistsError(f"已安装目录里已有同名面板：{mf['name']}")
                shutil.move(str(cand), str(dst))
                return {"ok": True, "name": mf["name"], "title": mf["title"],
                        "version": mf["version"]}
        raise ValueError("zip 内未找到有效的 panel.json")
    finally:
        # 仅清理本次安装自身的临时目录，绝不影响并发安装的其他实例
        shutil.rmtree(tmp, ignore_errors=True)


def _extract_zip_safe(data: bytes, dest: Path) -> None:
    """安全解压 zip：总量/文件数/路径/扩展名四重防护（zip bomb 与路径逃逸）。"""
    # LS-069（v5.67）：允许面板包包含合法 JavaScript 资源！
    # 旧代码遗漏了 .js（面板可能需要 app.js），但 FILE_WHITELIST 和静态服务
    # 的扩展名映射里已有 .js——统一安装与静态服务白名单。
    allowed_ext = {".json", ".html", ".htm", ".css", ".js", ".svg", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".txt", ".md"}
    total = 0
    count = 0
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        dest_real = dest.resolve()
        for info in z.infolist():
            nm = info.filename
            if nm.startswith("/") or ".." in Path(nm).parts or (len(nm) > 1 and nm[1] == ":"):
                raise ValueError(f"zip 内含非法路径：{nm!r}")
            # 白名单校验：解析后的绝对路径必须仍在目标目录内（双写绕过/链接条目兜底）
            if not (dest_real / nm).resolve().is_relative_to(dest_real):
                raise ValueError(f"zip 内路径逃逸：{nm!r}")
            if not nm.endswith("/"):
                ext = Path(nm).suffix.lower()
                if ext not in allowed_ext:
                    raise ValueError(f"zip 内含不允许的文件类型：{nm!r}（仅允许静态资源）")
            total += info.file_size
            if total > ZIP_MAX_TOTAL:
                raise ValueError("zip 解压后超过 50MB 上限")
            count += 1
            if count > ZIP_MAX_FILES:
                raise ValueError("zip 文件数超过 500 上限")
        # v6.32.4（LS3-233）：info.file_size 是 zip 头里可伪造的数字，
        # 光靠它统计挡不住 zip bomb（压制比可达 1000:1）。改为**边解压边按真实
        # 落盘字节计数**，超限立刻中止并清理。
        _real = 0
        for info in z.infolist():
            if info.filename.endswith("/"):
                continue
            target = Path(dest) / info.filename
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                with z.open(info) as src_fp, open(target, "wb") as out_fp:
                    while True:
                        chunk = src_fp.read(64 * 1024)
                        if not chunk:
                            break
                        _real += len(chunk)
                        if _real > ZIP_MAX_TOTAL:
                            raise ValueError("zip 实际解压后超过 50MB 上限（可能为压缩炸弹）")
                        out_fp.write(chunk)
            except ValueError:
                raise
            except OSError as exc:
                raise ValueError(f"解压失败：{info.filename!r}（{exc}）") from exc
        # LS2-128（v5.87）：SVG XML 实体清洗——解压后扫描所有 .svg，
        # 含 <script>、外链实体（<!ENTITY 引用 SYSTEM）或 on* 事件属性的
        # 一律拒装（SVG 可承载脚本，浏览器直接打开即执行 = XSS 载体）。
        import re as _re
        for svg in dest.rglob("*.svg"):
            try:
                body = svg.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if _re.search(r"<script[\s>]", body, _re.I):
                raise ValueError(f"SVG 含 <script> 标签，拒绝安装：{svg.name}")
            if _re.search(r"<!ENTITY[^>]*SYSTEM", body, _re.I):
                raise ValueError(f"SVG 含外部实体声明（XXE 向量），拒绝安装：{svg.name}")
            if _re.search(r"\son\w+\s*=", body, _re.I):
                raise ValueError(f"SVG 含 on* 事件属性，拒绝安装：{svg.name}")


# ---------------------------------------------------------------- 拓展商店（宿主适配插件）

# 项目内随包分发的适配插件目录：kind → (相对路径, 宿主名)
# usage = 装完之后的接入教程（面板拓展卡片展示）；复制路径等操作由用户手动完成
_BUILTIN_EXTENSIONS = [
    {"id": "astrbot_plugin_lingshu", "host": "AstrBot", "rel": "scripts/astrbot_plugin_lingshu",
     "title": "灵枢记忆桥", "desc": "把群聊/私聊记忆接入 AstrBot，含群友隐私保护"
     "（本人同意才能对外分享关于自己的记忆）。subprocess 进程隔离调用灵枢 CLI。",
     "usage": "① 点击「安装」→ 插件被导出到 ~/.brain-memory/extensions/installed/"
              "astrbot_plugin_lingshu/；② 把整个目录复制到 AstrBot 的 data/plugins/ 下；"
              "③ 在 AstrBot 插件管理页重载（或重启 AstrBot）；④ 群/私聊发送"
              "「lingshu 帮助」验证接入，可用指令：lingshu 记住/找回/同意/拒绝/忘记。"},
    {"id": "lingshu-startup", "host": "cordis (Koishi)", "rel": "cordis-plugin/lingshu-startup",
     "title": "灵枢启动器", "desc": "宿主启动时通过 brain.py startup 注入灵枢会话上下文。",
     "usage": "① 点击「安装」→ 插件被导出到 ~/.brain-memory/extensions/installed/"
              "lingshu-startup/；② 把整个目录复制到 Koishi/cordis 的插件目录并安装依赖；"
              "③ 在 Koishi 控制台「插件配置」里启用 lingshu-startup；"
              "④ 重启后机器人收到首条消息即自动注入灵枢记忆上下文。"},
    # v6.41.78（用户要求）：社交身体层插件也进「宿主适配插件」商店（可一键安装到本地）。
    # 注意：这些是 **DSH 插件**（装进 DSH 宿主本体），不是 AstrBot/Koishi 那种纯目录插件。
    # 点「安装」= 从 npm 下载包内容到 ~/.brain-memory/extensions/installed/<id>/，
    # 真正的宿主接入仍需在 DSH 里执行 `dsh plugin add`（面板进程不能安全自装进 DSH 并重启）。
    {"id": "dsh-fish-soul", "host": "DSH（社交身体层）", "npm_pkg": "dsh-fish-soul",
     "title": "肥鱼 · 社交身体层（QQ/B站/抖音/语音/表情包）",
     "desc": "给灵枢配一个「会过日子的身体」：QQ（SnowLuma/OneBot 11）私聊群聊、B站/抖音私信、"
             "语音收发、表情包与群梗。灵枢管记忆与判断，肥鱼管在社交软件里怎么说话、怎么主动找你。",
        "usage": "① 点「安装」→ 自动下载并**接入 DSH profile**（dsh plugin add），重启 DSH 后左侧栏/设置页出现「鱼」面板；"
                  "② 想让它认得你：设置页「鱼插件互通」→「导出」，再进肥鱼面板「人格→导入角色卡」「记忆→导入（记忆文件）」；"
                  "③ 面板「平台」按需开 QQ/B站/抖音，群默认拒绝需加白名单；"
                  "④ 语音在「模型→语音」配 STT/TTS。社交渠道有平台风控风险，凭据只存本机。"},
    {"id": "dsh-im", "host": "DSH（IM 桥接）", "npm_pkg": "dsh-im",
     "title": "DSH IM Bridge（让灵枢跑在 QQ/微信群里）",
     "desc": "把 DSH 会话桥接到 IM：群消息驱动灵枢干活、回复回群。灵枢 lingshu-im 插件依赖它做"
             "通道三元组与群友隐私保护。和肥鱼不同：这是让灵枢能力进群当协作者。",
     "usage": "① 点「安装」→ 下载到 ~/.brain-memory/extensions/installed/dsh-im/；"
              "② 在 DSH 里执行 `dsh plugin --profile desktop add dsh-im` 并重启；"
              "③ 按 README 配 OneBot/协议端；④ 灵枢侧启用 lingshu-im（群友隐私默认屏蔽，需白名单）。"},
]


# v6.33.5：推荐工具（第三方项目，**不随灵枢分发、不代下载**）。
# 与 _BUILTIN_EXTENSIONS 的区别：那些是"灵枢的宿主适配插件"，点安装会真的
# 复制到 extensions/installed/；这里是**外部独立项目**，灵枢只做介绍与跳转。
# 加进来的标准只有三条：①与灵枢互补而非重复；②开源可查；③不捆绑、不代装。
_RECOMMENDED_TOOLS = [
    {
        "id": "argus",
        "name": "Argus",
        "title": "Argus · Windows 任务管理器（可作 MCP 只读监控）",
        "url": "https://github.com/Ray-lea/Argus",
        "docs": "https://argustask.com/docs/guide/settings/ai-access/",
        "site": "https://argustask.com",
        "license": "AGPL-3.0",
        "tags": ["MCP", "stdio", "只读", "Windows"],
        "summary": "Rust 写的现代任务管理器：进程/性能/服务/启动项/连接/文件占用/历史回溯。"
                   "以 MCP 服务器形式让 AI 客户端只读查询，默认关闭、不开网络端口。",
        "why": "配合灵枢：Argus 提供「这台机器此刻在干什么」的实时视角与最近 30 天历史，"
               "灵枢负责记住跨会话发生过的决策与结论。",
        # ⚠ 顺序很重要：必须**先开开关再配 MCP**。官方文档明确写了
        # 「允许 AI 客户端访问」默认关闭，没开时 argus.exe --mcp 只回
        # "AI access is turned off in Argus."，客户端看不到任何工具。
        "steps": [
            "安装 Argus 并**让它保持运行**（可在托盘常驻）——"
            "查询期间 Argus 必须活着，`argus.exe --mcp` 只是转发请求。",
            "Argus 设置 → **AI 访问** → 打开「允许 AI 客户端访问」。"
            "这一步没做的话，后面配好了也只报 `AI access is turned off`。",
            "拿到**你这台机器上的真实路径**：同一页的「客户端配置」卡片点"
            "「复制配置」，路径以卡片显示的为准（不同安装方式路径不同，见下）。",
            "把配置合并进你所用 AI 客户端的 MCP 配置，然后重启客户端（或重载 MCP）。",
        ],
        # 路径随安装方式变化——这是最容易踩的坑，单独列清楚
        "path_variants": [
            {"case": "安装版（setup.exe，默认装到 Program Files）",
             "command": "C:\\Program Files\\Argus\\argus.exe"},
            {"case": "免安装版（portable）", "command": "程序所在目录下的 argus.exe；移动程序后须重新复制配置"},
            {"case": "以管理员身份运行", "command": "指向\u201c授权记录中的源程序\u201d，不是当前进程路径"},
            {"case": "由替换后的任务管理器入口（Ctrl+Shift+Esc）打开",
             "command": "指向安装程序登记的主程序"},
        ],
        "note": "以上两种特殊情形（管理员运行 / 替换入口）各自仅在找不到对应程序时才回退到当前程序路径。"
                "**不要照抄别人博客里的路径**——用 Argus 卡片「复制配置」给的路径最稳。",
        "tools": [
            "get_overview", "list_processes", "get_process",
            "list_history_metrics", "get_history_series", "find_history_events",
            "get_history_processes", "get_history_moment",
            "list_services", "list_startup_items",
        ],
        "privacy": "只读：不能结束进程、不能改服务/启动项/设置；仅限本机同一 Windows 用户"
                   "（命名管道通信，不开网络端口）。不提供命令行、窗口标题、账户名、"
                   "网络连接与 IP、硬件序列号、SMART 数据；用户目录以环境变量代替。",
        "troubleshoot": [
            {"msg": "Argus is not running.", "fix": "启动 Argus"},
            {"msg": "AI access is turned off in Argus.", "fix": "设置 → AI 访问 → 打开开关"},
            {"msg": "Argus is busy answering another request.", "fix": "稍后重试（同一时刻只答一个）"},
            {"msg": "answers only programs of the same Windows user that are not sandboxed",
             "fix": "以运行 Argus 的同一用户、在沙盒外启动 AI 客户端"},
            {"msg": "answered in a form this program cannot read.", "fix": "版本不一致，重启 Argus"},
            {"msg": "Argus has not taken its first sample yet.", "fix": "刚启动，稍等再试"},
        ],
        # 通用配置骨架：占位符明确标注，避免用户以为能照抄
        "configTemplate": {
            "mcpServers": {
                "argus": {
                    "command": "<按 Argus「客户端配置」卡片填真实路径>",
                    "args": ["--mcp"],
                }
            }
        },
        "mcp": {"serverName": "argus", "transport": "stdio", "args": ["--mcp"]},
    },
]


# ---------------------------------------------------------------- DSH 插件推荐（v6.33.7）
# 与 _RECOMMENDED_TOOLS 分开：那些是外部程序（Argus 之类），这些是**装进 DSH 本体**的插件。
# 字段：id/name/title/url/summary/why/tags/author/license/install/steps
# 安装方式统一是 `dsh plugin --profile <profile> add <包名>`，但有的走 npm、有的走本地源码，
# 所以每条给 install 字段而不是写死。
_RECOMMENDED_PLUGINS = [
    {
        "id": "dsh-mobile",
        "name": "DSH Mobile",
        "title": "AI-HUB · 手机远程操控 DSH（iOS / Android 客户端）",
        "url": "https://github.com/WNLUO/dsh-mobile-plugin",
        "author": "WNLUO",
        "license": "",
        "summary": "给 DSH 加移动端：手机上看会话、发消息、点审批、管文件。"
                   "自带 /api/mobile/v1 移动接口、外联中继隧道、局域网配对，"
                   "**不需要公网 IP**，也能以 headless 方式常驻宿主。",
        "why": "配合灵枢：人不在电脑前也能让灵枢继续干活并当场拍板审批，"
               "记忆与任务状态仍留在本机。",
        "tags": ["移动端", "远程", "中继隧道", "局域网配对"],
        "install": "dsh plugin --profile desktop add dsh-mobile-plugin",
        "steps": [
            "按仓库 README 安装插件并重启 DSH（插件会起移动端接口）。",
            "手机装对应的 iOS/Android 客户端，选「局域网配对」或「中继隧道」。",
            "扫码/配对码完成绑定，之后即可在手机上查看会话与处理审批。",
        ],
    },
    {
        "id": "dsh-design-studio",
        "name": "Design Studio",
        "title": "AI 设计工作台 · DSH 右侧栏（模板 + 组件 + 图标 + 转代码）",
        "url": "https://github.com/OrderG-X/dsh-design-studio",
        "author": "OrderG-X",
        "license": "",
        "summary": "把设计工作台塞进 DSH 右侧栏：138 套模板、50 套风格墙、"
                   "157 个真组件、1506 个单色图标（含嵌入式 HMI），"
                   "点选即改，改完一键转成代码，并做像素级校验。",
        "why": "配合灵枢：出设计稿和写前端代码在同一个窗口里完成，"
               "灵枢负责记住你反复强调的视觉规范与返工原因。",
        "tags": ["设计工作台", "右侧栏", "模板", "一键转代码"],
        "install": "dsh plugin --profile desktop add dsh-design-studio",
        "steps": [
            "安装插件并重启 DSH，右侧栏会出现设计工作台入口。",
            "从模板/风格墙挑起点，拖组件、换图标。",
            "改完点「转代码」，产物可直接交给前端工程继续改。",
        ],
    },
    {
        "id": "dsh-context",
        "name": "Context Insight",
        "title": "上下文洞察 · 看清上下文组成与演进（官方推荐）",
        "url": "https://github.com/bowenliang123/dsh-context",
        "author": "bowenliang123",
        "license": "",
        "summary": "透视上下文的组成与演进：哪一块占了多少 token、什么时候涨上去的；"
                   "还覆盖多 Agent 协作与通讯的可视化。",
        "why": "配合灵枢：灵枢按水位做压缩与做梦，这个插件让你直接看见"
               "「水位为什么涨」，两者互补——一个负责治理，一个负责观测。",
        "tags": ["上下文", "Token 占比", "多 Agent", "官方推荐"],
        "install": "dsh plugin --profile desktop add dsh-context",
        "steps": [
            "安装插件并重启 DSH。",
            "在上下文面板查看各段占比与时间线。",
            "对照灵枢的水位提醒定位膨胀来源（长回复、工具输出、注入块）。",
        ],
    },
    {
        "id": "dsh-usage",
        "name": "DeepSeek Usage",
        "title": "账号余额与单价 · DSH 侧边栏（含峰谷时段灯）",
        "url": "https://github.com/dougen/dsh-deepseek-usage",
        "author": "dougen",
        "license": "",
        "summary": "侧边栏显示你的账号余额、当前模型档的单价，以及峰谷时段指示灯，"
                   "花钱和排队情况一眼可见。",
        "why": "配合灵枢：灵枢管记忆与任务，这个插件管花费透明——"
               "批量做梦/复盘这类贵操作之前先看一眼余额与时段。",
        "tags": ["余额", "单价", "峰谷时段", "侧边栏"],
        "install": "dsh plugin --profile desktop add dsh-deepseek-usage",
        "steps": [
            "安装插件并重启 DSH，侧边栏出现用量入口。",
            "按提示填入账号凭据（只存本机）。",
            "余额与单价会在侧边栏常驻显示，峰谷时段用灯色区分。",
        ],
    },
]


def list_recommended_plugins() -> list:
    """推荐 DSH 插件清单（面板「插件商店」页展示，只读）。

    v6.41.76：内置清单（_RECOMMENDED_PLUGINS）+ 外置清单（brain.HOME/plugin-store/*.json）
    合并。同 id 时**字段覆盖**（外置只写要改的字段，其余沿用内置，避免整条丢了
    install/steps 让卡片空掉）；外置条目可写 `"disabled": true` 禁用（内置/外置皆可）。
    首次空目录时用仓库 data/plugin-store 的种子初始化一次。
    """
    _seed_store_catalog()
    out = []
    seen = {}
    for x in _RECOMMENDED_PLUGINS:
        d = dict(x)
        seen[d.get("id")] = len(out)
        out.append(d)
    for x in _load_store_entries():
        eid = x.get("id")
        x = {k: v for k, v in x.items() if k not in ("disabled", "hidden")}
        if eid in seen:
            merged = dict(out[seen[eid]])
            merged.update(x)
            out[seen[eid]] = merged
        else:
            seen[eid] = len(out)
            out.append(x)
    # 禁用过滤：条目自带 disabled/hidden（内置里写或外置里写都算）
    _dis = set()
    for x in _RECOMMENDED_PLUGINS:
        if x.get("disabled") or x.get("hidden"):
            _dis.add(x.get("id"))
    for x in _load_store_entries():
        if x.get("disabled") or x.get("hidden"):
            _dis.add(x.get("id"))
    out = [x for x in out if x.get("id") not in _dis]
    # URL 安全：只留 http(s)，挡 javascript: 之类的 scheme
    for x in out:
        u = x.get("url")
        if isinstance(u, str) and not u.lower().startswith(("http://", "https://")):
            x["url"] = ""
    return out


def list_recommended() -> list:
    """推荐工具清单（面板「插件商店」页展示，只读）。"""
    return [dict(x) for x in _RECOMMENDED_TOOLS]


def _extension_meta(d: Path) -> dict:
    """尽力读一个适配插件的元信息（yaml/py 头注释），读不到给默认值。"""
    meta = {"version": "?", "author": ""}
    y = d / "metadata.yaml"
    if y.is_file():
        try:
            txt = y.read_text(encoding="utf-8-sig")
            m = re.search(r"^version:\s*(\S+)", txt, re.M)
            if m:
                meta["version"] = m.group(1)
            m = re.search(r"^author:\s*(\S+)", txt, re.M)
            if m:
                meta["author"] = m.group(1)
        except OSError:
            pass
    return meta


def list_extensions() -> dict:
    """GET /api/extensions：拓展商店清单。

    两类来源：
    1. 内置（随灵枢本体发布）：项目 scripts/ / cordis-plugin/ 下的适配插件；
    2. 自定义（用户/第三方）：brain.HOME/extensions/<kind>/ 目录，整目录拷进来即可，
       manifest 元信息尽力读取，读不到也能展示/安装。
    「安装」= 把插件目录复制到对应宿主的插件目录之外的可分发位置再由用户搬运，
    这里只负责把内置插件导出到 brain.HOME/extensions/installed/（zip 不参与，纯目录），
    真正接入宿主（如 AstrBot 的 plugins 目录）仍需用户手动放置——面板里写清楚。
    """
    root = brain.HOME / "extensions"
    installed = root / "installed"
    items = []
    proj = brain.PROJECT_ROOT if hasattr(brain, "PROJECT_ROOT") else Path(__file__).resolve().parent.parent
    for spec in _BUILTIN_EXTENSIONS:
        # npm 型（dsh-fish-soul 等）：源不在本仓，靠 npm 下载；exists 恒视为可装
        _is_npm = bool(spec.get("npm_pkg"))
        src = (proj / spec["rel"]) if spec.get("rel") else (installed / spec["id"])
        entry = {
            "id": spec["id"], "title": spec["title"], "host": spec["host"],
            "desc": spec["desc"], "usage": spec.get("usage", ""), "source": "builtin",
            "install_kind": "npm" if _is_npm else "copy",
            "npm_pkg": spec.get("npm_pkg", ""),
            "dir": str(src), "exists": True if _is_npm else src.is_dir(),
        }
        # npm 型：给了 npm_pkg 的补一条「接进 DSH 的命令」，前端已安装卡可直接复制
        if _is_npm:
            entry["dsh_add"] = "dsh plugin --profile desktop add %s" % spec["npm_pkg"]
        if spec.get("rel") and src.is_dir():
            entry.update(_extension_meta(src))
        # 已导出过？标记 installed，面板上显示「已安装」而不是重复导出
        entry["exported"] = (installed / spec["id"]).is_dir()
        if entry["exported"]:
            entry["dir"] = str(installed / spec["id"])
        items.append(entry)
    if installed.is_dir():
        for d in sorted(installed.iterdir()):
            if d.name.startswith(".") or not d.is_dir():
                continue
            if any(x["id"] == d.name for x in _BUILTIN_EXTENSIONS):
                continue  # 内置同名已列过
            e = {"id": d.name, "title": d.name, "host": "自定义", "desc": "",
                 "source": "custom", "dir": str(d), "exists": True, "exported": True}
            e.update(_extension_meta(d))
            items.append(e)
    # 云端商店条目：Gitee/GitHub 仓库 index.json 的 extensions 数组（同仓库 panels/ 子目录平级）。
    # 单独展示为 source:"cloud"，点下载走 cloud_extension_download 单独拉 zip，不拉整个仓库。
    cloud_ids = {x["id"] for x in items}
    cloud: list = []
    try:
        import panel_cloud  # 延迟导入：无云端配置时零开销
        data = panel_cloud.cloud_list()
        for ce in data.get("extensions", []):
            cid = str(ce.get("id") or ce.get("name") or "")
            if not cid or cid in cloud_ids:
                continue
            cloud_ids.add(cid)
            cloud.append({
                "id": cid, "title": str(ce.get("title") or cid),
                "host": str(ce.get("host") or "云端"),
                "desc": str(ce.get("description") or ce.get("desc") or ""),
                "usage": str(ce.get("usage") or ""),
                "version": str(ce.get("version") or ""),
                "author": str(ce.get("author") or ""),
                "source": "cloud", "exists": True,
                "exported": (root / "installed" / cid).is_dir(),
                "size": ce.get("size", 0),
            })
        if data.get("errors"):
            cloud.append({"id": "", "source": "cloud-error",
                          "desc": "；".join(data["errors"])})
    except Exception:
        pass  # 没配置云端/网络失败：商店照常显示本机条目
    return {"extensions": items + cloud, "installed_dir": str(installed),
            "readonly": bool(brain.READONLY)}


def export_extension(ext_id: str) -> dict:
    """把内置适配插件复制到 brain.HOME/extensions/installed/（「从商店下载安装」）。

    npm 型（dsh-fish-soul 等，spec 带 npm_pkg）：从 npm 下载 tarball 解包到该目录；
    其余（rel 指向本仓目录）：直接 copytree 复制。
    真正接入宿主仍需用户手动搬运 / 执行 dsh plugin add——面板不能安全自装进宿主。
    """
    if not _NAME_RE.match(ext_id or ""):
        raise ValueError("非法拓展名")
    spec = next((s for s in _BUILTIN_EXTENSIONS if s["id"] == ext_id), None)
    if not spec:
        raise ValueError(f"商店里没有这个拓展：{ext_id}")
    if brain.READONLY:
        raise PermissionError("记忆库当前只读，无法安装拓展。")
    dst = brain.HOME / "extensions" / "installed" / ext_id
    if dst.exists():
        raise FileExistsError(f"已经安装过：{ext_id}（先删除再重装）")
    dst.parent.mkdir(parents=True, exist_ok=True)
    if spec.get("npm_pkg"):
        return _install_npm_extension(spec, dst)
    proj = brain.PROJECT_ROOT if hasattr(brain, "PROJECT_ROOT") else Path(__file__).resolve().parent.parent
    src = proj / spec["rel"]
    if not src.is_dir():
        raise ValueError(f"拓展源目录不存在：{spec['rel']}")
    shutil.copytree(src, dst)
    return {"ok": True, "id": ext_id, "host": spec["host"], "installed_dir": str(dst)}


def _install_npm_extension(spec: dict, dst: Path) -> dict:
    """从 npm 下载扩展包并解包到 dst（npm tarball 下载 + 安全解包）。

    复用 growth_skills 的 _safe_extract_tgz（同一套防路径穿越）。
    失败抛 ValueError（面板会转成 400，前端 toast 可读）。
    """
    pkg = str(spec.get("npm_pkg") or "").strip()
    if not pkg:
        raise ValueError("npm 型拓展缺少 npm_pkg")
    try:
        import growth_skills as _gs
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"无法加载 npm 安装器：{exc}") from exc
    meta = _npm_pkg_meta(pkg)
    if not meta.get("ok"):
        raise ValueError(f"npm 查询失败：{pkg}（{meta.get('error')}）")
    tgz_url = meta["tarball"]
    import urllib.request
    tmp_dir = brain.HOME / "extensions" / ".npm-staging"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tgz = tmp_dir / f"{pkg.replace('/', '_')}-{meta['version']}.tgz"
    try:
        req = urllib.request.Request(tgz_url, headers={
            "User-Agent": "lingshu-skill/6.41 (+https://gitee.com/htmcwy_0/lingshu-skill)"})
        with urllib.request.urlopen(req, timeout=60) as r:
            data = r.read()
        tgz.write_bytes(data)
    except Exception as exc:  # noqa: BLE001
        # 2026-12-30：urllib 直连被重置（WinError 10054）时改走 `npm pack` CLI 兜底。
        _packed = _npm_cli_pack(pkg, tmp_dir)
        if not _packed:
            raise ValueError(f"npm 包下载失败：{exc}") from exc
        tgz = _packed
    try:
        # 解包到临时目录，成功后再原子搬到 dst（避免半装）
        stage = tmp_dir / f"stage-{pkg.replace('/', '_')}-{meta['version']}"
        if stage.exists():
            shutil.rmtree(stage, ignore_errors=True)
        _gs._safe_extract_tgz(tgz, stage)
        os.replace(str(stage), str(dst))
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"npm 包解包失败：{exc}") from exc
    finally:
        try:
            tgz.unlink(missing_ok=True)
        except OSError:
            pass
    # 2026-12-30（用户要求）：dsh 插件的意义就是它的 UI 面板——只下载到 extensions/installed/
    # 而不接进 DSH，等于装了个"看着有装、实际面板永不出现"的壳（实测 dsh-fish-soul 就是这样）。
    # 装完直接接进 desktop profile（走官方 `dsh plugin add`，等价 pnpm add + bundle 注册）。
    link = _link_extension_to_dsh(spec, dst)
    note = ("已下载并接入 DSH（重启 DSH 后左侧栏/设置页出现该插件面板）。"
            if link.get("linked") else
            "内容已下载到本地；接入 DSH 未成功：%s（可手动 dsh plugin --profile desktop add %s）"
            % (link.get("reason") or "未知", pkg))
    return {"ok": True, "id": spec["id"], "host": spec["host"],
            "installed_dir": str(dst), "version": meta.get("version", ""),
            "dsh_link": link, "note": note}


def _dsh_cli() -> str:
    """定位 DSH 的命令行入口（cli/bin/dsh.cmd）；找不到返回空串。"""
    import os as _os
    cands = [
        _os.environ.get("DSH_CLI") or "",
        r"D:\DSH\resources\runtime\cli\bin\dsh.cmd",
    ]
    # 从常见安装位置推断：<DSH>/resources/runtime/cli/bin/dsh.cmd
    for base in (_os.environ.get("DSH_HOME_DIR") or "", r"D:\DSH", r"C:\DSH"):
        if base:
            cands.append(str(Path(base) / "resources" / "runtime" / "cli" / "bin" / "dsh.cmd"))
    for c in cands:
        try:
            if c and Path(c).is_file():
                return c
        except OSError:
            continue
    return ""


def _dsh_profile_name() -> str:
    """当前 DSH profile 名（默认 desktop；可用 DSH_PROFILE 覆盖）。"""
    import os as _os
    return (_os.environ.get("DSH_PROFILE") or "desktop").strip() or "desktop"


def _link_extension_to_dsh(spec: dict, dst: Path) -> dict:
    """把已下载的 dsh 插件接进 DSH profile（dsh plugin --profile <p> add file:<dst>）。

    为什么要走官方 CLI 而不是手改 package.json + pnpm：官方命令会同时写好
    dependencies 和 `dsh.profile.bundles`，并且处理 peer/权限提示——手改容易漏 bundles
    这一半（漏了就等于装进 node_modules 但宿主不加载，面板照样不出现）。
    失败返回 {linked:False, reason}，不抛异常（下载已成功，接入失败不该让整次安装报错）。
    """
    cli = _dsh_cli()
    if not cli:
        return {"linked": False, "reason": "找不到 DSH 命令行入口（可设 DSH_CLI 环境变量）"}
    # 🔒 护栏（2026-12-30 踩到的坑）：单测用临时 HOME 跑安装流程时，会把 profile/package.json
    # 的依赖写成**临时目录**路径（AppData\Local\Temp\...），临时目录一删真 profile 就坏。
    # 只在「真实 HOME」（brain.HOME 位于用户主目录下、且不是 temp）时才自动接入；否则跳过。
    try:
        _bh = Path(brain.HOME).resolve()
        _uh = Path.home().resolve()
        _low = str(_bh).lower()
        _is_temp = ("\\temp\\" in _low or _low.endswith("\\temp") or "/tmp/" in _low)
        if _is_temp or (_uh not in _bh.parents and _bh != _uh):
            return {"linked": False, "reason": "测试/临时环境（HOME 不在用户主目录），跳过接入 DSH"}
    except Exception:
        pass
    profile = _dsh_profile_name()
    spec_str = "file:" + str(dst).replace("\\", "/")
    try:
        import subprocess as _sp
        r = _sp.run([cli, "plugin", "--profile", profile, "add", spec_str],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=600)
        out = ((r.stdout or "") + "\n" + (r.stderr or ""))
        low = out.lower()
        # 严格判据：pnpm 真正跑完（打印 "Done in"）且包已落到 profile/node_modules。
        # 不靠 rc——dsh 可能因**其它无关插件的版本告警**返回 1，但本次 add 其实成功了
        # （实测 +dsh-fish-soul 成功、rc=1 只来自 dsh-pnpm-build-control 的旧版本告警）。
        # scoped 包（@scope/name）不能用 split("@")[0]——会得到空串，使 nm 退化成
        # node_modules 目录本身、exists() 恒 True → 假成功。正确做法：去掉 spec 里的
        # 版本尾巴（@ver），但对 @scope/name 保留 "scope/name"。
        _raw_spec = str(spec.get("npm_pkg") or spec.get("id") or "dsh-fish-soul").strip()
        if _raw_spec.startswith("@"):
            # @scope/name@ver → 只在最后一个 @（非首位）处切
            _cut = _raw_spec.rfind("@")
            pkg_name = _raw_spec[:_cut] if _cut > 0 else _raw_spec
        else:
            pkg_name = _raw_spec.split("@")[0]
        nm = _dsh_profile_dir(profile) / "node_modules" / pkg_name
        installed = nm.exists()
        if "done in" in low and installed:
            return {"linked": True, "profile": profile,
                    "tail": out.strip().splitlines()[-1][:160]}
        return {"linked": False, "profile": profile,
                "reason": "dsh plugin add 未确认成功（rc=%s, installed=%s）：%s"
                          % (r.returncode, installed, out.strip()[-200:])}
    except Exception as exc:  # noqa: BLE001
        return {"linked": False, "reason": "调用 dsh 失败：%s" % exc}


def _dsh_profile_dir(profile: str) -> Path:
    """DSH profile 目录（~/.dsh/profiles/<name>）；可用 DSH_PROFILE_DIR 覆盖。"""
    import os as _os
    env = (_os.environ.get("DSH_PROFILE_DIR") or "").strip()
    if env:
        return Path(env)
    home = (_os.environ.get("DSH_HOME") or (Path.home() / ".dsh"))
    return Path(home) / "profiles" / profile


def _npm_pkg_meta(pkg: str) -> dict:
    """查任意 npm 包的最新版本与 tarball URL（带 UA/重试；失败返回 {ok:False}）。"""
    import urllib.request
    import urllib.error
    url = "https://registry.npmjs.org/%s/latest" % pkg
    _ua = "lingshu-skill/6.41 (+https://gitee.com/htmcwy_0/lingshu-skill)"
    last = ""
    for attempt in range(2):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": _ua, "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                data = json.loads(r.read().decode("utf-8", "replace"))
            dist = data.get("dist") or {}
            ver = str(data.get("version") or "")
            tb = str(dist.get("tarball") or "")
            if not ver or not tb:
                return {"ok": False, "error": "版本信息不完整"}
            return {"ok": True, "version": ver, "tarball": tb}
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
            if exc.code in (403, 429, 502, 503) and attempt == 0:
                time.sleep(2)
                continue
            break   # 不直接 return——让下面的 npm view 兜底有机会跑
        except Exception as exc:  # noqa: BLE001
            last = "%s: %s" % (type(exc).__name__, exc)
            if attempt == 0:
                time.sleep(2)
                continue
            break   # 同上：落到 npm view 兜底，别把兜底变死代码
    # 2026-12-30（健壮性）：urllib 直连 registry 在某些网络环境会被反复重置
    # （WinError 10054），但本机 `npm` 命令行可能走代理是通的。失败时用 `npm view`
    # 兜底取版本号（tarball 沿用标准 registry 地址）。
    try:
        ver = _npm_cli_view(pkg)
        if ver:
            return {"ok": True, "version": ver,
                    "tarball": "https://registry.npmjs.org/%s/-/%s-%s.tgz"
                               % (pkg, pkg.split("/")[-1], ver)}
    except Exception:
        pass
    return {"ok": False, "error": last or "未知错误"}


def _npm_cli_view(pkg: str) -> str:
    """用 `npm view <pkg> version` 取最新版本号（urllib 直连被重置时的兜底）。"""
    import subprocess
    import shutil as _sh
    exe = _sh.which("npm") or _sh.which("npm.cmd")
    if not exe:
        return ""
    r = subprocess.run([exe, "view", pkg, "version"], capture_output=True,
                       text=True, encoding="utf-8", errors="replace", timeout=60)
    if r.returncode != 0:
        return ""
    return (r.stdout or "").strip().splitlines()[-1].strip() if r.stdout else ""


def _npm_cli_pack(pkg: str, dest_dir: Path) -> Path | None:
    """用 `npm pack <pkg>` 把 tarball 下到 dest_dir（urllib 下载被重置时的兜底）。

    回归真实场景：用户装 dsh-fish-soul 时若直连 registry 被重置，npm CLI 常能走通。
    返回下载到的 .tgz 路径；失败返回 None。
    """
    import subprocess
    import shutil as _sh
    exe = _sh.which("npm") or _sh.which("npm.cmd")
    if not exe:
        return None
    try:
        r = subprocess.run([exe, "pack", pkg, "--pack-destination", str(dest_dir)],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=180, cwd=str(dest_dir))
        if r.returncode != 0:
            return None
        name = (r.stdout or "").strip().splitlines()[-1].strip()
        p = dest_dir / name
        return p if p.is_file() else None
    except Exception:
        return None


def open_folder(which: str) -> str:
    """用资源管理器打开 panels / panel-market 目录，返回路径。

    os.startfile 仅 Windows；其他平台 subprocess 调 open/xdg-open，失败静默
    （路径照常返回，用户可以自己导航过去）。
    """
    if which == "market":
        d = market_dir()
    elif which == "extensions":
        d = brain.HOME / "extensions" / "installed"
    elif which == "trash":
        # v6.41.50（用户要求）：面板一键打开垃圾桶（灵枢自带 trash.py 的位置）
        import trash as _trash_mod
        d = _trash_mod.trash_root()
    elif which == "home":
        d = Path(str(brain.HOME))
    else:
        d = panels_dir()
    d.mkdir(parents=True, exist_ok=True)
    try:
        if hasattr(os, "startfile"):
            os.startfile(str(d))  # noqa: S606  Windows 专属，路径来自本机数据目录
        elif sys.platform == "darwin":
            # LS3-IO（v5.101）：目录打开器补 15s 上限，防句柄挂起常驻
            subprocess.Popen(["open", str(d)], timeout=15)
        else:
            subprocess.Popen(["xdg-open", str(d)], timeout=15)
    except Exception:
        pass  # 打不开不报错：路径已在响应里，用户可手动前往
    return str(d)


def scaffold(name: str, title: str) -> dict:
    """生成最小合法面板骨架：panel.json + index.html（含 api() helper 示例）。

    AI/用户一键起步：POST /api/panels/scaffold → 改文件 → 即刻可在管理界面启用。
    """
    if not _NAME_RE.match(name or ""):
        raise ValueError("面板名不合法（小写字母/数字/-/_/中文，1~32 字符）")
    d = _panel_path(panels_dir(), name)
    if d.exists():
        raise FileExistsError(f"面板已存在：{name}")
    d.mkdir(parents=True)
    (d / "panel.json").write_text(json.dumps({
        "name": name, "title": title or name, "version": "0.1.0",
        "author": "", "description": "脚手架生成的最小面板",
        "entry": "index.html", "lingshu_api": 1,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    # 标题进 HTML 文本位前做转义，防 XSS（模板结构占位符原样替换不受影响）
    safe_title = html.escape(title or name, quote=False)
    (d / "index.html").write_text(_SCAFFOLD_HTML.replace("__TITLE__", safe_title),
                                  encoding="utf-8")
    return {"ok": True, "name": name, "path": str(d)}


# ---------------------------------------------------------------- 静态文件

def read_panel_file(name: str, rel: str) -> tuple[bytes, str]:
    """读面板目录内静态文件 → (内容, Content-Type)。越界/白名单外抛异常。"""
    d = _panel_path(panels_dir(), name)
    p = _safe_rel(d, rel)
    if not p.is_file():
        raise FileNotFoundError(f"文件不存在：{rel}")
    ext = p.suffix.lower()
    if ext not in FILE_WHITELIST:
        raise PermissionError(f"扩展名不在白名单：{ext}")
    ctype = {
        ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
        ".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
        ".json": "application/json; charset=utf-8", ".png": "image/png",
        ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
        ".webp": "image/webp", ".svg": "image/svg+xml", ".ico": "image/x-icon",
        ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf",
        ".map": "application/json; charset=utf-8",
    }[ext]
    return p.read_bytes(), ctype


# 脚手架骨架 HTML：含 PANEL_TOKEN 占位符 + api() helper + /api/overview 调用示例，
# AI/用户起步即改即用；token 由服务端下发 HTML 时注入（替换占位符）
_SCAFFOLD_HTML = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<title>__TITLE__</title>
<style>
  body{font-family:system-ui;background:#14181e;color:#e6e1d5;margin:0;padding:32px}
  .card{background:#1b2028;border:1px solid #2a3140;border-radius:12px;padding:20px;max-width:640px}
</style>
</head>
<body>
<h1>__TITLE__</h1>
<div class="card"><div id="out">加载中…</div></div>
<script>
const PANEL_TOKEN = "/*__PANEL_TOKEN__*/";
// 统一 API helper：Bearer token 已由服务端注入（见 docs/panel-api.md）
async function api(path, opts){
  opts = opts || {};
  opts.headers = Object.assign({}, opts.headers || {}, {Authorization: "Bearer " + PANEL_TOKEN});
  const r = await fetch(path, opts);
  const d = await r.json().catch(() => ({}));
  if (!r.ok || d.error) throw new Error(d.error || ("HTTP " + r.status));
  return d;
}
api("/api/overview").then(d => {
  document.getElementById("out").textContent =
    "记忆总数：" + (d.stats && d.stats.total != null ? d.stats.total : "?") +
    "，海马体层：" + (d.layer_counts ? d.layer_counts.hippo : "?");
}).catch(e => document.getElementById("out").textContent = "加载失败：" + e.message);
</script>
</body>
</html>
"""
