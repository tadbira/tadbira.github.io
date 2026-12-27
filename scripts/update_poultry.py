#!/usr/bin/env python3
"""Refresh data/prices-poultry.json from the Elmorshid poultry price guide.

Sources (all three read on every run, same bulletin day):
  * https://www.elmorshdledwagn.com/prices/l2  poultry exchange board
  * https://www.elmorshdledwagn.com/prices/5  egg exchange (per office)
  * https://www.elmorshdledwagn.com/prices/1  announced hatchery chick prices

The site publishes no unit next to the numbers, so units are attached here from
the board each row belongs to (kilo of live weight, egg carton, chick). When the
egg board disagrees with the poultry board, both numbers are kept and the gap is
written into the item note instead of being hidden.

Standard library only. The file is left untouched when nothing but the fetch
timestamp changed, so the daily workflow creates no empty commit.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import date
from pathlib import Path
from typing import Any

from price_common import (
    UpdateError,
    build_document,
    extract_tables,
    fetch_html,
    guard_against_rollback,
    make_item,
    parse_number,
    read_existing,
    write_if_changed,
)

ROOT = Path(__file__).resolve().parents[1]
DATA_PATH = ROOT / "data" / "prices-poultry.json"
HOST = "www.elmorshdledwagn.com"
BOARD_URL = "https://www.elmorshdledwagn.com/prices/l2"
EGG_URL = "https://www.elmorshdledwagn.com/prices/5"
CHICK_URL = "https://www.elmorshdledwagn.com/prices/1"

SOURCE_NAME = "المرشد للدواجن"
UNIT_NOTE = (
    "الفراخ والبط بالكيلو (حي، سعر بورصة/تسليم مزرعة)، البيض بالكرتونة، والكتكوت بالفردة. "
    "الموقع لا يطبع الوحدة بجوار الرقم، والوحدة مثبتة من طبيعة كل بورصة ومن تطابق الأرقام "
    "مع نشرات البورصة المنشورة في نفس اليوم."
)

_DATE_TAG_RE = re.compile(r'<date[^>]*data-max="(\d{4})-(\d{1,2})-(\d{1,2})"')
_H1_RE = re.compile(r"<h1[^>]*>(.*?)</h1>", re.S)
_H1_DATE_RE = re.compile(r"(\d{1,2})-(\d{1,2})-(\d{4})")


def page_date(html: str, label: str) -> date:
    """Read the bulletin day the page says it is showing."""
    match = _DATE_TAG_RE.search(html)
    if match:
        year, month, day = (int(part) for part in match.groups())
        try:
            return date(year, month, day)
        except ValueError:
            raise UpdateError(f"{label}: the page date is not a real date.") from None
    heading = _H1_RE.search(html)
    if heading:
        found = _H1_DATE_RE.search(heading.group(1))
        if found:
            day, month, year = (int(part) for part in found.groups())
            try:
                return date(year, month, day)
            except ValueError:
                raise UpdateError(f"{label}: the heading date is not a real date.") from None
    raise UpdateError(f"{label}: the page carries no bulletin date.")


def data_rows(table: list[list[dict[str, Any]]]) -> list[list[dict[str, Any]]]:
    return [row for row in table if row and all(cell["tag"] == "td" for cell in row)]


def header_rows(table: list[list[dict[str, Any]]]) -> list[list[dict[str, Any]]]:
    return [row for row in table if row and any(cell["tag"] == "th" for cell in row)]


def only_table(tables: list[list[list[dict[str, Any]]]], label: str) -> list[list[dict[str, Any]]]:
    if not tables:
        raise UpdateError(f"{label}: no table was found on the page.")
    for table in tables:
        if data_rows(table):
            return table
    raise UpdateError(f"{label}: the page table has no data rows.")


_EGG_WORD_RE = re.compile(r"(?:^|\s)بيض(?:\s|$)")


def classify(name: str) -> tuple[str, str]:
    # "بيض" must be its own word: "الأبيض" contains the same letters.
    if _EGG_WORD_RE.search(name):
        return "eggs", "كرتونة"
    if name.startswith("بط") or " بط" in name:
        return "ducklings", "فردة"
    if "امهات" in name or "بياض" in name:
        return "breeders", "فردة"
    if "كتكوت" in name or "كتاكيت" in name:
        return "chicks", "كتكوت"
    return "poultry", "كيلو"


def parse_board(tables: list[list[list[dict[str, Any]]]]) -> list[dict[str, Any]]:
    """The poultry board: one quote/execute row, then high/low rows."""
    table = only_table(tables, "بورصة الدواجن")
    items: list[dict[str, Any]] = []
    mode: str | None = None
    for row in table:
        if any(cell["tag"] == "th" for cell in row):
            headers = " ".join(cell["text"] for cell in row)
            if "تنفيذ" in headers or "سوق" in headers:
                mode = "quote"
            elif "اعلي" in headers or "أعلى" in headers:
                mode = "range"
            continue
        if mode is None or len(row) < 3:
            continue
        name = row[0]["text"].strip()
        if not name:
            continue
        first = parse_number(row[1]["text"])
        second = parse_number(row[2]["text"])
        if first is None or second is None:
            continue
        category, unit = classify(name)
        if mode == "quote":
            low, high = min(first, second), max(first, second)
            note = f"سعر {first:g} ج.م، تنفيذ {second:g} ج.م"
        else:
            low, high = min(first, second), max(first, second)
            note = ""
        if high == 0:
            # The board prints 0 for "not announced"; such a row carries no price.
            continue
        if low == 0:
            low = high
            note = (note + "؛ " if note else "") + "أقل سعر غير معلن على الموقع (0)"
        items.append(
            make_item(
                name=name,
                category=category,
                low=low,
                high=high,
                unit=unit,
                note=note,
            )
        )
    if not items:
        raise UpdateError("بورصة الدواجن: no priced rows were parsed.")
    return items


def parse_eggs(tables: list[list[list[dict[str, Any]]]]) -> dict[str, tuple[float, float] | None]:
    """Per-office egg board, reduced to the announced range for each egg type."""
    table = only_table(tables, "بورصة البيض")
    headers: list[str] = []
    for row in header_rows(table):
        if "الشركة" in " ".join(cell["text"] for cell in row):
            headers = [cell["text"].strip() for cell in row]
            break
    if not headers:
        raise UpdateError("بورصة البيض: the header row was not found.")
    columns: dict[str, int] = {}
    for index, header in enumerate(headers):
        for key, label in (("white", "ابيض"), ("red", "احمر"), ("baladi", "بلدي")):
            if label in header:
                columns.setdefault(key, index)
    if len(columns) != 3:
        raise UpdateError("بورصة البيض: the egg columns were not recognised.")

    values: dict[str, list[float]] = {key: [] for key in columns}
    for row in data_rows(table):
        for key, index in columns.items():
            if index >= len(row):
                continue
            number = parse_number(row[index]["text"])
            if number is not None and number > 0:
                values[key].append(number)

    announced: dict[str, tuple[float, float] | None] = {}
    for key, numbers in values.items():
        announced[key] = (min(numbers), max(numbers)) if numbers else None
    return announced


def parse_chicks(tables: list[list[list[dict[str, Any]]]]) -> list[dict[str, Any]]:
    """Announced hatchery chick prices, one item per company and chick type."""
    table = only_table(tables, "اسعار الكتاكيت")
    items: list[dict[str, Any]] = []
    for row in data_rows(table):
        if len(row) < 3:
            continue
        company = row[0]["text"].strip()
        if not company:
            continue
        types = row[1]["lines"] or [""]
        prices = [parse_number(line) for line in (row[2]["lines"] or [row[2]["text"]])]
        prices = [price for price in prices if price is not None]
        if not prices:
            continue
        if len(prices) == 1:
            chick_type = types[0] if types and types[0] else ""
            name = f"كتكوت {chick_type} — {company}" if chick_type else f"كتكوت — {company}"
            items.append(
                make_item(
                    name=name,
                    category="chicks",
                    low=prices[0],
                    high=prices[0],
                    unit="كتكوت",
                    note="سعر معلن من الشركة",
                )
            )
            continue
        for position, price in enumerate(prices):
            chick_type = types[position] if position < len(types) else ""
            name = f"كتكوت {chick_type} — {company}" if chick_type else f"كتكوت — {company} {position + 1}"
            items.append(
                make_item(
                    name=name,
                    category="chicks",
                    low=price,
                    high=price,
                    unit="كتكوت",
                    note="سعر معلن من الشركة",
                )
            )
    return items


def _format_range(value: tuple[float, float] | None) -> str:
    if value is None:
        return "غير معلن"
    low, high = value
    if low == high:
        return f"{low:g}"
    return f"{low:g}–{high:g}"


def apply_egg_conflict(
    items: list[dict[str, Any]],
    announced: dict[str, tuple[float, float] | None],
    board_date: date,
    egg_date: date,
) -> None:
    """Keep both numbers visible: the board range and the egg exchange quote."""
    keys = {"بيض ابيض": "white", "بيض احمر": "red", "بيض بلدي": "baladi"}
    for item in items:
        key = keys.get(item["name"])
        if key is None:
            continue
        quote = announced.get(key)
        if quote is None:
            extra = "صفحة بورصة البيض مش معلنة الصنف ده النهاردة؛ الرقم هنا من بورصة الدواجن."
        elif (quote[0], quote[1]) == (item["min"], item["max"]):
            extra = f"صفحة بورصة البيض بتقول نفس النطاق ({_format_range(quote)})."
        else:
            extra = (
                "تعارض مسجّل: صفحة بورصة البيض بتعلن "
                f"{_format_range(quote)} ج.م للمكاتب، والبورصة هنا بتعلن "
                f"{item['min']:g}–{item['max']:g} ج.م."
            )
        if egg_date != board_date:
            extra += f" صفحة البيض بتاريخ {egg_date.isoformat()}."
        item["note"] = (item["note"] + "؛ " if item["note"] else "") + extra


def main() -> int:
    try:
        board_html = fetch_html(BOARD_URL, HOST)
        egg_html = fetch_html(EGG_URL, HOST)
        chick_html = fetch_html(CHICK_URL, HOST)

        board_date = page_date(board_html, "بورصة الدواجن")
        egg_date = page_date(egg_html, "بورصة البيض")
        chick_date = page_date(chick_html, "اسعار الكتاكيت")

        items = parse_board(extract_tables(board_html))
        announced = parse_eggs(extract_tables(egg_html))
        apply_egg_conflict(items, announced, board_date, egg_date)

        chick_items = parse_chicks(extract_tables(chick_html))
        for item in chick_items:
            if chick_date != board_date:
                item["note"] = (item["note"] + "؛ " if item["note"] else "") + (
                    f"صفحة الكتاكيت بتاريخ {chick_date.isoformat()}."
                )
            items.append(item)

        document = build_document(
            source=SOURCE_NAME,
            source_url=BOARD_URL,
            kind="wholesale",
            bulletin_date=board_date,
            unit_note=UNIT_NOTE,
            items=items,
        )
        existing = read_existing(DATA_PATH)
        guard_against_rollback(existing, document, "data/prices-poultry.json")
        changed = write_if_changed(DATA_PATH, document)
    except UpdateError as error:
        print(f"Poultry refresh stopped safely: {error}", file=sys.stderr)
        return 1

    summary = {
        "bulletin_date": document["bulletin_date"],
        "item_count": len(document["items"]),
        "changed": changed,
        "egg_board": {key: _format_range(value) for key, value in announced.items()},
        "chick_page_date": chick_date.isoformat(),
    }
    print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
