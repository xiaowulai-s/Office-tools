#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
extract.py — 多格式内容提取器（file_finder 核心库之二）

支持：
  .pdf                PyMuPDF 逐页文本（快、稳）
  .docx/.xlsx/.pptx   zip 内 XML 文本节点通用解析（无需安装 Office）
  .doc/.xls/.ppt      COM 调本机 Office 批量提取（未装 Office 自动跳过）
  .txt/.md/.csv/.log  编码探测（BOM -> utf-8 -> gbk -> 兜底替换）
  代码文件            同纯文本处理
  .rtf                粗解析（去控制词）
  图片                不在此处理（OCR 属 vision.py）

返回统一结构 {text, method, note}；提取失败 text=None，note 说明原因。
所有文本超过 core.MAX_TEXT_CHARS 截断。
"""

import io
import os
import re
import zipfile
import xml.etree.ElementTree as ET

import core

try:
    import pymupdf
except ImportError:      # pragma: no cover
    pymupdf = None


# ---------------- 纯文本 ----------------

def _read_text_file(path):
    raw = open(path, "rb").read()
    if not raw:
        return "", "utf-8"
    # BOM
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", "replace"), "utf-8-sig"
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", "replace"), "utf-16"
    # 无 BOM 依次严格尝试
    for enc in ("utf-8", "gbk"):
        try:
            return raw.decode(enc), enc
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", "replace"), "latin-1"


_BINARY_HINT = re.compile(rb"[\x00-\x08\x0e-\x1f]")


def _looks_binary(raw_head):
    if not raw_head:
        return False
    bad = len(_BINARY_HINT.findall(raw_head))
    return bad / max(1, len(raw_head)) > 0.05


# ---------------- OOXML（docx/xlsx/pptx） ----------------

def _ooxml_text(path):
    """通用提取 zip 内 word/ppt/xl 目录 XML 的 <t> 文本节点。"""
    chunks = []
    try:
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                fn = info.filename.lower()
                if not fn.endswith(".xml"):
                    continue
                if not (fn.startswith(("word/", "ppt/", "xl/"))
                        or fn in ("docProps/core.xml", "docProps/app.xml")):
                    continue
                # 样式/主题/属性不含正文文本，跳过减小噪音
                if any(s in fn for s in ("theme", "styles", "websettings",
                                         "fonttable", "settings", "vml")):
                    continue
                try:
                    with z.open(info) as f:
                        root = ET.parse(f).getroot()
                except ET.ParseError:
                    continue
                for el in root.iter():
                    if el.tag.endswith("}t") and el.text:
                        chunks.append(el.text)
                    elif el.tag.endswith("}p") or el.tag.endswith("}br"):
                        chunks.append("\n")
    except (zipfile.BadZipFile, KeyError, OSError):
        return None, "损坏的 Office 文件"
    text = "\n".join(chunks)
    # 压缩连续空行
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text, "ooxml"


# ---------------- PDF ----------------

def _pdf_text(path):
    if pymupdf is None:
        return None, "缺少 pymupdf"
    try:
        doc = pymupdf.open(path)
    except Exception as e:
        return None, f"无法打开 PDF: {e}"
    try:
        if doc.needs_pass:
            return None, "PDF 已加密"
        pages = []
        for p in doc:
            pages.append(p.get_text("text"))
        return "\n".join(pages), "pymupdf"
    finally:
        doc.close()


# ---------------- RTF 粗解析 ----------------

_RTF_CTRL = re.compile(r"\\'([0-9a-fA-F]{2})|\\([a-zA-Z]+)(-?\d+)? ?|[{}]|\\\*")


def _rtf_text(path):
    text, _ = _read_text_file(path)
    # \'xx 十六进制字节按 gbk/latin 解码常见中文 RTF；粗处理
    def repl(m):
        if m.group(1):
            try:
                return bytes([int(m.group(1), 16)]).decode("gbk", "ignore")
            except ValueError:
                return ""
        return " " if m.group(2) in ("par", "line") else ""
    out = _RTF_CTRL.sub(repl, text)
    return out, "rtf"


# ---------------- 老格式 doc/xls/ppt：COM ----------------

class OfficeCom:
    """批量提取 .doc/.xls/.ppt 的上下文管理器。

    每种格式只启动一个 Office 实例，避免逐文件启动的开销。
    未安装 Office 时可用性检测为 False。
    """

    def __init__(self):
        self._apps = {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()

    def close(self):
        for kind, app in self._apps.items():
            try:
                app.Quit()
            except Exception:
                pass
        self._apps = {}

    def _app(self, kind):
        if kind in self._apps:
            return self._apps[kind]
        import win32com.client
        prog = {"word": "Word.Application",
                "excel": "Excel.Application",
                "ppt": "PowerPoint.Application"}[kind]
        app = win32com.client.DispatchEx(prog)
        try:
            app.Visible = False
        except Exception:
            pass
        if kind == "excel":
            app.DisplayAlerts = False
        self._apps[kind] = app
        return app

    def available(self, kind):
        try:
            self._app(kind)
            return True
        except Exception:
            return False

    def extract(self, kind, path):
        """返回文本或 None（note 在异常里）。"""
        path = os.path.abspath(path)
        if kind == "word":
            return self._word(path)
        if kind == "excel":
            return self._excel(path)
        if kind == "ppt":
            return self._ppt(path)
        raise ValueError(kind)

    def _word(self, path):
        app = self._app("word")
        doc = app.Documents.Open(path, ReadOnly=True, AddToRecentFiles=False)
        try:
            return str(doc.Content.Text)
        finally:
            doc.Close(False)

    def _excel(self, path):
        app = self._app("excel")
        wb = app.Workbooks.Open(path, ReadOnly=True)
        try:
            parts = []
            for ws in wb.Worksheets:
                used = ws.UsedRange
                vals = used.Value2
                if vals is None:
                    continue
                if not isinstance(vals, tuple):
                    vals = ((vals,),)
                for row in vals[:20000]:
                    if not isinstance(row, tuple):
                        row = (row,)
                    line = "\t".join("" if v is None else str(v)
                                     for v in row).rstrip("\t")
                    if line.strip():
                        parts.append(line)
            return "\n".join(parts)
        finally:
            wb.Close(False)

    def _ppt(self, path):
        app = self._app("ppt")
        prs = app.Presentations.Open(path, ReadOnly=True, Untitled=False,
                                     WithWindow=False)
        try:
            parts = []
            for i, slide in enumerate(prs.Slides, 1):
                parts.append(f"\n[第 {i} 页]\n")
                for shape in slide.Shapes:
                    if shape.HasTextFrame:
                        t = shape.TextFrame.TextRange().Text
                        if t and t.strip():
                            parts.append(str(t))
            return "\n".join(parts)
        finally:
            prs.Close()


_COM_EXTRACTORS = {".doc": "word", ".xls": "excel", ".ppt": "ppt"}

# Office COM 全局单例：每种格式只启动一个 Office 实例并跨文件复用。
# 之前每次 extract_text 都 DispatchEx 新开 Word/Excel/PPT 进程，
# 数千个老格式文件 = 数千次进程启动，是扫描慢的主要元凶。
_com_singleton = None
_com_available = {}          # kind -> bool（一次探测，后续复用）


def get_com():
    global _com_singleton
    if _com_singleton is None:
        _com_singleton = OfficeCom()
    return _com_singleton


def close_com():
    global _com_singleton
    if _com_singleton is not None:
        _com_singleton.close()
        _com_singleton = None
        _com_available.clear()


# 提取文本大小上限：超大的文档/表格直接跳过（解析耗时且价值低）
MAX_EXTRACT_FILE_MB = 30


# ---------------- 统一入口 ----------------

def extract_text(path):
    """按扩展名提取文本。返回 {text, method, note}；失败 text=None。"""
    ext = os.path.splitext(path)[1].lower()
    text, method, note = None, "", ""

    try:
        try:
            if os.path.getsize(path) > MAX_EXTRACT_FILE_MB * 1024 * 1024:
                return {"text": None, "method": "", "note": "文件过大，跳过内容提取"}
        except OSError:
            pass
        if ext == ".pdf":
            text, method = _pdf_text(path)
        elif ext in (".docx", ".xlsx", ".pptx"):
            text, method = _ooxml_text(path)
        elif ext == ".rtf":
            text, method = _rtf_text(path)
        elif ext in _COM_EXTRACTORS:
            com = get_com()
            kind = _COM_EXTRACTORS[ext]
            if kind not in _com_available:
                _com_available[kind] = com.available(kind)
            if _com_available[kind]:
                text = com.extract(kind, path)
                method = "com-" + kind
            else:
                note = "本机未安装 Office，无法提取老格式内容"
        elif ext in core.TEXT_EXTRACTABLE:      # txt/md/csv/log/代码
            raw_head = open(path, "rb").read(4096)
            if _looks_binary(raw_head):
                note = "疑似二进制文件，跳过文本提取"
            else:
                text, method = _read_text_file(path)
        else:
            note = "该类型不做内容提取"
    except PermissionError:
        note = "无读取权限"
    except OSError as e:
        note = f"读取失败: {e}"
    except Exception as e:
        note = f"提取异常: {type(e).__name__}: {e}"

    if text is not None:
        text = text.replace("\x00", "").strip()
        if len(text) > core.MAX_TEXT_CHARS:
            text = text[:core.MAX_TEXT_CHARS] + "\n…[截断]"
        if not text:
            note = note or "无文本内容"
            text = None

    return {"text": text, "method": method, "note": note}


# ---------------- selftest ----------------

def selftest():
    """构造临时文件验证各格式提取。"""
    import tempfile
    d = tempfile.mkdtemp(prefix="ff_extract_")

    # txt
    p = os.path.join(d, "a.txt")
    open(p, "w", encoding="gbk").write("预算报告 2026 年度\n第二行中文内容")
    r = extract_text(p)
    assert r["text"] and "预算报告" in r["text"], r

    # docx（手工构造最小包）
    p = os.path.join(d, "b.docx")
    doc_xml = ("<?xml version='1.0'?><w:document xmlns:w='urn:x'>"
               "<w:body><w:p><w:r><w:t>会议纪要</w:t></w:r></w:p>"
               "<w:p><w:r><w:t>项目验收通过</w:t></w:r></w:p></w:body></w:document>")
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("word/document.xml", doc_xml)
    r = extract_text(p)
    assert "会议纪要" in r["text"] and "项目验收通过" in r["text"], r

    # xlsx sharedStrings
    p = os.path.join(d, "c.xlsx")
    ss = ("<?xml version='1.0'?><sst xmlns='urn:x'>"
          "<si><t>员工姓名</t></si><si><t>张三丰</t></si></sst>")
    with zipfile.ZipFile(p, "w") as z:
        z.writestr("xl/sharedStrings.xml", ss)
    r = extract_text(p)
    assert "员工姓名" in r["text"] and "张三丰" in r["text"], r

    # pdf
    p = os.path.join(d, "d.pdf")
    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 200), "Hello FileFinder 搜索测试", fontsize=24,
                     fontname="china-s")
    doc.save(p)
    doc.close()
    r = extract_text(p)
    assert "搜索测试" in r["text"], r

    # 二进制跳过
    p = os.path.join(d, "e.log")
    open(p, "wb").write(bytes(range(256)) * 8)
    r = extract_text(p)
    assert r["text"] is None and "二进制" in r["note"], r

    # 查询解析
    core.parse_search_query("a OR b")

    import shutil
    shutil.rmtree(d, ignore_errors=True)
    print("SELFTEST extract: PASS")


if __name__ == "__main__":
    selftest()
