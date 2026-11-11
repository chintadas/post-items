import json
import logging
import os
import re
import threading
import uuid
from typing import List, Optional
from urllib.parse import urlparse
import requests
import shopify

logger = logging.getLogger(__name__)

from config import (
    SHOPIFY_CLIENT_ID,
    SHOPIFY_CLIENT_SECRET,
    SHOPIFY_SHOP_URL,
    SHOPIFY_API_VERSION,
)
from services.gcs import bucket, generate_signed_url

def get_shop_domain(shop_url: str) -> str:
    """Normalizes SHOPIFY_SHOP_URL into a bare shop domain."""
    parsed = urlparse(shop_url)
    if parsed.netloc:
        return parsed.netloc
    cleaned = shop_url.replace("https://", "").replace("http://", "")
    return cleaned.split("/")[0]

def fetch_shopify_access_token() -> str:
    """Fetches a short-lived Shopify Admin access token via client credentials."""
    if not SHOPIFY_CLIENT_ID or not SHOPIFY_CLIENT_SECRET:
        raise ValueError("SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET must be set.")

    shop_domain = get_shop_domain(SHOPIFY_SHOP_URL)
    token_url = f"https://{shop_domain}/admin/oauth/access_token"
    response = requests.post(
        token_url,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data={
            "grant_type": "client_credentials",
            "client_id": SHOPIFY_CLIENT_ID,
            "client_secret": SHOPIFY_CLIENT_SECRET,
        },
        timeout=20,
    )
    response.raise_for_status()
    token_payload = response.json()
    access_token = token_payload.get("access_token")
    if not access_token:
        raise ValueError(f"No access_token in Shopify response: {token_payload}")
    return access_token

_shopify_access_token = None
_shopify_token_lock = threading.Lock()

def get_shopify_access_token(force_refresh: bool = False) -> str:
    """Retrieves cached token or fetches a fresh one if not set or forced."""
    global _shopify_access_token
    with _shopify_token_lock:
        if force_refresh or not _shopify_access_token:
            _shopify_access_token = fetch_shopify_access_token()
        return _shopify_access_token

def activate_shopify_session_with_fresh_token() -> None:
    """Fetches a fresh access token and activates Shopify session."""
    access_token = get_shopify_access_token(force_refresh=True)
    session = shopify.Session(get_shop_domain(SHOPIFY_SHOP_URL), SHOPIFY_API_VERSION, access_token)
    shopify.ShopifyResource.activate_session(session)

def run_graphql_query(query: str, variables: dict = None, timeout: int = 30) -> dict:
    """Helper method to run a Shopify GraphQL API query or mutation.
    Handles access token injection, endpoint URL construction, and response parsing/errors.
    """
    access_token = get_shopify_access_token()
    shop_domain = get_shop_domain(SHOPIFY_SHOP_URL)
    graphql_url = f"https://{shop_domain}/admin/api/{SHOPIFY_API_VERSION}/graphql.json"
    
    headers = {
        "Content-Type": "application/json",
        "X-Shopify-Access-Token": access_token,
    }
    payload = {
        "query": query,
    }
    if variables:
        payload["variables"] = variables

    response = requests.post(graphql_url, headers=headers, json=payload, timeout=timeout)
    if response.status_code == 401:
        # Cached token likely expired (tokens last ~24h); refresh and retry once.
        headers["X-Shopify-Access-Token"] = get_shopify_access_token(force_refresh=True)
        response = requests.post(graphql_url, headers=headers, json=payload, timeout=timeout)
    response.raise_for_status()
    result = response.json()
    
    if result.get("errors"):
        raise ValueError(f"Shopify GraphQL top-level errors: {result['errors']}")
        
    return result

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
        blob = bucket.blob(path)
        video_bytes = blob.download_as_bytes()
        file_size_str = str(len(video_bytes))
        
        # 1. Request staging URL
        stage_payload = run_graphql_query(
            staged_upload_mutation,
            {
                "input": [{
                    "resource": "VIDEO",
                    "filename": filename,
                    "mimeType": mime_type,
                    "fileSize": file_size_str,
                    "httpMethod": "POST"
                }]
            }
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

    payload = run_graphql_query(
        mutation,
        {
            "media": media_inputs,
            "productId": product_gid,
        }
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

def fetch_publications() -> list:
    """Returns all Shopify publications (sales channels) as a list of {id, name} dicts."""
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
    query_payload = run_graphql_query(publications_query)
    return query_payload.get("data", {}).get("publications", {}).get("nodes", [])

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
    publish_payload = run_graphql_query(publish_mutation, {"id": product_gid, "input": publish_input})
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
    # Fetch first active location using python shopify API
    locations = shopify.Location.find()
    if not locations:
        logger.warning("No locations found to set inventory.")
        return
        
    location_gid = f"gid://shopify/Location/{locations[0].id}"
    inventory_item_gid = f"gid://shopify/InventoryItem/{inventory_item_id}"
    
    import uuid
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
                    "changeFromQuantity": 0
                }
            ]
        }
    }
    
    payload = run_graphql_query(mutation, variables)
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
            "countryCodeOfOrigin": country_code
        }
    }
    payload = run_graphql_query(mutation, variables)
    user_errors = payload.get("data", {}).get("inventoryItemUpdate", {}).get("userErrors", [])
    if user_errors:
        logger.warning(f"Failed to set country of origin on inventory item {inventory_item_id}: {user_errors}")
    else:
        logger.info(f"Successfully set country of origin to '{country_code}' for inventory item {inventory_item_id}")

