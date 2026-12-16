#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨会话原文检索服务（附录 B · P0 的最小实现）。

零依赖：sqlite3 + FTS5 trigram（中文子串可查）。职责很窄：
    init    建库建表
    ingest  把对话 JSONL 增量写进原文库（按内容哈希幂等）
    search  FTS 检索（返回 id/session/role/ts/text；可按 platform/workspace 过滤）
    serve   本地 HTTP：POST /v1/search（附录 B 契约），GET /health

刻意不做：向量、模型挑选。多平台导入由 `session_import.py` 负责（P1），
本模块只提供写入/检索/统计的窄接口，让 `retriever` 的 session-rag 分支
有个真服务可连。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  id TEXT PRIMARY KEY,
  session TEXT NOT NULL,
  platform TEXT DEFAULT '',
  workspace TEXT DEFAULT '',
  role TEXT DEFAULT '',
  ts REAL DEFAULT 0,
  text TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
  text, content='messages', content_rowid='rowid', tokenize='trigram'
);
CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
  INSERT INTO messages_fts(rowid, text) VALUES (new.rowid, new.text);
END;
CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
  INSERT INTO messages_fts(messages_fts, rowid, text) VALUES('delete', old.rowid, old.text);
END;
"""


def db_path(home=None) -> Path:
    try:
        import core
        base = Path(home or core.HOME)
    except Exception:
        base = Path(home or (Path.home() / ".brain-memory"))
    return base / "session_rag.db"


def connect(path=None) -> sqlite3.Connection:
    p = Path(path) if path else db_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(p))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def vacuum_db(path=None) -> dict:
    """LS2-104（v5.88）：定期空间整理 incremental_vacuum——释放删除后
    SQLite 保留的物理磁盘碎片，避免库文件只涨不缩。"""
    p = Path(path) if path else db_path()
    if not p.is_file():
        return {"ok": True, "vacuumed": False, "reason": "库不存在"}
    try:
        with sqlite3.connect(str(p)) as conn:
            conn.execute("PRAGMA incremental_vacuum(256)")
        return {"ok": True, "vacuumed": True, "size": p.stat().st_size}
    except Exception as exc:
        return {"ok": False, "vacuumed": False, "error": str(exc)}


def db_size_alert(limit_mb: float = 500.0, path=None) -> dict:
    """LS2-113（v5.88）：数据库体积超限健康预警——超过 500MB 时提示
    做增量 vacuum 或导出归档。"""
    p = Path(path) if path else db_path()
    if not p.is_file():
        return {"ok": True, "size_mb": 0, "alert": False}
    size_mb = p.stat().st_size / 1024 / 1024
    return {"ok": True, "size_mb": round(size_mb, 2),
            "alert": size_mb > limit_mb,
            "limit_mb": limit_mb}


def init_db(path=None) -> dict:
    with connect(path) as conn:
        conn.executescript(SCHEMA)
        rows = conn.execute("SELECT count(*) AS n FROM messages").fetchone()["n"]
    return {"ok": True, "path": str(path or db_path()), "messages": rows}


def _msg_id(session: str, role: str, ts: float, text: str,
            platform: str = "", workspace: str = "") -> str:
    """LS-034（v5.65）：将会话作用域纳入消息主键！

    旧主键只含 session|role|ts|text，同一消息在不同 platform/workspace 下
    会因哈希一致被 IntegrityError 误判为"重复"而跳过（数据丢失）。
    现将 platform 和 workspace 一并纳入主键，验证相同消息可分别存在于两个作用域。
    """
    raw = f"{session}|{platform}|{workspace}|{role}|{ts}|{text}".encode("utf-8")
    return "sr_" + hashlib.sha256(raw).hexdigest()[:24]


def ingest_messages(rows, *, session: str = "default", platform: str = "",
                    workspace: str = "", path=None) -> dict:
    """rows: [{"role","content"/"text","ts"}]；按内容哈希幂等。"""
    added = skipped = 0
    batch: list = []   # LS2-103（v5.87）：批量收集缓冲
    with connect(path) as conn:
        conn.executescript(SCHEMA)
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            text = r.get("content", r.get("text", ""))
            if isinstance(text, list):
                text = " ".join(str(x.get("text") if isinstance(x, dict) else x) for x in text)
            text = str(text or "").strip()
            if not text:
                skipped += 1
                continue
            role = str(r.get("role") or "other").lower()
            # LS-046（v5.71）：隔离会话批次中的脏时间戳！
            # 旧实现 float("bad") 直接抛 ValueError——一条脏 ts 让**整批**合法
            # 消息全部回滚。现在单条 try/except：脏时间戳记 skipped 并继续。
            try:
                ts = float(r.get("ts") or r.get("created") or 0)
            except (TypeError, ValueError):
                skipped += 1
                continue
            # LS-034（v5.65）：主键纳入 platform 和 workspace 作用域
            mid = _msg_id(session, role, ts, text, platform=platform, workspace=workspace)
            # LS2-103（v5.87）：批量收集 + executemany 单事务提交——
            # 单条 INSERT 循环在大批次导入时慢 10 倍以上，改为收集后一次 executemany。
            batch.append((mid, session, platform, workspace, role, ts, text))
        # 单事务批量写入：主键冲突按行数近似计 skipped。
        # LS3-245：LS2-103 改成 executemany 时漏了"忽略重复主键"——裸 INSERT
        # 遇到已存在的 id 会抛 IntegrityError 把**整批**回滚，幂等契约（按内容
        # 哈希去重）就此失效：同一份 JSONL 导入第二次直接崩。改 INSERT OR IGNORE，
        # 重复行被静默跳过（触发器的 AFTER INSERT 也不会对其触发，FTS 不会脏）。
        _before = conn.execute("SELECT count(*) AS n FROM messages").fetchone()["n"]
        if batch:
            conn.executemany(
                "INSERT OR IGNORE INTO messages(id, session, platform, workspace, role, ts, text)"
                " VALUES (?,?,?,?,?,?,?)", batch)
            conn.commit()
        _after = conn.execute("SELECT count(*) AS n FROM messages").fetchone()["n"]
        added = _after - _before
        skipped += max(0, len(batch) - added)
        total = conn.execute("SELECT count(*) AS n FROM messages").fetchone()["n"]
    return {"ok": True, "added": added, "skipped": skipped, "total": total}


def ingest_jsonl(file, *, session: str = "", platform: str = "", workspace: str = "",
                 path=None) -> dict:
    p = Path(file)
    rows = []
    for line in p.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return ingest_messages(rows, session=session or p.stem, platform=platform,
                           workspace=workspace, path=path)


def _scope_clauses(*, workspace=None, platform=None,
                   prefix: str = "") -> tuple[str, list]:
    """构造 platform/workspace 过滤的 SQL 片段（参数化；None/空串 = 不过滤）。"""
    clauses: list[str] = []
    params: list = []
    if platform not in (None, ""):
        clauses.append(f"{prefix}platform = ?")
        params.append(str(platform))
    if workspace not in (None, ""):
        clauses.append(f"{prefix}workspace = ?")
        params.append(str(workspace))
    if not clauses:
        return "", params
    return " AND " + " AND ".join(clauses), params


def search(query: str, k: int = 10, *, path=None, workspace=None,
           platform=None) -> list[dict]:
    """FTS/LIKE 检索；workspace/platform 为可选精确过滤，缺省不过滤（保持旧行为）。

    LS-047（v5.71）：检索是只读操作——库不存在时返回空结果，绝不自动建库建表。
    """
    q = str(query or "").strip()
    if not q:
        return []
    limit = max(1, int(k))
    # 库不存在：只读语义，返回空而不创建
    _p = Path(path) if path else db_path()
    if not _p.is_file():
        return []
    try:
        conn = _connect_readonly(path)
    except FileNotFoundError:
        return []
    with conn:
        # FTS5 trigram 只对 ≥3 字符的词元建索引：中文两字词（"云南"）MATCH 不到，
        # 短查询走 LIKE 兜底（200k 条内可接受；更长的词仍走 FTS 排序）。
        if len(q) < 3 or "%" in q or "_" in q:
            try:
                scope, scope_params = _scope_clauses(workspace=workspace, platform=platform)
                # LS2-108（v5.87）：LIKE 模式转义 % 与 _ 通配符——用户输入含百分号
                # 时不致退化成全表扫描，且 ESCAPE 子句让查询语义精确。
                _q_esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                rows = conn.execute(
                    "SELECT id, session, platform, workspace, role, ts, text, 0.0 AS score"
                    f" FROM messages WHERE text LIKE ? ESCAPE ?{scope} ORDER BY ts DESC LIMIT ?",
                    [f"%{_q_esc}%", "\\", *scope_params, limit]).fetchall()
                return [{"id": r["id"], "session": r["session"], "platform": r["platform"],
                         "workspace": r["workspace"], "role": r["role"], "ts": r["ts"],
                         "text": r["text"], "score": 0.0} for r in rows]
            except sqlite3.OperationalError:
                # 表未建（空库文件）：如实返回空
                return []
        # 长查询：FTS5 bm25 相关性排序（mode=ro 连接下 FTS 虚表只读可用）
        try:
            scope, scope_params = _scope_clauses(workspace=workspace, platform=platform,
                                                 prefix="m.")
            rows = conn.execute(
                "SELECT m.id, m.session, m.platform, m.workspace, m.role, m.ts, m.text,"
                " bm25(messages_fts) AS score"
                " FROM messages_fts JOIN messages m ON m.rowid = messages_fts.rowid"
                f" WHERE messages_fts MATCH ?{scope} ORDER BY score LIMIT ?",
                [q, *scope_params, limit]).fetchall()
        except sqlite3.OperationalError as exc:
            try:
                import failures
                failures.record("session_rag.search", f"{type(exc).__name__}: {exc}",
                                ctx={"q": q})
            except Exception as _e:
                # LS3-245：本模块只 `import core`（且是函数内惰性）——裸调 log_event 是
                # NameError，会把「记失败」变成真炸。用 core.log_event，并再兜一层。
                try:
                    import core as _core
                    _core.log_event("session_rag", f"静默异常: {_e}", level="warn")
                except Exception:
                    pass
            return []
    return [{"id": r["id"], "session": r["session"], "platform": r["platform"],
             "workspace": r["workspace"], "role": r["role"], "ts": r["ts"],
             "text": r["text"], "score": float(r["score"] or 0.0)} for r in rows]


def _connect_readonly(path=None):
    """LS-047（v5.71）：只读连接——文件不存在或只读时绝不自动建库建表。"""
    p = Path(path) if path else db_path()
    if not p.is_file():
        raise FileNotFoundError(f"会话库不存在：{p}")
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def stats(path=None) -> dict:
    """库概览：总数 + 按 platform/workspace 分组计数（P1 多平台/多工作区可见性）。

    LS-047（v5.71）：只读查询用 mode=ro 连接且不自动建库建表——
    查询一个不存在的库应报"不存在"而不是凭空创建一个空库。
    """
    try:
        conn = _connect_readonly(path)
    except FileNotFoundError as exc:
        return {"messages": 0, "sessions": 0, "path": str(path or db_path()),
                "by_platform": {}, "by_workspace": {}, "error": str(exc)}
    try:
        with conn:
            n = conn.execute("SELECT count(*) AS n FROM messages").fetchone()["n"]
            sess = conn.execute("SELECT count(DISTINCT session) AS n FROM messages").fetchone()["n"]
            by_platform = {str(r["platform"] or ""): r["n"] for r in conn.execute(
                "SELECT platform, count(*) AS n FROM messages GROUP BY platform ORDER BY n DESC")}
            by_workspace = {str(r["workspace"] or ""): r["n"] for r in conn.execute(
                "SELECT workspace, count(*) AS n FROM messages GROUP BY workspace ORDER BY n DESC")}
    except sqlite3.OperationalError as exc:
        # 表还没建（空库文件）：如实报告空态，不替用户建表
        return {"messages": 0, "sessions": 0, "path": str(path or db_path()),
                "by_platform": {}, "by_workspace": {}, "error": str(exc)}
    finally:
        conn.close()
    return {"messages": n, "sessions": sess, "path": str(path or db_path()),
            "by_platform": by_platform, "by_workspace": by_workspace}


def serve(host: str = "127.0.0.1", port: int = 8791, *, path=None) -> None:
    """极简 HTTP：POST /v1/search {"query","k"}、GET /health。仅本机。"""
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):  # 静默
            pass

        def _json(self, obj, code=200):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.split("?")[0] == "/health":
                self._json({"ok": True, **stats(path)})
            else:
                self._json({"error": "not found"}, 404)

        def do_POST(self):
            if self.path.split("?")[0] != "/v1/search":
                self._json({"error": "not found"}, 404)
                return
            try:
                n = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(min(n, 1 << 20)) or b"{}")
            except Exception:
                self._json({"error": "bad json"}, 400)
                return
            self._json({"results": search(data.get("query", ""), data.get("k", 10), path=path)})

    ThreadingHTTPServer((host, port), H).serve_forever()
