from concurrent.futures import Future, ThreadPoolExecutor, wait
from threading import Event
from time import monotonic

import pytest
from allauth.account.internal.flows.email_verification_by_code import EMAIL_VERIFICATION_CODE_SESSION_KEY
from allauth.account.models import EmailAddress, EmailConfirmationHMAC
from django.apps import apps
from django.contrib import messages
from django.core.cache import cache
from django.db import connection, connections, transaction
from django.test import Client, override_settings
from django.urls import reverse
from django_scopes import scope

from eventyay.base.models import User
from eventyay.base.services.user import _account_hash_cache_key, refresh_account_hash_cache
from eventyay.eventyay_common.adapter import CustomAccountAdapter
from eventyay.eventyay_common.services.email import EMAIL_UNAVAILABLE, lock_email
from eventyay.eventyay_common.utils import encode_email


LOCMEM_CACHE = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'account-email-concurrency-tests',
    }
}


def post_email_claim(client: Client, url: str, data: dict[str, str]) -> list[str]:
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '15s'")
        response = client.post(url, data, secure=True)
        assert response.status_code == 302
        return [str(msg) for msg in messages.get_messages(response.wsgi_request) if msg.level == messages.ERROR]
    finally:
        connections.close_all()


def post_email_resend(client: Client, url: str, data: dict[str, str]) -> tuple[str, list[str]]:
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '15s'")
        response = client.post(url, data, secure=True)
        assert response.status_code == 302
        return response.url, [
            str(msg) for msg in messages.get_messages(response.wsgi_request) if msg.level == messages.ERROR
        ]
    finally:
        connections.close_all()


def wait_for_email_lock(
    request: Future[list[str]] | Future[tuple[str, list[str]]] | Future[None],
    expected_waiters: int,
    *,
    lock_type: str = 'advisory',
    blocker_pid: int | None = None,
) -> None:
    deadline = monotonic() + 10
    with connection.cursor() as cursor:
        if blocker_pid is None:
            cursor.execute('SELECT pg_backend_pid()')
            blocker_pid = cursor.fetchone()[0]
        while monotonic() < deadline:
            if wait([request], timeout=0.01).done:
                pytest.fail(f'Request finished without waiting for the email lock (result={request.result()})')
            cursor.execute(
                'SELECT count(*) FROM pg_locks WHERE locktype = %s AND NOT granted AND %s = ANY(pg_blocking_pids(pid))',
                [lock_type, blocker_pid],
            )
            if cursor.fetchone()[0] == expected_waiters:
                return
    pytest.fail(f'Expected {expected_waiters} requests waiting for the email lock')


def save_email_change(user: User, email: str) -> None:
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '15s'")
        user.email = email
        user.save(update_fields=['email'])
    finally:
        connections.close_all()


@pytest.mark.skipif(connection.vendor != 'postgresql', reason='Requires PostgreSQL advisory locks.')
@pytest.mark.django_db(transaction=True, available_apps=[app.name for app in apps.get_app_configs()])
@pytest.mark.parametrize('winner', ['confirm', 'primary'])
def test_confirmation_and_primary_change_cannot_claim_the_same_email(settings, mocker, winner):
    settings.SITE_URL = 'https://testserver'
    settings.SITE_NETLOC = 'testserver'
    mocker.patch('eventyay.base.models.cache.VersionedModel._set_cache_version_sync')
    email = 'pending@example.com'
    confirmer = User.objects.create_user(email='confirm@example.com')
    changer = User.objects.create_user(email='change@example.com')
    EmailAddress.objects.create(user=confirmer, email=confirmer.email, primary=True, verified=True)
    # Allauth allows an unverified primary change only if the account has no verified address.
    EmailAddress.objects.create(user=changer, email=changer.email, primary=True, verified=False)
    pending = EmailAddress.objects.create(user=confirmer, email=email)
    EmailAddress.objects.create(user=changer, email=email)

    confirm_client, primary_client = Client(), Client()
    confirm_client.force_login(confirmer)
    primary_client.force_login(changer)
    confirm = (confirm_client, reverse('account_confirm_email', args=[EmailConfirmationHMAC(pending).key]), {})
    primary = (primary_client, reverse('eventyay_common:account.email'), {'email': email, 'action_primary': ''})
    first, second = (confirm, primary) if winner == 'confirm' else (primary, confirm)

    # Queue both requests behind our lock in a known order, then let PostgreSQL serialize their writes.
    with ThreadPoolExecutor(max_workers=2) as executor:
        with transaction.atomic():
            lock_email(email)
            winning_request = executor.submit(post_email_claim, *first)
            wait_for_email_lock(winning_request, 1)
            losing_request = executor.submit(post_email_claim, *second)
            wait_for_email_lock(losing_request, 2)
        assert winning_request.result(timeout=10) == []
        assert losing_request.result(timeout=10) == [str(EMAIL_UNAVAILABLE)]

    confirmer.refresh_from_db()
    changer.refresh_from_db()
    pending.refresh_from_db()
    assert pending.verified == (winner == 'confirm')
    assert confirmer.email == confirmer.emailaddress_set.get(primary=True).email == 'confirm@example.com'
    expected = email if winner == 'primary' else 'change@example.com'
    assert changer.email == changer.emailaddress_set.get(primary=True).email == expected
    assert not changer.emailaddress_set.filter(verified=True).exists()


