from allauth.account import app_settings
from allauth.account.adapter import get_adapter
from allauth.account.forms import AddEmailForm, SignupForm
from allauth.account.internal.flows.email_verification import send_verification_email_to_address
from allauth.account.models import EmailAddress
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpRequest, HttpResponse

from eventyay.base.models import User
from eventyay.eventyay_common.services.email import EMAIL_UNAVAILABLE, is_email_claimed_elsewhere, lock_email


class EmailAlreadyClaimed(ValidationError):
    def __init__(self) -> None:
        super().__init__(EMAIL_UNAVAILABLE, code='email_taken')


class AddAccountEmailForm(AddEmailForm):
    def check_email_available(self, email: str) -> None:
        if is_email_claimed_elsewhere(email, self.user.pk):
            raise EmailAlreadyClaimed()

    def clean_email(self) -> str:
        email = super().clean_email()
        self.check_email_available(email)
        return email

    def save(self, request: HttpRequest) -> EmailAddress:
        assert self.user is not None
        email = self.cleaned_data['email'].lower()

        # Keep allauth's verification mail and signals outside the address lock.
        with transaction.atomic():
            lock_email(email)
            self.check_email_available(email)
            if app_settings.EMAIL_VERIFICATION_BY_CODE_ENABLED:
                email_address = EmailAddress(user=self.user, email=email)
            elif app_settings.CHANGE_EMAIL:
                email_address = EmailAddress.objects.add_new_email(request, self.user, email, send_verification=False)
            else:
                email_address, created = EmailAddress.objects.get_or_create(user=self.user, email=email)
                if not created:
                    return email_address

        send_verification_email_to_address(request, email_address)
        return email_address


class AccountSignupForm(SignupForm):
    def validate_unique_email(self, value: str) -> str:
        # Allauth counts even unverified secondary addresses as existing accounts.
        if is_email_claimed_elsewhere(value, None):
            return super().validate_unique_email(value)
        return get_adapter().validate_unique_email(value)

    def save(self, request: HttpRequest) -> User:
        user = super().save(request)
        # Allauth skips setup when another user has the same pending address.
        if user.email and not user.emailaddress_set.exists():
            primary = EmailAddress.objects.create(user=user, email=user.email, primary=True)
            EmailAddress.objects.fill_cache_for_user(user, [primary])
        return user

    def try_save(self, request: HttpRequest) -> tuple[User | None, HttpResponse | None]:
        email = self.cleaned_data.get('email')
        if email and not self.account_already_exists:
            with transaction.atomic():
                lock_email(email)
                self.account_already_exists = is_email_claimed_elsewhere(email, None)
                if not self.account_already_exists:
                    return super().try_save(request)

        # Let allauth send any existing-account notification after releasing the lock.
        return super().try_save(request)
