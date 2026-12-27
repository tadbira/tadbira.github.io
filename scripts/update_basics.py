#!/usr/bin/env python3
"""Refresh data/prices-basics.json from the Spinneys Egypt online shelves.

Spinneys serves its category pages server-rendered, so the daily job can read
them without a browser. Carrefour Egypt answers automated requests with an empty
stub page, so it is not wired here; it stays a manual/browser source.

Every product becomes an offer under one basics item, with its real pack size and
a computed unit price (EGP per kilo or per litre) so the app can pick the
cheapest comparable offer. A product whose pack size is not printed keeps
unit_price = null plus a reason and is left out of the comparison.

Standard library only. The file is left untouched when nothing but the fetch
timestamp changed, so the daily workflow creates no empty commit.
"""

from __future__ import annotations

import json
import re
import sys
from datetime import date, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from price_common import (
    UpdateError,
    build_offers_document,
    fetch_html,
    guard_against_rollback,
    make_offer,
    make_offered_item,
    read_existing,
    write_if_changed,
)

ROOT = Path(__file__).resolve().parents[1]
DATA_PATH = ROOT / "data" / "prices-basics.json"
HOST = "www.spinneys-egypt.com"
SOURCE_NAME = "سبينس مصر (أونلاين)"
SEARCH_URL = "https://www.spinneys-egypt.com/ar/search?q={}"
SEARCHES = (
    "أرز مصري",
    "أرز بسمتي",
    "سكر",
    "زيت عباد الشمس",
    "زيت ذرة",
    "سمن نباتي",
    "سمنة بلدي",
    "فول",
)
UNIT_NOTE = (
    "أسعار رفوف سبينس أونلاين كما هي لحظة القراءة، مش نشرة يومية. "
    "المقارنة على سعر الوحدة (جنيه/كيلو أو جنيه/لتر): pack_size بالكيلو أو اللتر "
    "(900 جم = 0.9) وpack_text الحجم اللي مكتوب على المنتج. العرض اللي حجمه مش مكتوب "
    "بياخد unit_price = null + سبب وبيتشال من المقارنة. item.min = أرخص سعر وحدة، "
    "item.max = أغلى سعر وحدة، avg = متوسط العروض القابلة للمقارنة."
)

