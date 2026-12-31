#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地媒体资产存储模块（题目配图 / 音频 / 视频等）。

- 扩展名白名单归类 kind：image / audio / video，其余一律拒绝
- 按 (teacher_id, sha256) 内容去重，命中直接复用已有资产
- 落盘路径：data/assets/{kind}/{yyyy-mm}/{sha256 前 16 位}.{ext}
- local_path 记录相对 ASSET_ROOT（即 data/assets/）的路径
"""

import hashlib
import mimetypes
import os
import secrets
import time

import db_layer

APP_DIR = os.path.dirname(os.path.abspath(__file__))
ASSET_ROOT = os.path.join(APP_DIR, "data", "assets")

# 各 kind 允许的扩展名白名单（小写、不带点）
KIND_EXTS = {
    "image": {"jpg", "jpeg", "png", "gif", "webp"},
    "audio": {"mp3", "m4a", "wav", "ogg"},
    "video": {"mp4", "mov"},
}
EXT_KIND = {}
for _kind, _exts in KIND_EXTS.items():
    for _e in _exts:
        EXT_KIND[_e] = _kind


def ext_of(name):
    """取文件扩展名（小写、不带点）。"""
    return os.path.splitext(str(name or ""))[1].lstrip(".").lower()


def kind_of(name):
    """按扩展名归类 kind，不在白名单内返回 None。"""
    return EXT_KIND.get(ext_of(name))


def guess_mime(name, mime=""):
    mime = str(mime or "").strip()
    if mime:
        return mime
    return mimetypes.guess_type(str(name or ""))[0] or "application/octet-stream"


def local_abs_path(row):
    """资产行 → 本地文件绝对路径。"""
    return os.path.join(ASSET_ROOT, str(row["local_path"] or ""))


def asset_to_dict(row):
    """资产行对象 → 前端 dict（url 固定走 /api/assets/file）。"""
    return {
        "id": row["id"],
        "client_id": row["client_id"],
        "kind": row["kind"],
        "original_name": row["original_name"],
        "mime_type": row["mime_type"],
        "size_bytes": int(row["size_bytes"] or 0),
        "storage_mode": row["storage_mode"],
        "url": "/api/assets/file?id=%d" % row["id"],
    }


def save_asset(conn, tid, name, mime, raw_bytes):
    """保存一份媒体资产：ext 校验 → sha256 去重 → 落盘 → 入库，返回 asset dict。

    非白名单扩展名抛 ValueError（由调用方转 400）。
    """
    kind = kind_of(name)
    ext = ext_of(name)
    if not kind:
        raise ValueError("不支持的文件类型：" + ("." + ext if ext else "无扩展名"))
    raw_bytes = bytes(raw_bytes or b"")
    sha = hashlib.sha256(raw_bytes).hexdigest()
    row = conn.execute("SELECT * FROM assets WHERE teacher_id=? AND sha256=?", (tid, sha)).fetchone()
    if row:
        # 内容去重：同一教师上传过相同内容，直接复用已有资产
        return asset_to_dict(row)
    sub = time.strftime("%Y-%m")
    rel = "%s/%s/%s.%s" % (kind, sub, sha[:16], ext)
    os.makedirs(os.path.join(ASSET_ROOT, kind, sub), exist_ok=True)
    with open(os.path.join(ASSET_ROOT, rel), "wb") as f:
        f.write(raw_bytes)
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    conn.execute(
        """INSERT INTO assets(teacher_id,client_id,kind,storage_mode,upload_status,local_path,
           original_name,mime_type,size_bytes,sha256,last_access_at,created_at,updated_at)
           VALUES(?,?,?,'local','ok',?,?,?,?,?,?,?,?)""",
        (tid, secrets.token_hex(8), kind, rel,
         os.path.basename(str(name or "asset")), guess_mime(name, mime),
         len(raw_bytes), sha, stamp, stamp, stamp),
    )
    row = conn.execute("SELECT * FROM assets WHERE teacher_id=? AND sha256=?", (tid, sha)).fetchone()
    return asset_to_dict(row)


def delete_local_file(row):
    """删除资产对应的本地文件，返回是否实际删除。"""
    fp = local_abs_path(row)
    if os.path.isfile(fp):
        try:
            os.remove(fp)
            return True
        except OSError:
            return False
    return False
