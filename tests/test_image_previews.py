"""Image preview behavior tests using only disposable fixtures."""
from __future__ import annotations

import hashlib
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
from urllib.parse import unquote

import yaml
from PIL import Image, ImageDraw

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/generate_image_previews.py"
SPEC = importlib.util.spec_from_file_location("image_previews_generator", SCRIPT)
previews = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(previews)


class ImagePreviewTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="poetry-image-test-")
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        (self.root / "src/content/poems/2026").mkdir(parents=True)
        for name in previews.ABOUT_IMAGES.values():
            self.add_image("about", name)

    def add_image(self, category, name, mode="RGB", size=(96, 170), exif=None):
        path = self.root / "public/images" / category / name
        path.parent.mkdir(parents=True, exist_ok=True)
        color = (225, 235, 245, 255) if mode == "RGBA" else (225, 235, 245)
        image = Image.new(mode, size, color)
        draw = ImageDraw.Draw(image)
        draw.rectangle((8, 12, min(70, size[0] - 1), min(65, size[1] - 1)), fill=(20, 40, 80, 0) if mode == "RGBA" else (20, 40, 80))
        settings = {"exif": exif} if exif else {}
        image.save(path, **settings)
        return path

    def add_poem(self, name, number=1):
        path = self.root / "src/content/poems/2026" / f"fixture-{number}.md"
        frontmatter = yaml.safe_dump({"title": "fixture", "cardImage": name}, allow_unicode=True)
        path.write_text("---\n" + frontmatter + "---\nfixture body\n", encoding="utf-8")
        return path

    def manifest(self):
        return json.loads((self.root / previews.MANIFEST).read_text(encoding="utf-8"))

    def output(self, url):
        return self.root / "public" / unquote(url).lstrip("/")

    def source_hashes(self):
        return {str(path): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in (self.root / "public/images").rglob("*")
                if path.is_file() and "previews" not in path.parts}

    def test_originals_preserved_and_unicode_same_stem_assets_do_not_collide(self):
        stem = "\u8bd7\u6b4c  \u540c\u540d"
        jpeg = self.add_image("poem-cards", stem + ".jpg")
        png = self.add_image("poem-cards", stem + ".png", mode="RGBA")
        self.add_poem(jpeg.name, 1)
        self.add_poem(png.name, 2)
        before = self.source_hashes()
        stats = previews.generate_previews(self.root, workers=1)
        self.assertEqual(self.source_hashes(), before)
        self.assertEqual(stats["sources"], 4)
        entries = self.manifest()["poemCards"]
        self.assertEqual(set(entries), {jpeg.name, png.name})
        urls = [entry[key] for entry in entries.values() for key in ("webpUrl", "compatibleUrl")]
        self.assertEqual(len(set(urls)), 4)
        for url in urls:
            self.assertIn("%20%20", url)
            self.assertTrue(self.output(url).is_file())
        self.assertIn(jpeg.name, unquote(entries[jpeg.name]["originalUrl"]))
        self.assertIn(png.name, unquote(entries[png.name]["originalUrl"]))

    def test_compatible_jpeg_does_not_grow_if_source_already_has_a_smaller_valid_encoding(self):
        name = "already-small.jpg"
        path = self.root / "public/images/poem-cards" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        image = Image.new("RGB", (96, 170))
        image.putdata([((x * 37 + y * 13) % 256, (x * 7 + y * 43) % 256, (x * 19 + y * 23) % 256)
                       for y in range(170) for x in range(96)])
        image.save(path, quality=20, optimize=True)
        original = path.read_bytes()
        self.add_poem(name)
        stats = previews.generate_previews(self.root, workers=1)
        entry = self.manifest()["poemCards"][name]
        self.assertEqual(self.output(entry["compatibleUrl"]).read_bytes(), original)
        self.assertTrue(entry["compatibleUsesOriginalBytes"])
        self.assertIn(name, stats["sourceCompatibleCopies"])
        self.assertEqual(path.read_bytes(), original)

    def test_encoding_settings_change_produces_new_urls(self):
        previews.generate_previews(self.root, workers=1)
        old = self.manifest()["about"]["author"]["webpUrl"]
        quality = previews.SETTINGS["webpQuality"]
        try:
            previews.SETTINGS["webpQuality"] = quality + 1
            previews.generate_previews(self.root, workers=1)
            self.assertNotEqual(old, self.manifest()["about"]["author"]["webpUrl"])
        finally:
            previews.SETTINGS["webpQuality"] = quality

    def test_rgb_cache_hit_skips_original_pixel_processing(self):
        previews.generate_previews(self.root, workers=1)
        with mock.patch.object(previews, "browser_image", side_effect=AssertionError("RGB originals must not be transformed on a cache hit")):
            stats = previews.generate_previews(self.root, workers=1, check_only=True)
        self.assertEqual(stats["reused"], 2)
        self.assertEqual(stats["generated"], 0)

    def test_transparency_survives_both_browser_representations(self):
        png = self.add_image("poem-cards", "transparent.png", mode="RGBA")
        self.add_poem(png.name)
        previews.generate_previews(self.root, workers=1)
        entry = self.manifest()["poemCards"][png.name]
        self.assertTrue(entry["compatibleUrl"].endswith(".png"))
        with Image.open(png) as original:
            expected_alpha = original.getchannel("A").tobytes()
        for key in ("webpUrl", "compatibleUrl"):
            with Image.open(self.output(entry[key])) as browser_image:
                self.assertEqual(browser_image.convert("RGBA").getchannel("A").tobytes(), expected_alpha)

    def test_exif_direction_and_no_upscaling(self):
        exif = Image.Exif()
        exif[274] = 6
        self.add_image("about", previews.ABOUT_IMAGES["author"], size=(90, 30), exif=exif)
        previews.generate_previews(self.root, workers=1)
        entry = self.manifest()["about"]["author"]
        self.assertEqual((entry["width"], entry["height"]), (30, 90))
        with Image.open(self.output(entry["webpUrl"])) as image:
            self.assertEqual(image.size, (30, 90))
        developer = self.manifest()["about"]["developer"]
        self.assertEqual((developer["width"], developer["height"]), (96, 170))

    def test_large_image_is_bounded_and_original_keeps_its_dimensions(self):
        original = self.add_image("poem-cards", "large.jpg", size=(1800, 3200))
        self.add_poem(original.name)
        original_bytes = original.read_bytes()
        previews.generate_previews(self.root, workers=1)
        entry = self.manifest()["poemCards"][original.name]
        self.assertEqual((entry["width"], entry["height"]), (1440, 2560))
        self.assertEqual(original.read_bytes(), original_bytes)
        with Image.open(original) as image:
            self.assertEqual(image.size, (1800, 3200))

    def test_cache_reuse_check_is_read_only_and_source_change_has_a_new_url(self):
        previews.generate_previews(self.root, workers=1)
        first = self.manifest()
        tracked = [self.root / previews.MANIFEST]
        tracked += [self.output(entry[key]) for entry in first["about"].values() for key in ("webpUrl", "compatibleUrl")]
        mtimes = {str(path): path.stat().st_mtime_ns for path in tracked}
        stats = previews.generate_previews(self.root, workers=1, check_only=True)
        self.assertEqual(stats["reused"], 2)
        self.assertEqual({str(path): path.stat().st_mtime_ns for path in tracked}, mtimes)
        author_path = self.root / "public/images/about" / previews.ABOUT_IMAGES["author"]
        Image.new("RGB", (96, 170), (50, 80, 100)).save(author_path)
        with self.assertRaises(previews.PreviewError):
            previews.generate_previews(self.root, workers=1, check_only=True)
        stats = previews.generate_previews(self.root, workers=1)
        self.assertEqual(stats["generated"], 1)
        self.assertEqual(stats["reused"], 1)
        self.assertNotEqual(first["about"]["author"]["webpUrl"], self.manifest()["about"]["author"]["webpUrl"])
        self.assertTrue(self.output(first["about"]["author"]["webpUrl"]).exists())

    def test_damaged_generated_image_is_detected_and_regenerated(self):
        previews.generate_previews(self.root, workers=1)
        originals = self.source_hashes()
        output = self.output(self.manifest()["about"]["author"]["webpUrl"])
        output.write_bytes(b"not an image")
        with self.assertRaises(previews.PreviewError):
            previews.generate_previews(self.root, workers=1, check_only=True)
        stats = previews.generate_previews(self.root, workers=1)
        self.assertEqual(stats["generated"], 1)
        with Image.open(output) as image:
            image.load()
            self.assertEqual(image.format, "WEBP")
        self.assertEqual(self.source_hashes(), originals)

    def test_missing_source_and_bad_frontmatter_fail_without_publishing(self):
        self.add_poem("missing.jpg")
        before = self.source_hashes()
        with self.assertRaises(previews.PreviewError):
            previews.generate_previews(self.root, workers=1)
        self.assertEqual(self.source_hashes(), before)
        self.assertFalse((self.root / previews.MANIFEST).exists())
        self.add_poem("../about/other.jpg")
        with self.assertRaises(previews.PreviewError):
            previews.generate_previews(self.root, workers=1)
        self.assertEqual(self.source_hashes(), before)

    def test_output_path_cannot_overwrite_originals_or_escape_project(self):
        original = self.root / "public/images/about" / previews.ABOUT_IMAGES["author"]
        before = original.read_bytes()
        bad_paths = [original.relative_to(self.root), Path("../outside.jpg"),
                     Path("public/images/previews/../../about/other.jpg")]
        for relative in bad_paths:
            with self.subTest(path=str(relative)):
                with self.assertRaises(previews.PreviewError):
                    previews.atomic_write(self.root, relative, b"overwrite")
        self.assertEqual(original.read_bytes(), before)
        for name in ("../outside.jpg", "folder/image.jpg", "folder\\image.jpg", "C:other.jpg"):
            with self.assertRaises(previews.PreviewError):
                previews.validate_filename(name)

    def test_invalid_manifest_and_removed_poem_are_not_silently_accepted(self):
        image = self.add_image("poem-cards", "removed.jpg")
        poem = self.add_poem(image.name)
        previews.generate_previews(self.root, workers=1)
        poem.unlink()
        with self.assertRaises(previews.PreviewError):
            previews.generate_previews(self.root, workers=1, check_only=True)
        previews.generate_previews(self.root, workers=1)
        self.assertEqual(self.manifest()["poemCards"], {})
        (self.root / previews.MANIFEST).write_text("{}", encoding="utf-8")
        with self.assertRaises(previews.PreviewError):
            previews.generate_previews(self.root, workers=1)


if __name__ == "__main__":
    unittest.main()
