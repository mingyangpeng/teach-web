#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Nancy 老师英语题库 · 教学服务（Python 标准库 + Docker MySQL）

启动：python3 server.py
默认地址：http://127.0.0.1:8765
数据库：Docker MySQL 8.0（127.0.0.1:3307/teach_web），环境变量见 db_layer.py
"""

import base64
import csv
import hashlib
import hmac
import io
import json
import mimetypes
import os
import random
import re
import secrets
import shutil
import tempfile
import time
import unicodedata
import zipfile
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

import db_layer
import doc_tools
import media_store

APP_DIR = os.path.dirname(os.path.abspath(__file__))
HTML_FILE = os.path.join(APP_DIR, "Nancy老师英语题库.html")
UPLOAD_DIR = os.path.join(APP_DIR, "data", "uploads")
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8765"))
SESSION_DAYS = 30
PBKDF2_ROUNDS = 200000
MAX_BODY = 80 * 1024 * 1024
# 默认关闭登录校验，自动以管理员身份进入；高并发/公网部署时设 AUTO_ADMIN=0 恢复账号登录
AUTO_ADMIN = os.environ.get("AUTO_ADMIN", "1") != "0"

CATEGORIES = {
    "选择题": "基础客观题", "首字母填空": "基础客观题", "用单词适当形式填空": "基础客观题",
    "听力": "听说专项", "补全对话": "听说专项",
    "常规阅读": "阅读理解", "任务型阅读": "阅读理解", "七选五": "阅读理解",
    "完形填空": "语篇综合与表达", "语法填空": "语篇综合与表达",
    "简答题": "语篇综合与表达", "书面表达": "语篇综合与表达", "按要求改句子": "语篇综合与表达",
}


def category_of(qtype, fallback=""):
    return CATEGORIES.get(qtype, fallback or "未分类")


# ---------- AI 按知识点出题 ----------

AI_DIFFICULTIES = ("基础", "进阶", "挑战")


def extract_ai_json_array(text):
    """解析 AI 返回文本：优先整体 json.loads；失败则正则提取首个 [...] JSON 片段再解析。

    返回 dict 列表（剔除非 dict 项）；完全无法解析返回 []。
    """
    text = str(text or "").strip()
    if not text:
        return []
    # 剥掉 Markdown 代码围栏后再尝试整体解析
    fenced = re.match(r"^```[a-zA-Z]*\s*([\s\S]*?)\s*```$", text)
    if fenced:
        text = fenced.group(1).strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, list):
            return [x for x in obj if isinstance(x, dict)]
        if isinstance(obj, dict) and isinstance(obj.get("questions"), list):
            return [x for x in obj["questions"] if isinstance(x, dict)]
    except Exception:
        pass
    m = re.search(r"\[[\s\S]*\]", text)
    if m:
        try:
            arr = json.loads(m.group(0))
            if isinstance(arr, list):
                return [x for x in arr if isinstance(x, dict)]
        except Exception:
            pass
    return []


def normalize_ai_question(item, qtype, grade, difficulty, kp_names):
    """补全并校验 AI 草稿字段；字段缺失返回 None（该项剔除）。"""
    stem = str(item.get("stem") or "").strip()
    answer = str(item.get("answer") or "").strip()
    analysis = str(item.get("analysis") or "").strip()
    if not stem or not answer:
        return None
    opts = item.get("options") if isinstance(item.get("options"), list) else []
    opts = [str(o or "") for o in opts]
    if qtype == "选择题":
        answer = answer.strip().upper().strip(".,。：:、 ")
        if answer not in ("A", "B", "C", "D"):
            m = re.match(r"^([A-Da-d])\b", answer)
            if not m:
                return None
            answer = m.group(1).upper()
        if len([o for o in opts if o.strip()]) < 2:
            return None
    diff = str(item.get("difficulty") or "").strip()
    if diff not in AI_DIFFICULTIES:
        diff = difficulty
    return {
        "stem": stem, "options": opts, "answer": answer, "analysis": analysis,
        "qtype": qtype, "grade": grade, "kp_names": list(kp_names), "difficulty": diff,
    }


# ---------- 作业下发（M2） ----------

# 口令字符集：去混淆（无 0/1/I/L/O）
ASSIGN_CODE_CHARS = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
# 客观题型：normalize 后全等判分；其余题型（阅读/完形/语法填空/书面表达等）为主观题，待老师批改
OBJECTIVE_QTYPES = {"选择题", "首字母填空", "用单词适当形式填空"}
SUBJECTIVE_NOTE = "主观题待老师批改"
ANSWER_STRIP_PUNCT = ".,!?;:'\"()[]{}<>《》「」『』【】（）—…·、，。！？；：“”‘’"


def normalize_answer(text):
    """客观题判分归一化：strip、NFKC、lower、压缩连续空白、去首尾标点。"""
    s = unicodedata.normalize("NFKC", str(text or "")).strip().lower()
    s = re.sub(r"\s+", " ", s).strip()
    return s.strip(ANSWER_STRIP_PUNCT).strip()


def is_objective(qtype):
    return str(qtype or "") in OBJECTIVE_QTYPES


def edit_distance(a, b):
    """Levenshtein 编辑距离（动态规划 + 滚动数组，不引第三方库）。"""
    a, b = list(str(a or "")), list(str(b or ""))
    n = len(b)
    if not a:
        return n
    prev = list(range(n + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * n
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
        prev = cur
    return prev[n]


def classify_wrong_attr(qtype, my_answer, correct_answer):
    """错题归因：客观题用粗心启发式（normalize 后编辑距离 ≤ 长度 40%，或仅大小写/空白/标点差异 → 粗心，否则不会）；主观题一律不会。"""
    if not is_objective(qtype):
        return "不会"
    a, b = normalize_answer(my_answer), normalize_answer(correct_answer)
    if not a or not b:
        return "不会"
    if a == b:
        return "粗心"
    if edit_distance(a, b) <= max(len(a), len(b)) * 0.4:
        return "粗心"
    return "不会"


def split_answer_snapshot(snapshot):
    """拆 answer_snapshot：返回 (学生原始作答, 老师批注)。"""
    s = str(snapshot or "")
    note = ""
    if "【老师批注】" in s:
        s, _, note = s.partition("【老师批注】")
    my = s.replace("【主观题·待老师批改】", "")
    return my.strip(), note.strip()


def rate_of(correct, attempted):
    """正确率：attempted=0 时返回 0。"""
    return round(correct / attempted, 3) if attempted else 0


def gen_assignment_code(conn):
    """生成 6 位学生口令，冲突重试（唯一键兜底）。"""
    for _ in range(30):
        code = "".join(secrets.choice(ASSIGN_CODE_CHARS) for _ in range(6))
        if not conn.execute("SELECT 1 FROM assignments WHERE code=?", (code,)).fetchone():
            return code
    raise ValueError("口令生成失败，请稍后重试")


def load_assignment_question_rows(conn, tid, ids_json):
    """按 question_ids_json 顺序取出题目行（跳过已删除的题目）。"""
    try:
        ids = json.loads(ids_json or "[]")
    except Exception:
        ids = []
    if not isinstance(ids, list):
        return []
    out = []
    for cid in ids:
        r = conn.execute(
            "SELECT * FROM questions WHERE teacher_id=? AND client_id=?", (tid, str(cid))
        ).fetchone()
        if r:
            out.append(r)
    return out


def assignment_to_dict(row, question_count=None):
    try:
        ids = json.loads(row["question_ids_json"] or "[]")
    except Exception:
        ids = []
    if question_count is None:
        question_count = len(ids) if isinstance(ids, list) else 0
    try:
        deadline = row["deadline"] or ""
    except (KeyError, IndexError):
        deadline = ""
    return {
        "id": row["id"], "title": row["title"], "code": row["code"],
        "status": row["status"], "question_count": question_count,
        "created_at": row["created_at"], "updated_at": row["updated_at"],
        "deadline": deadline,
    }


DEADLINE_FMT = "%Y-%m-%d %H:%M"
DEADLINE_RE = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$")


def valid_deadline(s):
    """校验并归一化截止时间：接受 datetime-local 原值或 yyyy-MM-dd HH:mm，返回归一化串或 None。"""
    s = str(s or "").strip().replace("T", " ")[:32]
    if not DEADLINE_RE.match(s):
        return None
    try:
        time.strptime(s, DEADLINE_FMT)
    except ValueError:
        return None
    return s


def deadline_expired(dl):
    """now > deadline 视为过期；无截止时间永不过期。"""
    if not dl:
        return False
    try:
        return time.mktime(time.strptime(str(dl), DEADLINE_FMT)) < time.time()
    except (ValueError, TypeError):
        return False


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def stem_hash(stem):
    """题干归一化指纹：NFKC + 去空白标点大小写，用于精确去重。"""
    s = unicodedata.normalize("NFKC", str(stem or "")).lower()
    s = "".join(ch for ch in s if ch.isalnum())
    return hashlib.sha1(s.encode("utf-8")).hexdigest()


def db():
    return db_layer.MySQLConn()


def init_db():
    os.makedirs(UPLOAD_DIR, exist_ok=True)
    os.makedirs(media_store.ASSET_ROOT, exist_ok=True)
    conn = db()
    db_layer.init_schema(conn)
    admin = conn.execute("SELECT id, is_admin FROM teachers WHERE username='nancy'").fetchone()
    if not admin:
        salt = secrets.token_hex(16)
        conn.execute(
            """INSERT INTO teachers(username,password_hash,salt,display_name,school,subject,note,is_admin,created_at,last_login_at,login_count)
               VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
            ("nancy", hash_password("nancy123", salt), salt, "Nancy", "", "英语", "", 1, now(), "", 0),
        )
    elif not admin["is_admin"]:
        conn.execute("UPDATE teachers SET is_admin=1 WHERE id=?", (admin["id"],))
    conn.commit()
    for t in conn.execute("SELECT id FROM teachers").fetchall():
        sync_kp_from_questions(conn, t["id"])
        # 预置常用地区字典（幂等）
        for name in ["全国", "上海", "北京", "江苏", "浙江", "广东", "山东", "其他"]:
            ensure_region(conn, t["id"], name)
    for r in conn.execute("SELECT id, stem FROM questions WHERE stem_hash=''").fetchall():
        conn.execute("UPDATE questions SET stem_hash=? WHERE id=?", (stem_hash(r["stem"]), r["id"]))
    conn.commit()
    conn.close()


def hash_password(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), PBKDF2_ROUNDS).hex()


def public_teacher(row):
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"],
        "school": row["school"],
        "subject": row["subject"],
        "note": row["note"],
        "last_active_student_id": row["last_active_student_id"],
        "created_at": row["created_at"],
        "last_login_at": row["last_login_at"],
        "login_count": row["login_count"],
        "is_admin": bool(row["is_admin"]),
    }


def account_to_dict(row):
    return {
        "id": row["id"], "username": row["username"],
        "display_name": row["display_name"], "is_admin": bool(row["is_admin"]),
        "login_count": row["login_count"], "last_login_at": row["last_login_at"],
        "created_at": row["created_at"],
    }


def question_to_dict(row):
    def load_json(text, default):
        try:
            value = json.loads(text or "")
            return value if isinstance(value, default) else default()
        except Exception:
            return default()
    return {
        "id": row["client_id"],
        "stage": row["stage"], "grade": row["grade"],
        "difficulty": row["difficulty"], "qtype": row["qtype"],
        "category": row["category"], "stem": row["stem"],
        "options": load_json(row["options_json"], list),
        "answer": row["answer"], "analysis": row["analysis"],
        "tags": load_json(row["tags_json"], list),
        "level": row["level"], "image": row["image"], "audio": row["audio"],
        "files": load_json(row["files_json"], list),
        "source": row["source"], "createdAt": row["created_at"],
    }


def record_to_dict(row, student_name=""):
    def load_json(text, default):
        try:
            value = json.loads(text or "")
            return value if isinstance(value, default) else default()
        except Exception:
            return default()
    return {
        "id": row["id"], "student_id": row["student_id"],
        "student_name": student_name, "title": row["title"],
        "filter": load_json(row["filter_json"], dict),
        "question_ids": load_json(row["question_ids_json"], list),
        "wrong_ids": load_json(row["wrong_ids_json"], list),
        "score": row["score"], "total": row["total"], "status": row["status"],
        "opened_at": row["opened_at"], "updated_at": row["updated_at"],
    }


def ensure_kp(conn, tid, name):
    name = str(name or "").strip()[:120]
    if not name:
        return 0
    row = conn.execute("SELECT id FROM knowledge_points WHERE teacher_id=? AND name=?", (tid, name)).fetchone()
    if row:
        return row["id"]
    conn.execute(
        "INSERT INTO knowledge_points(teacher_id,name,parent_id,category,sort_order,created_at) VALUES(?,?,0,'',0,?)",
        (tid, name, now()),
    )
    row = conn.execute("SELECT id FROM knowledge_points WHERE teacher_id=? AND name=?", (tid, name)).fetchone()
    return row["id"] if row else 0


def sync_question_kps(conn, tid, qid, tags):
    """把题目的 tags 同步为规范化关联表，并回写 tags_json 保持一致。"""
    names = []
    for t in (tags or []):
        t = str(t or "").strip()[:120]
        if t and t not in names:
            names.append(t)
    kp_ids = [ensure_kp(conn, tid, n) for n in names]
    conn.execute("DELETE FROM question_kp WHERE question_id=? AND teacher_id=?", (qid, tid))
    for kid in kp_ids:
        if kid:
            conn.execute("INSERT INTO question_kp(teacher_id,question_id,kp_id) VALUES(?,?,?)", (tid, qid, kid))
    conn.execute("UPDATE questions SET tags_json=? WHERE id=? AND teacher_id=?", (json.dumps(names, ensure_ascii=False), qid, tid))
    return names


def sync_kp_from_questions(conn, tid):
    """启动时把历史 tags_json 迁移到知识点主表与关联表（幂等）。"""
    rows = conn.execute("SELECT id, tags_json FROM questions WHERE teacher_id=?", (tid,)).fetchall()
    for r in rows:
        try:
            tags = json.loads(r["tags_json"] or "[]")
        except Exception:
            tags = []
        if not isinstance(tags, list):
            tags = []
        names = [str(t or "").strip()[:120] for t in tags]
        names = [t for t in names if t]
        for n in dict.fromkeys(names):
            kid = ensure_kp(conn, tid, n)
            if not kid:
                continue
            exists = conn.execute("SELECT 1 FROM question_kp WHERE question_id=? AND kp_id=?", (r["id"], kid)).fetchone()
            if not exists:
                conn.execute("INSERT INTO question_kp(teacher_id,question_id,kp_id) VALUES(?,?,?)", (tid, r["id"], kid))
    conn.commit()


GRADE_CODES = {
    "K1": ("幼儿园", "小班"), "K2": ("幼儿园", "中班"), "K3": ("幼儿园", "大班"),
    "P1": ("小学", "一年级"), "P2": ("小学", "二年级"), "P3": ("小学", "三年级"),
    "P4": ("小学", "四年级"), "P5": ("小学", "五年级"), "P6": ("小学", "六年级"),
    "J7": ("初中", "七年级"), "J8": ("初中", "八年级"), "J9": ("初中", "九年级"),
    "S1": ("高中", "高一"), "S2": ("高中", "高二"), "S3": ("高中", "高三"),
    "U1": ("大学", "大一"), "U2": ("大学", "大二"), "U3": ("大学", "大三"),
    "U4": ("大学", "大四"), "U5": ("大学", "研究生"),
}
GRADE_NAME_TO_CODE = {stage + "·" + name: code for code, (stage, name) in GRADE_CODES.items()}


def parse_grade_string(text):
    t = str(text or "")
    if " · " in t:
        stage, name = t.split(" · ", 1)
        return stage.strip(), name.strip()
    return "", t.strip()


def grade_code_of(stage, name):
    return GRADE_NAME_TO_CODE.get((stage or "").strip() + "·" + (name or "").strip(), "")


def ensure_region(conn, tid, name):
    name = str(name or "").strip()[:64]
    if not name:
        return 0
    row = conn.execute("SELECT id FROM regions WHERE teacher_id=? AND name=?", (tid, name)).fetchone()
    if row:
        return row["id"]
    conn.execute("INSERT INTO regions(teacher_id,name,created_at) VALUES(?,?,?)", (tid, name, now()))
    row = conn.execute("SELECT id FROM regions WHERE teacher_id=? AND name=?", (tid, name)).fetchone()
    return row["id"] if row else 0


def ensure_textbook(conn, tid, name, stage=""):
    name = str(name or "").strip()[:128]
    if not name:
        return 0
    stage = str(stage or "")
    row = conn.execute(
        "SELECT id FROM textbooks WHERE teacher_id=? AND name=? AND stage=?", (tid, name, stage)
    ).fetchone()
    if row:
        return row["id"]
    conn.execute(
        "INSERT INTO textbooks(teacher_id,name,stage,created_at) VALUES(?,?,?,?)", (tid, name, stage, now())
    )
    row = conn.execute(
        "SELECT id FROM textbooks WHERE teacher_id=? AND name=? AND stage=?", (tid, name, stage)
    ).fetchone()
    return row["id"] if row else 0


