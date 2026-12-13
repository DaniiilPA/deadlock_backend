import csv
from pathlib import Path

from seed_db import (
    EQUIPMENT_DATA,
    EQUIPMENT_MAP,
    PROJECT_TYPE_MAPPING,
    parse_allowed_equipment,
    parse_required_equipment,
)

BACKEND_ROOT = Path(__file__).resolve().parents[2]
CSV_PATH = BACKEND_ROOT / "стройка.csv"


def test_parse_required_equipment_valid_and_edge_cases():
    assert parse_required_equipment("") == []
    assert parse_required_equipment("   ") == []
    assert parse_required_equipment("BULLDOZER: 1, FLATBED_TRUCK: 2") == [
        {"equipment_type_code": "bulldozer", "default_count": 1},
        {"equipment_type_code": "truck", "default_count": 2},
    ]
    assert parse_required_equipment("EXCAVATOR: bad_int") == [
        {"equipment_type_code": "excavator", "default_count": 1},
    ]


def test_parse_allowed_equipment_valid_and_edge_cases():
    assert parse_allowed_equipment("") == []
    assert parse_allowed_equipment("EXCAVATOR, FLATBED_TRUCK, ") == [
        "excavator",
        "truck",
    ]


def test_stroyka_csv_integrity_and_known_codes():
    assert CSV_PATH.exists(), f"Missing seed CSV file at {CSV_PATH}"

    with CSV_PATH.open(mode="r", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))

    assert len(rows) > 0
    known_equipment_codes = set(EQUIPMENT_MAP.values())
    assert len(known_equipment_codes) == 13

    seen_project_types: set[str] = set()
    for idx, row in enumerate(rows, start=2):
        csv_type = row.get("Тип объекта (project_type_code)", "").strip()
        assert csv_type in PROJECT_TYPE_MAPPING, f"Row {idx}: unknown project_type_code '{csv_type}'"
        seen_project_types.add(csv_type)

        assert row.get("Крупный этап", "").strip(), f"Row {idx}: empty Крупный этап"
        assert row.get("Подэтап СМР", "").strip(), f"Row {idx}: empty Подэтап СМР"

        duration_raw = row.get("Длительность (дней)", "").strip()
        duration = int(duration_raw)
        assert duration > 0, f"Row {idx}: non-positive duration {duration}"

        crit_raw = row.get("Критический путь", "").strip().upper()
        assert crit_raw in {"TRUE", "FALSE"}, f"Row {idx}: invalid Критический путь '{crit_raw}'"

        for item in parse_required_equipment(row.get("Обязательная техника", "")):
            assert item["equipment_type_code"] in known_equipment_codes, (
                f"Row {idx}: unknown required equipment '{item['equipment_type_code']}'"
            )
            assert item["default_count"] > 0

        for code in parse_allowed_equipment(row.get("Допустимая техника", "")):
            assert code in known_equipment_codes, (
                f"Row {idx}: unknown allowed equipment '{code}'"
            )

    assert seen_project_types == set(PROJECT_TYPE_MAPPING.keys())


def test_seed_equipment_ml_class_names_have_no_collisions():
    seen_ml_names: dict[str, str] = {}
    for code, _name, ml_classes in EQUIPMENT_DATA:
        for ml_name in ml_classes:
            normalized = ml_name.lower()
            assert normalized not in seen_ml_names, (
                f"ML class '{normalized}' collides between '{seen_ml_names[normalized]}' and '{code}'"
            )
            seen_ml_names[normalized] = code

    assert seen_ml_names["truck"] == "truck"
    assert seen_ml_names["dump_truck"] == "dump_truck"
