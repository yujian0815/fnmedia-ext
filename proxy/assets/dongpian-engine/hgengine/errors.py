#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""引擎异常。HTTP 层只回显 DriverError 的文本，其余异常仅回类型名。"""
from __future__ import annotations


class DriverError(RuntimeError):
    """解析/媒体链路统一异常。"""
