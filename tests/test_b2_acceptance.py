import hashlib
import json
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools.b2_acceptance import api
from tools.b2_acceptance.__main__ import CASES, Trial, package, write_report


class AcceptanceTests(unittest.TestCase):
    def test_c01_archive_uses_only_the_redacted_report_and_has_checksum(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = Path(temporary) / "b2-result-example"
            result.mkdir()
            (result / "private-comfy.log").write_text("private prompt token")
            outcomes = {key: ("未実施", "no hardware in test") for key in CASES}
            write_report(result, {"bridge_sha": "a" * 40}, {"check": {"success": False}}, outcomes)
            archive = package(result)
            with tarfile.open(archive) as reader:
                self.assertEqual({Path(item.name).name for item in reader},
                                 {"environment.json", "observations.json", "report.md", "results.json"})
                result_json = reader.extractfile(f"{result.name}/results.json")
                self.assertEqual(len(json.load(result_json)), 14)
            expected = hashlib.sha256(archive.read_bytes()).hexdigest()
            self.assertEqual(archive.with_suffix(".gz.sha256").read_text().split()[0], expected)

    def test_c02_result_records_types_and_cache_without_forwarding_text(self):
        graph = api.graph("model.basalt", profile="default", sampling="custom")
        self.assertEqual(graph["2"]["inputs"]["sampling_mode.top_k"], 20)
        self.assertEqual(graph["3"]["inputs"]["text"], ["2", 0])
        self.assertEqual(graph["4"]["inputs"]["text"], ["2", 1])
        result = api.result({
            "outputs": {"3": {"text": ["private generated text"]}, "4": {"text": ["secret"]}},
            "status": {"status_str": "success", "messages": [["execution_cached", {"nodes": ["1", "2"]}]]},
        })
        self.assertEqual(result, {"success": True, "interrupted": False, "text_present": True,
                                  "reasoning_is_string": True, "cached_nodes": ["1", "2"]})

    def test_c03_trial_requires_its_owned_loopback_listener(self):
        with tempfile.TemporaryDirectory() as temporary:
            trial = Trial(Path(temporary), {}, {}, {})
            trial.handle = type("StubHandle", (), {"identity": type("StubHost", (), {"pid": 42})()})()
            row = {"port": trial.port, "address": "127.0.0.1", "inode": 12, "owners": [42]}
            with patch("tools.b2_acceptance.__main__.linux.owned_listeners", return_value=[row]):
                self.assertEqual(trial.identity_listeners(), [row])
            with patch("tools.b2_acceptance.__main__.linux.owned_listeners", return_value=[dict(row, owners=[43])]):
                self.assertEqual(trial.identity_listeners(), [])
