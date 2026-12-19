"""Supply observations to the R05 admission design. This fixture makes no CUDA or OS calls."""

from dataclasses import dataclass, replace
import unittest

from run_review_memory import FLOOR, GIB


MIB = 1 << 20
GPU = "test-uuid"
COMFY = (101, 1100)
BASALT = (202, 2200)
DISPLAY = (303, 3300)


@dataclass(frozen=True)
class Row:
    identity: tuple[int, int]
    role: str
    used: int


@dataclass(frozen=True)
class Candidate:
    name: str
    gpu: str
    gpu_bytes: int
    ram_bytes: int
    protected: bool = False


@dataclass(frozen=True)
class Observation:
    free: int
    ram: int
    gpu: str = GPU
    epoch: str = "boot-a"
    complete: bool = True
    pressure: bool = False
    expired: bool = False
    cancelled: bool = False
    active: int = 0
    reserved: int = 0
    allocator_reclaimable: bool = False
    get_free: int | None = None
    candidates: tuple[Candidate, ...] = ()
    rows: tuple[Row, ...] = ()
    proofs: tuple[Row, ...] = ()

    def evidence(self):
        if self.expired or self.cancelled:
            return "interrupted"
        if not self.complete or self.gpu != GPU:
            return "unobservable"
        if self.pressure:
            return "ram-pressure"
        for row in self.rows:
            if row not in self.proofs:
                return "unexplained"
        return None

    def target_models(self):
        return tuple(candidate for candidate in self.candidates if candidate.gpu == self.gpu)


