#!/usr/bin/env python3
"""Unified CLI orchestrator for TitikBa GitHub Actions Telegram worker jobs."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from fetch_wikimedia import (  # noqa: E402
    download_wikimedia_image,
    image_format_to_ext,
    load_preset,
    search_wikimedia_images,
    search_wikimedia_multi,
)
from format_article import (  # noqa: E402
    date_prefix_from_iso,
    format_new_article,
    normalize_wib_date,
    render_article_markdown,
    revise_existing_article,
    select_best_wikimedia_image,
)
from notify_telegram import (  # noqa: E402
    notify_cancelled,
    notify_error,
    notify_gate1_ready,
    notify_gate2_ready,
    notify_published,
)
from ship_article import (  # noqa: E402
    cancel_pr,
    checkout_pr_branch,
    fast_track_article,
    finalize_pr,
    find_pr_article,
    preview_article,
    publish_pr,
    revise_pr,
)
from telegram_media import (  # noqa: E402
    download_and_extract_document,
    download_and_validate_image,
)
from validate_article import DEFAULT_PRESET_PATH, parse_front_matter  # noqa: E402

VALID_ACTIONS = {
    "create_draft",
    "revise_draft",
    "edit_caption",
    "finalize_pr",
    "publish_pr",
    "cancel_pr",
}
VALID_IMAGE_POLICIES = {"uploaded", "wikimedia", "none"}
VALID_MODES = {"draft-preview", "fast-track"}


def parse_and_validate_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a titikba_job repository_dispatch client_payload."""
    if not isinstance(raw, dict):
        raise ValueError("Payload job harus berupa JSON object.")

    action = str(raw.get("action") or "").strip()
    if action not in VALID_ACTIONS:
        raise ValueError(f"Aksi job tidak dikenal: {action!r}")

    chat_id = str(raw.get("chat_id") or "").strip()
    if not chat_id:
        raise ValueError("Field 'chat_id' wajib ada pada payload.")

    payload: dict[str, Any] = {
        "action": action,
        "chat_id": chat_id,
        "message_id": raw.get("message_id"),
        "text": str(raw.get("text") or "").strip(),
        "doc_file_id": str(raw.get("doc_file_id") or "").strip(),
        "doc_file_name": str(raw.get("doc_file_name") or "").strip(),
        "photo_file_id": str(raw.get("photo_file_id") or "").strip(),
        "author": str(raw.get("author") or "").strip(),
        "categories": [
            str(c).strip() for c in (raw.get("categories") or []) if str(c).strip()
        ],
        "image_policy": str(raw.get("image_policy") or "none").strip() or "none",
        "mode": str(raw.get("mode") or "draft-preview").strip() or "draft-preview",
        "date": str(raw.get("date") or "").strip(),
        "revision_notes": str(raw.get("revision_notes") or "").strip(),
        "caption_text": str(raw.get("caption_text") or "").strip(),
    }

    if raw.get("pr_number") is not None and str(raw.get("pr_number")).strip() != "":
        try:
            pr_num = int(raw["pr_number"])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"pr_number tidak valid: {raw.get('pr_number')!r}") from exc
        if pr_num <= 0:
            raise ValueError("pr_number harus bilangan bulat positif.")
        payload["pr_number"] = pr_num
    else:
        payload["pr_number"] = None

    if action == "create_draft":
        if not payload["text"] and not payload["doc_file_id"]:
            raise ValueError("create_draft memerlukan 'text' atau 'doc_file_id'.")
        if not payload["categories"]:
            raise ValueError("create_draft memerlukan minimal 1 kategori.")
        if not payload["author"]:
            raise ValueError("create_draft memerlukan 'author'.")
        if payload["image_policy"] not in VALID_IMAGE_POLICIES:
            raise ValueError(f"image_policy tidak valid: {payload['image_policy']!r}")
        if payload["mode"] not in VALID_MODES:
            raise ValueError(f"mode tidak valid: {payload['mode']!r}")

    if action in {"revise_draft", "edit_caption", "finalize_pr", "publish_pr", "cancel_pr"}:
        if not payload["pr_number"]:
            raise ValueError(f"Aksi '{action}' memerlukan 'pr_number' yang valid.")

    if action == "revise_draft":
        if (
            not payload["revision_notes"]
            and not payload["doc_file_id"]
            and not payload["photo_file_id"]
        ):
            raise ValueError(
                "revise_draft memerlukan 'revision_notes', 'doc_file_id', atau 'photo_file_id'."
            )

    if action == "edit_caption":
        if not payload["caption_text"]:
            raise ValueError("edit_caption memerlukan 'caption_text'.")

    return payload


