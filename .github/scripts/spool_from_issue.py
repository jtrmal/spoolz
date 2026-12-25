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
import time
import unicodedata
import urllib.request
from pathlib import Path

from PIL import Image, ImageCms, ImageOps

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
GRAMS = {"": 1, "g": 1, "gr": 1, "gram": 1, "grams": 1, "kg": 1000}
MILLIMETRES = {"": 1, "mm": 1, "cm": 10}
SPOOL_TYPES = ("cardboard", "light_plastic", "dark_plastic")

# Values outside of these ranges are accepted, but pointed out to the reviewer.
USUAL = {
    "advertised_weight": (100, 10000),
    "empty_weight": (20, 1000),
    "outer_diameter": (80, 400),
    "height": (15, 120),
    "hole_diameter": (10, 120),
    "print_temp": (150, 350),
    "bed_temp": (0, 120),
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
    """Split the issue body into {field id: value}; only known headings count.

    Also returns the labels that occur more than once (the first one wins).
    """
    ids = {label: key for key, label in LABELS.items()}
    fields, repeated, current = {}, [], None
    body = body.replace("\r\n", "\n")
    # HTML comments are invisible in the issue, so do not take values from them.
    body = re.sub(r"<!--.*?(?:-->|\Z)", "", body, flags=re.S)
    for line in body.split("\n"):
        key = ids.get(line[4:].strip()) if line.startswith("### ") else None
        if key and key in fields:
            repeated.append(LABELS[key])
        if key and key not in fields:
            current = key
            fields[key] = []
        elif current:
            fields[current].append(line)
    out = {}
    for key in LABELS:
        value = "\n".join(fields.get(key, [])).strip()
        out[key] = "" if value == "_No response_" else value
    return out, repeated


def one_line(text):
    text = unicodedata.normalize("NFC", text)
    text = "".join(c if c.isprintable() else " " for c in text)
    return " ".join(text.split())


def clean_name(text):
    """Reduce a name to harmless characters.

    It ends up in the commit message and the PR title, where GitHub would act
    on things like "Closes #12", "@somebody" or "[skip ci]".
    """
    text = "".join(
        c if c.isalnum() or c in " +-.,/()&'%" or unicodedata.category(c) in ("Mn", "Mc") else " "
        for c in one_line(text)
    )
    text = re.sub(r"GH-(?=\d)", "GH ", text, flags=re.I)  # GH-12 means #12
    return " ".join(text.split())[:MAX_NAME].strip()


def fmt(number):
    return f"{number:.1f}".rstrip("0").rstrip(".")


def parse_number(text, units, minimum):
    """'200', '6,5 cm', '1 kg' -> float in the base unit, None if unclear."""
    text = unicodedata.normalize("NFKC", one_line(text)).lower()
    text = re.sub(r"\s*\([^()]*\)$", "", text)  # "1000 g (1 kg)"
    text = re.sub(r"^(?:~|≈|ø|±|\+/?-|ca\b\.?|approx\b\.?)\s*", "", text)
    text = re.sub(r"(?<=\d) (?=\d{3}\b)", "", text)  # "1 000"
    m = re.fullmatch(r"(\d{1,5}(?:[.,]\d{1,3})?)\s*([a-z]*)\.?", text)
    if not m or m.group(2) not in units:
        return None
    number, unit = m.groups()
    if units is GRAMS and unit != "kg" and re.fullmatch(r"\d{1,2}[.,]\d{3}", number):
        number = re.sub(r"[.,]", "", number)  # "1,000 g" is a thousand
    value = float(number.replace(",", ".")) * units[unit]
    return value if value >= minimum else None


def parse_temps(text):
    """'200-240 °C' -> [200, 240], '60' -> [60], None if unclear."""
    text = one_line(text).replace("º", "°").replace("˚", "°").replace("−", "-")
    text = text.replace("*", " ")  # "210*C"
    text = unicodedata.normalize("NFKC", text).lower().rstrip(". ")
    text = re.sub(r"^(?:~|≈|ca\b\.?|approx\b\.?)\s*", "", text)
    text = re.sub(r"°|celsius|degrees?|\bdeg\b|(?<![a-z])c\b", " ", text)
    m = re.fullmatch(r"\s*(\d{1,3})\s*(?:(?:-|–|—|~|/|to)\s*(\d{1,3}))?\s*", text)
    if not m:
        return None
    return sorted({int(g) for g in m.groups() if g})


def slugify(text):
    text = text.replace("+", " plus ")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:80].strip("-")


def similar_entries(brand, filament):
    """Existing entries whose name starts with the same brand and filament."""
    wanted = slugify(f"{brand} {filament}").replace("-", "")
    found = []
    for path in sorted(CONTENT.glob("*.md")):
        name = re.sub(r"^spool-", "", slugify(path.stem)).replace("-", "")
        if wanted and name.startswith(wanted):
            found.append(path.name)
    return found


