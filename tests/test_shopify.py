import concurrent.futures
from unittest.mock import patch


def _archived_page(nodes, has_next=False, cursor=None):
    return {"data": {"products": {"nodes": nodes, "pageInfo": {"hasNextPage": has_next, "endCursor": cursor}}}}


PUBLICATIONS = [
    {"id": "gid://shopify/Publication/10", "name": "Online Store"},
    {"id": "gid://shopify/Publication/20", "name": "Point of Sale"},
]


def _product(num, title="P", status="ACTIVE", pub0=False, pub1=False):
    return {"id": f"gid://shopify/Product/{num}", "title": title, "status": status, "pub0": pub0, "pub1": pub1}


@patch("services.shopify.client.run_graphql_query")
def test_delete_archived_products_dry_run_does_not_delete(mock_gql):
    from services.shopify import delete_archived_products

    mock_gql.return_value = _archived_page([{"id": "gid://shopify/Product/1", "title": "A", "status": "ARCHIVED"}])

    result = delete_archived_products(dry_run=True)

    assert result["found"] == 1
    assert result["deleted"] == 0
    assert result["would_delete"] == [{"id": "gid://shopify/Product/1", "title": "A"}]
    assert mock_gql.call_count == 1  # only the list query, no delete mutation


@patch("services.shopify.client.run_graphql_query")
def test_delete_archived_products_paginates_and_deletes(mock_gql):
    from services.shopify import delete_archived_products

    mock_gql.side_effect = [
        _archived_page([{"id": "gid://shopify/Product/1", "title": "A", "status": "ARCHIVED"}], True, "c1"),
        _archived_page([{"id": "gid://shopify/Product/2", "title": "B", "status": "ARCHIVED"}]),
        {"data": {"productDelete": {"deletedProductId": "gid://shopify/Product/1", "userErrors": []}}},
        {"data": {"productDelete": {"deletedProductId": "gid://shopify/Product/2", "userErrors": []}}},
    ]

    result = delete_archived_products(dry_run=False)

    assert result == {"found": 2, "deleted": 2, "failed": []}
    assert mock_gql.call_args_list[1].args[1] == {"cursor": "c1"}
    assert mock_gql.call_args_list[2].args[1] == {"input": {"id": "gid://shopify/Product/1"}}


@patch("services.shopify.client.run_graphql_query")
def test_delete_archived_products_skips_non_archived_and_reports_failures(mock_gql):
    from services.shopify import delete_archived_products

    mock_gql.side_effect = [
        _archived_page([
            {"id": "gid://shopify/Product/1", "title": "A", "status": "ARCHIVED"},
            {"id": "gid://shopify/Product/2", "title": "B", "status": "ACTIVE"},
            {"id": "gid://shopify/Product/3", "title": "C", "status": "ARCHIVED"},
        ]),
        {"data": {"productDelete": {"deletedProductId": None, "userErrors": [{"field": ["id"], "message": "nope"}]}}},
        {"data": {"productDelete": {"deletedProductId": "gid://shopify/Product/3", "userErrors": []}}},
    ]

    result = delete_archived_products(dry_run=False)

    assert result["found"] == 2
    assert result["deleted"] == 1
    assert len(result["failed"]) == 1
    assert result["failed"][0]["id"] == "gid://shopify/Product/1"


def test_get_shopify_access_token_is_thread_safe():
    import services.shopify.client as shopify_client

    shopify_client._shopify_access_token = None
    with patch("services.shopify.client.fetch_shopify_access_token", return_value="tok-123") as mock_fetch:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            tokens = list(pool.map(lambda _: shopify_client.get_shopify_access_token(), range(4)))

    assert tokens == ["tok-123"] * 4
    mock_fetch.assert_called_once()


