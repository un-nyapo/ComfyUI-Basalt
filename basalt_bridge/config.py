"""Read backend-only settings and credentials from owner-controlled files."""

import json
import math
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from .types import BasaltError, ErrorCode, Mode, ModelSpec

_MAX_SETTINGS = 64 * 1024


def strict_json(data: bytes):
    def reject_constant(_):
        raise ValueError("non-JSON number")

    def unique_pairs(pairs):
        result = {}
        for name, value in pairs:
            if name in result:
                raise ValueError("duplicate JSON key")
            result[name] = value
        return result

    def parse_number(text, convert):
        if len(text) > 128:
            raise ValueError("oversized JSON number")
        return convert(text)

    def finite_float(text):
        value = parse_number(text, float)
        if not math.isfinite(value):
            raise ValueError("non-finite JSON number")
        return value

    return json.loads(
        data.decode("utf-8"), parse_constant=reject_constant, parse_float=finite_float,
        parse_int=lambda text: parse_number(text, int), object_pairs_hook=unique_pairs,
    )


def absolute_path(value, label: str) -> Path:
    if not isinstance(value, (str, Path)) or not Path(value).is_absolute() or "\0" in str(value):
        raise BasaltError(ErrorCode.CONFIG, f"{label} requires an absolute path.")
    return Path(value)


def read_private_file(path: Path, label: str, limit: int = _MAX_SETTINGS, *, missing_ok=False):
    try:
        flags = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW
        with os.fdopen(os.open(path, flags), "rb") as file:
            info = os.fstat(file.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                raise BasaltError(ErrorCode.CONFIG, f"{label} must be an owner-only regular file (0600).")
            data = file.read(limit + 1)
    except FileNotFoundError:
        if missing_ok:
            return None
        raise BasaltError(ErrorCode.CONFIG, f"{label} is missing.") from None
    except (OSError, AttributeError):
        raise BasaltError(ErrorCode.CONFIG, f"Cannot open {label} securely.") from None
    if len(data) > limit:
        raise BasaltError(ErrorCode.CONFIG, f"{label} exceeds the size limit.")
    return data


def read_settings(path: Path, label: str, *, missing_ok=False) -> dict:
    data = read_private_file(path, label, missing_ok=missing_ok)
    if data is None:
        return {}
    try:
        value = strict_json(data)
    except (ValueError, RecursionError):
        raise BasaltError(ErrorCode.CONFIG, f"{label} contains invalid or empty JSON.") from None
    if not isinstance(value, dict):
        raise BasaltError(ErrorCode.CONFIG, f"{label} must contain a JSON object.")
    return value


def validate_token(token):
    if not isinstance(token, str) or not re.fullmatch(r"[\x21-\x7e]{1,4096}", token):
        raise BasaltError(ErrorCode.CONFIG, "The External key must be a single printable ASCII token.")


def parse_base_url(value):
    if not isinstance(value, str) or re.search(r"[\s\\?#\x00-\x1f\x7f]", value):
        raise BasaltError(ErrorCode.CONFIG, "External URL must be an HTTP(S) base URL.")
    try:
        url = urlsplit(value)
        port = url.port
        if (url.scheme not in ("http", "https") or not url.hostname or "@" in url.netloc
                or port == 0 or not url.netloc.isascii()
                or not re.fullmatch(r"[\w.:%-]+", url.hostname, re.ASCII)
                or (url.path and (not url.path.isascii() or url.path.startswith("//")))):
            raise ValueError
    except ValueError:
        raise BasaltError(ErrorCode.CONFIG, "External URL must be an HTTP(S) base URL without credentials.") from None
    return url


@dataclass(frozen=True)
class ServerConfig:
    mode: Mode = Mode.MANAGED
    basalt_root: str | None = None
    basalt_python: str | None = None
    managed_port: int | str = "auto"
    external_url: str | None = field(default=None, repr=False)
    external_key: str | None = field(default=None, repr=False)
    stop_on_exit: bool = True
    ram_floor_mib: int = 8192

    def __post_init__(self):
        if not isinstance(self.mode, Mode) or type(self.stop_on_exit) is not bool:
            raise BasaltError(ErrorCode.CONFIG, "Check mode and stop_on_exit.")
        if type(self.ram_floor_mib) is not int or self.ram_floor_mib < 8192:
            raise BasaltError(ErrorCode.CONFIG, "ram_floor_mib must be an integer of at least 8192 MiB.")
        if self.managed_port != "auto" and (
            type(self.managed_port) is not int or not 1 <= self.managed_port <= 65535
        ):
            raise BasaltError(ErrorCode.CONFIG, "managed_port must be auto or an integer from 1 to 65535.")
        for label in ("basalt_root", "basalt_python"):
            value = getattr(self, label)
            if value is not None:
                absolute_path(value, label)
        if self.mode is Mode.EXTERNAL:
            parse_base_url(self.external_url)
            if self.external_key is not None:
                validate_token(self.external_key)
        elif self.external_url is not None or self.external_key is not None:
            raise BasaltError(ErrorCode.CONFIG, "External settings require External mode.")


def load_server_config() -> ServerConfig:
    override = os.environ.get("COMFYUI_BASALT_CONFIG")
    if override is not None:
        path = absolute_path(override, "COMFYUI_BASALT_CONFIG")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", ""))
        if not base.is_absolute():
            base = Path.home() / ".config"
        path = base / "comfyui-basalt" / "server.json"
    data = read_settings(path, "server settings", missing_ok=override is None)
    allowed = {"mode", "basalt_root", "basalt_python", "managed_port", "external_url",
               "external_key_file", "stop_on_exit", "ram_floor_mib"}
    if data.keys() - allowed:
        raise BasaltError(ErrorCode.CONFIG, "Server settings contain an unknown key.")
    try:
        data["mode"] = Mode(data.get("mode", "managed"))
    except ValueError:
        raise BasaltError(ErrorCode.CONFIG, "Mode must be managed or external.") from None
    if "external_key_file" in data:
        if data["mode"] is not Mode.EXTERNAL:
            raise BasaltError(ErrorCode.CONFIG, "The External key file requires External mode.")
        key_path = absolute_path(data.pop("external_key_file"), "external_key_file")
        raw = read_private_file(key_path, "External key file", 4098)
        try:
            data["external_key"] = raw.removesuffix(b"\n").removesuffix(b"\r").decode("ascii")
        except UnicodeError:
            raise BasaltError(ErrorCode.CONFIG, "The External key file must contain an ASCII token.") from None
    return ServerConfig(**data)


def load_test_model() -> ModelSpec:
    path = absolute_path(os.environ.get("COMFYUI_BASALT_TEST_CONFIG"), "COMFYUI_BASALT_TEST_CONFIG")
    data = read_settings(path, "test model settings")
    if not {"model_id", "path"} <= data.keys() or data.keys() - {"model_id", "path", "gpu", "max_context", "kv"}:
        raise BasaltError(ErrorCode.CONFIG, "Test model settings require model_id and path. Check optional load settings.")
    return ModelSpec(**data)