def update_product_category(product_id: int, category_string: str) -> None:
    """Sets the Shopify product category (taxonomy) using the modern 2026-04 GraphQL API."""
    if not category_string:
        return

    product_gid = f"gid://shopify/Product/{product_id}"

    # 1. Fetch product details to use as search context
    product_query = """
    query GetProductDetails($id: ID!) {
      product(id: $id) {
        title
      }
    }
    """
    product_payload = run_graphql_query(product_query, {"id": product_gid})
    title = product_payload.get("data", {}).get("product", {}).get("title", "")

    # 2. Resolve the category using the modern 'taxonomy' query
    # We try the full breadcrumb, then the leaf category, then the product title.
    taxonomy_query = """
    query ResolveTaxonomy($search: String!) {
      taxonomy {
        categories(first: 5, search: $search) {
          nodes {
            id
            fullName
          }
        }
      }
    }
    """

    _EXCLUDED_CATEGORY_KEYWORDS = ("Baby", "Children", "Maternity")

    def search_taxonomy(term):
        """Returns the first result that is NOT a Baby/Children's/Maternity category."""
        if not term: return None
        try:
            payload = run_graphql_query(taxonomy_query, {"search": term})
            nodes = payload.get("data", {}).get("taxonomy", {}).get("categories", {}).get("nodes", [])
            for node in nodes:
                full_name = node.get("fullName", "")
                if not any(kw in full_name for kw in _EXCLUDED_CATEGORY_KEYWORDS):
                    return node
            # All results were excluded categories — log and return None to try next fallback
            if nodes:
                logger.warning(f"All taxonomy results for '{term}' were excluded categories (Baby/Children/Maternity); skipping.")
            return None
        except ValueError as e:
            logger.warning(f"Taxonomy query error for '{term}': {e}")
            return None

    # Try 1: Full AI-generated breadcrumb
    target_node = search_taxonomy(category_string)

    # Try 2: Leaf category name
    if not target_node and " > " in category_string:
        leaf = category_string.split(" > ")[-1].strip()
        target_node = search_taxonomy(leaf)

    # Try 3: Product title
    if not target_node:
        target_node = search_taxonomy(title)

    if not target_node:
        logger.warning(f"Failed to resolve Shopify taxonomy category for product {product_id} after all attempts.")
        return

    target_category_gid = target_node["id"]
    logger.info(f"Resolved category: {target_node['fullName']} ({target_category_gid})")

    # 3. Update the product with the new 'category' field (standardized in 2026-04)
    update_mutation = """
    mutation productUpdate($input: ProductInput!) {
      productUpdate(input: $input) {
        product {
          id
          category {
            fullName
          }
        }
        userErrors {
          field
          message
        }
      }
    }
    """
    
    update_variables = {
        "input": {
            "id": product_gid,
            "category": target_category_gid
        }
    }
    
    update_payload = run_graphql_query(update_mutation, update_variables)
    
    user_errors = update_payload.get("data", {}).get("productUpdate", {}).get("userErrors", [])
    if user_errors:
        logger.warning(f"Shopify category update failed: {user_errors}")
    else:
        logger.info(f"Successfully set Shopify product category for product {product_id}")

