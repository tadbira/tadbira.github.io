#!/usr/bin/env python3
"""Shared plumbing for the daily Tadbira price refresh scripts.

Standard library only. Nothing here writes a data file on its own: a caller
builds the document, validates it, then calls write_if_changed(), which leaves
the file (and so the workflow commit) untouched when only the fetch timestamp
moved.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

MAX_RESPONSE_BYTES = 4_000_000
HTTP_TIMEOUT_SECONDS = 30
USER_AGENT = "tadbira-price-refresh/1.0 (+https://tadbira.github.io/)"
ALLOWED_UNITS = {"كيلو", "لتر", "زجاجة", "عبوة", "كرتونة", "كتكوت", "فردة", "زوج"}
CONTRACT_KEYS = (
    "source",
    "source_url",
    "kind",
    "bulletin_date",
    "fetched_at",
    "unit_note",
    "items",
)
ITEM_KEYS = ("name", "category", "min", "max", "avg", "unit", "note")
ALLOWED_KINDS = {"wholesale", "retail", "farm_gate"}

_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_NUMBER_RE = re.compile(r"\d+(?:[.,]\d+)?")


class UpdateError(Exception):
    """Raised when a source or an existing data file cannot be used safely."""


def utc_now_stamp() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def fetch_html(url: str, allowed_host: str) -> str:
    """Fetch one page, refusing redirects away from the approved host."""
    request = Request(
        url,
        headers={
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "ar,en;q=0.8",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            final_host = (urlparse(response.geturl()).hostname or "").lower()
            if response.status != 200:
                raise UpdateError(f"{url} answered HTTP {response.status}.")
            if final_host != allowed_host.lower():
                raise UpdateError(f"{url} redirected away from {allowed_host}.")
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        raise UpdateError(f"{url} answered HTTP {error.code}.") from None
    except URLError as error:
        reason = getattr(error, "reason", "network error")
        raise UpdateError(f"{url} could not be reached: {reason}.") from None
    except TimeoutError:
        raise UpdateError(f"{url} timed out.") from None

    if len(body) > MAX_RESPONSE_BYTES:
        raise UpdateError(f"{url} returned more than {MAX_RESPONSE_BYTES} bytes.")
    try:
        return body.decode("utf-8")
    except UnicodeDecodeError:
        raise UpdateError(f"{url} did not return UTF-8 HTML.") from None


class _TableCollector(HTMLParser):
    """Collect every <table> as a list of rows of cells.

    A cell keeps its text both flattened and split on <br>/<hr>, because some
    source tables stack several values in one cell.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tables: list[list[list[dict[str, Any]]]] = []
        self._rows: list[list[dict[str, Any]]] | None = None
        self._row: list[dict[str, Any]] | None = None
        self._cell_tag: str | None = None
        self._cell_attrs: dict[str, str] = {}
        self._parts: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "table":
            if self._rows is not None:
                raise UpdateError("Nested tables are not supported.")
            self._rows = []
        elif self._rows is None:
            return
        elif tag == "tr":
            self._row = []
        elif tag in ("td", "th"):
            self._cell_tag = tag
            self._cell_attrs = {key: (value or "") for key, value in attrs}
            self._parts = []
        elif tag in ("br", "hr") and self._parts is not None:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag == "table":
            if self._rows is not None:
                self.tables.append(self._rows)
            self._rows = None
            self._row = None
            self._cell_tag = None
            self._parts = None
        elif self._rows is None:
            return
        elif tag == "tr":
            if self._row is not None:
                self._rows.append(self._row)
            self._row = None
        elif tag in ("td", "th") and self._cell_tag is not None:
            raw = "".join(self._parts or [])
            lines = [re.sub(r"\s+", " ", line).strip() for line in raw.split("\n")]
            lines = [line for line in lines if line]
            if self._row is not None:
                self._row.append(
                    {
                        "tag": self._cell_tag,
                        "attrs": self._cell_attrs,
                        "text": " ".join(lines),
                        "lines": lines,
                    }
                )
            self._cell_tag = None
            self._cell_attrs = {}
            self._parts = None

    def handle_data(self, data: str) -> None:
        if self._parts is not None:
            self._parts.append(data)


def extract_tables(html: str) -> list[list[list[dict[str, Any]]]]:
    collector = _TableCollector()
    try:
        collector.feed(html)
        collector.close()
    except UpdateError:
        raise
    except Exception as error:  # noqa: BLE001 - parser failures must stay visible
        raise UpdateError(f"Could not parse the page HTML: {error}.") from None
    return collector.tables


