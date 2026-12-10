import importlib
import json
import urllib.error
from unittest.mock import patch

import pytest

fc = importlib.import_module("src.core.firebase_client")


@pytest.fixture(autouse=True)
def _reset_session(tmp_path):
    fc.auth_session.clear()
    fc._AUTH_TOKEN_FILE = str(tmp_path / "auth.json")
    yield
    fc.auth_session.clear()


def _fake_response(payload: dict, status: int = 200):
    class FakeResp:
        def __init__(self):
            self.status = status

        def read(self):
            return json.dumps(payload).encode()

    return FakeResp()


def test_auth_request_success():
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({"idToken": "tok", "localId": "u1"})):
        data = fc._auth_request("signUp", {"returnSecureToken": True})
    assert data["idToken"] == "tok"


def test_sign_in_anonymous(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "_AUTH_TOKEN_FILE", str(tmp_path / "auth.json"))
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({
        "idToken": "tok-anon", "localId": "u-anon", "expiresIn": "3600",
    })):
        uid = fc.firebase_client.sign_in_anonymous()
    assert uid == "u-anon"
    assert fc.auth_session.token == "tok-anon"
    assert fc.firebase_client.get_current_user()["uid"] == "u-anon"


def test_sign_in_email(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "_AUTH_TOKEN_FILE", str(tmp_path / "auth.json"))
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({
        "idToken": "tok-mail", "localId": "u-mail", "email": "a@b.c", "expiresIn": "3600",
    })):
        uid = fc.firebase_client.sign_in_with_email("a@b.c", "secret")
    assert uid == "u-mail"
    assert fc.firebase_client.get_current_user()["email"] == "a@b.c"


def test_sign_in_auth_error_returns_none(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "_AUTH_TOKEN_FILE", str(tmp_path / "auth.json"))

    class FakeHTTPError(Exception):
        code = 400

        def read(self):
            return b'{"error": {"message": "INVALID_PASSWORD"}}'

    with patch.object(fc.urllib.request, "urlopen", side_effect=FakeHTTPError()):
        uid = fc.firebase_client.sign_in_with_email("a@b.c", "wrong")
    assert uid is None
    assert fc.firebase_client.get_current_user() is None


def test_sign_out(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "_AUTH_TOKEN_FILE", str(tmp_path / "auth.json"))
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({
        "idToken": "tok", "localId": "u1", "expiresIn": "3600",
    })):
        fc.firebase_client.sign_in_anonymous()
    fc.firebase_client.sign_out()
    assert fc.auth_session.token is None
    assert fc.firebase_client.get_current_user() is None


def test_sign_in_stores_refresh_token(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "_AUTH_TOKEN_FILE", str(tmp_path / "auth.json"))
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({
        "idToken": "tok", "localId": "u1", "refreshToken": "rt-123", "expiresIn": "3600",
    })):
        fc.firebase_client.sign_in_anonymous()
    assert fc.auth_session.refresh_token == "rt-123"


def test_refresh_session(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "_AUTH_TOKEN_FILE", str(tmp_path / "auth.json"))
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({
        "idToken": "tok", "localId": "u1", "refreshToken": "rt-123", "expiresIn": "3600",
    })):
        fc.firebase_client.sign_in_anonymous()

    # Токен истёк
    fc.auth_session._expires_at = 0

    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({
        "id_token": "new-tok", "user_id": "u1", "expires_in": "3600",
    })):
        uid = fc.firebase_client.refresh_session()
    assert uid == "u1"
    assert fc.auth_session.token == "new-tok"
    assert fc.firebase_client.get_current_user()["uid"] == "u1"


def test_get_current_user_when_token_expired(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "_AUTH_TOKEN_FILE", str(tmp_path / "auth.json"))
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({
        "idToken": "tok", "localId": "u1", "refreshToken": "rt-123", "expiresIn": "3600",
    })):
        fc.firebase_client.sign_in_anonymous()
    fc.auth_session._expires_at = 0
    assert fc.firebase_client.get_current_user()["uid"] == "u1"


