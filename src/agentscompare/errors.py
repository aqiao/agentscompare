"""可预期的业务错误。"""


class AgentsCompareError(Exception):
    """业务错误。

    code 是稳定的机器可读标识，JSON 输出和退出码都依赖它；message 面向人阅读。
    """

    def __init__(self, code: str, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
