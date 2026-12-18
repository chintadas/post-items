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


@patch("services.shopify.run_graphql_query")
def test_delete_archived_products_dry_run_does_not_delete(mock_gql):
    from services.shopify import delete_archived_products

    mock_gql.return_value = _archived_page([{"id": "gid://shopify/Product/1", "title": "A", "status": "ARCHIVED"}])

    result = delete_archived_products(dry_run=True)

    assert result["found"] == 1
    assert result["deleted"] == 0
    assert result["would_delete"] == [{"id": "gid://shopify/Product/1", "title": "A"}]
    assert mock_gql.call_count == 1  # only the list query, no delete mutation


@patch("services.shopify.run_graphql_query")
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


@patch("services.shopify.run_graphql_query")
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
    import services.shopify as shopify_svc

    shopify_svc._shopify_access_token = None
    with patch("services.shopify.fetch_shopify_access_token", return_value="tok-123") as mock_fetch:
        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            tokens = list(pool.map(lambda _: shopify_svc.get_shopify_access_token(), range(4)))

    assert tokens == ["tok-123"] * 4
    mock_fetch.assert_called_once()


@patch("services.shopify.publish_product_to_all_channels")
@patch("services.shopify.run_graphql_query")
@patch("services.shopify.fetch_publications", return_value=PUBLICATIONS)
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


@patch("services.shopify.publish_product_to_all_channels")
@patch("services.shopify.run_graphql_query")
@patch("services.shopify.fetch_publications", return_value=PUBLICATIONS)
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


@patch("services.shopify.publish_product_to_all_channels")
@patch("services.shopify.run_graphql_query")
@patch("services.shopify.fetch_publications", return_value=PUBLICATIONS)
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


@patch("services.shopify.publish_product_to_all_channels")
@patch("services.shopify.run_graphql_query")
@patch("services.shopify.fetch_publications", return_value=PUBLICATIONS)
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


@patch("services.shopify.run_graphql_query")
@patch("services.shopify.fetch_publications", return_value=[])
def test_publish_unpublished_active_products_no_publications(mock_pubs, mock_gql):
    from services.shopify import publish_unpublished_active_products

    result = publish_unpublished_active_products(dry_run=False)

    assert result == {"found": 0, "published": 0, "failed": [], "would_publish": []}
    mock_gql.assert_not_called()


@patch("services.shopify.run_graphql_query")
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


@patch("services.shopify.run_graphql_query")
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

    with patch("services.shopify.run_graphql_query") as mock_graphql:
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

    with patch("services.shopify.run_graphql_query") as mock_graphql, \
         patch("services.shopify.resolve_metaobject_gid", return_value=None):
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

    with patch("services.shopify.run_graphql_query") as mock_gql:
        mock_gql.side_effect = [
            {"data": {"taxonomy": {"categories": {"nodes": [{"id": "gid://shopify/TaxonomyCategory/1", "fullName": "Apparel > Dresses"}]}}}},
            {"data": {"productUpdate": {"product": {"id": "gid://shopify/Product/10"}, "userErrors": []}}},
        ]
        update_product_category(10, "Apparel > Dresses", title="Floral Dress")

    assert mock_gql.call_count == 2
    assert "GetProductDetails" not in mock_gql.call_args_list[0].args[0]


def test_update_product_category_queries_title_lazily_when_fallbacks_needed():
    from services.shopify import update_product_category

    with patch("services.shopify.run_graphql_query") as mock_gql:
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
