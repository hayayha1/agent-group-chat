from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def test_image_attachment_served_inline_with_image_mime(tmp_path):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'test.db'}",
        workspace_dir=tmp_path / "workspace",
        mcp_enabled=False,
    )
    app = create_app(settings=settings)
    # 1x1 PNG header bytes
    png_bytes = (
        b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
        b"\x08\x06\x00\x00\x00\x1f\x15c4\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01"
        b"\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
    )
    with TestClient(app) as client:
        upload = client.post(
            "/api/rooms/default/attachments",
            files={"file": ("pasted-123.png", png_bytes, "image/png")},
        )
        assert upload.status_code == 201
        data = upload.json()
        assert data["url"].startswith("/api/rooms/default/attachments/")

        fetched = client.get(data["url"])
        assert fetched.status_code == 200
        assert fetched.headers["content-type"].startswith("image/png")
        assert fetched.content == png_bytes

        # Non-image attachment should still download as octet-stream
        txt_upload = client.post(
            "/api/rooms/default/attachments",
            files={"file": ("notes.txt", b"hello", "text/plain")},
        )
        assert txt_upload.status_code == 201
        txt_fetched = client.get(txt_upload.json()["url"])
        assert txt_fetched.status_code == 200
        assert txt_fetched.headers["content-type"] == "application/octet-stream"

        # Empty text with image attachment is allowed; empty text without attachment is rejected
        empty_fail = client.post("/api/rooms/default/messages", json={"content": "   ", "attachment_ids": []})
        assert empty_fail.status_code == 422

        img_only = client.post(
            "/api/rooms/default/messages",
            json={"content": "", "attachment_ids": [data["id"]]},
        )
        assert img_only.status_code == 202
