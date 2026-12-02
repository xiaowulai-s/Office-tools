#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
build.py — 小工具体系一键流水线（在 tools 目录下运行）

  python build.py new <工具名> --type gui|cli|web   从模板生成新工具骨架
  python build.py build <工具名>                    打包（PyInstaller），回填 meta.json
  python build.py build all                         打包全部工具 + 工具箱
  python build.py list                              列出全部工具与产物状态
  python build.py release <tag> [--draft] [--notes ...] [--dry-run]
                                                    打包全部 -> 生成 manifest.json
                                                    -> 创建 GitHub Release 并上传 assets

说明：打包用当前 Python（须为带 tkinter 的完整 Python，如系统 Python312）。
内置排除清单防止把本机 ML 重型包误收进 exe。
上传：优先 gh CLI，其次环境变量 GITHUB_TOKEN / GH_TOKEN（需 repo 权限 PAT）。
"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

TOOLS_ROOT = os.path.dirname(os.path.abspath(__file__))
DEFAULT_REPO = "xiaowulai-s/Office-tools"
GH_API = "https://api.github.com"
GH_UPLOAD = "https://uploads.github.com"

# 本机 Python 装了 torch/easyocr 等重型包，PyInstaller 分析会误收进 exe（400MB 教训）
PYINSTALLER_EXCLUDES = [
    "torch", "torchvision", "torchaudio", "easyocr", "scipy", "pandas",
    "matplotlib", "numpy", "cv2", "sklearn", "transformers", "accelerate",
    "onnxruntime", "IPython", "PIL",
]

REQUIRED_META = ["name", "display", "version", "type", "description", "entry"]


def meta_path(tool):
    return os.path.join(TOOLS_ROOT, tool, "meta.json")


def load_meta(tool):
    p = meta_path(tool)
    if not os.path.isfile(p):
        sys.exit(f"[ERROR] 找不到 {p}")
    with open(p, encoding="utf-8") as f:
        meta = json.load(f)
    missing = [k for k in REQUIRED_META if k not in meta]
    if missing:
        sys.exit(f"[ERROR] {tool}/meta.json 缺少字段: {', '.join(missing)}")
    if meta["name"] != tool:
        sys.exit(f"[ERROR] meta.json 的 name({meta['name']}) 与目录名({tool}) 不一致")
    if meta["type"] not in ("gui", "cli", "web"):
        sys.exit(f"[ERROR] type 必须是 gui|cli|web")
    return meta