def resolve_metaobject_gid(type_name: str, search_value: str) -> str:
    """
    Resolves a Shopify Metaobject GID by searching for its display name or handle.
    Example: resolve_metaobject_gid('shopify--target-gender', 'Female')
    """
    if not search_value:
        return None

    # We query for all metaobjects of this type and do a case-insensitive match.
    # Standard taxonomy metaobjects are usually few enough to fetch in one go (or first 100).
    query = """
    query GetMetaobjects($type: String!) {
      metaobjects(type: $type, first: 100) {
        nodes {
          id
          handle
          displayName
        }
      }
    }
    """
    
    try:
        payload = run_graphql_query(query, {"type": type_name})
    except ValueError as e:
        logger.error(f"Error resolving metaobject for {type_name}: {e}", exc_info=True)
        return None
        
    nodes = payload.get("data", {}).get("metaobjects", {}).get("nodes", [])
    if not nodes:
        logger.warning(f"No metaobjects found for type {type_name}. Ensure they are 'activated' in Shopify Admin.")
        return None

    search_lower = search_value.lower()
    
    # Normalization for common search terms
    normalized_searches = [search_lower]
    if type_name == "shopify--size":
        # Handle X -> XL mapping (e.g. 3X -> 3XL)
        x_match = re.match(r'^([1-9])x$', search_lower)
        if x_match:
            digit = x_match.group(1)
            normalized_searches.append(f"{digit}xl")
        
        # Specific common overrides
        overrides = {
            "1x": ["xl", "1xl"],
            "2x": ["2xl"],
            "3x": ["3xl"],
            "4x": ["4xl"],
            "5x": ["5xl"],
            "xl": ["1x", "1xl"],
            "small": ["s"],
            "medium": ["m"],
            "large": ["l"],
            "extra large": ["xl", "1xl"],
        }
        if search_lower in overrides:
            for val in overrides[search_lower]:
                if val not in normalized_searches:
                    normalized_searches.append(val)
    elif type_name == "shopify--shoe-size":
        # If "us 8" -> try "8"
        clean_num = re.sub(r'^(us|eu|uk)\s+', '', search_lower)
        if clean_num != search_lower:
            normalized_searches.append(clean_num)
        # If "8" -> try "us 8"
        if re.match(r'^\d+(\.5)?$', search_lower):
            normalized_searches.append(f"us {search_lower}")
    
    for s in normalized_searches:
        # Try exact match on displayName first
        for node in nodes:
            if node.get("displayName", "").lower() == s:
                return node["id"]
                
        # Try match on handle
        for node in nodes:
            if node.get("handle", "").lower() == s:
                return node["id"]
                
        # Try partial match on displayName
        for node in nodes:
            if s in node.get("displayName", "").lower():
                return node["id"]

    # If we got here, we failed to find a match. Log what WAS available.
    available_names = [n.get("displayName") for n in nodes if n.get("displayName")]
    logger.warning(f"Could not resolve '{search_value}' (tried {normalized_searches}) for {type_name}.")
    logger.info(f"Available {type_name} in store: {', '.join(available_names[:20])}")
    return None

# Standard mapping of product category keywords to specific taxonomy metafield configurations.
# This makes it easy to support new categories (e.g. belts, hats, sunglasses) without nested if/else statements.
CATEGORY_TAXO_RULES = [
    {
        "keywords": ["bag", "handbag"],
        "skip_size": True,
    },
    {
        "keywords": ["shoes"],
        "size_type": "shopify--shoe-size",
        "metafield_key": "shoe-size",
        "skip_size": False,
    },
]

def resolve_category_taxo_rule(category_string: str) -> dict:
    """Matches category string against configured rules. Defaults to standard clothing rule."""
    if category_string:
        cat_lower = category_string.lower()
        for rule in CATEGORY_TAXO_RULES:
            for keyword in rule["keywords"]:
                if keyword in cat_lower:
                    return rule
    return {
        "size_type": "shopify--size",
        "metafield_key": "size",
        "skip_size": False,
    }

