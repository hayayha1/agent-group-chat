import base64
import hashlib


MIMES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".gif": "image/gif",
}


def image_payload(path):
    mime = MIMES.get(path.suffix.lower())
    if not mime or not path.is_file():
        raise ValueError("仅支持 PNG/JPEG/WebP/GIF 图片文件")
    if path.stat().st_size > 10 * 1024 * 1024:
        raise ValueError("图片超过 10MB")
    with path.open("rb") as source:
        data = source.read(10 * 1024 * 1024 + 1)
    if len(data) > 10 * 1024 * 1024:
        raise ValueError("图片超过 10MB")
    valid = (
        (mime == "image/png" and data.startswith(b"\x89PNG\r\n\x1a\n"))
        or (mime == "image/jpeg" and data.startswith(b"\xff\xd8\xff"))
        or (mime == "image/gif" and data.startswith((b"GIF87a", b"GIF89a")))
        or (mime == "image/webp" and data.startswith(b"RIFF") and data[8:12] == b"WEBP")
    )
    if not valid:
        raise ValueError("图片格式与扩展名不一致")
    return {
        "_multimodal_image": True,
        "path": str(path),
        "mime": mime,
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "data_url": "data:" + mime + ";base64," + base64.b64encode(data).decode(),
        "summary": f"已加载图片 {path}（{len(data)} bytes），图像内容已随下一条消息提供。",
    }