def parse_number(value: Any) -> float | None:
    """Read the first number in a cell, accepting Arabic-Indic digits."""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        return number if math.isfinite(number) else None
    text = str(value).translate(_DIGITS)
    match = _NUMBER_RE.search(text)
    if match is None:
        return None
    try:
        number = float(match.group(0).replace(",", "."))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def tidy(number: float | None) -> int | float | None:
    if number is None:
        return None
    rounded = round(float(number), 2)
    return int(rounded) if float(rounded).is_integer() else rounded


def make_item(
    *,
    name: str,
    category: str,
    low: float,
    high: float,
    unit: str,
    avg: float | None = None,
    note: str = "",
) -> dict[str, Any]:
    if low > high:
        low, high = high, low
    if avg is None:
        avg = (low + high) / 2
    return {
        "name": name.strip(),
        "category": category,
        "min": tidy(low),
        "max": tidy(high),
        "avg": tidy(avg),
        "unit": unit,
        "note": note.strip(),
    }


def build_document(
    *,
    source: str,
    source_url: str,
    kind: str,
    bulletin_date: date,
    unit_note: str,
    items: Iterable[dict[str, Any]],
) -> dict[str, Any]:
    document = {
        "source": source,
        "source_url": source_url,
        "kind": kind,
        "bulletin_date": bulletin_date.isoformat(),
        "fetched_at": utc_now_stamp(),
        "unit_note": unit_note.strip(),
        "items": list(items),
    }
    validate_document(document)
    return document


def validate_document(document: dict[str, Any]) -> None:
    missing = [key for key in CONTRACT_KEYS if key not in document]
    if missing:
        raise UpdateError(f"The document is missing contract keys: {', '.join(missing)}.")
    if document["kind"] not in ALLOWED_KINDS:
        raise UpdateError(f"Unreviewed price kind: {document['kind']!r}.")
    for key in ("source", "source_url", "unit_note"):
        if not isinstance(document[key], str) or not document[key].strip():
            raise UpdateError(f"The document field {key} is empty.")
    if not isinstance(document["source_url"], str) or not document["source_url"].startswith("https://"):
        raise UpdateError("The document source_url must be an https URL.")
    try:
        parsed_date = date.fromisoformat(document["bulletin_date"])
    except (TypeError, ValueError):
        raise UpdateError("The document bulletin_date is not a YYYY-MM-DD date.") from None
    if parsed_date.isoformat() != document["bulletin_date"]:
        raise UpdateError("The document bulletin_date is not canonical.")

    items = document["items"]
    if not isinstance(items, list) or not items:
        raise UpdateError("The document has no price items.")
    seen: set[str] = set()
    for position, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise UpdateError(f"Item {position} is not an object.")
        extra = [key for key in item if key not in ITEM_KEYS]
        if extra:
            raise UpdateError(f"Item {position} carries unreviewed keys: {', '.join(extra)}.")
        for key in ITEM_KEYS:
            if key not in item:
                raise UpdateError(f"Item {position} is missing {key}.")
        if not isinstance(item["name"], str) or not item["name"].strip():
            raise UpdateError(f"Item {position} has no name.")
        if item["name"] in seen:
            raise UpdateError(f"Item {position} repeats the name {item['name']!r}.")
        seen.add(item["name"])
        if item["unit"] not in ALLOWED_UNITS:
            raise UpdateError(f"Item {position} has an unreviewed unit {item['unit']!r}.")
        for key in ("min", "max", "avg"):
            number = item[key]
            if isinstance(number, bool) or not isinstance(number, (int, float)):
                raise UpdateError(f"Item {position} has a non-numeric {key}.")
            if not math.isfinite(float(number)):
                raise UpdateError(f"Item {position} has a non-finite {key}.")
        if item["min"] > item["max"]:
            raise UpdateError(f"Item {position} has an inverted range.")
        if not (item["min"] - 0.01 <= item["avg"] <= item["max"] + 0.01):
            raise UpdateError(f"Item {position} has an average outside its range.")
        if not isinstance(item["note"], str):
            raise UpdateError(f"Item {position} has a non-text note.")


