#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""vector_memory worker —— 本地向量记忆的实干层。

为什么存在这个文件：
App 的 JS 跑在宿主的 Node 权限模型里（--allow-fs-read=安装目录、--allow-fs-write=app-data），
连 fs.existsSync 都碰不到 ~/.hanako/agents/*/memory/facts.db。由 App spawn 出来的子进程
不继承这层限制，所以所有碰 facts.db 的活（建表、补嵌入、检索）一律交给这里。

协议：stdin 收一个 JSON 请求，stdout 吐一个 JSON 响应，日志走 stderr。
不需要任何第三方依赖（sqlite3 / urllib / array 都是标准库）。
"""

import array
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.request

# ---------------------------------------------------------------- consts --- #

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS fact_embeddings (
  fact_id INTEGER PRIMARY KEY,
  model TEXT NOT NULL,
  dims INTEGER NOT NULL,
  vector BLOB NOT NULL,
  content_hash TEXT NOT NULL,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  FOREIGN KEY(fact_id) REFERENCES facts(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_fact_embeddings_model
  ON fact_embeddings(model, dims);

CREATE TABLE IF NOT EXISTS fact_embedding_jobs (
  fact_id INTEGER PRIMARY KEY,
  reason TEXT NOT NULL,
  queued_at TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  FOREIGN KEY(fact_id) REFERENCES facts(id) ON DELETE CASCADE
);

CREATE TRIGGER IF NOT EXISTS hvm_facts_ai AFTER INSERT ON facts
BEGIN
  INSERT OR REPLACE INTO fact_embedding_jobs(fact_id, reason, queued_at, attempts, last_error)
  VALUES (new.id, 'insert', datetime('now'), 0, NULL);
END;

CREATE TRIGGER IF NOT EXISTS hvm_facts_au AFTER UPDATE OF fact, search_text, tags ON facts
BEGIN
  INSERT OR REPLACE INTO fact_embedding_jobs(fact_id, reason, queued_at, attempts, last_error)
  VALUES (new.id, 'update', datetime('now'), 0, NULL);
END;

CREATE TRIGGER IF NOT EXISTS hvm_facts_ad AFTER DELETE ON facts
BEGIN
  DELETE FROM fact_embeddings WHERE fact_id = old.id;
  DELETE FROM fact_embedding_jobs WHERE fact_id = old.id;
END;
"""

# 线性融合的权重（历史默认，回退时行为保持一致）
WEIGHTS_LINEAR = {"semantic": 0.55, "fts": 0.30, "tag": 0.10, "recency": 0.05}
# 量纲对齐（min-max）之后的权重：这时数字才真等于话语权，所以往语义偏。
# 2026-10-09 实测：0.55/0.30 在 minmax 下会把“语义最高但字面不撞”的那条挤在头部之外。
WEIGHTS_MINMAX = {"semantic": 0.65, "fts": 0.20, "tag": 0.10, "recency": 0.05}

CJK_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uac00-\ud7af]+")

BUSY_TIMEOUT_MS = 15000


class WorkerError(Exception):
    pass


def log(msg):
    sys.stderr.write("[vector-memory] %s\n" % msg)
    sys.stderr.flush()


# ------------------------------------------------------------- text utils --- #

def normalize_text(value):
    text = unicodedata.normalize("NFKC", str(value or "")).strip()
    return re.sub(r"\s+", " ", text).lower()


def content_hash(text):
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def text_for_embedding(fact, tags_raw):
    tags = []
    if isinstance(tags_raw, str):
        try:
            parsed = json.loads(tags_raw or "[]")
            if isinstance(parsed, list):
                tags = [t for t in parsed if isinstance(t, str)]
        except Exception:
            tags = []
    elif isinstance(tags_raw, list):
        tags = [t for t in tags_raw if isinstance(t, str)]
    return "\n".join([p for p in [fact or ""] + tags if p])


def cjk_ngrams(text):
    tokens = []
    for match in CJK_RE.finditer(text):
        chars = list(match.group(0))
        for size in (2, 3):
            if len(chars) < size:
                continue
            for i in range(len(chars) - size + 1):
                tokens.append("".join(chars[i:i + size]))
    return tokens


def build_fts_query(query):
    normalized = unicodedata.normalize("NFKC", str(query or "")).strip()
    if not normalized:
        return ""
    tokens = normalized.split()
    tokens += cjk_ngrams(normalized)
    seen, out = set(), []
    for token in tokens:
        tok = unicodedata.normalize("NFKC", token).strip()
        if not tok or tok in seen:
            continue
        seen.add(tok)
        out.append('"%s"' % tok.replace('"', '""'))
    return " OR ".join(out)


def has_cjk(text):
    return bool(CJK_RE.search(unicodedata.normalize("NFKC", str(text or ""))))


def normalize_vector(values):
    norm = 0.0
    for value in values:
        norm += value * value
    norm = norm ** 0.5 or 1.0
    return [float(v) / norm for v in values]


def vector_to_blob(values):
    return array.array("f", values).tobytes()


def blob_to_vector(blob):
    vec = array.array("f")
    vec.frombytes(blob)
    return vec


# ------------------------------------------------------------------- db ----- #

def open_db(path, read_only=False):
    if not path or not os.path.exists(path):
        raise WorkerError("facts.db 不存在：%s" % path)
    if read_only:
        con = sqlite3.connect("file:%s?mode=ro" % path.replace("?", "%3f"), uri=True, timeout=10)
    else:
        con = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000.0)
    con.execute("PRAGMA busy_timeout = %d" % BUSY_TIMEOUT_MS)
    # 外键级联：facts 被删时 fact_embeddings / fact_embedding_jobs 跟着走。
    # 触发器已经做了同一件事，这里再上一层，保证即使触发器被别的程序改掉也不留孤儿。
    con.execute("PRAGMA foreign_keys = ON")
    con.row_factory = sqlite3.Row
    return con


def has_table(con, name):
    return bool(con.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone())


def init_schema(con):
    con.executescript(SCHEMA_SQL)
    con.commit()


def fact_db_path(home, agent):
    return os.path.join(home, "agents", agent, "memory", "facts.db")


def resolve_db(req):
    """允许只传 agent（路径由这里拼），也允许直接给 db。"""
    db = req.get("db")
    if db:
        return db
    agent = req.get("agent")
    if agent and req.get("home"):
        return fact_db_path(req["home"], agent)
    raise WorkerError("缺少 db 路径，或缺少 agent + home")


def list_agents(home):
    agents_dir = os.path.join(home, "agents")
    if not os.path.isdir(agents_dir):
        return []
    found = []
    for name in sorted(os.listdir(agents_dir)):
        db = fact_db_path(home, name)
        if os.path.exists(db):
            found.append((name, db))
    return found


# --------------------------------------------------------------- embedding -- #

def embedding_endpoint(base_url):
    trimmed = str(base_url or "").strip().rstrip("/")
    if not trimmed:
        raise WorkerError("embeddingBaseUrl 未配置")
    if trimmed.endswith("/embeddings"):
        return trimmed
    return trimmed + "/embeddings"


def embed_texts(config, texts):
    url = embedding_endpoint(config.get("base_url"))
    model = str(config.get("model") or "").strip()
    dims = int(config.get("dims") or 0)
    timeout = float(config.get("timeout_ms") or 30000) / 1000.0
    headers = {"Content-Type": "application/json"}
    api_key = str(config.get("api_key") or "").strip()
    if api_key:
        headers["Authorization"] = "Bearer %s" % api_key

    def call(payload):
        body = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=body, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            detail = ""
            try:
                detail = err.read().decode("utf-8", "replace")[:400]
            except Exception:
                pass
            raise WorkerError("HTTP %s %s" % (err.code, detail.strip()))

    payload = {"model": model, "input": texts}
    if dims > 0:
        payload["dimensions"] = dims
    try:
        data = call(payload)
    except WorkerError as err:
        if dims > 0 and str(err).startswith("HTTP 400"):
            log("服务端拒绝 dimensions 参数，去掉重试一次")
            data = call({"model": model, "input": texts})
        else:
            raise

    vectors = [item.get("embedding") for item in (data.get("data") or [])]
    if not vectors or any(not isinstance(v, list) for v in vectors):
        raise WorkerError("embedding 响应缺少 data[].embedding")
    out = []
    for vec in vectors:
        if dims > 0 and len(vec) != dims:
            raise WorkerError("嵌入维度不匹配：期望 %d，实际 %d（改 embedding.dimensions 或换模型）"
                              % (dims, len(vec)))
        out.append(normalize_vector(vec))
    return out


# ------------------------------------------------------------------ jobs ---- #

def queue_missing(con, config):
    """把「没有向量」和「向量属于旧模型/旧维度」的事实都排进队列。"""
    model = str(config.get("model") or "").strip()
    dims = int(config.get("dims") or 0)
    init_schema(con)
    con.execute(
        """
        INSERT OR IGNORE INTO fact_embedding_jobs(fact_id, reason, queued_at)
        SELECT f.id, 'missing', datetime('now')
        FROM facts f
        LEFT JOIN fact_embeddings e ON e.fact_id = f.id
        WHERE e.fact_id IS NULL
        """
    )
    if model and dims:
        con.execute(
            """
            INSERT OR IGNORE INTO fact_embedding_jobs(fact_id, reason, queued_at)
            SELECT f.id, 'stale-model', datetime('now')
            FROM facts f
            JOIN fact_embeddings e ON e.fact_id = f.id
            WHERE e.model <> ? OR e.dims <> ?
            """,
            (model, dims),
        )
    con.commit()
    return con.execute("SELECT COUNT(*) FROM fact_embedding_jobs").fetchone()[0]


def drain(con, config, max_jobs):
    init_schema(con)
    model = str(config.get("model") or "").strip()
    dims = int(config.get("dims") or 0)
    batch_size = max(1, int(config.get("batch_size") or 32))
    if not model or not dims:
        raise WorkerError("embedding model / dimensions 未配置")

    rows = con.execute(
        """
        SELECT j.fact_id, f.fact, f.tags, e.content_hash AS existing_hash,
               e.model AS existing_model, e.dims AS existing_dims
        FROM fact_embedding_jobs j
        JOIN facts f ON f.id = j.fact_id
        LEFT JOIN fact_embeddings e ON e.fact_id = j.fact_id
        ORDER BY j.queued_at ASC
        LIMIT ?
        """,
        (max_jobs,),
    ).fetchall()

    candidates, skipped = [], 0
    for fact_id, fact, tags, existing_hash, existing_model, existing_dims in rows:
        text = text_for_embedding(fact, tags)
        digest = content_hash(text)
        if existing_hash == digest and existing_model == model and existing_dims == dims:
            con.execute("DELETE FROM fact_embedding_jobs WHERE fact_id = ?", (fact_id,))
            skipped += 1
            continue
        candidates.append({"id": fact_id, "text": text, "hash": digest})
    if skipped:
        con.commit()

    processed, failed = 0, 0
    for offset in range(0, len(candidates), batch_size):
        chunk = candidates[offset:offset + batch_size]
        try:
            vectors = embed_texts(config, [row["text"] for row in chunk])
        except Exception as err:
            failed += len(chunk)
            now = _utc_now()
            for row in chunk:
                con.execute(
                    """
                    UPDATE fact_embedding_jobs
                    SET attempts = attempts + 1, last_error = ?, queued_at = ?
                    WHERE fact_id = ?
                    """,
                    (str(err)[:400], now, row["id"]),
                )
            con.commit()
            log("嵌入失败：%s" % err)
            break
        now = _utc_now()
        for row, vector in zip(chunk, vectors):
            con.execute(
                """
                INSERT INTO fact_embeddings(fact_id, model, dims, vector, content_hash, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fact_id) DO UPDATE SET
                  model = excluded.model,
                  dims = excluded.dims,
                  vector = excluded.vector,
                  content_hash = excluded.content_hash,
                  updated_at = excluded.updated_at
                """,
                (row["id"], model, dims, vector_to_blob(vector), row["hash"], now, now),
            )
            con.execute("DELETE FROM fact_embedding_jobs WHERE fact_id = ?", (row["id"],))
            processed += 1
        con.commit()

    remaining = con.execute("SELECT COUNT(*) FROM fact_embedding_jobs").fetchone()[0]
    total = con.execute("SELECT COUNT(*) FROM fact_embeddings").fetchone()[0]
    return {
        "queued": len(rows),
        "processed": processed,
        "skipped": skipped,
        "failed": failed,
        "remaining": remaining,
        "total_embeddings": total,
    }


def _utc_now():
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())


# -------------------------------------------------------------- doc index --- #
# 分层记忆（1.6 起）把内容摊成 summaries/*.json、longterm.md、week.md、today.md、
# daily/*.md。这些都不在 facts.db 里，语义检索够不到。这里给它们单独建一份索引，
# 放在 App 自己的 dataDir 下（index.db），facts.db 只读不动。

DOC_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS doc_files (
  source_path TEXT PRIMARY KEY,
  source TEXT NOT NULL,
  agent TEXT NOT NULL,
  day TEXT,
  file_hash TEXT NOT NULL,
  chunk_count INTEGER NOT NULL DEFAULT 0,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS doc_chunks (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  source_path TEXT NOT NULL,
  source TEXT NOT NULL,
  agent TEXT NOT NULL,
  day TEXT,
  heading TEXT,
  chunk_index INTEGER NOT NULL,
  content TEXT NOT NULL,
  content_hash TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_doc_chunks_path ON doc_chunks(source_path);
CREATE INDEX IF NOT EXISTS idx_doc_chunks_agent ON doc_chunks(agent);

CREATE TABLE IF NOT EXISTS doc_embeddings (
  chunk_id INTEGER PRIMARY KEY,
  model TEXT NOT NULL,
  dims INTEGER NOT NULL,
  vector BLOB NOT NULL,
  content_hash TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  FOREIGN KEY(chunk_id) REFERENCES doc_chunks(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_doc_embeddings_model ON doc_embeddings(model, dims);
"""

# 1.6.19 起记忆产物搬进了 studios/<id>/contextloom/studio.db，
# 那边已经是切好的句子（sentences[].text + sources[]），不再需要自己分块。
# summary 指向旧的 agents/<id>/memory/summaries/*.json（已停写，作为历史存档保留）。
DOC_SOURCES_DEFAULT = "studio,summary"
DOC_CHUNK_CHARS = 600

# studio.db 里值得索引的 kind（kind_id → 源名）
STUDIO_KINDS = {2: "facts", 3: "longterm", 5: "segment", 7: "diary"}
STUDIO_PREFIX = "studio:"


def index_db_path(req, home):
    """索引库固定在 App 的 dataDir；拿不到 dataDir 时退回 app-data 约定路径。"""
    data_dir = req.get("data_dir")
    if not data_dir:
        data_dir = os.path.join(home, "app-data", "local-vector-memory")
    try:
        os.makedirs(data_dir, exist_ok=True)
    except Exception:
        pass
    return os.path.join(data_dir, "index.db")


def open_index_db(req, home):
    path = index_db_path(req, home)
    con = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000.0)
    con.execute("PRAGMA busy_timeout = %d" % BUSY_TIMEOUT_MS)
    con.execute("PRAGMA foreign_keys = ON")
    con.row_factory = sqlite3.Row
    con.executescript(DOC_SCHEMA_SQL)
    con.commit()
    return con


def split_markdown(text, max_chars=DOC_CHUNK_CHARS):
    """按空行分段；超长段落按行累积再切，避免单块过长稀释语义。"""
    blocks = []
    for para in re.split(r"\n\s*\n", str(text or "").strip()):
        para = para.strip()
        if not para:
            continue
        if len(para) <= max_chars:
            blocks.append(para)
            continue
        buf = ""
        for line in para.split("\n"):
            if buf and len(buf) + len(line) + 1 > max_chars:
                blocks.append(buf.strip())
                buf = line
            else:
                buf = (buf + "\n" + line) if buf else line
        if buf.strip():
            blocks.append(buf.strip())
    return blocks


def chunks_for_summary(path):
    """会话摘要：按 ### 小节切，带着 session_id 和本地日期。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception as err:
        log("摘要读取失败 %s：%s" % (path, err))
        return []
    summary = str(data.get("summary") or "").strip()
    if not summary:
        return []
    span = data.get("source_time_range") or {}
    local_dates = span.get("localDates") or []
    day = str(local_dates[0]) if local_dates else (str(data.get("created_at") or "")[:10] or None)

    parts, heading, buf = [], None, []
    for line in summary.split("\n"):
        m = re.match(r"^#{2,6}\s+(.+)$", line.strip())
        if m:
            body = "\n".join(buf).strip()
            if body:
                parts.append((heading, body))
            heading, buf = m.group(1).strip(), []
        else:
            buf.append(line)
    body = "\n".join(buf).strip()
    if body:
        parts.append((heading, body))
    if not parts:
        parts = [(None, summary)]

    out = []
    for head, body in parts:
        for piece in split_markdown(body):
            out.append({"heading": head, "content": piece, "day": day})
    return out


def chunks_for_markdown(path, day_hint=None):
    """长期/周/日：按 ## 小节切，没有小节就整段切。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            text = fh.read()
    except Exception as err:
        log("读取失败 %s：%s" % (path, err))
        return []
    if not text.strip():
        return []
    out, heading, buf = [], None, []
    for line in text.split("\n"):
        m = re.match(r"^#{1,6}\s+(.+)$", line.strip())
        if m:
            body = "\n".join(buf).strip()
            if body:
                for piece in split_markdown(body):
                    out.append({"heading": heading, "content": piece, "day": day_hint})
            heading, buf = m.group(1).strip(), []
        else:
            buf.append(line)
    body = "\n".join(buf).strip()
    if body:
        for piece in split_markdown(body):
            out.append({"heading": heading, "content": piece, "day": day_hint})
    # 标题里的日期优先当 day（week.md 的 "## 2026-11-24"）
    for item in out:
        if item["day"] is None and item["heading"]:
            m = re.match(r"^(\d{4}-\d{2}-\d{2})", item["heading"])
            if m:
                item["day"] = m.group(1)
    return out


def studio_db_paths(home):
    """列出 studios/*/contextloom/studio.db（一个 Studio 一个库）。"""
    base = os.path.join(home, "studios")
    out = []
    if not os.path.isdir(base):
        return out
    for name in sorted(os.listdir(base)):
        path = os.path.join(base, name, "contextloom", "studio.db")
        if os.path.exists(path):
            out.append((name, path))
    return out


def chunk_sentences(sentences, max_chars=DOC_CHUNK_CHARS):
    """把带 sources 的句子数组聚成块：既保留溯源，又不让单块太短。"""
    out, buf, refs = [], [], []
    for item in sentences or []:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        if buf and len("\n".join(buf + [text])) > max_chars:
            out.append({"text": "\n".join(buf), "refs": list(dict.fromkeys(refs))})
            buf, refs = [], []
        buf.append(text)
        for src in item.get("sources") or []:
            if isinstance(src, str):
                refs.append(src)
    if buf:
        out.append({"text": "\n".join(buf), "refs": list(dict.fromkeys(refs))})
    return out


def chunks_for_studio_body(source, body):
    """把 studio.db 的 body 变成统一的块格式。

    refs 存成 memory_dig 认的格式（segment:<id> / diary:<id> / longterm:<id>），
    这样搜到一条就能直接拿 ref 去下钻原文。
    """
    node_id = str(body.get("id") or "").strip()
    node_ref = "%s:%s" % (source, node_id) if node_id else None
    if source in ("segment", "diary"):
        day = body.get("day") or str(body.get("occurredAt") or "")[:10] or None
        heading = body.get("title") or body.get("day") or None
        return [
            {"heading": heading, "content": piece["text"], "day": day,
             "refs": node_ref or ",".join(piece["refs"])}
            for piece in chunk_sentences(body.get("sentences"))
        ]
    if source == "longterm":
        return [
            {"heading": "长期画像", "content": piece["text"],
             "day": body.get("day"), "refs": node_ref or ",".join(piece["refs"])}
            for piece in chunk_sentences(body.get("portrait"))
        ]
    if source == "facts":
        out = []
        for fact in body.get("facts") or []:
            if not isinstance(fact, dict):
                continue
            text = str(fact.get("text") or "").strip()
            if not text:
                continue
            out.append({
                "heading": "重要事实", "content": text,
                "day": fact.get("confirmedDay") or body.get("day"),
                "refs": node_ref or ",".join([s for s in (fact.get("sources") or []) if isinstance(s, str)]),
            })
        return out
    return []


def collect_studio_entries(home, agent):
    """把 studio.db 的记忆产物读成与文件等价的条目。

    longterm / facts 是版本化快照（body 带 version / previous），
    只取最新那一版；segment / diary 是增量内容，全保留。
    """
    entries = []
    latest = {}
    for studio_id, db in studio_db_paths(home):
        try:
            con = sqlite3.connect(
                "file:%s?mode=ro" % db.replace("?", "%3f"), uri=True, timeout=10
            )
            con.execute("PRAGMA busy_timeout = %d" % BUSY_TIMEOUT_MS)
            con.row_factory = sqlite3.Row
        except Exception as err:
            log("studio.db 打不开 %s：%s" % (db, err))
            continue
        try:
            rows = con.execute(
                "SELECT seq, item_id, kind_id, body FROM items "
                "WHERE kind_id IN (2, 3, 5, 7) ORDER BY seq"
            ).fetchall()
        except Exception as err:
            log("studio.db 读取失败 %s：%s" % (db, err))
            rows = []
        finally:
            con.close()

        for row in rows:
            source = STUDIO_KINDS.get(row["kind_id"])
            if not source:
                continue
            raw = row["body"]
            if not isinstance(raw, str):
                continue
            try:
                body = json.loads(raw)
            except Exception:
                continue
            if str(body.get("agent") or "") != agent:
                continue
            entry = {
                "vpath": "%s%s:%s:%s" % (STUDIO_PREFIX, studio_id, source, row["item_id"]),
                "source": source,
                "day": body.get("day") or str(body.get("occurredAt") or "")[:10] or None,
                "raw": raw,
                "body": body,
                "version": int(body.get("version") or 0),
                "seq": int(row["seq"]),
            }
            if source in ("longterm", "facts"):
                key = (studio_id, source)
                best = latest.get(key)
                if best is None or (entry["version"], entry["seq"]) > (best["version"], best["seq"]):
                    latest[key] = entry
            else:
                entries.append(entry)

    entries.extend(latest.values())
    for entry in entries:
        entry["chunks"] = chunks_for_studio_body(entry["source"], entry["body"])
    return [e for e in entries if e["chunks"]]


def doc_sources(home, agent, enabled):
    """列出要索引的文件：(source, path, day_hint)。"""
    wanted = {s.strip() for s in str(enabled or "").split(",") if s.strip()}
    base = os.path.join(home, "agents", agent, "memory")
    if not os.path.isdir(base):
        return []
    found = []
    if "longterm" in wanted or "layer" in wanted:
        for name in ("longterm.md", "week.md", "today.md"):
            p = os.path.join(base, name)
            if os.path.exists(p):
                found.append((name[:-3], p, None))
    if "daily" in wanted or "layer" in wanted:
        d = os.path.join(base, "daily")
        if os.path.isdir(d):
            for fn in sorted(os.listdir(d)):
                if fn.endswith(".md"):
                    found.append(("daily", os.path.join(d, fn), fn[:-3]))
    if "summary" in wanted or "all" in wanted:
        d = os.path.join(base, "summaries")
        if os.path.isdir(d):
            for fn in sorted(os.listdir(d)):
                if fn.endswith(".json"):
                    found.append(("summary", os.path.join(d, fn), None))
    return found


def ensure_doc_columns(con):
    """老库升级：doc_chunks 需要 refs 列（溯源锚点）。"""
    cols = {row[1] for row in con.execute("PRAGMA table_info(doc_chunks)").fetchall()}
    if "refs" not in cols:
        try:
            con.execute("ALTER TABLE doc_chunks ADD COLUMN refs TEXT")
            con.commit()
        except sqlite3.Error as err:
            log("加 refs 列失败：%s" % err)


def refresh_doc_index(con, config, home, agent, limit):
    """同步索引：变了的重切重嵌，文件没了的删块。幂等，随时可重入。"""
    enabled_raw = str(config.get("doc_sources") or DOC_SOURCES_DEFAULT)
    enabled = {s.strip() for s in enabled_raw.split(",") if s.strip()}
    model = str(config.get("model") or "").strip()
    dims = int(config.get("dims") or 0)
    ensure_doc_columns(con)

    # studio.db 里的记忆产物：当成虚拟文件参与同一套对账/增量逻辑
    studio_cache = {}
    if "studio" in enabled or "all" in enabled:
        try:
            for entry in collect_studio_entries(home, agent):
                studio_cache[entry["vpath"]] = entry
        except Exception as err:
            log("studio 源读取失败：%s" % err)

    files = doc_sources(home, agent, enabled_raw)
    for vpath, entry in studio_cache.items():
        files.append((entry["source"], vpath, entry["day"]))
    seen = {path for _, path, _ in files}

    # 1) 对账：文件已消失的块全删
    removed = 0
    for row in con.execute("SELECT source_path FROM doc_files WHERE agent = ?", (agent,)).fetchall():
        if row["source_path"] not in seen:
            for chunk in con.execute(
                "SELECT id FROM doc_chunks WHERE source_path = ?", (row["source_path"],)
            ).fetchall():
                con.execute("DELETE FROM doc_embeddings WHERE chunk_id = ?", (chunk["id"],))
            con.execute("DELETE FROM doc_chunks WHERE source_path = ?", (row["source_path"],))
            con.execute("DELETE FROM doc_files WHERE source_path = ?", (row["source_path"],))
            removed += 1

    # 2) 粗筛：内容 hash 没变就跳过
    changed = []
    for source, path, day_hint in files:
        entry = studio_cache.get(path)
        if entry is not None:
            chunks = entry["chunks"]
            digest = hashlib.sha256(
                "\n".join(
                    chunk["content"] + "|" + (chunk.get("refs") or "") for chunk in chunks
                ).encode("utf-8")
            ).hexdigest()
            if not chunks:
                continue
        else:
            try:
                with open(path, "rb") as fh:
                    raw = fh.read()
            except Exception:
                continue
            digest = hashlib.sha256(raw).hexdigest()
            if source == "summary":
                chunks = chunks_for_summary(path)
            else:
                chunks = chunks_for_markdown(path, day_hint)
        row = con.execute(
            "SELECT file_hash FROM doc_files WHERE source_path = ?", (path,)
        ).fetchone()
        if row and row["file_hash"] == digest:
            continue
        changed.append((source, path, day_hint, digest, chunks))
    if removed:
        con.commit()

    # 3) 重建变更文件的块
    pending = []
    for source, path, day_hint, digest, chunks in changed:
        old = con.execute(
            "SELECT id, content_hash FROM doc_chunks WHERE source_path = ?", (path,)
        ).fetchall()
        old_by_hash = {r["content_hash"]: r["id"] for r in old}
        keep, fresh = set(), []
        for index, chunk in enumerate(chunks):
            chash = content_hash(chunk["content"])
            if chash in old_by_hash:
                cid = old_by_hash[chash]
                con.execute(
                    "UPDATE doc_chunks SET refs = ? WHERE id = ?",
                    (chunk.get("refs") or None, cid),
                )
                keep.add(cid)
                continue
            fresh.append((index, chunk, chash))
        for row in old:
            if row["id"] not in keep:
                con.execute("DELETE FROM doc_embeddings WHERE chunk_id = ?", (row["id"],))
                con.execute("DELETE FROM doc_chunks WHERE id = ?", (row["id"],))
        for index, chunk, chash in fresh:
            cur = con.execute(
                """
                INSERT INTO doc_chunks(source_path, source, agent, day, heading, chunk_index, content, content_hash, refs)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (path, source, agent, chunk["day"], chunk["heading"], index,
                 chunk["content"], chash, chunk.get("refs") or None),
            )
            pending.append((cur.lastrowid, chunk["content"], chash))
        con.execute(
            """
            INSERT INTO doc_files(source_path, source, agent, day, file_hash, chunk_count, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(source_path) DO UPDATE SET
              source = excluded.source, agent = excluded.agent, day = excluded.day,
              file_hash = excluded.file_hash, chunk_count = excluded.chunk_count,
              updated_at = excluded.updated_at
            """,
            (path, source, agent, day_hint, digest, len(chunks), _utc_now()),
        )
    con.commit()

    # 4) 补嵌入：既包括本轮新切出的块，也包括之前因 limit 截断没嵌完的
    if model and dims:
        queued_ids = {row[0] for row in pending}
        for row in con.execute(
            """
            SELECT c.id, c.content, c.content_hash FROM doc_chunks c
            LEFT JOIN doc_embeddings e ON e.chunk_id = c.id
            WHERE c.agent = ? AND (e.chunk_id IS NULL OR e.model <> ? OR e.dims <> ?)
            ORDER BY c.id ASC
            """,
            (agent, model, dims),
        ).fetchall():
            if row["id"] not in queued_ids:
                pending.append((row["id"], row["content"], row["content_hash"]))

    processed, failed = 0, 0
    if pending and model and dims:
        batch_size = max(1, int(config.get("batch_size") or 32))
        todo = pending[:max(1, int(limit or 500))]
        for offset in range(0, len(todo), batch_size):
            batch = todo[offset:offset + batch_size]
            try:
                vectors = embed_texts(config, [row[1] for row in batch])
            except Exception as err:
                failed += len(batch)
                log("文档嵌入失败：%s" % err)
                break
            now = _utc_now()
            for (chunk_id, _, chash), vector in zip(batch, vectors):
                con.execute(
                    """
                    INSERT INTO doc_embeddings(chunk_id, model, dims, vector, content_hash, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(chunk_id) DO UPDATE SET
                      model = excluded.model, dims = excluded.dims, vector = excluded.vector,
                      content_hash = excluded.content_hash, updated_at = excluded.updated_at
                    """,
                    (chunk_id, model, dims, vector_to_blob(vector), chash, now),
                )
                processed += 1
            con.commit()

    total_chunks = con.execute(
        "SELECT COUNT(*) FROM doc_chunks WHERE agent = ?", (agent,)
    ).fetchone()[0]
    total_vecs = con.execute(
        "SELECT COUNT(*) FROM doc_embeddings e JOIN doc_chunks c ON c.id = e.chunk_id WHERE c.agent = ?",
        (agent,),
    ).fetchone()[0]
    return {
        "scanned": len(files),
        "changed": len(changed),
        "removed": removed,
        "processed": processed,
        "failed": failed,
        "chunks": total_chunks,
        "embeddings": total_vecs,
        "pending": max(0, len(pending) - processed),
    }


