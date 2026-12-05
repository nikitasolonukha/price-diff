#!/usr/bin/env python3
"""Сравнение текущего каталога магазина с новым прайсом поставщика.

Запуск:  python price_diff.py [--catalog PATH] [--supplier PATH]
                             [--report-txt PATH] [--report-json PATH]

Только стандартная библиотека. Скрипт ничего никуда не отправляет:
печатает отчёт в stdout и сохраняет его в report.txt и report.json.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CATALOG = HERE / "catalog.csv"
DEFAULT_SUPPLIER = HERE / "supplier.csv"

CATALOG_COLUMNS = ("артикул", "цена_за_штуку", "остаток_в_штуках")
SUPPLIER_COLUMNS = ("артикул", "название", "цена_упаковки", "штук_в_упаковке", "остаток_упаковок")

KOPECK = Decimal("0.01")


# --------------------------------------------------------------------------
# Чтение CSV
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Source:
    """Откуда взялась запись: файл, номер строки в файле (с 1) и сырой текст."""
    file: str
    line: int
    raw: str

    def to_dict(self) -> dict:
        return {"file": self.file, "line": self.line, "raw": self.raw}


@dataclass
class RawRow:
    source: Source
    cells: list[str]


@dataclass
class Issue:
    code: str      # машинный код причины, например empty_price
    message: str   # понятная человеку причина

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message}


class InputError(Exception):
    """Файл нельзя прочитать вообще (нет файла, не та кодировка и т. п.)."""


def normalize_sku(value: str) -> str:
    """'pbm-101 ' -> 'PBM-101': обрезаем пробелы по краям и приводим к верхнему регистру."""
    return value.strip().upper()


def read_lines(path: Path) -> list[str]:
    if not path.is_file():
        raise InputError(f"файл не найден: {path}")
    data = path.read_bytes()
    # utf-8 (в т. ч. с BOM от Excel), запасной вариант — cp1251 из русского Excel
    for encoding in ("utf-8-sig", "cp1251"):
        try:
            return data.decode(encoding).splitlines()
        except UnicodeDecodeError:
            continue
    raise InputError(f"не удалось определить кодировку: {path}")


def parse_rows(lines: list[str], file_label: str) -> list[RawRow]:
    """Разбирает строки CSV с разделителем ';'.

    Пустые строки пропускаются. Заголовок необязателен: первая непустая строка,
    у которой первая ячейка равна «артикул», считается заголовком.
    Номер строки — номер строки в файле, считая заголовок.
    """
    rows: list[RawRow] = []
    first_seen = False
    for line_no, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        cells = next(csv.reader([line], delimiter=";"))
        if not first_seen:
            first_seen = True
            if cells and cells[0].strip().lower() == "артикул":
                continue
        rows.append(RawRow(Source(file_label, line_no, line), cells))
    return rows


# --------------------------------------------------------------------------
# Разбор чисел
# --------------------------------------------------------------------------

def to_decimal(text: str) -> Decimal | None:
    """Строку в Decimal; None, если это не конечное число. Допускает запятую."""
    cleaned = text.strip().replace(" ", "").replace(" ", "").replace(",", ".")
    if not cleaned:
        return None
    try:
        value = Decimal(cleaned)
    except InvalidOperation:
        return None
    return value if value.is_finite() else None


def is_integer(value: Decimal) -> bool:
    return value == value.to_integral_value()


def check_price(text: str, what: str, issues: list[Issue]) -> Decimal | None:
    if not text.strip():
        issues.append(Issue("empty_price", f"пустая {what}"))
        return None
    value = to_decimal(text)
    if value is None:
        issues.append(Issue("bad_number", f"{what} не число: {text.strip()!r}"))
        return None
    if value < 0:
        issues.append(Issue("negative_price", f"{what} отрицательная: {text.strip()}"))
        return None
    if value == 0:
        issues.append(Issue("zero_price", f"{what} равна нулю"))
        return None
    return value


def check_count(text: str, what: str, issues: list[Issue]) -> int | None:
    """Неотрицательное целое (остаток). Ноль допустим."""
    value = to_decimal(text)
    if not text.strip():
        issues.append(Issue("empty_stock", f"пустой {what}"))
    elif value is None:
        issues.append(Issue("bad_number", f"{what} не число: {text.strip()!r}"))
    elif value < 0 or not is_integer(value):
        issues.append(Issue("bad_stock", f"{what} должен быть целым ≥ 0, а не {text.strip()}"))
    else:
        return int(value)
    return None


def check_pack_size(text: str, issues: list[Issue]) -> int | None:
    """Штук в упаковке: целое > 0. Ноль, пусто и мусор — на проверку (делить нельзя)."""
    value = to_decimal(text)
    if not text.strip():
        issues.append(Issue("bad_pack", "пустая фасовка (штук в упаковке)"))
    elif value is None:
        issues.append(Issue("bad_pack", f"некорректная фасовка: {text.strip()!r}"))
    elif value == 0:
        issues.append(Issue("zero_pack", "нулевая фасовка (штук в упаковке = 0)"))
    elif value < 0 or not is_integer(value):
        issues.append(Issue("bad_pack", f"некорректная фасовка: {text.strip()} (нужно целое > 0)"))
    else:
        return int(value)
    return None


def money(value: Decimal) -> Decimal:
    return value.quantize(KOPECK, rounding=ROUND_HALF_UP)


# --------------------------------------------------------------------------
# Позиции после разбора
# --------------------------------------------------------------------------

@dataclass
class Item:
    """Итог по одному нормализованному артикулу из одного файла."""
    sku: str
    sources: list[Source]
    name: str = ""
    unit_price: Decimal | None = None
    stock_units: int | None = None
    issues: list[Issue] = field(default_factory=list)
    duplicates_merged: int = 0  # сколько идентичных строк схлопнуто в одну

    @property
    def valid(self) -> bool:
        return not self.issues


def _significant_key(cells: list[str]) -> tuple:
    """Значимые поля строки для сравнения дублей.

    Числа сравниваются по значению (260 == 260.0), остальное — по тексту без
    пробелов по краям. Артикул в ключ не входит: группа уже по нормализованному.
    """
    key = []
    for cell in cells[1:]:
        number = to_decimal(cell)
        key.append(("num", number) if number is not None else ("text", cell.strip()))
    return tuple(key)


def _group_by_sku(rows: list[RawRow], expected_columns: int, file_label: str) -> tuple[dict, list[Item]]:
    """Делит строки по нормализованному артикулу; строки, которые не разобрать, — сразу в ошибки."""
    groups: dict[str, list[RawRow]] = {}
    broken: list[Item] = []
    for row in rows:
        sku = normalize_sku(row.cells[0]) if row.cells else ""
        if len(row.cells) != expected_columns:
            broken.append(Item(
                sku=sku or f"(стр. {row.source.line})", sources=[row.source],
                issues=[Issue("bad_columns", f"{file_label}: ожидалось {expected_columns} полей, "
                                             f"получено {len(row.cells)}")]))
        elif not sku:
            broken.append(Item(sku=f"(пустой артикул, стр. {row.source.line})", sources=[row.source],
                               issues=[Issue("empty_sku", "пустой артикул")]))
        else:
            groups.setdefault(sku, []).append(row)
    return groups, broken


def _conflict_issue(rows: list[RawRow], column_names: tuple[str, ...], file_label: str) -> Issue:
    differing = []
    for idx, name in enumerate(column_names[1:], start=1):
        values = {_significant_key(r.cells)[idx - 1] for r in rows}
        if len(values) > 1:
            differing.append(name)
    return Issue("conflict_duplicate",
                 f"конфликтующие дубли в {file_label} (строк: {len(rows)}), различаются: "
                 + ", ".join(differing))


def build_items(rows: list[RawRow], column_names: tuple[str, ...], file_label: str,
                parse_row) -> dict[str, Item]:
    """Общая логика для обоих файлов: дубли, конфликты, разбор полей."""
    groups, broken = _group_by_sku(rows, len(column_names), file_label)
    items: dict[str, Item] = {}

    def add(item: Item) -> None:
        # Если по артикулу уже есть запись (например, битая строка), объединяем факты.
        if item.sku in items:
            items[item.sku].sources.extend(item.sources)
            items[item.sku].issues.extend(item.issues)
        else:
            items[item.sku] = item

    for item in broken:
        add(item)
    for sku, group in groups.items():
        sources = [r.source for r in group]
        unique_keys = {_significant_key(r.cells) for r in group}
        if len(unique_keys) > 1:
            # Не выбираем «лучшую» строку: отправляем весь артикул на проверку.
            add(Item(sku=sku, sources=sources,
                     name=group[0].cells[1].strip() if "название" in column_names else "",
                     issues=[_conflict_issue(group, column_names, file_label)]))
            continue
        item = parse_row(sku, group[0].cells, sources)
        item.duplicates_merged = len(group) - 1
        add(item)
    return items


def parse_supplier_row(sku: str, cells: list[str], sources: list[Source]) -> Item:
    _, name, price_text, pack_text, stock_text = cells
    issues: list[Issue] = []
    name = name.strip()
    if not name:
        issues.append(Issue("empty_name", "пустое название"))
    pack_price = check_price(price_text, "цена упаковки", issues)
    pack_size = check_pack_size(pack_text, issues)
    stock_packs = check_count(stock_text, "остаток упаковок", issues)
    item = Item(sku=sku, sources=sources, name=name, issues=issues)
    if issues:
        return item  # по невалидным полям ничего не считаем
    item.unit_price = money(pack_price / pack_size)
    item.stock_units = stock_packs * pack_size
    return item


def parse_catalog_row(sku: str, cells: list[str], sources: list[Source]) -> Item:
    _, price_text, stock_text = cells
    issues: list[Issue] = []
    price = check_price(price_text, "цена в каталоге", issues)
    stock = check_count(stock_text, "остаток в каталоге", issues)
    item = Item(sku=sku, sources=sources, issues=issues)
    if not issues:
        item.unit_price = money(price)
        item.stock_units = stock
    return item


# --------------------------------------------------------------------------
# Сравнение
# --------------------------------------------------------------------------

def fmt_money(value: Decimal | None) -> str:
    if value is None:
        return "—"
    return str(int(value)) if is_integer(value) else f"{value:.2f}"


def fmt_delta(value) -> str:
    text = fmt_money(value) if isinstance(value, Decimal) else str(value)
    return text if text.startswith("-") else "+" + text


def _sources(catalog: Item | None, supplier: Item | None) -> dict:
    return {
        "catalog": [s.to_dict() for s in catalog.sources] if catalog else [],
        "supplier": [s.to_dict() for s in supplier.sources] if supplier else [],
    }


def compare(catalog: dict[str, Item], supplier: dict[str, Item]) -> dict:
    groups = {key: [] for key in
              ("new", "price_changes", "stock_changes", "unchanged", "review", "missing_in_supplier")}
    unavailable: list[str] = []

    for sku in sorted(set(catalog) | set(supplier)):
        cat, sup = catalog.get(sku), supplier.get(sku)
        base = {"sku": sku, "name": sup.name if sup else "", "sources": _sources(cat, sup)}

        problems = []
        for side, item in (("прайс", sup), ("каталог", cat)):
            if item and not item.valid:
                problems += [{"side": side, **i.to_dict()} for i in item.issues]
        if problems:
            groups["review"].append({**base, "reasons": problems})
            continue

        if sup is None:
            groups["missing_in_supplier"].append({
                **base, "old_price": fmt_money(cat.unit_price), "old_stock": cat.stock_units})
            continue

        dup_note = sup.duplicates_merged
        is_unavailable = sup.stock_units == 0
        if is_unavailable:
            unavailable.append(sku)
        flags = {"unavailable_for_publication": is_unavailable,
                 "identical_duplicates_merged": dup_note}

        if cat is None:
            groups["new"].append({**base, **flags, "price": fmt_money(sup.unit_price),
                                  "stock": sup.stock_units})
            continue

        changed = False
        if sup.unit_price != cat.unit_price:
            changed = True
            groups["price_changes"].append({
                **base, **flags, "old_price": fmt_money(cat.unit_price),
                "new_price": fmt_money(sup.unit_price),
                "delta": fmt_delta(sup.unit_price - cat.unit_price)})
        if sup.stock_units != cat.stock_units:
            changed = True
            groups["stock_changes"].append({
                **base, **flags, "old_stock": cat.stock_units, "new_stock": sup.stock_units,
                "delta": fmt_delta(sup.stock_units - cat.stock_units)})
        if not changed:
            groups["unchanged"].append({**base, **flags, "price": fmt_money(sup.unit_price),
                                        "stock": sup.stock_units})

    return {"groups": groups, "unavailable_for_publication": unavailable}


def build_report(catalog_lines: list[str], supplier_lines: list[str],
                 catalog_label: str = "catalog.csv", supplier_label: str = "supplier.csv") -> dict:
    catalog_rows = parse_rows(catalog_lines, catalog_label)
    supplier_rows = parse_rows(supplier_lines, supplier_label)
    catalog = build_items(catalog_rows, CATALOG_COLUMNS, catalog_label, parse_catalog_row)
    supplier = build_items(supplier_rows, SUPPLIER_COLUMNS, supplier_label, parse_supplier_row)
    report = compare(catalog, supplier)
    report["inputs"] = {
        "catalog": {"file": catalog_label, "rows": len(catalog_rows), "skus": len(catalog)},
        "supplier": {"file": supplier_label, "rows": len(supplier_rows), "skus": len(supplier)},
    }
    return report


# --------------------------------------------------------------------------
# Текстовый отчёт
# --------------------------------------------------------------------------

TITLES = {
    "new": "Новые позиции",
    "price_changes": "Изменение цены (руб. за шт.)",
    "stock_changes": "Изменение наличия (шт.)",
    "unchanged": "Без изменений",
    "review": "На проверку / ошибки",
    "missing_in_supplier": "Есть в каталоге, нет в прайсе (для сведения)",
}


def _source_lines(entry: dict) -> list[str]:
    out = []
    for side, label in (("supplier", "прайс"), ("catalog", "каталог")):
        for s in entry["sources"][side]:
            out.append(f"      {label} стр. {s['line']}: {s['raw']}")
    return out


def _marks(entry: dict) -> str:
    marks = []
    if entry.get("unavailable_for_publication"):
        marks.append("НЕДОСТУПЕН ДЛЯ ПУБЛИКАЦИИ")
    if entry.get("identical_duplicates_merged"):
        marks.append(f"идентичных дублей учтено один раз: {entry['identical_duplicates_merged'] + 1} стр.")
    return ("  [" + "; ".join(marks) + "]") if marks else ""


def render_text(report: dict) -> str:
    inp = report["inputs"]
    lines = [
        "ОТЧЁТ: каталог против прайса поставщика",
        f"Каталог: {inp['catalog']['file']} — строк {inp['catalog']['rows']}, артикулов {inp['catalog']['skus']}",
        f"Прайс:   {inp['supplier']['file']} — строк {inp['supplier']['rows']}, артикулов {inp['supplier']['skus']}",
        "Номер строки — номер строки в файле (заголовок = строка 1).",
    ]
    for key, title in TITLES.items():
        entries = report["groups"][key]
        if key == "missing_in_supplier" and not entries:
            continue
        lines += ["", f"== {title}: {len(entries)} =="]
        if not entries:
            lines.append("  (нет)")
        for e in entries:
            name = f" {e['name']}" if e.get("name") else ""
            if key == "new":
                head = f"{e['sku']}{name}: цена {e['price']}, остаток {e['stock']}"
            elif key == "price_changes":
                head = f"{e['sku']}{name}: {e['old_price']} -> {e['new_price']} (дельта {e['delta']})"
            elif key == "stock_changes":
                head = f"{e['sku']}{name}: {e['old_stock']} -> {e['new_stock']} (дельта {e['delta']})"
            elif key == "unchanged":
                head = f"{e['sku']}{name}: цена {e['price']}, остаток {e['stock']}"
            elif key == "review":
                reasons = "; ".join(f"{r['side']}: {r['message']}" for r in e["reasons"])
                head = f"{e['sku']}{name}: {reasons}"
            else:
                head = f"{e['sku']}: цена {e['old_price']}, остаток {e['old_stock']} — в прайсе не найден"
            lines.append(f"  {head}{_marks(e)}")
            lines += _source_lines(e)
    unavailable = report["unavailable_for_publication"]
    lines += ["", "Недоступны для публикации (остаток 0): " + (", ".join(unavailable) or "нет")]
    return "\n".join(lines) + "\n"


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Сравнить каталог магазина с прайсом поставщика.")
    parser.add_argument("--catalog", type=Path, default=DEFAULT_CATALOG,
                        help="CSV каталога: артикул;цена_за_штуку;остаток_в_штуках")
    parser.add_argument("--supplier", type=Path, default=DEFAULT_SUPPLIER,
                        help="CSV прайса: артикул;название;цена_упаковки;штук_в_упаковке;остаток_упаковок")
    parser.add_argument("--report-txt", type=Path, default=Path("report.txt"))
    parser.add_argument("--report-json", type=Path, default=Path("report.json"))
    args = parser.parse_args(argv)

    try:
        report = build_report(read_lines(args.catalog), read_lines(args.supplier),
                              args.catalog.name, args.supplier.name)
    except InputError as exc:
        print(f"Ошибка входных данных: {exc}", file=sys.stderr)
        return 2

    text = render_text(report)
    sys.stdout.write(text)
    args.report_txt.write_text(text, encoding="utf-8")
    args.report_json.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nОтчёт сохранён: {args.report_txt}, {args.report_json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
