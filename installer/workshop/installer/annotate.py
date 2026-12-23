#!/usr/bin/env python3
"""Crop real CUA screenshots, cover sensitive fields, and mark controls in red."""
import argparse
import json
from pathlib import Path
from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--raw", type=Path, required=True)
    p.add_argument("--spec", type=Path, default=HERE / "annotations.json")
    args = p.parse_args()
    specs = json.loads(args.spec.read_text())
    for name, spec in specs.items():
        image = Image.open(args.raw / name).convert("RGB")
        draw = ImageDraw.Draw(image)
        for box in spec.get("masks", []):
            draw.rectangle(box, fill="#d6dee8")
        for box in spec["boxes"]:
            draw.rectangle(box, outline="#ec202e", width=4)
        image = image.crop(spec["crop"])
        if image.width > 1600:
            image = image.resize((1600, round(image.height * 1600 / image.width)), Image.Resampling.LANCZOS)
        image.save(HERE / "assets" / name, optimize=True)
        print(name, image.size)


if __name__ == "__main__":
    main()
