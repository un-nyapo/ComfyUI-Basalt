"""Cloud-side harness regressions with a real test socket and CPU-only fixtures."""

import json
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from tests.support import ROOT, Installation, http_server, write_json
from tools.b1_acceptance import checks, evidence, linux
from tools.b1_acceptance.__main__ import Run
from tools.b1_acceptance.trial import Held, settings

_SENTINEL = "DO_NOT_ARCHIVE_FAKE_KEY_671f"
_COMFY = r"""
import argparse
import importlib.util
import logging
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

parser = argparse.ArgumentParser()
parser.add_argument("--base-directory")
parser.add_argument("--listen")
parser.add_argument("--port", type=int)
args, _ = parser.parse_known_args()
assert not Path(__file__).with_name("extra_model_paths.yaml").exists()
logging.basicConfig(level=logging.INFO)
logging.info("ComfyUI raw test log DO_NOT_ARCHIVE_FAKE_KEY_671f")
plugin = Path(args.base_directory) / "custom_nodes" / "ComfyUI-Basalt"
spec = importlib.util.spec_from_file_location("bridge_fixture", plugin / "__init__.py")
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
logging.info("   0.0 seconds: %s", plugin)

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b'{"testnode": "DO_NOT_ARCHIVE_FAKE_KEY_671f"}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

with HTTPServer((args.listen, args.port), Handler) as server:
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logging.info("Stopped server")
"""