@patch("services.shopify.maintenance.publish_product_to_all_channels")
@patch("services.shopify.client.run_graphql_query")
@patch("services.shopify.maintenance.fetch_publications", return_value=PUBLICATIONS)
def test_publish_unpublished_active_products_dry_run(mock_pubs, mock_gql, mock_publish):
    from services.shopify import publish_unpublished_active_products

    mock_gql.return_value = _archived_page([_product(1, "A")])

    result = publish_unpublished_active_products(dry_run=True)

    assert result["found"] == 1
    assert result["published"] == 0
    assert result["would_publish"] == [{"id": "gid://shopify/Product/1", "title": "A"}]
    mock_publish.assert_not_called()
    # Searches for active, unpublished products and asks about every publication
    variables = mock_gql.call_args.args[1]
    assert variables["search"] == "status:active published_status:unpublished"
    query = mock_gql.call_args.args[0]
    assert 'publishedOnPublication(publicationId: "gid://shopify/Publication/10")' in query
    assert 'publishedOnPublication(publicationId: "gid://shopify/Publication/20")' in query


@patch("services.shopify.maintenance.publish_product_to_all_channels")
@patch("services.shopify.client.run_graphql_query")
@patch("services.shopify.maintenance.fetch_publications", return_value=PUBLICATIONS)
def test_publish_unpublished_active_products_skips_products_on_any_channel_or_not_active(mock_pubs, mock_gql, mock_publish):
    from services.shopify import publish_unpublished_active_products

    mock_gql.return_value = _archived_page([
        _product(1, "none"),
        _product(2, "on POS", pub1=True),
        _product(3, "on store", pub0=True),
        _product(4, "draft", status="DRAFT"),
    ])

    result = publish_unpublished_active_products(dry_run=True)

    assert result["found"] == 1
    assert result["would_publish"] == [{"id": "gid://shopify/Product/1", "title": "none"}]


@patch("services.shopify.maintenance.publish_product_to_all_channels")
@patch("services.shopify.client.run_graphql_query")
@patch("services.shopify.maintenance.fetch_publications", return_value=PUBLICATIONS)
def test_publish_unpublished_active_products_paginates_and_publishes(mock_pubs, mock_gql, mock_publish):
    from services.shopify import publish_unpublished_active_products

    mock_gql.side_effect = [
        _archived_page([_product(1, "A")], True, "c1"),
        _archived_page([_product(2, "B")]),
    ]

    result = publish_unpublished_active_products(dry_run=False)

    assert result == {"found": 2, "published": 2, "failed": []}
    assert mock_gql.call_args_list[1].args[1]["cursor"] == "c1"
    mock_pubs.assert_called_once()  # publications fetched once, not per product
    expected_ids = ["gid://shopify/Publication/10", "gid://shopify/Publication/20"]
    assert [c.args for c in mock_publish.call_args_list] == [(1, expected_ids), (2, expected_ids)]


@patch("services.shopify.maintenance.publish_product_to_all_channels")
@patch("services.shopify.client.run_graphql_query")
@patch("services.shopify.maintenance.fetch_publications", return_value=PUBLICATIONS)
def test_publish_unpublished_active_products_reports_failures(mock_pubs, mock_gql, mock_publish):
    from services.shopify import publish_unpublished_active_products

    mock_gql.return_value = _archived_page([_product(1, "A"), _product(2, "B")])
    mock_publish.side_effect = [ValueError("boom"), 2]

    result = publish_unpublished_active_products(dry_run=False)

    assert result["found"] == 2
    assert result["published"] == 1
    assert len(result["failed"]) == 1
    assert result["failed"][0]["id"] == "gid://shopify/Product/1"
    assert "boom" in result["failed"][0]["error"]


@patch("services.shopify.client.run_graphql_query")
@patch("services.shopify.maintenance.fetch_publications", return_value=[])
def test_publish_unpublished_active_products_no_publications(mock_pubs, mock_gql):
    from services.shopify import publish_unpublished_active_products

    result = publish_unpublished_active_products(dry_run=False)

    assert result == {"found": 0, "published": 0, "failed": [], "would_publish": []}
    mock_gql.assert_not_called()


@patch("services.shopify.client.run_graphql_query")
def test_publish_product_to_all_channels_uses_provided_publication_ids(mock_gql):
    from services.shopify import publish_product_to_all_channels

    mock_gql.return_value = {"data": {"publishablePublish": {"userErrors": []}}}

    count = publish_product_to_all_channels(5, ["gid://shopify/Publication/10"])

    assert count == 1
    assert mock_gql.call_count == 1  # only the publish mutation, no publications query
    assert mock_gql.call_args.args[1] == {
        "id": "gid://shopify/Product/5",
        "input": [{"publicationId": "gid://shopify/Publication/10"}],
    }


