# -*- coding: utf-8 -*-
"""核心逻辑层：与界面解耦。

约定（GUI 模板强制）:
- 只实现纯逻辑：参数用简单类型，失败抛 ValueError/RuntimeError（由 GUI 捕获弹窗）
- 不 print、不 sys.exit、不弹窗——便于 GUI 复用、CLI 复用和无头自测
"""
import os


def run(input_path: str, option: str = "") -> dict:
    """TODO: 把这里替换成你的工具核心逻辑。

    示例实现：统计文本文件的行数和字符数。
    """
    if not input_path:
        raise ValueError("input_path 不能为空")
    if not os.path.isfile(input_path):
        raise FileNotFoundError(f"找不到文件: {input_path}")
    with open(input_path, encoding="utf-8", errors="replace") as f:
        text = f.read()
    return {
        "file": input_path,
        "lines": text.count("\n") + (1 if text and not text.endswith("\n") else 0),
        "chars": len(text),
        "option": option,
    }


if __name__ == "__main__":
    print(run("demo.txt", "demo-option"))
