"""Request/response models for accounts. This is the contract the Profile, Settings and
Action History screens code against."""
import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from .schemas import TimeRange

Role = Literal["viewer", "engineer", "admin"]
Outcome = Literal["success", "failure"]
Theme = Literal["dark", "light", "system"]
RefreshSeconds = Literal[0, 10, 30, 60, 300]  # 0 = manual refresh only

_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _email(v: str) -> str:
    v = v.strip().lower()
    if len(v) > 254 or not _EMAIL.match(v):
        raise ValueError("Enter a valid email address.")
    return v


# ---------------------------------------------------------------- auth / users
class LoginRequest(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=256)


class User(BaseModel):
    id: str
    email: str
    name: str
    role: Role
    active: bool
    created_at: str
    last_login_at: str | None


class LoginResponse(BaseModel):
    access_token: str
    token_type: Literal["bearer"] = "bearer"
    expires_in: int  # seconds
    user: User


class ProfileUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=80)

    @field_validator("name")
    @classmethod
    def _strip(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("Name cannot be empty.")
        return v


class PasswordChange(BaseModel):
    current_password: str = Field(max_length=256)
    new_password: str = Field(max_length=256)


class UserCreate(BaseModel):
    email: str
    name: str = Field(min_length=1, max_length=80)
    role: Role = "viewer"
    password: str = Field(max_length=256)

    @field_validator("email")
    @classmethod
    def _check_email(cls, v: str) -> str:
        return _email(v)


class UserUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=80)
    role: Role | None = None
    active: bool | None = None
    password: str | None = Field(None, max_length=256)  # admin reset


class UsersResponse(BaseModel):
    users: list[User]


# ---------------------------------------------------------------- settings
class NotificationPrefs(BaseModel):
    email_enabled: bool = False
    on_recommendation: bool = True
    on_action_result: bool = True
    on_service_critical: bool = True


class NotificationPrefsUpdate(BaseModel):
    email_enabled: bool | None = None
    on_recommendation: bool | None = None
    on_action_result: bool | None = None
    on_service_critical: bool | None = None


class SettingsValues(BaseModel):
    theme: Theme = "dark"
    default_time_range: TimeRange = "1h"
    refresh_seconds: RefreshSeconds = 30
    notifications: NotificationPrefs = NotificationPrefs()


class SettingsUpdate(BaseModel):
    theme: Theme | None = None
    default_time_range: TimeRange | None = None
    refresh_seconds: RefreshSeconds | None = None
    notifications: NotificationPrefsUpdate | None = None


class SettingsResponse(SettingsValues):
    updated_at: str | None  # None = never saved, these are the defaults
    notifications_note: str = "Preferences are saved, but AKOA does not send emails yet."


# ---------------------------------------------------------------- action history
class ActionRecord(BaseModel):
    id: str
    ts: str
    type: str  # e.g. auth.login, settings.update, user.create (scaling actions will join these later)
    outcome: Outcome
    summary: str
    user_id: str | None
    user_email: str | None
    user_role: str | None
    target: str | None
    detail: dict
    ip: str | None


class ActionsResponse(BaseModel):
    items: list[ActionRecord]
    total: int
    next_cursor: str | None