@patch("services.shopify.client.run_graphql_query")
def test_publish_product_to_all_channels_fetches_publications_by_default(mock_gql):
    from services.shopify import publish_product_to_all_channels

    mock_gql.side_effect = [
        {"data": {"publications": {"nodes": PUBLICATIONS}}},
        {"data": {"publishablePublish": {"userErrors": []}}},
    ]

    count = publish_product_to_all_channels(5)

    assert count == 2
    assert mock_gql.call_count == 2


def test_update_inventory_item_customs():
    from services.shopify import update_inventory_item_customs

    with patch("services.shopify.client.run_graphql_query") as mock_graphql:
        mock_graphql.return_value = {
            "data": {
                "inventoryItemUpdate": {
                    "inventoryItem": {"id": "gid://shopify/InventoryItem/123", "countryCodeOfOrigin": "US"},
                    "userErrors": [],
                }
            }
        }
        update_inventory_item_customs(123, "US")
        mock_graphql.assert_called_once()
        _, variables = mock_graphql.call_args[0]
        assert variables["id"] == "gid://shopify/InventoryItem/123"
        assert variables["input"]["countryCodeOfOrigin"] == "US"


def test_set_category_metafields_department_and_source():
    from services.shopify import set_category_metafields

    with patch("services.shopify.client.run_graphql_query") as mock_graphql, \
         patch("services.shopify.taxonomy.resolve_metaobject_gid", return_value=None):
        mock_graphql.return_value = {
            "data": {
                "productUpdate": {
                    "product": {"id": "gid://shopify/Product/999"},
                    "userErrors": [],
                }
            }
        }
        set_category_metafields(
            product_id=999,
            department="Women",
            source="Preloved",
            size=None,
            retail=None,
        )
        mock_graphql.assert_called_once()
        _, variables = mock_graphql.call_args[0]
        metafields = variables["input"]["metafields"]
        keys = {(m["namespace"], m["key"]): m["value"] for m in metafields}
        assert keys.get(("custom", "department")) == "Women"
        assert keys.get(("custom", "source")) == "Preloved"


def test_update_product_category_skips_title_query_when_provided():
    from services.shopify import update_product_category

    with patch("services.shopify.client.run_graphql_query") as mock_gql:
        mock_gql.side_effect = [
            {"data": {"taxonomy": {"categories": {"nodes": [{"id": "gid://shopify/TaxonomyCategory/1", "fullName": "Apparel > Dresses"}]}}}},
            {"data": {"productUpdate": {"product": {"id": "gid://shopify/Product/10"}, "userErrors": []}}},
        ]
        update_product_category(10, "Apparel > Dresses", title="Floral Dress")

    assert mock_gql.call_count == 2
    assert "GetProductDetails" not in mock_gql.call_args_list[0].args[0]


def test_update_product_category_queries_title_lazily_when_fallbacks_needed():
    from services.shopify import update_product_category

    with patch("services.shopify.client.run_graphql_query") as mock_gql:
        mock_gql.side_effect = [
            {"data": {"taxonomy": {"categories": {"nodes": []}}}},  # breadcrumb miss
            {"data": {"taxonomy": {"categories": {"nodes": []}}}},  # leaf miss
            {"data": {"product": {"title": "Floral Dress"}}},       # lazy GetProductDetails
            {"data": {"taxonomy": {"categories": {"nodes": [{"id": "gid://shopify/TaxonomyCategory/1", "fullName": "Apparel > Dresses"}]}}}},
            {"data": {"productUpdate": {"product": {"id": "gid://shopify/Product/10"}, "userErrors": []}}},
        ]
        update_product_category(10, "Apparel > Dresses")

    assert mock_gql.call_count == 5
    assert "GetProductDetails" in mock_gql.call_args_list[2].args[0]


