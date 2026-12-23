import hashlib
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from tools import b4r3c as control
from tools.b2_acceptance import api
from tools.b4r3a import ROOT, b3, evidence, linux, trial
from .test_b4r3a import GPU, SHA, STOPPED


def run_upstream(call, log, installation):
    """Real ComfyUI cache, V3 execution, observer and history on the existing CPU host."""
    installation.behavior("b2_ready")
    operations = installation.root / "operations"
    prior = {}
    for case, (_, _, expected, _) in control.CASES.items():
        start = log.stat().st_size
        before = operations.stat().st_size
        nodes = control.graph(case, "test.basalt", "test.json")
        status, job = api.enqueue(call, nodes)
        assert status == 200 and job, case
        entry = api.history(call, job, time.monotonic() + 25)
        records = control.trace(log, start, log.stat().st_size)
        result = control.check_execution(case, job, entry, records, prior, nodes)
        prior = dict(result=result)
        routes = [json.loads(row)[0] for row in operations.read_bytes()[before:].splitlines()]
        assert routes == expected, (case, routes)
    print("B-4R-3C graphs, Control boundaries, cache, lists and POST orders passed on CPU")


class ControlTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "b4r3c-test1234"
        plugin = self.root / "base/custom_nodes/ComfyUI-Basalt"
        plugin.parent.mkdir(parents=True)
        plugin.symlink_to(ROOT)
        (plugin.parent / "b4r3c_fixture.py").symlink_to(ROOT / "tools/b4r3c_fixture.py")
        self.log = self.root / "host.log"
        self.log.write_text(f"B3 acceptance Bridge SHA {SHA}\n  0.1 seconds: {plugin}\n")
        self.e = self.root / "evidence"
        self.e.mkdir()
        self.host = linux.Process(101, 1, 101, 101, 10, "S", 1000, None)
        trial.private_json(self.e / "environment.json", dict(host=101, start_ticks=10, default_policy="Auto",
                           model_dev=1, model_inode=20, initial=STOPPED, gpu=[dict(index="0", uuid=GPU)]))
        self.state = STOPPED
        self.jobs = {}
        self.seq = 0
        self.fault = None
        self.hold = False
        for mock in (
            patch.object(b3, "approved_checkout", return_value=SHA),
            patch.object(Path, "samefile", return_value=True),
            patch.object(linux, "proc", return_value=self.host),
            patch.object(linux, "same", return_value=True),
            patch.object(linux, "processes", side_effect=self.processes),
            patch.object(linux, "owned_listeners", side_effect=self.listeners),
            patch.object(api, "call", side_effect=self.call),
            patch.object(control.auto, "status", side_effect=lambda host: self.state),
            patch.object(evidence, "gpu_rows", side_effect=self.gpu),
        ):
            mock.start()
            self.addCleanup(mock.stop)

    def processes(self):
        rows = [self.host]
        if pid := self.state.get("pid"):
            rows.append(linux.Process(pid - 10, 101, pid - 10, pid - 10, 89, "S", 1000, None))
            rows.append(linux.Process(pid, pid - 10, pid, pid, 90, "S", 1000, None))
        return rows

    def listeners(self, *args, **kwargs):
        rows = [] if self.fault == "host" else [dict(port=8218, owners=[101])]
        if pid := self.state.get("pid"):
            rows.append(dict(port=self.state["port"], owners=[pid]))
        return rows

    def gpu(self, query, fields):
        if self.fault == "gpu":
            return None
        if query == "gpu":
            return [{"uuid": GPU, "memory.free": "61", "memory.used": "30"}]
        return [dict(pid="101", gpu_uuid=GPU, used_gpu_memory="3")]

    def call(self, port, path, request=None):
        if path.startswith("/history/"):
            return 200, self.jobs
        self.assertEqual(path, "/prompt")
        case = request["prompt"]["6"]["inputs"]["label"]
        job = request["prompt_id"]
        operation, seed, routes, phase = control.CASES[case]
        restart = case == "G12" and self.hold
        gen = 2 if self.hold and case in ("G12", "G13") else 1
        pid = 300 + gen
        active = dict(STOPPED, phase="Ready", generation=gen, pid=pid, port=8000 + gen,
                      selected="model", models=[dict(phase="Awake")], external_sleep=False)
        if not routes:
            active = self.state
        held = phase == "Asleep" or (case == "G11" and self.hold)
        if seed is not None:
            self.state = (dict(STOPPED, generation=gen) if phase == "Stopped" else
                          dict(active, models=[dict(phase=phase)], external_sleep=held))
        values = ["trial-" + case] if seed is None else ["private text"]
        if self.fault == "different_cache":
            values = ["different cached text"]
        if case == "G12":
            values = [f"{i}|private text" for i in range(3)]
        lines = []

        def mark(event, node="5", state=active, **extra):
            record = dict(event=event, node=node, prompt=job, ns=len(lines), **extra)
            record.update({k: state.get(k) for k in ("phase", "pid", "port", "generation", "external_sleep", "selected")})
            record["models"] = [m["phase"] for m in state["models"]]
            record["digests"] = [hashlib.sha256(v.encode()).hexdigest() for v in values]
            lines.append("B4R3C " + json.dumps(record))

        def post(route):
            self.seq += 1
            lines.append(f"Basalt POST seq={self.seq} mode=managed route={route}")
            if route == api.CHAT:
                lines.append(f"Basalt chat input seq={self.seq} seed={seed} images=0 bytes=52")
                lines.append("Basalt chat finish mode=managed http=200 elapsed_s=0.115")
            else:
                lines.append(f"Managed Auto control route={route} http=200")

        release = f"Managed Auto release gpu={GPU} owned_vram_mib=0 vram_free_mib=61"
        if restart:
            lines.extend([release, "Managed Auto returned generation=1 pid=301 model=Stopped external_sleep=False"])
        if case == "G09" or restart or self.fault == "start":
            lines.extend([f"Managed Auto configuration generation={gen} model_dev=1 model_inode=20 gpu=0 context=8192 kv=int8",
                          f"Managed Vision generation={gen} mode=off"])
        for route in routes[:2]:
            post(route)
        if case == "G12":
            mark("list", "3")
        if self.fault != "skip":
            mark("enter", operation=[operation])
            mark("call", target=operation.lower())
        if self.fault == "duplicate":
            mark("call", target=operation.lower())
        if self.fault == "early":
            mark("receive", "6", self.state)
        for route in routes[2:]:
            post(route)
        if self.fault == "extra_post":
            post("/sleep")
        if self.fault == "premature":
            mark("done", state=self.state)
        if seed is not None:
            lines.extend([release, f"Managed Auto returned generation={gen} pid={pid} model={phase} external_sleep={held}"])
        if self.fault not in ("premature", "skip"):
            mark("done", state=self.state)
        mark("return", state=self.state)
        if self.fault != "early":
            mark("receive", "6", active if self.fault == "stale" else self.state)
        with self.log.open("a") as log:
            print(*lines, sep="\n", file=log)
        cached = ["1", "2"] if case == "G10" and self.fault != "uncached" else []
        if self.fault == "changed":
            values[0] += "!"
        elif self.fault == "swap":
            values.reverse()
        elif self.fault == "drop":
            values.pop()
        elif self.fault == "repeat":
            values[1] = values[0]
        self.jobs[job] = dict(prompt=[0, job, request["prompt"]],
                              status=dict(status_str="success", messages=[["execution_cached", {"nodes": cached}]]),
                              outputs={"6": {"text": values, "label": [case]}})
        return 200, {"prompt_id": job}

    def stage(self, case, confirm=None):
        args = SimpleNamespace(host_pid=101, run=self.root, port=8218, model="text.basalt", profile="b3-load.json",
                               case=case, expected_sha=SHA, comfy_root=self.root, timeout=5, confirm=confirm)
        self.assertEqual(control.run(args), 0)
        self.assertTrue(control.read(self.e / case / "summary.json")["reviewable"])

    def through(self, last, fault=None):
        previous = None
        for case in control.CASES:
            if case == last:
                self.fault = fault
            self.stage(case, previous)
            if case == last:
                return
            previous = case

    def test_graphs(self):
        for case in control.CASES:
            graph = control.graph(case, "m", "p")
            self.assertEqual(graph["6"]["inputs"]["value"], ["5", 0])
            self.assertEqual(graph["5"]["inputs"]["value"], ["3" if case == "G12" else "2", 0])
            if case.startswith("G08"):
                self.assertEqual(set(graph), {"2", "5", "6"})
                self.assertEqual(graph["2"]["class_type"], "B4R3CSource")
            else:
                self.assertEqual(graph["1"]["inputs"]["memory_policy"], "Keep")
                self.assertEqual(graph["2"]["class_type"], "BasaltGenerate")
                self.assertEqual(graph["2"]["inputs"]["model"], ["1", 0])
                if case == "G12":
                    self.assertEqual(graph["3"]["inputs"], {"text": ["2", 0]})
        first = control.graph("G09", "m", "p")
        first["6"]["inputs"]["label"] = "G10"
        self.assertEqual(first, control.graph("G10", "m", "p"))

    def test_truncated_trace(self):
        with self.assertRaises(SystemExit):
            control.trace(self.log, 0, self.log.stat().st_size + 1)

    def test_gates_and_exclusive_files(self):
        with self.assertRaises(SystemExit):
            self.stage("G08b")
        self.stage("G08a")
        with self.assertRaises(FileExistsError):
            self.stage("G08a")
        with self.assertRaises(FileExistsError):
            trial.private_json(self.e / "environment.json", {})
        self.assertEqual(len(self.jobs), 1)

    def test_hold_blocks_next(self):
        with self.assertRaises(SystemExit):
            self.through("G08a", "start")
        with self.assertRaises(SystemExit):
            self.stage("G08b", "G08a")
        self.assertEqual(len(self.jobs), 1)

    def test_residuals(self):
        state = dict(pid=301, port=8001)
        prior = [dict(processes=[dict(pid=291, session=291), dict(pid=301, session=301, ppid=291),
                                dict(pid=444, session=301)])]
        after = dict(processes=[], listeners=[], compute_by_session=[], compute_observation_available=True)
        control.check_absent(state, prior, after)
        for change in (dict(processes=[dict(pid=291, session=291)]), dict(processes=[dict(pid=444, session=301)]),
                       dict(listeners=[dict(owners=[], port=8001)]),
                       dict(compute_by_session=[dict(pid="444")]), dict(compute_observation_available=False)):
            with self.assertRaises(SystemExit):
                control.check_absent(state, prior, after | change)

    def test_surviving_hold(self):
        self.hold = True
        self.through("G13")

    def test_full_run_collection_and_redaction(self):
        self.through("G13")
        # Execute the documented function against a harmless argument recorder.
        (self.e / "G07").mkdir()
        (self.e / "G07/before.json").write_text("old")
        doc = (ROOT / "docs/b-4r-3a-gentoo.md").read_text()
        function = "b4r_snap() {" + doc.split("b4r_snap() {")[1].split("\n}")[0] + "\n}"
        args = subprocess.check_output(["bash", "-c", function + '\nE=$1; STAGE=b4r3c; PY=echo; b4r_snap exit',
                                        "test", str(self.e)], text=True).split()
        paths = control.snapshots(self.e, control.CASES)
        self.assertCountEqual([args[i+1] for i, arg in enumerate(args) if arg == "--previous"], list(map(str, paths)))
        final = control.read(self.e / "G13/after.json")
        final.update(processes=[], listeners=[], compute_by_session=[])
        trial.private_json(self.e / "exit.json", final)
        control.verify_exit(self.e)
        original = (self.e / "exit.json").read_text()
        final["previous_identities"].pop()
        (self.e / "exit.json").write_text(json.dumps(final))
        with self.assertRaises(SystemExit):
            control.verify_exit(self.e)
        (self.e / "exit.json").write_text(original)
        (self.e / "exit-code.txt").write_text("143")
        (self.e / "notes.txt").write_text("local checks")
        share = control.prepare_share(self.root)
        files = [p for p in share.rglob("*") if p.is_file()]
        self.assertEqual(len(files), 52)
        contents = "".join(p.read_text() for p in files)
        for private in ("private text", str(ROOT), GPU, final["boot_id"], "G07"):
            self.assertNotIn(private, contents)
        for case in control.CASES:
            self.assertEqual({p.name for p in (share / "evidence" / case).iterdir()}, set(control.FILES))

        doc = (ROOT / "docs/b-4r-3c-gentoo.md").read_text()
        blocks = [part.split("```")[0] for part in doc.split("```bash\n")[1:]]
        for block in blocks:
            subprocess.run(["bash", "-n"], input=block, text=True, check=True)
        (share / "evidence" / "G13/extra.txt").write_text("never share")
        subprocess.run(["bash", "-c", 'RUN=$1\n' + blocks[-1], "test", str(self.root)],
                       check=True, stdout=subprocess.DEVNULL)
        archive = self.root / (self.root.name + ".tar.gz")
        with tarfile.open(archive) as stream:
            self.assertCountEqual(stream.getnames(), [str(p.relative_to(share)) for p in files])
        checksum = Path(str(archive) + ".sha256").read_text()
        self.assertEqual(checksum.split()[0], hashlib.sha256(archive.read_bytes()).hexdigest())


def rejected(case, fault):
    def test(self):
        with self.assertRaises(SystemExit):
            self.through(case, fault)
        self.assertFalse(control.read(self.e / case / "summary.json")["reviewable"])
    return test


for case, faults in (("G08a", ("host", "gpu", "skip")),
                     ("G09", ("early", "premature", "stale", "extra_post")),
                     ("G10", ("uncached", "skip", "changed", "different_cache")),
                     ("G12", ("swap", "drop", "repeat", "duplicate"))):
    for fault in faults:
        setattr(ControlTests, f"test_{case}_{fault}", rejected(case, fault))
