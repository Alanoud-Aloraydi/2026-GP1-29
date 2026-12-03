"""Grant and revoke administrator access and reset forgotten passwords."""

from dataclasses import dataclass, replace

from harass.application.accounts.errors import UnknownAccountError
from harass.application.accounts.password_policy import PasswordPolicy
from harass.application.ports.accounts import AuthenticationSecurity, AuthenticationStore
from harass.domain.authentication import User, UserRole


@dataclass(frozen=True)
class ManageAdministrators:
    """Change account roles and passwords for operators.

    The role is read from the database on every request, so a revocation
    takes effect immediately without ending the account's sessions.
    """

    store: AuthenticationStore
    security: AuthenticationSecurity
    passwords: PasswordPolicy

    def grant(self, email: str) -> User:
        """Make an existing account an administrator."""
        return self._change(email, UserRole.ADMINISTRATOR)

    def revoke(self, email: str) -> User:
        """Return an administrator to a plain user."""
        return self._change(email, UserRole.USER)

    def reset_password(self, email: str, password: str) -> User:
        """Set a new password for an account whose owner cannot recover it.

        Every session of the account ends, so a stolen session cannot
        outlive the reset.
        """
        user = self.store.find_user(email.strip().lower())
        if user is None:
            raise UnknownAccountError("No account has this email.")
        self.passwords.validate(password)
        if not self.store.set_password(user.user_id, self.security.hash_password(password)):
            raise UnknownAccountError("No account has this email.")
        return user

    def _change(self, email: str, role: UserRole) -> User:
        """Set the role of the account with the canonical email."""
        user = self.store.find_user(email.strip().lower())
        if user is None or not self.store.set_role(user.user_id, role):
            raise UnknownAccountError("No account has this email.")
        return replace(user, role=role)
