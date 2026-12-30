import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PIL import Image, PngImagePlugin
from civitai_db import core, service


class Assets(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.works = self.root / "works"
        self.works.mkdir()
        self.model = self.root / "new.safetensors"
        self.model.write_bytes(b"model")
        self.key = core.autov2(core.sha256_hex(self.model))
        config = SimpleNamespace(db_path=str(self.root / "db.json"), backup_keep=2)
        core.save_db({self.key: {"paths": [str(self.root / "old.safetensors")],
                                 "modelId": 10, "trainedWords": ["cat"]}}, config.db_path)
        self.db = service.DatabaseService(config)
        self.files = [str(self.model)]
        self.svc = SimpleNamespace(database=self.db, log=lambda msg: None,
                                   model_index=lambda force: SimpleNamespace(files=self.files),
                                   hash_cache=lambda: core.HashCache(str(self.root / "cache.json")))

    def job(self, mode, **params):
        with patch.object(service, "BACKUP_DIR", str(self.root / "backups")):
            return service.CivitaiService.execute(self.svc, "assets", dict(mode=mode, **params))

    def test_link(self):
        report = self.job("audit")
        self.assertEqual(report["links"], {self.key: str(self.model)})
        self.assertEqual(len(self.db.db[self.key]["paths"]), 1)
        self.job("link", links=report["links"])
        self.assertEqual(core.load_db(self.db.path)[self.key]["paths"][0], str(self.model))
        self.assertEqual(len(list((self.root / "backups").iterdir())), 1)
        self.assertFalse(self.job("audit")["links"])

    def test_stale(self):
        links = self.job("audit")["links"]
        self.model.write_bytes(b"other model")
        with self.assertRaises(ValueError):
            self.job("link", links=links)

    def test_duplicate(self):
        other = self.root / "copy.safetensors"
        other.write_bytes(self.model.read_bytes())
        self.files.append(str(other))
        report = self.job("audit")
        self.assertEqual(len(report["duplicates"]), 1)
        self.assertFalse(report["links"])

    def test_workflows(self):
        self.job("link", links=self.job("audit")["links"])
        workflow = {"nodes": [{"type": "LoraLoader", "widgets_values": [name]}
                              for name in ["new.safetensors", "lost.safetensors", "dir/new.safetensors"]]}
        (self.works / "ui.json").write_text(json.dumps(workflow))
        (self.works / "broken.json").write_text("{")
        meta = PngImagePlugin.PngInfo()
        meta.add_text("prompt", json.dumps({"1": {"class_type": "LoraLoader",
                                                  "inputs": {"lora_name": self.model.name}}}))
        Image.new("RGB", (2, 2)).save(self.works / "image.png", pnginfo=meta)
        report = self.job("usage", folder=str(self.works))
        self.assertEqual(len(report["errors"]), 1)
        self.assertCountEqual([r["state"] for r in report["rows"]], ["已匹配", "已匹配", "缺失", "路径变动"])
        self.assertEqual(self.job("history"), report)
        Image.new("RGB", (20, 30)).save(self.model.with_suffix(".preview.png"))
        data = self.job("detail", key=self.key)
        self.assertTrue(data["image"])
        self.assertEqual(data["words"], ["cat"])
        self.assertEqual(sum(r["key"] == self.key for r in data["history"]["rows"]), 2)

    def test_ambiguous(self):
        (self.root / "a").mkdir()
        other = self.root / "a" / self.model.name
        other.write_bytes(b"different")
        self.files.append(str(other))
        (self.works / "api.json").write_text(json.dumps(
            {"2": {"class_type": "LoraLoader", "inputs": {"lora_name": self.model.name}}}))
        row = self.job("usage", folder=str(self.works))["rows"][0]
        self.assertEqual(row["state"], "重名待核对")
        self.assertFalse(row["key"])

    def test_duplicate_report_and_move(self):
        report = self.job("audit")
        self.assertEqual(report["moves"][self.key]["old"], [str(self.root / "old.safetensors")])
        other = self.root / "copy.safetensors"
        other.write_bytes(self.model.read_bytes())
        self.files.append(str(other))
        report = self.job("audit")
        self.assertEqual(report["extra"], self.model.stat().st_size)
        self.assertEqual(report["groups"][0]["sha256"], core.sha256_hex(other))

    def test_version_fallback(self):
        self.job("link", links=self.job("audit")["links"])
        data = self.job("detail", key=self.key)
        self.assertEqual(data["versions"][0]["file"], self.model.name)
        self.assertTrue(data["versions"][0]["exists"])
        self.model.unlink()
        self.assertFalse(self.job("detail", key=self.key)["versions"][0]["exists"])

    def prepare_metadata(self):
        self.job("link", links=self.job("audit")["links"])
        self.db.config.get = {}.get
        self.db.db[self.key].update(AIR="model", modelVersionId=123)
        self.db.save()

    def test_local_metadata(self):
        self.prepare_metadata()
        path = self.model.with_suffix(".civitai.info")
        path.write_text(json.dumps(dict(id=123, name="V1", trainedWords=["bird"])))
        with patch.object(core, "query_by_autov2") as query:
            result = self.job("metadata", online=False)
            query.assert_not_called()
        self.assertEqual(result["filled"], 1)
        row = core.load_db(self.db.path)[self.key]
        self.assertEqual(row["trainedWords"], ["cat"])
        self.assertEqual(row["versionName"], "V1")

    def test_online_fill(self):
        self.prepare_metadata()
        self.db.db[self.key].update(trainedWords=[], versionName="manual")
        self.db.save()
        remote = dict(modelVersionId=123, versionName="server", trainedWords=["bird"], AIR="different")
        with patch.object(core, "query_by_autov2", return_value=(remote, None)) as query:
            self.assertEqual(self.job("metadata", online=True)["filled"], 1)
            self.assertEqual(self.job("metadata", online=True)["checked"], 0)
            self.assertEqual(query.call_count, 1)
        row = core.load_db(self.db.path)[self.key]
        self.assertEqual(row["trainedWords"], ["bird"])
        self.assertEqual(row["wordsSource"], "Civitai")
        self.assertEqual(row["versionName"], "manual")
        self.assertEqual(row["AIR"], "model")

    def test_wrong_version(self):
        self.prepare_metadata()
        before = Path(self.db.path).read_bytes()
        with patch.object(core, "query_by_autov2", return_value=(dict(modelVersionId=456, versionName="wrong"), None)):
            self.assertTrue(self.job("metadata", online=True)["errors"])
        self.assertEqual(Path(self.db.path).read_bytes(), before)

    def test_offline_and_failed_lookup(self):
        self.prepare_metadata()
        with patch.object(core, "query_by_autov2", return_value=(None, {"message": "offline"})) as query:
            self.assertEqual(self.job("metadata", online=True, selected=["OTHER"])["checked"], 0)
            query.assert_not_called()
            self.assertTrue(self.job("metadata", online=True)["errors"])
        self.assertFalse(self.db.db[self.key]["failed"])
        self.assertEqual(self.db.db[self.key]["AIR"], "model")

    def test_explicit_requery_only_selected(self):
        self.prepare_metadata()
        entry = self.db.db[self.key]
        entry.update(versionName="custom", wordsSource="manual", note="local")
        db = {self.key: entry, "FFFFFFFFFF": dict(entry)}
        self.assertEqual(core.select_query_keys(db, mode="new"), [])
        remote = dict(AIR="model", modelVersionId=123, modelName="Fresh", versionName="v2", trainedWords=["remote"])
        with patch.object(core, "query_by_autov2", return_value=(remote, None)) as lookup:
            result = core.query_records(db, mode="selected", selected=[self.key])
            self.assertEqual(result["ok"], 1)
            self.assertEqual(lookup.call_count, 1)
        self.assertEqual(db[self.key]["modelName"], "Fresh")
        self.assertEqual(db[self.key]["note"], "local")
        self.assertEqual(db[self.key]["versionName"], "custom")
        self.assertEqual(db[self.key]["trainedWords"], ["cat"])
        self.assertEqual(db[self.key]["paths"], entry["paths"])

    def test_requery_preserves_good_record(self):
        self.prepare_metadata()
        before = json.dumps(self.db.db, sort_keys=True)
        for reply in [(None, {"kind":"not_found", "http":404}), (None, {"kind":"error", "http":429}),
                      ({"AIR":"x", "modelVersionId":456}, None)]:
            with patch.object(core, "query_by_autov2", return_value=reply) as lookup:
                result = core.query_records(self.db.db, mode="selected", selected=[self.key])
                lookup.assert_called_once()
                self.assertEqual(result["ok"], 0)
                self.assertEqual(json.dumps(self.db.db, sort_keys=True), before)

    def test_nested_usage_with_same_basename(self):
        self.job("link", links=self.job("audit")["links"])
        prompt = {"1":{"class_type":"LoraLoader", "inputs":{"lora_name":self.model.name}}}
        for folder in (self.works, self.works / "a" / "b" / "c"):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "same.json").write_text(json.dumps(prompt))
        result = self.job("usage", folder=str(self.works))
        self.assertEqual(len({r["source"] for r in result["rows"] if r["key"] == self.key}), 2)

    def test_cancel_fill_does_not_commit(self):
        self.prepare_metadata()
        before = Path(self.db.path).read_bytes()
        import threading
        stop = threading.Event()
        def query(*args, **kwargs):
            stop.set()
            return dict(modelVersionId=123, versionName="v2"), None
        with patch.object(core, "query_by_autov2", side_effect=query), self.assertRaises(core.Cancelled):
            service.CivitaiService.execute(self.svc, "assets", {"mode":"metadata","online":True}, cancel=stop)
        self.assertEqual(Path(self.db.path).read_bytes(), before)
