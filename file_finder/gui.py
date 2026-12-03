#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
gui.py — 万能文件搜索工具（file_finder）GUI

参考 AnyTXT Searcher 交互：
  顶部搜索框 + 类型过滤 + 时间/大小/路径筛选 -> 结果列表（命中片段）
  -> 右侧预览面板（图片/PDF 渲染、文本高亮、文件内再搜索）
  -> 复制路径 / 批量捞文件 / 用系统程序打开

搜索模式：智能（文件名+内容合并）/ 文件名 / 内容 / 语义描述 / 相似图片
索引：后台线程扫描+提取（可暂停/恢复），定时自动增量重扫，索引进度透明
AI：OCR / 语义向量按需启用（vision.py 自动下载模型），未启用不影响核心功能

打包: python build.py build file_finder
自测: python gui.py --selftest
"""

import json
import os
import queue
import shutil
import sys
import threading
import time
import traceback

import tkinter as tk
from tkinter import ttk, filedialog, messagebox

import pymupdf
from PIL import Image, ImageTk

import core
import extract
import indexer
import vision

APP_TITLE = "万能文件搜索"

FONT = ("Microsoft YaHei UI", 10)
FONT_SMALL = ("Microsoft YaHei UI", 9)
IMG_CACHE_MAX = 6
PREVIEW_TEXT_MAX = 200 * 1024          # 文本预览上限

TIME_PRESETS = [("全部时间", 0), ("今天", 1), ("近3天", 3), ("近7天", 7),
                ("近30天", 30), ("近半年", 182), ("近一年", 365)]
SIZE_PRESETS = [("全部大小", 0, 0), ("≤1MB", 0, 1), ("1–10MB", 1, 10),
                ("10–100MB", 10, 100), ("≥100MB", 100, 0)]
RENAME_POLICY = {"rename": "自动重命名", "overwrite": "覆盖", "skip": "跳过"}


def tool_base():
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.dirname(os.path.abspath(sys.executable)))
    return os.path.dirname(os.path.abspath(__file__))


def index_db_path():
    return os.path.join(tool_base(), "index", "file_finder.db")


def settings_path():
    return os.path.join(tool_base(), "file_finder_settings.json")


class App:
    def __init__(self, root: tk.Tk, db_path=None):
        self.root = root
        self.q = queue.Queue()
        self.silent = False

        self.idx = indexer.Index(db_path or index_db_path())
        self.settings = self._load_settings()

        self.results = []            # 当前结果 rows
        self.checked = {}            # doc_id -> True
        self.current = None          # 当前预览 doc row
        self._search_gen = 0         # 搜索代际（丢弃过期结果）
        self._searching = False
        self._tkimgs = []            # PhotoImage 引用
        self._pdf_page = 0
        self._pdf_doc = None
        self._after = {}

        # 索引线程状态
        self.idx_pause = threading.Event()      # set=暂停
        self.idx_stop = threading.Event()
        self.idx_busy = False
        self._auto_scan_id = None
        self._ocr_busy = False
        self._clip_worker_busy = False
        self.prog_data = {}                     # 各阶段 {done,total} + 当前文件
        self.prog_win = None                    # 进度窗口

        root.title(APP_TITLE)
        root.minsize(1000, 640)
        self.center_window(1220, 820)
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        style = ttk.Style(root)
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure(".", font=FONT)
        style.configure("Treeview", rowheight=24)
        style.configure("Type.TCheckbutton", padding=(2, 0))

        frm = ttk.Frame(root, padding=8)
        frm.pack(fill="both", expand=True)

        # ================= 顶栏：索引目录与状态 =================
        top = ttk.Frame(frm)
        top.grid(row=0, column=0, columnspan=2, sticky="we", pady=(0, 6))
        self.dirs_var = tk.StringVar(value="索引位置：未设置")
        ttk.Label(top, textvariable=self.dirs_var, foreground="#555555").pack(
            side="left", fill="x", expand=True)
        self.pause_btn = ttk.Button(top, text="暂停", command=self.toggle_pause, width=6)
        self.pause_btn.pack(side="right", padx=(4, 0))
        self.ocr_btn = ttk.Button(top,
                                  text="OCR:开" if self.settings.get("ocr_enabled") else "OCR:关",
                                  command=self.enable_ocr, width=7)
        self.ocr_btn.pack(side="right", padx=(4, 0))
        self.clip_btn = ttk.Button(top, text="语义搜索", command=self.enable_clip, width=8)
        self.clip_btn.pack(side="right", padx=(4, 0))
        ttk.Button(top, text="扫描", command=self.kick_scan, width=6).pack(side="right", padx=(4, 0))
        ttk.Button(top, text="索引位置", command=self.manage_dirs, width=9).pack(side="right")

        # ================= 搜索行 =================
        sf = ttk.Frame(frm)
        sf.grid(row=1, column=0, columnspan=2, sticky="we", pady=(0, 4))
        self.mode_var = tk.StringVar(value="smart")
        for text, val in (("智能", "smart"), ("文件名", "name"), ("内容", "content"),
                          ("语义", "semantic"), ("相似图", "similar")):
            ttk.Radiobutton(sf, text=text, value=val, variable=self.mode_var,
                            command=self.on_mode_change).pack(side="left")
        self.query_var = tk.StringVar()
        self.query_entry = ttk.Entry(sf, textvariable=self.query_var, width=52)
        self.query_entry.pack(side="left", padx=(10, 6), fill="x", expand=True)
        self.query_entry.bind("<Return>", lambda e: self.do_search())
        self.query_var.trace_add("write", self.on_query_typed)
        self.search_btn = ttk.Button(sf, text="搜索", command=self.do_search, width=8)
        self.search_btn.pack(side="left")
        self.similar_btn = ttk.Button(sf, text="选择样图…", command=self.pick_similar_image,
                                      width=10)
        # 样图按钮仅在相似图模式显示（on_mode_change 控制）
        self._similar_pick = None

        # ================= 过滤行（两行：类型一行，时间/大小/路径一行） =================
        ff = ttk.Frame(frm)
        ff.grid(row=2, column=0, columnspan=2, sticky="we", pady=(0, 6))
        self.type_vars = {}
        tf = ttk.Frame(ff)
        tf.pack(fill="x")
        self.all_type_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(tf, text="全部类型", variable=self.all_type_var,
                        command=self.on_all_type_toggle, style="Type.TCheckbutton").pack(side="left")
        for g in core.GROUP_ORDER:
            v = tk.BooleanVar(value=False)
            self.type_vars[g] = v
            ttk.Checkbutton(tf, text=core.GROUP_NAMES[g], variable=v,
                            style="Type.TCheckbutton").pack(side="left")
        sf2 = ttk.Frame(ff)
        sf2.pack(fill="x", pady=(2, 0))
        ttk.Label(sf2, text="时间:").pack(side="left")
        self.time_var = tk.StringVar(value=TIME_PRESETS[0][0])
        self.time_combo = ttk.Combobox(sf2, textvariable=self.time_var, width=8,
                                       state="readonly",
                                       values=[t[0] for t in TIME_PRESETS])
        self.time_combo.pack(side="left")
        ttk.Label(sf2, text="大小:").pack(side="left", padx=(10, 2))
        self.size_var = tk.StringVar(value=SIZE_PRESETS[0][0])
        self.size_combo = ttk.Combobox(sf2, textvariable=self.size_var, width=9,
                                       state="readonly",
                                       values=[s[0] for s in SIZE_PRESETS])
        self.size_combo.pack(side="left")
        ttk.Label(sf2, text="路径:").pack(side="left", padx=(10, 2))
        self.path_var = tk.StringVar()
        ttk.Entry(sf2, textvariable=self.path_var).pack(side="left", fill="x", expand=True)

        # ================= 主体：结果 + 预览 =================
        body = ttk.Frame(frm)
        body.grid(row=3, column=0, columnspan=2, sticky="nsew")
        frm.rowconfigure(3, weight=1)
        frm.columnconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)

        cols = ("pick", "name", "type", "snip", "size", "mtime", "path")
        self.tree = ttk.Treeview(body, columns=cols, show="headings", selectmode="browse")
        heads = (("pick", "✔", 26, "center"), ("name", "文件名", 140, "w"),
                 ("type", "类型", 40, "center"), ("snip", "命中片段", 160, "w"),
                 ("size", "大小", 50, "e"), ("mtime", "修改时间", 95, "w"),
                 ("path", "路径", 130, "w"))
        for cid, text, w, anchor in heads:
            self.tree.heading(cid, text=text)
            self.tree.column(cid, width=w, anchor=anchor,
                             stretch=(cid in ("name", "snip")))
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview)
        sb.grid(row=0, column=1, sticky="ns")
        xsb = ttk.Scrollbar(body, orient="horizontal", command=self.tree.xview)
        xsb.grid(row=1, column=0, sticky="we")
        self.tree.configure(yscrollcommand=sb.set, xscrollcommand=xsb.set)
        self.tree.bind("<<TreeviewSelect>>", self.on_select_result)
        self.tree.bind("<Button-1>", self.on_tree_click)
        self.tree.bind("<Double-1>", lambda e: self.open_current())

        # ---- 预览面板 ----
        pv = ttk.LabelFrame(body, text="预览", padding=6)
        pv.grid(row=0, column=2, sticky="ns", padx=(6, 0))
        body.columnconfigure(2, minsize=380)

        self.pv_title = tk.StringVar(value="（未选择文件）")
        ttk.Label(pv, textvariable=self.pv_title, font=("Microsoft YaHei UI", 10, "bold"),
                  wraplength=330, justify="left").grid(row=0, column=0, sticky="w")
        self.pv_attr = tk.StringVar(value="")
        ttk.Label(pv, textvariable=self.pv_attr, foreground="#666666",
                  font=FONT_SMALL, wraplength=330, justify="left").grid(
            row=1, column=0, sticky="w", pady=(2, 4))

        self.pv_stack = ttk.Frame(pv)
        self.pv_stack.grid(row=2, column=0, sticky="nsew")
        pv.rowconfigure(2, weight=1)
        pv.columnconfigure(0, weight=1)
        self.pv_stack.rowconfigure(0, weight=1)
        self.pv_stack.columnconfigure(0, weight=1)

        # 图片/PDF 画布
        self.pv_canvas = tk.Canvas(self.pv_stack, background="#e9e9ee",
                                   highlightthickness=0)
        self.pv_canvas.grid(row=0, column=0, sticky="nsew")
        self.pv_canvas.bind("<Configure>", lambda e: self._debounce_preview())
        # 文本预览
        self.pv_text = tk.Text(self.pv_stack, wrap="word", width=44, font=("Consolas", 9),
                               state="disabled", background="#fbfbfb")
        self.pv_text.tag_configure("hit", background="#ffe27a", foreground="#c00000")
        self.pv_text.tag_configure("cur", background="#ff9d3c", foreground="#ffffff")

        # PDF 翻页条
        self.pdfnav = ttk.Frame(pv)
        self.pdfnav.grid(row=3, column=0, sticky="w", pady=(2, 0))
        self.pdf_lbl = tk.StringVar(value="")
        ttk.Button(self.pdfnav, text="◀", width=3, command=lambda: self.pdf_nav(-1)).pack(side="left")
        ttk.Label(self.pdfnav, textvariable=self.pdf_lbl, width=12, anchor="center").pack(side="left")
        ttk.Button(self.pdfnav, text="▶", width=3, command=lambda: self.pdf_nav(1)).pack(side="left")

        # 文件内搜索
        ins = ttk.Frame(pv)
        ins.grid(row=4, column=0, sticky="we", pady=(4, 0))
        ttk.Label(ins, text="文件内搜索:").pack(side="left")
        self.insearch_var = tk.StringVar()
        e = ttk.Entry(ins, textvariable=self.insearch_var, width=18)
        e.pack(side="left", fill="x", expand=True, padx=(4, 4))
        e.bind("<Return>", lambda ev: self.search_in_doc())
        ttk.Button(ins, text="定位", command=self.search_in_doc, width=6).pack(side="left")

        btns = ttk.Frame(pv)
        btns.grid(row=5, column=0, sticky="we", pady=(6, 0))
        for text, cmd, w in (("打开文件", self.open_current, 8),
                             ("打开目录", self.open_current_dir, 8),
                             ("复制路径", self.copy_path, 8),
                             ("捞到文件夹…", self.export_checked, 12)):
            ttk.Button(btns, text=text, command=cmd, width=w).pack(side="left", padx=(0, 5))
        self.pv_btn_row = btns

        # ================= 状态栏 =================
        stf = ttk.Frame(frm)
        stf.grid(row=4, column=0, columnspan=2, sticky="we", pady=(6, 0))
        self.status_var = tk.StringVar(value="点「管理索引位置」选择要索引的磁盘（默认全选本地磁盘）；OCR/语义模型首次使用自动下载")
        self.status_lbl = ttk.Label(stf, textvariable=self.status_var,
                                    foreground="#555555", font=FONT_SMALL, cursor="hand2")
        self.status_lbl.pack(side="left")
        self.status_lbl.bind("<Button-1>", lambda e: self._open_progress())
        self.prog = ttk.Progressbar(stf, mode="determinate", length=180)
        self.prog.pack(side="right")

        self.refresh_dirs_label()
        self.root.after(120, self._start_index_thread)
        self.root.after(500, self._auto_scan_kick)

    # ================= 窗口/设置 =================
    def center_window(self, w, h):
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.root.geometry(f"{w}x{h}+{(sw - w) // 2}+{max(30, (sh - h) // 3)}")

    def _load_settings(self):
        d = {"auto_scan_min": 30, "ocr_enabled": True, "export_dir": "",
             "selected_drives": [], "extract_code": False}
        try:
            with open(settings_path(), encoding="utf-8") as f:
                d.update(json.load(f))
        except Exception:
            pass
        return d

    def save_settings(self):
        try:
            with open(settings_path(), "w", encoding="utf-8") as f:
                json.dump(self.settings, f, ensure_ascii=False, indent=1)
        except Exception:
            pass

    # ================= 索引目录管理 =================
    def refresh_dirs_label(self):
        dirs = self.idx.get_config("dirs", [])
        if not dirs:
            self.dirs_var.set("索引位置：未设置（点右上「索引位置」选择磁盘）")
        else:
            names = " ; ".join(d["path"] + ("" if d.get("enabled") else "（停用）")
                               for d in dirs)
            if len(names) > 72:
                names = names[:72] + "…"
            self.dirs_var.set(f"索引位置[{len(dirs)}]: {names}")

    def manage_dirs(self):
        """索引位置管理：本机磁盘多选（默认全选固定盘）+ 自定义路径（UNC/文件夹）。"""
        dlg = tk.Toplevel(self.root)
        dlg.title("管理索引位置")
        dlg.geometry("640x420")
        dlg.transient(self.root)
        dlg.grab_set()
        frm = ttk.Frame(dlg, padding=12)
        frm.pack(fill="both", expand=True)

        # ---- 磁盘多选 ----
        ttk.Label(frm, text="选择要索引的磁盘（默认全选本地磁盘）:").pack(anchor="w")
        drive_frame = ttk.LabelFrame(frm, text="磁盘", padding=6)
        drive_frame.pack(fill="x", pady=(4, 8))
        drives = core.list_drives()
        configured = {os.path.abspath(d["path"]).lower()
                      for d in self.idx.get_config("dirs", []) if d.get("enabled")}
        drive_vars = {}
        for i, (letter, tname) in enumerate(drives):
            v = tk.BooleanVar(value=(letter.lower() in configured
                                     or (not configured and tname == "本地磁盘")))
            cb = ttk.Checkbutton(drive_frame, text=f"{letter} {tname}", variable=v)
            cb.grid(row=i // 3, column=i % 3, sticky="w", padx=6, pady=2)
            drive_frame.columnconfigure(i % 3, weight=1)
            drive_vars[letter] = (v, tname)

        # ---- 自定义路径 ----
        ttk.Label(frm, text="自定义路径（UNC 网络共享或特定文件夹，每行一个）:").pack(
            anchor="w", pady=(8, 2))
        custom_text = tk.Text(frm, height=4, font=("Consolas", 9))
        custom_text.pack(fill="both", expand=True)
        drive_letters = {letter.lower() for letter, _t in drives}
        for d in self.idx.get_config("dirs", []):
            p = d["path"]
            if os.path.abspath(p).lower() not in drive_letters:
                custom_text.insert("end", p + "\n")

        self._code_var = tk.BooleanVar(value=bool(self.settings.get("extract_code", False)))
        ttk.Checkbutton(
            frm, variable=self._code_var,
            text="索引代码/文本类文件内容（.log/.json/.tmp 等，默认关：数量大时显著拖慢首次索引）"
        ).pack(anchor="w", pady=(4, 0))
        hint = ttk.Label(frm, text="提示：Windows / Program Files / AppData 等系统目录自动跳过",
                         foreground="#777777", font=FONT_SMALL)
        hint.pack(anchor="w", pady=(4, 0))

        def collect():
            dirs = []
            for letter, (v, _t) in drive_vars.items():
                if v.get():
                    dirs.append({"path": letter, "enabled": True})
            for line in custom_text.get("1.0", "end").splitlines():
                p = line.strip()
                if p and os.path.exists(p):
                    dirs.append({"path": p, "enabled": True})
            return dirs

        def save_and_scan():
            dirs = collect()
            if not dirs:
                self._warn("请至少选择一个磁盘或填写一个有效路径")
                return
            self.settings["extract_code"] = bool(self._code_var.get())
            self.save_settings()
            self.idx.set_config("dirs", dirs)
            self.refresh_dirs_label()
            dlg.destroy()
            self.kick_scan()

        btns = ttk.Frame(frm)
        btns.pack(fill="x", pady=(10, 0))
        ttk.Button(btns, text="保存并开始扫描", command=save_and_scan, width=16).pack(side="left")
        ttk.Button(btns, text="关闭", command=dlg.destroy, width=8).pack(side="right")

    # ================= 索引线程 =================
    def _start_index_thread(self):
        self.kick_scan()

    def _auto_scan_kick(self):
        self.kick_scan()

    def _open_progress(self):
        """打开（或置前）索引进度窗口。"""
        if self.prog_win is None or not self.prog_win.winfo_exists():
            self.prog_win = ProgressWindow(self)
        else:
            self.prog_win.lift()

    def kick_scan(self):
        """触发一轮「扫描+提取+OCR+向量」；线程空闲才启动。"""
        if not self.idx_busy:
            self.idx_busy = True          # 先占位，防重复触发
            if not self.silent:
                self._open_progress()
            threading.Thread(target=self._index_round, daemon=True).start()
        else:
            self.status_var.set("索引已在运行中…")

    def toggle_pause(self):
        if self.idx_pause.is_set():
            self.idx_pause.clear()
            self.pause_btn.configure(text="暂停")
            self.status_var.set("索引已恢复")
        else:
            self.idx_pause.set()
            self.pause_btn.configure(text="恢复")
            self.status_var.set("索引已暂停（搜索仍可用）")

    def _wait_pause(self):
        """索引过程中响应暂停；返回 False 表示应中止本轮。"""
        while self.idx_pause.is_set():
            if self.idx_stop.is_set():
                return False
            time.sleep(0.2)
        return not self.idx_stop.is_set()

    def _index_round(self):
        self.idx_busy = True
        try:
            dirs_cfg = [d for d in self.idx.get_config("dirs", []) if d.get("enabled")]
            # 归一化 + 去重 + 剔除嵌套（自定义路径在已选磁盘内时跳过，避免重复扫描）
            dirs = []
            seen_roots = []
            for d in dirs_cfg:
                r = os.path.abspath(d["path"])
                key = r.lower().rstrip("\\/") or r.lower()
                if any(key.startswith(k + "\\") for k in seen_roots):
                    continue
                seen_roots = [k for k in seen_roots if not k.startswith(key + "\\")]
                seen_roots.append(key)
                dirs.append(r)
            if not dirs:
                self.q.put(("idx_status", "没有启用的索引位置：点「管理索引位置」选择磁盘"))
                self.q.put(("idx_prog", 0.0, "等待配置"))
                return
            stale = self.idx.purge_outside_roots(dirs)
            if stale:
                self.q.put(("idx_status", f"清理已移除目录的残留索引 {stale} 条"))

            def phase_prog(b0, b1, phase):
                """把子阶段 (done,total,text) 映射到整体 [b0,b1] 进度带。"""
                def cb(done, total, text):
                    frac = (done / total) if total else 0.0
                    self.q.put(("idx_prog", b0 + (b1 - b0) * min(1.0, frac), text))
                    self.q.put(("idx_phase", phase, done, total, text))
                return cb

            n_dirs = len(dirs)
            own_dir = tool_base()          # 跳过工具自身（索引库/模型/程序文件）
            for i, d in enumerate(dirs):
                if not self._wait_pause():
                    return
                b0 = 0.0 + 0.35 * i / n_dirs
                b1 = 0.35 * (i + 1) / n_dirs
                self.q.put(("idx_status", f"扫描变更: {d}"))
                # 预计文件数作进度分母（缓存于 meta，避免每次双遍历）
                counts = self.idx.get_config("dir_file_counts", {})
                total_hint = counts.get(d.lower())
                if not total_hint:
                    self.q.put(("idx_prog", b0, f"统计文件数: {d}"))
                    cnt = {"n": 0}
                    low = own_dir.lower().rstrip("\\/") + "\\"
                    for p, _s, _m in core.iter_files_parallel(d, workers=8):
                        if not p.lower().startswith(low):
                            cnt["n"] += 1
                        if cnt["n"] % 20000 == 0 and cnt["n"]:
                            self.q.put(("idx_prog", b0,
                                        f"统计文件数: {d} 已发现 {cnt['n']}"))
                    total_hint = max(1, cnt["n"])
                    counts[d.lower()] = total_hint
                    self.idx.set_config("dir_file_counts", counts)
                r = self.idx.scan_dir(
                    d, total_hint=total_hint,
                    progress=phase_prog(b0, b1, "scan"),
                    cancel=lambda: not self._wait_pause(),
                    exclude=own_dir)
                self.q.put(("idx_scan_done", d, r))

            # 内容提取（35% -> 100%）；OCR/语义向量由独立后台线程处理
            while True:
                if not self._wait_pause():
                    return
                pend = self.idx.stats()["pending"]
                if not pend:
                    break
                done = self.idx.extract_pending(
                    progress=phase_prog(0.35, 1.0, "extract"),
                    cancel=lambda: not self._wait_pause(),
                    extract_code=self.settings.get("extract_code", False))
                if not done:
                    break

            self.q.put(("idx_prog", 1.0, "索引就绪"))
            st = self.idx.stats()
            self.q.put(("idx_done", st))
        except Exception as e:
            self.q.put(("idx_status", f"索引异常: {e}"))
            self.q.put(("idx_prog", 0.0, ""))
        finally:
            self.idx_busy = False
        # 主流程结束后：OCR / 语义向量交给独立后台线程慢慢补
        if self.settings.get("ocr_enabled"):
            self._start_ocr_worker()
        if vision.clip_ready():
            self._start_clip_worker()

    # ================= OCR / 语义：独立后台线程（不阻塞主索引流程） =================
    def _bg_db(self):
        """后台线程专用数据库连接（WAL 多写者，busy_timeout 防冲突）。"""
        import sqlite3
        con = sqlite3.connect(index_db_path(), check_same_thread=False, timeout=20)
        con.execute("PRAGMA busy_timeout=20000")
        return con

    def _start_ocr_worker(self):
        if self._ocr_busy or self.idx_stop.is_set():
            return
        self._ocr_busy = True
        self.prog_data["finished"] = False
        threading.Thread(target=self._ocr_worker, daemon=True).start()

    def _ocr_worker(self):
        con = None
        done = 0
        try:
            if not vision.ocr_ready():
                self.q.put(("ocr_status", "图片OCR: 安装依赖（约 60MB，一次性）…"))
                vision.ensure_ocr(progress=lambda s: self.q.put(("ocr_status", s)))
            con = self._bg_db()
            total = (self.idx.ocr_stats(con=con)[0] or 0)
            while not self.idx_stop.is_set():
                if not self._wait_pause():
                    return
                batch = self.idx.ocr_next_batch(10, con=con)
                if not batch:
                    self.q.put(("ocr_status",
                                f"图片OCR后台完成（累计 {done} 张）" if done else ""))
                    return
                for doc_id, path, size in batch:
                    if self.idx_stop.is_set():
                        return
                    if not self._wait_pause():
                        return
                    done += 1
                    if size < 20 * 1024:      # 小图（图标/缩略图）不值得 OCR
                        self.idx.add_ocr_text(doc_id, "", con=con)
                        continue
                    text, _err = vision.ocr_file(path)
                    self.idx.add_ocr_text(doc_id, text or "", con=con)
                    self.q.put(("ocr_status",
                                f"图片OCR后台识别 {done}/{max(done, total)}: "
                                f"{os.path.basename(path)}"))
                    self.q.put(("idx_phase", "ocr", done, max(done, total),
                                f"OCR {os.path.basename(path)}"))
        except Exception as e:
            self.q.put(("ocr_status", f"图片OCR 异常: {e}"))
        finally:
            self._ocr_busy = False
            if con:
                try:
                    con.close()
                except Exception:
                    pass

    def _start_clip_worker(self):
        if self._clip_worker_busy or self.idx_stop.is_set():
            return
        con = self._bg_db()
        try:
            pending = con.execute(
                "SELECT COUNT(*) FROM docs WHERE grp='image' AND clip IS NULL "
                "AND extracted=1").fetchone()[0]
        finally:
            con.close()
        if not pending:
            return
        self._clip_worker_busy = True
        threading.Thread(target=self._clip_worker, daemon=True).start()

    def _clip_worker(self):
        con = None
        n_done = 0
        try:
            con = self._bg_db()
            while not self.idx_stop.is_set():
                if not self._wait_pause():
                    return
                rows = con.execute(
                    "SELECT doc_id, path FROM docs WHERE grp='image' AND clip IS NULL "
                    "AND extracted=1 LIMIT 10").fetchall()
                if not rows:
                    self.q.put(("clip_status",
                                f"语义向量后台构建完成（{n_done} 张）" if n_done else ""))
                    return
                for doc_id, path in rows:
                    if self.idx_stop.is_set():
                        return
                    if not self._wait_pause():
                        return
                    try:
                        vec = vision.clip_encode_image(path)
                        con.execute("UPDATE docs SET clip=? WHERE doc_id=?", (vec, doc_id))
                        n_done += 1
                        con.commit()
                        self.q.put(("clip_status",
                                    f"语义向量后台构建中… 已完成 {n_done} 张"))
                    except Exception as e:
                        con.execute("UPDATE docs SET note=? WHERE doc_id=?",
                                    (f"向量失败: {e}", doc_id))
                        con.commit()
        except Exception as e:
            self.q.put(("clip_status", f"语义向量异常: {e}"))
        finally:
            self._clip_worker_busy = False
            if con:
                try:
                    con.close()
                except Exception:
                    pass

    def enable_ocr(self):
        if self.settings.get("ocr_enabled"):
            self.settings["ocr_enabled"] = False
            self.save_settings()
            self.ocr_btn.configure(text="OCR:开")
            self.status_var.set("图片 OCR 已关")
            return
        self.settings["ocr_enabled"] = True
        self.save_settings()
        self.ocr_btn.configure(text="OCR:关")
        self.status_var.set("图片 OCR 已启用（后台线程自动识别图片文字）")
        self._start_ocr_worker()

    def enable_clip(self):
        if self._clip_enabling:
            return
        self._clip_enabling = True

        def worker():
            try:
                if not vision.clip_ready():
                    self.q.put(("idx_status", "启用语义搜索：开始下载（约 1.2GB）…"))
                    vision.ensure_clip(progress=lambda s: self.q.put(("idx_status", s)))
                self.q.put(("idx_status", "语义搜索已就绪，后台开始为图片构建向量…"))
                self._start_clip_worker()
            except Exception as e:
                self.q.put(("idx_status", f"语义搜索启用失败: {e}"))
            finally:
                self._clip_enabling = False

        if not self._ask("启用语义搜索？\n\n首次将自动下载 torch CPU + 中文 CLIP 模型约 1.2GB\n"
                         "（国内镜像，之后离线可用）。向量由后台线程构建，\n"
                         "数万图片需要数小时（不阻塞搜索与索引）。"):
            self._clip_enabling = False
            return
        threading.Thread(target=worker, daemon=True).start()

    _clip_enabling = False

    # ================= 搜索 =================
    def on_mode_change(self):
        if self.mode_var.get() == "similar":
            self.similar_btn.pack(side="left", before=self.query_entry)
        else:
            self.similar_btn.pack_forget()

    def on_query_typed(self, *_):
        # 文件名/智能模式输入即搜（防抖）；内容模式等回车/按钮
        if self.mode_var.get() in ("name", "smart"):
            old = self._after.get("search")
            if old:
                self.root.after_cancel(old)
            self._after["search"] = self.root.after(350, self.do_search)

    def _time_filter(self):
        name = self.time_var.get()
        for t, days in TIME_PRESETS:
            if t == name and days:
                return time.time() - days * 86400, None
        return None, None

    def _size_filter(self):
        name = self.size_var.get()
        for t, lo, hi in SIZE_PRESETS:
            if t == name:
                MB = 1024 * 1024
                return (lo * MB if lo else None, hi * MB if hi else None)
        return None, None

    def _type_filter(self):
        if self.all_type_var.get():
            return None
        return [g for g, v in self.type_vars.items() if v.get()] or ["__none__"]

    def on_all_type_toggle(self):
        if self.all_type_var.get():
            for v in self.type_vars.values():
                v.set(False)

    def do_search(self, *_):
        if self._searching:
            return
        mode = self.mode_var.get()
        if mode == "semantic":
            self.do_semantic_search()
            return
        if mode == "similar":
            self.pick_similar_image()
            return
        q = self.query_var.get().strip()
        groups = self._type_filter()
        tmin, _ = self._time_filter()
        smin, smax = self._size_filter()
        path_kw = self.path_var.get().strip() or None

        self._searching = True
        self.search_btn.configure(state="disabled")
        self.status_var.set("搜索中…")
        gen = self._search_gen = self._search_gen + 1
        threading.Thread(target=self._search_worker, daemon=True,
                         args=(gen, mode, q, groups, tmin, smin, smax, path_kw)).start()

    def _search_worker(self, gen, mode, q, groups, tmin, smin, smax, path_kw):
        t0 = time.time()
        try:
            rows, note = [], ""
            if mode == "name":
                rows = self.idx.search_name(q, groups=groups, tmin=tmin,
                                            smin=smin, smax=smax, path_kw=path_kw)
            elif mode == "content":
                rows, ign, note = self.idx.search_content(
                    q, groups=groups, tmin=tmin, smin=smin, smax=smax, path_kw=path_kw)
                if ign:
                    note = f"短词已忽略: {'、'.join(ign)}"
            else:  # smart: 文件名优先 + 内容合并
                name_rows = self.idx.search_name(q, groups=groups, tmin=tmin,
                                                 smin=smin, smax=smax, path_kw=path_kw)
                seen = {r["doc_id"] for r in name_rows}
                crows, ign, note = self.idx.search_content(
                    q, groups=groups, tmin=tmin, smin=smin, smax=smax, path_kw=path_kw)
                if ign:
                    note = f"短词已忽略: {'、'.join(ign)}"
                rows = name_rows + [r for r in crows if r["doc_id"] not in seen]
            self.root.after(0, lambda: self._show_results(gen, rows, note,
                                                          time.time() - t0, q))
        except Exception as e:
            msg = str(e)
            self.root.after(0, lambda: self._search_error(gen, msg))

    def do_semantic_search(self):
        q = self.query_var.get().strip()
        if not q:
            self._warn("请输入画面描述，如「有大桥的照片」")
            return
        if not vision.clip_ready():
            self._warn("语义搜索尚未启用：请先点顶栏「语义搜索」下载模型")
            return
        groups = self._type_filter()
        f = {"grp": groups[0] if groups and len(groups) == 1 else None}
        gen = self._search_gen = self._search_gen + 1
        self.status_var.set("语义检索中…")

        def worker():
            try:
                rows = vision.semantic_search(self.idx, q, topk=200, filters=f)
                self.root.after(0, lambda: self._show_results(gen, rows, "",
                                                              0, q))
            except Exception as e:
                msg = str(e)
                self.root.after(0, lambda: self._search_error(gen, msg))

        threading.Thread(target=worker, daemon=True).start()

    def pick_similar_image(self):
        p = filedialog.askopenfilename(title="选择样图（找相似/重复图片）",
                                       filetypes=[("图片", "*.jpg *.jpeg *.png *.bmp *.webp"),
                                                  ("所有文件", "*.*")])
        if not p:
            return
        ph = vision.phash_file(p)
        if not ph:
            self._warn("无法读取该图片")
            return
        groups = self._type_filter()
        grp = groups[0] if groups and len(groups) == 1 else None
        rows = self.idx.search_similar(ph, max_dist=14, group=grp or None)
        for r in rows:
            r["snip"] = f"相似度距离 {r['dist']}/64"
        self._search_gen += 1
        self._show_results(self._search_gen, rows, "", 0, os.path.basename(p))
        self.status_var.set(f"以图搜图「{os.path.basename(p)}」: 命中 {len(rows)} 张（距离越小越相似）")

    def _show_results(self, gen, rows, note, elapsed, q):
        if gen != self._search_gen:
            return
        self._searching = False
        self.search_btn.configure(state="normal")
        self.results = rows
        self.checked = {}
        self.tree.delete(*self.tree.get_children())
        for i, r in enumerate(rows):
            self.tree.insert("", "end", iid=str(r["doc_id"]),
                             values=("", r["name"],
                                     core.GROUP_NAMES.get(r["grp"], r["grp"]),
                                     (r.get("snip") or "")[:120],
                                     core.human_size(r["size"]),
                                     core.human_time(r["mtime"]),
                                     os.path.dirname(r["path"])))
        msg = f"结果 {len(rows)} 个 · {elapsed:.2f}s"
        if note:
            msg += f" · {note}"
        if not rows:
            msg += " —— 试试减少筛选条件，或确认该类型的索引已建好"
        self.status_var.set(msg)
        if rows:
            self.tree.selection_set(str(rows[0]["doc_id"]))

    def _search_error(self, gen, msg):
        if gen != self._search_gen:
            return
        self._searching = False
        self.search_btn.configure(state="normal")
        self.status_var.set("搜索失败: " + msg)

    # ================= 结果交互 =================
    def on_tree_click(self, event):
        region = self.tree.identify("region", event.x, event.y)
        if region != "cell":
            return
        col = self.tree.identify_column(event.x)
        iid = self.tree.identify_row(event.y)
        if col == "#1" and iid:      # 勾选列
            did = int(iid)
            if did in self.checked:
                del self.checked[did]
                mark = ""
            else:
                self.checked[did] = True
                mark = "✓"
            vals = list(self.tree.item(iid, "values"))
            vals[0] = mark
            self.tree.item(iid, values=vals)
            return "break"

    def on_select_result(self, _e=None):
        sel = self.tree.selection()
        if not sel:
            return
        doc_id = int(sel[0])
        row = next((r for r in self.results if r["doc_id"] == doc_id), None)
        if row:
            self._preview(row)

    def _current_row(self):
        sel = self.tree.selection()
        if not sel:
            return None
        did = int(sel[0])
        return next((r for r in self.results if r["doc_id"] == did), None)

    # ================= 预览 =================
    def _preview(self, row):
        self.current = row
        self._pdf_doc = None
        self._pdf_page = 0
        self._tkimgs = []
        self.pv_title.set(row["name"])
        self.pv_attr.set(f"{core.human_size(row['size'])} · "
                         f"{core.human_time(row['mtime'])} · {row['path']}")
        for w in (self.pv_canvas, self.pv_text):
            w.grid_forget()
        ext = row["ext"]
        if row["grp"] == "image" and ext in (".jpg", ".jpeg", ".png", ".bmp",
                                             ".gif", ".webp"):
            self.pdfnav.grid_remove()
            self.pv_canvas.grid(row=0, column=0, sticky="nsew")
            self._show_image(row["path"])
        elif ext == ".pdf":
            self.pdfnav.grid()
            self.pv_canvas.grid(row=0, column=0, sticky="nsew")
            self._show_pdf(row["path"], 0)
        else:
            self.pdfnav.grid_remove()
            self._show_text_preview(row)

    def _show_image(self, path):
        self.pv_canvas.delete("all")
        try:
            img = Image.open(path)
            img.load()
        except Exception as e:
            self.pv_canvas.create_text(180, 120, text=f"无法打开图片:\n{e}",
                                       fill="#888888", justify="center")
            return
        self.root.update_idletasks()
        w = max(120, self.pv_canvas.winfo_width())
        h = max(80, self.pv_canvas.winfo_height())
        z = min(w / img.width, h / img.height, 4.0)
        img2 = img.resize((max(1, int(img.width * z)), max(1, int(img.height * z))))
        ph = ImageTk.PhotoImage(img2)
        self._tkimgs.append(ph)
        del self._tkimgs[:-IMG_CACHE_MAX]
        self.pv_canvas.create_image(w // 2, h // 2, image=ph, anchor="center")

    def _show_pdf(self, path, pno):
        try:
            if self._pdf_doc is None or self._pdf_path != path:
                self._pdf_doc = pymupdf.open(path)
                self._pdf_path = path
            n = self._pdf_doc.page_count
            pno = max(0, min(pno, n - 1))
            self._pdf_page = pno
            page = self._pdf_doc[pno]
            self.root.update_idletasks()
            w = max(120, self.pv_canvas.winfo_width()) - 16
            h = max(80, self.pv_canvas.winfo_height()) - 16
            z = min(w / page.rect.width, h / page.rect.height)
            pix = page.get_pixmap(matrix=pymupdf.Matrix(z, z), alpha=False)
            img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
            ph = ImageTk.PhotoImage(img)
            self._tkimgs.append(ph)
            del self._tkimgs[:-IMG_CACHE_MAX]
            self.pv_canvas.delete("all")
            self.pv_canvas.create_image(self.pv_canvas.winfo_width() // 2,
                                        self.pv_canvas.winfo_height() // 2,
                                        image=ph, anchor="center")
            self.pdf_lbl.set(f"第 {pno + 1} / {n} 页")
        except Exception as e:
            self.pv_canvas.delete("all")
            self.pv_canvas.create_text(180, 120, text=f"PDF 打开失败:\n{e}",
                                       fill="#888888", justify="center")

    def _debounce_preview(self):
        old = self._after.get("pv")
        if old:
            self.root.after_cancel(old)
        if self.current:
            row = self.current
            self._after["pv"] = self.root.after(
                200, lambda: self._preview(row) if self.current is row else None)

    def pdf_nav(self, delta):
        if self._pdf_doc and self.current:
            self._show_pdf(self._pdf_path, self._pdf_page + delta)

    def _show_text_preview(self, row):
        self.pv_text.grid(row=0, column=0, sticky="nsew")
        self.pv_text.configure(state="normal")
        self.pv_text.delete("1.0", "end")
        text = None
        note = ""
        doc = self.idx.get_doc_text(row["doc_id"])
        if doc:
            text, _path, _name = doc["text"], doc["path"], doc["name"]
        # 索引里还没有内容：按需即时提取一次（通常 <1 秒；老 Office 格式稍慢）
        if not text and row["ext"] in core.TEXT_EXTRACTABLE:
            if os.path.isfile(row["path"]):
                self.status_var.set("正在提取该文件内容用于预览…")
                self.root.update()
                self.root.configure(cursor="watch")
                try:
                    r = extract.extract_text(row["path"])
                    text, note = r["text"], r["note"] or ""
                except Exception as e:
                    text, note = None, f"提取失败: {e}"
                self.root.configure(cursor="")
                if text:
                    self.status_var.set("预览内容提取完成")
                elif note:
                    self.status_var.set("预览: " + note)
        if text:
            if len(text) > PREVIEW_TEXT_MAX:
                text = text[:PREVIEW_TEXT_MAX] + "\n\n…[预览截断]"
            self.pv_text.insert("1.0", text)
        else:
            msg = (note or row.get("note") or
                   ("该类型不做内容提取，仅可按文件名/属性查看" if row["text_chars"] == 0
                    else "暂无文本内容"))
            self.pv_text.insert("1.0", f"[无法预览内容]\n{msg}\n\n可点击「打开文件」用系统程序查看。")
        self.pv_text.configure(state="disabled")

    def search_in_doc(self):
        kw = self.insearch_var.get().strip()
        row = self.current
        if not row or not kw:
            return
        if self.pv_text.winfo_ismapped():
            # 文本高亮定位
            self.pv_text.tag_remove("hit", "1.0", "end")
            self.pv_text.tag_remove("cur", "1.0", "end")
            content = self.pv_text.get("1.0", "end")
            low, k = content.lower(), kw.lower()
            pos = low.find(k)
            first = None
            while pos != -1:
                start = f"1.0+{pos}c"
                end = f"1.0+{pos + len(kw)}c"
                self.pv_text.tag_add("hit", start, end)
                if first is None:
                    first = (start, end)
                pos = low.find(k, pos + len(kw))
            if first:
                self.pv_text.tag_add("cur", *first)
                self.pv_text.see(first[0])
            else:
                self.status_var.set(f"文件内未找到「{kw}」")
        else:
            # PDF/图片：列出命中页码或 OCR 文本行
            hits = self.idx.search_in_doc(row["doc_id"], kw)
            if hits:
                lines = [f"第{ln}行: {t.strip()[:80]}" for _, ln, t in hits[:20]]
                self.status_var.set(f"文件内命中 {len(hits)} 处: " + " | ".join(lines[:2]))
                self._show_text_preview(row)
                self.root.after(200, lambda: self.search_in_doc())
            else:
                self.status_var.set(f"文件内未找到「{kw}」")

    # ================= 文件操作 =================
    def open_current(self):
        row = self._current_row()
        if row and os.path.isfile(row["path"]):
            os.startfile(row["path"])
        elif row:
            self._warn(f"文件不存在或不可访问:\n{row['path']}")

    def open_current_dir(self):
        row = self._current_row()
        if row and os.path.isdir(os.path.dirname(row["path"])):
            os.startfile(os.path.dirname(row["path"]))

    def copy_path(self):
        row = self._current_row()
        if not row:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(row["path"])
        self.status_var.set("已复制路径: " + row["path"])

    def export_checked(self):
        """批量捞文件：勾选的结果复制到目标文件夹。"""
        docs = [r for r in self.results if r["doc_id"] in self.checked]
        if not docs:
            self._warn("请先在结果列表第一列勾选要捞走的文件（点✔列）")
            return
        missing = [r for r in docs if not os.path.isfile(r["path"])]
        if missing:
            self._warn(f"{len(missing)} 个文件已不存在/不可访问，仅可捞走存在的文件")
            docs = [r for r in docs if os.path.isfile(r["path"])]
            if not docs:
                return

        dlg = tk.Toplevel(self.root)
        dlg.title(f"捞走 {len(docs)} 个文件")
        dlg.geometry("520x230")
        dlg.transient(self.root)
        dlg.grab_set()
        frm = ttk.Frame(dlg, padding=12)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text="目标文件夹:").grid(row=0, column=0, sticky="w")
        dst_var = tk.StringVar(value=self.settings.get("export_dir", ""))
        ttk.Entry(frm, textvariable=dst_var, width=36).grid(row=1, column=0, sticky="we")
        ttk.Button(frm, text="浏览…", width=7,
                   command=lambda: dst_var.set(filedialog.askdirectory() or dst_var.get())
                   ).grid(row=1, column=1, padx=(4, 0))
        ttk.Label(frm, text="重名处理:").grid(row=2, column=0, sticky="w", pady=(10, 0))
        pol_var = tk.StringVar(value="rename")
        pr = ttk.Frame(frm)
        pr.grid(row=3, column=0, columnspan=2, sticky="w")
        for val, text in RENAME_POLICY.items():
            ttk.Radiobutton(pr, text=text, value=val, variable=pol_var).pack(side="left", padx=(0, 10))
        info_var = tk.StringVar(value=f"将复制 {len(docs)} 个文件（{core.human_size(sum(r['size'] for r in docs))}）")
        ttk.Label(frm, textvariable=info_var, foreground="#555555").grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(10, 0))

        def start():
            dst = dst_var.get().strip()
            if not dst or not os.path.isdir(dst):
                self._warn("请选择有效的目标文件夹")
                return
            self.settings["export_dir"] = dst
            self.save_settings()
            dlg.destroy()
            self._export_worker(docs, dst, pol_var.get())

        ttk.Button(frm, text="开始复制", command=start, width=12).grid(
            row=5, column=0, sticky="w", pady=(12, 0))
        frm.columnconfigure(0, weight=1)

    def _export_worker(self, docs, dst, policy):
        self.q.put(("exp_status", f"复制中 0/{len(docs)}…"))
        ok = fail = skip = 0
        for i, r in enumerate(docs, 1):
            try:
                base = os.path.basename(r["path"])
                target = os.path.join(dst, base)
                if os.path.exists(target):
                    if policy == "overwrite":
                        pass
                    elif policy == "skip":
                        skip += 1
                        self.q.put(("exp_status", f"复制中 {i}/{len(docs)}（跳过重复）"))
                        continue
                    else:
                        stem, ext = os.path.splitext(base)
                        k = 1
                        while os.path.exists(target):
                            target = os.path.join(dst, f"{stem}({k}){ext}")
                            k += 1
                shutil.copy2(r["path"], target)
                ok += 1
            except Exception as e:
                fail += 1
                self.q.put(("exp_status", f"失败: {base}: {e}"))
            if i % 5 == 0 or i == len(docs):
                self.q.put(("exp_status", f"复制中 {i}/{len(docs)}…"))
        self.q.put(("exp_done", ok, fail, skip, dst))

    # ================= 弹窗/轮询 =================
    def poll(self):
        try:
            while True:
                ev = self.q.get_nowait()
                kind = ev[0]
                if kind == "idx_prog":
                    frac, text = ev[1], ev[2]
                    self.prog.configure(value=min(100.0, max(0.0, frac * 100)))
                    if text:
                        self.status_var.set(text)
                elif kind == "ocr_status":
                    if not self.idx_busy and ev[1]:
                        self.status_var.set(ev[1])
                elif kind == "clip_status":
                    if not self.idx_busy and ev[1]:
                        self.status_var.set(ev[1])
                elif kind == "idx_phase":
                    _, phase, done, total, text = ev
                    self.prog_data[phase] = {"done": done, "total": total}
                    if text:
                        self.prog_data["current"] = text
                elif kind == "idx_status":
                    self.status_var.set(ev[1])
                elif kind == "idx_scan_done":
                    _, d, r = ev
                    if r["added"] or r["changed"] or r["removed"]:
                        self.status_var.set(
                            f"扫描 {os.path.basename(d)}: 新增 {r['added']} 变更 "
                            f"{r['changed']} 删除 {r['removed']}")
                elif kind == "idx_done":
                    st = ev[1]
                    self.prog_data["finished"] = True
                    self.status_var.set(
                        f"索引就绪：文件 {st['total']} · 已提取 {st['extracted']} · "
                        f"有内容 {st['with_text']} · 待提取 {st['pending']}")
                    # 定时自动增量重扫
                    if self._auto_scan_id:
                        try:
                            self.root.after_cancel(self._auto_scan_id)
                        except Exception:
                            pass
                    minutes = max(1, int(self.settings.get("auto_scan_min", 10)))
                    self._auto_scan_id = self.root.after(
                        minutes * 60 * 1000, self.kick_scan)
                elif kind == "exp_status":
                    self.status_var.set(ev[1])
                elif kind == "exp_done":
                    _, ok, fail, skip, dst = ev
                    self.status_var.set(f"捞文件完成：成功 {ok} 跳过 {skip} 失败 {fail} -> {dst}")
                    if not self.silent:
                        if self._ask(f"复制完成：成功 {ok} / 跳过 {skip} / 失败 {fail}\n\n打开目标文件夹？"):
                            os.startfile(dst)
                elif kind == "alert":
                    _, level, msg = ev
                    if level == "warn":
                        self._warn(msg)
                    elif level == "error":
                        self._error(msg)
                    else:
                        self._info(msg)
        except queue.Empty:
            pass
        self.root.after(150, self.poll)

    # ---------- 弹窗 ----------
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

    def on_close(self):
        self.idx_stop.set()
        self.save_settings()
        try:
            self.idx.close()
        except Exception:
            pass
        self.root.destroy()


# ---------------- selftest ----------------

def selftest():
    """无头自测：构造测试文件 -> 索引 -> 搜索 -> 预览 -> 退出。"""
    import tempfile
    import zipfile

    d = tempfile.mkdtemp(prefix="ff_gui_")
    sub = os.path.join(d, "docs")
    os.makedirs(sub)
    open(os.path.join(sub, "验收报告.txt"), "w", encoding="utf-8").write(
        "项目验收结论：全部通过\n备注：无遗留问题")
    open(os.path.join(d, "预算表.md"), "w", encoding="utf-8").write(
        "# 年度预算\n总预算五百万元整")
    docx = os.path.join(d, "会议纪要.docx")
    with zipfile.ZipFile(docx, "w") as z:
        z.writestr("word/document.xml",
                   "<?xml version='1.0'?><w:document xmlns:w='urn:x'>"
                   "<w:body><w:p><w:r><w:t>会议决定通过验收</w:t></w:r></w:p></w:body></w:document>")
    from PIL import Image
    img = os.path.join(d, "截图.png")
    Image.new("RGB", (300, 200), (30, 144, 255)).save(img)

    root = tk.Tk()
    app = App(root, db_path=os.path.join(d, "selftest.db"))
    app.silent = True
    app.settings["ocr_enabled"] = False      # 自测不下载 OCR 依赖
    dirs = [{"path": d, "enabled": True}]
    app.idx.set_config("dirs", dirs)
    app.refresh_dirs_label()

    results = []

    def step():
        if app.idx_busy:                       # 等索引轮结束
            root.after(300, step)
            return
        st = app.idx.stats()
        results.append(("indexed", st["total"] >= 4 and st["with_text"] >= 3))
        # 同步调用搜索逻辑
        app.query_var.set("验收")
        app.mode_var.set("smart")
        app._search_gen += 1
        rows_name = app.idx.search_name("验收")
        rows_content, ign, note = app.idx.search_content("验收")
        results.append(("name_hit", any("验收报告" in r["name"] for r in rows_name)))
        results.append(("content_hit", any("验收报告" in r["name"] for r in rows_content)))
        # 预览
        if rows_content:
            app._preview(rows_content[0])
            root.update()
            results.append(("preview", True))
        # 相似图
        ph = vision.phash_file(img)
        sim = app.idx.search_similar(ph, max_dist=0)
        results.append(("similar", any("截图" in r["name"] for r in sim)))
        print("SELFTEST file_finder:", results,
              "| all PASS" if all(v is True for _, v in results) else "| CHECK")
        try:
            import tempfile as _tf
            with open(os.path.join(_tf.gettempdir(), "file_finder_selftest_result.txt"),
                      "w", encoding="utf-8") as f:
                f.write(str(results))
        except Exception:
            pass
        app.idx_stop.set()
        app.idx.clear()
        app.idx.close()
        shutil.rmtree(d, ignore_errors=True)
        root.after(150, root.destroy)

    root.after(1500, step)
    root.after(4000, lambda: root.after(1, lambda: None))
    root.after(8000, root.destroy)             # 兜底退出
    root.mainloop()



class ProgressWindow(tk.Toplevel):
    """索引进度窗口：总进度 + 各阶段百分比 + 速度/剩余时间 + 当前文件 + 统计。"""

    REFRESH_MS = 500

    def __init__(self, app: "App"):
        super().__init__(app.root)
        self.app = app
        self.title("索引进度")
        self.geometry("560x340")
        self.transient(app.root)
        self._last = None            # (累计完成数, 时间) 估速
        self._overall = 0.0

        frm = ttk.Frame(self, padding=12)
        frm.pack(fill="both", expand=True)

        ttk.Label(frm, text="总进度").grid(row=0, column=0, sticky="w")
        self.var_overall = tk.StringVar(value="0%")
        ttk.Label(frm, textvariable=self.var_overall, font=("Microsoft YaHei UI", 10, "bold")
                  ).grid(row=0, column=1, sticky="e")
        self.bar_overall = ttk.Progressbar(frm, maximum=100)
        self.bar_overall.grid(row=1, column=0, columnspan=2, sticky="we", pady=(2, 8))

        self.phase_vars = {}
        for r, (key, label) in enumerate(
                (("scan", "扫描文件"), ("extract", "提取内容"), ("ocr", "图片OCR(后台)")), start=2):
            v = tk.StringVar(value=f"{label}: —")
            ttk.Label(frm, textvariable=v, font=FONT_SMALL).grid(
                row=r, column=0, columnspan=2, sticky="w", pady=1)
            self.phase_vars[key] = v

        self.var_speed = tk.StringVar(value="速度: —   预计剩余: —")
        ttk.Label(frm, textvariable=self.var_speed, foreground="#555555").grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(8, 0))

        self.var_current = tk.StringVar(value="当前: —")
        ttk.Label(frm, textvariable=self.var_current, foreground="#555555",
                  font=FONT_SMALL, wraplength=520, justify="left").grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(4, 0))

        self.var_stats = tk.StringVar(value="")
        ttk.Label(frm, textvariable=self.var_stats, foreground="#333333",
                  font=FONT_SMALL, wraplength=520, justify="left").grid(
            row=7, column=0, columnspan=2, sticky="w", pady=(10, 0))

        btnf = ttk.Frame(frm)
        btnf.grid(row=8, column=0, columnspan=2, sticky="we", pady=(12, 0))
        ttk.Button(btnf, text="后台运行（关闭窗口）", command=self.destroy, width=18
                   ).pack(side="left")
        self.pause_btn = ttk.Button(btnf, text="暂停索引", command=app.toggle_pause, width=10)
        self.pause_btn.pack(side="left", padx=(8, 0))

        frm.columnconfigure(0, weight=1)

        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.after(self.REFRESH_MS, self.refresh)

    def refresh(self):
        try:
            if not self.winfo_exists():
                return
        except tk.TclError:
            return
        app = self.app
        pd = app.prog_data
        scan = pd.get("scan", {"done": 0, "total": 0})
        ext = pd.get("extract", {"done": 0, "total": 0})
        ocr = pd.get("ocr", {"done": 0, "total": 0})

        scan_f = scan["done"] / scan["total"] if scan["total"] else 0.0
        ext_f = ext["done"] / ext["total"] if ext["total"] else 0.0
        overall = scan_f * 35 + ext_f * 65
        if ext["total"] == 0 and scan["total"] == 0 and not app.idx_busy:
            overall = 100.0 if pd.get("finished") else 0.0
        if not app.idx_busy and pd.get("finished"):
            overall = 100.0
        self._overall = overall
        self.bar_overall.configure(value=min(100.0, overall))
        self.var_overall.set(f"{overall:.0f}%")

        self.phase_vars["scan"].set(
            f"扫描文件: {scan['done']}/{scan['total'] or '—'} ({scan_f*100:.0f}%)")
        self.phase_vars["extract"].set(
            f"提取内容: {ext['done']}/{ext['total'] or '—'} ({ext_f*100:.0f}%)")
        ocr_txt = f"{ocr['done']}/{ocr['total']}" if ocr["total"] else "待处理/已禁用"
        self.phase_vars["ocr"].set(f"图片OCR(后台): {ocr_txt}")

        # 速度与剩余时间（按整体百分比增量）
        now = time.time()
        if self._last:
            dt = now - self._last[1]
            dpct = overall - self._last[0]
            if dt > 0.5 and dpct > 0.01:
                rate = dpct / dt                      # %/s
                remain = max(0.0, 100 - overall) / rate
                self.var_speed.set(f"速度: {rate*100:.1f}%/分钟   "
                                   f"预计剩余: {_fmt_eta(remain)}")
        self._last = (overall, now)

        cur = pd.get("current", "")
        self.var_current.set("当前: " + (cur[:90] if cur else "—"))

        try:
            st = app.idx.stats()
            ocr_st = app.idx.ocr_stats()
            self.var_stats.set(
                f"文件总数 {st['total']} · 已提取 {st['extracted']} · "
                f"已可搜 {st['with_text']} · 待提取 {st['pending']} · "
                f"图片OCR 待处理 {ocr_st[0] or 0} 已完成 {(ocr_st[1] or 0) + (ocr_st[2] or 0)}")
        except Exception:
            pass

        self.after(self.REFRESH_MS, self.refresh)


def _fmt_eta(seconds):
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds}秒"
    m = seconds // 60
    if m < 90:
        return f"{m}分钟"
    h = m // 60
    return f"{h}小时{m % 60}分"


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    root = tk.Tk()
    app = App(root)
    app.root.after(150, app.poll)
    root.mainloop()


if __name__ == "__main__":
    main()
