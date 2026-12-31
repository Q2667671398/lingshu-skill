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


def peripheral_status() -> dict:
    """灵枢视角的「鱼外设」总览：让鱼成为灵枢的附属，一眼看清它的状态。

    2026-12-31（用户要求「让鱼成为灵枢的附属」）：灵枢是大脑（记忆/人格/判断），
    鱼只是它的社交身体。这里在灵枢面板上汇总鱼的身体状态——装了没、活着没、记忆同步了多少、
    角色同步了没、各平台连没连——用户不用切到鱼的界面就知道这副身体现在什么样。
    """
    db = fish_soul_db_path()
    st = {"installed": db.is_file(), "db_path": str(db), "attached": False}
    if not db.is_file():
        return st
    try:
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=8)
        try:
            st["memory_active"] = con.execute(
                "SELECT count(*) FROM memory WHERE status='active'").fetchone()[0]
            st["memory_self"] = con.execute(
                "SELECT count(*) FROM memory WHERE owner_id='self' AND status='active'").fetchone()[0]
            st["memory_user"] = con.execute(
                "SELECT count(*) FROM memory WHERE owner_id LIKE 'user:%' AND status='active'").fetchone()[0]
            st["persons"] = con.execute("SELECT count(*) FROM person").fetchone()[0]
            st["has_persona"] = bool(con.execute(
                "SELECT 1 FROM kv WHERE key='growth'").fetchone()) or (
                (Path(db).parent / "persona.json").is_file())
            # 最近活动时间（记忆最后更新）
            row = con.execute("SELECT max(updated_at) FROM memory").fetchone()
            st["last_activity"] = int(float(row[0]) / 1000) if row and row[0] else 0
        finally:
            con.close()
    except Exception as e:
        st["error"] = str(e)
    # 同步 ledger 里的状态
    led = _load_ledger()
    st["pushed_count"] = len(led.get("pushed") or {})
    st["pulled_count"] = len(led.get("pulled") or {})
    ch = led.get("character") or {}
    st["character_synced"] = sorted(ch.get("changed") or []) or (
        ["persona", "growth", "worldinfo"] if ch.get("persona_hash") else [])
    # 存活判定：最近 10 分钟内有写入活动 = 活着（面板同步也在写）
    st["alive"] = bool(st.get("last_activity") and (time.time() - st["last_activity"] < 600))
    st["attached"] = True
    return st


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


def _fish_dir() -> Path:
    return fish_soul_db_path().parent


