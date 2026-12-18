from dataclasses import dataclass
import json
import logging

from google.genai import types

import config
import services.gemini as gemini_service
from services.sheets import fetch_sku_bag_map

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SkuResolution:
    """Result of resolving a bag SKU for a listing item."""

    sku: str | None
    bag: str | None
    status: str  # "matched", "unmatched", "skipped", or "error"
    reason: str | None = None


def build_sku_match_prompt(item_data: dict, available_bags: list[str]) -> str:
    """Builds the text-only Gemini prompt for selecting an exact Bag key or null."""
    item_summary = {
        "title": item_data.get("title", ""),
        "product_category": item_data.get("product_category", ""),
        "size": item_data.get("size", ""),
        "description": item_data.get("description", ""),
        "fit_and_features": item_data.get("fit_and_features", ""),
        "style_notes": item_data.get("style_notes", ""),
    }

    bags_json = json.dumps(available_bags, ensure_ascii=True)
    item_json = json.dumps(item_summary, ensure_ascii=True, indent=2)

    return (
        "Select the single matching Bag code from the live list for this clothing/accessory item, "
        "or return null if no bag in the list matches.\n\n"
        f"Available Bags (exact strings): {bags_json}\n\n"
        f"Item Details:\n{item_json}\n\n"
        "Category Prefix Guide:\n"
        "- CGO: Cargo pants\n"
        "- DRS: Dresses, jumpsuits, rompers\n"
        "- JKT: Jackets, coats, blazers\n"
        "- JNS: Jeans (denim jeans only)\n"
        "- LOU: Lounge pants, pajamas, sleepwear (including pajama pants, pajama tops, pajama shorts, and pajama sets)\n"
        "- PNT: Pants, trousers, leggings (excluding jeans, cargo pants, lounge pants, and pajama pants)\n"
        "- SHOR: Shorts\n"
        "- SKT: Skirts\n"
        "- SSH: Sweatshirts, hoodies\n"
        "- SWT: Sweaters, cardigans\n"
        "- TNK: Tanks, tank tops, camisoles\n"
        "- TOP: Tops, blouses, button-downs (excluding t-shirts and tanks/camisoles)\n"
        "- TSRT: T-shirts, graphic tees\n"
        "- Additional prefixes may appear in Available Bags; match those using standard apparel abbreviations.\n\n"
        "Size Conversion & Edge Rules:\n"
        "- Convert numeric women's sizes to letter sizes: 00/0 -> XS, 2/4 -> S, 6/8 -> M, 10/12 -> L, 14/16 -> XL.\n"
        "- Convert waist sizes to letter sizes: 24-25 -> XS, 26-27 -> S, 28-29 -> M, 30-31 -> L, 32+ -> XL.\n"
        "- Fold XXS/XS into S or S-M when no -XS bag exists for that item's garment type.\n"
        "- Fold XXL/2XL/3XL/1X/2X+ into L-XL for that item's garment type.\n\n"
        "Strict Type Matching Rules (No Cross-Type Fallback):\n"
        "- If an item's type has its own dedicated prefix (such as CGO, JNS, LOU, TSRT, TNK, etc.) and no bag exists "
        "for that prefix and size (for example, Jeans in L/XL when only JNS-S-M exists, a T-shirt in L/XL when "
        "only TSRT-S-M exists, or a Tank when no matching TNK-... bag exists for that size), return null. "
        "Do NOT fall back to a broader prefix like PNT or TOP.\n"
        "- Non-clothing or unlisted types (such as shoes, handbags, hats, sunglasses, scarves) must return null "
        "unless a matching bag prefix exists in Available Bags.\n\n"
        "Output JSON only (no prose, no code fences) with this exact schema:\n"
        '{"bag": "<exact Bag from Available Bags or null>"}'
    )


def match_bag_via_gemini(item_data: dict, available_bags: list[str]) -> str | None:
    """Runs a fast text-only Gemini call to pick an exact Bag string or None."""
    prompt = build_sku_match_prompt(item_data, available_bags)
    config_obj = types.GenerateContentConfig(
        response_mime_type="application/json",
        temperature=0,
    )
    response = gemini_service.client.models.generate_content(
        model="gemini-flash-latest",
        contents=[prompt],
        config=config_obj,
    )
    raw_text = (response.text or "").replace("```json", "").replace("```", "").strip()
    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object from SKU matcher, got {type(parsed).__name__}")

    bag = parsed.get("bag")
    if bag is None:
        return None
    bag_str = str(bag).strip()
    return bag_str or None


def resolve_sku_for_listing(item_data: dict) -> SkuResolution:
    """Resolves the live Column D SKU for a listing item, failing non-fatally on errors."""
    if not config.SKU_SPREADSHEET_ID:
        logger.info("SKU_SPREADSHEET_ID not configured; skipping SKU resolution.")
        return SkuResolution(
            sku=None,
            bag=None,
            status="skipped",
            reason="SKU_SPREADSHEET_ID not configured",
        )

    try:
        bag_map = fetch_sku_bag_map()
        if not bag_map:
            logger.warning("SKU spreadsheet returned no valid bag rows.")
            return SkuResolution(
                sku=None,
                bag=None,
                status="unmatched",
                reason="SKU spreadsheet has no bag rows",
            )

        selected_bag = match_bag_via_gemini(item_data, list(bag_map.keys()))
        if not selected_bag:
            logger.warning("No matching SKU bag found for item '%s'.", item_data.get("title", ""))
            return SkuResolution(
                sku=None,
                bag=None,
                status="unmatched",
                reason="No matching bag in spreadsheet",
            )

        canonical_lookup = {key.lower(): key for key in bag_map}
        canonical_bag = canonical_lookup.get(selected_bag.lower())
        if not canonical_bag:
            logger.warning(
                "Gemini selected bag '%s', which is not present in live spreadsheet.",
                selected_bag,
            )
            return SkuResolution(
                sku=None,
                bag=None,
                status="unmatched",
                reason=f"Invalid bag '{selected_bag}' not in spreadsheet",
            )

        resolved_sku = bag_map[canonical_bag]
        logger.info("Resolved SKU '%s' (bag '%s') for '%s'.", resolved_sku, canonical_bag, item_data.get("title", ""))
        return SkuResolution(
            sku=resolved_sku,
            bag=canonical_bag,
            status="matched",
        )
    except Exception as e:
        logger.warning(f"Failed to resolve SKU for listing: {e}", exc_info=True)
        return SkuResolution(
            sku=None,
            bag=None,
            status="error",
            reason=str(e),
        )


def format_sku_pushover_line(sku_result: SkuResolution) -> str:
    """Formats the SKU status line for Pushover draft notifications."""
    if sku_result.status == "matched" and sku_result.sku:
        return f"SKU: {sku_result.sku}"
    if sku_result.status == "unmatched":
        return "⚠️ SKU: None (unmatched)"
    if sku_result.status == "error":
        return f"⚠️ SKU: lookup failed ({sku_result.reason})"
    return ""