def doc_stats(con, agent, config):
    model = str(config.get("model") or "").strip()
    dims = int(config.get("dims") or 0)
    chunks = con.execute(
        "SELECT COUNT(*) FROM doc_chunks WHERE agent = ?", (agent,)
    ).fetchone()[0]
    vecs = con.execute(
        "SELECT COUNT(*) FROM doc_embeddings e JOIN doc_chunks c ON c.id = e.chunk_id WHERE c.agent = ?",
        (agent,),
    ).fetchone()[0]
    by_source = [
        {"source": row[0], "chunks": row[1]}
        for row in con.execute(
            "SELECT source, COUNT(*) FROM doc_chunks WHERE agent = ? GROUP BY source ORDER BY 2 DESC",
            (agent,),
        )
    ]
    stale = con.execute(
        """
        SELECT COUNT(*) FROM doc_embeddings e
        JOIN doc_chunks c ON c.id = e.chunk_id
        WHERE c.agent = ? AND (e.model <> ? OR e.dims <> ?)
        """,
        (agent, model, dims),
    ).fetchone()[0] if model and dims else 0
    return {
        "chunks": chunks,
        "embeddings": vecs,
        "missing": max(0, chunks - vecs),
        "stale_model_rows": stale,
        "by_source": by_source,
        "coverage": (vecs / chunks) if chunks else 1.0,
    }


