"""Standalone, supervised Basalt Stage 2 evidence. No qualification or ComfyUI required."""

import hashlib
import threading
import time

from basalt_bridge.config import read_settings, strict_json
from basalt_bridge.generation import chat_result
from basalt_bridge.integration.http import PostRoute, ReadRoute
from basalt_bridge.integration.memory import ManagedMemory, _physical_gpu, _session_pids
from basalt_bridge.integration.planning import ProbeRecoveryError, profile_identity
from basalt_bridge.runtime import Runtime, Timing
from basalt_bridge.types import BasaltError, ErrorCode, ModelPhase, Phase
from tools.b1_acceptance import evidence

_GIB = 1 << 30

_SAMPLE_INTERVAL = 0.05
_STEPS = ("load", "chat", "sleep", "wake", "unload", "cold_reload")
_STAGE1_HEADS = {"7cba32cd892a7977f07d3365d0ef91d597ca3849", "3c2de356e5803b82fe77f2f0958b904dced874f8"}


def _expected(steps):
    phases = {"startup_after", "shutdown_before", "shutdown_after"}
    phases.update(f"{step}_{edge}" for step in steps for edge in ("before", "after"))
    phases.update(f"{step}_during" for step in steps if step in ("load", "chat", "wake", "cold_reload"))
    return phases


_CHAT = {"messages": [{"role": "user", "content": "List the first ten prime numbers and one fact about each."}],
         "seed": 11, "max_tokens": 64, "stream": False}


def _read_stage1(path):
    with path.open("rb") as stream:
        raw = stream.read(4 * 1024 * 1024 + 1)
    if len(raw) > 4 * 1024 * 1024:
        raise ValueError("Stage 1 evidence exceeds size limit")
    rows = [strict_json(line) for line in raw.splitlines()]
    selected = {name: [row for row in rows if row["event"] == name]
                for name in ("begin", "environment", "configuration", "native_plan", "gpu_release", "end")}
    selected["before"] = [row for row in rows if row["event"] == "sample" and row.get("phase") == "before"]
    if not all(len(items) == 1 for items in selected.values()):
        raise ValueError("Stage 1 evidence is incomplete")
    result = {name: items[0] for name, items in selected.items()}
    begin, end = result["begin"], result["end"]
    if (rows[0] != begin or rows[-1] != end or begin["stage"] != "probe"
            or end["outcome"] != "complete" or end["plan_status"] != "supported"
            or end["recovery"] != "confirmed" or result["gpu_release"]["confirmed"] is not True):
        raise ValueError("Stage 1 successful native plan and recovery are required")
    return result, hashlib.sha256(raw).hexdigest()


def _size(value):
    if type(value) is not int or not 0 <= value < 2**63:
        raise ValueError("Invalid byte count")
    return value


def _plan_floor(document):
    plan = document["native_plan"]["plan"]
    memory = plan["memory"]
    card, = memory["cards"]
    config = document["configuration"]
    if (plan["device_matches"] is not True or memory["verdict"] not in ("fits", "ram")
            or card["reclaimed"] != 0 or memory["kv"] != config["kv"] or memory["context"] != config["context"]):
        raise ValueError("Stage 1 plan is not usable")
    kv = card["kv"]
    # Conservative gate only. Future KV can overlap other arenas; the total here never grants admission.
    reference = {key: _size(card[key]) for key in ("free", "total", "used", "reserve")}
    reference.update(kv_bytes=_size(kv["bytes"]), kv_full=_size(kv["full"]),
                     kv_per_token=_size(kv["per_token"]), host_total=_size(memory["host"]["total"]))
    return reference


def _same_configuration(previous, current):
    keys = ("context", "kv", "vision", "gpu", "ram_reserve_mib", "cuda_device_order",
            "native_uuid", "logical_device", "serve", "shipped_profiles")
    return (all(previous[key] == current[key] for key in keys)
            and all(previous[name]["sha256"] == current[name]["sha256"] for name in ("binary", "model")))


def _read_review(path, reference, plan_sha, basis):
    bounds = read_settings(path, "reviewed Stage 2 bounds")
    if (bounds["stage1_sha256"] != plan_sha
            or bounds["source_sha256"] != evidence.fingerprint(reference)
            or bounds.get("basis") != basis):
        raise BasaltError(ErrorCode.CONFLICT, "The reviewed evidence does not match this Stage 2 route or plan.")
    return bounds


