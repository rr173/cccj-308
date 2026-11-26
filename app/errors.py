"""业务错误：带 HTTP 状态码，由 main 里的处理器转成统一 JSON。"""


class AppError(Exception):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def not_found(message: str) -> AppError:
    return AppError(404, "not_found", message)


def conflict(message: str) -> AppError:
    return AppError(409, "conflict", message)


def bad_request(message: str) -> AppError:
    return AppError(400, "bad_request", message)


def forbidden(message: str) -> AppError:
    return AppError(403, "forbidden", message)


def unauthorized(message: str) -> AppError:
    return AppError(401, "unauthorized", message)
