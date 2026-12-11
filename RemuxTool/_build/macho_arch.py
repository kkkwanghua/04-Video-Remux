#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
纯标准库解析 Mach-O 文件架构（x86_64 / arm64 / universal fat）。
用法：python3 macho_arch.py <file> [file...]
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.dirname(HERE)
if TOOL not in sys.path:
    sys.path.insert(0, TOOL)

from remux_core import detect_macho_arches


def parse(path):
    arches = detect_macho_arches(path)
    return arches if arches else ["not-macho"]


if __name__ == "__main__":
    for p in sys.argv[1:]:
        try:
            arches = parse(p)
            print(f"{','.join(arches)}\t{p}")
        except Exception as e:
            print(f"ERROR\t{p}\t{e}")