@pytest.mark.skipif(connection.vendor != 'postgresql', reason='Requires PostgreSQL row locks.')
@pytest.mark.django_db(transaction=True, available_apps=[app.name for app in apps.get_app_configs()])
@pytest.mark.parametrize('promote', [False, True])
@override_settings(CACHES=LOCMEM_CACHE)
def test_overlapping_email_changes_do_not_leave_intermediate_cached(mocker, event, promote):
    mocker.patch('eventyay.base.models.cache.VersionedModel._set_cache_version_sync')
    cache.clear()
    email_a, email_b, email_c = 'a@example.com', 'b@example.com', 'c@example.com'
    key_a = _account_hash_cache_key(encode_email(email_a))
    key_b = _account_hash_cache_key(encode_email(email_b))
    key_c = _account_hash_cache_key(encode_email(email_c))

    with scope(event=event):
        user = User.objects.create_user(email=email_a, event=event if promote else None)
        writer_c = User.objects.get(pk=user.pk)
    assert (cache.get(key_a) is None) == promote

    with ThreadPoolExecutor(max_workers=1) as executor:
        with transaction.atomic():
            user.email = email_b
            user.event = None
            user.save(update_fields=['event', 'email'] if promote else ['email'])
            second_write = executor.submit(save_email_change, writer_c, email_c)
            wait_for_email_lock(second_write, 1, lock_type='transactionid')
            # Model the first refresh winning the race to publish B before C commits.
            refresh_account_hash_cache(email_b)
        second_write.result(timeout=10)

    user.refresh_from_db()
    assert user.email == email_c
    assert cache.get(key_a) is None
    assert cache.get(key_b) is None
    assert cache.get(key_c) == {'email': email_c, 'wikimedia_username': ''}


@pytest.mark.skipif(connection.vendor != 'postgresql', reason='Requires PostgreSQL advisory locks.')
@pytest.mark.django_db(transaction=True, available_apps=[app.name for app in apps.get_app_configs()])
@pytest.mark.parametrize('mode', ['link', 'code'])
def test_resend_waits_for_email_lock_and_rejects_claimed_address(settings, mocker, mailoutbox, mode):
    settings.SITE_URL = 'https://testserver'
    settings.SITE_NETLOC = 'testserver'
    settings.ACCOUNT_EMAIL_VERIFICATION_BY_CODE_ENABLED = mode == 'code'
    mocker.patch('eventyay.base.models.cache.VersionedModel._set_cache_version_sync')
    email = 'pending@example.com'
    owner = User.objects.create_user(email='owner@example.com')
    requester = User.objects.create_user(email='requester@example.com')
    # Code mode cannot use ConfirmEmailView, so claim via unverified primary change there.
    EmailAddress.objects.create(user=owner, email=owner.email, primary=True, verified=mode == 'link')
    EmailAddress.objects.create(user=requester, email=requester.email, primary=True, verified=True)
    owner_pending = EmailAddress.objects.create(user=owner, email=email)
    requester_pending = EmailAddress.objects.create(user=requester, email=email)

    claim_client, resend_client = Client(), Client()
    claim_client.force_login(owner)
    resend_client.force_login(requester)
    email_url = reverse('eventyay_common:account.email')
    if mode == 'link':
        confirm_url = reverse('account_confirm_email', args=[EmailConfirmationHMAC(owner_pending).key])
        claim_args = (claim_client, confirm_url, {})
    else:
        claim_args = (claim_client, email_url, {'email': email, 'action_primary': ''})

    with ThreadPoolExecutor(max_workers=2) as executor:
        with transaction.atomic():
            lock_email(email)
            claim_request = executor.submit(post_email_claim, *claim_args)
            wait_for_email_lock(claim_request, 1)
            resend_request = executor.submit(
                post_email_resend, resend_client, email_url, {'email': email, 'action_send': ''}
            )
            wait_for_email_lock(resend_request, 2)
        assert claim_request.result(timeout=10) == []
        redirect_url, resend_errors = resend_request.result(timeout=10)

    assert redirect_url == email_url
    assert resend_errors == [str(EMAIL_UNAVAILABLE)]
    assert not mailoutbox
    assert EMAIL_VERIFICATION_CODE_SESSION_KEY not in resend_client.session
    owner.refresh_from_db()
    owner_pending.refresh_from_db()
    requester_pending.refresh_from_db()
    if mode == 'link':
        assert owner_pending.verified
    else:
        assert owner.email == email
    assert not requester_pending.verified


