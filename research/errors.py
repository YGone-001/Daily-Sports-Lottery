"""研究层显式失败异常（不静默降级）。"""
from __future__ import annotations


class ResearchError(Exception):
    """研究输入或研究契约被违反时抛出。

    ``reason`` 是机器可读的稳定标识（进报告与测试断言），``detail`` 是人工可读补充。
    所有调用方都应 fail closed：不做静默跳过、不做静默修补。
    """

    def __init__(self, reason: str, *, detail: str = "") -> None:
        self.reason = reason
        self.detail = detail
        message = f"research error({reason})"
        if detail:
            message = f"{message} :: {detail}"
        super().__init__(message)
