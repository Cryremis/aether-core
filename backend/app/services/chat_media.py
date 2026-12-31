"""会话附件仅持久化工作区相对路径。图片字节只在请求模型时读取。"""
from __future__ import annotations

import base64
import binascii
import uuid

from app.services.artifact_service import artifact_service
from app.services.file_service import file_service

IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_TOTAL_BYTES = 12 * 1024 * 1024
MAX_IMAGES = 6


def image_type(data: bytes) -> str | None:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def attachment_paths(session, file_ids: list[str]) -> list[str]:
    paths = []
    for file_id in dict.fromkeys(file_ids):
        if not file_id.startswith("work:"):
            raise ValueError("请使用当前会话的工作区文件")
        path = file_service.resolve_file_path(session, file_id)
        if not path or not path.is_file():
            raise ValueError("附件不存在或不可访问，请重新选择")
        relative = path.relative_to(session.workspace.root).as_posix()
        if file_service._encode_work_file_id(relative) != file_id:
            raise ValueError("无效的工作区文件标识")
        paths.append(relative)
    return paths


def prepare_images(session, messages: list[dict], *, enabled: bool = True) -> list[dict]:
    """从最近的附件开始取图，始终保留文件路径，便于纯文本模型用工具处理。"""
    result = messages.copy()
    remaining = MAX_TOTAL_BYTES
    slots = MAX_IMAGES
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        refs = message.get("_image_refs")
        if not refs:
            continue
        images = []
        skipped = []
        for ref in refs:
            data = b""
            if enabled and slots and remaining:
                try:
                    path = file_service.resolve_file_path(session, file_service._encode_work_file_id(ref))
                    if path and path.is_file() and path.stat().st_size <= min(remaining, MAX_IMAGE_BYTES):
                        with path.open("rb") as stream:
                            data = stream.read(min(remaining, MAX_IMAGE_BYTES) + 1)
                except (OSError, ValueError):
                    pass
            mime = image_type(data)
            if not mime or len(data) > min(remaining, MAX_IMAGE_BYTES):
                skipped.append(ref)
                continue
            images.append((mime, base64.b64encode(data).decode("ascii")))
            remaining -= len(data)
            slots -= 1
        result[index] = {**message, "_images": images}
        if skipped:
            result[index]["content"] += f"\n以下图片仅有文件路径，未传入像素，请用可用工具处理，勿声称已看图：{skipped!r}"
    return result


def image_blocks(protocol: str, text: str, images: list[tuple[str, str]]) -> list[dict]:
    blocks = [{"type": "input_text" if protocol == "openai-responses" else "text", "text": text}]
    for mime, data in images:
        url = f"data:{mime};base64,{data}"
        if protocol == "anthropic-messages":
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}})
        elif protocol == "openai-responses":
            blocks.append({"type": "input_image", "image_url": url})
        else:
            blocks.append({"type": "image_url", "image_url": {"url": url}})
    return blocks


def generated_images(delta: dict) -> list[str]:
    """仅处理模型直接返回的数据，不主动请求外部 URL。"""
    parts = list(delta.get("images") or [])
    if isinstance(delta.get("content"), list):
        parts.extend(delta["content"])
    result = []
    for part in parts:
        if not isinstance(part, dict):
            continue
        url = part.get("image_url")
        if isinstance(url, dict):
            url = url.get("url")
        if isinstance(url, str) and url.startswith("data:image/") and ";base64," in url:
            result.append(url.split(",", 1)[1])
        elif part.get("type") in {"image", "output_image"} and isinstance(part.get("b64_json"), str):
            result.append(part["b64_json"])
    return result


def save_generated_image(session, encoded: str) -> str:
    if len(encoded) > (MAX_IMAGE_BYTES + 2) // 3 * 4:
        raise ValueError("生成图片过大")
    try:
        data = base64.b64decode(encoded, validate=True)
    except binascii.Error as exc:
        raise ValueError("生成图片数据不完整") from exc
    mime = image_type(data)
    if not mime or len(data) > MAX_IMAGE_BYTES:
        raise ValueError("生成图片格式无效")
    name = f"image-{uuid.uuid4().hex[:12]}.{mime.split('/')[1]}"
    record = artifact_service.create_image_artifact(session, name, data)
    return f"\n\n![生成的图片]({record.relative_path})\n\n"
