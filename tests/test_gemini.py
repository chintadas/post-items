from unittest.mock import MagicMock, patch
import pytest


def _classify(*items):
    return [{"index": i, "category": c, "view": v} for i, (c, v) in enumerate(items)]


def test_order_model_before_mannequin():
    from services.gemini import order_image_paths

    paths = ["a", "b", "c", "d", "e", "f", "g"]
    cls = _classify(
        ("other", "other"), ("mannequin", "back"), ("tag", "other"), ("model", "back"),
        ("mannequin", "front"), ("model", "front"), ("model", "side"),
    )
    assert order_image_paths(paths, cls) == ["f", "g", "d", "e", "b", "c", "a"]


def test_order_mannequin_only():
    from services.gemini import order_image_paths

    paths = ["a", "b", "c", "d", "e"]
    cls = _classify(
        ("tag", "other"), ("mannequin", "back"), ("flat", "front"), ("mannequin", "side"), ("mannequin", "front"),
    )
    assert order_image_paths(paths, cls) == ["e", "d", "b", "a", "c"]


def test_order_flat_front_back_when_no_person_or_mannequin():
    from services.gemini import order_image_paths

    paths = ["a", "b", "c", "d", "e"]
    cls = _classify(
        ("other", "other"), ("tag", "other"), ("flat", "back"), ("flat", "side"), ("flat", "front"),
    )
    assert order_image_paths(paths, cls) == ["e", "c", "b", "a", "d"]


def test_order_missing_classifications_keeps_original_order():
    from services.gemini import order_image_paths

    assert order_image_paths(["a", "b", "c"], []) == ["a", "b", "c"]


@pytest.mark.anyio
async def test_analyze_images_via_vlm_retries_invalid_json_and_succeeds():
    from services.gemini import analyze_images_via_vlm

    bad_json = '{\n  "title": "Dress",\n  "style_notes: Casual minimalist"\n}'
    good_json = '{"title": "Dress", "style_notes": "Casual minimalist"}'

    mock_blob = MagicMock()
    mock_blob.download_as_bytes.return_value = b"fake-jpeg-bytes"

    with patch("services.gemini.get_bucket") as mock_get_bucket, \
         patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_get_bucket.return_value.blob.return_value = mock_blob
        mock_gen.side_effect = [
            MagicMock(text=bad_json),
            MagicMock(text=good_json),
        ]

        result = await analyze_images_via_vlm(["folder/img1.jpg"])

    assert result == {"title": "Dress", "style_notes": "Casual minimalist"}
    assert mock_gen.call_count == 2
    assert mock_blob.download_as_bytes.call_count == 1
    config = mock_gen.call_args.kwargs["config"]
    assert config.response_mime_type == "application/json"


@pytest.mark.anyio
async def test_analyze_images_via_vlm_raises_clear_error_after_two_retries():
    from services.gemini import InvalidLLMJsonError, analyze_images_via_vlm

    bad_json_1 = '{"title": "Dress", "style_notes: bad1"}'
    bad_json_2 = '{"title": "Dress", "style_notes: bad2"}'
    bad_json_3 = '{"title": "Dress",\n  "style_notes: bad3"}'

    mock_blob = MagicMock()
    mock_blob.download_as_bytes.return_value = b"fake-jpeg-bytes"

    with patch("services.gemini.get_bucket") as mock_get_bucket, \
         patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_get_bucket.return_value.blob.return_value = mock_blob
        mock_gen.side_effect = [
            MagicMock(text=bad_json_1),
            MagicMock(text=bad_json_2),
            MagicMock(text=bad_json_3),
        ]

        with pytest.raises(InvalidLLMJsonError) as exc_info:
            await analyze_images_via_vlm(["folder/img1.jpg"])

    exc = exc_info.value
    assert isinstance(exc, ValueError)
    assert mock_gen.call_count == 3
    err_msg = str(exc)
    assert "invalid JSON" in err_msg
    assert "3 attempt(s)" in err_msg
    assert "Safe to retry" in err_msg
    assert "line 2, col" in err_msg
    assert bad_json_3 not in err_msg
    assert exc.raw_response == bad_json_3


