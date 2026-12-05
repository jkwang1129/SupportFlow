"""Verify PostgreSQL login state with two disposable user-service replicas."""
from concurrent.futures import ThreadPoolExecutor
import secrets

import httpx


def verify_shared_login(docker, port, email, password, threshold):
    docker('up', '-d', '--no-deps', '--no-build', '--wait', '--wait-timeout', '120',
           '--scale', 'user-service=2', 'user-service')
    origins = [f'http://127.0.0.1:{port("user-service", 9091, index)}/api/user/auth' for index in (1, 2)]
    assert origins[0] != origins[1]
    with httpx.Client(trust_env=False, timeout=15) as client:
        def challenge(origin):
            response = client.get(origin + '/captcha')
            response.raise_for_status()
            body = response.json()
            assert body['code'] == 0
            return {'captchaId': body['data']['captchaId'], 'captchaCode': body['data']['debugCode']}

        def login(origin, supplied, captcha):
            response = client.post(origin + '/login', json={
                'account': email, 'password': supplied, **captcha,
            })
            return response.json()['code']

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
    return {'user_replicas': 2, 'captcha_issued_and_consumed_on_different_replicas': True,
            'captcha_consumed_once_under_concurrency': True, 'account_locked_across_both_replicas': True,
            'distributed_failures_to_lock': threshold}
