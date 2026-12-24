"""
    Конвертор адресного классификатора
    Версия 3.5.0

    logger.info(f"Увеличим память для обслуживания индексов...")
    async with pool.acquire() as conn:
        await conn.execute("SET maintenance_work_mem = '2GB';")
"""
import asyncio
import shutil
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from zipfile import BadZipFile, ZipFile

import asyncpg
from lxml import etree

from convertors.rs_cnv_extend import to_date, to_int, to_boolean
from rs_env import rs_settings
from rs_logger import get_logger

rs_settings.load_env_file()

logger = get_logger('rs_logger')


def parse_csv_env(name: str, default: str) -> List[str]:
    raw = rs_settings.get(name, default)
    return [item.strip() for item in raw.split(',') if item.strip()]


LIMIT = rs_settings.get_int('GAR_BATCH_LIMIT', '50000')
SCHEMA_NAME = rs_settings.get_str('GAR_DB_SCHEMA', 'rs')
LOG_TABLE = rs_settings.get_str('GAR_LOG_TABLE', 'nsi_gar_import_log')
MAX_CONCURRENT_FILES = rs_settings.get_int('GAR_MAX_CONCURRENT_FILES', '4')

BASE_FIAS_PATH = Path(rs_settings.get_str('GAR_WORK_DIR', '/data/tmp'))
REGIONS_TO_EXTRACT = set(parse_csv_env('GAR_REGIONS', '45'))
FOLDERS = parse_csv_env('GAR_FOLDERS', 'public,45')


def get_db_config() -> dict:
    """Читает параметры БД из переменных окружения в момент запуска."""
    return {
        'user': rs_settings.get_str('GAR_DB_USER'),
        'password': rs_settings.get_str('GAR_DB_PASSWORD'),
        'database': rs_settings.get_str('GAR_DB_NAME'),
        'host': rs_settings.get_str('GAR_DB_HOST'),
        'port': rs_settings.get_int('GAR_DB_PORT', '5432'),
        'min_size': rs_settings.get_int('GAR_DB_POOL_MIN', '2'),
        'max_size': rs_settings.get_int('GAR_DB_POOL_MAX', '6'),
        'server_settings': {
            'search_path': f'{SCHEMA_NAME}, public',
        },
    }


def to_uuid(value: Optional[str]) -> Optional[uuid.UUID]:
    """Преобразует строку GUID из XML в uuid.UUID (или None для пустого значения)."""
    if not value:
        return None
    stripped = value.strip()
    return uuid.UUID(stripped) if stripped else None


MAPPING_FUNCS = {
    'i': to_int,
    's': lambda x: x or '-',
    'd': to_date,
    'b': to_boolean,
    'u': to_uuid,
}

