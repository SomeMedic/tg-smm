class AppError(Exception):
    """Safe user-visible business refusal, never a raw transport exception."""

    def __init__(self, message: str, code: str = "BUSINESS_RULE"):
        super().__init__(message)
        self.code = code