def set_category_metafields(
    product_id: int,
    gender: str = None,
    size: str = None,
    category_string: str = None,
    retail: str = None,
    department: str = None,
    source: str = "Preloved",
) -> None:
    """Sets the Shopify category metafields (e.g. Target Gender, Size/Shoe Size), custom department/source, and retail price using the GraphQL API."""
    if not gender and not size and not retail and not department and not source:
        return

    # Derive gender from department if gender wasn't explicitly provided
    if not gender and department:
        dept_lower = department.lower()
        if "women" in dept_lower:
            gender = "Female"
        elif "unisex" in dept_lower or "teen" in dept_lower:
            gender = "Unisex"

    product_gid = f"gid://shopify/Product/{product_id}"

    metafields = []
    
    # 1. Resolve Gender Metaobject
    if gender:
        gender_gid = resolve_metaobject_gid("shopify--target-gender", gender)
        if gender_gid:
            # Standard Category Metafields like Target Gender are often list.metaobject_reference
            # Note: The key is target-gender (hyphen), not target_gender (underscore)
            metafields.append({
                "ownerId": product_gid,
                "namespace": "shopify",
                "key": "target-gender",
                "value": json.dumps([gender_gid]),
                "type": "list.metaobject_reference"
            })
            logger.info(f"Resolved Gender '{gender}' to {gender_gid}")
        else:
            logger.warning(f"Could not resolve GID for Gender: {gender}")

    # 2. Resolve Size / Shoe Size Metaobject
    if size:
        rule = resolve_category_taxo_rule(category_string)
        if rule.get("skip_size"):
            logger.info("Skipping category size metafield based on taxonomy rule.")
        else:
            size_type = rule.get("size_type", "shopify--size")
            metafield_key = rule.get("metafield_key", "size")
            
            size_gid = resolve_metaobject_gid(size_type, size)
            if size_gid:
                metafields.append({
                    "ownerId": product_gid,
                    "namespace": "shopify",
                    "key": metafield_key,
                    "value": json.dumps([size_gid]),
                    "type": "list.metaobject_reference"
                })
                logger.info(f"Resolved {size_type} '{size}' to {size_gid}")
            else:
                logger.warning(f"Could not resolve GID for Size: {size} using type {size_type}")

    # 3. Add Custom Retail Price Metafield
    if retail:
        metafields.append({
            "ownerId": product_gid,
            "namespace": "custom",
            "key": "retail_price",
            "value": str(retail),
            "type": "single_line_text_field"
        })
        logger.info(f"Adding retail price metafield: {retail}")

    # 4. Add Custom Department Metafield
    if department:
        metafields.append({
            "ownerId": product_gid,
            "namespace": "custom",
            "key": "department",
            "value": str(department),
            "type": "single_line_text_field"
        })
        logger.info(f"Adding department metafield: {department}")

    # 5. Add Custom Source Metafield
    if source:
        metafields.append({
            "ownerId": product_gid,
            "namespace": "custom",
            "key": "source",
            "value": str(source),
            "type": "single_line_text_field"
        })
        logger.info(f"Adding source metafield: {source}")

    if not metafields:
        return

    # Using productUpdate instead of metafieldsSet for potentially better access to shopify namespace
    mutation = """
    mutation productUpdate($input: ProductInput!) {
      productUpdate(input: $input) {
        product {
          id
          metafields(first: 10) {
            nodes {
              key
              value
            }
          }
        }
        userErrors {
          field
          message
        }
      }
    }
    """
    
    # We need to format metafields for ProductInput which uses 'metafields' field
    # ProductInput metafields don't need 'ownerId' inside each metafield object
    product_metafields = []
    for m in metafields:
        product_metafields.append({
            "namespace": m["namespace"],
            "key": m["key"],
            "value": m["value"],
            "type": m["type"]
        })

    variables = {
        "input": {
            "id": product_gid,
            "metafields": product_metafields
        }
    }

    payload = run_graphql_query(mutation, variables)
    
    user_errors = payload.get("data", {}).get("productUpdate", {}).get("userErrors", [])
    if user_errors:
        logger.warning(f"Category metafields set failed: {user_errors}")
    else:
        logger.info(f"Successfully updated category metafields for product {product_id}")

def delete_archived_products(dry_run: bool = True) -> dict:
    """Deletes all ARCHIVED Shopify products. With dry_run=True, only lists what would be deleted."""
    list_query = """
    query GetArchivedProducts($cursor: String) {
      products(first: 100, after: $cursor, query: "status:archived") {
        nodes {
          id
          title
          status
        }
        pageInfo {
          hasNextPage
          endCursor
        }
      }
    }
    """
    delete_mutation = """
    mutation productDelete($input: ProductDeleteInput!) {
      productDelete(input: $input) {
        deletedProductId
        userErrors {
          field
          message
        }
      }
    }
    """

    # Collect all archived products first (deleting while paginating would skip items)
    archived = []
    cursor = None
    while True:
        payload = run_graphql_query(list_query, {"cursor": cursor})
        products = payload.get("data", {}).get("products", {})
        archived.extend(p for p in products.get("nodes", []) if p.get("status") == "ARCHIVED")
        page_info = products.get("pageInfo", {})
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")

    logger.info(f"Found {len(archived)} archived products (dry_run={dry_run})")
    if dry_run:
        return {
            "found": len(archived),
            "deleted": 0,
            "failed": [],
            "would_delete": [{"id": p["id"], "title": p["title"]} for p in archived],
        }

    deleted = 0
    failed = []
    for product in archived:
        try:
            result = run_graphql_query(delete_mutation, {"input": {"id": product["id"]}})
            user_errors = result.get("data", {}).get("productDelete", {}).get("userErrors", [])
            if user_errors:
                raise ValueError(user_errors)
            deleted += 1
            logger.info(f"Deleted archived product {product['id']} ({product['title']})")
        except Exception as e:
            logger.error(f"Failed to delete {product['id']}: {e}", exc_info=True)
            failed.append({"id": product["id"], "title": product["title"], "error": str(e)})

    return {"found": len(archived), "deleted": deleted, "failed": failed}

