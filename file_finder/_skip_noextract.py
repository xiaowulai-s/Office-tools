# -*- coding: utf-8 -*-
"""批量跳过无需读文件的内容提取类型（other/video/audio/cad/archive）。"""
import sqlite3
import time

DB = r"D:\Demo\Text\tools\file_finder\index\file_finder.db"
con = sqlite3.connect(DB, timeout=30)
con.execute("PRAGMA busy_timeout=30000")
t0 = time.time()
cur = con.execute(
    "UPDATE docs SET extracted=1, note='该类型不做内容提取' "
    "WHERE extracted=0 AND grp IN ('other','video','audio','cad','archive')")
con.commit()
print(f"批量跳过 {cur.rowcount} 个（{time.time()-t0:.1f}s）")
st = con.execute("SELECT COUNT(*), SUM(extracted=0) FROM docs").fetchone()
print(f"剩余待提取 {st[1]} / 总 {st[0]}")
con.close()
