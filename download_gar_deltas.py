#!/usr/bin/env python3
"""
Автономный загрузчик архивов дельт ГАР (ФИАС) с портала ФНС.
Использует только стандартную библиотеку Python.
"""
import argparse
import hashlib
import io
import json
import logging
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple
from zipfile import BadZipFile, ZipFile

DEFAULT_API_URL = "https://fias.nalog.ru/WebServices/Public/GetAllDownloadFileInfo"
DEFAULT_USER_AGENT = "Mozilla/5.0 (compatible; GARDeltaDownloader/1.0)"
DEFAULT_TIMEOUT = 120
DEFAULT_RETRIES = 3
CHUNK_SIZE = 1024 * 1024  # 1 MiB
PROGRESS_STEP = 50 * 1024 * 1024  # логировать прогресс каждые 50 MiB
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
STATE_FILENAME = ".gar_download_state.json"
DELTA_FILENAME_RE = re.compile(r"^gar_delta_(\d{4}-\d{2}-\d{2})_([A-Za-z0-9_-]+)\.zip$", re.IGNORECASE)

logger = logging.getLogger("gar_downloader")


def setup_logging(log_file: Optional[Path] = None, verbose: bool = False) -> None:
    if isinstance(sys.stdout, io.TextIOWrapper):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    if isinstance(sys.stderr, io.TextIOWrapper):
        try:
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    logger.propagate = False
    logger.handlers.clear()

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    if log_file is not None:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_file, encoding="utf-8")
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)


def build_ssl_context(ca_cert: Optional[str], insecure: bool) -> ssl.SSLContext:
    if insecure:
        logger.warning(
            "Проверка TLS-сертификата отключена (--insecure). Используйте только для диагностики."
        )
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx
    if ca_cert:
        ca_path = Path(ca_cert)
        if not ca_path.is_file():
            raise FileNotFoundError(f"Файл CA-сертификата не найден: {ca_path}")
        return ssl.create_default_context(cafile=str(ca_path))
    return ssl.create_default_context()


def validate_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Некорректный URL: {url!r}")
    return url


def get_field(item: Dict[str, Any], name: str) -> Any:
    """Читает поле из JSON-объекта без чувствительности к регистру ключа."""
    if name in item:
        return item[name]
    name_lower = name.lower()
    for key, value in item.items():
        if key.lower() == name_lower:
            return value
    return None


