#!/usr/bin/env python3
"""Download Telegram attachments by file_id and extract clean text or validated images."""

from __future__ import annotations

import io
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from fetch_wikimedia import image_format_to_ext, is_valid_image_bytes  # noqa: E402

TELEGRAM_API_BASE = "https://api.telegram.org"
MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # Telegram Bot API standard download cap (20 MB)
SUPPORTED_TEXT_EXTS = {".txt", ".md", ".docx", ".pdf"}
USER_AGENT = "TitikBaTelegramWorker/1.0"


def _require_token(bot_token: str | None) -> str:
    token = (bot_token or os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN belum tersedia di environment.")
    return token


def download_telegram_file(
    file_id: str,
    bot_token: str | None = None,
    *,
    timeout: int = 30,
) -> tuple[bytes, str]:
    """Resolve a Telegram file_id via getFile and return (file_bytes, file_path)."""
    if not file_id or not str(file_id).strip():
        raise ValueError("file_id Telegram kosong.")
    token = _require_token(bot_token)

    query = urllib.parse.urlencode({"file_id": str(file_id).strip()})
    meta_url = f"{TELEGRAM_API_BASE}/bot{token}/getFile?{query}"
    req = urllib.request.Request(meta_url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            meta = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Telegram getFile gagal (HTTP {exc.code}).") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Koneksi ke Telegram getFile gagal: {exc.reason}") from exc

    if not meta.get("ok") or not (meta.get("result") or {}).get("file_path"):
        desc = meta.get("description") or "file_path tidak tersedia"
        raise RuntimeError(f"Telegram getFile gagal: {desc}")

    result = meta["result"]
    file_size = int(result.get("file_size") or 0)
    if file_size > MAX_DOWNLOAD_BYTES:
        raise RuntimeError(
            f"Ukuran file Telegram ({file_size // (1024 * 1024)} MB) melebihi batas 20 MB."
        )

    remote_path = str(result["file_path"]).lstrip("/")
    download_url = f"{TELEGRAM_API_BASE}/file/bot{token}/{remote_path}"
    dl_req = urllib.request.Request(download_url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(dl_req, timeout=timeout) as resp:
            data = resp.read(MAX_DOWNLOAD_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Gagal mengunduh file Telegram (HTTP {exc.code}).") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Koneksi unduh Telegram gagal: {exc.reason}") from exc

    if len(data) > MAX_DOWNLOAD_BYTES:
        raise RuntimeError("Ukuran file Telegram yang diunduh melebihi batas 20 MB.")
    if not data:
        raise RuntimeError("File Telegram yang diunduh kosong (0 bytes).")

    return data, remote_path


def _decode_plain_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _extract_docx_text(data: bytes) -> str:
    try:
        from docx import Document  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "Dependensi 'python-docx' belum terpasang untuk membaca file .docx."
        ) from exc

    doc = Document(io.BytesIO(data))
    blocks: list[str] = []
    for para in doc.paragraphs:
        line = para.text.strip()
        if line:
            blocks.append(line)
    for table in doc.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if cells:
                blocks.append(" | ".join(cells))
    return "\n\n".join(blocks).strip()


def _extract_pdf_text(data: bytes) -> str:
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "Dependensi 'pypdf' belum terpasang untuk membaca file .pdf."
        ) from exc

    reader = PdfReader(io.BytesIO(data))
    pages: list[str] = []
    for page in reader.pages:
        extracted = (page.extract_text() or "").strip()
        if extracted:
            pages.append(extracted)
    return "\n\n".join(pages).strip()


def extract_text_from_bytes(data: bytes, filename: str) -> str:
    """Extract clean text from .txt, .md, .docx, or .pdf bytes."""
    ext = Path(filename or "").suffix.lower()
    if ext not in SUPPORTED_TEXT_EXTS:
        raise ValueError(
            f"Format dokumen '{ext or 'tanpa ekstensi'}' tidak didukung. Gunakan .md, .txt, .docx, atau .pdf."
        )

    if ext in {".txt", ".md"}:
        text = _decode_plain_text(data)
    elif ext == ".docx":
        text = _extract_docx_text(data)
    else:
        text = _extract_pdf_text(data)

    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    normalized = re.sub(r"\n{3,}", "\n\n", normalized).strip()
    if not normalized:
        raise ValueError(
            f"Dokumen '{filename}' tidak mengandung teks yang dapat diekstrak (mungkin PDF hasil pindai/gambar)."
        )
    return normalized


def download_and_extract_document(
    file_id: str,
    bot_token: str | None = None,
    *,
    fallback_name: str = "",
) -> dict[str, Any]:
    """Download a Telegram document and return extracted text + metadata."""
    data, remote_path = download_telegram_file(file_id, bot_token)
    effective_name = fallback_name.strip() or Path(remote_path).name
    if not Path(effective_name).suffix and Path(remote_path).suffix:
        effective_name += Path(remote_path).suffix
    text = extract_text_from_bytes(data, effective_name)
    return {
        "filename": effective_name,
        "remote_path": remote_path,
        "bytes": len(data),
        "text": text,
    }


def validate_and_save_image_bytes(
    data: bytes, dest_dir: Path, slug_base: str
) -> dict[str, Any]:
    """Validate image magic headers and write image file into dest_dir."""
    fmt = is_valid_image_bytes(data)
    if not fmt:
        raise ValueError(
            "File foto tidak valid (magic bytes bukan JPEG/PNG/WebP/GIF)."
        )
    safe_slug = re.sub(r"[^a-z0-9-]+", "-", slug_base.lower()).strip("-") or "artikel"
    ext = image_format_to_ext(fmt)
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest_path = dest_dir / f"{safe_slug}{ext}"
    dest_path.write_bytes(data)
    return {
        "saved_path": str(dest_path),
        "filename": dest_path.name,
        "format": fmt,
        "bytes": len(data),
    }


def download_and_validate_image(
    file_id: str,
    dest_dir: Path,
    slug_base: str,
    bot_token: str | None = None,
) -> dict[str, Any]:
    """Download a Telegram photo by file_id, validate magic bytes, and save."""
    data, remote_path = download_telegram_file(file_id, bot_token)
    res = validate_and_save_image_bytes(data, dest_dir, slug_base)
    res["remote_path"] = remote_path
    return res