@pytest.mark.skipif(connection.vendor != 'postgresql', reason='Requires PostgreSQL advisory locks.')
@pytest.mark.django_db(transaction=True, available_apps=[app.name for app in apps.get_app_configs()])
@pytest.mark.parametrize('mode', ['link', 'code'])
def test_resend_holds_email_lock_until_confirmation_mail_completes(settings, mocker, mailoutbox, mode):
    settings.SITE_URL = 'https://testserver'
    settings.SITE_NETLOC = 'testserver'
    settings.ACCOUNT_EMAIL_VERIFICATION_BY_CODE_ENABLED = mode == 'code'
    mocker.patch('eventyay.base.models.cache.VersionedModel._set_cache_version_sync')
    email = f'resend-in-flight-{mode}@example.com'
    owner = User.objects.create_user(email='owner@example.com')
    requester = User.objects.create_user(email='requester@example.com')
    # Code mode cannot use ConfirmEmailView, so claim via unverified primary change there.
    EmailAddress.objects.create(user=owner, email=owner.email, primary=True, verified=mode == 'link')
    EmailAddress.objects.create(user=requester, email=requester.email, primary=True, verified=True)
    owner_pending = EmailAddress.objects.create(user=owner, email=email)
    EmailAddress.objects.create(user=requester, email=email)

    in_send = Event()
    allow_send = Event()
    resend_pid: list[int] = []
    send_confirmation_mail = CustomAccountAdapter.send_confirmation_mail

    def paused_send_confirmation_mail(adapter, request, emailconfirmation, signup):
        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_backend_pid()')
            resend_pid.append(cursor.fetchone()[0])
        in_send.set()
        assert allow_send.wait(timeout=10)
        return send_confirmation_mail(adapter, request, emailconfirmation, signup)

    mocker.patch.object(CustomAccountAdapter, 'send_confirmation_mail', paused_send_confirmation_mail)

    claim_client, resend_client = Client(), Client()
    claim_client.force_login(owner)
    resend_client.force_login(requester)
    email_url = reverse('eventyay_common:account.email')
    if mode == 'link':
        confirm_url = reverse('account_confirm_email', args=[EmailConfirmationHMAC(owner_pending).key])
        claim_args = (claim_client, confirm_url, {})
    else:
        claim_args = (claim_client, email_url, {'email': email, 'action_primary': ''})
    expected_redirect = reverse('account_email_verification_sent') if mode == 'code' else email_url

    with ThreadPoolExecutor(max_workers=2) as executor:
        resend_request = executor.submit(
            post_email_resend, resend_client, email_url, {'email': email, 'action_send': ''}
        )
        try:
            assert in_send.wait(timeout=10)
            claim_request = executor.submit(post_email_claim, *claim_args)
            wait_for_email_lock(claim_request, 1, blocker_pid=resend_pid[0])
        finally:
            allow_send.set()
        redirect_url, resend_errors = resend_request.result(timeout=10)
        assert claim_request.result(timeout=10) == []

    assert redirect_url == expected_redirect
    assert resend_errors == []
    assert [mail.to for mail in mailoutbox] == [[email]]
    owner.refresh_from_db()
    owner_pending.refresh_from_db()
    if mode == 'link':
        assert owner_pending.verified
    else:
        assert owner.email == email


@pytest.mark.parametrize('mode', ['link', 'code'])
def test_resend_preserves_mode_redirects_and_rate_limits(client, user, mailoutbox, mode):
    email = 'pending@example.com'
    EmailAddress.objects.create(user=user, email=email)
    email_url = reverse('eventyay_common:account.email')
    expected_redirect = reverse('account_email_verification_sent') if mode == 'code' else email_url

    with override_settings(
        CACHES=LOCMEM_CACHE,
        SITE_URL='https://testserver',
        SITE_NETLOC='testserver',
        ACCOUNT_EMAIL_VERIFICATION_BY_CODE_ENABLED=mode == 'code',
    ):
        cache.clear()
        client.force_login(user)
        first = client.post(email_url, {'email': email, 'action_send': ''}, secure=True)
        assert first.status_code == 302
        assert first.url == expected_redirect
        assert [mail.to for mail in mailoutbox] == [[email]]
        first_messages = list(messages.get_messages(first.wsgi_request))
        assert len(first_messages) == 1

        second = client.post(email_url, {'email': email, 'action_send': ''}, secure=True)
        if mode == 'code':
            assert second.status_code == 429
        else:
            assert second.status_code == 302
            assert second.url == email_url
            assert list(messages.get_messages(second.wsgi_request)) == first_messages
        assert [mail.to for mail in mailoutbox] == [[email]]
