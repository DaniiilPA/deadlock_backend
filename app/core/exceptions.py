from typing import Any


class AppException(Exception):
    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: list[dict[str, Any]] | None = None,
    ):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details
        super().__init__(message)


class EmailAlreadyExistsException(AppException):
    def __init__(self):
        super().__init__(
            status_code=409,
            code="EMAIL_ALREADY_EXISTS",
            message="Пользователь с таким email уже зарегистрирован",
            details=None,
        )


class InvalidCredentialsException(AppException):
    def __init__(self):
        super().__init__(
            status_code=401,
            code="INVALID_CREDENTIALS",
            message="Неверный email или пароль",
            details=None,
        )


class UnauthorizedException(AppException):
    def __init__(self, message: str = "Требуется авторизация"):
        super().__init__(
            status_code=401,
            code="UNAUTHORIZED",
            message=message,
            details=None,
        )


class ForbiddenException(AppException):
    def __init__(self, message: str = "Недостаточно прав для выполнения действия"):
        super().__init__(
            status_code=403,
            code="FORBIDDEN",
            message=message,
            details=None,
        )


class DomainException(AppException):
    def __init__(
        self,
        message: str = "Ошибка бизнес-логики",
        code: str = "DOMAIN_ERROR",
        status_code: int = 400,
        details: list[dict[str, Any]] | None = None,
    ):
        super().__init__(
            status_code=status_code,
            code=code,
            message=message,
            details=details,
        )


class EntityNotFoundException(DomainException):
    def __init__(
        self,
        message: str = "Объект не найден",
        code: str = "NOT_FOUND",
        details: list[dict[str, Any]] | None = None,
    ):
        super().__init__(
            status_code=404,
            code=code,
            message=message,
            details=details,
        )


class ProjectNotFoundException(EntityNotFoundException):
    def __init__(self, project_id):
        super().__init__(
            message=f"Проект {project_id} не найден",
            code="PROJECT_NOT_FOUND",
        )


class ScheduleNotFoundException(EntityNotFoundException):
    def __init__(self, schedule_id):
        super().__init__(
            message=f"Этап графика {schedule_id} не найден",
            code="SCHEDULE_NOT_FOUND",
        )


class InvalidProjectStatusException(DomainException):
    def __init__(self, message: str):
        super().__init__(
            message=message,
            code="INVALID_PROJECT_STATUS",
            status_code=400,
        )


class TemplatesNotFoundException(DomainException):
    def __init__(self, message: str):
        super().__init__(
            message=message,
            code="TEMPLATES_NOT_FOUND",
            status_code=400,
        )
