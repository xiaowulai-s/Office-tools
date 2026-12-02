#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pdf_booklet_gui.py — PDF 骑马钉小册子拼版 + 打印工具（GUI 版）v2.0

功能：
  1. 拼版：普通逐页 PDF -> 骑马钉小册子拼版（页序重排、每面 2 页、等比缩放、对折刻度）
  2. 三路预览：原文件逐页 / 拼版结果逐页 / 打印效果（每张纸正反面 + 对折线）
  3. 直连打印：枚举系统打印机、自动检测双面能力，
     静默直出（DEVMODE 强制短边翻转/份数/彩色黑白），
     手动双面两段式流程，指定张重打，纸张匹配核对，
     备用「系统打印对话框」按钮交给系统默认 PDF 程序处理。

打印引擎见 printer.py；拼版逻辑见 core.py。
打包:  python build.py build pdf_booklet
"""

import json
import os
import queue
import sys
import threading
import traceback
from collections import OrderedDict

import tkinter as tk

# 源码运行时把 tools 根目录加入 sys.path（打包时 PyInstaller 自动收集 _shared）
import os as _os
import sys as _sys
if not getattr(_sys, "frozen", False):
    _p = _os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))
    if _p not in _sys.path:
        _sys.path.insert(0, _p)

from _shared.guikit import FONT as _GUI_FONT, FONT_SMALL as _GUI_FONT_SMALL
from tkinter import ttk, filedialog, messagebox

import pymupdf
from PIL import Image, ImageTk

from core import convert, imposition_pairs
import printer

APP_TITLE = "PDF 骑马钉小册子拼版工具"

FONT = _GUI_FONT
FONT_SMALL = _GUI_FONT_SMALL

SETTINGS_FILE = "pdf_booklet_settings.json"
IMG_CACHE_MAX = 16


# ---------------- 设置持久化 ----------------

def config_path():
    if getattr(sys, "frozen", False):
        return os.path.join(os.path.dirname(sys.executable), SETTINGS_FILE)
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), SETTINGS_FILE)


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.q: queue.Queue = queue.Queue()
        self.running = False      # 拼版线程运行中
        self.printing = False     # 打印线程运行中
        self.silent = False       # selftest 模式下抑制弹窗
        self.stale = False        # 拼版选项已修改、输出未重新转换
        self.last_output = None
        self.out_info = None

        self._docs = {}                       # kind -> pymupdf.Document
        self._img_cache = OrderedDict()       # (kind, idx, zoom) -> PhotoImage
        self.in_idx = 0
        self.out_idx = 0
        self.sheet_idx = 0
        self._after = {}                      # 防抖 id

        root.title(APP_TITLE)
        root.minsize(980, 660)
        self.center_window(1120, 790)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        style = ttk.Style(root)
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure(".", font=FONT)

        frm = ttk.Frame(root, padding=10)
        frm.pack(fill="both", expand=True)

        # ================= 文件选择 =================
        files = ttk.Frame(frm)
        files.grid(row=0, column=0, columnspan=2, sticky="we")

        ttk.Label(files, text="输入 PDF").grid(row=0, column=0, sticky="w", pady=1)
        self.in_var = tk.StringVar()
        ttk.Entry(files, textvariable=self.in_var, width=70).grid(row=1, column=0, sticky="we", pady=(0, 4))
        ttk.Button(files, text="浏览...", command=self.pick_input, width=8).grid(row=1, column=1, padx=(6, 0), pady=(0, 4))
        ttk.Label(files, text="输出 PDF").grid(row=2, column=0, sticky="w", pady=1)
        self.out_var = tk.StringVar()
        ttk.Entry(files, textvariable=self.out_var, width=70).grid(row=3, column=0, sticky="we")
        ttk.Button(files, text="浏览...", command=self.pick_output, width=8).grid(row=3, column=1, padx=(6, 0))
        files.columnconfigure(0, weight=1)
        self.in_var.trace_add("write", self.on_input_change)

        # ================= 拼版选项 + 执行 =================
        act_row = ttk.Frame(frm)
        act_row.grid(row=1, column=0, columnspan=2, sticky="we", pady=(6, 2))

        opt = ttk.LabelFrame(act_row, text="拼版选项", padding=(10, 4))
        opt.pack(side="left", fill="x", expand=True)
        ttk.Label(opt, text="纸张").grid(row=0, column=0, sticky="w", padx=(0, 4))
        self.paper_var = tk.StringVar(value="a4")
        ttk.Combobox(opt, textvariable=self.paper_var, values=["a4", "a3", "letter", "auto"],
                     width=8, state="readonly").grid(row=0, column=1, padx=(0, 14))
        ttk.Label(opt, text="中缝 mm").grid(row=0, column=2, sticky="w", padx=(0, 4))
        self.gutter_var = tk.StringVar(value="0")
        ttk.Spinbox(opt, textvariable=self.gutter_var, from_=0, to=60, width=4).grid(row=0, column=3, padx=(0, 14))
        ttk.Label(opt, text="四周 mm").grid(row=0, column=4, sticky="w", padx=(0, 4))
        self.margin_var = tk.StringVar(value="0")
        ttk.Spinbox(opt, textvariable=self.margin_var, from_=0, to=60, width=4).grid(row=0, column=5, padx=(0, 14))
        self.marks_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(opt, text="对折刻度", variable=self.marks_var).grid(row=0, column=6, padx=(0, 14))

        btns = ttk.Frame(opt)
        btns.grid(row=0, column=7, sticky="e")
        self.run_btn = ttk.Button(btns, text="开始转换", command=self.run)
        self.run_btn.pack(side="left")
        self.open_btn = ttk.Button(btns, text="打开输出文件夹", command=self.open_folder, state="disabled")
        self.open_btn.pack(side="left", padx=(8, 0))
        self.progress = ttk.Progressbar(btns, mode="indeterminate", length=150)

        for v in (self.paper_var, self.gutter_var, self.margin_var, self.marks_var):
            v.trace_add("write", self.on_option_change)

        self.status_var = tk.StringVar(value="选择输入 PDF -> 开始转换 -> 预览并打印")
        ttk.Label(frm, textvariable=self.status_var, foreground="#555555").grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(4, 6))

        # ================= 中部：预览 + 打印配置 =================
        body = ttk.Frame(frm)
        body.grid(row=3, column=0, columnspan=2, sticky="nsew")
        frm.columnconfigure(0, weight=1)
        frm.rowconfigure(3, weight=1)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)

        # ---- 预览标签页 ----
        self.nb = ttk.Notebook(body)
        self.nb.grid(row=0, column=0, sticky="nsew", padx=(0, 10))

        self._build_tab("in", "原文件", self._render_in)
        self._build_tab("out", "拼版结果", self._render_out)
        self._build_fx_tab()

        root.bind("<Left>", lambda e: self._nav(-1))
        root.bind("<Right>", lambda e: self._nav(1))

        # ---- 打印配置 ----
        self._build_print_panel(body)

        # ================= 日志 =================
        self.log = tk.Text(frm, height=5, state="disabled", font=("Consolas", 9),
                           background="#f6f6f6", relief="flat")
        self.log.grid(row=4, column=0, columnspan=2, sticky="nsew", pady=(8, 0))
        frm.rowconfigure(4, weight=0)

        self.load_settings()
        self.refresh_printers()

    # ================= 窗口 =================
    def center_window(self, w, h):
        sh = self.root.winfo_screenheight()
        h = min(h, sh - 80)  # 小屏幕防溢出
        sw = self.root.winfo_screenwidth()
        w = min(w, sw - 40)
        self.root.geometry(f"{w}x{h}+{(sw - w) // 2}+{max(40, (sh - h) // 3)}")

    # ================= 预览标签页构建 =================
    def _build_tab(self, kind, title, renderer):
        tab = ttk.Frame(self.nb)
        self.nb.add(tab, text=title)

        bar = ttk.Frame(tab, padding=(4, 4))
        bar.grid(row=0, column=0, sticky="we")
        tab.rowconfigure(1, weight=1)
        tab.columnconfigure(0, weight=1)

        prev_b = ttk.Button(bar, text="◀", width=3, command=lambda: self._nav(-1))
        prev_b.pack(side="left")
        lbl_var = tk.StringVar(value="")
        ttk.Label(bar, textvariable=lbl_var, width=24, anchor="center").pack(side="left", padx=6)
        ttk.Button(bar, text="▶", width=3, command=lambda: self._nav(1)).pack(side="left")
        stale_lbl = ttk.Label(bar, textvariable=self._stale_var_holder(), foreground="#c25400")
        stale_lbl.pack(side="right")

        cv = tk.Canvas(tab, background="#e9e9ee", highlightthickness=0)
        cv.grid(row=1, column=0, sticky="nsew")
        cv.bind("<Configure>", lambda e, k=kind: self._debounce_render(k))

        if kind == "in":
            self.in_canvas, self.in_lbl_var = cv, lbl_var
        else:
            self.out_canvas, self.out_lbl_var = cv, lbl_var
        self._renderers = getattr(self, "_renderers", {})
        self._renderers[kind] = renderer

    def _build_fx_tab(self):
        tab = ttk.Frame(self.nb)
        self.nb.add(tab, text="打印效果")
        self._fx_tab = tab

        bar = ttk.Frame(tab, padding=(4, 4))
        bar.grid(row=0, column=0, sticky="we")
        tab.rowconfigure(1, weight=1)
        tab.columnconfigure(0, weight=1)

        ttk.Button(bar, text="◀", width=3, command=lambda: self._nav_sheet(-1)).pack(side="left")
        self.fx_lbl_var = tk.StringVar(value="")
        ttk.Label(bar, textvariable=self.fx_lbl_var, width=18, anchor="center").pack(side="left", padx=6)
        ttk.Button(bar, text="▶", width=3, command=lambda: self._nav_sheet(1)).pack(side="left")
        ttk.Label(bar, text="红虚线 = 对折线", foreground="#777777").pack(side="right")

        self.fx_canvas = tk.Canvas(tab, background="#e9e9ee", highlightthickness=0)
        self.fx_canvas.grid(row=1, column=0, sticky="nsew")
        self.fx_canvas.bind("<Configure>", lambda e: self._debounce_render("fx"))
        self._renderers["fx"] = self._render_fx

    def _stale_var_holder(self):
        if not hasattr(self, "stale_var"):
            self.stale_var = tk.StringVar(value="")
        return self.stale_var

    def _debounce_render(self, kind):
        old = self._after.get(kind)
        if old:
            self.root.after_cancel(old)
        self._after[kind] = self.root.after(160, lambda: self._render(kind))

    # ================= 打印配置面板 =================
    def _build_print_panel(self, body):
        p = ttk.LabelFrame(body, text="打印", padding=10)
        p.grid(row=0, column=1, sticky="ns")

        ttk.Label(p, text="打印机").grid(row=0, column=0, sticky="w")
        self.printer_var = tk.StringVar()
        self.printer_combo = ttk.Combobox(p, textvariable=self.printer_var, width=26, state="readonly")
        self.printer_combo.grid(row=1, column=0, sticky="we", pady=(0, 2))
        ttk.Button(p, text="刷新列表", command=self.refresh_printers, width=9).grid(row=1, column=1, padx=(6, 0))
        self.cap_lbl = ttk.Label(p, text="", foreground="#555555", font=FONT_SMALL)
        self.cap_lbl.grid(row=2, column=0, columnspan=2, sticky="w")
        self.printer_combo.bind("<<ComboboxSelected>>", lambda e: self._on_printer_change())

        # 份数 / 彩色黑白
        row = ttk.Frame(p)
        row.grid(row=3, column=0, columnspan=2, sticky="we", pady=(8, 0))
        ttk.Label(row, text="份数").pack(side="left")
        self.copies_var = tk.StringVar(value="1")
        ttk.Spinbox(row, textvariable=self.copies_var, from_=1, to=99, width=4).pack(side="left", padx=(4, 16))
        self.color_var = tk.BooleanVar(value=True)
        ttk.Radiobutton(row, text="彩色", variable=self.color_var, value=True).pack(side="left")
        ttk.Radiobutton(row, text="黑白", variable=self.color_var, value=False).pack(side="left", padx=(4, 0))

        # 双面模式（单行三个单选，避免面板过高被挤出窗口）
        row3 = ttk.Frame(p)
        row3.grid(row=4, column=0, columnspan=2, sticky="we", pady=(8, 0))
        ttk.Label(row3, text="双面").pack(side="left")
        self.duplex_var = tk.StringVar(value="auto")
        ttk.Radiobutton(row3, text="短边双面", variable=self.duplex_var, value="auto").pack(side="left")
        ttk.Radiobutton(row3, text="手动双面", variable=self.duplex_var, value="manual").pack(side="left", padx=(6, 0))
        ttk.Radiobutton(row3, text="单面", variable=self.duplex_var, value="simplex").pack(side="left", padx=(6, 0))

        # 指定张
        row2 = ttk.Frame(p)
        row2.grid(row=5, column=0, columnspan=2, sticky="we", pady=(8, 0))
        ttk.Label(row2, text="指定张").pack(side="left")
        self.sheets_var = tk.StringVar(value="")
        ttk.Entry(row2, textvariable=self.sheets_var, width=9).pack(side="left", padx=(4, 6))
        ttk.Label(row2, text="留空=全部；如 3 或 3-5", foreground="#777777", font=FONT_SMALL).pack(side="left")

        # 纸张匹配
        self.paper_lbl = ttk.Label(p, text="", foreground="#555555", font=FONT_SMALL, wraplength=250, justify="left")
        self.paper_lbl.grid(row=6, column=0, columnspan=2, sticky="w", pady=(8, 0))

        # 打印按钮
        btnf = ttk.Frame(p)
        btnf.grid(row=7, column=0, columnspan=2, sticky="we", pady=(10, 0))
        self.print_btn = ttk.Button(btnf, text="▶ 静默打印", command=self.do_print, state="disabled", width=13)
        self.print_btn.pack(side="left")
        self.sysdlg_btn = ttk.Button(btnf, text="系统打印对话框", command=self.do_sys_dialog, state="disabled")
        self.sysdlg_btn.pack(side="left", padx=(8, 0))

        p.columnconfigure(0, weight=1)

    # ================= 文件选择 =================
    def pick_input(self):
        p = filedialog.askopenfilename(title="选择输入 PDF",
                                       filetypes=[("PDF 文件", "*.pdf"), ("所有文件", "*.*")])
        if p:
            self.in_var.set(p)

    def pick_output(self):
        p = filedialog.asksaveasfilename(title="保存拼版 PDF 为", defaultextension=".pdf",
                                         initialfile="booklet.pdf",
                                         filetypes=[("PDF 文件", "*.pdf")])
        if p:
            self.out_var.set(p)

    def on_input_change(self, *_):
        if not self.out_var.get().strip():
            v = self.in_var.get().strip()
            if v:
                self.out_var.set(os.path.splitext(v)[0] + "_booklet.pdf")
        old = self._after.get("_load_doc")
        if old:
            self.root.after_cancel(old)
        self._after["_load_doc"] = self.root.after(400, self._load_input_doc)

    def on_option_change(self, *_):
        if self._docs.get("out") is not None:
            self.stale = True
            self.stale_var.set("⚠ 拼版选项已改，请重新转换")

    # ================= 输入文档加载 =================
    def _load_input_doc(self):
        p = self.in_var.get().strip()
        if getattr(self, "_in_doc_path", None) == p and self._docs.get("in") is not None:
            return  # 同一文件已载入（防抖 + 主动调用可能重复触发）
        self._in_doc_path = p
        old = self._docs.pop("in", None)
        if old:
            try:
                old.close()
            except Exception:
                pass
        self._img_cache.clear()
        self.in_idx = 0
        if p and os.path.isfile(p):
            try:
                doc = pymupdf.open(p)
                if doc.needs_pass:
                    doc.close()
                    doc = None
                    self.status_var.set("输入 PDF 已加密，请先解密")
            except Exception as e:
                doc = None
                self.status_var.set(f"无法打开输入 PDF：{e}")
        else:
            doc = None
        if doc is not None:
            self.status_var.set(f"已载入输入 PDF（{doc.page_count} 页），点击「开始转换」生成拼版")
        self._docs["in"] = doc
        self._render("in")

    # ================= 拼版执行 =================
    def run(self):
        if self.running or self.printing:
            return
        inp = self.in_var.get().strip()
        outp = self.out_var.get().strip()
        if not inp or not os.path.isfile(inp):
            self._warn("请先选择有效的输入 PDF 文件")
            return
        if not outp:
            outp = os.path.splitext(inp)[0] + "_booklet.pdf"
            self.out_var.set(outp)
        try:
            gutter = float(self.gutter_var.get() or 0)
            margin = float(self.margin_var.get() or 0)
        except ValueError:
            self._warn("中缝留白 / 四周留白 请填数字（mm）")
            return

        self.running = True
        self.run_btn.configure(state="disabled")
        self.print_btn.configure(state="disabled")
        self.sysdlg_btn.configure(state="disabled")
        self.open_btn.configure(state="disabled")
        self.progress.pack(side="left", padx=(14, 0))
        self.progress.start(12)
        self.status_var.set("正在拼版，请稍候...")

        threading.Thread(target=self.worker, daemon=True,
                         args=(inp, outp, self.paper_var.get(), gutter, margin, self.marks_var.get())).start()
        self.root.after(120, self.poll)

    def worker(self, inp, outp, paper, gutter, margin, marks):
        try:
            info = convert(inp, outp, paper, gutter, margin, marks)
            self.q.put(("ok", info))
        except Exception as e:
            msg = str(e)
            if "Permission denied" in msg or "cannot remove" in msg.lower():
                msg += ("\n[提示] 输出 PDF 被占用，写入失败。请关闭可能正在查看或占用它的"
                        "\n程序（外部阅读器 / WPS / Edge / 复制中的资源管理器等）后重试。")
            self.q.put(("err", f"{msg}\n{traceback.format_exc(limit=1)}"))

    def poll(self):
        try:
            while True:
                kind, *payload = self.q.get_nowait()
                if kind == "ok":
                    self.finish_convert()
                    self.after_convert(payload[0])
                elif kind == "err":
                    self.finish_convert()
                    self.status_var.set("转换失败")
                    self.log_write("[ERROR] " + payload[0])
                    self._error("转换失败：\n" + payload[0].splitlines()[0])
                elif kind == "pstatus":
                    self.status_var.set(payload[0])
                elif kind == "confirm":
                    ev_ok, ev_abort, msg = payload
                    if self.silent or self._ask(msg):
                        ev_ok.set()
                    else:
                        ev_abort.set()
                elif kind == "pabort":
                    self.finish_print()
                    self.status_var.set("已取消：背面未打印")
                    self.log_write("[CANCEL] " + payload[0])
                elif kind == "pok":
                    self.finish_print()
                    r = payload[0]
                    self.status_var.set(f"打印完成：{r['pages']} 页已发送到「{r['printer']}」")
                    self.log_write(f"[OK] 已发送 {r['pages']} 页 -> {r['printer']}"
                                   + (f"（纸张: {r['paper']}）" if r.get("paper") else "（纸张: 默认）"))
                    self._info(f"打印任务已发送！\n\n共 {r['pages']} 页 -> {r['printer']}\n"
                               f"纸张匹配: {r.get('paper') or '使用打印机默认纸'}\n\n"
                               "双面打印完成后：逐张沿中线对折 -> 依序叠放 -> 中缝钉书钉。")
                elif kind == "perr":
                    self.finish_print()
                    self.status_var.set("打印失败")
                    self.log_write("[ERROR] 打印失败: " + payload[0])
                    self._error("打印失败：\n" + payload[0])
                if kind in ("ok", "err", "pabort", "pok", "perr"):
                    return  # 终态事件，轮询链结束
                # 非终态（pstatus/confirm）继续处理队列中的后续事件
        except queue.Empty:
            pass
        if self.running or self.printing:
            self.root.after(120, self.poll)

    def finish_convert(self):
        self.running = False
        self.progress.stop()
        self.progress.pack_forget()
        self.run_btn.configure(state="normal")
        if self.last_output:
            self.open_btn.configure(state="normal")

    def after_convert(self, info):
        self.out_info = info
        self.last_output = info["output"]
        self.stale = False
        self.stale_var.set("")
        self.status_var.set("转换完成")
        self.log_write("[OK] 拼版完成")
        for k in ("source_pages", "blank_padded", "sheets", "output_pages", "paper_pt"):
            self.log_write(f"  {k}: {info[k]}")
        # 打开输出文档做预览
        old = self._docs.pop("out", None)
        if old:
            try:
                old.close()
            except Exception:
                pass
        try:
            # 从内存字节流打开预览：不持有磁盘文件句柄，
            # 否则再次转换保存同一输出文件时会被自己的句柄锁住（Permission denied）
            with open(info["output"], "rb") as f:
                doc = pymupdf.open(stream=f.read(), filetype="pdf")
        except Exception as e:
            doc = None
            self._error(f"转换完成但无法打开输出 PDF：{e}")
        self._docs["out"] = doc
        self._img_cache.clear()
        self.out_idx = 0
        self.sheet_idx = 0
        if doc is not None:
            self.nb.select(self._fx_tab)  # 转换完成直接展示打印效果
        self.root.update_idletasks()
        self._render("out")
        self._render("fx")
        self._update_paper_label()
        if doc is not None:
            self.print_btn.configure(state="normal")
            self.sysdlg_btn.configure(state="normal")

    # ================= 预览渲染 =================
    def _placeholder(self, kind):
        return {
            "in": "选择输入 PDF 后显示原文件预览",
            "out": "转换完成后显示拼版结果\n（每页 = 一张纸的一面，左右各一页）",
            "fx": "转换完成后显示打印效果\n（每张纸的正反面 + 对折线）",
        }.get(kind, "")

    def _photo_for(self, key, doc, pno, z):
        k = (key, pno, round(z, 3))
        if k in self._img_cache:
            self._img_cache.move_to_end(k)
            return self._img_cache[k]
        pix = doc[pno].get_pixmap(matrix=pymupdf.Matrix(z, z), alpha=False)
        img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
        ph = ImageTk.PhotoImage(img)
        self._img_cache[k] = ph
        while len(self._img_cache) > IMG_CACHE_MAX:
            self._img_cache.popitem(last=False)
        return ph

    def _render(self, kind):
        r = self._renderers.get(kind)
        if r:
            r()

    def _render_simple(self, kind):
        cv = self.in_canvas if kind == "in" else self.out_canvas
        lbl = self.in_lbl_var if kind == "in" else self.out_lbl_var
        doc = self._docs.get(kind)
        idx = self.in_idx if kind == "in" else self.out_idx
        w, h = cv.winfo_width(), cv.winfo_height()
        cv.delete("all")
        if doc is None or w < 50 or h < 50:
            cv.create_text(w // 2 if w > 50 else 200, h // 2 if h > 50 else 150,
                           text=self._placeholder(kind), fill="#888888",
                           font=("Microsoft YaHei UI", 11), justify="center")
            if lbl:
                lbl_var_text = ""
                if doc is not None and doc.page_count:
                    i = max(0, min(idx, doc.page_count - 1))
                    lbl_var_text = f"第 {i + 1} / {doc.page_count} 页"
                lbl.set(lbl_var_text)
            return
        n = doc.page_count
        idx = max(0, min(idx, n - 1))
        if kind == "in":
            self.in_idx = idx
        else:
            self.out_idx = idx
        r = doc[idx].rect
        z = max(0.05, min((w - 24) / r.width, (h - 24) / r.height, 3.0))
        ph = self._photo_for(kind, doc, idx, z)
        cv.create_image(w // 2, h // 2, image=ph, anchor="center")
        lbl.set(f"第 {idx + 1} / {n} 页")

    def _render_in(self):
        self._render_simple("in")

    def _render_out(self):
        self._render_simple("out")

    def _render_fx(self):
        cv = self.fx_canvas
        lbl = self.fx_lbl_var
        doc = self._docs.get("out")
        info = self.out_info
        w, h = cv.winfo_width(), cv.winfo_height()
        cv.delete("all")
        if doc is None or info is None or w < 50 or h < 50:
            cv.create_text(w // 2 if w > 50 else 200, h // 2 if h > 50 else 150,
                           text=self._placeholder("fx"), fill="#888888",
                           font=("Microsoft YaHei UI", 11), justify="center")
            return
        padded = info["output_pages"] * 2
        n_src = info["source_pages"]
        sheets = padded // 4
        s = max(0, min(self.sheet_idx, sheets - 1))
        self.sheet_idx = s
        lbl.set(f"第 {s + 1} / {sheets} 张")

        pairs = imposition_pairs(padded)
        front_k, back_k = 2 * s, 2 * s + 1            # 0-based 输出页
        fl, fr = pairs[front_k]
        bl, br = pairs[back_k]

        def page_no(v):
            return "空白" if v > n_src else f"原第{v}页"

        slot_w = (w - 66) / 2
        slot_h = h - 64
        r0 = doc[front_k].rect
        z = max(0.05, min(slot_w / r0.width, slot_h / r0.height, 3.0))
        pw, phh = r0.width * z, r0.height * z

        centers = [(w * 0.25 + 6, f"正面：{page_no(fl)} | {page_no(fr)}"),
                   (w * 0.75 + 6, f"背面：{page_no(bl)} | {page_no(br)}")]
        for i, (cx, caption) in enumerate(centers):
            pno = front_k if i == 0 else back_k
            ph = self._photo_for(("fx", s, i), doc, pno, z)
            x0, y0 = cx - pw / 2, (h - 34) / 2 - phh / 2 + 6
            cv.create_image(cx, y0 + phh / 2, image=ph, anchor="center")
            # 对折线（红色虚线，竖直居中）
            cv.create_line(cx, y0 - 6, cx, y0 + phh + 6,
                           fill="#e02020", dash=(5, 4), width=1)
            cv.create_text(cx, y0 + phh + 14, text="对折线", fill="#e02020",
                           font=FONT_SMALL)
            cv.create_text(cx, y0 - 12, text=caption, fill="#333333", font=FONT_SMALL)
        cv.create_text(w * 0.5 + 6, h - 14, text="◀ 沿红线对折后，正面与背面页码上下衔接 ▶",
                       fill="#777777", font=FONT_SMALL)

    def _nav(self, delta):
        tab = self.nb.index(self.nb.select())
        if tab == 0:
            doc = self._docs.get("in")
            if doc is None:
                return
            self.in_idx = (self.in_idx + delta) % doc.page_count
            self._render("in")
        elif tab == 1:
            doc = self._docs.get("out")
            if doc is None:
                return
            self.out_idx = (self.out_idx + delta) % doc.page_count
            self._render("out")
        else:
            self._nav_sheet(delta)

    def _nav_sheet(self, delta):
        info = self.out_info
        doc = self._docs.get("out")
        if doc is None or info is None:
            return
        sheets = info["output_pages"] * 2 // 4
        self.sheet_idx = (self.sheet_idx + delta) % sheets
        self._render("fx")

    # ================= 打印 =================
    def refresh_printers(self):
        plist = printer.list_printers()
        names = [n for n, _, _ in plist]
        self._printer_caps = {n: dup for n, _, dup in plist}
        self.printer_combo.configure(values=names)
        cur = self.printer_var.get()
        if cur not in names:
            default = next((n for n, d, _ in plist if d), names[0] if names else "")
            self.printer_var.set(default)
        self._on_printer_change()

    def _on_printer_change(self):
        name = self.printer_var.get()
        if not name:
            self.cap_lbl.configure(text="未检测到打印机")
            return
        dup = self._printer_caps.get(name, False)
        self.cap_lbl.configure(text=("✓ 支持自动双面" if dup else "⚠ 不支持自动双面（可用手动双面）")
                               + ("　[系统默认]" if printer.get_default_printer() == name else ""))
        self._update_paper_label()

    def _update_paper_label(self):
        doc = self._docs.get("out")
        name = self.printer_var.get()
        if doc is None or not name:
            self.paper_lbl.configure(text="转换后自动核对纸张匹配" if name else "")
            return
        w_mm, h_mm = printer.pdf_page_size_mm(self.out_var.get().strip())
        if w_mm <= 0:
            self.paper_lbl.configure(text="")
            return
        m = printer.match_paper(name, w_mm, h_mm)
        if m:
            self.paper_lbl.configure(
                text=f"✓ 纸张匹配：{m[0]}（页面 {w_mm:.0f}×{h_mm:.0f} mm）", foreground="#2a7f2a")
        else:
            self.paper_lbl.configure(
                text=f"⚠ 打印机纸张列表无 {w_mm:.0f}×{h_mm:.0f} mm，将按默认纸缩放打印（可能有白边）",
                foreground="#c25400")

    def _collect_print_args(self):
        """校验并收集打印参数，失败返回 (None, 错误信息)。"""
        outp = self.out_var.get().strip()
        if not outp or not os.path.isfile(outp):
            return None, "请先完成拼版转换（输出 PDF 不存在）"
        pname = self.printer_var.get()
        if not pname:
            return None, "请选择打印机"
        try:
            copies = max(1, int(self.copies_var.get() or 1))
        except ValueError:
            return None, "份数请填数字"
        color = bool(self.color_var.get())
        mode = self.duplex_var.get()
        return (outp, pname, copies, color, mode), ""

    def do_print(self):
        if self.printing or self.running:
            return
        args, err = self._collect_print_args()
        if args is None:
            self._warn(err)
            return
        outp, pname, copies, color, mode = args
        if self.stale and not self._ask("拼版选项已修改但尚未重新转换，\n仍按「现有输出文件」打印吗？"):
            return

        try:
            doc = pymupdf.open(outp)
            n_out = doc.page_count
            doc.close()
        except Exception as e:
            self._error(f"无法打开输出 PDF：{e}")
            return
        sheets_total = n_out // 2
        try:
            sheets = printer.parse_sheets(self.sheets_var.get(), sheets_total)
        except ValueError as e:
            self._warn(str(e))
            return
        pages = printer.sheets_to_pages(sheets)

        if mode == "auto" and not self._printer_caps.get(pname, False):
            if not self._ask(f"打印机「{pname}」不支持自动双面。\n\n改用手动双面流程（先印正面 -> 放回纸 -> 再印背面）？"):
                return
            mode = "manual"
        if mode == "manual":
            tip = ("手动双面流程：\n"
                   f"1. 先打印{len(pages) // 2}张纸的正面\n"
                   "2. 打印完按提示把纸放回进纸器\n"
                   "3. 再打印全部背面\n\n"
                   "建议第一次先用 1-2 张试打，确认放纸方向正确后再批量。")
            if not self._ask(tip):
                return
        if mode == "auto":
            dup_desc = "短边翻转"
        elif mode == "manual":
            dup_desc = "手动（两段式）"
        else:
            dup_desc = "单面"
        summary = (f"确认打印：\n\n打印机：{pname}\n内容：第 {sheets[0]}-{sheets[-1]} 张（共 {len(sheets)} 张 / {len(pages)} 面）\n"
                   f"份数：{copies}    颜色：{'彩色' if color else '黑白'}\n双面：{dup_desc}\n\n开始打印？")
        if not self._ask(summary):
            return

        self.printing = True
        self.run_btn.configure(state="disabled")
        self.print_btn.configure(state="disabled")
        self.sysdlg_btn.configure(state="disabled")
        self.status_var.set("正在打印...")
        threading.Thread(target=self.print_worker, daemon=True,
                         args=(outp, pname, pages, mode, copies, color)).start()
        self.root.after(120, self.poll)

    def print_worker(self, outp, pname, pages, mode, copies, color):
        try:
            if mode == "manual":
                fronts, backs = printer.split_manual(pages)
                for c in range(1, copies + 1):
                    tag = f"第 {c}/{copies} 份：" if copies > 1 else ""
                    self.q.put(("pstatus", f"{tag}正在打印正面…"))
                    printer.print_pages(outp, pname, pages=fronts, duplex=None,
                                        copies=1, color=color,
                                        doc_name=f"小册子正面-第{c}份",
                                        progress=lambda a, b: self.q.put(
                                            ("pstatus", f"正面 {a}/{b} 页已发送…")))
                    ok_ev, abort_ev = threading.Event(), threading.Event()
                    self.q.put(("confirm", ok_ev, abort_ev,
                                "正面已全部送出。\n\n请取出纸叠，按打印机的出纸方向原样放回进纸器\n"
                                "（多数激光打印机：打印面朝上、页序不变直接放回；\n"
                                "若试打发现背面颠倒，把纸叠整体翻转一次再放回），\n\n确认放好后点「确定」继续打印背面。"))
                    while not ok_ev.wait(0.2):
                        if abort_ev.is_set():
                            self.q.put(("pabort", f"用户取消：正面 {len(fronts)} 面已打印，背面未打印"))
                            return
                    self.q.put(("pstatus", f"{tag}正在打印背面…"))
                    printer.print_pages(outp, pname, pages=backs, duplex=None,
                                        copies=1, color=color,
                                        doc_name=f"小册子背面-第{c}份",
                                        progress=lambda a, b: self.q.put(
                                            ("pstatus", f"背面 {a}/{b} 页已发送…")))
                pm = printer.match_paper(pname, *printer.pdf_page_size_mm(outp))
                self.q.put(("pok", {"pages": len(pages) * copies, "printer": pname,
                                    "paper": pm[0] if pm else None}))
            else:
                duplex = "short" if mode == "auto" else None
                r = printer.print_pages(outp, pname, pages=pages, duplex=duplex,
                                        copies=copies, color=color,
                                        progress=lambda a, b: self.q.put(
                                            ("pstatus", f"已发送 {a}/{b} 页…")))
                self.q.put(("pok", r))
        except Exception as e:
            self.q.put(("perr", str(e)))

    def do_sys_dialog(self):
        outp = self.out_var.get().strip()
        if not outp or not os.path.isfile(outp):
            self._warn("请先完成拼版转换（输出 PDF 不存在）")
            return
        try:
            os.startfile(outp, "print")
            self.log_write("[SYS] 已交给系统默认 PDF 程序打印（请在弹出的对话框中确认参数）")
            self.status_var.set("已交给系统默认 PDF 程序处理")
        except Exception as e:
            self._error(f"无法调用系统打印：{e}\n\n可尝试右键输出 PDF -> 打印，或换默认 PDF 程序。")

    def finish_print(self):
        self.printing = False
        self.run_btn.configure(state="normal")
        self.print_btn.configure(state="normal")
        self.sysdlg_btn.configure(state="normal")
        self.save_settings()

    # ================= 日志 / 弹窗 =================
    def log_write(self, msg):
        self.log.configure(state="normal")
        self.log.insert("end", msg.rstrip("\n") + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def open_folder(self):
        if self.last_output and os.path.isfile(self.last_output):
            os.startfile(os.path.dirname(os.path.abspath(self.last_output)))

    def _warn(self, msg):
        if not self.silent:
            messagebox.showwarning(APP_TITLE, msg)

    def _info(self, msg):
        if not self.silent:
            messagebox.showinfo(APP_TITLE, msg)

    def _error(self, msg):
        if not self.silent:
            messagebox.showerror(APP_TITLE, msg)

    def _ask(self, msg):
        if self.silent:
            return True
        return messagebox.askokcancel(APP_TITLE, msg)

    # ================= 设置持久化 =================
    def load_settings(self):
        try:
            with open(config_path(), encoding="utf-8") as f:
                s = json.load(f)
        except Exception:
            return
        try:
            self.paper_var.set(s.get("paper", "a4") if s.get("paper") in ("a4", "a3", "letter", "auto") else "a4")
            self.gutter_var.set(str(s.get("gutter", "0")))
            self.margin_var.set(str(s.get("margin", "0")))
            self.marks_var.set(bool(s.get("marks", True)))
            if s.get("printer"):
                self.printer_var.set(s["printer"])
            self.copies_var.set(str(int(s.get("copies", 1))))
            self.color_var.set(bool(s.get("color", True)))
            if s.get("duplex") in ("auto", "manual", "simplex"):
                self.duplex_var.set(s["duplex"])
            self.sheets_var.set(str(s.get("sheets", "") or ""))
        except Exception:
            pass

    def save_settings(self):
        data = {
            "paper": self.paper_var.get(),
            "gutter": self.gutter_var.get(),
            "margin": self.margin_var.get(),
            "marks": bool(self.marks_var.get()),
            "printer": self.printer_var.get(),
            "copies": self.copies_var.get(),
            "color": bool(self.color_var.get()),
            "duplex": self.duplex_var.get(),
            "sheets": self.sheets_var.get(),
        }
        try:
            with open(config_path(), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=1)
        except Exception:
            pass

    def on_close(self):
        self.save_settings()
        for d in self._docs.values():
            try:
                d.close()
            except Exception:
                pass
        self.root.destroy()


# ---------------- selftest ----------------

def selftest():
    """无头自测：造 8 页测试 PDF -> 转换 -> 校验页数 -> 渲染三路预览 ->
    枚举打印机与纸张匹配（不实际打印）-> 清理退出。"""
    import shutil
    import tempfile

    tmpdir = tempfile.mkdtemp(prefix="pdf_booklet_selftest_")
    src = os.path.join(tmpdir, "t8.pdf")
    doc = pymupdf.open()
    for i in range(8):
        p = doc.new_page(width=595, height=842)
        p.insert_text((72, 420), f"PAGE {i + 1}", fontsize=48)
    doc.save(src)
    doc.close()

    root = tk.Tk()
    app = App(root)
    app.silent = True
    app.in_var.set(src)
    app._load_input_doc()
    app.run()

    results = []

    def check():
        if app.running:
            root.after(250, check)
            return
        outp = app.out_var.get()
        ok_conv = app.status_var.get() == "转换完成" and os.path.isfile(outp)
        results.append(("convert", ok_conv))
        results.append(("status", app.status_var.get()))
        if ok_conv:
            d = pymupdf.open(outp)
            results.append(("pages", d.page_count == 4))
            d.close()
        try:
            root.update_idletasks()
            app._render("in")
            app._render("out")
            app._render("fx")
            results.append(("render", True))
        except Exception as e:
            results.append(("render", f"EXC {type(e).__name__}: {e}"))
        try:
            sheets = printer.parse_sheets("2-3", 4)
            results.append(("sheets", sheets == [2, 3]))
        except Exception as e:
            results.append(("sheets", f"EXC {e}"))
        plist = printer.list_printers()
        results.append(("printers", len(plist)))
        if plist:
            name = plist[0][0]
            results.append(("paper_enum", len(printer.printer_papers(name))))
        print("SELFTEST:", results)
        # windowed exe 无 stdout：结果落盘 %TEMP% 供外部验证；核心项不过则退出码 3
        try:
            with open(os.path.join(tempfile.gettempdir(), "pdf_booklet_selftest_result.txt"),
                      "w", encoding="utf-8") as f:
                f.write(str(results))
        except Exception:
            pass
        core = {k: v for k, v in results if k in ("convert", "pages", "render", "sheets")}
        exit_code["code"] = 0 if all(v is True for v in core.values()) else 3
        shutil.rmtree(tmpdir, ignore_errors=True)
        root.after(150, root.destroy)

    exit_code = {"code": 1}
    root.after(600, check)
    root.mainloop()
    sys.exit(exit_code["code"])


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
