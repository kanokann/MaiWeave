"""ToAPIs 异步协议的本地回归测试。"""

import base64
import io
import json
from urllib.error import HTTPError

import pytest

from maiweave.integrations import toapis
from test_diary_images import PNG
from test_plugin import plugin


@pytest.mark.parametrize("reference", ["", "https://example.org/ref.jpg", "local"])
async def test_toapis_task(plugin, monkeypatch, reference):
    images = plugin.diary_publisher.images
    config = images.config.diary
    config.image_reference_protocol = "ToAPIs 异步生图"
    config.image_base_url = "https://toapis.com/"
    config.image_api_key = "test"
    if reference == "local":
        images.upload_reference(base64.b64encode(PNG).decode())
        reference = images.reference_path
    submitted = polls = 0

    def respond(request, timeout):
        nonlocal submitted, polls
        if isinstance(request, str):
            assert request == "https://files.example.org/result.png"
            return io.BytesIO(PNG)
        assert request.get_header("Authorization") == "Bearer test"
        assert "Authorization" not in request.headers
        assert request.full_url.startswith("https://api.toapis.com/v1/")
        if request.full_url.endswith("/uploads/images"):
            assert b'name="file"' in request.data and reference.read_bytes() in request.data
            result = {"data": {"url": "https://example.org/ref.jpg"}}
        elif request.get_method() == "POST":
            assert request.full_url.endswith("/images/generations")
            payload = json.loads(request.data)
            assert payload["size"] == "4:3" and payload["resolution"] == "1K"
            assert payload.get("reference_images", []) == (["https://example.org/ref.jpg"] if reference else [])
            submitted += 1
            result = {"id": "tsk_1", "status": "pending"}
        else:
            assert request.full_url.endswith("/images/generations/tsk_1")
            polls += 1
            if polls == 1:
                raise HTTPError(request.full_url, 503, "", {}, None)
            result = {"status": "completed", "result": {"data": [{"url": "https://files.example.org/result.png"}]}}
        return io.BytesIO(json.dumps(result).encode())

    monkeypatch.setattr(toapis, "urlopen", respond)
    monkeypatch.setattr(toapis.time, "sleep", lambda seconds: None)
    assert images.request("窗边", reference) == (PNG, {})
    assert (submitted, polls) == (1, 2)


@pytest.mark.parametrize("last,status_message", [
    ({"status": "failed", "error": {"message": "额度不足"}}, "额度不足"),
    ({"status": "completed", "result": {"data": []}}, "未返回图片地址"),
])
async def test_toapis_terminal_error(plugin, monkeypatch, last, status_message):
    images = plugin.diary_publisher.images
    config = images.config.diary
    config.image_reference_protocol = "ToAPIs 异步生图"
    config.image_base_url = "https://api.toapis.cn/v1"
    replies = iter([{"status": "queued", "id": "tsk_2"}, last])
    monkeypatch.setattr(toapis, "_api", lambda *args: next(replies))
    monkeypatch.setattr(toapis.time, "sleep", lambda seconds: None)
    with pytest.raises((ValueError, RuntimeError), match="tsk_2.*" + status_message):
        images.request("窗边")
