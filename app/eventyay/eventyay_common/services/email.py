from allauth.account.models import EmailAddress
from django.db import DEFAULT_DB_ALIAS, IntegrityError, connections
from django.db.models import Func, TextField, Value
from django.utils.translation import gettext_lazy as _
from psycopg.errors import UniqueViolation

from eventyay.base.models import User
from eventyay.base.models.auth import ACCOUNT_EMAIL_WHITESPACE, EmailOwnershipConflict


EMAIL_UNAVAILABLE = _('This email address is unavailable.')


def trimmed_email(field: str = 'email') -> Func:
    return Func(
        field,
        Value(ACCOUNT_EMAIL_WHITESPACE),
        function='BTRIM',
        output_field=TextField(),
    )


def is_email_claimed_elsewhere(email: str, user_id: int | None, *, using: str = DEFAULT_DB_ALIAS) -> bool:
    """Sign-in addresses are reserved immediately, additional addresses only after verification."""
    normalized = email.strip()
    return (
        User.objects.using(using)
        .alias(normalized_email=trimmed_email())
        .filter(normalized_email__iexact=normalized)
        .exclude(pk=user_id)
        .exists()
        or EmailAddress.objects.using(using)
        .alias(normalized_email=trimmed_email())
        .filter(normalized_email__iexact=normalized, verified=True)
        .exclude(user_id=user_id)
        .exists()
    )


def lock_email(email: str, *, using: str = DEFAULT_DB_ALIAS) -> None:
    """Inside an atomic block, lock the email first, then User and EmailAddress rows in that order."""
    with connections[using].cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended('eventyay:email:' || UPPER(%s), 0))",
            [email.strip()],
        )


def is_email_conflict_error(exc: IntegrityError) -> bool:
    if isinstance(exc, EmailOwnershipConflict):
        return True
    cause = exc.__cause__
    return isinstance(cause, UniqueViolation) and cause.diag.constraint_name in (
        'base_user_email_key',
        'unique_verified_email',
    )