def read_existing(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        existing = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise UpdateError(f"{path} is not readable valid JSON.") from None
    if not isinstance(existing, dict):
        raise UpdateError(f"{path} root is not an object.")
    return existing


def guard_against_rollback(existing: dict[str, Any] | None, document: dict[str, Any], label: str) -> None:
    if not existing:
        return
    saved = existing.get("bulletin_date")
    if not isinstance(saved, str):
        raise UpdateError(f"The saved {label} has no bulletin_date.")
    try:
        saved_date = date.fromisoformat(saved)
        new_date = date.fromisoformat(document["bulletin_date"])
    except ValueError:
        raise UpdateError(f"The saved {label} bulletin_date is invalid.") from None
    if new_date < saved_date:
        raise UpdateError(
            f"{label}: the source bulletin ({new_date.isoformat()}) is older than the saved one "
            f"({saved_date.isoformat()}); refusing to roll back."
        )


def _without_fetch_stamp(document: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in document.items() if key != "fetched_at"}


def write_if_changed(path: Path, document: dict[str, Any]) -> bool:
    """Write atomically, but not at all when only fetched_at moved."""
    serialized = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    previous_text: str | None = None
    if path.is_file():
        try:
            previous_text = path.read_text(encoding="utf-8")
        except OSError as error:
            raise UpdateError(f"Could not read {path}: {error}.") from None
        if serialized == previous_text:
            return False
        try:
            previous_document = json.loads(previous_text)
        except ValueError:
            previous_document = None
        if isinstance(previous_document, dict) and _without_fetch_stamp(
            previous_document
        ) == _without_fetch_stamp(document):
            return False

    temporary_name: str | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.stem}-",
            suffix=".tmp",
            delete=False,
        ) as temporary:
            temporary.write(serialized)
            temporary_name = temporary.name
        os.replace(temporary_name, path)
    except OSError as error:
        if temporary_name:
            try:
                os.unlink(temporary_name)
            except OSError:
                pass
        raise UpdateError(f"Could not safely write {path}: {error}.") from None
    return True


# --- Multi-offer ("choose the cheapest") documents -------------------------
#
# A basics file groups several shops under one item so the app can pick the
# cheapest comparable offer. Every offer carries its own source, date, real pack
# size and a computed unit price; an offer whose pack size is unknown keeps
# unit_price null plus a reason so it is never mistaken for the cheapest.

OFFER_KEYS = (
    "id",
    "label",
    "source",
    "source_url",
    "price_min",
    "price_max",
    "currency",
    "pack_text",
    "pack_size",
    "pack_unit",
    "unit_price_min",
    "unit_price_max",
    "unit_price_unit",
    "bulletin_date",
    "price_kind",
    "variant_key",
    "variant_label",
    "size_class",
    "note",
)
OFFER_OPTIONAL_KEYS = ("unit_price_reason",)
OFFERED_ITEM_KEYS = (
    "name",
    "category",
    "variant_key",
    "unit",
    "min",
    "max",
    "avg",
    "cheapest_offer_id",
    "estimated_only",
    "note",
    "offers",
)
ALLOWED_PRICE_KINDS = {"wholesale", "retail", "farm_gate", "direct_sale", "estimated"}


def size_class_of(pack_size: float | None, unit: str) -> str:
    """Bucket a pack size for the interface: 1kg, 0.9kg, 1.6L, or unknown."""
    if pack_size is None:
        return "unknown"
    suffix = "kg" if unit == "كيلو" else "L" if unit == "لتر" else ""
    if not suffix:
        return "unknown"
    return f"{float(pack_size):g}{suffix}"


def make_offer(
    *,
    offer_id: str,
    label: str,
    source: str,
    source_url: str,
    price_min: float,
    price_max: float,
    pack_text: str,
    pack_size: float | None,
    pack_unit: str | None,
    unit_price_unit: str,
    bulletin_date: date,
    price_kind: str,
    variant_key: str,
    variant_label: str,
    note: str = "",
    unit_price_reason: str = "",
    size_class: str | None = None,
) -> dict[str, Any]:
    offer: dict[str, Any] = {
        "id": offer_id,
        "label": label.strip(),
        "source": source.strip(),
        "source_url": source_url,
        "price_min": tidy(price_min),
        "price_max": tidy(price_max),
        "currency": "EGP",
        "pack_text": pack_text.strip(),
        "pack_size": round(float(pack_size), 3) if pack_size is not None else None,
        "pack_unit": pack_unit,
        "unit_price_min": None,
        "unit_price_max": None,
        "unit_price_unit": unit_price_unit,
        "bulletin_date": bulletin_date.isoformat(),
        "price_kind": price_kind,
        "variant_key": variant_key.strip(),
        "variant_label": variant_label.strip(),
        "size_class": size_class or size_class_of(pack_size, unit_price_unit),
        "note": note.strip(),
    }
    if pack_size and pack_size > 0:
        offer["unit_price_min"] = tidy(round(price_min / pack_size, 2))
        offer["unit_price_max"] = tidy(round(price_max / pack_size, 2))
    else:
        offer["unit_price_reason"] = unit_price_reason.strip() or "حجم العبوة غير منشور على المصدر."
    return offer


