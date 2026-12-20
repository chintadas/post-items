from unittest.mock import MagicMock, patch
import pytest


def test_parse_sku_rows_standard_fallback_and_skipping():
    from services.sheets import parse_sku_rows

    rows = [
        ["", "Bag", "Number"],
        [],
        ["", "DRS-L-XL", "2", "DRS-L-XL-2"],
        ["", "SKT-S-M", "1", "SKT-S-M-1", "* Need #2"],
        ["", "TNK-S-M", "3"],  # Missing Col D, falls back to Bag-Number
        ["", "BAD-ROW", ""],  # Missing both Number and Col D -> skipped
        ["", ""],             # Empty bag -> skipped
    ]

    assert parse_sku_rows(rows) == {
        "DRS-L-XL": "DRS-L-XL-2",
        "SKT-S-M": "SKT-S-M-1",
        "TNK-S-M": "TNK-S-M-3",
    }


def test_fetch_sku_bag_map_requires_spreadsheet_id(monkeypatch):
    import config
    from services.sheets import fetch_sku_bag_map

    monkeypatch.setattr(config, "SKU_SPREADSHEET_ID", None)
    with pytest.raises(ValueError, match="SKU_SPREADSHEET_ID"):
        fetch_sku_bag_map()


def test_fetch_sku_bag_map_calls_sheets_api(monkeypatch):
    import config
    from services.sheets import fetch_sku_bag_map

    monkeypatch.setattr(config, "SKU_SPREADSHEET_ID", "sheet-123")
    monkeypatch.setattr(config, "SKU_SHEET_NAME", "SKU Tab")

    mock_response = MagicMock()
    mock_response.json.return_value = {
        "values": [
            ["", "Bag", "Number"],
            ["", "DRS-L-XL", "2", "DRS-L-XL-2"],
            ["", "TNK-S-M", "1", "TNK-S-M-1"],
        ]
    }
    mock_session = MagicMock()
    mock_session.get.return_value = mock_response

    with patch("services.sheets._get_authorized_session", return_value=mock_session):
        result = fetch_sku_bag_map()

    assert result == {"DRS-L-XL": "DRS-L-XL-2", "TNK-S-M": "TNK-S-M-1"}
    called_url = mock_session.get.call_args.args[0]
    assert called_url == "https://sheets.googleapis.com/v4/spreadsheets/sheet-123/values/%27SKU%20Tab%27%21A%3AD"
    mock_response.raise_for_status.assert_called_once()


def test_build_sku_match_prompt_includes_tnk_rules_and_live_bags():
    from services.sku import build_sku_match_prompt

    prompt = build_sku_match_prompt(
        {
            "title": "Ribbed Tank Top Size M",
            "product_category": "Apparel & Accessories > Clothing > Clothing Tops",
            "size": "M",
            "description": "Sleeveless ribbed tank top",
        },
        ["TOP-M", "TNK-S-M", "JNS-S-M"],
    )

    assert "TNK: Tanks, tank tops, camisoles" in prompt
    assert "TOP: Tops, blouses, button-downs (excluding t-shirts and tanks/camisoles)" in prompt
    assert "Do NOT fall back to a broader prefix like PNT or TOP" in prompt
    assert "Convert numeric women's sizes" in prompt
    assert "Fold XXS/XS into S or S-M" in prompt
    assert "Fold XXL/2XL/3XL/1X/2X+ into L-XL" in prompt
    assert '"TNK-S-M"' in prompt


def test_build_sku_match_prompt_includes_lou_rules():
    from services.sku import build_sku_match_prompt

    prompt = build_sku_match_prompt(
        {
            "title": "Soft Cotton Lounge Pants Size M",
            "product_category": "Apparel & Accessories > Clothing > Sleepwear & Loungewear",
            "size": "M",
            "description": "Relaxed drawstring pajama lounge pants",
        },
        ["LOU-L-XL", "LOU-S-M", "PNT-S-M"],
    )

    assert (
        "- LOU: Lounge pants, pajamas, sleepwear "
        "(including pajama pants, pajama tops, pajama shorts, and pajama sets)"
    ) in prompt
    assert (
        "- PNT: Pants, trousers, leggings "
        "(excluding jeans, cargo pants, lounge pants, and pajama pants)"
    ) in prompt
    assert "(such as CGO, JNS, LOU, TSRT, TNK, etc.)" in prompt
    assert '"LOU-S-M"' in prompt
    assert '"LOU-L-XL"' in prompt


