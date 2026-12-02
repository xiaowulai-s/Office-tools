# -*- coding: utf-8 -*-
"""CLI 工具入口模板。

约定:
- 核心逻辑放 core.py（纯函数、抛异常），main.py 只做参数解析和输出
- 失败用 SystemExit(非0) 或异常栈，便于脚本化调用判断成败
打包: python build.py build <工具名>  （onefile + 控制台）
"""

import argparse
import sys

# from core import run   # TODO: 核心逻辑放 core.py 后在这里导入


def main():
    ap = argparse.ArgumentParser(description="CLI 模板工具——一句话说明（改这里）")
    ap.add_argument("input", help="输入文件或参数")
    ap.add_argument("-o", "--output", help="输出路径（可选）")
    ap.add_argument("--verbose", action="store_true", help="输出详细日志")
    args = ap.parse_args()

    # TODO: 调用 core 的逻辑，例如:
    # result = run(args.input, args.output)
    # print(result)
    print(f"[模板] 收到 input={args.input!r}, output={args.output!r}, verbose={args.verbose}")
    print("把本文件和 core.py 改成你的工具逻辑后再打包。")


if __name__ == "__main__":
    main()
