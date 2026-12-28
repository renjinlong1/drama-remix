"""运行日志：控制台 + 轮转文件。

日志写到 data/logs/app.log，单文件默认 10 MB、保留 5 份，不无限增长。
环境变量：
  DC_LOG_LEVEL   日志级别（默认 INFO）
  DC_LOG_MAX_MB  单个日志文件上限 MB（默认 10）
  DC_LOG_BACKUPS 轮转保留份数（默认 5）
"""
from __future__ import annotations

import logging
import os
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

_CONFIGURED = False
_FORMAT = "%(asctime)s %(levelname)s [%(name)s] %(message)s"
_DATEFMT = "%Y-%m-%d %H:%M:%S"


def log_dir(root: Path | str) -> Path:
    """日志目录；测试/临时运行可用 DC_LOG_DIR 指到别处，避免污染真实日志。"""
    override = os.environ.get("DC_LOG_DIR")
    if override:
        return Path(override)
    return Path(root) / "data" / "logs"


def setup(root: Path | str) -> Path:
    """初始化根日志器，重复调用幂等。返回日志文件路径。"""
    global _CONFIGURED
    d = log_dir(root)
    path = d / "app.log"
    if _CONFIGURED:
        return path

    level_name = str(os.environ.get("DC_LOG_LEVEL") or "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    try:
        max_bytes = max(1, int(os.environ.get("DC_LOG_MAX_MB") or 10)) * 1024 * 1024
    except ValueError:
        max_bytes = 10 * 1024 * 1024
    try:
        backups = max(1, int(os.environ.get("DC_LOG_BACKUPS") or 5))
    except ValueError:
        backups = 5

    root_log = logging.getLogger()
    root_log.setLevel(level)
    fmt = logging.Formatter(_FORMAT, datefmt=_DATEFMT)

    # pythonw 下没有控制台（sys.stderr 为 None），只写文件
    if sys.stderr is not None and not any(
            isinstance(h, logging.StreamHandler) and not isinstance(h, logging.FileHandler)
            for h in root_log.handlers):
        sh = logging.StreamHandler()
        sh.setFormatter(fmt)
        root_log.addHandler(sh)

    try:
        d.mkdir(parents=True, exist_ok=True)
        fh = RotatingFileHandler(str(path), maxBytes=max_bytes, backupCount=backups,
                                 encoding="utf-8", delay=True)
        fh.setFormatter(fmt)
        root_log.addHandler(fh)
    except OSError as e:
        # 日志目录不可写不能反过来阻止程序启动
        if sys.stderr is not None:
            print(f"[log] 无法写日志文件 {path}：{e}，仅输出到控制台", flush=True)

    logging.captureWarnings(True)
    _CONFIGURED = True
    return path
