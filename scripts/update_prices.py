#!/usr/bin/env python3
"""Refresh only the Obour wholesale section of data/prices.json.

The source bulletin date is authoritative. This script never replaces it with
its own run date and never invents a change when history has no earlier range.
It uses only Python's standard library and writes only the configured JSON file.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import tempfile
from datetime import date, datetime
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
DATA_PATH = ROOT / "data" / "prices.json"
FEED_URL = "https://www.souqkhodar.com/wp-content/uploads/taza-data/prices.json"
HISTORY_URL = "https://www.souqkhodar.com/wp-content/uploads/taza-data/history.json"
EXPECTED_SOURCE = "http://www.oboormarket.org.eg/prices_today.aspx"
ALLOWED_CATEGORIES = {"veg", "fruit", "banana", "fish"}
MAX_RESPONSE_BYTES = 2_000_000
HTTP_TIMEOUT_SECONDS = 30


class UpdateError(Exception):
    """Raised when source or existing data cannot be safely merged."""


def fetch_json(url: str) -> Any:
    request = Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "tadbira-market-price-refresh/1.0",
        },
    )
    try:
        with urlopen(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            final_url = response.geturl()
            if response.status != 200:
                raise UpdateError(f"Source request failed with HTTP {response.status}.")
            if urlparse(final_url).hostname != "www.souqkhodar.com":
                raise UpdateError("Source redirected away from the approved feed host.")
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except HTTPError as error:
        raise UpdateError(f"Source request failed with HTTP {error.code}.") from None
    except URLError as error:
        reason = getattr(error, "reason", "network error")
        raise UpdateError(f"Source request failed: {reason}.") from None
    except TimeoutError:
        raise UpdateError("Source request timed out.") from None

    if len(body) > MAX_RESPONSE_BYTES:
        raise UpdateError("Source JSON exceeded the size limit.")
    try:
        return json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise UpdateError("Source did not return valid UTF-8 JSON.") from None


def valid_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def parse_date(value: Any, label: str) -> date:
    if not isinstance(value, str):
        raise UpdateError(f"{label} is missing or is not text.")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise UpdateError(f"{label} is not a valid YYYY-MM-DD date.") from None
    if parsed.isoformat() != value:
        raise UpdateError(f"{label} is not in canonical YYYY-MM-DD form.")
    return parsed


def validate_fetch_time(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise UpdateError("The feed is missing its fetchedAt timestamp.")
    candidate = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(candidate)
    except ValueError:
        raise UpdateError("The feed fetchedAt timestamp is invalid.") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise UpdateError("The feed fetchedAt timestamp has no timezone.")
    return value


def validate_feed(feed: Any) -> tuple[date, str, list[dict[str, Any]]]:
    if not isinstance(feed, dict):
        raise UpdateError("The price feed root is not a JSON object.")

    bulletin_date = parse_date(feed.get("date"), "Feed date")
    fetched_at = validate_fetch_time(feed.get("fetchedAt"))
    if feed.get("source") != EXPECTED_SOURCE:
        raise UpdateError("The feed source URL changed; refusing to ingest an unreviewed source.")

    items = feed.get("items")
    count = feed.get("count")
    if not isinstance(items, list) or not items:
        raise UpdateError("The feed items field is missing or empty.")
    if not isinstance(count, int) or isinstance(count, bool) or count != len(items):
        raise UpdateError("Feed count does not match the items array.")

    clean: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for position, source_item in enumerate(items, start=1):
        if not isinstance(source_item, dict):
            raise UpdateError(f"Feed row {position} is not an object.")
        name = source_item.get("name")
        unit = source_item.get("unit")
        category = source_item.get("cat")
        if not isinstance(name, str) or not name.strip():
            raise UpdateError(f"Feed row {position} has no item name.")
        if not isinstance(unit, str) or not unit.strip():
            raise UpdateError(f"Feed row {position} has no unit.")
        if category not in ALLOWED_CATEGORIES:
            raise UpdateError(f"Feed row {position} has an unreviewed category.")
        low = source_item.get("min")
        high = source_item.get("max")
        if not valid_number(low) or not valid_number(high):
            raise UpdateError(f"Feed row {position} has a non-numeric price range.")
        if low > high:
            raise UpdateError(f"Feed row {position} has an inverted price range.")

        # Copy source values as published, including numeric zeros.
        item = {
            key: source_item[key]
            for key in ("name", "unit", "min", "max", "pack", "cat", "pic")
            if key in source_item
        }
        identity = "|".join(
            str(item.get(key, "")) for key in ("cat", "name", "unit", "pack", "pic")
        )
        item_id = "obour-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]
        if item_id in seen_ids:
            raise UpdateError("The feed contains duplicate generated item identities.")
        seen_ids.add(item_id)
        item["id"] = item_id
        item["date"] = bulletin_date.isoformat()
        item["source_id"] = "obour-wholesale"
        clean.append(item)

    return bulletin_date, fetched_at, clean


def validate_history(history: Any) -> dict[str, dict[str, list[int | float]]]:
    if not isinstance(history, dict):
        raise UpdateError("The history feed root is not a JSON object.")
    clean: dict[str, dict[str, list[int | float]]] = {}
    for day_text, rows in history.items():
        day = parse_date(day_text, "History date")
        if not isinstance(rows, dict):
            raise UpdateError(f"History entry for {day.isoformat()} is not an object.")
        clean[day.isoformat()] = {}
        for name, range_value in rows.items():
            if not isinstance(name, str) or not name.strip():
                continue
            if (
                isinstance(range_value, list)
                and len(range_value) >= 2
                and valid_number(range_value[0])
                and valid_number(range_value[1])
                and range_value[0] <= range_value[1]
            ):
                clean[day.isoformat()][name] = [range_value[0], range_value[1]]
    return clean


def apply_changes(
    items: list[dict[str, Any]],
    history: dict[str, dict[str, list[int | float]]],
    bulletin_date: date,
) -> list[dict[str, Any]]:
    prior_dates = sorted(day for day in history if day < bulletin_date.isoformat())
    result: list[dict[str, Any]] = []
    for raw in items:
        item = dict(raw)
        previous: tuple[str, int | float, int | float] | None = None
        for day in reversed(prior_dates):
            previous_range = history[day].get(item["name"])
            if previous_range is not None:
                previous = (day, previous_range[0], previous_range[1])
                break
        if previous is not None:
            previous_day, previous_low, previous_high = previous
            previous_mid = (previous_low + previous_high) / 2
            current_mid = (item["min"] + item["max"]) / 2
            if previous_mid != 0:
                percent = int(
                    Decimal(str((current_mid - previous_mid) / previous_mid * 100)).quantize(
                        Decimal("1"), rounding=ROUND_HALF_UP
                    )
                )
                item["change_pct"] = percent
                item["change_from_date"] = previous_day
                item["previous_range"] = [previous_low, previous_high]
                item["change_basis"] = "range_midpoint"
        result.append(item)
    return result


def read_current(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise UpdateError(f"Required existing data file is missing: {path}.")
    try:
        current = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise UpdateError("Existing data/prices.json is not readable valid JSON.") from None
    if not isinstance(current, dict):
        raise UpdateError("Existing data/prices.json root is not an object.")
    if not isinstance(current.get("items"), list):
        raise UpdateError("Existing data/prices.json is missing its retail items array.")
    if not isinstance(current.get("sources"), list):
        raise UpdateError("Existing data/prices.json is missing its sources array.")
    return current


def existing_obour_date(current: dict[str, Any]) -> date | None:
    dates: list[date] = []
    for source in current["sources"]:
        if isinstance(source, dict) and source.get("id") == "obour-wholesale":
            if source.get("date"):
                dates.append(parse_date(source["date"], "Saved Obour source date"))
    rows = current.get("wholesale_items", [])
    if not isinstance(rows, list):
        raise UpdateError("Existing wholesale_items field is not an array.")
    for row in rows:
        if isinstance(row, dict) and row.get("source_id") == "obour-wholesale" and row.get("date"):
            dates.append(parse_date(row["date"], "Saved Obour item date"))
    return max(dates) if dates else None


def merge_data(
    current: dict[str, Any],
    feed: Any,
    history: Any,
) -> tuple[dict[str, Any], dict[str, Any]]:
    bulletin_date, fetched_at, feed_items = validate_feed(feed)
    clean_history = validate_history(history)
    old_date = existing_obour_date(current)
    if old_date is not None and bulletin_date < old_date:
        raise UpdateError(
            "The received bulletin is older than the saved Obour data; refusing to roll back."
        )

    wholesale_items = apply_changes(feed_items, clean_history, bulletin_date)
    result = dict(current)
    result["wholesale_items"] = wholesale_items

    sources = [dict(source) if isinstance(source, dict) else source for source in current["sources"]]
    obour_source = {
        "id": "obour-wholesale",
        "name": "سوق العبور",
        "publisher": "سوق الخضار",
        "label": "سعر الجملة في سوق العبور",
        "type": "wholesale",
        "url": feed["source"],
        "feed_url": FEED_URL,
        "history_url": HISTORY_URL,
        "date": bulletin_date.isoformat(),
        "fetched_at": fetched_at,
        "change_basis": "range_midpoint",
        "previous_data_dates": sorted(clean_history),
    }
    matching = [
        index
        for index, source in enumerate(sources)
        if isinstance(source, dict) and source.get("id") == "obour-wholesale"
    ]
    if len(matching) > 1:
        raise UpdateError("Existing source metadata has duplicate Obour entries.")
    if matching:
        sources[matching[0]] = obour_source
    else:
        sources.append(obour_source)
    result["sources"] = sources

    summary = {
        "bulletin_date": bulletin_date.isoformat(),
        "fetched_at": fetched_at,
        "item_count": len(wholesale_items),
        "history_dates": len(clean_history),
    }
    return result, summary


def _without_fetch_stamp(data: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in data.items() if key != "fetched_at"}


def write_if_changed(path: Path, data: dict[str, Any]) -> bool:
    serialized = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    try:
        previous = path.read_text(encoding="utf-8")
    except OSError as error:
        raise UpdateError(f"Could not read destination JSON: {error}.") from None
    if serialized == previous:
        return False

    # Only the fetch timestamp moved: no price, bulletin or retail change, so leave
    # the file untouched and skip the commit entirely.
    try:
        previous_data = json.loads(previous)
    except ValueError:
        previous_data = None
    if isinstance(previous_data, dict) and _without_fetch_stamp(previous_data) == _without_fetch_stamp(data):
        return False

    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=".prices-",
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
        raise UpdateError(f"Could not safely write data/prices.json: {error}.") from None
    return True


def main() -> int:
    try:
        current = read_current(DATA_PATH)
        feed = fetch_json(FEED_URL)
        history = fetch_json(HISTORY_URL)
        merged, summary = merge_data(current, feed, history)
        changed = write_if_changed(DATA_PATH, merged)
    except UpdateError as error:
        print(f"Price refresh stopped safely: {error}", file=sys.stderr)
        return 1

    summary["changed"] = changed
    print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
