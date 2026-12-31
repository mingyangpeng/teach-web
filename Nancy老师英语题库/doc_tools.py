#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""本地文档解析与 OCR 工具。

全部使用本机已有能力（textutil / pdftotext / pdftoppm / soffice / tesseract / Vision），
不依赖外网、不上传任何教学资料。

【跨平台部署说明】Linux 服务器需安装：
- LibreOffice（提供 soffice）：doc/docx/表格/演示文档解析，apt install libreoffice-core
- poppler（提供 pdftotext / pdftoppm）：PDF 文本提取与扫描版 OCR，apt install poppler-utils
未安装时的降级链见 doc_html / doc_text / pdf_text 的回退实现。
"""

import html
import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
import zipfile
from html.parser import HTMLParser
import xml.etree.ElementTree as ET

TEXT_EXTS = {
    ".txt", ".md", ".markdown", ".csv", ".json", ".log", ".xml", ".yaml",
    ".yml", ".ini", ".cfg", ".py", ".js", ".ts", ".css", ".sql", ".srt", ".vtt",
}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".heic"}
DOC_EXTS = {".doc", ".docx", ".rtf", ".odt", ".pages", ".wps"}
SHEET_EXTS = {".xls", ".xlsx", ".ods", ".numbers"}
SLIDE_EXTS = {".ppt", ".pptx", ".odp", ".key"}
WEB_EXTS = {".html", ".htm", ".mhtml"}
MEDIA_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".mp4", ".mov", ".webm", ".avi", ".mkv"}
ARCHIVE_EXTS = {".zip", ".rar", ".7z", ".tar", ".gz"}

ALLOWED_EXTS = (
    TEXT_EXTS | IMAGE_EXTS | DOC_EXTS | SHEET_EXTS | SLIDE_EXTS |
    WEB_EXTS | MEDIA_EXTS | ARCHIVE_EXTS | {".pdf", ".epub"}
)

PREVIEWABLE_EXTS = TEXT_EXTS | DOC_EXTS | SHEET_EXTS | SLIDE_EXTS | WEB_EXTS | {".pdf", ".epub"}

TOOLS = {
    "textutil": shutil.which("textutil"),
    "pdftotext": shutil.which("pdftotext"),
    "pdftoppm": shutil.which("pdftoppm"),
    "soffice": shutil.which("soffice"),
    "tesseract": shutil.which("tesseract"),
    "swiftc": shutil.which("swiftc"),
}


def ext_of(name):
    return os.path.splitext(str(name or ""))[1].lower()


def kind_of(name, mime=""):
    e = ext_of(name)
    if e in IMAGE_EXTS or str(mime).startswith("image/"):
        return "image"
    if e in MEDIA_EXTS or str(mime).startswith(("audio/", "video/")):
        return "audio" if (e in {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg"} or str(mime).startswith("audio/")) else "video"
    if e == ".pdf" or mime == "application/pdf":
        return "pdf"
    if e in DOC_EXTS or e in TEXT_EXTS or e in WEB_EXTS or e == ".epub":
        return "doc"
    if e in SHEET_EXTS or e in SLIDE_EXTS:
        return "sheet" if e in SHEET_EXTS else "slide"
    return "other"


def run(cmd, timeout=90, input_bytes=None):
    try:
        p = subprocess.run(cmd, input=input_bytes, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except (OSError, subprocess.TimeoutExpired) as e:
        return -1, b"", str(e).encode("utf-8")


def _run(cmd_list, timeout=90):
    """回退链专用执行器：命令不存在（FileNotFoundError）或执行失败返回 None，
    成功返回 stdout 字节串，便于调用方写成 `if _run(...) is None: 换下一个` 的回退链。"""
    try:
        p = subprocess.run(cmd_list, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, timeout=timeout)
        if p.returncode != 0:
            return None
        return p.stdout
    except (OSError, subprocess.TimeoutExpired):
        return None


def decode_text(raw):
    for enc in ("utf-8-sig", "utf-8", "gb18030", "big5", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


_ALLOWED_TAGS = {
    "p", "br", "div", "span", "h1", "h2", "h3", "h4", "h5", "h6",
    "b", "strong", "i", "em", "u", "s", "sub", "sup", "small", "mark",
    "ul", "ol", "li", "table", "thead", "tbody", "tfoot", "tr", "td", "th",
    "blockquote", "pre", "code", "hr", "a", "img", "figure", "figcaption",
}
_ALLOWED_ATTRS = {
    "a": {"href", "title", "target", "rel"},
    "img": {"src", "alt", "title", "width", "height"},
    "td": {"colspan", "rowspan", "align"},
    "th": {"colspan", "rowspan", "align"},
    "div": {"style"},
    "span": {"style"},
    "p": {"style"},
    "h1": {"style"}, "h2": {"style"}, "h3": {"style"}, "h4": {"style"},
}
_SAFE_STYLE = re.compile(r"^\s*(text-align|font-weight|font-style|color|background-color|margin|padding|font-size)\s*:\s*[\w#%,.\s()-]+;?\s*$", re.I)


class _Sanitizer(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.out = []
        self.skip_depth = 0
        self.blocked = {"script", "style", "iframe", "object", "embed", "form", "input", "button", "meta", "link", "svg", "math"}
        self.void = {"meta", "link", "input", "embed", "br", "img", "hr", "base", "col", "area", "source", "param", "track", "wbr"}

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        if tag in self.blocked:
            if tag not in self.void:
                self.skip_depth += 1
            return
        if self.skip_depth or tag not in _ALLOWED_TAGS:
            return
        safe = []
        for k, v in attrs:
            k = (k or "").lower()
            v = v or ""
            if k not in _ALLOWED_ATTRS.get(tag, set()):
                continue
            if k in ("href", "src"):
                if re.match(r"^\s*(javascript|data|vbscript):", v, re.I):
                    continue
                if k == "src" and not re.match(r"^(data:image/|https?://|/files/)", v, re.I):
                    continue
                if k == "href" and not re.match(r"^(https?://|/files/|#)", v, re.I):
                    continue
            if k == "style" and not _SAFE_STYLE.match(v):
                continue
            safe.append('%s="%s"' % (k, html.escape(v, quote=True)))
        attr_str = (" " + " ".join(safe)) if safe else ""
        self.out.append("<%s%s>" % (tag, attr_str))

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag in self.blocked:
            if tag not in self.void:
                self.skip_depth = max(0, self.skip_depth - 1)
            return
        if self.skip_depth or tag not in _ALLOWED_TAGS:
            return
        self.out.append("</%s>" % tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag.lower() not in self.blocked and tag.lower() in _ALLOWED_TAGS:
            self.out.append("</%s>" % tag.lower())

    def handle_data(self, data):
        if not self.skip_depth:
            self.out.append(html.escape(data))

    def result(self):
        return "".join(self.out)


def sanitize_html(raw_html):
    s = _Sanitizer()
    try:
        s.feed(raw_html)
        s.close()
        return s.result()
    except Exception:
        return "<pre>" + html.escape(raw_html[:200000]) + "</pre>"


def html_to_text(raw_html):
    text = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", raw_html, flags=re.I | re.S)
    text = re.sub(r"<br\s*/?>|</p>|</div>|</tr>|</h[1-6]>", "\n", text, flags=re.I)
    text = re.sub(r"</t[dh]>", "\t", text, flags=re.I)
    text = re.sub(r"<[^>]+>", "", text)
    return html.unescape(text)


def _docx_html_zip(path):
    """Python 标准库解析 docx（textutil 不可用时的兜底）。"""
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml")
    except Exception:
        return ""
    root = ET.fromstring(xml)
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    lines = []
    for p in root.iter(ns + "p"):
        txt = "".join(t.text or "" for t in p.iter(ns + "t"))
        if txt.strip():
            lines.append("<p>" + html.escape(txt) + "</p>")
    return "".join(lines)


def _docx_text_zip(path):
    """纯 Python 最后兜底：docx 是 zip，直接读 word/document.xml 去标签提取段落文本。"""
    try:
        with zipfile.ZipFile(path) as z:
            xml = z.read("word/document.xml")
        root = ET.fromstring(xml)
    except Exception:
        return ""
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    lines = []
    for p in root.iter(ns + "p"):
        txt = "".join(t.text or "" for t in p.iter(ns + "t"))
        if txt.strip():
            lines.append(txt)
    return "\n".join(lines)


def _textutil_convert(path, fmt="html"):
    """textutil 转换（macOS 专属）；未安装或失败返回空串，交给回退链下一环。"""
    if not TOOLS["textutil"]:
        return ""
    out = _run([TOOLS["textutil"], "-convert", fmt, "-stdout", path], timeout=60)
    return decode_text(out) if out is not None else ""


def _soffice_convert(path, tmpdir, fmt="html"):
    """soffice headless 转换（Linux 部署主通道）；未安装或失败返回空串。

    outdir 为可写临时目录；soffice 产物文件名与输入文件 basename 同名（仅扩展名变化），
    转换完成后读取产物返回，编码统一走 decode_text，样式/标签清洗由上层 sanitize_html 完成。
    """
    if not TOOLS["soffice"]:
        return ""
    profile = os.path.join(tmpdir, "lo_profile")
    outdir = os.path.join(tmpdir, "out")
    os.makedirs(outdir, exist_ok=True)
    out = _run([TOOLS["soffice"], "-env:UserInstallation=file://" + profile,
                "--headless", "--convert-to", fmt, "--outdir", outdir, path],
               timeout=90)
    if out is None:
        return ""
    ext = ".htm" if str(fmt).lower().startswith("html") else ".txt"
    for fn in os.listdir(outdir):
        if fn.lower().endswith(ext):
            with open(os.path.join(outdir, fn), "rb") as f:
                return decode_text(f.read())
    return ""


def doc_html(path, ext=""):
    """doc/docx → html 回退链：textutil(macOS) → soffice(Linux) → docx 纯 Python 兜底 → 空串。

    返回空串时上层应走 text 分支（doc_text）降级。
    """
    raw = _textutil_convert(path, "html")
    if not raw:
        tmpdir = tempfile.mkdtemp(prefix="docconv_")
        try:
            raw = _soffice_convert(path, tmpdir, "html")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
    if not raw and ext == ".docx":
        raw = _docx_html_zip(path)
    return raw


def doc_text(path, ext=""):
    """doc/docx → 纯文本回退链：textutil -convert txt → soffice --convert-to txt:Text
    → docx 纯 Python 兜底（zipfile 读 word/document.xml）→ 空串。"""
    txt = _textutil_convert(path, "txt")
    if not txt.strip():
        tmpdir = tempfile.mkdtemp(prefix="docconv_")
        try:
            txt = _soffice_convert(path, tmpdir, "txt:Text")
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
    if not txt.strip() and ext == ".docx":
        txt = _docx_text_zip(path)
    return txt.strip()


def _epub_html(path):
    try:
        with zipfile.ZipFile(path) as z:
            names = sorted(n for n in z.namelist() if n.lower().endswith((".xhtml", ".html", ".htm")))
            parts = [decode_text(z.read(n)) for n in names[:200]]
        return "".join(parts)
    except Exception:
        return ""


def _markdown_html(text):
    lines = text.splitlines()
    out, in_pre = [], False
    for line in lines:
        if line.strip().startswith("```"):
            out.append("</pre>" if in_pre else "<pre class='doc-pre'>")
            in_pre = not in_pre
            continue
        if in_pre:
            out.append(html.escape(line) + "\n")
            continue
        m = re.match(r"^(#{1,6})\s+(.*)$", line)
        if m:
            lvl = len(m.group(1))
            out.append("<h%d>%s</h%d>" % (lvl, html.escape(m.group(2)), lvl))
            continue
        s = html.escape(line)
        s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"`(.+?)`", r"<code>\1</code>", s)
        out.append("<p>%s</p>" % s)
    if in_pre:
        out.append("</pre>")
    return "".join(out)


POPPLER_HINT = "未安装 pdftotext（poppler），无法提取 PDF 文本；请安装：Linux `sudo apt install poppler-utils`，macOS `brew install poppler`"


def pdf_text(path, max_chars=400000):
    if not TOOLS["pdftotext"]:
        return ""
    rc, out, _ = run([TOOLS["pdftotext"], "-layout", path, "-"], timeout=60)
    if rc != 0:
        return ""
    return decode_text(out)[:max_chars]


def preview_file(path, name):
    """返回页面内预览所需的结构：{kind, html, text, scanned, message}"""
    e = ext_of(name)
    res = {"kind": kind_of(name), "html": "", "text": "", "scanned": False, "message": ""}
    if not os.path.isfile(path):
        res["message"] = "文件不存在"
        return res
    if e == ".pdf":
        if not TOOLS["pdftotext"]:
            res["kind"] = "pdf"
            res["message"] = POPPLER_HINT
            return res
        txt = pdf_text(path)
        res["kind"] = "pdf"
        res["text"] = txt
        res["scanned"] = len(txt.strip()) < 20
        return res
    if e in IMAGE_EXTS or e in MEDIA_EXTS or e in ARCHIVE_EXTS:
        return res
    if e in TEXT_EXTS:
        with open(path, "rb") as f:
            txt = decode_text(f.read()[:2 * 1024 * 1024])
        res["text"] = txt
        res["html"] = _markdown_html(txt) if e in (".md", ".markdown") else "<pre class='doc-pre'>" + html.escape(txt) + "</pre>"
        return res
    if e in WEB_EXTS:
        with open(path, "rb") as f:
            raw = decode_text(f.read()[:2 * 1024 * 1024])
        res["html"] = sanitize_html(raw)
        res["text"] = html_to_text(raw)
        return res
    if e == ".epub":
        raw = _epub_html(path)
        res["html"] = sanitize_html(raw)
        res["text"] = html_to_text(raw)
        return res
    if e in DOC_EXTS:
        raw = doc_html(path, e)
        if not raw:
            # html 回退链全部失败 → 走 text 分支降级
            txt = doc_text(path, e)
            if txt:
                res["html"] = "<pre class='doc-pre'>" + html.escape(txt) + "</pre>"
                res["text"] = txt
                return res
            res["message"] = "暂时无法解析该文档格式，请下载后查看"
            return res
        res["html"] = sanitize_html(raw)
        res["text"] = html_to_text(res["html"]).strip()
        return res
    if e in SHEET_EXTS or e in SLIDE_EXTS:
        tmpdir = tempfile.mkdtemp(prefix="docprev_")
        try:
            raw = _soffice_convert(path, tmpdir)
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
        if not raw:
            res["message"] = "暂时无法解析该表格/演示文档，请下载后查看"
            return res
        res["html"] = sanitize_html(raw)
        res["text"] = html_to_text(res["html"]).strip()
        return res
    res["message"] = "该格式不支持页面内预览，可下载后打开"
    return res


# ---------- 本地 OCR ----------
_VISION_SRC = '''import Foundation
import Vision
import AppKit

let args = CommandLine.arguments
guard args.count > 1 else { fputs("usage: vision_ocr <image>\\n", stderr); exit(2) }
let url = URL(fileURLWithPath: args[1])
guard let image = NSImage(contentsOf: url),
      let cg = image.cgImage(forProposedRect: nil, context: nil, hints: nil) else {
    fputs("cannot read image\\n", stderr); exit(3)
}
let req = VNRecognizeTextRequest()
req.recognitionLevel = .accurate
req.recognitionLanguages = ["zh-Hans", "en-US"]
req.usesLanguageCorrection = true
let handler = VNImageRequestHandler(cgImage: cg, options: [:])
do {
    try handler.perform([req])
    for obs in req.results ?? [] {
        if let top = obs.topCandidates(1).first { print(top.string) }
    }
} catch { fputs("ocr error: \\(error)\\n", stderr); exit(4) }
'''


def _ocr_tmp_dir(base_dir):
    d = os.path.join(base_dir, ".ocr_tmp")
    os.makedirs(d, exist_ok=True)
    return d


def _vision_binary(base_dir):
    target = os.path.join(base_dir, ".vision_ocr")
    if os.path.isfile(target) and os.access(target, os.X_OK):
        return target
    if not TOOLS["swiftc"]:
        return ""
    src = os.path.join(base_dir, ".vision_ocr.swift")
    with open(src, "w", encoding="utf-8") as f:
        f.write(_VISION_SRC)
    rc, _, _ = run([TOOLS["swiftc"], "-O", src, "-o", target], timeout=180)
    try:
        os.remove(src)
    except OSError:
        pass
    return target if rc == 0 and os.path.isfile(target) else ""


def ocr_single_image(img_path, base_dir, engine="tesseract"):
    if engine == "vision":
        binary = _vision_binary(base_dir)
        if binary:
            rc, out, _ = run([binary, img_path], timeout=60)
            if rc == 0:
                return decode_text(out).strip()
    if TOOLS["tesseract"]:
        rc, out, _ = run([TOOLS["tesseract"], img_path, "stdout", "-l", "chi_sim+eng", "--psm", "6"], timeout=90)
        if rc == 0:
            return decode_text(out).strip()
    return ""


def ocr_image_bytes(raw, ext, base_dir, engine="tesseract"):
    if not raw:
        return "", "图片内容为空"
    if not TOOLS["tesseract"] and engine != "vision":
        return "", "本机未安装 tesseract，无法识别"
    tmpdir = tempfile.mkdtemp(prefix="ocrimg_", dir=_ocr_tmp_dir(base_dir))
    try:
        img_path = os.path.join(tmpdir, "page" + (ext or ".png"))
        with open(img_path, "wb") as f:
            f.write(raw)
        text = ocr_single_image(img_path, base_dir, engine)
        if not text:
            return "", "未能识别出文字，可尝试换更清晰的图片或切换识别引擎"
        return text, ""
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def ocr_pdf_file(path, base_dir, engine="tesseract", max_pages=20):
    if not TOOLS["pdftoppm"]:
        return "", "本机未安装 pdftoppm，无法识别扫描版 PDF"
    tmpdir = tempfile.mkdtemp(prefix="ocrpdf_", dir=_ocr_tmp_dir(base_dir))
    try:
        prefix = os.path.join(tmpdir, "p")
        rc, _, err = run([TOOLS["pdftoppm"], "-r", "200", "-png", "-f", "1", "-l", str(max_pages), path, prefix], timeout=180)
        if rc != 0:
            return "", "PDF 渲染失败：" + decode_text(err)[:200]
        pages = sorted(n for n in os.listdir(tmpdir) if n.endswith(".png"))
        parts = []
        for i, fn in enumerate(pages, 1):
            t = ocr_single_image(os.path.join(tmpdir, fn), base_dir, engine)
            parts.append("【第 %d 页】\n%s" % (i, t) if len(pages) > 1 else t)
        return "\n\n".join(parts), ("" if parts else "未能识别出文字")
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------- 可选 AI 接口（OpenAI 兼容 / Ollama） ----------
def ai_chat(config, system_prompt, user_prompt, timeout=120):
    base = str(config.get("base_url") or "").strip().rstrip("/")
    key = str(config.get("api_key") or "").strip()
    model = str(config.get("model") or "").strip()
    if not base or not model:
        raise ValueError("请先配置 AI 接口地址与模型名称")
    if not re.match(r"^https?://", base, re.I):
        raise ValueError("AI 接口地址需以 http:// 或 https:// 开头")
    url = base if base.endswith("/chat/completions") else base + "/chat/completions"
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.3,
        "stream": False,
    }
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")[:300]
        raise ValueError("AI 接口返回 %d：%s" % (e.code, detail))
    except Exception as e:
        raise ValueError("AI 调用失败：" + str(e))
    try:
        return data["choices"][0]["message"]["content"].strip()
    except Exception:
        raise ValueError("AI 返回格式异常，请检查模型是否支持 chat/completions")
