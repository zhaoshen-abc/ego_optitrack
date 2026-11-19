# -*- coding: utf-8 -*-
"""Ego 手部操作数据采集系统。"""
import os

# LuMo SDK 的 protobuf 生成代码较旧，需在导入前切到纯 Python 实现
os.environ.setdefault("PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION", "python")

__version__ = "1.0.0"
