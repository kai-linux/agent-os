from __future__ import annotations

import base64
import json
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from orchestrator import jira_intake as ji


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def read(self):
        if isinstance(self.payload, bytes):
            return self.payload
        return json.dumps(self.payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _settings(**kwargs):
    return ji.JiraSettings(
        base_url="https://example.atlassian.net",
        email=kwargs.get("email", "bot@example.com"),
        token=kwargs.get("token", "test-token-value"),
        auth=kwargs.get("auth", "basic"),
    )


def _opener(responses):
    calls = []

    def open_request(request, timeout):
        calls.append(request)
        method = request.get_method()
        path = request.full_url.split("example.atlassian.net", 1)[-1]
        key = (method, path.split("?", 1)[0])
        for candidate, payload in responses:
            if candidate == key:
                return FakeResponse(payload)
        raise AssertionError(f"unexpected request: {method} {path}")

    return open_request, calls


def test_search_uses_basic_auth_and_jql():
    opener, calls = _opener([(("GET", "/rest/api/2/search"), {"issues": [{"key": "DEMO-1"}]})])
    client = ji.JiraClient(_settings(), opener=opener)

    issues = client.search('project = DEMO AND status = "Ready"', 5)

    assert issues == [{"key": "DEMO-1"}]
    request = calls[0]
    expected = "Basic " + base64.b64encode(b"bot@example.com:test-token-value").decode()
    assert request.get_header("Authorization") == expected
    assert "jql=" in request.full_url
    assert "maxResults=5" in request.full_url
    assert "test-token-value" not in request.full_url


def test_bearer_auth_does_not_require_email():
    opener, calls = _opener([(("GET", "/rest/api/2/search"), {"issues": []})])
    client = ji.JiraClient(_settings(email="", auth="bearer"), opener=opener)

    client.search("project = DEMO", 1)

    assert calls[0].get_header("Authorization") == "Bearer test-token-value"


def test_transition_matches_target_status_and_posts_once():
    responses = [
        (
            ("GET", "/rest/api/2/issue/DEMO-1"),
            {"fields": {"status": {"name": "Ready"}, "labels": ["agent-os"]}},
        ),
        (
            ("GET", "/rest/api/2/issue/DEMO-1/transitions"),
            {"transitions": [{"id": "31", "to": {"name": "In Progress"}}]},
        ),
        (("POST", "/rest/api/2/issue/DEMO-1/transitions"), {}),
    ]
    opener, calls = _opener(responses)
    client = ji.JiraClient(_settings(), opener=opener)

    assert client.transition("DEMO-1", "In Progress") is True
    posted = [call for call in calls if call.get_method() == "POST"]
    assert len(posted) == 1
    assert json.loads(posted[0].data.decode("utf-8")) == {"transition": {"id": "31"}}


def test_transition_is_a_no_op_when_already_in_target_status():
    opener, calls = _opener(
        [(("GET", "/rest/api/2/issue/DEMO-1"), {"fields": {"status": {"name": "Done"}}})]
    )
    client = ji.JiraClient(_settings(), opener=opener)

    assert client.transition("DEMO-1", "Done") is False
    assert all(call.get_method() != "POST" for call in calls)


def test_transition_reports_available_statuses_without_leaking_the_token():
    responses = [
        (("GET", "/rest/api/2/issue/DEMO-1"), {"fields": {"status": {"name": "Ready"}}}),
        (
            ("GET", "/rest/api/2/issue/DEMO-1/transitions"),
            {"transitions": [{"id": "31", "to": {"name": "In Progress"}}]},
        ),
    ]
    opener, _calls = _opener(responses)
    client = ji.JiraClient(_settings(), opener=opener)

    with pytest.raises(ji.JiraAPIError, match="In Progress"):
        client.transition("DEMO-1", "Blocked")

    try:
        client.transition("DEMO-1", "Blocked")
    except ji.JiraAPIError as exc:
        assert "test-token-value" not in str(exc)


def test_attachment_uses_multipart_and_jira_token_header():
    opener, calls = _opener([(("POST", "/rest/api/2/issue/DEMO-1/attachments"), [{"id": "9"}])])
    client = ji.JiraClient(_settings(), opener=opener)

    client.add_attachment("DEMO-1", "verification.json", b'{"ok":true}')

    request = calls[0]
    assert request.get_header("X-atlassian-token") == "no-check"
    assert request.get_header("Content-type").startswith("multipart/form-data; boundary=")
    assert b'filename="verification.json"' in request.data
    assert b'{"ok":true}' in request.data


def test_http_error_message_does_not_include_token():
    def failing_opener(request, timeout):
        raise urllib.error.HTTPError(request.full_url, 401, "Unauthorized", None, None)

    client = ji.JiraClient(_settings(), opener=failing_opener)

    with pytest.raises(ji.JiraAPIError) as excinfo:
        client.search("project = DEMO", 1)

    message = str(excinfo.value)
    assert "HTTP 401" in message
    assert "test-token-value" not in message
    assert "bot@example.com" not in message
