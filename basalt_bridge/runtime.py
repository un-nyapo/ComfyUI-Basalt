"""Single-server lifecycle and concurrency policy."""

import atexit
import logging
import threading
import time
from concurrent.futures import Future, TimeoutError as WaitTimeout
from contextlib import contextmanager
from dataclasses import dataclass, field

from .config import ServerConfig, load_server_config
from .generation import MAX_SEED, chat_result
from .integration.http import BasaltClient, ChatAttempt, HTTPPolicy, PostRoute, ReadRoute, prepare_chat, validate_vision_chat
from .integration.images import MAX_IMAGES, image_storage
from .integration.memory import Admission, ManagedMemory
from .integration.models import external_model_rows, input_modalities
from .integration.planning import ProbeRecoveryError
from .integration.observation_gate import observation_scope
from .integration.observation import Observation, external_activity, observe
from .integration.process import LOOPBACK, LaunchPlan, OwnedProcess, ProcessManager
from .messages import history_images, validate_history
from .types import (BasaltError, ErrorCode, MemoryControl, MemoryPolicy, MemoryResult, Mode, ModelPhase,
                    ModelSpec, ModelState, Phase, RuntimeState)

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
    load: float = 300.0
    generate: float = 900.0
    park: float = 120.0
    settle: float = 15.0
    external_recheck: float = 4.0


@dataclass
class _Read:
    plan: LaunchPlan | None
    may_start: bool
    check: object = None
    thread: int = field(default_factory=threading.get_ident)
    deadline: float | None = None
    before_spawn: object = None
    startup_memory: object = None
    cancelled: threading.Event = field(default_factory=threading.Event)
    result: Future = field(default_factory=Future)


@dataclass
class _Operation:
    interrupt: object
    thread: int = field(default_factory=threading.get_ident)
    cancelled: threading.Event = field(default_factory=threading.Event)
    finished: threading.Event = field(default_factory=threading.Event)
    interruption: BaseException | None = None

    def check(self):
        if self.interruption is not None:
            raise self.interruption
        if self.cancelled.is_set():
            raise Runtime._cancelled()
        try:
            self.interrupt()
        except BaseException as error:
            self.interruption = error
            raise


