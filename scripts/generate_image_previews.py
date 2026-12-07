"""Generate browser images without changing the original poetry assets.

The manifest uses about.author/about.developer and poemCards[filename]. Each
entry has originalUrl, webpUrl, compatibleUrl, width, height, sourceSha256,
originalBytes, webpBytes, compatibleBytes, webpSha256, compatibleSha256.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from urllib.parse import quote

import yaml
from PIL import Image, ImageCms, ImageOps

ABOUT_IMAGES = {
    "author": "\u8bd7\u8bcd\u521b\u4f5c\u8005\u7b80\u4ecb.jpg",
    "developer": "\u8bd7\u7b3a\u7f51\u7ad9\u67b6\u6784\u8bbe\u8ba1\u53ca\u7a0b\u5e8f\u5f00\u53d1\u8005\u7b80\u4ecb.jpg",
}
SETTINGS = {
    "version": 1,
    "maxWidth": 1440,
    "webpQuality": 85,
    "webpMethod": 6,
    "jpegQuality": 82,
    "jpegSubsampling": 0,
    "transparentPng": True,
}
def settings_bytes() -> bytes:
    """Keep the released filename recipe, derived from the encoding settings."""
    return (
        f"v{SETTINGS['version']}|max_width={SETTINGS['maxWidth']}|"
        f"webp_quality={SETTINGS['webpQuality']}|webp_method={SETTINGS['webpMethod']}|"
        f"jpeg_quality={SETTINGS['jpegQuality']}|jpeg_subsampling={SETTINGS['jpegSubsampling']}|"
        f"transparent_png={str(SETTINGS['transparentPng']).lower()}"
    ).encode("ascii")

MANIFEST = Path("src/generated/image-previews.json")
PREVIEWS = Path("public/images/previews")


class PreviewError(RuntimeError):
    """A source or generated asset failed validation."""


def project_path(root: Path, relative: str | Path) -> Path:
    root = root.resolve()
    relative = Path(relative)
    if relative.is_absolute() or ".." in relative.parts:
        raise PreviewError(f"Path leaves the project: {relative}")
    candidate = root / relative
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise PreviewError(f"Path leaves the project: {candidate}")
    return candidate


def generated_path(root: Path, relative: str | Path) -> Path:
    relative = Path(relative)
    if relative != MANIFEST and not relative.is_relative_to(PREVIEWS):
        raise PreviewError(f"Not a generated output path: {relative}")
    candidate = project_path(root, relative)
    # Generated paths must never follow a symlink/junction to originals.
    if candidate.resolve() != root.resolve() / relative:
        raise PreviewError(f"Generated path redirects elsewhere: {candidate}")
    return candidate


def validate_filename(filename: str) -> str:
    if not isinstance(filename, str) or not filename:
        raise PreviewError("cardImage must be a non-empty filename")
    if filename in {".", ".."} or any(c in filename for c in ("/", "\\", ":")):
        raise PreviewError(f"cardImage must be a bare filename: {filename}")
    return filename


def image_sources(root: Path) -> list[dict]:
    sources = {}
    for role, filename in ABOUT_IMAGES.items():
        sources[("about", filename)] = {"category": "about", "filename": filename, "role": role}
    poems = project_path(root, "src/content/poems")
    if not poems.is_dir():
        raise PreviewError(f"Missing poem directory: {poems}")
    for poem in sorted(poems.rglob("*.md")):
        project_path(root, poem.relative_to(root.resolve()))
        lines = poem.read_text(encoding="utf-8-sig").splitlines()
        if not lines or lines[0].strip() != "---":
            raise PreviewError(f"Missing frontmatter: {poem}")
        end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
        if end is None:
            raise PreviewError(f"Unclosed frontmatter: {poem}")
        data = yaml.safe_load("\n".join(lines[1:end]))
        if not isinstance(data, dict):
            raise PreviewError(f"Invalid frontmatter mapping: {poem}")
        if data.get("cardImage") is None:
            continue
        filename = validate_filename(data["cardImage"])
        sources[("poem-cards", filename)] = {"category": "poem-cards", "filename": filename}
    result = []
    for (category, filename), source in sorted(sources.items()):
        relative = Path("public/images") / category / filename
        path = project_path(root, relative)
        source_directory = (root.resolve() / "public/images" / category).resolve()
        if not path.resolve().is_relative_to(source_directory) or not path.is_file():
            raise PreviewError(f"Missing or out-of-scope image: {path}")
        result.append({**source, "path": path})
    return result


def source_geometry(raw: bytes) -> tuple[tuple[int, int], bool]:
    """Read orientation/size without allocating the original RGB pixel buffer."""
    with Image.open(io.BytesIO(raw)) as source:
        width, height = source.size
        if source.getexif().get(274) in (5, 6, 7, 8):
            width, height = height, width
        has_alpha = "A" in source.getbands() or "transparency" in source.info
    if width > SETTINGS["maxWidth"]:
        height = max(1, round(height * SETTINGS["maxWidth"] / width))
        width = SETTINGS["maxWidth"]
    return (width, height), has_alpha


def browser_image(raw: bytes) -> Image.Image:
    with Image.open(io.BytesIO(raw)) as source:
        source.load()
        image = ImageOps.exif_transpose(source)
        alpha = None
        if "A" in image.getbands() or "transparency" in image.info:
            alpha = image.convert("RGBA").getchannel("A")
        profile_bytes = image.info.get("icc_profile")
        if profile_bytes:
            profile = ImageCms.ImageCmsProfile(io.BytesIO(profile_bytes))
            cms_input = image if image.mode in {"CMYK", "LAB", "L"} else image.convert("RGB")
            rgb = ImageCms.profileToProfile(cms_input, profile, ImageCms.createProfile("sRGB"), outputMode="RGB")
        else:
            rgb = image.convert("RGB")
        if alpha is not None:
            rgb.putalpha(alpha)
        if rgb.width > SETTINGS["maxWidth"]:
            height = max(1, round(rgb.height * SETTINGS["maxWidth"] / rgb.width))
            rgb = rgb.resize((SETTINGS["maxWidth"], height), Image.Resampling.LANCZOS)
        # Preview colors are sRGB; the original metadata remains in the source.
        rgb.info.clear()
        return rgb


def encode(image: Image.Image, format_name: str) -> bytes:
    output = io.BytesIO()
    if format_name == "WEBP":
        image.save(output, format="WEBP", quality=SETTINGS["webpQuality"], method=SETTINGS["webpMethod"], exact=True)
    elif format_name == "JPEG":
        image.save(output, format="JPEG", quality=SETTINGS["jpegQuality"], subsampling=SETTINGS["jpegSubsampling"], optimize=True, progressive=False)
    else:
        image.save(output, format="PNG", optimize=True)
    return output.getvalue()


def can_keep_source_jpeg(raw: bytes, size: tuple[int, int]) -> bool:
    # A smaller, already suitable JPEG avoids a compatibility-size regression.
    with Image.open(io.BytesIO(raw)) as source:
        return (source.format == "JPEG" and source.mode == "RGB" and source.size == size
                and source.getexif().get(274, 1) == 1
                and not source.info.get("progressive") and not source.info.get("progression"))


def validate_image(data: bytes, expected_format: str, size: tuple[int, int], alpha: Image.Image | None = None) -> None:
    with Image.open(io.BytesIO(data)) as image:
        image.load()
        if image.format != expected_format or image.size != size:
            raise PreviewError(f"Unexpected generated image format/size: {image.format}, {image.size}")
        if alpha is not None and image.convert("RGBA").getchannel("A").tobytes() != alpha.tobytes():
            raise PreviewError("Generated image changed the transparency channel")


def atomic_write(root: Path, relative: Path, data: bytes) -> None:
    target = generated_path(root, relative)
    target.parent.mkdir(parents=True, exist_ok=True)
    generated_path(root, relative)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=target.name + ".", suffix=".tmp", delete=False) as handle:
            temporary = Path(handle.name)
            handle.write(data)
        generated_path(root, relative)
        os.replace(temporary, target)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


def load_manifest(root: Path, required: bool = False) -> dict:
    path = generated_path(root, MANIFEST)
    if not path.exists():
        if required:
            raise PreviewError("Missing image manifest; run the image generator")
        return {}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schemaVersion") != 1:
        raise PreviewError("Invalid image manifest schema")
    return data


def cached_entry(manifest: dict, source: dict) -> dict | None:
    if manifest.get("settings") != SETTINGS:
        return None
    if source["category"] == "about":
        return manifest.get("about", {}).get(source["role"])
    return manifest.get("poemCards", {}).get(source["filename"])


def process_image(root: Path, source: dict, manifest: dict, check_only: bool = False) -> tuple[dict, bool]:
    raw = source["path"].read_bytes()
    source_sha = hashlib.sha256(raw).hexdigest()
    size, has_alpha = source_geometry(raw)
    # Transparent sources retain a pixel-level alpha comparison on cache hits.
    image = browser_image(raw) if has_alpha else None
    alpha = image.getchannel("A") if image is not None else None
    digest = hashlib.sha256(raw + settings_bytes()).hexdigest()[:16]
    compatible_format = "PNG" if has_alpha else "JPEG"
    compatible_extension = "png" if has_alpha else "jpg"
    prefix = PREVIEWS / source["category"] / (source["filename"] + "-" + digest)
    webp_path = Path(str(prefix) + ".webp")
    compatible_path = Path(str(prefix) + "." + compatible_extension)
    webp_target = generated_path(root, webp_path)
    compatible_target = generated_path(root, compatible_path)
    url = lambda relative: "/" + quote(relative.relative_to("public").as_posix(), safe="/")
    expected = {
        "originalUrl": url(source["path"].relative_to(root.resolve())),
        "webpUrl": url(webp_path), "compatibleUrl": url(compatible_path),
        "width": size[0], "height": size[1],
        "sourceSha256": source_sha, "originalBytes": len(raw),
    }
    previous = cached_entry(manifest, source)
    reused = False
    if isinstance(previous, dict) and all(previous.get(key) == value for key, value in expected.items()):
        if webp_target.is_file() and compatible_target.is_file():
            webp = webp_target.read_bytes()
            compatible = compatible_target.read_bytes()
            if (hashlib.sha256(webp).hexdigest() == previous.get("webpSha256")
                    and hashlib.sha256(compatible).hexdigest() == previous.get("compatibleSha256")):
                validate_image(webp, "WEBP", size, alpha)
                validate_image(compatible, compatible_format, size, alpha)
                reused = True
    if reused and len(compatible) > len(raw) and compatible_format == "JPEG" and can_keep_source_jpeg(raw, size):
        reused = False
    if not reused:
        if check_only:
            raise PreviewError(f"Missing, stale or invalid preview: {source['path']}")
        if image is None:
            image = browser_image(raw)
        if image.size != size:
            raise PreviewError(f"Source geometry differs from decoded pixels: {source['path']}")
        webp = encode(image, "WEBP")
        compatible = encode(image, compatible_format)
        if compatible_format == "JPEG" and len(raw) < len(compatible) and can_keep_source_jpeg(raw, size):
            compatible = raw
        validate_image(webp, "WEBP", size, alpha)
        validate_image(compatible, compatible_format, size, alpha)
        atomic_write(root, webp_path, webp)
        atomic_write(root, compatible_path, compatible)
    entry = {**expected, "webpBytes": len(webp), "compatibleBytes": len(compatible),
             "webpSha256": hashlib.sha256(webp).hexdigest(),
             "compatibleSha256": hashlib.sha256(compatible).hexdigest(),
             "compatibleUsesOriginalBytes": compatible_format == "JPEG" and compatible == raw}
    return entry, reused


def generate_previews(root: Path, workers: int = 2, check_only: bool = False) -> dict:
    root = root.resolve(strict=True)
    if workers not in (1, 2):
        raise PreviewError("Use one or two workers to bound image memory")
    sources = image_sources(root)
    previous = load_manifest(root, required=check_only)
    with ThreadPoolExecutor(max_workers=workers) as executor:
        results = list(executor.map(lambda source: process_image(root, source, previous, check_only), sources))
    manifest = {"schemaVersion": 1, "settings": SETTINGS, "about": {}, "poemCards": {}}
    for source, (entry, _) in zip(sources, results, strict=True):
        if source["category"] == "about":
            manifest["about"][source["role"]] = entry
        else:
            manifest["poemCards"][source["filename"]] = entry
    if check_only:
        if previous != manifest:
            raise PreviewError("Image manifest does not match the complete source set")
    else:
        atomic_write(root, MANIFEST, (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    entries = [entry for entry, _ in results]
    larger = [{"file": source["filename"], "format": kind, "bytes": entry[key], "originalBytes": entry["originalBytes"]}
              for source, (entry, _) in zip(sources, results, strict=True)
              for kind, key in (("WebP", "webpBytes"), ("compatible", "compatibleBytes"))
              if entry[key] > entry["originalBytes"]]
    return {"sources": len(sources), "generatedImages": len(sources) * 2,
            "generated": sum(not reused for _, reused in results), "reused": sum(reused for _, reused in results),
            "sourceBytes": sum(entry["originalBytes"] for entry in entries),
            "webpBytes": sum(entry["webpBytes"] for entry in entries),
            "compatibleBytes": sum(entry["compatibleBytes"] for entry in entries), "largerImages": larger,
            "sourceCompatibleCopies": [source["filename"] for source, (entry, _) in zip(sources, results, strict=True)
                                       if entry["compatibleUsesOriginalBytes"]],
            "manifest": str(MANIFEST), "checkOnly": check_only}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--workers", type=int, choices=(1, 2), default=2)
    parser.add_argument("--check", action="store_true", help="Validate existing previews without writing")
    args = parser.parse_args()
    try:
        stats = generate_previews(args.root, args.workers, args.check)
    except Exception as error:
        print(f"ERROR: image preview generation failed: {error}", file=sys.stderr)
        return 1
    if stats["sourceCompatibleCopies"]:
        print("WARNING: generated compatible images retain smaller, validated source JPEG bytes: "
              + json.dumps(stats["sourceCompatibleCopies"], ensure_ascii=True), file=sys.stderr)
    if stats["largerImages"]:
        print("WARNING: some browser images are larger than their sources: " + json.dumps(stats["largerImages"], ensure_ascii=True), file=sys.stderr)
    print(json.dumps(stats, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