def set_question_grades(conn, tid, qid, codes):
    conn.execute("DELETE FROM question_grades WHERE question_id=?", (qid,))
    for code in dict.fromkeys(str(c or "").strip() for c in codes if str(c or "").strip()):
        info = GRADE_CODES.get(code)
        if not info:
            continue
        conn.execute(
            "INSERT INTO question_grades(teacher_id,question_id,grade_code,stage,grade_name) VALUES(?,?,?,?,?)",
            (tid, qid, code, info[0], info[1]),
        )


def set_question_regions(conn, tid, qid, names):
    conn.execute("DELETE FROM question_regions WHERE question_id=?", (qid,))
    for n in dict.fromkeys(str(x or "").strip() for x in names if str(x or "").strip()):
        rid = ensure_region(conn, tid, n)
        if not rid:
            continue
        exists = conn.execute(
            "SELECT 1 FROM question_regions WHERE question_id=? AND region_id=?", (qid, rid)
        ).fetchone()
        if not exists:
            conn.execute(
                "INSERT INTO question_regions(teacher_id,question_id,region_id) VALUES(?,?,?)", (tid, qid, rid)
            )


def set_question_units(conn, tid, qid, book, stage, unit_no, unit_name, page_no):
    conn.execute("DELETE FROM question_units WHERE question_id=?", (qid,))
    bid = ensure_textbook(conn, tid, book, stage)
    if not bid:
        return
    conn.execute(
        "INSERT INTO question_units(teacher_id,question_id,textbook_id,unit_no,unit_name,page_no) VALUES(?,?,?,?,?,?)",
        (tid, qid, bid, str(unit_no or ""), str(unit_name or ""), str(page_no or "")),
    )


def load_question_meta(conn, tid):
    """批量取题目的多年级/地区/教材信息，按 question_id 返回。"""
    meta = {}
    for r in conn.execute(
        "SELECT question_id,grade_code,stage,grade_name FROM question_grades WHERE teacher_id=?", (tid,)
    ).fetchall():
        m = meta.setdefault(r["question_id"], {"grades": [], "regions": [], "textbook": None})
        m["grades"].append({"code": r["grade_code"], "stage": r["stage"], "name": r["grade_name"]})
    for r in conn.execute(
        """SELECT qr.question_id, rg.name FROM question_regions qr
           JOIN regions rg ON rg.id=qr.region_id WHERE qr.teacher_id=? ORDER BY rg.id""",
        (tid,),
    ).fetchall():
        meta.setdefault(r["question_id"], {"grades": [], "regions": [], "textbook": None})["regions"].append(r["name"])
    for r in conn.execute(
        """SELECT qu.question_id, t.name AS book, qu.unit_no, qu.unit_name, qu.page_no
           FROM question_units qu JOIN textbooks t ON t.id=qu.textbook_id WHERE qu.teacher_id=?""",
        (tid,),
    ).fetchall():
        meta.setdefault(r["question_id"], {"grades": [], "regions": [], "textbook": None})["textbook"] = {
            "name": r["book"], "unit_no": r["unit_no"], "unit_name": r["unit_name"], "page_no": r["page_no"],
        }
    return meta


def refresh_tags_from_kp(conn, tid, qids):
    """按关联表重算题目的 tags_json，保证两种存储始终一致。"""
    for qid in set(qids):
        rows = conn.execute(
            """SELECT k.name FROM question_kp qk JOIN knowledge_points k ON k.id=qk.kp_id
               WHERE qk.question_id=? AND qk.teacher_id=? ORDER BY k.id""",
            (qid, tid),
        ).fetchall()
        names = [r["name"] for r in rows]
        conn.execute("UPDATE questions SET tags_json=? WHERE id=? AND teacher_id=?",
                     (json.dumps(names, ensure_ascii=False), qid, tid))


# ---------- 媒体资产（assets / question_assets） ----------

# role → 允许的资产 kind（None 表示不限）
ROLE_KIND = {
    "stem_image": "image",
    "stem_audio": "audio",
    "passage_audio": "audio",
    "analysis_video": "video",
    "attachment": None,
}

# 旧 JSON 字段迁移时的文件搜索目录
LEGACY_SEARCH_DIRS = [UPLOAD_DIR, APP_DIR, os.path.join(APP_DIR, "data"), media_store.ASSET_ROOT]


def load_question_assets_map(conn, tid):
    """批量取题目关联的资产，按 question_id 分组（sort_order,id 排序）。"""
    rows = conn.execute(
        """SELECT qa.question_id, qa.role, a.id, a.kind, a.original_name
           FROM question_assets qa JOIN assets a ON a.id=qa.asset_id
           WHERE qa.teacher_id=? ORDER BY qa.sort_order, qa.id""",
        (tid,),
    ).fetchall()
    mapping = {}
    for r in rows:
        mapping.setdefault(r["question_id"], []).append({
            "id": r["id"], "role": r["role"], "kind": r["kind"],
            "original_name": r["original_name"],
            "url": "/api/assets/file?id=%d" % r["id"],
        })
    return mapping


# ---------- 学生自主学习播放器（course） ----------

# 自主学习场景支持在线解析的资料扩展名（doc_tools 预览能力子集）
COURSE_DOC_EXTS = {".doc", ".docx", ".pdf", ".txt"}


def course_doc_row(conn, mid):
    """按 id 取资料行（自主学习免登录，不限教师），不存在返回 None。"""
    return conn.execute("SELECT * FROM materials WHERE id=?", (mid,)).fetchone()


def course_doc_payload(row):
    """materials 行 → /api/course/doc 响应体。

    .pdf 不再走 pdftotext 文本流，直接返回原文件 URL（前端用 PDF.js 原版式渲染）；
    .doc/.docx/.txt 与 /api/preview 同源解析，返回 {html, text}。
    """
    if doc_tools.ext_of(row["name"]) == ".pdf":
        return {
            "ok": True, "name": row["name"], "kind": "pdf",
            "url": "/files/" + row["stored_name"],
        }
    fp = os.path.join(UPLOAD_DIR, row["stored_name"])
    info = doc_tools.preview_file(fp, row["name"])
    return {
        "ok": True, "name": row["name"],
        "html": info.get("html", ""), "text": info.get("text", ""),
        "kind": info.get("kind", ""), "scanned": bool(info.get("scanned")),
        "message": info.get("message", ""),
    }


def course_paper_payload(conn, bundle):
    """paper_bundles 行 → /api/course/paper 响应体（自主学习含 answer/analysis）。"""
    items = conn.execute(
        """SELECT q.*, pi.order_no FROM paper_items pi
           JOIN questions q ON q.id=pi.question_id
           WHERE pi.bundle_id=? ORDER BY pi.order_no, pi.id""",
        (bundle["id"],),
    ).fetchall()
    amap = load_question_assets_map(conn, bundle["teacher_id"])
    questions = []
    for q in items:
        try:
            opts = json.loads(q["options_json"] or "[]")
        except Exception:
            opts = []
        if not isinstance(opts, list):
            opts = []
        questions.append({
            "id": q["client_id"], "qtype": q["qtype"], "stem": q["stem"],
            "options": opts, "answer": q["answer"], "analysis": q["analysis"],
            "assets": [{"role": a["role"], "url": a["url"]} for a in amap.get(q["id"], [])],
        })
    return {
        "ok": True, "id": bundle["id"], "title": bundle["title"],
        "questions": questions,
    }


def course_progress_teacher_id(conn, kind, ref_id):
    """按 kind/ref_id 反查归属教师（进度行挂到资料/组卷方案的所有者下）。"""
    if kind == "doc":
        row = conn.execute("SELECT teacher_id FROM materials WHERE id=?", (ref_id,)).fetchone()
    else:
        row = conn.execute("SELECT teacher_id FROM paper_bundles WHERE id=?", (ref_id,)).fetchone()
    return row["teacher_id"] if row else 0


def sync_question_assets(conn, tid, qid, items):
    """题目资产关联同步：校验归属与 role/kind 合法性后删旧插新（调用方同一事务内）。

    校验不通过抛 ValueError（由 do_POST 统一转 400，事务回滚）。
    """
    if not isinstance(items, list):
        raise ValueError("assets 字段格式不正确")
    cleaned, seen = [], set()
    for idx, it in enumerate(items):
        if not isinstance(it, dict):
            raise ValueError("assets 第 %d 项格式不正确" % (idx + 1))
        aid = int(it.get("asset_id") or 0)
        role = str(it.get("role") or "").strip()
        if not aid or role not in ROLE_KIND:
            raise ValueError("assets 第 %d 项的 asset_id 或 role 不合法" % (idx + 1))
        arow = conn.execute("SELECT id, kind FROM assets WHERE id=? AND teacher_id=?", (aid, tid)).fetchone()
        if not arow:
            raise ValueError("assets 第 %d 项引用的媒体不存在或不属于当前教师" % (idx + 1))
        need = ROLE_KIND[role]
        if need and arow["kind"] != need:
            raise ValueError("assets 第 %d 项 role=%s 只允许 %s 类型资产（实际为 %s）"
                             % (idx + 1, role, need, arow["kind"]))
        if (aid, role) in seen:
            continue
        seen.add((aid, role))
        cleaned.append((aid, role, int(it.get("sort_order") or idx)))
    conn.execute("DELETE FROM question_assets WHERE question_id=? AND teacher_id=?", (qid, tid))
    for aid, role, so in cleaned:
        conn.execute(
            "INSERT INTO question_assets(teacher_id,question_id,asset_id,role,sort_order,created_at) VALUES(?,?,?,?,?,?)",
            (tid, qid, aid, role, so, now()),
        )
    return len(cleaned)


def _legacy_file_candidates(value):
    """解析旧 image/audio/files 字段里的文件路径，返回候选 basename（空/URL 直接排除）。"""
    v = str(value or "").strip()
    if not v or v.lower().startswith(("data:", "http://", "https://")):
        return []
    base = os.path.basename(v.split("?")[0].strip())
    return [base] if base else []


def _find_legacy_file(base):
    for d in LEGACY_SEARCH_DIRS:
        fp = os.path.join(d, base)
        if os.path.isfile(fp):
            return fp
    return None


def migrate_legacy_media(conn, tid):
    """把 questions 旧 image/audio/files JSON 字段迁移为 assets + question_assets（幂等）。

    映射：image → stem_image、audio → stem_audio、files 数组逐项 → attachment。
    返回 {"migrated": 新建关联数, "skipped": 跳过数}（跳过 = 无值/文件缺失/类型不支持/已有关联）。
    """
    migrated = skipped = 0
    rows = conn.execute(
        "SELECT id, image, audio, files_json FROM questions WHERE teacher_id=?", (tid,)
    ).fetchall()
    for q in rows:
        qid = q["id"]
        legacy = [("stem_image", q["image"]), ("stem_audio", q["audio"])]
        try:
            files = json.loads(q["files_json"] or "[]")
        except Exception:
            files = []
        if isinstance(files, list):
            legacy.extend(("attachment", f) for f in files)
        for role, value in legacy:
            bases = _legacy_file_candidates(value)
            fp = _find_legacy_file(bases[0]) if bases else None
            if not fp:
                skipped += 1
                continue
            try:
                with open(fp, "rb") as f:
                    raw = f.read()
                asset = media_store.save_asset(conn, tid, bases[0], "", raw)
            except Exception:
                skipped += 1
                continue
            exists = conn.execute(
                "SELECT 1 FROM question_assets WHERE question_id=? AND asset_id=? AND role=?",
                (qid, asset["id"], role),
            ).fetchone()
            if exists:
                skipped += 1
                continue
            conn.execute(
                "INSERT INTO question_assets(teacher_id,question_id,asset_id,role,sort_order,created_at) VALUES(?,?,?,?,0,?)",
                (tid, qid, asset["id"], role, now()),
            )
            migrated += 1
    conn.commit()
    return {"migrated": migrated, "skipped": skipped}


def run_startup_media_migration():
    """启动初始化后对所有教师自动跑一次旧媒体字段迁移（幂等，失败不阻塞启动）。"""
    try:
        conn = db()
    except Exception as e:
        print("旧媒体字段迁移跳过：数据库连接失败 %s" % e)
        return
    try:
        for t in conn.execute("SELECT id FROM teachers").fetchall():
            r = migrate_legacy_media(conn, t["id"])
            if r["migrated"] or r["skipped"]:
                print("教师 %s 旧媒体字段迁移：新建关联 %d，跳过 %d" % (t["id"], r["migrated"], r["skipped"]))
    except Exception as e:
        print("旧媒体字段迁移失败：%s" % e)
    finally:
        conn.close()


def format_options(options):
    """CSV 选项列：dict/list 统一序列化为「A. xxx | B. xxx」。"""
    if isinstance(options, dict):
        pairs = [(str(k), "" if v is None else str(v)) for k, v in options.items()]
    elif isinstance(options, list):
        pairs = [(chr(ord("A") + i) if i < 26 else "O%d" % (i + 1), "" if v is None else str(v))
                 for i, v in enumerate(options)]
    else:
        return str(options or "")
    return " | ".join("%s. %s" % (k, v) for k, v in pairs if v.strip())


