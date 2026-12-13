from __future__ import annotations

import base64
import ipaddress
import json
import mimetypes
import os
import socket
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import urlparse

import httpx
from PIL import Image

from ..models import Settings
from ..store import SubmissionUnknown


class ProviderRejected(RuntimeError):
    """Definitive rejection, no automatic paid resubmission."""


def data_uri(path: Path) -> str:
    if path.stat().st_size > 15_000_000:
        raise ValueError("参考图大于15MB，请压缩后重试")
    with Image.open(path) as img:
        if img.format not in {"PNG", "JPEG", "WEBP"}:
            raise ValueError("参考图须为PNG/JPEG/WebP")
        media = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}[img.format]
    return f"data:{media};base64," + base64.b64encode(path.read_bytes()).decode()


def validate_base(url: str):
    u = urlparse(url)
    if u.scheme != "https" or not u.hostname or u.username or u.password or u.query or u.fragment:
        raise ValueError("模型API地址须为不含凭证的HTTPS地址")


def public_download(url: str):
    u = urlparse(url)
    if u.scheme != "https" or not u.hostname or u.username or u.password:
        raise ValueError("模型输出必须是公开HTTPS下载地址")
    addresses = socket.getaddrinfo(u.hostname, u.port or 443, type=socket.SOCK_STREAM)
    if any(not ipaddress.ip_address(item[4][0]).is_global for item in addresses):
        raise ValueError("拒绝从本地或私有网络下载模型返回的URL")


class APIProvider:
    demo = False

    def __init__(self, settings: Settings, client: httpx.Client | None = None):
        self.settings = settings
        validate_base(settings.openai_base_url)
        validate_base(settings.runway_base_url)
        self.client = client or httpx.Client(timeout=settings.timeout_seconds, follow_redirects=False)

    def close(self):
        self.client.close()

    def preflight(self):
        for name in (self.settings.openai_key_env, self.settings.runway_key_env):
            if not os.environ.get(name):
                raise ValueError(f"缺少环境变量 {name}；请在运行环境配置，不要写入工程或聊天")

    def _request(self, method: str, base: str, route: str, env: str, **kwargs):
        key = os.environ.get(env)
        if not key:
            raise ValueError(f"缺少环境变量 {env}")
        headers = {"Authorization": f"Bearer {key}"}
        headers.update(kwargs.pop("headers", {}))
        try:
            r = self.client.request(method, base.rstrip("/") + route, headers=headers, **kwargs)
        except httpx.TransportError as exc:
            if method == "POST":
                raise SubmissionUnknown("收费提交发生网络异常，状态未知；不会自动重发") from None
            raise RuntimeError("查询请求网络异常，稍后resume；未重新提交") from None
        if r.status_code >= 500 and method == "POST":
            raise SubmissionUnknown("服务端提交返回5xx，状态未知；不会自动重发")
        if r.status_code >= 400:
            raise ProviderRejected(f"模型接口拒绝请求 HTTP {r.status_code}；未输出响应正文和凭证")
        return r

    def chat(self, system: str, user: str, images: list[Path] | None = None) -> dict:
        content = [{"type": "text", "text": user}]
        for path in images or []:
            content.append({"type": "image_url", "image_url": {"url": data_uri(path)}})
        r = self._request("POST", self.settings.openai_base_url, "/chat/completions", self.settings.openai_key_env,
                          json={"model": self.settings.chat_model, "messages": [
                              {"role": "system", "content": system}, {"role": "user", "content": content}],
                                "response_format": {"type": "json_object"}})
        return json.loads(r.json()["choices"][0]["message"]["content"])

    def image(self, prompt: str, refs: list[Path], dest: Path):
        if not refs or len(refs) > self.settings.capabilities.image_max_references:
            raise ValueError("参考图数量不符合图像能力契约")
        for ref in refs:
            data_uri(ref)  # Validate format/size before any paid request.
        data = {"model": self.settings.image_model, "prompt": prompt,
                "size": self.settings.image_size, "n": "1", "quality": self.settings.image_quality}
        if self.settings.image_input_fidelity is not None:
            data["input_fidelity"] = self.settings.image_input_fidelity
        with ExitStack() as stack:
            files = [("image[]", (p.name, stack.enter_context(p.open("rb")),
                                  mimetypes.guess_type(p.name)[0] or "image/png")) for p in refs]
            r = self._request("POST", self.settings.openai_base_url, "/images/edits", self.settings.openai_key_env,
                              files=files, data=data)
        item = r.json()["data"][0]
        if item.get("b64_json"):
            raw = base64.b64decode(item["b64_json"], validate=True)
            if len(raw) > 50_000_000:
                raise ValueError("生成图像超出50MB限制")
            dest.write_bytes(raw)
        elif item.get("url"):
            self.download(item["url"], dest)
        else:
            raise ValueError("图像响应未包含内容")
        with Image.open(dest) as im:
            im.verify()

    def speech(self, text: str, dest: Path):
        r = self._request("POST", self.settings.openai_base_url, "/audio/speech", self.settings.openai_key_env,
                          json={"model": self.settings.speech_model, "voice": self.settings.voice,
                                "input": text, "response_format": "wav"})
        dest.write_bytes(r.content)

    def submit_video(self, prompt: str, image: Path, duration: int, ratio: str) -> str:
        cap = self.settings.capabilities
        if len(prompt) > cap.video_prompt_max_chars:
            raise ValueError("视频提示词超过能力契约长度")
        if duration not in cap.video_durations or ratio not in cap.video_ratios:
            raise ValueError("视频参数不符合能力契约")
        # Native Runway first-frame endpoint: identity was bound during keyframe generation.
        r = self._request("POST", self.settings.runway_base_url, "/image_to_video", self.settings.runway_key_env,
                          headers={"X-Runway-Version": "2024-11-06"},
                          json={"model": self.settings.video_model, "promptImage": data_uri(image),
                                "promptText": prompt, "duration": duration, "ratio": ratio})
        task_id = r.json()["id"]
        if not isinstance(task_id, str) or not task_id or len(task_id) > 200:
            raise SubmissionUnknown("未收到有效任务ID")
        return task_id

    def poll_video(self, task_id: str) -> dict:
        # Treat task IDs as path components, never arbitrary URLs.
        from urllib.parse import quote
        r = self._request("GET", self.settings.runway_base_url, "/tasks/" + quote(task_id, safe=""), self.settings.runway_key_env,
                          headers={"X-Runway-Version": "2024-11-06"})
        data = r.json()
        if data.get("status") == "SUCCEEDED":
            return {"status": "SUCCEEDED", "url": data["output"][0]}
        if data.get("status") in {"FAILED", "CANCELED", "CANCELLED"}:
            return {"status": "FAILED"}
        return {"status": "PENDING"}

    def download(self, url: str, dest: Path):
        # Never attach model API credentials to a CDN request. Check each redirect.
        for _ in range(5):
            public_download(url)
            with self.client.stream("GET", url) as r:
                if r.is_redirect:
                    from urllib.parse import urljoin
                    url = urljoin(url, r.headers["location"])
                    continue
                r.raise_for_status()
                size = 0
                tmp = dest.with_suffix(dest.suffix + ".download")
                try:
                    with tmp.open("wb") as f:
                        for chunk in r.iter_bytes():
                            size += len(chunk)
                            if size > 500_000_000:
                                raise ValueError("素材超过500MB下载上限")
                            f.write(chunk)
                    if not size:
                        raise ValueError("下载为空")
                    tmp.replace(dest)
                finally:
                    tmp.unlink(missing_ok=True)
                return
        raise ValueError("下载重定向次数过多")
