"""Validated account inputs and public session representations."""

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

from harass.domain.authentication import User, UserRole


class LoginRequest(BaseModel):
    """Bound login inputs with password excluded from representations."""

    model_config = ConfigDict(hide_input_in_errors=True, extra="forbid")
    email: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=128, repr=False)


class SignupRequest(LoginRequest):
    """Account creation with a long password rather than composition rules."""

    full_name: str = Field(min_length=2, max_length=100)
    password: str = Field(min_length=15, max_length=128, repr=False)


class UserResponse(BaseModel):
    """Public account details; no password hash or session token."""

    user_id: str
    full_name: str
    email: str
    email_verified: bool = False
    role: UserRole = UserRole.USER
    created_at: datetime | None = None
    shares_learning: bool = False


class LearningSharingRequest(BaseModel):
    """Whether the account gives and receives the generator's platform lessons."""

    model_config = ConfigDict(extra="forbid")
    shares_learning: bool


class ProfileUpdateRequest(BaseModel):
    """The only profile field an account may change about itself."""

    model_config = ConfigDict(extra="forbid")
    full_name: str = Field(min_length=2, max_length=100)


class SessionResponse(BaseModel):
    """Account-visible session metadata without credential hashes."""

    session_id: str
    created_at: datetime | None
    expires_at: datetime
    current: bool


def public_user(user: User) -> UserResponse:
    """Select public account fields and exclude credential material."""
    return UserResponse(
        user_id=user.user_id,
        full_name=user.full_name,
        email=user.email,
        email_verified=user.email_verified,
        role=user.role,
        created_at=user.created_at,
        shares_learning=user.shares_learning,
    )


class RecoveryEmailRequest(BaseModel):
    """Accept an email without revealing registration status."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    email: str = Field(min_length=1, max_length=254)


class AccountTokenRequest(BaseModel):
    """Accept only the opaque account-action credential format."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$", repr=False)


class PasswordResetRequest(AccountTokenRequest):
    """Validate a replacement password independently of login credentials."""

    new_password: str = Field(min_length=15, max_length=128, repr=False)
