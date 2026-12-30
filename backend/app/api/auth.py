"""Same-origin authentication and the shared dependency for protected routes."""

from secrets import compare_digest
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

from app.db import sessions
from app.services.authorization import Actor, Role
from app.services.credentials import MAX_PASSWORD_LENGTH, Throttled

router = APIRouter(prefix="/api/auth")


class Credentials(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    login: str = Field(min_length=1, max_length=128)
    password: SecretStr = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH, repr=False)

    @field_validator("login")
    @classmethod
    def normalize(cls, value: str) -> str:
        name = value.strip().lower()
        if not name or not name.isprintable():
            raise ValueError("Invalid login")
        return name


class CurrentUser(BaseModel):
    user_id: UUID
    display_name: str
    roles: list[Role]
    csrf_token: str = Field(repr=False)

    @classmethod
    def from_identity(cls, identity: sessions.Identity):
        actor = identity.actor
        return cls(
            user_id=actor.user_id,
            display_name=actor.display_name,
            roles=sorted(actor.roles),
            csrf_token=identity.csrf_token,
        )


def current_session(request: Request) -> sessions.Identity:
    token = request.cookies.get(request.app.state.settings.cookie_name)
    if not token or len(token) != 43 or not token.isascii():
        raise HTTPException(401, "Authentication required")
    identity = sessions.resolve(request.app.state.database.engine, token)
    if identity is None:
        raise HTTPException(401, "Authentication required")
    request.state.actor_id = identity.actor.user_id
    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        headers = request.headers.getlist("x-csrf-token")
        if (
            len(headers) != 1
            or len(headers[0]) != 43
            or not headers[0].isascii()
            or not compare_digest(headers[0], identity.csrf_token)
        ):
            request.state.csrf_rejected = True
            raise HTTPException(403, "Invalid CSRF token")
    return identity


def current_actor(identity: Annotated[sessions.Identity, Depends(current_session)]) -> Actor:
    return identity.actor


@router.post("/login")
def login(credentials: Credentials, request: Request, response: Response) -> CurrentUser:
    state = request.app.state
    settings = state.settings
    try:
        with state.login_throttle.admit(credentials.login):
            issued = sessions.login(
                state.database.engine,
                credentials.login,
                credentials.password.get_secret_value(),
                request.cookies.get(settings.cookie_name),
            )
    except Throttled as exc:
        raise HTTPException(
            429, "Too many login attempts", headers={"Retry-After": str(exc.retry_after)}
        ) from None
    if issued is None:
        raise HTTPException(401, "Invalid credentials")
    token, identity = issued
    response.set_cookie(
        settings.cookie_name,
        token,
        max_age=int(sessions.LIFETIME.total_seconds()),
        path="/",
        secure=settings.secure_cookie,
        httponly=True,
        samesite="lax",
    )
    request.state.actor_id = identity.actor.user_id
    return CurrentUser.from_identity(identity)


@router.get("/me")
def me(identity: Annotated[sessions.Identity, Depends(current_session)]) -> CurrentUser:
    return CurrentUser.from_identity(identity)


@router.post("/logout", status_code=204, dependencies=[Depends(current_session)])
def logout(request: Request) -> Response:
    settings = request.app.state.settings
    sessions.revoke(request.app.state.database.engine, request.cookies[settings.cookie_name])
    response = Response(status_code=204)
    response.delete_cookie(
        settings.cookie_name,
        path="/",
        secure=settings.secure_cookie,
        httponly=True,
        samesite="lax",
    )
    return response
