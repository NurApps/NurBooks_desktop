import hashlib
import json
import os
import queue
import threading
import time

from src.config import DEFAULT_DATA_PATH, DEFAULT_PDFS_PATH, NURBOOKS_DOWNLOADS_PATH
from src.core.author_manager import AuthorManager
from src.core.database import Database
from src.core.models import Author, Book, UserSettings
from src.core.utils import convert_github_url, download_to_file, safe_filename, safe_path_within


class Storage:
    _instance = None
    _lock = threading.Lock()

    def __new__(cls, github_base_url: str = None):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self, github_base_url: str = None):
        if self._initialized:
            return
        self.data_path = DEFAULT_DATA_PATH
        self.pdfs_path = DEFAULT_PDFS_PATH
        self.downloads_path = NURBOOKS_DOWNLOADS_PATH
        self.github_base_url = github_base_url

        self.database = None
        self.author_manager = None

        try:
            self._extract_initial_data()
            self.ensure_directories()
            self.database = Database()
            self.author_manager = AuthorManager()
        except Exception as e:
            from src.core.logger import get_logger
            get_logger(__name__).warning(f"Storage init degraded: {e}")

        # Кэш в памяти
        self._books_cache = None
        self._authors_cache = None
        self._thumbnail_cache = {}
        self._thumbnail_queue = queue.Queue()
        self._thumbnail_worker_started = False
        self._thumbnail_lock = threading.Lock()
        self._last_load_time = 0
        self._cache_ttl = 30  # секунд — принудительно обновляем раз в 30 сек
        self._initialized = True

    def _convert_to_raw_url(self, url: str) -> str:
        """Конвертирует GitHub blob URL в raw URL для прямого доступа к файлу"""
        return convert_github_url(url)

    def download_from_github(self, github_url: str, filename: str = None) -> str | None:
        """
        Скачивает файл из GitHub в системную папку загрузок.
        Возвращает путь к скачанному файлу или None при ошибке.
        """
        try:
            raw_url = self._convert_to_raw_url(github_url)
            if not raw_url.startswith("https://"):
                return None

            if not filename:
                filename = os.path.basename(raw_url.split('?')[0])
            safe_name = safe_filename(filename)
            if not safe_name:
                return None

            os.makedirs(self.downloads_path, exist_ok=True)
            save_path = safe_path_within(self.downloads_path, safe_name)
            download_to_file(raw_url, save_path, timeout=60)
            return save_path
        except Exception as e:
            print(f"Ошибка скачивания из GitHub: {e}")
            return None

    def _allowed_local_path(self, path: str) -> str | None:
        """Возвращает путь, только если он внутри каталогов приложения."""
        real = os.path.realpath(path)
        for root in (DEFAULT_PDFS_PATH, os.path.join(DEFAULT_DATA_PATH, "pdf_cache"), self.downloads_path):
            root_real = os.path.realpath(root)
            try:
                if os.path.isfile(real) and os.path.commonpath([root_real, real]) == root_real:
                    return real
            except ValueError:
                continue
        return None

    def download_book_pdf(self, book: Book) -> str | None:
        """
        Скачивает PDF книги из GitHub в папку загрузок.
        Возвращает путь к скачанному файлу или None при ошибке.
        """
        if not book.pdf:
            return None

        # Если это уже локальный путь внутри приложения — возвращаем его
        if os.path.exists(book.pdf):
            local = self._allowed_local_path(book.pdf)
            if local:
                return local

        filename = safe_filename(f"{book.title}.pdf") if book.title else os.path.basename(book.pdf)
        return self.download_from_github(book.pdf, filename)

    def _extract_initial_data(self):
        """Нет начальных данных — всё через Firebase и GitHub"""

    def ensure_directories(self):
        """Создает необходимые директории"""
        os.makedirs(self.data_path, exist_ok=True)
        os.makedirs(self.pdfs_path, exist_ok=True)
        os.makedirs("saved_books", exist_ok=True)
        os.makedirs("assets/icons", exist_ok=True)
        os.makedirs("data/thumbnails", exist_ok=True)

    def load_books(self, force: bool = False) -> list[Book]:
        """Загружает книги с кэшированием (TTL 30 сек при активном Firebase).

        Источник: Firestore через API-сервер, при недоступности — локальный SQLite-кэш.
        """
        if not self.database:
            return self._books_cache or []

        now = time.time()
        ttl_expired = (now - self._last_load_time) > self._cache_ttl

        if self._books_cache is not None and not force and not ttl_expired:
            return self._books_cache

        self._last_load_time = now

        books = self.database.get_all_books()
        for book in books:
            book.cover = self.find_thumbnail_for_book(book)
        self._books_cache = books
        return books

    def invalidate_books_cache(self):
        """Сбрасывает кэш книг"""
        self._books_cache = None
        self._thumbnail_cache.clear()

    def _start_thumbnail_worker(self):
        with self._thumbnail_lock:
            if self._thumbnail_worker_started:
                return
            self._thumbnail_worker_started = True
        threading.Thread(target=self._thumbnail_worker, daemon=True).start()

    def _thumbnail_worker(self):
        """Фоновая загрузка обложек, чтобы не блокировать старт приложения."""
        while True:
            url, path = self._thumbnail_queue.get()
            try:
                if not os.path.exists(path):
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    download_to_file(url, path, timeout=30, max_bytes=10 * 1024 * 1024)
            except Exception as e:
                print(f"Ошибка фонового скачивания обложки: {e}")
            finally:
                self._thumbnail_queue.task_done()

    def find_thumbnail_for_book(self, book: Book) -> str | None:
        """Находит обложку для книги (без блокирующего скачивания)."""
        cache_key = (book.id, book.cover)
        if cache_key in self._thumbnail_cache:
            return self._thumbnail_cache[cache_key]

        if not book.cover:
            self._thumbnail_cache[cache_key] = None
            return None

        # 1. Локальный файл — только внутри каталогов приложения
        local = self._allowed_local_path(book.cover)
        if local:
            self._thumbnail_cache[cache_key] = local
            return local

        # 2. Локальный файл в data/thumbnails/
        filename = safe_filename(os.path.basename(book.cover))
        if not filename:
            filename = hashlib.sha256(str(book.cover).encode("utf-8")).hexdigest()[:32] + ".img"
        thumbs_dir = os.path.join(self.data_path, "thumbnails")
        thumbs_path = safe_path_within(thumbs_dir, filename)

        # 3. URL: уже закэшированную обложку берём с диска, иначе отдаём URL
        #    сразу (Flet скачает сам), а в кэш кладём в фоновом потоке.
        if book.cover.startswith("https://"):
            raw_url = book.cover.replace("/blob/", "/raw/") if "github.com" in book.cover else book.cover

            if os.path.exists(thumbs_path):
                self._thumbnail_cache[cache_key] = thumbs_path
                return thumbs_path

            self._thumbnail_cache[cache_key] = raw_url
            self._start_thumbnail_worker()
            self._thumbnail_queue.put((raw_url, thumbs_path))
            return raw_url

        # 4. Существующий путь в data/thumbnails/ (если не URL)
        if os.path.exists(thumbs_path):
            self._thumbnail_cache[cache_key] = thumbs_path
            return thumbs_path

        self._thumbnail_cache[cache_key] = None
        return None

    def load_authors(self, force: bool = False) -> list[Author]:
        """Загружает авторов с кэшированием."""
        if not self.author_manager:
            return self._authors_cache or []
        if self._authors_cache is not None and not force:
            return self._authors_cache
        self._authors_cache = self.author_manager.load_authors()
        return self._authors_cache

    def invalidate_authors_cache(self):
        """Сбрасывает кэш авторов"""
        self._authors_cache = None

    def save_books(self, books: list[Book]):
        """Сохраняет книги в базу данных SQLite"""
        if not self.database:
            return
        # Очищаем таблицу и добавляем все книги заново
        self.database.clear_books()
        for book in books:
            # Нормализуем URL перед сохранением (конвертируем blob в raw)
            if book.cover and book.cover.startswith(('http://', 'https://')):
                book.cover = self._convert_to_raw_url(book.cover)
            if book.pdf and book.pdf.startswith(('http://', 'https://')):
                book.pdf = self._convert_to_raw_url(book.pdf)
            self.database.add_book(book)

    def save_authors(self, authors: list[Author]):
        """Сохраняет авторов через AuthorManager"""
        if self.author_manager:
            self.author_manager.save_authors(authors)

    def resolve_download_path(self, path: str) -> str:
        """Разрешает путь загрузки: 'downloads' -> реальный путь в ~/Downloads/downloads-nurbooks"""
        if path == "downloads":
            return NURBOOKS_DOWNLOADS_PATH
        return path

    def load_settings(self) -> UserSettings:
        """Загружает настройки пользователя"""
        try:
            with open(f"{self.data_path}/settings.json", encoding="utf-8") as f:
                data = json.load(f)
            # Обратная совместимость: старый ключ enable云flare_storage → enable_cloudflare_storage
            if "enable云flare_storage" in data:
                data["enable_cloudflare_storage"] = data.pop("enable云flare_storage")
            # Отбрасываем неизвестные ключи (битые/устаревшие настройки не должны ронять загрузку)
            known_fields = UserSettings.__dataclass_fields__.keys()
            data = {k: v for k, v in data.items() if k in known_fields}
            settings = UserSettings(**data)
            settings.default_path = self.resolve_download_path(settings.default_path)
            return settings
        except FileNotFoundError:
            return UserSettings(default_path=NURBOOKS_DOWNLOADS_PATH)
        except Exception as e:
            print(f"Ошибка загрузки настроек: {e}")
            return UserSettings(default_path=NURBOOKS_DOWNLOADS_PATH)

    def save_settings(self, settings: UserSettings):
        """Сохраняет настройки пользователя"""
        try:
            with open(f"{self.data_path}/settings.json", "w", encoding="utf-8") as f:
                json.dump(settings.to_dict(), f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"Ошибка сохранения настроек: {e}")


