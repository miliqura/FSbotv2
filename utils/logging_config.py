
import logging
import os
import sys

# 自定义 formatter，保留原有的 emoji + 标签风格
_FORMAT = "%(asctime)s [%(levelname)s] %(name)s | %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"


def setup_logging(level: int | None = None) -> None:

    if level is None:
        _lvl_name = os.getenv("FS_LOG_LEVEL", "INFO").upper()
        level = getattr(logging, _lvl_name, logging.INFO)
    root = logging.getLogger()
    if root.handlers:
        return  # 已配置

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(logging.Formatter(_FORMAT, _DATE_FORMAT))
    root.addHandler(handler)
    root.setLevel(level)

    # 抑制第三方库日志噪音
    logging.getLogger("lark_oapi").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    logging.getLogger("requests").setLevel(logging.WARNING)
