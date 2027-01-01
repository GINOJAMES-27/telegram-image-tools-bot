# Telegram Image Tools Bot
<img width="450" height="450" alt="image" src="https://github.com/user-attachments/assets/2cfaa333-ea55-4376-9638-929b162952e7" />

SCAN THE QR TO ACCESS THE TELEGRAM BOT

A Telegram bot for quick image and PDF utilities built with `python-telegram-bot`, `Pillow`, `img2pdf`, and `pypdf`.

## Features

- **Image Conversion** — Convert images to `PNG`, `JPEG`, or `WEBP` (supports EXIF auto-orientation and preserves transparency for `PNG`/`WEBP`).
- **Image Compressor** — Compress images at Low (`80`), Medium (`50`), or High (`25`) quality and report exact size savings.
- **Image to PDF** — Combine one or more images (including multi-photo albums) into a single PDF.
- **Merge PDFs** — Merge two or more PDF documents in upload order, with detection for encrypted or corrupted files.

## Commands

- `/start` — Open the main tool menu
- `/help` — Show usage tips and Telegram file size limits (20 MB input / 50 MB output)
- `/cancel` — Cancel the current session and remove staged temporary files

> **Tip:** Send images as a **File** rather than a Photo in Telegram to preserve original quality and PNG/WEBP transparency.

## Local Setup

1. Create and activate a virtual environment:
   ```bash
   python -m venv .venv
   # Windows PowerShell:
   .\.venv\Scripts\Activate.ps1
   # Linux/macOS:
   source .venv/bin/activate
   ```
2. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```
3. Configure your bot token:
   ```bash
   cp .env.example .env
   # Edit .env and set BOT_TOKEN=<your_token>
   ```
4. Start the bot:
   ```bash
   python bot.py
   ```

## Running Tests

```bash
pytest
```

## Deployment

Includes a [Procfile](Procfile) configured for worker-based platforms (e.g., Heroku, Railway, Render):

```procfile
worker: python bot.py
```

Set `BOT_TOKEN` in your platform's environment variables.





