"""ComfyUI model paths and the small subset of Basalt v2 profiles we import."""

import hashlib
import logging
import os
import re
import stat
import time
from pathlib import Path, PureWindowsPath

from ..config import ServerConfig, strict_json
from ..types import BasaltError, ErrorCode, Mode, ModelSpec
from .http import BasaltClient, ReadRoute

MODEL_FOLDER = "basalt"
PROFILE_FOLDER = "basalt_profiles"
KV_FORMATS = ("fp16", "fp8", "int8", "nvfp4", "k8v4", "k8v5", "f32")
VISION_OPTIONS = ("auto", "off", "dynamic")
MAX_CONTEXT = 2**31 - 1
_MAX_PROFILE = 1024 * 1024
_LOG = logging.getLogger(__name__)
_PROFILE_KEYS = {"gpu", "max-context", "kv", "vision"}
_UNSUPPORTED_GPU = {"gpu-mode", "gpu-share"}
_SELECT_EXTERNAL_MODEL = "(Select an External model)"
_NO_EXTERNAL_MODEL = "(External models unavailable)"
_NO_LOCAL_MODEL = "(No Basalt models found)"


def register_folders(folders):
    folders.add_model_folder_path(MODEL_FOLDER, os.path.join(folders.models_dir, MODEL_FOLDER))
    for category, extension in ((MODEL_FOLDER, ".basalt"), (PROFILE_FOLDER, ".json")):
        paths, extensions = folders.folder_names_and_paths.setdefault(category, ([], set()))
        folders.folder_names_and_paths[category] = (paths, extensions | {extension})
    for root in folders.get_folder_paths(MODEL_FOLDER):
        folders.add_model_folder_path(PROFILE_FOLDER, root)


def _relative(name, extension):
    if (not isinstance(name, str) or len(name) > 4096 or "\0" in name or "\\" in name
            or PureWindowsPath(name).drive or any(part in ("", ".", "..", ".git") for part in name.split("/"))
            or Path(name).suffix.lower() != extension):
        raise BasaltError(ErrorCode.CONFIG, f"Select a valid root-relative {extension} file.")
    return name


