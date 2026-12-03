#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TTS 评测平台后端：FastAPI + SQLite。

启动：FlowTTS/.venv/bin/python eval_platform/server.py  → http://localhost:8790
数据：FlowTTS/output/eval_platform.db、output/voicecheck/*.wav（均被 gitignore）
首次启动自动从 output/batch_voicecheck.py 导入量表与音色，并扫描已有 wav。
默认管理员：admin / admin123（可用环境变量 EVAL_ADMIN_PASSWORD 覆盖）。
"""
import ast
import base64
import csv
import hashlib
import io
import json
import os
import secrets
import sqlite3
import sys
import wave
import zipfile
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
AUDIO_DIR = ROOT / "output" / "voicecheck"
DB_PATH = ROOT / "output" / "eval_platform.db"
DATA_SRC = ROOT / "output" / "batch_voicecheck.py"
INDEX = HERE / "index.html"

SCORES = [
    {"key": "a_better", "label": "A 更好"},
    {"key": "b_better", "label": "B 更好"},
    {"key": "same", "label": "一样"},
    {"key": "both_bad", "label": "都不好"},
]
SCORE_KEYS = {s["key"] for s in SCORES}
SCORE_LABEL = {s["key"]: s["label"] for s in SCORES}
ISSUES = ["音质问题", "发音错误", "停顿奇怪", "情绪不符", "韵律不好", "机械感"]


def load_env():
    p = ROOT / ".env"
    if p.is_file():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip("\"'"))


load_env()

app = FastAPI(title="TTS 评测平台")

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY, username TEXT UNIQUE NOT NULL, display_name TEXT NOT NULL,
  pwd_hash TEXT NOT NULL, salt TEXT NOT NULL, role TEXT NOT NULL DEFAULT 'annotator',
  created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(
  token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS texts(
  id INTEGER PRIMARY KEY, seq INTEGER UNIQUE NOT NULL, body TEXT NOT NULL,
  focus TEXT DEFAULT '', active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS voices(
  id INTEGER PRIMARY KEY, slug TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
  vendor TEXT DEFAULT '', provider TEXT NOT NULL, voice_id TEXT NOT NULL,
  model TEXT DEFAULT '', active INTEGER NOT NULL DEFAULT 1);
CREATE TABLE IF NOT EXISTS audio(
  id INTEGER PRIMARY KEY, text_id INTEGER NOT NULL, voice_id INTEGER NOT NULL,
  path TEXT NOT NULL, duration REAL DEFAULT 0, status TEXT DEFAULT 'ready',
  UNIQUE(text_id, voice_id));
CREATE TABLE IF NOT EXISTS pairs(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, voice_a INTEGER NOT NULL,
  voice_b INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tasks(
  id INTEGER PRIMARY KEY, pair_id INTEGER NOT NULL, text_id INTEGER NOT NULL,
  seq INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1,
  UNIQUE(pair_id, text_id));
CREATE TABLE IF NOT EXISTS ratings(
  id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
  score TEXT NOT NULL, comment_a TEXT DEFAULT '', comment_b TEXT DEFAULT '',
  issues_a TEXT DEFAULT '[]', issues_b TEXT DEFAULT '[]',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE(task_id, user_id));
CREATE TABLE IF NOT EXISTS best_picks(
  id INTEGER PRIMARY KEY, text_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
  voice_id INTEGER NOT NULL, comment TEXT DEFAULT '',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE(text_id, user_id));
CREATE TABLE IF NOT EXISTS scales(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, kind TEXT NOT NULL DEFAULT 'mos',
  dims TEXT NOT NULL, min_score INTEGER NOT NULL DEFAULT 1, max_score INTEGER NOT NULL DEFAULT 5,
  active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS mos_tasks(
  id INTEGER PRIMARY KEY, text_id INTEGER NOT NULL, voice_id INTEGER NOT NULL,
  scale_id INTEGER NOT NULL, seq INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1,
  UNIQUE(text_id, voice_id, scale_id));
CREATE TABLE IF NOT EXISTS mos_ratings(
  id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
  scores TEXT NOT NULL, mean_score REAL NOT NULL DEFAULT 0, comment TEXT DEFAULT '',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE(task_id, user_id));
CREATE TABLE IF NOT EXISTS cmos_tasks(
  id INTEGER PRIMARY KEY, text_id INTEGER NOT NULL, voice_a INTEGER NOT NULL,
  voice_b INTEGER NOT NULL, seq INTEGER NOT NULL, active INTEGER NOT NULL DEFAULT 1,
  UNIQUE(text_id, voice_a, voice_b));
CREATE TABLE IF NOT EXISTS cmos_ratings(
  id INTEGER PRIMARY KEY, task_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
  choice TEXT NOT NULL, comment TEXT DEFAULT '',
  created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  UNIQUE(task_id, user_id));
"""

DEFAULT_MOS_DIMS = [
    {"key": "naturalness", "name": "拟人度", "desc": "听起来是否像真人自然说话"},
    {"key": "prosody", "name": "韵律停顿", "desc": "节奏、停顿、重音是否合理"},
    {"key": "tone", "name": "语气语调", "desc": "情感、语调是否贴合文本内容"},
    {"key": "quality", "name": "合成质量", "desc": "音频是否清晰、发音是否正确、符合朗读习惯"},
]
CMOS_CHOICES = [("a", "A 更好"), ("tie", "一样"), ("b", "B 更好")]


@contextmanager
def db():
    conn = sqlite3.connect(str(DB_PATH), timeout=20)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def now():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def hash_pwd(pwd, salt):
    return hashlib.pbkdf2_hmac("sha256", pwd.encode(), bytes.fromhex(salt), 120000).hex()


def load_source():
    tree = ast.parse(DATA_SRC.read_text(encoding="utf-8"))
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name):
            key = node.targets[0].id
            if key in ("RAW_TEXTS", "VOICES", "ISSUE_FOCUS"):
                out[key] = ast.literal_eval(node.value)
    return out


def scan_audio(c):
    vmap = {r["slug"]: r["id"] for r in c.execute("SELECT id, slug FROM voices")}
    tmap = {r["seq"]: r["id"] for r in c.execute("SELECT id, seq FROM texts")}
    for f in sorted(AUDIO_DIR.glob("*.wav")):
        slug, _, seq = f.stem.rpartition("_")
        if slug not in vmap or not seq.isdigit() or int(seq) not in tmap:
            continue
        try:
            with wave.open(str(f)) as w:
                dur = w.getnframes() / w.getframerate()
        except Exception:
            dur = 0
        c.execute("""INSERT INTO audio(text_id,voice_id,path,duration,status) VALUES(?,?,?,?,?)
                     ON CONFLICT(text_id,voice_id) DO UPDATE SET path=excluded.path,
                     duration=excluded.duration, status='ready'""",
                  (tmap[int(seq)], vmap[slug], f.name, dur, "ready"))


def rebuild_tasks(c):
    pairs = c.execute("SELECT id FROM pairs WHERE active=1").fetchall()
    texts = c.execute("SELECT id, seq FROM texts WHERE active=1 ORDER BY seq").fetchall()
    for p in pairs:
        for t in texts:
            c.execute("INSERT OR IGNORE INTO tasks(pair_id,text_id,seq) VALUES(?,?,?)",
                      (p["id"], t["id"], t["seq"]))


def rebuild_mos_cmos_tasks(c, text_ids=None, voice_ids=None, scale_ids=None,
                           want_mos=True, want_cmos=True):
    """为指定文本/音色/量表生成 MOS 与 CMOS 任务。
    text_ids/voice_ids/scale_ids 为 None 时取全部 active。仅对有音频的组合建任务。
    """
    texts = c.execute("SELECT id, seq FROM texts WHERE active=1 ORDER BY seq").fetchall()
    voices = c.execute("SELECT id, slug FROM voices WHERE active=1 ORDER BY id").fetchall()
    scales = c.execute("SELECT id FROM scales WHERE active=1 AND kind='mos'").fetchall()
    if text_ids is not None: texts = [t for t in texts if t["id"] in text_ids]
    if voice_ids is not None: voices = [v for v in voices if v["id"] in voice_ids]
    if scale_ids is not None: scales = [s for s in scales if s["id"] in scale_ids]
    ready = {(r["text_id"], r["voice_id"]) for r in c.execute(
        "SELECT text_id,voice_id FROM audio WHERE status='ready'")}
    # MOS：每条有效音频 × 每个启用的量表
    if want_mos:
        for t in texts:
            for v in voices:
                if (t["id"], v["id"]) not in ready:
                    continue
                for s in scales:
                    c.execute("INSERT OR IGNORE INTO mos_tasks(text_id,voice_id,scale_id,seq) "
                              "VALUES(?,?,?,?)", (t["id"], v["id"], s["id"], t["seq"]))
    # CMOS：同一文本下每两条有效音频（音色对）
    if want_cmos:
        for t in texts:
            avail = [v["id"] for v in voices if (t["id"], v["id"]) in ready]
            for i in range(len(avail)):
                for j in range(i + 1, len(avail)):
                    c.execute("INSERT OR IGNORE INTO cmos_tasks(text_id,voice_a,voice_b,seq) "
                              "VALUES(?,?,?,?)", (t["id"], avail[i], avail[j], t["seq"]))


def seed():
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    with db() as c:
        c.executescript(SCHEMA)
        if c.execute("SELECT COUNT(*) FROM scales").fetchone()[0] == 0:
            c.execute("INSERT INTO scales(name,kind,dims,min_score,max_score,created_at) "
                      "VALUES(?,?,?,?,?,?)",
                      ("默认 MOS 量表（1-5 分）", "mos",
                       json.dumps(DEFAULT_MOS_DIMS, ensure_ascii=False), 1, 5, now()))
        if c.execute("SELECT COUNT(*) FROM users WHERE role='admin'").fetchone()[0] == 0:
            pwd = os.environ.get("EVAL_ADMIN_PASSWORD", "admin123")
            salt = secrets.token_hex(16)
            c.execute("INSERT INTO users(username,display_name,pwd_hash,salt,role,created_at) "
                      "VALUES(?,?,?,?,?,?)",
                      ("admin", "管理员", hash_pwd(pwd, salt), salt, "admin", now()))
        src = load_source()
        if c.execute("SELECT COUNT(*) FROM texts").fetchone()[0] == 0:
            focus = src.get("ISSUE_FOCUS") or {}
            for i, body in enumerate(src.get("RAW_TEXTS") or [], 1):
                c.execute("INSERT INTO texts(seq,body,focus) VALUES(?,?,?)",
                          (i, body.strip(), focus.get(i, "")))
        if c.execute("SELECT COUNT(*) FROM voices").fetchone()[0] == 0:
            for v in src.get("VOICES") or []:
                c.execute("INSERT INTO voices(slug,name,vendor,provider,voice_id,model) "
                          "VALUES(?,?,?,?,?,?)",
                          (v["slug"], v["name"], v.get("vendor", ""), v["provider"],
                           v["voice"], v.get("model", "")))
        scan_audio(c)
        if c.execute("SELECT COUNT(*) FROM pairs").fetchone()[0] == 0:
            vmap = {r["slug"]: r["id"] for r in c.execute("SELECT id, slug FROM voices")}
            # 默认对所有可用音色两两建对比组（按 slug 排序，保证稳定），避免硬编码音色名
            slugs = sorted(vmap)
            presets = [("%s vs %s" % (slugs[i], slugs[j]), slugs[i], slugs[j])
                       for i in range(len(slugs)) for j in range(i + 1, len(slugs))]
            for name, a, b in presets:
                if a in vmap and b in vmap:
                    c.execute("INSERT INTO pairs(name,voice_a,voice_b,created_at) VALUES(?,?,?,?)",
                              (name, vmap[a], vmap[b], now()))
        rebuild_tasks(c)
        rebuild_mos_cmos_tasks(c)


seed()

app.mount("/audio", StaticFiles(directory=str(AUDIO_DIR)), name="audio")


@app.api_route("/", methods=["GET", "HEAD"])
def index():
    return FileResponse(str(INDEX))


@app.get("/favicon.ico")
def favicon():
    return Response(status_code=204)


def user_of(req, c):
    token = req.headers.get("Authorization", "").replace("Bearer", "").strip()
    if not token:
        raise HTTPException(401, "未登录")
    u = c.execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=?",
                  (token,)).fetchone()
    if not u:
        raise HTTPException(401, "登录已失效，请重新登录")
    return u


def admin_of(req, c):
    u = user_of(req, c)
    if u["role"] != "admin":
        raise HTTPException(403, "需要管理员权限")
    return u


def public_user(u):
    return {"id": u["id"], "username": u["username"],
            "display_name": u["display_name"], "role": u["role"]}


@app.get("/api/config")
def config():
    with db() as c:
        texts = [dict(r) for r in c.execute(
            "SELECT id,seq,body,focus FROM texts WHERE active=1 ORDER BY seq")]
        voices = [dict(r) for r in c.execute(
            "SELECT id,slug,name,vendor,provider FROM voices WHERE active=1 ORDER BY id")]
        pairs = [dict(r) for r in c.execute(
            "SELECT id,name,voice_a,voice_b,active FROM pairs ORDER BY id")]
    return {"scores": SCORES, "issues": ISSUES, "texts": texts,
            "voices": voices, "pairs": pairs}


@app.post("/api/register")
async def register(req: Request):
    b = await req.json()
    username = str(b.get("username", "")).strip()
    pwd = str(b.get("password", ""))
    display = str(b.get("display_name", "")).strip() or username
    if len(username) < 2 or len(pwd) < 4:
        raise HTTPException(400, "用户名至少 2 字、密码至少 4 位")
    salt = secrets.token_hex(16)
    token = secrets.token_urlsafe(32)
    with db() as c:
        try:
            cur = c.execute("INSERT INTO users(username,display_name,pwd_hash,salt,role,created_at) "
                            "VALUES(?,?,?,?,?,?)",
                            (username, display, hash_pwd(pwd, salt), salt, "annotator", now()))
        except sqlite3.IntegrityError:
            raise HTTPException(400, "用户名已存在")
        c.execute("INSERT INTO sessions(token,user_id,created_at) VALUES(?,?,?)",
                  (token, cur.lastrowid, now()))
        u = c.execute("SELECT * FROM users WHERE id=?", (cur.lastrowid,)).fetchone()
    return {"token": token, "user": public_user(u)}


@app.post("/api/login")
async def login(req: Request):
    b = await req.json()
    username = str(b.get("username", "")).strip()
    pwd = str(b.get("password", ""))
    with db() as c:
        u = c.execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
        if not u or hash_pwd(pwd, u["salt"]) != u["pwd_hash"]:
            raise HTTPException(401, "用户名或密码错误")
        token = secrets.token_urlsafe(32)
        c.execute("INSERT INTO sessions(token,user_id,created_at) VALUES(?,?,?)",
                  (token, u["id"], now()))
    return {"token": token, "user": public_user(u)}


@app.post("/api/logout")
async def logout(req: Request):
    token = req.headers.get("Authorization", "").replace("Bearer", "").strip()
    with db() as c:
        c.execute("DELETE FROM sessions WHERE token=?", (token,))
    return {"ok": True}


@app.get("/api/me")
def me(req: Request):
    with db() as c:
        return public_user(user_of(req, c))


def audio_url(c, text_seq, voice_id):
    v = c.execute("SELECT slug FROM voices WHERE id=?", (voice_id,)).fetchone()
    if not v:
        return None
    name = "%s_%s.wav" % (v["slug"], text_seq)
    return "/audio/" + name if (AUDIO_DIR / name).is_file() else None


@app.get("/api/tasks")
def tasks(req: Request):
    with db() as c:
        u = user_of(req, c)
        pair_id = req.query_params.get("pair_id")
        if pair_id:
            p = c.execute("SELECT * FROM pairs WHERE id=? AND active=1", (int(pair_id),)).fetchone()
        else:
            p = c.execute("SELECT * FROM pairs WHERE active=1 ORDER BY id LIMIT 1").fetchone()
        if not p:
            return {"pair": None, "tasks": []}
        rows = c.execute("""SELECT k.id task_id, t.seq, t.body, t.focus,
                                   va.name va_name, va.id va_id, vb.name vb_name, vb.id vb_id,
                                   r.score, r.comment_a, r.comment_b, r.issues_a, r.issues_b
                            FROM tasks k
                            JOIN texts t ON t.id=k.text_id
                            JOIN pairs p ON p.id=k.pair_id
                            JOIN voices va ON va.id=p.voice_a
                            JOIN voices vb ON vb.id=p.voice_b
                            LEFT JOIN ratings r ON r.task_id=k.id AND r.user_id=?
                            WHERE k.active=1 AND k.pair_id=? ORDER BY k.seq""",
                         (u["id"], p["id"])).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["audio_a"] = audio_url(c, r["seq"], r["va_id"])
            d["audio_b"] = audio_url(c, r["seq"], r["vb_id"])
            d["issues_a"] = json.loads(d["issues_a"] or "[]")
            d["issues_b"] = json.loads(d["issues_b"] or "[]")
            out.append(d)
        return {"pair": dict(p), "tasks": out}


@app.post("/api/rating")
async def save_rating(req: Request):
    b = await req.json()
    score = str(b.get("score", ""))
    if score not in SCORE_KEYS:
        raise HTTPException(400, "评分必须是 A 更好 / B 更好 / 一样 / 都不好 之一")
    task_id = int(b.get("task_id", 0))
    issues_a = [x for x in (b.get("issues_a") or []) if x in ISSUES]
    issues_b = [x for x in (b.get("issues_b") or []) if x in ISSUES]
    with db() as c:
        u = user_of(req, c)
        if not c.execute("SELECT 1 FROM tasks WHERE id=? AND active=1", (task_id,)).fetchone():
            raise HTTPException(404, "任务不存在或已停用")
        ts = now()
        c.execute("""INSERT INTO ratings(task_id,user_id,score,comment_a,comment_b,
                        issues_a,issues_b,created_at,updated_at)
                     VALUES(?,?,?,?,?,?,?,?,?)
                     ON CONFLICT(task_id,user_id) DO UPDATE SET
                       score=excluded.score, comment_a=excluded.comment_a,
                       comment_b=excluded.comment_b, issues_a=excluded.issues_a,
                       issues_b=excluded.issues_b, updated_at=excluded.updated_at""",
                  (task_id, u["id"], score, str(b.get("comment_a", "")),
                   str(b.get("comment_b", "")), json.dumps(issues_a, ensure_ascii=False),
                   json.dumps(issues_b, ensure_ascii=False), ts, ts))
    return {"ok": True, "updated_at": ts}


# ---------- 选最优任务：每个文本从全部音色中选出表现最好的一条 ----------
BEST_LABELS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def best_tasks_data(c, user_id):
    texts = c.execute("SELECT id, seq, body, focus FROM texts WHERE active=1 ORDER BY seq").fetchall()
    voices = c.execute("SELECT id, slug, name, vendor FROM voices WHERE active=1 ORDER BY id").fetchall()
    picks = {r["text_id"]: dict(r) for r in c.execute(
        "SELECT text_id, voice_id, comment, updated_at FROM best_picks WHERE user_id=?", (user_id,))}
    out = []
    for t in texts:
        cands = []
        for i, v in enumerate(voices):
            url = audio_url(c, t["seq"], v["id"])
            if not url:
                continue
            cands.append({"voice_id": v["id"], "label": BEST_LABELS[i] if i < len(BEST_LABELS) else str(i + 1),
                          "name": v["name"], "vendor": v["vendor"], "audio": url})
        pick = picks.get(t["id"])
        out.append({"text_id": t["id"], "seq": t["seq"], "body": t["body"], "focus": t["focus"],
                    "candidates": cands, "picked_voice_id": pick["voice_id"] if pick else None,
                    "comment": pick["comment"] if pick else "",
                    "updated_at": pick["updated_at"] if pick else None})
    return out


@app.get("/api/best/tasks")
def best_tasks(req: Request):
    with db() as c:
        u = user_of(req, c)
        return {"tasks": best_tasks_data(c, u["id"])}


@app.post("/api/best/pick")
async def save_best_pick(req: Request):
    b = await req.json()
    text_id = int(b.get("text_id", 0))
    voice_id = int(b.get("voice_id", 0))
    with db() as c:
        u = user_of(req, c)
        if not c.execute("SELECT 1 FROM texts WHERE id=? AND active=1", (text_id,)).fetchone():
            raise HTTPException(404, "文本不存在或已停用")
        if not c.execute("SELECT 1 FROM voices WHERE id=? AND active=1", (voice_id,)).fetchone():
            raise HTTPException(404, "音色不存在或已停用")
        ts = now()
        c.execute("""INSERT INTO best_picks(text_id,user_id,voice_id,comment,created_at,updated_at)
                     VALUES(?,?,?,?,?,?)
                     ON CONFLICT(text_id,user_id) DO UPDATE SET
                       voice_id=excluded.voice_id, comment=excluded.comment,
                       updated_at=excluded.updated_at""",
                  (text_id, u["id"], voice_id, str(b.get("comment", "")), ts, ts))
    return {"ok": True, "updated_at": ts}


BEST_DETAIL_SQL = """SELECT bp.id, bp.created_at, bp.updated_at, bp.comment,
                            u.display_name evaluator, u.username,
                            t.seq text_seq, t.body text_body, t.focus,
                            v.name voice_name, v.vendor voice_vendor
                     FROM best_picks bp
                     JOIN users u ON u.id=bp.user_id
                     JOIN texts t ON t.id=bp.text_id
                     JOIN voices v ON v.id=bp.voice_id
                     ORDER BY bp.id DESC"""


def best_detail_rows(c):
    return [dict(r) for r in c.execute(BEST_DETAIL_SQL)]


def best_overview(c):
    rows = best_detail_rows(c)
    annotators = c.execute("SELECT COUNT(*) FROM users WHERE role='annotator'").fetchone()[0]
    task_total = c.execute("SELECT COUNT(*) FROM texts WHERE active=1").fetchone()[0]
    picks = len(rows)
    per_voice = {}
    per_user = {r["display_name"]: 0 for r in c.execute(
        "SELECT display_name FROM users WHERE role='annotator'")}
    per_text = {}
    for r in rows:
        per_voice[r["voice_name"]] = per_voice.get(r["voice_name"], 0) + 1
        per_user[r["evaluator"]] = per_user.get(r["evaluator"], 0) + 1
        key = "文本 %s" % r["text_seq"]
        per_text[key] = per_text.get(key, 0) + 1
    ranked = sorted(per_voice.items(), key=lambda x: -x[1])
    top_voice = ranked[0] if ranked else None
    return {
        "task_total": task_total, "annotators": annotators, "picks": picks,
        "expected": task_total * annotators,
        "completion": round(picks / (task_total * annotators) * 100, 1)
        if task_total and annotators else 0.0,
        "per_voice": [{"name": k, "count": v} for k, v in ranked],
        "per_user": [{"name": k, "count": v} for k, v in sorted(per_user.items(), key=lambda x: -x[1])],
        "per_text": [{"name": k, "count": v} for k, v in sorted(per_text.items())],
        "top_voice": {"name": top_voice[0], "count": top_voice[1]} if top_voice else None,
        "updated_at": now(),
    }


@app.get("/api/admin/best/overview")
def admin_best_overview(req: Request):
    with db() as c:
        admin_of(req, c)
        return best_overview(c)


@app.get("/api/admin/best/detail")
def admin_best_detail(req: Request):
    with db() as c:
        admin_of(req, c)
        return {"rows": best_detail_rows(c)}


# ---------- 评分量表管理 ----------
def normalize_dims(dims):
    out = []
    if not isinstance(dims, list):
        raise HTTPException(400, "维度须为数组")
    for i, d in enumerate(dims):
        if isinstance(d, str):
            name, key, desc = d.strip(), "d%d" % (i + 1), ""
        elif isinstance(d, dict):
            name = str(d.get("name", "")).strip()
            key = str(d.get("key", "")).strip() or ("d%d" % (i + 1))
            desc = str(d.get("desc", ""))
        else:
            continue
        if not name:
            continue
        out.append({"key": key, "name": name, "desc": desc})
    if not out:
        raise HTTPException(400, "量表至少需要一个维度")
    seen = set()
    for d in out:
        if d["key"] in seen:
            d["key"] = d["key"] + "_" + str(out.index(d))
        seen.add(d["key"])
    return out


@app.get("/api/admin/scales")
def admin_scales(req: Request):
    with db() as c:
        admin_of(req, c)
        rows = [dict(r) for r in c.execute(
            "SELECT * FROM scales ORDER BY kind, id")]
        for r in rows:
            r["dims"] = json.loads(r["dims"])
        return {"scales": rows}


@app.post("/api/admin/scales")
async def admin_scale_save(req: Request):
    b = await req.json()
    name = str(b.get("name", "")).strip() or "自定义量表"
    kind = str(b.get("kind", "mos"))
    if kind != "mos":
        raise HTTPException(400, "目前仅支持 MOS 类型量表")
    dims = normalize_dims(b.get("dims"))
    mn, mx = int(b.get("min_score", 1)), int(b.get("max_score", 5))
    if mn < 0 or mx <= mn or mx - mn > 9:
        raise HTTPException(400, "分值范围须合法（如 1-5）")
    with db() as c:
        admin_of(req, c)
        sid = b.get("id")
        if sid:
            c.execute("UPDATE scales SET name=?,dims=?,min_score=?,max_score=? WHERE id=?",
                      (name, json.dumps(dims, ensure_ascii=False), mn, mx, int(sid)))
            sid = int(sid)
        else:
            cur = c.execute("INSERT INTO scales(name,kind,dims,min_score,max_score,created_at) "
                            "VALUES(?,?,?,?,?,?)",
                            (name, kind, json.dumps(dims, ensure_ascii=False), mn, mx, now()))
            sid = cur.lastrowid
    return {"ok": True, "id": sid}


@app.post("/api/admin/scales/toggle")
async def admin_scale_toggle(req: Request):
    b = await req.json()
    with db() as c:
        admin_of(req, c)
        row = c.execute("SELECT active FROM scales WHERE id=?", (int(b.get("id")),)).fetchone()
        if not row:
            raise HTTPException(404, "量表不存在")
        new = 0 if row["active"] else 1
        c.execute("UPDATE scales SET active=? WHERE id=?", (new, int(b.get("id"))))
    return {"ok": True, "active": new}


@app.get("/api/scales")
def public_scales(req: Request):
    with db() as c:
        user_of(req, c)
        rows = [dict(r) for r in c.execute(
            "SELECT id,name,dims,min_score,max_score FROM scales WHERE active=1 AND kind='mos' ORDER BY id")]
        for r in rows:
            r["dims"] = json.loads(r["dims"])
        return {"scales": rows}


# ---------- MOS 打分任务 ----------
def mos_tasks_data(c, user_id):
    tasks = c.execute("""SELECT k.id, k.seq, k.scale_id, t.body, t.focus,
                                v.name voice_name, s.name scale_name, s.dims, s.min_score, s.max_score
                         FROM mos_tasks k JOIN texts t ON t.id=k.text_id
                         JOIN voices v ON v.id=k.voice_id JOIN scales s ON s.id=k.scale_id
                         WHERE k.active=1 ORDER BY k.seq, k.id""").fetchall()
    rated = {r["task_id"]: dict(r) for r in c.execute(
        "SELECT task_id,scores,mean_score,comment,updated_at FROM mos_ratings WHERE user_id=?",
        (user_id,))}
    out = []
    for t in tasks:
        r = rated.get(t["id"])
        out.append({
            "id": t["id"], "seq": t["seq"], "scale_id": t["scale_id"],
            "body": t["body"], "focus": t["focus"], "voice_name": t["voice_name"],
            "scale_name": t["scale_name"], "dims": json.loads(t["dims"]),
            "min_score": t["min_score"], "max_score": t["max_score"],
            "audio": None,
            "scores": json.loads(r["scores"]) if r else {},
            "mean_score": r["mean_score"] if r else None,
            "comment": r["comment"] if r else "",
            "updated_at": r["updated_at"] if r else None,
        })
    # 批量补音频 URL（避免上面对每行的低效查询）
    if out:
        ids = [t["id"] for t in out]
        ph = ",".join("?" * len(ids))
        urls = {r["id"]: "/audio/%s_%d.wav" % (r["slug"], r["seq"]) for r in c.execute(
            "SELECT k.id, v.slug, k.seq FROM mos_tasks k JOIN voices v ON v.id=k.voice_id "
            "WHERE k.id IN (%s)" % ph, ids)}
        for t in out:
            t["audio"] = urls.get(t["id"])
    return out


@app.get("/api/mos/tasks")
def mos_tasks(req: Request):
    with db() as c:
        u = user_of(req, c)
        return {"tasks": mos_tasks_data(c, u["id"])}


@app.post("/api/mos/rating")
async def save_mos_rating(req: Request):
    b = await req.json()
    task_id = int(b.get("task_id", 0))
    with db() as c:
        u = user_of(req, c)
        t = c.execute("SELECT k.id,s.dims,s.min_score,s.max_score FROM mos_tasks k "
                      "JOIN scales s ON s.id=k.scale_id WHERE k.id=? AND k.active=1",
                      (task_id,)).fetchone()
        if not t:
            raise HTTPException(404, "MOS 任务不存在或已停用")
        dims = json.loads(t["dims"])
        raw = b.get("scores") or {}
        if not isinstance(raw, dict):
            raise HTTPException(400, "scores 格式错误")
        scores = {}
        for d in dims:
            v = raw.get(d["key"])
            if v is None or v == "":
                raise HTTPException(400, "请为「%s」打分" % d["name"])
            try:
                v = float(v)
            except (TypeError, ValueError):
                raise HTTPException(400, "「%s」的分数无效" % d["name"])
            if v < t["min_score"] or v > t["max_score"]:
                raise HTTPException(400, "「%s」的分数超出 %s~%s" % (
                    d["name"], t["min_score"], t["max_score"]))
            scores[d["key"]] = v
        mean = round(sum(scores.values()) / len(scores), 3)
        ts = now()
        c.execute("""INSERT INTO mos_ratings(task_id,user_id,scores,mean_score,comment,created_at,updated_at)
                     VALUES(?,?,?,?,?,?,?) ON CONFLICT(task_id,user_id) DO UPDATE SET
                       scores=excluded.scores, mean_score=excluded.mean_score,
                       comment=excluded.comment, updated_at=excluded.updated_at""",
                  (task_id, u["id"], json.dumps(scores, ensure_ascii=False), mean,
                   str(b.get("comment", "")), ts, ts))
    return {"ok": True, "mean_score": mean, "updated_at": ts}


# ---------- CMOS 对比任务 ----------
def cmos_tasks_data(c, user_id):
    tasks = c.execute("""SELECT k.id,k.seq,k.voice_a,k.voice_b,t.body,t.focus,
                                va.name va_name,vb.name vb_name,va.slug va_slug,vb.slug vb_slug
                         FROM cmos_tasks k JOIN texts t ON t.id=k.text_id
                         JOIN voices va ON va.id=k.voice_a JOIN voices vb ON vb.id=k.voice_b
                         WHERE k.active=1 ORDER BY k.seq,k.id""").fetchall()
    rated = {r["task_id"]: dict(r) for r in c.execute(
        "SELECT task_id,choice,comment,updated_at FROM cmos_ratings WHERE user_id=?", (user_id,))}
    out = []
    for t in tasks:
        r = rated.get(t["id"])
        out.append({
            "id": t["id"], "seq": t["seq"], "body": t["body"], "focus": t["focus"],
            "voice_a": t["va_name"], "voice_b": t["vb_name"],
            "audio_a": "/audio/%s_%d.wav" % (t["va_slug"], t["seq"]),
            "audio_b": "/audio/%s_%d.wav" % (t["vb_slug"], t["seq"]),
            "choices": [{"key": k, "label": lab} for k, lab in CMOS_CHOICES],
            "choice": r["choice"] if r else None,
            "comment": r["comment"] if r else "",
            "updated_at": r["updated_at"] if r else None,
        })
    return out


@app.get("/api/cmos/tasks")
def cmos_tasks(req: Request):
    with db() as c:
        u = user_of(req, c)
        return {"tasks": cmos_tasks_data(c, u["id"])}


@app.post("/api/cmos/rating")
async def save_cmos_rating(req: Request):
    b = await req.json()
    task_id = int(b.get("task_id", 0))
    choice = str(b.get("choice", ""))
    if choice not in dict(CMOS_CHOICES):
        raise HTTPException(400, "选择须为 a / tie / b 之一")
    with db() as c:
        u = user_of(req, c)
        if not c.execute("SELECT 1 FROM cmos_tasks WHERE id=? AND active=1", (task_id,)).fetchone():
            raise HTTPException(404, "CMOS 任务不存在或已停用")
        ts = now()
        c.execute("""INSERT INTO cmos_ratings(task_id,user_id,choice,comment,created_at,updated_at)
                     VALUES(?,?,?,?,?,?) ON CONFLICT(task_id,user_id) DO UPDATE SET
                       choice=excluded.choice, comment=excluded.comment, updated_at=excluded.updated_at""",
                  (task_id, u["id"], choice, str(b.get("comment", "")), ts, ts))
    return {"ok": True, "updated_at": ts}


DETAIL_SQL = """SELECT r.id, r.created_at, r.updated_at, r.score, r.comment_a, r.comment_b,
                       r.issues_a, r.issues_b, u.display_name evaluator, u.username,
                       t.seq text_seq, t.body text_body, t.focus,
                       p.name pair_name, va.name voice_a, vb.name voice_b
                FROM ratings r
                JOIN users u ON u.id=r.user_id
                JOIN tasks k ON k.id=r.task_id
                JOIN texts t ON t.id=k.text_id
                JOIN pairs p ON p.id=k.pair_id
                JOIN voices va ON va.id=p.voice_a
                JOIN voices vb ON vb.id=p.voice_b
                ORDER BY r.id DESC"""


def detail_rows(c):
    out = []
    for r in c.execute(DETAIL_SQL):
        d = dict(r)
        d["score_label"] = SCORE_LABEL.get(d["score"], d["score"])
        d["issues_a"] = "、".join(json.loads(d["issues_a"] or "[]"))
        d["issues_b"] = "、".join(json.loads(d["issues_b"] or "[]"))
        out.append(d)
    return out


def overview(c):
    task_total = c.execute("SELECT COUNT(*) FROM tasks WHERE active=1").fetchone()[0]
    annotators = c.execute("SELECT COUNT(*) FROM users WHERE role='annotator'").fetchone()[0]
    rows = detail_rows(c)
    dist = {s["key"]: 0 for s in SCORES}
    for r in rows:
        dist[r["score"]] = dist.get(r["score"], 0) + 1
    per_user = {r["display_name"]: 0 for r in c.execute(
        "SELECT display_name FROM users WHERE role='annotator'")}
    per_pair = {}
    per_text = {}
    voice = {}
    issue_freq = {i: 0 for i in ISSUES}
    for r in rows:
        per_user[r["evaluator"]] = per_user.get(r["evaluator"], 0) + 1
        per_pair[r["pair_name"]] = per_pair.get(r["pair_name"], 0) + 1
        per_text["文本 %s" % r["text_seq"]] = per_text.get("文本 %s" % r["text_seq"], 0) + 1
        a, b = r["voice_a"], r["voice_b"]
        voice.setdefault(a, {"win": 0, "lose": 0, "draw": 0})
        voice.setdefault(b, {"win": 0, "lose": 0, "draw": 0})
        if r["score"] == "a_better":
            voice[a]["win"] += 1
            voice[b]["lose"] += 1
        elif r["score"] == "b_better":
            voice[b]["win"] += 1
            voice[a]["lose"] += 1
        elif r["score"] == "same":
            voice[a]["draw"] += 1
            voice[b]["draw"] += 1
        for i in (r["issues_a"] + "、" + r["issues_b"]).split("、"):
            if i in issue_freq:
                issue_freq[i] += 1
    return {
        "task_total": task_total, "annotators": annotators, "ratings": len(rows),
        "expected": task_total * annotators,
        "completion": round(len(rows) / (task_total * annotators) * 100, 1)
        if task_total and annotators else 0.0,
        "score_dist": [{"key": s["key"], "label": s["label"], "count": dist[s["key"]]}
                       for s in SCORES],
        "per_user": [{"name": k, "count": v} for k, v in sorted(per_user.items(), key=lambda x: -x[1])],
        "per_pair": [{"name": k, "count": v} for k, v in sorted(per_pair.items(), key=lambda x: -x[1])],
        "per_text": [{"name": k, "count": v} for k, v in sorted(per_text.items())],
        "voice_stats": [{"name": k, **v} for k, v in voice.items()],
        "issue_freq": [{"name": k, "count": v} for k, v in issue_freq.items()],
        "updated_at": now(),
    }


@app.get("/api/admin/overview")
def admin_overview(req: Request):
    with db() as c:
        admin_of(req, c)
        return overview(c)


@app.get("/api/admin/ratings")
def admin_ratings(req: Request):
    with db() as c:
        admin_of(req, c)
        return {"rows": detail_rows(c)}


@app.get("/api/admin/users")
def admin_users(req: Request):
    with db() as c:
        admin_of(req, c)
        return {"users": [dict(r) for r in c.execute(
            "SELECT id,username,display_name,role,created_at FROM users ORDER BY id")]}


@app.post("/api/admin/users")
async def admin_user_save(req: Request):
    b = await req.json()
    with db() as c:
        admin_of(req, c)
        action = b.get("action")
        if action == "role":
            c.execute("UPDATE users SET role=? WHERE id=?",
                      ("admin" if b.get("role") == "admin" else "annotator", int(b.get("id"))))
        elif action == "reset":
            pwd = str(b.get("password", "123456"))
            salt = secrets.token_hex(16)
            c.execute("UPDATE users SET pwd_hash=?, salt=? WHERE id=?",
                      (hash_pwd(pwd, salt), salt, int(b.get("id"))))
        elif action == "create":
            username = str(b.get("username", "")).strip()
            pwd = str(b.get("password", "123456"))
            if len(username) < 2:
                raise HTTPException(400, "用户名至少 2 字")
            salt = secrets.token_hex(16)
            try:
                c.execute("INSERT INTO users(username,display_name,pwd_hash,salt,role,created_at) "
                          "VALUES(?,?,?,?,?,?)",
                          (username, str(b.get("display_name") or username), hash_pwd(pwd, salt),
                           salt, "annotator", now()))
            except sqlite3.IntegrityError:
                raise HTTPException(400, "用户名已存在")
        else:
            raise HTTPException(400, "未知操作")
    return {"ok": True}


@app.post("/api/admin/texts/import")
async def import_texts(req: Request):
    b = await req.json()
    raw = b.get("items")
    if raw is None:
        text = str(b.get("tsv", ""))
        parts = [p.strip() for p in text.split("\n\n") if p.strip()]
        raw = [{"body": p, "focus": ""} for p in parts]
    if not isinstance(raw, list) or not raw:
        raise HTTPException(400, "量表内容为空")
    mode = b.get("mode", "replace")
    with db() as c:
        admin_of(req, c)
        if mode == "replace":
            c.execute("UPDATE texts SET active=0")
            c.execute("UPDATE tasks SET active=0")
        max_seq = c.execute("SELECT COALESCE(MAX(seq),0) FROM texts").fetchone()[0]
        focus_map = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            body = str(item.get("body", "")).strip()
            if not body:
                continue
            max_seq += 1
            focus_map[max_seq] = str(item.get("focus", ""))
            c.execute("INSERT INTO texts(seq,body,focus) VALUES(?,?,?)",
                      (max_seq, body, focus_map[max_seq]))
        rebuild_tasks(c)
        c.execute("UPDATE tasks SET active=1 WHERE pair_id IN (SELECT id FROM pairs WHERE active=1) "
                  "AND text_id IN (SELECT id FROM texts WHERE active=1)")
    return {"ok": True, "imported": len(focus_map)}


BUNDLE_MAX_BYTES = 512 * 1024 * 1024  # 512MB


def _bundle_items(zf):
    """从评测包解析文本清单，返回 [{body, focus}]。优先 texts.json，其次 texts.txt。"""
    names = zf.namelist()
    if "texts.json" in names:
        data = json.loads(zf.read("texts.json").decode("utf-8-sig"))
        if not isinstance(data, list):
            raise HTTPException(400, "texts.json 必须是数组")
        items = []
        for it in data:
            if not isinstance(it, dict):
                continue
            body = str(it.get("body", "")).strip()
            if body:
                items.append({"body": body, "focus": str(it.get("focus", ""))})
        return items
    if "texts.txt" in names:
        text = zf.read("texts.txt").decode("utf-8-sig")
        parts = [p.strip() for p in text.split("\n\n") if p.strip()]
        return [{"body": p, "focus": ""} for p in parts]
    raise HTTPException(400, "评测包缺少 texts.json 或 texts.txt")


@app.post("/api/admin/bundle/import")
async def import_bundle(req: Request):
    """上传 zip 评测包（base64）生成新任务。

    zip 结构：texts.json 或 texts.txt（必选）+ 若干 wav。
    wav 命名：{音色slug}_{文本序号}.wav，序号从 1 对应文本清单顺序，
    允许放在任意子目录（如 audio/），只取文件名解析。未知 slug 自动建音色。
    """
    with db() as c:
        admin_of(req, c)
    b = await req.json()
    raw = b.get("zip_b64", "")
    if not raw:
        raise HTTPException(400, "评测包内容为空")
    try:
        data = base64.b64decode(raw)
    except Exception:
        raise HTTPException(400, "评测包 base64 解码失败")
    if len(data) > BUNDLE_MAX_BYTES:
        raise HTTPException(400, "评测包超过 512MB 限制")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except Exception:
        raise HTTPException(400, "评测包不是有效的 zip 文件")
    if zf.testzip() is not None:
        raise HTTPException(400, "评测包存在损坏文件")
    items = _bundle_items(zf)
    if not items:
        raise HTTPException(400, "文本清单为空")
    mode = b.get("mode", "replace")
    kind = str(b.get("kind", "all")).lower()
    if kind not in ("all", "ab", "best", "mos", "cmos"):
        raise HTTPException(400, "kind 须为 all / ab / best / mos / cmos 之一")
    scale_id = b.get("scale_id")
    scale_id = int(scale_id) if scale_id else None
    bundle_name = str(b.get("name", "")).strip() or "上传评测包"

    # 校验并归类 wav：{slug}_{seq}.wav
    files = []
    for n in zf.namelist():
        if n.endswith("/") or not n.lower().endswith(".wav"):
            continue
        stem = Path(n).stem
        slug, _, seq = stem.rpartition("_")
        if not slug or not seq.isdigit():
            raise HTTPException(400, "音频文件名需为 {音色slug}_{序号}.wav，发现：%s" % n)
        seq = int(seq)
        if seq < 1 or seq > len(items):
            raise HTTPException(400, "音频序号 %s 超出文本范围（1~%d）：%s" % (seq, len(items), n))
        files.append((slug, seq, n, stem + ".wav"))
    if not files:
        raise HTTPException(400, "评测包中没有 wav 音频")

    with db() as c:
        admin_of(req, c)
        # 自动建立未知音色（盲测不写厂商）
        vmap = {r["slug"]: r["id"] for r in c.execute("SELECT id, slug FROM voices")}
        created_voices = 0
        for slug in sorted({f[0] for f in files}):
            if slug not in vmap:
                cur = c.execute("INSERT INTO voices(slug,name,vendor,provider,voice_id,model) "
                                "VALUES(?,?,?,?,?,?)",
                                (slug, slug, "", "upload", "upload", ""))
                vmap[slug] = cur.lastrowid
                created_voices += 1

        slugs = sorted({f[0] for f in files})
        if mode == "replace":
            c.execute("UPDATE texts SET active=0")
            c.execute("UPDATE tasks SET active=0")
            c.execute("UPDATE mos_tasks SET active=0")
            c.execute("UPDATE cmos_tasks SET active=0")
            # 仅当本包音色足够组成新对比组时才停用旧对比组，否则保留旧组避免零任务
            if len(slugs) >= 2:
                c.execute("UPDATE pairs SET active=0")

        # 写入新文本，序号接续
        max_seq = c.execute("SELECT COALESCE(MAX(seq),0) FROM texts").fetchone()[0]
        id_map = {}
        for i, item in enumerate(items, 1):
            max_seq += 1
            cur = c.execute("INSERT INTO texts(seq,body,focus) VALUES(?,?,?)",
                            (max_seq, item["body"], item["focus"]))
            id_map[i] = cur.lastrowid

        # 落盘音频 + 注册（新文本 seq 可能与包内序号不同，按实际 seq 重命名）
        new_seq = {i: s for i, s in enumerate(range(max_seq - len(items) + 1, max_seq + 1), 1)}
        written = 0
        for slug, seq, src, _ in files:
            name = "%s_%d.wav" % (slug, new_seq[seq])
            (AUDIO_DIR / name).write_bytes(zf.read(src))
            written += 1
        scan_audio(c)

        # 按本包音色两两组合建立对比组（A/B 与 CMOS 需要）
        created_pairs = 0
        want_ab = kind in ("all", "ab")
        want_cmos = kind in ("all", "cmos")
        want_mos = kind in ("all", "mos")
        if len(slugs) >= 2 and (want_ab or want_cmos):
            for i in range(len(slugs)):
                for j in range(i + 1, len(slugs)):
                    c.execute("INSERT INTO pairs(name,voice_a,voice_b,created_at) VALUES(?,?,?,?)",
                              ("%s vs %s" % (slugs[i], slugs[j]), vmap[slugs[i]], vmap[slugs[j]], now()))
                    created_pairs += 1
        new_ids = list(id_map.values())
        new_voice_ids = [vmap[s] for s in slugs]
        task_count = mos_count = cmos_count = 0
        if new_ids:
            ph = ",".join("?" * len(new_ids))
            # A/B 任务：只激活本包文本对应的
            if want_ab:
                rebuild_tasks(c)
                c.execute("UPDATE tasks SET active=1 WHERE text_id IN (%s)" % ph, new_ids)
                task_count = c.execute(
                    "SELECT COUNT(*) FROM tasks WHERE active=1 AND text_id IN (%s)" % ph, new_ids
                ).fetchone()[0]
            # MOS / CMOS 任务：只针对本包文本与音色；未指定量表时用第一个启用的 MOS 量表
            if not scale_id and want_mos:
                row = c.execute("SELECT id FROM scales WHERE active=1 AND kind='mos' ORDER BY id LIMIT 1").fetchone()
                scale_id = row["id"] if row else None
            rebuild_mos_cmos_tasks(c, text_ids=new_ids, voice_ids=new_voice_ids,
                                   scale_ids=[scale_id] if scale_id else None,
                                   want_mos=want_mos, want_cmos=want_cmos)
            mos_count = c.execute("SELECT COUNT(*) FROM mos_tasks WHERE active=1 AND text_id IN (%s)" % ph, new_ids).fetchone()[0]
            cmos_count = c.execute("SELECT COUNT(*) FROM cmos_tasks WHERE active=1 AND text_id IN (%s)" % ph, new_ids).fetchone()[0]

    kind_name = {"all": "全部任务", "ab": "A/B 评分", "best": "选最优", "mos": "MOS 打分", "cmos": "CMOS 对比"}[kind]
    return {"ok": True, "bundle": bundle_name, "texts": len(items), "audios": written,
            "voices": len(slugs), "created_voices": created_voices, "pairs": created_pairs,
            "tasks": task_count, "mos_tasks": mos_count, "cmos_tasks": cmos_count,
            "mode": mode, "kind": kind,
            "hint": "已生成「%s」；旧任务已停用，历史评分保留。" % kind_name if mode == "replace"
                    else "已追加「%s」任务。" % kind_name}


@app.post("/api/admin/pairs")
async def create_pair(req: Request):
    b = await req.json()
    with db() as c:
        admin_of(req, c)
        name = str(b.get("name", "")).strip() or "新对比组"
        a, b_ = int(b.get("voice_a")), int(b.get("voice_b"))
        if a == b_:
            raise HTTPException(400, "A、B 不能是同一音色")
        cur = c.execute("INSERT INTO pairs(name,voice_a,voice_b,created_at) VALUES(?,?,?,?)",
                        (name, a, b_, now()))
        rebuild_tasks(c)
    return {"ok": True, "id": cur.lastrowid}


@app.post("/api/admin/pairs/toggle")
async def toggle_pair(req: Request):
    b = await req.json()
    with db() as c:
        admin_of(req, c)
        pid = int(b.get("id"))
        p = c.execute("SELECT active FROM pairs WHERE id=?", (pid,)).fetchone()
        if not p:
            raise HTTPException(404, "对比组不存在")
        new = 0 if p["active"] else 1
        c.execute("UPDATE pairs SET active=? WHERE id=?", (new, pid))
        c.execute("UPDATE tasks SET active=? WHERE pair_id=?", (new, pid))
    return {"ok": True, "active": new}


def pcm_to_wav(pcm, rate=24000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(rate)
        f.writeframes(pcm)
    return buf.getvalue()


def synth_wav(text, v):
    provider = v["provider"]
    if provider == "trtc":
        import tts_proxy
        pcm, _ = tts_proxy.tencent_tts({}, text, v["voice_id"], 1.0, 1.0, 1.0, "pcm")
        return pcm_to_wav(pcm)
    if provider == "doubao2":
        import tts_proxy
        wav, _ = tts_proxy.doubao2_tts({}, text, v["voice_id"], 1.0, 1.0, 1.0, "pcm")
        return wav
    if provider == "hunyuan":
        import hunyuan_tts
        return hunyuan_tts.hunyuan_tts(text, v["voice_id"],
                                       model=(v["model"] or "hunyuan-tts-2.5"))
    if provider == "loxinity":
        body = {"model": "loxi-speech-1.0", "text": text, "stream": False,
                "output_format": "base64",
                "voice_setting": {"voice_id": v["voice_id"]},
                "audio_setting": {"sample_rate": 24000, "format": "pcm", "channel": 1}}
        r = httpx.post("https://api.loxinity.com/api/v1/tts",
                       headers={"Authorization": os.environ.get("LOXINITY_API_KEY", ""),
                                "Content-Type": "application/json"},
                       json=body, timeout=180)
        j = r.json()
        resp = j.get("base_resp") or {}
        if resp.get("status_code") != 0:
            raise RuntimeError("%s: %s" % (resp.get("status_code"), resp.get("status_msg")))
        audio = (j.get("data") or {}).get("audio")
        if not audio:
            raise RuntimeError("响应中没有 audio")
        return pcm_to_wav(base64.b64decode(audio))
    raise RuntimeError("未知 provider: %s" % provider)


@app.post("/api/admin/generate")
async def generate(req: Request):
    b = await req.json()
    text_ids = [int(x) for x in (b.get("text_ids") or [])]
    voice_ids = [int(x) for x in (b.get("voice_ids") or [])]
    force = bool(b.get("force"))
    results = []
    with db() as c:
        admin_of(req, c)
        for tid in text_ids:
            t = c.execute("SELECT * FROM texts WHERE id=?", (tid,)).fetchone()
            if not t:
                continue
            for vid in voice_ids:
                v = c.execute("SELECT * FROM voices WHERE id=?", (vid,)).fetchone()
                if not v:
                    continue
                name = "%s_%s.wav" % (v["slug"], t["seq"])
                path = AUDIO_DIR / name
                if path.is_file() and not force:
                    results.append({"file": name, "ok": True, "skipped": True})
                    continue
                try:
                    wav = synth_wav(t["body"], v)
                    path.write_bytes(wav)
                    with wave.open(str(path)) as w:
                        dur = w.getnframes() / w.getframerate()
                    c.execute("""INSERT INTO audio(text_id,voice_id,path,duration,status)
                                 VALUES(?,?,?,?,?)
                                 ON CONFLICT(text_id,voice_id) DO UPDATE SET
                                   path=excluded.path, duration=excluded.duration, status='ready'""",
                              (tid, vid, name, dur, "ready"))
                    results.append({"file": name, "ok": True, "skipped": False,
                                    "kb": round(len(wav) / 1024, 1)})
                except Exception as e:
                    results.append({"file": name, "ok": False,
                                    "error": "%s: %s" % (type(e).__name__, str(e)[:160])})
    return {"results": results, "ok": sum(1 for r in results if r["ok"]),
            "fail": sum(1 for r in results if not r["ok"])}


@app.get("/api/admin/audio")
def audio_status(req: Request):
    with db() as c:
        admin_of(req, c)
        return {"rows": [dict(r) for r in c.execute(
            "SELECT a.path, a.duration, t.seq, v.name voice FROM audio a "
            "JOIN texts t ON t.id=a.text_id JOIN voices v ON v.id=a.voice_id "
            "ORDER BY t.seq, v.id")]}


DETAIL_FIELDS = [
    ("id", "编号"), ("created_at", "提交时间"), ("evaluator", "评测人"),
    ("text_seq", "文本编号"), ("pair_name", "对比组"), ("voice_a", "音色 A"),
    ("voice_b", "音色 B"), ("score_label", "评分"),
    ("comment_a", "A 文字点评"), ("issues_a", "A 合成问题"),
    ("comment_b", "B 文字点评"), ("issues_b", "B 合成问题"),
    ("text_body", "评测文本"), ("focus", "关注点"),
]


def table_data(c):
    rows = detail_rows(c)
    headers = [h for _, h in DETAIL_FIELDS]
    lines = [[str(r.get(k, "") or "").replace("\t", " ").replace("\r", " ").replace("\n", " ")
              for k, _ in DETAIL_FIELDS] for r in rows]
    return headers, lines


@app.get("/api/export/csv")
def export_csv(req: Request):
    with db() as c:
        admin_of(req, c)
        headers, lines = table_data(c)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(headers)
    w.writerows(lines)
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="tts_eval_detail.csv"'})


@app.get("/api/export/tsv")
def export_tsv(req: Request):
    with db() as c:
        admin_of(req, c)
        headers, lines = table_data(c)
    text = "\t".join(headers) + "\n" + "\n".join("\t".join(r) for r in lines)
    return Response(content=text, media_type="text/plain; charset=utf-8")


BEST_EXPORT_FIELDS = [
    ("id", "编号"), ("created_at", "提交时间"), ("evaluator", "评测人"),
    ("text_seq", "文本编号"), ("voice_name", "选为最优的音色"), ("voice_vendor", "厂商"),
    ("comment", "选择理由"), ("text_body", "评测文本"), ("focus", "关注点"),
]


def best_table_data(c):
    rows = best_detail_rows(c)
    headers = [h for _, h in BEST_EXPORT_FIELDS]
    lines = [[str(r.get(k, "") or "").replace("\t", " ").replace("\r", " ").replace("\n", " ")
              for k, _ in BEST_EXPORT_FIELDS] for r in rows]
    return headers, lines


@app.get("/api/export/best_csv")
def export_best_csv(req: Request):
    with db() as c:
        admin_of(req, c)
        headers, lines = best_table_data(c)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(headers)
    w.writerows(lines)
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="tts_best_picks.csv"'})


# ---------- MOS / CMOS 结果分析与结论 ----------
MOS_DETAIL_SQL = """SELECT mr.id, mr.created_at, mr.updated_at, mr.scores, mr.mean_score, mr.comment,
                           u.display_name evaluator, t.seq text_seq, t.body text_body,
                           v.name voice_name, s.name scale_name
                    FROM mos_ratings mr JOIN users u ON u.id=mr.user_id
                    JOIN mos_tasks k ON k.id=mr.task_id
                    JOIN texts t ON t.id=k.text_id JOIN voices v ON v.id=k.voice_id
                    JOIN scales s ON s.id=k.scale_id ORDER BY mr.id DESC"""

CMOS_DETAIL_SQL = """SELECT cr.id, cr.created_at, cr.updated_at, cr.choice, cr.comment,
                            u.display_name evaluator, t.seq text_seq, t.body text_body,
                            va.name voice_a, vb.name voice_b
                     FROM cmos_ratings cr JOIN users u ON u.id=cr.user_id
                     JOIN cmos_tasks k ON k.id=cr.task_id
                     JOIN texts t ON t.id=k.text_id
                     JOIN voices va ON va.id=k.voice_a JOIN voices vb ON vb.id=k.voice_b
                     ORDER BY cr.id DESC"""

CHOICE_LABEL = dict(CMOS_CHOICES)


def mos_detail_rows(c):
    return [dict(r) for r in c.execute(MOS_DETAIL_SQL)]


def cmos_detail_rows(c):
    rows = []
    for r in c.execute(CMOS_DETAIL_SQL):
        d = dict(r)
        d["choice_label"] = CHOICE_LABEL.get(d["choice"], d["choice"])
        rows.append(d)
    return rows


def mos_analysis(c):
    rows = mos_detail_rows(c)
    task_total = c.execute("SELECT COUNT(*) FROM mos_tasks WHERE active=1").fetchone()[0]
    annotators = c.execute("SELECT COUNT(*) FROM users WHERE role='annotator'").fetchone()[0]
    # 从量表读取 key→中文名映射
    dim_names = {}
    for s in c.execute("SELECT dims FROM scales"):
        for d in json.loads(s["dims"]):
            dim_names[d["key"]] = d["name"]
    # 每个 voice 的维度均分与总体均分
    per_voice = {}
    for r in rows:
        sc = json.loads(r["scores"] or "{}")
        for k, v in sc.items():
            dim_names[k] = dim_names.get(k, k)
        vd = per_voice.setdefault(r["voice_name"], {"sum": 0.0, "n": 0, "dims": {}})
        vd["sum"] += r["mean_score"]
        vd["n"] += 1
        for k, v in sc.items():
            d = vd["dims"].setdefault(k, {"sum": 0.0, "n": 0})
            d["sum"] += v
            d["n"] += 1
    voice_stats = []
    for name, d in per_voice.items():
        voice_stats.append({
            "name": name,
            "mean": round(d["sum"] / d["n"], 3) if d["n"] else 0,
            "count": d["n"],
            "dims": {k: round(x["sum"] / x["n"], 3) for k, x in d["dims"].items()},
        })
    voice_stats.sort(key=lambda x: -x["mean"])
    # 维度维度排名
    dim_keys = list(dim_names)
    per_dim = []
    for k in dim_keys:
        vals = [(v["name"], v["dims"][k]) for v in voice_stats if k in v["dims"]]
        vals.sort(key=lambda x: -x[1])
        per_dim.append({"key": k, "name": dim_names[k], "ranking": vals})
    all_means = [r["mean_score"] for r in rows]
    overall = round(sum(all_means) / len(all_means), 3) if all_means else 0
    return {
        "task_total": task_total, "annotators": annotators, "picks": len(rows),
        "expected": task_total * annotators,
        "completion": round(len(rows) / (task_total * annotators) * 100, 1)
                      if task_total and annotators else 0.0,
        "overall": overall, "per_voice": voice_stats, "per_dim": per_dim,
        "dim_names": dim_names,
        "top_voice": voice_stats[0] if voice_stats else None,
        "updated_at": now(),
    }


def cmos_analysis(c):
    rows = cmos_detail_rows(c)
    voice_ids = {r["id"]: r["name"] for r in c.execute("SELECT id,name FROM voices")}
    task_total = c.execute("SELECT COUNT(*) FROM cmos_tasks WHERE active=1").fetchone()[0]
    annotators = c.execute("SELECT COUNT(*) FROM users WHERE role='annotator'").fetchone()[0]
    per_voice = {}
    for r in rows:
        a, b, ch = r["voice_a"], r["voice_b"], r["choice"]
        for name, won in ((a, ch == "a"), (b, ch == "b")):
            d = per_voice.setdefault(name, {"wins": 0, "ties": 0, "n": 0})
            d["n"] += 1
            if won: d["wins"] += 1
            elif ch == "tie": d["ties"] += 1
    stats = []
    for name, d in per_voice.items():
        score = d["wins"] + 0.5 * d["ties"]
        stats.append({"name": name, "wins": d["wins"], "ties": d["ties"],
                      "n": d["n"], "win_rate": round(score / d["n"] * 100, 1) if d["n"] else 0})
    stats.sort(key=lambda x: -x["win_rate"])
    return {
        "task_total": task_total, "annotators": annotators, "picks": len(rows),
        "expected": task_total * annotators,
        "completion": round(len(rows) / (task_total * annotators) * 100, 1)
                      if task_total and annotators else 0.0,
        "per_voice": stats, "top_voice": stats[0] if stats else None,
        "updated_at": now(),
    }


def build_conclusion(c):
    """根据 MOS/CMOS 统计生成自然语言评测结论。"""
    ma, ca = mos_analysis(c), cmos_analysis(c)
    parts = []
    if ma["top_voice"]:
        parts.append("MOS 综合均分最高：%s（%.2f 分，%d 条评分）" %
                     (ma["top_voice"]["name"], ma["top_voice"]["mean"], ma["top_voice"]["count"]))
        dim_leads = []
        for d in ma["per_dim"]:
            if d["ranking"]:
                dim_leads.append("%s：%s（%.2f）" % (d["name"], d["ranking"][0][0], d["ranking"][0][1]))
        if dim_leads:
            parts.append("各维度最佳 — " + "；".join(dim_leads))
    if ca["top_voice"]:
        parts.append("CMOS 对比胜率最高：%s（%.1f%%，%d 次对比）" %
                     (ca["top_voice"]["name"], ca["top_voice"]["win_rate"], ca["top_voice"]["n"]))
    if not parts:
        return "暂无评测数据。请让评测员完成 MOS / CMOS 任务后刷新。"
    summary = ("本次评测共回收 MOS 评分 %d 条、CMOS 对比 %d 条。%s。" %
               (ma["picks"], ca["picks"], "。".join(parts)))
    return summary


@app.get("/api/admin/mos/overview")
def admin_mos_overview(req: Request):
    with db() as c:
        admin_of(req, c)
        return mos_analysis(c)


@app.get("/api/admin/mos/detail")
def admin_mos_detail(req: Request):
    with db() as c:
        admin_of(req, c)
        return {"rows": mos_detail_rows(c)}


@app.get("/api/admin/cmos/overview")
def admin_cmos_overview(req: Request):
    with db() as c:
        admin_of(req, c)
        return cmos_analysis(c)


@app.get("/api/admin/cmos/detail")
def admin_cmos_detail(req: Request):
    with db() as c:
        admin_of(req, c)
        return {"rows": cmos_detail_rows(c)}


@app.get("/api/admin/conclusion")
def admin_conclusion(req: Request):
    with db() as c:
        admin_of(req, c)
        return {"text": build_conclusion(c), "updated_at": now()}


@app.get("/api/export/mos_csv")
def export_mos_csv(req: Request):
    with db() as c:
        admin_of(req, c)
        rows = mos_detail_rows(c)
        dim_names = {}
        for s in c.execute("SELECT dims FROM scales"):
            for d in json.loads(s["dims"]):
                dim_names[d["key"]] = d["name"]
    dim_keys = []
    for r in rows:
        for k in json.loads(r["scores"] or "{}"):
            if k not in dim_keys: dim_keys.append(k)
    headers = ["编号", "提交时间", "评测人", "文本编号", "音色", "量表"] + \
              [dim_names.get(k, k) for k in dim_keys] + ["均分", "备注", "评测文本"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(headers)
    for r in rows:
        sc = json.loads(r["scores"] or "{}")
        w.writerow([r["id"], r["created_at"], r["evaluator"], r["text_seq"], r["voice_name"],
                    r["scale_name"]] + [sc.get(k, "") for k in dim_keys] +
                   [r["mean_score"], r["comment"], r["text_body"]])
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="tts_mos_scores.csv"'})


@app.get("/api/export/cmos_csv")
def export_cmos_csv(req: Request):
    with db() as c:
        admin_of(req, c)
        rows = cmos_detail_rows(c)
    headers = ["编号", "提交时间", "评测人", "文本编号", "音频A", "音频B", "选择", "主观评测", "评测文本"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(headers)
    for r in rows:
        w.writerow([r["id"], r["created_at"], r["evaluator"], r["text_seq"], r["voice_a"],
                    r["voice_b"], r["choice_label"], r["comment"], r["text_body"]])
    return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv; charset=utf-8",
                    headers={"Content-Disposition": 'attachment; filename="tts_cmos_scores.csv"'})


@app.get("/api/export/xlsx")
def export_xlsx(req: Request):
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill, Alignment
        from openpyxl.utils import get_column_letter
    except ImportError:
        raise HTTPException(503, "缺少 openpyxl，请在 .venv 内执行 pip install openpyxl")
    with db() as c:
        admin_of(req, c)
        ov = overview(c)
        headers, lines = table_data(c)
        bh, bl = best_table_data(c)
        best_ov = best_overview(c)
        mos_ov, cmos_ov = mos_analysis(c), cmos_analysis(c)
        conclusion = build_conclusion(c)
        mos_rows, cmos_rows = mos_detail_rows(c), cmos_detail_rows(c)
        texts = [dict(r) for r in c.execute(
            "SELECT seq, body, focus FROM texts WHERE active=1 ORDER BY seq")]
    wb = Workbook()
    head_font = Font(bold=True, color="FFFFFF")
    head_fill = PatternFill("solid", fgColor="0052D9")
    ws = wb.active
    ws.title = "统计汇总"
    ws.append(["TTS 评测统计汇总", ov["updated_at"]])
    ws.append([])
    ws.append(["启用任务数", ov["task_total"], "评测员数", ov["annotators"],
               "已提交评分", ov["ratings"], "完成率", str(ov["completion"]) + "%"])
    ws.append([])
    ws.append(["评分档位", "数量"])
    for s in ov["score_dist"]:
        ws.append([s["label"], s["count"]])
    ws.append([])
    ws.append(["评测员", "提交数"])
    for r in ov["per_user"]:
        ws.append([r["name"], r["count"]])
    ws.append([])
    ws.append(["对比组", "评分数"])
    for r in ov["per_pair"]:
        ws.append([r["name"], r["count"]])
    ws.append([])
    ws.append(["音色", "更好次数", "更差次数", "一样次数"])
    for r in ov["voice_stats"]:
        ws.append([r["name"], r["win"], r["lose"], r["draw"]])
    ws.append([])
    ws.append(["合成问题", "出现次数"])
    for r in ov["issue_freq"]:
        ws.append([r["name"], r["count"]])
    ws2 = wb.create_sheet("打分明细")
    ws2.append(headers)
    for row in lines:
        ws2.append(row)
    ws3 = wb.create_sheet("评分量表")
    ws3.append(["序号", "评测文本", "关注点"])
    for t in texts:
        ws3.append([t["seq"], t["body"], t["focus"]])
    ws4 = wb.create_sheet("最优选择统计")
    ws4.append(["选最优任务统计", best_ov["updated_at"]])
    ws4.append([])
    ws4.append(["启用文本", best_ov["task_total"], "评测员", best_ov["annotators"],
                "已选", best_ov["picks"], "完成率", str(best_ov["completion"]) + "%"])
    ws4.append([])
    top = best_ov["top_voice"]
    ws4.append(["得票最高音色", top["name"] if top else "—",
                "票数", top["count"] if top else 0])
    ws4.append([])
    ws4.append(["音色", "被选为最优次数", "得票率"])
    total_pick = best_ov["picks"] or 1
    for r in best_ov["per_voice"]:
        ws4.append([r["name"], r["count"], str(round(r["count"] / total_pick * 100, 1)) + "%"])
    ws5 = wb.create_sheet("最优选择明细")
    ws5.append(bh)
    for row in bl:
        ws5.append(row)
    # 评测结论
    ws6 = wb.create_sheet("评测结论")
    ws6.append(["评测结论与建议", mos_ov["updated_at"]])
    ws6.append([])
    ws6.append([conclusion])
    ws6.append([])
    ws6.append(["MOS 评分回收", mos_ov["picks"], "CMOS 对比回收", cmos_ov["picks"]])
    ws6.append(["MOS 综合均分", mos_ov["overall"], "MOS 完成率", str(mos_ov["completion"]) + "%"])
    ws6.append(["CMOS 完成率", str(cmos_ov["completion"]) + "%"])
    # MOS 统计
    ws7 = wb.create_sheet("MOS统计")
    ws7.append(["音色", "综合均分", "评分数"] +
               [mos_ov["dim_names"].get(k, k) for k in (mos_ov["dim_names"] or {})])
    for v in mos_ov["per_voice"]:
        ws7.append([v["name"], v["mean"], v["count"]] +
                   [v["dims"].get(k, "") for k in (mos_ov["dim_names"] or {})])
    # MOS 明细
    ws8 = wb.create_sheet("MOS明细")
    mrows = mos_rows
    mkeys = list(mos_ov["dim_names"])
    ws8.append(["编号", "提交时间", "评测人", "文本编号", "音色", "量表"] +
               [mos_ov["dim_names"].get(k, k) for k in mkeys] + ["均分", "备注"])
    for r in mrows:
        sc = json.loads(r["scores"] or "{}")
        ws8.append([r["id"], r["created_at"], r["evaluator"], r["text_seq"],
                    r["voice_name"], r["scale_name"]] + [sc.get(k, "") for k in mkeys] +
                   [r["mean_score"], r["comment"]])
    # CMOS 统计与明细
    ws9 = wb.create_sheet("CMOS统计")
    ws9.append(["音色", "胜", "平", "负", "对比数", "胜率"])
    for v in cmos_ov["per_voice"]:
        ws9.append([v["name"], v["wins"], v["ties"], v["n"] - v["wins"] - v["ties"],
                    v["n"], str(v["win_rate"]) + "%"])
    ws10 = wb.create_sheet("CMOS明细")
    ws10.append(["编号", "提交时间", "评测人", "文本编号", "音频A", "音频B", "选择", "主观评测"])
    for r in cmos_rows:
        ws10.append([r["id"], r["created_at"], r["evaluator"], r["text_seq"],
                     r["voice_a"], r["voice_b"], r["choice_label"], r["comment"]])
    for sheet in (ws, ws2, ws3, ws4, ws5, ws6, ws7, ws8, ws9, ws10):
        for cell in sheet[1]:
            cell.font = head_font
            cell.fill = head_fill
            cell.alignment = Alignment(vertical="center")
        sheet.freeze_panes = "A2"
        for i, col in enumerate(sheet.columns, 1):
            width = min(48, max(12, max(len(str(cell.value or "")) for cell in col) + 2))
            sheet.column_dimensions[get_column_letter(i)].width = width
    out = io.BytesIO()
    wb.save(out)
    return Response(content=out.getvalue(),
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="tts_eval_report.xlsx"'})


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("PORT", "8790"))
    host = os.environ.get("HOST", "0.0.0.0")
    print("TTS 评测平台： http://%s:%s   默认管理员 admin / admin123" % (host, port))
    uvicorn.run(app, host=host, port=port)
