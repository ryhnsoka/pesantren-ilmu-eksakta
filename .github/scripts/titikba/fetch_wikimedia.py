#!/usr/bin/env python3
"""Search and download verified free-license images via the Wikimedia Commons API."""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

COMMONS_API_URL = "https://commons.wikimedia.org/w/api.php"
USER_AGENT = "TitikBaHugoPipeline/1.0 (https://titikba.com)"
ALLOWED_MIMES = {"image/jpeg", "image/png", "image/webp"}
NON_PHOTO_TITLE_RE = re.compile(
    r"\b(map|peta|logo|coat[ _]of[ _]arms|emblem|seal|flag|bendera|icon|diagram|chart|graph|scan|djvu|pdf|page[ _]?\d+|signature|stamp|locator|outline|vector|symbol|badge|banner|screenshot)\b",
    re.IGNORECASE,
)

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_PRESET_PATH = SCRIPT_DIR / "preset_titikba.json"


def load_preset(preset_path: Path | str | None = None) -> dict[str, Any]:
    """Load JSON preset if it exists, returning empty dict otherwise."""
    target = Path(preset_path) if preset_path else DEFAULT_PRESET_PATH
    if not target.exists():
        return {}
    return json.loads(target.read_text(encoding="utf-8"))


def strip_html(raw: str) -> str:
    """Remove HTML tags, unescape entities, and normalize whitespace."""
    cleaned = re.sub(r"<[^>]+>", " ", html.unescape(raw or ""))
    return re.sub(r"\s+", " ", cleaned).strip()


def is_valid_image_bytes(data: bytes) -> str | None:
    """Return image format name if bytes match JPEG/PNG/WebP/GIF magic headers."""
    if not data or len(data) < 12:
        return None
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    return None


def image_format_to_ext(fmt: str) -> str:
    """Map validated image format name to canonical file extension."""
    mapping = {
        "jpeg": ".jpg",
        "png": ".png",
        "webp": ".webp",
        "gif": ".gif",
    }
    return mapping.get(fmt.lower(), ".jpg")


def is_free_license(license_short: str) -> bool:
    """Accept only explicit Public Domain, CC0, or CC BY* short license names."""
    norm = re.sub(r"\s+", " ", (license_short or "").strip().lower())
    if not norm:
        return False
    if "public domain" in norm or norm == "pd" or norm.startswith(("pd-", "pd ")):
        return True
    if norm.startswith(("cc0", "cc-zero")):
        return True
    if norm.startswith(("cc by", "cc-by")):
        return True
    return False


