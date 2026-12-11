"""Expose invite redemption, account login and server-side session endpoints."""

import sqlite3
from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, SecretStr

from . import auth_store
from .config import get_settings
from .schemas import ErrorResponse


COOKIE_NAME = "ionoscope_session"
SessionCookie = Annotated[str | None, Cookie(alias=COOKIE_NAME)]
UNAUTHENTICATED = {401: {"model": ErrorResponse}}
router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


class Account(BaseModel):
    """Identify the account by email."""

    email: str


class AccountRole(Account):
    """Identify the account and its admin role."""

    is_admin: bool


class LoginRequest(Account):
    """Carry the email and password for login."""

    password: SecretStr


class InviteRequest(BaseModel):
    """Carry the new password when redeeming an invite."""

    password: SecretStr = Field(min_length=12)


class ChangePasswordRequest(BaseModel):
    model_config = {"extra": "forbid"}

    current_password: SecretStr
    new_password: SecretStr = Field(min_length=12)


def optional_user(session: SessionCookie = None) -> sqlite3.Row | None:
    return auth_store.session_user(get_settings().auth_db_path, session) if session else None


def current_user(response: Response, session: SessionCookie = None) -> sqlite3.Row:
    user = optional_user(session)
    if user is None:
        raise HTTPException(401, detail={"code": "unauthenticated", "message": "Sign in required"})
    response.headers["Cache-Control"] = "no-store"
    return user


CurrentUser = Annotated[sqlite3.Row, Depends(current_user)]


def set_session(response: Response, token: str, *, secure: bool) -> None:
    response.set_cookie(COOKIE_NAME, token, max_age=auth_store.SESSION_SECONDS,
                        secure=secure, httponly=True, samesite="lax", path="/")
    response.headers["Cache-Control"] = "no-store"


def invalid_invite() -> HTTPException:
    return HTTPException(404, detail={"code": "invite_invalid", "message": "Invite is invalid or expired"},
                         headers={"Cache-Control": "no-store"})


@router.post("/login", responses={**UNAUTHENTICATED, 429: {"model": ErrorResponse}})
def login(body: LoginRequest, request: Request, response: Response) -> Account:
    settings = get_settings()
    address = request.client.host if request.client else ""
    try:
        result = auth_store.login(settings.auth_db_path, body.email, body.password.get_secret_value(), address)
    except auth_store.TooManyAttempts as exc:
        raise HTTPException(429, detail={"code": "too_many_attempts", "message": "Too many login attempts"}) from exc
    if result is None:
        raise HTTPException(401, detail={"code": "invalid_credentials", "message": "Invalid email or password"})
    email, token = result
    set_session(response, token, secure=settings.cookie_secure)
    return Account(email=email)


@router.get("/invite/{token}")
def get_invite(token: str, response: Response) -> Account:
    email = auth_store.invite_email(get_settings().auth_db_path, token)
    if email is None:
        raise invalid_invite()
    response.headers["Cache-Control"] = "no-store"
    return Account(email=email)


@router.post("/invite/{token}")
def redeem_invite(token: str, body: InviteRequest, response: Response) -> Account:
    settings = get_settings()
    result = auth_store.redeem_invite(settings.auth_db_path, token, body.password.get_secret_value())
    if result is None:
        raise invalid_invite()
    email, session = result
    set_session(response, session, secure=settings.cookie_secure)
    return Account(email=email)


@router.post("/logout", status_code=204)
def logout(session: SessionCookie = None) -> Response:
    settings = get_settings()
    if session:
        auth_store.delete_session(settings.auth_db_path, session)
    response = Response(status_code=204)
    response.delete_cookie(COOKIE_NAME, secure=settings.cookie_secure, httponly=True, samesite="lax", path="/")
    return response


@router.get("/me", responses=UNAUTHENTICATED)
def me(user: CurrentUser) -> AccountRole:
    return AccountRole(email=user["email"], is_admin=bool(user["is_admin"]))


@router.post("/password", status_code=204, responses=UNAUTHENTICATED)
def change_password(body: ChangePasswordRequest, user: CurrentUser, request: Request,
                    response: Response, session: SessionCookie = None) -> None:
    settings = get_settings()
    address = request.client.host if request.client else ""
    try:
        token = auth_store.change_password(settings.auth_db_path, user["id"], session,
                                          body.current_password.get_secret_value(),
                                          body.new_password.get_secret_value(), address)
    except auth_store.TooManyAttempts as exc:
        raise HTTPException(429, detail={"code": "too_many_attempts"}) from exc
    if token is None:
        raise HTTPException(400, detail={"code": "current_password_invalid"})
    set_session(response, token, secure=settings.cookie_secure)


@router.get("/check", status_code=204, responses=UNAUTHENTICATED)
def check_session(user: CurrentUser) -> Response:
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
