"""
    Версия 2.7.6
    # Проверка справки
    python main.py --help

    # Полная загрузка
    python main.py --full "F:\\Fias\\gar_xml.zip"

    # Пакетная загрузка дельт из папки
    python main.py --deltas-dir "F:\\Fias\\deltas"

    # Одна дельта без удаления распакованных XML
    python main.py --delta "F:\\Fias\\gar_delta_xml.zip" --keep-xml
"""
import argparse
import asyncio
from xml_gar import load_gar_archive, load_gar_deltas_dir

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description='Загрузчик ГАР (ФИАС) в PostgreSQL')
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--full', metavar='ZIP', help='Полная загрузка из ZIP-архива (с очисткой таблиц)')
    mode.add_argument('--delta', metavar='ZIP', help='Загрузка одного ZIP-архива дельты')
    mode.add_argument('--deltas-dir', metavar='DIR', help='Пакетная загрузка дельт из папки по порядку дат')

    parser.add_argument('--force', action='store_true', help='Перезагрузить уже успешно загруженную версию')
    parser.add_argument('--no-refresh', action='store_true', help='Не пересобирать витрину address_search_data')
    parser.add_argument('--keep-xml', action='store_true', help='Не удалять распакованные XML после успеха')
    parser.add_argument('--allow-older', action='store_true', help='Для --deltas-dir: не пропускать старые версии')

    zip_action = parser.add_mutually_exclusive_group()
    zip_action.add_argument(
        '--delete-zip',
        action='store_true',
        help='Удалять исходный ZIP-архив после успешной загрузки',
    )
    zip_action.add_argument(
        '--archive-zip-dir',
        metavar='DIR',
        help='Переносить успешно загруженный ZIP-архив в указанную папку',
    )
    return parser


def main() -> int:
    args = build_parser().parse_args()
    refresh_view = not args.no_refresh
    cleanup = not args.keep_xml

    if args.full:
        asyncio.run(load_gar_archive(
            args.full,
            clean_start=True,
            refresh_view=refresh_view,
            force=args.force,
            cleanup=cleanup,
            delete_zip=args.delete_zip,
            archive_zip_dir=args.archive_zip_dir,
        ))
    elif args.delta:
        asyncio.run(load_gar_archive(
            args.delta,
            clean_start=False,
            refresh_view=refresh_view,
            force=args.force,
            cleanup=cleanup,
            delete_zip=args.delete_zip,
            archive_zip_dir=args.archive_zip_dir,
        ))
    elif args.deltas_dir:
        asyncio.run(load_gar_deltas_dir(
            args.deltas_dir,
            refresh_view=refresh_view,
            force=args.force,
            cleanup=cleanup,
            skip_older_than_latest=not args.allow_older,
            delete_zip=args.delete_zip,
            archive_zip_dir=args.archive_zip_dir,
        ))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

    # 1. Полная первичная загрузка (с удалением распакованных XML после успеха):
    #asyncio.run(load_gar_archive(r'F:\Fias\gar_xml.zip', clean_start=True, cleanup=True))

    # 2. Пакетная загрузка дельт по порядку дат (с удалением XML после каждой дельты):
    # asyncio.run(load_gar_deltas_dir(r'F:\Fias\deltas', cleanup=True))