def commons_api_get(params: dict[str, Any], timeout: int = 20) -> dict[str, Any]:
    """Perform a GET request against the Wikimedia Commons MediaWiki API."""
    query = urllib.parse.urlencode(params)
    req = urllib.request.Request(
        f"{COMMONS_API_URL}?{query}",
        headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def parse_page_image_record(page: dict[str, Any]) -> dict[str, Any] | None:
    """Extract normalized metadata and download URL from an API page record."""
    if "missing" in page or not page.get("imageinfo"):
        return None
    info = page["imageinfo"][0]
    mime = (info.get("mime") or "").lower()
    if mime not in ALLOWED_MIMES:
        return None
    meta = info.get("extmetadata") or {}
    license_short = strip_html((meta.get("LicenseShortName") or {}).get("value", ""))
    if not is_free_license(license_short):
        return None
    artist = strip_html((meta.get("Artist") or {}).get("value", ""))
    description = strip_html((meta.get("ImageDescription") or {}).get("value", ""))[:300]
    attribution_required = strip_html(
        (meta.get("AttributionRequired") or {}).get("value", "")
    )
    download_url = info.get("thumburl") or info.get("url") or ""
    if not download_url:
        return None
    orig_width = int(info.get("width") or 0)
    orig_height = int(info.get("height") or 0)
    return {
        "title": page.get("title", ""),
        "mime": mime,
        "width": info.get("thumbwidth") or orig_width,
        "height": info.get("thumbheight") or orig_height,
        "orig_width": orig_width,
        "orig_height": orig_height,
        "license": license_short,
        "artist": artist or "Unknown",
        "description": description,
        "attribution_required": attribution_required,
        "download_url": download_url,
        "description_url": info.get("descriptionurl", ""),
    }


def is_editorial_photo_candidate(rec: dict[str, Any]) -> bool:
    """Filter out maps, logos, scans, icons, and tiny/skinny non-editorial files."""
    title = str(rec.get("title") or "")
    if NON_PHOTO_TITLE_RE.search(title):
        return False
    w = int(rec.get("orig_width") or rec.get("width") or 0)
    h = int(rec.get("orig_height") or rec.get("height") or 0)
    if w > 0 and w < 600:
        return False
    if w > 0 and h > 0 and (w / h) < 0.75:
        return False
    return True


def search_wikimedia_images(
    query: str, limit: int = 5, width: int = 1200, *, editorial_only: bool = True
) -> list[dict[str, Any]]:
    """Search Wikimedia Commons for verified free-licensed editorial photos."""
    gsrlimit = min(max(limit * 4, 15), 40)
    payload = commons_api_get(
        {
            "action": "query",
            "generator": "search",
            "gsrnamespace": 6,
            "gsrsearch": query,
            "gsrlimit": gsrlimit,
            "prop": "imageinfo",
            "iiprop": "url|mime|size|extmetadata",
            "iiurlwidth": width,
            "format": "json",
        }
    )
    pages = (payload.get("query") or {}).get("pages") or {}
    landscape: list[dict[str, Any]] = []
    other: list[dict[str, Any]] = []
    ordered_pages = sorted(pages.values(), key=lambda p: p.get("index", 9999))
    for page in ordered_pages:
        rec = parse_page_image_record(page)
        if not rec:
            continue
        if editorial_only and not is_editorial_photo_candidate(rec):
            continue
        w = int(rec.get("orig_width") or rec.get("width") or 0)
        h = int(rec.get("orig_height") or rec.get("height") or 0)
        if w >= h:
            landscape.append(rec)
        else:
            other.append(rec)
    return (landscape + other)[:limit]


def search_wikimedia_multi(
    queries: list[str],
    *,
    limit: int = 8,
    width: int = 1200,
    exclude_titles: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Aggregate deduplicated editorial photo candidates across multiple queries."""
    seen: set[str] = {t.lower() for t in (exclude_titles or set())}
    combined: list[dict[str, Any]] = []
    for raw_q in queries:
        q = str(raw_q or "").strip()
        if not q:
            continue
        try:
            hits = search_wikimedia_images(q, limit=limit, width=width, editorial_only=True)
        except Exception:
            continue
        for rec in hits:
            key = str(rec.get("title") or "").lower()
            if not key or key in seen:
                continue
            seen.add(key)
            combined.append(rec)
            if len(combined) >= limit:
                return combined
    return combined


def download_wikimedia_image(
    file_title: str,
    dest: Path,
    *,
    width: int = 1200,
    alt: str = "",
    caption: str = "",
    preset: dict[str, Any] | None = None,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Resolve Wikimedia Commons file metadata, verify license/bytes, and save."""
    normalized_title = file_title if file_title.startswith("File:") else f"File:{file_title}"
    dest = Path(dest)
    if dest.exists() and not overwrite:
        raise FileExistsError(
            f"Berkas tujuan sudah ada ({dest}). Gunakan --overwrite jika ingin menimpa."
        )

    payload = commons_api_get(
        {
            "action": "query",
            "titles": normalized_title,
            "prop": "imageinfo",
            "iiprop": "url|mime|size|extmetadata",
            "iiurlwidth": width,
            "format": "json",
        }
    )
    pages = (payload.get("query") or {}).get("pages") or {}
    if not pages:
        raise RuntimeError(f"Berkas tidak ditemukan di Wikimedia Commons: {normalized_title}")

    page = next(iter(pages.values()))
    if "missing" in page or not page.get("imageinfo"):
        raise RuntimeError(f"Berkas tidak ditemukan di Wikimedia Commons: {normalized_title}")

    info = page["imageinfo"][0]
    meta = info.get("extmetadata") or {}
    license_short = strip_html((meta.get("LicenseShortName") or {}).get("value", ""))
    if not is_free_license(license_short):
        raise RuntimeError(
            f"Lisensi '{license_short or 'tidak diketahui'}' ditolak (bukan Public Domain / CC0 / CC BY)."
        )

    download_url = info.get("thumburl") or info.get("url") or ""
    if not download_url:
        raise RuntimeError("URL unduhan tidak tersedia dari API.")

    req = urllib.request.Request(
        download_url,
        headers={"User-Agent": USER_AGENT, "Accept": "image/*,*/*;q=0.8"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            content_type = (resp.headers.get("Content-Type") or "").lower()
            data = resp.read()
    except urllib.error.HTTPError as exc:
        raise RuntimeError(
            f"Gagal mengunduh ({exc.code} {exc.reason}) dari {download_url}"
        ) from exc

    if not content_type.startswith("image/"):
        raise RuntimeError(
            f"Respons bukan gambar (Content-Type: {content_type!r}). Berkas tidak disimpan."
        )

    fmt = is_valid_image_bytes(data)
    if not fmt:
        raise RuntimeError(
            "Magic bytes gambar tidak valid (kemungkinan HTML/korup). Berkas tidak disimpan."
        )

    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data)

    active_preset = preset if preset is not None else load_preset()
    public_prefix = (active_preset.get("public_media_prefix") or "/images/uploads").rstrip("/")
    canonical_title = page.get("title") or normalized_title
    alt_text = re.sub(r"[\r\n\]]+", " ", (alt or canonical_title.removeprefix("File:"))).strip()
    caption_prefix = re.sub(r"[\r\n]+", " ", (caption or alt_text)).replace('"', "'").strip()
    public_path = f"{public_prefix}/{dest.name}"
    markdown = (
        f'![{alt_text}]({public_path} '
        f'"{caption_prefix} (Foto: Wikimedia Commons, {license_short})")'
    )

    return {
        "saved_path": str(dest),
        "public_path": public_path,
        "format": fmt,
        "bytes": len(data),
        "title": canonical_title,
        "license": license_short,
        "artist": strip_html((meta.get("Artist") or {}).get("value", "")) or "Unknown",
        "description_url": info.get("descriptionurl", ""),
        "markdown": markdown,
    }


def cmd_search(args: argparse.Namespace) -> int:
    results = search_wikimedia_images(args.query, limit=args.limit, width=args.width)
    if args.json:
        print(
            json.dumps(
                {"query": args.query, "count": len(results), "results": results},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0 if results else 1

    if not results:
        print(
            f"Tidak ditemukan gambar berlisensi bebas untuk query: {args.query}",
            file=sys.stderr,
        )
        return 1

    for idx, item in enumerate(results, start=1):
        print(f"[{idx}] {item['title']}")
        print(f"    Lisensi : {item['license']} | Pembuat: {item['artist']}")
        print(f"    Ukuran  : {item['width']}x{item['height']} ({item['mime']})")
        print(f"    Unduh   : {item['download_url']}")
        print(f"    Sumber  : {item['description_url']}")
    return 0


def cmd_download(args: argparse.Namespace) -> int:
    preset = load_preset(Path(args.preset))
    out = download_wikimedia_image(
        args.file,
        Path(args.dest),
        width=args.width,
        alt=args.alt,
        caption=args.caption,
        preset=preset,
        overwrite=args.overwrite,
    )
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(f"OK: Tersimpan di {out['saved_path']} ({out['format'].upper()}, {out['bytes']} bytes)")
        print(f"Lisensi : {out['license']} | Sumber: {out['description_url']}")
        print(f"Markdown: {out['markdown']}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Cari dan unduh gambar berlisensi bebas via Wikimedia Commons API."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_search = sub.add_parser("search", help="Cari berkas gambar di Wikimedia Commons")
    p_search.add_argument("query", help="Kata kunci pencarian")
    p_search.add_argument("--limit", type=int, default=5, help="Jumlah maksimum hasil")
    p_search.add_argument("--width", type=int, default=1200, help="Lebar thumbnail target (px)")
    p_search.add_argument("--json", action="store_true", help="Keluarkan output JSON")
    p_search.set_defaults(func=cmd_search)

    p_dl = sub.add_parser("download", help="Unduh dan verifikasi gambar dari Wikimedia Commons")
    p_dl.add_argument("--file", required=True, help='Nama berkas Commons, mis. "File:Projectile_motion.svg"')
    p_dl.add_argument("--dest", required=True, help="Path tujuan penyimpanan berkas lokal")
    p_dl.add_argument("--width", type=int, default=1200, help="Lebar rasterisasi/unduhan target (px)")
    p_dl.add_argument("--alt", default="", help="Teks alt untuk snippet Markdown")
    p_dl.add_argument("--caption", default="", help="Teks caption untuk snippet Markdown")
    p_dl.add_argument("--preset", default=str(DEFAULT_PRESET_PATH), help="Path file preset JSON")
    p_dl.add_argument("--overwrite", action="store_true", help="Timpa berkas tujuan jika sudah ada")
    p_dl.add_argument("--json", action="store_true", help="Keluarkan output JSON")
    p_dl.set_defaults(func=cmd_download)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except (urllib.error.URLError, RuntimeError, FileExistsError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