def test_request_attaches_bearer_token(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "_AUTH_TOKEN_FILE", str(tmp_path / "auth.json"))
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({
        "idToken": "tok", "localId": "u1", "expiresIn": "3600",
    })):
        fc.firebase_client.sign_in_anonymous()

    captured = {}

    def fake_urlopen(req, timeout=10):
        captured["headers"] = dict(req.headers)
        return _fake_response([{"id": 1, "title": "T"}])

    with patch.object(fc.urllib.request, "urlopen", side_effect=fake_urlopen):
        fc._get("/books")
    assert captured["headers"].get("Authorization") == "Bearer tok"


def test_get_favorites(monkeypatch):
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({"favorites": [1, 2]})):
        assert fc.firebase_client.get_favorites() == ["1", "2"]


def test_request_retries_with_refreshed_session_on_401(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "_AUTH_TOKEN_FILE", str(tmp_path / "auth.json"))
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({
        "idToken": "tok", "localId": "u1", "refreshToken": "rt-123", "expiresIn": "3600",
    })):
        fc.firebase_client.sign_in_anonymous()

    class FakeHTTPError(urllib.error.HTTPError):
        def __init__(self, url):
            super().__init__(url, 401, "expired", {}, None)

    tokens_sent = []
    urlopen_calls = []

    def fake_urlopen(req, timeout=10):
        urlopen_calls.append(req.get_method())
        if req.get_method() == "POST" and req.full_url.startswith(fc._SECURE_TOKEN_URL):
            tokens_sent.append(json.loads(req.data.decode()))
            return _fake_response({
                "id_token": "new-tok", "user_id": "u1", "expires_in": "3600",
            })
        if len([c for c in urlopen_calls if c == "GET"]) == 1:
            raise FakeHTTPError(req.full_url)
        assert dict(req.headers).get("Authorization") == "Bearer new-tok"
        return _fake_response([{"bookId": 1, "page": 5, "book": {"id": 1}}])

    with patch.object(fc.urllib.request, "urlopen", side_effect=fake_urlopen):
        result = fc._get("/analytics/history")
    assert result == [{"bookId": 1, "page": 5, "book": {"id": 1}}]
    assert tokens_sent == [{"grant_type": "refresh_token", "refresh_token": "rt-123"}]
    assert fc.auth_session.token == "new-tok"


def test_get_favorites_empty(monkeypatch):
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({})):
        assert fc.firebase_client.get_favorites() == []


def test_add_favorite(monkeypatch):
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({"status": "success"})):
        assert fc.firebase_client.add_favorite(42) is True


def test_remove_favorite(monkeypatch):
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({}, status=200)):
        assert fc.firebase_client.remove_favorite(42) is True


def test_get_reading_history(monkeypatch):
    payload = [{"bookId": 1, "page": 5, "book": {"id": 1}}]
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response(payload)):
        assert fc.firebase_client.get_reading_history() == payload


def test_nickname_to_email():
    assert fc._nickname_to_email("Alice") == "alice@nurbooks.local"
    assert fc._nickname_to_email("  Foo Bar  ") == "foo_bar@nurbooks.local"
    # Кириллица транслитерируется + хэш, чтобы ники не сталкивались.
    alice = fc._nickname_to_email("Алиса")
    boris = fc._nickname_to_email("Борис")
    assert alice.startswith("alisa_") and alice.endswith("@nurbooks.local")
    assert boris.startswith("boris_") and boris.endswith("@nurbooks.local")
    assert alice != boris
    # Стабильность и регистронезависимость.
    assert fc._nickname_to_email("алиса") == fc._nickname_to_email("Алиса")


def test_legacy_nickname_to_email():
    assert fc._legacy_nickname_to_email("Alice") == "alice@nurbooks.local"
    assert fc._legacy_nickname_to_email("Алиса") == "user@nurbooks.local"


def test_is_valid_nickname():
    assert fc.is_valid_nickname("Алиса")
    assert fc.is_valid_nickname("new user_1")
    assert not fc.is_valid_nickname("")
    assert not fc.is_valid_nickname("a")
    assert not fc.is_valid_nickname("...")
    assert not fc.is_valid_nickname("x" * 33)