class Runtime:
    def __init__(self, config: ServerConfig, *, timing: Timing = Timing(), processes=None, memory=ManagedMemory):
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
        self._operation: _Operation | None = None
        self._queue = threading.Lock()
        self._stop_epoch = 0
        self._memory_factory = memory
        self._memory_history = {}
        self._gpu_owner = None
        self._gpu_fault = False
        self._probe_fault = False
        self._post_sequence = 0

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
            in_flight=observation.in_flight if observation else None,
            queued=observation.queued if observation else None,
            transitioning=observation.transitioning if observation else None,
            checked_at=time.monotonic() if observation else None,
            error=error.code if error else None, detail=error.message if error else None,
        )

    @staticmethod
    def _cancelled():
        return BasaltError(ErrorCode.CANCELLED, "A stop invalidated this request. Make a new explicit request.")

    def _check_current(self, request):
        if self._read is not request or request.cancelled.is_set():
            raise self._cancelled()
        if request.check is not None:
            request.check()

    def _begin(self, plan, may_start, check=None, deadline=None, before_spawn=None, startup_memory=None):
        request = self._read
        if request is not None:
            self._check_current(request)
            if request.plan != plan:
                raise BasaltError(ErrorCode.CONFLICT, "A different configuration is being checked.")
            return request, False
        request = self._read = _Read(plan, may_start, check, deadline=deadline, before_spawn=before_spawn,
                                     startup_memory=startup_memory)
        if self.config.mode is Mode.EXTERNAL:
            self._state = self._new_state(Phase.CONNECTING)
        elif self._child is None:
            self._state = self._new_state(Phase.STARTING)
        else:
            self._state = self._new_state(Phase.UNKNOWN)
        return request, True

    def ensure_ready(self, model: ModelSpec | None = None) -> RuntimeState:
        """Explicitly start a managed server or connect to an External server."""
        plan = None
        if self.config.mode is Mode.MANAGED:
            if model is None:
                raise BasaltError(ErrorCode.CONFIG, "Managed mode requires a trusted local model specification.")
            plan = self._processes.prepare(model)
        elif model is not None:
            raise BasaltError(ErrorCode.PERMISSION, "External mode does not accept a local model specification.")
        return self._ensure_plan(plan)

    def _ensure_plan(self, plan, operation=None, deadline=None, before_spawn=None, startup_memory=None):
        with self._lock:
            if self._exiting or self._stopping is not None:
                raise self._cancelled()
            if self._operation is not operation:
                raise BasaltError(ErrorCode.CONFLICT, "Basalt Generate is already in progress.")
            if self._probe_fault:
                raise ProbeRecoveryError()
            if self._cleanup_failed or self._gpu_fault:
                raise BasaltError(ErrorCode.STOP, "Previous cleanup is incomplete. Verify GPU release and retry stop.")
            if self._plan is not None and self._plan != plan:
                raise BasaltError(ErrorCode.CONFLICT, "The owned server has a different model or launch configuration. Stop it first.")
            request, leader = self._begin(plan, may_start=True, check=operation.check if operation else None,
                                          deadline=deadline, before_spawn=before_spawn, startup_memory=startup_memory)
        return self._read_result(request, leader)

    def status(self) -> RuntimeState:
        """Observe the existing connection. This entry never starts Basalt."""
        with self._lock:
            if self._stopping is not None or self._cleanup_failed or self._operation is not None:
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
                if request.check is None:
                    with self._queue:
                        self._stop_gpu_owner(child)
                else:
                    self._stop_gpu_owner(child)
            except BasaltError as stop_error:
                error = stop_error
            except BaseException as stop_error:
                with self._lock:
                    self._cleanup_failed = True
                if not isinstance(stop_error, Exception):
                    interrupted = stop_error
                error = BasaltError(ErrorCode.STOP, "Cleanup was interrupted. Retry stop before starting.")

        with self._lock:
            if isinstance(error, ProbeRecoveryError):
                self._probe_fault = True
            if request.cancelled.is_set() and not isinstance(error, ProbeRecoveryError):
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
            request.result.set_exception(error if isinstance(error, ProbeRecoveryError)
                                         else BasaltError(error.code, error.message))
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
            deadline = time.monotonic() + self._timing.observation
            if request.deadline is not None:
                deadline = min(deadline, request.deadline)
            snapshot = self._probe_child(request, child, deadline, lazy=False)
            if snapshot is None or snapshot.registering:
                raise BasaltError(ErrorCode.INCONSISTENT, "The existing managed server no longer reports completed registration.")
            return child, generation, snapshot

        if child is not None:
            if request.before_spawn is not None:
                # A Generate can lose its old child between inventory and the
                # readiness read. Verify GPU release before admitting its replacement.
                self._stop_gpu_owner(child)
            else:
                self._end_child(child)
            if not request.may_start:
                raise BasaltError(ErrorCode.EXITED, "The owned Basalt child exited. Request a new start.")
        deadline = time.monotonic() + self._timing.startup
        if request.deadline is not None:
            deadline = min(deadline, request.deadline)
        self._processes.validate_python(request.plan, deadline)
        attempts = self._timing.auto_attempts if request.plan.port == "auto" else 1
        for attempt in range(attempts):
            with self._lock:
                self._check_current(request)
                if time.monotonic() >= deadline:
                    raise BasaltError(ErrorCode.DEADLINE, "Managed startup exceeded its deadline.")
            port = self._processes.port_candidate(request.plan.port)
            if request.before_spawn is not None:
                request.before_spawn(deadline)
                with self._lock:
                    self._check_current(request)
            shared = request.startup_memory() if request.startup_memory is not None else None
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
                        if shared is not None:
                            with observation_scope(deadline, request.check, self._timing.http.read_timeout):
                                shared[0].track_owner(child.pid)
                        # Serialize only ownership publication and the permission send with stop().
                        with self._lock:
                            self._check_current(request)
                            if shared is not None:
                                self._gpu_owner = (child, shared[0])
                            arm()

                    activate(deadline, request.cancelled, self._timing, self._supervisor_lost, permit)
                elif shared is not None:
                    raise BasaltError(ErrorCode.UNSUPPORTED, "Shared Cold Load requires supervised startup.")
                snapshot = self._wait_ready(request, child, deadline)
                return child, generation, snapshot
            except BasaltError as failure:
                if (shared is not None or failure.code is not ErrorCode.PORT
                        or attempt + 1 == attempts or child.has_seen_listener()):
                    raise
                self._end_child(child)
        raise AssertionError("Expected at least one managed port attempt")

    def _supervisor_lost(self, child):
        with self._lock:
            if child is self._child and self._stopping is None and self._state.phase is Phase.READY:
                error = BasaltError(ErrorCode.OWNERSHIP, "Managed supervisor connection was lost.")
                self._state = self._new_state(Phase.UNKNOWN, error=error)
                self._log_state()

    def _probe_child(self, request, child, deadline, *, lazy=True):
        with self._lock:
            self._check_current(request)
        shared = request.startup_memory() if lazy and request.startup_memory is not None else None
        check = request.check
        if shared is not None:
            memory, trial = shared

            def check():
                with observation_scope(deadline, request.check, self._timing.http.read_timeout):
                    memory.monitor_shared(trial, child.pid)

            check()
        if not child.verify_listener():
            if getattr(child, "supervision_lost", False):
                raise BasaltError(ErrorCode.OWNERSHIP, "Managed supervisor connection was lost.")
            if not child.alive():
                if not child.has_seen_listener() and self._processes.occupied(child.port):
                    raise BasaltError(ErrorCode.PORT, "Another service bound the managed candidate port.")
                raise BasaltError(ErrorCode.EXITED, "Basalt exited before the read completed. Check its dedicated environment.")
            return None
        client = self._managed_client(child)
        snapshot = observe(client, deadline, managed_model=request.plan.model_id,
                           managed_vision=request.plan.vision, lazy=lazy, check=check)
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
            if request.check is not None:
                request.check()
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

    def _managed_client(self, child):
        return BasaltClient(f"http://{LOOPBACK}:{child.port}", child.key, self._timing.http,
                            verify_peer=child.verify_listener, verify_connection=getattr(child, "verify_connection", None))

    def generate(self, model, payload, *, refresh, interrupt, images=(), memory_policy=MemoryPolicy.AUTO,
                 publish=None):
        def finish(answers):
            answer = answers[0]
            return answer if publish is None else publish(answer)

        return self._generate_transaction(model, payload, images, refresh, interrupt, memory_policy, finish)

    def generate_batch(self, model, payload, *, refresh, interrupt, images, memory_policy=MemoryPolicy.AUTO,
                       publish=None):
        """Run one independent Chat per image and return all replies together."""
        if not 1 <= len(images) <= MAX_IMAGES:
            raise BasaltError(ErrorCode.CONFIG, "Batch Generate requires between 1 and 16 images.")
        seed = payload.get("seed")
        if type(seed) is not int or not 0 <= seed <= MAX_SEED:
            raise BasaltError(ErrorCode.CONFIG, "seed must be an integer from 0 to 4294967295.")
        return self._generate_transaction(model, payload, images, refresh, interrupt, memory_policy, publish,
                                          batch=True)

    @contextmanager
    def _transaction(self, interrupt, epoch, *, recover=False):
        thread = threading.get_ident()
        with self._lock:
            if self._operation is not None and self._operation.thread == thread:
                raise BasaltError(ErrorCode.CONFLICT, "A Basalt operation cannot wait for itself.")
            if self._read is not None and self._read.thread == thread:
                raise BasaltError(ErrorCode.CONFLICT, "A Basalt read cannot wait for itself.")
        deadline = time.monotonic() + self._timing.generate
        while not self._queue.acquire(timeout=min(0.1, max(0, deadline - time.monotonic()))):
            interrupt()
            with self._lock:
                if epoch != self._stop_epoch:
                    raise self._cancelled()
            if time.monotonic() >= deadline:
                raise BasaltError(ErrorCode.DEADLINE, "Waiting for the Basalt operation exceeded its deadline.")
        try:
            operation = _Operation(interrupt)
            with self._lock:
                if epoch != self._stop_epoch or self._stopping or self._exiting:
                    raise self._cancelled()
                if self._probe_fault and not recover:
                    raise ProbeRecoveryError()
                if (self._cleanup_failed or self._gpu_fault) and not recover:
                    raise BasaltError(ErrorCode.STOP, "Previous Managed GPU release is unverified. Verify GPU and retry stop.")
                if self._read:
                    raise BasaltError(ErrorCode.CONFLICT, "A Basalt lifecycle operation is already in progress.")
                self._operation = operation
            try:
                operation.check()
                yield operation
            finally:
                with self._lock:
                    self._operation = None
                    operation.finished.set()
        finally:
            self._queue.release()

    def _check_publication(self, operation, epoch):
        operation.check()
        if self._operation is not operation or self._stopping is not None or epoch != self._stop_epoch:
            raise self._cancelled()

    def _generate_transaction(self, model, payload, images, refresh, interrupt, policy, publish, *, batch=False):
        """Serialize each transaction through the final cancellation and GPU checks."""
        try:
            policy = MemoryPolicy(policy)
        except (ValueError, TypeError):
            raise BasaltError(ErrorCode.CONFIG, "Unknown memory policy.") from None
        if self.config.mode is Mode.EXTERNAL and policy is not MemoryPolicy.AUTO:
            raise BasaltError(ErrorCode.PERMISSION, "External generation only accepts the Auto memory policy.")
        with self._lock:
            epoch = self._stop_epoch
        interrupt()
        if batch:
            vision = True
            history = payload["messages"]
            retained = history_images(validate_history(history)) if type(history) is tuple else ()
            image_storage((*retained, *images))
            frames = [(payload | {"seed": (payload["seed"] + index) & MAX_SEED}, (image,))
                      for index, image in enumerate(images)]
            for frame_payload, frame_images in frames:
                interrupt()
                validate_vision_chat(frame_payload, frame_images)
        else:
            request = prepare_chat(payload, images, self._timing.http.max_body, interrupt)
            vision = request.vision
        greedy = "thinking_temperature" in payload
        with self._transaction(interrupt, epoch) as operation:
            if model.mode is not self.config.mode:
                raise BasaltError(ErrorCode.CONFIG, "Basalt mode changed. Re-evaluate the Model Loader.")
            if batch:
                requests = (prepare_chat(frame_payload, frame_images, self._timing.http.max_body, operation.check)
                            for frame_payload, frame_images in frames)
            else:
                requests = (request,)
            if self.config.mode is Mode.MANAGED:
                return self._managed_generate(model, requests, operation, refresh, vision=vision, greedy=greedy,
                                              policy=policy, epoch=epoch, publish=publish, batch=batch)
            answers = self._external_generate(model, requests, operation, greedy=greedy)
            output = publish(answers) if publish is not None else answers
            with self._lock:
                self._check_publication(operation, epoch)
                return output

    def _external_generate(self, model, requests, operation, *, greedy):
        client = BasaltClient(self.config.external_url, self.config.external_key, self._timing.http)
        attempt = None
        answers = []
        try:
            for request in requests:
                rows = external_model_rows(client, time.monotonic() + self._timing.observation, check=operation.check)
                if model.model_id not in rows:
                    raise BasaltError(ErrorCode.REGISTRATION, "The requested External model ID is no longer registered.")
                if request.vision and "image" not in (input_modalities(rows[model.model_id]) or ()):
                    raise BasaltError(ErrorCode.UNSUPPORTED, "The requested External model does not advertise image input. Check its Vision configuration with the operator.")
                if greedy:
                    self._check_greedy(client, operation.check)
                attempt = ChatAttempt()
                answers.append(self._reply(client, request, model.model_id, operation.check, attempt=attempt))
                operation.check()
                attempt = None
                del request
        except BaseException as error:
            try:
                self._external_failure(client, attempt or ChatAttempt(), model.model_id, operation, error)
            except BaseException:
                # Diagnostics must never replace ComfyUI's interrupt or the original error.
                pass
            raise
        return answers

    def _external_failure(self, client, attempt, model_id, operation, error):
        code = (error.code if isinstance(error, BasaltError)
                else ErrorCode.CANCELLED if operation.interruption is error or isinstance(error, KeyboardInterrupt)
                else ErrorCode.RESPONSE)
        if not attempt.may_have_sent:
            _LOG.info("External chat failed before dispatch (%s).", code.value)
            return
        try:
            status = external_activity(client, model_id, time.monotonic() + self._timing.external_recheck)
        except BaseException:
            status = "Status recheck failed."
        if attempt.terminal:
            message = "External chat ended according to its matching complete response."
        else:
            message = ("External chat state is unknown. Ask the server operator to check this request before retrying. "
                       "Shared activity does not identify this request.")
        if attempt.response_id:
            message += f" Request ID {attempt.response_id}."
        message += " " + status
        with self._lock:
            self._state = self._new_state(Phase.ERROR if attempt.terminal else Phase.UNKNOWN,
                                          error=BasaltError(code, message))
            # Keep this operation's diagnosis until another explicit connection check.
            self._external_observed = False
        _LOG.warning("External chat failed after possible dispatch (%s). %s", code.value, message)
        if isinstance(error, BasaltError):
            error.message += " " + message
            error.args = (f"{error.code.value}: {error.message}",)

    def _log_post(self, route):
        # Generate is serialized, so a missing audit record leaves a sequence gap.
        self._post_sequence += 1
        _LOG.info("Basalt POST seq=%d mode=%s route=%s", self._post_sequence, self.config.mode.value, route.value)

    def _chat(self, client, payload, check, *, attempt=None, before_send=None, on_send=None, deadline=None):
        start = time.monotonic()

        def dispatch():
            if on_send is not None:
                on_send()
            self._log_post(PostRoute.CHAT)
            _LOG.info("Basalt chat input seq=%d seed=%s images=%d bytes=%d", self._post_sequence,
                      payload.seed, payload.image_count, len(payload.body))

        if before_send is None:
            dispatch()
        code, result = client.post(PostRoute.CHAT, payload,
                                   start + self._timing.generate if deadline is None else deadline,
                                   check=check, attempt=attempt, before_send=before_send,
                                   on_send=dispatch if before_send is not None else None)
        _LOG.info("Basalt chat finish mode=%s http=%d elapsed_s=%.3f",
                  self.config.mode.value, code, time.monotonic() - start)
        return code, result

    def _reply(self, client, request, model_id, check, *, attempt=None):
        check()
        code, result = self._chat(client, request, check, attempt=attempt)
        return chat_result(code, result, model_id, vision=request.vision)

    @staticmethod
    def _check_reported_gpu_failure(code, body):
        if code < 400 or not isinstance(body, dict) or not isinstance(body.get("error"), dict):
            return
        error = body["error"]
        kind = error.get("code") or error.get("type")
        message = error.get("message")
        if kind in ("cuda_out_of_memory", "insufficient_vram") or (
                isinstance(message, str) and any(marker in message.lower() for marker in
                                                 ("cuda out of memory", "cuda error: out of memory", "cudaerrormemoryallocation", "out of vram"))):
            raise BasaltError(ErrorCode.CAPACITY, "Basalt reported a GPU allocation failure.")

    def _shared_first_chat(self, client, request, model_id, child, memory, shared, check_live):
        deadline = time.monotonic() + self._timing.generate
        dispatched = False

        def mark_sent():
            nonlocal dispatched
            dispatched = True

        def monitor():
            check_live()
            if dispatched:
                with observation_scope(deadline, check_live, self._timing.http.read_timeout):
                    memory.monitor_shared(shared, child.pid)

        def admit():
            check_live()
            with observation_scope(deadline, check_live, self._timing.http.read_timeout):
                memory.confirm_shared_chat(shared, child.pid, request)

        code, result = self._chat(client, request, monitor, before_send=admit, on_send=mark_sent,
                                  deadline=deadline)
        self._check_reported_gpu_failure(code, result)
        answer = chat_result(code, result, model_id, vision=False)
        with observation_scope(deadline, check_live, self._timing.http.read_timeout):
            memory.finish_shared_chat(shared, child.pid)
        return answer

    def _check_greedy(self, client, check):
        code, schema = client.get(ReadRoute.OPENAPI, time.monotonic() + self._timing.observation, check=check)
        fields = schema if code == 200 else None
        for part in ("components", "schemas", "ChatRequest", "properties", "thinking_temperature"):
            fields = fields.get(part) if isinstance(fields, dict) else None
        if not isinstance(fields, dict) or fields.get("type") != "number":
            raise BasaltError(ErrorCode.UNSUPPORTED, "Greedy requires Basalt chat support for both sampling temperatures.")

    def _managed_generate(self, model, requests, operation, refresh, *, vision, greedy, policy, epoch, publish, batch):
        def check_live():
            operation.check()
            if not child.alive():
                raise BasaltError(ErrorCode.OWNERSHIP, "Lost the Managed child or supervisor during generation.")

        def check_model():
            if model != refresh() or plan != self._processes.prepare(model, images=vision):
                raise BasaltError(ErrorCode.CONFLICT, "Model or launch configuration changed. Re-queue the workflow.")

        admission = Admission(allow_shared_cold=self.config.stop_on_exit and not batch and not vision
                                                and policy is MemoryPolicy.AUTO)

        def startup_memory():
            if admission.shared is not None:
                return memory, admission.shared
            return None

        def preflight(startup_deadline):
            nonlocal memory, cold_prepared
            check_model()
            with observation_scope(startup_deadline, operation.check, self._timing.http.read_timeout):
                if not cold_prepared:
                    memory = self._new_memory(model, plan, startup_deadline)
                    cold_prepared = True
                memory.prepare(waking=False, leader=None, deadline=startup_deadline,
                               check=operation.check, admission=admission)

        deadline = time.monotonic() + self._timing.load
        plan = self._processes.prepare(model, images=vision)
        check_model()
        with self._lock:
            old = self._child
            old_plan = self._plan
        admission.allow_shared_cold &= plan.vision == "off"
        if old is not None and (old_plan != plan or not old.alive()):
            self._stop_gpu_owner(old)
            old = None
        with observation_scope(deadline, operation.check, self._timing.http.read_timeout):
            memory = (self._gpu_owner[1] if self._gpu_owner and self._gpu_owner[0] is old and old is not None
                      else self._new_memory(model, plan, deadline))
        child = None
        client = None
        generation = None
        cold_prepared = old is None
        attempted = False
        load_measured = False
        failure = None
        answers = []
        try:
            operation.check()
            if cold_prepared:
                check_model()
                operation.check()
            state = self._ensure_plan(plan, operation, deadline, preflight, startup_memory)
            with self._lock:
                child = self._child
                generation = self._generation
            if child is None or generation != state.generation:
                raise self._cancelled()
            self._gpu_owner = (child, memory)
            if cold_prepared:
                self._log_load_configuration(model, generation, plan.vision)
            client = self._managed_client(child)
            live = self._idle(client, child, generation, model.model_id, min(deadline, time.monotonic() + self._timing.settle),
                              check=check_live, include_caps=model.kv is not None)
            if model.kv is not None and (not live.capabilities or model.kv not in (live.capabilities.kv_formats or ())):
                raise BasaltError(ErrorCode.UNSUPPORTED, "The registered model does not advertise the selected KV format.")
            if greedy:
                self._check_greedy(client, check_live)
            phase = live.models[0].phase
            if phase is ModelPhase.UNLOADED and live.external_sleep:
                # The hold can survive unloading; restart only after proven release.
                self._stop_gpu_owner(child)
                child = old = None
                operation.check()
                with observation_scope(deadline, operation.check, self._timing.http.read_timeout):
                    memory = self._new_memory(model, plan, deadline)
                cold_prepared = True
                check_model()
                operation.check()
                state = self._ensure_plan(plan, operation, deadline, preflight, startup_memory)
                with self._lock:
                    child, generation = self._child, self._generation
                if child is None or generation != state.generation:
                    raise self._cancelled()
                self._gpu_owner = (child, memory)
                self._log_load_configuration(model, generation, plan.vision)
                client = self._managed_client(child)
                live = self._idle(client, child, generation, model.model_id, min(deadline, time.monotonic() + self._timing.settle),
                                  check=check_live)
                if live.external_sleep or live.models[0].phase is not ModelPhase.UNLOADED:
                    raise BasaltError(ErrorCode.INCONSISTENT, "Managed restart did not clear the GPU hold.")
                phase = ModelPhase.UNLOADED
            if phase in (ModelPhase.ASLEEP, ModelPhase.UNLOADED):
                waking = phase is ModelPhase.ASLEEP
                if waking and not live.external_sleep:
                    raise BasaltError(ErrorCode.INCONSISTENT, "Managed Wake requires a verified external Sleep hold.")
                check_model()
                with observation_scope(deadline, check_live, self._timing.http.read_timeout):
                    memory.prepare(waking=waking, leader=child.pid, deadline=deadline,
                                   check=check_live, admission=admission)
                shared = admission.shared
                check_live()
                self._remaining(deadline)
                attempted = True
                dispatched = False

                def mark_load_sent():
                    nonlocal dispatched
                    dispatched = True

                def check_loading():
                    check_live()
                    with observation_scope(deadline, check_live, self._timing.http.read_timeout):
                        if shared is None:
                            memory.observe_load(child.pid)
                        elif dispatched:
                            memory.monitor_shared(shared, child.pid)

                def confirm_admission():
                    with observation_scope(deadline, check_live, self._timing.http.read_timeout):
                        if shared is None:
                            memory.confirm_admission(child.pid)
                        else:
                            memory.confirm_shared_load(shared, child.pid)
                    check_live()
                    self._remaining(deadline)

                if waking:
                    self._control(client, PostRoute.WAKE, {}, "awake", self._remaining(deadline), check_loading,
                                  before_send=confirm_admission)
                else:
                    self._control(client, PostRoute.LOAD, {"model": model.model_id}, "loaded",
                                  self._remaining(deadline), check_loading, before_send=confirm_admission,
                                  on_send=mark_load_sent, shared=shared is not None)
                live = self._idle(client, child, generation, model.model_id,
                                  min(deadline, time.monotonic() + self._timing.settle), check=check_loading)
                if live.models[0].phase is ModelPhase.AWAKE and not live.external_sleep:
                    with observation_scope(deadline, check_live, self._timing.http.read_timeout):
                        if shared is None:
                            memory.finish_load(child.pid, waking=waking)
                            load_measured = True
                        else:
                            memory.finish_shared_load(shared, child.pid)
            if live.models[0].phase is not ModelPhase.AWAKE or live.external_sleep:
                raise BasaltError(ErrorCode.INCONSISTENT, "Managed Basalt did not reach the awake state.")
            attempted = True
            if plan.vision == "dynamic":
                memory.used(child.pid)
            for request in requests:
                check_model()
                if admission.shared is None:
                    answers.append(self._reply(client, request, model.model_id, check_live))
                else:
                    self._remaining(deadline)
                    answers.append(self._shared_first_chat(client, request, model.model_id, child, memory,
                                                           admission.shared, check_live))
                operation.check()
                del request
            if plan.vision == "dynamic" or policy is MemoryPolicy.KEEP:
                memory.used(child.pid)
            if policy is MemoryPolicy.KEEP:
                live = self._release_state(client, child, generation, model.model_id, check_live)
                if live.models[0].phase is not ModelPhase.AWAKE or live.external_sleep:
                    raise BasaltError(ErrorCode.INCONSISTENT, "Managed Keep could not confirm an awake model.")
        except BaseException as error:
            if isinstance(error, ProbeRecoveryError):
                with self._lock:
                    self._probe_fault = True
            failure = error if isinstance(error, ProbeRecoveryError) else operation.interruption or error
            if isinstance(failure, BasaltError) and failure.code is ErrorCode.REGISTRATION:
                if plan.vision == "dynamic":
                    failure = BasaltError(ErrorCode.REGISTRATION, "Basalt rejected registration with dynamic Vision. Check the model's Vision support and the selected KV, context and GPU settings.")
                elif model.kv is not None or model.max_context is not None or model.gpu is not None:
                    failure = BasaltError(ErrorCode.REGISTRATION, "Basalt rejected model registration. Check model support for the selected KV, context and GPU settings.")
            if child is None and old is not None and old is self._child:
                self._stop_gpu_owner(old)

        if child is not None:
            try:
                if failure is not None and admission.shared is not None:
                    self._stop_gpu_owner(child)
                elif failure is not None or policy is MemoryPolicy.AUTO:
                    if attempted or failure:
                        self._return_gpu(client, child, generation, model.model_id, memory,
                                         require_ram=failure is None, shared=admission.shared)
                elif policy is not MemoryPolicy.KEEP:
                    self._explicit_release(MemoryControl(policy.value), child, generation, model.model_id,
                                           client, memory, operation)
            except BaseException as cleanup_error:
                if failure is None:
                    if policy is MemoryPolicy.KEEP and child is self._child:
                        self._return_gpu(client, child, generation, model.model_id, memory, require_ram=False)
                    raise
                cause = failure.code.value if isinstance(failure, BasaltError) else type(failure).__name__
                _LOG.warning("Managed cleanup after %s failed: %s.", cause, type(cleanup_error).__name__)
                if not operation.interruption and self._gpu_fault:
                    raise BasaltError(ErrorCode.STOP, "Generate failed and Managed GPU release is unverified. Verify GPU and retry stop.") from failure
        if failure is not None:
            raise failure
        try:
            operation.check()
            with self._lock:
                publication_child = self._child
            # The caller builds its result while this operation still owns the queue.
            output = publish(answers) if publish is not None else answers
            check_model()
            operation.check()
            if publication_child is child:
                try:
                    if not child.verify_listener():
                        raise BasaltError(ErrorCode.OWNERSHIP, "Managed ownership changed before result publication.")
                except BasaltError:
                    self._stop_gpu_owner(child)
                    raise
            with self._lock:
                self._check_publication(operation, epoch)
                if generation != self._generation or publication_child is not self._child:
                    raise self._cancelled()
                if admission.shared is not None:
                    memory.remember_shared(admission.shared)
                elif load_measured:
                    memory.remember_load()
                return output
        except BaseException:
            if policy is MemoryPolicy.KEEP and child is self._child and generation == self._generation:
                try:
                    self._return_gpu(client, child, generation, model.model_id, memory, require_ram=False)
                except BasaltError as recovery:
                    _LOG.warning("Managed Keep result publication failed; recovery failed (%s).", recovery.code.value)
            raise

    def _new_memory(self, model, plan, deadline):
        return self._memory_factory(model.gpu, plan.environment, plan=plan, deadline=deadline,
                                    floor_mib=self.config.ram_floor_mib, history=self._memory_history)

    @staticmethod
    def _remaining(deadline):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise BasaltError(ErrorCode.DEADLINE, "Managed Load or Wake exceeded its deadline.")
        return remaining

    def _log_load_configuration(self, model, generation, vision):
        if model.identity is not None:
            _LOG.info("Managed Auto configuration generation=%d model_dev=%d model_inode=%d gpu=%s context=%s kv=%s",
                      generation, model.identity[0], model.identity[1], model.gpu, model.max_context, model.kv)
        _LOG.info("Managed Vision generation=%d mode=%s", generation, vision)

    def _stop_gpu_owner(self, child):
        with self._lock:
            if self._child is not child:
                raise BasaltError(ErrorCode.OWNERSHIP, "The requested Managed generation changed before recovery.")
            if self._stopping is None:
                self._state = self._new_state(Phase.STOPPING)
                self._log_state()
        try:
            if self._gpu_owner and self._gpu_owner[0] is child:
                memory = self._gpu_owner[1]
                try:
                    memory.track_owner(child.pid)
                except BasaltError:
                    # Owned process stop does not depend on an NVML observation.
                    pass
            else:
                memory = None
            self._end_child(child)
            if memory is not None:
                if not memory.released(child.pid, time.monotonic() + self._timing.settle):
                    raise BasaltError(ErrorCode.STOP, "Owned Managed GPU memory remains after stop.")
                with self._lock:
                    self._gpu_owner = None
                self._log_gpu_return(child.pid, self._generation, "Stopped", False)
            if self._stopping is None:
                with self._lock:
                    if self._stopping is None:
                        self._gpu_fault = False
                        self._state = self._new_state(Phase.STOPPED)
                        self._log_state()
        except BaseException as failure:
            error = BasaltError(ErrorCode.STOP, "Managed GPU release is unverified. Verify GPU and retry stop.")
            with self._lock:
                self._gpu_fault = True
                if self._stopping is None:
                    self._state = self._new_state(Phase.UNKNOWN, error=error)
                    self._log_state()
            if not isinstance(failure, Exception) or isinstance(failure, BasaltError):
                raise
            raise error from None

    def _live(self, client, child, generation, model_id, deadline, check, include_caps):
        with self._lock:
            if child is not self._child or generation != self._generation:
                raise self._cancelled()
            vision = self._plan.vision
        observation = observe(client, deadline, managed_model=model_id, managed_vision=vision,
                              lazy=False, check=check, capabilities=include_caps)
        if not child.verify_listener():
            raise BasaltError(ErrorCode.OWNERSHIP, "Managed listener vanished during generation.")
        with self._lock:
            if child is not self._child or generation != self._generation:
                raise self._cancelled()
            self._state = self._new_state(Phase.READY, observation=observation)
            self._log_state()
            return self._state

    def _idle(self, client, child, generation, model_id, deadline, *, check=None, include_caps=False):
        while time.monotonic() < deadline:
            if check:
                check()
            try:
                live = self._live(client, child, generation, model_id, deadline, check, include_caps)
                if (live.in_flight == 0 and live.queued == 0 and live.transitioning is False
                        and type(live.external_sleep) is bool and live.models):
                    return live
            except BasaltError as error:
                if error.code not in (ErrorCode.INCONSISTENT, ErrorCode.UNREACHABLE, ErrorCode.DEADLINE):
                    raise
            time.sleep(min(self._timing.interval, max(0, deadline - time.monotonic())))
        raise BasaltError(ErrorCode.DEADLINE, "Managed model state or idle activity could not be verified.")

    def _control(self, client, route, payload, expected, timeout, check=None, *, before_send=None,
                 on_send=None, shared=False):
        def dispatch():
            if on_send is not None:
                on_send()
            self._log_post(route)

        code, response = client.post(route, payload, time.monotonic() + timeout, check=check,
                                     before_send=before_send, on_send=dispatch)
        _LOG.info("Managed Auto control route=%s http=%d", route.value, code)
        if shared:
            self._check_reported_gpu_failure(code, response)
        statuses = (expected, "not loaded") if route is PostRoute.UNLOAD else (expected,)
        status = response.get("status") if isinstance(response, dict) else None
        if code == 200 and status in statuses:
            return
        if code == 503 and status == "no ram":
            raise BasaltError(ErrorCode.RAM, "Basalt refused Managed Sleep due to insufficient RAM.")
        if code == 409 and status == "busy":
            raise BasaltError(ErrorCode.CONFLICT, f"Basalt was busy during Managed {route.value}.")
        raise BasaltError(ErrorCode.UNSUPPORTED, f"Managed {route.value} did not confirm {expected} (HTTP {code}).")

    @staticmethod
    def _log_gpu_return(pid, generation, state, external_sleep):
        _LOG.info("Managed Auto returned generation=%d pid=%d model=%s external_sleep=%s",
                  generation, pid, state, external_sleep)

    def _release_state(self, client, child, generation, model_id, check=None):
        return self._idle(client, child, generation, model_id, time.monotonic() + self._timing.settle,
                          check=check)

    def _verify_release(self, state, child, generation, memory, target=None, *, shared=None):
        model = state.models[0].phase
        parked = model is ModelPhase.ASLEEP and state.external_sleep is True
        unloaded = model is ModelPhase.UNLOADED
        if (target is MemoryControl.UNLOAD and not unloaded
                or target is MemoryControl.SLEEP and not (parked or unloaded)
                or not (parked or unloaded)):
            return False
        if not memory.released(child.pid, time.monotonic() + self._timing.settle):
            return False
        self._log_gpu_return(child.pid, generation, model.value, state.external_sleep)
        if parked:
            if shared is None:
                memory.remember_sleep(child.pid)
            else:
                memory.remember_sleep(child.pid, shared=shared)
        return True

    def _release_post(self, client, model_id, memory, child, target, check=None):
        if target is MemoryControl.SLEEP:
            if not memory.can_sleep(child.pid):
                raise BasaltError(ErrorCode.RAM, "Managed Sleep lacks confirmed RAM headroom.")
            self._control(client, PostRoute.SLEEP, {}, "asleep", self._timing.park, check)
        else:
            self._control(client, PostRoute.UNLOAD, {"model": model_id}, "unloaded", self._timing.park, check)

    def _return_gpu(self, client, child, generation, model_id, memory, *, require_ram=True, skip=None, shared=None):
        def returned(state):
            if not self._verify_release(state, child, generation, memory, shared=shared):
                return False
            if require_ram:
                try:
                    memory.require_ram(child.pid)
                except BasaltError as error:
                    if error.code is not ErrorCode.RAM:
                        raise
                    return False
            return True

        try:
            state = self._release_state(client, child, generation, model_id)
            if returned(state):
                return
            if skip is not MemoryControl.SLEEP and state.models[0].phase in (ModelPhase.AWAKE, ModelPhase.ASLEEP):
                # An existing hold needs RAM recovery through Unload, not another Sleep.
                if not (state.models[0].phase is ModelPhase.ASLEEP and state.external_sleep):
                    try:
                        self._release_post(client, model_id, memory, child, MemoryControl.SLEEP)
                    except BasaltError as error:
                        _LOG.info("Managed Auto sleep requires reconciliation (%s).", error.code.value)
                    state = self._release_state(client, child, generation, model_id)
                    if returned(state):
                        return
            if skip is not MemoryControl.UNLOAD and state.models[0].phase is not ModelPhase.UNLOADED:
                try:
                    self._release_post(client, model_id, memory, child, MemoryControl.UNLOAD)
                except BasaltError as error:
                    _LOG.info("Managed Auto unload requires reconciliation (%s).", error.code.value)
                if returned(self._release_state(client, child, generation, model_id)):
                    return
        except BasaltError as error:
            _LOG.warning("Managed Auto could not verify HTTP recovery (%s).", error.code.value)
        except BaseException:
            self._stop_gpu_owner(child)
            raise
        self._stop_gpu_owner(child)
        if require_ram:
            memory.require_ram()

    def _explicit_release(self, target, child, generation, model_id, client, memory, operation):
        def check():
            operation.check()
            if not child.alive():
                raise BasaltError(ErrorCode.OWNERSHIP, "Lost the Managed child during memory control.")

        def observe_idle():
            return self._release_state(client, child, generation, model_id, check)

        def verify(state, *, posted):
            # A Sleep request is a no-op on an unloaded model only before dispatch.
            if posted and target is MemoryControl.SLEEP and state.models[0].phase is not ModelPhase.ASLEEP:
                return False
            if not self._verify_release(state, child, generation, memory, target):
                return False
            if target is MemoryControl.SLEEP and state.models[0].phase is ModelPhase.ASLEEP:
                memory.require_ram(child.pid)
            check()
            return True

        attempted = False
        try:
            state = observe_idle()
            if verify(state, posted=False):
                return MemoryResult(target, False)
            if (state.models[0].phase is ModelPhase.UNLOADED
                    or (target is MemoryControl.SLEEP and state.external_sleep)):
                raise BasaltError(ErrorCode.STOP, "Existing Managed memory release could not be verified.")
            attempted = True
            try:
                self._release_post(client, model_id, memory, child, target, check)
            except BasaltError as error:
                if error.code not in (ErrorCode.DEADLINE, ErrorCode.UNREACHABLE, ErrorCode.RESPONSE):
                    raise
                # A lost reply can succeed only if the requested terminal state is proven.
                if not verify(observe_idle(), posted=True):
                    raise error
                return MemoryResult(target, True)
            if not verify(observe_idle(), posted=True):
                raise BasaltError(ErrorCode.STOP, f"Managed {target.value} terminal state or GPU release is unverified.")
            return MemoryResult(target, True)
        except Exception as error:
            # An idle timeout before dispatch may reflect legitimate busy work.
            if not attempted and isinstance(error, BasaltError) and error.code is ErrorCode.DEADLINE:
                raise
            try:
                self._return_gpu(client, child, generation, model_id, memory, require_ram=False, skip=target)
            except BasaltError as recovery:
                if operation.interruption is not None:
                    raise operation.interruption from recovery
                raise BasaltError(ErrorCode.STOP, f"Managed {target.value} failed; GPU recovery is unverified.") from recovery
            if operation.interruption is not None:
                raise operation.interruption
            if isinstance(error, BasaltError):
                raise BasaltError(error.code, f"{error.message} Separate GPU recovery succeeded.") from error
            raise
        except BaseException:
            self._return_gpu(client, child, generation, model_id, memory, require_ram=False, skip=target)
            raise

    def memory_control(self, target, *, interrupt=lambda: None):
        """Operate on the current Managed generation without starting a server."""
        if self.config.mode is Mode.EXTERNAL:
            raise BasaltError(ErrorCode.PERMISSION, "External mode does not allow memory control.")
        try:
            target = MemoryControl(target)
        except (ValueError, TypeError):
            raise BasaltError(ErrorCode.CONFIG, "Unknown Managed memory operation.") from None
        with self._lock:
            epoch = self._stop_epoch
        with self._transaction(interrupt, epoch, recover=target is MemoryControl.SHUTDOWN) as operation:
            with self._lock:
                child, plan, generation = self._child, self._plan, self._generation
            if target is MemoryControl.SHUTDOWN:
                changed = child is not None or self._gpu_owner is not None
                self._recover_owned()
                result = MemoryResult(target, changed)
            elif child is None:
                result = MemoryResult(target, False)
            else:
                # An ensure_ready-only child has only been registered under strict lazy startup.
                memory = self._gpu_owner[1] if self._gpu_owner else self._memory_factory(
                    plan.gpu, plan.environment, plan=plan, floor_mib=self.config.ram_floor_mib,
                    history=self._memory_history)
                self._gpu_owner = (child, memory)
                result = self._explicit_release(target, child, generation, plan.model_id,
                                                self._managed_client(child), memory, operation)
            with self._lock:
                self._check_publication(operation, epoch)
                return result

    def _recover_owned(self):
        with self._lock:
            child, owner = self._child, self._gpu_owner
        if child is not None:
            self._stop_gpu_owner(child)
        elif owner is not None:
            owned_child, memory = owner
            if not memory.released(owned_child.pid, time.monotonic() + self._timing.settle):
                raise BasaltError(ErrorCode.STOP, "Cannot confirm Managed GPU release after stop.")
            with self._lock:
                self._gpu_owner = None
                self._gpu_fault = self._cleanup_failed = False
                if self._stopping is None:
                    self._state = self._new_state(Phase.STOPPED)

    def stop(self) -> RuntimeState:
        """Invalidate outstanding reads and stop only the child held by this Runtime."""
        if self.config.mode is Mode.EXTERNAL:
            raise BasaltError(ErrorCode.PERMISSION, "External mode does not allow stopping a server.")
        with self._lock:
            thread = threading.get_ident()
            if ((self._operation is not None and self._operation.thread == thread)
                    or (self._read is not None and self._read.thread == thread)):
                raise BasaltError(ErrorCode.STOP, "A Managed operation cannot stop and wait for itself.")
            result = self._stopping
            leader = result is None
            if leader:
                if (self._read is None and self._operation is None and self._child is None
                        and self._state.phase is Phase.STOPPED and not self._gpu_fault):
                    return self._state
                result = self._stopping = Future()
                request = self._read
                operation = self._operation
                self._stop_epoch += 1
                self._generation += 1
                if operation is not None:
                    operation.cancelled.set()
                if request is not None:
                    request.cancelled.set()
                self._state = self._new_state(Phase.STOPPING)
                self._log_state()
        if not leader:
            return result.result()
        error = None
        interrupted = None
        try:
            if operation is not None:
                wait_for_recovery = (2 * self._timing.park + 6 * self._timing.settle + self._timing.observation
                                     + self._timing.terminate + self._timing.kill + self._timing.release + 10)
                if not operation.finished.wait(wait_for_recovery):
                    raise BasaltError(ErrorCode.STOP, "The cancelled generation has not recovered yet. Retry stop.")
            if request is not None:
                wait = (self._timing.observation + self._timing.http.request_timeout
                        + self._timing.terminate + self._timing.kill + self._timing.release + 1)
                try:
                    request.result.result(timeout=wait)
                except BasaltError:
                    pass
                except WaitTimeout:
                    raise BasaltError(ErrorCode.STOP, "The cancelled read did not finish. Retry stop.") from None
            if not self._queue.acquire(timeout=self._timing.settle):
                raise BasaltError(ErrorCode.STOP, "The cancelled operation has not released its gate. Retry stop.")
            try:
                self._recover_owned()
            finally:
                self._queue.release()
        except BasaltError as failure:
            error = failure
        except BaseException as failure:
            if not isinstance(failure, Exception):
                interrupted = failure
            error = BasaltError(ErrorCode.STOP, "Stop did not complete. Retry stop and inspect the child.")

        with self._lock:
            self._stopping = None
            self._cleanup_failed = error is not None
            if error is None:
                self._gpu_fault = False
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


def cache_available(config: ServerConfig) -> bool:
    """Consult an existing Runtime without creating one during fingerprinting."""
    with _runtime_lock:
        runtime = _runtime
    if runtime is None:
        return True
    with runtime._lock:
        return runtime.config == config and not (runtime._gpu_fault or runtime._cleanup_failed or runtime._probe_fault)



def get_runtime() -> Runtime:
    """Get the process-wide backend. Configuration I/O occurs on first use."""
    global _runtime
    with _runtime_lock:
        if _runtime is None:
            _runtime = Runtime(load_server_config())
            atexit.register(_runtime._shutdown)
        return _runtime