def _read_bounds(path, reference, plan_sha):
    bounds = _read_review(path, reference, plan_sha, "measured")
    values = tuple(_size(bounds[key]) for key in ("cold_ram_bytes", "cold_vram_bytes", "sleep_ram_bytes"))
    if min(values) <= 0:
        raise ValueError("Measured bounds must be positive")
    return values


def _read_initial_budget(path, reference, plan_sha, steps):
    review = _read_review(path, reference, plan_sha, "source_reviewed")
    budgets = review["operations"]
    if not isinstance(budgets, dict) or set(budgets) != {"startup", "shutdown", *steps}:
        raise BasaltError(ErrorCode.CONFIG, "The reviewed budget must cover exactly this prefix, startup, and shutdown.")
    result = {}
    for name, need in budgets.items():
        if not isinstance(need, dict) or set(need) != {"ram_bytes", "vram_bytes"}:
            raise BasaltError(ErrorCode.CONFIG, "Each operation needs reviewed RAM and VRAM byte counts.")
        result[name] = (_size(need["ram_bytes"]), _size(need["vram_bytes"]))
    if min(result["load"]) <= 0:
        raise BasaltError(ErrorCode.CONFIG, "Initial Load needs positive reviewed RAM and VRAM bounds.")
    return result


def _initial_guard(trace, budget, name, ram, gpu, owned):
    ram_need, vram_need = budget[name]
    cleanup_ram, cleanup_vram = budget["shutdown"]
    if name == "sleep":
        ram_need = max(ram_need, owned)
    if ram.available < 16 * _GIB + ram_need + cleanup_ram or gpu.free < 2 * _GIB + vram_need + cleanup_vram:
        trace.capture.stop("safety_stop", ErrorCode.CAPACITY, "initial_operation_or_recovery_budget")