def test_paginate_products_graphql_yields_pages_until_end():
    from services.shopify.client import paginate_products_graphql

    with patch("services.shopify.client.run_graphql_query") as mock_gql:
        mock_gql.side_effect = [
            {"data": {"products": {"nodes": [{"id": "p1"}], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}}},
            {"data": {"products": {"nodes": [{"id": "p2"}], "pageInfo": {"hasNextPage": False, "endCursor": None}}}},
        ]
        pages = list(paginate_products_graphql("query Q", {"search": "status:active"}))

    assert pages == [[{"id": "p1"}], [{"id": "p2"}]]
    assert mock_gql.call_args_list[0].args[1] == {"search": "status:active", "cursor": None}
    assert mock_gql.call_args_list[1].args[1] == {"search": "status:active", "cursor": "c1"}


def test_create_draft_product_sets_fields_variant_and_returns_ids():
    from unittest.mock import MagicMock
    import pytest
    from services.shopify import create_draft_product

    mock_variant = MagicMock()
    mock_variant.inventory_item_id = 456
    mock_product = MagicMock()
    mock_product.id = 123
    mock_product.variants = [mock_variant]
    mock_product.save.return_value = True

    with patch("services.shopify.client.activate_shopify_session") as mock_session, \
         patch("services.shopify.products.shopify.Product", return_value=mock_product), \
         patch("services.shopify.products.shopify.Variant", return_value=mock_variant) as mock_variant_cls:
        product_id, inv_id = create_draft_product(
            title="Silk Top",
            body_html="<div>desc</div>",
            vendor="Zara",
            tags=["chic", "Preloved"],
            size="M",
            price="29.99",
            sku="TOP-S-M-1",
        )

    mock_session.assert_called_once_with(force_refresh=False)
    assert product_id == 123
    assert inv_id == 456
    assert mock_product.title == "Silk Top"
    assert mock_product.body_html == "<div>desc</div>"
    assert mock_product.vendor == "Zara"
    assert mock_product.tags == "chic,Preloved"
    assert mock_product.status == "draft"
    assert mock_product.options == [{"name": "Size"}]
    assert mock_variant_cls.call_args.args[0] == {
        "price": "29.99",
        "option1": "M",
        "inventory_management": "shopify",
        "sku": "TOP-S-M-1",
    }

    mock_product.save.return_value = False
    with patch("services.shopify.client.activate_shopify_session"), \
         patch("services.shopify.products.shopify.Product", return_value=mock_product), \
         patch("services.shopify.products.shopify.Variant", return_value=mock_variant):
        with pytest.raises(Exception, match="Failed to save to Shopify"):
            create_draft_product(
                title="Silk Top",
                body_html="<div>desc</div>",
                vendor="Zara",
                tags=["chic"],
                size="M",
                price="29.99",
                sku=None,
            )


def test_attach_product_image_returns_bool_on_save():
    from unittest.mock import MagicMock
    from services.shopify import attach_product_image

    mock_img = MagicMock()
    mock_img.save.return_value = True
    with patch("services.shopify.products.shopify.Image", return_value=mock_img):
        assert attach_product_image(777, "https://signed.example.com/a.jpg", "folder/a.jpg") is True
    assert mock_img.product_id == 777
    assert mock_img.src == "https://signed.example.com/a.jpg"

    mock_img.save.return_value = False
    mock_img.errors.full_messages.return_value = ["bad image"]
    with patch("services.shopify.products.shopify.Image", return_value=mock_img):
        assert attach_product_image(777, "https://signed.example.com/a.jpg", "folder/a.jpg") is False


def test_build_admin_product_url():
    from services.shopify import build_admin_product_url

    assert (
        build_admin_product_url("https://my-boutique.myshopify.com/admin", 987)
        == "https://admin.shopify.com/store/my-boutique/products/987"
    )
    assert (
        build_admin_product_url("my-boutique.myshopify.com", 987)
        == "https://admin.shopify.com/store/my-boutique/products/987"
    )


