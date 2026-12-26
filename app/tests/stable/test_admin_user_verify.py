import json
import time
from concurrent.futures import ThreadPoolExecutor
from threading import get_ident

import pytest
from allauth.account.models import EmailAddress
from django.apps import apps
from django.contrib import messages
from django.db import IntegrityError, connection, connections, transaction
from django.test import Client
from django.urls import reverse

from eventyay.base.models import User
from eventyay.base.models.auth import StaffSession
from eventyay.control.views import users as users_views
from eventyay.eventyay_common.services.email import EMAIL_UNAVAILABLE, lock_email
from tests.stable.test_account_email_concurrency import wait_for_email_lock


pytestmark = pytest.mark.django_db


def make_admin_client(client: Client) -> Client:
    admin = User.objects.create_user('admin@example.com', 'admin', is_staff=True)
    client.force_login(admin)
    session = client.session
    session['eventyay_auth_login_time'] = int(time.time())
    session.save()
    StaffSession.objects.create(user=admin, date_start=admin.date_joined, session_key=session.session_key)
    return client


@pytest.fixture
def admin_client(client: Client) -> Client:
    return make_admin_client(client)


def post_toggle_verified(client: Client, user_id: int, *, xhr: bool = True):
    extra = {'HTTP_X_REQUESTED_WITH': 'XMLHttpRequest'} if xhr else {}
    return client.post(
        reverse('eventyay_admin:admin.users'),
        {'action': 'toggle_verified', 'user_id': user_id},
        **extra,
    )


def error_messages(response) -> list[str]:
    return [str(msg) for msg in messages.get_messages(response.wsgi_request) if msg.level == messages.ERROR]


@pytest.mark.parametrize('xhr', [True, False])
def test_toggle_verified_blocks_claim_matching_other_users_primary_email_case_insensitively(admin_client, xhr):
    User.objects.create_user('Shared@Example.com', 'owner')
    target = User.objects.create_user('target@example.com', 'target')
    primary = EmailAddress.objects.create(
        user=target, email='shared@example.com', primary=True, verified=False
    )

    response = post_toggle_verified(admin_client, target.pk, xhr=xhr)

    primary.refresh_from_db()
    assert not primary.verified
    assert not target.all_logentries.filter(action_type='eventyay.user.settings.changed').exists()
    if xhr:
        assert response.status_code == 400
        assert json.loads(response.content) == {'status': 'error', 'message': str(EMAIL_UNAVAILABLE)}
    else:
        assert response.status_code == 302
        assert response.url == reverse('eventyay_admin:admin.users')
        assert error_messages(response) == [str(EMAIL_UNAVAILABLE)]


def test_toggle_verified_blocks_claim_matching_other_users_verified_secondary_email(admin_client):
    owner = User.objects.create_user('owner@example.com', 'owner')
    EmailAddress.objects.create(user=owner, email='Shared@Example.com', primary=False, verified=True)
    target = User.objects.create_user('target@example.com', 'target')
    primary = EmailAddress.objects.create(
        user=target, email='shared@example.com', primary=True, verified=False
    )

    response = post_toggle_verified(admin_client, target.pk)

    primary.refresh_from_db()
    assert not primary.verified
    assert response.status_code == 400
    assert json.loads(response.content) == {'status': 'error', 'message': str(EMAIL_UNAVAILABLE)}
    assert not target.all_logentries.filter(action_type='eventyay.user.settings.changed').exists()


@pytest.mark.parametrize('has_non_primary_row', [False, True])
def test_toggle_verified_missing_primary_blocks_conflict_without_creating_or_promoting(
    admin_client, has_non_primary_row
):
    owner = User.objects.create_user('claimed-owner@example.com', 'owner')
    User.objects.filter(pk=owner.pk).update(email='Claimed@Example.com')
    target = User.objects.create_user('target@example.com', 'target')
    User.objects.filter(pk=target.pk).update(email='claimed@example.com')
    if has_non_primary_row:
        EmailAddress.objects.create(user=target, email='CLAIMED@example.com', primary=False, verified=False)

    response = post_toggle_verified(admin_client, target.pk)

    assert response.status_code == 400
    assert json.loads(response.content) == {'status': 'error', 'message': str(EMAIL_UNAVAILABLE)}
    assert not EmailAddress.objects.filter(user=target, primary=True).exists()
    assert not EmailAddress.objects.filter(user=target, verified=True).exists()
    assert EmailAddress.objects.filter(user=target).count() == (1 if has_non_primary_row else 0)
    assert not target.all_logentries.filter(action_type='eventyay.user.settings.changed').exists()


