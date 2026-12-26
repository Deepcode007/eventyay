import time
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

from eventyay.base.models import SpeakerProfile, User
from eventyay.base.models.auth import EmailOwnershipConflict, StaffSession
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


def create_user_claim(email: str) -> str:
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '15s'")
        User.objects.create_user(email=email)
        return ''
    except EmailOwnershipConflict as exc:
        return str(exc)
    finally:
        connections.close_all()


@pytest.mark.skipif(connection.vendor != 'postgresql', reason='Requires PostgreSQL advisory locks.')
@pytest.mark.django_db(transaction=True, available_apps=[app.name for app in apps.get_app_configs()])
@pytest.mark.parametrize('winner', ['confirm', 'create_user'])
def test_confirmation_and_create_user_cannot_claim_the_same_email(settings, mocker, winner):
    settings.SITE_URL = 'https://testserver'
    settings.SITE_NETLOC = 'testserver'
    mocker.patch('eventyay.base.models.cache.VersionedModel._set_cache_version_sync')
    email = 'pending-race@example.com'
    confirmer = User.objects.create_user(email='confirm@example.com')
    EmailAddress.objects.create(user=confirmer, email=confirmer.email, primary=True, verified=True)
    pending = EmailAddress.objects.create(user=confirmer, email=email)

    confirm_client = Client()
    confirm_client.force_login(confirmer)
    confirm_url = reverse('account_confirm_email', args=[EmailConfirmationHMAC(pending).key])

    with ThreadPoolExecutor(max_workers=2) as executor:
        with transaction.atomic():
            lock_email(email)
            if winner == 'confirm':
                winning_request = executor.submit(post_email_claim, confirm_client, confirm_url, {})
                wait_for_email_lock(winning_request, 1)
                losing_request = executor.submit(create_user_claim, email)
                wait_for_email_lock(losing_request, 2)
                assert winning_request
            else:
                winning_request = executor.submit(create_user_claim, email)
                wait_for_email_lock(winning_request, 1)
                losing_request = executor.submit(post_email_claim, confirm_client, confirm_url, {})
                wait_for_email_lock(losing_request, 2)
        win_result = winning_request.result(timeout=10)
        lose_result = losing_request.result(timeout=10)

    pending.refresh_from_db()
    if winner == 'confirm':
        assert win_result == []
        assert lose_result == str(EMAIL_UNAVAILABLE)
        assert pending.verified
        assert not User.objects.filter(email=email).exists()
    else:
        assert win_result == ''
        assert lose_result == [str(EMAIL_UNAVAILABLE)]
        assert not pending.verified
        assert User.objects.filter(email=email).exists()


def post_speaker_detail_email(orga_user: User, url: str, email: str) -> str:
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '15s'")
        client = Client()
        client.force_login(orga_user)
        response = client.post(
            url,
            {
                'fullname': 'Speaker',
                'email': email,
                'biography': 'Speaker bio',
                'social_links-TOTAL_FORMS': '0',
                'social_links-INITIAL_FORMS': '0',
                'social_links-MIN_NUM_FORMS': '0',
                'social_links-MAX_NUM_FORMS': '1000',
            },
        )
        return str(response.status_code)
    finally:
        connections.close_all()


@pytest.mark.skipif(connection.vendor != 'postgresql', reason='Requires PostgreSQL advisory locks.')
@pytest.mark.django_db(transaction=True, available_apps=[app.name for app in apps.get_app_configs()])
def test_speaker_detail_locks_email_before_user_row(event, mocker):
    mocker.patch('eventyay.base.models.cache.VersionedModel._set_cache_version_sync')
    email = 'target-speaker@example.com'
    orga = User.objects.create_user(email='orga@example.com')
    team = event.organizer.teams.create(
        name='Orga',
        all_events=True,
        can_change_event_settings=True,
        can_change_submissions=True,
    )
    team.members.add(orga)
    speaker = User.objects.create_user(email='speaker@example.com')
    with scope(event=event):
        profile = SpeakerProfile.objects.create(event=event, user=speaker, display_name='Speaker')
        url = profile.orga_urls.edit

    with ThreadPoolExecutor(max_workers=1) as executor:
        with transaction.atomic():
            lock_email(email)
            request = executor.submit(post_speaker_detail_email, orga, url, email)
            wait_for_email_lock(request, 1, lock_type='advisory')
            # The User row must still be unlocked while SpeakerDetail waits on the advisory lock.
            User.objects.select_for_update(nowait=True).get(pk=speaker.pk)
        assert request.result(timeout=10) == '302'

    speaker.refresh_from_db()
    assert speaker.email == email


def post_admin_user_edit(admin_user: User, url: str, data: dict[str, object]) -> str:
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '15s'")
        client = Client()
        client.force_login(admin_user)
        session = client.session
        session['eventyay_auth_login_time'] = int(time.time())
        session.save()
        StaffSession.objects.create(user=admin_user, date_start=admin_user.date_joined, session_key=session.session_key)
        response = client.post(url, data)
        return str(response.status_code)
    finally:
        connections.close_all()


@pytest.mark.skipif(connection.vendor != 'postgresql', reason='Requires PostgreSQL advisory locks.')
@pytest.mark.django_db(transaction=True, available_apps=[app.name for app in apps.get_app_configs()])
def test_admin_user_edit_deactivation_locks_email_before_user_row(mocker):
    mocker.patch('eventyay.base.models.cache.VersionedModel._set_cache_version_sync')
    admin = User.objects.create_user(
        email='admin-lock@example.com',
        password='admin-password-123!',
        is_administrator=True,
        is_staff=True,
    )
    target = User.objects.create_user(email='old-target@example.com')
    new_email = 'new-target@example.com'
    url = reverse('eventyay_admin:admin.users.edit', kwargs={'id': target.pk})
    data = {
        'fullname': 'Target',
        'locale': target.locale,
        'timezone': target.timezone,
        'email': new_email,
    }

    with ThreadPoolExecutor(max_workers=1) as executor:
        with transaction.atomic():
            lock_email(new_email)
            request = executor.submit(post_admin_user_edit, admin, url, data)
            wait_for_email_lock(request, 1, lock_type='advisory')
            User.objects.select_for_update(nowait=True).get(pk=target.pk)
        assert request.result(timeout=10) == '302'

    target.refresh_from_db()
    assert target.email == new_email
    assert not target.is_active


def post_general_settings(account: User, url: str) -> str:
    try:
        with connection.cursor() as cursor:
            cursor.execute("SET lock_timeout = '5s'")
        client = Client()
        client.force_login(account)
        response = client.post(
            url,
            {
                'fullname': 'Updated Name',
                'locale': account.locale,
                'timezone': account.timezone,
                'default_job_title': '',
                'default_organization': '',
                'default_biography': '',
            },
        )
        return str(response.status_code)
    finally:
        connections.close_all()


@pytest.mark.skipif(connection.vendor != 'postgresql', reason='Requires PostgreSQL advisory locks.')
@pytest.mark.django_db(transaction=True, available_apps=[app.name for app in apps.get_app_configs()])
def test_general_settings_full_save_does_not_wait_on_email_lock(mocker):
    mocker.patch('eventyay.base.models.cache.VersionedModel._set_cache_version_sync')
    account = User.objects.create_user(email='settings-user@example.com', fullname='Original')
    url = reverse('eventyay_common:account.general')

    with ThreadPoolExecutor(max_workers=1) as executor:
        with transaction.atomic():
            lock_email(account.email)
            request = executor.submit(post_general_settings, account, url)
            assert request.result(timeout=10) == '302'

    account.refresh_from_db()
    assert account.fullname == 'Updated Name'