def test_activate_shopify_session_reuses_cached_token():
    import services.shopify.client as shopify_client

    with patch.object(shopify_client, "get_shopify_access_token", return_value="tok-cached") as mock_get_tok, \
         patch.object(shopify_client.shopify, "Session") as mock_session_cls, \
         patch.object(shopify_client.shopify.ShopifyResource, "activate_session") as mock_activate:
        shopify_client.activate_shopify_session()
        shopify_client.activate_shopify_session_with_fresh_token()

    assert mock_get_tok.call_args_list[0].kwargs == {"force_refresh": False}
    assert mock_get_tok.call_args_list[1].kwargs == {"force_refresh": True}
    assert mock_session_cls.call_count == 2
    assert mock_activate.call_count == 2


def test_fetch_publications_caches_and_respects_ttl():
    from services.shopify import fetch_publications
    import services.shopify.client as shopify_client

    with patch("services.shopify.client.run_graphql_query") as mock_gql, \
         patch.object(shopify_client.time, "monotonic") as mock_time:
        mock_time.side_effect = [100.0, 110.0, 100.0 + shopify_client.DEFAULT_CACHE_TTL_SECONDS, 1100.0]
        mock_gql.return_value = {"data": {"publications": {"nodes": PUBLICATIONS}}}

        first = fetch_publications()
        second = fetch_publications()
        third = fetch_publications()  # TTL expired -> re-fetches
        fourth = fetch_publications(use_cache=False)

    assert first == PUBLICATIONS
    assert second == PUBLICATIONS
    assert third == PUBLICATIONS
    assert fourth == PUBLICATIONS
    assert mock_gql.call_count == 3


def test_fetch_primary_location_gid_caches_and_used_by_set_inventory():
    from services.shopify import fetch_primary_location_gid, set_inventory_quantity

    with patch("services.shopify.client.run_graphql_query") as mock_gql:
        mock_gql.side_effect = [
            {"data": {"locations": {"nodes": [{"id": "gid://shopify/Location/42"}]}}},
            {"data": {"inventorySetQuantities": {"userErrors": []}}},
        ]

        assert fetch_primary_location_gid() == "gid://shopify/Location/42"
        assert fetch_primary_location_gid() == "gid://shopify/Location/42"
        set_inventory_quantity(555, 1)

    assert mock_gql.call_count == 2
    assert mock_gql.call_args_list[1].args[1]["input"]["quantities"][0]["locationId"] == "gid://shopify/Location/42"


def test_resolve_metaobject_gid_caches_by_type_and_skips_empty():
    from services.shopify import resolve_metaobject_gid

    gender_nodes = [
        {"id": "gid://shopify/Metaobject/1", "handle": "female", "displayName": "Female"},
        {"id": "gid://shopify/Metaobject/2", "handle": "male", "displayName": "Male"},
    ]

    with patch("services.shopify.client.run_graphql_query") as mock_gql:
        mock_gql.side_effect = [
            {"data": {"metaobjects": {"nodes": gender_nodes}}},
            {"data": {"metaobjects": {"nodes": []}}},
            {"data": {"metaobjects": {"nodes": []}}},
        ]

        assert resolve_metaobject_gid("shopify--target-gender", "Female") == "gid://shopify/Metaobject/1"
        assert resolve_metaobject_gid("shopify--target-gender", "Male") == "gid://shopify/Metaobject/2"
        # Empty result should not be cached.
        assert resolve_metaobject_gid("shopify--size", "M") is None
        assert resolve_metaobject_gid("shopify--size", "M") is None

    assert mock_gql.call_count == 3


def _mock_http_response(status_code: int, json_body: dict | None = None, headers: dict | None = None):
    from unittest.mock import MagicMock

    resp = MagicMock()
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.json.return_value = json_body or {}
    if status_code >= 400:
        import requests

        resp.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status_code}")
    return resp


def test_run_graphql_query_retries_on_429_and_503_with_retry_after():
    import services.shopify.client as shopify_client

    with patch.object(shopify_client, "get_shopify_access_token", return_value="tok"), \
         patch.object(shopify_client.requests, "post") as mock_post, \
         patch.object(shopify_client.time, "sleep") as mock_sleep:
        mock_post.side_effect = [
            _mock_http_response(429, headers={"Retry-After": "1.5"}),
            _mock_http_response(503),
            _mock_http_response(200, {"data": {"ok": True}}),
        ]

        result = shopify_client.run_graphql_query("query { ok }")

    assert result == {"data": {"ok": True}}
    assert mock_post.call_count == 3
    assert mock_sleep.call_count == 2
    assert mock_sleep.call_args_list[0].args[0] == 1.5