class Trace:
    def __init__(self, capture, sensor, uuid, gpu, host_ram, seconds, gpu_index):
        self.capture, self.sensor, self.uuid = capture, sensor, uuid
        self.total, self.parent_ram, self.seconds = gpu.total, host_ram, seconds
        self.child = None
        self.gpu_index = gpu_index
        self.seen = set()
        self.child_ram = None
        self.recovery_budget = (0, 0)
        self.lock = threading.Lock()

    def minimum(self, ram, gpu):
        if ram.pressured or ram.available < 16 * _GIB:
            self.capture.stop("safety_stop", ErrorCode.RAM, "ram_floor_or_pressure")
        if gpu.free < 2 * _GIB:
            self.capture.stop("safety_stop", ErrorCode.VRAM, "vram_floor")
        cleanup_ram, cleanup_vram = self.recovery_budget
        if ram.available < 16 * _GIB + cleanup_ram or gpu.free < 2 * _GIB + cleanup_vram:
            self.capture.stop("safety_stop", ErrorCode.CAPACITY, "shutdown_budget_reached")

    def sample(self, phase, *, enforce=True):
        with self.lock:
            return self._sample(phase, enforce)

    def _sample(self, phase, enforce):
        ram, gpu = self.capture.sample(self.sensor, self.uuid, phase, self.child.pid if self.child else None)
        if self.child:
            self.seen.update(_session_pids(self.child.pid).items())
        owned = sum(row.used for row in gpu.rows if (row.pid, row.started) in self.seen)
        self.capture.record("owner_usage", phase=phase, sample_seq=self.capture.sequence, owned_vram_bytes=owned,
                            identities=sorted(self.seen))
        if enforce:
            baseline = self.child_ram or self.parent_ram
            if gpu.total != self.total or ram.changed_pressure(baseline, new_child=self.child_ram is None):
                self.capture.stop("observation_unavailable", ErrorCode.OBSERVATION, "scope_or_pressure_changed")
            if self.child and self.child_ram is None:
                self.child_ram = ram
            self.minimum(ram, gpu)
        return ram, gpu, owned

    def step(self, name, action, verify, required=None):
        samples = []
        poll_lock = threading.Lock()

        def before():
            ram, gpu, owned = self.sample(f"{name}_before")
            samples[:] = [(ram.available, gpu.free, owned)]
            if required is not None:
                required(ram, gpu, owned)

        before()
        deadline = time.monotonic() + self.seconds
        dispatched = False
        next_sample = 0.0

        def check():
            nonlocal next_sample
            if time.monotonic() >= deadline:
                self.capture.stop("incomplete", ErrorCode.DEADLINE, "collection_timeout")
            if not self.child.alive():
                raise BasaltError(ErrorCode.OWNERSHIP, "Stage 2 owned child or supervisor was lost.")
            with poll_lock:
                if dispatched and time.monotonic() >= next_sample:
                    ram, gpu, owned = self.sample(f"{name}_during")
                    samples.append((ram.available, gpu.free, owned))
                    next_sample = time.monotonic() + _SAMPLE_INTERVAL

        def mark_dispatch():
            nonlocal dispatched, next_sample
            before()
            self.capture.record("dispatch", operation=name)
            next_sample = time.monotonic() + _SAMPLE_INTERVAL
            dispatched = True

        action(deadline, check, mark_dispatch)
        dispatched = False
        state = verify(deadline, check)
        ram, gpu, owned = self.sample(f"{name}_after")
        samples.append((ram.available, gpu.free, owned))
        self.capture.record("operation", operation=name, phase=state.models[0].phase,
                            external_sleep=state.external_sleep, owned_vram_bytes=owned,
                            observed_ram_drop_bytes=samples[0][0] - min(row[0] for row in samples),
                            observed_vram_drop_bytes=samples[0][1] - min(row[1] for row in samples),
                            observed_owned_vram_peak_bytes=max(row[2] for row in samples),
                            during_samples=len(samples) - 2)
        return owned

    def kv_metrics(self, client, stage):
        try:
            code, body = client.get(ReadRoute.METRICS, time.monotonic() + self.seconds)
        except BasaltError as error:
            if error.code in (ErrorCode.OWNERSHIP, ErrorCode.AUTH, ErrorCode.PERMISSION):
                raise
            code, body = None, None
        self.capture.record("kv_metrics", operation=stage, http_status=code,
                            **_kv_snapshot(body, self.gpu_index))

    def cleanup(self, runtime):
        # Preserve the existing supervisor's teardown even if collecting evidence fails.
        observation_failed = False
        try:
            if self.child is None:
                self.child = runtime._child
            if self.child is not None:
                self.capture.recovery = "unverified"
                self.seen.update(_session_pids(self.child.pid).items())
                self.capture.record("shutdown", owned_pid=self.child.pid, identities=sorted(self.seen))
                if self.child.alive():
                    self.sample("shutdown_before", enforce=False)
        except BasaltError:
            observation_failed = True
        finally:
            try:
                state = runtime.stop()
                if state.phase is not Phase.STOPPED:
                    raise ProbeRecoveryError()
            except BasaltError as error:
                raise ProbeRecoveryError() from error
        if observation_failed:
            raise ProbeRecoveryError()
        if self.child is None:
            return
        leader = self.child.pid
        self.child = None
        try:
            _, gpu, _ = self.sample("shutdown_after", enforce=False)
            if (gpu.total != self.total or _session_pids(leader)
                    or any((row.pid, row.started) in self.seen for row in gpu.rows)):
                raise ProbeRecoveryError()
        except BasaltError as error:
            raise ProbeRecoveryError() from error
        self.capture.recovery = "confirmed"
        self.capture.record("gpu_release", confirmed=True, pid=leader)


def _kv_snapshot(body, gpu_index):
    result = dict(kv_backing_bytes=None, active_tokens=None, capacity_tokens=None)
    if not isinstance(body, dict):
        return result

    def count(value):
        return value if type(value) is int and 0 <= value < 2**63 else None

    hardware = body.get("hardware")
    gpus = hardware.get("gpus") if isinstance(hardware, dict) else None
    if isinstance(gpus, list):
        matches = [entry for entry in gpus if isinstance(entry, dict) and entry.get("index") == gpu_index]
        parts = matches[0].get("vram_parts") if len(matches) == 1 else None
        if isinstance(parts, dict):
            result["kv_backing_bytes"] = count(parts.get("kv"))
    live = body.get("live")
    kv = live.get("kv") if isinstance(live, dict) else None
    if isinstance(kv, dict):
        result["active_tokens"] = count(kv.get("used_tokens"))
        result["capacity_tokens"] = count(kv.get("capacity_tokens"))
    return result


