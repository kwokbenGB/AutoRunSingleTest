# --*-- conding:utf-8 --*--
# @Time : 2026/5/18 16:04
# @Author : 测试部 李嘉豪
# @Email : jhli@expressluck.com
import os
import sys
from pathlib import Path


def _resolve_working_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


working_dir = str(_resolve_working_dir())

for required_dir in ("logs", "temp", "json_results"):
    os.makedirs(os.path.join(working_dir, required_dir), exist_ok=True)

if __name__ == "__main__":
    pass
