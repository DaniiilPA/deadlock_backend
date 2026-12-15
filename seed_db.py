import asyncio
import csv
import logging
from pathlib import Path
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import hash_password
from app.db.models import (
    EquipmentType,
    ProjectType,
    StageTemplate,
    User,
)
from app.db.session import AsyncSessionLocal

logger = logging.getLogger("seed")

SEED_DIR = Path(__file__).resolve().parent

EQUIPMENT_MAP = {
    "BULLDOZER": "bulldozer",
    "DUMP_TRUCK": "dump_truck",
    "EXCAVATOR": "excavator",
    "ROAD_ROLLER": "road_roller",
    "CONCRETE_MIXER": "concrete_mixer",
    "MOBILE_CRANE": "mobile_crane",
    "FLATBED_TRUCK": "truck",
    "TOWER_CRANE": "tower_crane",
    "LOADER_CRANE": "loader_crane",
    "CONCRETE_PUMP": "concrete_pump",
    "SKID_STEER_LOADER": "skid_steer_loader",
    "BACKHOE_LOADER": "backhoe_loader",
    "FRONT_LOADER": "front_loader",
}

EQUIPMENT_DATA: list[tuple[str, str, list[str]]] = [
    ("excavator", "Экскаватор", ["excavator", "digger"]),
    ("dump_truck", "Самосвал", ["dump_truck"]),
    ("bulldozer", "Бульдозер", ["bulldozer", "dozer"]),
    ("road_roller", "Дорожный каток", ["road_roller", "roller"]),
    ("front_loader", "Фронтальный погрузчик", ["front_loader"]),
    ("concrete_mixer", "Автобетоносмеситель", ["concrete_mixer", "mixer"]),
    ("truck", "Грузовик / длинномер", ["truck", "flatbed_truck"]),
    ("mobile_crane", "Автокран", ["mobile_crane"]),
    ("tower_crane", "Башенный кран", ["tower_crane", "crane"]),
    ("loader_crane", "Кран-манипулятор", ["loader_crane"]),
    ("concrete_pump", "Бетононасос", ["concrete_pump"]),
    ("skid_steer_loader", "Мини-погрузчик", ["skid_steer_loader"]),
    ("backhoe_loader", "Экскаватор-погрузчик", ["backhoe_loader"]),
]

PROJECT_TYPE_MAPPING = {
    "RESIDENTIAL": [
        ("residential_building", "Жилой дом", "Многоквартирные жилые здания"),
    ],
    "ADMINISTRATIVE": [
        ("administrative", "Административное здание", "Офисные и муниципальные здания"),
    ],
    "BUSINESS": [
        ("business", "Технопарк и бизнес-центр", "Многофункциональные деловые комплексы"),
        ("parking", "Многоуровневый паркинг", "Гаражи и стояночные комплексы"),
    ],
    "EDUCATION": [
        ("school", "Школа", "Общеобразовательные учреждения"),
    ],
    "KINDERGARTEN": [
        ("kindergarten", "Детский сад", "Дошкольные образовательные учреждения"),
    ],
    "HEALTHCARE": [
        ("hospital", "Больница", "Лечебно-профилактические комплексы"),
        ("polyclinic", "Поликлиника", "Амбулаторные медицинские центры"),
    ],
    "SPORTS_FACILITY": [
        ("sports_complex", "Спортивный комплекс", "Физкультурно-оздоровительные сооружения и бассейны"),
    ],
    "CULTURE": [
        ("culture", "Объект культуры", "Дома культуры, театры и концертные залы"),
    ],
    "ROAD_CONSTRUCTION": [
        ("road", "Автомобильная дорога", "Дорожно-транспортная инфраструктура"),
        ("bridge", "Мостовое сооружение", "Мосты, путепроводы и эстакады"),
    ],
}


def parse_required_equipment(raw_text: str) -> list[dict]:
    """Parse a string like 'BULLDOZER: 1, DUMP_TRUCK: 2'."""
    if not raw_text or not raw_text.strip():
        return []
    result = []
    items = raw_text.split(",")
    for item in items:
        item = item.strip()
        if ":" in item:
            eq_type, count_str = item.split(":", 1)
            eq_type = eq_type.strip().upper()
            try:
                count = int(count_str.strip())
            except ValueError:
                count = 1
            code = EQUIPMENT_MAP.get(eq_type, eq_type.lower())
            result.append({"equipment_type_code": code, "default_count": count})
    return result


def parse_allowed_equipment(raw_text: str) -> list[str]:
    """Parse a string like 'EXCAVATOR, DUMP_TRUCK'."""
    if not raw_text or not raw_text.strip():
        return []
    result = []
    for item in raw_text.split(","):
        item = item.strip().upper()
        if item:
            code = EQUIPMENT_MAP.get(item, item.lower())
            result.append(code)
    return result


