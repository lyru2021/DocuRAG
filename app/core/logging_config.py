"""为业务日志模块补齐输出 handler。

`uvicorn app.main:app` 只配置自己的 logger，root 仍停在 WARNING。
因此 `logger.info` 打在自定义命名空间上会被整条丢弃——除非显式挂
handler。这里把该动作收敛成一个函数，避免每个模块各写一份。
"""

import logging


def ensure_stream_handler(
    logger: logging.Logger,
) -> logging.Logger:
    """确保 logger 至少有一个 INFO 级 StreamHandler。

    重复调用不会重复挂载；同时保留 `propagate=True`，因为 pytest 的
    `caplog` 是通过 root 捕获日志的。
    """

    logger.setLevel(logging.INFO)

    if not logger.handlers:
        handler = logging.StreamHandler()
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("%(message)s"))
        logger.addHandler(handler)

    logger.propagate = True

    return logger