def save_meta(tool, meta):
    with open(meta_path(tool), "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)


def cmd_new(tool, tool_type):
    tdir = os.path.join(TOOLS_ROOT, tool)
    if os.path.exists(tdir):
        sys.exit(f"[ERROR] 目录已存在: {tdir}")
    src = os.path.join(TOOLS_ROOT, f"template_{tool_type}")
    if not os.path.isdir(src):
        sys.exit(f"[ERROR] 模板不存在: {src}")
    shutil.copytree(src, tdir)

    display = tool
    mp = os.path.join(tdir, "meta.json")
    with open(mp, encoding="utf-8") as f:
        meta = json.load(f)
    meta["name"] = tool
    meta["display"] = display
    meta["version"] = "0.1.0"
    meta["type"] = tool_type
    with open(mp, "w", encoding="utf-8") as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    print(f"[OK] 已从模板生成 tools\\{tool}\\（type={tool_type}）")
    print(f"     下一步: 编辑 core/界面与 meta.json(display/description) -> python build.py build {tool}")


def cmd_build(tool):
    if tool == "all":
        names = []
        for name in sorted(os.listdir(TOOLS_ROOT)):
            if name.startswith(("template", "toolbox")):
                continue
            if os.path.isfile(meta_path(name)):
                names.append(name)
        # 工具箱放最后（它是启动器，更新频率低）
        for name in names:
            cmd_build(name)
        cmd_build("toolbox")
        return
    meta = load_meta(tool)
    tdir = os.path.join(TOOLS_ROOT, tool)
    entry = os.path.join(tdir, meta["entry"])
    if not os.path.isfile(entry):
        sys.exit(f"[ERROR] 入口文件不存在: {entry}")

    if meta["type"] == "web":
        print("[SKIP] web 工具不打包，浏览器直接打开 index.html")
        return

    exe_name = meta["display"]
    args = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
            "--onefile", "--name", exe_name]
    args += ["--windowed"] if meta["type"] == "gui" else []
    # meta.json 可用 "pyinstaller_keep": ["PIL"] 声明本工具要用到的、
    # 但在全局排除清单里的模块（如 PIL 并非 ML 重型包）
    keep = set(meta.get("pyinstaller_keep", []))
    for e in PYINSTALLER_EXCLUDES:
        if e not in keep:
            args += ["--exclude-module", e]
    args += [meta["entry"]]

    print("[BUILD]", " ".join(args))
    r = subprocess.run(args, cwd=tdir)
    if r.returncode != 0:
        sys.exit("[ERROR] PyInstaller 打包失败")

    exe = os.path.join(tdir, "dist", exe_name + ".exe")
    if not os.path.isfile(exe):
        sys.exit(f"[ERROR] 未找到产物: {exe}")

    meta["exe"] = f"dist/{exe_name}.exe"
    meta["last_build"] = time.strftime("%Y-%m-%d %H:%M:%S")
    save_meta(tool, meta)
    size_mb = os.path.getsize(exe) / 1048576
    print(f"[OK] 产物: {exe}  ({size_mb:.1f} MB)  v{meta['version']}")


def cmd_list():
    rows = []
    for name in sorted(os.listdir(TOOLS_ROOT)):
        tdir = os.path.join(TOOLS_ROOT, name)
        if not os.path.isdir(tdir) or name.startswith(("template", "toolbox")):
            continue
        if not os.path.isfile(meta_path(name)):
            continue
        try:
            meta = load_meta(name)
        except SystemExit as e:
            rows.append((name, "-/-", "-", f"[meta 有误] {e}"))
            continue
        exe = os.path.join(tdir, meta.get("exe", "").replace("/", os.sep)) if meta.get("exe") else None
        status = "未打包" if meta["type"] == "web" else (
            f"{os.path.getsize(exe)/1048576:.1f}MB" if exe and os.path.isfile(exe) else "exe 缺失")
        rows.append((name, meta["display"], f"v{meta['version']} {meta['type']}", status))
    print(f"{'工具':<18} {'显示名':<22} {'版本/类型':<16} 产物")
    for r in rows:
        print(f"{r[0]:<18} {r[1]:<22} {r[2]:<16} {r[3]}")
    print(f"\n共 {len(rows)} 个工具 | 打包: python build.py build <工具名|all>")


# ================= GitHub Release 发布 =================

