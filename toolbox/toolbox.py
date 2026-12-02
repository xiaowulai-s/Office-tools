# -*- coding: utf-8 -*-
r"""工具箱 — 小工具统一启动器 + GitHub Releases 自更新。

扫描 tools\<工具名>\meta.json，列表展示并启动：
  gui -> 启动 dist 下 exe（缺失时回退本机 Python 跑 entry）
  cli -> 新控制台运行 exe / entry
  web -> 浏览器打开 index.html

自更新：
  「检查更新」对比 GitHub Release 的 manifest.json 与本地版本，
  可勾选更新工具 exe / 工具箱本体（运行中的 exe 改名 .old 后替换、重启生效）。
  配置存 tools\toolbox\toolbox_settings.json（repo / mirror_prefix / auto_check）。

打包: python build.py build toolbox    （meta.json 的 type=gui）
自测: python toolbox.py --selftest
注意: 本目录必须位于 tools\toolbox\（按 exe 上两级定位工具根目录）。
"""

import json
import os
import shutil
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import ttk, messagebox

import updater

APP_TITLE = "工具箱"
TYPE_LABEL = {"gui": "GUI", "cli": "CLI", "web": "网页"}

VERSION = "1.1.0"
DEFAULT_REPO = "xiaowulai-s/Office-tools"
DEFAULT_SETTINGS = {"repo": DEFAULT_REPO, "mirror_prefix": "", "auto_check": True}


def find_root():
    """定位工具根目录（含若干 <工具名>/meta.json 的目录）。"""
    cands = []
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))  # ...\tools\toolbox\dist
        cands += [os.path.dirname(os.path.dirname(exe_dir)), os.path.dirname(exe_dir)]
    else:
        here = os.path.dirname(os.path.abspath(__file__))            # ...\tools\toolbox
        cands += [os.path.dirname(here), here]
    for c in cands:
        if scan_tools(c):
            return c
    return cands[0] if cands else os.getcwd()


def scan_tools(root):
    """返回 [(tool_id, meta, tool_dir), ...]，按显示名排序。"""
    items = []
    if not os.path.isdir(root):
        return items
    for name in sorted(os.listdir(root)):
        tdir = os.path.join(root, name)
        if not os.path.isdir(tdir) or name.startswith(("template", "toolbox")):
            continue
        mp = os.path.join(tdir, "meta.json")
        if not os.path.isfile(mp):
            continue
        try:
            with open(mp, encoding="utf-8") as f:
                meta = json.load(f)
            if meta.get("name") and meta.get("display"):
                items.append((name, meta, tdir))
        except (json.JSONDecodeError, OSError):
            continue
    items.sort(key=lambda x: x[1]["display"])
    return items


def toolbox_version(tools_root):
    r"""工具箱版本：优先 tools\toolbox\meta.json，回退内嵌 VERSION。"""
    mp = os.path.join(tools_root, "toolbox", "meta.json")
    try:
        with open(mp, encoding="utf-8") as f:
            v = json.load(f).get("version")
            if v:
                return v
    except Exception:
        pass
    return VERSION


