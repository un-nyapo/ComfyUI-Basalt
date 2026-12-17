"""Shared evidence contains only explicitly selected fields."""

import csv
import datetime
import hashlib
import io
import json
import os
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path

EXPECT = {
    "G01": "ComfyUI import and node listing, with no new Basalt process or listener",
    "G02": "Managed Ready, authenticated, Unloaded, same PID/generation/port on reuse",
    "G03": "Fixed conflict and auto selection, preserving the other listener",
    "G04": "Explicit stop and cancellation during registration, with child cleanup",
    "G05": "Standalone Python EOF and Runtime atexit cleanup",
    "G06": "Actual ComfyUI normal exit and Runtime cleanup",
    "G07": "CLI SIGTERM and cleanup by the Managed supervisor",
    "G08": "Forced exit with supervised cleanup, plus opt-out isolation and safe recovery",
    "G09": "External read and errors, with no stop authority",
    "G10": "Invalid Python, shared Python and invalid model rejected, then recovery",
}
STATUSES = ("PASS", "FAIL", "保留", "未実施")
FILES = {"environment.json", "results.json", "report.md", *(f"{key}.json" for key in EXPECT)}


def now():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")


def command(args, *, cwd=None, env=None, timeout=10):
    """Read small output from a trusted executable, without including stderr."""
    try:
        result = subprocess.run(args, cwd=cwd, env=env, timeout=timeout, check=True,
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return None
    if len(result.stdout) <= 65536:
        return result.stdout.decode(errors="replace").strip()
    return None


def version(text):
    match = re.fullmatch(r"v?\d[0-9A-Za-z.+!_~-]{0,59}", text or "")
    return match[0] if match else None


def sha(directory):
    # rev-parse walks upward, so verify the repository is rooted here.
    if command(["git", "rev-parse", "--show-toplevel"], cwd=directory) != str(directory.resolve()):
        return None
    value = command(["git", "rev-parse", "HEAD"], cwd=directory)
    return value if re.fullmatch(r"[0-9a-f]{40}", value or "") else None


def gpu_rows(query, fields):
    result = command(["nvidia-smi", f"--query-{query}=" + ",".join(fields),
                      "--format=csv,noheader,nounits"], timeout=4)
    if result is None:
        return None
    return [dict(zip(fields, (item.strip() for item in row)))
            for row in csv.reader(result.splitlines())
            if len(row) == len(fields) and all(re.fullmatch(r"[\w .+()\[\]/-]{1,100}", x.strip()) for x in row)]


def memory(process_ids=()):
    ram = {k: int(value.split()[0]) for line in Path("/proc/meminfo").read_text().splitlines()
           for k, _, value in [line.partition(":")] if k in ("MemTotal", "MemAvailable")}
    compute = gpu_rows("compute-apps", ("pid", "used_gpu_memory"))
    return {"ram_kib": ram, "vram_mib": gpu_rows("gpu", ("index", "memory.used", "memory.total")),
            "compute_mib": None if compute is None else [
                row for row in compute if row["pid"].isdigit() and int(row["pid"]) in process_ids]}


def atomic(path, payload):
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(payload, encoding="utf-8")
    temp.replace(path)


class Report:
    def __init__(self, parent, selected):
        parent.mkdir(parents=True, exist_ok=True)
        self.directory = Path(tempfile.mkdtemp(prefix="b1-result-", dir=parent)).absolute()
        self.results = {key: {"expected": expectation, "status": "未実施",
                              "actual": "未着手" if key in selected else "選択外"}
                        for key, expectation in EXPECT.items()}
        self.environment = {"started_at": now()}
        self.save()

    def save(self):
        counts = {status: sum(x["status"] == status for x in self.results.values()) for status in STATUSES}
        overall = next(status for status in ("FAIL", "保留", "未実施", "PASS") if counts[status])
        self.write("environment.json", self.environment)
        self.write("results.json", {"overall": overall, "counts": counts, "tests": self.results})
        preflight = "成功" if self.environment.get("preflight") == "完了" else "未完了"
        lines = ["# B-1 Gentoo 実機受入", "", f"- 対象SHA `{self.environment.get('bridge_sha') or '不明'}`",
                 f"- 事前確認 **{preflight}**",
                 f"- 判定 **{overall}**", "", "| ID | 期待結果 | 判定 | 実際の結果・根拠 |",
                 "| --- | --- | --- | --- |"]
        for key, row in self.results.items():
            lines.append(f"| {key} | {row['expected']} | {row['status']} | {row['actual']} |")
        atomic(self.directory / "report.md", "\n".join(lines) + "\n")

    def write(self, filename, value):
        atomic(self.directory / filename, json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def fingerprint(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def archive(directory, *, prefix="b1-result-", files=FILES):
    directory = directory.resolve(strict=True)
    if not (directory / "results.json").is_file() or not directory.name.startswith(prefix):
        raise ValueError("受入結果ディレクトリを指定してください")
    output = directory.with_suffix(".tar.gz")
    with tempfile.NamedTemporaryFile(dir=directory.parent, prefix=".acceptance-", delete=False) as temp:
        pending = Path(temp.name)
        try:
            with tarfile.open(fileobj=temp, mode="w:gz") as tar:
                for name in sorted(files):
                    path = directory / name
                    if not path.exists():
                        continue
                    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
                        info = tar.gettarinfo(fileobj=stream, arcname=f"{directory.name}/{name}")
                        if not info.isfile():
                            raise ValueError("証跡ファイルの形式が不正です")
                        info.uid = info.gid = 0
                        info.uname = info.gname = ""
                        tar.addfile(info, stream)
            pending.replace(output)
        finally:
            pending.unlink(missing_ok=True)
    atomic(output.with_suffix(".gz.sha256"), f"{fingerprint(output)}  {output.name}\n")
    return output


# Runtime lines are structured by runtime._log_state. Discard free-form suffixes.
_RUNTIME = re.compile(
    r"\b(managed|external) (Stopped|Starting|Ready|Stopping|Disconnected|Connecting|Unknown|Error)"
    r" generation=(\d+) pid=(\d+|None) port=(\d+|None) "
    r"(?:models=(\[(?:[\w' (),]+)?\]) external_sleep=(False|True|None)|([a-z_]+): )"
)
_ERRORS = {"config", "permission", "port", "launch", "exited", "ownership", "authentication",
           "unreachable", "deadline", "unsupported", "invalid_response", "inconsistent",
           "registration", "configuration_conflict", "cancelled", "stop"}


def log_tail(path, *, plugin=None):
    with path.open("rb") as stream:
        length = stream.seek(0, os.SEEK_END)
        stream.seek(max(0, length - 512 * 1024))
        lines = stream.read(512 * 1024).decode(errors="replace").splitlines()
    runtime = []
    for line in lines:
        match = _RUNTIME.search(line)
        if match:
            mode, phase, generation, pid, port, models, asleep, error = match.groups()
            # Only known phase names and bools can occur in this representation.
            if models and set(re.findall(r"[A-Za-z]+", models)) - {
                "Registering", "Unloaded", "Loading", "Awake", "Asleep", "Unknown", "Error", "True", "False", "None"
            }:
                models = None
            runtime.append({"mode": mode, "phase": phase, "generation": int(generation),
                            "pid": None if pid == "None" else int(pid), "port": None if port == "None" else int(port),
                            "models": models, "external_sleep": asleep, "error": error if error in _ERRORS else None})
    versions = {}
    for line in lines:
        match = re.search(r"\b(ComfyUI version|ComfyUI frontend version|pytorch version): (\S+)", line, re.I)
        if match and version(match[2]):
            versions[match[1].lower()] = match[2]
    return {
        "runtime": runtime[-200:], "truncated": length > 512 * 1024, "versions": versions,
        "plugin_imported": bool(plugin and any(re.search(r"\d+\.\d+ seconds:\s+" + re.escape(str(plugin)) + r"$", line)
                                               and "IMPORT FAILED" not in line for line in lines)),
        "test_socket_enabled": any("B-1 owner-only local test control is listening." in line for line in lines),
        "normal_comfy_exit": any(line.strip().endswith("Stopped server") for line in lines),
        "diagnostics": sorted({match[0] for line in lines
                               for match in re.finditer(r"\b(?:ModuleNotFoundError|ImportError|PermissionError|"
                                                       r"RuntimeError|OutOfMemoryError|Address already in use|"
                                                       r"IMPORT FAILED|unrecognized arguments)\b", line)}),
    }
