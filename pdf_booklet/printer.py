#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
printer.py — Windows GDI 打印引擎（pdf_booklet 专用）

职责：
  枚举打印机 / 检测双面能力 / 匹配纸张 / 把拼版 PDF 页栅格化成位图，
  经 DEVMODE（方向、纸张、双面短边翻转、份数、彩色黑白）送打印机 DC 打印。

纯 win32print + win32gui + win32ui + Pillow 实现，不捆绑任何第三方 exe。
拼版小册子输出页全部为横向（每面 2 页），因此统一强制横向 + 短边翻转
（DMDUP_HORIZONTAL），这与「双面打印(短边翻转)」的装订要求一致。
"""

import os

import pymupdf
import win32con
import win32gui
import win32print
import win32ui
from PIL import Image, ImageWin

RENDER_DPI = 200   # 送打印机前的栅格化精度（A4 横向约 2339x1654 像素）
MM_TOL = 2.0       # 纸张尺寸匹配容差 mm
PT2MM = 25.4 / 72.0

DMORIENT_PORTRAIT = 1
DMORIENT_LANDSCAPE = 2
DMDUP_SIMPLEX = 1
DMDUP_VERTICAL = 2      # 长边翻转（书）
DMDUP_HORIZONTAL = 3    # 短边翻转（拼版小册子用这个）
DMCOLOR_MONOCHROME = 1
DMCOLOR_COLOR = 2
DMCOLLATE_TRUE = 1

_DM_FIELDS = (win32con.DM_ORIENTATION | win32con.DM_PAPERSIZE |
              win32con.DM_COPIES | win32con.DM_DUPLEX |
              win32con.DM_COLOR | win32con.DM_COLLATE)


class PrintError(Exception):
    """打印流程中可向用户展示的错误。"""


# ---------------- 打印机枚举 / 能力 ----------------

def get_default_printer():
    try:
        return win32print.GetDefaultPrinter()
    except Exception:
        return None


def _printer_port(printer_name):
    """取打印机端口名（本机 pywin32 的 DeviceCapabilities 必须传真实端口）。"""
    h = None
    try:
        h = win32print.OpenPrinter(printer_name)
        return win32print.GetPrinter(h, 2).get("pPortName") or ""
    except Exception:
        return ""
    finally:
        if h:
            try:
                win32print.ClosePrinter(h)
            except Exception:
                pass


def _device_caps(printer_name, cap):
    try:
        return win32print.DeviceCapabilities(
            printer_name, _printer_port(printer_name), cap)
    except Exception:
        return None


def supports_duplex(printer_name):
    r = _device_caps(printer_name, win32con.DC_DUPLEX)
    return bool(r)  # 1=支持, 0/失败=不支持


def list_printers():
    """返回 [(名称, 是否默认, 是否支持双面), ...]；出错返回空表。"""
    try:
        flags = (win32print.PRINTER_ENUM_LOCAL |
                 win32print.PRINTER_ENUM_CONNECTIONS)
        default = get_default_printer()
        out = []
        for row in win32print.EnumPrinters(flags, None, 1):
            name = row[2]
            out.append((name, name == default, supports_duplex(name)))
        return out
    except Exception:
        return []


def _size_mm(entry):
    """PAPERSIZE 条目兼容 dict{'x','y'} 与 (w, h) 两种返回，单位 0.1mm -> mm。"""
    if isinstance(entry, dict):
        return entry.get("x", 0) / 10.0, entry.get("y", 0) / 10.0
    try:
        return entry[0] / 10.0, entry[1] / 10.0
    except Exception:
        return 0.0, 0.0


def printer_papers(printer_name):
    """返回 [(纸张名, paper_id, 宽mm, 高mm), ...]（驱动按纵向登记尺寸）。"""
    names = _device_caps(printer_name, win32con.DC_PAPERNAMES)
    ids = _device_caps(printer_name, win32con.DC_PAPERS)
    sizes = _device_caps(printer_name, win32con.DC_PAPERSIZE)
    if not names:
        return []
    out = []
    for i, nm in enumerate(names):
        w, h = _size_mm(sizes[i]) if sizes and i < len(sizes) else (0.0, 0.0)
        pid = ids[i] if ids and i < len(ids) else None
        out.append((str(nm), pid, w, h))
    return out


def match_paper(printer_name, page_w_mm, page_h_mm):
    """按尺寸（忽略横竖方向）找匹配纸张；返回 (名称, paper_id) 或 None。"""
    best = None
    for nm, pid, w, h in printer_papers(printer_name):
        if w <= 0 or h <= 0:
            continue
        direct = (abs(w - page_w_mm) <= MM_TOL and abs(h - page_h_mm) <= MM_TOL)
        rotated = (abs(w - page_h_mm) <= MM_TOL and abs(h - page_w_mm) <= MM_TOL)
        if direct or rotated:
            score = abs(w - page_w_mm) + abs(h - page_h_mm)
            if best is None or score < best[0]:
                best = (score, nm, pid)
    return (best[1], best[2]) if best else None


def pdf_page_size_mm(pdf_path):
    """返回 (宽mm, 高mm)（取第 1 页）；打不开返回 (0, 0)。"""
    try:
        doc = pymupdf.open(pdf_path)
        r = doc[0].rect
        doc.close()
        return r.width * PT2MM, r.height * PT2MM
    except Exception:
        return 0.0, 0.0


# ---------------- 小工具 ----------------

def parse_sheets(spec, total_sheets):
    """'3' / '3-5' / '1,3-5' -> 1-based 张号升序列表；spec 空 = 全部。

    支持中英文逗号。非法输入抛 ValueError（含超出范围的页号）。
    """
    if spec is None or not str(spec).strip():
        return list(range(1, total_sheets + 1))
    out = set()
    for part in str(spec).replace("，", ",").split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            a, b = int(a.strip()), int(b.strip())
            if a > b:
                a, b = b, a
            out.update(range(a, b + 1))
        else:
            out.add(int(part))
    if not out:
        raise ValueError("指定张为空")
    for v in out:
        if v < 1 or v > total_sheets:
            raise ValueError(f"张号 {v} 超出范围 1-{total_sheets}")
    return sorted(out)


def sheets_to_pages(sheets):
    """1-based 张号 -> 0-based 输出页号 [正,背,正,背,...]（按张升序）。"""
    out = []
    for s in sorted(sheets):
        out += [2 * (s - 1), 2 * (s - 1) + 1]
    return out


def split_manual(pages):
    """输出页序列拆成 (正面序列, 背面序列)，手动双面两遍打印用。"""
    fronts = [p for p in pages if p % 2 == 0]
    backs = [p for p in pages if p % 2 == 1]
    return fronts, backs


def _fit_rect(img_size, area_w, area_h):
    """保持比例把图缩放进可打印区域并居中，返回 (x, y, w, h)。"""
    iw, ih = img_size
    s = min(area_w / iw, area_h / ih)
    w = max(1, int(iw * s))
    h = max(1, int(ih * s))
    return (area_w - w) // 2, (area_h - h) // 2, w, h


def render_page(doc, pno, dpi=RENDER_DPI):
    """把 PDF 某页栅格化为 PIL RGB 图像。"""
    z = dpi / 72.0
    pix = doc[pno].get_pixmap(matrix=pymupdf.Matrix(z, z), alpha=False)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


# ---------------- DEVMODE / GDI 打印 ----------------

def _patch_devmode(dm, duplex, copies, color, paper_id):
    """设置方向(横)、纸张、双面、份数、彩色黑白、逐份排序。"""
    dm.Orientation = DMORIENT_LANDSCAPE
    dm.PaperSize = int(paper_id) if paper_id is not None else dm.PaperSize
    dm.Copies = max(1, int(copies))
    dm.Collate = DMCOLLATE_TRUE if copies > 1 else dm.Collate
    if color is not None:
        dm.Color = DMCOLOR_COLOR if color else DMCOLOR_MONOCHROME
    if duplex == "short":
        dm.Duplex = DMDUP_HORIZONTAL
    elif duplex == "long":
        dm.Duplex = DMDUP_VERTICAL
    else:
        dm.Duplex = DMDUP_SIMPLEX
    try:
        dm.Fields = int(getattr(dm, "Fields", 0)) | _DM_FIELDS
    except Exception:
        pass
    return dm


def _open_printer_dc(printer_name, duplex, copies, color, paper_id):
    """打开打印机并返回配置好 DEVMODE 的 GDI DC（PyCDC）。"""
    hprinter = win32print.OpenPrinter(printer_name)
    try:
        info = win32print.GetPrinter(hprinter, 2)
        dm = info.get("pDevMode")
        if dm is None:
            raise PrintError("无法读取打印机 DEVMODE 配置")
        _patch_devmode(dm, duplex, copies, color, paper_id)
        hdc = win32gui.CreateDC("WINSPOOL", printer_name, dm)
    finally:
        win32print.ClosePrinter(hprinter)
    return win32ui.CreateDCFromHandle(hdc)


def print_pages(pdf_path, printer_name, pages=None, duplex="short",
                copies=1, color=True, doc_name=None, progress=None):
    """把拼版 PDF 的指定页（0-based，None=全部）送打印机。

    自动双面时：页面按给定顺序两两配对为正/背面（本工具的输出页
    天然满足「正=偶序、背=奇序」相邻排列）。
    手动双面时：调用方先传正面序列、确认放纸后再传背面序列。

    返回 {"pages": n, "printer": name, "paper": 匹配纸张名或None}
    """
    if not printer_name:
        raise PrintError("未选择打印机")
    doc = pymupdf.open(pdf_path)
    try:
        n_all = doc.page_count
        seq = list(range(n_all)) if pages is None else \
            [p for p in pages if 0 <= p < n_all]
        if not seq:
            raise PrintError("没有可打印的页面")
        r = doc[0].rect
        paper = match_paper(printer_name, r.width * PT2MM, r.height * PT2MM)
        pdc = _open_printer_dc(printer_name, duplex, copies, color,
                               paper[1] if paper else None)
        sent = 0
        try:
            pdc.StartDoc(doc_name or os.path.basename(pdf_path))
            try:
                area_w = pdc.GetDeviceCaps(win32con.HORZRES)
                area_h = pdc.GetDeviceCaps(win32con.VERTRES)
                for pno in seq:
                    img = render_page(doc, pno)
                    pdc.StartPage()
                    x, y, w, h = _fit_rect(img.size, area_w, area_h)
                    ImageWin.Dib(img).draw(pdc.GetHandleOutput(),
                                           (x, y, x + w, y + h))
                    pdc.EndPage()
                    sent += 1
                    if progress:
                        progress(sent, len(seq))
            finally:
                pdc.EndDoc()
        finally:
            try:
                pdc.DeleteDC()
            except Exception:
                pass
        return {"pages": sent, "printer": printer_name,
                "paper": paper[0] if paper else None}
    finally:
        doc.close()