def _sequence(runtime, plan, spec, trace, ram_need, vram_need, sleep_ram, *, steps=_STEPS, initial_budget=None):
    # This is the same supervised Lazy server and authenticated connection as Runtime.
    def check_budget(ram, gpu, owned):
        if owned:
            raise BasaltError(ErrorCode.VRAM, "Load or Wake requires confirmed owner GPU release.")
        if ram.available < 16 * _GIB + ram_need or gpu.free < 2 * _GIB + vram_need:
            trace.capture.stop("safety_stop", ErrorCode.CAPACITY, "cold_budget_no_longer_available")

    def gate(name, required=None):
        def check(ram, gpu, owned):
            if initial_budget is not None:
                _initial_guard(trace, initial_budget, name, ram, gpu, owned)
            if required is not None:
                required(ram, gpu, owned)
        return check

    def startup_check():
        # The readiness request has its own shared deadline and ownership validation.
        trace.child = runtime._child or trace.child
        trace.sample("startup_during")

    with runtime._transaction(startup_check, runtime._stop_epoch) as operation:
        trace.capture.recovery = "unverified"
        initial = runtime._ensure_plan(plan, operation, time.monotonic() + trace.seconds,
                                       lambda _: gate("startup", check_budget)(*trace.sample("startup_before")))
    trace.child = runtime._child
    if trace.child is None:
        raise BasaltError(ErrorCode.OWNERSHIP, "Missing Stage 2 child.")
    check_budget(*trace.sample("startup_after"))
    client = runtime._managed_client(trace.child)
    generation = initial.generation

    def verify(phase, held):
        def verify_state(deadline, check):
            state = runtime._idle(client, trace.child, generation, spec.model_id, deadline, check=check)
            if state.models[0].phase is not phase or state.external_sleep is not held:
                raise BasaltError(ErrorCode.INCONSISTENT, "Unexpected state after Stage 2 operation.")
            return state
        return verify_state

    def control(name, route, response, phase, held=False, required=None):
        payload = {"model": spec.model_id} if route in (PostRoute.LOAD, PostRoute.UNLOAD) else {}

        def send(deadline, check, before_send):
            runtime._control(client, route, payload, response, runtime._remaining(deadline), check,
                             before_send=before_send)
        return trace.step(name, send, verify(phase, held), gate(name, required))

    def chat(deadline, check, before_send):
        code, result = client.post(PostRoute.CHAT, {"model": spec.model_id, **_CHAT}, deadline,
                                   check=check, before_send=before_send)
        chat_result(code, result, spec.model_id)
        usage = result.get("usage")
        try:
            tokens = {key: _size(usage[key]) for key in ("prompt_tokens", "completion_tokens", "total_tokens")}
        except (KeyError, TypeError, ValueError):
            raise BasaltError(ErrorCode.RESPONSE, "Stage 2 Chat did not return usable token counts.") from None
        trace.capture.record("chat_usage", **tokens)

    def sleep_budget(ram, gpu, owned):
        if ram.available < 16 * _GIB + max(owned, sleep_ram):
            trace.capture.stop("safety_stop", ErrorCode.RAM, "sleep_ram_budget")

    verify(ModelPhase.UNLOADED, False)(time.monotonic() + trace.seconds, None)
    control("load", PostRoute.LOAD, "loaded", ModelPhase.AWAKE, required=check_budget)
    trace.kv_metrics(client, "load")
    if steps[-1] == "load":
        return
    saved_vram = trace.step("chat", chat, verify(ModelPhase.AWAKE, False), gate("chat"))
    trace.kv_metrics(client, "chat")
    if steps[-1] == "chat":
        return
    if control("sleep", PostRoute.SLEEP, "asleep", ModelPhase.ASLEEP, True, sleep_budget):
        raise BasaltError(ErrorCode.VRAM, "Sleep owner GPU release is unverified.")
    if steps[-1] == "sleep":
        return

    def wake_budget(ram, gpu, owned):
        check_budget(ram, gpu, owned)
        if gpu.free < 2 * _GIB + saved_vram:
            trace.capture.stop("safety_stop", ErrorCode.VRAM, "saved_wake_budget")

    control("wake", PostRoute.WAKE, "awake", ModelPhase.AWAKE, required=wake_budget)
    trace.kv_metrics(client, "wake")
    if steps[-1] == "wake":
        return
    if control("unload", PostRoute.UNLOAD, "unloaded", ModelPhase.UNLOADED):
        raise BasaltError(ErrorCode.VRAM, "Unload owner GPU release is unverified.")
    if steps[-1] == "unload":
        return
    control("cold_reload", PostRoute.LOAD, "loaded", ModelPhase.AWAKE, required=check_budget)
    trace.kv_metrics(client, "cold_reload")


