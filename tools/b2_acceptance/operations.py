"""Read an append-only trial log by byte position and keep only approved fields."""

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

_POST = re.compile(r"\bBasalt POST seq=([1-9][0-9]{0,14}) mode=(managed|external) "
                   r"route=(/v1/chat/completions|/v1/load|/v1/unload|/wake|/sleep)$")
_PATTERNS = {
    "post": _POST,
    "chat_input": re.compile(r"\bBasalt chat input seq=([1-9]\d{0,14}) seed=(\d{1,10}|None) "
                             r"images=(\d{1,2}) bytes=(\d{1,10})$"),
    "chat_finish": re.compile(r"\bBasalt chat finish mode=(managed|external) http=(\d{3}) elapsed_s=([\d.]+)$"),
    "control": re.compile(r"\bManaged Auto control route=(/wake|/sleep|/v1/load|/v1/unload) http=(\d{3})$"),
    "config": re.compile(r"\bManaged Auto configuration generation=(\d+) model_dev=(\d+) model_inode=(\d+) "
                         r"gpu=(\d+|None) context=(\d+|None) kv=(fp16|fp8|int8|nvfp4|k8v4|k8v5|f32|None)$"),
    "memory": re.compile(r"\bManaged Auto (prepare|sleep check|release) gpu=(gpu-[0-9a-f-]{36}) "
                         r"((?:[a-z_]+=(?:\d+|None)(?: |$))+)$", re.IGNORECASE),
    "returned": re.compile(r"\bManaged Auto returned generation=(\d+) pid=(\d+) model=(Asleep|Unloaded|Stopped) "
                           r"external_sleep=(True|False)$"),
}
_MARKERS = ("Basalt POST seq=", "Basalt chat finish mode=", "Managed Auto control route=",
            "Managed Auto configuration generation=", "Managed Auto returned generation=")
_MAX_LINE = 1024 * 1024


@dataclass
class OperationLog:
    path: Path
    offset: int = 0
    sequence: int = 0
    identity: tuple | None = None
    anchor: bytes = b""
    records: list = field(default_factory=list)
    issues: list = field(default_factory=list)

    def _issue(self, reason):
        if reason not in self.issues:
            self.issues.append(reason)

    def scan(self, *, final=False):
        if not self.issues:
            try:
                self._consume(final=final)
            except OSError:
                self._issue("log_unavailable")
        return {"offset": self.offset, "post_sequence": self.sequence, "issues": list(self.issues)}

    def _consume(self, *, final):
        with self.path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            identity = (info.st_dev, info.st_ino)
            current = self.path.stat()
            if identity != (current.st_dev, current.st_ino):
                self._issue("log_replaced_or_truncated")
                return
            if self.identity is None:
                self.identity = identity
            if identity != self.identity or info.st_size < self.offset:
                self._issue("log_replaced_or_truncated")
                return
            stream.seek(self.offset - len(self.anchor))
            if stream.read(len(self.anchor)) != self.anchor:
                self._issue("log_cursor_changed")
                return
            # Read only bytes present at this checkpoint. Bytes written while
            # reading belong to the next checkpoint.
            while self.offset < info.st_size:
                line = stream.readline(min(_MAX_LINE + 1, info.st_size - self.offset))
                if len(line) > _MAX_LINE:
                    self._issue("log_line_too_large")
                    return
                if not line.endswith(b"\n"):
                    if final:
                        self._issue("log_incomplete_line")
                    return
                self._record(line.decode("utf-8", errors="replace").rstrip(), self.offset)
                self.offset += len(line)
                self.anchor = (self.anchor + line)[-128:]
                if self.issues:
                    return

    def _record(self, line, position):
        for kind, pattern in _PATTERNS.items():
            if match := pattern.search(line):
                groups = list(match.groups())
                if kind == "post":
                    sequence = int(groups[0])
                    if sequence != self.sequence + 1:
                        self._issue("post_sequence_gap")
                    self.sequence = sequence
                self.records.append({"offset": position, "kind": kind, "fields": groups})
                return
        if any(marker in line for marker in _MARKERS):
            self._issue("invalid_operation_record")

    def between(self, before, after):
        if before["issues"] or after["issues"] or self.issues or after["offset"] < before["offset"]:
            return None
        return [row for row in self.records if before["offset"] <= row["offset"] < after["offset"]]
