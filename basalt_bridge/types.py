"""Configuration-independent Runtime contracts."""

from dataclasses import dataclass, field
from enum import Enum


class Mode(str, Enum):
    MANAGED = "managed"
    EXTERNAL = "external"


class MemoryPolicy(str, Enum):
    AUTO = "auto"
    KEEP = "keep"
    SLEEP = "sleep"
    UNLOAD = "unload"


class MemoryControl(str, Enum):
    SLEEP = "sleep"
    UNLOAD = "unload"
    SHUTDOWN = "shutdown"


@dataclass(frozen=True)
class MemoryResult:
    operation: MemoryControl
    changed: bool


class Phase(str, Enum):
    STOPPED = "Stopped"
    STARTING = "Starting"
    DISCONNECTED = "Disconnected"
    CONNECTING = "Connecting"
    READY = "Ready"
    STOPPING = "Stopping"
    UNKNOWN = "Unknown"
    ERROR = "Error"


class ModelPhase(str, Enum):
    REGISTERING = "Registering"
    UNLOADED = "Unloaded"
    LOADING = "Loading"
    AWAKE = "Awake"
    ASLEEP = "Asleep"
    UNKNOWN = "Unknown"
    ERROR = "Error"


class ErrorCode(str, Enum):
    CONFIG = "config"
    PERMISSION = "permission"
    PORT = "port"
    LAUNCH = "launch"
    EXITED = "exited"
    OWNERSHIP = "ownership"
    AUTH = "authentication"
    UNREACHABLE = "unreachable"
    DEADLINE = "deadline"
    UNSUPPORTED = "unsupported"
    MODEL_UNSUPPORTED = "model_unsupported"
    RESPONSE = "invalid_response"
    INCONSISTENT = "inconsistent"
    REGISTRATION = "registration"
    CONFLICT = "configuration_conflict"
    CANCELLED = "cancelled"
    STOP = "stop"
    RAM = "ram"
    VRAM = "vram"
    CAPACITY = "capacity"
    OBSERVATION = "observation"


class BasaltError(Exception):
    def __init__(self, code: ErrorCode, message: str):
        self.code = code
        self.message = message
        super().__init__(f"{code.value}: {message}")


@dataclass(frozen=True)
class ModelSpec:
    """Trusted local input. The integration layer validates and normalizes it."""

    model_id: str
    path: str | None = field(repr=False)
    gpu: int | None = None
    max_context: int | None = None
    kv: str | None = None
    mode: Mode = Mode.MANAGED
    identity: tuple[int, int, int, int, int] | None = None
    selection: tuple[str, str, int, str, str] | None = field(default=None, repr=False)
    profile_digest: str | None = field(default=None, repr=False)
    profile_identity: tuple[str, tuple[int, int, int, int, int]] | None = field(default=None, repr=False)
    vision: str = "auto"
    memory_policy: MemoryPolicy = MemoryPolicy.AUTO


@dataclass(frozen=True)
class ModelState:
    model_id: str
    phase: ModelPhase
    loaded: bool | None = None
    loading: bool | None = None
    asleep: bool | None = None


@dataclass(frozen=True)
class Capabilities:
    openapi_routes: tuple[str, ...] | None = None
    props_features: tuple[str, ...] | None = None
    input_modalities: tuple[str, ...] | None = None
    reasoning_efforts: tuple[str, ...] | None = None
    kv_formats: tuple[str, ...] | None = None


@dataclass(frozen=True)
class RuntimeState:
    mode: Mode
    phase: Phase
    generation: int
    pid: int | None = None
    port: int | None = None
    models: tuple[ModelState, ...] = ()
    selected: str | None = None
    external_sleep: bool | None = None
    capabilities: Capabilities | None = None
    in_flight: int | None = None
    queued: int | None = None
    transitioning: bool | None = None
    checked_at: float | None = None  # monotonic clock
    error: ErrorCode | None = None
    detail: str | None = None
