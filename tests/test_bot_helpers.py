import asyncio
import os
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

import bot
import config


def test_get_bot_token_raises_when_missing(monkeypatch):
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="BOT_TOKEN"):
        config.get_bot_token()


def test_get_bot_token_returns_stripped_value(monkeypatch):
    monkeypatch.setenv("BOT_TOKEN", "  123:abc  ")
    assert config.get_bot_token() == "123:abc"


def test_clear_user_session_deletes_staged_files(tmp_path: Path):
    img_path = tmp_path / "staged.jpg"
    pdf_path = tmp_path / "staged.pdf"
    img_path.write_bytes(b"img")
    pdf_path.write_bytes(b"pdf")

    user_data = {
        "action": "pdf",
        "images": [(1, str(img_path))],
        "pdfs": [str(pdf_path)],
    }

    bot._clear_user_session(42, user_data)

    assert user_data == {}
    assert not img_path.exists()
    assert not pdf_path.exists()


def test_cleanup_stale_files_only_removes_expired_files(tmp_path: Path, monkeypatch):
    uploads = tmp_path / "uploads"
    outputs = tmp_path / "outputs"
    uploads.mkdir()
    outputs.mkdir()

    gitkeep = uploads / ".gitkeep"
    gitkeep.write_text("")
    old_file = uploads / "old.jpg"
    old_file.write_bytes(b"old")
    fresh_file = outputs / "fresh.pdf"
    fresh_file.write_bytes(b"fresh")

    # Backdate old_file by 2 hours
    old_mtime = old_file.stat().st_mtime - 7200
    os.utime(old_file, (old_mtime, old_mtime))
    os.utime(gitkeep, (old_mtime, old_mtime))

    monkeypatch.setattr(bot, "UPLOAD_DIR", uploads)
    monkeypatch.setattr(bot, "OUTPUT_DIR", outputs)

    removed = bot.cleanup_stale_files(max_age_seconds=3600)

    assert removed == 1
    assert not old_file.exists()
    assert fresh_file.exists()
    assert gitkeep.exists()


def test_send_output_file_disables_content_type_detection(tmp_path: Path):
    webp_file = tmp_path / "out.webp"
    webp_file.write_bytes(b"RIFFtest")

    message = AsyncMock()
    asyncio.run(bot._send_output_file(message, webp_file, "converted.webp", "done"))

    message.reply_document.assert_awaited_once()
    kwargs = message.reply_document.call_args.kwargs
    assert kwargs["filename"] == "converted.webp"
    assert kwargs["caption"] == "done"
    assert kwargs["disable_content_type_detection"] is True