def test_build_sku_match_prompt_includes_cgo_rules():
    from services.sku import build_sku_match_prompt

    prompt = build_sku_match_prompt(
        {
            "title": "Olive Utility Cargo Pants Size M",
            "product_category": "Apparel & Accessories > Clothing > Pants",
            "size": "M",
            "description": "High-rise relaxed utility cargo pants with side flap pockets",
        },
        ["CGO-S-M", "CGO-L-XL", "PNT-S-M"],
    )

    assert "- CGO: Cargo pants" in prompt
    assert (
        "- PNT: Pants, trousers, leggings "
        "(excluding jeans, cargo pants, lounge pants, and pajama pants)"
    ) in prompt
    assert "(such as CGO, JNS, LOU, TSRT, TNK, etc.)" in prompt
    assert '"CGO-S-M"' in prompt
    assert '"CGO-L-XL"' in prompt


def test_resolve_sku_for_listing_skipped_when_unconfigured(monkeypatch):
    import config
    from services.sku import resolve_sku_for_listing

    monkeypatch.setattr(config, "SKU_SPREADSHEET_ID", "")
    res = resolve_sku_for_listing({"title": "Silk Dress"})

    assert res.sku is None
    assert res.bag is None
    assert res.status == "skipped"


def test_resolve_sku_for_listing_matches_exact_and_case_insensitive(monkeypatch):
    import config
    from services.sku import resolve_sku_for_listing

    monkeypatch.setattr(config, "SKU_SPREADSHEET_ID", "sheet-123")
    with patch("services.sku.fetch_sku_bag_map", return_value={"DRS-L-XL": "DRS-L-XL-2", "TNK-S-M": "TNK-S-M-1"}), \
         patch("services.sku.match_bag_via_gemini", side_effect=["DRS-L-XL", "tnk-s-m"]):
        exact_res = resolve_sku_for_listing({"title": "Maxi Dress Size L"})
        ci_res = resolve_sku_for_listing({"title": "Cotton Tank Size S"})

    assert exact_res.status == "matched"
    assert exact_res.bag == "DRS-L-XL"
    assert exact_res.sku == "DRS-L-XL-2"

    assert ci_res.status == "matched"
    assert ci_res.bag == "TNK-S-M"
    assert ci_res.sku == "TNK-S-M-1"


def test_resolve_sku_for_listing_unmatched_and_rejects_hallucinated_bag(monkeypatch):
    import config
    from services.sku import resolve_sku_for_listing

    monkeypatch.setattr(config, "SKU_SPREADSHEET_ID", "sheet-123")
    with patch("services.sku.fetch_sku_bag_map", return_value={"JNS-S-M": "JNS-S-M-3"}), \
         patch("services.sku.match_bag_via_gemini", side_effect=[None, "JNS-L-XL"]):
        null_res = resolve_sku_for_listing({"title": "Leather Handbag"})
        hallucinated_res = resolve_sku_for_listing({"title": "Blue Jeans Size XL"})

    assert null_res.status == "unmatched"
    assert null_res.sku is None

    assert hallucinated_res.status == "unmatched"
    assert hallucinated_res.sku is None
    assert "JNS-L-XL" in hallucinated_res.reason


def test_resolve_sku_for_listing_non_fatal_on_sheets_or_gemini_error(monkeypatch):
    import config
    from services.sku import resolve_sku_for_listing

    monkeypatch.setattr(config, "SKU_SPREADSHEET_ID", "sheet-123")
    with patch("services.sku.fetch_sku_bag_map", side_effect=RuntimeError("Sheets 403")):
        sheets_err = resolve_sku_for_listing({"title": "Dress"})

    with patch("services.sku.fetch_sku_bag_map", return_value={"DRS-S-M": "DRS-S-M-5"}), \
         patch("services.sku.match_bag_via_gemini", side_effect=ValueError("Gemini timeout")):
        gemini_err = resolve_sku_for_listing({"title": "Dress"})

    assert sheets_err.status == "error"
    assert sheets_err.sku is None
    assert "Sheets 403" in sheets_err.reason

    assert gemini_err.status == "error"
    assert gemini_err.sku is None
    assert "Gemini timeout" in gemini_err.reason


def test_sheets_credentials_are_cached_and_thread_safe():
    import concurrent.futures
    import services.sheets as sheets_service

    orig_creds = sheets_service._cached_credentials
    sheets_service._cached_credentials = None
    fake_creds = object()
    try:
        with patch("services.sheets.google.auth.default", return_value=(fake_creds, "proj")) as mock_default:
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(lambda _: sheets_service._get_credentials(), range(8)))

        assert all(c is fake_creds for c in results)
        mock_default.assert_called_once_with(scopes=sheets_service.SHEETS_READONLY_SCOPES)
    finally:
        sheets_service._cached_credentials = orig_creds
