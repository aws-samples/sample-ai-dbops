#!/usr/bin/env python3
"""Render the unified console workshop into site/ (Korean) and site/en/ (English).
Refuses missing screenshots, unpublished releases and account-specific text."""
import argparse
import hashlib
import html
import json
from pathlib import Path
import re
import shutil

import markdown
from PIL import Image

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
# Files a participant downloads or applies during the workshop: published next to the page under files/.
# name on the site -> source. The Grafana helper is the repository's own script, copied at build time.
DOWNLOADS = {
    "shop-sample.yaml": HERE / "files" / "shop-sample.yaml",
    "cleanup-db-users.sh": HERE / "files" / "cleanup-db-users.sh",
    "open-grafana.sh": REPO / "installer" / "console" / "host" / "open-grafana.sh",
}
URL_RE = re.compile(r"https://[a-z0-9-]+\.cloudfront\.net/unified-console-releases/[a-f0-9]{20}/quick-create\.json")
MAX_WIDTH = 1600
# Values that must not reach the public page. The example account ID used in the screenshots and text is 111122223333.
EXAMPLE_ACCOUNT = "111122223333"
FORBIDDEN = (
    (re.compile(r"(?<![0-9A-Za-z-])\d{12}(?![0-9A-Za-z])"), "12-digit number (use 111122223333 for an account ID)"),
    (re.compile(r"[A-Za-z0-9._+-]+@amazon\.com"), "amazon.com e-mail address"),
    (re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|PRIVATE KEY"), "credential-shaped text"),
    (re.compile(r"\bd[a-z0-9]{13}\.cloudfront\.net"), "real CloudFront domain (the download link comes from the release manifest)"),
)


def check_text(name: str, text: str) -> None:
    for pattern, what in FORBIDDEN:
        for found in pattern.findall(text):
            if found == EXAMPLE_ACCOUNT or found == "d111111abcdef8.cloudfront.net":
                continue
            raise ValueError(f"{name}: {what}: {found}")


# The two languages of the workshop. Korean is the source: pages/*.md with the screenshots of the Korean console in
# assets/. English is pages/en/*.md (the same chapters, the same structure) with the screenshots of the English
# console in assets/en/ under the same file names. Each page links to the other language.
LANGUAGES = {
    "ko": {"pages": "pages", "assets": "assets", "out": "", "other": ("en/index.html", "English"),
           "words": {"LANG": "ko", "TITLE": "AI DBOps 통합 콘솔 워크샵", "HEADING": "AI DBOps 통합 콘솔",
                     "FLOW": "콘솔 만들기 → 모니터링 설치 → AI 장애 대응 → 중앙 관리 → 정리", "NAV_TITLE": "실습 순서",
                     "NAV_NOTE": "빨간 박스가 안내 위치입니다.<br>이미지를 클릭하면 크게 볼 수 있습니다.",
                     "TOP_LABEL": "맨 위로 이동", "TOP": "맨 위로", "ZOOM_LABEL": "스크린샷 확대", "CLOSE": "닫기", "ZOOM": "확대"},
           "download": "설치 템플릿 다운로드 · quick-create.json", "release": "릴리스"},
    "en": {"pages": "pages/en", "assets": "assets/en", "out": "en", "other": ("../index.html", "한국어"),
           "words": {"LANG": "en", "TITLE": "AI DBOps unified console workshop", "HEADING": "AI DBOps unified console",
                     "FLOW": "Create the console → install monitoring → AI incident response → central management → cleanup",
                     "NAV_TITLE": "Workshop steps",
                     "NAV_NOTE": "A red box marks the place a step refers to.<br>Click an image to enlarge it.",
                     "TOP_LABEL": "Back to top", "TOP": "Top", "ZOOM_LABEL": "Enlarged screenshot", "CLOSE": "Close", "ZOOM": "enlarge"},
           "download": "Download the installation template · quick-create.json", "release": "Release"},
}


def chapters(language: str = "ko") -> list[Path]:
    pages = sorted((HERE / LANGUAGES[language]["pages"]).glob("*.md"))
    numbers = [int(page.name[:2]) for page in pages]
    if numbers != list(range(len(pages))):
        raise ValueError(f"Chapter files must be numbered 00, 01, ... without gaps: {[p.name for p in pages]}")
    if [page.name for page in pages] != [page.name for page in sorted((HERE / "pages").glob("*.md"))]:
        raise ValueError(f"{LANGUAGES[language]['pages']}: the chapters must be the same files as pages/")
    return pages


def build(manifest_path: Path, english_screenshots: str = "auto") -> None:
    """english_screenshots: "required" (every screenshot must exist in assets/en/), "fallback" (a missing one is
    replaced by the Korean screenshot - for a preview, never for publishing), "skip" (Korean only), or "auto":
    "required" once assets/en/ has screenshots, "skip" (with a notice) while it has none."""
    if english_screenshots == "auto":
        english_screenshots = "required" if any((HERE / LANGUAGES["en"]["assets"]).glob("*.png")) else "skip"
        if english_screenshots == "skip":
            print("English is not built: assets/en/ has no screenshots yet (--english-screenshots fallback for a preview)")
    manifest = json.loads(manifest_path.read_text())
    if not manifest.get("published") or manifest.get("superseded"):
        raise ValueError("Use a published, current release manifest")
    url = manifest["template_download_url"]
    if not URL_RE.fullmatch(url):
        raise ValueError("Unexpected template download URL")
    # The page and the release files are served from the same origin, so the downloads get absolute links
    # (a participant runs curl with them on the console host).
    files_url = url.split("/unified-console-releases/")[0] + "/files"
    # The two stack parameters an operator replaces when updating an existing console to this release.
    artifact_url = f'{manifest["download_origin"]}/{manifest["prefix"]}/unified-console.tgz'
    if not re.fullmatch(r"[0-9a-f]{64}", manifest["archive_sha256"]) or not artifact_url.startswith(files_url[:-len("/files")]):
        raise ValueError("Release manifest has no usable archive URL or SHA256")
    cleanup_sha256 = hashlib.sha256(DOWNLOADS["cleanup-db-users.sh"].read_bytes()).hexdigest()
    site = HERE / "site"
    if site.exists():
        shutil.rmtree(site)
    site.mkdir()
    (site / "files").mkdir()
    for name, origin in DOWNLOADS.items():
        data = origin.read_bytes()
        check_text(f"files/{name}", data.decode("utf-8"))
        (site / "files" / name).write_bytes(data)
    languages = [language for language in LANGUAGES if language == "ko" or english_screenshots != "skip"]
    built = [render(language, site, manifest, url, files_url, artifact_url, cleanup_sha256,
                    fallback=english_screenshots == "fallback", link=len(languages) > 1) for language in languages]
    (site / "release.json").write_text(json.dumps(
        {"release_id": manifest["release_id"], "template_download_url": url}, indent=2) + "\n")
    print(f"Built {', '.join(built)}, {len(DOWNLOADS)} files: {site / 'index.html'}")


def render(language: str, site: Path, manifest: dict, url: str, files_url: str, artifact_url: str, cleanup_sha256: str,
           fallback: bool, link: bool) -> str:
    """One language of the workshop into site/<out>/. link: the page links to the other language (when it is built too).
    Returns a one-line summary."""
    spec = LANGUAGES[language]
    assets = HERE / spec["assets"]
    download = (f'<a class="download" href="{html.escape(url)}" target="_blank" rel="noopener" '
                f'download="quick-create.json">{spec["download"]}</a>'
                f'<p class="release">{spec["release"]} {manifest["release_id"]}</p>')
    sections, nav = [], []
    used_images: set[Path] = set()
    image_sizes: dict[str, tuple[int, int]] = {}
    borrowed: list[str] = []
    for page in chapters(language):
        raw = page.read_text(encoding="utf-8")
        check_text(f"{spec['pages']}/{page.name}", raw)
        text = (raw.replace("{{DOWNLOAD}}", download).replace("{{RELEASE}}", manifest["release_id"])
                .replace("{{FILES}}", files_url)
                .replace("{{ARTIFACT_URL}}", artifact_url).replace("{{ARTIFACT_SHA256}}", manifest["archive_sha256"])
                .replace("{{CLEANUP_SHA256}}", cleanup_sha256))
        if "{{" in re.sub(r"`[^`]*`|```.*?```", "", text, flags=re.S):
            raise ValueError(f"{page.name}: unknown placeholder")
        section_id = page.stem
        title = text.splitlines()[0].removeprefix("# ")
        for image in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", text):
            # every language writes ../assets/<name>.png; the file comes from this language's screenshots
            if not re.fullmatch(r"\.\./assets/[A-Za-z0-9._-]+\.png", image):
                raise ValueError(f"{page.name}: screenshots are written as ../assets/<name>.png: {image}")
            source = assets / Path(image).name
            if not source.is_file() and fallback and (HERE / "assets" / source.name).is_file():
                source = HERE / "assets" / source.name
                borrowed.append(source.name)
            if not source.is_file():
                raise ValueError(f"{spec['pages']}/{page.name}: missing screenshot: {spec['assets']}/{Path(image).name}")
            with Image.open(source) as im:
                if im.width > MAX_WIDTH:
                    raise ValueError(f"Screenshot too wide ({im.width}px): {image}")
                image_sizes[source.name] = im.size
            used_images.add(source)
        rendered = markdown.markdown(text, extensions=["tables", "fenced_code", "sane_lists"])
        rendered = rendered.replace('src="../assets/', 'src="assets/')
        # Reserve the image's space before lazy loading so chapter anchors stay put.
        rendered = re.sub(
            r'src="assets/([^"]+)"',
            lambda match: (f'src="assets/{match[1]}" '
                           f'width="{image_sizes[match[1]][0]}" height="{image_sizes[match[1]][1]}"'),
            rendered,
        )
        rendered = rendered.replace("<img ", '<img loading="lazy" ')
        # Number the h2 headings so the side menu can link to the steps inside a chapter.
        steps: list[str] = []

        def anchor(match: re.Match) -> str:
            steps.append(f'<a class="step" href="#{section_id}-{len(steps) + 1}">{match[1]}</a>')
            return f'<h2 id="{section_id}-{len(steps)}">{match[1]}</h2>'

        rendered = re.sub(r"<h2>(.*?)</h2>", anchor, rendered)
        nav.append(f'<div class="chapter"><a class="chapter-link" href="#{section_id}">{html.escape(title)}</a>'
                   f'<div class="steps">{"".join(steps)}</div></div>')
        sections.append(f'<section id="{section_id}">{rendered}</section>')
    unused = sorted(p.name for p in assets.glob("*.png") if p not in used_images)
    if unused:
        raise ValueError(f"{spec['assets']}: screenshots not used by any chapter (delete them or reference them): {unused}")
    source = (HERE / "template.html").read_text(encoding="utf-8")
    source = source.replace("{{NAV}}", "".join(nav)).replace("{{CONTENT}}", "\n".join(sections))
    other, name = spec["other"]
    switch = f'<a class="lang" href="{other}" hreflang="{"en" if language == "ko" else "ko"}">{name}</a>' if link else ""
    words = {**spec["words"], "SWITCH": switch}
    for key, value in words.items():
        source = source.replace("{{" + key + "}}", value)
    if "{{" in source:
        raise ValueError("template.html: a place was not filled")
    check_text(f"rendered page ({language})", source.replace(files_url[:-len("/files")], ""))
    out = site / spec["out"]
    (out / "assets").mkdir(parents=True, exist_ok=True)
    for image in used_images:
        shutil.copyfile(image, out / "assets" / image.name)
    (out / "index.html").write_text(source, encoding="utf-8")
    note = f" ({len(borrowed)} Korean screenshots borrowed)" if borrowed else ""
    return f"{language}: {len(sections)} chapters, {len(used_images)} screenshots{note}"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-manifest", type=Path, required=True)
    parser.add_argument("--english-screenshots", choices=("auto", "required", "fallback", "skip"), default="auto",
                        help="auto: build English when assets/en has screenshots (then every one is required). "
                             "required: every screenshot exists in assets/en (for publishing). fallback: use the Korean "
                             "screenshot where the English one is missing (preview only). skip: build Korean only")
    args = parser.parse_args()
    build(args.release_manifest, args.english_screenshots)


if __name__ == "__main__":
    main()
