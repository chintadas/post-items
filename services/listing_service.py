import asyncio
import logging

from config import SHOPIFY_SHOP_URL
from services.gcs import (
    download_images,
    ensure_image_size_limit,
    generate_signed_url,
    get_image_paths_for_folder,
    get_media_paths_for_folder,
    move_folder_to_listed,
)
from services.gemini import analyze_images_via_vlm, sort_images_for_posting
from services.shopify import (
    attach_product_image,
    build_admin_product_url,
    create_draft_product,
    publish_product_to_all_channels,
    set_category_metafields,
    set_inventory_quantity,
    update_inventory_item_customs,
    update_product_category,
    upload_videos_to_shopify,
)
from services.formatting import build_product_body_html
from services.notifications import send_pushover
from services.sku import resolve_sku_for_listing, format_sku_pushover_line

logger = logging.getLogger(__name__)


def build_product_tags(data: dict) -> list[str]:
    """Combines AI styling tags with standard Preloved and department tags."""
    product_tags = list(data.get("tags", []))
    product_tags.extend(["Preloved", "Source: Preloved"])
    department = data.get("department")
    if department:
        product_tags.extend([department, f"Department: {department}"])
    return product_tags


def format_listing_price(raw_price: object) -> str:
    """Formats raw extracted price into a .99-style listing price string."""
    suggested_price = round(float(str(raw_price).strip().lstrip("$£€¥")) - 0.01, 2)
    return f"{suggested_price:.2f}"


async def process_folder_listing(folder_name: str, item_index: int = 1, total_items: int = 1) -> dict:
    """Lists one folder to Shopify and returns operation metadata."""
    logger.info(f"[{folder_name}] Starting listing ({item_index}/{total_items}).")
    image_paths, video_paths = get_media_paths_for_folder(folder_name)
    if not image_paths:
        raise ValueError("No images found in that folder.")

    logger.info(f"[{folder_name}] Found {len(image_paths)} images: {image_paths}")
    image_bytes_by_path = download_images(image_paths)
    data = await analyze_images_via_vlm(image_paths, image_bytes_by_path=image_bytes_by_path)
    sku_result = await asyncio.to_thread(resolve_sku_for_listing, data)
    resolved_sku = sku_result.sku

    product_id, inv_item_id = create_draft_product(
        title=data["title"],
        body_html=build_product_body_html(data, sku=resolved_sku),
        vendor=data["brand"],
        tags=build_product_tags(data),
        size=data["size"],
        price=format_listing_price(data["price"]),
        sku=resolved_sku,
    )

    # Setting inventory_quantity directly on the variant is deprecated in newer APIs,
    # so we explicitly set it using the GraphQL mutation.
    if inv_item_id:
        try:
            set_inventory_quantity(inv_item_id, 1)
            logger.info(f"[{folder_name}] Set inventory quantity to 1 for variant.")
        except Exception as e:
            logger.warning(f"[{folder_name}] Failed to set inventory quantity: {e}")

        try:
            update_inventory_item_customs(inv_item_id, "US")
            logger.info(f"[{folder_name}] Set country of origin to 'US' for variant inventory item.")
        except Exception as e:
            logger.warning(f"[{folder_name}] Failed to set country of origin on inventory item: {e}")

    # Set the Shopify product category (standardized taxonomy)
    try:
        update_product_category(
            product_id,
            data["product_category"],
            title=data.get("title"),
        )
        # After category is set, we can set the specific category metafields
        set_category_metafields(
            product_id=product_id,
            gender=data.get("target_gender"),
            size=data.get("size"),
            category_string=data["product_category"],
            retail=data.get("retail"),
            department=data.get("department"),
            source="Preloved",
        )
    except Exception as e:
        logger.warning(f"[{folder_name}] Failed to set Shopify product category or metafields: {e}")

    # Add images sequentially after product creation
    # Attempting to add many images in the initial product.save()
    # can cause silent failures or dropped images.
    # Order: mannequin front/side/back (or flat front/back), then tags, then the rest.
    ordered_image_paths = await sort_images_for_posting(
        image_paths,
        image_bytes_by_path=image_bytes_by_path,
    )
    for path in ordered_image_paths:
        try:
            ensure_image_size_limit(path, image_data=image_bytes_by_path.pop(path, None))
        except Exception as e:
            logger.warning(f"[{folder_name}] Error checking/resizing image {path}: {e}")

        # Pass bust_cache=True so the cache-busting timestamp is properly signed by GCS
        attach_product_image(product_id, generate_signed_url(path, bust_cache=True), path)

    logger.info(f"[{folder_name}] Shopify save successful (product id: {product_id}).")

    published_count = publish_product_to_all_channels(product_id)
    if published_count:
        logger.info(f"[{folder_name}] Published product {product_id} to {published_count} Shopify channel(s).")

    if video_paths:
        try:
            logger.info(f"[{folder_name}] Attempting to upload {len(video_paths)} video(s) to Shopify...")
            upload_videos_to_shopify(product_id, video_paths)
            logger.info(f"[{folder_name}] Successfully uploaded {len(video_paths)} video(s) to Shopify product media.")
        except Exception as e:
            logger.error(f"[{folder_name}] Failed to upload videos to Shopify: {e}", exc_info=True)

    move_folder_to_listed(folder_name)
    admin_url = build_admin_product_url(SHOPIFY_SHOP_URL, product_id)
    sku_line = format_sku_pushover_line(sku_result)
    msg_lines = [f"✅ {item_index}/{total_items} Published: {data['title']} as a draft."]
    if sku_line:
        msg_lines.append(sku_line)
    msg_lines.append(admin_url)
    msg = "\n".join(msg_lines)
    send_pushover(msg)
    result = {
        "status": "success",
        "product_id": product_id,
        "title": data["title"],
        "sku": resolved_sku,
        "sku_status": sku_result.status,
    }
    if sku_result.reason:
        result["sku_reason"] = sku_result.reason
    logger.info(f"[{folder_name}] Finished listing product {product_id} ({item_index}/{total_items}).")
    return result

async def preview_folder_listing_data(folder_name: str, prompt: str) -> dict:
    """Runs prompt + images through Gemini and returns parsed listing JSON only."""
    image_paths = get_image_paths_for_folder(folder_name)
    if not image_paths:
        raise ValueError("No images found in that folder.")

    logger.info(f"Previewing LLM output for folder '{folder_name}' with {len(image_paths)} images.")
    data = await analyze_images_via_vlm(
        image_paths,
        prompt_override=prompt,
    )
    sku_result = await asyncio.to_thread(resolve_sku_for_listing, data)
    result = {
        "status": "success",
        "folder_name": folder_name,
        "image_count": len(image_paths),
        "product_data": data,
        "sku": sku_result.sku,
        "sku_status": sku_result.status,
    }
    if sku_result.reason:
        result["sku_reason"] = sku_result.reason
    return result
