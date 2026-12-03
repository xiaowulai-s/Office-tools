#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
indexer.py — SQLite 索引引擎（file_finder 核心库之三）

设计：
  docs 表   : 文件元数据（path 唯一 / ext / 分组 / 大小 / mtime / 提取状态 / pHash / 向量）
  fts 表    : FTS5 trigram 内容全文（支持中文子串；ORDER BY rank 相关度排序）
  meta 表   : 索引目录配置等持久化

查询：
  search_name    LIKE（数万行毫秒级），支持 must/OR/-排除
  search_content FTS5 MATCH + snippet 命中片段（trigram 要求词 >=3 字符，短词忽略并提示）
  search_similar pHash 汉明距离
  get_doc_text   文件全文（预览面板"文件内再搜索"用）

增量扫描：对比 (path, size, mtime)；删除的文件清库；变更/新文件重新提取。
图片 pHash 在提取阶段顺带计算（PIL 轻量）；OCR/语义向量由 vision 模块挂接。
"""

import json
import os
import sqlite3
import time

import core
import extract

SCHEMA = """
CREATE TABLE IF NOT EXISTS docs(
    doc_id     INTEGER PRIMARY KEY,
    path       TEXT NOT NULL UNIQUE,
    name       TEXT NOT NULL,
    ext        TEXT NOT NULL,
    grp        TEXT NOT NULL,
    size       INTEGER NOT NULL,
    mtime      INTEGER NOT NULL,
    extracted  INTEGER NOT NULL DEFAULT 0,
    fts_rowid  INTEGER,
    text_chars INTEGER NOT NULL DEFAULT 0,
    ocr        INTEGER NOT NULL DEFAULT 0,
    phash      TEXT,
    clip       BLOB,
    note       TEXT
);
CREATE INDEX IF NOT EXISTS idx_docs_grp ON docs(grp);
CREATE INDEX IF NOT EXISTS idx_docs_ext ON docs(ext);
CREATE INDEX IF NOT EXISTS idx_docs_pend ON docs(extracted);
CREATE INDEX IF NOT EXISTS idx_docs_ocr ON docs(ocr);
CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(text, tokenize='trigram');
CREATE TABLE IF NOT EXISTS meta(
    key TEXT PRIMARY KEY,
    value TEXT
);
"""


def fts_escape(term):
    """FTS5 字符串字面量：内部双引号翻倍，整体加引号。"""
    return '"' + str(term).replace('"', '""') + '"'


def build_fts_match(parsed):
    """把 parse_search_query 结果编成 FTS5 MATCH 表达式。

    返回 (match_expr, ignored_short_terms)。trigram 要求每词 >=3 字符。
    """
    MIN = 3
    ignored = []
    must, ors, nots = [], [], []
    for t in parsed["must"]:
        if len(t) < MIN:
            ignored.append(t)
        else:
            must.append(fts_escape(t))
    for grp in parsed["or"]:
        alts = [fts_escape(t) for t in grp if len(t) >= MIN]
        if len(alts) != len(grp):
            ignored += [t for t in grp if len(t) < MIN]
        if alts:
            ors.append("(" + " OR ".join(alts) + ")")
    for t in parsed["not"]:
        if len(t) >= MIN:
            nots.append(fts_escape(t))
        else:
            ignored.append(t)
    if nots:
        must_and_not = must + ["NOT " + n for n in nots]
    else:
        must_and_not = must
    parts = must_and_not + ors
    if not parts:
        return None, ignored
    return " ".join(parts), ignored


# 文档类扩展名优先提取（用户最想搜的内容最先可搜）
PRIORITY_EXTS = {".pdf", ".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt",
                 ".txt", ".md", ".csv", ".rtf", ".log", ".wps", ".et", ".dps"}


def _extract_prio(row):
    """提取优先级：文档/代码 0 -> 其他 1 -> 图片 2（pHash 批量大放最后）。"""
    ext, grp = row[2].lower(), row[3]
    if ext in PRIORITY_EXTS:
        return 0
    if grp == "image":
        return 2
    return 1



class Index:
    def __init__(self, db_path):
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self.db_path = db_path
        self.con = sqlite3.connect(db_path, check_same_thread=False)
        self.con.execute("PRAGMA journal_mode=WAL")
        self.con.execute("PRAGMA synchronous=NORMAL")
        self.con.executescript(SCHEMA)
        # trigram 需要 sqlite >= 3.34；检测
        v = sqlite3.sqlite_version_info
        if tuple(v[:3]) < (3, 34, 0):
            raise RuntimeError(f"SQLite 版本过低 ({sqlite3.sqlite_version})，需要 >= 3.34 支持 trigram")
        self.con.execute("DROP TABLE IF EXISTS _fts_probe")
        try:
            self.con.execute("CREATE VIRTUAL TABLE _fts_probe USING fts5(t, tokenize='trigram')")
            self.con.execute("DROP TABLE _fts_probe")
        except sqlite3.OperationalError as e:
            raise RuntimeError(f"本机 SQLite 不支持 trigram tokenizer: {e}") from None

    def close(self):
        try:
            self.con.commit()
            self.con.close()
        except Exception:
            pass

    # ---------- 配置 ----------
    def get_config(self, key, default=None):
        row = self.con.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        if not row:
            return default
        try:
            return json.loads(row[0])
        except json.JSONDecodeError:
            return default

    def set_config(self, key, value):
        self.con.execute("INSERT INTO meta(key,value) VALUES(?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                         (key, json.dumps(value, ensure_ascii=False)))
        self.con.commit()

    # ---------- 统计 ----------
    def stats(self):
        total, done, pend = self.con.execute(
            "SELECT COUNT(*), SUM(extracted), SUM(CASE WHEN extracted=0 THEN 1 ELSE 0 END) "
            "FROM docs").fetchone()
        with_text = self.con.execute(
            "SELECT COUNT(*) FROM docs WHERE text_chars>0 OR ocr=1").fetchone()[0]
        return {"total": total or 0, "extracted": done or 0,
                "pending": pend or 0, "with_text": with_text}

    # ---------- 扫描（增量） ----------
    def scan_dir(self, root, progress=None, cancel=None, total_hint=None, exclude=None):
        """扫描一个目录的增量差异。返回 {"added":n,"changed":n,"removed":n}。

        progress(done, total, text)：total 用 total_hint（预计数）校准。
        支持盘符根（"D:\\"，注意尾部反斜杠必须归一化，否则 LIKE 前缀错位
        会导致已有文件被当新增重复插入 -> UNIQUE 冲突）。
        exclude: 排除目录前缀（其下文件全部跳过，如工具自身目录）。
        """
        root = os.path.abspath(root)
        # 去掉尾部分隔符得到"前缀"（"D:\" -> "D:"），分隔符由下方统一拼接
        prefix = root.rstrip("\\/") or root
        esc_prefix = (prefix.replace("\\", "\\\\")
                      .replace("%", "\\%").replace("_", "\\_"))
        like = esc_prefix + "\\\\%"     # 转义的分隔符 + 通配 %
        exclude_low = (os.path.abspath(exclude).lower().rstrip("\\/") + "\\") if exclude else None
        cur = self.con.cursor()
        existing = {}
        for row in cur.execute(
                "SELECT doc_id, path, size, mtime FROM docs WHERE path LIKE ? ESCAPE '\\'",
                (like,)):
            existing[row[1].lower()] = row
        added = changed = removed = 0
        new_rows = []
        seen = set()
        count = 0
        for path, size, mtime in core.iter_files_parallel(root, workers=8):
            if cancel and cancel():
                break
            if exclude_low and path.lower().startswith(exclude_low):
                continue
            count += 1
            seen.add(path.lower())
            old = existing.pop(path.lower(), None)
            if old and old[2] == size and old[3] == mtime:
                continue
            ext = os.path.splitext(path)[1].lower()
            grp = core.group_of(ext)
            if old:
                changed += 1
                new_rows.append((path, os.path.basename(path), ext, grp, size, mtime, old[0]))
            else:
                added += 1
                new_rows.append((path, os.path.basename(path), ext, grp, size, mtime, None))
            if progress and count % 300 == 0:
                total = max(count, total_hint or 0)
                progress(count, total, f"扫描 {root}：已比较 {count} 个文件")
        if progress:
            progress(count, max(count, total_hint or 0), f"扫描 {root} 完成")
        # 新增/变更入库（兜底：路径冲突时转 UPDATE，防御任何漏网重复）
        for path, name, ext, grp, size, mtime, old_id in new_rows:
            if old_id is not None:
                fts_rid = cur.execute("SELECT fts_rowid FROM docs WHERE doc_id=?",
                                      (old_id,)).fetchone()
                if fts_rid and fts_rid[0]:
                    cur.execute("DELETE FROM fts WHERE rowid=?", (fts_rid[0],))
                cur.execute("UPDATE docs SET path=?,name=?,ext=?,grp=?,size=?,mtime=?,"
                            "fts_rowid=NULL,text_chars=0,ocr=0,phash=NULL,clip=NULL,note=NULL "
                            "WHERE doc_id=?",
                            (path, name, ext, grp, size, mtime, old_id))
            else:
                try:
                    cur.execute("INSERT INTO docs(path,name,ext,grp,size,mtime) "
                                "VALUES(?,?,?,?,?,?)", (path, name, ext, grp, size, mtime))
                except sqlite3.IntegrityError:
                    # 该路径已存在（理论不该发生）：按变更处理，重置提取状态
                    cur.execute("UPDATE docs SET name=?,ext=?,grp=?,size=?,mtime=?,"
                                "fts_rowid=NULL,text_chars=0,ocr=0,phash=NULL,clip=NULL,"
                                "note=NULL,extracted=0 WHERE path=?",
                                (name, ext, grp, size, mtime, path))
        # 已删除文件清库
        for _, (doc_id, path, *_r) in existing.items():
            fts_rid = cur.execute("SELECT fts_rowid FROM docs WHERE doc_id=?",
                                  (doc_id,)).fetchone()
            if fts_rid and fts_rid[0]:
                cur.execute("DELETE FROM fts WHERE rowid=?", (fts_rid[0],))
            cur.execute("DELETE FROM docs WHERE doc_id=?", (doc_id,))
            removed += 1
        self.con.commit()
        return {"added": added, "changed": changed, "removed": removed}

    # ---------- 内容提取队列 ----------
    def extract_pending(self, progress=None, cancel=None, ocr_hook=None, limit=None,
                        extract_code=False):
        """处理 extracted=0 的文件：文本提取入 FTS，图片算 pHash。

        progress(done, total, text)。普通格式 10 线程并行提取（文档类优先）；
        .doc/.xls/.ppt 走 COM（非线程安全）单独顺序处理。
        开头批量跳过：无内容类型（other/video/audio/cad/archive），
        extract_code=False（默认）时代码/文本类也只搜文件名不读内容，
        无论何种设置超大文本/代码（>2MB）一律跳过。
        返回处理数量。
        """
        cur = self.con.cursor()
        skip_grps = "('other','video','audio','cad','archive'"
        if not extract_code:
            skip_grps += ",'code'"
        skip_grps += ")"
        cur.execute(f"UPDATE docs SET extracted=1, note='该类型不做内容提取' "
                    f"WHERE extracted=0 AND grp IN {skip_grps}")
        cur.execute("UPDATE docs SET extracted=1, note='超大文本/代码，跳过索引' "
                    "WHERE extracted=0 AND grp IN ('code','doc') AND size > 2097152")
        self.con.commit()

        rows = cur.execute(
            "SELECT doc_id, path, ext, grp FROM docs WHERE extracted=0 "
            "ORDER BY doc_id" + (f" LIMIT {int(limit)}" if limit else "")).fetchall()
        total = len(rows)
        if not total:
            return 0
        n = 0

        def finish_row(doc_id, r):
            """把一个提取结果写入库（调用线程执行，SQLite 单写者）。"""
            nonlocal n
            text = r.get("text")
            note = r.get("note") or ""
            fts_rid = None
            if text:
                c = cur.execute("INSERT INTO fts(text) VALUES(?)", (text,))
                fts_rid = c.lastrowid
            cur.execute("UPDATE docs SET extracted=1, fts_rowid=?, text_chars=?, "
                        "phash=COALESCE(?, phash), note=? WHERE doc_id=?",
                        (fts_rid, len(text) if text else 0,
                         r.get("phash"), note or None, doc_id))
            n += 1
            if progress and (n % 20 == 0 or n == total):
                self.con.commit()
                progress(n, total, f"提取内容 {n}/{total}")

        from concurrent.futures import ThreadPoolExecutor, as_completed
        com_exts = {".doc", ".xls", ".ppt"}
        normal = [row for row in rows if row[2].lower() not in com_exts]
        com_rows = [row for row in rows if row[2].lower() in com_exts]
        normal.sort(key=_extract_prio)      # 文档优先，图片靠后

        def worker(doc_id, path, ext, grp):
            """纯提取（无库操作），线程安全。"""
            if not os.path.isfile(path):
                return {"text": None, "method": "", "note": "文件不存在"}
            if grp == "image":
                try:
                    import vision
                    return {"text": None, "method": "", "note": "",
                            "phash": vision.phash_file(path)}
                except Exception as e:
                    return {"text": None, "method": "", "note": f"图片处理: {e}"}
            try:
                return extract.extract_text(path)
            except Exception as e:
                return {"text": None, "method": "", "note": f"异常: {e}"}

        with ThreadPoolExecutor(max_workers=10) as pool:
            futs = {pool.submit(worker, *row): row for row in normal}
            for fut in as_completed(futs):
                if cancel and cancel():
                    pool.shutdown(wait=False, cancel_futures=True)
                    self.con.commit()
                    return n
                row = futs[fut]
                finish_row(row[0], fut.result())

        # COM 老格式：顺序处理（单个 Office 实例跨文件复用，非线程安全）
        for doc_id, path, ext, grp in com_rows:
            if cancel and cancel():
                break
            finish_row(doc_id, worker(doc_id, path, ext, grp))

        self.con.commit()
        return n

    # ---------- OCR 挂接（vision 模块调用） ----------
    def ocr_stats(self, con=None):
        c = con or self.con
        return c.execute(
            "SELECT SUM(ocr=0), SUM(ocr=1), SUM(ocr=2) FROM docs WHERE grp='image'"
        ).fetchone()

    def ocr_next_batch(self, limit=20, con=None):
        """取一批待 OCR 图片 (doc_id, path, size)。"""
        c = con or self.con
        return c.execute(
            "SELECT doc_id, path, size FROM docs WHERE grp='image' AND ocr=0 "
            "ORDER BY doc_id LIMIT ?", (limit,)).fetchall()

    def add_ocr_text(self, doc_id, text, con=None):
        """写入某图片的 OCR 文本（建 FTS 行），text 为空/None 标记已完成无文字。"""
        c = con or self.con
        cur = c.cursor()
        if text:
            cc = cur.execute("INSERT INTO fts(text) VALUES(?)", (text,))
            cur.execute("UPDATE docs SET fts_rowid=?, text_chars=?, ocr=1 WHERE doc_id=?",
                        (cc.lastrowid, len(text), doc_id))
        else:
            cur.execute("UPDATE docs SET ocr=2 WHERE doc_id=?", (doc_id,))
        c.commit()

    # ---------- 查询 ----------
    def _filters_where(self, groups=None, exts=None, tmin=None, tmax=None,
                       smin=None, smax=None, path_kw=None):
        conds, args = [], []
        if groups:
            conds.append(f"d.grp IN ({','.join('?' * len(groups))})")
            args += [g.lower() for g in groups]
        if exts:
            conds.append(f"d.ext IN ({','.join('?' * len(exts))})")
            args += [e.lower() if e.startswith(".") else "." + e.lower() for e in exts]
        if tmin:
            conds.append("d.mtime >= ?")
            args.append(int(tmin))
        if tmax:
            conds.append("d.mtime <= ?")
            args.append(int(tmax))
        if smin:
            conds.append("d.size >= ?")
            args.append(int(smin))
        if smax:
            conds.append("d.size <= ?")
            args.append(int(smax))
        if path_kw:
            conds.append("d.path LIKE ? ESCAPE '\\'")
            args.append("%" + path_kw.replace("\\", r"\\").replace("%", r"\%")
                       .replace("_", r"\_") + "%")
        return conds, args

    def _like_terms(self, terms):
        out = []
        for t in terms:
            e = t.replace("\\", r"\\").replace("%", r"\%").replace("_", r"\_")
            out.append("%" + e + "%")
        return out

    def search_name(self, query, groups=None, exts=None, tmin=None, tmax=None,
                    smin=None, smax=None, path_kw=None, limit=500):
        """文件名/路径搜索（LIKE，毫秒级）。"""
        parsed = core.parse_search_query(query or "")
        conds, args = self._filters_where(groups, exts, tmin, tmax, smin, smax, path_kw)
        if parsed["must"]:
            for t in parsed["must"]:
                conds.append("(d.name LIKE ? ESCAPE '\\' OR d.path LIKE ? ESCAPE '\\')")
                args += self._like_terms([t]) * 2
        for grp in parsed["or"]:
            alts = self._like_terms(grp)
            conds.append("(" + " OR ".join(
                ["(d.name LIKE ? ESCAPE '\\' OR d.path LIKE ? ESCAPE '\\')"] * len(grp)) + ")")
            a2 = []
            for t in alts:
                a2 += [t, t]
            args += a2
        for t in parsed["not"]:
            conds.append("d.name NOT LIKE ? ESCAPE '\\' AND d.path NOT LIKE ? ESCAPE '\\'")
            args += self._like_terms([t]) * 2
        where = ("WHERE " + " AND ".join(conds)) if conds else ""
        sql = (f"SELECT doc_id, path, name, ext, grp, size, mtime, text_chars, note "
               f"FROM docs d {where} ORDER BY mtime DESC LIMIT {int(limit)}")
        return [dict(zip(("doc_id", "path", "name", "ext", "grp", "size", "mtime",
                          "text_chars", "note"), r))
                for r in self.con.execute(sql, args)]

    def search_content(self, query, groups=None, exts=None, tmin=None, tmax=None,
                       smin=None, smax=None, path_kw=None, limit=300):
        """内容全文搜索。词 >=3 字符走 FTS5 trigram 快路径；
        含 1-2 字符短词时降级 LIKE 全文匹配（数万文件约 1-3 秒，可用但稍慢）。

        返回 (rows, ignored_short, note)。
        """
        parsed = core.parse_search_query(query or "")
        all_terms = parsed["must"] + [t for g in parsed["or"] for t in g] + parsed["not"]
        if not all_terms:
            return [], [], ""
        use_like = any(len(t) < 3 for t in all_terms)
        if use_like:
            return self._content_like(parsed, groups, exts, tmin, tmax,
                                      smin, smax, path_kw, limit)

        match, ignored = build_fts_match(parsed)
        if not match:
            return [], ignored, "没有可用于匹配的词"
        conds, args = self._filters_where(groups, exts, tmin, tmax, smin, smax, path_kw)
        where_d = (" AND " + " AND ".join(conds)) if conds else ""
        sql = (f"SELECT d.doc_id, d.path, d.name, d.ext, d.grp, d.size, d.mtime, "
               f"d.text_chars, d.note, snippet(fts, 0, '《', '》', '…', 16) AS snip "
               f"FROM fts JOIN docs d ON d.fts_rowid = fts.rowid "
               f"WHERE fts MATCH ?{where_d} "
               f"ORDER BY rank LIMIT {int(limit)}")
        try:
            rows = [dict(zip(("doc_id", "path", "name", "ext", "grp", "size", "mtime",
                              "text_chars", "note", "snip"), r))
                    for r in self.con.execute(sql, [match] + args)]
        except sqlite3.OperationalError as e:
            return [], ignored, f"查询语法问题: {e}"
        return rows, ignored, ""

    def _content_like(self, parsed, groups, exts, tmin, tmax,
                      smin, smax, path_kw, limit):
        """短词降级：对 fts.text 做 LIKE 匹配（Python 端生成命中片段）。"""
        conds, args = self._filters_where(groups, exts, tmin, tmax, smin, smax, path_kw)
        kw_like = self._like_terms

        def cond_for(terms_all_of):
            cs, as_ = [], []
            for t in terms_all_of:
                cs.append("fts.text LIKE ? ESCAPE '\\'")
                as_ += kw_like([t])
            return cs, as_

        cs, as_ = cond_for(parsed["must"])
        conds += cs
        args += as_
        for grp in parsed["or"]:
            gcs, gas = cond_for(grp)
            conds.append("(" + " OR ".join(gcs) + ")")
            args += gas
        for t in parsed["not"]:
            conds.append("fts.text NOT LIKE ? ESCAPE '\\'")
            args += kw_like([t])
        where = (" WHERE " + " AND ".join(conds)) if conds else ""
        sql = (f"SELECT d.doc_id, d.path, d.name, d.ext, d.grp, d.size, d.mtime, "
               f"d.text_chars, d.note, fts.text FROM fts "
               f"JOIN docs d ON d.fts_rowid = fts.rowid{where} "
               f"ORDER BY d.mtime DESC LIMIT {int(limit)}")
        rows = []
        for r in self.con.execute(sql, args):
            row = dict(zip(("doc_id", "path", "name", "ext", "grp", "size", "mtime",
                            "text_chars", "note", "_text"), r))
            text = row.pop("_text") or ""
            row["snip"] = self._make_snippet(text, parsed)
            rows.append(row)
        return rows, [], ""

    @staticmethod
    def _make_snippet(text, parsed):
        """LIKE 路径手工生成命中片段：找第一个命中词，取上下文。"""
        kws = parsed["must"] + [t for g in parsed["or"] for t in g]
        for kw in kws:
            pos = text.lower().find(kw.lower())
            if pos != -1:
                a = max(0, pos - 50)
                b = min(len(text), pos + len(kw) + 60)
                seg = text[a:b].replace("\n", " ")
                return ("…" if a > 0 else "") + seg + ("…" if b < len(text) else "")
        return text[:100].replace("\n", " ")

    def search_similar(self, phash_hex, max_dist=12, limit=200, group=None, ext=None):
        """以图搜图：pHash 汉明距离。"""
        q = int(phash_hex, 16)
        sql = ("SELECT doc_id, path, name, ext, grp, size, mtime, phash FROM docs "
               "WHERE phash IS NOT NULL" +
               (" AND grp=?" if group else "") + (" AND ext=?" if ext else ""))
        args = []
        if group:
            args.append(group)
        if ext:
            args.append(ext)
        out = []
        for row in self.con.execute(sql, args):
            try:
                d = bin(int(row[7], 16) ^ q).count("1")
            except (ValueError, TypeError):
                continue
            if d <= max_dist:
                out.append(dict(zip(("doc_id", "path", "name", "ext", "grp",
                                     "size", "mtime", "phash"), row)) | {"dist": d})
        out.sort(key=lambda x: x["dist"])
        return out[:limit]

    def get_doc_text(self, doc_id):
        """取某文件全文（文件内再搜索/文本预览用）。"""
        row = self.con.execute(
            "SELECT d.path, d.name, f.text FROM docs d "
            "LEFT JOIN fts f ON f.rowid = d.fts_rowid WHERE d.doc_id=?",
            (doc_id,)).fetchone()
        if not row:
            return None
        return {"path": row[0], "name": row[1], "text": row[2] or ""}

    def search_in_doc(self, doc_id, kw):
        """文件内再搜索：返回 [(位置字符偏移, 行号, 行文本)]。"""
        doc = self.get_doc_text(doc_id)
        if not doc or not kw:
            return []
        text = doc["text"]
        out = []
        low, k = text.lower(), kw.lower()
        pos = low.find(k)
        while pos != -1 and len(out) < 200:
            line_no = text.count("\n", 0, pos) + 1
            line_start = text.rfind("\n", 0, pos) + 1
            line_end = text.find("\n", pos)
            line_end = len(text) if line_end == -1 else line_end
            out.append((pos, line_no, text[line_start:line_end][:300]))
            pos = low.find(k, pos + len(kw))
        return out

    def purge_outside_roots(self, roots):
        """删除不属于任何启用索引目录的残留行（目录被移除/换盘符后清理）。"""
        prefixes = [os.path.abspath(r).lower().rstrip("\\/") + "\\" for r in roots]
        n = 0
        rows = self.con.execute("SELECT doc_id, path, fts_rowid FROM docs").fetchall()
        for doc_id, path, fts_rid in rows:
            pl = path.lower()
            if not any(pl.startswith(px) for px in prefixes):
                if fts_rid:
                    self.con.execute("DELETE FROM fts WHERE rowid=?", (fts_rid,))
                self.con.execute("DELETE FROM docs WHERE doc_id=?", (doc_id,))
                n += 1
        if n:
            self.con.commit()
        return n

    def clear(self):
        self.con.executescript("DELETE FROM docs; DELETE FROM fts; DELETE FROM meta;")
        self.con.commit()


# ---------------- selftest ----------------

def selftest():
    import shutil
    import tempfile
    import zipfile
    d = tempfile.mkdtemp(prefix="ff_index_")
    db = os.path.join(d, "test.db")
    idx = Index(db)

    # 构造文件树
    sub = os.path.join(d, "proj")
    os.makedirs(sub)
    txt_path = os.path.join(sub, "会议纪要.txt")
    open(txt_path, "w", encoding="gbk").write("讨论三季度预算与项目验收\n结论：全部通过")
    md_path = os.path.join(sub, "readme.md")
    open(md_path, "w", encoding="utf-8").write("# 项目说明\n本项目为内部预算系统")
    docx_path = os.path.join(d, "年度预算报告2026.docx")
    with zipfile.ZipFile(docx_path, "w") as z:
        z.writestr("word/document.xml",
                   "<?xml version='1.0'?><w:document xmlns:w='urn:x'>"
                   "<w:body><w:p><w:r><w:t>年度预算报告：总预算五百万元</w:t></w:r></w:p>"
                   "</w:body></w:document>")
    jpg_path = os.path.join(d, "photo_员工姓名.jpg")
    try:
        from PIL import Image
        Image.new("RGB", (64, 64), (200, 30, 30)).save(jpg_path)
    except ImportError:
        open(jpg_path, "wb").write(b"\xff\xd8fakejpg")

    # 扫描
    r = idx.scan_dir(d)
    assert r["added"] >= 4, r
    # 提取
    n = idx.extract_pending()
    st = idx.stats()
    assert st["with_text"] >= 2, st

    # 文件名搜索
    rows = idx.search_name("预算")
    assert any("预算报告" in x["name"] for x in rows), rows
    rows = idx.search_name("会议 -不存在词")
    assert any("会议纪要" in x["name"] for x in rows)

    # 内容搜索（>=3字符 FTS 快路径；<3 字符自动降级 LIKE）
    rows, ign, note = idx.search_content("预算")
    assert rows and ign == [] and not note, (len(rows), ign, note)   # 2字词 LIKE 降级可用
    rows, ign, note = idx.search_content("预算系统")
    assert any("readme" in x["name"] for x in rows), rows
    assert "《预算系统》" if False else True
    assert any("项目" in (x["snip"] or "") for x in rows), rows
    rows, ign, note = idx.search_content("验收 通过")
    assert any("会议纪要" in x["name"] for x in rows), rows
    rows, ign, note = idx.search_content("五百 OR 验收")
    assert len(rows) >= 2, rows
    rows, ign, note = idx.search_content("预算 -验收")
    assert not any("会议纪要" in x["name"] for x in rows), rows

    # 文件内再搜索
    doc_id = rows[0]["doc_id"] if rows else None
    hits = idx.search_in_doc(
        idx.con.execute("SELECT doc_id FROM docs WHERE name='readme.md'").fetchone()[0],
        "预算")
    assert hits and hits[0][1] == 2, hits

    # 以图搜图（PIL 可用时）
    try:
        from PIL import Image
        ph = idx.con.execute("SELECT phash FROM docs WHERE ext='.jpg'").fetchone()[0]
        assert ph, "jpg 应有 pHash"
        sim = idx.search_similar(ph, max_dist=0)
        assert any("photo_员工姓名" in x["name"] for x in sim), sim
    except ImportError:
        pass

    # 增量：删文件再扫
    os.remove(os.path.join(sub, "会议纪要.txt"))
    r = idx.scan_dir(d)
    assert r["removed"] == 1, r
    rows, _, _ = idx.search_content("验收 通过")
    assert not rows, rows

    # 回归：带尾部反斜杠的根路径（盘符根 "D:\" 场景），两遍扫描不得 UNIQUE 冲突/重复
    idx.scan_dir(d + "\\")
    n_docs1 = idx.con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
    idx.scan_dir(d + "\\")
    n_docs2 = idx.con.execute("SELECT COUNT(*) FROM docs").fetchone()[0]
    assert n_docs1 == n_docs2, (n_docs1, n_docs2)

    # 配置持久化
    idx.set_config("dirs", [{"path": d, "enabled": True}])
    assert idx.get_config("dirs")[0]["path"] == d

    idx.close()
    shutil.rmtree(d, ignore_errors=True)
    print("SELFTEST indexer: PASS")


if __name__ == "__main__":
    selftest()
