#!/usr/bin/env python3
"""PR, Netlify Deploy Preview, revision, cancel, and production publish pipeline for titikba.com."""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from validate_article import (  # noqa: E402
    DEFAULT_PRESET_PATH,
    extract_local_images,
    load_preset,
    parse_front_matter,
    validate_article,
)

USER_AGENT = "TitikBaHugoPipeline/1.0 (https://titikba.com)"


def require_exe(name: str) -> str:
    """Resolve CLI executable via PATH or raise a clear RuntimeError."""
    exe = shutil.which(name)
    if not exe:
        raise RuntimeError(f"Perintah '{name}' tidak ditemukan pada PATH.")
    return exe


def run_cmd(
    cmd: list[str], cwd: Path | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    """Run subprocess with UTF-8 decoding and optional failure check."""
    proc = subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"Perintah gagal ({' '.join(cmd)}): {detail}")
    return proc


def _resolve_article_path(repo: Path, article: str | Path) -> Path:
    p = Path(article)
    return (p if p.is_absolute() else (repo / p)).resolve()


def _image_public_paths(repo: Path, meta: dict[str, Any], body: str) -> list[str]:
    static_root = (repo / "static").resolve()
    urls: list[str] = []
    for img_path in extract_local_images(repo, meta, body):
        try:
            rel = img_path.relative_to(static_root).as_posix()
            urls.append(f"/{rel}")
        except ValueError:
            continue
    return urls