def _choose_unique_article_path(content_dir: Path, date_prefix: str, slug: str) -> Path:
    candidate = content_dir / f"{date_prefix}-{slug}.md"
    if not candidate.exists():
        return candidate
    idx = 2
    while True:
        alt = content_dir / f"{date_prefix}-{slug}-{idx}.md"
        if not alt.exists():
            return alt
        idx += 1


def _resolve_source_text(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    if payload["doc_file_id"]:
        doc = download_and_extract_document(
            payload["doc_file_id"],
            fallback_name=payload["doc_file_name"],
        )
        parts.append(doc["text"])
    if payload["text"]:
        parts.append(payload["text"])
    combined = "\n\n".join(p for p in parts if p.strip()).strip()
    if not combined:
        raise ValueError("Naskah sumber kosong setelah ekstraksi.")
    return combined


LEADING_IMAGE_RE = re.compile(
    r'^\s*!\[[^\]]*\]\([^)\s]+(?:\s+"[^"]*")?\)\s*(?:\n+|$)'
)


def build_image_markdown(image_public_path: str, alt: str, caption: str = "") -> str:
    """Build a valid Hugo Markdown image line with sanitized alt and optional caption."""
    safe_alt = re.sub(r"[\r\n\[\]]+", " ", str(alt or "")).strip() or "Ilustrasi artikel"
    safe_caption = re.sub(r"[\r\n]+", " ", str(caption or "")).replace('"', "'").strip()
    if safe_caption:
        return f'![{safe_alt}]({image_public_path} "{safe_caption}")'
    return f"![{safe_alt}]({image_public_path})"


def ensure_hero_image_markdown(
    body_markdown: str,
    image_public_path: str,
    image_markdown_line: str,
    *,
    replace_leading: bool = False,
) -> str:
    """Ensure hero image Markdown appears at the top of article body (replacing leading image if requested)."""
    body = body_markdown.replace("\r\n", "\n").strip()
    if not image_public_path or not image_markdown_line:
        return body

    if replace_leading:
        if LEADING_IMAGE_RE.match(body):
            remainder = LEADING_IMAGE_RE.sub("", body, count=1).lstrip()
            return f"{image_markdown_line}\n\n{remainder}" if remainder else image_markdown_line
        if image_public_path in body:
            return body
        return f"{image_markdown_line}\n\n{body}" if body else image_markdown_line

    if image_public_path in body:
        return body
    return f"{image_markdown_line}\n\n{body}" if body else image_markdown_line


def _pick_and_download_wikimedia(
    *,
    queries: list[str],
    article_title: str,
    article_summary: str,
    fallback_alt: str,
    fallback_caption: str,
    media_dir: Path,
    public_prefix: str,
    dest_stem: str,
    preset: dict[str, Any],
    revision_notes: str = "",
    exclude_titles: set[str] | None = None,
) -> tuple[dict[str, Any] | None, str]:
    """Search multiple Wikimedia queries, let Gemini pick the best photo + caption, and download."""
    clean_queries = [str(q).strip() for q in queries if str(q or "").strip()]
    if not clean_queries:
        return None, "Kata kunci pencarian gambar Wikimedia kosong."

    try:
        candidates = search_wikimedia_multi(
            clean_queries, limit=8, exclude_titles=exclude_titles
        )
        if not candidates:
            return (
                None,
                f"Tidak ditemukan foto editorial Wikimedia Commons untuk '{', '.join(clean_queries)}'.",
            )

        pick = select_best_wikimedia_image(
            article_title=article_title,
            article_summary=article_summary,
            candidates=candidates,
            revision_notes=revision_notes,
        )
        selected_idx = int(pick.get("selected_index", 0))
        if selected_idx < 0 or selected_idx >= len(candidates):
            return (
                None,
                "Tidak ada kandidat foto Wikimedia yang cukup relevan dengan artikel.",
            )

        chosen = candidates[selected_idx]
        alt_text = pick.get("alt") or fallback_alt or article_title
        caption_text = pick.get("caption") or fallback_caption or alt_text
        ext = ".png" if "png" in chosen["mime"] else ".jpg"
        dl = download_wikimedia_image(
            chosen["title"],
            media_dir / f"{dest_stem}{ext}",
            alt=alt_text,
            caption=caption_text,
            preset=preset,
            overwrite=True,
        )
        actual_ext = image_format_to_ext(dl["format"])
        saved = Path(dl["saved_path"])
        if saved.suffix.lower() != actual_ext:
            old_public = dl["public_path"]
            renamed = saved.with_suffix(actual_ext)
            saved.replace(renamed)
            dl["saved_path"] = str(renamed)
            dl["public_path"] = f"{public_prefix}/{renamed.name}"
            dl["markdown"] = dl["markdown"].replace(old_public, dl["public_path"])
        return dl, ""
    except Exception as exc:
        return None, f"Pengunduhan Wikimedia dilewati ({exc})."


def _handle_create_draft(
    repo: Path, payload: dict[str, Any], preset: dict[str, Any], timeout: int
) -> dict[str, Any]:
    source_text = _resolve_source_text(payload)
    formatted = format_new_article(
        source_text=source_text,
        author=payload["author"],
        categories=payload["categories"],
        image_policy=payload["image_policy"],
    )

    date_iso = normalize_wib_date(payload["date"])
    date_prefix = date_prefix_from_iso(date_iso)
    slug = formatted["slug"]
    editorial_notes = list(formatted.get("editorial_notes") or [])

    content_dir = repo / (preset.get("content_dir") or "content/artikel")
    media_dir = repo / (preset.get("media_dir") or "static/images/uploads")
    public_prefix = (preset.get("public_media_prefix") or "/images/uploads").rstrip("/")

    image_public_path = ""
    image_attribution = ""
    hero_image_md = ""
    policy = payload["image_policy"]

    if policy == "uploaded":
        if not payload["photo_file_id"]:
            editorial_notes.append(
                "Kebijakan gambar 'uploaded' dipilih namun tidak ada foto terlampir; dilanjutkan tanpa gambar."
            )
        else:
            img_info = download_and_validate_image(
                payload["photo_file_id"], media_dir, slug
            )
            image_public_path = f"{public_prefix}/{img_info['filename']}"
            image_attribution = f"Foto kiriman admin (`{image_public_path}`)"
            hero_image_md = build_image_markdown(
                image_public_path,
                alt=formatted.get("image_alt") or formatted["title"],
                caption=formatted.get("image_caption") or formatted.get("image_alt") or formatted["title"],
            )
    elif policy == "wikimedia":
        queries = list(formatted.get("wikimedia_queries") or [])
        if not queries:
            queries = [formatted.get("wikimedia_query") or formatted["title"]]
        dl, note = _pick_and_download_wikimedia(
            queries=queries,
            article_title=formatted["title"],
            article_summary=formatted.get("summary") or formatted["title"],
            fallback_alt=formatted.get("image_alt") or formatted["title"],
            fallback_caption=formatted.get("image_caption") or formatted.get("image_alt") or formatted["title"],
            media_dir=media_dir,
            public_prefix=public_prefix,
            dest_stem=slug,
            preset=preset,
        )
        if dl:
            image_public_path = dl["public_path"]
            image_attribution = (
                f"Wikimedia Commons `{dl['title']}` — {dl['license']} "
                f"(Pembuat: {dl['artist']}, {dl['description_url']})"
            )
            hero_image_md = dl["markdown"]
        if note:
            editorial_notes.append(note)

    article_path = _choose_unique_article_path(content_dir, date_prefix, slug)
    article_path.parent.mkdir(parents=True, exist_ok=True)

    body_markdown = ensure_hero_image_markdown(
        formatted["body_markdown"],
        image_public_path,
        hero_image_md,
        replace_leading=False,
    )

    is_fast_track = payload["mode"] == "fast-track"
    md_content = render_article_markdown(
        title=formatted["title"],
        author=payload["author"],
        date_iso=date_iso,
        categories=payload["categories"],
        draft=not is_fast_track,
        body_markdown=body_markdown,
        image_path=image_public_path,
    )
    article_path.write_text(md_content, encoding="utf-8")

    pr_body_lines = [
        f"Artikel disiapkan otomatis via **TitikBa Telegram Publisher** (`{payload['mode']}`).",
        "",
        f"- **Berkas:** `{article_path.relative_to(repo).as_posix()}`",
        f"- **Penulis:** {payload['author']}",
        f"- **Kategori:** {', '.join(payload['categories'])}",
        f"- **Gambar:** {image_attribution or 'Tanpa gambar'}",
    ]
    if formatted.get("summary"):
        pr_body_lines.extend(["", f"**Ringkasan:** {formatted['summary']}"])
    if editorial_notes:
        pr_body_lines.append("")
        pr_body_lines.append("**Catatan Editor:**")
        for note in editorial_notes:
            pr_body_lines.append(f"- {note}")
    pr_body = "\n".join(pr_body_lines)

    if is_fast_track:
        result = fast_track_article(
            repo,
            article_path,
            preset,
            allow_push=True,
            confirm_publish=True,
            pr_body=pr_body,
            timeout=timeout,
        )
        notify_published(
            chat_id=payload["chat_id"],
            pr_number=result["pr_number"],
            pr_url=result["pr_url"],
            production_url=result["production_url"],
            title=result["title"],
            images_count=len(result.get("images_checked") or []),
            fast_track=True,
        )
        return result

    result = preview_article(
        repo,
        article_path,
        preset,
        allow_push=True,
        pr_body=pr_body,
        timeout=timeout,
    )
    notify_gate1_ready(
        chat_id=payload["chat_id"],
        pr_number=result["pr_number"],
        pr_url=result["pr_url"],
        preview_url=result["preview_url"],
        title=result["title"],
        validation=result.get("validation"),
        summary=formatted.get("summary", ""),
        editorial_notes=editorial_notes,
        is_revision=False,
    )
    return result


def _handle_revise_draft(
    repo: Path, payload: dict[str, Any], preset: dict[str, Any], timeout: int
) -> dict[str, Any]:
    pr_number = int(payload["pr_number"])
    pr_info = find_pr_article(
        preset["repo_slug"],
        pr_number,
        content_dir=preset.get("content_dir", "content/artikel"),
    )
    checkout_pr_branch(repo, pr_info["branch"])

    article_path = (repo / pr_info["article_relpath"]).resolve()
    raw_existing = article_path.read_text(encoding="utf-8")
    meta, existing_body = parse_front_matter(raw_existing)

    existing_title = str(meta.get("title") or article_path.stem)
    existing_author = str(meta.get("author") or "Redaksi")
    existing_date = str(meta.get("date") or normalize_wib_date())
    existing_cats = list(meta.get("categories") or [])
    existing_draft = bool(meta.get("draft", True))
    image_public_path = str(meta.get("image") or "").strip()

    if payload["photo_file_id"]:
        media_dir = repo / (preset.get("media_dir") or "static/images/uploads")
        public_prefix = (preset.get("public_media_prefix") or "/images/uploads").rstrip("/")
        slug_base = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", article_path.stem)
        img_info = download_and_validate_image(
            payload["photo_file_id"], media_dir, slug_base
        )
        image_public_path = f"{public_prefix}/{img_info['filename']}"

    notes_parts: list[str] = []
    if payload["revision_notes"]:
        notes_parts.append(payload["revision_notes"])
    if payload["doc_file_id"]:
        doc = download_and_extract_document(
            payload["doc_file_id"],
            fallback_name=payload["doc_file_name"],
        )
        notes_parts.append(doc["text"])
    combined_notes = "\n\n".join(notes_parts).strip()

    new_title = existing_title
    new_body = existing_body
    summary = "Gambar artikel diperbarui."
    editorial_notes: list[str] = []
    wm_queries: list[str] = []
    wm_alt = existing_title
    wm_caption = ""

    if combined_notes:
        revised = revise_existing_article(
            existing_title=existing_title,
            existing_body=existing_body,
            revision_notes=combined_notes,
        )
        new_title = revised["title"]
        new_body = revised["body_markdown"]
        summary = revised.get("summary", "")
        editorial_notes = list(revised.get("editorial_notes") or [])
        wm_queries = list(revised.get("wikimedia_queries") or [])
        if not wm_queries and revised.get("wikimedia_query"):
            wm_queries = [str(revised["wikimedia_query"]).strip()]
        wm_alt = str(revised.get("image_alt") or new_title).strip()
        wm_caption = str(revised.get("image_caption") or "").strip()

    remove_image_requested = bool(
        combined_notes
        and re.search(r"\b(hapus|hilangkan|tanpa|buang)\s+(semua\s+)?(foto|gambar)\b", combined_notes, re.IGNORECASE)
    )

    if payload["photo_file_id"] and image_public_path:
        hero_image_md = build_image_markdown(
            image_public_path, alt=wm_alt or new_title, caption=wm_caption or wm_alt or new_title
        )
        new_body = ensure_hero_image_markdown(
            new_body, image_public_path, hero_image_md, replace_leading=True
        )
    elif wm_queries and not remove_image_requested:
        media_dir = repo / (preset.get("media_dir") or "static/images/uploads")
        public_prefix = (preset.get("public_media_prefix") or "/images/uploads").rstrip("/")
        slug_base = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", article_path.stem)
        dl, note = _pick_and_download_wikimedia(
            queries=wm_queries,
            article_title=new_title,
            article_summary=summary or new_title,
            fallback_alt=wm_alt or new_title,
            fallback_caption=wm_caption or wm_alt or new_title,
            media_dir=media_dir,
            public_prefix=public_prefix,
            dest_stem=f"{slug_base}-rev",
            preset=preset,
            revision_notes=combined_notes,
        )
        if dl:
            image_public_path = dl["public_path"]
            new_body = ensure_hero_image_markdown(
                new_body, image_public_path, dl["markdown"], replace_leading=True
            )
            editorial_notes.append(
                f"Gambar diganti via Wikimedia Commons (`{dl['title']}` — {dl['license']})."
            )
        elif note:
            editorial_notes.append(note + " Gambar lama dipertahankan.")

    if remove_image_requested and not payload["photo_file_id"]:
        image_public_path = ""
    elif image_public_path:
        fallback_hero_md = build_image_markdown(
            image_public_path, alt=wm_alt or new_title, caption=new_title
        )
        new_body = ensure_hero_image_markdown(
            new_body, image_public_path, fallback_hero_md, replace_leading=False
        )

    updated_md = render_article_markdown(
        title=new_title,
        author=existing_author,
        date_iso=existing_date,
        categories=existing_cats,
        draft=existing_draft,
        body_markdown=new_body,
        image_path=image_public_path,
    )
    article_path.write_text(updated_md, encoding="utf-8")

    result = revise_pr(
        repo,
        article_path,
        preset,
        pr_number=pr_number,
        pr_url=pr_info["url"],
        allow_push=True,
        timeout=timeout,
    )

    if result.get("draft", True):
        notify_gate1_ready(
            chat_id=payload["chat_id"],
            pr_number=pr_number,
            pr_url=pr_info["url"],
            preview_url=result["preview_url"],
            title=result["title"],
            validation=result.get("validation"),
            summary=summary,
            editorial_notes=editorial_notes,
            is_revision=True,
        )
    else:
        notify_gate2_ready(
            chat_id=payload["chat_id"],
            pr_number=pr_number,
            pr_url=pr_info["url"],
            preview_url=result["preview_url"],
            title=result["title"],
            validation=result.get("validation"),
            is_revision=True,
        )
    return result


ANY_IMAGE_MD_RE = re.compile(
    r'!\[(?P<alt>[^\]]*)\]\((?P<url>[^)\s]+)(?:\s+"[^"]*")?\)'
)


def update_first_image_caption(
    body_markdown: str, new_caption: str, fallback_image_path: str = "", fallback_alt: str = ""
) -> str:
    """Update only the caption of the first Markdown image verbatim without invoking AI."""
    raw_cap = str(new_caption or "").strip()
    clear_caption = raw_cap == "-"
    safe_cap = "" if clear_caption else re.sub(r"[\r\n]+", " ", raw_cap).replace('"', "'").strip()

    match = ANY_IMAGE_MD_RE.search(body_markdown)
    if match:
        alt = match.group("alt").strip() or fallback_alt or "Ilustrasi artikel"
        url = match.group("url").strip()
        replacement = f'![{alt}]({url} "{safe_cap}")' if safe_cap else f"![{alt}]({url})"
        return body_markdown[:match.start()] + replacement + body_markdown[match.end():]

    if fallback_image_path:
        hero = build_image_markdown(fallback_image_path, alt=fallback_alt or "Ilustrasi artikel", caption=safe_cap)
        return ensure_hero_image_markdown(body_markdown, fallback_image_path, hero, replace_leading=False)

    raise RuntimeError("Artikel pada PR ini belum memiliki gambar untuk diubah caption-nya.")


def _handle_edit_caption(
    repo: Path, payload: dict[str, Any], preset: dict[str, Any], timeout: int
) -> dict[str, Any]:
    pr_number = int(payload["pr_number"])
    pr_info = find_pr_article(
        preset["repo_slug"],
        pr_number,
        content_dir=preset.get("content_dir", "content/artikel"),
    )
    checkout_pr_branch(repo, pr_info["branch"])

    article_path = (repo / pr_info["article_relpath"]).resolve()
    raw_existing = article_path.read_text(encoding="utf-8")
    meta, existing_body = parse_front_matter(raw_existing)

    existing_title = str(meta.get("title") or article_path.stem)
    existing_author = str(meta.get("author") or "Redaksi")
    existing_date = str(meta.get("date") or normalize_wib_date())
    existing_cats = list(meta.get("categories") or [])
    existing_draft = bool(meta.get("draft", True))
    image_public_path = str(meta.get("image") or "").strip()

    new_body = update_first_image_caption(
        existing_body,
        payload["caption_text"],
        fallback_image_path=image_public_path,
        fallback_alt=existing_title,
    )

    updated_md = render_article_markdown(
        title=existing_title,
        author=existing_author,
        date_iso=existing_date,
        categories=existing_cats,
        draft=existing_draft,
        body_markdown=new_body,
        image_path=image_public_path,
    )
    article_path.write_text(updated_md, encoding="utf-8")

    result = revise_pr(
        repo,
        article_path,
        preset,
        pr_number=pr_number,
        pr_url=pr_info["url"],
        allow_push=True,
        timeout=timeout,
    )

    cap_summary = (
        "Caption gambar dikosongkan."
        if payload["caption_text"].strip() == "-"
        else f"Caption gambar diperbarui: {payload['caption_text'].strip()}"
    )
    if result.get("draft", True):
        notify_gate1_ready(
            chat_id=payload["chat_id"],
            pr_number=pr_number,
            pr_url=pr_info["url"],
            preview_url=result["preview_url"],
            title=result["title"],
            validation=result.get("validation"),
            summary=cap_summary,
            is_revision=True,
        )
    else:
        notify_gate2_ready(
            chat_id=payload["chat_id"],
            pr_number=pr_number,
            pr_url=pr_info["url"],
            preview_url=result["preview_url"],
            title=result["title"],
            validation=result.get("validation"),
            is_revision=True,
        )
    return result


def _handle_finalize_pr(
    repo: Path, payload: dict[str, Any], preset: dict[str, Any], timeout: int
) -> dict[str, Any]:
    pr_number = int(payload["pr_number"])
    pr_info = find_pr_article(
        preset["repo_slug"],
        pr_number,
        content_dir=preset.get("content_dir", "content/artikel"),
    )
    checkout_pr_branch(repo, pr_info["branch"])
    result = finalize_pr(
        repo,
        pr_info["article_relpath"],
        preset,
        allow_push=True,
        timeout=timeout,
    )
    notify_gate2_ready(
        chat_id=payload["chat_id"],
        pr_number=result["pr_number"],
        pr_url=result["pr_url"],
        preview_url=result["preview_url"],
        title=result["title"],
        validation=result.get("validation"),
        is_revision=False,
    )
    return result


def _handle_publish_pr(
    repo: Path, payload: dict[str, Any], preset: dict[str, Any], timeout: int
) -> dict[str, Any]:
    pr_number = int(payload["pr_number"])
    pr_info = find_pr_article(
        preset["repo_slug"],
        pr_number,
        content_dir=preset.get("content_dir", "content/artikel"),
    )
    checkout_pr_branch(repo, pr_info["branch"])
    result = publish_pr(
        repo,
        pr_info["article_relpath"],
        preset,
        pr_number=pr_number,
        confirm_publish=True,
        timeout=timeout,
    )
    notify_published(
        chat_id=payload["chat_id"],
        pr_number=result["pr_number"],
        pr_url=result["pr_url"],
        production_url=result["production_url"],
        title=result["title"],
        images_count=len(result.get("images_checked") or []),
        fast_track=False,
    )
    return result


def _handle_cancel_pr(
    payload: dict[str, Any], preset: dict[str, Any]
) -> dict[str, Any]:
    pr_number = int(payload["pr_number"])
    result = cancel_pr(preset, pr_number=pr_number)
    notify_cancelled(
        chat_id=payload["chat_id"],
        pr_number=result["pr_number"],
        pr_url=result["pr_url"],
        branch=result["branch"],
    )
    return result


def execute_job(
    raw_payload: dict[str, Any],
    *,
    repo: Path,
    preset: dict[str, Any],
    timeout: int = 180,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Validate payload and route to the requested editorial worker action."""
    payload = parse_and_validate_payload(raw_payload)
    action = payload["action"]

    if dry_run:
        return {
            "status": "dry_run_ok",
            "action": action,
            "chat_id": payload["chat_id"],
            "mode": payload["mode"],
            "pr_number": payload["pr_number"],
            "repo": str(repo.resolve()),
        }

    if action == "create_draft":
        return _handle_create_draft(repo, payload, preset, timeout)
    if action == "revise_draft":
        return _handle_revise_draft(repo, payload, preset, timeout)
    if action == "edit_caption":
        return _handle_edit_caption(repo, payload, preset, timeout)
    if action == "finalize_pr":
        return _handle_finalize_pr(repo, payload, preset, timeout)
    if action == "publish_pr":
        return _handle_publish_pr(repo, payload, preset, timeout)
    if action == "cancel_pr":
        return _handle_cancel_pr(payload, preset)
    raise ValueError(f"Aksi tidak didukung: {action}")


def _load_payload_from_args(args: argparse.Namespace) -> dict[str, Any]:
    if args.payload_file:
        text = Path(args.payload_file).read_text(encoding="utf-8")
    elif args.payload_env:
        text = os.environ.get(args.payload_env, "")
    elif args.payload_json:
        text = args.payload_json
    else:
        raise ValueError("Berikan --payload-file, --payload-env, atau --payload-json.")
    if not text.strip():
        raise ValueError("Payload JSON kosong.")
    return json.loads(text)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Unified TitikBa Telegram GitHub Actions job orchestrator."
    )
    parser.add_argument("--repo", default=".", help="Path root repositori target")
    parser.add_argument("--preset", default=str(DEFAULT_PRESET_PATH), help="Path file preset JSON")
    parser.add_argument("--payload-file", default="", help="Path file JSON client_payload")
    parser.add_argument("--payload-env", default="", help="Nama environment variable berisi JSON")
    parser.add_argument("--payload-json", default="", help="String JSON langsung")
    parser.add_argument("--timeout", type=int, default=180, help="Batas tunggu Netlify (detik)")
    parser.add_argument("--dry-run", action="store_true", help="Validasi & routing tanpa eksekusi eksternal")
    parser.add_argument(
        "--notified-flag",
        default="",
        help="Path file marker jika notifikasi error sudah dikirim ke Telegram",
    )
    args = parser.parse_args()

    raw_payload: dict[str, Any] = {}
    try:
        raw_payload = _load_payload_from_args(args)
        preset = load_preset(Path(args.preset))
        result = execute_job(
            raw_payload,
            repo=Path(args.repo).resolve(),
            preset=preset,
            timeout=args.timeout,
            dry_run=args.dry_run,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        chat_id = str(raw_payload.get("chat_id") or "").strip() if isinstance(raw_payload, dict) else ""
        action = str(raw_payload.get("action") or "titikba_job").strip() if isinstance(raw_payload, dict) else "titikba_job"
        if chat_id and not args.dry_run:
            try:
                notify_error(
                    chat_id=chat_id,
                    action=action,
                    error_message=str(exc),
                    run_url=os.environ.get("GITHUB_RUN_URL", ""),
                )
                if args.notified_flag:
                    Path(args.notified_flag).write_text("1", encoding="utf-8")
            except Exception as notify_exc:
                print(f"WARN: gagal mengirim notifikasi error Telegram: {notify_exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
