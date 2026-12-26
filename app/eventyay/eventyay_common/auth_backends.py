from allauth.account import app_settings
from allauth.account.app_settings import LoginMethod
from allauth.account.auth_backends import AuthenticationBackend

from eventyay.base.models import User


class AccountAuthenticationBackend(AuthenticationBackend):
    def _authenticate_by_email(self, email: str, password: str) -> User | None:
        if not email or LoginMethod.EMAIL not in app_settings.LOGIN_METHODS:
            return None

        # Never try another account's password when the sign-in address has an owner.
        user = User.objects.filter(email__iexact=email).first()
        if user is None:
            user = User.objects.filter(emailaddress__email__iexact=email, emailaddress__verified=True).first()
        return self._check_password(user, password)
