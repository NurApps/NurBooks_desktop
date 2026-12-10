from scripts.make_build_env import build_env, missing_release_keys


def test_build_env_skips_empty_values():
    assert build_env({}) == {}
    assert build_env({"NURBOOKS_API_KEY": " key ", "FIREBASE_API_KEY": ""}) == {
        "NURBOOKS_API_KEY": "key",
    }


def test_build_env_strips_v_from_tag_version():
    assert build_env({"NURBOOKS_APP_VERSION": "v1.5.0-beta.1"}) == {
        "NURBOOKS_APP_VERSION": "1.5.0-beta.1",
    }


def test_build_env_without_tag():
    assert "NURBOOKS_APP_VERSION" not in build_env({"NURBOOKS_APP_VERSION": ""})


def test_missing_release_keys_only_checked_for_tag_builds():
    assert missing_release_keys({}, {}) == []
    assert missing_release_keys(
        {"NURBOOKS_APP_VERSION": "v1.5.0"},
        {"NURBOOKS_API_KEY": "k", "FIREBASE_API_KEY": "f"},
    ) == []
    assert missing_release_keys(
        {"NURBOOKS_APP_VERSION": "v1.5.0"},
        {"NURBOOKS_API_KEY": "k"},
    ) == ["FIREBASE_API_KEY"]