class Toolbox:
    def __init__(self, root: tk.Tk, tools_root: str):
        self.root = root
        self.tools_root = tools_root
        self.items = []
        self.settings = dict(DEFAULT_SETTINGS, **updater._load_settings(tools_root))
        self._checking = False

        updater.cleanup_old_self()          # 清理上次自更新的 *.old

        root.title(APP_TITLE)
        root.geometry("680x460")
        self.center()

        style = ttk.Style(root)
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure(".", font=("Microsoft YaHei UI", 10))
        style.configure("Treeview", rowheight=26)

        frm = ttk.Frame(root, padding=10)
        frm.pack(fill="both", expand=True)

        cols = ("display", "version", "type", "desc")
        self.tree = ttk.Treeview(frm, columns=cols, show="headings", selectmode="browse")
        for cid, text, w, anchor in (
            ("display", "工具", 170, "w"),
            ("version", "版本", 60, "w"),
            ("type", "类型", 55, "center"),
            ("desc", "说明", 300, "w"),
        ):
            self.tree.heading(cid, text=text)
            self.tree.column(cid, width=w, anchor=anchor)
        self.tree.grid(row=0, column=0, sticky="nsew")
        sb = ttk.Scrollbar(frm, orient="vertical", command=self.tree.yview)
        sb.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.bind("<Double-1>", lambda e: self.launch())

        btns = ttk.Frame(frm)
        btns.grid(row=1, column=0, columnspan=2, sticky="w", pady=(8, 4))
        ttk.Button(btns, text="启动", command=self.launch, width=10).pack(side="left")
        ttk.Button(btns, text="打开工具目录", command=self.open_dir, width=14).pack(side="left", padx=(8, 0))
        ttk.Button(btns, text="刷新", command=self.refresh, width=8).pack(side="left", padx=(8, 0))
        self.upd_btn = ttk.Button(btns, text="检查更新", command=self.check_updates, width=10)
        self.upd_btn.pack(side="left", padx=(8, 0))
        ttk.Button(btns, text="设置", command=self.open_settings, width=6).pack(side="left", padx=(8, 0))

        self.status_var = tk.StringVar()
        ttk.Label(frm, textvariable=self.status_var, foreground="#666666").grid(
            row=2, column=0, columnspan=2, sticky="w", pady=(2, 0))

        frm.columnconfigure(0, weight=1)
        frm.rowconfigure(0, weight=1)

        self.refresh()
        if self.settings.get("auto_check", True):
            self.root.after(800, self._auto_check)

    def center(self):
        self.root.update_idletasks()
        w, h = 680, 460
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.root.geometry(f"{w}x{h}+{(sw - w) // 2}+{max(40, (sh - h) // 3)}")

    def refresh(self):
        self.items = scan_tools(self.tools_root)
        self.tree.delete(*self.tree.get_children())
        for tid, meta, tdir in self.items:
            self.tree.insert("", "end", iid=tid,
                             values=(meta["display"], meta.get("version", ""),
                                     TYPE_LABEL.get(meta.get("type"), meta.get("type", "?")),
                                     meta.get("description", "")))
        self.status_var.set(f"根目录: {self.tools_root}    |    共 {len(self.items)} 个工具（双击启动）")

    def selected(self):
        sel = self.tree.selection()
        if not sel:
            return None
        tid = sel[0]
        for it in self.items:
            if it[0] == tid:
                return it
        return None

    def launch(self):
        it = self.selected()
        if not it:
            self._warn("请先选择一个工具")
            return
        tid, meta, tdir = it
        try:
            if meta["type"] == "web":
                entry = os.path.join(tdir, meta.get("entry", "index.html"))
                if not os.path.isfile(entry):
                    self._warn(f"缺少入口文件: {entry}")
                    return
                os.startfile(entry)
                return
            exe = os.path.join(tdir, meta.get("exe", "").replace("/", os.sep)) if meta.get("exe") else None
            if exe and os.path.isfile(exe):
                if meta["type"] == "cli":
                    subprocess.Popen([exe], cwd=tdir,
                                     creationflags=getattr(subprocess, "CREATE_NEW_CONSOLE", 0))
                else:
                    subprocess.Popen([exe], cwd=tdir)
                return
            # exe 缺失 -> 回退本机 Python 跑 entry（仅本机使用场景）
            py = sys.executable if not getattr(sys, "frozen", False) else (
                shutil.which("pythonw") or shutil.which("python"))
            if not py:
                self._warn(f"exe 未打包且找不到本机 Python，请先 build: python build.py build {tid}")
                return
            entry = os.path.join(tdir, meta.get("entry", ""))
            subprocess.Popen([py, entry], cwd=tdir)
        except Exception as e:
            self._error(f"启动失败：{e}")

    def open_dir(self):
        it = self.selected()
        if not it:
            self._warn("请先选择一个工具")
            return
        os.startfile(it[2])

    # ================= 更新 =================
    def _auto_check(self):
        """启动静默检查：有更新只改状态栏，失败不打扰。"""
        if self._checking:
            return
        self._checking = True
        threading.Thread(target=self._auto_check_worker, daemon=True).start()

    def _auto_check_worker(self):
        try:
            latest = updater.fetch_latest(self.settings.get("repo", DEFAULT_REPO),
                                          self.settings.get("mirror_prefix", ""))
            pend = updater.pending_updates(latest, self.tools_root,
                                           toolbox_version(self.tools_root))
            if pend:
                self.root.after(0, lambda: self.status_var.set(
                    f"⬆ 检测到 {len(pend)} 个可用更新（最新 {latest['tag']}），点击「检查更新」安装"))
        except Exception:
            pass
        finally:
            self._checking = False

    def check_updates(self):
        if self._checking:
            return
        self._checking = True
        self.upd_btn.configure(state="disabled")
        self.status_var.set("正在检查更新...")
        threading.Thread(target=self._check_worker, daemon=True).start()

    def _check_worker(self):
        try:
            latest = updater.fetch_latest(self.settings.get("repo", DEFAULT_REPO),
                                          self.settings.get("mirror_prefix", ""))
            pend = updater.pending_updates(latest, self.tools_root,
                                           toolbox_version(self.tools_root))
            self.root.after(0, lambda: self._show_update_dialog(latest, pend))
        except updater.UpdateError as e:
            self.root.after(0, lambda: self._check_done(f"检查失败：{e}"))
        except Exception as e:
            self.root.after(0, lambda: self._check_done(f"检查失败：{e}"))
        finally:
            self._checking = False

    def _check_done(self, msg):
        self.upd_btn.configure(state="normal")
        self.status_var.set(msg)

    def _show_update_dialog(self, latest, pend):
        self.upd_btn.configure(state="normal")
        if not pend:
            self.status_var.set(f"已是最新（{latest['tag']}）")
            self._info(f"已是最新版本。\n\n当前 Release: {latest['tag']} {latest.get('name', '')}")
            return
        self.status_var.set(f"最新 Release: {latest['tag']}，共 {len(pend)} 个可更新")
        dlg = UpdateDialog(self, latest, pend)

    def _relaunch(self, exe_path):
        """自更新替换完成后重启工具箱。"""
        try:
            subprocess.Popen([exe_path], cwd=os.path.dirname(exe_path))
        except Exception as e:
            self._error(f"重启失败：{e}\n请手动启动 {exe_path}")
        self.root.after(200, self.root.destroy)

    # ================= 设置 =================
    def open_settings(self):
        dlg = tk.Toplevel(self.root)
        dlg.title("更新设置")
        dlg.geometry("520x240")
        dlg.transient(self.root)
        dlg.grab_set()
        frm = ttk.Frame(dlg, padding=14)
        frm.pack(fill="both", expand=True)

        ttk.Label(frm, text="GitHub 仓库 (owner/repo)").grid(row=0, column=0, sticky="w", pady=3)
        repo_var = tk.StringVar(value=self.settings.get("repo", DEFAULT_REPO))
        ttk.Entry(frm, textvariable=repo_var, width=40).grid(row=1, column=0, sticky="we")

        ttk.Label(frm, text="镜像前缀（可选，直连失败时自动用）", pady=(10, 0)).grid(row=2, column=0, sticky="w", pady=3)
        mirror_var = tk.StringVar(value=self.settings.get("mirror_prefix", ""))
        ttk.Entry(frm, textvariable=mirror_var, width=40).grid(row=3, column=0, sticky="we")
        ttk.Label(frm, text="例: https://ghproxy.net/  （留空=直连；代理走系统设置）",
                  foreground="#777777").grid(row=4, column=0, sticky="w")

        auto_var = tk.BooleanVar(value=self.settings.get("auto_check", True))
        ttk.Checkbutton(frm, text="启动时自动检查更新", variable=auto_var).grid(
            row=5, column=0, sticky="w", pady=(10, 0))

        def do_save():
            self.settings.update({"repo": repo_var.get().strip(),
                                  "mirror_prefix": mirror_var.get().strip(),
                                  "auto_check": bool(auto_var.get())})
            updater.save_settings(self.tools_root, self.settings)
            dlg.destroy()
            self.status_var.set("设置已保存")

        ttk.Button(frm, text="保存", command=do_save, width=10).grid(row=6, column=0, sticky="w", pady=(12, 0))
        frm.columnconfigure(0, weight=1)

    # ---------- 弹窗 ----------
    def _warn(self, msg):
        messagebox.showwarning(APP_TITLE, msg)

    def _info(self, msg):
        messagebox.showinfo(APP_TITLE, msg)

    def _error(self, msg):
        messagebox.showerror(APP_TITLE, msg)