def push_character() -> dict:
    """把灵枢的人格 → 肥鱼「角色」页（人格卡 / 成长 / 世界书）。

    2026-12-31（用户要求）：鱼装好后它的「角色」页（人格卡/人格模板/成长/世界书/
    提示词/说话习惯/群设定/聊天模型）一直是内置 feiyu，灵枢这边的「砚」完全没同步过去。
    这里只同步**能确定性映射**的三项（其余是鱼自己的运行配置，灵枢没有对应数据）：
      · 人格卡 persona.json  ← 灵枢 persona（identity/traits/style/evolved）
      · 成长 kv['growth']    ← 灵枢 evolved.habits/learned_likes/learned_dislikes/insights
      · 世界书 kv['worldinfo.books'] ← 灵枢 knowledge（confirmed、有 tags、过隐私过滤）
    **不改鱼的其它 kv、不动它的记忆**；人格卡写前备份到 persona-backups（鱼自己也会）。

    注意：人格卡只在插件启动时读（reloadPersona 由面板换卡触发）——写文件后需重启 DSH
    或面板里点一次「重新加载」才生效；成长/世界书是 kv，鱼每轮/懒加载读取，立即生效。
    """
    dirp = _fish_dir()
    db = fish_soul_db_path()
    if not db.is_file():
        return {"ok": False, "skip": "肥鱼库不存在"}
    import json as _json
    try:
        import persona as _per
        import fish_soul_bridge as _br
        per = _per.load_persona()
    except Exception as e:
        return {"ok": False, "error": "读灵枢人格失败：%s" % e}

    led = _load_ledger().get("character") or {}
    res = {"ok": True, "changed": []}

    # ① 人格卡：内容哈希变了才写（避免每 30 秒重写 + 触发鱼的备份轮换）
    try:
        card = _br.build_persona_card(per)
        raw = _json.dumps(card, ensure_ascii=False, sort_keys=True)
        h = _h(raw)
        pj = dirp / "persona.json"
        if led.get("persona_hash") != h or not pj.is_file():
            bak = ""
            if pj.is_file():
                bdir = dirp / "persona-backups"
                bdir.mkdir(parents=True, exist_ok=True)
                bak = str(bdir / ("persona-%s.json" % time.strftime("%Y%m%d-%H%M%S")))
                shutil.copy2(pj, bak)
            tmp = pj.with_suffix(".json.tmp")
            tmp.write_text(_json.dumps(card, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, pj)
            led["persona_hash"] = h
            res["changed"].append("persona")
    except Exception as e:
        res["persona_error"] = str(e)

    # ② 成长：evolved → growth.items（by='lingshu' 标记来源；清掉旧的 lingshu 条目再加，避免堆积）
    try:
        ev = per.get("evolved") or {}
        want = []
        for hb in (ev.get("habits") or []):
            nm = hb.get("name") if isinstance(hb, dict) else hb
            if nm:
                want.append(("character", str(nm)[:60]))
        for x in (ev.get("learned_likes") or [])[:6]:
            want.append(("perspective", ("喜欢" + str(x))[:60]))
        for x in (ev.get("learned_dislikes") or [])[:6]:
            want.append(("perspective", ("不喜欢" + str(x))[:60]))
        for x in (ev.get("insights") or [])[:6]:
            want.append(("perspective", str(x)[:60]))
        want = [(t, s) for t, s in want if s.strip()]
        h = _h(_json.dumps(want, ensure_ascii=False))
        if led.get("growth_hash") != h:
            _fish_upsert_growth(db, want)
            led["growth_hash"] = h
            res["changed"].append("growth")
            res["growth_items"] = len(want)
    except Exception as e:
        res["growth_error"] = str(e)

    # ③ 世界书：灵枢 knowledge(confirmed、有 tags、过隐私过滤) → 一本「灵枢知识库」书
    try:
        books = _build_lore_books()
        h = _h(_json.dumps(books, ensure_ascii=False, sort_keys=True))
        if led.get("worldinfo_hash") != h:
            _fish_upsert_worldinfo(db, books)
            led["worldinfo_hash"] = h
            res["changed"].append("worldinfo")
            res["lore_books"] = len(books)
    except Exception as e:
        res["worldinfo_error"] = str(e)

    _patch_ledger("character", led)
    return res


def _patch_ledger(key: str, val: dict) -> None:
    led = _load_ledger()
    led[key] = val
    _save_ledger(led)


def _fish_upsert_growth(db: Path, want: list) -> None:
    """把灵枢成长写进鱼 kv['growth']，只替换 by='lingshu' 的条目（用户手动加的 by='user' 保留）。"""
    con = sqlite3.connect(str(db), timeout=10)
    try:
        row = con.execute("SELECT value FROM kv WHERE key='growth'").fetchone()
        state = {"seq": 0, "items": []}
        if row:
            try:
                state = json.loads(row[0])
            except Exception:
                state = {"seq": 0, "items": []}
        items = [i for i in (state.get("items") or []) if i.get("by") != "lingshu"]
        seq = int(state.get("seq") or 0)
        now = int(time.time() * 1000)
        for target, text in want:
            seq += 1
            items.append({"id": seq, "target": target, "text": text,
                          "status": "active", "by": "lingshu", "evidence": [],
                          "createdAt": now, "updatedAt": now, "activatedAt": now})
        state["seq"] = seq
        state["items"] = items
        con.execute("INSERT INTO kv(key,value) VALUES('growth',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (json.dumps(state, ensure_ascii=False),))
        con.commit()
    finally:
        con.close()


def _build_lore_books() -> list:
    """灵枢 knowledge(confirmed、有 tags、非隐私) → 世界书 books 数组（一本）。"""
    import memory as _mem  # noqa: F401  (保证 core 已加载)
    from pathlib import Path as _P
    kp = _P(_ling_shu_home()) / "knowledge.jsonl"
    if not kp.is_file():
        return []
    entries = []
    try:
        for ln in kp.read_text(encoding="utf-8", errors="replace").splitlines():
            ln = ln.strip()
            if not ln:
                continue
            try:
                k = json.loads(ln)
            except ValueError:
                continue
            if k.get("status") != "confirmed":
                continue
            body = str(k.get("body") or "").strip()
            title = str(k.get("title") or "").strip()
            tags = [str(t) for t in (k.get("tags") or []) if str(t).strip()]
            if not body or not tags:
                continue
            if _should_not_push({}, body):
                continue
            entries.append({
                "keys": tags[:10],
                "content": (title + "：" if title else "") + body[:1500],
                "comment": title[:60] or "灵枢知识",
                "constant": False,
                "enabled": True,
            })
    except Exception:
        return []
    if not entries:
        return []
    return [{"id": "lingshu-kb", "name": "灵枢知识库", "enabled": True,
             # importedAt 用固定值：哈希要稳定，否则每轮都判"变了"、反复重写世界书
             "importedAt": 0, "entries": entries}]


def _fish_upsert_worldinfo(db: Path, books: list) -> None:
    """写鱼 kv['worldinfo.books']：只替换 id='lingshu-kb' 那本，保留用户自己导入的书。"""
    con = sqlite3.connect(str(db), timeout=10)
    try:
        row = con.execute("SELECT value FROM kv WHERE key='worldinfo.books'").fetchone()
        cur = []
        if row:
            try:
                cur = json.loads(row[0]) or []
            except Exception:
                cur = []
        if not isinstance(cur, list):
            cur = []
        cur = [b for b in cur if b.get("id") != "lingshu-kb"]
        cur.extend(books)
        con.execute("INSERT INTO kv(key,value) VALUES('worldinfo.books',?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (json.dumps(cur, ensure_ascii=False),))
        con.commit()
    finally:
        con.close()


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
    try:
        out["character"] = push_character()
    except Exception as e:
        out["character"] = {"error": str(e)}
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
