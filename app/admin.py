"""Expose account management to signed-in admins."""

from contextlib import contextmanager
from datetime import UTC, datetime
import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from . import auth_store
from .auth import Account, AccountRole, CurrentUser, UNAUTHENTICATED
from .config import get_settings
from .schemas import ErrorResponse


router = APIRouter(prefix="/api/v1/admin/users", tags=["admin"],
                   responses={**UNAUTHENTICATED, 403: {"model": ErrorResponse}})


class AdminUser(AccountRole):
    """Describe an account's role, status and creation time."""

    status: Literal["active", "invited", "disabled"]
    created_at: datetime


class AdminRoleRequest(BaseModel):
    """Carry the requested admin role."""

    is_admin: bool


class AdminInviteRequest(AdminRoleRequest):
    """Identify the account and role for an invite."""

    email: str


class AdminInvite(Account):
    """Return the account and its new invite link."""

    invite_url: str


def admin_user(user: CurrentUser) -> sqlite3.Row:
    if not user["is_admin"]:
        raise admin_forbidden()
    return user


Admin = Annotated[sqlite3.Row, Depends(admin_user)]


def admin_forbidden() -> HTTPException:
    return HTTPException(403, detail={"code": "forbidden", "message": "Admin access required"})


@contextmanager
def user_change():
    try:
        yield
    except auth_store.AdminRequired as exc:
        raise admin_forbidden() from exc
    except auth_store.UserConflict as exc:
        raise HTTPException(409, detail={"code": "conflict", "message": str(exc)}) from exc
    except auth_store.UserNotFound as exc:
        raise HTTPException(404, detail={"code": "not_found", "message": "User not found"}) from exc


def invite_result(request: Request, email: str, token: str) -> AdminInvite:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.url.netloc
    return AdminInvite(email=email, invite_url=f"{proto}://{host}/invite/{token}")


@router.get("")
def list_admin_users(user: Admin) -> list[AdminUser]:
    return [
        AdminUser(email=row["email"], is_admin=bool(row["is_admin"]),
                  status="disabled" if row["disabled"] else "invited" if row["pending"] else "active",
                  created_at=datetime.fromtimestamp(row["created_at"], UTC))
        for row in auth_store.list_users(get_settings().auth_db_path)
    ]


@router.post("", status_code=201)
def invite_admin_user(body: AdminInviteRequest, request: Request, user: Admin) -> AdminInvite:
    email = auth_store.normalize_email(body.email)
    if not auth_store.valid_email(email):
        raise HTTPException(422, detail={"code": "invalid_request", "message": "An email address is required"})
    with user_change():
        token = auth_store.issue_invite(get_settings().auth_db_path, email, is_admin=body.is_admin,
                                       actor_id=user["id"])
    return invite_result(request, email, token)


@router.post("/{email:path}/reset")
def reset_admin_user(email: str, request: Request, user: Admin) -> AdminInvite:
    email = auth_store.normalize_email(email)
    with user_change():
        token = auth_store.issue_invite(get_settings().auth_db_path, email, reset=True, actor_id=user["id"])
    return invite_result(request, email, token)


@router.post("/{email:path}/disable", status_code=204, response_class=Response)
def disable_admin_user(email: str, user: Admin) -> None:
    with user_change():
        if not auth_store.disable_user(get_settings().auth_db_path, auth_store.normalize_email(email),
                                       actor_id=user["id"]):
            raise auth_store.UserNotFound


@router.put("/{email:path}/admin", response_class=Response)
def set_admin_role(email: str, body: AdminRoleRequest, user: Admin) -> None:
    with user_change():
        if not auth_store.set_admin(get_settings().auth_db_path, auth_store.normalize_email(email),
                                    body.is_admin, actor_id=user["id"]):
            raise auth_store.UserNotFound