def material_to_dict(row):
    cols = row.keys()
    def g(k, default=""):
        return row[k] if k in cols else default
    kind = g("kind") or doc_tools.kind_of(row["name"], row["mime"])
    return {
        "id": row["id"], "name": row["name"], "url": "/files/" + row["stored_name"],
        "mime": row["mime"], "size": row["size"], "grade": row["grade"],
        "category": row["category"], "note": row["note"], "created_at": row["created_at"],
        "kind": kind,
        "student_name": g("student_name"),
        "homework_status": g("homework_status"),
        "score": g("score"),
        "feedback": g("feedback"),
        "graded_at": g("graded_at"),
        "updated_at": g("updated_at"),
        "open_to_students": bool(int(g("open_to_students", 1) or 0)),
        "previewable": doc_tools.ext_of(row["name"]) in doc_tools.PREVIEWABLE_EXTS,
        "ocrable": doc_tools.ext_of(row["name"]) in doc_tools.IMAGE_EXTS or doc_tools.ext_of(row["name"]) == ".pdf",
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "NancyQuestionBank/1.0"

    def log_message(self, fmt, *args):
        pass

    # ---------- helpers ----------
    def send_json(self, status, obj, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def send_error_json(self, status, message):
        self.send_json(status, {"ok": False, "error": message})

    def send_binary(self, body, ctype, filename):
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Disposition", "attachment; filename*=UTF-8''" + quote(filename))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY:
            raise ValueError("请求内容过大")
        raw = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(raw.decode("utf-8") or "{}")
        except Exception:
            raise ValueError("请求格式不是合法 JSON")

    def cookie_token(self):
        raw = self.headers.get("Cookie") or ""
        try:
            cookie = SimpleCookie()
            cookie.load(raw)
            morsel = cookie.get("session_token")
            return morsel.value if morsel else ""
        except Exception:
            return ""

    def current_teacher(self, conn):
        if AUTO_ADMIN:
            row = conn.execute("SELECT * FROM teachers WHERE is_admin=1 ORDER BY id LIMIT 1").fetchone()
            if not row:
                row = conn.execute("SELECT * FROM teachers WHERE username='nancy'").fetchone()
            return row
        token = self.cookie_token()
        if not token:
            return None
        row = conn.execute(
            """SELECT t.* FROM sessions s JOIN teachers t ON t.id=s.teacher_id
               WHERE s.token=? AND s.expires_at>?""",
            (token, int(time.time())),
        ).fetchone()
        return row

    def require_teacher(self, conn):
        teacher = self.current_teacher(conn)
        if not teacher:
            self.send_error_json(401, "请先以教师账号登录")
            return None
        return teacher

    def set_session_cookie(self, token):
        max_age = SESSION_DAYS * 86400
        return {
            "Set-Cookie": "session_token=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=%d" % (token, max_age)
        }

    def new_session(self, conn, teacher_id):
        token = secrets.token_urlsafe(32)
        conn.execute(
            "INSERT INTO sessions(token,teacher_id,created_at,expires_at) VALUES(?,?,?,?)",
            (token, teacher_id, now(), int(time.time()) + SESSION_DAYS * 86400),
        )
        return token

    def serve_static(self, path):
        rel = unquote(path)
        if rel in ("/", "", "/index.html"):
            filename = HTML_FILE
        elif rel in ("/student", "/student/"):
            filename = os.path.join(APP_DIR, "student.html")
        elif rel in ("/course", "/course/"):
            filename = os.path.join(APP_DIR, "course.html")
        elif rel in ("/teach", "/teach/"):
            filename = os.path.join(APP_DIR, "teach.html")
        elif rel.startswith("/api/"):
            self.send_error_json(404, "接口不存在")
            return
        elif rel.startswith("/files/"):
            filename = os.path.join(UPLOAD_DIR, os.path.basename(rel))
        elif rel.startswith("/vendor/"):
            filename = os.path.join(APP_DIR, "vendor", os.path.basename(rel))
        else:
            base = os.path.basename(rel)
            filename = os.path.join(APP_DIR, base)
        if not os.path.isfile(filename):
            if rel in ("/student", "/student/"):
                self.send_error_json(404, "学生答题页尚未创建（student.html 不存在）")
            elif rel in ("/course", "/course/"):
                self.send_error_json(404, "学生自主学习页尚未创建（course.html 不存在）")
            elif rel in ("/teach", "/teach/"):
                self.send_error_json(404, "上课讲台页尚未创建（teach.html 不存在）")
            else:
                self.send_error_json(404, "页面不存在")
            return
        with open(filename, "rb") as f:
            body = f.read()
        if filename.endswith((".html", ".htm")):
            ctype = "text/html; charset=utf-8"
        else:
            ctype = mimetypes.guess_type(filename)[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    # ---------- routes ----------
    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if not path.startswith("/api/"):
            self.serve_static(path)
            return
        conn = db()
        try:
            # 学生免登录：口令查询作业（置于教师鉴权之前，口令即凭证）
            m_answer = re.match(r"^/api/answer/([A-Za-z0-9]+)$", path)
            if m_answer:
                code = m_answer.group(1).upper()
                arow = conn.execute("SELECT * FROM assignments WHERE code=?", (code,)).fetchone()
                if not arow:
                    self.send_error_json(404, "作业不存在或口令有误")
                    return
                if arow["status"] != "open":
                    self.send_error_json(400, "该作业已关闭，无法查看")
                    return
                try:
                    ids = json.loads(arow["question_ids_json"] or "[]")
                except Exception:
                    ids = []
                self.send_json(200, {"ok": True, "title": arow["title"],
                                     "question_count": len(ids) if isinstance(ids, list) else 0,
                                     "deadline": arow["deadline"] or "",
                                     "expired": deadline_expired(arow["deadline"])})
                return
            if path == "/api/assets/file":
                # 媒体文件流：登录教师按归属放行；无会话时凭「有效作业口令」只读放行
                # 作业内媒体（学生端 /student 听力音频场景，AUTO_ADMIN=0 公网部署必需）
                qsp = parse_qs(parsed.query)
                aid = int(qsp.get("id", [0])[0] or 0)
                arow = None
                teacher0 = self.current_teacher(conn)
                if teacher0:
                    arow = conn.execute(
                        "SELECT * FROM assets WHERE teacher_id=? AND id=?", (teacher0["id"], aid)
                    ).fetchone()
                else:
                    code0 = str(qsp.get("code", [""])[0] or "").strip()
                    if code0:
                        ass0 = conn.execute(
                            "SELECT * FROM assignments WHERE code=? AND status='open'", (code0,)
                        ).fetchone()
                        if ass0:
                            try:
                                qids0 = json.loads(ass0["question_ids_json"] or "[]")
                            except Exception:
                                qids0 = []
                            if qids0:
                                marks0 = ",".join("?" for _ in qids0)
                                irows0 = conn.execute(
                                    "SELECT id FROM questions WHERE teacher_id=? AND client_id IN (%s)" % marks0,
                                    [ass0["teacher_id"]] + qids0,
                                ).fetchall()
                                iid0 = [r["id"] for r in irows0]
                                if iid0:
                                    marks1 = ",".join("?" for _ in iid0)
                                    arow = conn.execute(
                                        "SELECT * FROM assets WHERE id=? AND EXISTS ("
                                        "SELECT 1 FROM question_assets qa WHERE qa.asset_id=assets.id "
                                        "AND qa.question_id IN (%s))" % marks1,
                                        [aid] + iid0,
                                    ).fetchone()
                if not arow:
                    self.send_error_json(404, "媒体资产不存在或无权访问")
                    return
                fp = media_store.local_abs_path(arow)
                if not os.path.isfile(fp):
                    self.send_error_json(404, "媒体文件不存在")
                    return
                conn.execute("UPDATE assets SET last_access_at=? WHERE id=?", (now(), aid))
                conn.commit()
                with open(fp, "rb") as f:
                    body = f.read()
                ctype = arow["mime_type"] or "application/octet-stream"
                total = len(body)
                m = re.match(r"^bytes=(\d*)-(\d*)$", str(self.headers.get("Range") or "").strip())
                if m:
                    start = int(m.group(1)) if m.group(1) else 0
                    end = int(m.group(2)) if m.group(2) else total - 1
                    if start < total and start <= end:
                        end = min(end, total - 1)
                        chunk = body[start:end + 1]
                        self.send_response(206)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, total))
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Length", str(len(chunk)))
                        self.send_header("Cache-Control", "no-store")
                        self.end_headers()
                        self.wfile.write(chunk)
                        return
                # 无 Range 或区间不合法时返回 200 全量
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(total))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            # ---------- 学生免登录：自主学习播放器（只读 + 写自己的进度） ----------
            if path == "/api/course/list":
                # 学生端只展示教师开放（open_to_students=1）的资料；papers 不受限
                mrows = conn.execute(
                    "SELECT * FROM materials WHERE open_to_students=1 ORDER BY created_at DESC, id DESC"
                ).fetchall()
                docs = []
                for r in mrows:
                    if doc_tools.ext_of(r["name"]) not in COURSE_DOC_EXTS:
                        continue
                    docs.append({
                        "id": r["id"], "name": r["name"],
                        "kind": doc_tools.kind_of(r["name"], r["mime"]),
                        "size": int(r["size"] or 0),
                        "updated_at": r["updated_at"] or r["created_at"],
                    })
                brows = conn.execute(
                    "SELECT * FROM paper_bundles ORDER BY updated_at DESC, id DESC"
                ).fetchall()
                papers = []
                for b in brows:
                    cnt = conn.execute(
                        "SELECT COUNT(*) FROM paper_items WHERE bundle_id=?", (b["id"],)
                    ).fetchone()[0]
                    papers.append({
                        "id": b["id"], "title": b["title"],
                        "question_count": int(cnt or 0),
                        "updated_at": b["updated_at"] or b["created_at"],
                    })
                self.send_json(200, {"ok": True, "docs": docs, "papers": papers})
                return
            if path == "/api/course/doc":
                mid = int(parse_qs(parsed.query).get("id", [0])[0] or 0)
                row = course_doc_row(conn, mid)
                if not row:
                    self.send_error_json(404, "资料不存在")
                    return
                if doc_tools.ext_of(row["name"]) not in COURSE_DOC_EXTS:
                    self.send_error_json(400, "该资料格式不支持自主学习播放")
                    return
                self.send_json(200, course_doc_payload(row))
                return
            if path == "/api/course/paper":
                bid = int(parse_qs(parsed.query).get("id", [0])[0] or 0)
                bundle = conn.execute("SELECT * FROM paper_bundles WHERE id=?", (bid,)).fetchone()
                if not bundle:
                    self.send_error_json(404, "组卷方案不存在")
                    return
                self.send_json(200, course_paper_payload(conn, bundle))
                return
            if path == "/api/course/progress":
                q = parse_qs(parsed.query)
                kind = str(q.get("kind", [""])[0] or "").strip()
                ref_id = int(q.get("ref_id", ["0"])[0] or 0)
                grade = str(q.get("grade", [""])[0] or "").strip()[:64]
                name = str(q.get("name", [""])[0] or "").strip()[:128]
                if kind not in ("doc", "paper") or ref_id <= 0 or not name:
                    self.send_error_json(400, "参数不完整：需要 kind(doc/paper)、ref_id、name")
                    return
                row = conn.execute(
                    "SELECT pos, updated_at FROM course_progress WHERE kind=? AND ref_id=? AND grade=? AND student_name=?",
                    (kind, ref_id, grade, name),
                ).fetchone()
                self.send_json(200, {
                    "ok": True,
                    "pos": row["pos"] if row else "0",
                    "updated_at": row["updated_at"] if row else "",
                })
                return

            if path == "/api/me":
                teacher = self.require_teacher(conn)
                if not teacher:
                    return
                qn = conn.execute("SELECT COUNT(*) FROM questions WHERE teacher_id=?", (teacher["id"],)).fetchone()[0]
                sn = conn.execute("SELECT COUNT(*) FROM students WHERE teacher_id=?", (teacher["id"],)).fetchone()[0]
                me = public_teacher(teacher)
                me["question_count"] = qn
                me["student_count"] = sn
                self.send_json(200, {"ok": True, "user": me, "auto_admin": AUTO_ADMIN})
                return
            teacher = self.require_teacher(conn)
            if not teacher:
                return
            tid = teacher["id"]
            if path == "/api/questions":
                rows = conn.execute("SELECT * FROM questions WHERE teacher_id=? ORDER BY created_at DESC", (tid,)).fetchall()
                meta = load_question_meta(conn, tid)
                amap = load_question_assets_map(conn, tid)
                out = []
                for r in rows:
                    d = question_to_dict(r)
                    m = meta.get(r["id"], {})
                    d["grades"] = m.get("grades", [])
                    d["regions"] = m.get("regions", [])
                    d["textbook"] = m.get("textbook")
                    d["assets"] = amap.get(r["id"], [])
                    out.append(d)
                self.send_json(200, {"ok": True, "questions": out})
            elif path == "/api/export/questions":
                # 题库 CSV 导出（UTF-8 with BOM，Excel 直开不乱码）
                rows = conn.execute("SELECT * FROM questions WHERE teacher_id=? ORDER BY id", (tid,)).fetchall()
                meta = load_question_meta(conn, tid)
                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow(["ID", "题型", "分类", "难度", "学段", "年级", "地区", "教材", "单元",
                                 "知识点", "来源", "题干", "选项", "答案", "解析", "创建时间"])
                for r in rows:
                    m = meta.get(r["id"], {})
                    grades = "、".join(g["name"] for g in m.get("grades", []) if g.get("name")) or r["grade"]
                    regions = "、".join(str(x) for x in m.get("regions", []))
                    tb = m.get("textbook") or {}
                    unit = " ".join(x for x in (str(tb.get("unit_no") or ""), str(tb.get("unit_name") or ""),
                                                str(tb.get("page_no") or "")) if x)
                    try:
                        tags = json.loads(r["tags_json"] or "[]")
                    except Exception:
                        tags = []
                    writer.writerow([
                        r["client_id"], r["qtype"], r["category"], r["difficulty"], r["stage"],
                        grades, regions, str(tb.get("name") or ""), unit,
                        "、".join(str(t) for t in tags if str(t).strip()),
                        r["source"], r["stem"], format_options(question_to_dict(r)["options"]),
                        r["answer"], r["analysis"], r["created_at"],
                    ])
                body = ("\ufeff" + buf.getvalue()).encode("utf-8")
                fname = "questions_%s.csv" % time.strftime("%Y%m%d")
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="%s"' % fname)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/regions":
                regs = [r["name"] for r in conn.execute(
                    "SELECT name FROM regions WHERE teacher_id=? ORDER BY sort_order, id", (tid,)
                ).fetchall()]
                books = [r["name"] for r in conn.execute(
                    "SELECT name FROM textbooks WHERE teacher_id=? ORDER BY id", (tid,)
                ).fetchall()]
                self.send_json(200, {"ok": True, "regions": regs, "textbooks": books})
            elif path == "/api/papers":
                bundles = conn.execute(
                    "SELECT * FROM paper_bundles WHERE teacher_id=? ORDER BY updated_at DESC, id DESC", (tid,)
                ).fetchall()
                out = []
                for b in bundles:
                    items = conn.execute(
                        """SELECT pi.order_no, pi.score, pi.note, q.client_id, q.stem, q.qtype
                           FROM paper_items pi JOIN questions q ON q.id=pi.question_id
                           WHERE pi.bundle_id=? ORDER BY pi.order_no, pi.id""",
                        (b["id"],),
                    ).fetchall()
                    out.append({
                        "id": b["id"], "title": b["title"], "description": b["description"] or "",
                        "created_at": b["created_at"], "updated_at": b["updated_at"],
                        "item_count": len(items),
                        "total_score": round(sum(float(i["score"] or 0) for i in items), 1),
                        "items": [
                            {"id": i["client_id"], "stem": i["stem"], "qtype": i["qtype"],
                             "order_no": i["order_no"], "score": float(i["score"] or 0), "note": i["note"] or ""}
                            for i in items
                        ],
                    })
                self.send_json(200, {"ok": True, "papers": out})
            elif path == "/api/students":
                rows = conn.execute("SELECT * FROM students WHERE teacher_id=? ORDER BY created_at DESC", (tid,)).fetchall()
                self.send_json(200, {"ok": True, "students": [dict(r) for r in rows]})
            elif path == "/api/records":
                q = parse_qs(parsed.query)
                student_id = int(q.get("student_id", [0])[0] or 0)
                if student_id:
                    rows = conn.execute(
                        """SELECT r.*, s.name AS student_name FROM open_records r
                           JOIN students s ON s.id=r.student_id
                           WHERE r.teacher_id=? AND r.student_id=? ORDER BY r.updated_at DESC""",
                        (tid, student_id),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """SELECT r.*, s.name AS student_name FROM open_records r
                           JOIN students s ON s.id=r.student_id
                           WHERE r.teacher_id=? ORDER BY r.updated_at DESC""",
                        (tid,),
                    ).fetchall()
                self.send_json(200, {"ok": True, "records": [record_to_dict(r, r["student_name"]) for r in rows]})
            elif path == "/api/materials":
                rows = conn.execute("SELECT * FROM materials WHERE teacher_id=? ORDER BY created_at DESC", (tid,)).fetchall()
                self.send_json(200, {"ok": True, "materials": [material_to_dict(r) for r in rows],
                                     "tools": {k: bool(v) for k, v in doc_tools.TOOLS.items()}})
            elif path == "/api/preview":
                mid = int(parse_qs(parsed.query).get("id", [0])[0] or 0)
                row = conn.execute("SELECT * FROM materials WHERE teacher_id=? AND id=?", (tid, mid)).fetchone()
                if not row:
                    self.send_error_json(404, "资料不存在")
                    return
                if doc_tools.ext_of(row["name"]) == ".pdf":
                    # PDF 原文件模式：与 /api/course/doc 的 PDF 分支一致，
                    # 返回 /files/ 原文件 URL（前端用 PDF.js 原版式渲染），不走 pdftotext 文本流
                    self.send_json(200, {"ok": True, "kind": "pdf", "name": row["name"],
                                         "url": "/files/" + row["stored_name"]})
                    return
                fp = os.path.join(UPLOAD_DIR, row["stored_name"])
                info = doc_tools.preview_file(fp, row["name"])
                info["ok"] = True
                info["url"] = "/files/" + row["stored_name"]
                info["name"] = row["name"]
                self.send_json(200, info)
            elif path == "/api/ocr/history":
                rows = conn.execute("SELECT * FROM ocr_records WHERE teacher_id=? ORDER BY created_at DESC, id DESC LIMIT 100", (tid,)).fetchall()
                self.send_json(200, {"ok": True, "records": [
                    {"id": r["id"], "title": r["title"], "text": r["text"],
                     "engine": r["engine"], "created_at": r["created_at"]} for r in rows
                ]})
            elif path == "/api/kp":
                rows = conn.execute(
                    """SELECT k.*, COUNT(qk.question_id) AS question_count
                       FROM knowledge_points k LEFT JOIN question_kp qk ON qk.kp_id=k.id
                       WHERE k.teacher_id=? GROUP BY k.id ORDER BY k.sort_order, k.id""",
                    (tid,),
                ).fetchall()
                points = [{
                    "id": r["id"], "name": r["name"], "parent_id": r["parent_id"],
                    "category": r["category"], "sort_order": r["sort_order"],
                    "question_count": r["question_count"], "created_at": r["created_at"],
                } for r in rows]
                binds = conn.execute(
                    """SELECT q.client_id, k.name FROM question_kp qk
                       JOIN questions q ON q.id=qk.question_id
                       JOIN knowledge_points k ON k.id=qk.kp_id
                       WHERE qk.teacher_id=? ORDER BY q.client_id, k.id""",
                    (tid,),
                ).fetchall()
                mapping = {}
                for b in binds:
                    mapping.setdefault(b["client_id"], []).append(b["name"])
                self.send_json(200, {"ok": True, "points": points, "bindings": mapping})
            elif path == "/api/materials/zip":
                q = parse_qs(parsed.query)
                ids = [int(x) for x in str(q.get("ids", [""])[0]).split(",") if x.strip().isdigit()]
                if ids:
                    marks = ",".join(["?"] * len(ids))
                    rows = conn.execute("SELECT * FROM materials WHERE teacher_id=? AND id IN (%s) ORDER BY id" % marks, [tid] + ids).fetchall()
                else:
                    rows = conn.execute("SELECT * FROM materials WHERE teacher_id=? ORDER BY id", (tid,)).fetchall()
                    grade = str(q.get("grade", [""])[0]).strip()
                    category = str(q.get("category", [""])[0]).strip()
                    student = str(q.get("student", [""])[0]).strip()
                    status = str(q.get("status", [""])[0]).strip()
                    if grade:
                        rows = [r for r in rows if grade in (r["grade"] or "")]
                    if category:
                        rows = [r for r in rows if r["category"] == category]
                    if student:
                        rows = [r for r in rows if student in (r["student_name"] or "")]
                    if status:
                        rows = [r for r in rows if r["homework_status"] == status]
                if not rows:
                    self.send_error_json(404, "没有可打包的资料")
                    return
                buf = io.BytesIO()
                used = set()
                with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
                    for r in rows:
                        fp = os.path.join(UPLOAD_DIR, r["stored_name"])
                        if not os.path.isfile(fp):
                            continue
                        arc = r["name"]
                        if r["student_name"]:
                            arc = "%s_%s" % (r["student_name"], arc)
                        base, ext = os.path.splitext(arc)
                        n = 1
                        while arc in used:
                            arc = "%s(%d)%s" % (base, n, ext)
                            n += 1
                        used.add(arc)
                        zf.write(fp, arcname=arc)
                self.send_binary(buf.getvalue(), "application/zip", "教学资料打包-%s.zip" % now()[:10])
            elif path == "/api/ai/config":
                row = conn.execute("SELECT * FROM ai_settings WHERE id=1").fetchone()
                cfg = {
                    "ok": True,
                    "base_url": row["base_url"] if row else "",
                    "model": row["model"] if row else "",
                    "has_key": bool(row and row["api_key"]),
                    "updated_at": row["updated_at"] if row else "",
                }
                self.send_json(200, cfg)
            elif path == "/api/accounts":
                if not teacher["is_admin"]:
                    self.send_error_json(403, "仅管理员可查看账号")
                    return
                rows = conn.execute("SELECT * FROM teachers ORDER BY id").fetchall()
                self.send_json(200, {"ok": True, "accounts": [account_to_dict(r) for r in rows]})
            elif path == "/api/assignments":
                rows = conn.execute(
                    "SELECT * FROM assignments WHERE teacher_id=? ORDER BY id DESC", (tid,)
                ).fetchall()
                out = []
                for a in rows:
                    st = conn.execute(
                        """SELECT COUNT(*) AS total_cnt,
                                  COALESCE(SUM(CASE WHEN status='已提交' THEN 1 ELSE 0 END),0) AS submitted_cnt,
                                  COALESCE(AVG(CASE WHEN status='已提交' THEN score ELSE NULL END),0) AS avg_score
                           FROM assignment_students WHERE assignment_id=?""",
                        (a["id"],),
                    ).fetchone()
                    d = assignment_to_dict(a)
                    d["submitted_count"] = int(st["submitted_cnt"] or 0)
                    d["total_count"] = int(st["total_cnt"] or 0)
                    d["avg_score"] = round(float(st["avg_score"] or 0), 1)
                    out.append(d)
                self.send_json(200, {"ok": True, "assignments": out})
            elif path == "/api/assignments/detail":
                aid = int(parse_qs(parsed.query).get("id", [0])[0] or 0)
                arow = conn.execute(
                    "SELECT * FROM assignments WHERE id=? AND teacher_id=?", (aid, tid)
                ).fetchone()
                if not arow:
                    self.send_error_json(404, "作业不存在")
                    return
                students = [{
                    "student_name": r["student_name"], "status": r["status"],
                    "score": r["score"], "total": r["total"], "submitted_at": r["submitted_at"],
                } for r in conn.execute(
                    "SELECT * FROM assignment_students WHERE assignment_id=? ORDER BY id", (aid,)
                ).fetchall()]
                agg = {}
                for r in conn.execute(
                    """SELECT question_id, COUNT(*) AS answered,
                              COALESCE(SUM(is_correct),0) AS correct
                       FROM answer_events WHERE assignment_id=? GROUP BY question_id""",
                    (aid,),
                ).fetchall():
                    agg[r["question_id"]] = (int(r["answered"] or 0), int(r["correct"] or 0))
                per_question = []
                for q in load_assignment_question_rows(conn, tid, arow["question_ids_json"]):
                    answered, correct = agg.get(q["id"], (0, 0))
                    per_question.append({
                        "client_id": q["client_id"], "stem": q["stem"], "qtype": q["qtype"],
                        "answered": answered, "correct": correct,
                        "correct_rate": round(correct / answered, 3) if answered else 0,
                    })
                self.send_json(200, {"ok": True, "assignment": assignment_to_dict(arow),
                                     "students": students, "per_question": per_question})
            elif path == "/api/assignments/export":
                # 作业成绩 CSV 导出（UTF-8 with BOM，Excel 直开不乱码）
                # 学生明细 = assignment_students（同 detail 接口），未提交学生也输出；
                # 末尾追加逐题正确率段（answer_events 聚合，同 detail 的 per_question 逻辑）
                aid = int(parse_qs(parsed.query).get("id", [0])[0] or 0)
                arow = conn.execute(
                    "SELECT * FROM assignments WHERE id=? AND teacher_id=?", (aid, tid)
                ).fetchone()
                if not arow:
                    self.send_error_json(404, "作业不存在")
                    return
                buf = io.StringIO()
                writer = csv.writer(buf)
                writer.writerow(["姓名", "状态", "得分", "总分", "正确率", "提交时间"])
                for r in conn.execute(
                    "SELECT * FROM assignment_students WHERE assignment_id=? ORDER BY id", (aid,)
                ).fetchall():
                    submitted = r["status"] == "已提交"
                    score = int(r["score"] or 0) if submitted else 0
                    total = int(r["total"] or 0) if submitted else 0
                    rate = round(score / total, 3) if (submitted and total) else 0
                    writer.writerow([
                        r["student_name"],
                        r["status"] if submitted else "进行中",
                        score, total,
                        "%.1f%%" % (rate * 100),
                        r["submitted_at"] or "",
                    ])
                # 两行空行 + 逐题正确率段
                writer.writerow([])
                writer.writerow([])
                writer.writerow(["逐题正确率"])
                writer.writerow(["题号", "题型", "作答人数", "答对人数", "正确率"])
                agg = {}
                for r in conn.execute(
                    """SELECT question_id, COUNT(*) AS answered,
                              COALESCE(SUM(is_correct),0) AS correct
                       FROM answer_events WHERE assignment_id=? GROUP BY question_id""",
                    (aid,),
                ).fetchall():
                    agg[r["question_id"]] = (int(r["answered"] or 0), int(r["correct"] or 0))
                for q in load_assignment_question_rows(conn, tid, arow["question_ids_json"]):
                    answered, correct = agg.get(q["id"], (0, 0))
                    writer.writerow([
                        q["client_id"], q["qtype"], answered, correct,
                        "%.1f%%" % (rate_of(correct, answered) * 100),
                    ])
                body = ("\ufeff" + buf.getvalue()).encode("utf-8")
                fname = "scores_%d.csv" % aid
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", 'attachment; filename="%s"' % fname)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)
            elif path == "/api/paper-templates":
                rows = conn.execute(
                    "SELECT * FROM paper_templates WHERE teacher_id=? ORDER BY id DESC", (tid,)
                ).fetchall()
                out = []
                for r in rows:
                    try:
                        rules = json.loads(r["rules_json"] or "{}")
                        if not isinstance(rules, dict):
                            rules = {}
                    except Exception:
                        rules = {}
                    out.append({
                        "id": r["id"], "name": r["name"], "stage": r["stage"] or "",
                        "rules": rules, "created_at": r["created_at"],
                    })
                self.send_json(200, {"ok": True, "templates": out})
            elif path == "/api/mastery":
                events = conn.execute(
                    """SELECT question_id, student_name, is_correct FROM answer_events
                       WHERE teacher_id=? AND answer_mode='assignment'""",
                    (tid,),
                ).fetchall()
                # question_id → 知识点名列表（一题可挂多知识点，各计一次）
                kp_map = {}
                for r in conn.execute(
                    """SELECT qk.question_id, k.name FROM question_kp qk
                       JOIN knowledge_points k ON k.id=qk.kp_id WHERE qk.teacher_id=?""",
                    (tid,),
                ).fetchall():
                    kp_map.setdefault(r["question_id"], []).append(r["name"])
                kp_stats = {}
                st_stats = {}
                total_events = 0
                total_correct = 0
                for e in events:
                    ok = int(e["is_correct"] or 0)
                    total_events += 1
                    total_correct += ok
                    names = kp_map.get(e["question_id"]) or ["未标注知识点"]
                    for name in dict.fromkeys(names):
                        s = kp_stats.setdefault(name, {"attempted": 0, "correct": 0})
                        s["attempted"] += 1
                        s["correct"] += ok
                    sname = str(e["student_name"] or "")
                    s = st_stats.setdefault(sname, {"attempted": 0, "correct": 0})
                    s["attempted"] += 1
                    s["correct"] += ok
                def rate(s):
                    return round(s["correct"] / s["attempted"], 3) if s["attempted"] else 0
                kps = [{"name": n, "attempted": s["attempted"], "correct": s["correct"], "rate": rate(s)}
                       for n, s in kp_stats.items()]
                kps.sort(key=lambda x: -x["attempted"])
                students = [{"name": n, "attempted": s["attempted"], "correct": s["correct"], "rate": rate(s)}
                            for n, s in st_stats.items()]
                students.sort(key=lambda x: (x["rate"], x["name"]))
                self.send_json(200, {"ok": True, "kps": kps, "students": students, "summary": {
                    "total_events": total_events,
                    "total_students": len(st_stats),
                    "overall_rate": round(total_correct / total_events, 3) if total_events else 0,
                }})
            elif path == "/api/assignments/grade":
                # 主观题批改：按口令作业取该生全部作答明细（含批注），供老师判分页使用
                q = parse_qs(parsed.query)
                aid = int(q.get("id", [0])[0] or 0)
                student = str(q.get("student", [""])[0]).strip()
                arow = conn.execute(
                    "SELECT * FROM assignments WHERE id=? AND teacher_id=?", (aid, tid)
                ).fetchone()
                if not arow:
                    self.send_error_json(404, "作业不存在")
                    return
                qrows = load_assignment_question_rows(conn, tid, arow["question_ids_json"])
                order = {r["id"]: i for i, r in enumerate(qrows)}
                events = conn.execute(
                    """SELECT e.*, q.client_id, q.qtype, q.stem, q.answer AS correct_answer, q.analysis
                       FROM answer_events e JOIN questions q ON q.id=e.question_id
                       WHERE e.assignment_id=? AND e.student_name=? AND e.teacher_id=?""",
                    (aid, student, tid),
                ).fetchall()
                raw_items = []
                for e in events:
                    my, note = split_answer_snapshot(e["answer_snapshot"])
                    item = {
                        "client_id": e["client_id"], "qtype": e["qtype"], "stem": e["stem"],
                        "my_answer": my, "correct_answer": e["correct_answer"] or "",
                        "analysis": e["analysis"] or "",
                        "time_spent_sec": int(e["time_spent_sec"] or 0),
                        "is_correct": int(e["is_correct"] or 0),
                        "subjective": not is_objective(e["qtype"]),
                        "note": note,
                    }
                    raw_items.append((order.get(e["question_id"], 10 ** 9), e["id"], item))
                raw_items.sort(key=lambda t: (t[0], t[1]))
                self.send_json(200, {"ok": True,
                                     "assignment": {"id": arow["id"], "title": arow["title"]},
                                     "items": [t[2] for t in raw_items]})
            elif path == "/api/report/student":
                name = str(parse_qs(parsed.query).get("name", [""])[0]).strip()
                if not name:
                    self.send_error_json(400, "缺少学生姓名参数 name")
                    return
                events = conn.execute(
                    """SELECT e.question_id, e.assignment_id, e.is_correct, e.answer_snapshot,
                              q.client_id, q.qtype, q.stem, q.answer AS correct_answer, q.analysis
                       FROM answer_events e JOIN questions q ON q.id=e.question_id
                       WHERE e.teacher_id=? AND e.student_name=?""",
                    (tid, name),
                ).fetchall()
                attempted = len(events)
                correct = sum(int(e["is_correct"] or 0) for e in events)
                assignments_count = len({e["assignment_id"] for e in events if e["assignment_id"]})
                # question_id → 知识点名列表（一题多知识点各计一次，未标注归「未标注知识点」）
                kp_map = {}
                for r in conn.execute(
                    """SELECT qk.question_id, k.name FROM question_kp qk
                       JOIN knowledge_points k ON k.id=qk.kp_id WHERE qk.teacher_id=?""",
                    (tid,),
                ).fetchall():
                    kp_map.setdefault(r["question_id"], []).append(r["name"])
                kp_stats = {}
                wrong_map = {}
                for e in events:
                    ok = int(e["is_correct"] or 0)
                    for kp in dict.fromkeys(kp_map.get(e["question_id"]) or ["未标注知识点"]):
                        s = kp_stats.setdefault(kp, {"attempted": 0, "correct": 0})
                        s["attempted"] += 1
                        s["correct"] += ok
                    if not ok:
                        w = wrong_map.setdefault(e["question_id"], {
                            "client_id": e["client_id"], "stem": e["stem"], "qtype": e["qtype"],
                            "correct_answer": e["correct_answer"] or "", "analysis": e["analysis"] or "",
                            "wrong_count": 0, "last_snapshot": "",
                        })
                        w["wrong_count"] += 1
                        w["last_snapshot"] = e["answer_snapshot"] or ""
                wrong = []
                for w in wrong_map.values():
                    my, _note = split_answer_snapshot(w["last_snapshot"])
                    wrong.append({
                        "client_id": w["client_id"], "stem": w["stem"], "qtype": w["qtype"],
                        "my_answer": my, "correct_answer": w["correct_answer"],
                        "analysis": w["analysis"], "wrong_count": w["wrong_count"],
                        "attr": classify_wrong_attr(w["qtype"], my, w["correct_answer"]),
                    })
                wrong.sort(key=lambda x: -x["wrong_count"])
                kps = [{"name": n, "attempted": s["attempted"], "correct": s["correct"],
                        "rate": rate_of(s["correct"], s["attempted"])} for n, s in kp_stats.items()]
                kps.sort(key=lambda x: -x["attempted"])
                assignments = [{
                    "id": r["id"], "title": r["title"], "score": int(r["score"] or 0),
                    "total": int(r["total"] or 0),
                    "rate": rate_of(int(r["score"] or 0), int(r["total"] or 0)),
                    "submitted_at": r["submitted_at"] or "",
                } for r in conn.execute(
                    """SELECT a.id, a.title, s.score, s.total, s.submitted_at
                       FROM assignment_students s JOIN assignments a ON a.id=s.assignment_id
                       WHERE s.teacher_id=? AND s.student_name=? ORDER BY a.id""",
                    (tid, name),
                ).fetchall()]
                self.send_json(200, {"ok": True, "summary": {
                    "attempted": attempted, "correct": correct,
                    "rate": rate_of(correct, attempted), "assignments_count": assignments_count,
                }, "kps": kps, "wrong": wrong, "assignments": assignments})
            elif path == "/api/report/class":
                events = conn.execute(
                    """SELECT assignment_id, student_name, question_id, is_correct
                       FROM answer_events WHERE teacher_id=?""",
                    (tid,),
                ).fetchall()
                kp_map = {}
                for r in conn.execute(
                    """SELECT qk.question_id, k.name FROM question_kp qk
                       JOIN knowledge_points k ON k.id=qk.kp_id WHERE qk.teacher_id=?""",
                    (tid,),
                ).fetchall():
                    kp_map.setdefault(r["question_id"], []).append(r["name"])
                kp_stats, st_stats, asg_stats = {}, {}, {}
                for e in events:
                    ok = int(e["is_correct"] or 0)
                    for kp in dict.fromkeys(kp_map.get(e["question_id"]) or ["未标注知识点"]):
                        s = kp_stats.setdefault(kp, {"attempted": 0, "correct": 0})
                        s["attempted"] += 1
                        s["correct"] += ok
                    s = st_stats.setdefault(str(e["student_name"] or ""), {"attempted": 0, "correct": 0})
                    s["attempted"] += 1
                    s["correct"] += ok
                    if e["assignment_id"]:
                        a = asg_stats.setdefault(int(e["assignment_id"]), {"attempted": 0, "correct": 0})
                        a["attempted"] += 1
                        a["correct"] += ok
                titles = {r["id"]: r["title"] for r in conn.execute(
                    "SELECT id, title FROM assignments WHERE teacher_id=?", (tid,)
                ).fetchall()}
                sub_stats = {}
                for r in conn.execute(
                    """SELECT assignment_id, COUNT(*) AS submitted_cnt, AVG(score) AS avg_score
                       FROM assignment_students WHERE teacher_id=? AND status='已提交'
                       GROUP BY assignment_id""",
                    (tid,),
                ).fetchall():
                    sub_stats[int(r["assignment_id"])] = (int(r["submitted_cnt"] or 0), float(r["avg_score"] or 0))
                assignments = []
                for aid_c in sorted(asg_stats):
                    st = asg_stats[aid_c]
                    sub, avg = sub_stats.get(aid_c, (0, 0.0))
                    assignments.append({
                        "id": aid_c, "title": titles.get(aid_c, ""),
                        "avg": round(avg, 2), "submitted": sub,
                        "rate": rate_of(st["correct"], st["attempted"]),
                    })
                kps = [{"name": n, "attempted": s["attempted"], "correct": s["correct"],
                        "rate": rate_of(s["correct"], s["attempted"])} for n, s in kp_stats.items()]
                kps.sort(key=lambda x: -x["attempted"])
                students = [{"name": n, "attempted": s["attempted"], "correct": s["correct"],
                             "rate": rate_of(s["correct"], s["attempted"])} for n, s in st_stats.items()]
                students.sort(key=lambda x: (x["rate"], x["name"]))
                self.send_json(200, {"ok": True, "assignments": assignments, "kps": kps, "students": students})
            elif path == "/api/course/progress/overview":
                # 教师端自主学习进度总览：doc→materials.name、paper→paper_bundles.title，
                # 按 ref_id 分组（同教材内 updated_at 倒序），pos 原样字符串返回
                rows = conn.execute(
                    """SELECT cp.kind, cp.ref_id, cp.grade, cp.student_name, cp.pos, cp.updated_at,
                              CASE WHEN cp.kind='doc' THEN m.name ELSE pb.title END AS title
                       FROM course_progress cp
                       LEFT JOIN materials m ON cp.kind='doc' AND m.id=cp.ref_id
                       LEFT JOIN paper_bundles pb ON cp.kind='paper' AND pb.id=cp.ref_id
                       WHERE cp.teacher_id=?
                       ORDER BY cp.ref_id, cp.updated_at DESC, cp.id DESC""",
                    (tid,),
                ).fetchall()
                items = [{
                    "kind": r["kind"], "ref_id": r["ref_id"], "title": str(r["title"] or ""),
                    "grade": r["grade"], "student_name": r["student_name"],
                    "pos": str(r["pos"] or "0"), "updated_at": r["updated_at"],
                } for r in rows]
                self.send_json(200, {"ok": True, "items": items, "summary": {
                    "students": len({r["student_name"] for r in rows}),
                    "materials": len({(r["kind"], int(r["ref_id"])) for r in rows}),
                    "records": len(rows),
                }})
            else:
                self.send_error_json(404, "接口不存在")
        except Exception as e:
            self.send_error_json(500, "读取失败：%s" % e)
        finally:
            conn.close()

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        conn = db()
        try:
            data = self.read_json()
            # 学生免登录：保存自主学习进度（唯一键 upsert，只写自己的进度）
            if path == "/api/course/progress":
                kind = str(data.get("kind") or "").strip()
                ref_id = int(data.get("ref_id") or 0)
                grade = str(data.get("grade") or "").strip()[:64]
                name = str(data.get("name") or "").strip()[:128]
                pos = str(data.get("pos") if data.get("pos") is not None else "0").strip()[:64] or "0"
                if kind not in ("doc", "paper") or ref_id <= 0 or not name:
                    self.send_error_json(400, "参数不完整：需要 kind(doc/paper)、ref_id、name")
                    return
                tid0 = course_progress_teacher_id(conn, kind, ref_id)
                if not tid0:
                    self.send_error_json(404, "进度目标（资料/组卷方案）不存在")
                    return
                conn.execute(
                    """INSERT INTO course_progress(teacher_id,kind,ref_id,grade,student_name,pos,updated_at)
                       VALUES(?,?,?,?,?,?,?)
                       ON DUPLICATE KEY UPDATE teacher_id=VALUES(teacher_id), pos=VALUES(pos), updated_at=VALUES(updated_at)""",
                    (tid0, kind, ref_id, grade, name, pos, now()),
                )
                conn.commit()
                self.send_json(200, {"ok": True, "kind": kind, "ref_id": ref_id,
                                     "grade": grade, "name": name, "pos": pos})
                return
            # 学生免登录：开始作答（口令即凭证，置于教师鉴权之前）
            m_start = re.match(r"^/api/answer/([A-Za-z0-9]+)/start$", path)
            if m_start:
                code = m_start.group(1).upper()
                name = str(data.get("name") or "").strip()[:128]
                if not name:
                    self.send_error_json(400, "请填写姓名")
                    return
                arow = conn.execute("SELECT * FROM assignments WHERE code=?", (code,)).fetchone()
                if not arow:
                    self.send_error_json(404, "作业不存在或口令有误")
                    return
                if arow["status"] != "open":
                    self.send_error_json(400, "该作业已关闭，无法作答")
                    return
                aid, atid = arow["id"], arow["teacher_id"]
                srow = conn.execute(
                    "SELECT id FROM assignment_students WHERE assignment_id=? AND student_name=?",
                    (aid, name),
                ).fetchone()
                # 截止规则：过期后仅允许「已开始过」的学生继续作答，新学生拒绝进入
                if not srow and deadline_expired(arow["deadline"]):
                    self.send_error_json(400, "作业已过截止时间，无法作答")
                    return
                if srow:
                    # 同名重进：回到进行中，可继续作答 / 重新提交（旧明细在提交时覆盖）
                    conn.execute(
                        "UPDATE assignment_students SET status='进行中',score=0,total=0,submitted_at='',started_at=? WHERE id=?",
                        (now(), srow["id"]),
                    )
                else:
                    conn.execute(
                        "INSERT INTO assignment_students(teacher_id,assignment_id,student_name,status,started_at) VALUES(?,?,?,'进行中',?)",
                        (atid, aid, name, now()),
                    )
                conn.commit()
                amap = load_question_assets_map(conn, atid)
                questions = []
                for q in load_assignment_question_rows(conn, atid, arow["question_ids_json"]):
                    try:
                        opts = json.loads(q["options_json"] or "[]")
                    except Exception:
                        opts = []
                    if not isinstance(opts, list):
                        opts = []
                    # 公开形状：绝不返回 answer / analysis / level
                    questions.append({
                        "id": q["client_id"], "qtype": q["qtype"], "stem": q["stem"],
                        "options": opts,
                        "assets": [{"role": a["role"], "url": a["url"]} for a in amap.get(q["id"], [])],
                    })
                self.send_json(200, {"ok": True, "title": arow["title"], "name": name,
                                     "questions": questions})
                return
            # 学生免登录：提交作业
            m_submit = re.match(r"^/api/answer/([A-Za-z0-9]+)/submit$", path)
            if m_submit:
                code = m_submit.group(1).upper()
                name = str(data.get("name") or "").strip()[:128]
                if not name:
                    self.send_error_json(400, "请填写姓名")
                    return
                arow = conn.execute("SELECT * FROM assignments WHERE code=?", (code,)).fetchone()
                if not arow:
                    self.send_error_json(404, "作业不存在或口令有误")
                    return
                if arow["status"] != "open":
                    self.send_error_json(400, "该作业已关闭，无法提交")
                    return
                # 截止规则：过期即截止，即使截止前已开始也统一拒绝（保证公平）
                if deadline_expired(arow["deadline"]):
                    self.send_error_json(400, "作业已过截止时间，无法提交")
                    return
                aid, atid = arow["id"], arow["teacher_id"]
                raw_answers = data.get("answers") if isinstance(data.get("answers"), list) else []
                answers_map = {}
                for it in raw_answers:
                    if isinstance(it, dict) and str(it.get("id") or "").strip():
                        answers_map[str(it.get("id")).strip()] = it
                qrows = load_assignment_question_rows(conn, atid, arow["question_ids_json"])
                stamp = now()
                events, results = [], []
                score = 0
                for q in qrows:
                    it = answers_map.get(q["client_id"], {})
                    raw = str(it.get("answer") or "")
                    try:
                        tsec = max(0, int(it.get("time_spent_sec") or 0))
                    except Exception:
                        tsec = 0
                    objective = is_objective(q["qtype"])
                    if objective:
                        ok = 1 if (normalize_answer(raw) and
                                   normalize_answer(raw) == normalize_answer(q["answer"])) else 0
                        snapshot = raw
                    else:
                        # 主观题：不计入客观分，答案存快照并标「待批改」
                        ok = 0
                        snapshot = (raw + "\n【主观题·待老师批改】").strip()
                    if ok:
                        score += 1
                    item = {
                        "id": q["client_id"], "is_correct": bool(ok),
                        "correct_answer": q["answer"], "analysis": q["analysis"],
                        "your_answer": raw,
                    }
                    if not objective:
                        item["note"] = SUBJECTIVE_NOTE
                    results.append(item)
                    events.append((atid, aid, name, q["id"], ok, snapshot[:60000], tsec, "assignment", stamp))
                total = len(qrows)
                # 重复提交：先删该生该作业旧明细再插入，覆盖更新
                conn.execute("DELETE FROM answer_events WHERE assignment_id=? AND student_name=?", (aid, name))
                if events:
                    conn.executemany(
                        """INSERT INTO answer_events(teacher_id,assignment_id,student_name,question_id,
                           is_correct,answer_snapshot,time_spent_sec,answer_mode,created_at)
                           VALUES(?,?,?,?,?,?,?,?,?)""",
                        events,
                    )
                srow = conn.execute(
                    "SELECT id FROM assignment_students WHERE assignment_id=? AND student_name=?",
                    (aid, name),
                ).fetchone()
                if srow:
                    conn.execute(
                        "UPDATE assignment_students SET status='已提交',score=?,total=?,submitted_at=?,"
                        "started_at=CASE WHEN started_at='' THEN ? ELSE started_at END WHERE id=?",
                        (score, total, stamp, stamp, srow["id"]),
                    )
                else:
                    conn.execute(
                        "INSERT INTO assignment_students(teacher_id,assignment_id,student_name,status,score,total,started_at,submitted_at) "
                        "VALUES(?,?,?,'已提交',?,?,?,?)",
                        (atid, aid, name, score, total, stamp, stamp),
                    )
                conn.commit()
                self.send_json(200, {"ok": True, "score": score, "total": total,
                                     "total_questions": total, "results": results})
                return
            if path == "/api/register":
                self.send_error_json(403, "注册已关闭，请联系管理员开通账号")
                return
            if path == "/api/login":
                if AUTO_ADMIN:
                    teacher = self.current_teacher(conn)
                    self.send_json(200, {"ok": True, "user": public_teacher(teacher), "auto_admin": True})
                    return
                username = str(data.get("username") or "").strip().lower()
                password = str(data.get("password") or "")
                teacher = conn.execute("SELECT * FROM teachers WHERE username=?", (username,)).fetchone()
                if not teacher or not hmac.compare_digest(hash_password(password, teacher["salt"]), teacher["password_hash"]):
                    self.send_error_json(401, "账号或密码不正确")
                    return
                conn.execute("UPDATE teachers SET last_login_at=?, login_count=login_count+1 WHERE id=?", (now(), teacher["id"]))
                token = self.new_session(conn, teacher["id"])
                conn.commit()
                teacher = conn.execute("SELECT * FROM teachers WHERE id=?", (teacher["id"],)).fetchone()
                self.send_json(200, {"ok": True, "user": public_teacher(teacher)}, self.set_session_cookie(token))
                return
            if path == "/api/logout":
                if AUTO_ADMIN:
                    self.send_json(200, {"ok": True, "auto_admin": True})
                    return
                token = self.cookie_token()
                if token:
                    conn.execute("DELETE FROM sessions WHERE token=?", (token,))
                    conn.commit()
                self.send_json(200, {"ok": True}, {"Set-Cookie": "session_token=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"})
                return
            teacher = self.require_teacher(conn)
            if not teacher:
                return
            tid = teacher["id"]

            if path == "/api/profile":
                fields = ["display_name", "subject", "note"]
                updates = []
                values = []
                for f in fields:
                    if f in data:
                        updates.append("%s=?" % f)
                        values.append(str(data.get(f) or ""))
                if updates:
                    values.append(tid)
                    conn.execute("UPDATE teachers SET %s WHERE id=?" % ",".join(updates), values)
                    conn.commit()
                row = conn.execute("SELECT * FROM teachers WHERE id=?", (tid,)).fetchone()
                self.send_json(200, {"ok": True, "user": public_teacher(row)})
                return

            if path == "/api/accounts":
                if not teacher["is_admin"]:
                    self.send_error_json(403, "仅管理员可管理账号")
                    return
                username = str(data.get("username") or "").strip().lower()
                password = str(data.get("password") or "")
                display_name = str(data.get("display_name") or "").strip() or username
                if len(username) < 3 or len(username) > 32:
                    self.send_error_json(400, "账号需 3–32 个字符")
                    return
                if len(password) < 6:
                    self.send_error_json(400, "密码至少 6 位")
                    return
                if conn.execute("SELECT 1 FROM teachers WHERE username=?", (username,)).fetchone():
                    self.send_error_json(409, "该账号已存在")
                    return
                salt = secrets.token_hex(16)
                conn.execute(
                    """INSERT INTO teachers(username,password_hash,salt,display_name,school,subject,note,is_admin,created_at,last_login_at,login_count)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (username, hash_password(password, salt), salt, display_name, "", "英语", "", 0, now(), "", 0),
                )
                conn.commit()
                rows = conn.execute("SELECT * FROM teachers ORDER BY id").fetchall()
                self.send_json(200, {"ok": True, "accounts": [account_to_dict(r) for r in rows]})
                return

            if path == "/api/active-student":
                sid = int(data.get("student_id") or 0)
                if sid:
                    owner = conn.execute("SELECT id FROM students WHERE id=? AND teacher_id=?", (sid, tid)).fetchone()
                    if not owner:
                        self.send_error_json(403, "该学生不属于当前教师")
                        return
                conn.execute("UPDATE teachers SET last_active_student_id=? WHERE id=?", (sid, tid))
                conn.commit()
                self.send_json(200, {"ok": True, "student_id": sid})
                return

            if path == "/api/students":
                name = str(data.get("name") or "").strip()
                if not name:
                    self.send_error_json(400, "学生姓名不能为空")
                    return
                sid = data.get("id")
                if sid:
                    conn.execute(
                        "UPDATE students SET name=?,grade=?,class_name=?,note=?,updated_at=? WHERE id=? AND teacher_id=?",
                        (name, str(data.get("grade") or ""), str(data.get("class_name") or ""),
                         str(data.get("note") or ""), now(), int(sid), tid),
                    )
                else:
                    conn.execute(
                        "INSERT INTO students(teacher_id,name,grade,class_name,note,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                        (tid, name, str(data.get("grade") or ""), str(data.get("class_name") or ""),
                         str(data.get("note") or ""), now(), now()),
                    )
                conn.commit()
                rows = conn.execute("SELECT * FROM students WHERE teacher_id=? ORDER BY created_at DESC", (tid,)).fetchall()
                self.send_json(200, {"ok": True, "students": [dict(r) for r in rows]})
                return

            if path == "/api/assets/upload":
                # 媒体资产上传：base64 JSON，白名单校验 + sha256 内容去重
                name = os.path.basename(str(data.get("name") or ""))
                if not name:
                    self.send_error_json(400, "缺少文件名")
                    return
                payload = str(data.get("data") or "")
                if "," in payload[:120]:
                    payload = payload.split(",", 1)[1]
                try:
                    raw = base64.b64decode(payload, validate=False)
                except Exception:
                    self.send_error_json(400, "文件内容无法解析")
                    return
                if not raw:
                    self.send_error_json(400, "文件内容为空")
                    return
                if len(raw) > MAX_BODY:
                    self.send_error_json(400, "单个文件不能超过 80MB")
                    return
                try:
                    asset = media_store.save_asset(conn, tid, name, str(data.get("mime") or ""), raw)
                except ValueError as e:
                    self.send_error_json(400, str(e))
                    return
                conn.commit()
                self.send_json(200, {"ok": True, "asset": asset})
                return

            if path == "/api/assets/delete":
                # 仅允许删除本人资产且未被任何题目引用
                aid = int(data.get("id") or 0)
                arow = conn.execute("SELECT * FROM assets WHERE teacher_id=? AND id=?", (tid, aid)).fetchone()
                if not arow:
                    self.send_error_json(404, "媒体资产不存在")
                    return
                refs = conn.execute("SELECT COUNT(*) FROM question_assets WHERE asset_id=?", (aid,)).fetchone()[0]
                if refs:
                    self.send_error_json(400, "该媒体已被 %d 道题目引用，请先在题目中移除后再删除" % refs)
                    return
                media_store.delete_local_file(arow)
                conn.execute("DELETE FROM assets WHERE id=? AND teacher_id=?", (aid, tid))
                conn.commit()
                self.send_json(200, {"ok": True})
                return

            if path == "/api/assets/migrate":
                # 手动触发旧 image/audio/files 字段迁移（幂等）
                result = migrate_legacy_media(conn, tid)
                self.send_json(200, {"ok": True, "migrated": result["migrated"], "skipped": result["skipped"]})
                return

            if path == "/api/upload":
                name = os.path.basename(str(data.get("name") or "upload.bin"))
                ext = doc_tools.ext_of(name)
                if ext not in doc_tools.ALLOWED_EXTS:
                    self.send_error_json(400, "不支持的文件类型：" + (ext or "无扩展名"))
                    return
                payload = str(data.get("data") or "")
                if "," in payload[:120]:
                    payload = payload.split(",", 1)[1]
                try:
                    raw = base64.b64decode(payload, validate=False)
                except Exception:
                    self.send_error_json(400, "文件内容无法解析")
                    return
                if len(raw) > 80 * 1024 * 1024:
                    self.send_error_json(400, "单个文件不能超过 80MB")
                    return
                stored = secrets.token_hex(16) + ext
                with open(os.path.join(UPLOAD_DIR, stored), "wb") as f:
                    f.write(raw)
                mime = str(data.get("mime") or mimetypes.guess_type(name)[0] or "")
                kind = str(data.get("kind") or "") or doc_tools.kind_of(name, mime)
                conn.execute(
                    """INSERT INTO materials(teacher_id,name,stored_name,mime,size,grade,category,note,kind,
                       student_name,homework_status,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (tid, name, stored, mime, len(raw), str(data.get("grade") or ""),
                     str(data.get("category") or ""), str(data.get("note") or ""), kind,
                     str(data.get("student_name") or ""), str(data.get("homework_status") or ""),
                     now(), now()),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM materials WHERE stored_name=?", (stored,)).fetchone()
                self.send_json(200, {"ok": True, "material": material_to_dict(row)})
                return

            if path == "/api/materials/update":
                mid = int(data.get("id") or 0)
                row = conn.execute("SELECT * FROM materials WHERE teacher_id=? AND id=?", (tid, mid)).fetchone()
                if not row:
                    self.send_error_json(404, "资料不存在")
                    return
                fields = ["name", "grade", "category", "note", "kind", "student_name", "homework_status", "score", "feedback", "graded_at"]
                sets, vals = [], []
                for f in fields:
                    if f in data:
                        v = os.path.basename(str(data.get(f) or "")) if f == "name" else str(data.get(f) or "")
                        sets.append("%s=?" % f)
                        vals.append(v)
                if sets:
                    sets.append("updated_at=?")
                    vals.append(now())
                    vals.extend([tid, mid])
                    conn.execute("UPDATE materials SET %s WHERE teacher_id=? AND id=?" % ",".join(sets), vals)
                    conn.commit()
                row = conn.execute("SELECT * FROM materials WHERE teacher_id=? AND id=?", (tid, mid)).fetchone()
                self.send_json(200, {"ok": True, "material": material_to_dict(row)})
                return

            if path == "/api/materials/grade":
                mid = int(data.get("id") or 0)
                row = conn.execute("SELECT * FROM materials WHERE teacher_id=? AND id=?", (tid, mid)).fetchone()
                if not row:
                    self.send_error_json(404, "资料不存在")
                    return
                status = str(data.get("homework_status") or "已批改")
                score = str(data.get("score") or "").strip()
                feedback = str(data.get("feedback") or "").strip()
                conn.execute(
                    "UPDATE materials SET homework_status=?, score=?, feedback=?, graded_at=?, updated_at=? WHERE teacher_id=? AND id=?",
                    (status, score, feedback, now(), now(), tid, mid),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM materials WHERE teacher_id=? AND id=?", (tid, mid)).fetchone()
                self.send_json(200, {"ok": True, "material": material_to_dict(row)})
                return

            if path == "/api/materials/open":
                # 教材开放开关：仅本人资料可切换，open=1 学生端可见
                mid = int(data.get("id") or 0)
                try:
                    open_flag = 1 if int(data.get("open") or 0) == 1 else 0
                except (TypeError, ValueError):
                    self.send_error_json(400, "open 参数不合法：需为 0 或 1")
                    return
                row = conn.execute("SELECT * FROM materials WHERE teacher_id=? AND id=?", (tid, mid)).fetchone()
                if not row:
                    self.send_error_json(404, "资料不存在")
                    return
                conn.execute(
                    "UPDATE materials SET open_to_students=?, updated_at=? WHERE teacher_id=? AND id=?",
                    (open_flag, now(), tid, mid),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM materials WHERE teacher_id=? AND id=?", (tid, mid)).fetchone()
                self.send_json(200, {"ok": True, "open": int(row["open_to_students"] or 0),
                                     "material": material_to_dict(row)})
                return

            if path == "/api/course/progress/clear":
                # 进度清理：至少一个条件（kind/ref_id/grade/name），全清需显式 all:true
                conds, vals = [], []
                kind = str(data.get("kind") or "").strip()
                if kind:
                    if kind not in ("doc", "paper"):
                        self.send_error_json(400, "kind 只能是 doc 或 paper")
                        return
                    conds.append("kind=?")
                    vals.append(kind)
                ref_id = int(data.get("ref_id") or 0)
                if ref_id:
                    conds.append("ref_id=?")
                    vals.append(ref_id)
                grade = str(data.get("grade") or "").strip()
                if grade:
                    conds.append("grade=?")
                    vals.append(grade)
                name = str(data.get("name") or "").strip()
                if name:
                    conds.append("student_name=?")
                    vals.append(name)
                if not conds and data.get("all") is not True:
                    self.send_error_json(400, "至少提供一个清理条件（kind/ref_id/grade/name）；确需全删请传 all:true")
                    return
                where = (" AND ".join(conds)) if conds else "1=1"
                cur = conn.execute(
                    "DELETE FROM course_progress WHERE teacher_id=? AND %s" % where, [tid] + vals
                )
                conn.commit()
                self.send_json(200, {"ok": True, "deleted": int(cur.rowcount or 0)})
                return

            if path == "/api/materials/batch-delete":
                ids = data.get("ids") or []
                if not isinstance(ids, list) or not ids:
                    self.send_error_json(400, "请先选择要删除的资料")
                    return
                ids = [int(x) for x in ids if str(x).isdigit()]
                if not ids:
                    self.send_error_json(400, "没有有效的资料 ID")
                    return
                marks = ",".join(["?"] * len(ids))
                rows = conn.execute("SELECT * FROM materials WHERE teacher_id=? AND id IN (%s)" % marks, [tid] + ids).fetchall()
                for r in rows:
                    fp = os.path.join(UPLOAD_DIR, r["stored_name"])
                    if os.path.isfile(fp):
                        os.remove(fp)
                conn.execute("DELETE FROM materials WHERE teacher_id=? AND id IN (%s)" % marks, [tid] + ids)
                conn.commit()
                self.send_json(200, {"ok": True, "deleted": len(rows)})
                return

            if path == "/api/papers":
                title = str(data.get("title") or "").strip()[:255]
                if not title:
                    self.send_error_json(400, "请填写试卷标题")
                    return
                items = data.get("items") if isinstance(data.get("items"), list) else []
                description = str(data.get("description") or "")[:2000]
                filters_json = json.dumps(data.get("filters") or {}, ensure_ascii=False)
                stamp2 = now()
                bundle_id = int(data.get("id") or 0)
                if bundle_id:
                    row = conn.execute(
                        "SELECT id FROM paper_bundles WHERE id=? AND teacher_id=?", (bundle_id, tid)
                    ).fetchone()
                    if not row:
                        self.send_error_json(404, "试卷方案不存在")
                        return
                    conn.execute(
                        "UPDATE paper_bundles SET title=?,description=?,filters_json=?,updated_at=? WHERE id=?",
                        (title, description, filters_json, stamp2, bundle_id),
                    )
                    conn.execute("DELETE FROM paper_items WHERE bundle_id=?", (bundle_id,))
                else:
                    conn.execute(
                        "INSERT INTO paper_bundles(teacher_id,title,description,filters_json,settings_json,created_at,updated_at)"
                        " VALUES(?,?,?,?,?,?,?)",
                        (tid, title, description, filters_json, "{}", stamp2, stamp2),
                    )
                    row = conn.execute(
                        "SELECT id FROM paper_bundles WHERE teacher_id=? ORDER BY id DESC LIMIT 1", (tid,)
                    ).fetchone()
                    bundle_id = row["id"] if row else 0
                saved = 0
                for idx, it in enumerate(items):
                    if not isinstance(it, dict):
                        continue
                    client_id = str(it.get("id") or "").strip()
                    if not client_id:
                        continue
                    qrow = conn.execute(
                        "SELECT id FROM questions WHERE teacher_id=? AND client_id=?", (tid, client_id)
                    ).fetchone()
                    if not qrow:
                        continue
                    conn.execute(
                        "INSERT INTO paper_items(teacher_id,bundle_id,question_id,order_no,score,note) VALUES(?,?,?,?,?,?)",
                        (tid, bundle_id, qrow["id"], int(it.get("order_no") or idx),
                         float(it.get("score") or 0), str(it.get("note") or "")[:255]),
                    )
                    saved += 1
                conn.commit()
                self.send_json(200, {"ok": True, "id": bundle_id, "saved": saved})
                return

            if path == "/api/ocr/history":
                text = str(data.get("text") or "").strip()
                if not text:
                    self.send_error_json(400, "识别内容为空")
                    return
                title = str(data.get("title") or "图片识别").strip()[:500]
                engine = str(data.get("engine") or "tesseract")
                conn.execute(
                    "INSERT INTO ocr_records(teacher_id,title,text,engine,created_at) VALUES(?,?,?,?,?)",
                    (tid, title, text[:400000], engine, now()),
                )
                conn.commit()
                self.send_json(200, {"ok": True})
                return

            if path == "/api/kp":
                action = str(data.get("action") or "add")
                if action == "add":
                    names = data.get("names")
                    if not isinstance(names, list):
                        names = [str(data.get("name") or "")]
                    parent_id = int(data.get("parent_id") or 0)
                    category = str(data.get("category") or "").strip()[:60]
                    sort_order = int(data.get("sort_order") or 0)
                    created = []
                    for raw in names:
                        name = str(raw or "").strip()[:120]
                        if not name:
                            continue
                        exists = conn.execute("SELECT id FROM knowledge_points WHERE teacher_id=? AND name=?", (tid, name)).fetchone()
                        if exists:
                            continue
                        conn.execute(
                            "INSERT INTO knowledge_points(teacher_id,name,parent_id,category,sort_order,created_at) VALUES(?,?,?,?,?,?)",
                            (tid, name, parent_id, category, sort_order, now()),
                        )
                        created.append(name)
                    conn.commit()
                    self.send_json(200, {"ok": True, "created": created})
                    return
                if action == "update":
                    kid = int(data.get("id") or 0)
                    row = conn.execute("SELECT * FROM knowledge_points WHERE teacher_id=? AND id=?", (tid, kid)).fetchone()
                    if not row:
                        self.send_error_json(404, "知识点不存在")
                        return
                    name = str(data.get("name") or row["name"]).strip()[:120]
                    if not name:
                        self.send_error_json(400, "知识点名称不能为空")
                        return
                    parent_id = int(data.get("parent_id", row["parent_id"]) or 0)
                    if parent_id == kid:
                        self.send_error_json(400, "上级不能是自身")
                        return
                    category = str(data.get("category", row["category"]) or "").strip()[:60]
                    sort_order = int(data.get("sort_order", row["sort_order"]) or 0)
                    dup = conn.execute("SELECT id FROM knowledge_points WHERE teacher_id=? AND name=? AND id<>?", (tid, name, kid)).fetchone()
                    if dup:
                        self.send_error_json(409, "已存在同名知识点")
                        return
                    old_name = row["name"]
                    conn.execute(
                        "UPDATE knowledge_points SET name=?,parent_id=?,category=?,sort_order=? WHERE id=? AND teacher_id=?",
                        (name, parent_id, category, sort_order, kid, tid),
                    )
                    qids = [r[0] for r in conn.execute("SELECT question_id FROM question_kp WHERE kp_id=? AND teacher_id=?", (kid, tid)).fetchall()]
                    if old_name != name and qids:
                        refresh_tags_from_kp(conn, tid, qids)
                    conn.commit()
                    self.send_json(200, {"ok": True, "name": name})
                    return
                if action in ("bind", "batch-bind"):
                    cids = data.get("question_ids") if action == "batch-bind" else [data.get("question_id")]
                    if not isinstance(cids, list):
                        cids = [cids]
                    cids = [str(c or "").strip() for c in cids if str(c or "").strip()]
                    kp_names = data.get("kp_names") if isinstance(data.get("kp_names"), list) else []
                    kp_names = [str(k or "").strip()[:120] for k in kp_names if str(k or "").strip()]
                    mode = str(data.get("mode") or "add")
                    if not cids:
                        self.send_error_json(400, "请先选择题目")
                        return
                    if not kp_names and mode == "replace":
                        self.send_error_json(400, "替换为模式需要至少选择一个知识点")
                        return
                    count = 0
                    for cid in cids:
                        q = conn.execute("SELECT id, tags_json FROM questions WHERE teacher_id=? AND client_id=?", (tid, cid)).fetchone()
                        if not q:
                            continue
                        try:
                            existing = json.loads(q["tags_json"] or "[]")
                        except Exception:
                            existing = []
                        if not isinstance(existing, list):
                            existing = []
                        tags = list(dict.fromkeys(existing + kp_names)) if mode == "add" else list(dict.fromkeys(kp_names))
                        sync_question_kps(conn, tid, q["id"], tags)
                        count += 1
                    conn.commit()
                    self.send_json(200, {"ok": True, "bound": count})
                    return
                self.send_error_json(400, "未知操作")
                return

            if path == "/api/ocr":
                engine = str(data.get("engine") or "tesseract")
                if engine not in ("tesseract", "vision"):
                    engine = "tesseract"
                mid = int(data.get("id") or 0)
                if mid:
                    row = conn.execute("SELECT * FROM materials WHERE teacher_id=? AND id=?", (tid, mid)).fetchone()
                    if not row:
                        self.send_error_json(404, "资料不存在")
                        return
                    fp = os.path.join(UPLOAD_DIR, row["stored_name"])
                    ext = doc_tools.ext_of(row["name"])
                    if ext == ".pdf":
                        text, err = doc_tools.ocr_pdf_file(fp, APP_DIR, engine)
                    elif ext in doc_tools.IMAGE_EXTS:
                        with open(fp, "rb") as f:
                            text, err = doc_tools.ocr_image_bytes(f.read(), ext, APP_DIR, engine)
                    else:
                        self.send_error_json(400, "仅支持图片或 PDF 识别")
                        return
                else:
                    payload = str(data.get("data") or "")
                    name = os.path.basename(str(data.get("name") or "image.png"))
                    ext = doc_tools.ext_of(name)
                    if "," in payload[:120]:
                        payload = payload.split(",", 1)[1]
                    try:
                        raw = base64.b64decode(payload, validate=False)
                    except Exception:
                        self.send_error_json(400, "图片内容无法解析")
                        return
                    if len(raw) > 40 * 1024 * 1024:
                        self.send_error_json(400, "单个文件不能超过 40MB")
                        return
                    if ext == ".pdf":
                        tmpdir = tempfile.mkdtemp(prefix="ocrpdfup_", dir=doc_tools._ocr_tmp_dir(APP_DIR))
                        try:
                            fp = os.path.join(tmpdir, "doc.pdf")
                            with open(fp, "wb") as f:
                                f.write(raw)
                            text, err = doc_tools.ocr_pdf_file(fp, APP_DIR, engine)
                        finally:
                            shutil.rmtree(tmpdir, ignore_errors=True)
                    elif ext in doc_tools.IMAGE_EXTS or not ext:
                        text, err = doc_tools.ocr_image_bytes(raw, ext or ".png", APP_DIR, engine)
                    else:
                        self.send_error_json(400, "仅支持图片或 PDF 识别")
                        return
                if err:
                    self.send_error_json(400, err)
                    return
                self.send_json(200, {"ok": True, "text": text, "engine": engine})
                return

            if path == "/api/ai/config":
                base_url = str(data.get("base_url") or "").strip()
                api_key = str(data.get("api_key") or "").strip()
                model = str(data.get("model") or "").strip()
                existing = conn.execute("SELECT * FROM ai_settings WHERE id=1").fetchone()
                key = api_key if api_key else (existing["api_key"] if existing else "")
                conn.execute(
                    """INSERT INTO ai_settings(id,base_url,api_key,model,updated_at) VALUES(1,?,?,?,?)
                       ON CONFLICT(id) DO UPDATE SET base_url=excluded.base_url, api_key=excluded.api_key,
                       model=excluded.model, updated_at=excluded.updated_at""",
                    (base_url, key, model, now()),
                )
                conn.commit()
                self.send_json(200, {"ok": True, "base_url": base_url, "model": model,
                                     "has_key": bool(key), "updated_at": now()})
                return

            if path == "/api/ai/process":
                row = conn.execute("SELECT * FROM ai_settings WHERE id=1").fetchone()
                cfg = {"base_url": row["base_url"], "api_key": row["api_key"], "model": row["model"]} if row else {}
                action = str(data.get("action") or "summarize")
                text = str(data.get("text") or "").strip()
                if not text:
                    self.send_error_json(400, "没有可处理的文字内容")
                    return
                if len(text) > 60000:
                    text = text[:60000]
                presets = {
                    "summarize": ("你是资深中小学教师助手，请用简洁清晰的中文总结这份教学资料的要点，分条列出。", "请总结以下内容：\n\n%s" % text),
                    "extract_points": ("你是英语教研助手，请从材料中提炼知识点、重难点与易错点，用中文分条输出。", "请提炼知识点：\n\n%s" % text),
                    "to_questions": ("你是命题老师，请把下面的材料改写成练习题。每题严格按「题干：…\\nA. …\\nB. …\\n…\\n答案：…\\n解析：…\\n知识点：…」格式输出，题与题之间空一行；不要输出额外说明。", "请根据以下材料出题：\n\n%s" % text),
                    "translate": ("你是中英双语教师，请准确翻译下列内容，保留原有排版与题号。", "请翻译：\n\n%s" % text),
                    "polish": ("你是文字校对助手，请修正错别字、标点与排版，保留原意，直接输出整理后的文本。", "请整理：\n\n%s" % text),
                }
                if action == "custom":
                    instruction = str(data.get("prompt") or "").strip()
                    if not instruction:
                        self.send_error_json(400, "请填写处理要求")
                        return
                    system, user = "你是教师教学助手，请按要求完成任务，直接输出结果。", "%s\n\n材料：\n%s" % (instruction, text)
                elif action in presets:
                    system, user = presets[action]
                else:
                    self.send_error_json(400, "未知的处理方式")
                    return
                try:
                    result = doc_tools.ai_chat(cfg, system, user)
                except ValueError as e:
                    self.send_error_json(400, str(e))
                    return
                self.send_json(200, {"ok": True, "result": result, "action": action})
                return

            if path == "/api/ai/generate-questions":
                row = conn.execute("SELECT * FROM ai_settings WHERE id=1").fetchone()
                cfg = {"base_url": row["base_url"], "api_key": row["api_key"], "model": row["model"]} if row else {}
                if not (str(cfg.get("base_url") or "").strip()
                        and str(cfg.get("api_key") or "").strip()
                        and str(cfg.get("model") or "").strip()):
                    self.send_error_json(400, "请先在「AI 处理」页配置模型与密钥")
                    return
                kp_names = data.get("kp_names") if isinstance(data.get("kp_names"), list) else []
                kp_names = [str(k or "").strip()[:120] for k in kp_names if str(k or "").strip()]
                if not kp_names:
                    self.send_error_json(400, "请至少选择一个知识点")
                    return
                grade = str(data.get("grade") or "").strip()
                qtype = str(data.get("qtype") or "选择题").strip()
                difficulty = str(data.get("difficulty") or "基础").strip()
                if difficulty not in AI_DIFFICULTIES:
                    self.send_error_json(400, "难度仅支持：基础 / 进阶 / 挑战")
                    return
                try:
                    count = int(data.get("count") or 5)
                except (TypeError, ValueError):
                    count = 5
                count = max(1, min(20, count))
                system_prompt = ("你是资深中小学英语命题老师，熟悉中小学各年级英语教材、课标考点与常见题型。"
                                 "你只输出严格合法的 JSON，不输出任何解释、前后缀文字或 Markdown 代码块标记。")
                user_prompt = (
                    "请围绕以下知识点出题（每个知识点尽量都覆盖到）：\n%s\n\n出题要求：\n"
                    "- 年级：%s\n- 题型：%s\n- 难度：%s\n- 数量：%d 道\n"
                    "- 输出：严格的 JSON 数组，数组之外不要输出任何内容。数组每项格式：\n"
                    '  {"stem": "题干", "options": ["A. …", "B. …", "C. …", "D. …"], "answer": "A", "analysis": "解析", "difficulty": "%s"}\n'
                    "- 若题型为选择题，options 必须给出 4 个选项，answer 为选项字母（A/B/C/D）；"
                    "若为填空类题型，options 为空数组 []，answer 为正确答案文本。\n"
                    "- 题目须贴合知识点的考查意图、与给定难度匹配；analysis 说明该题考查的知识点与解题思路。\n"
                ) % ("\n".join("- " + k for k in kp_names), grade or "不限", qtype, difficulty, count, difficulty)
                try:
                    result = doc_tools.ai_chat(cfg, system_prompt, user_prompt)
                except Exception as e:
                    self.send_error_json(400, "AI 生成失败：%s" % str(e)[:200])
                    return
                raw_items = extract_ai_json_array(result)
                questions = []
                for it in raw_items:
                    q = normalize_ai_question(it, qtype, grade, difficulty, kp_names)
                    if q:
                        questions.append(q)
                questions = questions[:count]
                if not questions:
                    self.send_error_json(400, "AI 返回格式异常，请重试")
                    return
                self.send_json(200, {"ok": True, "questions": questions, "raw_model": str(cfg.get("model") or "")})
                return

            if path == "/api/ai/save-questions":
                items = data.get("questions")
                if not isinstance(items, list) or not items:
                    self.send_error_json(400, "题目列表格式不正确")
                    return
                stamp = now()
                added, skipped = [], []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    stem = str(item.get("stem") or "").strip()
                    try:
                        if not stem:
                            raise ValueError("题干为空")
                        qtype = str(item.get("qtype") or "选择题").strip()
                        difficulty = str(item.get("difficulty") or "基础").strip()
                        if difficulty not in AI_DIFFICULTIES:
                            difficulty = "基础"
                        grade = str(item.get("grade") or "").strip()
                        opts = item.get("options") if isinstance(item.get("options"), list) else []
                        tags = item.get("kp_names") if isinstance(item.get("kp_names"), list) else []
                        tags = [str(t or "").strip()[:120] for t in tags if str(t or "").strip()]
                        client_id = "ai_" + secrets.token_hex(8)
                        conn.execute(
                            """INSERT INTO questions(teacher_id,client_id,stage,grade,difficulty,qtype,category,stem,stem_hash,
                               options_json,answer,analysis,tags_json,level,image,audio,files_json,source,created_at,updated_at)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (tid, client_id, "", grade, difficulty, qtype, category_of(qtype), stem, stem_hash(stem),
                             json.dumps(opts, ensure_ascii=False), str(item.get("answer") or ""),
                             str(item.get("analysis") or ""), json.dumps(tags, ensure_ascii=False),
                             "", "", "", "[]", "ai", stamp, stamp),
                        )
                        qrow = conn.execute(
                            "SELECT id FROM questions WHERE teacher_id=? AND client_id=?", (tid, client_id)
                        ).fetchone()
                        if not qrow:
                            raise ValueError("入库后未取到题目记录")
                        qid = qrow["id"]
                        sync_question_kps(conn, tid, qid, tags)
                        st, gn = parse_grade_string(grade)
                        code = grade_code_of(st, gn)
                        if not code and gn:
                            # 兜底：只传「五年级」这类年级名时按年级名匹配学段唯一码
                            code = next((c for c, (s2, n2) in GRADE_CODES.items() if n2 == gn), "")
                        if code:
                            info = GRADE_CODES.get(code) or ("", "")
                            conn.execute("UPDATE questions SET stage=? WHERE id=?", (info[0], qid))
                        set_question_grades(conn, tid, qid, [code] if code else [])
                        conn.commit()
                        added.append({"id": qid, "client_id": client_id, "stem": stem[:120]})
                    except Exception as e:
                        try:
                            conn.rollback()
                        except Exception:
                            pass
                        skipped.append({"stem": stem[:120], "error": str(e)[:200]})
                self.send_json(200, {"ok": True, "added": added, "count": len(added), "skipped": skipped})
                return

            if path == "/api/questions/sync":
                items = data.get("questions")
                if not isinstance(items, list):
                    self.send_error_json(400, "题目列表格式不正确")
                    return
                delete_missing = bool(data.get("delete_missing"))
                stamp = now()
                kept = []
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    client_id = str(item.get("id") or "").strip()
                    stem = str(item.get("stem") or "").strip()
                    if not client_id or not stem:
                        continue
                    kept.append(client_id)
                    qtype = str(item.get("qtype") or "选择题")
                    opts = item.get("options") if isinstance(item.get("options"), list) else []
                    tags = item.get("tags") if isinstance(item.get("tags"), list) else []
                    row = conn.execute(
                        "SELECT id FROM questions WHERE teacher_id=? AND client_id=?", (tid, client_id)
                    ).fetchone()
                    values = (
                        str(item.get("stage") or ""), str(item.get("grade") or ""),
                        str(item.get("difficulty") or "基础"), qtype,
                        str(item.get("category") or category_of(qtype)), stem, stem_hash(stem),
                        json.dumps(opts, ensure_ascii=False), str(item.get("answer") or ""),
                        str(item.get("analysis") or ""), json.dumps(tags, ensure_ascii=False),
                        str(item.get("level") or ""), str(item.get("image") or ""),
                        str(item.get("audio") or ""),
                        json.dumps(item.get("files") if isinstance(item.get("files"), list) else [], ensure_ascii=False),
                        str(item.get("source") or "manual"), stamp,
                    )
                    if row:
                        conn.execute(
                            """UPDATE questions SET stage=?,grade=?,difficulty=?,qtype=?,category=?,stem=?,stem_hash=?,
                               options_json=?,answer=?,analysis=?,tags_json=?,level=?,image=?,audio=?,files_json=?,source=?,updated_at=?
                               WHERE id=?""", values + (row["id"],),
                        )
                    else:
                        conn.execute(
                            """INSERT INTO questions(teacher_id,client_id,stage,grade,difficulty,qtype,category,stem,stem_hash,
                               options_json,answer,analysis,tags_json,level,image,audio,files_json,source,created_at,updated_at)
                               VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                            (tid, client_id) + values[:-1] + (stamp, stamp),
                        )
                if delete_missing:
                    if kept:
                        marks = ",".join("?" for _ in kept)
                        conn.execute(
                            "DELETE FROM questions WHERE teacher_id=? AND client_id NOT IN (%s)" % marks,
                            (tid,) + tuple(kept),
                        )
                    else:
                        conn.execute("DELETE FROM questions WHERE teacher_id=?", (tid,))
                # 维护多年级 / 地区 / 教材关联（按 client_id 回查主键）
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    client_id = str(item.get("id") or "").strip()
                    if not client_id:
                        continue
                    qrow = conn.execute(
                        "SELECT id, stage, grade FROM questions WHERE teacher_id=? AND client_id=?", (tid, client_id)
                    ).fetchone()
                    if not qrow:
                        continue
                    qid = qrow["id"]
                    grades = item.get("grades")
                    if isinstance(grades, list) and [g for g in grades if g]:
                        codes = []
                        for g in grades:
                            if isinstance(g, str):
                                codes.append(g)
                            elif isinstance(g, dict):
                                codes.append(str(g.get("code") or ""))
                        set_question_grades(conn, tid, qid, codes)
                    else:
                        st, gn = parse_grade_string(item.get("grade") or qrow["grade"])
                        code = grade_code_of(st, gn)
                        if code:
                            set_question_grades(conn, tid, qid, [code])
                        else:
                            set_question_grades(conn, tid, qid, [])
                    regions = item.get("regions")
                    set_question_regions(conn, tid, qid, regions if isinstance(regions, list) else [])
                    tb = item.get("textbook")
                    if isinstance(tb, dict) and str(tb.get("name") or "").strip():
                        set_question_units(
                            conn, tid, qid, tb.get("name"), qrow["stage"],
                            tb.get("unit_no"), tb.get("unit_name"), tb.get("page_no"),
                        )
                    elif isinstance(tb, str) and tb.strip():
                        set_question_units(conn, tid, qid, tb, qrow["stage"], "", "", "")
                    else:
                        conn.execute("DELETE FROM question_units WHERE question_id=?", (qid,))
                    # 题目媒体关联：仅当前端显式传入 assets 字段时删旧插新（校验失败抛 ValueError → 400 回滚）
                    if "assets" in item:
                        sync_question_assets(conn, tid, qid, item.get("assets"))
                sync_kp_from_questions(conn, tid)
                conn.commit()
                self.send_json(200, {"ok": True, "saved": len(kept)})
                return

            if path == "/api/questions/clear":
                conn.execute("DELETE FROM questions WHERE teacher_id=?", (tid,))
                conn.commit()
                self.send_json(200, {"ok": True})
                return

            if path == "/api/records":
                student_id = int(data.get("student_id") or 0)
                if not student_id:
                    self.send_error_json(400, "请先选择学生")
                    return
                owner = conn.execute("SELECT id FROM students WHERE id=? AND teacher_id=?", (student_id, tid)).fetchone()
                if not owner:
                    self.send_error_json(403, "该学生不属于当前教师")
                    return
                title = str(data.get("title") or "课堂练习")
                stamp = now()
                cur = conn.execute(
                    """INSERT INTO open_records(teacher_id,student_id,title,filter_json,question_ids_json,
                       wrong_ids_json,score,total,status,opened_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                    (tid, student_id, title,
                     json.dumps(data.get("filter") or {}, ensure_ascii=False),
                     json.dumps(data.get("question_ids") or [], ensure_ascii=False),
                     json.dumps(data.get("wrong_ids") or [], ensure_ascii=False),
                     int(data.get("score") or 0), int(data.get("total") or 0),
                     str(data.get("status") or "未判分"), stamp, stamp),
                )
                conn.commit()
                row = conn.execute("SELECT * FROM open_records WHERE id=?", (cur.lastrowid,)).fetchone()
                self.send_json(200, {"ok": True, "record": record_to_dict(row)})
                return

            if path == "/api/records/update":
                rid = int(data.get("id") or 0)
                row = conn.execute("SELECT * FROM open_records WHERE id=? AND teacher_id=?", (rid, tid)).fetchone()
                if not row:
                    self.send_error_json(404, "记录不存在")
                    return
                updates = []
                values = []
                for key, col in (("wrong_ids", "wrong_ids_json"), ("filter", "filter_json")):
                    if key in data:
                        updates.append("%s=?" % col)
                        values.append(json.dumps(data.get(key), ensure_ascii=False))
                for key, col in (("score", "score"), ("total", "total"), ("status", "status")):
                    if key in data:
                        updates.append("%s=?" % col)
                        values.append(data.get(key) if key == "status" else int(data.get(key) or 0))
                updates.append("updated_at=?")
                values.append(now())
                values.extend([rid, tid])
                conn.execute("UPDATE open_records SET %s WHERE id=? AND teacher_id=?" % ",".join(updates), values)
                # 判分（含 wrong_ids）时累计题目使用统计，供知识点掌握度分析
                # 记录里存的是 client_id（前端 uid），需映射到数据库内部 id
                if "wrong_ids" in data:
                    try:
                        qids = json.loads(row["question_ids_json"] or "[]")
                    except Exception:
                        qids = []
                    wrong = set(str(x) for x in (data.get("wrong_ids") or []))
                    ts = now()
                    qrows = conn.execute("SELECT id, client_id FROM questions WHERE teacher_id=?", (tid,)).fetchall()
                    cid2id = {r["client_id"]: r["id"] for r in qrows}
                    for qid in qids:
                        dbid = cid2id.get(str(qid))
                        if dbid is None:
                            continue
                        is_wrong = 1 if str(qid) in wrong else 0
                        conn.execute(
                            "INSERT INTO question_usage (teacher_id, question_id, use_count, attempt_count, correct_count, last_used_at, updated_at) "
                            "VALUES (?,?,1,1,?,?,?) "
                            "ON DUPLICATE KEY UPDATE use_count=use_count+1, attempt_count=attempt_count+1, "
                            "correct_count=correct_count+?, last_used_at=?, updated_at=?",
                            (tid, dbid, 1 - is_wrong, ts, ts, 1 - is_wrong, ts, ts),
                        )
                conn.commit()
                self.send_json(200, {"ok": True})
                return

            if path == "/api/assignments":
                title = str(data.get("title") or "").strip()[:255]
                if not title:
                    self.send_error_json(400, "请填写作业标题")
                    return
                dl_raw = str(data.get("deadline") or "").strip()
                deadline = ""
                if dl_raw:
                    deadline = valid_deadline(dl_raw)
                    if not deadline:
                        self.send_error_json(400, "截止时间格式不合法，应为 yyyy-MM-dd HH:mm")
                        return
                ids_raw = data.get("question_ids")
                if not isinstance(ids_raw, list) or not ids_raw:
                    self.send_error_json(400, "请至少选择一道题目")
                    return
                qids = []
                for x in ids_raw:
                    cid = str(x or "").strip()
                    if cid and cid not in qids:
                        qids.append(cid)
                if not qids:
                    self.send_error_json(400, "请至少选择一道题目")
                    return
                for cid in qids:
                    if not conn.execute(
                        "SELECT 1 FROM questions WHERE teacher_id=? AND client_id=?", (tid, cid)
                    ).fetchone():
                        self.send_error_json(400, "题目 %s 不存在或不属于当前教师" % cid)
                        return
                code = gen_assignment_code(conn)
                stamp2 = now()
                cur = conn.execute(
                    """INSERT INTO assignments(teacher_id,client_id,title,code,question_ids_json,status,deadline,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?)""",
                    (tid, "", title, code, json.dumps(qids, ensure_ascii=False), "open", deadline, stamp2, stamp2),
                )
                conn.commit()
                self.send_json(200, {"ok": True, "assignment": {
                    "id": cur.lastrowid, "title": title, "code": code,
                    "question_count": len(qids), "created_at": stamp2, "deadline": deadline}})
                return

            if path == "/api/assignments/set-status":
                aid = int(data.get("id") or 0)
                status = str(data.get("status") or "")
                if status not in ("open", "closed"):
                    self.send_error_json(400, "状态只能是 open 或 closed")
                    return
                arow = conn.execute(
                    "SELECT id FROM assignments WHERE id=? AND teacher_id=?", (aid, tid)
                ).fetchone()
                if not arow:
                    self.send_error_json(404, "作业不存在")
                    return
                conn.execute("UPDATE assignments SET status=?, updated_at=? WHERE id=?", (status, now(), aid))
                conn.commit()
                self.send_json(200, {"ok": True, "id": aid, "status": status})
                return

            if path == "/api/paper-templates":
                name = str(data.get("name") or "").strip()[:128]
                if not name:
                    self.send_error_json(400, "请填写模板名称")
                    return
                rules = data.get("rules")
                if not isinstance(rules, dict):
                    self.send_error_json(400, "rules 必须是对象（dict）")
                    return
                stage = str(data.get("stage") or "").strip()[:64]
                stamp = now()
                conn.execute(
                    """INSERT INTO paper_templates(teacher_id,name,stage,rules_json,created_at,updated_at)
                       VALUES(?,?,?,?,?,?)""",
                    (tid, name, stage, json.dumps(rules, ensure_ascii=False), stamp, stamp),
                )
                row = conn.execute(
                    "SELECT id FROM paper_templates WHERE teacher_id=? ORDER BY id DESC LIMIT 1", (tid,)
                ).fetchone()
                conn.commit()
                self.send_json(200, {"ok": True, "id": row["id"] if row else 0, "name": name})
                return

            if path == "/api/assignments/grade":
                # 主观题批改：逐条更新 is_correct / 追加批注，并重算该生作业分数
                aid = int(data.get("id") or 0)
                student = str(data.get("student") or "").strip()[:128]
                scores = data.get("scores") if isinstance(data.get("scores"), list) else []
                if not aid or not student:
                    self.send_error_json(400, "缺少作业 id 或学生姓名")
                    return
                arow = conn.execute(
                    "SELECT * FROM assignments WHERE id=? AND teacher_id=?", (aid, tid)
                ).fetchone()
                if not arow:
                    self.send_error_json(404, "作业不存在")
                    return
                for it in scores:
                    if not isinstance(it, dict):
                        continue
                    cid = str(it.get("client_id") or "").strip()
                    if not cid:
                        continue
                    qrow = conn.execute(
                        "SELECT id FROM questions WHERE teacher_id=? AND client_id=?", (tid, cid)
                    ).fetchone()
                    if not qrow:
                        continue
                    raw_ok = it.get("is_correct")
                    ok = 1 if (raw_ok == 1 or raw_ok is True or str(raw_ok).lower() in ("1", "true")) else 0
                    conn.execute(
                        "UPDATE answer_events SET is_correct=? WHERE assignment_id=? AND student_name=? AND question_id=?",
                        (ok, aid, student, qrow["id"]),
                    )
                    note = str(it.get("note") or "").strip()
                    if note:
                        erow = conn.execute(
                            "SELECT answer_snapshot FROM answer_events WHERE assignment_id=? AND student_name=? AND question_id=?",
                            (aid, student, qrow["id"]),
                        ).fetchone()
                        if erow:
                            snap = str(erow["answer_snapshot"] or "").rstrip()
                            conn.execute(
                                "UPDATE answer_events SET answer_snapshot=? WHERE assignment_id=? AND student_name=? AND question_id=?",
                                (snap + "\n【老师批注】" + note, aid, student, qrow["id"]),
                            )
                total = len(load_assignment_question_rows(conn, tid, arow["question_ids_json"]))
                agg = conn.execute(
                    "SELECT COALESCE(SUM(is_correct),0) AS c FROM answer_events WHERE assignment_id=? AND student_name=?",
                    (aid, student),
                ).fetchone()
                score = int(agg["c"] or 0)
                conn.execute(
                    "UPDATE assignment_students SET score=?, total=?, status='已提交' WHERE assignment_id=? AND student_name=?",
                    (score, total, aid, student),
                )
                conn.commit()
                self.send_json(200, {"ok": True, "score": score, "total": total})
                return

            if path == "/api/auto-pick":
                # 加权智能选题：配额抽题，weighted 时按历史作答加权随机
                # 难度配比：diff_ratio（可选 dict，如 {"基础":5,"进阶":3,"挑战":2}）按 largest remainder
                # 把每个题型配额分到各难度档，每个 (题型,难度) 分片独立筛选候选并抽题；传 diff_ratio 时优先于 diffs
                quotas = []
                for it in (data.get("quotas") if isinstance(data.get("quotas"), list) else []):
                    if not isinstance(it, dict):
                        continue
                    try:
                        cnt = max(0, int(it.get("count") or 0))
                    except Exception:
                        cnt = 0
                    qt = str(it.get("qtype") or "").strip()
                    if qt and cnt:
                        quotas.append({"qtype": qt, "count": cnt})
                if not quotas:
                    self.send_error_json(400, "请提供抽题配额 quotas（qtype + count）")
                    return
                kps = [str(k or "").strip() for k in (data.get("kps") if isinstance(data.get("kps"), list) else [])
                       if str(k or "").strip()]
                kp_mode = str(data.get("kp_mode") or "or").lower()
                if kp_mode not in ("and", "or"):
                    kp_mode = "or"
                diffs = [str(d or "").strip() for d in (data.get("diffs") if isinstance(data.get("diffs"), list) else [])
                         if str(d or "").strip()]
                # 难度配比解析：仅保留非空键、正整数值；缺省或非法时行为与旧版一致
                ratio_map = {}
                diff_ratio_raw = data.get("diff_ratio")
                if isinstance(diff_ratio_raw, dict):
                    for rk, rv in diff_ratio_raw.items():
                        rk = str(rk or "").strip()
                        try:
                            rnum = int(rv)
                        except (TypeError, ValueError):
                            continue
                        if rk and rnum > 0:
                            ratio_map[rk] = rnum

                def split_by_ratio(total, ratios):
                    """largest remainder：ratio 归一化后按份额分配，余数给大份额优先（并列时比率大者优先）。"""
                    rsum = sum(ratios)
                    raws = [total * r / rsum for r in ratios]
                    bases = [int(x) for x in raws]
                    left = total - sum(bases)
                    order = sorted(range(len(ratios)),
                                   key=lambda i: (raws[i] - bases[i], ratios[i]), reverse=True)
                    for i in order[:left]:
                        bases[i] += 1
                    return bases
                if ratio_map:
                    diffs = []  # diff_ratio 优先于 diffs：同时传时按难度配比分片，忽略整体难度过滤
                stage = str(data.get("stage") or "").strip()
                grade = str(data.get("grade") or "").strip()
                weighted = bool(data.get("weighted"))
                qrows = conn.execute(
                    "SELECT id, client_id, qtype, stage, grade, difficulty FROM questions WHERE teacher_id=?",
                    (tid,),
                ).fetchall()

                def match_sg(qv, fv):
                    # 主年级语义匹配：过滤值为空全放行；题目未标注视为不限；其余双向包含
                    qv, fv = str(qv or "").strip(), str(fv or "").strip()
                    return (not fv) or (not qv) or (fv in qv) or (qv in fv)

                cands = [r for r in qrows
                         if match_sg(r["stage"], stage) and match_sg(r["grade"], grade)
                         and (not diffs or r["difficulty"] in diffs)]
                if kps:
                    # 前端已展开含子级知识点，后端不再做子树展开
                    kp_map = {}
                    for r in conn.execute(
                        """SELECT qk.question_id, k.name FROM question_kp qk
                           JOIN knowledge_points k ON k.id=qk.kp_id WHERE qk.teacher_id=?""",
                        (tid,),
                    ).fetchall():
                        kp_map.setdefault(r["question_id"], set()).add(r["name"])
                    want = set(kps)
                    if kp_mode == "and":
                        cands = [r for r in cands if kp_map.get(r["id"], set()).issuperset(want)]
                    else:
                        cands = [r for r in cands if kp_map.get(r["id"], set()) & want]
                weights = {}
                if weighted:
                    stats = {}
                    for r in conn.execute(
                        "SELECT question_id, is_correct FROM answer_events WHERE teacher_id=?", (tid,)
                    ).fetchall():
                        s = stats.setdefault(r["question_id"], [0, 0])
                        s[0] += 1
                        if not int(r["is_correct"] or 0):
                            s[1] += 1
                    for r in qrows:
                        att, wr = stats.get(r["id"], (0, 0))
                        if att == 0:
                            weights[r["id"]] = 1.6
                        elif wr == 0 and att >= 2:
                            weights[r["id"]] = 0.4
                        else:
                            weights[r["id"]] = 1.0 + 3.0 * wr / att
                picked, missing, allocation = [], [], []

                def pick_from(pool, want):
                    """从 pool 里抽 want 道（不重复）：weighted=true 按现有权重公式加权随机，否则纯随机。"""
                    take = []
                    while pool and len(take) < want:
                        if weighted:
                            ws = [weights.get(r["id"], 1.0) for r in pool]
                            ch = random.choices(pool, weights=ws, k=1)[0]
                        else:
                            ch = random.choice(pool)
                        take.append(ch["client_id"])
                        pool.remove(ch)
                    return take

                if ratio_map:
                    # 难度配比模式：diff_ratio 优先于 diffs（不再按 diffs 整体过滤），
                    # 每个 (题型,难度) 分片独立筛选候选并抽题，差额按分片记入 missing
                    ratio_keys = list(ratio_map.keys())
                    for quota in quotas:
                        counts = split_by_ratio(quota["count"], [ratio_map[k] for k in ratio_keys])
                        for dk, want in zip(ratio_keys, counts):
                            if want <= 0:
                                allocation.append({"qtype": quota["qtype"], "difficulty": dk,
                                                   "count": 0, "picked": 0})
                                continue
                            pool = [r for r in cands
                                    if r["qtype"] == quota["qtype"] and (r["difficulty"] or "") == dk]
                            take = pick_from(pool, want)
                            picked.extend(take)
                            allocation.append({"qtype": quota["qtype"], "difficulty": dk,
                                               "count": want, "picked": len(take)})
                            if len(take) < want:
                                missing.append({"qtype": quota["qtype"], "difficulty": dk,
                                                "want": want, "got": len(take)})
                else:
                    for quota in quotas:
                        pool = [r for r in cands if r["qtype"] == quota["qtype"]]
                        take = pick_from(pool, quota["count"])
                        picked.extend(take)
                        if len(take) < quota["count"]:
                            missing.append({"qtype": quota["qtype"], "want": quota["count"], "got": len(take)})
                self.send_json(200, {"ok": True, "picked": picked, "missing": missing,
                                     "weighted_used": weighted, "allocation": allocation})
                return

            self.send_error_json(404, "接口不存在")
        except ValueError as e:
            self.send_error_json(400, str(e))
        except Exception as e:
            self.send_error_json(500, "保存失败：%s" % e)
        finally:
            conn.close()

    def do_DELETE(self):
        parsed = urlparse(self.path)
        path = parsed.path
        conn = db()
        try:
            teacher = self.require_teacher(conn)
            if not teacher:
                return
            tid = teacher["id"]
            q = parse_qs(parsed.query)
            if path == "/api/papers":
                bundle_id = int(q.get("id", [0])[0] or 0)
                row = conn.execute(
                    "SELECT id FROM paper_bundles WHERE id=? AND teacher_id=?", (bundle_id, tid)
                ).fetchone()
                if not row:
                    self.send_error_json(404, "试卷方案不存在")
                    return
                conn.execute("DELETE FROM paper_bundles WHERE id=?", (bundle_id,))
                conn.commit()
                self.send_json(200, {"ok": True})
                return
            if path == "/api/accounts":
                if not teacher["is_admin"]:
                    self.send_error_json(403, "仅管理员可管理账号")
                    return
                target_id = int(q.get("id", [0])[0] or 0)
                row = conn.execute("SELECT * FROM teachers WHERE id=?", (target_id,)).fetchone()
                if not row:
                    self.send_error_json(404, "账号不存在")
                    return
                if row["is_admin"] or row["username"] == "nancy":
                    self.send_error_json(400, "管理员账号不可删除")
                    return
                for m in conn.execute("SELECT stored_name FROM materials WHERE teacher_id=?", (target_id,)).fetchall():
                    fp = os.path.join(UPLOAD_DIR, m["stored_name"])
                    if os.path.isfile(fp):
                        os.remove(fp)
                conn.execute("DELETE FROM teachers WHERE id=?", (target_id,))
                conn.commit()
                self.send_json(200, {"ok": True})
            elif path == "/api/questions":
                client_id = str(q.get("client_id", [""])[0] or "")
                if not client_id:
                    self.send_error_json(400, "缺少题目 ID")
                    return
                conn.execute("DELETE FROM questions WHERE teacher_id=? AND client_id=?", (tid, client_id))
                conn.commit()
                self.send_json(200, {"ok": True})
            elif path == "/api/students":
                sid = int(q.get("id", [0])[0] or 0)
                conn.execute("DELETE FROM students WHERE teacher_id=? AND id=?", (tid, sid))
                conn.execute("DELETE FROM open_records WHERE teacher_id=? AND student_id=?", (tid, sid))
                conn.commit()
                self.send_json(200, {"ok": True})
            elif path == "/api/records":
                rid = int(q.get("id", [0])[0] or 0)
                conn.execute("DELETE FROM open_records WHERE teacher_id=? AND id=?", (tid, rid))
                conn.commit()
                self.send_json(200, {"ok": True})
            elif path == "/api/kp":
                kid = int(q.get("id", [0])[0] or 0)
                row = conn.execute("SELECT * FROM knowledge_points WHERE teacher_id=? AND id=?", (tid, kid)).fetchone()
                if not row:
                    self.send_error_json(404, "知识点不存在")
                    return
                qids = [r[0] for r in conn.execute("SELECT question_id FROM question_kp WHERE kp_id=? AND teacher_id=?", (kid, tid)).fetchall()]
                conn.execute("DELETE FROM knowledge_points WHERE id=? AND teacher_id=?", (kid, tid))
                if qids:
                    refresh_tags_from_kp(conn, tid, qids)
                conn.commit()
                self.send_json(200, {"ok": True, "unbound": len(qids)})
            elif path == "/api/ocr/history":
                rid = int(q.get("id", [0])[0] or 0)
                conn.execute("DELETE FROM ocr_records WHERE teacher_id=? AND id=?", (tid, rid))
                conn.commit()
                self.send_json(200, {"ok": True})
            elif path == "/api/materials":
                mid = int(q.get("id", [0])[0] or 0)
                row = conn.execute("SELECT stored_name FROM materials WHERE teacher_id=? AND id=?", (tid, mid)).fetchone()
                if row:
                    fp = os.path.join(UPLOAD_DIR, row["stored_name"])
                    if os.path.isfile(fp):
                        os.remove(fp)
                    conn.execute("DELETE FROM materials WHERE teacher_id=? AND id=?", (tid, mid))
                    conn.commit()
                self.send_json(200, {"ok": True})
            elif path == "/api/paper-templates":
                pt_id = int(q.get("id", [0])[0] or 0)
                row = conn.execute(
                    "SELECT id FROM paper_templates WHERE id=? AND teacher_id=?", (pt_id, tid)
                ).fetchone()
                if not row:
                    self.send_error_json(404, "模板不存在")
                    return
                conn.execute("DELETE FROM paper_templates WHERE id=?", (pt_id,))
                conn.commit()
                self.send_json(200, {"ok": True})
            elif path == "/api/assignments":
                aid = int(q.get("id", [0])[0] or 0)
                arow = conn.execute(
                    "SELECT id FROM assignments WHERE id=? AND teacher_id=?", (aid, tid)
                ).fetchone()
                if not arow:
                    self.send_error_json(404, "作业不存在")
                    return
                # 学生明细靠外键 CASCADE；answer_events.assignment_id 无外键，手动删
                conn.execute("DELETE FROM answer_events WHERE assignment_id=?", (aid,))
                conn.execute("DELETE FROM assignments WHERE id=?", (aid,))
                conn.commit()
                self.send_json(200, {"ok": True})
            else:
                self.send_error_json(404, "接口不存在")
        except Exception as e:
            self.send_error_json(500, "删除失败：%s" % e)
        finally:
            conn.close()


def main():
    init_db()
    run_startup_media_migration()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print("Nancy 老师英语题库已启动：http://%s:%d" % (HOST, PORT))
    print("数据库：MySQL 容器 %s@%s:%d/%s" % (db_layer.MYSQL_USER, db_layer.MYSQL_HOST, db_layer.MYSQL_PORT, db_layer.MYSQL_DB))
    print("登录校验：%s" % ("已关闭（默认管理员）" if AUTO_ADMIN else "已开启"))
    print("按 Ctrl+C 停止服务")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
