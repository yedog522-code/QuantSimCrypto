"""接口错误。

统一成 {code, message} 两个字段：code 给程序判断，message 给人看。
前端直接把 message 弹出来，所以写的时候要说人话，别甩 stack trace。
"""
from __future__ import annotations


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400, code: str = "bad_request"):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
