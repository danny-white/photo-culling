#!/usr/bin/env python3
"""Make the four-column JPEG contact sheet."""

import argparse

from PIL import Image, ImageDraw, ImageFont

from render import HERE, OUT, photos

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans"
WIDTH = 620
GAP = 12
BACKGROUND = "#191919"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--v3", action="store_true", help="compare v2 and v3")
    args = parser.parse_args()

    title_font = ImageFont.truetype(f"{FONT}-Bold.ttf", 30)
    label_font = ImageFont.truetype(f"{FONT}.ttf", 22)
    headings = ("Plain (today)", "PC Auto v1", "PC Auto v2", "Lightroom Auto")
    suffixes = ("plain", "auto", "auto2")
    version = 2
    if args.v3:
        headings = ("Plain", "PC Auto v2", "PC Auto v3", "Lightroom Auto")
        suffixes = ("plain", "auto2", "auto3")
        version = 3
    rows = []
    for name, photo in photos():
        paths = [OUT / f"{name}-{suffix}.jpg" for suffix in suffixes]
        paths.append(HERE / "lr" / photo["lightroom_name"])
        images = []
        for path in paths:
            with Image.open(path) as image:
                thumb = image.convert("RGB")
                thumb.thumbnail((WIDTH, 480), Image.Resampling.LANCZOS)
                images.append(thumb)
        height = max(image.height for image in images)
        note = photo["why"]
        rows.append((f"{name}  ·  {photo['shoot_folder'].split('/')[-1]}  ·  {note}", images, height))

    sheet = Image.new("RGB", (WIDTH * 4 + GAP * 5, 64 + sum(height + 52 for _, _, height in rows)),
                      BACKGROUND)
    draw = ImageDraw.Draw(sheet)
    for column, title in enumerate(headings):
        draw.text((GAP + column * (WIDTH + GAP) + WIDTH // 2, 32), title,
                  font=title_font, fill="#f1f1f1", anchor="mm")

    y = 64
    for label, images, height in rows:
        draw.text((GAP, y + 6), label, font=label_font, fill="#d2d2d2")
        for column, image in enumerate(images):
            x = GAP + column * (WIDTH + GAP) + (WIDTH - image.width) // 2
            sheet.paste(image, (x, y + 40 + (height - image.height) // 2))
        y += height + 52
    sheet.save(OUT / f"comparison-v{version}.jpg", quality=92)


if __name__ == "__main__":
    main()
