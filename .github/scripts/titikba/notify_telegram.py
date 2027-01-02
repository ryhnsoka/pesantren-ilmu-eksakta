#!/usr/bin/env python3
"""Send structured Indonesian Telegram notifications and Gate 1 / Gate 2 inline keyboards."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Any

TELEGRAM_API_BASE = "https://api.telegram.org"
MAX_CALLBACK_BYTES = 64
USER_AGENT = "TitikBaTelegramWorker/1.0"


def _validate_keyboard(reply_markup: dict[str, Any]) -> dict[str, Any]:
    rows = reply_markup.get("inline_keyboard") or []
    for row in rows:
        for btn in row:
            cb = str(btn.get("callback_data") or "")
            if cb and len(cb.encode("utf-8")) > MAX_CALLBACK_BYTES:
                raise ValueError(
                    f"callback_data '{cb}' melebihi batas {MAX_CALLBACK_BYTES} byte."
                )
    return reply_markup


def build_gate1_keyboard(pr_number: int) -> dict[str, Any]:
    """Gate 1 (Draft Preview): Approve Draft, Revise, Edit Caption, or Cancel."""
    pr = int(pr_number)
    if pr <= 0:
        raise ValueError("pr_number harus bilangan bulat positif.")
    return _validate_keyboard(
        {
            "inline_keyboard": [
                [{"text": "✅ Setujui Draft", "callback_data": f"fin:{pr}"}],
                [
                    {"text": "✏️ Revisi", "callback_data": f"rev:{pr}"},
                    {"text": "📝 Edit Caption", "callback_data": f"cap:{pr}"},
                ],
                [{"text": "❌ Batalkan", "callback_data": f"can:{pr}"}],
            ]
        }
    )


def build_gate2_keyboard(pr_number: int) -> dict[str, Any]:
    """Gate 2 (Final Preview, draft: false): Publish, Revise, Edit Caption, or Cancel."""
    pr = int(pr_number)
    if pr <= 0:
        raise ValueError("pr_number harus bilangan bulat positif.")
    return _validate_keyboard(
        {
            "inline_keyboard": [
                [{"text": "🚀 Terbitkan ke titikba.com", "callback_data": f"pub:{pr}"}],
                [
                    {"text": "✏️ Revisi", "callback_data": f"rev:{pr}"},
                    {"text": "📝 Edit Caption", "callback_data": f"cap:{pr}"},
                ],
                [{"text": "❌ Batalkan", "callback_data": f"can:{pr}"}],
            ]
        }
    )


def send_telegram_message(
    chat_id: str | int,
    text_html: str,
    *,
    bot_token: str | None = None,
    reply_markup: dict[str, Any] | None = None,
    timeout: int = 20,
) -> dict[str, Any]:
    """Send an HTML message (with plain-text fallback) via Telegram Bot API."""
    token = (bot_token or os.environ.get("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN belum tersedia untuk mengirim notifikasi.")
    target_chat = str(chat_id or "").strip()
    if not target_chat:
        raise ValueError("chat_id Telegram kosong.")

    url = f"{TELEGRAM_API_BASE}/bot{token}/sendMessage"
    payload: dict[str, Any] = {
        "chat_id": target_chat,
        "text": text_html.strip()[:4000],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_markup:
        payload["reply_markup"] = _validate_keyboard(reply_markup)

    def _post(body: dict[str, Any]) -> dict[str, Any]:
        req = urllib.request.Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    try:
        return _post(payload)
    except urllib.error.HTTPError as exc:
        if exc.code == 400:
            # Fallback to plain text if HTML tags caused a Telegram parse error
            fallback = {
                "chat_id": target_chat,
                "text": re.sub(r"<[^>]+>", "", text_html).strip()[:4000],
                "disable_web_page_preview": True,
            }
            if reply_markup:
                fallback["reply_markup"] = reply_markup
            try:
                return _post(fallback)
            except urllib.error.HTTPError as exc2:
                raise RuntimeError(
                    f"Telegram sendMessage fallback gagal (HTTP {exc2.code})."
                ) from exc2
        raise RuntimeError(f"Telegram sendMessage gagal (HTTP {exc.code}).") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Koneksi Telegram sendMessage gagal: {exc.reason}") from exc


def format_validation_summary(validation: dict[str, Any] | None) -> str:
    """Format concise Indonesian validation summary string."""
    if not validation:
        return "Validasi lulus"
    imgs = len(validation.get("local_images") or [])
    warns = len(validation.get("warnings") or [])
    elapsed = validation.get("elapsed_sec", 0)
    parts = [f"Lulus ({elapsed}s)", f"{imgs} gambar lokal"]
    if warns:
        parts.append(f"{warns} peringatan")
    return " · ".join(parts)


def notify_gate1_ready(
    *,
    chat_id: str | int,
    pr_number: int,
    pr_url: str,
    preview_url: str,
    title: str,
    validation: dict[str, Any] | None = None,
    summary: str = "",
    editorial_notes: list[str] | None = None,
    is_revision: bool = False,
    bot_token: str | None = None,
) -> dict[str, Any]:
    header = (
        f"🔄 <b>Revisi Draft Siap Ditinjau (Gate 1) — PR #{pr_number}</b>"
        if is_revision
        else f"📝 <b>Draft Siap Ditinjau (Gate 1) — PR #{pr_number}</b>"
    )
    lines = [
        header,
        f"• <b>Judul:</b> {html.escape(title)}",
        f"• <b>Preview:</b> {html.escape(preview_url)}",
        f"• <b>PR:</b> {html.escape(pr_url)}",
        f"• <b>Validasi:</b> {html.escape(format_validation_summary(validation))}",
    ]
    if summary:
        lines.append(f"• <b>Ringkasan:</b> {html.escape(summary)}")
    if editorial_notes:
        lines.append("")
        lines.append("<b>Catatan Editor:</b>")
        for note in editorial_notes[:5]:
            lines.append(f"- {html.escape(note)}")
    lines.append("")
    lines.append("Silakan periksa Deploy Preview lalu pilih tindakan di bawah:")
    return send_telegram_message(
        chat_id,
        "\n".join(lines),
        bot_token=bot_token,
        reply_markup=build_gate1_keyboard(pr_number),
    )


def notify_gate2_ready(
    *,
    chat_id: str | int,
    pr_number: int,
    pr_url: str,
    preview_url: str,
    title: str,
    validation: dict[str, Any] | None = None,
    is_revision: bool = False,
    bot_token: str | None = None,
) -> dict[str, Any]:
    header = (
        f"🔄 <b>Revisi Final Siap Terbit (Gate 2) — PR #{pr_number}</b>"
        if is_revision
        else f"✅ <b>Preview Final Siap Terbit (Gate 2) — PR #{pr_number}</b>"
    )
    lines = [
        header,
        f"• <b>Judul:</b> {html.escape(title)}",
        "• <b>Status:</b> <code>draft: false</code>",
        f"• <b>Preview Final:</b> {html.escape(preview_url)}",
        f"• <b>PR:</b> {html.escape(pr_url)}",
        f"• <b>Validasi:</b> {html.escape(format_validation_summary(validation))}",
        "",
        "Tekan <b>Terbitkan ke titikba.com</b> jika siap merge ke produksi.",
    ]
    return send_telegram_message(
        chat_id,
        "\n".join(lines),
        bot_token=bot_token,
        reply_markup=build_gate2_keyboard(pr_number),
    )


def notify_published(
    *,
    chat_id: str | int,
    pr_number: int,
    pr_url: str,
    production_url: str,
    title: str,
    images_count: int = 0,
    fast_track: bool = False,
    bot_token: str | None = None,
) -> dict[str, Any]:
    badge = " (Fast-Track)" if fast_track else ""
    lines = [
        f"🎉 <b>Artikel Resmi Terbit{badge}!</b>",
        f"• <b>Judul:</b> {html.escape(title)}",
        f"• <b>URL Live:</b> {html.escape(production_url)}",
        f"• <b>PR:</b> #{pr_number} ({html.escape(pr_url)})",
        f"• <b>Verifikasi HTTP:</b> Halaman, <code>/artikel/index.json</code>, &amp; {images_count} gambar OK",
    ]
    return send_telegram_message(chat_id, "\n".join(lines), bot_token=bot_token)


def notify_cancelled(
    *,
    chat_id: str | int,
    pr_number: int,
    pr_url: str,
    branch: str,
    bot_token: str | None = None,
) -> dict[str, Any]:
    lines = [
        f"🗑️ <b>PR #{pr_number} Dibatalkan</b>",
        f"• <b>Branch dihapus:</b> <code>{html.escape(branch or '-')}</code>",
        f"• <b>PR:</b> {html.escape(pr_url or '-')}",
    ]
    return send_telegram_message(chat_id, "\n".join(lines), bot_token=bot_token)


def notify_error(
    *,
    chat_id: str | int,
    action: str,
    error_message: str,
    run_url: str = "",
    bot_token: str | None = None,
) -> dict[str, Any]:
    short_err = str(error_message or "Terjadi error tidak dikenal.").strip()[:1500]
    lines = [
        f"⚠️ <b>Proses GitHub Actions Gagal ({html.escape(action or 'job')})</b>",
        f"<code>{html.escape(short_err)}</code>",
    ]
    if run_url:
        lines.append(f"• <b>Log Run:</b> {html.escape(run_url)}")
    return send_telegram_message(chat_id, "\n".join(lines), bot_token=bot_token)


def main() -> int:
    parser = argparse.ArgumentParser(description="Kirim notifikasi Telegram dari worker.")
    parser.add_argument("--error", action="store_true", help="Kirim notifikasi kegagalan job")
    parser.add_argument("--chat-id", required=True, help="Target Telegram chat_id")
    parser.add_argument("--action", default="titikba_job", help="Nama aksi worker")
    parser.add_argument("--message", required=True, help="Pesan error atau status")
    parser.add_argument("--run-url", default="", help="URL GitHub Actions run")
    args = parser.parse_args()

    try:
        if args.error:
            notify_error(
                chat_id=args.chat_id,
                action=args.action,
                error_message=args.message,
                run_url=args.run_url,
            )
        else:
            send_telegram_message(args.chat_id, html.escape(args.message))
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
