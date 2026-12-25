#!/usr/bin/env python3
"""Turn a "Spool Submission" issue into a content/portfolio entry plus photos.

Usage: spool_from_issue.py <issue.json> <output-dir>

<issue.json> is the output of
    gh issue view N --json number,title,body,createdAt
Run from the repository root. Writes to <output-dir>:
    files/        copy of the created files (on success)
    result.json   title of the entry (on success)
    warnings.md   things the reviewer should check (on success)
    errors.md     problems the submitter has to fix (on failure, exit status 2)

The issue text is untrusted input: it is only ever parsed, never executed.
"""

import io
import json
import re
import sys
import unicodedata
import urllib.request
from pathlib import Path

from PIL import Image, ImageOps

# Labels as they appear in .github/ISSUE_TEMPLATE/spool-submission.yml
LABELS = {
    "brand": "Brand",
    "filament": "Filament type / name",
    "color": "Color",
    "advertised_weight": "Advertised filament weight (g)",
    "empty_weight": "Empty spool weight (g)",
    "spool_type": "Spool type",
    "print_temp": "Printing temperature (°C)",
    "bed_temp": "Bed temperature (°C)",
    "outer_diameter": "Outside diameter (mm)",
    "height": "Height / width (mm)",
    "hole_diameter": "Hole diameter (mm)",
    "photos": "Photos",
    "extra": "Additional notes",
}
SPOOL_TYPES = ("cardboard", "light_plastic", "dark_plastic")

# Values outside of these ranges are accepted, but pointed out to the reviewer.
USUAL = {
    "advertised_weight": (100, 10000),
    "empty_weight": (20, 1000),
    "outer_diameter": (80, 400),
    "height": (15, 200),
    "hole_diameter": (10, 120),
    "print_temp": (150, 450),
    "bed_temp": (0, 160),
}

CONTENT = Path("content/portfolio")
IMAGES = Path("static/img/portfolio")
PHOTO_URL = re.compile(
    r"https://(?:github\.com/user-attachments/assets/[0-9a-fA-F-]+"
    r"|user-images\.githubusercontent\.com/[\w./-]+)"
)
IMAGE_MARKUP = re.compile(r"!\[[^\]]*\]\([^)]*\)|<img\b[^>]*>", re.I)
MAX_PHOTOS = 8
MAX_NAME = 60
MAX_NOTES = 3000
MAX_BYTES = 25 * 1024 * 1024
MAX_SIDE = 2048


def parse_form(body):
    """Split the issue body into {field id: value}; only known headings count."""
    ids = {label: key for key, label in LABELS.items()}
    fields, current = {}, None
    for line in body.replace("\r\n", "\n").split("\n"):
        key = ids.get(line[4:].strip()) if line.startswith("### ") else None
        if key and key not in fields:
            current = key
            fields[key] = []
        elif current:
            fields[current].append(line)
    out = {}
    for key in LABELS:
        value = "\n".join(fields.get(key, [])).strip()
        out[key] = "" if value == "_No response_" else value
    return out


def one_line(text):
    text = "".join(c if c.isprintable() else " " for c in text)
    return " ".join(text.split())


def clean_name(text):
    """Reduce a name to harmless characters.

    It ends up in the commit message and the PR title, where GitHub would act
    on things like "Closes #12", "@somebody" or "[skip ci]".
    """
    text = "".join(c if c.isalnum() or c in " +-.,/()&'%" else " " for c in one_line(text))
    text = re.sub(r"\bGH-(?=\d)", "GH ", text, flags=re.I)  # GH-12 means #12
    return " ".join(text.split())[:MAX_NAME].strip()


def fmt(number):
    return f"{number:.1f}".rstrip("0").rstrip(".")


def parse_number(text, units):
    """'200', '6,5 cm', '1 kg' -> float in the base unit, None if unclear."""
    m = re.fullmatch(r"~?\s*(\d+(?:[.,]\d+)?)\s*([a-zA-Z]*)\.?", one_line(text))
    if not m or m.group(2).lower() not in units:
        return None
    return float(m.group(1).replace(",", ".")) * units[m.group(2).lower()]


