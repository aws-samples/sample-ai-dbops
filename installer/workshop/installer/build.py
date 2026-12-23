#!/usr/bin/env python3
"""Render the participant workshop. Refuse missing screenshots or unpublished releases."""
import argparse
import html
import json
from pathlib import Path
import re
import shutil

import markdown
from PIL import Image

HERE = Path(__file__).resolve().parent


def build(manifest_path):
    manifest = json.loads(manifest_path.read_text())
    if not manifest.get("published") or manifest.get("superseded"):
        raise ValueError("Use a published, current release manifest")
    url = manifest["template_download_url"]
    if not re.fullmatch(r"https://[a-z0-9-]+\.cloudfront\.net/installer-releases/[a-f0-9]{20}/quick-create\.json", url):
        raise ValueError("Unexpected template download URL")
    download = (f'<a class="download" href="{html.escape(url)}" target="_blank" rel="noopener" '
                'download="quick-create.json">설치 템플릿 다운로드 · quick-create.json</a>'
                f'<p class="release">릴리스 {manifest["release_id"]}</p>')
    sections, nav = [], []
    used_images = set()
    image_sizes = {}
    for page in sorted((HERE / "pages").glob("*.md")):
        text = page.read_text().replace("{{DOWNLOAD}}", download)
        section_id = page.stem
        title = text.splitlines()[0].removeprefix("# ")
        nav.append(f'<a href="#{section_id}">{html.escape(title)}</a>')
        for image in re.findall(r"!\[[^\]]*\]\(([^)]+)\)", text):
            source = (page.parent / image).resolve()
            if not source.is_relative_to(HERE / "assets") or not source.is_file():
                raise ValueError(f"Missing or non-workshop screenshot: {image}")
            with Image.open(source) as im:
                if im.width > 1600:
                    raise ValueError(f"Screenshot too wide: {image}")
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
        sections.append(f'<section id="{section_id}">{rendered}</section>')
    source = (HERE / "template.html").read_text()
    source = source.replace("{{NAV}}", "".join(nav)).replace("{{CONTENT}}", "\n".join(sections))
    site = HERE / "site"
    if site.exists():
        shutil.rmtree(site)
    site.mkdir()
    (site / "assets").mkdir(exist_ok=True)
    for image in used_images:
        shutil.copyfile(image, site / "assets" / image.name)
    (site / "index.html").write_text(source)
    (site / "release.json").write_text(json.dumps(
        {"release_id": manifest["release_id"], "template_download_url": url}, indent=2) + "\n")
    print(f"Built {len(sections)} chapters, {len(used_images)} screenshots: {site / 'index.html'}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release-manifest", type=Path, required=True)
    build(parser.parse_args().release_manifest)


if __name__ == "__main__":
    main()
