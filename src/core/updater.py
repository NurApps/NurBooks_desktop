"""
Проверка и установка обновлений через GitHub Releases.

Логика:
- stable-канал видит только обычные релизы, beta-канал — и пре-релизы;
- версии сравниваются как semver с учётом суффиксов (beta/rc/alpha);
- обновление скачивается только с проверкой SHA-256 и PE-заголовка;
- EXE приложения заменяется на месте через отдельный скрипт, который ждёт
  завершения текущего процесса (Windows не даёт перезаписать запущенный EXE);
- если в релизе есть только инсталлятор, он запускается в тихом режиме.
"""
import json
import os
import re
import ssl
import subprocess
import sys
import tempfile
import threading
import urllib.request
from dataclasses import dataclass

from src.config import APP_VERSION
from src.core.logger import get_logger
from src.core.utils import download_to_file

logger = get_logger(__name__)

REPO = "NurApps/NurBooks_desktop"
API_URL = f"https://api.github.com/repos/{REPO}/releases"

APP_EXE_NAME = "nurbooks.exe"
INSTALLER_HINTS = ("installer", "setup", "install")

MAX_UPDATE_BYTES = 300 * 1024 * 1024


@dataclass
class ReleaseInfo:
    tag: str
    version: str
    is_beta: bool
    download_url: str
    body: str
    sha256: str = ""
    asset_name: str = ""
    is_installer: bool = False


# --- версии ---

_PRE_RELEASE_RANK = {"a": 0, "alpha": 0, "b": 1, "beta": 1, "rc": 2}
_VERSION_RE = re.compile(
    r"^\s*[vV]?\s*(\d+)(?:\.(\d+))?(?:\.(\d+))?"
    r"(?:[-._ ]?(alpha|beta|rc|a|b)(?:[-._ ]?(\d+))?)?",
    re.IGNORECASE,
)


def _parse_version(tag: str) -> tuple[int, int, int, int, int]:
    """Версия в сравнимый ключ: (major, minor, patch, pre_rank, pre_num).

    ``pre_rank``: 0 alpha, 1 beta, 2 rc, 3 стабильный релиз. Поэтому
    1.5.0-beta.2 < 1.5.0-rc.1 < 1.5.0, а «1.5.0 Beta» трактуется как beta.0.
    """
    match = _VERSION_RE.match(str(tag or ""))
    if not match:
        return (0, 0, 0, 3, 0)
    major, minor, patch, pre, pre_num = match.groups()
    rank = _PRE_RELEASE_RANK.get((pre or "").lower(), 3)
    return (int(major), int(minor or 0), int(patch or 0), rank, int(pre_num or 0))


def is_newer(installed: str, latest: str) -> bool:
    """True если latest новее installed."""
    return _parse_version(latest) > _parse_version(installed)


# --- GitHub API ---


def _get_json(url: str, timeout: int = 10):
    try:
        ctx = ssl.create_default_context()
        req = urllib.request.Request(url, headers={"User-Agent": "NurBooks/1.0"})
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        logger.error(f"GitHub API error: {e}")
        return None


def _is_installer_name(name: str) -> bool:
    lowered = (name or "").lower()
    return any(hint in lowered for hint in INSTALLER_HINTS)


def _pick_asset(release: dict) -> dict | None:
    """Выбирает EXE-ассет: сначала само приложение, инсталлятор — в последнюю очередь."""
    assets = [
        a for a in (release.get("assets") or [])
        if str(a.get("name", "")).lower().endswith(".exe")
    ]
    if not assets:
        return None
    for asset in assets:
        if str(asset.get("name", "")).lower() == APP_EXE_NAME:
            return asset
    for asset in assets:
        if not _is_installer_name(asset.get("name", "")):
            return asset
    return assets[0]


def _asset_sha256(asset: dict) -> str:
    digest = str(asset.get("digest") or "")
    if digest.lower().startswith("sha256:"):
        return digest.split(":", 1)[1].lower()
    return ""


def check_latest(beta: bool = False) -> ReleaseInfo | None:
    """Возвращает самый новый подходящий релиз (без учёта установленной версии)."""
    data = _get_json(API_URL)
    if not data:
        return None

    releases = data if isinstance(data, list) else [data]
    candidates: list[tuple[tuple, ReleaseInfo]] = []
    for rel in releases:
        if not isinstance(rel, dict) or rel.get("draft"):
            continue
        is_prerelease = bool(rel.get("prerelease"))
        if is_prerelease and not beta:
            continue

        asset = _pick_asset(rel)
        if not asset:
            continue
        sha256 = _asset_sha256(asset)
        if not sha256:
            # Без контрольной суммы не обновляемся: подменённый EXE опаснее
            # отсутствия обновления.
            logger.warning(f"Релиз {rel.get('tag_name')} без SHA-256, пропущен")
            continue

        tag = str(rel.get("tag_name") or "")
        asset_name = str(asset.get("name") or "")
        info = ReleaseInfo(
            tag=tag,
            version=tag.lstrip("vV") or str(rel.get("name") or ""),
            is_beta=is_prerelease,
            download_url=asset["browser_download_url"],
            body=rel.get("body", "") or "",
            sha256=sha256,
            asset_name=asset_name,
            is_installer=_is_installer_name(asset_name),
        )
        candidates.append((_parse_version(tag), info))

    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    return candidates[0][1]


