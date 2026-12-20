import json
import logging
import os
import uuid
from typing import List, Optional

import requests
import shopify

from services.gcs import get_bucket
from services.shopify import client

logger = logging.getLogger(__name__)


def create_draft_product(
    title: str,
    body_html: str,
    vendor: str,
    tags: List[str],
    size: str,
    price: str,
    sku: Optional[str] = None,
) -> tuple[int, Optional[int]]:
    """Creates a draft Shopify product with a single Size variant and returns (product_id, inventory_item_id)."""
    client.activate_shopify_session(force_refresh=False)
    new_product = shopify.Product()
    new_product.title = title
    new_product.body_html = body_html
    new_product.vendor = vendor
    new_product.tags = ",".join(tags)
    new_product.status = "draft"
    new_product.options = [{"name": "Size"}]

    variant_payload = {
        "price": price,
        "option1": size,
        "inventory_management": "shopify",
    }
    if sku:
        variant_payload["sku"] = sku
    variant = shopify.Variant(variant_payload)
    new_product.variants = [variant]

    if not client.run_shopify_rest_with_retry(new_product.save):
        raise Exception("Failed to save to Shopify")

    inventory_item_id = (
        getattr(new_product.variants[0], "inventory_item_id", None)
        if new_product.variants
        else None
    )
    return new_product.id, inventory_item_id


def attach_product_image(product_id: int, image_url: str, path: str) -> bool:
    """Attaches a single image URL to a Shopify product and returns whether saving succeeded."""
    img = shopify.Image()
    img.product_id = product_id
    img.src = image_url
    if not client.run_shopify_rest_with_retry(img.save):
        errors = img.errors.full_messages() if hasattr(img, "errors") else "Unknown error"
        logger.warning(f"Failed to attach image {path} to product {product_id}. Errors: {errors}")
        return False
    logger.info(f"Attached image {path} to product {product_id}")
    return True


def build_admin_product_url(shop_url: str, product_id: int) -> str:
    """Builds the Shopify Admin product URL for a given store URL and product ID."""
    store_name = client.get_shop_domain(shop_url).split(".")[0]
    return f"https://admin.shopify.com/store/{store_name}/products/{product_id}"


def upload_videos_to_shopify(product_id: int, video_paths: List[str]) -> None:
    """Uploads GCS-hosted videos as Shopify product media via GraphQL."""
    if not video_paths:
        return

    product_gid = f"gid://shopify/Product/{product_id}"

    media_inputs = []

    staged_upload_mutation = """
    mutation stagedUploadsCreate($input: [StagedUploadInput!]!) {
      stagedUploadsCreate(input: $input) {
        stagedTargets {
          url
          resourceUrl
          parameters {
            name
            value
          }
        }
        userErrors {
          field
          message
        }
      }
    }
    """

    for path in video_paths:
        filename = os.path.basename(path)
        mime_type = "video/quicktime" if filename.lower().endswith(".mov") else "video/mp4"

        logger.info(f"Downloading video from GCS for staging: {path}")
        blob = get_bucket().blob(path)
        video_bytes = blob.download_as_bytes()
        file_size_str = str(len(video_bytes))

        # 1. Request staging URL
        stage_payload = client.run_graphql_query(
            staged_upload_mutation,
            {
                "input": [{
                    "resource": "VIDEO",
                    "filename": filename,
                    "mimeType": mime_type,
                    "fileSize": file_size_str,
                    "httpMethod": "POST",
                }]
            },
        )

        stage_data = stage_payload.get("data", {}).get("stagedUploadsCreate", {})
        if stage_data.get("userErrors"):
            raise ValueError(f"Staged upload user errors: {stage_data['userErrors']}")

        target = stage_data["stagedTargets"][0]
        upload_url = target["url"]
        resource_url = target["resourceUrl"]
        parameters = {p["name"]: p["value"] for p in target["parameters"]}

        logger.info(f"Uploading video to Shopify staging ({len(video_bytes)} bytes)...")
        # 2. Upload file to staging URL
        files = {"file": (filename, video_bytes, mime_type)}
        upload_response = requests.post(upload_url, data=parameters, files=files, timeout=120)
        upload_response.raise_for_status()

        logger.info(f"Staged video successfully: {resource_url}")

        # 3. Add to media inputs for productCreateMedia
        media_inputs.append(
            {
                "mediaContentType": "VIDEO",
                "originalSource": resource_url,
            }
        )

    mutation = """
    mutation productCreateMedia($media: [CreateMediaInput!]!, $productId: ID!) {
      productCreateMedia(media: $media, productId: $productId) {
        media {
          alt
          mediaContentType
          status
        }
        mediaUserErrors {
          field
          message
        }
        product {
          id
        }
      }
    }
    """

    payload = client.run_graphql_query(
        mutation,
        {
            "media": media_inputs,
            "productId": product_gid,
        },
    )

    media_result = payload.get("data", {}).get("productCreateMedia", {})
    media_user_errors = media_result.get("mediaUserErrors", [])
    if media_user_errors:
        logger.error(f"Shopify mediaUserErrors: {json.dumps(media_user_errors, ensure_ascii=True)}")
        logger.error(
            "Shopify productCreateMedia debug context: "
            + json.dumps(
                {
                    "product_gid": product_gid,
                    "video_paths": video_paths,
                    "media_inputs": media_inputs,
                    "media_response": media_result.get("media", []),
                },
                ensure_ascii=True,
            )
        )
        raise ValueError(f"Shopify media user errors: {media_user_errors}")


