"""Verify PostgreSQL login state with two disposable user-service replicas."""
from concurrent.futures import ThreadPoolExecutor
import secrets

import httpx


def verify_shared_login(docker, port, api, admin, email, password, threshold):
    registration_path = '/ops/platform/settings/register-config'
    registration = api('GET', registration_path, admin)
    api('PUT', registration_path, admin, data={
        'allowRegister': True, 'needReview': registration['needReview'],
        'trialDays': registration['trialDays'], 'autoApproveDomains': registration['autoApproveDomains'],
        'requireDoubleVerify': True,
    })
    docker('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '120',
           '--force-recreate', '--scale', 'user-service=2', 'user-service')

    def replica_origins():
        addresses = [f'http://127.0.0.1:{port("user-service", 9091, index)}/api/user/auth' for index in (1, 2)]
        assert addresses[0] != addresses[1]
        return addresses

    origins = replica_origins()
    with httpx.Client(trust_env=False, timeout=15) as client:
        def challenge(origin):
            response = client.get(origin + '/captcha')
            response.raise_for_status()
            body = response.json()
            assert body['code'] == 0
            return {'captchaId': body['data']['captchaId'], 'captchaCode': body['data']['debugCode']}

        def post(origin, path, payload):
            response = client.post(origin + path, json=payload)
            body = response.json()
            assert response.is_success or body.get('code') not in (0, None), (path, response.status_code)
            return body

        def login(origin, supplied, captcha):
            return post(origin, '/login', {'account': email, 'password': supplied, **captcha})['code']

        assert login(origins[1], password, challenge(origins[0])) == 0
        shared = challenge(origins[0])
        with ThreadPoolExecutor(max_workers=2) as pool:
            codes = list(pool.map(lambda origin: login(origin, password, shared), origins))
        assert sorted(codes) == [0, 40001], codes

        assert threshold >= 2
        wrong = 'fixture-invalid-' + secrets.token_hex(12)
        for index in range(threshold):
            origin = origins[index % 2]
            assert login(origin, wrong, challenge(origin)) == 40002
        for origin in origins:
            assert login(origin, password, challenge(origin)) == 40301

        first, second = origins
        otp_email = f'coordination-{secrets.token_hex(6)}@example.test'
        otp_password = secrets.token_urlsafe(24) + 'A9'
        verify = post(first, '/register/code', {'email': otp_email, **challenge(second)})
        assert verify['code'] == 0, verify['code']
        assert post(second, '/register/code', {'email': otp_email, **challenge(first)})['code'] == 40002
        registration_request = {
            'companyName': 'Shared verification fixture',
            'contactName': 'Fixture user', 'email': otp_email, 'password': otp_password,
            'phone': '137' + str(secrets.randbelow(100_000_000)).zfill(8), 'verifyCode': verify['data']['debugCode'],
        }
        registered = post(second, '/register', {**registration_request, **challenge(first)})
        assert registered['code'] == 0
        peer_email = f'coordination-peer-{secrets.token_hex(6)}@example.test'
        peer_code = post(second, '/register/code', {'email': peer_email, **challenge(first)})
        assert peer_code['code'] == 0
        peer_request = {
            **registration_request, 'email': peer_email, 'verifyCode': peer_code['data']['debugCode'],
            'phone': '136' + str(secrets.randbelow(100_000_000)).zfill(8), **challenge(second),
        }
        peer = post(first, '/register', peer_request)
        assert peer['code'] == 0
        worker_ids = [(int(result['data']['userId']) >> 12) & 1023 for result in (peer, registered)]
        assert len(set(worker_ids)) == 2 and min(worker_ids) >= 64, worker_ids

        reset_issue = post(first, '/password/reset-code', {'account': otp_email})
        assert reset_issue['code'] == 0, reset_issue['code']
        reset_code = reset_issue['data']['debugCode']
        assert post(second, '/password/reset-code', {'account': otp_email})['code'] == 40002
        new_password = secrets.token_urlsafe(24) + 'B8'
        reset_request = {'account': otp_email, 'code': reset_code, 'newPassword': new_password}
        wrong_code = str((int(reset_code) + 1) % 1_000_000).zfill(6)
        for origin in origins:
            assert post(origin, '/password/reset', {**reset_request, 'code': wrong_code})['code'] == 40002
        assert post(second, '/password/reset', reset_request)['code'] == 0
        assert post(first, '/password/reset', {**reset_request, 'newPassword': otp_password})['code'] == 40002

        security_path = '/ops/platform/security/policy'
        policy = api('GET', security_path, admin)
        policy = {key: policy[key] for key in ('loginFailThreshold', 'loginLockMinutes', 'ipWhitelistEnabled',
                                               'ipWhitelist', 'exportNeedApproval', 'watermarkEnabled',
                                               'sessionTimeoutMinutes')}
        api('PUT', security_path, admin, data={**policy, 'twoFactorRequired': True, 'twoFactorScope': 2})
        docker('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '120',
               '--force-recreate', '--scale', 'user-service=2', 'user-service')
        first, second = replica_origins()
        login_result = post(first, '/login', {
            'account': otp_email, 'password': new_password, **challenge(second),
        })
        assert login_result['code'] == 0, login_result['code']
        verification = login_result['data']
        assert verification['needTwoFactor'] and verification.get('token') is None
        proof = {'challengeId': verification['challengeId'], 'code': verification['debugCode']}
        assert post(second, '/login/2fa/resend', {'challengeId': proof['challengeId']})['code'] == 40002
        confirmed = post(second, '/login/2fa', proof)
        assert confirmed['code'] == 0 and confirmed['data'].get('token')
        assert post(first, '/login/2fa', proof)['code'] == 40002

        login_result = post(first, '/login', {
            'account': otp_email, 'password': new_password, **challenge(second),
        })
        assert login_result['code'] == 0, login_result['code']
        verification = login_result['data']
        race_proof = {'challengeId': verification['challengeId'], 'code': verification['debugCode']}
        with ThreadPoolExecutor(max_workers=2) as pool:
            race = list(pool.map(lambda origin: post(origin, '/login/2fa', race_proof)['code'], (first, second)))
        assert sorted(race) == [0, 40002], race
    return {'user_replicas': 2, 'captcha_issued_and_consumed_on_different_replicas': True,
            'captcha_consumed_once_under_concurrency': True, 'account_locked_across_both_replicas': True,
            'registration_code_cross_replica_with_shared_cooldown': True,
            'distinct_snowflake_workers_in_registered_user_ids': worker_ids,
            'password_reset_cross_replica_with_cooldown_and_single_use': True,
            'two_factor_cross_replica_with_cooldown_and_single_use_under_concurrency': True,
            'distributed_failures_to_lock': threshold}
