#!/usr/bin/env python3
"""Validate Hugo article front matter, media assets, KaTeX/shortcodes, and dual builds."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from fetch_wikimedia import is_valid_image_bytes, load_preset  # noqa: E402

DEFAULT_PRESET_PATH = SCRIPT_DIR / "preset_titikba.json"

FILENAME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-[a-z0-9-]+\.md$")
DATE_OFFSET_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2}(\.\d+)?)?[+-]\d{2}:\d{2}$"
)
IMAGE_MD_RE = re.compile(r'!\[([^\]]*)\]\(([^)\s]+)(?:\s+"([^"]*)")?\)')
QURAN_OPEN_RE = re.compile(r"\{\{<\s*quran\s*>\}\}")
QURAN_CLOSE_RE = re.compile(r"\{\{<\s*/quran\s*>\}\}")
PLACEHOLDER_RE = re.compile(r"\b(TODO|FIXME|TBD|PLACEHOLDER)\b|(?i:\bINSERT IMAGE\b)")


def _unquote_yaml_scalar(val: str) -> str:
    """Strip matching surrounding single/double YAML quotes and unescape."""
    val = val.strip()
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        return val[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return val


def parse_front_matter(text: str) -> tuple[dict[str, Any], str]:
    """Parse YAML front matter delimited by --- lines into (meta, body)."""
    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        raise ValueError("Front matter YAML (pembuka '---') tidak ditemukan.")
    end_idx = normalized.find("\n---\n", 4)
    if end_idx == -1:
        if normalized.endswith("\n---"):
            end_idx = len(normalized) - 4
            body = ""
        else:
            raise ValueError("Penutup front matter YAML ('---') tidak ditemukan.")
    else:
        body = normalized[end_idx + 5 :]

    raw_yaml = normalized[4:end_idx]
    meta: dict[str, Any] = {}
    current_key: str | None = None
    in_list = False

    for line in raw_yaml.split("\n"):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line.lstrip().startswith("- ") and current_key is not None and in_list:
            item = _unquote_yaml_scalar(line.lstrip()[2:])
            meta[current_key].append(item)
            continue
        if line[0].isspace() and current_key is not None and not in_list:
            existing = str(meta.get(current_key, ""))
            combined = f"{existing} {stripped}".strip()
            meta[current_key] = _unquote_yaml_scalar(combined)
            continue
        match = re.match(r"^([A-Za-z0-9_-]+)\s*:\s*(.*)$", line)
        if not match:
            continue
        key, raw_val = match.group(1), match.group(2).strip()
        current_key = key
        if raw_val == "":
            meta[key] = []
            in_list = True
        elif raw_val.startswith("[") and raw_val.endswith("]"):
            inner = raw_val[1:-1].strip()
            meta[key] = (
                [_unquote_yaml_scalar(x) for x in inner.split(",") if x.strip()]
                if inner
                else []
            )
            in_list = False
        elif raw_val.lower() in {"true", "false"}:
            meta[key] = raw_val.lower() == "true"
            in_list = False
        else:
            meta[key] = _unquote_yaml_scalar(raw_val)
            in_list = False

    return meta, body


def load_cms_categories(repo: Path, preset: dict[str, Any]) -> list[str]:
    """Read allowed categories from Decap CMS config if present, else preset."""
    cms_rel = preset.get("cms_config_path") or "static/admin/config.yml"
    cms_path = repo / cms_rel
    fallback = list(preset.get("allowed_categories") or [])
    if not cms_path.exists():
        return fallback
    text = cms_path.read_text(encoding="utf-8")
    for line in text.splitlines():
        if 'name: "categories"' in line or "name: 'categories'" in line:
            opt_match = re.search(r"options:\s*\[([^\]]+)\]", line)
            if opt_match:
                cats = [
                    _unquote_yaml_scalar(x)
                    for x in opt_match.group(1).split(",")
                    if x.strip()
                ]
                if cats:
                    return cats
    return fallback


def extract_markdown_images(body: str) -> list[tuple[str, str, str]]:
    """Return list of (alt, src, title) tuples found in Markdown body."""
    return [
        (m.group(1), m.group(2), m.group(3) or "")
        for m in IMAGE_MD_RE.finditer(body)
    ]


def extract_local_images(repo: Path, meta: dict[str, Any], body: str) -> list[Path]:
    """Return deduplicated list of local static image file paths referenced by article."""
    paths: list[Path] = []
    seen: set[Path] = set()
    candidates = [src for _, src, _ in extract_markdown_images(body)]
    if isinstance(meta.get("image"), str) and meta["image"].strip():
        candidates.append(meta["image"].strip())
    for src in candidates:
        if src.startswith(("http://", "https://", "data:")):
            continue
        rel = src.lstrip("/")
        full = (repo / "static" / rel).resolve()
        if full not in seen:
            seen.add(full)
            paths.append(full)
    return paths


def _strip_code_and_check_katex(body: str) -> list[str]:
    """Verify balanced $$ blocks and inline $ math per paragraph outside code blocks."""
    errors: list[str] = []
    cleaned = re.sub(r"```[\s\S]*?```", "", body)
    cleaned = re.sub(r"`[^`\n]+`", "", cleaned)

    display_delims = re.findall(r"(?<!\\)\$\$", cleaned)
    if len(display_delims) % 2 != 0:
        errors.append(
            f"Delimiter KaTeX display '$$' tidak berpasangan (ditemukan {len(display_delims)})."
        )
        return errors

    no_display = re.sub(r"(?<!\\)\$\$[\s\S]*?(?<!\\)\$\$", "", cleaned)
    for idx, para in enumerate(re.split(r"\n\s*\n", no_display), start=1):
        inline_delims = re.findall(r"(?<!\\)\$", para)
        if len(inline_delims) % 2 != 0:
            preview = para.strip().replace("\n", " ")[:60]
            errors.append(
                f"Delimiter KaTeX inline '$' ganjil ({len(inline_delims)}) pada paragraf #{idx}: {preview!r}"
            )
    return errors


def _normalize_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", title.lower()).strip()


def _check_duplicates(
    article_path: Path, content_dir: Path, title: str
) -> list[str]:
    """Find articles with matching normalized title or date-stripped slug."""
    matches: list[str] = []
    norm_title = _normalize_title(title)
    stem = article_path.stem
    slug_part = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", stem)
    for other in sorted(content_dir.glob("*.md")):
        if other.resolve() == article_path.resolve():
            continue
        other_slug = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", other.stem)
        if other_slug == slug_part:
            matches.append(f"Slug sama dengan {other.name}")
            continue
        try:
            other_meta, _ = parse_front_matter(other.read_text(encoding="utf-8"))
        except Exception:
            continue
        other_title = str(other_meta.get("title") or "")
        if norm_title and _normalize_title(other_title) == norm_title:
            matches.append(f"Judul sama dengan {other.name}")
    return matches


def _run_hugo_build(
    hugo_exe: str, repo: Path, dest: Path, build_drafts: bool
) -> tuple[bool, str]:
    cmd = [hugo_exe, "--source", str(repo), "--destination", str(dest)]
    if build_drafts:
        cmd.append("--buildDrafts")
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    output = (proc.stdout or "") + "\n" + (proc.stderr or "")
    return proc.returncode == 0, output.strip()


def _is_public_dirty_line(porcelain_line: str) -> bool:
    """Detect whether a `git status --porcelain` line touches tracked `public/`."""
    if len(porcelain_line) < 4:
        return False
    path_part = porcelain_line[3:].strip().strip('"')
    return path_part.startswith(("public/", "public\\")) or path_part == "public"


def validate_article(
    repo: Path,
    article: Path,
    preset: dict[str, Any],
    expect_draft: bool | None = None,
    fail_on_duplicate: bool = False,
    skip_hugo: bool = False,
) -> dict[str, Any]:
    """Run all local validations and return structured result dict."""
    t0 = time.monotonic()
    errors: list[str] = []
    warnings: list[str] = []

    repo = repo.resolve()
    article_path = article if article.is_absolute() else (repo / article)
    article_path = article_path.resolve()

    content_rel = preset.get("content_dir") or "content/artikel"
    content_dir = (repo / content_rel).resolve()

    if not article_path.exists():
        return {
            "ok": False,
            "errors": [f"Berkas artikel tidak ditemukan: {article_path}"],
            "warnings": [],
            "elapsed_sec": round(time.monotonic() - t0, 2),
        }

    # 1. Path & filename check
    try:
        article_path.relative_to(content_dir)
    except ValueError:
        errors.append(f"Artikel harus berada di dalam {content_dir}, bukan {article_path}")

    if not FILENAME_RE.match(article_path.name):
        errors.append(
            f"Nama berkas harus berpola YYYY-MM-DD-slug.md (lowercase ASCII/angka/dash): {article_path.name}"
        )

    # 2. Parse YAML front matter
    raw_text = article_path.read_text(encoding="utf-8")
    meta: dict[str, Any] = {}
    body = ""
    try:
        meta, body = parse_front_matter(raw_text)
    except ValueError as exc:
        errors.append(str(exc))

    # 3. Duplicate check
    title = str(meta.get("title") or "").strip()
    if title and content_dir.exists():
        dups = _check_duplicates(article_path, content_dir, title)
        for d in dups:
            msg = f"Potensi duplikasi: {d}"
            if fail_on_duplicate:
                errors.append(msg)
            else:
                warnings.append(msg)

    # 4. Front matter schema check
    if not title:
        errors.append("Field front matter 'title' wajib diisi dan tidak boleh kosong.")
    author = str(meta.get("author") or "").strip()
    if not author:
        errors.append("Field front matter 'author' wajib diisi (jangan dikosongkan).")
    date_val = str(meta.get("date") or "").strip()
    if not DATE_OFFSET_RE.match(date_val):
        errors.append(
            f"Field 'date' harus format ISO-8601 dengan offset zona waktu (mis. +07:00), didapat: {date_val!r}"
        )

    allowed_cats = load_cms_categories(repo, preset)
    cats = meta.get("categories")
    if not isinstance(cats, list) or not cats:
        errors.append("Field 'categories' wajib berupa list dan tidak boleh kosong.")
    else:
        for cat in cats:
            if allowed_cats and cat not in allowed_cats:
                errors.append(
                    f"Kategori {cat!r} tidak ada dalam daftar situs: {allowed_cats}"
                )

    draft_val = meta.get("draft")
    if not isinstance(draft_val, bool):
        errors.append("Field 'draft' wajib berupa boolean eksplisit (true atau false).")
    elif expect_draft is not None and draft_val is not expect_draft:
        errors.append(
            f"Nilai 'draft' adalah {draft_val}, padahal tahap ini mengharapkan {expect_draft}."
        )

    # 5. Body placeholders, shortcodes, KaTeX, and images
    body_no_code = re.sub(r"```[\s\S]*?```", "", body)
    ph = PLACEHOLDER_RE.search(body_no_code)
    if ph:
        errors.append(f"Ditemukan placeholder yang belum dihapus: {ph.group(0)!r}")

    q_open = len(QURAN_OPEN_RE.findall(body))
    q_close = len(QURAN_CLOSE_RE.findall(body))
    if q_open != q_close:
        errors.append(
            f"Shortcode {{{{< quran >}}}} tidak berpasangan: {q_open} pembuka vs {q_close} penutup."
        )

    errors.extend(_strip_code_and_check_katex(body))

    md_images = extract_markdown_images(body)
    for alt, src, _ in md_images:
        if not alt.strip():
            errors.append(f"Gambar '{src}' tidak memiliki teks alternatif (alt text).")
        if not src.startswith(("http://", "https://", "data:")):
            img_file = (repo / "static" / src.lstrip("/")).resolve()
            if not img_file.exists():
                errors.append(f"Berkas gambar lokal tidak ditemukan: {img_file}")
            else:
                data = img_file.read_bytes()
                if not data or not is_valid_image_bytes(data):
                    errors.append(
                        f"Berkas gambar '{src}' bukan gambar valid (kemungkinan HTML error/korup)."
                    )

    if isinstance(meta.get("image"), str) and meta["image"].strip():
        front_img = meta["image"].strip()
        if not front_img.startswith(("http://", "https://", "data:")):
            f_img_path = (repo / "static" / front_img.lstrip("/")).resolve()
            if not f_img_path.exists() or not is_valid_image_bytes(f_img_path.read_bytes()):
                errors.append(
                    f"Gambar front matter '{front_img}' tidak ditemukan atau tidak valid."
                )

    # 6. Hugo dual-build verification (isolated in temp dir; never writes to repo/public)
    hugo_checks: dict[str, Any] = {"skipped": skip_hugo}
    if not skip_hugo:
        hugo_exe = shutil.which("hugo")
        if not hugo_exe:
            errors.append("Perintah 'hugo' tidak ditemukan pada PATH.")
        else:
            ver_proc = subprocess.run(
                [hugo_exe, "version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
            )
            ver_str = (ver_proc.stdout or "").strip()
            pinned = str(preset.get("pinned_hugo_version") or "")
            if pinned and pinned not in ver_str:
                warnings.append(
                    f"Versi Hugo lokal ({ver_str}) berbeda dari versi Netlify ({pinned}); Deploy Preview tetap wajib dicek."
                )

            slug_stem = article_path.stem
            section_name = content_dir.name
            with tempfile.TemporaryDirectory(prefix="titikba_hugo_") as tmp:
                tmp_path = Path(tmp)
                prod_dir = tmp_path / "prod"
                draft_dir = tmp_path / "draft"

                ok_prod, out_prod = _run_hugo_build(hugo_exe, repo, prod_dir, False)
                ok_draft, out_draft = _run_hugo_build(hugo_exe, repo, draft_dir, True)

                if not ok_prod:
                    errors.append(f"Build Hugo (production) gagal:\n{out_prod}")
                if not ok_draft:
                    errors.append(f"Build Hugo (--buildDrafts) gagal:\n{out_draft}")

                in_prod = (prod_dir / section_name / slug_stem / "index.html").exists()
                in_draft = (draft_dir / section_name / slug_stem / "index.html").exists()
                hugo_checks.update({"in_prod": in_prod, "in_draft": in_draft})

                if ok_prod and ok_draft and isinstance(draft_val, bool):
                    if draft_val:
                        if in_prod:
                            errors.append("Artikel draft: true ikut ter-build di mode production!")
                        if not in_draft:
                            errors.append("Artikel draft: true tidak muncul di mode --buildDrafts!")
                        idx_file = draft_dir / section_name / "index.json"
                    else:
                        if not in_prod:
                            errors.append("Artikel draft: false tidak ter-build di mode production!")
                        idx_file = prod_dir / section_name / "index.json"

                    if idx_file.exists():
                        try:
                            idx_data = json.loads(idx_file.read_text(encoding="utf-8"))
                            found_in_idx = any(
                                slug_stem in str(item.get("permalink", ""))
                                for item in idx_data
                            )
                            hugo_checks["in_index_json"] = found_in_idx
                            if not found_in_idx:
                                errors.append(f"Artikel tidak ditemukan di {idx_file.name}.")
                        except json.JSONDecodeError as exc:
                            errors.append(f"Gagal parse {idx_file.name}: {exc}")

    # 7. Git hygiene check for tracked public/
    git_exe = shutil.which("git")
    if git_exe and (repo / ".git").exists():
        gs = subprocess.run(
            [git_exe, "-C", str(repo), "status", "--porcelain"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if gs.returncode == 0:
            dirty_public = [
                line for line in gs.stdout.splitlines() if _is_public_dirty_line(line)
            ]
            if dirty_public:
                errors.append(
                    f"Folder tracked 'public/' ikut berubah ({len(dirty_public)} file); kembalikan sebelum commit/PR."
                )

    return {
        "ok": len(errors) == 0,
        "article": str(article_path),
        "slug": article_path.stem,
        "title": title,
        "author": author,
        "categories": cats if isinstance(cats, list) else [],
        "draft": draft_val,
        "local_images": [str(p) for p in extract_local_images(repo, meta, body)],
        "hugo": hugo_checks,
        "errors": errors,
        "warnings": warnings,
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Validasi lengkap artikel Hugo titikba.com dalam satu langkah."
    )
    parser.add_argument("--repo", default=".", help="Path root repositori Git")
    parser.add_argument("--article", required=True, help="Path berkas artikel Markdown")
    parser.add_argument("--preset", default=str(DEFAULT_PRESET_PATH), help="Path file preset JSON")
    parser.add_argument(
        "--expect-draft",
        choices=["true", "false"],
        default=None,
        help="Wajibkan nilai draft sesuai tahap (true atau false)",
    )
    parser.add_argument(
        "--fail-on-duplicate",
        action="store_true",
        help="Jadikan duplikasi slug/judul sebagai error fatal",
    )
    parser.add_argument(
        "--skip-hugo",
        action="store_true",
        help="Lewati build Hugo (hanya cek metadata, aset, dan sintaks)",
    )
    parser.add_argument("--json", action="store_true", help="Keluarkan output JSON")
    args = parser.parse_args()

    preset = load_preset(Path(args.preset))
    expect_draft: bool | None = None
    if args.expect_draft is not None:
        expect_draft = args.expect_draft == "true"

    result = validate_article(
        repo=Path(args.repo),
        article=Path(args.article),
        preset=preset,
        expect_draft=expect_draft,
        fail_on_duplicate=args.fail_on_duplicate,
        skip_hugo=args.skip_hugo,
    )

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        status = "PASS" if result["ok"] else "FAIL"
        print(f"[{status}] {result.get('title') or args.article} ({result['elapsed_sec']}s)")
        print(
            f"  Meta   : author={result.get('author')!r}, categories={result.get('categories')}, draft={result.get('draft')}"
        )
        print(f"  Gambar : {len(result.get('local_images', []))} berkas lokal valid")
        print(f"  Hugo   : {result.get('hugo')}")
        for w in result["warnings"]:
            print(f"  WARN   : {w}")
        for e in result["errors"]:
            print(f"  ERROR  : {e}", file=sys.stderr)

    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