async def seed_session(session: AsyncSession, csv_path: Path | None = None) -> None:
    logger.info("Запуск сидирования базы данных...")
    users_data = [
        ("admin@build.ru", "admin12345", "Сергей", "Собянин", ["admin"]),
        ("engineer@build.ru", "engineer123", "Иван", "Инженеров", ["engineer"]),
        ("foreman@build.ru", "foreman123", "Петр", "Прорабов", ["foreman"]),
    ]
    for email, pwd, first_name, last_name, roles in users_data:
        existing = await session.scalar(select(User).where(User.email == email))
        if not existing:
            user = User(
                email=email,
                password_hash=hash_password(pwd),
                first_name=first_name,
                last_name=last_name,
                roles=roles,
            )
            session.add(user)
            logger.info("Создан пользователь: %s (%s)", email, roles)

    for code, name, ml_classes in EQUIPMENT_DATA:
        existing = await session.scalar(select(EquipmentType).where(EquipmentType.code == code))
        if not existing:
            session.add(EquipmentType(code=code, name=name, ml_class_names=ml_classes))
            logger.info("Добавлена техника: %s [%s]", name, code)
        else:
            existing.name = name
            existing.ml_class_names = list(ml_classes)

    for _csv_code, type_variants in PROJECT_TYPE_MAPPING.items():
        for code, name, desc in type_variants:
            existing = await session.scalar(select(ProjectType).where(ProjectType.code == code))
            if not existing:
                session.add(ProjectType(code=code, name=name, description=desc))
                logger.info("Добавлен тип объекта: %s (%s)", name, code)

    await session.flush()

    resolved_csv = csv_path
    if resolved_csv is None:
        candidate = SEED_DIR / "стройка.csv"
        resolved_csv = candidate if candidate.exists() else SEED_DIR / "stages.csv"

    if not resolved_csv.exists():
        await session.commit()
        logger.error("Файл стройка.csv не найден по пути %s!", resolved_csv)
        return

    with resolved_csv.open(mode="r", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))

    logger.info("Прочитано %d строк из %s", len(rows), resolved_csv)

    stages_by_type: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        csv_type = row.get("Тип объекта (project_type_code)", "").strip()
        if not csv_type:
            continue
        stages_by_type.setdefault(csv_type, []).append(row)

    for csv_type, stage_rows in stages_by_type.items():
        db_type_variants = PROJECT_TYPE_MAPPING.get(csv_type, [(csv_type.lower(), csv_type, "")])

        for db_code, _, _ in db_type_variants:
            ptype = await session.scalar(select(ProjectType).where(ProjectType.code == db_code))
            if not ptype:
                continue

            existing_templates = (
                await session.scalars(
                    select(StageTemplate)
                    .where(StageTemplate.type_id == ptype.id)
                    .order_by(StageTemplate.sequence_order.asc(), StageTemplate.id.asc())
                )
            ).all()
            existing_by_order: dict[int, StageTemplate] = {}
            duplicate_templates: list[StageTemplate] = []
            for tmpl in existing_templates:
                if tmpl.sequence_order in existing_by_order:
                    duplicate_templates.append(tmpl)
                else:
                    existing_by_order[tmpl.sequence_order] = tmpl
            for dup in duplicate_templates:
                await session.delete(dup)
            seen_orders: set[int] = set()

            for idx, row in enumerate(stage_rows, start=1):
                seen_orders.add(idx)
                major = row.get("Крупный этап", "").strip()
                sub = row.get("Подэтап СМР", "").strip()
                duration = int(row.get("Длительность (дней)", "7").strip() or 7)
                is_crit = row.get("Критический путь", "").strip().upper() == "TRUE"
                req_eq = parse_required_equipment(row.get("Обязательная техника", ""))
                allowed_eq = parse_allowed_equipment(row.get("Допустимая техника", ""))
                risks = row.get("Контролируемые аномалии и риски (Алерты)", "").strip() or None

                existing_tmpl = existing_by_order.get(idx)
                if existing_tmpl is not None:
                    existing_tmpl.stage_name = major
                    existing_tmpl.substage_name = sub
                    existing_tmpl.default_duration_days = duration
                    existing_tmpl.is_critical_path = is_crit
                    existing_tmpl.allowed_equipment = allowed_eq
                    existing_tmpl.alerts_and_risks = risks
                    existing_tmpl.default_equipment = req_eq
                else:
                    session.add(
                        StageTemplate(
                            type_id=ptype.id,
                            stage_name=major,
                            substage_name=sub,
                            sequence_order=idx,
                            default_duration_days=duration,
                            is_critical_path=is_crit,
                            allowed_equipment=allowed_eq,
                            alerts_and_risks=risks,
                            default_equipment=req_eq,
                        )
                    )

            for old_order, old_tmpl in existing_by_order.items():
                if old_order not in seen_orders:
                    await session.delete(old_tmpl)

            logger.info("Синхронизировано %d этапов для типа ОКС: %s", len(stage_rows), db_code)

    await session.commit()
    logger.info("База успешно наполнена всеми 9 типами строек")


async def seed() -> None:
    async with AsyncSessionLocal() as session:
        await seed_session(session)


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    asyncio.run(seed())