def test_nickname_from_email():
    assert fc._nickname_from_email("alice@nurbooks.local") == "alice"
    assert fc._nickname_from_email(None) is None
    assert fc._nickname_from_email("") is None


def test_sign_in_with_nickname(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "_AUTH_TOKEN_FILE", str(tmp_path / "auth.json"))
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({
        "idToken": "tok-nick", "localId": "u-nick", "email": "alice@nurbooks.local", "expiresIn": "3600",
    })):
        uid = fc.firebase_client.sign_in_with_nickname("Alice", "secret")
    assert uid == "u-nick"
    assert fc.firebase_client.get_current_user()["nickname"] == "Alice"


def test_register_user_creates_profile(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "_AUTH_TOKEN_FILE", str(tmp_path / "auth.json"))

    calls = {"post": None}

    def fake_urlopen(req, timeout=10):
        calls["post"] = json.loads(req.data.decode())
        return _fake_response({
            "idToken": "tok-reg", "localId": "u-reg", "email": "new_user@nurbooks.local", "expiresIn": "3600",
        })

    with patch.object(fc.urllib.request, "urlopen", side_effect=fake_urlopen):
        uid = fc.firebase_client.register_with_nickname("New User", "secret")
    assert uid == "u-reg"
    assert calls["post"] == {"nickname": "New User"}
    assert fc.firebase_client.get_current_user()["nickname"] == "New User"


def test_register_rejects_invalid_nickname(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "_AUTH_TOKEN_FILE", str(tmp_path / "auth.json"))
    with patch.object(fc.urllib.request, "urlopen") as urlopen:
        assert fc.firebase_client.register_with_nickname("...", "secret") is None
    urlopen.assert_not_called()


def test_failed_registration_keeps_existing_session(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "_AUTH_TOKEN_FILE", str(tmp_path / "auth.json"))
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({
        "idToken": "tok-anon", "localId": "u-anon", "expiresIn": "3600",
    })):
        fc.firebase_client.sign_in_anonymous()

    def failing_urlopen(req, timeout=10):
        raise OSError("network down")

    with patch.object(fc.urllib.request, "urlopen", side_effect=failing_urlopen):
        uid = fc.firebase_client.register_with_nickname("Алиса", "secret1")

    assert uid is None
    assert fc.auth_session.uid == "u-anon"
    assert fc.auth_session.token == "tok-anon"


def test_sign_in_nickname_falls_back_to_legacy_email(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "_AUTH_TOKEN_FILE", str(tmp_path / "auth.json"))
    emails = []

    def fake_urlopen(req, timeout=10):
        emails.append(json.loads(req.data.decode())["email"])
        if len(emails) == 1:
            raise OSError("user not found")
        return _fake_response({
            "idToken": "tok-legacy", "localId": "u-legacy",
            "email": "user@nurbooks.local", "expiresIn": "3600",
        })

    with patch.object(fc.urllib.request, "urlopen", side_effect=fake_urlopen):
        uid = fc.firebase_client.sign_in_with_nickname("Алиса", "secret1")

    assert uid == "u-legacy"
    assert len(emails) == 2
    assert emails[1] == "user@nurbooks.local"
    assert fc.firebase_client.get_current_user()["nickname"] == "Алиса"


def test_refresh_preserves_nickname(monkeypatch, tmp_path):
    monkeypatch.setattr(fc, "_AUTH_TOKEN_FILE", str(tmp_path / "auth.json"))
    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({
        "idToken": "tok", "localId": "u1", "refreshToken": "rt", "expiresIn": "3600",
        "email": "alisa_1234@nurbooks.local",
    })):
        fc.firebase_client.sign_in_with_nickname("Алиса", "secret1")
    fc.auth_session._expires_at = 0

    with patch.object(fc.urllib.request, "urlopen", return_value=_fake_response({
        "id_token": "new-tok", "user_id": "u1", "expires_in": "3600",
    })):
        fc.firebase_client.refresh_session()

    assert fc.auth_session.nickname == "Алиса"
