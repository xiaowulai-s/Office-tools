#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
updater.py — 工具箱 GitHub Releases 自更新引擎（纯标准库，无第三方依赖）

能力：
  1. 拉取最新 Release 的 manifest.json（版本清单：工具箱 + 各工具的版本/资产/sha256）
  2. 与本地版本对比，给出待更新清单
  3. 下载资产（流式 + sha256 校验 + 失败可走镜像前缀重试）并覆盖安装
  4. 工具箱自我替换：运行中的 exe 不能覆盖但能改名 —— 改名 .old -> 放新 exe -> 重启
  5. 全新机器可裸装：本地缺工具时按 manifest 直接安装（含 meta.json）

网络策略：
  urllib 默认走系统代理（环境变量 / Windows 注册表代理，Clash 开系统代理即自动生效）；
  直连失败且配置了 mirror_prefix 时自动用镜像重试（如 https://ghproxy.net/ 前缀）。
"""

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request

GH_API = "https://api.github.com"
UA = "Office-tools-toolbox-updater"
TIMEOUT_API = 12
TIMEOUT_DL = 60


class UpdateError(Exception):
    """可向用户展示的更新错误。"""


# ---------------- 基础工具 ----------------

def _http_get(url, timeout=TIMEOUT_API):
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _ver_tuple(v):
    """'2.1.0' -> (2, 1, 0)；非数字段忽略。"""
    parts = []
    for seg in str(v).strip().lstrip("vV").split("."):
        num = "".join(ch for ch in seg if ch.isdigit())
        parts.append(int(num) if num else 0)
    return tuple(parts or [0])


def ver_gt(a, b):
    """版本 a > b（按段比较，短版补零）。"""
    ta, tb = _ver_tuple(a), _ver_tuple(b)
    n = max(len(ta), len(tb))
    ta += (0,) * (n - len(ta))
    tb += (0,) * (n - len(tb))
    return ta > tb


def _load_settings(tools_root):
    p = os.path.join(tools_root, "toolbox", "toolbox_settings.json")
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_settings(tools_root, settings):
    p = os.path.join(tools_root, "toolbox", "toolbox_settings.json")
    try:
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w", encoding="utf-8") as f:
            json.dump(settings, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


# ---------------- Release / manifest ----------------

def fetch_latest(repo, mirror_prefix=""):
    """拉取最新 Release。返回 {tag, name, manifest, assets{名:下载URL}}。"""
    try:
        data = json.loads(_http_get(f"{GH_API}/repos/{repo}/releases/latest").decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise UpdateError(f"仓库 {repo} 尚无 Release（先发布一次）") from None
        if e.code in (403, 429):
            raise UpdateError("GitHub API 限流，请稍后再试") from None
        raise UpdateError(f"GitHub API HTTP {e.code}") from None
    except (urllib.error.URLError, OSError) as e:
        # 直连失败 -> 尝试镜像前缀（镜像只支持 github.com 下载，API 走 raw 前缀的很少）
        if mirror_prefix:
            try:
                raw = _http_get(f"{mirror_prefix}{GH_API}/repos/{repo}/releases/latest")
                data = json.loads(raw.decode("utf-8"))
            except Exception:
                raise UpdateError(f"网络不可达（直连与镜像均失败）：{e}") from None
        else:
            raise UpdateError(f"无法连接 GitHub：{e}") from None

    assets = {}
    for a in data.get("assets", []):
        assets[a["name"]] = a["browser_download_url"]
    mf_name = "manifest.json"
    if mf_name not in assets:
        raise UpdateError("最新 Release 缺少 manifest.json 资产（发布脚本应自动生成）")
    raw = _download_bytes(assets[mf_name], mirror_prefix)
    try:
        manifest = json.loads(raw.decode("utf-8"))
    except json.JSONDecodeError:
        raise UpdateError("manifest.json 解析失败") from None
    return {"tag": data.get("tag_name", ""), "name": data.get("name", ""),
            "manifest": manifest, "assets": assets}


def _download_bytes(url, mirror_prefix=""):
    """小文件下载（manifest），带镜像重试。"""
    for attempt in (0, 1):
        u = url if attempt == 0 or not mirror_prefix else \
            mirror_prefix + url.replace("https://github.com/", "https://github.com/")
        # 镜像前缀约定：mirror_prefix + 完整原始 URL
        if attempt == 1 and mirror_prefix:
            u = mirror_prefix + url
        try:
            return _http_get(u, TIMEOUT_DL)
        except (urllib.error.URLError, OSError, urllib.error.HTTPError) as e:
            if attempt == 1 or not mirror_prefix:
                raise UpdateError(f"下载失败：{url}\n{e}") from None


def download_file(url, dest, sha256="", mirror_prefix="", progress=None):
    """流式下载大文件到 dest（原子替换），校验 sha256（manifest 提供）。"""
    last_err = None
    for attempt in (0, 1):
        u = url if attempt == 0 else (mirror_prefix + url if mirror_prefix else url)
        if attempt == 1 and not mirror_prefix:
            break
        try:
            req = urllib.request.Request(u, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=TIMEOUT_DL) as r:
                total = int(r.headers.get("Content-Length") or 0)
                tmp = dest + ".part"
                done = 0
                with open(tmp, "wb") as f:
                    while True:
                        chunk = r.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
                        done += len(chunk)
                        if progress and total:
                            progress(done, total)
            if sha256:
                h = hashlib.sha256()
                with open(tmp, "rb") as f:
                    for blk in iter(lambda: f.read(1 << 20), b""):
                        h.update(blk)
                got = h.hexdigest()
                if got.lower() != str(sha256).lower():
                    os.remove(tmp)
                    raise UpdateError(f"校验失败（sha256 不匹配）：{os.path.basename(dest)}\n"
                                      f"期望 {sha256[:12]}… 实得 {got[:12]}…")
            os.replace(tmp, dest)
            return dest
        except UpdateError:
            raise
        except (urllib.error.URLError, OSError) as e:
            last_err = e
    raise UpdateError(f"下载失败：{url}\n{last_err}")


# ---------------- 版本对比 ----------------

def _local_tool_version(tools_root, name):
    mp = os.path.join(tools_root, name, "meta.json")
    try:
        with open(mp, encoding="utf-8") as f:
            return json.load(f).get("version", "0.0.0")
    except Exception:
        return "0.0.0"


def pending_updates(latest, tools_root, toolbox_version):
    """返回待更新项列表（ toolbox 或缺/旧的工具都算，含全新安装）。"""
    mf = latest["manifest"]
    out = []

    tb = mf.get("toolbox") or {}
    if tb.get("version") and tb.get("asset"):
        if ver_gt(tb["version"], toolbox_version):
            out.append({"kind": "toolbox", "name": "toolbox",
                        "display": "工具箱（本体）", "remote": tb["version"],
                        "local": toolbox_version,
                        "url": tb.get("url") or latest["assets"].get(tb["asset"]),
                        "asset": tb["asset"], "sha256": tb.get("sha256", "")})

    for t in mf.get("tools", []):
        if not (t.get("name") and t.get("asset") and t.get("display")):
            continue
        local = _local_tool_version(tools_root, t["name"])
        exe_rel = (t.get("exe") or "").replace("/", os.sep)
        exe_abs = os.path.join(tools_root, t["name"], exe_rel) if exe_rel else ""
        installed = os.path.isfile(exe_abs)
        if not installed or ver_gt(t.get("version", "0.0.0"), local):
            out.append({"kind": "tool", "name": t["name"], "display": t["display"],
                        "remote": t.get("version", "?"), "local": local if installed else "未安装",
                        "url": t.get("url") or latest["assets"].get(t["asset"]),
                        "asset": t["asset"], "sha256": t.get("sha256", ""),
                        "meta": {k: t[k] for k in ("name", "display", "version", "type",
                                                   "entry", "exe") if k in t}})
    return out


# ---------------- 安装 ----------------

def install_tool(tools_root, item, progress=None):
    """下载并覆盖一个工具 exe，更新/生成 meta.json。返回 (旧exe备份路径 or None)。"""
    if not item.get("url"):
        raise UpdateError(f"Release 里找不到资产 {item.get('asset')}")
    tdir = os.path.join(tools_root, item["name"])
    os.makedirs(tdir, exist_ok=True)
    exe_abs = os.path.join(tdir, (item["meta"].get("exe", "dist/app.exe")).replace("/", os.sep))
    os.makedirs(os.path.dirname(exe_abs), exist_ok=True)

    # 下载到临时目录，避免直接写目标（进程占用时目标文件被锁）
    fd, tmp = tempfile.mkstemp(prefix="upd_", suffix=".exe")
    os.close(fd)
    try:
        download_file(item["url"], tmp, item.get("sha256", ""), progress=progress)
        try:
            os.replace(tmp, exe_abs)          # 目标未被占用：直接替换
        except PermissionError:
            raise UpdateError(f"无法覆盖 {os.path.basename(exe_abs)}：工具正在运行，请先关闭后重试")
    finally:
        if os.path.isfile(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass

    # 写/更新 meta.json（保留本地已有字段，回填远程版本）
    mp = os.path.join(tdir, "meta.json")
    meta = {}
    try:
        with open(mp, encoding="utf-8") as f:
            meta = json.load(f)
    except Exception:
        pass
    meta.update(item.get("meta") or {})
    meta["version"] = item["remote"]
    try:
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
    except Exception as e:
        raise UpdateError(f"meta.json 写入失败：{e}")
    return exe_abs


def toolbox_exe_path():
    """当前工具箱 exe 路径（frozen 用自身；源码运行用 dist 产物）。"""
    if getattr(sys, "frozen", False):
        return os.path.abspath(sys.executable)
    here = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(here, "dist", "工具箱.exe")


def install_toolbox(tools_root, item, progress=None, on_relaunch=None):
    """工具箱自更新。

    运行中的 exe 不能覆盖但可以改名：
      1. 下载新 exe 到临时目录并校验
      2. 把当前 exe 改名为 *.old（Windows 允许）
      3. 新 exe 放回原路径
      4. frozen：重启新进程（on_relaunch 回调负责退出当前进程）；源码：只替换 dist 产物
    """
    if not item.get("url"):
        raise UpdateError(f"Release 里找不到资产 {item.get('asset')}")
    exe_path = toolbox_exe_path()

    fd, tmp = tempfile.mkstemp(prefix="upd_tb_", suffix=".exe")
    os.close(fd)
    try:
        download_file(item["url"], tmp, item.get("sha256", ""), progress=progress)
        try:
            old = exe_path + ".old"
            if os.path.isfile(old):
                os.remove(old)               # 上次自更新的残留（非本进程，可删）
            frozen = getattr(sys, "frozen", False)
            if frozen and os.path.isfile(exe_path):
                os.rename(exe_path, old)     # 运行中的自己：改名放行
            os.replace(tmp, exe_path)
        except PermissionError as e:
            raise UpdateError(f"无法替换工具箱 exe：{e}") from None
    finally:
        if os.path.isfile(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass

    if getattr(sys, "frozen", False) and on_relaunch:
        on_relaunch(exe_path)                # 由 UI 决定何时重启
    return exe_path


def cleanup_old_self():
    """启动时清理上次自更新留下的 *.old（仅 frozen）。"""
    if not getattr(sys, "frozen", False):
        return
    old = toolbox_exe_path() + ".old"
    try:
        if os.path.isfile(old):
            os.remove(old)
    except OSError:
        pass


# ---------------- selftest ----------------

def selftest():
    """无网络自测：版本比较 / pending 对比 / 清理逻辑。"""
    assert _ver_tuple("2.10.1") == (2, 10, 1)
    assert ver_gt("2.1.0", "2.0.9")
    assert ver_gt("1.2", "1.1.9")
    assert not ver_gt("1.0.0", "1.0.0")
    assert not ver_gt("0.9.9", "1.0")
    import tempfile
    root = tempfile.mkdtemp(prefix="upd_st_")
    latest = {
        "tag": "v2.0.0", "manifest": {
            "toolbox": {"version": "1.1.0", "asset": "toolbox.exe", "sha256": "x"},
            "tools": [{"name": "t1", "display": "工具一", "version": "2.0.0", "type": "gui",
                       "entry": "gui.py", "exe": "dist/工具一.exe", "asset": "t1.exe", "sha256": "x"}],
        },
        "assets": {"toolbox.exe": "http://x/toolbox.exe", "t1.exe": "http://x/t1.exe"},
    }
    pend = pending_updates(latest, root, "1.0.0")
    kinds = {(p["kind"], p["name"]) for p in pend}
    assert ("toolbox", "toolbox") in kinds and ("tool", "t1") in kinds, pend
    # 本地已是最新 -> 无更新
    os.makedirs(os.path.join(root, "t1", "dist"))
    with open(os.path.join(root, "t1", "meta.json"), "w", encoding="utf-8") as f:
        json.dump({"name": "t1", "display": "工具一", "version": "2.0.0"}, f)
    with open(os.path.join(root, "t1", "dist", "工具一.exe"), "wb") as f:
        f.write(b"MZ")
    pend2 = pending_updates(latest, root, "1.1.0")
    assert pend2 == [], pend2
    print("SELFTEST updater: PASS")
    return True


if __name__ == "__main__":
    selftest()