def parse_temps(text):
    """'200-240 °C' -> [200, 240], '60' -> [60], None if unclear."""
    text = re.sub(r"°\s*C?|\bC\b|(?<=\d)C\b", " ", one_line(text), flags=re.I)
    m = re.fullmatch(r"\s*(\d{1,3})\s*(?:(?:-|–|—|to)\s*(\d{1,3}))?\s*", text)
    if not m:
        return None
    return sorted({int(g) for g in m.groups() if g})


def slugify(text):
    text = text.replace("+", " plus ")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:80].strip("-")


def clean_notes(text):
    """Turn the notes into plain text: no links, images, HTML or shortcodes."""
    text = IMAGE_MARKUP.sub("", text)[:MAX_NOTES]
    text = "".join(c for c in text if c == "\n" or c.isprintable())
    text = re.sub(r"([\\`*_\[\]<>{}#!|~&@])", r"\\\1", text)
    # Stop bare addresses from becoming links.
    text = text.replace("://", ":\\/\\/")
    text = re.sub(r"\bwww\.", lambda m: m.group()[:-1] + "\\.", text, flags=re.I)
    text = "\n".join(line.strip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def download_photo(url):
    request = urllib.request.Request(url, headers={"User-Agent": "spool-submission"})
    with urllib.request.urlopen(request, timeout=60) as response:
        data = response.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError("file is too large")
    image = Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP", "GIF"))
    # Bake in the rotation; re-saving also drops EXIF, including GPS position.
    image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA", "P"):
        image = image.convert("RGBA")
        white = Image.new("RGBA", image.size, "white")
        image = Image.alpha_composite(white, image)
    icc = image.info.get("icc_profile") if image.mode == "RGB" else None
    image = image.convert("RGB")
    image.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    out = io.BytesIO()
    image.save(out, "JPEG", quality=85, optimize=True, icc_profile=icc)
    return out.getvalue()


def build(issue):
    """Return (title, {path: bytes}, warnings, errors)."""
    form = parse_form(issue["body"] or "")
    errors, warnings, numbers, temps = [], [], {}, {}

    brand, filament, color = (clean_name(form[k]) for k in ("brand", "filament", "color"))
    for key, value in (("brand", brand), ("filament", filament)):
        if not value:
            errors.append(f"**{LABELS[key]}** is missing.")

    grams = {"": 1, "g": 1, "gr": 1, "grams": 1, "kg": 1000}
    millimetres = {"": 1, "mm": 1, "cm": 10}
    for key, units, example in (
        ("advertised_weight", grams, "1000"),
        ("empty_weight", grams, "215"),
        ("outer_diameter", millimetres, "200"),
        ("height", millimetres, "67"),
        ("hole_diameter", millimetres, "54"),
    ):
        numbers[key] = parse_number(form[key], units)
        if not numbers[key]:
            errors.append(f"**{LABELS[key]}** should be a single number, e.g. `{example}`.")

    for key, example in (("print_temp", "200-240"), ("bed_temp", "60-80")):
        if key == "bed_temp" and not form[key]:
            warnings.append("Bed temperature was not provided.")
            continue
        temps[key] = parse_temps(form[key])
        if not temps[key]:
            errors.append(
                f"**{LABELS[key]}** should be a number or a range, e.g. `{example}`."
            )

    spool_type = (form["spool_type"].split() or [""])[0]
    if spool_type not in SPOOL_TYPES:
        errors.append(f"**{LABELS['spool_type']}** should be one of: {', '.join(SPOOL_TYPES)}.")

    urls = list(dict.fromkeys(PHOTO_URL.findall(form["photos"] + "\n" + form["extra"])))
    if not urls:
        errors.append("**Photos**: no attached photo found, please drag and drop at least one.")
    if len(urls) > MAX_PHOTOS:
        warnings.append(f"Only the first {MAX_PHOTOS} of {len(urls)} photos were used.")
    photos = []
    for i, url in enumerate(urls[:MAX_PHOTOS], 1):
        try:
            photos.append(download_photo(url))
        except Exception as e:  # network, unsupported format, broken file
            print(f"photo {i}: {type(e).__name__}: {e}", file=sys.stderr)
            errors.append(f"**Photos**: attachment {i} could not be read as a JPEG/PNG image.")

    if errors:
        return None, {}, warnings, errors

    for key, (low, high) in USUAL.items():
        values = temps.get(key) or ([numbers[key]] if key in numbers else [])
        if any(not low <= v <= high for v in values):
            warnings.append(f"{LABELS[key]}: unusual value {', '.join(map(fmt, values))}.")
    if numbers["hole_diameter"] >= numbers["outer_diameter"]:
        warnings.append("The hole is not smaller than the outside diameter.")

    grams_total = numbers["advertised_weight"]
    weight = f"{fmt(grams_total / 1000)}kg" if grams_total >= 1000 and grams_total % 100 == 0 \
        else f"{fmt(grams_total)}g"
    title = " ".join(filter(None, (brand, filament, color, weight)))

    base = slugify(f"{brand} {filament} {color} {fmt(grams_total)}g")
    slug, n = base, 1
    while (CONTENT / f"spool-{slug}.md").exists() or \
            list(IMAGES.glob(f"spool_{slug.replace('-', '_')}*")):
        n += 1
        slug = f"{base}-v{n}"
    if n > 1:
        warnings.append(f"Possible duplicate: files named `spool-{base}` already exist.")

    files, names = {}, []
    for i, data in enumerate(photos, 1):
        suffix = f"_{i}" if len(photos) > 1 else ""
        names.append(f"spool_{slug.replace('-', '_')}{suffix}.jpg")
        files[IMAGES / names[-1]] = data

    def temp(key):
        return " – ".join(f"{t} C" for t in temps[key])

    lines = [
        "+++",
        "draft = false",
        f'image = "img/portfolio/{names[0]}"',
        "showonlyimage = false",
        f'date = "{issue["createdAt"][:10]}"',
        f"title = {json.dumps(title, ensure_ascii=False)}",
        "[params]",
        f"  spool_type = '{spool_type}'",
        "+++",
        "",
        f"* Printing temp: {temp('print_temp')}",
    ]
    if "bed_temp" in temps:
        lines.append(f"* Bed temp: {temp('bed_temp')}")
    lines += [
        f"* Empty spool weight: {fmt(numbers['empty_weight'])} g",
        f"* Advertised filament weight: {fmt(grams_total)} g",
        f"* Outside Diameter: {fmt(numbers['outer_diameter'])} mm",
        f"* Height: {fmt(numbers['height'])} mm",
        f"* Hole Diameter: {fmt(numbers['hole_diameter'])} mm",
        "<!--more-->",
        "",
    ]
    notes = clean_notes(form["extra"])
    if notes:
        lines += [notes, ""]
    lines += [f"![image](/img/portfolio/{name})" for name in names]
    files[CONTENT / f"spool-{slug}.md"] = ("\n".join(lines) + "\n").encode()
    return title, files, warnings, errors


def main():
    issue = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    out = Path(sys.argv[2])
    out.mkdir(parents=True, exist_ok=True)

    title, files, warnings, errors = build(issue)
    if errors:
        (out / "errors.md").write_text("".join(f"- {e}\n" for e in errors), encoding="utf-8")
        print("\n".join(errors), file=sys.stderr)
        return 2
    for path, data in files.items():
        path.write_bytes(data)
        copy = out / "files" / path
        copy.parent.mkdir(parents=True, exist_ok=True)
        copy.write_bytes(data)
        print(f"wrote {path} ({len(data)} bytes)")
    (out / "warnings.md").write_text("".join(f"- {w}\n" for w in warnings), encoding="utf-8")
    (out / "result.json").write_text(json.dumps({"title": title}), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