def fetch_publications(use_cache: bool = True) -> list:
    """Returns all Shopify publications (sales channels) as a list of {id, name} dicts."""
    cache_key = "publications"
    if use_cache:
        cached = client._metadata_cache.get(cache_key)
        if cached is not None:
            return cached

    publications_query = """
    query GetPublications {
      publications(first: 250) {
        nodes {
          id
          name
        }
      }
    }
    """
    query_payload = client.run_graphql_query(publications_query)
    nodes = query_payload.get("data", {}).get("publications", {}).get("nodes", [])
    if use_cache and nodes:
        client._metadata_cache.set(cache_key, nodes)
    return nodes


def fetch_primary_location_gid(use_cache: bool = True) -> Optional[str]:
    """Returns the first active Shopify Location GID via GraphQL, cached with TTL."""
    cache_key = "primary_location_gid"
    if use_cache:
        cached = client._metadata_cache.get(cache_key)
        if cached is not None:
            return cached

    locations_query = """
    query GetPrimaryLocation {
      locations(first: 1) {
        nodes {
          id
        }
      }
    }
    """
    query_payload = client.run_graphql_query(locations_query)
    nodes = query_payload.get("data", {}).get("locations", {}).get("nodes", [])
    location_gid = nodes[0].get("id") if nodes else None
    if use_cache and location_gid:
        client._metadata_cache.set(cache_key, location_gid)
    return location_gid


def publish_product_to_all_channels(product_id: int, publication_ids: Optional[List[str]] = None) -> int:
    """Publishes a product to all available Shopify sales channels.
    Pass publication_ids to avoid re-fetching the publications for every product."""
    product_gid = f"gid://shopify/Product/{product_id}"

    if publication_ids is None:
        publication_ids = [publication.get("id") for publication in fetch_publications() if publication.get("id")]
    if not publication_ids:
        logger.info("No Shopify publications found; skipping channel publishing.")
        return 0

    publish_mutation = """
    mutation PublishToChannels($id: ID!, $input: [PublicationInput!]!) {
      publishablePublish(id: $id, input: $input) {
        publishable {
          availablePublicationsCount {
            count
          }
          resourcePublicationsCount {
            count
          }
        }
        shop {
          id
        }
        userErrors {
          field
          message
        }
      }
    }
    """
    publish_input = [{"publicationId": publication_id} for publication_id in publication_ids]
    publish_payload = client.run_graphql_query(publish_mutation, {"id": product_gid, "input": publish_input})
    user_errors = (
        publish_payload.get("data", {})
        .get("publishablePublish", {})
        .get("userErrors", [])
    )
    if user_errors:
        raise ValueError(f"Shopify publish user errors: {user_errors}")

    return len(publication_ids)


def set_inventory_quantity(inventory_item_id: int, quantity: int = 1) -> None:
    """Sets the available inventory quantity using the inventorySetQuantities GraphQL mutation."""
    location_gid = fetch_primary_location_gid()
    if not location_gid:
        logger.warning("No locations found to set inventory.")
        return

    inventory_item_gid = f"gid://shopify/InventoryItem/{inventory_item_id}"

    idempotency_key = str(uuid.uuid4())

    mutation = f"""
    mutation inventorySetQuantities($input: InventorySetQuantitiesInput!) {{
      inventorySetQuantities(input: $input) @idempotent(key: "{idempotency_key}") {{
        userErrors {{
          field
          message
        }}
      }}
    }}
    """

    variables = {
        "input": {
            "name": "available",
            "reason": "correction",
            "quantities": [
                {
                    "inventoryItemId": inventory_item_gid,
                    "locationId": location_gid,
                    "quantity": quantity,
                    "changeFromQuantity": 0,
                }
            ],
        }
    }

    payload = client.run_graphql_query(mutation, variables)
    user_errors = payload.get("data", {}).get("inventorySetQuantities", {}).get("userErrors", [])
    if user_errors:
        raise ValueError(f"Inventory user errors: {user_errors}")


def update_inventory_item_customs(inventory_item_id: int, country_code: str = "US") -> None:
    """Sets the customs information (Country of origin) on the Shopify InventoryItem."""
    inventory_item_gid = f"gid://shopify/InventoryItem/{inventory_item_id}"
    mutation = """
    mutation inventoryItemUpdate($id: ID!, $input: InventoryItemInput!) {
      inventoryItemUpdate(id: $id, input: $input) {
        inventoryItem {
          id
          countryCodeOfOrigin
        }
        userErrors {
          field
          message
        }
      }
    }
    """
    variables = {
        "id": inventory_item_gid,
        "input": {
            "countryCodeOfOrigin": country_code,
        },
    }
    payload = client.run_graphql_query(mutation, variables)
    user_errors = payload.get("data", {}).get("inventoryItemUpdate", {}).get("userErrors", [])
    if user_errors:
        logger.warning(f"Failed to set country of origin on inventory item {inventory_item_id}: {user_errors}")
    else:
        logger.info(f"Successfully set country of origin to '{country_code}' for inventory item {inventory_item_id}")
