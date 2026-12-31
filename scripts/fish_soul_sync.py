# -*- coding: utf-8 -*-
"""灵枢 ↔ 肥鱼（dsh-fish-soul）**实时双向同步**。

设计要点（为什么这么做）：

1. **写入侧用 `owner_id='self'` + `channel_id=''`**。
   肥鱼 recall 的候选条件里有 `(channel_id='' AND owner_id='self' AND visibility='normal')`
   这一支**不受当前会话 channel 限制**——写在这里的记忆在**任何** QQ/B站/抖音会话里都能被召回。
   这正是"灵枢的长期记忆 = 鱼的共享灵魂"该有的语义（而不是只在那一个私聊窗口里可见）。

2. **keywords 必须用肥鱼自己的分词器**（Intl.Segmenter，见 `fish_soul_tokenize.mjs`），
   否则 BM25 词面检索对不上，记忆写进去也召回不到。所以先批量走 node 分词再落库。

3. **增量 + 幂等**：用 ledger（`exports/fish-soul/sync-ledger.json`）记住"已经同步过的
   id 和内容哈希"，每次只处理新增/变更，重复跑不会产生重复行。

4. **只读对方库不破坏**：读肥鱼用 `mode=ro`；写肥鱼用普通连接（WAL 模式，天然并发安全），
   写前先 `VACUUM INTO` 式备份到 fish-soul 自己的 backups 目录（只保留最近几份）。

5. **不主动跑 daemon**：同步逻辑本身无副作用耦合，谁来按节奏调用都行——
   `fish-soul-sync --watch`（独立后台）、或面板服务里的定时线程（见 panel_server）。
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import time
from pathlib import Path

CHARACTER_ID = "feiyu"

# 灵枢 kind → 肥鱼 kind（肥鱼只认 fact/event/feeling/episode/diary）
_KIND_MAP = {
    "fact": "fact", "preference": "fact", "relationship": "fact", "identity": "fact",
    "insight": "fact", "norm": "fact", "habit": "fact", "intent": "event",
    "mistake": "event", "episode": "episode", "emotion": "feeling",
}
# 肥鱼 kind → 灵枢 kind（反向）
_KIND_BACK = {"fact": "fact", "event": "episode", "feeling": "emotion",
              "episode": "episode", "diary": "episode"}


def _ling_shu_home() -> Path:
    from core import HOME
    return Path(HOME)


def fish_soul_db_path() -> Path:
    home = (os.environ.get("DSH_HOME") or str(Path.home() / ".dsh")).strip()
    return Path(home) / "fish-soul" / "soul.db"


def _ledger_path() -> Path:
    p = _ling_shu_home() / "exports" / "fish-soul" / "sync-ledger.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _load_ledger() -> dict:
    p = _ledger_path()
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {"pushed": {}, "pulled": {}}


def _save_ledger(led: dict) -> None:
    tmp = _ledger_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(led, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, _ledger_path())


def _h(text: str) -> str:
    return hashlib.sha1(str(text or "").encode("utf-8", "replace")).hexdigest()[:16]


def _tokenize_batch(items: list) -> dict:
    """用肥鱼自己的 Intl.Segmenter 分词（node 调 fish_soul_tokenize.mjs）。返回 id→keywords。"""
    if not items:
        return {}
    here = Path(__file__).resolve().parent
    mjs = here / "fish_soul_tokenize.mjs"
    if not mjs.is_file():
        return {}
    tmp_in = _ling_shu_home() / "exports" / "fish-soul" / ".tok-in.json"
    tmp_out = _ling_shu_home() / "exports" / "fish-soul" / ".tok-out.json"
    tmp_in.parent.mkdir(parents=True, exist_ok=True)
    tmp_in.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    try:
        r = subprocess.run(["node", str(mjs), str(tmp_in), str(tmp_out)],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=120)
        if r.returncode != 0 or not tmp_out.is_file():
            return {}
        rows = json.loads(tmp_out.read_text(encoding="utf-8"))
        return {str(x["id"]): str(x.get("keywords") or "") for x in rows}
    except Exception:
        return {}
    finally:
        try:
            tmp_in.unlink(missing_ok=True)
            tmp_out.unlink(missing_ok=True)
        except OSError:
            pass


def _should_not_push(m: dict, text: str) -> bool:
    """决定一条灵枢记忆是否**不**推送到肥鱼的共享社交层（owner_id='self'）。

    2026-12-31（用户确认）：鱼库里 155 条全是 owner='self' 共享灵魂层，任何会话都能
    召回 —— 等于把灵枢的记忆共享给 QQ/B站/抖音 里所有人。里面含用户姓名/盘符路径。
    三道过滤只挡"往外推"，不删任何已有记忆（鱼库已推的由用户手动或下次清理处理）。
    """
    import re
    # ① 机械聚合条目：派生视图、低信息量（和 recall / 注入同一口径）
    try:
        import memory as _mem
        if _mem._is_dream_aggregate(text):
            return True
    except Exception:
        pass
    # ② 隐私：用户姓名 / 盘符路径（本机绝对路径）
    if "丁厚同" in text:
        return True
    if re.search(r"[A-Za-z]:[\\/]", text):
        return True
    if "C:\\Users" in text or "/Users/" in text or "AppData" in text:
        return True
    # ③ 凭据/密钥：像 token / 密码 / api key 的值
    # 只抓"看起来有真实值"的，别把"密码/令牌"当成普通技术词误伤安全审计类记忆：
    #   · 出现 `xxx: <长串>` / `xxx=<长串>` 这种键值形式（≥16 个非空字符）
    #   · 或明文的 Bearer <token> / sk-xxx 这类形态
    if re.search(r"(?i)(api[_-]?key|access[_-]?token|secret|password|passwd|令牌|密码)"
                 r"\s*[:=]\s*\S{8,}", text):
        return True
    if re.search(r"(?i)\b(bearer\s+[A-Za-z0-9._\-]{12,}|sk-[A-Za-z0-9]{16,})", text):
        return True
    return False


def _backup_fish_db(db: Path) -> str:
    """写前备份（只留最近 5 份；同一天内最多每小时一份，避免 30s 轮询把库副本塞满）。"""
    try:
        bdir = db.parent / "backups"
        bdir.mkdir(parents=True, exist_ok=True)
        # 2026-12-31：之前每次有变更就备份，30 秒轮询下实测累积了 5 份 532KB 副本。
        # 改成距上次备份不足 1 小时就跳过（库本身已有 WAL，短时间重复备份无意义）。
        _newest = None
        for o in bdir.glob("before-sync-*.db"):
            try:
                mt = o.stat().st_mtime
                if _newest is None or mt > _newest:
                    _newest = mt
            except OSError:
                pass
        if _newest is not None and (time.time() - _newest) < 3600:
            return ""
        stamp = time.strftime("%Y%m%d-%H%M%S")
        dst = bdir / f"before-sync-{stamp}.db"
        src = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        try:
            out = sqlite3.connect(str(dst))
            try:
                src.backup(out)
            finally:
                out.close()
        finally:
            src.close()
        olds = sorted(bdir.glob("before-sync-*.db"))
        for o in olds[:-5]:
            o.unlink(missing_ok=True)
        return str(dst)
    except Exception:
        return ""


def push_to_fish(limit: int = 2000) -> dict:
    """灵枢新记忆 → 肥鱼（owner_id='self'、channel_id=''，任何会话都召回）。"""
    db = fish_soul_db_path()
    if not db.is_file():
        return {"pushed": 0, "skip": "fish-soul 库不存在（未安装/未启动）"}
    try:
        import memory as mem
        recs = mem.load_all()
    except Exception as e:
        return {"pushed": 0, "error": str(e)}
    led = _load_ledger()
    pushed = led.setdefault("pushed", {})
    todo = []
    for m in recs:
        if not isinstance(m, dict):
            continue
        text = str(m.get("text") or "").strip()
        if len(text) < 8:
            continue
        if "封存" in (m.get("tags") or []) or m.get("verbatim"):
            continue                      # 封存原文是"保命"，不往社交侧灌
        if _should_not_push(m, text):
            continue                      # 聚合垃圾/隐私/凭据 → 不推到共享社交层
        mid = str(m.get("id") or "")
        if not mid:
            continue
        h = _h(text)
        if pushed.get(mid) == h:
            continue                       # 已同步且内容未变
        todo.append((m, mid, h))
        if len(todo) >= limit:
            break
    if not todo:
        return {"pushed": 0, "unchanged": True}
    # 分词
    kw = _tokenize_batch([{"id": mid, "content": str(m.get("text"))} for m, mid, _ in todo])
    bak = _backup_fish_db(db)
    import memory as mem
    now_ms = int(time.time() * 1000)
    n = 0
    con = sqlite3.connect(str(db), timeout=10)
    try:
        cur = con.cursor()
        for m, mid, h in todo:
            text = str(m.get("text")).strip()
            kind = _KIND_MAP.get(str(m.get("kind") or ""), "fact")
            imp = m.get("importance")
            try:
                imp5 = max(1, min(5, int(round(1 + float(imp) * 4)))) if imp is not None else 2
            except (TypeError, ValueError):
                imp5 = 2
            created = m.get("created")
            try:
                created_ms = int(float(created) * 1000)
            except (TypeError, ValueError):
                created_ms = now_ms
            # 去重：同内容、active 的不重复插
            dup = cur.execute(
                "SELECT 1 FROM memory WHERE character_id=? AND owner_id='self' "
                "AND content=? AND status='active' LIMIT 1", (CHARACTER_ID, text)).fetchone()
            if dup:
                pushed[mid] = h
                continue
            cur.execute(
                "INSERT INTO memory (character_id, owner_id, channel, channel_id, kind, "
                "content, keywords, importance, emotion, source_session, created_at, "
                "updated_at, status, visibility, evidence) VALUES "
                "('feiyu','self','qq-private','',?,?,?,?,0,'lingshu',?,?,'active','normal','lingshu')",
                (kind, text[:800], kw.get(mid, ""), imp5, created_ms, now_ms))
            pushed[mid] = h
            n += 1
        con.commit()
    finally:
        con.close()
    _save_ledger(led)
    return {"pushed": n, "backup": bak}


def pull_from_fish(limit: int = 2000) -> dict:
    """肥鱼聊天攒下的记忆 → 灵枢（只取关于主人/用户、非 self 的）。"""
    db = fish_soul_db_path()
    if not db.is_file():
        return {"pulled": 0, "skip": "fish-soul 库不存在"}
    led = _load_ledger()
    pulled = led.setdefault("pulled", {})
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
        try:
            rows = con.execute(
                "SELECT id, owner_id, content, kind, importance, created_at FROM memory "
                "WHERE character_id=? AND status='active' AND valid_to IS NULL "
                "AND owner_id LIKE 'user:%' ORDER BY id DESC LIMIT ?",
                (CHARACTER_ID, limit)).fetchall()
        finally:
            con.close()
    except Exception as e:
        return {"pulled": 0, "error": str(e)}
    try:
        import memory as mem
        have = {_h(m.get("text") or "") for m in mem.load_all()}
    except Exception:
        have = set()
    n = 0
    for fid, owner, content, kind, imp5, created_ms in rows:
        content = str(content or "").strip()
        if len(content) < 6:
            continue
        key = str(fid)
        if key in pulled:
            continue
        h = _h(content)
        if h in have:
            pulled[key] = h
            continue
        try:
            k = _KIND_BACK.get(str(kind), "fact")
            imp = min(1.0, max(0.3, (float(imp5) / 5.0) if imp5 is not None else 0.5))
        except (TypeError, ValueError):
            k, imp = "fact", 0.5
        try:
            import memory as mem2
            mem2.remember(content, kind=k, importance=imp,
                          tags=["肥鱼", "实时同步"], source="ai")
            pulled[key] = h
            have.add(h)
            n += 1
        except Exception:
            pass
    _save_ledger(led)
    return {"pulled": n}


def sync_once() -> dict:
    """跑一轮双向同步（推 + 拉），返回统计。失败各自兜住、互不影响。"""
    out = {}
    try:
        out["push"] = push_to_fish()
    except Exception as e:
        out["push"] = {"error": str(e)}
    try:
        out["pull"] = pull_from_fish()
    except Exception as e:
        out["pull"] = {"error": str(e)}
    out["ok"] = True
    out["at"] = int(time.time())
    return out


def watch(interval: float = 15.0) -> None:
    """前台循环同步（供 `fish-soul-sync --watch` 用；或由面板线程调用单次 sync_once）。"""
    while True:
        try:
            r = sync_once()
            print(f"[{time.strftime('%H:%M:%S')}] 同步：推 {r.get('push',{}).get('pushed',0)} / "
                  f"拉 {r.get('pull',{}).get('pulled',0)}", flush=True)
        except Exception as e:
            print(f"同步出错（继续）：{e}", flush=True)
        time.sleep(interval)
