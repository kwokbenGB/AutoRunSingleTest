# --*-- conding:utf-8 --*--
# @Time : 2026/5/18 15:38
# @Author : 测试部 李嘉豪
# @Email : jhli@expressluck.com

import logging
import os.path
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from time_util import get_current_time
from working_dir import working_dir

class Logger:
    def __init__(
            self,
            logger_name="project_logger",
            log_file_name="runtime.log",
            level=logging.DEBUG
    ):

        log_dir = os.path.normpath(os.path.join(working_dir, "logs"))
        if not os.path.exists(log_dir):
            os.makedirs(log_dir)
        current_time = get_current_time().replace(":", "_")
        log_file = os.path.join(log_dir, log_file_name)
        log_file_name = os.path.join(log_dir, f"log_{current_time}.log")
        log_file = os.path.normpath(os.path.join(log_dir, log_file_name))  # 日志完整文件路径
        self.logger = logging.getLogger(logger_name)
        self.logger.setLevel(level)
        if not self.logger.handlers:
            formatter = logging.Formatter(
                fmt=(
                    '[%(asctime)s] '
                    '[%(levelname)s] '
                    '%(message)s'
                ),
                datefmt='%Y-%m-%d %H:%M:%S'
            )
            # console_handler = logging.StreamHandler()
            # console_handler.setLevel(level)
            # console_handler.setFormatter(formatter)
            file_handler = TimedRotatingFileHandler(
                filename=log_file,
                when="midnight",
                interval=1,
                backupCount=30,
                encoding="utf-8"
            )
            file_handler.setLevel(level)
            file_handler.setFormatter(formatter)
            # self.logger.addHandler(console_handler)
            self.logger.addHandler(file_handler)
            self.logger.propagate = False

    def debug(self, msg):
        self.logger.debug(msg)

    def info(self, msg):
        self.logger.info(msg)

    def warning(self, msg):
        self.logger.warning(msg)

    def error(self, msg):
        self.logger.error(msg)

    def critical(self, msg):
        self.logger.critical(msg)

    def exception(self, msg):
        self.logger.exception(msg)


# =========================
# 全局实例
# =========================

logger = Logger()