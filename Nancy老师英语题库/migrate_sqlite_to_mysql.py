#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""一次性历史数据导入工具：从旧版 SQLite 文件（data/question_bank.db）导入 Docker MySQL。

仅用于历史数据搬迁，运行时不再使用 SQLite。
用法：python3 migrate_sqlite_to_mysql.py
"""

import importlib
import os
import sqlite3
import sys

import pymysql

import db_layer
import server

APP_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_FILE = os.path.join(APP_DIR, ".env")


def load_env():
    if not os.path.isfile(ENV_FILE):
        return
    with open(ENV_FILE, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())
    importlib.reload(db_layer)


def main():
    load_env()
    src = os.path.join(APP_DIR, "data", "question_bank.db")
    if not os.path.isfile(src):
        print("没有找到 SQLite 数据库：%s" % src)
        return 1
    sconn = sqlite3.connect(src)
    sconn.row_factory = sqlite3.Row
    mconn = db_layer.MySQLConn()
    mconn.execute("SET FOREIGN_KEY_CHECKS=0")
    mconn.commit()
    db_layer.init_schema(mconn)

    tables = ["teachers", "students", "questions", "open_records", "materials", "ai_settings", "sessions"]
    for t in tables:
        cols = [r["COLUMN_NAME"] for r in mconn.execute(
            "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s",
            (db_layer.MYSQL_DB, t),
        ).fetchall()]
        existing = mconn.execute("SELECT COUNT(*) FROM `%s`" % t).fetchone()[0]
        rows = sconn.execute("SELECT * FROM `%s`" % t).fetchall()
        if existing:
            print("%-14s 目标已有 %d 行，跳过（保留现有数据）" % (t, existing))
            continue
        if not rows:
            print("%-14s 源表为空，跳过" % t)
            continue
        use_cols = [c for c in cols if c in rows[0].keys()]
        placeholders = ",".join(["%s"] * len(use_cols))
        sql = "INSERT INTO `%s` (%s) VALUES (%s)" % (
            t, ",".join("`%s`" % c for c in use_cols), placeholders)
        data = [tuple(r[c] for c in use_cols) for r in rows]
        mconn.executemany(sql, data)
        mconn.commit()
        print("%-14s 已迁移 %d 行" % (t, len(data)))

    mconn.execute("SET FOREIGN_KEY_CHECKS=1")
    mconn.commit()
    mconn.close()
    sconn.close()
    print("迁移完成。上传文件继续沿用 ./data/uploads/，无需迁移。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
