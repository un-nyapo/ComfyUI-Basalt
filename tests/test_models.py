import dataclasses
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from basalt_bridge.config import ServerConfig
from basalt_bridge.integration.models import external_ids, model_choices, model_spec, register_folders
from basalt_bridge.types import BasaltError, Mode



class Paths:
    def __init__(self, base, extra):
        self.models_dir = str(base)
        self.folder_names_and_paths = {"basalt": ([str(extra)], set())}

    def add_model_folder_path(self, category, path):
        roots, _ = self.folder_names_and_paths.setdefault(category, ([], set()))
        if path not in roots:
            roots.append(path)

    def get_folder_paths(self, category):
        return list(self.folder_names_and_paths[category][0])

    def get_filename_list(self, category):
        roots, extensions = self.folder_names_and_paths[category]
        return sorted({os.path.relpath(Path(parent) / name, root)
                       for root in roots for parent, dirs, names in os.walk(root, followlinks=True)
                       for name in names if Path(name).suffix.lower() in extensions and ".git" not in Path(parent).parts})

    def get_full_path(self, category, name):
        return next((str(Path(root) / name) for root in self.get_folder_paths(category)
                     if (Path(root) / name).is_file()), None)


class ModelTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.default = self.root / "base" / "models" / "basalt"
        self.extra = self.root / "extra"
        self.default.mkdir(parents=True)
        self.extra.mkdir()
        self.folders = Paths(self.default.parent, self.extra)
        register_folders(self.folders)
        self.config = ServerConfig()

    def put(self, root, name, data=b"basalt"):
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def spec(self, name="same.basalt", **kwargs):
        return model_spec(self.folders, self.config, name, **kwargs)

    def test_a01_roots_subdirectories_precedence_symlinks_and_replacement(self):
        first = self.put(self.extra, "same.basalt")
        second = self.put(self.default, "same.basalt")
        nested = self.put(self.default, "sub/same.basalt")
        (self.extra / "linked.basalt").symlink_to(nested)
        self.assertEqual(self.folders.get_folder_paths("basalt"), list(map(str, (self.extra, self.default))))
        self.assertEqual(model_choices(self.folders, self.config), ["linked.basalt", "same.basalt", "sub/same.basalt"])
        initial = self.spec()
        self.assertEqual(initial.path, str(first))
        self.assertEqual(self.spec("linked.basalt").path, str(nested))
        replacement = self.put(self.extra, "candidate.basalt")
        replacement.replace(first)
        self.assertNotEqual(self.spec().identity, initial.identity)
        first.unlink()
        self.assertEqual(self.spec().path, str(second))

    def test_a02_rejects_invalid_model_paths_and_files(self):
        self.put(self.extra, "same.basalt", b"")
        self.put(self.extra, ".git/hidden.basalt")
        os.mkfifo(self.extra / "pipe.basalt")
        for name in ("/same.basalt", "../same.basalt", "sub/../same.basalt", "a\\b.basalt",
                     "C:/same.basalt", "same.json", "lost.basalt", "same.basalt", "pipe.basalt",
                     ".git/hidden.basalt", "path\0.basalt"):
            with self.subTest(name=name), self.assertRaises(BasaltError):
                self.spec(name)

    def test_a03_profile_precedence_scope_and_independence(self):
        model = self.put(self.extra, "same.basalt")
        self.put(self.extra, "nested/config.json", json.dumps({
            "version": 2, "server": {"port": 9999, "secret": "value"},
            "engine": {"gpu": "0", "max-context": 4096, "kv": "fp16"},
            "models": [{"model": "../same.basalt", "alias": "arbitrary", "vision": "dynamic", "kv": "int8"}],
        }).encode())
        with self.assertLogs("basalt_bridge.integration.models") as logs:
            inherited = self.spec(profile="nested/config.json")
        self.assertEqual((inherited.path, inherited.gpu, inherited.max_context, inherited.kv),
                         (str(model), 0, 4096, "int8"))
        self.assertEqual(inherited.vision, "dynamic")
        self.assertTrue(all(key in logs.output[0] for key in ("alias", "server")))
        self.assertNotIn("value", logs.output[0])
        explicit = self.spec(profile="nested/config.json", context_length=2048, kv_cache="fp8", report=False)
        self.assertEqual((explicit.max_context, explicit.kv, explicit.model_id), (2048, "fp8", inherited.model_id))
        self.assertEqual((inherited.max_context, inherited.kv), (4096, "int8"))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            inherited.gpu = 1

    def test_vision_profile_inheritance_and_sidecar_override(self):
        self.put(self.extra, "same.basalt")
        for value in ("cpu", "1", 0, "off", None, "dynamic"):
            with self.subTest(value=value):
                self.put(self.extra, "vision.json", json.dumps({
                    "engine": {"vision": "dynamic"},
                    "models": [{"model": "same.basalt", "vision": value}],
                }).encode())
                if value in ("cpu", "1", 0):
                    with self.assertRaisesRegex(BasaltError, "Override the Profile"):
                        self.spec(profile="vision.json")
                else:
                    self.assertEqual(self.spec(profile="vision.json").vision, value or "off")
                self.assertEqual(self.spec(profile="vision.json", vision="off").vision, "off")
                self.assertEqual(self.spec(profile="vision.json", vision="dynamic").vision, "dynamic")

    def test_a04_bad_profile_and_explicit_types(self):
        self.put(self.extra, "same.basalt")
        self.put(self.extra, "other.basalt")
        for payload in (b'{"version":2,"version":2}', b'{"models":[],"engine":{"kv":NaN}}',
                        b'{"models":[{"model":"other.basalt"}]}',
                        b'{"models":[{"model":"same.basalt"},{"model":"same.basalt"}]}',
                        b'{"models":[{"model":"same.basalt","gpu":"0,1"}]}',
                        b'{"models":[{"model":"same.basalt","max-context":true}]}',
                        b'{"models":[{"model":"same.basalt","kv":"guess"}]}',
                        b'{"models":[{"model":"same.basalt","kv":"fp8","--kv":"fp16"}]}',
                        b" " * (1024 * 1024 + 1)):
            with self.subTest(payload=payload[:100]), self.assertRaises(BasaltError):
                self.put(self.extra, "profile.json", payload)
                self.spec(profile="profile.json")
        for kwargs in ({"context_length": True}, {"context_length": -1}, {"context_length": 2**31},
                       {"kv_cache": "guess"}, {"profile": "missing.json"}):
            with self.assertRaises(BasaltError):
                self.spec(**kwargs)

    def test_a05_external_model_id_and_no_managed_overrides(self):
        self.config = ServerConfig(mode=Mode.EXTERNAL, external_url="http://127.0.0.1:8080")
        external = self.spec("org/model")
        self.assertEqual((external.mode, external.model_id, external.path), (Mode.EXTERNAL, "org/model", None))
        for settings in ({"profile": "p.json"}, {"kv_cache": "fp16"}, {"context_length": 512}):
            with self.assertRaises(BasaltError):
                self.spec("org/model", **settings)
        for identifier in ("", " leading", "trailing ", "\nnew", "a" * 513):
            with self.assertRaises(BasaltError):
                self.spec(identifier)
        body = {"object": "list", "data": [{"id": "org/model"}]}
        client = SimpleNamespace(get=lambda *a, **kw: (200, body))
        self.assertEqual(external_ids(client, 0), ("org/model",))
        body["data"] *= 2
        with self.assertRaises(BasaltError):
            external_ids(client, 0)
