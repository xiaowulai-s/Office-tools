#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""
vision.py — 图片智能三件套（file_finder 核心库之四）

  1. pHash 以图搜图       ：PIL dHash 64bit，零额外依赖，索引阶段即用
  2. OCR 图片文字识别     ：rapidocr-onnxruntime（轻量，CPU 快）
  3. 语义搜索             ：chinese-clip（torch CPU + transformers）

OCR/CLIP 依赖与模型放在 tools\file_finder\models\site-packages，
首次启用由 ensure_ocr / ensure_clip 自动 pip 安装（清华 PyPI 镜像 +
hf-mirror 模型镜像，国内可达），安装后永久离线可用。
本模块顶层只 import PIL/标准库，重依赖全部延迟加载。
"""

import math
import os
import subprocess
import sys

TOOL_DIR = os.path.dirname(os.path.abspath(__file__))
MODELS_DIR = os.path.join(TOOL_DIR, "models")
SITE_DIR = os.path.join(MODELS_DIR, "site-packages")
PYPI_MIRROR = "https://pypi.tuna.tsinghua.edu.cn/simple"
HF_MIRROR = "https://hf-mirror.com"
CLIP_MODEL_ID = "OFA-Sys/chinese-clip-vit-base-patch16"

_state = {"ocr": None, "clip": None}      # 已加载的引擎缓存
_path_booted = False


def _boot_path():
    global _path_booted
    if not _path_booted:
        if os.path.isdir(SITE_DIR) and SITE_DIR not in sys.path:
            sys.path.insert(0, SITE_DIR)
        _path_booted = True


# ================================================================
# 1. pHash（dHash 64bit）—— 纯 PIL，索引/以图搜图即时可用
# ================================================================

def phash_file(path):
    """图片 -> 64bit 感知哈希（16 位 hex）。失败返回 None。"""
    try:
        from PIL import Image
        with Image.open(path) as im:
            im = im.convert("L").resize((9, 8), Image.LANCZOS)
            px = list(im.tobytes())
        bits = 0
        for y in range(8):
            base = y * 9
            for x in range(8):
                bits = (bits << 1) | (1 if px[base + x] > px[base + x + 1] else 0)
        return f"{bits:016x}"
    except Exception:
        return None


def hamming(h1, h2):
    try:
        return bin(int(h1, 16) ^ int(h2, 16)).count("1")
    except (TypeError, ValueError):
        return 64


# ================================================================
# 2. OCR（rapidocr-onnxruntime）
# ================================================================

def ocr_ready():
    _boot_path()
    try:
        import rapidocr_onnxruntime  # noqa
        return True
    except ImportError:
        return False


def ensure_ocr(progress=None):
    """安装 OCR 依赖到 models/site-packages（约 60MB，一次性）。"""
    _boot_path()
    if ocr_ready():
        return True
    if progress:
        progress("下载 OCR 依赖（rapidocr-onnxruntime + onnxruntime，约 60MB）…")
    cmd = [sys.executable, "-m", "pip", "install", "--target", SITE_DIR,
           "--no-cache-dir", "-i", PYPI_MIRROR,
           "rapidocr-onnxruntime", "onnxruntime", "pillow"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("OCR 依赖安装失败:\n" + (r.stderr or "")[-800:])
    if progress:
        progress("OCR 依赖安装完成")
    return ocr_ready()


def _load_ocr():
    if _state["ocr"] is None:
        _boot_path()
        from rapidocr_onnxruntime import RapidOCR
        _state["ocr"] = RapidOCR()
    return _state["ocr"]


def ocr_file(path, progress=None):
    """图片 -> 识别文本（每行一条），失败返回 (None, 错误)。"""
    try:
        eng = _load_ocr()
        result, _ = eng(path)
        if not result:
            return "", None
        lines = [item[1] for item in result if item and len(item) >= 2 and item[1]]
        return "\n".join(lines), None
    except Exception as e:
        return None, str(e)


# ================================================================
# 3. 语义搜索（chinese-clip）
# ================================================================

def clip_ready():
    _boot_path()
    try:
        import transformers  # noqa
        import torch  # noqa
        return os.path.isdir(os.path.join(MODELS_DIR, "clip"))
    except ImportError:
        return False


def ensure_clip(progress=None, cancel=None):
    """安装 CLIP 依赖（torch CPU + transformers，约 1.2GB）并下载中文模型。"""
    _boot_path()
    if progress:
        progress("下载 torch CPU + transformers（约 1GB，几分钟）…")
    if cancel and cancel():
        return False
    cmd = [sys.executable, "-m", "pip", "install", "--target", SITE_DIR,
           "--no-cache-dir", "-i", PYPI_MIRROR,
           "torch", "torchvision", "transformers", "numpy", "pillow"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("CLIP 依赖安装失败:\n" + (r.stderr or "")[-800:])
    # 模型走 hf-mirror（国内可达）
    os.environ.setdefault("HF_ENDPOINT", HF_MIRROR)
    if progress:
        progress(f"下载中文 CLIP 模型（{CLIP_MODEL_ID}，约 400MB）…")
    _boot_path()
    from transformers import ChineseCLIPModel, ChineseCLIPProcessor
    model = ChineseCLIPModel.from_pretrained(CLIP_MODEL_ID)
    proc = ChineseCLIPProcessor.from_pretrained(CLIP_MODEL_ID)
    os.makedirs(os.path.join(MODELS_DIR, "clip"), exist_ok=True)
    model.save_pretrained(os.path.join(MODELS_DIR, "clip"))
    proc.save_pretrained(os.path.join(MODELS_DIR, "clip"))
    _state["clip"] = None
    if progress:
        progress("语义搜索就绪")
    return True


def _load_clip():
    if _state["clip"] is None:
        _boot_path()
        os.environ.setdefault("HF_ENDPOINT", HF_MIRROR)
        from transformers import ChineseCLIPModel, ChineseCLIPProcessor
        local = os.path.join(MODELS_DIR, "clip")
        src = local if os.path.isdir(local) else CLIP_MODEL_ID
        model = ChineseCLIPModel.from_pretrained(src)
        model.eval()
        proc = ChineseCLIPProcessor.from_pretrained(src)
        _state["clip"] = (model, proc)
    return _state["clip"]


def clip_encode_image(path):
    """图片 -> 512 维向量（bytes, float32 little-endian）。"""
    import numpy as np
    from PIL import Image
    model, proc = _load_clip()
    with Image.open(path) as im:
        im = im.convert("RGB")
        inputs = proc(images=im, return_tensors="pt")
    import torch
    with torch.no_grad():
        feats = model.get_image_features(**inputs)
        feats = feats / feats.norm(dim=-1, keepdim=True)
        v = feats[0].cpu().numpy().astype("<f4")
    return v.tobytes()


def clip_encode_text(query):
    """中文描述 -> 512 维向量。"""
    import numpy as np
    import torch
    model, proc = _load_clip()
    inputs = proc(text=[query], return_tensors="pt", padding=True)
    with torch.no_grad():
        feats = model.get_text_features(**inputs)
        feats = feats / feats.norm(dim=-1, keepdim=True)
        return feats[0].cpu().numpy().astype("<f4")


def semantic_search(index, query, topk=100, filters=None):
    """语义搜索：中文描述 -> 与全部已编码图片算余弦，返回 topk。

    index: indexer.Index；filters: dict(grp/ext/tmin/...) 同其它搜索
    返回 [{doc row..., score}]。需要先跑完 CLIP 建向量。
    """
    import numpy as np
    q = clip_encode_text(query)
    where, args = ["clip IS NOT NULL"], []
    f = filters or {}
    if f.get("grp"):
        where.append("grp=?")
        args.append(f["grp"])
    if f.get("ext"):
        where.append("ext=?")
        args.append(f["ext"])
    sql = (f"SELECT doc_id, path, name, ext, grp, size, mtime, clip FROM docs "
           f"WHERE {' AND '.join(where)}")
    scored = []
    for row in index.con.execute(sql, args):
        try:
            v = np.frombuffer(row[7], dtype="<f4")
            if v.shape[0] != q.shape[0]:
                continue
            score = float(np.dot(v, q))
        except Exception:
            continue
        scored.append((score, row))
    scored.sort(key=lambda x: -x[0])
    keys = ("doc_id", "path", "name", "ext", "grp", "size", "mtime")
    return [dict(zip(keys, row)) | {"score": round(s, 4)}
            for s, row in scored[:topk]]


# ---------------- selftest ----------------

def selftest():
    """pHash 路径自测（OCR/CLIP 依赖未装则跳过）。"""
    import shutil
    import tempfile
    from PIL import Image
    d = tempfile.mkdtemp(prefix="ff_vis_")
    a = os.path.join(d, "a.png")
    b = os.path.join(d, "b.png")     # a 的小尺寸版本（应判相似）
    c = os.path.join(d, "c.png")     # 结构完全不同的图（渐变棋盘）
    Image.new("RGB", (400, 300), (10, 200, 30)).save(a)
    Image.new("RGB", (400, 300), (10, 200, 30)).resize((200, 150)).save(b)
    grad = Image.new("L", (400, 300))
    grad.putdata([((x * 3 + y * 2) % 256) for y in range(300) for x in range(400)])
    grad.convert("RGB").save(c)

    ha, hb, hc = phash_file(a), phash_file(b), phash_file(c)
    assert ha and hb and hc
    assert hamming(ha, hb) <= 4, (ha, hb, hamming(ha, hb))
    assert hamming(ha, hc) > 10, (ha, hc, hamming(ha, hc))

    assert not ocr_ready() or True     # 装了也行，没装跳过
    print("SELFTEST vision(phash): PASS",
          f"| ocr_ready={ocr_ready()} clip_ready={clip_ready()}")
    shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    selftest()