def doc_candidates(con, query, query_vector, config, agent, limit):
    """文档块的召回：关键词 LIKE + 向量余弦，两路各自归一化后再并。"""
    rows = con.execute(
        "SELECT id, source, day, heading, content, refs FROM doc_chunks WHERE agent = ?", (agent,)
    ).fetchall()
    if not rows:
        return [], {}
    needle = str(query or "").strip()
    keyword_ids = {}
    if needle:
        for row in rows:
            if needle in row["content"] or (row["heading"] and needle in row["heading"]):
                keyword_ids[row["id"]] = 1.0

    semantic = {}
    if query_vector:
        model = str(config.get("model") or "").strip()
        dims = int(config.get("dims") or 0)
        for row in con.execute(
            """
            SELECT c.id, e.vector FROM doc_embeddings e
            JOIN doc_chunks c ON c.id = e.chunk_id
            WHERE c.agent = ? AND e.model = ? AND e.dims = ?
            """,
            (agent, model, dims),
        ).fetchall():
            vec = blob_to_vector(row["vector"])
            n = min(len(query_vector), len(vec))
            score = 0.0
            for i in range(n):
                score += query_vector[i] * vec[i]
            semantic[row["id"]] = max(-1.0, min(1.0, score))

    scored = []
    for row in rows:
        sem = semantic.get(row["id"])
        kw = keyword_ids.get(row["id"], 0.0)
        if sem is None and not kw:
            continue
        recency = score_recency(row["day"]) if row["day"] else 0.0
        scored.append((row, sem or 0.0, kw, recency))
    if not scored:
        return [], {}

    sem_norm = _minmax({row["id"]: sem for row, sem, _, _ in scored})
    scored.sort(
        key=lambda item: (
            0.70 * sem_norm.get(item[0]["id"], 0.0) + 0.20 * item[2] + 0.10 * item[3]
        ),
        reverse=True,
    )
    picked = scored[:limit]
    out = []
    for row, sem, kw, recency in picked:
        final = 0.70 * sem_norm.get(row["id"], 0.0) + 0.20 * kw + 0.10 * recency
        out.append({
            "id": row["id"],
            "fact": row["content"],
            "tags": [],
            "time": row["day"],
            "session_id": None,
            "created_at": row["day"],
            "score": round(final, 6),
            "semanticScore": round(sem, 6),
            "ftsScore": round(kw, 6),
            "semNorm": round(sem_norm.get(row["id"], 0.0), 6),
            "ftsNorm": round(kw, 6),
            "tagScore": 0.0,
            "recencyScore": round(recency, 6),
            "source": "doc-vector" if sem and not kw else ("doc-keyword" if kw and not sem else "doc-hybrid"),
            "docSource": row["source"],
            "heading": row["heading"],
            "day": row["day"],
            "refs": row["refs"],
        })
    return out, {"pool": len(rows), "scored": len(scored)}


