#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""MySQL 数据访问层（Docker 容器，纯 MySQL，不保留 SQLite 运行时）。

环境变量：MYSQL_HOST / MYSQL_PORT / MYSQL_USER / MYSQL_PASSWORD / MYSQL_DB
"""

import os

MYSQL_HOST = os.environ.get("MYSQL_HOST", "127.0.0.1")
MYSQL_PORT = int(os.environ.get("MYSQL_PORT", "3307"))
MYSQL_USER = os.environ.get("MYSQL_USER", "teach")
MYSQL_PASSWORD = os.environ.get("MYSQL_PASSWORD", "teach123456")
MYSQL_DB = os.environ.get("MYSQL_DB", "teach_web")


class Row:
    """兼容 sqlite3.Row：支持 row['col']、row[0]、row.keys()。"""

    def __init__(self, values, columns):
        self.values = tuple(values)
        self.columns = list(columns)

    def keys(self):
        return list(self.columns)

    def __getitem__(self, key):
        if isinstance(key, int):
            return self.values[key]
        if key in self.columns:
            return self.values[self.columns.index(key)]
        raise KeyError(key)

    def get(self, key, default=None):
        return self.values[self.columns.index(key)] if key in self.columns else default

    def __repr__(self):
        return "<Row %r>" % (dict(zip(self.columns, self.values)),)


def translate_placeholders(sql):
    """把 SQL 中字符串字面量之外的 ? 换成 MySQL 的 %s。"""
    if "?" not in sql:
        return sql
    out, i, n, quote = [], 0, len(sql), None
    while i < n:
        ch = sql[i]
        if quote:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(sql[i + 1]); i += 2; continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
        elif ch == "?":
            out.append("%s")
        else:
            out.append(ch)
        i += 1
    return "".join(out)


class DBCursor:
    def __init__(self, cur):
        self._cur = cur
        self.lastrowid = getattr(cur, "lastrowid", 0)

    def fetchone(self):
        row = self._cur.fetchone()
        if row is None:
            return None
        cols = [d[0] for d in (self._cur.description or [])]
        return Row(row, cols)

    def fetchall(self):
        rows = self._cur.fetchall()
        cols = [d[0] for d in (self._cur.description or [])]
        return [Row(r, cols) for r in rows]

    @property
    def rowcount(self):
        return self._cur.rowcount


class MySQLConn:
    def __init__(self):
        import pymysql
        self._conn = pymysql.connect(
            host=MYSQL_HOST, port=MYSQL_PORT, user=MYSQL_USER,
            password=MYSQL_PASSWORD, database=MYSQL_DB,
            charset="utf8mb4", autocommit=False,
            connect_timeout=10, read_timeout=60, write_timeout=60,
        )

    def execute(self, sql, params=()):
        cur = self._conn.cursor()
        cur.execute(translate_placeholders(sql), params or ())
        self.lastrowid = cur.lastrowid or 0
        return DBCursor(cur)

    def executemany(self, sql, seq):
        cur = self._conn.cursor()
        cur.executemany(translate_placeholders(sql), seq)
        return DBCursor(cur)

    def executescript(self, sql):
        for stmt in [s.strip() for s in sql.split(";") if s.strip()]:
            self.execute(stmt)
        self.commit()

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


MYSQL_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS teachers (
        id INT AUTO_INCREMENT PRIMARY KEY,
        username VARCHAR(64) NOT NULL UNIQUE,
        password_hash VARCHAR(128) NOT NULL,
        salt VARCHAR(64) NOT NULL,
        display_name VARCHAR(128) NOT NULL DEFAULT '',
        school VARCHAR(128) NOT NULL DEFAULT '',
        subject VARCHAR(64) NOT NULL DEFAULT '英语',
        note TEXT NOT NULL,
        last_active_student_id INT NOT NULL DEFAULT 0,
        created_at VARCHAR(32) NOT NULL,
        last_login_at VARCHAR(32) NOT NULL DEFAULT '',
        login_count INT NOT NULL DEFAULT 0,
        is_admin TINYINT(1) NOT NULL DEFAULT 0
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS sessions (
        token VARCHAR(128) PRIMARY KEY,
        teacher_id INT NOT NULL,
        created_at VARCHAR(32) NOT NULL,
        expires_at BIGINT NOT NULL,
        KEY idx_sessions_teacher (teacher_id),
        CONSTRAINT fk_sessions_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS students (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        name VARCHAR(128) NOT NULL,
        grade VARCHAR(64) NOT NULL DEFAULT '',
        class_name VARCHAR(64) NOT NULL DEFAULT '',
        note TEXT NOT NULL,
        created_at VARCHAR(32) NOT NULL,
        updated_at VARCHAR(32) NOT NULL,
        KEY idx_students_teacher (teacher_id),
        CONSTRAINT fk_students_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS questions (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        client_id VARCHAR(128) NOT NULL,
        stem_hash VARCHAR(64) NOT NULL DEFAULT '',
        stage VARCHAR(64) NOT NULL DEFAULT '',
        grade VARCHAR(64) NOT NULL DEFAULT '',
        difficulty VARCHAR(32) NOT NULL DEFAULT '基础',
        qtype VARCHAR(64) NOT NULL DEFAULT '选择题',
        category VARCHAR(64) NOT NULL DEFAULT '基础客观题',
        stem LONGTEXT NOT NULL,
        options_json LONGTEXT NOT NULL,
        answer LONGTEXT NOT NULL,
        analysis LONGTEXT NOT NULL,
        tags_json TEXT NOT NULL,
        level VARCHAR(32) NOT NULL DEFAULT '',
        image LONGTEXT NOT NULL,
        audio LONGTEXT NOT NULL,
        files_json LONGTEXT NOT NULL,
        source VARCHAR(64) NOT NULL DEFAULT 'manual',
        created_at VARCHAR(32) NOT NULL,
        updated_at VARCHAR(32) NOT NULL,
        UNIQUE KEY uq_questions_teacher_client (teacher_id, client_id),
        KEY idx_questions_teacher (teacher_id),
        KEY idx_questions_stem_hash (stem_hash),
        KEY idx_questions_filter (teacher_id, difficulty, qtype),
        CONSTRAINT fk_questions_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS open_records (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        student_id INT NOT NULL,
        title VARCHAR(255) NOT NULL DEFAULT '',
        filter_json TEXT NOT NULL,
        question_ids_json LONGTEXT NOT NULL,
        wrong_ids_json LONGTEXT NOT NULL,
        score INT NOT NULL DEFAULT 0,
        total INT NOT NULL DEFAULT 0,
        status VARCHAR(32) NOT NULL DEFAULT '未判分',
        opened_at VARCHAR(32) NOT NULL,
        updated_at VARCHAR(32) NOT NULL,
        KEY idx_records_teacher_student (teacher_id, student_id),
        CONSTRAINT fk_records_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
        CONSTRAINT fk_records_student FOREIGN KEY (student_id) REFERENCES students(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS materials (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        name VARCHAR(512) NOT NULL,
        stored_name VARCHAR(128) NOT NULL,
        mime VARCHAR(255) NOT NULL DEFAULT '',
        size BIGINT NOT NULL DEFAULT 0,
        grade VARCHAR(64) NOT NULL DEFAULT '',
        category VARCHAR(128) NOT NULL DEFAULT '',
        note TEXT NOT NULL,
        created_at VARCHAR(32) NOT NULL,
        kind VARCHAR(64) NOT NULL DEFAULT '',
        student_name VARCHAR(128) NOT NULL DEFAULT '',
        homework_status VARCHAR(64) NOT NULL DEFAULT '',
        score VARCHAR(32) NOT NULL DEFAULT '',
        feedback TEXT,
        graded_at VARCHAR(32) NOT NULL DEFAULT '',
        updated_at VARCHAR(32) NOT NULL DEFAULT '',
        KEY idx_materials_teacher (teacher_id),
        CONSTRAINT fk_materials_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS ocr_records (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        title VARCHAR(512) NOT NULL DEFAULT '',
        text LONGTEXT NOT NULL,
        engine VARCHAR(32) NOT NULL DEFAULT 'tesseract',
        created_at VARCHAR(32) NOT NULL,
        KEY idx_ocr_teacher (teacher_id),
        CONSTRAINT fk_ocr_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS ai_settings (
        id TINYINT PRIMARY KEY,
        base_url VARCHAR(512) NOT NULL DEFAULT '',
        api_key VARCHAR(512) NOT NULL DEFAULT '',
        model VARCHAR(128) NOT NULL DEFAULT '',
        updated_at VARCHAR(32) NOT NULL DEFAULT ''
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS knowledge_points (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        name VARCHAR(128) NOT NULL,
        parent_id INT NOT NULL DEFAULT 0,
        category VARCHAR(64) NOT NULL DEFAULT '',
        sort_order INT NOT NULL DEFAULT 0,
        created_at VARCHAR(32) NOT NULL,
        UNIQUE KEY uq_kp_teacher_name (teacher_id, name),
        KEY idx_kp_teacher (teacher_id),
        CONSTRAINT fk_kp_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS question_kp (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        question_id INT NOT NULL,
        kp_id INT NOT NULL,
        UNIQUE KEY uq_qkp_question_kp (question_id, kp_id),
        KEY idx_qkp_teacher_kp (teacher_id, kp_id),
        KEY idx_qkp_question (question_id),
        CONSTRAINT fk_qkp_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
        CONSTRAINT fk_qkp_question FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE,
        CONSTRAINT fk_qkp_kp FOREIGN KEY (kp_id) REFERENCES knowledge_points(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS regions (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        name VARCHAR(64) NOT NULL,
        parent_id INT NOT NULL DEFAULT 0,
        code VARCHAR(32) NOT NULL DEFAULT '',
        sort_order INT NOT NULL DEFAULT 0,
        created_at VARCHAR(32) NOT NULL,
        UNIQUE KEY uq_regions_teacher_name (teacher_id, name),
        KEY idx_regions_teacher (teacher_id),
        CONSTRAINT fk_regions_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS question_regions (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        question_id INT NOT NULL,
        region_id INT NOT NULL,
        UNIQUE KEY uq_qr_question_region (question_id, region_id),
        KEY idx_qr_teacher_region (teacher_id, region_id),
        CONSTRAINT fk_qr_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
        CONSTRAINT fk_qr_question FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE,
        CONSTRAINT fk_qr_region FOREIGN KEY (region_id) REFERENCES regions(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS question_grades (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        question_id INT NOT NULL,
        grade_code VARCHAR(16) NOT NULL,
        stage VARCHAR(32) NOT NULL DEFAULT '',
        grade_name VARCHAR(32) NOT NULL DEFAULT '',
        UNIQUE KEY uq_qg_question_code (question_id, grade_code),
        KEY idx_qg_teacher_code (teacher_id, grade_code),
        CONSTRAINT fk_qg_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
        CONSTRAINT fk_qg_question FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS textbooks (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        name VARCHAR(128) NOT NULL,
        stage VARCHAR(32) NOT NULL DEFAULT '',
        publisher VARCHAR(64) NOT NULL DEFAULT '',
        created_at VARCHAR(32) NOT NULL,
        UNIQUE KEY uq_textbooks_teacher_name (teacher_id, name, stage),
        KEY idx_textbooks_teacher (teacher_id),
        CONSTRAINT fk_textbooks_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS question_units (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        question_id INT NOT NULL,
        textbook_id INT NOT NULL,
        unit_no VARCHAR(32) NOT NULL DEFAULT '',
        unit_name VARCHAR(128) NOT NULL DEFAULT '',
        page_no VARCHAR(32) NOT NULL DEFAULT '',
        UNIQUE KEY uq_qu_question_book_unit (question_id, textbook_id, unit_no),
        KEY idx_qu_teacher_book (teacher_id, textbook_id),
        CONSTRAINT fk_qu_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
        CONSTRAINT fk_qu_question FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE,
        CONSTRAINT fk_qu_textbook FOREIGN KEY (textbook_id) REFERENCES textbooks(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS paper_bundles (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        title VARCHAR(255) NOT NULL,
        description TEXT,
        filters_json TEXT NOT NULL,
        settings_json TEXT NOT NULL,
        created_at VARCHAR(32) NOT NULL,
        updated_at VARCHAR(32) NOT NULL,
        KEY idx_bundles_teacher (teacher_id),
        CONSTRAINT fk_bundles_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS paper_items (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        bundle_id INT NOT NULL,
        question_id INT NOT NULL,
        order_no INT NOT NULL DEFAULT 0,
        score DECIMAL(6,1) NOT NULL DEFAULT 0,
        note VARCHAR(255) NOT NULL DEFAULT '',
        UNIQUE KEY uq_pi_bundle_question (bundle_id, question_id),
        KEY idx_pi_bundle_order (bundle_id, order_no),
        CONSTRAINT fk_pi_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
        CONSTRAINT fk_pi_bundle FOREIGN KEY (bundle_id) REFERENCES paper_bundles(id) ON DELETE CASCADE,
        CONSTRAINT fk_pi_question FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS question_usage (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        question_id INT NOT NULL,
        use_count INT NOT NULL DEFAULT 0,
        attempt_count INT NOT NULL DEFAULT 0,
        correct_count INT NOT NULL DEFAULT 0,
        last_used_at VARCHAR(32) NOT NULL DEFAULT '',
        updated_at VARCHAR(32) NOT NULL DEFAULT '',
        UNIQUE KEY uq_usage_question (question_id),
        KEY idx_usage_teacher (teacher_id),
        CONSTRAINT fk_usage_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
        CONSTRAINT fk_usage_question FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS assets (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        client_id VARCHAR(128) NOT NULL DEFAULT '',
        kind ENUM('image','audio','video','document','other') NOT NULL,
        storage_mode ENUM('local','remote','hybrid_full','hybrid_cache') NOT NULL DEFAULT 'local',
        upload_status ENUM('uploading','ok','failed') NOT NULL DEFAULT 'ok',
        local_path VARCHAR(512) NOT NULL DEFAULT '',
        remote_path VARCHAR(512) NOT NULL DEFAULT '',
        original_name VARCHAR(255) NOT NULL DEFAULT '',
        mime_type VARCHAR(128) NOT NULL DEFAULT '',
        size_bytes BIGINT NOT NULL DEFAULT 0,
        duration_sec DECIMAL(10,2) NOT NULL DEFAULT 0,
        width INT NOT NULL DEFAULT 0,
        height INT NOT NULL DEFAULT 0,
        sha256 CHAR(64) NOT NULL,
        meta_json LONGTEXT,
        local_cached_at VARCHAR(32) NOT NULL DEFAULT '',
        last_access_at VARCHAR(32) NOT NULL DEFAULT '',
        synced_at VARCHAR(32) NOT NULL DEFAULT '',
        created_at VARCHAR(32) NOT NULL DEFAULT '',
        updated_at VARCHAR(32) NOT NULL DEFAULT '',
        UNIQUE KEY uq_asset_hash (teacher_id, sha256),
        KEY idx_asset_kind (teacher_id, kind),
        KEY idx_asset_sync (teacher_id, synced_at),
        CONSTRAINT fk_asset_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS question_assets (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        question_id INT NOT NULL,
        asset_id INT NOT NULL,
        role ENUM('stem_image','stem_audio','passage_audio','analysis_video','attachment') NOT NULL,
        sort_order INT NOT NULL DEFAULT 0,
        created_at VARCHAR(32) NOT NULL DEFAULT '',
        UNIQUE KEY uq_qa (question_id, asset_id, role),
        KEY idx_qa_question (question_id),
        CONSTRAINT fk_qa_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
        CONSTRAINT fk_qa_question FOREIGN KEY (question_id) REFERENCES questions(id) ON DELETE CASCADE,
        CONSTRAINT fk_qa_asset FOREIGN KEY (asset_id) REFERENCES assets(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    """CREATE TABLE IF NOT EXISTS assignments (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        client_id VARCHAR(128) NOT NULL DEFAULT '',
        title VARCHAR(255) NOT NULL,
        code VARCHAR(12) NOT NULL,
        question_ids_json LONGTEXT NOT NULL,
        status ENUM('open','closed') NOT NULL DEFAULT 'open',
        created_at VARCHAR(32) NOT NULL DEFAULT '',
        updated_at VARCHAR(32) NOT NULL DEFAULT '',
        UNIQUE KEY uq_assign_code (code),
        KEY idx_assign_teacher (teacher_id),
        CONSTRAINT fk_assign_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    # 学生免登录匿名作答：以 (assignment_id, student_name) 为身份，不用 student_id 外键
    """CREATE TABLE IF NOT EXISTS assignment_students (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        assignment_id INT NOT NULL,
        student_name VARCHAR(128) NOT NULL,
        status ENUM('进行中','已提交') NOT NULL DEFAULT '进行中',
        score INT NOT NULL DEFAULT 0,
        total INT NOT NULL DEFAULT 0,
        started_at VARCHAR(32) NOT NULL DEFAULT '',
        submitted_at VARCHAR(32) NOT NULL DEFAULT '',
        UNIQUE KEY uq_as (assignment_id, student_name),
        KEY idx_as_teacher (teacher_id),
        CONSTRAINT fk_as_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE,
        CONSTRAINT fk_as_assign FOREIGN KEY (assignment_id) REFERENCES assignments(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    # 配卷模板（M3）：rules_json 存原始 dict JSON，同名允许（不强制唯一）
    """CREATE TABLE IF NOT EXISTS paper_templates (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        name VARCHAR(128) NOT NULL,
        stage VARCHAR(64) NOT NULL DEFAULT '',
        rules_json LONGTEXT NOT NULL,
        created_at VARCHAR(32) NOT NULL DEFAULT '',
        updated_at VARCHAR(32) NOT NULL DEFAULT '',
        KEY idx_pt_teacher (teacher_id),
        CONSTRAINT fk_pt_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    # assignment_id 不加外键（便于按作业聚合），删除作业时由服务层手动清理
    """CREATE TABLE IF NOT EXISTS answer_events (
        id BIGINT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        assignment_id INT NULL,
        student_name VARCHAR(128) NOT NULL DEFAULT '',
        question_id INT NOT NULL,
        is_correct TINYINT NOT NULL DEFAULT 0,
        answer_snapshot TEXT,
        time_spent_sec INT NOT NULL DEFAULT 0,
        answer_mode ENUM('assignment','practice','redo') NOT NULL DEFAULT 'assignment',
        created_at VARCHAR(32) NOT NULL DEFAULT '',
        KEY idx_ae_tsq (teacher_id, student_name, question_id),
        KEY idx_ae_question (teacher_id, question_id, is_correct),
        CONSTRAINT fk_ae_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
    # 学生自主学习进度：文档=滚动百分比(0-100)，题目课件=页码索引；唯一键防重，upsert 覆盖
    """CREATE TABLE IF NOT EXISTS course_progress (
        id INT AUTO_INCREMENT PRIMARY KEY,
        teacher_id INT NOT NULL,
        kind ENUM('doc','paper') NOT NULL,
        ref_id INT NOT NULL,
        grade VARCHAR(64) NOT NULL DEFAULT '',
        student_name VARCHAR(128) NOT NULL,
        pos VARCHAR(64) NOT NULL DEFAULT '0',
        updated_at VARCHAR(32) NOT NULL DEFAULT '',
        UNIQUE KEY uq_cp (kind, ref_id, grade, student_name),
        KEY idx_cp_student (teacher_id, grade, student_name),
        CONSTRAINT fk_cp_teacher FOREIGN KEY (teacher_id) REFERENCES teachers(id) ON DELETE CASCADE
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci""",
]


MYSQL_EXTRA_COLUMNS = {
    "materials": [
        ("kind", "VARCHAR(64) NOT NULL DEFAULT ''"),
        ("student_name", "VARCHAR(128) NOT NULL DEFAULT ''"),
        ("homework_status", "VARCHAR(64) NOT NULL DEFAULT ''"),
        ("score", "VARCHAR(32) NOT NULL DEFAULT ''"),
        ("feedback", "TEXT"),
        ("graded_at", "VARCHAR(32) NOT NULL DEFAULT ''"),
        ("updated_at", "VARCHAR(32) NOT NULL DEFAULT ''"),
        ("open_to_students", "TINYINT(1) NOT NULL DEFAULT 1"),
    ],
    "teachers": [("is_admin", "TINYINT(1) NOT NULL DEFAULT 0")],
    "questions": [("stem_hash", "VARCHAR(64) NOT NULL DEFAULT ''")],
    "assignments": [("deadline", "VARCHAR(32) NOT NULL DEFAULT ''")],
}


def init_schema(conn):
    """创建并升级全部 MySQL 表结构（幂等）。"""
    for ddl in MYSQL_SCHEMA:
        conn.execute(ddl)
    for table, cols in MYSQL_EXTRA_COLUMNS.items():
        existing = {r[0] for r in conn.execute(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s",
            (MYSQL_DB, table),
        ).fetchall()}
        for col, ddl in cols:
            if col not in existing:
                conn.execute("ALTER TABLE `%s` ADD COLUMN `%s` %s" % (table, col, ddl))
    conn.commit()