def download_update(url: str, dest: str, progress_callback=None, expected_sha256: str = ""):
    """Скачивает EXE в dest и проверяет SHA-256 из GitHub Releases."""
    if not expected_sha256:
        raise ValueError("SHA-256 обновления не указан — загрузка отклонена")
    download_to_file(
        url,
        dest,
        timeout=60,
        max_bytes=MAX_UPDATE_BYTES,
        progress_callback=progress_callback,
        expected_sha256=expected_sha256,
    )
    with open(dest, "rb") as f:
        if f.read(2) != b"MZ":
            os.remove(dest)
            raise ValueError("скачанный файл не является EXE")


# --- установка ---


def _ps_literal(value: str) -> str:
    """Безопасный строковый литерал PowerShell в одинарных кавычках."""
    return "'" + str(value).replace("'", "''") + "'"


def _schedule_windows_replace(current_exe: str, new_exe: str) -> str:
    """Пишет PowerShell-скрипт, который заменит запущенный EXE после выхода.

    Возвращает путь к скрипту. Windows блокирует запись в работающий EXE,
    поэтому копирование повторяется, пока текущий процесс не завершится.
    """
    script_path = os.path.join(tempfile.gettempdir(), "nurbooks_update.ps1")
    script = f"""$ErrorActionPreference = 'Stop'
$old = {_ps_literal(current_exe)}
$new = {_ps_literal(new_exe)}
$copied = $false
for ($i = 0; $i -lt 120; $i++) {{
    try {{
        Copy-Item -LiteralPath $new -Destination $old -Force -ErrorAction Stop
        $copied = $true
        break
    }} catch {{
        Start-Sleep -Seconds 1
    }}
}}
if ($copied) {{
    Remove-Item -LiteralPath $new -Force -ErrorAction SilentlyContinue
    Start-Process -FilePath $old
}} else {{
    # Не удалось заменить установленный файл — хотя бы запускаем новую версию.
    Start-Process -FilePath $new
}}
Remove-Item -LiteralPath $PSCommandPath -Force -ErrorAction SilentlyContinue
"""
    # utf-8-sig: PowerShell 5.1 читает скрипт без BOM как ANSI и ломает кириллицу в путях.
    with open(script_path, "w", encoding="utf-8-sig") as f:
        f.write(script)
    return script_path


def apply_update(new_exe: str, is_installer: bool = False, on_exit=None):
    """Устанавливает обновление и завершает текущий процесс.

    ``on_exit`` вызывается перед завершением (например, очистка временных PDF).
    """
    if not getattr(sys, "frozen", False):
        logger.info("Update skipped (not frozen)")
        return False

    path = os.path.realpath(new_exe)
    if not os.path.isfile(path) or os.path.getsize(path) > MAX_UPDATE_BYTES:
        raise ValueError("некорректный файл обновления")
    with open(path, "rb") as f:
        if f.read(2) != b"MZ":
            raise ValueError("файл обновления повреждён")

    if is_installer or _is_installer_name(os.path.basename(path)):
        # Inno Setup: тихая установка, закрыть приложение и перезапустить его после.
        subprocess.Popen(
            [path, "/SILENT", "/CLOSEAPPLICATIONS", "/RESTARTAPPLICATIONS"],
            shell=False,
        )
    elif os.name == "nt":
        script = _schedule_windows_replace(os.path.realpath(sys.executable), path)
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        subprocess.Popen(
            [
                "powershell.exe", "-NoProfile", "-NonInteractive",
                "-WindowStyle", "Hidden", "-ExecutionPolicy", "Bypass",
                "-File", script,
            ],
            shell=False,
            creationflags=creationflags,  # type: ignore[attr-defined]
        )
    else:
        # На не-Windows платформах установщика обновлений пока нет.
        subprocess.Popen([path], shell=False)

    if on_exit:
        try:
            on_exit()
        except Exception as e:
            logger.warning(f"Ошибка очистки перед обновлением: {e}")
    os._exit(0)


def check_in_background(beta: bool, callback):
    """Проверяет обновление в фоновом потоке. callback(release_info or None)."""
    def _run():
        try:
            info = check_latest(beta=beta)
            if info and is_newer(APP_VERSION, info.version):
                callback(info)
            else:
                callback(None)
        except Exception as e:
            logger.error(f"Background update check failed: {e}")
            callback(None)
    threading.Thread(target=_run, daemon=True).start()
