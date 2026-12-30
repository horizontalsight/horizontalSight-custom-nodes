"""Offline regression tests. Only Pillow and NumPy are required."""
import json
import ntpath
import os
from pathlib import Path
import runpy
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
with patch.dict(sys.modules, folder_paths=SimpleNamespace(get_output_directory=lambda: "."),
                torch=SimpleNamespace(from_numpy=lambda array: array)):
    folder = runpy.run_path(str(ROOT / "nodes/image_folder.py"))
    sequence = runpy.run_path(str(ROOT / "nodes/sequence_save.py"))

from civitai_db import core, workflow_tools

BATCH = "====== Image 1 ======\ncat\n====== Image 2 ======\n\n====== Image 3 ======\nbird"


class Regression(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / "saved"
        for i in range(3):
            Image.new("RGB", (5, 4), (i, 0, 0)).save(self.root / f"{i}.png")
        self.loader = folder["LoadImagesFromFolder"]()
        self.images, self.directory, _ = self.loader.load(str(self.root), 128)

    def save(self, text=BATCH):
        workflow = {"nodes": [{"id": 80, "widgets_values": ["old"]}]}
        folder["SaveImagesWithPrompt"]().save(
            self.directory, text, str(self.out), "test", "_", 3, "png", 95, True,
            80, extra_pnginfo={"workflow": workflow})

    def test_empty_and_added(self):
        before = self.loader.IS_CHANGED(str(self.root), 128)
        Image.new("RGB", (1, 2)).save(self.root / "00.png")
        self.assertNotEqual(before, self.loader.IS_CHANGED(str(self.root), 128))
        self.save(BATCH.replace("\n", "\r\n"))
        self.assertEqual(len(list(self.out.iterdir())), 3)
        for i, expected in enumerate(["cat", "", "bird"]):
            with Image.open(self.out / f"{i+1:03}_test.png") as im:
                self.assertEqual(im.getpixel((0, 0))[0], i)
                data = json.loads(im.info["workflow"])
                self.assertEqual(data["nodes"][0]["widgets_values"], [expected])

    def test_bad_numbering(self):
        for bad in ["cat", BATCH.replace("Image 2", "Image 1"),
                    BATCH.replace("Image 2", "Image 4"), BATCH.split("====== Image 3")[0]]:
            with self.assertRaises(ValueError):
                self.save(bad)
        self.assertFalse(self.out.exists())

    def test_single(self):
        self.assertEqual(folder["split_prompts"](" cat ", 1), ["cat"])

    def test_missing(self):
        (self.root / "2.png").unlink()
        with self.assertRaises(FileNotFoundError):
            self.save()
        self.assertFalse(self.out.exists())

    def test_changed(self):
        Image.new("RGB", (500, 600)).save(self.root / "2.png")
        with self.assertRaises(ValueError):
            self.save()
        self.assertFalse(self.out.exists())

    def test_drives(self):
        with patch.object(os.path, "relpath", ntpath.relpath):
            self.assertIsNone(sequence["preview_subfolder"]("E:/images", "D:/output"))

    def test_sequence(self):
        node = sequence["SequenceImageSave"]()
        node.output_dir = str(self.out)
        frame = SimpleNamespace(cpu=lambda: SimpleNamespace(numpy=lambda: np.zeros((2, 2, 3))))
        for i, name in enumerate(["A", "B"], 1):
            result = node.save_images([frame], "sub", name)
            self.assertEqual(result["ui"]["images"][0]["filename"], f"{i:06}_{name}.png")
        result = node.save_images([frame], str(self.root / "external"))
        self.assertFalse(result["ui"]["images"])
        self.assertTrue((self.root / "external/000001_ComfyUI.png").is_file())

    def test_startup(self):
        key = "HORIZONTALSIGHT_DISABLE_PINNED_MEMORY"
        for value, initial, expected in [("", False, False), ("0", True, True), ("1", False, True)]:
            args = SimpleNamespace(disable_pinned_memory=initial)
            with patch.dict(os.environ, {key: value}), patch.dict(
                    sys.modules, {"comfy.cli_args": SimpleNamespace(args=args)}):
                runpy.run_path(str(ROOT / "prestartup_script.py"))
                self.assertEqual(args.disable_pinned_memory, expected)

    def test_strip(self):
        self.save()
        src = self.out / "001_test.png"
        dst = self.out / "clean.png"
        workflow_tools.strip_png(src, dst)
        self.assertIn("workflow", workflow_tools.read_text_chunks(src))
        self.assertNotIn("workflow", workflow_tools.read_text_chunks(dst))
        with Image.open(src) as a, Image.open(dst) as b:
            self.assertEqual(a.tobytes(), b.tobytes())

    def test_db_backup(self):
        db = str(self.root / "db.json")
        backups = self.root / "backups"
        core.save_db({}, db)
        core.save_db({}, db, str(backups))
        self.assertEqual(core.load_db(db), {})
        self.assertEqual(len(list(backups.iterdir())), 1)
