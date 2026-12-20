import json
import logging
import re
from typing import Optional

from services.shopify import client

logger = logging.getLogger(__name__)


def update_product_category(product_id: int, category_string: str, title: Optional[str] = None) -> None:
    """Sets the Shopify product category (taxonomy) using the modern 2026-04 GraphQL API."""
    if not category_string:
        return

    product_gid = f"gid://shopify/Product/{product_id}"

    # Resolve the category using the modern 'taxonomy' query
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
        if not term:
            return None
        try:
            payload = client.run_graphql_query(taxonomy_query, {"search": term})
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

    # Try 3: Product title (lazily fetch from Shopify only if caller did not provide it)
    if not target_node:
        resolved_title = title
        if resolved_title is None:
            product_query = """
            query GetProductDetails($id: ID!) {
              product(id: $id) {
                title
              }
            }
            """
            product_payload = client.run_graphql_query(product_query, {"id": product_gid})
            resolved_title = product_payload.get("data", {}).get("product", {}).get("title", "")
        target_node = search_taxonomy(resolved_title)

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
            "category": target_category_gid,
        }
    }

    update_payload = client.run_graphql_query(update_mutation, update_variables)

    user_errors = update_payload.get("data", {}).get("productUpdate", {}).get("userErrors", [])
    if user_errors:
        logger.warning(f"Shopify category update failed: {user_errors}")
    else:
        logger.info(f"Successfully set Shopify product category for product {product_id}")


def _fetch_metaobjects(type_name: str, use_cache: bool = True) -> Optional[list]:
    """Fetches metaobject nodes for a type, cached with TTL when non-empty."""
    cache_key = f"metaobjects:{type_name}"
    if use_cache:
        cached = client._metadata_cache.get(cache_key)
        if cached is not None:
            return cached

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
        payload = client.run_graphql_query(query, {"type": type_name})
    except ValueError as e:
        logger.error(f"Error resolving metaobject for {type_name}: {e}", exc_info=True)
        return None

    nodes = payload.get("data", {}).get("metaobjects", {}).get("nodes", [])
    if use_cache and nodes:
        client._metadata_cache.set(cache_key, nodes)
    return nodes


def resolve_metaobject_gid(type_name: str, search_value: str, use_cache: bool = True) -> str:
    """
    Resolves a Shopify Metaobject GID by searching for its display name or handle.
    Example: resolve_metaobject_gid('shopify--target-gender', 'Female')
    """
    if not search_value:
        return None

    nodes = _fetch_metaobjects(type_name, use_cache=use_cache)
    if nodes is None:
        return None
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
                "namespace": "shopify",
                "key": "target-gender",
                "value": json.dumps([gender_gid]),
                "type": "list.metaobject_reference",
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
                    "namespace": "shopify",
                    "key": metafield_key,
                    "value": json.dumps([size_gid]),
                    "type": "list.metaobject_reference",
                })
                logger.info(f"Resolved {size_type} '{size}' to {size_gid}")
            else:
                logger.warning(f"Could not resolve GID for Size: {size} using type {size_type}")

    # 3. Add Custom Retail Price Metafield
    if retail:
        metafields.append({
            "namespace": "custom",
            "key": "retail_price",
            "value": str(retail),
            "type": "single_line_text_field",
        })
        logger.info(f"Adding retail price metafield: {retail}")

    # 4. Add Custom Department Metafield
    if department:
        metafields.append({
            "namespace": "custom",
            "key": "department",
            "value": str(department),
            "type": "single_line_text_field",
        })
        logger.info(f"Adding department metafield: {department}")

    # 5. Add Custom Source Metafield
    if source:
        metafields.append({
            "namespace": "custom",
            "key": "source",
            "value": str(source),
            "type": "single_line_text_field",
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

    variables = {
        "input": {
            "id": product_gid,
            "metafields": metafields,
        }
    }

    payload = client.run_graphql_query(mutation, variables)

    user_errors = payload.get("data", {}).get("productUpdate", {}).get("userErrors", [])
    if user_errors:
        logger.warning(f"Category metafields set failed: {user_errors}")
    else:
        logger.info(f"Successfully updated category metafields for product {product_id}")
