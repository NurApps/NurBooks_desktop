from unittest.mock import patch

from src.core import updater
from src.core.updater import _parse_version, check_latest, is_newer


def test_parse_version_clean():
    assert _parse_version("v1.3.5")[:3] == (1, 3, 5)


def test_parse_version_without_v():
    assert _parse_version("1.2.0")[:3] == (1, 2, 0)


def test_parse_version_non_numeric():
    assert _parse_version("v1.3.beta")[:3] == (1, 3, 0)


def test_parse_version_short():
    assert _parse_version("v2")[:3] == (2, 0, 0)


def test_parse_version_beta_suffix():
    assert _parse_version("1.5.0 Beta") == _parse_version("v1.5.0-beta.0")
    assert _parse_version("v1.5.0-beta.2") < _parse_version("v1.5.0-rc.1")
    assert _parse_version("v1.5.0-rc.1") < _parse_version("v1.5.0")


def test_is_newer_major():
    assert is_newer("1.9.9", "2.0.0")


def test_is_newer_minor():
    assert is_newer("1.2.9", "1.3.0")


def test_is_newer_patch():
    assert is_newer("1.3.4", "1.3.5")


def test_is_newer_equal():
    assert not is_newer("1.3.5", "1.3.5")


def test_is_newer_older():
    assert not is_newer("1.3.6", "1.3.5")


def test_is_newer_beta_number():
    assert is_newer("1.5.0 Beta", "1.5.0-beta.2")
    assert not is_newer("1.5.0", "1.5.0-beta.2")


def test_is_newer_stable_beats_beta():
    assert is_newer("1.5.0 Beta", "1.5.0")


def _asset(name, digest="sha256:" + "a" * 64):
    return {
        "name": name,
        "browser_download_url": f"https://example.com/{name}",
        "digest": digest,
    }


def _release(tag, assets, prerelease=False):
    return {
        "tag_name": tag,
        "name": tag,
        "prerelease": prerelease,
        "draft": False,
        "body": "",
        "assets": assets,
    }


def test_check_latest_stable_skips_prerelease():
    releases = [
        _release("v2.0.0-beta.1", [_asset("NurBooks.exe")], prerelease=True),
        _release("v1.9.0", [_asset("NurBooks.exe")]),
    ]
    with patch.object(updater, "_get_json", return_value=releases):
        info = check_latest(beta=False)
    assert info.version == "1.9.0"
    assert not info.is_beta


def test_check_latest_beta_takes_newest_prerelease():
    releases = [
        _release("v1.9.0", [_asset("NurBooks.exe")]),
        _release("v2.0.0-beta.1", [_asset("NurBooks.exe")], prerelease=True),
    ]
    with patch.object(updater, "_get_json", return_value=releases):
        info = check_latest(beta=True)
    assert info.version == "2.0.0-beta.1"
    assert info.is_beta


def test_check_latest_prefers_app_exe_over_installer():
    releases = [
        _release("v1.9.0", [_asset("installer-nurbooks.exe"), _asset("NurBooks.exe")]),
    ]
    with patch.object(updater, "_get_json", return_value=releases):
        info = check_latest()
    assert info.asset_name == "NurBooks.exe"
    assert not info.is_installer


def test_check_latest_installer_fallback():
    releases = [_release("v1.9.0", [_asset("installer-nurbooks.exe")])]
    with patch.object(updater, "_get_json", return_value=releases):
        info = check_latest()
    assert info.is_installer


def test_check_latest_skips_asset_without_digest():
    releases = [
        _release("v2.0.0", [_asset("NurBooks.exe", digest=None)]),
        _release("v1.9.0", [_asset("NurBooks.exe")]),
    ]
    with patch.object(updater, "_get_json", return_value=releases):
        info = check_latest()
    assert info.version == "1.9.0"


def test_check_latest_no_releases():
    with patch.object(updater, "_get_json", return_value=None):
        assert check_latest() is None


def test_download_update_requires_sha256(tmp_path):
    import pytest

    with pytest.raises(ValueError):
        updater.download_update("https://example.com/NurBooks.exe", str(tmp_path / "a.exe"))


def test_apply_update_skipped_when_not_frozen(tmp_path):
    fake = tmp_path / "NurBooks.exe"
    fake.write_bytes(b"MZ" + b"\0" * 64)
    assert updater.apply_update(str(fake)) is False


def test_schedule_windows_replace_writes_escaped_script(tmp_path, monkeypatch):
    monkeypatch.setattr(updater.tempfile, "gettempdir", lambda: str(tmp_path))
    script = updater._schedule_windows_replace(
        r"C:\Users\O'Brien\NurBooks.exe", r"C:\Temp\NurBooks_new.exe"
    )
    content = open(script, encoding="utf-8-sig").read()
    assert "O''Brien" in content
    assert "Copy-Item" in content
    assert "Start-Process" in content
