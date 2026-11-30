"""ToAPIs 普通版图像任务：提交一次，按任务编号取回成图。"""

import json
import re
import time
from math import gcd
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import uuid4


def _api(url, key, timeout, data=None, content_type="application/json"):
    request = Request(url, data=data, headers={"Content-Type": content_type})
    request.add_unredirected_header("Authorization", "Bearer " + key)
    with urlopen(request, timeout=timeout) as response:
        return json.load(response)


def _image_url(value):
    if not isinstance(value, str) or urlsplit(value).scheme not in {"http", "https"} or not urlsplit(value).hostname:
        raise ValueError("ToAPIs 需要可访问的 HTTP(S) 图片地址")
    return value


def generate(config, prompt, reference, timeout, download_timeout, max_bytes):
    base = config.image_base_url.strip().rstrip("/").removesuffix("/v1")
    if base not in {"https://toapis.com", "https://api.toapis.com", "https://toapis.cn", "https://api.toapis.cn"}:
        raise ValueError("ToAPIs 接口地址请填 https://api.toapis.com/v1 或 https://api.toapis.cn/v1")
    base = base.replace("https://toapis.", "https://api.toapis.") + "/v1"
    endpoint = base + "/images/generations"
    payload = {"model": config.image_model, "prompt": prompt, "n": 1}
    if config.requested_image_size:
        width, height = map(int, config.requested_image_size.split("x"))
        divisor = gcd(width, height)
        ratio = f"{width // divisor}:{height // divisor}"
        if ratio not in {"1:1", "3:2", "2:3", "4:3", "3:4", "5:4", "4:5", "16:9", "9:16", "21:9"}:
            raise ValueError(f"ToAPIs 普通版不支持图片比例 {ratio}")
        longest = max(width, height)
        resolution = "1K"
        if longest > 3072:
            resolution = "4K"
        elif longest > 1536:
            resolution = "2K"
        payload.update(size=ratio, resolution=resolution)

    key = config.image_api_key
    if reference:
        if isinstance(reference, Path):
            boundary = "maiweave-" + uuid4().hex
            header = f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="character.jpg"\r\nContent-Type: image/jpeg\r\n\r\n'
            body = header.encode() + reference.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
            uploaded = _api(base + "/uploads/images", key, timeout, body, "multipart/form-data; boundary=" + boundary)
            reference = (uploaded.get("data") or {}).get("url")
        payload["reference_images"] = [_image_url(reference)]

    task = _api(endpoint, key, timeout, json.dumps(payload).encode())
    task_id = task.get("id")
    if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
        raise ValueError("ToAPIs 提交响应缺少有效任务编号，请核对服务商记录")
    deadline = time.monotonic() + 600
    while task.get("status") in {"pending", "queued", "in_progress", "processing", None}:
        remaining = deadline - time.monotonic()
        if remaining <= 3:
            raise TimeoutError(f"ToAPIs 任务 {task_id} 查询超时，可凭编号查询")
        time.sleep(3)
        try:
            task = _api(f"{endpoint}/{task_id}", key, min(timeout, remaining - 3))
        except HTTPError as error:
            if error.code != 429 and not 500 <= error.code < 600:
                raise RuntimeError(f"ToAPIs 查询任务 {task_id} 返回 HTTP {error.code}") from error
        except (URLError, TimeoutError, ConnectionError):
            continue
    if task.get("status") != "completed":
        error = task.get("error") or {}
        detail = error.get("message") if isinstance(error, dict) else str(error)
        raise RuntimeError(f"ToAPIs 任务 {task_id} 状态 {task.get('status')}：{detail or '请查服务商记录'}")
    items = (task.get("result") or {}).get("data") or []
    if not items or not isinstance(items[0], dict) or not items[0].get("url"):
        raise ValueError(f"ToAPIs 任务 {task_id} 已完成，但未返回图片地址")
    try:
        with urlopen(_image_url(items[0]["url"]), timeout=download_timeout) as response:
            data = response.read(max_bytes + 1)
    except (OSError, ValueError) as error:
        reason = f"HTTP {error.code}" if isinstance(error, HTTPError) else type(error).__name__
        raise RuntimeError(f"ToAPIs 任务 {task_id} 已完成，下载图片失败（{reason}）") from error
    return data, task.get("usage") or {}
