#!/usr/bin/env python3
"""Refresh data/prices-meat.json from the Meat Masr price board.

Pages read on every run (one bulletin day):
  * https://www.meatmasr.com/meat/     red meat
  * https://www.meatmasr.com/offal/    minced meat, processed meat and offal
  * https://www.meatmasr.com/poultry/  poultry and poultry parts

Every row keeps the unit the page prints next to the item name (kilo, pair,
each). Prices are butcher/consumer prices, so the file is marked retail. When a
page lags behind the others its date is written into the item notes instead of
being silently merged.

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
DATA_PATH = ROOT / "data" / "prices-meat.json"
HOST = "www.meatmasr.com"
SOURCE_URL = "https://www.meatmasr.com/"
PAGES = {
    "meat": "https://www.meatmasr.com/meat/",
    "offal": "https://www.meatmasr.com/offal/",
    "poultry": "https://www.meatmasr.com/poultry/",
}
SOURCE_NAME = "بورصة لحوم مصر"
UNIT_NOTE = (
    "أسعار تجزئة عند الجزار بالكيلو، ومع كل صنف الوحدة المكتوبة على الموقع "
    "(الزوج للحمام، الفردة للكوارع والسمان). الصفحات المقروءة: "
    "https://www.meatmasr.com/meat/ و https://www.meatmasr.com/offal/ "
    "و https://www.meatmasr.com/poultry/"
)

_UNIT_WORDS = {
    "الكيلو": "كيلو",
    "كيلو": "كيلو",
    "الزوج": "زوج",
    "زوج": "زوج",
    "الفردة": "فردة",
    "فردة": "فردة",
    "الفرخة": "فردة",
    "الكرتونة": "كرتونة",
    "كرتونة": "كرتونة",
}
_TIME_RE = re.compile(r'<time[^>]*datetime="(\d{4})-(\d{2})-(\d{2})T')
_PAREN_RE = re.compile(r"\(([^()]*)\)")

_OFFAL = ("كبدة", "كبد", "كلاوي", "مخ", "لسان", "كوارع", "ممبار", "كرشة", "فشة", "عكاوي", "راس", "قوانص")
_PROCESSED = ("سجق", "برجر", "كفتة", "بسطرمة", "لانشون")
_PARTS = ("بانيه", "صدور", "أوراك", "اوراك", "أجنحة", "اجنحة", "هياكل", "رجول")
_LAMB = ("ضاني", "ضأن", "ماعز", "ريش")
_BIRDS = ("فراخ", "بط", "رومي", "حمام", "سمان", "وز")


def page_date(html: str, label: str) -> date:
    match = _TIME_RE.search(html)
    if not match:
        raise UpdateError(f"{label}: the page carries no update timestamp.")
    year, month, day = (int(part) for part in match.groups())
    try:
        return date(year, month, day)
    except ValueError:
        raise UpdateError(f"{label}: the update timestamp is not a real date.") from None


def split_unit(raw_name: str) -> tuple[str, str]:
    """Separate the trailing printed unit from the item name."""
    name = raw_name.strip()
    for match in reversed(list(_PAREN_RE.finditer(name))):
        word = match.group(1).strip()
        if word in _UNIT_WORDS:
            cleaned = (name[: match.start()] + name[match.end():]).strip()
            cleaned = re.sub(r"\s{2,}", " ", cleaned)
            return cleaned or name, _UNIT_WORDS[word]
    return name, "كيلو"


def name_tokens(name: str) -> list[str]:
    """Split an Arabic item name into tokens, dropping a leading definite article."""
    tokens: list[str] = []
    for token in re.split(r"[^\w\u0600-\u06FF]+", name):
        if not token:
            continue
        if len(token) > 3 and token.startswith("ال"):
            token = token[2:]
        tokens.append(token)
    return tokens


def classify(name: str, page: str) -> str:
    tokens = set(name_tokens(name))
    # Whole tokens only: "الكندوز" must not read as the bird "وز".
    if "مفروم" in tokens:
        return "minced"
    if tokens & set(_PROCESSED):
        return "processed"
    if tokens & set(_OFFAL):
        return "offal"
    if tokens & set(_PARTS):
        return "poultry_parts"
    if tokens & {"أرانب", "ارانب", "أرنب", "ارنب"}:
        return "rabbit"
    if tokens & set(_LAMB):
        return "lamb"
    if "جملي" in tokens:
        return "camel"
    if tokens & set(_BIRDS):
        return "poultry"
    if page == "poultry":
        return "poultry"
    return "beef"


def parse_page(html: str, page: str) -> list[dict[str, Any]]:
    tables = extract_tables(html)
    table = None
    for candidate in tables:
        header = " ".join(
            cell["text"] for row in candidate for cell in row if cell["tag"] == "th"
        )
        if "أقل سعر" in header and "أعلى سعر" in header:
            table = candidate
            break
    if table is None:
        raise UpdateError(f"{page}: the price table with its expected headers was not found.")

    items: list[dict[str, Any]] = []
    for row in table:
        if len(row) < 4 or row[0]["tag"] != "th":
            continue
        if any(cell["tag"] != "td" for cell in row[1:]):
            continue
        raw_name = row[0]["text"]
        if not raw_name:
            continue
        low = parse_number(row[1]["text"])
        high = parse_number(row[2]["text"])
        average = parse_number(row[3]["text"])
        if low is None or high is None:
            continue
        name, unit = split_unit(raw_name)
        note_parts: list[str] = []
        if len(row) >= 5 and row[4]["text"]:
            note_parts.append(f"التغير عن أمس: {row[4]['text'].strip()}")
        items.append(
            make_item(
                name=name,
                category=classify(name, page),
                low=low,
                high=high,
                unit=unit,
                avg=average,
                note="؛ ".join(note_parts),
            )
        )
    if not items:
        raise UpdateError(f"{page}: no priced rows were parsed.")
    return items


def merge_pages(
    pages: dict[str, tuple[date, list[dict[str, Any]]]]
) -> tuple[date, list[dict[str, Any]]]:
    """Keep the first value seen per item name and note any disagreement."""
    bulletin_date = min(page_date for page_date, _ in pages.values())
    merged: list[dict[str, Any]] = []
    by_name: dict[str, dict[str, Any]] = {}
    for page, (dated, items) in pages.items():
        for item in items:
            existing = by_name.get(item["name"])
            if existing is None:
                if dated != bulletin_date:
                    item["note"] = (item["note"] + "؛ " if item["note"] else "") + (
                        f"الصفحة بتاريخ {dated.isoformat()}."
                    )
                by_name[item["name"]] = item
                merged.append(item)
                continue
            if (existing["min"], existing["max"], existing["unit"]) != (
                item["min"],
                item["max"],
                item["unit"],
            ):
                existing["note"] = (existing["note"] + "؛ " if existing["note"] else "") + (
                    f"صفحة {page} بتقول {item['min']:g}–{item['max']:g} {item['unit']}."
                )
    return bulletin_date, merged


def main() -> int:
    try:
        pages: dict[str, tuple[date, list[dict[str, Any]]]] = {}
        for page, url in PAGES.items():
            html = fetch_html(url, HOST)
            pages[page] = (page_date(html, page), parse_page(html, page))

        bulletin_date, items = merge_pages(pages)
        document = build_document(
            source=SOURCE_NAME,
            source_url=SOURCE_URL,
            kind="retail",
            bulletin_date=bulletin_date,
            unit_note=UNIT_NOTE,
            items=items,
        )
        existing = read_existing(DATA_PATH)
        guard_against_rollback(existing, document, "data/prices-meat.json")
        changed = write_if_changed(DATA_PATH, document)
    except UpdateError as error:
        print(f"Meat refresh stopped safely: {error}", file=sys.stderr)
        return 1

    summary = {
        "bulletin_date": document["bulletin_date"],
        "item_count": len(document["items"]),
        "changed": changed,
        "page_dates": {page: dated.isoformat() for page, (dated, _) in pages.items()},
    }
    print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