def test_toggle_verified_missing_primary_allows_unverifying_existing_verified_conflict(admin_client):
    owner = User.objects.create_user('claimed-owner@example.com', 'owner')
    User.objects.filter(pk=owner.pk).update(email='Claimed@Example.com')
    target = User.objects.create_user('target@example.com', 'target')
    User.objects.filter(pk=target.pk).update(email='claimed@example.com')
    existing = EmailAddress.objects.create(user=target, email='CLAIMED@example.com', primary=False, verified=True)

    response = post_toggle_verified(admin_client, target.pk)

    existing.refresh_from_db()
    assert response.status_code == 200
    assert json.loads(response.content) == {'status': 'ok', 'is_verified': False}
    assert existing.primary
    assert not existing.verified
    log = target.all_logentries.get(action_type='eventyay.user.settings.changed')
    assert log.parsed_data == {'email_verified': False}


@pytest.mark.parametrize('xhr', [True, False])
def test_toggle_verified_allows_unverifying_existing_conflict(admin_client, xhr):
    User.objects.create_user('Shared@Example.com', 'owner')
    target = User.objects.create_user('target@example.com', 'target')
    primary = EmailAddress.objects.create(
        user=target, email='shared@example.com', primary=True, verified=True
    )

    response = post_toggle_verified(admin_client, target.pk, xhr=xhr)

    primary.refresh_from_db()
    assert not primary.verified
    log = target.all_logentries.get(action_type='eventyay.user.settings.changed')
    assert log.parsed_data == {'email_verified': False}
    if xhr:
        assert response.status_code == 200
        assert json.loads(response.content) == {'status': 'ok', 'is_verified': False}
    else:
        assert response.status_code == 302
        assert response.url == reverse('eventyay_admin:admin.users')
        successes = [str(m) for m in messages.get_messages(response.wsgi_request) if m.level == messages.SUCCESS]
        assert any('unverified' in msg for msg in successes)


def test_toggle_verified_verifies_unclaimed_missing_primary_and_logs(admin_client):
    target = User.objects.create_user('fresh@example.com', 'target')

    response = post_toggle_verified(admin_client, target.pk)

    primary = EmailAddress.objects.get(user=target, primary=True)
    assert response.status_code == 200
    assert json.loads(response.content) == {'status': 'ok', 'is_verified': True}
    assert primary.email == 'fresh@example.com'
    assert primary.verified
    log = target.all_logentries.get(action_type='eventyay.user.settings.changed')
    assert log.parsed_data == {'email_verified': True}


@pytest.mark.django_db(transaction=True, available_apps=[app.name for app in apps.get_app_configs()])
def test_toggle_verified_releases_stale_lock_and_relocks_the_new_primary(settings, monkeypatch):
    settings.SITE_URL = 'https://testserver'
    settings.SITE_NETLOC = 'testserver'
    admin_client = make_admin_client(Client())
    target = User.objects.create_user('target@example.com', 'target')
    old_email, new_email = 'straße@example.com', 'strasse@example.com'
    primary = EmailAddress.objects.create(user=target, email=old_email, primary=True)

    def change_primary_email():
        try:
            EmailAddress.objects.filter(pk=primary.pk).update(email=new_email)
        finally:
            connections.close_all()

    locked_emails = []

    def change_before_first_lock(email):
        if not locked_emails:
            with ThreadPoolExecutor(max_workers=1) as executor:
                executor.submit(change_primary_email).result(timeout=10)
        locked_emails.append(email)
        lock_email(email)

    monkeypatch.setattr(users_views, 'lock_email', change_before_first_lock)

    with transaction.atomic():
        response = post_toggle_verified(admin_client, target.pk)
        with connection.cursor() as cursor:
            cursor.execute("SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND pid = pg_backend_pid()")
            assert cursor.fetchone()[0] == 1

    primary.refresh_from_db()
    assert locked_emails == [old_email, new_email]
    assert response.status_code == 200
    assert primary.verified


@pytest.mark.django_db(transaction=True, available_apps=[app.name for app in apps.get_app_configs()])
def test_toggle_verified_uses_primary_created_concurrently_by_resend(settings, monkeypatch):
    settings.SITE_URL = 'https://testserver'
    settings.SITE_NETLOC = 'testserver'
    admin_client = make_admin_client(Client())
    target = User.objects.create_user('target@example.com', 'target')
    request_thread = get_ident()
    resend_address_ids = []
    original_save = EmailAddress.save

    def prepare_address_for_resend():
        try:
            with transaction.atomic():
                return users_views.UserListView()._get_or_create_primary_email(target).pk
        finally:
            connections.close_all()

    def save_after_resend(address, *args, **kwargs):
        if address.pk is None and get_ident() == request_thread:
            with ThreadPoolExecutor(max_workers=1) as executor:
                resend_address_ids.append(executor.submit(prepare_address_for_resend).result(timeout=10))
        return original_save(address, *args, **kwargs)

    monkeypatch.setattr(EmailAddress, 'save', save_after_resend)
    response = post_toggle_verified(admin_client, target.pk)

    assert response.status_code == 200
    assert response.json() == {'status': 'ok', 'is_verified': True}
    primary_email = EmailAddress.objects.get(user=target, primary=True)
    assert resend_address_ids == [primary_email.pk]
    assert primary_email.verified