def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(1 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def _gh_token():
    """上传凭据：环境变量优先；否则复用 git 凭据管理器里的 GitHub 授权
    （push 过一次就有），全程禁止交互弹窗，取不到就返回 None。"""
    t = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if t:
        return t
    try:
        env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never")
        r = subprocess.run(["git", "credential", "fill"],
                           input="protocol=https\nhost=github.com\n\n",
                           capture_output=True, text=True, timeout=15, env=env)
        for line in (r.stdout or "").splitlines():
            if line.startswith("password="):
                return line[9:].strip()
    except Exception:
        pass
    return None


def _gh_cli():
    return shutil.which("gh") or shutil.which("gh.exe")


def _gh_api(method, url, token, payload=None, raw=None, ctype=None, timeout=120):
    headers = {"User-Agent": "tools-release-script",
               "Accept": "application/vnd.github+json"}
    if token:
        headers["Authorization"] = f"token {token}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if raw is not None:
        data = raw
        headers["Content-Type"] = ctype or "application/octet-stream"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = r.read()
    if body and (r.headers.get("Content-Type") or "").startswith("application/json"):
        return json.loads(body)
    return body


def cmd_release(tag, notes="", repo=DEFAULT_REPO, draft=False, dry=False):
    """打包全部 -> 生成 manifest.json -> 创建 Release 并上传 assets。"""
    if not tag.startswith("v"):
        tag = "v" + tag
    version = tag.lstrip("v")

    # 空仓库预检（GitHub 不允许空仓库创建 Release，打包要几分钟，先快速失败）
    token0 = _gh_token()
    try:
        _gh_api("GET", f"{GH_API}/repos/{repo}/commits?per_page=1", token0)
    except urllib.error.HTTPError as e:
        if e.code == 409:
            sys.exit("[ERROR] 仓库为空（无任何提交），GitHub 不允许空仓库创建 Release。\n"
                     "请先提交并推送代码，例如：\n"
                     f"  cd {TOOLS_ROOT}\n"
                     "  git init && git add . && git commit -m \"init\"\n"
                     f"  git remote add origin https://github.com/{repo}.git\n"
                     "  git push -u origin main")
    except urllib.error.URLError as e:
        print(f"[WARN] 预检无法连接 GitHub（继续尝试）: {e}")

    # 1. 打包全部（含工具箱）
    print("[RELEASE] step 1/4: build all")
    cmd_build("all")

    # 2. 收集产物（资产一律 ASCII 名，避免中文 URL 编码问题）
    print("[RELEASE] step 2/4: collect assets + manifest")
    out_dir = os.path.join(TOOLS_ROOT, "_release")
    if os.path.isdir(out_dir):
        shutil.rmtree(out_dir)
    os.makedirs(out_dir)

    assets = []           # (本地产物, 资产名, sha256)
    manifest = {"toolbox": None, "tools": []}

    tb_dir = os.path.join(TOOLS_ROOT, "toolbox")
    with open(os.path.join(tb_dir, "meta.json"), encoding="utf-8") as f:
        tb_meta = json.load(f)
    tb_exe = os.path.join(tb_dir, tb_meta["exe"].replace("/", os.sep))
    if not os.path.isfile(tb_exe):
        sys.exit(f"[ERROR] 工具箱 exe 缺失: {tb_exe}")
    shutil.copy2(tb_exe, os.path.join(out_dir, "toolbox.exe"))
    manifest["toolbox"] = {"version": tb_meta["version"], "asset": "toolbox.exe",
                           "sha256": _sha256(tb_exe)}
    assets.append((tb_exe, "toolbox.exe"))

    for name in sorted(os.listdir(TOOLS_ROOT)):
        tdir = os.path.join(TOOLS_ROOT, name)
        if not os.path.isdir(tdir) or name.startswith(("template", "toolbox")):
            continue
        if not os.path.isfile(meta_path(name)):
            continue
        meta = load_meta(name)
        if meta["type"] == "web":
            continue
        exe = os.path.join(tdir, meta["exe"].replace("/", os.sep))
        if not os.path.isfile(exe):
            sys.exit(f"[ERROR] 工具 exe 缺失: {exe}")
        asset = f"{name}.exe"
        shutil.copy2(exe, os.path.join(out_dir, asset))
        manifest["tools"].append({
            "name": meta["name"], "display": meta["display"],
            "version": meta["version"], "type": meta["type"],
            "entry": meta["entry"], "exe": meta["exe"],
            "asset": asset, "sha256": _sha256(exe),
        })
        assets.append((exe, asset))

    manifest_path = os.path.join(out_dir, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=1)
    assets.append((manifest_path, "manifest.json"))

    # 版本一致性提醒
    if manifest["toolbox"]["version"] != version:
        print(f"[WARN] Release tag {tag} 与工具箱版本 v{manifest['toolbox']['version']} 不一致"
              "（工具箱的版本以 manifest 为准参与对比，建议同步）")

    print("[RELEASE] 产物清单:")
    for src, asset in assets:
        print(f"  {asset:<24} {os.path.getsize(src)/1048576:6.1f} MB")

    if dry:
        print(f"[DRY] 未上传。产物目录: {out_dir}")
        print("[DRY] 上传命令示例: gh release create %s <assets...> 或配置 GITHUB_TOKEN 后重跑" % tag)
        return

    # 3. 创建 Release（gh CLI 优先，其次 REST + token）
    print("[RELEASE] step 3/4: create release")
    token = _gh_token()
    if _gh_cli() and not token:
        cmd = ["gh", "release", "create", tag, "--repo", repo,
               "--title", f"{tag} 小工具发布", "--notes", notes or "工具更新"]
        if draft:
            cmd.append("--draft")
        for _, asset in assets:
            cmd.append(os.path.join(out_dir, asset))
        print("[GH]", " ".join(cmd))
        r = subprocess.run(cmd)
        if r.returncode != 0:
            sys.exit("[ERROR] gh 上传失败")
        _print_done(repo, tag)
        return

    if not token:
        sys.exit("[ERROR] 未找到上传凭据：安装 gh CLI 并 `gh auth login`，"
                 "或设置环境变量 GITHUB_TOKEN=<PAT> 后重跑本命令")

    try:
        body = _gh_api("POST", f"{GH_API}/repos/{repo}/releases", token,
                       payload={"tag_name": tag, "name": f"{tag} 小工具发布",
                                "body": notes or "工具更新", "draft": draft})
    except urllib.error.HTTPError as e:
        if e.code == 422:
            sys.exit(f"[ERROR] Release {tag} 已存在（先在 GitHub 删除或换个 tag）")
        if e.code == 401:
            sys.exit("[ERROR] GITHUB_TOKEN 无效（401）")
        sys.exit(f"[ERROR] 创建 Release 失败 HTTP {e.code}: {e.read()[:300]}")
    except urllib.error.URLError as e:
        sys.exit(f"[ERROR] 无法连接 GitHub: {e}")
    rel_id = body["id"]
    upload_url = body["uploads_url"] if "uploads_url" in body else GH_UPLOAD

    # 4. 上传 assets
    print("[RELEASE] step 4/4: upload assets")
    for src, asset in assets:
        size_mb = os.path.getsize(src) / 1048576
        print(f"  上传 {asset} ({size_mb:.1f} MB) ...", flush=True)
        with open(src, "rb") as f:
            _gh_api("POST",
                    f"{upload_url}/repos/{repo}/releases/{rel_id}/assets?name={asset}",
                    token, raw=f.read(), timeout=600)
    _print_done(repo, tag)


def _print_done(repo, tag):
    print(f"[OK] Release 完成: https://github.com/{repo}/releases/tag/{tag}")
    print("     客户端点「检查更新」即可拉到新版本")


def main():
    ap = argparse.ArgumentParser(description="小工具体系一键流水线")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_new = sub.add_parser("new", help="从模板生成新工具骨架")
    p_new.add_argument("tool")
    p_new.add_argument("--type", choices=["gui", "cli", "web"], default="gui")

    p_build = sub.add_parser("build", help="打包工具")
    p_build.add_argument("tool", help="工具名 / all")

    sub.add_parser("list", help="列出全部工具")

    p_rel = sub.add_parser("release", help="打包全部并发布 GitHub Release")
    p_rel.add_argument("tag", help="Release 标签，如 v1.1.0")
    p_rel.add_argument("--repo", default=DEFAULT_REPO)
    p_rel.add_argument("--notes", default="")
    p_rel.add_argument("--draft", action="store_true", help="先建草稿不发布")
    p_rel.add_argument("--dry-run", action="store_true", help="只打包+生成 manifest，不上传")

    a = ap.parse_args()
    if a.cmd == "new":
        cmd_new(a.tool, a.type)
    elif a.cmd == "build":
        cmd_build(a.tool)
    elif a.cmd == "list":
        cmd_list()
    elif a.cmd == "release":
        cmd_release(a.tag, a.notes, a.repo, a.draft, a.dry_run)


if __name__ == "__main__":
    main()