def stage2(args, capture, sensor, cards, card, source_sha, driver, bridge_sha, version, launch):
    through = args.initial_through
    steps = _STEPS if through is None else _STEPS[:_STEPS.index(through) + 1]
    capture.expected_phases = _expected(steps)
    capture.record("stage2_scope", route="initial" if through is not None else "repeat", operations=steps)
    document, plan_sha = _read_stage1(args.stage1_log)
    config, spec, plan, profiles, configuration = launch
    capture.record("configuration", **configuration)
    begin, environment = document["begin"], document["environment"]
    if (begin["bridge_sha"] not in _STAGE1_HEADS and begin["bridge_sha"] != bridge_sha
            or begin["basalt_source_sha"] != source_sha or environment["driver"] != driver
            or environment["uuid"] != card.uuid or not _same_configuration(document["configuration"], configuration)):
        return capture.finish("failed", code=ErrorCode.CONFLICT, reason="stage1_provenance_mismatch")
    capture.output = True
    ram, gpu = capture.sample(sensor, card.uuid, "admission")
    if gpu.total != document["before"]["gpu_total_bytes"]:
        return capture.finish("failed", code=ErrorCode.CONFLICT, reason="nvml_capacity_changed")
    reference = _plan_floor(document)
    ram_need = reference["host_total"]
    vram_need = reference["used"] + reference["reserve"] + max(0, reference["kv_full"] - reference["kv_bytes"])
    capture.record("stage2_preflight", stage1_sha256=plan_sha, plan_ram_bytes=ram_need, plan_vram_bytes=vram_need,
                   ram_floor_bytes=16 * _GIB, vram_floor_bytes=2 * _GIB, reference=reference)
    trace = Trace(capture, sensor, card.uuid, gpu, ram, args.seconds, card.index)
    trace.minimum(ram, gpu)
    if ram.available < 16 * _GIB + ram_need or min(gpu.free, reference["free"]) < 2 * _GIB + vram_need:
        return capture.finish("incomplete", code=ErrorCode.CAPACITY, reason="plan_and_safety_floor_do_not_fit")
    if not args.execute:
        return capture.finish("incomplete", reason="preflight_only")
    initial_budget = None
    if through is None:
        measured_ram, measured_vram, sleep_ram = _read_bounds(args.bounds, args.bounds_evidence, plan_sha)
        ram_need, vram_need = max(ram_need, measured_ram), max(vram_need, measured_vram)
        capture.record("reviewed_bounds", basis="measured", cold_ram_bytes=measured_ram,
                       cold_vram_bytes=measured_vram, sleep_ram_bytes=sleep_ram)
        if ram.available < 16 * _GIB + max(ram_need, sleep_ram) or gpu.free < 2 * _GIB + vram_need:
            return capture.finish("incomplete", code=ErrorCode.CAPACITY, reason="reviewed_budget_does_not_fit")
    else:
        initial_budget = _read_initial_budget(args.bounds, args.bounds_evidence, plan_sha, steps)
        capture.record("reviewed_bounds", basis="source_reviewed", through=through, operations=initial_budget)
        sleep_ram = 0  # First-run Sleep is subject to its separate operation budget.
        trace.recovery_budget = initial_budget["shutdown"]
        _initial_guard(trace, initial_budget, "startup", ram, gpu, 0)
        _initial_guard(trace, initial_budget, "load", ram, gpu, 0)
    deadline = time.monotonic() + args.seconds
    if (ManagedMemory._native_query(plan, "--version", deadline) != version
            or _physical_gpu(cards, sensor.compute_ordinals(), 0, dict(plan.environment), deadline).uuid != card.uuid
            or profile_identity(plan) != profiles):
        return capture.finish("failed", code=ErrorCode.CONFLICT, reason="execution_identity_mismatch")

    runtime = Runtime(config, timing=Timing(startup=args.seconds, generate=args.seconds))
    try:
        _sequence(runtime, plan, spec, trace, ram_need, vram_need, sleep_ram,
                  steps=steps, initial_budget=initial_budget)
    finally:
        trace.cleanup(runtime)
    return capture.finish("complete")