# ----------------------------------------------------------------- search --- #

def _weights(config, fusion):
    """按融合方式取默认权重，并允许 config 覆盖（调参用）。"""
    weights = dict(WEIGHTS_MINMAX if fusion == "minmax" else WEIGHTS_LINEAR)
    for key, cfg_key in (("semantic", "w_semantic"), ("fts", "w_fts"),
                         ("tag", "w_tag"), ("recency", "w_recency")):
        value = config.get(cfg_key)
        if value is None:
            continue
        try:
            weights[key] = float(value)
        except (TypeError, ValueError):
            continue
    return weights


def _minmax(values):
    """把一条通道的分数线性拉伸到 0-1（候选集内比较）。

    两个通道量纲不同时直接加权相加，等于让量纲大的那个说了算。
    本通道没有任何区分度（全同分/只有一个候选）时给中性值 0.5，
    不奖也不罚，把排序交给别的信号。
    """
    if not values:
        return {}
    lo = min(values.values())
    hi = max(values.values())
    if hi - lo < 1e-9:
        return {key: 0.5 for key in values}
    return {key: (value - lo) / (hi - lo) for key, value in values.items()}


def fts_candidates(con, query, limit):
    fts_query = build_fts_query(query)
    if not fts_query:
        return []
    try:
        rows = con.execute(
            """
            SELECT f.*, rank
            FROM facts_fts fts
            JOIN facts f ON f.id = fts.rowid
            WHERE facts_fts MATCH ?
            ORDER BY rank
            LIMIT ?
            """,
            (fts_query, limit),
        ).fetchall()
    except sqlite3.Error as err:
        log("FTS 查询失败(%s)，退回 LIKE" % err)
        rows = []
    if not rows and has_cjk(query):
        rows = con.execute(
            """
            SELECT *, 0 AS rank FROM facts
            WHERE fact LIKE '%' || ? || '%'
            ORDER BY time DESC, created_at DESC
            LIMIT ?
            """,
            (query, limit),
        ).fetchall()
    return rows