def parse_any_date(raw: Optional[str]) -> Optional[date]:
    """Извлекает дату из форматов YYYY-MM-DD, YYYY.MM.DD, DD.MM.YYYY, YYYYMMDD и строк вроде TextVersion."""
    if not raw:
        return None
    text = str(raw).strip()
    if not text:
        return None

    m = re.search(r"(?<!\d)(\d{4})[-./](\d{2})[-./](\d{2})(?!\d)", text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass

    m = re.search(r"(?<!\d)(\d{2})[-./](\d{2})[-./](\d{4})(?!\d)", text)
    if m:
        try:
            return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            pass

    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", text)
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            pass

    return None


def read_archive_version(zip_path: Path) -> str:
    """Читает строку версии из файла version* внутри ZIP (аналогично xml_gar.py)."""
    with ZipFile(zip_path, "r") as zf:
        for info in zf.infolist():
            if Path(info.filename).name.lower().startswith("version"):
                with zf.open(info.filename, "r") as f:
                    return f.readline().decode("utf-8-sig").strip()
    return ""


def verify_zip_archive(zip_path: Path, check_crc: bool = True) -> str:
    """Проверяет структуру ZIP, CRC (если check_crc=True) и наличие непустого version.txt."""
    with ZipFile(zip_path, "r") as zf:
        if check_crc:
            bad_member = zf.testzip()
            if bad_member is not None:
                raise BadZipFile(f"Повреждённый файл внутри архива: {bad_member}")

        version = ""
        for info in zf.infolist():
            if Path(info.filename).name.lower().startswith("version"):
                with zf.open(info.filename, "r") as f:
                    version = f.readline().decode("utf-8-sig").strip()
                break

    if not version:
        raise ValueError("В скачанном архиве не найден непустой файл version.txt")
    return version


def load_state(state_path: Path) -> Dict[str, Any]:
    empty: Dict[str, Any] = {
        "downloaded_version_ids": [],
        "last_version_date": None,
        "updated_at": None,
        "files": {},
    }
    if not state_path.is_file():
        return empty
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return empty
        data.setdefault("downloaded_version_ids", [])
        data.setdefault("last_version_date", None)
        data.setdefault("files", {})
        return data
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning(f"Не удалось прочитать файл состояния {state_path}: {exc}. Продолжаю без него.")
        return empty


def save_state(state_path: Path, state: Dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = datetime.now(timezone.utc).isoformat()
    tmp_path = state_path.with_name(f"{state_path.name}.tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp_path, state_path)


def collect_local_versions(deltas_dir: Path, extra_dirs: List[Path]) -> Tuple[Set[str], Set[date]]:
    """Собирает VersionId и даты уже лежащих на диске ZIP-архивов дельт."""
    known_ids: Set[str] = set()
    known_dates: Set[date] = set()

    for directory in [deltas_dir, *extra_dirs]:
        if not directory.is_dir():
            continue
        for entry in directory.iterdir():
            if not entry.is_file() or entry.suffix.lower() != ".zip":
                continue

            match = DELTA_FILENAME_RE.match(entry.name)
            if match:
                parsed = parse_any_date(match.group(1))
                if parsed:
                    known_dates.add(parsed)
                known_ids.add(match.group(2))
                continue

            # Запасной вариант для архивов с произвольным именем
            try:
                ver_str = read_archive_version(entry)
                parsed = parse_any_date(ver_str)
                if parsed:
                    known_dates.add(parsed)
            except (BadZipFile, OSError) as exc:
                logger.warning(f"Пропуск при сканировании {entry.name}: {exc}")

    return known_ids, known_dates


def fetch_releases(
    api_url: str,
    ssl_ctx: ssl.SSLContext,
    user_agent: str,
    timeout: int,
    retries: int,
) -> List[Dict[str, Any]]:
    """Запрашивает список выпусков ГАР у сервиса ФНС и нормализует поля."""
    validate_url(api_url)
    last_err: Optional[Exception] = None
    raw_items: Optional[List[Dict[str, Any]]] = None

    for attempt in range(1, retries + 1):
        req = urllib.request.Request(
            api_url,
            headers={"User-Agent": user_agent, "Accept": "application/json"},
        )
        try:
            logger.info(f"Запрашиваю список выпусков (попытка {attempt}/{retries}): {api_url}")
            with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
                body = resp.read().decode("utf-8-sig")
            parsed = json.loads(body)
            if isinstance(parsed, dict):
                raw_items = [parsed]
            elif isinstance(parsed, list):
                raw_items = [x for x in parsed if isinstance(x, dict)]
            else:
                raise ValueError(f"Ожидался JSON-массив или объект, получено: {type(parsed).__name__}")
            break
        except urllib.error.HTTPError as exc:
            last_err = exc
            if exc.code not in RETRYABLE_HTTP_CODES or attempt == retries:
                raise
            logger.warning(f"HTTP {exc.code} при опросе API, повтор через {min(5 * attempt, 30)} сек...")
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_err = exc
            if attempt == retries:
                raise
            logger.warning(f"Сетевая ошибка ({exc}), повтор через {min(5 * attempt, 30)} сек...")

        time.sleep(min(5 * attempt, 30))

    if raw_items is None:
        raise RuntimeError(f"Не удалось получить список выпусков: {last_err}")

    releases: List[Dict[str, Any]] = []
    seen_ids: Set[str] = set()

    for item in raw_items:
        delta_url = str(get_field(item, "GarXMLDeltaURL") or "").strip()
        if not delta_url:
            continue

        raw_date = get_field(item, "Date")
        text_version = str(get_field(item, "TextVersion") or "").strip()
        release_date = parse_any_date(raw_date) or parse_any_date(text_version)
        if release_date is None:
            logger.warning(
                f"Пропуск выпуска без распознанной даты (Date={raw_date!r}, TextVersion={text_version!r})."
            )
            continue

        raw_vid = str(get_field(item, "VersionId") or "").strip()
        safe_vid = re.sub(r"[^A-Za-z0-9_-]+", "", raw_vid)
        if not safe_vid:
            safe_vid = hashlib.sha1(delta_url.encode("utf-8")).hexdigest()[:8]

        if safe_vid in seen_ids:
            continue
        seen_ids.add(safe_vid)

        releases.append({
            "version_id": safe_vid,
            "date": release_date,
            "text_version": text_version,
            "url": delta_url,
            "filename": f"gar_delta_{release_date.isoformat()}_{safe_vid}.zip",
        })

    releases.sort(
        key=lambda r: (
            r["date"],
            int(r["version_id"]) if r["version_id"].isdigit() else 0,
            r["version_id"],
        )
    )
    return releases


def download_archive(
    url: str,
    target_path: Path,
    ssl_ctx: ssl.SSLContext,
    user_agent: str,
    timeout: int,
    retries: int,
    verify_crc: bool,
) -> str:
    """Потоково скачивает архив в .part, проверяет размер/CRC/version.txt и атомарно переименовывает."""
    validate_url(url)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = target_path.with_name(f"{target_path.name}.part")

    for attempt in range(1, retries + 1):
        req = urllib.request.Request(url, headers={"User-Agent": user_agent})
        bytes_read = 0
        next_log_at = PROGRESS_STEP
        start_ts = time.monotonic()

        try:
            logger.info(f"Скачиваю {target_path.name} (попытка {attempt}/{retries})...")
            with urllib.request.urlopen(req, timeout=timeout, context=ssl_ctx) as resp:
                status = getattr(resp, "status", 200)
                if not (200 <= status < 300):
                    raise RuntimeError(f"Неожиданный HTTP-статус: {status}")

                content_length_raw = resp.headers.get("Content-Length")
                expected_size: Optional[int] = None
                if content_length_raw and content_length_raw.strip().isdigit():
                    expected_size = int(content_length_raw.strip())

                with open(part_path, "wb") as out:
                    while True:
                        chunk = resp.read(CHUNK_SIZE)
                        if not chunk:
                            break
                        out.write(chunk)
                        bytes_read += len(chunk)
                        if bytes_read >= next_log_at:
                            mb = bytes_read / (1024 * 1024)
                            if expected_size:
                                total_mb = expected_size / (1024 * 1024)
                                logger.info(f"  {target_path.name}: {mb:.1f} / {total_mb:.1f} MiB")
                            else:
                                logger.info(f"  {target_path.name}: {mb:.1f} MiB")
                            next_log_at += PROGRESS_STEP

            if bytes_read == 0:
                raise IOError("Получен пустой ответ (0 байт)")

            if expected_size is not None and bytes_read != expected_size:
                raise IOError(
                    f"Неполная загрузка: получено {bytes_read} байт, ожидалось {expected_size}"
                )

            archive_version = verify_zip_archive(part_path, check_crc=verify_crc)
            os.replace(part_path, target_path)

            elapsed = time.monotonic() - start_ts
            size_mb = bytes_read / (1024 * 1024)
            logger.info(
                f"Сохранено: {target_path.name} ({size_mb:.1f} MiB за {elapsed:.1f} сек, "
                f"version.txt={archive_version})"
            )
            return archive_version

        except urllib.error.HTTPError as exc:
            _remove_quietly(part_path)
            if exc.code not in RETRYABLE_HTTP_CODES or attempt == retries:
                raise
            logger.warning(f"HTTP {exc.code} при скачивании {target_path.name}, повтор...")
        except (urllib.error.URLError, TimeoutError, OSError, BadZipFile, ValueError, RuntimeError) as exc:
            _remove_quietly(part_path)
            if attempt == retries:
                raise
            logger.warning(f"Ошибка скачивания {target_path.name} ({exc}), повтор...")

        time.sleep(min(5 * attempt, 30))

    raise RuntimeError(f"Не удалось скачать {target_path.name}")


def _remove_quietly(path: Path) -> None:
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Скачивание недостающих архивов дельт ГАР (ФИАС) с fias.nalog.ru"
    )
    parser.add_argument(
        "--deltas-dir",
        required=True,
        help="Папка для сохранения ZIP-архивов дельт (например, /srv/gar/archives/deltas или F:\\Fias\\deltas)",
    )

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--since",
        metavar="DATE",
        help="Скачать дельты строго новее указанной даты (YYYY-MM-DD, YYYY.MM.DD или DD.MM.YYYY)",
    )
    mode.add_argument(
        "--last",
        type=int,
        metavar="N",
        help="Скачать до N последних доступных дельт (удобно для первого запуска)",
    )
    mode.add_argument(
        "--all",
        action="store_true",
        help="Скачать все доступные дельты из ответа сервиса",
    )

    parser.add_argument(
        "--archive-dir",
        action="append",
        default=[],
        metavar="DIR",
        help="Доп. папка с уже обработанными архивами (для сверки локальных версий; можно указывать несколько раз)",
    )
    parser.add_argument(
        "--state-file",
        metavar="PATH",
        help=f"Путь к JSON-файлу состояния (по умолчанию <deltas-dir>/{STATE_FILENAME})",
    )
    parser.add_argument("--limit", type=int, metavar="N", help="Максимум архивов за один запуск")
    parser.add_argument("--force", action="store_true", help="Перезакачать даже уже существующие файлы")
    parser.add_argument("--dry-run", action="store_true", help="Только показать очередь, ничего не скачивать")
    parser.add_argument("--no-verify-zip", action="store_true", help="Не выполнять полную CRC-проверку testzip()")
    parser.add_argument("--ca-cert", metavar="PEM", help="Путь к корневому CA-сертификату (например, НУЦ Минцифры)")
    parser.add_argument("--insecure", action="store_true", help="Отключить проверку TLS-сертификата")
    parser.add_argument("--api-url", default=DEFAULT_API_URL, help="URL JSON-сервиса ФНС")
    parser.add_argument("--user-agent", default=DEFAULT_USER_AGENT, help="Заголовок User-Agent")
    parser.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="Таймаут сетевых операций (сек)")
    parser.add_argument("--retries", type=int, default=DEFAULT_RETRIES, help="Число попыток при сбоях сети")
    parser.add_argument("--log-file", metavar="PATH", help="Дополнительно писать лог в указанный файл")
    parser.add_argument("--verbose", action="store_true", help="Подробный вывод (DEBUG)")
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    if args.last is not None and args.last < 1:
        parser.error("--last должно быть >= 1")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit должно быть >= 1")
    if args.timeout < 1:
        parser.error("--timeout должно быть >= 1")
    if args.retries < 1:
        parser.error("--retries должно быть >= 1")

    setup_logging(Path(args.log_file) if args.log_file else None, verbose=args.verbose)

    deltas_dir = Path(args.deltas_dir)
    extra_dirs = [Path(p) for p in args.archive_dir]
    state_path = Path(args.state_file) if args.state_file else deltas_dir / STATE_FILENAME

    since_date: Optional[date] = None
    if args.since:
        since_date = parse_any_date(args.since)
        if since_date is None:
            logger.error(f"Не удалось распознать дату в --since: {args.since!r}")
            return 2

    state = load_state(state_path)
    state_ids: Set[str] = {str(x) for x in state.get("downloaded_version_ids", [])}
    state_last_date = parse_any_date(state.get("last_version_date"))

    local_ids, local_dates = collect_local_versions(deltas_dir, extra_dirs)
    known_ids = state_ids | local_ids
    known_dates = set(local_dates)
    if state_last_date:
        known_dates.add(state_last_date)

    ssl_ctx = build_ssl_context(args.ca_cert, args.insecure)

    try:
        releases = fetch_releases(
            api_url=args.api_url,
            ssl_ctx=ssl_ctx,
            user_agent=args.user_agent,
            timeout=args.timeout,
            retries=args.retries,
        )
    except Exception as exc:
        logger.error(f"Ошибка получения списка выпусков: {exc}")
        return 1

    if not releases:
        logger.info("Сервис не вернул ни одного выпуска с ссылкой GarXMLDeltaURL.")
        return 0

    logger.info(
        f"Найдено выпусков с дельтами: {len(releases)} "
        f"(с {releases[0]['date']} по {releases[-1]['date']})."
    )

    # Формирование очереди
    pending: List[Dict[str, Any]] = []
    if since_date is not None:
        logger.info(f"Режим --since: отбираю дельты строго новее {since_date}.")
        for rel in releases:
            if rel["date"] <= since_date:
                continue
            target = deltas_dir / rel["filename"]
            if not args.force and target.is_file() and target.stat().st_size > 0:
                logger.info(f"Пропуск {rel['filename']}: файл уже существует.")
                continue
            pending.append(rel)
    elif args.last is not None:
        for rel in releases[-args.last:]:
            target = deltas_dir / rel["filename"]
            if not args.force and (rel["version_id"] in known_ids or target.is_file()):
                logger.info(f"Пропуск {rel['filename']}: уже скачано.")
                continue
            pending.append(rel)
    elif args.all:
        for rel in releases:
            target = deltas_dir / rel["filename"]
            if not args.force and (rel["version_id"] in known_ids or target.is_file()):
                continue
            pending.append(rel)
    else:
        if not known_dates:
            logger.error(
                "Не найдена базовая дата (нет --since, нет записей в файле состояния и нет локальных ZIP). "
                "Укажите --since YYYY-MM-DD, --last N или --all."
            )
            return 2
        cutoff = max(known_dates)
        logger.info(f"Авто-режим: последняя известная дата {cutoff}.")
        for rel in releases:
            if rel["date"] < cutoff:
                continue
            target = deltas_dir / rel["filename"]
            if not args.force and (
                rel["version_id"] in known_ids
                or (target.is_file() and target.stat().st_size > 0)
            ):
                continue
            if rel["date"] == cutoff and rel["version_id"] in known_ids:
                continue
            pending.append(rel)

    if args.limit is not None:
        pending = pending[: args.limit]

    if not pending:
        logger.info("Новых дельт для скачивания нет.")
        return 0

    logger.info(
        f"К скачиванию ({len(pending)}): "
        + ", ".join(f"{r['date']} (id={r['version_id']})" for r in pending)
    )

    if args.dry_run:
        for rel in pending:
            logger.info(f"[DRY RUN] {rel['filename']} <- {rel['url']}")
        return 0

    deltas_dir.mkdir(parents=True, exist_ok=True)
    downloaded_count = 0

    for idx, rel in enumerate(pending, start=1):
        target_path = deltas_dir / rel["filename"]
        logger.info(f"[{idx}/{len(pending)}] {rel['date']} -> {rel['filename']}")
        try:
            archive_version = download_archive(
                url=rel["url"],
                target_path=target_path,
                ssl_ctx=ssl_ctx,
                user_agent=args.user_agent,
                timeout=args.timeout,
                retries=args.retries,
                verify_crc=not args.no_verify_zip,
            )
        except Exception as exc:
            logger.error(f"Остановка после ошибки на {rel['filename']}: {exc}")
            return 1

        arch_date = parse_any_date(archive_version)
        if arch_date and arch_date != rel["date"]:
            logger.warning(
                f"Дата в version.txt ({arch_date}) отличается от даты в API ({rel['date']}) "
                f"для {rel['filename']}."
            )

        state_ids.add(rel["version_id"])
        effective_date = arch_date or rel["date"]
        if state_last_date is None or effective_date > state_last_date:
            state_last_date = effective_date

        state["downloaded_version_ids"] = sorted(state_ids)
        state["last_version_date"] = state_last_date.isoformat()
        state["files"][rel["version_id"]] = {
            "date": rel["date"].isoformat(),
            "filename": rel["filename"],
            "archive_version": archive_version,
        }
        save_state(state_path, state)
        downloaded_count += 1

    logger.info(f"Готово. Скачано дельт: {downloaded_count}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())