"""Single-server lifecycle and concurrency policy."""

import atexit
import logging
import threading
import time
from concurrent.futures import Future, TimeoutError as WaitTimeout
from dataclasses import dataclass, field

from .config import ServerConfig, load_server_config
from .integration.http import BasaltClient, HTTPPolicy
from .integration.observation import Observation, observe
from .integration.process import LOOPBACK, LaunchPlan, OwnedProcess, ProcessManager
from .types import BasaltError, ErrorCode, Mode, ModelPhase, ModelSpec, ModelState, Phase, RuntimeState

_LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Timing:
    startup: float = 120.0
    observation: float = 12.0
    interval: float = 0.2
    auto_attempts: int = 3
    terminate: float = 15.0
    kill: float = 3.0
    release: float = 3.0
    http: HTTPPolicy = HTTPPolicy()


@dataclass
class _Read:
    plan: LaunchPlan | None
    may_start: bool
    cancelled: threading.Event = field(default_factory=threading.Event)
    result: Future = field(default_factory=Future)


class Runtime:
    def __init__(self, config: ServerConfig, *, timing: Timing = Timing(), processes=None):
        self.config = config
        self._timing = timing
        self._processes = processes if processes is not None else ProcessManager(config)
        self._lock = threading.RLock()
        self._generation = 0
        self._child: OwnedProcess | None = None
        self._plan: LaunchPlan | None = None
        self._read: _Read | None = None
        self._stopping: Future | None = None
        self._cleanup_failed = False
        self._exiting = False
        self._state = self._new_state(self._idle_phase)
        self._external_observed = False

    @property
    def _idle_phase(self):
        return Phase.STOPPED if self.config.mode is Mode.MANAGED else Phase.DISCONNECTED

    def _new_state(self, phase, *, observation=None, error=None):
        child = self._child
        return RuntimeState(
            mode=self.config.mode, phase=phase, generation=self._generation,
            pid=child.pid if child else None, port=child.port if child else None,
            models=observation.models if observation else (),
            selected=observation.selected if observation else None,
            external_sleep=observation.external_sleep if observation else None,
            capabilities=observation.capabilities if observation else None,
            checked_at=time.monotonic() if observation else None,
            error=error.code if error else None, detail=error.message if error else None,
        )

    @staticmethod
    def _cancelled():
        return BasaltError(ErrorCode.CANCELLED, "A stop invalidated this request. Make a new explicit request.")

    def _check_current(self, request):
        if self._read is not request or request.cancelled.is_set():
            raise self._cancelled()

    def _begin(self, plan, may_start):
        request = self._read
        if request is not None:
            self._check_current(request)
            if request.plan != plan:
                raise BasaltError(ErrorCode.CONFLICT, "A different configuration is being checked.")
            return request, False
        request = self._read = _Read(plan, may_start)
        if self.config.mode is Mode.EXTERNAL:
            self._state = self._new_state(Phase.CONNECTING)
        elif self._child is None:
            self._state = self._new_state(Phase.STARTING)
        else:
            self._state = self._new_state(Phase.UNKNOWN)
        return request, True

    def ensure_ready(self, model: ModelSpec | None = None) -> RuntimeState:
        """Explicitly start a managed server or connect to an External server."""
        with self._lock:
            if self._exiting or self._stopping is not None:
                raise self._cancelled()
            if self._cleanup_failed:
                raise BasaltError(ErrorCode.STOP, "Previous cleanup is incomplete. Retry stop before starting.")
            plan = None
            if self.config.mode is Mode.MANAGED:
                if model is None:
                    raise BasaltError(ErrorCode.CONFIG, "Managed mode requires a trusted local model specification.")
                plan = self._processes.prepare(model)
                if self._plan is not None and self._plan != plan:
                    raise BasaltError(ErrorCode.CONFLICT, "The owned server has a different model or launch configuration. Stop it first.")
            elif model is not None:
                raise BasaltError(ErrorCode.PERMISSION, "External mode does not accept a local model specification.")
            request, leader = self._begin(plan, may_start=True)
        return self._read_result(request, leader)

    def status(self) -> RuntimeState:
        """Observe the existing connection. This entry never starts Basalt."""
        with self._lock:
            if self._stopping is not None or self._cleanup_failed:
                return self._state
            if self._read is not None:
                if self._state.phase in (Phase.STARTING, Phase.CONNECTING):
                    return self._state
                request, leader = self._read, False
            elif self._child is not None or self._external_observed:
                request, leader = self._begin(self._plan, may_start=False)
            else:
                return self._state
        try:
            return self._read_result(request, leader)
        except BasaltError:
            with self._lock:
                return self._state

    def _read_result(self, request, leader):
        if leader:
            self._run_read(request)
        return request.result.result()

    def _run_read(self, request):
        snapshot = None
        error = None
        interrupted = None
        try:
            if self.config.mode is Mode.MANAGED:
                child, generation, snapshot = self._managed(request)
            else:
                child, generation, snapshot = self._external(request)
            with self._lock:
                self._check_current(request)
                if generation != self._generation or child is not self._child:
                    raise self._cancelled()
                if child is not None and not child.alive():
                    raise BasaltError(ErrorCode.EXITED, "The owned Basalt child exited before Ready.")
                state = self._state = self._new_state(Phase.READY, observation=snapshot)
                self._log_state()
                self._read = None
                request.result.set_result(state)
                return
        except BasaltError as failure:
            error = failure
        except BaseException as failure:
            if not isinstance(failure, Exception):
                interrupted = failure
            error = BasaltError(ErrorCode.CANCELLED if interrupted else ErrorCode.LAUNCH,
                                "Readiness was interrupted." if interrupted else "Basalt readiness failed internally.")

        with self._lock:
            child = self._child
            cleanup = child is not None and not (request.cancelled.is_set() or self._cleanup_failed) and (
                self._state.phase is Phase.STARTING or not child.alive()
                or error.code in (ErrorCode.AUTH, ErrorCode.OWNERSHIP, ErrorCode.PORT)
            )
        if cleanup:
            try:
                self._end_child(child)
            except BasaltError as stop_error:
                error = stop_error
            except BaseException as stop_error:
                with self._lock:
                    self._cleanup_failed = True
                if not isinstance(stop_error, Exception):
                    interrupted = stop_error
                error = BasaltError(ErrorCode.STOP, "Cleanup was interrupted. Retry stop before starting.")

        with self._lock:
            if request.cancelled.is_set():
                error = self._cancelled()
            else:
                phase = Phase.ERROR
                if error.code in (ErrorCode.RESPONSE, ErrorCode.INCONSISTENT, ErrorCode.OWNERSHIP) or (
                    error.code in (ErrorCode.UNREACHABLE, ErrorCode.DEADLINE)
                    and self._state.phase is Phase.UNKNOWN
                ):
                    phase = Phase.UNKNOWN
                if error.code is ErrorCode.REGISTRATION and request.plan is not None:
                    model_id = request.plan.model_id
                    snapshot = Observation((ModelState(model_id, ModelPhase.ERROR),), model_id)
                else:
                    snapshot = None
                self._state = self._new_state(phase, observation=snapshot, error=error)
                self._log_state()
            self._read = None
            request.result.set_exception(BasaltError(error.code, error.message))
        if interrupted is not None:
            raise interrupted

    def _external(self, request):
        with self._lock:
            self._check_current(request)
            self._external_observed = True
            generation = self._generation
        client = BasaltClient(self.config.external_url, self.config.external_key, self._timing.http)
        snapshot = observe(client, time.monotonic() + self._timing.observation)
        if snapshot.registering:
            raise BasaltError(ErrorCode.UNREACHABLE, "External Basalt is still registering models. Check again.")
        return None, generation, snapshot

    def _managed(self, request):
        with self._lock:
            self._check_current(request)
            child = self._child
            generation = self._generation
        if child is not None and child.alive():
            snapshot = self._probe_child(request, child, time.monotonic() + self._timing.observation)
            if snapshot is None or snapshot.registering:
                raise BasaltError(ErrorCode.INCONSISTENT, "The existing managed server no longer reports completed registration.")
            return child, generation, snapshot

        if child is not None:
            self._end_child(child)
            if not request.may_start:
                raise BasaltError(ErrorCode.EXITED, "The owned Basalt child exited. Request a new start.")
        deadline = time.monotonic() + self._timing.startup
        self._processes.validate_python(request.plan, deadline)
        attempts = self._timing.auto_attempts if request.plan.port == "auto" else 1
        for attempt in range(attempts):
            with self._lock:
                self._check_current(request)
                if time.monotonic() >= deadline:
                    raise BasaltError(ErrorCode.DEADLINE, "Managed startup exceeded its deadline.")
            port = self._processes.port_candidate(request.plan.port)
            child = self._processes.spawn(request.plan, port)
            with self._lock:
                # Keep the handle for stop(), even if it cancelled this read during spawn.
                self._child = child
                self._plan = request.plan
                self._check_current(request)
                self._generation += 1
                generation = self._generation
                self._state = self._new_state(Phase.STARTING)
                self._log_state()
            try:
                activate = getattr(child, "activate", None)
                if activate is not None:
                    def permit(arm):
                        # Serialize only the nonblocking permission send with stop().
                        with self._lock:
                            self._check_current(request)
                            arm()

                    activate(deadline, request.cancelled, self._timing, self._supervisor_lost, permit)
                snapshot = self._wait_ready(request, child, deadline)
                return child, generation, snapshot
            except BasaltError as failure:
                if failure.code is not ErrorCode.PORT or attempt + 1 == attempts or child.has_seen_listener():
                    raise
                self._end_child(child)
        raise AssertionError("Expected at least one managed port attempt")

    def _supervisor_lost(self, child):
        with self._lock:
            if child is self._child and self._stopping is None and self._state.phase is Phase.READY:
                error = BasaltError(ErrorCode.OWNERSHIP, "Managed supervisor connection was lost.")
                self._state = self._new_state(Phase.UNKNOWN, error=error)
                self._log_state()

    def _probe_child(self, request, child, deadline):
        with self._lock:
            self._check_current(request)
        if not child.verify_listener():
            if getattr(child, "supervision_lost", False):
                raise BasaltError(ErrorCode.OWNERSHIP, "Managed supervisor connection was lost.")
            if not child.alive():
                if not child.has_seen_listener() and self._processes.occupied(child.port):
                    raise BasaltError(ErrorCode.PORT, "Another service bound the managed candidate port.")
                raise BasaltError(ErrorCode.EXITED, "Basalt exited before the read completed. Check its dedicated environment.")
            return None
        client = BasaltClient(f"http://{LOOPBACK}:{child.port}", child.key, self._timing.http,
                              verify_peer=child.verify_listener)
        snapshot = observe(client, deadline, managed_model=request.plan.model_id)
        if not child.verify_listener():
            raise BasaltError(ErrorCode.OWNERSHIP, "Basalt's managed listener disappeared during the read.")
        return snapshot

    def _wait_ready(self, request, child, deadline):
        while time.monotonic() < deadline:
            try:
                snapshot = self._probe_child(request, child, deadline)
                if snapshot is not None and not snapshot.registering:
                    if time.monotonic() < deadline:
                        return snapshot
                    break
                if snapshot is not None:
                    with self._lock:
                        self._check_current(request)
                        self._state = self._new_state(Phase.STARTING, observation=snapshot)
            except BasaltError as error:
                if error.code not in (ErrorCode.UNREACHABLE, ErrorCode.DEADLINE):
                    raise
            if request.cancelled.wait(max(0, min(self._timing.interval, deadline - time.monotonic()))):
                raise self._cancelled()
        raise BasaltError(ErrorCode.DEADLINE, "Managed readiness exceeded its deadline. Check installation and model registration.")

    def _end_child(self, child):
        try:
            self._processes.stop(child, self._timing.terminate, self._timing.kill, self._timing.release)
        except BasaltError:
            with self._lock:
                self._cleanup_failed = True
            raise
        with self._lock:
            if self._child is child:
                self._child = self._plan = None
                self._cleanup_failed = False

    def stop(self) -> RuntimeState:
        """Invalidate outstanding reads and stop only the child held by this Runtime."""
        if self.config.mode is Mode.EXTERNAL:
            raise BasaltError(ErrorCode.PERMISSION, "External mode does not allow stopping a server.")
        with self._lock:
            result = self._stopping
            leader = result is None
            if leader:
                if self._read is None and self._child is None and self._state.phase is Phase.STOPPED:
                    return self._state
                result = self._stopping = Future()
                request = self._read
                self._generation += 1
                if request is not None:
                    request.cancelled.set()
                self._state = self._new_state(Phase.STOPPING)
                self._log_state()
        if not leader:
            return result.result()
        error = None
        interrupted = None
        try:
            if request is not None:
                wait = (self._timing.observation + self._timing.http.request_timeout
                        + self._timing.terminate + self._timing.kill + self._timing.release + 1)
                try:
                    request.result.result(timeout=wait)
                except BasaltError:
                    pass
                except WaitTimeout:
                    raise BasaltError(ErrorCode.STOP, "The cancelled read did not finish. Retry stop.") from None
            with self._lock:
                child = self._child
            if child is not None:
                self._end_child(child)
        except BasaltError as failure:
            error = failure
        except BaseException as failure:
            if not isinstance(failure, Exception):
                interrupted = failure
            error = BasaltError(ErrorCode.STOP, "Stop did not complete. Retry stop and inspect the child.")

        with self._lock:
            self._stopping = None
            self._cleanup_failed = error is not None
            phase = Phase.UNKNOWN if error and error.code is ErrorCode.OWNERSHIP else Phase.ERROR if error else Phase.STOPPED
            self._state = self._new_state(phase, error=error)
            self._log_state()
            if error:
                result.set_exception(BasaltError(error.code, error.message))
            else:
                result.set_result(self._state)
        if interrupted is not None:
            raise interrupted
        return result.result()

    def _log_state(self):
        state = self._state
        if state.error:
            _LOG.warning("%s %s generation=%s pid=%s port=%s %s: %s", state.mode.value, state.phase.value,
                         state.generation, state.pid, state.port, state.error.value, state.detail)
        else:
            _LOG.info("%s %s generation=%s pid=%s port=%s models=%s external_sleep=%s",
                      state.mode.value, state.phase.value, state.generation, state.pid, state.port,
                      [(model.phase.value, model.loaded, model.loading) for model in state.models],
                      state.external_sleep)

    def _shutdown(self):
        with self._lock:
            self._exiting = True
        if self.config.mode is Mode.MANAGED and self.config.stop_on_exit:
            try:
                self.stop()
            except BasaltError:
                # stop() has already recorded the classification and recovery information.
                pass


_runtime = None
_runtime_lock = threading.Lock()


def get_runtime() -> Runtime:
    """Get the process-wide backend. Configuration I/O occurs on first use."""
    global _runtime
    with _runtime_lock:
        if _runtime is None:
            _runtime = Runtime(load_server_config())
            atexit.register(_runtime._shutdown)
        return _runtime