@pytest.mark.skipif(connection.vendor != 'postgresql', reason='Requires PostgreSQL unique_verified_email constraint.')
def test_toggle_verified_handles_db_unique_verified_email_conflict(admin_client, monkeypatch):
    owner = User.objects.create_user('owner@example.com', 'owner')
    target = User.objects.create_user('race@example.com', 'target')
    EmailAddress.objects.create(user=owner, email='race@example.com', primary=True, verified=True)

    monkeypatch.setattr(users_views, 'is_email_claimed_elsewhere', lambda email, user_id: False)

    response = post_toggle_verified(admin_client, target.pk)

    assert response.status_code == 400
    assert json.loads(response.content) == {'status': 'error', 'message': str(EMAIL_UNAVAILABLE)}
    assert not EmailAddress.objects.filter(user=target).exists()
    assert not target.all_logentries.filter(action_type='eventyay.user.settings.changed').exists()


@pytest.mark.parametrize('has_primary', [True, False])
def test_toggle_verified_reraises_unrelated_integrity_error(admin_client, monkeypatch, has_primary):
    target = User.objects.create_user('target@example.com', 'target')
    if has_primary:
        EmailAddress.objects.create(user=target, email=target.email, primary=True, verified=False)

    def raise_unrelated(self, *args, **kwargs):
        raise IntegrityError('unrelated constraint failure')

    monkeypatch.setattr(EmailAddress, 'save', raise_unrelated)

    with pytest.raises(IntegrityError, match='unrelated constraint failure'):
        post_toggle_verified(admin_client, target.pk)


@pytest.mark.skipif(connection.vendor != 'postgresql', reason='Requires PostgreSQL advisory locks.')
@pytest.mark.django_db(transaction=True, available_apps=[app.name for app in apps.get_app_configs()])
@pytest.mark.parametrize('winner', ['primary', 'toggle'])
def test_toggle_verified_and_primary_claim_are_serialized_by_email_lock(settings, mocker, winner):
    settings.SITE_URL = 'https://testserver'
    settings.SITE_NETLOC = 'testserver'
    mocker.patch('eventyay.base.models.cache.VersionedModel._set_cache_version_sync')

    email = 'contested@example.com'
    admin_client = make_admin_client(Client())
    target = User.objects.create_user('target@example.com', 'target')
    target_primary = EmailAddress.objects.create(user=target, email=email, primary=True, verified=False)

    claimer = User.objects.create_user('claimer@example.com', 'claimer')
    EmailAddress.objects.create(user=claimer, email=claimer.email, primary=True, verified=False)
    EmailAddress.objects.create(user=claimer, email=email, primary=False, verified=False)
    claimer_client = Client()
    claimer_client.force_login(claimer)

    def claim_primary():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '15s'")
            response = claimer_client.post(
                reverse('eventyay_common:account.email'),
                {'email': email, 'action_primary': ''},
                secure=True,
            )
            return response.status_code, error_messages(response)
        finally:
            connections.close_all()

    def toggle():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SET lock_timeout = '15s'")
            response = post_toggle_verified(admin_client, target.pk)
            return response.status_code, json.loads(response.content)
        finally:
            connections.close_all()

    first, second = (claim_primary, toggle) if winner == 'primary' else (toggle, claim_primary)
    with ThreadPoolExecutor(max_workers=2) as executor:
        with transaction.atomic():
            lock_email(email)
            first_future = executor.submit(first)
            wait_for_email_lock(first_future, 1)
            second_future = executor.submit(second)
            wait_for_email_lock(second_future, 2)

        if winner == 'primary':
            assert first_future.result(timeout=10) == (302, [])
            assert second_future.result(timeout=10) == (
                400,
                {'status': 'error', 'message': str(EMAIL_UNAVAILABLE)},
            )
        else:
            assert first_future.result(timeout=10) == (200, {'status': 'ok', 'is_verified': True})
            assert second_future.result(timeout=10) == (302, [str(EMAIL_UNAVAILABLE)])

    claimer.refresh_from_db()
    target_primary.refresh_from_db()
    assert claimer.email == (email if winner == 'primary' else 'claimer@example.com')
    assert target_primary.verified == (winner == 'toggle')
    assert (
        target.all_logentries.filter(action_type='eventyay.user.settings.changed').exists()
        == (winner == 'toggle')
    )
