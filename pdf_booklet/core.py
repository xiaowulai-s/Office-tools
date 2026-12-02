#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pdf_booklet.py — 骑马钉小册子拼版工具 (Saddle-stitch booklet imposition)

把普通逐页 PDF（如 A4 竖版手册）转换为对折装订用的小册子拼版 PDF：
  - 输出纸张横放，正反面各排 2 页，沿中线对折后在中缝装订（骑马钉）
  - 页序自动按装订顺序重排，例如 16 页小册子:
        第 1 张纸正面 [16 | 1]，反面 [2 | 15]
        第 2 张纸正面 [14 | 3]，反面 [4 | 13] ...以此类推
  - 每页等比缩放到半张纸内并居中，不变形
  - 总页数自动在末尾补空白页到 4 的倍数（封面位置不变）

依赖:  pip install pymupdf

用法:
  python pdf_booklet.py input.pdf
  python pdf_booklet.py input.pdf -o output_booklet.pdf --marks
  python pdf_booklet.py input.pdf --paper a3 --gutter 5 --margin 3
  python pdf_booklet.py input.pdf --paper auto        # 纸张 = 2x原页宽, 不缩放

参数:
  input             输入 PDF 路径
  -o, --output      输出 PDF 路径（默认: 原目录/原文件名_booklet.pdf）
  --paper           输出纸张: a4 (默认) / a3 / letter / auto
  --gutter          中缝留白总宽（两页之间空隙），单位 mm，默认 0（两页在中线相接）
  --margin          输出页四周留白，单位 mm，默认 0
  --marks           在每张纸上下边缘打印对折定位短线
"""

import argparse
import math
import os
import sys

MM2PT = 72.0 / 25.4

PAPERS = {
    "a4": (841.89, 595.28),      # A4 横向 (297 x 210 mm)
    "a3": (1190.55, 841.89),     # A3 横向
    "letter": (792.0, 612.0),    # Letter 横向
}


def imposition_pairs(padded):
    """返回输出页序列 [(left_page, right_page), ...]，页码 1-based。

    k 为输出页序号（0-based）:
      k 偶数 -> 该页印在纸张正面: 左 = padded-k, 右 = k+1
      k 奇数 -> 该页印在纸张反面: 左 = k+1,    右 = padded-k
    """
    pairs = []
    for k in range(padded // 2):
        if k % 2 == 0:
            pairs.append((padded - k, k + 1))
        else:
            pairs.append((k + 1, padded - k))
    return pairs


def convert(input_path, output_path, paper="a4", gutter_mm=0.0, margin_mm=0.0, marks=False):
    try:
        import pymupdf
    except ImportError:
        raise ImportError("缺少依赖: 请先执行  pip install pymupdf") from None

    src = pymupdf.open(input_path)
    if src.needs_pass:
        src.close()
        raise RuntimeError("输入 PDF 已加密，请先解密")

    n = src.page_count
    padded = math.ceil(n / 4) * 4
    blanks = padded - n

    if paper == "auto":
        r0 = src[0].rect
        sheet_w, sheet_h = 2 * r0.width, r0.height
    else:
        sheet_w, sheet_h = PAPERS[paper]

    gutter = gutter_mm * MM2PT
    margin = margin_mm * MM2PT
    cell_w = (sheet_w - 2 * margin - gutter) / 2
    cell_h = sheet_h - 2 * margin

    out = pymupdf.open()
    try:
        for k, (left, right) in enumerate(imposition_pairs(padded)):
            page = out.new_page(width=sheet_w, height=sheet_h)
            for pno in (left - 1, right - 1):
                if pno >= n:          # 补位空白页
                    continue
                sp = src[pno]
                sw, sh = sp.rect.width, sp.rect.height
                s = min(cell_w / sw, cell_h / sh)
                w, h = sw * s, sh * s
                y0 = margin + (cell_h - h) / 2
                if pno == left - 1:   # 左半格
                    x0 = margin
                else:                 # 右半格
                    x0 = margin + cell_w + gutter
                x0 += (cell_w - w) / 2
                page.show_pdf_page(pymupdf.Rect(x0, y0, x0 + w, y0 + h), src, pno)
            if marks:
                gray = (0.55, 0.55, 0.55)
                tick = 16
                cx = sheet_w / 2
                for yy in (0, sheet_h):
                    page.draw_line(pymupdf.Point(cx, yy - tick if yy else yy),
                                   pymupdf.Point(cx, yy + tick if yy == 0 else yy),
                                   color=gray, width=0.5)
        out.set_metadata({**(src.metadata or {}), "producer": "pdf_booklet.py"})
        out.save(output_path, garbage=4, deflate=True)
    finally:
        out.close()
        src.close()

    return {
        "input": input_path,
        "output": output_path,
        "source_pages": n,
        "blank_padded": blanks,
        "sheets": padded // 4,
        "output_pages": padded // 2,
        "paper_pt": (round(sheet_w, 2), round(sheet_h, 2)),
        "scale_note": "auto" if paper == "auto" else f"fit into {cell_w:.1f} x {cell_h:.1f} pt cell",
    }


def main():
    ap = argparse.ArgumentParser(
        description="PDF 骑马钉小册子拼版工具（2-up imposition, 沿中线对折装订）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="示例: python pdf_booklet.py manual.pdf -o manual_booklet.pdf --marks",
    )
    ap.add_argument("input", help="输入 PDF 路径")
    ap.add_argument("-o", "--output", help="输出 PDF 路径（默认 原名_booklet.pdf）")
    ap.add_argument("--paper", choices=["a4", "a3", "letter", "auto"], default="a4",
                    help="输出纸张大小，默认 a4 横向；auto = 2x原页宽不缩放")
    ap.add_argument("--gutter", type=float, default=0.0, help="中缝留白总宽 mm，默认 0")
    ap.add_argument("--margin", type=float, default=0.0, help="四周留白 mm，默认 0")
    ap.add_argument("--marks", action="store_true", help="打印对折定位短线（上下边缘中线处）")
    args = ap.parse_args()

    output = args.output or os.path.splitext(args.input)[0] + "_booklet.pdf"

    if not os.path.isfile(args.input):
        sys.exit(f"[ERROR] 找不到输入文件: {args.input}")

    try:
        info = convert(args.input, output, args.paper, args.gutter, args.margin, args.marks)
    except Exception as e:
        sys.exit(f"[ERROR] {e}")
    print("[OK] 拼版完成")
    for k, v in info.items():
        print(f"  {k}: {v}")
    print("打印提示: 双面打印(短边翻转) -> 按输出页顺序出纸 -> 逐张沿中线对折 -> 依序叠放 -> 中缝钉书钉")


if __name__ == "__main__":
    main()