# Ключи без расширения .XML, чтобы матчить и очищенные имена, и сырые с датой и GUID
FILE_CONFIGS = {
    "AS_HOUSE_TYPES": {
        "table": "nsi_gar_house_types",
        "fields": [
            ("ID", "i"),
            ("NAME", "s"),
            ("SHORTNAME", "s"),
            ("DESC", "s"),
            ("ISACTIVE", "b"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
        ],
        "fields_db": [
            "id",
            "name",
            "short_name",
            "desc",
            "is_active",
            "update_date",
            "start_date",
            "end_date",
        ],
        "tags": ("HOUSETYPE",),
    },
    "AS_ADDHOUSE_TYPES": {
        "table": "nsi_gar_addhouse_types",
        "fields": [
            ("ID", "i"),
            ("NAME", "s"),
            ("SHORTNAME", "s"),
            ("DESC", "s"),
            ("ISACTIVE", "b"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
        ],
        "fields_db": [
            "id",
            "name",
            "short_name",
            "desc",
            "is_active",
            "update_date",
            "start_date",
            "end_date",
        ],
        "tags": ("HOUSETYPE",),
    },
    "AS_ADDR_OBJ_TYPES": {
        "table": "nsi_gar_address_object_type",
        "fields": [
            ("ID", "i"),
            ("LEVEL", "i"),
            ("NAME", "s"),
            ("SHORTNAME", "s"),
            ("DESC", "s"),
            ("ISACTIVE", "b"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
        ],
        "fields_db": [
            "id",
            "level",
            "name",
            "short_name",
            "desc",
            "is_active",
            "update_date",
            "start_date",
            "end_date",
        ],
        "tags": ("ADDRESSOBJECTTYPE",),
    },
    "AS_ROOM_TYPES": {
        "table": "nsi_gar_room_types",
        "fields": [
            ("ID", "i"),
            ("NAME", "s"),
            ("SHORTNAME", "s"),
            ("DESC", "s"),
            ("ISACTIVE", "b"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
        ],
        "fields_db": [
            "id",
            "name",
            "short_name",
            "desc",
            "is_active",
            "update_date",
            "start_date",
            "end_date",
        ],
        "tags": ("ROOMTYPE",),
    },
    "AS_APARTMENT_TYPES": {
        "table": "nsi_gar_apartment_types",
        "fields": [
            ("ID", "i"),
            ("NAME", "s"),
            ("SHORTNAME", "s"),
            ("DESC", "s"),
            ("ISACTIVE", "b"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
        ],
        "fields_db": [
            "id",
            "name",
            "short_name",
            "desc",
            "is_active",
            "update_date",
            "start_date",
            "end_date",
        ],
        "tags": ("APARTMENTTYPE",),
    },
    "AS_OBJECT_LEVELS": {
        "table": "nsi_gar_object_level",
        "fields": [
            ("LEVEL", "i"),
            ("NAME", "s"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
            ("UPDATEDATE", "d"),
            ("ISACTIVE", "b"),
        ],
        "fields_db": [
            "level", "name", "start_date", "end_date", "update_date", "is_active",
        ],
        "tags": ("OBJECTLEVEL",),
        "id": "level",
    },
    "AS_OPERATION_TYPES": {
        "table": "nsi_gar_operation_types",
        "fields": [
            ("ID", "i"), ("NAME", "s"), ("ISACTIVE", "b"),
            ("UPDATEDATE", "d"), ("STARTDATE", "d"), ("ENDDATE", "d"),
        ],
        "fields_db": [
            "id", "name", "is_active", "update_date", "start_date", "end_date",
        ],
        "tags": ("OPERATIONTYPE",),
    },
    "AS_PARAM_TYPES": {
        "table": "nsi_gar_param_types",
        "fields": [
            ("ID", "i"), ("NAME", "s"), ("CODE", "s"), ("DESC", "s"), ("ISACTIVE", "b"),
            ("UPDATEDATE", "d"), ("STARTDATE", "d"), ("ENDDATE", "d"),
        ],
        "fields_db": [
            "id",
            "name",
            "code",
            "desc",
            "is_active",
            "update_date",
            "start_date",
            "end_date",
        ],
        "tags": ("PARAMTYPE",),
    },
    "AS_NORMATIVE_DOC": {
        "table": "nsi_gar_normative_doc",
        "fields": [
            ("ID", "i"), ("NAME", "s"),
        ],
        "fields_db": [
            "id", "name",
        ],
        "tags": ("NDOCKIND",),
    },
    "AS_NORMATIVE_DOCS": {
        "table": "nsi_gar_normative_docs",
        "fields": [
            ("ID", "i"),
            ("NAME", "s"),
            ("DATE", "d"),
            ("NUMBER", "s"),
            ("UPDATEDATE", "d"),
            ("ORGNAME", "s"),
            ("REGNUMBER", "s"),
            ("REGDATE", "d"),
            ("ACCDATE", "d"),
            ("COMMENT", "s"),
            ("KIND", "i"),
            ("TYPE", "i"),
        ],
        "fields_db": [
            "id",
            "name",
            "date",
            "number",
            "update_date",
            "org_name",
            "reg_num",
            "reg_date",
            "acc_date",
            "comment",
            "kind_id",
            "type_id",
        ],
        "tags": ("NORMDOC",),
    },
    "AS_NORMATIVE_DOCS_KINDS": {
        "table": "nsi_gar_normative_docs_kings",
        "fields": [
            ("ID", "i"), ("NAME", "s"),
        ],
        "fields_db": [
            "id", "name",
        ],
        "tags": ("NDOCKIND",),
    },
    "AS_NORMATIVE_DOCS_TYPES": {
        "table": "nsi_gar_normative_docs_types",
        "fields": [
            ("ID", "i"), ("NAME", "s"),
        ],
        "fields_db": [
            "id", "name",
        ],
        "tags": ("NDOCTYPE",),
    },
    "AS_CARPLACES_PARAMS": {
        "table": "nsi_gar_car_places_params",
        "fields": [
            ("ID", "i"),
            ("OBJECTID", "i"),
            ("CHANGEID", "i"),
            ("VALUE", "s"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
            ("TYPEID", "i"),
            ("CHANGEIDEND", "i"),
        ],
        "fields_db": [
            "id",
            "object_id",
            "change_id",
            "value",
            "update_date",
            "start_date",
            "end_date",
            "type_id",
            "change_id_end",
        ],
        "tags": ("PARAM",),
    },
    "AS_ADDR_OBJ_PARAMS": {
        "table": "nsi_gar_address_object_params",
        "fields": [
            ("ID", "i"),
            ("OBJECTID", "i"),
            ("CHANGEID", "i"),
            ("VALUE", "s"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
            ("TYPEID", "i"),
            ("CHANGEIDEND", "i"),
        ],
        "fields_db": [
            "id",
            "object_id",
            "change_id",
            "value",
            "update_date",
            "start_date",
            "end_date",
            "type_id",
            "change_id_end",
        ],
        "tags": ("PARAM",),
    },
    "AS_ADDR_OBJ_DIVISION": {
        "table": "nsi_gar_address_object_division",
        "fields": [
            # В стандартной схеме ГАР атрибут называется CHANGEID (ранее было
            # CHANGEIDEND)
            ("ID", "i"), ("PARENTID", "i"), ("CHILDID", "i"), ("CHANGEID", "i"),
        ],
        "fields_db": [
            "id", "parent_id", "child_id", "change_id",
        ],
        "tags": ("ITEM",),
    },
    "AS_ADDR_OBJ": {
        "table": "nsi_gar_address_objects",
        "fields": [
            ("ID", "i"),
            ("OBJECTID", "i"),
            ("OBJECTGUID", "u"),
            ("CHANGEID", "i"),
            ("NAME", "s"),
            ("TYPENAME", "s"),
            ("PREVID", "i"),
            ("NEXTID", "i"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
            ("ISACTUAL", "b"),
            ("ISACTIVE", "b"),
            ("LEVEL", "i"),
            ("OPERTYPEID", "i"),
        ],
        "fields_db": [
            "id",
            "object_id",
            "object_guid",
            "change_id",
            "name",
            "type_name",
            "prev_id",
            "next_id",
            "update_date",
            "start_date",
            "end_date",
            "is_actual",
            "is_active",
            "level_type_id",
            "operation_type_id",
        ],
        "tags": ("OBJECT",),
    },
    "AS_CHANGE_HISTORY": {
        "table": "nsi_gar_change_history",
        "fields": [
            ("CHANGEID", "i"),
            ("OBJECTID", "i"),
            ("ADROBJECTID", "u"),
            ("NDOCID", "i"),
            ("CHANGEDATE", "d"),
            ("OPERTYPEID", "i"),
        ],
        "fields_db": [
            "change_id",
            "object_id",
            "adr_object_id",
            "normative_docs_id",
            "change_date",
            "oper_type_id",
        ],
        "tags": ("ITEM",),
        "id": "change_id",
    },
    "AS_REESTR_OBJECTS": {
        "table": "nsi_gar_reestr_objects",
        "fields": [
            ("OBJECTID", "i"),
            ("OBJECTGUID", "u"),
            ("CHANGEID", "i"),
            ("ISACTIVE", "b"),
            ("LEVELID", "i"),
            ("CREATEDATE", "d"),
            ("UPDATEDATE", "d"),
        ],
        "fields_db": [
            "object_id",
            "object_guid",
            "change_id",
            "is_active",
            "level_id",
            "create_date",
            "update_date",
        ],
        "tags": ("OBJECT",),
        "id": "object_id",
    },
    "AS_ADM_HIERARCHY": {
        "table": "nsi_gar_adm_hierarchy",
        "fields": [
            ("ID", "i"),
            ("OBJECTID", "i"),
            ("PARENTOBJID", "i"),
            ("CHANGEID", "i"),
            ("REGIONCODE", "s"),
            ("AREACODE", "s"),
            ("CITYCODE", "s"),
            ("PLACECODE", "s"),
            ("PLANCODE", "s"),
            ("STREETCODE", "s"),
            ("PREVID", "i"),
            ("NEXTID", "i"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
            ("ISACTIVE", "b"),
            ("PATH", "s"),
        ],
        "fields_db": [
            "id",
            "object_id",
            "parent_obj_id",
            "change_id",
            "region_code",
            "area_code",
            "city_code",
            "place_code",
            "plan_code",
            "street_code",
            "prev_id",
            "next_id",
            "update_date",
            "start_date",
            "end_date",
            "is_active",
            "path",
        ],
        "tags": ("ITEM",),
    },
    "AS_MUN_HIERARCHY": {
        "table": "nsi_gar_mun_hierarchy",
        "fields": [
            ("ID", "i"),
            ("OBJECTID", "i"),
            ("PARENTOBJID", "i"),
            ("CHANGEID", "i"),
            ("OKTMO", "s"),
            ("PREVID", "i"),
            ("NEXTID", "i"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
            ("ISACTIVE", "b"),
            ("PATH", "s"),
        ],
        "fields_db": [
            "id",
            "object_id",
            "parent_obj_id",
            "change_id",
            "oktmo",
            "prev_id",
            "next_id",
            "update_date",
            "start_date",
            "end_date",
            "is_active",
            "path",
        ],
        "tags": ("ITEM",),
    },
    "AS_HOUSES": {
        "table": "nsi_gar_houses",
        "fields": [
            ("ID", "i"),
            ("OBJECTID", "i"),
            ("OBJECTGUID", "u"),
            ("CHANGEID", "i"),
            ("HOUSENUM", "s"),
            ("ADDNUM1", "s"),
            ("ADDNUM2", "s"),
            ("PREVID", "i"),
            ("NEXTID", "i"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
            ("ISACTUAL", "b"),
            ("ISACTIVE", "b"),
            ("OPERTYPEID", "i"),
            ("HOUSETYPE", "i"),
        ],
        "fields_db": [
            "id",
            "object_id",
            "object_guid",
            "change_id",
            "house_num",
            "addnum1",
            "addnum2",
            "prev_id",
            "next_id",
            "update_date",
            "start_date",
            "end_date",
            "is_actual",
            "is_active",
            "operation_type_id",
            "house_type_id",
        ],
        "tags": ("HOUSE",),
    },
    "AS_HOUSES_PARAMS": {
        "table": "nsi_gar_houses_params",
        "fields": [
            ("ID", "i"),
            ("OBJECTID", "i"),
            ("CHANGEID", "i"),
            ("CHANGEIDEND", "i"),
            ("VALUE", "s"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
            ("TYPEID", "i"),
        ],
        "fields_db": [
            "id", "object_id", "change_id", "change_id_end", "value", "update_date",
            "start_date", "end_date", "type_id",
        ],
        "tags": ("PARAM",),
    },
    "AS_STEADS_PARAMS": {
        "table": "nsi_gar_steads_params",
        "fields": [
            ("ID", "i"),
            ("OBJECTID", "i"),
            ("CHANGEID", "i"),
            ("CHANGEIDEND", "i"),
            ("VALUE", "s"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
            ("TYPEID", "i"),
        ],
        "fields_db": [
            "id", "object_id", "change_id", "change_id_end", "value", "update_date",
            "start_date", "end_date", "type_id",
        ],
        "tags": ("PARAM",),
    },
    "AS_ROOMS": {
        "table": "nsi_gar_rooms",
        "fields": [
            ("ID", "i"),
            ("OBJECTID", "i"),
            ("CHANGEID", "i"),
            ("OBJECTGUID", "u"),
            ("NUMBER", "s"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
            ("ROOMTYPE", "i"),
            ("OPERTYPEID", "i"),
            ("ISACTUAL", "b"),
            ("ISACTIVE", "b"),
        ],
        "fields_db": [
            "id",
            "object_id",
            "change_id",
            "object_guid",
            "room_number",
            "update_date",
            "start_date",
            "end_date",
            "room_type_id",
            "oper_type_id",
            "is_actual",
            "is_active",
        ],
        "tags": ("ROOM",),
    },
    "AS_STEADS": {
        "table": "nsi_gar_steads",
        "fields": [
            ("ID", "i"),
            ("OBJECTID", "i"),
            ("CHANGEID", "i"),
            ("OBJECTGUID", "u"),
            ("NUMBER", "s"),
            ("PREVID", "i"),
            ("NEXTID", "i"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
            ("OPERTYPEID", "i"),
            ("ISACTUAL", "b"),
            ("ISACTIVE", "b"),
        ],
        "fields_db": [
            "id",
            "object_id",
            "change_id",
            "object_guid",
            "number",
            "prev_id",
            "next_id",
            "update_date",
            "start_date",
            "end_date",
            "oper_type_id",
            "is_actual",
            "is_active",
        ],
        "tags": ("STEAD",),
    },
    "AS_CARPLACES": {
        "table": "nsi_gar_car_places",
        "fields": [
            ("ID", "i"),
            ("OBJECTID", "i"),
            ("CHANGEID", "i"),
            ("OBJECTGUID", "u"),
            ("NUMBER", "s"),
            ("PREVID", "i"),
            ("NEXTID", "i"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
            ("OPERTYPEID", "i"),
            ("ISACTUAL", "b"),
            ("ISACTIVE", "b"),
        ],
        "fields_db": [
            "id",
            "object_id",
            "change_id",
            "object_guid",
            "number",
            "prev_id",
            "next_id",
            "update_date",
            "start_date",
            "end_date",
            "oper_type_id",
            "is_actual",
            "is_active",
        ],
        "tags": ("CARPLACE",),
    },
    "AS_ROOMS_PARAMS": {
        "table": "nsi_gar_rooms_params",
        "fields": [
            ("ID", "i"),
            ("OBJECTID", "i"),
            ("CHANGEID", "i"),
            ("CHANGEIDEND", "i"),
            ("VALUE", "s"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
            ("TYPEID", "i"),
        ],
        "fields_db": [
            "id", "object_id", "change_id", "change_id_end", "value", "update_date",
            "start_date", "end_date", "type_id",
        ],
        "tags": ("PARAM",),
    },
    "AS_APARTMENTS": {
        "table": "nsi_gar_apartments",
        "fields": [
            ("ID", "i"),
            ("OBJECTID", "i"),
            ("OBJECTGUID", "u"),
            ("CHANGEID", "i"),
            ("NUMBER", "s"),
            ("PREVID", "i"),
            ("NEXTID", "i"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
            ("ISACTUAL", "b"),
            ("ISACTIVE", "b"),
            ("APARTTYPE", "i"),
            ("OPERTYPEID", "i"),
        ],
        "fields_db": [
            "id",
            "object_id",
            "object_guid",
            "change_id",
            "number",
            "prev_id",
            "next_id",
            "update_date",
            "start_date",
            "end_date",
            "is_actual",
            "is_active",
            "apart_type_id",
            "oper_type_id",
        ],
        "tags": ("APARTMENT",),
    },
    "AS_APARTMENTS_PARAMS": {
        "table": "nsi_gar_apartment_params",
        "fields": [
            ("ID", "i"),
            ("OBJECTID", "i"),
            ("CHANGEID", "i"),
            ("CHANGEIDEND", "i"),
            ("VALUE", "s"),
            ("UPDATEDATE", "d"),
            ("STARTDATE", "d"),
            ("ENDDATE", "d"),
            ("TYPEID", "i"),
        ],
        "fields_db": [
            "id", "object_id", "change_id", "change_id_end", "value", "update_date",
            "start_date", "end_date", "type_id",
        ],
        "tags": ("PARAM",),
    },
}

# Этапы загрузки внутри папки: справочники гарантированно коммитятся до зависимых таблиц
LOAD_STAGES = {
    # 0. Базовые справочники (без внешних ключей)
    "AS_OBJECT_LEVELS": 0,
    "AS_HOUSE_TYPES": 0,
    "AS_ADDHOUSE_TYPES": 0,
    "AS_ROOM_TYPES": 0,
    "AS_APARTMENT_TYPES": 0,
    "AS_OPERATION_TYPES": 0,
    "AS_PARAM_TYPES": 0,
    "AS_NORMATIVE_DOC": 0,
    "AS_NORMATIVE_DOCS_KINDS": 0,
    "AS_NORMATIVE_DOCS_TYPES": 0,
    # 1. Зависимые справочники и нормативные документы
    "AS_ADDR_OBJ_TYPES": 1,
    "AS_NORMATIVE_DOCS": 1,
    # 2. Реестр, основные объекты и иерархии
    "AS_REESTR_OBJECTS": 2,
    "AS_ADDR_OBJ": 2,
    "AS_ADDR_OBJ_DIVISION": 2,
    "AS_ADM_HIERARCHY": 2,
    "AS_MUN_HIERARCHY": 2,
    "AS_HOUSES": 2,
    "AS_APARTMENTS": 2,
    "AS_ROOMS": 2,
    "AS_STEADS": 2,
    "AS_CARPLACES": 2,
    # 3. Параметры и история изменений
    "AS_CHANGE_HISTORY": 3,
    "AS_ADDR_OBJ_PARAMS": 3,
    "AS_HOUSES_PARAMS": 3,
    "AS_APARTMENTS_PARAMS": 3,
    "AS_ROOMS_PARAMS": 3,
    "AS_STEADS_PARAMS": 3,
    "AS_CARPLACES_PARAMS": 3,
}

SORTED_CONFIGS = sorted(FILE_CONFIGS.items(), key=lambda x: len(x[0]), reverse=True)


def match_file_key(file_path: Path) -> Optional[str]:
    """Возвращает ключ из FILE_CONFIGS для файла (поддерживает и AS_HOUSES.XML,
    и AS_HOUSES_20260505_GUID.XML)."""
    stem_upper = file_path.stem.upper()
    for key, _ in SORTED_CONFIGS:
        if stem_upper == key or stem_upper.startswith(f"{key}_"):
            return key
    return None


def get_file_config(file_path: Path) -> Optional[dict]:
    """Подбирает конфиг по имени файла."""
    key = match_file_key(file_path)
    return FILE_CONFIGS[key] if key else None


def get_file_stage(file_path: Path) -> int:
    """Возвращает номер этапа загрузки по имени файла."""
    key = match_file_key(file_path)
    if not key:
        return 99
    return LOAD_STAGES.get(key, 2)


def get_extraction_path(filename: str, version: str) -> Optional[Path]:
    """Определяет путь для распаковки файла на основе его имени или папки."""
    path_parts = Path(filename).parts
    if len(path_parts) > 1:
        region = path_parts[0]
        if region in REGIONS_TO_EXTRACT:
            return BASE_FIAS_PATH / version / region

    if path_parts[0].upper().startswith('AS_'):
        return BASE_FIAS_PATH / version / "public"

    return None


def validate_version_name(version: str) -> str:
    """Проверяет, что строка версии безопасна для использования в имени папки."""
    if not version or any(ch in version for ch in ('/', '\\', '\x00')) or version in (
            '.',
            '..',
    ):
        raise ValueError(f"Некорректное значение версии в version.txt: {version!r}")
    return version


def parse_version_date(version: str) -> date:
    """Преобразует строку версии из version.txt в объект date для корректной
    сортировки."""
    for fmt in ("%Y.%m.%d", "%Y-%m-%d", "%d.%m.%Y", "%Y%m%d"):
        try:
            return datetime.strptime(version, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"Не удалось распознать дату из версии '{version}'.")


def read_archive_version(zip_file_path: Path) -> str:
    """Читает версию из файла version* внутри ZIP без полной распаковки."""
    with ZipFile(zip_file_path, 'r') as zip_object:
        for item in zip_object.infolist():
            if Path(item.filename).name.lower().startswith('version'):
                with zip_object.open(item.filename, 'r') as f:
                    return f.readline().decode('utf-8-sig').strip()
    return ''


def extract_fias_contents(zip_file_path: Path, version: Optional[str] = None) -> str:
    """Распаковывает только XML-файлы нужных регионов в BASE_FIAS_PATH / version."""
    with ZipFile(zip_file_path, 'r') as zip_object:
        if not version:
            for item in zip_object.infolist():
                if Path(item.filename).name.lower().startswith('version'):
                    with zip_object.open(item.filename, 'r') as f:
                        version = f.readline().decode('utf-8-sig').strip()
                    break

        version = validate_version_name(version)
        logger.info(f"Распаковка архива {zip_file_path.name}, версия {version}...")

        for item in zip_object.infolist():
            if item.is_dir():
                continue

            item_path = Path(item.filename)
            if item_path.suffix.lower() != '.xml':
                continue

            target_dir = get_extraction_path(item.filename, version)
            if not target_dir:
                continue

            parts = item_path.stem.split('_')
            clean_name = "_".join(parts[:-2]) if len(parts) > 2 else item_path.stem
            target_path = target_dir / f"{clean_name}{item_path.suffix}"

            target_dir.mkdir(parents=True, exist_ok=True)
            logger.info(f"Распаковка {item_path.name} -> {target_path}")

            with zip_object.open(item.filename) as source, open(
                    target_path,
                    'wb',
            ) as target:
                shutil.copyfileobj(source, target, length=1024 * 1024)

    return version

def handle_processed_zip(
    zip_path: Path,
    delete_zip: bool = False,
    archive_zip_dir: Optional[str] = None,
) -> None:
    """Удаляет или переносит исходный ZIP-архив после успешной загрузки в БД."""
    if not zip_path.exists():
        return

    try:
        if archive_zip_dir:
            dest_dir = Path(archive_zip_dir)
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_path = dest_dir / zip_path.name

            # Защита от перезаписи/удаления самого себя
            if zip_path.resolve() == dest_path.resolve():
                return
            # На Windows shutil.move не перезаписывает существующий файл
            if dest_path.exists():
                dest_path.unlink()

            shutil.move(str(zip_path), str(dest_path))
            logger.info(f"Архив перемещён: {zip_path} -> {dest_path}")
        elif delete_zip:
            zip_path.unlink()
            logger.info(f"Архив удалён: {zip_path}")
    except OSError as e:
        logger.warning(f"Не удалось удалить/переместить архив {zip_path}: {e}")


def cleanup_extracted_dir(version: str) -> None:
    """Безопасно удаляет папку BASE_FIAS_PATH / version с распакованными XML."""
    base_dir = BASE_FIAS_PATH.resolve()
    target_dir = (BASE_FIAS_PATH / version).resolve()

    if target_dir == base_dir or base_dir not in target_dir.parents:
        raise ValueError(f"Небезопасный путь для удаления: {target_dir}")

    if not target_dir.exists():
        return

    try:
        shutil.rmtree(target_dir)
        logger.info(f"Временная папка с XML удалена: {target_dir}")
    except OSError as e:
        logger.warning(f"Не удалось удалить временную папку {target_dir}: {e}")


async def process_xml(pool: asyncpg.Pool, file_path: Path) -> Optional[int]:
    """Загрузка одного XML-файла с детерминированным DISTINCT ON и защитой от старых
    дельт."""
    config = get_file_config(file_path)
    if not config:
        logger.warning(f"Пропуск: нет конфига для {file_path.name}")
        return None

    columns = [f.lower() for f in config["fields_db"]]
    id_key = config.get("id", "id").lower()
    temp_table = f"loading_{config['table']}_{uuid.uuid4().hex[:8]}"
    count = 0

    async with pool.acquire() as conn:
        logger.info(f"Начинаю грузить: {file_path.name}")
        await conn.execute(
            f"CREATE UNLOGGED TABLE {SCHEMA_NAME}.{temp_table} (LIKE {SCHEMA_NAME}."
            f"{config['table']})",
        )

        try:
            batch = []

            # Явное закрытие файла гарантирует освобождение дескриптора на Windows до
            # cleanup
            with open(file_path, 'rb') as xml_file:
                context = etree.iterparse(xml_file, events=('end',), tag=config['tags'])

                for _, elem in context:
                    row = [
                        MAPPING_FUNCS[func_type](elem.get(attr_name))
                        for attr_name, func_type in config["fields"]
                    ]
                    batch.append(row)

                    if len(batch) >= LIMIT:
                        await conn.copy_records_to_table(
                            temp_table,
                            schema_name=SCHEMA_NAME,
                            records=batch,
                            columns=columns,
                        )
                        count += len(batch)
                        logger.info(f"Загружено в {temp_table}: {count} строк...")
                        batch.clear()

                    elem.clear()
                    while elem.getprevious() is not None:
                        del elem.getparent()[0]

            if batch:
                await conn.copy_records_to_table(
                    temp_table,
                    schema_name=SCHEMA_NAME,
                    records=batch,
                    columns=columns,
                )
                count += len(batch)
                batch.clear()

            if count == 0:
                logger.info(f"Пустой файл (0 записей): {file_path.name}")
                return 0

            cols_str = ", ".join(f'"{c}"' for c in columns)
            update_str = ", ".join(
                f'"{c}" = EXCLUDED."{c}"' for c in columns if c != id_key
            )

            freshness_cols = [
                c for c in ("update_date", "change_date", "change_id")
                if c in columns and c != id_key
            ]

            if freshness_cols:
                order_clause = (
                    f'ORDER BY "{id_key}", '
                    + ", ".join(f'"{c}" DESC NULLS LAST' for c in freshness_cols)
                )
                main_col = freshness_cols[0]
                if main_col in (
                        "update_date",
                        "change_date",
                ) and "change_id" in freshness_cols:
                    where_clause = (
                        f'WHERE t."{main_col}" IS NULL '
                        f'OR EXCLUDED."{main_col}" > t."{main_col}" '
                        f'OR (EXCLUDED."{main_col}" = t."{main_col}" '
                        f'AND COALESCE(EXCLUDED."change_id", 0) >= COALESCE('
                        f't."change_id", 0))'
                    )
                else:
                    where_clause = (
                        f'WHERE t."{main_col}" IS NULL '
                        f'OR EXCLUDED."{main_col}" >= t."{main_col}"'
                    )
            else:
                order_clause = f'ORDER BY "{id_key}"'
                where_clause = ""

            logger.info(
                f"Слияние {SCHEMA_NAME}.{temp_table} -> {SCHEMA_NAME}."
                f"{config['table']} ({count} строк)...",
            )

            await conn.execute(
                f"""
                INSERT INTO {SCHEMA_NAME}.{config['table']} AS t ({cols_str})
                SELECT DISTINCT ON ("{id_key}") {cols_str}
                FROM {SCHEMA_NAME}.{temp_table}
                {order_clause}
                ON CONFLICT ("{id_key}") DO UPDATE SET {update_str}
                {where_clause}
            """,
            )

            return count

        except Exception as err_process:
            logger.error(
                f"Ошибка при обработке {file_path.name} ({temp_table}): {err_process}",
            )
            raise

        finally:
            await conn.execute(f"DROP TABLE IF EXISTS {SCHEMA_NAME}.{temp_table}")
            logger.info(f"Готово: {file_path.name}")


async def load_gar_archive(
    zip_file_path: str,
    clean_start: bool = False,
    refresh_view: bool = True,
    force: bool = False,
    cleanup: bool = True,
    delete_zip: bool = False,
    archive_zip_dir: Optional[str] = None,
    pool: Optional[asyncpg.Pool] = None,
) -> bool:
    """
    Единая операция: проверка версии в nsi_gar_import_log -> распаковка -> поэтапная
    загрузка XML
    -> пересборка витрины -> удаление распакованных XML (если cleanup=True и загрузка
    успешна).
    Возвращает True, если загрузка выполнена, и False, если версия уже загружена ранее.
    """
    start_time = time.time()
    zip_path = Path(zip_file_path)

    if not zip_path.exists():
        raise FileNotFoundError(f"Архив не найден: {zip_path}")

    version = validate_version_name(
        await asyncio.to_thread(read_archive_version, zip_path),
    )
    load_type = 'full' if clean_start else 'delta'
    files_processed = 0
    total_rows = 0
    log_id = None
    own_pool = pool is None

    if own_pool:
        pool = await asyncpg.create_pool(**get_db_config(), command_timeout=3600)

    try:
        # 1. Проверяем журнал загрузок ДО распаковки
        async with pool.acquire() as conn:
            existing_status = await conn.fetchval(
                f"SELECT status FROM {SCHEMA_NAME}.{LOG_TABLE} WHERE version = $1",
                version,
            )

        if existing_status == 'success' and not (force or clean_start):
            logger.info(f"Версия {version} уже успешно загружена — пропуск.")
            return False

        # 2. Распаковываем архив (до очистки БД, чтобы битый ZIP не удалил рабочие
        # данные)
        await asyncio.to_thread(extract_fias_contents, zip_path, version)
        base_path = BASE_FIAS_PATH / version

        # 3. Полная очистка при необходимости
        if clean_start:
            logger.info(
                "ВНИМАНИЕ: Запущена полная очистка таблиц ГАР перед импортом...",
            )
            async with pool.acquire() as conn:
                await conn.execute(f"CALL {SCHEMA_NAME}.prc_truncate_gar_tables();")
            logger.info("Очистка завершена.")
        else:
            logger.info(f"Режим дельты: обновление данных (версия {version}).")

        # 4. Фиксируем старт в журнале (явно заполняем все NOT NULL поля модели Django)
        async with pool.acquire() as conn:
            log_id = await conn.fetchval(
                f"""
                INSERT INTO {SCHEMA_NAME}.{LOG_TABLE}
                    (version, archive_name, load_type, status, files_processed, 
                    rows_loaded, error_message, started_at)
                VALUES ($1, $2, $3, 'started', 0, 0, '', NOW())
                ON CONFLICT (version) DO UPDATE SET
                    archive_name = EXCLUDED.archive_name,
                    load_type = EXCLUDED.load_type,
                    status = 'started',
                    files_processed = 0,
                    rows_loaded = 0,
                    duration_sec = NULL,
                    error_message = '',
                    started_at = NOW(),
                    finished_at = NULL
                RETURNING id
                """,
                version,
                zip_path.name,
                load_type,
            )

        # 5. Поэтапная загрузка XML-файлов по папкам (справочники до зависимых таблиц)
        errors = []
        sem = asyncio.Semaphore(MAX_CONCURRENT_FILES)

        async def sem_task(file_path: Path):
            async with sem:
                return await process_xml(pool, file_path)

        for folder in FOLDERS:
            current_path = base_path / folder
            if not current_path.exists():
                logger.warning(f"Путь не найден, пропускаю: {current_path}")
                continue

            xml_files = [
                p for p in current_path.iterdir()
                if p.is_file() and p.suffix.lower() == '.xml'
            ]
            logger.info(
                f"Папка {folder}: найдено файлов для обработки: {len(xml_files)}",
            )

            if not xml_files:
                continue

            stages: Dict[int, List[Path]] = {}
            for f in xml_files:
                stages.setdefault(get_file_stage(f), []).append(f)

            for stage_num in sorted(stages):
                stage_files = stages[stage_num]
                logger.info(
                    f"Папка {folder}, этап {stage_num}: файлов {len(stage_files)}",
                )

                results = await asyncio.gather(
                    *(sem_task(f) for f in stage_files),
                    return_exceptions=True,
                )

                for file_path, result in zip(stage_files, results):
                    if isinstance(result, Exception):
                        errors.append(f"{file_path.name}: {result}")
                    elif result is not None:
                        files_processed += 1
                        total_rows += result

                if errors:
                    break

            if errors:
                break

            logger.info(f"Папка {folder} обработана.")

        if errors:
            raise RuntimeError("Ошибки при загрузке файлов: " + "; ".join(errors))

        # 6. Пересборка поисковой витрины
        if refresh_view:
            logger.info("Все регионы загружены. Начинаю сборку поисковой витрины...")
            async with pool.acquire() as conn:
                await conn.execute(
                    f"CALL {SCHEMA_NAME}.prc_refresh_address_search_data_a();",
                )
            logger.info("Поисковая витрина успешно обновлена!")

        # 7. Фиксируем успех в журнале
        duration = int(time.time() - start_time)
        async with pool.acquire() as conn:
            await conn.execute(
                f"""
                UPDATE {SCHEMA_NAME}.{LOG_TABLE}
                SET status = 'success',
                    files_processed = $2,
                    rows_loaded = $3,
                    duration_sec = $4,
                    finished_at = NOW()
                WHERE id = $1
                """,
                log_id,
                files_processed,
                total_rows,
                duration,
            )

        # 8. Удаляем распакованные XML только после успешного импорта
        if cleanup:
            await asyncio.to_thread(cleanup_extracted_dir, version)

        # 9. Удаляем или переносим исходный ZIP (только при явном флаге)
        if delete_zip or archive_zip_dir:
            await asyncio.to_thread(
                handle_processed_zip,
                zip_path,
                delete_zip,
                archive_zip_dir
            )

        return True

    except (BadZipFile, Exception) as e:
        duration = int(time.time() - start_time)
        logger.error(
            f"Критическая ошибка импорта ({zip_path.name}, версия {version}): {e}",
        )
        if log_id is not None and pool is not None:
            async with pool.acquire() as conn:
                await conn.execute(
                    f"""
                    UPDATE {SCHEMA_NAME}.{LOG_TABLE}
                    SET status = 'error',
                        files_processed = $2,
                        rows_loaded = $3,
                        duration_sec = $4,
                        error_message = $5,
                        finished_at = NOW()
                    WHERE id = $1
                    """,
                    log_id,
                    files_processed,
                    total_rows,
                    duration,
                    str(e)[:4000],
                )
        raise

    finally:
        total_duration = int(time.time() - start_time)
        if own_pool and pool is not None:
            await pool.close()
            logger.info(
                f"Пул соединений закрыт. Общее время: "
                f"{timedelta(seconds=total_duration)}",
            )
        else:
            logger.info(
                f"Архив {zip_path.name} ({version}) завершён за "
                f"{timedelta(seconds=total_duration)}",
            )


async def load_gar_deltas_dir(
    dir_path: str,
    refresh_view: bool = True,
    force: bool = False,
    cleanup: bool = True,
    skip_older_than_latest: bool = True,
    delete_zip: bool = False,
    archive_zip_dir: Optional[str] = None,
) -> List[str]:
    """
    Пакетная загрузка ZIP-архивов дельт из указанной папки строго по возрастанию даты
    из version.txt.
    Пропускает успешно загруженные версии и (по умолчанию) версии старше последней
    загруженной.
    После каждой успешной дельты удаляет её распакованные XML (если cleanup=True).
    Один раз пересобирает витрину после успешного применения всех новых дельт.
    """
    deltas_dir = Path(dir_path)
    if not deltas_dir.exists() or not deltas_dir.is_dir():
        raise NotADirectoryError(f"Папка с дельтами не найдена: {deltas_dir}")

    zip_files = [
        p for p in deltas_dir.iterdir()
        if p.is_file() and p.suffix.lower() == '.zip'
    ]
    if not zip_files:
        logger.info(f"В папке {deltas_dir} ZIP-архивы не найдены.")
        return []

    # 1. Читаем version.txt из каждого архива до начала загрузки
    archives: List[Tuple[date, str, Path]] = []
    seen_versions: Dict[str, Path] = {}

    for zip_path in zip_files:
        try:
            version = validate_version_name(
                await asyncio.to_thread(read_archive_version, zip_path),
            )
        except BadZipFile as e:
            raise BadZipFile(f"Повреждённый ZIP-архив: {zip_path.name}") from e

        version_date = parse_version_date(version)

        if version in seen_versions:
            raise ValueError(
                f"Найдены два архива с одинаковой версией {version}: "
                f"{seen_versions[version].name} и {zip_path.name}.",
            )
        seen_versions[version] = zip_path
        archives.append((version_date, version, zip_path))

    # 2. Сортируем строго по дате версии
    archives.sort(key=lambda item: (item[0], item[1]))

    total_start = time.time()
    loaded_versions: List[str] = []
    pool = await asyncpg.create_pool(**get_db_config(), command_timeout=3600)

    try:
        # 3. Загружаем список уже успешно применённых версий
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"SELECT version FROM {SCHEMA_NAME}.{LOG_TABLE} WHERE status = "
                f"'success'",
            )

        success_versions = {row['version'] for row in rows}
        success_dates: List[date] = []
        for v in success_versions:
            try:
                success_dates.append(parse_version_date(v))
            except ValueError:
                logger.warning(
                    f"Не удалось разобрать дату для записи '{v}' в {LOG_TABLE}.",
                )

        max_loaded_date = max(success_dates) if success_dates else None

        # 4. Формируем очередь только из новых дельт
        pending: List[Tuple[date, str, Path]] = []
        for version_date, version, zip_path in archives:
            if not force and version in success_versions:
                logger.info(f"Пропуск {zip_path.name}: версия {version} уже загружена.")
                if delete_zip or archive_zip_dir:
                    await asyncio.to_thread(
                        handle_processed_zip,
                        zip_path,
                        delete_zip,
                        archive_zip_dir
                    )
                continue

            if (not force and skip_older_than_latest and max_loaded_date and
                    version_date < max_loaded_date):
                logger.info(
                    f"Пропуск {zip_path.name}: версия {version} старше последней "
                    f"загруженной ({max_loaded_date}).",
                )
                continue

            pending.append((version_date, version, zip_path))

        if not pending:
            logger.info("Новых дельт для загрузки нет.")
            return []

        queue_str = ", ".join(f"{v} ({p.name})" for _, v, p in pending)
        logger.info(f"К загрузке дельт по порядку ({len(pending)}): {queue_str}")

        # 5. Накатываем строго по очереди; при сбое любой дельты останавливаем цепочку
        for idx, (_, version, zip_path) in enumerate(pending, start=1):
            logger.info(
                f"[{idx}/{len(pending)}] Применяю дельту {version} ({zip_path.name})...",
            )
            applied = await load_gar_archive(
                str(zip_path),
                clean_start=False,
                refresh_view=False,
                force=force,
                cleanup=cleanup,
                delete_zip=delete_zip,
                archive_zip_dir=archive_zip_dir,
                pool=pool,
            )
            if applied:
                loaded_versions.append(version)

        # 6. Один раз пересобираем витрину после всей пачки
        if refresh_view and loaded_versions:
            logger.info(
                f"Все дельты загружены ({len(loaded_versions)} шт.). Пересобираю "
                f"поисковую витрину...",
            )
            async with pool.acquire() as conn:
                await conn.execute(
                    f"CALL {SCHEMA_NAME}.prc_refresh_address_search_data_a();",
                )
            logger.info("Поисковая витрина успешно обновлена!")

        return loaded_versions

    finally:
        await pool.close()
        total_duration = int(time.time() - total_start)
        logger.info(
            f"Пакетная загрузка завершена. Загружено версий: {len(loaded_versions)}. "
            f"Общее время: {timedelta(seconds=total_duration)}",
        )
