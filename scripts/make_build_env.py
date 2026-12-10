"""Генерирует src/build_env.py для сборки из переменных окружения CI.

Зачем: os.environ читается уже на машине пользователя, поэтому переменные
окружения GitHub Actions сами по себе в EXE не попадают. Этот файл импортируется
из src/config.py и вшивается в сборку PyInstaller'ом.

Использование (в CI, перед flet pack):
    python scripts/make_build_env.py
"""
import json
import os
from pathlib import Path

OUTPUT_PATH = Path("src/build_env.py")
ENV_KEYS = ("NURBOOKS_API_KEY", "FIREBASE_API_KEY")


def build_env(environ: dict) -> dict:
    """Собирает значения для вшивания в сборку (пустые пропускает)."""
    data = {}
    for key in ENV_KEYS:
        value = str(environ.get(key) or "").strip()
        if value:
            data[key] = value

    # На теге v1.5.0-beta.1 версия в приложении должна быть ровно 1.5.0-beta.1,
    # иначе апдейтер считает установленную бету старее того же релиза.
    version = str(environ.get("NURBOOKS_APP_VERSION") or "").strip().lstrip("vV")
    if version:
        data["NURBOOKS_APP_VERSION"] = version
    return data


def main():
    data = build_env(dict(os.environ))
    OUTPUT_PATH.write_text(
        "BUILD_ENV = " + json.dumps(data, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    print(f"{OUTPUT_PATH}: {sorted(data)}")


if __name__ == "__main__":
    main()