def vector_candidates(con, query_vector, limit, model, dims):
    rows = con.execute(
        """
        SELECT f.*, e.vector
        FROM fact_embeddings e
        JOIN facts f ON f.id = e.fact_id
        WHERE e.model = ? AND e.dims = ?
        """,
        (model, dims),
    ).fetchall()
    scored = []
    qv = query_vector
    for row in rows:
        vec = blob_to_vector(row["vector"])
        n = min(len(qv), len(vec))
        score = 0.0
        for i in range(n):
            score += qv[i] * vec[i]
        scored.append((score, row))
    scored.sort(key=lambda item: item[0], reverse=True)
    return scored[:limit], len(rows)


def parse_tags(raw):
    try:
        tags = json.loads(raw or "[]")
        return tags if isinstance(tags, list) else []
    except Exception:
        return []


def score_tags(fact_tags, query_tags):
    if not query_tags:
        return 0.0
    haystack = {normalize_text(t) for t in fact_tags}
    hits = sum(1 for t in query_tags if normalize_text(t) in haystack)
    return hits / len(query_tags)


def score_recency(raw_date):
    if not raw_date:
        return 0.0
    text = str(raw_date).strip().replace("Z", "")
    parsed = None
    for fmt, size in (("%Y-%m-%dT%H:%M:%S", 19), ("%Y-%m-%dT%H:%M", 16),
                      ("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16),
                      ("%Y-%m-%d", 10)):
        try:
            parsed = time.mktime(time.strptime(text[:size], fmt))
            break
        except Exception:
            continue
    if parsed is None:
        return 0.0
    days = max(0.0, (time.time() - parsed) / 86400.0)
    return pow(2.718281828459045, -days / 30.0)


def search(con, config, query, limit, tags, agent=None, index_con=None):
    warnings = []
    fts_limit = int(config.get("fts_candidates") or 200)
    vec_limit = int(config.get("vector_candidates") or 80)
    model = str(config.get("model") or "").strip()
    dims = int(config.get("dims") or 0)

    query_vector = None

    fts_rows = fts_candidates(con, query, fts_limit)
    fts_scores = {}
    total = max(len(fts_rows), 1)
    for index, row in enumerate(fts_rows):
        fts_scores[row["id"]] = 1.0 - index / total

    semantic_scores = {}
    vec_considered = 0
    if model and dims and query.strip():
        try:
            query_vector = embed_texts(config, [query])[0]
            vec_rows, vec_considered = vector_candidates(con, query_vector, vec_limit, model, dims)
            for score, row in vec_rows:
                semantic_scores[row["id"]] = max(-1.0, min(1.0, score))
        except Exception as err:
            warnings.append("语义检索已跳过：%s" % err)
    elif not model or not dims:
        warnings.append("语义检索已跳过：embedding model/dimensions 未配置")

    merged = {}
    for row in fts_rows:
        merged[row["id"]] = row
    if semantic_scores:
        ids = list(semantic_scores.keys())
        placeholders = ",".join("?" for _ in ids)
        for row in con.execute("SELECT * FROM facts WHERE id IN (%s)" % placeholders, ids):
            merged.setdefault(row["id"], row)

    # 融合前的量纲对齐：语义只在 0.3~0.5 活动，关键词却铺满 0~1，
    # 直接相加等于让量纲大的那个说了算（2026-10-09 实测确认）。
    fusion = str(config.get("fusion") or "minmax").lower()
    sem_final, fts_final = semantic_scores, fts_scores
    if fusion == "minmax":
        ids = list(merged.keys())
        sem_final = _minmax({i: semantic_scores.get(i, 0.0) for i in ids})
        fts_final = _minmax({i: fts_scores.get(i, 0.0) for i in ids})

    weights = _weights(config, fusion)
    query_tags = [t for t in (tags or []) if isinstance(t, str)]
    results = []
    for fact_id, row in merged.items():
        fact_tags = parse_tags(row["tags"])
        semantic = semantic_scores.get(fact_id, 0.0)
        fts_score = fts_scores.get(fact_id, 0.0)
        tag_score = score_tags(fact_tags, query_tags)
        recency = score_recency(row["time"] or row["created_at"])
        sem_used = sem_final.get(fact_id, 0.0)
        fts_used = fts_final.get(fact_id, 0.0)
        score = (weights["semantic"] * sem_used + weights["fts"] * fts_used
                 + weights["tag"] * tag_score + weights["recency"] * recency)
        source = "hybrid" if semantic and fts_score else ("vector" if semantic else "fts")
        results.append({
            "id": fact_id,
            "fact": row["fact"],
            "tags": fact_tags,
            "time": row["time"],
            "session_id": row["session_id"],
            "created_at": row["created_at"],
            "score": round(score, 6),
            "semanticScore": round(semantic, 6),
            "ftsScore": round(fts_score, 6),
            "semNorm": round(sem_used, 6),
            "ftsNorm": round(fts_used, 6),
            "tagScore": round(tag_score, 6),
            "recencyScore": round(recency, 6),
            "source": source,
        })
    results.sort(key=lambda item: item["score"], reverse=True)

    stale = con.execute(
        "SELECT COUNT(*) FROM fact_embeddings WHERE model <> ? OR dims <> ?", (model, dims)
    ).fetchone()[0] if model and dims else 0
    if stale:
        warnings.append("有 %d 条向量属于旧模型，跑一次补全即可重建" % stale)

    # 分层记忆通道：summary / longterm / week / daily 不在 facts.db 里，
    # 走 App 自己的 index.db。doc_sources 为空或 off 时整条通道不启用。
    doc_total, doc_pool = 0, 0
    doc_sources_cfg = str(config.get("doc_sources") or "").strip()
    if index_con is not None and agent and doc_sources_cfg.lower() not in ("", "off", "none", "0"):
        try:
            doc_hits, doc_meta = doc_candidates(
                index_con, query, query_vector, config, agent, int(config.get("doc_candidates") or 12)
            )
            doc_pool = doc_meta.get("pool", 0)
            if doc_hits:
                doc_total = len(doc_hits)
                results.extend(doc_hits)
                results.sort(key=lambda item: item["score"], reverse=True)
        except Exception as err:
            warnings.append("分层记忆检索已跳过：%s" % err)

    return {
        "results": results[:limit],
        "warnings": warnings,
        "vector_pool": vec_considered,
        "fts_pool": len(fts_rows),
        "doc_pool": doc_pool,
        "doc_hits": doc_total,
    }


# ---------------------------------------------------------------- reports --- #

def db_stats(con, config):
    model = str(config.get("model") or "").strip()
    dims = int(config.get("dims") or 0)
    facts = con.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
    embeddings = con.execute("SELECT COUNT(*) FROM fact_embeddings").fetchone()[0]
    pending = con.execute("SELECT COUNT(*) FROM fact_embedding_jobs").fetchone()[0]
    failed = con.execute(
        "SELECT COUNT(*) FROM fact_embedding_jobs WHERE COALESCE(last_error,'') <> ''"
    ).fetchone()[0]
    models = [
        {"model": row[0], "dims": row[1], "count": row[2]}
        for row in con.execute(
            "SELECT model, dims, COUNT(*) FROM fact_embeddings GROUP BY model, dims ORDER BY 3 DESC"
        )
    ]
    stale = con.execute(
        "SELECT COUNT(*) FROM fact_embeddings WHERE model <> ? OR dims <> ?", (model, dims)
    ).fetchone()[0] if model and dims else 0
    return {
        "facts": facts,
        "embeddings": embeddings,
        "missing": max(0, facts - embeddings),
        "pending_jobs": pending,
        "failed_jobs": failed,
        "coverage": (embeddings / facts) if facts else 1.0,
        "models": models,
        "stale_model_rows": stale,
    }


def cmd_agents(req):
    home = req.get("home")
    config = req.get("config") or {}
    out = []
    idx = None
    if home:
        try:
            idx = open_index_db(req, home)
        except Exception as err:
            log("索引库打不开：%s" % err)
            idx = None
    try:
        for agent, db in list_agents(home):
            try:
                con = open_db(db)
                if not has_table(con, "fact_embeddings"):
                    init_schema(con)
                stats = db_stats(con, config)
                con.close()
                stats["agent"] = agent
                stats["db"] = db
                if idx is not None:
                    try:
                        stats["docs"] = doc_stats(idx, agent, config)
                    except Exception as err:
                        stats["docsError"] = str(err)
                out.append(stats)
            except Exception as err:
                out.append({"agent": agent, "db": db, "error": str(err)})
    finally:
        if idx is not None:
            idx.close()
    return {"agents": out}


def cmd_status(req):
    con = open_db(resolve_db(req))
    home = req.get("home")
    agent = req.get("agent")
    try:
        init_schema(con)
        stats = db_stats(con, req.get("config") or {})
        recent = [
            {"id": row[0], "fact": row[1], "created_at": row[2]}
            for row in con.execute(
                "SELECT id, fact, created_at FROM facts ORDER BY created_at DESC, id DESC LIMIT 5"
            )
        ]
        stats["recent"] = recent
        if home and agent:
            try:
                idx = open_index_db(req, home)
                try:
                    stats["docs"] = doc_stats(idx, agent, req.get("config") or {})
                finally:
                    idx.close()
            except Exception as err:
                stats["docsError"] = str(err)
        return stats
    finally:
        con.close()


def cmd_search(req):
    con = open_db(resolve_db(req), read_only=True)
    home = req.get("home")
    agent = req.get("agent")
    index_con = None
    try:
        if home and agent:
            index_con = open_index_db(req, home)
        return search(con, req.get("config") or {}, str(req.get("query") or ""),
                      int(req.get("limit") or 10), req.get("tags") or [],
                      agent=agent, index_con=index_con)
    finally:
        con.close()
        if index_con is not None:
            index_con.close()


def cmd_backfill(req):
    con = open_db(resolve_db(req))
    try:
        config = req.get("config") or {}
        pending = queue_missing(con, config)
        result = drain(con, config, int(req.get("limit") or 500))
        result["pending_after_queue"] = pending
        result["stats"] = db_stats(con, config)
        return result
    finally:
        con.close()


# ------------------------------------------------------------- 模型体检 --- #

PROBE_PARAPHRASE = [
    ("用户喜欢喝什么", "用户爱喝什么饮料"),
    ("今天股市怎么样", "A 股行情如何"),
    ("苹果手机电池续航", "iPhone 电量能用多久"),
]
PROBE_UNRELATED = [
    ("用户喜欢喝什么", "苹果手机电池续航"),
    ("用户喜欢喝什么", "今天股市怎么样"),
    ("苹果手机电池续航", "今天股市怎么样"),
]


def cmd_probe(req):
    """量一下当前 embedding 模型对中文到底有没有区分度。

    取几组「改写句对」和「无关句对」，看改写相似度是否明显高于无关相似度。
    只支持英文的模型（比如 nomic-embed-text-v1.5）会把不同中文句子压成近乎同一个
    向量，这时候语义通道不只是弱，还会主动误导排序。
    """
    config = req.get("config") or {}
    texts = sorted({t for pair in PROBE_PARAPHRASE + PROBE_UNRELATED for t in pair})
    vectors = embed_texts(config, texts)
    index = {text: vector for text, vector in zip(texts, vectors)}

    def sim(a, b):
        va, vb = index[a], index[b]
        return sum(x * y for x, y in zip(va, vb))

    para = [sim(a, b) for a, b in PROBE_PARAPHRASE]
    unrel = [sim(a, b) for a, b in PROBE_UNRELATED]
    all_pairs = [sim(a, b) for i, a in enumerate(texts) for b in texts[i + 1:]]
    identical = sum(1 for value in all_pairs if value >= 0.9999)
    avg_para = sum(para) / len(para)
    avg_unrel = sum(unrel) / len(unrel)
    gap = avg_para - avg_unrel

    if identical:
        verdict = "bad"
        advice = "有 %d 对不同句子拿到几乎相同的向量：这个模型基本无法区分中文，建议换成 bge-m3 或 Qwen3-Embedding。" % identical
    elif gap < 0.10:
        verdict = "weak"
        advice = "改写句与无关句的相似度几乎没拉开（差 %.3f）：中文区分度偏弱，建议换多语言嵌入模型。" % gap
    else:
        verdict = "ok"
        advice = "中文区分度正常。"

    return {
        "provider": config.get("base_url"),
        "model": config.get("model"),
        "dims": config.get("dims"),
        "paraphrase_sims": [round(v, 4) for v in para],
        "unrelated_sims": [round(v, 4) for v in unrel],
        "avg_paraphrase": round(avg_para, 4),
        "avg_unrelated": round(avg_unrel, 4),
        "gap": round(gap, 4),
        "identical_pairs": identical,
        "verdict": verdict,
        "advice": advice,
    }


def cmd_docs(req):
    """手动同步分层记忆索引（summary / longterm / week / daily）。"""
    home = req.get("home")
    config = req.get("config") or {}
    limit = int(req.get("limit") or 500)
    idx = open_index_db(req, home)
    try:
        agent = req.get("agent")
        if agent:
            return refresh_doc_index(idx, config, home, agent, limit)
        out = []
        for name, _db in list_agents(home):
            try:
                out.append({"agent": name, **refresh_doc_index(idx, config, home, name, limit)})
            except Exception as err:
                out.append({"agent": name, "error": str(err)})
        return {"agents": out, "ts": _utc_now()}
    finally:
        idx.close()


def cmd_maintain(req):
    """扫描所有 agent 库，缺什么补什么。这是后台定时器真正调用的入口。"""
    home = req.get("home")
    config = req.get("config") or {}
    limit = int(req.get("limit") or 200)
    report = []
    for agent, db in list_agents(home):
        entry = {"agent": agent}
        try:
            con = open_db(db)
            try:
                pending = queue_missing(con, config)
                if pending:
                    entry.update(drain(con, config, limit))
                entry["pending"] = pending
                entry["stats"] = db_stats(con, config)
            finally:
                con.close()
        except Exception as err:
            entry["error"] = str(err)
        # 分层记忆（summary / longterm / week / daily）单独一座索引，
        # 失败不影响 facts 那一支，所以放在同一个 try 之外。
        if str(config.get("doc_sources") or "").strip().lower() not in ("", "off", "none", "0"):
            try:
                idx = open_index_db(req, home)
                try:
                    entry["docs"] = refresh_doc_index(idx, config, home, agent, limit * 2)
                finally:
                    idx.close()
            except Exception as err:
                entry["docsError"] = str(err)
        report.append(entry)
    return {"agents": report, "ts": _utc_now()}


COMMANDS = {
    "agents": cmd_agents,
    "status": cmd_status,
    "search": cmd_search,
    "backfill": cmd_backfill,
    "maintain": cmd_maintain,
    "docs": cmd_docs,
    "probe": cmd_probe,
    "ping": lambda req: {"pong": True, "python": sys.version.split()[0]},
}


def main():
    raw = sys.stdin.read()
    try:
        req = json.loads(raw or "{}")
    except Exception as err:
        print(json.dumps({"ok": False, "error": "请求不是合法 JSON：%s" % err}, ensure_ascii=False))
        return
    cmd = req.get("cmd")
    handler = COMMANDS.get(cmd)
    if handler is None:
        print(json.dumps({"ok": False, "error": "未知命令：%s" % cmd}, ensure_ascii=False))
        return
    try:
        result = handler(req)
        payload = {"ok": True}
        payload.update(result if isinstance(result, dict) else {"result": result})
        print(json.dumps(payload, ensure_ascii=False))
    except Exception as err:
        log("命令 %s 失败：%s" % (cmd, err))
        print(json.dumps({"ok": False, "error": str(err), "cmd": cmd}, ensure_ascii=False))


if __name__ == "__main__":
    main()
