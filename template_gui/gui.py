# -*- coding: utf-8 -*-
"""GUI 入口模板。本模板内置以下强制约定（勿破坏，均为踩坑沉淀）:
1. 布局只用 grid，同一父容器禁止混用 pack/grid；
2. 耗时操作放后台线程 + queue 轮询，UI 不卡死；
3. 核心逻辑调 core.run，只捕获异常弹窗；
4. 弹窗统一走 _warn/_info/_error，selftest 模式静默；
5. 支持 --selftest：构建窗口→自动跑一次核心流程→打印结果退出。
打包: python build.py build <工具名>
"""

import os
import queue
import sys
import threading
import traceback
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from core import run

APP_TITLE = "GUI 模板工具"


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.q: queue.Queue = queue.Queue()
        self.running = False
        self.silent = False

        root.title(APP_TITLE)
        root.resizable(False, False)
        self.center_window(560, 420)

        style = ttk.Style(root)
        try:
            style.theme_use("vista")
        except tk.TclError:
            pass
        style.configure(".", font=("Microsoft YaHei UI", 10))

        frm = ttk.Frame(root, padding=14)
        frm.pack(fill="both", expand=True)

        ttk.Label(frm, text="输入文件").grid(row=0, column=0, sticky="w", pady=3)
        self.in_var = tk.StringVar()
        ttk.Entry(frm, textvariable=self.in_var, width=50).grid(row=1, column=0, sticky="we", pady=(0, 6))
        ttk.Button(frm, text="浏览...", command=self.pick_input, width=8).grid(row=1, column=1, padx=(6, 0), pady=(0, 6))

        ttk.Label(frm, text="选项").grid(row=2, column=0, sticky="w", pady=3)
        self.opt_var = tk.StringVar()
        ttk.Entry(frm, textvariable=self.opt_var, width=30).grid(row=3, column=0, sticky="w", pady=(0, 8))

        act = ttk.Frame(frm)
        act.grid(row=4, column=0, columnspan=2, sticky="w", pady=(0, 8))
        self.run_btn = ttk.Button(act, text="开始处理", command=self.run)
        self.run_btn.pack(side="left")
        self.progress = ttk.Progressbar(act, mode="indeterminate", length=160)

        self.status_var = tk.StringVar(value="就绪")
        ttk.Label(frm, textvariable=self.status_var, foreground="#555555").grid(
            row=5, column=0, columnspan=2, sticky="w", pady=(0, 6))

        self.log = tk.Text(frm, height=10, state="disabled", font=("Consolas", 9),
                           background="#f6f6f6", relief="flat")
        self.log.grid(row=6, column=0, columnspan=2, sticky="nsew")

        frm.columnconfigure(0, weight=1)
        frm.rowconfigure(6, weight=1)

    def center_window(self, w, h):
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.root.geometry(f"{w}x{h}+{(sw - w) // 2}+{max(40, (sh - h) // 3)}")

    def pick_input(self):
        p = filedialog.askopenfilename(title="选择文件")
        if p:
            self.in_var.set(p)

    def log_write(self, msg):
        self.log.configure(state="normal")
        self.log.insert("end", msg.rstrip("\n") + "\n")
        self.log.see("end")
        self.log.configure(state="disabled")

    def run(self):
        if self.running:
            return
        inp = self.in_var.get().strip()
        if not inp or not os.path.isfile(inp):
            self._warn("请先选择有效的输入文件")
            return
        self.running = True
        self.run_btn.configure(state="disabled")
        self.progress.pack(side="left", padx=(14, 0))
        self.progress.start(12)
        self.status_var.set("处理中...")
        threading.Thread(target=self.worker, daemon=True,
                         args=(inp, self.opt_var.get())).start()
        self.root.after(120, self.poll)

    def worker(self, inp, option):
        try:
            result = run(inp, option)
            self.q.put(("ok", result))
        except Exception as e:
            self.q.put(("err", f"{e}\n{traceback.format_exc(limit=1)}"))

    def poll(self):
        try:
            while True:
                kind, payload = self.q.get_nowait()
                self.running = False
                self.progress.stop()
                self.progress.pack_forget()
                self.run_btn.configure(state="normal")
                if kind == "ok":
                    self.status_var.set("处理完成")
                    self.log_write("[OK] " + str(payload))
                    self._info("处理完成！")
                else:
                    self.status_var.set("处理失败")
                    self.log_write("[ERROR] " + payload)
                    self._error("处理失败：\n" + payload.splitlines()[0])
                return
        except queue.Empty:
            pass
        if self.running:
            self.root.after(120, self.poll)

    # ---------- 弹窗（selftest 模式下静默） ----------
    def _warn(self, msg):
        if not self.silent:
            messagebox.showwarning(APP_TITLE, msg)

    def _info(self, msg):
        if not self.silent:
            messagebox.showinfo(APP_TITLE, msg)

    def _error(self, msg):
        if not self.silent:
            messagebox.showerror(APP_TITLE, msg)


def selftest():
    """无头自测：构建窗口 -> 用临时文件自动跑一次 -> 打印结果退出。"""
    import tempfile
    tmp = os.path.join(tempfile.gettempdir(), "tool_template_selftest.txt")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write("line1\nline2\n")
    root = tk.Tk()
    app = App(root)
    app.silent = True
    app.in_var.set(tmp)
    app.run()

    def check():
        if app.running:
            root.after(300, check)
        else:
            print("SELFTEST:", app.status_var.get())
            root.after(150, root.destroy)

    root.after(600, check)
    root.mainloop()


def main():
    if "--selftest" in sys.argv:
        selftest()
        return
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
