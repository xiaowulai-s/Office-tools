#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""_shared — 工具体系共享库（被各工具 import，PyInstaller 打包自动收集）。

工具源码接入方式：
  1) 入口文件顶部加路径兜底（源码运行时可见 tools 目录）：
     import os, sys
     if not getattr(sys, "frozen", False):
         _p = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
         if _p not in sys.path:
             sys.path.insert(0, _p)
  2) 之后即可: from _shared import utils, guikit
"""