def make_offered_item(
    *,
    name: str,
    category: str,
    unit: str,
    offers: list[dict[str, Any]],
    variant_key: str,
    note: str = "",
) -> dict[str, Any]:
    priced = [o for o in offers if isinstance(o.get("unit_price_min"), (int, float))]
    if not priced:
        raise UpdateError(f"{name}: no offer has a comparable unit price.")
    # A published price always outranks an estimate: the cheapest pick and the
    # headline range are computed from published offers whenever there is one.
    published = [o for o in priced if o.get("price_kind") != "estimated"]
    comparable = published or priced
    cheapest = min(comparable, key=lambda o: (o["unit_price_min"], o["price_min"]))
    low = min(o["unit_price_min"] for o in comparable)
    high = max(o["unit_price_max"] for o in comparable)
    average = round(sum(o["unit_price_min"] for o in comparable) / len(comparable), 2)
    return {
        "name": name.strip(),
        "category": category,
        "variant_key": variant_key.strip(),
        "unit": unit,
        "min": tidy(low),
        "max": tidy(high),
        "avg": tidy(average),
        "cheapest_offer_id": cheapest["id"],
        "estimated_only": not published,
        "note": note.strip(),
        "offers": offers,
    }


def validate_offers_document(document: dict[str, Any]) -> None:
    missing = [key for key in CONTRACT_KEYS if key not in document]
    if missing:
        raise UpdateError(f"The document is missing contract keys: {', '.join(missing)}.")
    if document["kind"] not in ALLOWED_KINDS:
        raise UpdateError(f"Unreviewed price kind: {document['kind']!r}.")
    try:
        parsed_date = date.fromisoformat(document["bulletin_date"])
    except (TypeError, ValueError):
        raise UpdateError("The document bulletin_date is not a YYYY-MM-DD date.") from None
    if parsed_date.isoformat() != document["bulletin_date"]:
        raise UpdateError("The document bulletin_date is not canonical.")

    items = document["items"]
    if not isinstance(items, list) or not items:
        raise UpdateError("The document has no price items.")
    seen_items: set[str] = set()
    seen_offers: set[str] = set()
    for position, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            raise UpdateError(f"Item {position} is not an object.")
        extra = [key for key in item if key not in OFFERED_ITEM_KEYS]
        if extra:
            raise UpdateError(f"Item {position} carries unreviewed keys: {', '.join(extra)}.")
        for key in OFFERED_ITEM_KEYS:
            if key not in item:
                raise UpdateError(f"Item {position} is missing {key}.")
        if not isinstance(item["name"], str) or not item["name"].strip():
            raise UpdateError(f"Item {position} has no name.")
        if item["name"] in seen_items:
            raise UpdateError(f"Item {position} repeats the name {item['name']!r}.")
        seen_items.add(item["name"])
        if item["unit"] not in ALLOWED_UNITS:
            raise UpdateError(f"Item {position} has an unreviewed comparison unit {item['unit']!r}.")

        offers = item["offers"]
        if not isinstance(offers, list) or not offers:
            raise UpdateError(f"Item {position} has no offers.")
        comparable: list[dict[str, Any]] = []
        for offer_position, offer in enumerate(offers, start=1):
            if not isinstance(offer, dict):
                raise UpdateError(f"Item {position} offer {offer_position} is not an object.")
            extra = [key for key in offer if key not in OFFER_KEYS and key not in OFFER_OPTIONAL_KEYS]
            if extra:
                raise UpdateError(
                    f"Item {position} offer {offer_position} carries unreviewed keys: {', '.join(extra)}."
                )
            for key in OFFER_KEYS:
                if key not in offer:
                    raise UpdateError(f"Item {position} offer {offer_position} is missing {key}.")
            if not isinstance(offer["label"], str) or not offer["label"].strip():
                raise UpdateError(f"Item {position} offer {offer_position} has no label.")
            if not isinstance(offer["source_url"], str) or not offer["source_url"].startswith("https://"):
                raise UpdateError(f"Item {position} offer {offer_position} has no https source_url.")
            if offer["price_kind"] not in ALLOWED_PRICE_KINDS:
                raise UpdateError(f"Item {position} offer {offer_position} has an unreviewed price kind.")
            for key in ("variant_key", "variant_label", "size_class"):
                if not isinstance(offer.get(key), str) or not offer[key].strip():
                    raise UpdateError(
                        f"Item {position} offer {offer_position} is missing {key}."
                    )
            if offer["variant_key"] != item["variant_key"]:
                raise UpdateError(
                    f"Item {position} offer {offer_position} belongs to another variant."
                )
            if offer["variant_key"] == "غير محدد" and not offer["note"].strip():
                raise UpdateError(
                    f"Item {position} offer {offer_position} has an unstated variant without a reason."
                )
            if offer["price_kind"] == "estimated" and (
                not isinstance(offer.get("note"), str) or not offer["note"].strip()
            ):
                raise UpdateError(
                    f"Item {position} offer {offer_position} is an estimate without an explanatory note."
                )
            if offer["id"] in seen_offers:
                raise UpdateError(f"Item {position} offer {offer_position} repeats an offer id.")
            seen_offers.add(offer["id"])
            for key in ("price_min", "price_max"):
                value = offer[key]
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise UpdateError(f"Item {position} offer {offer_position} has a non-numeric {key}.")
            if offer["price_min"] > offer["price_max"]:
                raise UpdateError(f"Item {position} offer {offer_position} has an inverted price range.")
            try:
                offer_date = date.fromisoformat(offer["bulletin_date"])
            except (TypeError, ValueError):
                raise UpdateError(
                    f"Item {position} offer {offer_position} has an invalid bulletin_date."
                ) from None
            if offer_date > parsed_date:
                raise UpdateError(f"Item {position} offer {offer_position} is newer than the document.")

            if offer["pack_size"] is None:
                if offer["unit_price_min"] is not None or offer["unit_price_max"] is not None:
                    raise UpdateError(
                        f"Item {position} offer {offer_position} has a unit price without a pack size."
                    )
                reason = offer.get("unit_price_reason", "")
                if not isinstance(reason, str) or not reason.strip():
                    raise UpdateError(
                        f"Item {position} offer {offer_position} needs a reason for the missing unit price."
                    )
                continue
            size = offer["pack_size"]
            if isinstance(size, bool) or not isinstance(size, (int, float)) or size <= 0:
                raise UpdateError(f"Item {position} offer {offer_position} has an invalid pack size.")
            expected_low = round(offer["price_min"] / size, 2)
            expected_high = round(offer["price_max"] / size, 2)
            if (
                offer["unit_price_min"] is None
                or offer["unit_price_max"] is None
                or abs(float(offer["unit_price_min"]) - expected_low) > 0.02
                or abs(float(offer["unit_price_max"]) - expected_high) > 0.02
            ):
                raise UpdateError(
                    f"Item {position} offer {offer_position} has a unit price that does not match its price and pack size."
                )
            if offer["unit_price_unit"] != item["unit"]:
                raise UpdateError(
                    f"Item {position} offer {offer_position} is priced per {offer['unit_price_unit']} "
                    f"but the item compares per {item['unit']}."
                )
            comparable.append(offer)

        if not comparable:
            raise UpdateError(f"Item {position} has no offer with a comparable unit price.")
        published = [o for o in comparable if o["price_kind"] != "estimated"]
        ranked = published or comparable
        low = min(o["unit_price_min"] for o in ranked)
        high = max(o["unit_price_max"] for o in ranked)
        if abs(float(item["min"]) - low) > 0.02 or abs(float(item["max"]) - high) > 0.02:
            raise UpdateError(f"Item {position} min/max do not match its offers.")
        cheapest = min(ranked, key=lambda o: (o["unit_price_min"], o["price_min"]))
        if item["cheapest_offer_id"] != cheapest["id"]:
            raise UpdateError(f"Item {position} cheapest_offer_id does not point at the cheapest offer.")
        if item["estimated_only"] is not (not published):
            raise UpdateError(f"Item {position} estimated_only does not match its offers.")
        if not (item["min"] <= item["avg"] <= item["max"]):
            raise UpdateError(f"Item {position} average is outside its range.")


def build_offers_document(
    *,
    source: str,
    source_url: str,
    kind: str,
    bulletin_date: date,
    unit_note: str,
    items: Iterable[dict[str, Any]],
) -> dict[str, Any]:
    document = {
        "source": source,
        "source_url": source_url,
        "kind": kind,
        "bulletin_date": bulletin_date.isoformat(),
        "fetched_at": utc_now_stamp(),
        "unit_note": unit_note.strip(),
        "items": list(items),
    }
    validate_offers_document(document)
    return document
