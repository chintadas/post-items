import logging

from services.shopify import client
from services.shopify.products import fetch_publications, publish_product_to_all_channels

logger = logging.getLogger(__name__)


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
    for nodes in client.paginate_products_graphql(list_query):
        archived.extend(p for p in nodes if p.get("status") == "ARCHIVED")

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
            result = client.run_graphql_query(delete_mutation, {"input": {"id": product["id"]}})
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
    page = 0
    returned_total = 0
    published_on_counts = {}  # number of publications a product is on -> products
    for page, nodes in enumerate(client.paginate_products_graphql(list_query, {"search": search}), start=1):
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
