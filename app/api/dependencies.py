import uuid
from typing import Annotated
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import UnauthorizedException
from app.core.permissions import has_project_access
from app.core.security import decode_access_token
from app.db.models import User
from app.db.session import get_db
from app.repositories.alert_repo import AlertRepository
from app.repositories.project_repo import ProjectRepository
from app.services.auth_service import AuthService

bearer_scheme = HTTPBearer(auto_error=False)


def get_client_ip(request: Request) -> str | None:
    if settings.TRUST_PROXY_HEADERS:
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            first_ip = forwarded.split(",")[0].strip()[:45]
            if first_ip:
                return first_ip
    if request.client:
        return request.client.host[:45]
    return None


async def get_auth_service(
    db: Annotated[AsyncSession, Depends(get_db)]
) -> AuthService:
    return AuthService(session=db)


async def get_project_repo(
    db: Annotated[AsyncSession, Depends(get_db)]
) -> ProjectRepository:
    return ProjectRepository(session=db)


async def get_current_user(
    token_auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_scheme)],
    auth_service: Annotated[AuthService, Depends(get_auth_service)],
) -> User:
    if not token_auth:
        raise UnauthorizedException("Отсутствует токен авторизации")

    try:
        payload = decode_access_token(token_auth.credentials)
        if payload.get("type") != "access":
            raise UnauthorizedException("Неверный тип токена")
        user_id = uuid.UUID(payload.get("sub"))
    except Exception as exc:
        raise UnauthorizedException("Токен недействителен или истек") from exc

    return await auth_service.get_user_by_id(user_id)


def require_roles(*allowed_roles: str):
    async def role_checker(
        current_user: Annotated[User, Depends(get_current_user)]
    ) -> User:
        if "admin" in current_user.roles:
            return current_user

        has_permission = any(role in current_user.roles for role in allowed_roles)
        if not has_permission:
            roles_str = ", ".join(allowed_roles)
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Недостаточно прав. Требуется глобальная роль: {roles_str}",
            )
        return current_user

    return role_checker


def require_project_access(*allowed_project_roles: str):
    async def access_checker(
        project_id: uuid.UUID,
        current_user: Annotated[User, Depends(get_current_user)],
        project_repo: Annotated[ProjectRepository, Depends(get_project_repo)],
    ) -> User:
        if "admin" in current_user.roles:
            return current_user

        project = await project_repo.get_by_id(project_id)
        if not project:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Объект строительства не найден",
            )

        assignment = await project_repo.get_assignment(project_id, current_user.id)
        if not has_project_access(
            current_user.roles,
            is_creator=(project.creator_id == current_user.id),
            assignment_role=assignment.role_in_project if assignment else None,
            allowed_project_roles=allowed_project_roles,
        ):
            if allowed_project_roles:
                roles_str = ", ".join(allowed_project_roles)
                detail = f"Недостаточно прав на объекте. Требуется роль: {roles_str}"
            else:
                detail = "Вы не назначены на данный объект строительства"
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=detail,
            )

        return current_user

    return access_checker


def require_window_access(*allowed_project_roles: str):
    async def window_checker(
        window_id: uuid.UUID,
        current_user: Annotated[User, Depends(get_current_user)],
        db: Annotated[AsyncSession, Depends(get_db)],
    ) -> User:
        if "admin" in current_user.roles:
            return current_user

        alert_repo = AlertRepository(db)
        window = await alert_repo.get_special_window_by_id(window_id)
        if not window:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Окно специального статуса не найдено",
            )

        project_repo = ProjectRepository(db)
        project = await project_repo.get_by_id(window.project_id)
        assignment = await project_repo.get_assignment(window.project_id, current_user.id)
        if not has_project_access(
            current_user.roles,
            is_creator=bool(project and project.creator_id == current_user.id),
            assignment_role=assignment.role_in_project if assignment else None,
            allowed_project_roles=allowed_project_roles,
        ):
            if allowed_project_roles:
                roles_str = ", ".join(allowed_project_roles)
                detail = f"Недостаточно прав на объекте. Требуется роль: {roles_str}"
            else:
                detail = "Вы не назначены на данный объект строительства"
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=detail,
            )

        return current_user

    return window_checker
