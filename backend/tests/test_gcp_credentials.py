"""GCP_SA_KEY_JSON: the Gemini client takes its service-account key from the environment,
never from a key file."""

import base64
import json

import pytest

from common import llm
from common.env import service_account_info

KEY = {"type": "service_account", "project_id": "key-project", "client_email": "x@y.iam",
       "private_key": "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in ("GCP_SA_KEY_JSON", "GOOGLE_CLOUD_PROJECT", "GOOGLE_APPLICATION_CREDENTIALS"):
        monkeypatch.delenv(name, raising=False)


def test_unset_is_none():
    assert service_account_info() is None


def test_plain_json(monkeypatch):
    monkeypatch.setenv("GCP_SA_KEY_JSON", json.dumps(KEY))
    assert service_account_info() == KEY


def test_base64_json(monkeypatch):
    monkeypatch.setenv("GCP_SA_KEY_JSON", base64.b64encode(json.dumps(KEY).encode()).decode())
    assert service_account_info() == KEY


@pytest.mark.parametrize("value, message", [
    ("not json at all!", "neither JSON nor base64"),
    ("{broken", "not valid JSON"),
    (json.dumps({"type": "authorized_user"}), "not a service-account key"),
])
def test_bad_values_fail_without_echoing(monkeypatch, value, message):
    monkeypatch.setenv("GCP_SA_KEY_JSON", value)
    with pytest.raises(RuntimeError, match=message) as error:
        service_account_info()
    assert value not in str(error.value)


def test_client_uses_env_key_and_its_project(monkeypatch):
    monkeypatch.setenv("GCP_SA_KEY_JSON", json.dumps(KEY))
    seen = {}

    class FakeCredentials:
        @staticmethod
        def from_service_account_info(info, scopes):
            seen["info"], seen["scopes"] = info, scopes
            return "creds"

    class FakeClient:
        models = None

        def __init__(self, **kwargs):
            seen["client"] = kwargs

    from google.oauth2 import service_account
    monkeypatch.setattr(service_account, "Credentials", FakeCredentials)
    monkeypatch.setattr(llm.genai, "Client", FakeClient)
    monkeypatch.setattr(llm, "_client", None)

    llm.get_client()
    assert seen["info"] == KEY
    assert seen["scopes"] == ["https://www.googleapis.com/auth/cloud-platform"]
    assert seen["client"]["credentials"] == "creds"
    assert seen["client"]["project"] == "key-project"


def test_explicit_project_wins(monkeypatch):
    monkeypatch.setenv("GCP_SA_KEY_JSON", json.dumps(KEY))
    monkeypatch.setenv("GOOGLE_CLOUD_PROJECT", "other-project")
    from google.oauth2 import service_account
    monkeypatch.setattr(service_account.Credentials, "from_service_account_info",
                        staticmethod(lambda info, scopes: "creds"))
    captured = {}

    class FakeClient:
        models = None

        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(llm.genai, "Client", FakeClient)
    monkeypatch.setattr(llm, "_client", None)
    llm.get_client()
    assert captured["project"] == "other-project"


def test_missing_key_fails_clearly(monkeypatch):
    monkeypatch.setattr(llm, "_client", None)
    with pytest.raises(RuntimeError, match="GCP_SA_KEY_JSON is not set"):
        llm.get_client()