def clean_notes(text):
    """Turn the notes into plain text: no links, images, HTML or shortcodes."""
    text = IMAGE_MARKUP.sub("", text)[:MAX_NOTES]
    text = "".join(c if c == "\n" or c.isprintable() else " " for c in text)
    text = re.sub(r"([\\`*_\[\]<>{}#!|~&@])", r"\\\1", text)
    # Stop bare addresses from becoming links.
    text = text.replace("://", ":\\/\\/")
    text = re.sub(r"\bwww\.", lambda m: m.group()[:-1] + "\\.", text, flags=re.I)
    lines = []
    for line in text.split("\n"):
        line = line.strip()
        if re.fullmatch(r"[-=]+", line):  # would turn the previous line into a heading
            line = "\\" + line
        lines.append(line)
    text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    # Keep the submitter's line breaks.
    return re.sub(r"(?<=[^\n])\n(?=[^\n])", "  \n", text)


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": "spool-submission"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                data = response.read(MAX_BYTES + 1)
            break
        except OSError as e:
            code = getattr(e, "code", 500)
            if attempt == 2 or 400 <= code < 500:
                raise
            time.sleep(5)
    if len(data) > MAX_BYTES:
        raise ValueError("file is too large")
    return data


def to_srgb(image):
    """Convert to plain sRGB, so that no submitted colour profile is kept."""
    icc = image.info.get("icc_profile")
    if icc and image.mode == "RGB":
        try:
            image = ImageCms.profileToProfile(
                image, ImageCms.ImageCmsProfile(io.BytesIO(icc)), ImageCms.createProfile("sRGB")
            )
        except (ImageCms.PyCMSError, OSError):
            pass  # broken profile: use the colours as they are
    return image.convert("RGB")


def convert_photo(data):
    image = Image.open(io.BytesIO(data), formats=("JPEG", "PNG", "WEBP", "GIF"))
    image = ImageOps.exif_transpose(image)
    if image.mode in ("RGBA", "LA", "P"):
        image = image.convert("RGBA")
        white = Image.new("RGBA", image.size, "white")
        image = Image.alpha_composite(white, image)
    image = to_srgb(image)
    image.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    # Copy only the pixels: no EXIF (GPS position), comments or profiles.
    clean = Image.new("RGB", image.size)
    clean.paste(image)
    out = io.BytesIO()
    clean.save(out, "JPEG", quality=85, optimize=True)
    return out.getvalue()


def build(issue):
    """Return (title, {path: bytes}, warnings, errors)."""
    form, repeated = parse_form(issue["body"] or "")
    errors, warnings, numbers, temps = [], [], {}, {}
    if repeated:
        warnings.append("Repeated headings, only the first value was used: "
                        + ", ".join(dict.fromkeys(repeated)) + ".")

    brand, filament, color = (clean_name(form[k]) for k in ("brand", "filament", "color"))
    for key, value in (("brand", brand), ("filament", filament)):
        if not value:
            errors.append(f"**{LABELS[key]}** is missing.")

    for key, units, example in (
        ("advertised_weight", GRAMS, "1000"),
        ("empty_weight", GRAMS, "215"),
        ("outer_diameter", MILLIMETRES, "200"),
        ("height", MILLIMETRES, "67"),
        ("hole_diameter", MILLIMETRES, "54"),
    ):
        # Less than 10 g is a mix-up of units, less than 5 mm likewise.
        numbers[key] = parse_number(form[key], units, 10 if units is GRAMS else 5)
        if numbers[key] is None:
            unit = "grams" if units is GRAMS else "millimetres"
            errors.append(
                f"**{LABELS[key]}** should be a single number in {unit}, e.g. `{example}`. "
                "Anything else can go to the additional notes."
            )

    for key, example in (("print_temp", "200-240"), ("bed_temp", "")):
        temps[key] = parse_temps(form[key])
        if temps[key]:
            continue
        if key == "bed_temp":  # optional, so leave it out rather than reject
            del temps[key]
            given = clean_name(form[key])
            warnings.append(
                f"Bed temperature was left out, the submitter wrote: {given}."
                if given else "Bed temperature was not provided."
            )
        else:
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
    photos, unreadable = [], []
    for i, url in enumerate(urls[:MAX_PHOTOS], 1):
        try:
            photos.append(convert_photo(fetch(url)))
        except Exception as e:  # network, unsupported format, broken file
            print(f"photo {i}: {type(e).__name__}: {e}", file=sys.stderr)
            unreadable.append(f"attachment {i} could not be read as a JPEG/PNG image.")
    if photos:
        warnings += [f"Photos: {u}" for u in unreadable]
    else:
        errors += [f"**Photos**: {u}" for u in unreadable]

    if errors:
        return None, {}, warnings, errors

    for key, (low, high) in USUAL.items():
        values = temps.get(key) or ([numbers[key]] if key in numbers else [])
        if any(not low <= v <= high for v in values):
            warnings.append(f"{LABELS[key]}: unusual value {', '.join(map(fmt, values))}.")
    if numbers["hole_diameter"] >= numbers["outer_diameter"]:
        warnings.append("The hole is not smaller than the outside diameter.")

    if numbers["empty_weight"] >= numbers["advertised_weight"]:
        warnings.append("The empty spool is not lighter than the filament: "
                        "swapped, or weighed with filament?")
    for key, limit in (("brand", MAX_NAME), ("filament", MAX_NAME), ("color", MAX_NAME),
                       ("extra", MAX_NOTES)):
        if len(IMAGE_MARKUP.sub("", form[key])) > limit:
            warnings.append(f"{LABELS[key]}: the text was too long and was cut.")
    if numbers["height"] >= numbers["outer_diameter"]:
        warnings.append("Height is not smaller than the outside diameter, are they swapped?")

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
    similar = similar_entries(brand, filament)
    if similar:
        more = f" and {len(similar) - 5} more" if len(similar) > 5 else ""
        warnings.append("Possible duplicate, similar entries exist: "
                        + ", ".join(f"`{name}`" for name in similar[:5]) + more + ".")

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