def test_run_graphql_query_retries_on_throttled_and_stops_at_max():
    import pytest
    import services.shopify.client as shopify_client

    throttled_body = {"errors": [{"message": "Throttled", "extensions": {"code": "THROTTLED"}}]}
    with patch.object(shopify_client, "get_shopify_access_token", return_value="tok"), \
         patch.object(shopify_client.requests, "post") as mock_post, \
         patch.object(shopify_client.time, "sleep") as mock_sleep:
        mock_post.side_effect = [
            _mock_http_response(200, throttled_body),
            _mock_http_response(200, {"data": {"ok": True}}),
        ]
        assert shopify_client.run_graphql_query("query { ok }") == {"data": {"ok": True}}
        assert mock_post.call_count == 2
        assert mock_sleep.call_count == 1

    with patch.object(shopify_client, "get_shopify_access_token", return_value="tok"), \
         patch.object(shopify_client.requests, "post", return_value=_mock_http_response(200, throttled_body)) as mock_post, \
         patch.object(shopify_client.time, "sleep") as mock_sleep:
        with pytest.raises(ValueError, match="THROTTLED"):
            shopify_client.run_graphql_query("query { ok }", max_retries=2)
        assert mock_post.call_count == 3
        assert mock_sleep.call_count == 2


def test_run_graphql_query_refreshes_token_once_on_401():
    import services.shopify.client as shopify_client

    with patch.object(shopify_client, "get_shopify_access_token", side_effect=["old-tok", "new-tok"]) as mock_tok, \
         patch.object(shopify_client.requests, "post") as mock_post:
        mock_post.side_effect = [
            _mock_http_response(401),
            _mock_http_response(200, {"data": {"ok": True}}),
        ]

        result = shopify_client.run_graphql_query("query { ok }")

    assert result == {"data": {"ok": True}}
    assert mock_tok.call_args_list[1].kwargs == {"force_refresh": True}
    assert mock_post.call_args_list[1].kwargs["headers"]["X-Shopify-Access-Token"] == "new-tok"


def _mock_rest_error(exc_cls, code: int, headers: dict | None = None):
    from unittest.mock import MagicMock

    resp = MagicMock()
    resp.code = code
    resp.headers = headers or {}
    return exc_cls(resp)


def test_run_shopify_rest_with_retry_handles_401_429_and_503():
    from pyactiveresource.connection import ClientError, ServerError, UnauthorizedAccess
    import services.shopify.client as shopify_client

    attempts = [
        _mock_rest_error(UnauthorizedAccess, 401),
        _mock_rest_error(ClientError, 429, headers={"Retry-After": "2"}),
        _mock_rest_error(ServerError, 503),
        "ok",
    ]
    call_count = 0

    def op():
        nonlocal call_count
        outcome = attempts[call_count]
        call_count += 1
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    with patch.object(shopify_client, "activate_shopify_session") as mock_activate, \
         patch.object(shopify_client.time, "sleep") as mock_sleep:
        result = shopify_client.run_shopify_rest_with_retry(op)

    assert result == "ok"
    assert call_count == 4
    mock_activate.assert_called_once_with(force_refresh=True)
    assert mock_sleep.call_count == 2
    assert mock_sleep.call_args_list[0].args[0] == 2.0


def test_run_shopify_rest_with_retry_does_not_retry_non_retryable_client_error():
    from pyactiveresource.connection import ClientError
    import pytest
    import services.shopify.client as shopify_client

    err_422 = _mock_rest_error(ClientError, 422)
    with patch.object(shopify_client.time, "sleep") as mock_sleep:
        with pytest.raises(ClientError):
            shopify_client.run_shopify_rest_with_retry(lambda: (_ for _ in ()).throw(err_422))

    mock_sleep.assert_not_called()