class UpdateDialog(tk.Toplevel):
    """待更新清单 + 勾选安装 + 进度显示。"""

    def __init__(self, toolbox: Toolbox, latest, pend):
        super().__init__(toolbox.root)
        self.tb = toolbox
        self.latest = latest
        self.pend = pend
        self.checked = {i: tk.BooleanVar(value=True) for i in range(len(pend))}
        self.installing = False

        self.title("检查更新")
        self.geometry("560x380")
        self.transient(toolbox.root)
        self.grab_set()

        frm = ttk.Frame(self, padding=12)
        frm.pack(fill="both", expand=True)
        ttk.Label(frm, text=f"最新 Release: {latest['tag']} {latest.get('name', '')}",
                  foreground="#555555").grid(row=0, column=0, sticky="w")

        listf = ttk.Frame(frm)
        listf.grid(row=1, column=0, sticky="nsew", pady=(8, 4))
        frm.rowconfigure(1, weight=1)
        frm.columnconfigure(0, weight=1)

        self.rows = []
        for i, it in enumerate(pend):
            label = f"{it['display']}    {it['local']} -> {it['remote']}"
            if it["kind"] == "toolbox":
                label += "    [更新后重启生效]"
            cb = ttk.Checkbutton(listf, text=label, variable=self.checked[i])
            cb.grid(row=i, column=0, sticky="w", pady=2)
            self.rows.append((cb, it))
        ttk.Label(listf, text="（工具箱本体更新后会提示重启；未安装的工具会自动安装）",
                  foreground="#777777").grid(row=len(pend), column=0, sticky="w", pady=(6, 0))

        self.prog = ttk.Progressbar(frm, mode="determinate", maximum=100)
        self.prog.grid(row=2, column=0, sticky="we", pady=(4, 2))
        self.prog_var = tk.StringVar(value="")
        ttk.Label(frm, textvariable=self.prog_var, foreground="#555555").grid(
            row=3, column=0, sticky="w")

        btnf = ttk.Frame(frm)
        btnf.grid(row=4, column=0, sticky="w", pady=(10, 0))
        self.install_btn = ttk.Button(btnf, text="下载并安装选中项", command=self.install, width=18)
        self.install_btn.pack(side="left")
        ttk.Button(btnf, text="关闭", command=self.destroy, width=8).pack(side="left", padx=(8, 0))

    def _set_prog(self, done, total):
        pct = min(100, int(done * 100 / total)) if total else 0
        self.prog.configure(value=pct)
        self.prog_var.set(f"下载中… {done / 1048576:.1f} / {total / 1048576:.1f} MB")

    def install(self):
        if self.installing:
            return
        sel = [self.pend[i] for i in range(len(self.pend)) if self.checked[i].get()]
        if not sel:
            self.tb._warn("请至少勾选一项")
            return
        # 工具箱本体放最后装（要重启）
        sel.sort(key=lambda x: 0 if x["kind"] == "tool" else 1)
        self.installing = True
        self.install_btn.configure(state="disabled")
        threading.Thread(target=self._worker, daemon=True, args=(sel,)).start()

    def _worker(self, sel):
        results = []
        for it in sel:
            try:
                if it["kind"] == "tool":
                    self.tb.root.after(0, lambda n=it["display"]: self.prog_var.set(f"更新 {n}…"))
                    updater.install_tool(self.tb.tools_root, it, progress=self._ui_prog)
                    results.append((it, None))
                else:
                    self.tb.root.after(0, lambda: self.prog_var.set("更新工具箱本体…"))
                    updater.install_toolbox(self.tb.tools_root, it, progress=self._ui_prog,
                                            on_relaunch=self.tb._relaunch)
                    results.append((it, None))
            except updater.UpdateError as e:
                results.append((it, str(e)))
            except Exception as e:
                results.append((it, str(e)))
        self.tb.root.after(0, lambda: self._finish(results))

    def _ui_prog(self, done, total):
        self.tb.root.after(0, lambda: self._set_prog(done, total))

    def _finish(self, results):
        self.installing = False
        self.tb.root.after(0, lambda: self.tb.refresh())
        errs = [(it, e) for it, e in results if e]
        oks = [(it, e) for it, e in results if not e]
        tb_done = any(it["kind"] == "toolbox" for it, _ in oks)
        if errs:
            self.tb._error("部分更新失败：\n\n" + "\n".join(
                f"[{it['display']}] {e}" for it, e in errs))
        self.prog.configure(value=100)
        msg = "、".join(f"{it['display']}→{it['remote']}" for it, _ in oks) or "无"
        self.prog_var.set(f"完成: {msg}")
        self.tb.status_var.set(f"更新完成: {msg}")
        self.install_btn.configure(state="normal")
        if tb_done and not errs:
            self.destroy()
            self.tb._info("工具箱本体已更新，即将重启…")
            # on_relaunch 在 install_toolbox 内部已触发重启


def selftest():
    root = tk.Tk()
    tools_root = find_root()
    box = Toolbox(root, tools_root)
    items = scan_tools(tools_root)
    ver = toolbox_version(tools_root)

    def done():
        print("SELFTEST root:", tools_root)
        print("SELFTEST tools:", [m["display"] for _, m, _ in items])
        print("SELFTEST version:", ver)
        ok = bool(items) and ver == "1.1.0"
        print("SELFTEST:", "PASS" if ok else "CHECK")
        root.after(150, root.destroy)

    root.after(900, done)   # 等 auto_check 线程跑一轮（结果不影响 PASS 判定）
    root.mainloop()


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    tk_root = tk.Tk()
    Toolbox(tk_root, find_root())
    tk_root.mainloop()


if __name__ == "__main__":
    main()
