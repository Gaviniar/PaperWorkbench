"""Validated multimodal image attachment storage scoped strictly inside .paper-workbench/attachments/."""
from __future__ import annotations

import base64
import re
import uuid
from pathlib import Path
from typing import Optional, Tuple

MAX_ATTACHMENT_BYTES = 8 * 1024 * 1024  # 8 MiB per image
MAX_ATTACHMENTS_PER_TURN = 4
ATTACHMENT_ID_RE = re.compile(r"^att_[a-f0-9]{12,32}\.(png|jpg|webp)$")


def detect_image_magic(raw_bytes: bytes) -> Tuple[str, str]:
    """Verify image magic bytes & size ceiling; return (mime_type, ext) or raise ValueError."""
    if not raw_bytes:
        raise ValueError("图片内容为空。")
    if len(raw_bytes) > MAX_ATTACHMENT_BYTES:
        mb = len(raw_bytes) / (1024 * 1024)
        raise ValueError(f"单张图片不能超过 8 MiB（当前 {mb:.1f} MiB）。")
    if raw_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png", ".png"
    if raw_bytes.startswith(b"\xff\xd8\xff"):
        return "image/jpeg", ".jpg"
    if len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP":
        return "image/webp", ".webp"
    raise ValueError("不支持的图片格式，仅支持有效的 PNG、JPEG 或 WebP 图片。")


def decode_data_url_bytes(data_url: str) -> bytes:
    """Decode base64 data URL (or raw base64 string) into bytes."""
    s = (data_url or "").strip()
    if not s:
        raise ValueError("缺少图片数据。")
    if "," in s and s.lower().startswith("data:"):
        header, payload = s.split(",", 1)
        if ";base64" not in header.lower():
            raise ValueError("仅支持 Base64 编码的图片数据。")
    else:
        payload = s
    # Quick upper-bound check before allocating decoded buffer
    if len(payload) > int(MAX_ATTACHMENT_BYTES * 1.45) + 256:
        raise ValueError("单张图片不能超过 8 MiB。")
    try:
        return base64.b64decode(payload, validate=True)
    except Exception as exc:
        raise ValueError("图片 Base64 数据无效。") from exc


def save_attachment(workbench_dir: Path, data_url: str, filename: str = "") -> dict:
    """Validate and save an uploaded image into `<workbench_dir>/attachments/` with a random filename."""
    raw = decode_data_url_bytes(data_url)
    mime_type, ext = detect_image_magic(raw)
    att_dir = (workbench_dir / "attachments").resolve()
    att_dir.mkdir(parents=True, exist_ok=True)

    att_id = f"att_{uuid.uuid4().hex[:16]}{ext}"
    target = (att_dir / att_id).resolve()
    if att_dir not in target.parents:
        raise ValueError("附件保存路径越界。")
    target.write_bytes(raw)

    safe_name = Path(filename or "").name.strip()[:120] or att_id
    return {
        "id": att_id,
        "name": safe_name,
        "mime_type": mime_type,
        "size": len(raw),
        "url": f"/api/attachments/{att_id}",
    }


def resolve_attachment_path(workbench_dir: Path, attachment_id: str) -> Optional[Tuple[Path, str]]:
    """Safely resolve an attachment ID inside `<workbench_dir>/attachments/` and re-verify magic bytes."""
    clean = (attachment_id or "").strip()
    if not ATTACHMENT_ID_RE.match(clean):
        return None
    att_dir = (workbench_dir / "attachments").resolve()
    candidate = (att_dir / clean).resolve()
    if att_dir not in candidate.parents or not candidate.is_file():
        return None
    try:
        if candidate.stat().st_size > MAX_ATTACHMENT_BYTES:
            return None
        raw = candidate.read_bytes()
        mime_type, _ = detect_image_magic(raw)
    except (OSError, ValueError):
        return None
    return candidate, mime_type