def _identity(info):
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _resolve(folders, category, name, extension):
    name = _relative(name, extension)
    try:
        # A direct standard resolution determines precedence on every call. The
        # standard listing also excludes entries such as hidden .git trees.
        if name not in folders.get_filename_list(category):
            raise OSError
        selected = folders.get_full_path(category, name)
        if selected is None:
            raise OSError
        path = Path(selected)
        target = path.resolve(strict=True)
        if target.suffix.lower() != extension:
            raise OSError
        with os.fdopen(os.open(target, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as file:
            info = os.fstat(file.fileno())
            if (not stat.S_ISREG(info.st_mode) or not info.st_mode & 0o444 or not info.st_size
                    or path.resolve(strict=True) != target or _identity(target.stat()) != _identity(info)):
                raise OSError
    except (OSError, RuntimeError, ValueError):
        raise BasaltError(ErrorCode.CONFIG, f"The selected {extension} file is missing, empty or unreadable. Refresh model choices.") from None
    return path, target, _identity(info)


def _profile_error(message):
    return BasaltError(ErrorCode.CONFIG, "Basalt Profile " + message)


def _section(value, allowed):
    if not isinstance(value, dict):
        raise _profile_error("sections must be JSON objects.")
    normalized = {}
    for name, setting in value.items():
        key = name.strip().lower().replace("_", "-").removeprefix("--")
        if key in normalized:
            raise _profile_error("contains duplicate normalized setting names.")
        normalized[key] = setting
    if normalized.keys() & _UNSUPPORTED_GPU:
        raise _profile_error("gpu-mode and gpu-share are outside single-GPU B-2.")
    ignored = sorted(key for key in normalized.keys() - allowed if re.fullmatch(r"[a-z][a-z0-9-]{0,39}", key))
    return {key: value for key, value in normalized.items() if key in allowed}, ignored


def _profile(folders, name, target, *, report):
    path, actual, identity = _resolve(folders, PROFILE_FOLDER, name, ".json")
    return _read_profile(path, actual, identity, target, report=report)


def profile_load_settings(path: Path, target: Path):
    """Read the load settings for an explicitly configured Profile path."""
    try:
        actual = path.resolve(strict=True)
        if actual.suffix.lower() != ".json":
            raise OSError
        identity = _identity(actual.stat())
    except (OSError, RuntimeError, ValueError):
        raise _profile_error("must name an accessible JSON file.") from None
    settings, _, _ = _read_profile(path, actual, identity, target, report=False)
    _normalize_profile(settings)
    return settings


def _read_profile(path, actual, identity, target, *, report):
    try:
        with os.fdopen(os.open(actual, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb") as file:
            before = os.fstat(file.fileno())
            if not stat.S_ISREG(before.st_mode) or _identity(before) != identity:
                raise OSError
            data = file.read(_MAX_PROFILE + 1)
            if (_identity(os.fstat(file.fileno())) != identity or path.resolve(strict=True) != actual
                    or _identity(actual.stat()) != identity):
                raise OSError
        if len(data) > _MAX_PROFILE:
            raise ValueError
        document = strict_json(data)
    except (OSError, RuntimeError, ValueError):
        raise _profile_error("must be stable, strict JSON of at most 1 MiB.") from None
    if (not isinstance(document, dict) or type(document.get("version", 2)) is not int
            or document.get("version", 2) != 2 or document.keys() - {"version", "server", "engine", "models"}
            or not isinstance(document.get("server", {}), dict) or not isinstance(document.get("models"), list)):
        raise _profile_error("must use the Basalt JSON v2 structure.")
    common, ignored = _section(document.get("engine", {}), _PROFILE_KEYS)
    matches = []
    for row in document["models"]:
        if not isinstance(row, dict) or not isinstance(row.get("model"), str) or not row["model"].strip():
            raise _profile_error("requires a model path in each entry.")
        try:
            reference = (path.absolute().parent / Path(row["model"]).expanduser()).resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            raise _profile_error("contains a missing or invalid model reference.") from None
        if reference == target:
            matches.append(row)
    if len(matches) != 1:
        raise _profile_error("must contain exactly one entry for the selected model.")
    entry, extra = _section(matches[0], _PROFILE_KEYS | {"model"})
    entry.pop("model")
    ignored += extra
    if document.get("server"):
        ignored.append("server")
    if report and ignored:
        _LOG.warning("Basalt Profile skipped settings outside the load allowlist: %s.",
                     ", ".join(sorted(set(ignored))))
    return common | entry, hashlib.sha256(data).hexdigest(), (str(actual), identity)


def _integer(value, name, low, high):
    if type(value) is not int or not low <= value <= high:
        raise BasaltError(ErrorCode.CONFIG, f"{name} must be an integer from {low} to {high}.")
    return value


def _gpu(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,10}", value):
        value = int(value)
    return _integer(value, "Profile gpu (single device)", 0, MAX_CONTEXT)


def _normalize_profile(settings):
    gpu = _gpu(settings["gpu"]) if "gpu" in settings else None
    context = _integer(settings["max-context"], "Profile max-context", 1, MAX_CONTEXT) if "max-context" in settings else None
    kv = settings.get("kv")
    if "kv" in settings and (not isinstance(kv, str) or kv not in KV_FORMATS):
        raise _profile_error("kv must name a Basalt KV format.")
    return gpu, context, kv


def _profile_vision(value):
    if value is None:
        return "off"
    setting = str(value).strip().lower()
    if setting in ("off", "dynamic"):
        return setting
    if setting == "cpu" or re.fullmatch(r"[0-9]+", setting):
        raise BasaltError(ErrorCode.UNSUPPORTED, "Managed lazy Vision supports off or dynamic. Override the Profile's sidecar setting in the Loader.")
    raise _profile_error("vision must name a Basalt Vision mode or a device index.")


def model_spec(folders, config: ServerConfig, model, profile="default", context_length=0, kv_cache="auto", vision="auto", *, report=True):
    context = _integer(context_length, "context_length", 0, MAX_CONTEXT)
    if not isinstance(kv_cache, str) or kv_cache not in ("auto", *KV_FORMATS):
        raise BasaltError(ErrorCode.CONFIG, "Select auto or a supported Basalt KV format.")
    if not isinstance(vision, str) or vision not in VISION_OPTIONS:
        raise BasaltError(ErrorCode.CONFIG, "Select auto, off or dynamic for Vision.")
    if config.mode is Mode.EXTERNAL:
        if profile != "default" or context or kv_cache != "auto" or vision != "auto":
            raise BasaltError(ErrorCode.PERMISSION, "External uses the operator's Profile, Context, KV, GPU and Vision configuration.")
        valid_external_id(model)
        return ModelSpec(model, None, mode=Mode.EXTERNAL)
    _, path, identity = _resolve(folders, MODEL_FOLDER, model, ".basalt")
    settings, digest, profile_identity = (
        ({}, None, None) if profile == "default" else _profile(folders, profile, path, report=report)
    )
    gpu, inherited_context, inherited_kv = _normalize_profile(settings)
    selected_vision = _profile_vision(settings["vision"]) if vision == "auto" and "vision" in settings else vision
    internal_id = "basalt-" + hashlib.sha256(os.fsencode(path)).hexdigest()[:32]
    return ModelSpec(internal_id, str(path), gpu, context or inherited_context,
                     inherited_kv if kv_cache == "auto" else kv_cache,
                     identity=identity, selection=(model, profile, context, kv_cache, vision),
                     profile_digest=digest, profile_identity=profile_identity, vision=selected_vision)


def valid_external_id(model):
    if (not isinstance(model, str) or not 1 <= len(model) <= 512 or model in (_SELECT_EXTERNAL_MODEL, _NO_EXTERNAL_MODEL)
            or model != model.strip() or any(not character.isprintable() for character in model)):
        raise BasaltError(ErrorCode.CONFIG, "Select a valid registered External model ID.")


def external_model_rows(client, deadline, **kwargs):
    status, data = client.get(ReadRoute.MODELS, deadline, **kwargs)
    if status in (401, 403):
        raise BasaltError(ErrorCode.AUTH, "External model listing rejected authentication.")
    if status != 200 or data.get("object") != "list" or not isinstance(data.get("data"), list):
        raise BasaltError(ErrorCode.RESPONSE, "External model listing is unavailable or invalid.")
    result = {}
    seen = set()
    for row in data["data"]:
        model = row.get("id") if isinstance(row, dict) else None
        valid_external_id(model)
        if model in seen:
            raise BasaltError(ErrorCode.RESPONSE, "External model listing contains duplicate IDs.")
        seen.add(model)
        state = row.get("status")
        if isinstance(state, dict) and state.get("value") in ("starting", "failed"):
            continue
        result[model] = row
    return result


def external_ids(client, deadline, **kwargs):
    return tuple(external_model_rows(client, deadline, **kwargs))


def input_modalities(row):
    architecture = row.get("architecture")
    values = architecture.get("input_modalities") if isinstance(architecture, dict) else None
    if isinstance(values, list) and all(isinstance(value, str) for value in values):
        return tuple(values)
    return None


def model_choices(folders, config):
    if config.mode is Mode.EXTERNAL:
        try:
            client = BasaltClient(config.external_url, config.external_key)
            identifiers = external_ids(client, time.monotonic() + 0.75)
            return [_SELECT_EXTERNAL_MODEL, *identifiers] if identifiers else [_NO_EXTERNAL_MODEL]
        except BasaltError:
            return [_NO_EXTERNAL_MODEL]
    return folders.get_filename_list(MODEL_FOLDER) or [_NO_LOCAL_MODEL]
