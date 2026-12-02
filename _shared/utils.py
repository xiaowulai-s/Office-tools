#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_shared.utils — 各工具通用的无依赖小工具函数。"""

import datetime
import json
import os
import subprocess


def human_size(n):
    """字节数 -> '1.5KB' / '850B' / '2.3GB'。"""
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}TB"


def human_time(ts, fmt="%Y-%m-%d %H:%M"):
    """Unix 时间戳 -> 可读时间；非法输入返回 '?'。"""
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime(fmt)
    except (TypeError, ValueError, OSError, OverflowError):
        return "?"


def load_json(path, default=None):
    """读 JSON；失败返回 default（None 时为空 dict）。"""
    if default is None:
        default = {}
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save_json(path, data, indent=1):
    """写 JSON（UTF-8 无转义），自动建目录。"""
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=indent)


def open_path(path):
    """用系统默认程序打开文件/目录（Windows）。"""
    if os.path.isdir(path):
        os.startfile(path)
    elif os.path.isfile(path):
        subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