def _http_fetch(
    url: str, method: str = "GET", timeout: int = 15, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, method=method, headers=req_headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            data = b"" if method == "HEAD" else resp.read()
            return resp.status, resp_headers, data
    except urllib.error.HTTPError as exc:
        if method == "HEAD" and exc.code == 405:
            return _http_fetch(url, method="GET", timeout=timeout, headers=headers)
        raise RuntimeError(f"HTTP {exc.code} untuk {url}: {exc.reason}") from exc


def verify_site_http(
    base_url: str,
    slug: str,
    expected_title: str,
    image_public_paths: list[str],
    index_path: str = "/artikel/index.json",
) -> dict[str, Any]:
    """Verify live/preview article page, JSON search index, and image URLs via HTTP."""
    base = base_url.rstrip("/")
    article_url = f"{base}/artikel/{slug}/"
    status, _, raw_html = _http_fetch(article_url, method="GET")
    if status != 200:
        raise RuntimeError(f"Halaman artikel mengembalikan HTTP {status}: {article_url}")

    decoded = re.sub(
        r"\s+", " ", html.unescape(raw_html.decode("utf-8", errors="replace"))
    )
    norm_title = re.sub(r"\s+", " ", expected_title).strip()
    if norm_title and norm_title not in decoded:
        raise RuntimeError(
            f"Judul {expected_title!r} tidak ditemukan pada respons HTML {article_url}"
        )

    idx_url = f"{base}/{index_path.lstrip('/')}"
    idx_status, _, raw_idx = _http_fetch(idx_url, method="GET")
    if idx_status != 200:
        raise RuntimeError(f"Indeks JSON mengembalikan HTTP {idx_status}: {idx_url}")
    idx_items = json.loads(raw_idx.decode("utf-8"))
    if not any(slug in str(item.get("permalink", "")) for item in idx_items):
        raise RuntimeError(f"Slug '{slug}' tidak ditemukan dalam {idx_url}")

    checked_images: list[str] = []
    for img_rel in image_public_paths:
        img_url = f"{base}/{img_rel.lstrip('/')}"
        st, headers, _ = _http_fetch(img_url, method="HEAD")
        ctype = headers.get("content-type", "")
        if st != 200 or not ctype.startswith("image/"):
            raise RuntimeError(f"Aset gambar gagal ({st}, {ctype!r}): {img_url}")
        checked_images.append(img_url)

    return {
        "article_url": article_url,
        "index_url": idx_url,
        "images_checked": checked_images,
    }


def wait_pr_deploy_preview(
    repo_slug: str,
    head_sha: str,
    status_context: str,
    timeout: int = 180,
    interval: int = 5,
) -> str:
    """Poll GitHub commit status API until Netlify Deploy Preview succeeds."""
    gh = require_exe("gh")
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        proc = run_cmd(
            [gh, "api", f"repos/{repo_slug}/commits/{head_sha}/statuses"],
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            statuses = json.loads(proc.stdout)
            for st in statuses:
                if st.get("context") == status_context:
                    state = st.get("state")
                    target_url = st.get("target_url") or ""
                    desc = st.get("description") or ""
                    if state == "success" and target_url:
                        return target_url
                    if state in {"failure", "error"}:
                        raise RuntimeError(
                            f"Deploy Preview Netlify gagal: {desc} ({target_url})"
                        )
                    break
        time.sleep(interval)
    raise RuntimeError(
        f"Timeout ({timeout}s) menunggu Netlify Deploy Preview untuk commit {head_sha[:7]}."
    )


def _poll_netlify_rest_api(
    site_id: str, merge_sha: str, token: str, deadline: float, interval: int
) -> tuple[str, str]:
    api_url = f"https://api.netlify.com/api/v1/sites/{site_id}/deploys?per_page=5"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    while time.monotonic() < deadline:
        try:
            status, _, raw = _http_fetch(api_url, method="GET", headers=headers)
            if status == 200:
                deploys = json.loads(raw.decode("utf-8"))
                for dep in deploys:
                    if dep.get("context") == "production" and dep.get("commit_ref") == merge_sha:
                        state = dep.get("state")
                        if state == "ready":
                            url = dep.get("deploy_ssl_url") or dep.get("ssl_url") or ""
                            return str(dep.get("id", "")), url
                        if state == "error":
                            raise RuntimeError(
                                f"Netlify production deploy error: {dep.get('error_message')}"
                            )
                        break
        except RuntimeError as exc:
            if "Netlify production deploy error" in str(exc):
                raise
        time.sleep(interval)
    raise RuntimeError(
        f"Timeout menunggu production deploy Netlify (REST API) untuk commit {merge_sha[:7]}."
    )


def wait_netlify_production(
    site_id: str,
    merge_sha: str,
    *,
    timeout: int = 180,
    initial_wait: int = 12,
    interval: int = 8,
    site_url: str = "",
    slug: str = "",
    expected_title: str = "",
    image_public_paths: list[str] | None = None,
    index_path: str = "/artikel/index.json",
) -> tuple[str, str]:
    """Wait for production deploy via Netlify REST API, CLI, or live HTTP verification fallback."""
    deadline = time.monotonic() + timeout
    if initial_wait > 0:
        time.sleep(min(initial_wait, timeout))

    netlify_token = os.environ.get("NETLIFY_AUTH_TOKEN", "").strip()
    if netlify_token and site_id:
        return _poll_netlify_rest_api(site_id, merge_sha, netlify_token, deadline, interval)

    netlify_cli = shutil.which("netlify")
    if netlify_cli and site_id:
        payload = json.dumps({"site_id": site_id, "per_page": 5})
        while time.monotonic() < deadline:
            proc = run_cmd(
                [netlify_cli, "api", "listSiteDeploys", "--data", payload],
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                deploys = json.loads(proc.stdout)
                for dep in deploys:
                    if dep.get("context") == "production" and dep.get("commit_ref") == merge_sha:
                        state = dep.get("state")
                        if state == "ready":
                            url = dep.get("deploy_ssl_url") or dep.get("ssl_url") or ""
                            return str(dep.get("id", "")), url
                        if state == "error":
                            raise RuntimeError(
                                f"Netlify production deploy error: {dep.get('error_message')}"
                            )
                        break
            time.sleep(interval)
        raise RuntimeError(
            f"Timeout ({timeout}s) menunggu production deploy Netlify untuk commit {merge_sha[:7]}."
        )

    # Fallback for GitHub Actions without NETLIFY_AUTH_TOKEN: poll live site directly
    if site_url and slug:
        last_err = ""
        while time.monotonic() < deadline:
            try:
                res = verify_site_http(
                    site_url,
                    slug,
                    expected_title,
                    image_public_paths or [],
                    index_path=index_path,
                )
                return "http-verified", res["article_url"]
            except Exception as exc:
                last_err = str(exc)
            time.sleep(interval)
        raise RuntimeError(
            f"Timeout ({timeout}s) menunggu halaman production live ({last_err})."
        )

    raise RuntimeError(
        "Tidak dapat memantau production deploy: NETLIFY_AUTH_TOKEN, netlify CLI, dan parameter HTTP fallback tidak tersedia."
    )


def set_front_matter_draft(article_path: Path, draft_value: bool) -> bool:
    """Set draft: true|false inside YAML front matter only. Returns True if changed."""
    text = article_path.read_text(encoding="utf-8")
    eol = "\r\n" if "\r\n" in text else "\n"
    norm = text.replace("\r\n", "\n")
    end_idx = norm.find("\n---\n", 4)
    if not norm.startswith("---\n") or end_idx == -1:
        raise RuntimeError(f"Front matter YAML tidak valid pada {article_path}")
    fm = norm[4:end_idx]
    body = norm[end_idx:]
    target_str = "true" if draft_value else "false"
    if re.search(r"^draft\s*:\s*(true|false)\s*$", fm, flags=re.MULTILINE):
        new_fm = re.sub(
            r"^(draft\s*:\s*)(true|false)(\s*)$",
            rf"\g<1>{target_str}\g<3>",
            fm,
            count=1,
            flags=re.MULTILINE,
        )
    else:
        new_fm = fm.rstrip("\n") + f"\ndraft: {target_str}"
    updated = "---\n" + new_fm + body
    if updated == norm:
        return False
    article_path.write_text(updated.replace("\n", eol), encoding="utf-8")
    return True


def _branch_exists_local_or_remote(git: str, repo: Path, branch_name: str) -> bool:
    for ref in (f"refs/heads/{branch_name}", f"refs/remotes/origin/{branch_name}"):
        res = run_cmd(
            [git, "-C", str(repo), "show-ref", "--verify", ref],
            check=False,
        )
        if res.returncode == 0:
            return True
    return False


def _ensure_feature_branch(
    git: str, repo: Path, prod_branch: str, target_branch: str
) -> str:
    cur = run_cmd(
        [git, "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"]
    ).stdout.strip()
    if cur != prod_branch:
        return cur
    candidate = target_branch
    suffix = 2
    while _branch_exists_local_or_remote(git, repo, candidate):
        candidate = f"{target_branch}-{suffix}"
        suffix += 1
        if suffix > 50:
            candidate = f"{target_branch}-{int(time.time())}"
            break
    run_cmd([git, "-C", str(repo), "checkout", "-b", candidate])
    return candidate


def _stage_and_commit(
    git: str, repo: Path, files: list[Path], commit_msg: str
) -> str:
    """Stage strictly the specified files (using POSIX paths) and commit if changed."""
    rel_files = [f.resolve().relative_to(repo.resolve()).as_posix() for f in files]
    run_cmd([git, "-C", str(repo), "add", "--", *rel_files])
    diff_check = run_cmd(
        [git, "-C", str(repo), "diff", "--cached", "--quiet"],
        check=False,
    )
    if diff_check.returncode != 0:
        run_cmd([git, "-C", str(repo), "commit", "-m", commit_msg])
    return run_cmd([git, "-C", str(repo), "rev-parse", "HEAD"]).stdout.strip()


def _find_or_create_pr(
    gh: str,
    repo_slug: str,
    prod_branch: str,
    branch: str,
    pr_title: str,
    pr_body: str,
) -> tuple[int, str]:
    existing = run_cmd(
        [
            gh,
            "pr",
            "list",
            "-R",
            repo_slug,
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "number,url",
        ]
    )
    items = json.loads(existing.stdout or "[]")
    if items:
        return int(items[0]["number"]), str(items[0]["url"])

    run_cmd(
        [
            gh,
            "pr",
            "create",
            "-R",
            repo_slug,
            "--base",
            prod_branch,
            "--head",
            branch,
            "--title",
            pr_title,
            "--body",
            pr_body,
        ]
    )
    created = run_cmd(
        [
            gh,
            "pr",
            "list",
            "-R",
            repo_slug,
            "--head",
            branch,
            "--state",
            "open",
            "--json",
            "number,url",
        ]
    )
    items = json.loads(created.stdout or "[]")
    if not items:
        raise RuntimeError(f"PR berhasil dibuat namun tidak ditemukan untuk branch {branch}")
    return int(items[0]["number"]), str(items[0]["url"])


def find_pr_article(
    repo_slug: str, pr_number: int, content_dir: str = "content/artikel"
) -> dict[str, Any]:
    """Inspect an open PR and return its branch, URL, and article path."""
    gh = require_exe("gh")
    raw = run_cmd(
        [
            gh,
            "pr",
            "view",
            str(pr_number),
            "-R",
            repo_slug,
            "--json",
            "number,url,state,headRefName,files",
        ]
    ).stdout
    info = json.loads(raw)
    if str(info.get("state", "")).upper() != "OPEN":
        raise RuntimeError(
            f"PR #{pr_number} sudah tidak terbuka (state: {info.get('state')})."
        )
    prefix = content_dir.strip("/") + "/"
    article_files = [
        f.get("path", "")
        for f in (info.get("files") or [])
        if str(f.get("path", "")).startswith(prefix)
        and str(f.get("path", "")).endswith(".md")
    ]
    if not article_files:
        raise RuntimeError(
            f"Tidak ditemukan berkas artikel Markdown di bawah '{prefix}' pada PR #{pr_number}."
        )
    return {
        "number": int(info["number"]),
        "url": str(info["url"]),
        "branch": str(info["headRefName"]),
        "article_relpath": article_files[0],
    }


def checkout_pr_branch(repo: Path, branch: str) -> None:
    """Fetch and checkout remote PR branch cleanly."""
    git = require_exe("git")
    run_cmd([git, "-C", str(repo), "fetch", "origin", branch])
    run_cmd([git, "-C", str(repo), "checkout", "-B", branch, f"origin/{branch}"])


def _default_branch_name(article_path: Path) -> str:
    slug = re.sub(r"^\d{4}-\d{2}-\d{2}-", "", article_path.stem)
    return f"artikel/{slug}"


def preview_article(
    repo: Path,
    article: str | Path,
    preset: dict[str, Any],
    *,
    branch: str = "",
    allow_push: bool = False,
    pr_body: str = "",
    timeout: int = 180,
) -> dict[str, Any]:
    """Gate 1: validate draft, commit to feature branch, optionally push + create PR + verify preview."""
    t0 = time.monotonic()
    repo = repo.resolve()
    article_path = _resolve_article_path(repo, article)
    prod_branch = preset.get("production_branch", "main")
    repo_slug = preset["repo_slug"]
    git = require_exe("git")

    target_branch = branch or _default_branch_name(article_path)
    active_branch = _ensure_feature_branch(git, repo, prod_branch, target_branch)

    val = validate_article(repo, article_path, preset, expect_draft=True)
    if not val["ok"]:
        raise RuntimeError("Validasi artikel gagal:\n- " + "\n- ".join(val["errors"]))

    meta, body = parse_front_matter(article_path.read_text(encoding="utf-8"))
    local_imgs = extract_local_images(repo, meta, body)
    title = str(meta.get("title") or article_path.stem)
    head_sha = _stage_and_commit(git, repo, [article_path, *local_imgs], f"draft: {title}")

    if not allow_push:
        return {
            "status": "local_ok",
            "branch": active_branch,
            "head_sha": head_sha,
            "title": title,
            "slug": article_path.stem,
            "validation": val,
            "elapsed_sec": round(time.monotonic() - t0, 2),
        }

    gh = require_exe("gh")
    run_cmd([git, "-C", str(repo), "push", "-u", "origin", active_branch])
    resolved_body = pr_body or (
        f"Draft artikel untuk tinjauan Gate 1.\n\n"
        f"- Berkas: `{article_path.name}`\n"
        f"- Penulis: `{meta.get('author')}`\n"
        f"- Kategori: `{meta.get('categories')}`"
    )
    pr_num, pr_url = _find_or_create_pr(
        gh, repo_slug, prod_branch, active_branch, f"draft: {title}", resolved_body
    )
    preview_base = wait_pr_deploy_preview(
        repo_slug,
        head_sha,
        preset["netlify_status_context"],
        timeout=timeout,
    )
    http_res = verify_site_http(
        preview_base,
        article_path.stem,
        title,
        _image_public_paths(repo, meta, body),
        index_path=preset.get("article_index_path", "/artikel/index.json"),
    )
    return {
        "status": "preview_ready",
        "pr_number": pr_num,
        "pr_url": pr_url,
        "branch": active_branch,
        "head_sha": head_sha,
        "preview_url": http_res["article_url"],
        "images_checked": http_res["images_checked"],
        "title": title,
        "slug": article_path.stem,
        "draft": True,
        "validation": val,
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }


def revise_pr(
    repo: Path,
    article: str | Path,
    preset: dict[str, Any],
    *,
    pr_number: int,
    pr_url: str = "",
    allow_push: bool = True,
    commit_message: str = "chore: apply editorial revision via telegram",
    timeout: int = 180,
) -> dict[str, Any]:
    """Validate revised article on an open PR branch, push, and verify updated Deploy Preview."""
    t0 = time.monotonic()
    repo = repo.resolve()
    article_path = _resolve_article_path(repo, article)
    prod_branch = preset.get("production_branch", "main")
    repo_slug = preset["repo_slug"]
    git = require_exe("git")

    branch = run_cmd(
        [git, "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"]
    ).stdout.strip()
    if branch == prod_branch:
        raise RuntimeError(
            f"Revisi harus dijalankan di branch PR, bukan '{prod_branch}'."
        )

    meta_pre, _ = parse_front_matter(article_path.read_text(encoding="utf-8"))
    current_draft = bool(meta_pre.get("draft", True))
    val = validate_article(repo, article_path, preset, expect_draft=current_draft)
    if not val["ok"]:
        raise RuntimeError("Validasi revisi gagal:\n- " + "\n- ".join(val["errors"]))

    meta, body = parse_front_matter(article_path.read_text(encoding="utf-8"))
    local_imgs = extract_local_images(repo, meta, body)
    title = str(meta.get("title") or article_path.stem)
    head_sha = _stage_and_commit(git, repo, [article_path, *local_imgs], commit_message)

    if not allow_push:
        return {
            "status": "local_revised",
            "pr_number": pr_number,
            "branch": branch,
            "head_sha": head_sha,
            "title": title,
            "slug": article_path.stem,
            "draft": current_draft,
            "validation": val,
            "elapsed_sec": round(time.monotonic() - t0, 2),
        }

    run_cmd([git, "-C", str(repo), "push", "origin", branch])
    preview_base = wait_pr_deploy_preview(
        repo_slug,
        head_sha,
        preset["netlify_status_context"],
        timeout=timeout,
    )
    http_res = verify_site_http(
        preview_base,
        article_path.stem,
        title,
        _image_public_paths(repo, meta, body),
        index_path=preset.get("article_index_path", "/artikel/index.json"),
    )
    return {
        "status": "revised_preview_ready",
        "pr_number": pr_number,
        "pr_url": pr_url,
        "branch": branch,
        "head_sha": head_sha,
        "preview_url": http_res["article_url"],
        "images_checked": http_res["images_checked"],
        "title": title,
        "slug": article_path.stem,
        "draft": current_draft,
        "validation": val,
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }


def finalize_pr(
    repo: Path,
    article: str | Path,
    preset: dict[str, Any],
    *,
    allow_push: bool = False,
    timeout: int = 180,
) -> dict[str, Any]:
    """Gate 1 -> Gate 2: flip draft: false, re-validate, push, and verify final Deploy Preview."""
    t0 = time.monotonic()
    repo = repo.resolve()
    article_path = _resolve_article_path(repo, article)
    prod_branch = preset.get("production_branch", "main")
    repo_slug = preset["repo_slug"]
    git = require_exe("git")

    branch = run_cmd(
        [git, "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"]
    ).stdout.strip()
    if branch == prod_branch:
        raise RuntimeError(
            f"Finalisasi harus dijalankan di branch artikel, bukan '{prod_branch}'."
        )

    set_front_matter_draft(article_path, False)
    val = validate_article(repo, article_path, preset, expect_draft=False)
    if not val["ok"]:
        raise RuntimeError("Validasi final gagal:\n- " + "\n- ".join(val["errors"]))

    meta, body = parse_front_matter(article_path.read_text(encoding="utf-8"))
    title = str(meta.get("title") or article_path.stem)
    head_sha = _stage_and_commit(
        git, repo, [article_path], "chore: mark article ready for publication (draft: false)"
    )

    if not allow_push:
        return {
            "status": "local_final_ok",
            "branch": branch,
            "head_sha": head_sha,
            "title": title,
            "slug": article_path.stem,
            "draft": False,
            "validation": val,
            "elapsed_sec": round(time.monotonic() - t0, 2),
        }

    gh = require_exe("gh")
    run_cmd([git, "-C", str(repo), "push", "origin", branch])
    pr_num, pr_url = _find_or_create_pr(
        gh,
        repo_slug,
        prod_branch,
        branch,
        f"feat: {title}",
        "Versi final siap untuk persetujuan Gate 2 (`draft: false`).",
    )
    preview_base = wait_pr_deploy_preview(
        repo_slug,
        head_sha,
        preset["netlify_status_context"],
        timeout=timeout,
    )
    http_res = verify_site_http(
        preview_base,
        article_path.stem,
        title,
        _image_public_paths(repo, meta, body),
        index_path=preset.get("article_index_path", "/artikel/index.json"),
    )
    return {
        "status": "final_preview_ready",
        "pr_number": pr_num,
        "pr_url": pr_url,
        "branch": branch,
        "head_sha": head_sha,
        "preview_url": http_res["article_url"],
        "images_checked": http_res["images_checked"],
        "title": title,
        "slug": article_path.stem,
        "draft": False,
        "validation": val,
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }


def _merge_and_verify_prod(
    git: str,
    gh: str,
    repo: Path,
    preset: dict[str, Any],
    pr_num: int,
    pr_url: str,
    article_path: Path,
    meta: dict[str, Any],
    body: str,
    timeout: int,
    t0: float,
) -> dict[str, Any]:
    prod_branch = preset.get("production_branch", "main")
    repo_slug = preset["repo_slug"]
    site_id = preset.get("netlify_site_id", "")
    site_url = preset["site_url"]
    index_path = preset.get("article_index_path", "/artikel/index.json")
    title = str(meta.get("title") or article_path.stem)
    img_paths = _image_public_paths(repo, meta, body)

    run_cmd([gh, "pr", "merge", str(pr_num), "-R", repo_slug, "--merge", "--delete-branch"])
    run_cmd([git, "-C", str(repo), "fetch", "origin", prod_branch])
    run_cmd([git, "-C", str(repo), "checkout", prod_branch])
    run_cmd([git, "-C", str(repo), "pull", "origin", prod_branch])
    merge_sha = run_cmd([git, "-C", str(repo), "rev-parse", "HEAD"]).stdout.strip()

    deploy_id, _ = wait_netlify_production(
        site_id,
        merge_sha,
        timeout=timeout,
        site_url=site_url,
        slug=article_path.stem,
        expected_title=title,
        image_public_paths=img_paths,
        index_path=index_path,
    )
    http_res = verify_site_http(
        site_url,
        article_path.stem,
        title,
        img_paths,
        index_path=index_path,
    )
    return {
        "status": "published",
        "pr_number": pr_num,
        "pr_url": pr_url,
        "merge_sha": merge_sha,
        "deploy_id": deploy_id,
        "production_url": http_res["article_url"],
        "images_checked": http_res["images_checked"],
        "title": title,
        "slug": article_path.stem,
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }


def publish_pr(
    repo: Path,
    article: str | Path,
    preset: dict[str, Any],
    *,
    pr_number: int = 0,
    confirm_publish: bool = False,
    timeout: int = 180,
) -> dict[str, Any]:
    """Gate 2: merge approved PR (draft: false) and verify production URL."""
    if not confirm_publish:
        raise RuntimeError(
            "Memerlukan confirm_publish=True (--confirm-publish) sebagai persetujuan publikasi eksplisit."
        )
    t0 = time.monotonic()
    repo = repo.resolve()
    article_path = _resolve_article_path(repo, article)
    repo_slug = preset["repo_slug"]
    git = require_exe("git")
    gh = require_exe("gh")

    val = validate_article(repo, article_path, preset, expect_draft=False)
    if not val["ok"]:
        raise RuntimeError("Validasi sebelum terbit gagal:\n- " + "\n- ".join(val["errors"]))

    if pr_number:
        pr_info = json.loads(
            run_cmd(
                [gh, "pr", "view", str(pr_number), "-R", repo_slug, "--json", "number,url"]
            ).stdout
        )
        pr_num, pr_url = int(pr_info["number"]), str(pr_info["url"])
    else:
        branch = run_cmd(
            [git, "-C", str(repo), "rev-parse", "--abbrev-ref", "HEAD"]
        ).stdout.strip()
        items = json.loads(
            run_cmd(
                [
                    gh,
                    "pr",
                    "list",
                    "-R",
                    repo_slug,
                    "--head",
                    branch,
                    "--state",
                    "open",
                    "--json",
                    "number,url",
                ]
            ).stdout
            or "[]"
        )
        if not items:
            raise RuntimeError(f"Tidak ada PR terbuka untuk branch '{branch}'.")
        pr_num, pr_url = int(items[0]["number"]), str(items[0]["url"])

    meta, body = parse_front_matter(article_path.read_text(encoding="utf-8"))
    return _merge_and_verify_prod(
        git, gh, repo, preset, pr_num, pr_url, article_path, meta, body, timeout, t0
    )


def fast_track_article(
    repo: Path,
    article: str | Path,
    preset: dict[str, Any],
    *,
    branch: str = "",
    allow_push: bool = False,
    confirm_publish: bool = False,
    pr_body: str = "",
    timeout: int = 180,
) -> dict[str, Any]:
    """Explicit 1-Gate fast-track: draft: false -> PR -> Deploy Preview verify -> merge -> prod verify."""
    if not allow_push or not confirm_publish:
        raise RuntimeError(
            "Mode fast-track memerlukan allow_push DAN confirm_publish secara eksplisit."
        )
    t0 = time.monotonic()
    repo = repo.resolve()
    article_path = _resolve_article_path(repo, article)
    prod_branch = preset.get("production_branch", "main")
    repo_slug = preset["repo_slug"]
    git = require_exe("git")
    gh = require_exe("gh")

    target_branch = branch or _default_branch_name(article_path)
    active_branch = _ensure_feature_branch(git, repo, prod_branch, target_branch)

    set_front_matter_draft(article_path, False)
    val = validate_article(repo, article_path, preset, expect_draft=False)
    if not val["ok"]:
        raise RuntimeError("Validasi fast-track gagal:\n- " + "\n- ".join(val["errors"]))

    meta, body = parse_front_matter(article_path.read_text(encoding="utf-8"))
    local_imgs = extract_local_images(repo, meta, body)
    title = str(meta.get("title") or article_path.stem)

    head_sha = _stage_and_commit(git, repo, [article_path, *local_imgs], f"feat: {title}")
    run_cmd([git, "-C", str(repo), "push", "-u", "origin", active_branch])

    resolved_body = pr_body or (
        f"Fast-track publication atas persetujuan eksplisit admin.\n\n"
        f"- Berkas: `{article_path.name}`\n"
        f"- Penulis: `{meta.get('author')}`\n"
        f"- Kategori: `{meta.get('categories')}`"
    )
    pr_num, pr_url = _find_or_create_pr(
        gh, repo_slug, prod_branch, active_branch, f"feat: {title}", resolved_body
    )
    preview_base = wait_pr_deploy_preview(
        repo_slug,
        head_sha,
        preset["netlify_status_context"],
        timeout=timeout,
    )
    verify_site_http(
        preview_base,
        article_path.stem,
        title,
        _image_public_paths(repo, meta, body),
        index_path=preset.get("article_index_path", "/artikel/index.json"),
    )
    return _merge_and_verify_prod(
        git, gh, repo, preset, pr_num, pr_url, article_path, meta, body, timeout, t0
    )


def cancel_pr(
    preset: dict[str, Any],
    *,
    pr_number: int,
    comment: str = "Dibatalkan melalui TitikBa Telegram Publisher.",
) -> dict[str, Any]:
    """Close an open PR and delete its remote branch."""
    t0 = time.monotonic()
    repo_slug = preset["repo_slug"]
    gh = require_exe("gh")
    raw = run_cmd(
        [
            gh,
            "pr",
            "view",
            str(pr_number),
            "-R",
            repo_slug,
            "--json",
            "number,url,state,headRefName",
        ]
    ).stdout
    info = json.loads(raw)
    pr_url = str(info.get("url", ""))
    branch = str(info.get("headRefName", ""))
    state = str(info.get("state", "")).upper()

    if state == "OPEN":
        run_cmd(
            [
                gh,
                "pr",
                "close",
                str(pr_number),
                "-R",
                repo_slug,
                "--comment",
                comment,
                "--delete-branch",
            ]
        )
    return {
        "status": "cancelled",
        "pr_number": int(info["number"]),
        "pr_url": pr_url,
        "branch": branch,
        "previous_state": state,
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }


def cmd_verify(args: argparse.Namespace) -> int:
    t0 = time.monotonic()
    preset = load_preset(Path(args.preset))
    base_url = args.url or preset.get("site_url", "")
    index_path = preset.get("article_index_path", "/artikel/index.json")

    if args.article:
        repo = Path(args.repo).resolve()
        article_path = _resolve_article_path(repo, args.article)
        meta, body = parse_front_matter(article_path.read_text(encoding="utf-8"))
        slug = args.slug or article_path.stem
        title = args.title or str(meta.get("title") or "")
        images = _image_public_paths(repo, meta, body)
    else:
        if not args.slug or not args.title:
            print("ERROR: Berikan --article atau kombinasi --slug dan --title.", file=sys.stderr)
            return 1
        slug = args.slug
        title = args.title
        images = []

    res = verify_site_http(base_url, slug, title, images, index_path=index_path)
    elapsed = round(time.monotonic() - t0, 2)
    print(f"[PASS] HTTP verification ({elapsed}s)")
    print(f"  Artikel: {res['article_url']}")
    print(f"  Indeks : {res['index_url']}")
    print(f"  Gambar : {len(res['images_checked'])} OK")
    return 0


def cmd_preview(args: argparse.Namespace) -> int:
    preset = load_preset(Path(args.preset))
    pr_body = Path(args.pr_body_file).read_text(encoding="utf-8") if args.pr_body_file else ""
    res = preview_article(
        Path(args.repo),
        args.article,
        preset,
        branch=args.branch,
        allow_push=args.allow_push,
        pr_body=pr_body,
        timeout=args.timeout,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_revise(args: argparse.Namespace) -> int:
    preset = load_preset(Path(args.preset))
    res = revise_pr(
        Path(args.repo),
        args.article,
        preset,
        pr_number=args.pr,
        allow_push=args.allow_push,
        timeout=args.timeout,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_finalize(args: argparse.Namespace) -> int:
    preset = load_preset(Path(args.preset))
    res = finalize_pr(
        Path(args.repo),
        args.article,
        preset,
        allow_push=args.allow_push,
        timeout=args.timeout,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_publish(args: argparse.Namespace) -> int:
    preset = load_preset(Path(args.preset))
    res = publish_pr(
        Path(args.repo),
        args.article,
        preset,
        pr_number=args.pr,
        confirm_publish=args.confirm_publish,
        timeout=args.timeout,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_cancel(args: argparse.Namespace) -> int:
    preset = load_preset(Path(args.preset))
    res = cancel_pr(preset, pr_number=args.pr)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def cmd_fast_track(args: argparse.Namespace) -> int:
    preset = load_preset(Path(args.preset))
    res = fast_track_article(
        Path(args.repo),
        args.article,
        preset,
        branch=args.branch,
        allow_push=args.allow_push,
        confirm_publish=args.confirm_publish,
        timeout=args.timeout,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Pipeline PR, Deploy Preview, revisi, batal, dan publikasi artikel titikba.com."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ver = sub.add_parser("verify", help="Verifikasi HTTP artikel, index.json, dan gambar")
    p_ver.add_argument("--url", default="", help="Base URL (default: site_url dari preset)")
    p_ver.add_argument("--repo", default=".", help="Path root repositori Git")
    p_ver.add_argument("--article", default="", help="Path berkas artikel Markdown")
    p_ver.add_argument("--slug", default="", help="Slug artikel (jika tanpa --article)")
    p_ver.add_argument("--title", default="", help="Judul artikel (jika tanpa --article)")
    p_ver.add_argument("--preset", default=str(DEFAULT_PRESET_PATH), help="Path file preset JSON")
    p_ver.set_defaults(func=cmd_verify)

    p_prev = sub.add_parser("preview", help="Gate 1: validasi draft, commit branch, dan Deploy Preview")
    p_prev.add_argument("--repo", default=".", help="Path root repositori Git")
    p_prev.add_argument("--article", required=True, help="Path berkas artikel Markdown")
    p_prev.add_argument("--branch", default="", help="Nama branch (opsional)")
    p_prev.add_argument("--preset", default=str(DEFAULT_PRESET_PATH), help="Path file preset JSON")
    p_prev.add_argument("--allow-push", action="store_true", help="Izinkan push & pembuatan PR")
    p_prev.add_argument("--pr-body-file", default="", help="File teks deskripsi PR")
    p_prev.add_argument("--timeout", type=int, default=180, help="Batas tunggu Netlify (detik)")
    p_prev.set_defaults(func=cmd_preview)

    p_rev = sub.add_parser("revise", help="Push revisi ke branch PR terbuka dan verifikasi preview")
    p_rev.add_argument("--repo", default=".", help="Path root repositori Git")
    p_rev.add_argument("--article", required=True, help="Path berkas artikel Markdown")
    p_rev.add_argument("--pr", type=int, required=True, help="Nomor PR terbuka")
    p_rev.add_argument("--preset", default=str(DEFAULT_PRESET_PATH), help="Path file preset JSON")
    p_rev.add_argument("--allow-push", action="store_true", help="Izinkan push ke branch PR")
    p_rev.add_argument("--timeout", type=int, default=180, help="Batas tunggu Netlify (detik)")
    p_rev.set_defaults(func=cmd_revise)

    p_fin = sub.add_parser("finalize", help="Siapkan Gate 2: ubah draft: false dan cek preview final")
    p_fin.add_argument("--repo", default=".", help="Path root repositori Git")
    p_fin.add_argument("--article", required=True, help="Path berkas artikel Markdown")
    p_fin.add_argument("--preset", default=str(DEFAULT_PRESET_PATH), help="Path file preset JSON")
    p_fin.add_argument("--allow-push", action="store_true", help="Izinkan push ke branch PR")
    p_fin.add_argument("--timeout", type=int, default=180, help="Batas tunggu Netlify (detik)")
    p_fin.set_defaults(func=cmd_finalize)

    p_pub = sub.add_parser("publish", help="Gate 2: merge PR dan verifikasi production titikba.com")
    p_pub.add_argument("--repo", default=".", help="Path root repositori Git")
    p_pub.add_argument("--article", required=True, help="Path berkas artikel Markdown")
    p_pub.add_argument("--pr", type=int, default=0, help="Nomor PR (opsional, otomatis dari branch)")
    p_pub.add_argument("--preset", default=str(DEFAULT_PRESET_PATH), help="Path file preset JSON")
    p_pub.add_argument("--confirm-publish", action="store_true", help="Persetujuan publikasi eksplisit")
    p_pub.add_argument("--timeout", type=int, default=180, help="Batas tunggu Netlify (detik)")
    p_pub.set_defaults(func=cmd_publish)

    p_can = sub.add_parser("cancel", help="Batalkan PR terbuka dan hapus branch remote")
    p_can.add_argument("--pr", type=int, required=True, help="Nomor PR yang dibatalkan")
    p_can.add_argument("--preset", default=str(DEFAULT_PRESET_PATH), help="Path file preset JSON")
    p_can.set_defaults(func=cmd_cancel)

    p_fast = sub.add_parser("fast-track", help="Mode cepat 1-Gate (butuh --allow-push & --confirm-publish)")
    p_fast.add_argument("--repo", default=".", help="Path root repositori Git")
    p_fast.add_argument("--article", required=True, help="Path berkas artikel Markdown")
    p_fast.add_argument("--branch", default="", help="Nama branch (opsional)")
    p_fast.add_argument("--preset", default=str(DEFAULT_PRESET_PATH), help="Path file preset JSON")
    p_fast.add_argument("--allow-push", action="store_true", help="Izinkan push & pembuatan PR")
    p_fast.add_argument("--confirm-publish", action="store_true", help="Persetujuan publikasi eksplisit")
    p_fast.add_argument("--timeout", type=int, default=180, help="Batas tunggu Netlify (detik)")
    p_fast.set_defaults(func=cmd_fast_track)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        return args.func(args)
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
