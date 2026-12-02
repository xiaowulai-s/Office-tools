#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
core.py — 文件枚举与类型系统（file_finder 核心库之一）

职责：
  1. 递归枚举任意盘符 / UNC 网络路径下的文件（跳过系统/回收站目录）
  2. 扩展名 -> 类型分组（文档/表格/演示/PDF/图片/压缩包/代码/视频/音频/CAD/其他）
  3. 人性化的大小 / 时间格式化
"""

import os
import datetime

# 类型分组 -> 中文名（GUI 标签顺序用 GROUP_ORDER）
GROUP_ORDER = ["doc", "sheet", "slide", "pdf", "image",
               "archive", "code", "video", "audio", "cad", "other"]
GROUP_NAMES = {
    "doc": "文档", "sheet": "表格", "slide": "演示", "pdf": "PDF",
    "image": "图片", "archive": "压缩包", "code": "代码",
    "video": "视频", "audio": "音频", "cad": "CAD", "other": "其他",
}

_EXT_GROUPS = {
    "doc": ".doc .docx .txt .md .rtf .odt .wps .log .pages .dot .docm",
    "sheet": ".xls .xlsx .csv .et .xlsm .ods .numbers",
    "slide": ".ppt .pptx .dps .ppsx .odp .pot .pptm",
    "pdf": ".pdf",
    "image": ".jpg .jpeg .png .gif .bmp .webp .tif .tiff .heic .heif .ico .svg",
    "archive": ".zip .rar .7z .tar .gz .bz2 .cab .iso",
    "code": ".py .js .ts .java .c .cpp .h .hpp .cs .go .rs .php .rb .swift .kt "
            ".html .htm .css .scss .sql .json .xml .yaml .yml .toml .ini .conf "
            ".bat .cmd .ps1 .sh .vbs .m .lua .r",
    "video": ".mp4 .avi .mkv .mov .wmv .flv .rmvb .m4v .ts .webm",
    "audio": ".mp3 .wav .flac .m4a .aac .ogg .wma",
    "cad": ".dwg .dxf .step .stp .iges .igs .stl .sldprt .prt",
}
EXT2GROUP = {}
for g, exts in _EXT_GROUPS.items():
    for e in exts.split():
        EXT2GROUP[e] = g

# 内容可提取的扩展名（extract.py 真正解析文本）
TEXT_EXTRACTABLE = {".pdf", ".docx", ".xlsx", ".pptx", ".doc", ".xls", ".ppt",
                    ".txt", ".md", ".log", ".csv", ".rtf"} | {
    e for e, g in EXT2GROUP.items() if g == "code"}

# 枚举时跳过的目录名（大小写不敏感比较）
SKIP_DIRS = {"$recycle.bin", "system volume information", "windows",
             "program files", "program files (x86)", "programdata",
             "$windows.~ws", "$windows.~bt", "appdata", "node_modules",
             "__pycache__", ".git", ".svn", "recovery", "onedrivetemp",
             "windowsapps", "wpssystem", "venv", ".venv", "site-packages",
             ".idea", ".vs", ".vscode", "driverstore"}

# 跳过的系统文件名
SKIP_FILES = {"pagefile.sys", "hiberfil.sys", "swapfile.sys"}


def list_drives():
    """枚举本机磁盘：[(盘符如'D:\\', 类型名), ...]。

    类型：本地磁盘(固定盘) / 可移动磁盘 / 网络磁盘；光驱不列。
    """
    import ctypes
    names = {3: "本地磁盘", 2: "可移动磁盘", 4: "网络磁盘"}
    out = []
    try:
        bitmask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if bitmask & (1 << i):
                letter = chr(65 + i) + ":\\"
                t = ctypes.windll.kernel32.GetDriveTypeW(letter)
                if t in names:
                    out.append((letter, names[t]))
    except Exception:
        pass
    return out


def iter_files_parallel(root, workers=8):
    """多线程并行版 iter_files：子目录动态派发给线程池。

    整盘冷态遍历时（杀软/文件系统按目录开销），并行可获 2-4 倍提速。
    产出顺序不确定，与 iter_files 单线程版等价（同集合）。
    """
    import queue
    import threading

    root = os.path.abspath(root)
    subs, root_files = [], []
    try:
        with os.scandir(root) as it:
            for e in it:
                try:
                    if e.name.startswith((".$", "~$", ".")):
                        continue
                    if e.name.lower() in SKIP_FILES:
                        continue
                    if e.is_dir(follow_symlinks=False):
                        if e.name.lower() in SKIP_DIRS:
                            continue
                        subs.append(e.path)
                    elif e.is_file(follow_symlinks=False):
                        st = e.stat()
                        root_files.append((e.path, st.st_size, int(st.st_mtime)))
                except (OSError, PermissionError):
                    continue
    except (OSError, PermissionError):
        return

    # 小树：并行线程开销不划算，退化为单线程
    if len(subs) < 3:
        yield from root_files
        for s in subs:
            yield from iter_files(s)
        return

    yield from root_files
    task_q = queue.Queue()
    res_q = queue.Queue()
    alive = [0]
    lock = threading.Lock()

    def worker():
        while True:
            try:
                sub = task_q.get(timeout=0.15)
            except queue.Empty:
                if task_q.unfinished_tasks == 0:
                    break
                continue
            try:
                with os.scandir(sub) as it:
                    for e in it:
                        name = e.name
                        if name.startswith((".$", "~$", ".")):
                            continue
                        if name.lower() in SKIP_FILES:
                            continue
                        try:
                            if e.is_dir(follow_symlinks=False):
                                if name.lower() in SKIP_DIRS:
                                    continue
                                task_q.put(e.path)
                            elif e.is_file(follow_symlinks=False):
                                st = e.stat()
                                res_q.put((e.path, st.st_size, int(st.st_mtime)))
                        except (OSError, PermissionError):
                            continue
            except (OSError, PermissionError):
                pass
            finally:
                task_q.task_done()
        with lock:
            alive[0] -= 1

    n_threads = min(workers, len(subs))
    with lock:
        alive[0] = n_threads
    for _ in range(n_threads):
        t = threading.Thread(target=worker, daemon=True)
        t.start()
    for s in subs:
        task_q.put(s)

    import queue as _q
    while True:
        try:
            item = res_q.get(timeout=0.1)
            yield item
        except _q.Empty:
            if alive[0] <= 0 and task_q.unfinished_tasks == 0 and res_q.empty():
                break

# 内容提取文本上限（字符），超大文档截断，防止索引爆炸
MAX_TEXT_CHARS = 512 * 1024


def group_of(ext):
    """'.pdf' -> 'pdf'；无扩展名/未知 -> 'other'。"""
    return EXT2GROUP.get(ext.lower(), "other")


def human_size(n):
    """字节数 -> '1.5MB' / '850B' / '2.3GB'。"""
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024.0
    return f"{n:.1f}TB"


def human_time(ts):
    try:
        return datetime.datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return "?"


def iter_files(root, follow_symlinks=False, skip_hidden=True):
    """递归枚举 root 下所有文件，yields (path, size, mtime)。

    - root 可以是盘符（D:\\）、目录、UNC 路径（\\\\server\\share\\dir）
    - 跳过系统/回收站/开发缓存目录与隐藏/临时文件（可选）
    - 权限错误静默跳过（同事目录里常见受保护文件）
    """
    root = os.path.abspath(root)
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                entries = list(it)
        except (OSError, PermissionError):
            continue
        for e in entries:
            name = e.name
            if skip_hidden and name.startswith((".$", "~$", ".")):
                continue
            if name.lower() in SKIP_FILES:
                continue
            try:
                if e.is_dir(follow_symlinks=follow_symlinks):
                    if name.lower() in SKIP_DIRS:
                        continue
                    stack.append(e.path)
                elif e.is_file(follow_symlinks=follow_symlinks):
                    st = e.stat(follow_symlinks=follow_symlinks)
                    yield e.path, st.st_size, int(st.st_mtime)
            except (OSError, PermissionError):
                continue


def _tokenize(q):
    """切词，支持 "精确短语"。返回 [(kind, value)]，kind: word|phrase。"""
    tokens, i, n = [], 0, len(q)
    while i < n:
        c = q[i]
        if c.isspace():
            i += 1
            continue
        if c == '"':
            j = q.find('"', i + 1)
            j = n if j == -1 else j
            tokens.append(("phrase", q[i + 1:j]))
            i = j + 1
        else:
            j = i
            while j < n and not q[j].isspace():
                j += 1
            tokens.append(("word", q[i:j]))
            i = j
    return tokens


def parse_search_query(q):
    """极简查询语法：

      词A 词B          -> must = [词A, 词B]（默认 AND）
      "精确短语"        -> must = [精确短语]
      词A OR 词B       -> or = [[词A, 词B]]
      -排除词          -> not = [排除词]

    返回 {"must": [...], "or": [[...], ...], "not": [...]}
    """
    must, nots, or_groups = [], [], []
    toks = _tokenize(q)
    i = 0
    while i < len(toks):
        kind, val = toks[i]
        # 排除词（-word，仅 word 形式）
        if kind == "word" and val.startswith("-") and len(val) > 1 and val[1:2] != "-":
            v = val[1:]
            if v.upper() != "OR":
                nots.append(v)
            i += 1
            continue
        if val.upper() == "OR" and kind == "word" and i + 1 < len(toks):
            # OR 组：取前一个已入 must 的词 + 后续词（可连续 OR）
            if must:
                group = [must.pop()]
            else:
                group = []
            or_groups.append(group)
            while i < len(toks):
                kind2, val2 = toks[i]
                if kind2 == "word" and val2.upper() == "OR":
                    i += 1
                    continue
                if kind2 == "word" and val2.startswith("-") and len(val2) > 1:
                    nots.append(val2[1:])
                    i += 1
                    continue
                group.append(val2)
                i += 1
                # 若下一个词后面还跟 OR，继续并入本组
                if i < len(toks) and toks[i][1].upper() == "OR" and toks[i][0] == "word":
                    continue
                break
            if not group:
                or_groups.pop()
            continue
        must.append(val)
        i += 1
    return {"must": must, "or": or_groups, "not": nots}