@unittest.skipUnless(sys.platform == "linux" and os.geteuid() != 0, "Linux normal user required")
class AcceptanceToolTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="b1-test-", dir="/tmp")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        basalt = self.root / "basalt"
        basalt.mkdir()
        self.inst = Installation(basalt)
        comfy = self.root / "comfy"
        comfy.mkdir()
        (comfy / "main.py").write_text(_COMFY)
        (comfy / "extra_model_paths.yaml").write_text("existing file")
        self.config = self.root / "settings.json"
        self.values = {
            "basalt_root": str(basalt), "basalt_python": str(self.inst.python), "comfy_root": str(comfy),
            "comfy_python": sys.executable, "model": str(self.inst.model_file), "model_id": self.inst.model.model_id,
            "min_available_mib": 0,
        }
        write_json(self.config, self.values)

    def driver(self, *args):
        return subprocess.run([sys.executable, "-B", "-m", "tools.b1_acceptance", *map(str, args)],
                              cwd=ROOT, capture_output=True, text=True, timeout=50)

    def setup_run(self, *ids):
        workspace = self.root / "work"
        workspace.mkdir()
        report = evidence.Report(self.root / "out", ids)
        run = Run(report, workspace)
        run.preflight(self.config, live_run=False)
        run.gentoo = False
        return run

    def test_settings_validation_preserves_venv_path_and_refuses_unsafe_override(self):
        self.assertEqual(settings(self.config)["basalt_python"], str(self.inst.python))
        write_json(self.config, {**self.values, "comfy_flags": ["--base-directory"]})
        with self.assertRaises(Held):
            settings(self.config)
        write_json(self.config, {**self.values, "model": "relative.basalt"})
        with self.assertRaises(Held):
            settings(self.config)

    def test_busy_foreign_service_is_recorded_without_control(self):
        with http_server(lambda *_: (200, {}, {})) as (port, requests):
            write_json(self.config, {**self.values, "comfy_port": port})
            outcome = self.driver("run", self.config, "--only", "G01", "--output", self.root / "out")
            self.assertEqual(outcome.returncode, 2, outcome.stderr)
            self.assertEqual(requests, [])
            directory = next((self.root / "out").glob("b1-result-*/environment.json"))
            info = json.loads(directory.read_text())
            self.assertFalse(info["port_probes"]["comfy_port"]["free"])
            self.assertTrue(any(row["port"] == port for row in info["existing_listeners"]))

    def test_selected_run_and_retry_keep_independent_archives_without_secrets(self):
        for _ in range(2):
            outcome = self.driver("run", self.config, "--only", "G01", "G05", "G09", "--output", self.root / "out")
            self.assertEqual(outcome.returncode, 2, outcome.stderr)
            self.assertNotIn("FAIL", outcome.stdout)
            self.assertIn("G09", outcome.stdout, outcome.stderr)
        results = list((self.root / "out").glob("*.tar.gz"))
        self.assertEqual(len(results), 2)
        for archive in results:
            with tarfile.open(archive) as bundle:
                payload = {Path(item.name).name: bundle.extractfile(item).read().decode() for item in bundle}
                self.assertEqual(set(payload), {"results.json", "report.md", "environment.json",
                                                "G01.json", "G05.json", "G09.json"})
                self.assertNotIn(_SENTINEL, str(payload))
                self.assertNotIn(str(self.root), str(payload))
                self.assertEqual(json.loads(payload["results.json"])["counts"], {
                    "PASS": 0, "FAIL": 0, "保留": 3, "未実施": 7,
                })
                events = json.loads(payload["G09.json"])
                self.assertTrue(any(row.get("label") == "fixture_stopped_by_owner" for row in events))
        self.assertEqual(self.driver("archive", results[0].with_suffix("").with_suffix("")).returncode, 0)
        self.assertEqual((Path(self.values["comfy_root"]) / "extra_model_paths.yaml").read_text(), "existing file")

    def test_failure_keeps_prior_events(self):
        run = self.setup_run("G01", "G05")
        source = Path(self.values["comfy_root"]) / "main.py"
        source.write_text(_COMFY.replace('logging.info("   0.0 seconds: %s", plugin)', 'pass'))
        run.tests(["G01", "G05"])
        rows = json.loads((run.report.directory / "results.json").read_text())
        self.assertEqual(rows["overall"], "FAIL")
        self.assertEqual(rows["tests"]["G01"]["status"], "FAIL")
        self.assertEqual(rows["tests"]["G05"]["status"], "保留")
        self.assertIn("node_listing", (run.report.directory / "G01.json").read_text())

    def test_interruption_releases_only_the_trial(self):
        run = self.setup_run("G05")
        with http_server(lambda *_: (200, {}, {})) as (port, requests):
            def interrupted(run):
                with run.trial(comfy=False) as trial:
                    trial.start()
                    checks.ready(trial)
                    raise KeyboardInterrupt
            with patch.dict(checks.CHECKS, {"G05": interrupted}):
                with self.assertRaises(KeyboardInterrupt):
                    run.tests(["G05"])
            # Check the unrelated server is alive. The harness never contacted it.
            self.assertEqual(requests, [])
            with socket.create_connection((linux.LOOPBACK, port), timeout=2):
                pass
        self.assertFalse(run.cleanup_blocked)
        self.assertEqual(set(path.name for path in run.workspace.iterdir()), {"home"})
        self.assertIn('"complete": true', (run.report.directory / "G05.json").read_text())
        self.assertTrue(evidence.archive(run.report.directory).is_file())

    def test_g08_recovery_and_resume_use_only_pinned_identities(self):
        run = self.setup_run("G08")
        run.interactive = True
        with patch.object(checks, "confirm", return_value=True):
            run.tests(["G08"])
        self.assertFalse(run.cleanup_blocked)
        events = json.loads((run.report.directory / "G08.json").read_text())
        self.assertTrue(any(row.get("event") == "recovery_result" and row["released"] for row in events))
        self.assertEqual(run.report.results["G08"]["status"], "保留")
        identity = linux.proc(os.getpid())
        with self.assertRaises(ProcessLookupError):
            linux.Owned(replace(identity, start_ticks=identity.start_ticks + 1))
        with self.assertRaises(ProcessLookupError):
            linux.Owned(replace(identity, uid=os.geteuid() + 1))
