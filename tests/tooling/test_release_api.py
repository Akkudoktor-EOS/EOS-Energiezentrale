"""The GitHub client repeats reads after transient errors, but never a write."""
from email.message import Message
import io
import json
from urllib.error import HTTPError, URLError

import pytest

from tools import release


class Response(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def error(code, **headers):
    message = Message()
    for key, value in headers.items():
        message[key.replace('_', '-')] = value
    return HTTPError('https://api.github.com/x', code, 'error', message, io.BytesIO(b'{}'))


def client(*outcomes):
    github = release.GitHub('owner/repo', 'token')
    calls, delays = [], []
    pending = list(outcomes)

    def open_(request, timeout):
        calls.append(request.get_method())
        outcome = pending.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return Response(json.dumps(outcome).encode())
    github.opener.open = open_
    github.sleep = delays.append
    return github, calls, delays


@pytest.mark.parametrize('failure', [error(502), error(503), error(429, Retry_After='7'),
                                     error(403, X_RateLimit_Remaining='0'), URLError('reset'), TimeoutError()],
                         ids=['bad_gateway', 'unavailable', 'rate_limit', 'primary_limit', 'network', 'timeout'])
def test_a_transient_read_error_is_retried(failure):
    github, calls, delays = client(failure, {'ok': True})
    assert github.request('/releases/latest') == {'ok': True}
    assert calls == ['GET', 'GET']
    assert delays == [7 if isinstance(failure, HTTPError) and failure.code == 429 else 1]


def test_reads_give_up_after_three_attempts():
    github, calls, delays = client(error(500), error(500), error(500))
    with pytest.raises(HTTPError):
        github.request('/releases/latest')
    assert len(calls) == 3 and delays == [1, 2]


def test_a_long_retry_after_is_capped():
    github, _, delays = client(error(503, Retry_After='3600'), {})
    github.request('/releases/latest')
    assert delays == [60]


@pytest.mark.parametrize('failure', [error(401), error(403), error(422)], ids=['auth', 'forbidden', 'invalid'])
def test_permanent_errors_are_not_retried(failure):
    github, calls, delays = client(failure)
    with pytest.raises(HTTPError):
        github.request('/releases/latest')
    assert calls == ['GET'] and delays == []


@pytest.mark.parametrize('failure', [error(502), URLError('reset')], ids=['server', 'network'])
def test_a_write_is_never_repeated(failure):
    # A repeated tag or release creation could act twice; the next run resumes instead.
    github, calls, delays = client(failure, {})
    with pytest.raises(URLError):
        github.request('/git/refs', 'POST', {'ref': 'refs/tags/v1.0.0', 'sha': 'a' * 40})
    assert calls == ['POST'] and delays == []


def test_a_missing_object_is_still_none_without_retry():
    github, calls, _ = client(error(404))
    assert github.request('/git/ref/tags/v9.9.9') is None
    assert calls == ['GET']
