import pytest
from allauth.account.models import EmailAddress
from django.contrib.auth import SESSION_KEY
from django.db import connection
from django.test import override_settings
from django.urls import reverse
from django_scopes import scope

from eventyay.base.models import User
from eventyay.eventyay_common.services.email import is_email_claimed_elsewhere


pytestmark = pytest.mark.django_db

WHITESPACE_VARIANTS = [
    pytest.param('  Owner@Example.com  ', id='ascii-spaces'),
    pytest.param('\towner@example.com\n', id='tabs-and-newlines'),
    pytest.param('\u00a0Owner@Example.com\u3000', id='unicode-whitespace'),
]


@pytest.mark.parametrize('stored_email', WHITESPACE_VARIANTS)
@pytest.mark.parametrize('submitted_email', ['owner@example.com', ' OWNER@EXAMPLE.COM ', '\u00a0owner@example.com\t'])
def test_user_email_matches_surrounding_whitespace(stored_email, submitted_email):
    owner = User.objects.create_user(email='owner@example.com')
    User.objects.filter(pk=owner.pk).update(email=stored_email)

    assert is_email_claimed_elsewhere(submitted_email, None)
    assert not is_email_claimed_elsewhere(submitted_email, owner.pk)
    assert not is_email_claimed_elsewhere('ow ner@example.com', None)


@pytest.mark.parametrize('stored_email', WHITESPACE_VARIANTS)
@pytest.mark.parametrize('submitted_email', ['owner@example.com', ' OWNER@EXAMPLE.COM ', '\u00a0owner@example.com\t'])
def test_verified_email_address_matches_surrounding_whitespace(stored_email, submitted_email):
    owner = User.objects.create_user(email='primary@example.com')
    address = EmailAddress.objects.create(user=owner, email='owner@example.com', verified=True)
    EmailAddress.objects.filter(pk=address.pk).update(email=stored_email)

    assert is_email_claimed_elsewhere(submitted_email, None)
    assert not is_email_claimed_elsewhere(submitted_email, owner.pk)
    assert not is_email_claimed_elsewhere('ow ner@example.com', None)


@pytest.mark.parametrize('stored_email', WHITESPACE_VARIANTS)
def test_unverified_secondary_with_whitespace_is_not_claimed(stored_email):
    owner = User.objects.create_user(email='primary@example.com')
    address = EmailAddress.objects.create(user=owner, email='owner@example.com', verified=False)
    EmailAddress.objects.filter(pk=address.pk).update(email=stored_email)

    assert not is_email_claimed_elsewhere('owner@example.com', None)
    assert not is_email_claimed_elsewhere('  OWNER@example.com  ', None)


def test_event_scoped_user_with_whitespace_email_remains_claimed(event):
    with scope(event=event):
        event_user = User.objects.create_user(email='scoped@example.com', event=event)
        User.objects.filter(pk=event_user.pk).update(email='\u00a0Scoped@Example.com ')

    assert is_email_claimed_elsewhere('scoped@example.com', None)
    assert not is_email_claimed_elsewhere('scoped@example.com', event_user.pk)


def email_lock_key(email: str) -> int:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT hashtextextended('eventyay:email:' || UPPER(%s), 0)",
            [email.strip()],
        )
        return cursor.fetchone()[0]


@pytest.mark.skipif(connection.vendor != 'postgresql', reason='Requires PostgreSQL lock hash function.')
@pytest.mark.parametrize(
    'stored_email,candidate_email',
    [
        ('  owner@example.com  ', 'OWNER@example.com'),
        ('\u00a0Owner@Example.com\u3000', '\towner@example.com\n'),
        ('  straße@example.com  ', 'STRASSE@example.com'),
        ('  ς@example.com  ', 'Σ@example.com'),
    ],
)
def test_claim_check_matches_lock_email_equivalence(stored_email, candidate_email):
    owner = User.objects.create_user(email='lock-check@example.com')
    User.objects.filter(pk=owner.pk).update(email=stored_email)

    same_lock = email_lock_key(stored_email) == email_lock_key(candidate_email)
    assert is_email_claimed_elsewhere(candidate_email, None) == same_lock


@pytest.mark.parametrize('source', ['user', 'verified_secondary'])
@override_settings(SITE_URL='https://testserver', SITE_NETLOC='testserver')
def test_signup_preserves_anti_enumeration_for_whitespace_padded_claim(client, mocker, source):
    email = f'padded-claim-{source}@example.com'
    owner = User.objects.create_user(email='owner@example.com' if source == 'verified_secondary' else email)
    if source == 'user':
        User.objects.filter(pk=owner.pk).update(email=f'  {email.upper()}  ')
    else:
        address = EmailAddress.objects.create(user=owner, email=email, verified=True)
        EmailAddress.objects.filter(pk=address.pk).update(email=f'\u00a0{email.upper()}\t')

    notify = mocker.patch('eventyay.eventyay_common.adapter.CustomAccountAdapter.send_account_already_exists_mail')
    password = 'different-password-776!'
    response = client.post(
        reverse('account_signup'),
        {'email': f'  {email}  ', 'password1': password, 'password2': password},
        secure=True,
    )

    assert response.url == reverse('account_email_verification_sent')
    notify.assert_called_once_with(email)
    assert SESSION_KEY not in client.session
    assert User.objects.exclude(pk=owner.pk).count() == 0


@override_settings(SITE_URL='https://testserver', SITE_NETLOC='testserver')
def test_signup_still_claims_whitespace_padded_pending_secondary(client, mailoutbox):
    email = 'padded-pending-secondary@example.com'
    other = User.objects.create_user(email='other@example.com')
    pending = EmailAddress.objects.create(user=other, email=email, primary=False, verified=False)
    EmailAddress.objects.filter(pk=pending.pk).update(email=f'  {email.upper()}  ')

    password = 'unique-password-776!'
    response = client.post(
        reverse('account_signup'),
        {'email': f'  {email}  ', 'password1': password, 'password2': password},
        secure=True,
    )

    assert response.url == reverse('account_email_verification_sent')
    assert SESSION_KEY not in client.session
    new_user = User.objects.get(email=email)
    assert new_user.pk != other.pk
    primary = new_user.emailaddress_set.get(email=email, primary=True)
    assert not primary.verified
    assert len(mailoutbox) == 1
