#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_shared.guikit — tkinter GUI 通用骨架（字体/样式/窗口定位/弹窗抑制）。"""

import tkinter as tk
from tkinter import ttk

FONT = ("Microsoft YaHei UI", 10)
FONT_SMALL = ("Microsoft YaHei UI", 9)
FONT_BOLD = ("Microsoft YaHei UI", 10, "bold")


def setup_style(root, rowheight=24):
    """统一主题与字体（vista 优先，容错其他系统）。"""
    style = ttk.Style(root)
    try:
        style.theme_use("vista")
    except tk.TclError:
        pass
    style.configure(".", font=FONT)
    style.configure("Treeview", rowheight=rowheight)
    return style


def center_window(root, w, h, vdiv=3, vmin=30):
    """屏幕居中定位窗口（略偏上）。"""
    sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
    root.geometry(f"{w}x{h}+{max(0, (sw - w) // 2)}+{max(vmin, (sh - h) // vdiv)}")
