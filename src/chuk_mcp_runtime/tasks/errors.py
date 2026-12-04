"""Small, public-safe task errors; never include connection URLs or task IDs."""


class TaskError(Exception):
    code = -32000

    def __init__(self, reason: str, message: str):
        self.reason = reason
        super().__init__(message)

    def error_data(self) -> dict:
        return {"code": self.code, "message": str(self), "data": {"reason": self.reason}}


class TaskNotFoundError(TaskError):
    code = -32602

    def __init__(self):
        super().__init__("not_found", "Task not found or expired")


class TaskExecutionError(TaskError):
    code = -32603


class TaskStoreUnavailableError(TaskError):
    def __init__(self):
        super().__init__("backend_unavailable", "Task storage is unavailable")