# (variant_key, variant_label, comparison unit, any-of, qualifier-any, never)
ITEM_RULES: list[tuple[str, str, str, tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = [
    ("sugar_brown", "سكر بني", "كيلو", ("سكر", "sugar"), ("بني", "brown"), ()),
    ("sugar_white", "سكر أبيض معبأ", "كيلو", ("سكر", "sugar"), ("ابيض", "white"),
     ("دقيق", "flour", "ميكس", "mix", "خميرة", "yeast", "فانيليا", "vanilla", "كاكاو",
      "cocoa", "شوكولاتة", "chocolate", "عسل", "honey", "مربى", "jam")),
    ("sugar_unspecified", "سكر (النوع غير مذكور)", "كيلو", ("سكر", "sugar"), (),
     ("دقيق", "flour", "ميكس", "mix", "خميرة", "yeast", "فانيليا", "vanilla", "كاكاو",
      "cocoa", "شوكولاتة", "chocolate", "عسل", "honey", "مربى", "jam")),
    ("rice_basmati", "أرز بسمتي", "كيلو", ("بسمتي", "basmati"), (), ()),
    ("rice_egyptian_packed", "أرز مصري معبأ", "كيلو", ("أرز", "rice"), ("مصري", "egyptian"),
     ("بسمتي", "basmati", "دقيق", "flour", "فيرمشيلي", "vermicelli", "مكرونة", "pasta",
      "noodle", "ريزو", "rizo", "برياني", "biryani", "ياسمين", "jasmine")),
    ("rice_other", "أرز (النوع غير مذكور)", "كيلو", ("أرز", "rice"), (),
     ("بسمتي", "basmati", "دقيق", "flour", "فيرمشيلي", "vermicelli", "مكرونة", "pasta",
      "noodle", "ريزو", "rizo", "برياني", "biryani", "ياسمين", "jasmine")),
    ("oil_sunflower", "زيت عباد شمس", "لتر", ("عباد الشمس", "sunflower"), (),
     ("تونه", "تونة", "ماكريل", "سردين", "معلب", "tuna", "mackerel", "sardine",
      "رنجه", "رنجة", "سمك", "فيليه", "herring", "fish", "سالمون", "سلمون")),
    ("oil_corn", "زيت ذرة", "لتر", ("زيت ذرة", "زيت الذرة", "corn oil"), (),
     ("فشار", "popcorn", "دقيق", "flour", "تونه", "تونة", "ماكريل", "سردين", "tuna",
      "mackerel", "رنجه", "رنجة", "سمك", "فيليه", "herring", "fish")),
    ("oil_mixed", "زيت خليط", "لتر", ("زيت خليط", "خليط زيوت", "mixed oil"), (), ()),
    ("ghee_vegetable", "سمنة نباتي (مسلى صناعي)", "كيلو", ("سمن", "ghee"),
     ("نباتي", "vegetable"), ("خليط", "blend")),
    ("ghee_baladi", "سمنة بلدي طبيعي", "كيلو", ("سمن", "ghee"),
     ("بلدي", "جاموس", "بقري", "طبيعي", "natural", "buffalo", "cow"),
     ("نباتي", "vegetable", "خليط")),
    ("ful_canned", "فول مدمس (معلب)", "كيلو", ("مدمس", "canned", "foul medames"), (), ()),
    ("ful_dry", "فول جاف", "كيلو", ("فول", "foul", "fava"), (),
     ("لوبيا", "فاصوليا", "white beans", "حمص", "chickpea", "عدس", "lentil", "فشار",
      "popcorn", "ترمس", "lupin", "قمح", "wheat", "كسكس", "couscous", "سوداني", "peanut",
      "مدمس", "canned")),
]

_SIZE_RE = re.compile(
    r"(\d+(?:[.,]\d+)?)\s*(كيلوجرام|كيلوغرام|كيلو جرام|كجم|كيلو|كج|جرام|غرام|جم|"
    r"kg|kgs|gram|grams|gm|gms|g|ltr|liter|litre|lt|l|مل|ml)(?![\w\u0600-\u06FF])",
    re.IGNORECASE,
)
_TO_BASE = {
    "كجم": ("kg", 1.0), "كيلو جرام": ("kg", 1.0), "كيلو": ("kg", 1.0), "كج": ("kg", 1.0),
    "كيلوجرام": ("kg", 1.0), "كيلوغرام": ("kg", 1.0),
    "كج.": ("kg", 1.0), "kg": ("kg", 1.0), "kgs": ("kg", 1.0),
    "جرام": ("g", 0.001), "جم": ("g", 0.001), "غرام": ("g", 0.001),
    "g": ("g", 0.001), "gm": ("g", 0.001), "gms": ("g", 0.001),
    "gram": ("g", 0.001), "grams": ("g", 0.001),
    "لتر": ("l", 1.0), "ltr": ("l", 1.0), "liter": ("l", 1.0), "litre": ("l", 1.0),
    "lt": ("l", 1.0), "l": ("l", 1.0),
    "مل": ("ml", 0.001), "ml": ("ml", 0.001),
}

_CARD_RE = re.compile(r"<article class=\"ProductCard(.*?)</article>", re.S)
_NAME_RE = re.compile(r"<p class=\"product-name[^\"]*\">(.*?)</p>", re.S)
_PRICE_RE = re.compile(r"<bdi dir=\"ltr\">([\d.,]+)</bdi>")
_LINK_RE = re.compile(r"href=\"(/ar/product/[^\"]+)\"")


def strip_tags(text: str) -> str:
    return re.sub(r"<[^>]+>", "", text).replace("&amp;", "&").strip()


def parse_pack(name: str) -> tuple[float | None, str | None, str]:
    """Read the printed pack size out of a product name."""
    match = _SIZE_RE.search(name)
    if not match:
        return None, None, "الحجم مش مكتوب في اسم المنتج على صفحة سبينس."
    amount = float(match.group(1).replace(",", "."))
    word = match.group(2).lower()
    if word not in _TO_BASE:
        return None, None, f"الوحدة {word} مش معروفة."
    base_unit, factor = _TO_BASE[word]
    if base_unit in ("g", "ml") and amount >= 1000:
        base_unit = "kg" if base_unit == "g" else "l"
        amount = amount / 1000
        factor = 1.0
    size = amount * factor
    if size <= 0:
        return None, None, "الحجم المطبوع غير صالح."
    return size, base_unit, match.group(0)


_NORMALISE = (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ى", "ي"), ("ة", "ه"), ("ئ", "ي"), ("ؤ", "و"))


def normalize(text: str) -> str:
    """Fold Arabic letter variants and case so keyword matching is stable."""
    folded = text.lower()
    for source, target in _NORMALISE:
        folded = folded.replace(source, target)
    return re.sub(r"[\u064B-\u0652]", "", folded)


def classify(name: str) -> tuple[str, str, str] | None:
    """Return (variant_key, variant_label, comparison unit) for a product."""
    lowered = normalize(name)
    for variant_key, variant_label, unit, must_any, must_qual, never in ITEM_RULES:
        if not any(normalize(word) in lowered for word in must_any):
            continue
        if must_qual and not any(normalize(word) in lowered for word in must_qual):
            continue
        if any(normalize(word) in lowered for word in never):
            continue
        return variant_key, variant_label, unit
    return None


def parse_page(html: str, label: str) -> list[dict[str, Any]]:
    cards = _CARD_RE.findall(html)
    if not cards:
        raise UpdateError(f"{label}: no product cards were found on the search page.")
    products: list[dict[str, Any]] = []
    for card in cards:
        name_match = _NAME_RE.search(card)
        price_match = _PRICE_RE.search(card)
        if not name_match or not price_match:
            continue
        name = strip_tags(name_match.group(1))
        if not name:
            continue
        try:
            price = float(price_match.group(1).replace(",", ""))
        except ValueError:
            continue
        link_match = _LINK_RE.search(card)
        products.append(
            {
                "name": name,
                "price": price,
                "url": "https://www.spinneys-egypt.com" + link_match.group(1)
                if link_match
                else "https://www.spinneys-egypt.com/ar/",
            }
        )
    if not products:
        raise UpdateError(f"{label}: product cards were found but none carried a name and a price.")
    return products


def build_items(products: list[dict[str, Any]], today: date) -> list[dict[str, Any]]:
    grouped: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    labels: dict[tuple[str, str, str], str] = {}
    for product in products:
        # The English URL slug carries words the Arabic label may drop
        # ("canned", "tuna"), so both are matched.
        slug = product["url"].rsplit("/", 1)[-1].replace("-", " ")
        target = classify(product["name"] + " " + slug)
        if target is None:
            continue
        variant_key, variant_label, unit = target
        size, pack_unit, pack_text = parse_pack(product["name"])
        note = ""
        if variant_key == "غير محدد":
            note = "اسم المنتج مش بيحدد النوع (مثلاً أبيض ولا بني) فمتحطش في نوع على غير الحقيقة."
        offer = make_offer(
            offer_id="sp-" + re.sub(r"[^a-z0-9]+", "-", product["url"].rsplit("/", 1)[-1].lower())[:60],
            label=product["name"],
            source=SOURCE_NAME,
            source_url=product["url"],
            price_min=product["price"],
            price_max=product["price"],
            pack_text=pack_text if size else "غير مذكور",
            pack_size=size,
            pack_unit=pack_unit,
            unit_price_unit=unit,
            bulletin_date=today,
            price_kind="retail",
            variant_key=variant_key,
            variant_label=variant_label,
            note=note,
            unit_price_reason="" if size else pack_text,
        )
        group = (variant_key, variant_label, unit)
        grouped.setdefault(group, []).append(offer)
        labels[group] = variant_label

    items: list[dict[str, Any]] = []
    for group, offers in grouped.items():
        variant_key, variant_label, unit = group
        priced = [o for o in offers if o["unit_price_min"] is not None]
        if not priced:
            continue
        # A unit price far below the item's median is a data error or a unit mix-up
        # (a 110 g tin priced as cooking oil, say). It is dropped and the item says so.
        ordered = sorted(o["unit_price_min"] for o in priced)
        middle = ordered[len(ordered) // 2]
        floor = 0.3 * middle
        kept = [o for o in offers if o["unit_price_min"] is None or o["unit_price_min"] >= floor]
        dropped = len(offers) - len(kept)
        note = ""
        if dropped:
            note = (
                f"اتشال {dropped} عرض بسعر وحدة شاذ (أقل من 30% من متوسط الصنف) "
                "لأنه غالبًا غلط في المصدر أو وحدة مختلفة."
            )
        if not any(o["unit_price_min"] is not None for o in kept):
            continue
        items.append(
            make_offered_item(
                name=variant_label,
                category="basics",
                variant_key=variant_key,
                unit=unit,
                offers=kept,
                note=note,
            )
        )
    return items


def main() -> int:
    try:
        today = datetime.now(ZoneInfo("Africa/Cairo")).date()
        products: list[dict[str, Any]] = []
        seen_urls: set[str] = set()
        for query in SEARCHES:
            url = SEARCH_URL.format(quote(query))
            for product in parse_page(fetch_html(url, HOST), f"search:{query}"):
                if product["url"] in seen_urls:
                    continue
                seen_urls.add(product["url"])
                products.append(product)
        items = build_items(products, today)
        if not items:
            raise UpdateError("No basics item could be built from the Spinneys search results.")
        document = build_offers_document(
            source=SOURCE_NAME,
            source_url=SEARCH_URL.format(quote(SEARCHES[0])),
            kind="retail",
            bulletin_date=today,
            unit_note=UNIT_NOTE,
            items=items,
        )
        existing = read_existing(DATA_PATH)
        guard_against_rollback(existing, document, "data/prices-basics.json")
        changed = write_if_changed(DATA_PATH, document)
    except UpdateError as error:
        print(f"Basics refresh stopped safely: {error}", file=sys.stderr)
        return 1

    summary = {
        "bulletin_date": document["bulletin_date"],
        "items": len(document["items"]),
        "offers": sum(len(item["offers"]) for item in document["items"]),
        "changed": changed,
    }
    print(json.dumps(summary, ensure_ascii=False, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