def reported_free_lower_bound(value, quantum, *, nearest):
    return max(0, value * quantum - (quantum // 2 if nearest else 0))


def cold_step(observation, *, total, ram_goal, ram_callback=False):
    error = observation.evidence()
    if error:
        return error, None
    models = observation.target_models()
    if not models:
        if observation.active:
            return "idle-unproven", None
        if observation.reserved:
            return ("flush-unused" if observation.allocator_reclaimable else "idle-unproven"), None
        if observation.ram < ram_goal:
            return "ram-short", None
        return "sample-idle", None
    candidate = next((model for model in models if not model.protected), None)
    if candidate is None:
        return "idle-unproven", None
    if observation.get_free is None or not 0 <= observation.get_free <= total:
        return "unobservable", None
    if observation.ram < ram_goal + candidate.ram_bytes:
        return ("old-ram-recovery" if ram_callback else "ram-short"), None
    return "offload", (candidate.name, total + candidate.gpu_bytes)


def admission(first, final, *, native_reserve, cold_ram=0, cold_vram=0, wake=False,
              sleep_confirmed=False, stored_vram=0, min_free=0):
    if native_reserve <= 0 or (wake and not sleep_confirmed):
        return False
    if (first.gpu, first.epoch) != (final.gpu, final.epoch):
        return False
    ram_goal = FLOOR + max(native_reserve, cold_ram)
    if any(cold_step(sample, total=16 * GIB, ram_goal=ram_goal)[0] != "sample-idle"
           for sample in (first, final)):
        return False
    idle = min(first.free, final.free)
    return idle >= max(cold_vram, stored_vram, min_free)


PLAIN = Observation(14 * GIB, 16 * GIB)
CHECKPOINT = Candidate("checkpoint", GPU, 4 * GIB, 5 * GIB)
OTHER = Candidate("other-card", "other-uuid", 3 * GIB, 4 * GIB)


class IdleAdmission(unittest.TestCase):
    def test_no_baseline_no_models(self):
        self.assertEqual(cold_step(PLAIN, total=16 * GIB, ram_goal=10 * GIB), ("sample-idle", None))
        self.assertTrue(admission(PLAIN, PLAIN, native_reserve=2 * GIB))

    def test_no_baseline_with_managed_model_uses_candidate_goal(self):
        owned = Row(COMFY, "comfy-managed-and-context", 5 * GIB + 224 * MIB)
        before = replace(PLAIN, free=10 * GIB, get_free=11 * GIB, candidates=(CHECKPOINT, OTHER),
                         active=4 * GIB, reserved=5 * GIB, rows=(owned,), proofs=(owned,))
        step, (candidate, target) = cold_step(before, total=16 * GIB, ram_goal=10 * GIB)
        self.assertEqual((step, candidate, target), ("offload", "checkpoint", 20 * GIB))
        self.assertFalse(admission(before, before, native_reserve=2 * GIB))
        self.assertGreaterEqual(target - before.get_free, CHECKPOINT.gpu_bytes)

    def test_offload_then_first_idle_and_final_admission(self):
        after = replace(PLAIN, ram=11 * GIB, candidates=(OTHER,))
        self.assertTrue(admission(after, after, native_reserve=2 * GIB, min_free=13 * GIB))
        for end in (replace(after, ram=9 * GIB), replace(after, pressure=True),
                    replace(after, expired=True), replace(after, cancelled=True)):
            self.assertFalse(admission(after, end, native_reserve=2 * GIB))

    def test_budget_must_cover_whole_candidate_and_protection_is_kept(self):
        before = replace(PLAIN, ram=14 * GIB, get_free=10 * GIB, candidates=(CHECKPOINT,))
        self.assertEqual(cold_step(before, total=16 * GIB, ram_goal=10 * GIB), ("ram-short", None))
        self.assertEqual(cold_step(before, total=16 * GIB, ram_goal=10 * GIB, ram_callback=True),
                         ("old-ram-recovery", None))
        protected = replace(before, candidates=(replace(CHECKPOINT, protected=True),))
        self.assertEqual(cold_step(protected, total=16 * GIB, ram_goal=10 * GIB), ("idle-unproven", None))

    def test_unknown_live_allocation_or_missing_observation_blocks_before_offload(self):
        before = replace(PLAIN, get_free=11 * GIB, candidates=(CHECKPOINT,))
        for change in (dict(rows=(Row((404, 4400), "foreign-compute", MIB),)),
                       dict(rows=(Row(COMFY, "comfy-context", MIB),)), dict(complete=False),
                       dict(gpu="different-uuid"), dict(get_free=17 * GIB)):
            with self.subTest(change=change):
                self.assertIn(cold_step(replace(before, **change), total=16 * GIB, ram_goal=10 * GIB)[0],
                              {"unexplained", "unobservable"})

    def test_context_evidence_and_explained_variation(self):
        contexts = (Row(COMFY, "comfy-context", 224 * MIB),
                    Row(BASALT, "basalt-context", 32 * MIB))
        display = Row(DISPLAY, "graphics-display", 128 * MIB)
        first = replace(PLAIN, rows=contexts + (display,), proofs=contexts + (display,))
        display_more = replace(display, used=129 * MIB)
        lower = reported_free_lower_bound(14 * 1024 - 1, MIB, nearest=True)
        end = replace(first, free=lower, rows=contexts + (display_more,),
                      proofs=contexts + (display_more,))
        self.assertTrue(admission(first, end, native_reserve=2 * GIB, wake=True, sleep_confirmed=True,
                                  min_free=end.free))
        self.assertFalse(admission(first, end, native_reserve=2 * GIB, min_free=end.free + 1))
        for final_rows in ((replace(contexts[0], used=225 * MIB), display),
                           (replace(contexts[0], identity=(COMFY[0], 9999)), display),
                           (replace(display, role="compute-and-graphics"),)):
            self.assertFalse(admission(first, replace(first, rows=final_rows), native_reserve=2 * GIB))
        self.assertFalse(admission(first, replace(first, epoch="reset"), native_reserve=2 * GIB))
        self.assertTrue(admission(end, end, native_reserve=2 * GIB))
        self.assertEqual(reported_free_lower_bound(1, MIB, nearest=False), MIB)
        self.assertEqual(reported_free_lower_bound(1, MIB, nearest=True), MIB // 2)

    def test_unused_allocator_can_clear_without_model_offload(self):
        reserved = replace(PLAIN, reserved=256 * MIB, allocator_reclaimable=True)
        self.assertEqual(cold_step(reserved, total=16 * GIB, ram_goal=10 * GIB), ("flush-unused", None))
        self.assertFalse(admission(reserved, reserved, native_reserve=2 * GIB))
        self.assertTrue(admission(PLAIN, PLAIN, native_reserve=2 * GIB))
        live = replace(reserved, active=MIB)
        self.assertEqual(cold_step(live, total=16 * GIB, ram_goal=10 * GIB), ("idle-unproven", None))

    def test_first_wake_keeps_cold_fallback_and_saved_state_requirements(self):
        kwargs = dict(native_reserve=2 * GIB, cold_ram=4 * GIB, cold_vram=12 * GIB,
                      wake=True, sleep_confirmed=True, stored_vram=13 * GIB)
        self.assertTrue(admission(PLAIN, PLAIN, **kwargs))
        self.assertFalse(admission(PLAIN, replace(PLAIN, ram=11 * GIB), **kwargs))
        self.assertFalse(admission(PLAIN, replace(PLAIN, free=12 * GIB), **kwargs))
        self.assertFalse(admission(PLAIN, PLAIN, **(kwargs | dict(sleep_confirmed=False))))
        unknown_cold = kwargs | dict(cold_ram=0, cold_vram=0)
        self.assertTrue(admission(PLAIN, replace(PLAIN, ram=10 * GIB), **unknown_cold))
        self.assertFalse(admission(PLAIN, replace(PLAIN, ram=10 * GIB - 1), **unknown_cold))


if __name__ == "__main__":
    unittest.main(verbosity=2)