def publish_unpublished_active_products(dry_run: bool = True) -> dict:
    """Publishes every ACTIVE product that has no sales channels to all channels.
    With dry_run=True, only lists the products that would be published."""
    publications = fetch_publications()
    logger.info(
        f"Shop has {len(publications)} publications: "
        + ", ".join(f"{p.get('name')} ({p.get('id')})" for p in publications)
    )
    if not publications:
        logger.info("No Shopify publications found; nothing to publish to.")
        return {"found": 0, "published": 0, "failed": [], "would_publish": []}

    # Narrow server-side to ACTIVE products not published on the Online Store. A product on no channel
    # at all is necessarily in this set, so it is a safe superset; the per-product publishedOnPublication
    # fields below then verify each result against every publication.
    search = 'status:active published_status:unpublished'
    logger.info(f"Product search string: {search}")

    published_fields = "\n".join(
        f'          pub{i}: publishedOnPublication(publicationId: "{p["id"]}")'
        for i, p in enumerate(publications)
    )
    list_query = f"""
    query GetActiveProducts($cursor: String, $search: String) {{
      products(first: 100, after: $cursor, query: $search) {{
        nodes {{
          id
          title
          status
{published_fields}
        }}
        pageInfo {{
          hasNextPage
          endCursor
        }}
      }}
    }}
    """

    unpublished = []
    cursor = None
    page = 0
    returned_total = 0
    published_on_counts = {}  # number of publications a product is on -> products
    while True:
        page += 1
        payload = run_graphql_query(list_query, {"cursor": cursor, "search": search})
        if payload.get("errors"):
            logger.error(f"GraphQL errors on page {page}: {payload['errors']}")
        products = payload.get("data", {}).get("products", {})
        nodes = products.get("nodes", [])
        returned_total += len(nodes)
        page_matches = []
        for p in nodes:
            on_count = sum(1 for i in range(len(publications)) if p.get(f"pub{i}"))
            published_on_counts[on_count] = published_on_counts.get(on_count, 0) + 1
            if p.get("status") == "ACTIVE" and on_count == 0:
                page_matches.append(p)
        logger.debug(
            f"Page {page}: {len(nodes)} products returned, "
            f"{len(page_matches)} not on any publication"
        )
        unpublished.extend(page_matches)
        page_info = products.get("pageInfo", {})
        if not page_info.get("hasNextPage"):
            break
        cursor = page_info.get("endCursor")

    logger.info(
        f"Scanned {returned_total} active products over {page} page(s). "
        f"Publications per product (count -> products): {published_on_counts}"
    )
    for p in unpublished:
        logger.info(f"Unpublished: {p['id']} ({p['title']})")
    logger.info(f"Found {len(unpublished)} active products without sales channels (dry_run={dry_run})")
    if dry_run:
        return {
            "found": len(unpublished),
            "published": 0,
            "failed": [],
            "would_publish": [{"id": p["id"], "title": p["title"]} for p in unpublished],
        }

    published = 0
    failed = []
    publication_ids = [p["id"] for p in publications if p.get("id")]
    for product in unpublished:
        try:
            numeric_id = int(product["id"].rsplit("/", 1)[-1])
            publish_product_to_all_channels(numeric_id, publication_ids)
            published += 1
            logger.info(f"Published product {product['id']} ({product['title']}) to all channels")
        except Exception as e:
            logger.error(f"Failed to publish {product['id']}: {e}", exc_info=True)
            failed.append({"id": product["id"], "title": product["title"], "error": str(e)})

    return {"found": len(unpublished), "published": published, "failed": failed}