@pytest.mark.anyio
async def test_analyze_images_via_vlm_retries_non_object_json():
    from services.gemini import InvalidLLMJsonError, analyze_images_via_vlm

    mock_blob = MagicMock()
    mock_blob.download_as_bytes.return_value = b"fake-jpeg-bytes"

    with patch("services.gemini.get_bucket") as mock_get_bucket, \
         patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_get_bucket.return_value.blob.return_value = mock_blob
        mock_gen.side_effect = [
            MagicMock(text="[1, 2, 3]"),
            MagicMock(text='{"title": "OK"}'),
        ]

        result = await analyze_images_via_vlm(["folder/img1.jpg"])
        assert result == {"title": "OK"}
        assert mock_gen.call_count == 2

        mock_gen.reset_mock()
        mock_gen.side_effect = [
            MagicMock(text="[1, 2, 3]"),
            MagicMock(text="[4, 5, 6]"),
            MagicMock(text="[7, 8, 9]"),
        ]

        with pytest.raises(InvalidLLMJsonError) as exc_info:
            await analyze_images_via_vlm(["folder/img1.jpg"])

        assert mock_gen.call_count == 3
        assert "expected JSON object" in str(exc_info.value)


@pytest.mark.anyio
async def test_analyze_images_via_vlm_does_not_retry_api_errors():
    from services.gemini import analyze_images_via_vlm

    mock_blob = MagicMock()
    mock_blob.download_as_bytes.return_value = b"fake-jpeg-bytes"

    with patch("services.gemini.get_bucket") as mock_get_bucket, \
         patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_get_bucket.return_value.blob.return_value = mock_blob
        mock_gen.side_effect = RuntimeError("429 RESOURCE_EXHAUSTED")

        with pytest.raises(RuntimeError, match="429 RESOURCE_EXHAUSTED"):
            await analyze_images_via_vlm(["folder/img1.jpg"])

    assert mock_gen.call_count == 1


def test_classify_images_uses_json_mime_type_explicit_bucket_and_handles_none_text():
    from services.gemini import classify_images

    mock_blob = MagicMock()
    mock_blob.download_as_bytes.return_value = b"fake-bytes"
    mock_bucket = MagicMock()
    mock_bucket.blob.return_value = mock_blob

    with patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_gen.return_value = MagicMock(text='[{"index": 0, "category": "model", "view": "front"}]')
        res = classify_images(["folder/img1.jpg"], bucket=mock_bucket)

    assert res == [{"index": 0, "category": "model", "view": "front"}]
    mock_bucket.blob.assert_called_once_with("folder/img1.jpg")
    gen_config = mock_gen.call_args.kwargs["config"]
    assert gen_config.response_mime_type == "application/json"

    with patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_gen.return_value = MagicMock(text=None)
        with pytest.raises(ValueError):
            classify_images(["folder/img1.jpg"], bucket=mock_bucket)


@pytest.mark.anyio
async def test_gemini_uses_preloaded_bytes_and_accurate_mime_types():
    from services.gemini import analyze_images_via_vlm, classify_images

    preloaded = {
        "folder/img1.jpg": b"jpg-bytes",
        "folder/img2.png": b"png-bytes",
    }

    with patch("services.gemini.get_bucket") as mock_get_bucket, \
         patch("services.gemini.client.models.generate_content") as mock_gen:
        mock_gen.side_effect = [
            MagicMock(text='{"title": "Silk Top"}'),
            MagicMock(text='[{"index": 0, "category": "model", "view": "front"}, {"index": 1, "category": "tag", "view": "other"}]'),
        ]

        vlm_res = await analyze_images_via_vlm(
            ["folder/img1.jpg", "folder/img2.png"],
            image_bytes_by_path=preloaded,
        )
        cls_res = classify_images(
            ["folder/img1.jpg", "folder/img2.png"],
            image_bytes_by_path=preloaded,
        )

    mock_get_bucket.assert_not_called()
    assert vlm_res == {"title": "Silk Top"}
    assert len(cls_res) == 2

    vlm_parts = mock_gen.call_args_list[0].kwargs["contents"][1:]
    assert [p.inline_data.mime_type for p in vlm_parts] == ["image/jpeg", "image/png"]
    assert [p.inline_data.data for p in vlm_parts] == [b"jpg-bytes", b"png-bytes"]

    cls_parts = [c for c in mock_gen.call_args_list[1].kwargs["contents"] if hasattr(c, "inline_data")]
    assert [p.inline_data.mime_type for p in cls_parts] == ["image/jpeg", "image/png"]
    assert [p.inline_data.data for p in cls_parts] == [b"jpg-bytes", b"png-bytes"]


def test_is_resource_exhausted_error():
    from services.gemini import is_resource_exhausted_error

    assert is_resource_exhausted_error(RuntimeError("429 RESOURCE_EXHAUSTED: Quota exceeded")) is True
    assert is_resource_exhausted_error(RuntimeError("429 Too Many Requests")) is False
    assert is_resource_exhausted_error(RuntimeError("500 INTERNAL")) is False


def test_gemini_client_pins_v1beta_api_version():
    from services.gemini import client

    assert client._api_client._http_options.api_version == "v1beta"
