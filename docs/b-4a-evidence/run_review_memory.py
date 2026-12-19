"""Numeric review scenarios only. Samples are supplied by the test, with no system calls."""

from dataclasses import dataclass
import unittest


GIB = 1 << 30
FLOOR = 8 * GIB


@dataclass(frozen=True)
class Sample:
    ram: int | None
    vram: int | None


def next_step(sample, *, ram_goal, vram_goal, eviction=0, ram_callback=True):
    if sample.ram is None or sample.vram is None:
        return "unobservable", None
    if sample.vram >= vram_goal:
        eviction = 0
    required = ram_goal + eviction
    if sample.ram < required:
        return ("reclaim-old-ram" if ram_callback else "ram-short"), required - sample.ram
    if sample.vram < vram_goal:
        return ("offload-target" if eviction else "vram-short"), None
    return "admit", None


def initial_admission(sample, *, native_reserve, idle, pressure, known_ram=0, known_vram=0):
    if not native_reserve or idle is None or pressure is not False:
        return False
    return next_step(
        sample, ram_goal=FLOOR + max(native_reserve, known_ram),
        vram_goal=max(idle, known_vram), ram_callback=False,
    )[0] == "admit"


def auto_terminal(*, gpu_clear, ram):
    if not gpu_clear:
        return "gpu-unverified", True
    if ram is None:
        return "ram-unobservable", False
    if ram < FLOOR:
        return "ram-short", False
    return "publish", False


class ReviewScenarios(unittest.TestCase):
    def test_four_states(self):
        for ram, vram, expected in [
            (14, 14, ("admit", None)),
            (10, 14, ("reclaim-old-ram", 2 * GIB)),
            (18, 10, ("offload-target", None)),
            (10, 10, ("reclaim-old-ram", 7 * GIB)),
        ]:
            with self.subTest(ram=ram, vram=vram):
                self.assertEqual(next_step(Sample(ram * GIB, vram * GIB), ram_goal=12 * GIB,
                                           vram_goal=12 * GIB, eviction=5 * GIB), expected)

    def test_full_eviction_budget_and_recheck(self):
        goals = dict(ram_goal=12 * GIB, vram_goal=12 * GIB)
        self.assertEqual(next_step(Sample(15 * GIB, 10 * GIB), eviction=5 * GIB, **goals),
                         ("reclaim-old-ram", 2 * GIB))
        self.assertEqual(next_step(Sample(18 * GIB, 10 * GIB), eviction=5 * GIB, **goals)[0], "offload-target")
        for ram, vram, expected in [(13, 12, "admit"), (11, 12, "ram-short"), (13, 11, "vram-short")]:
            with self.subTest(ram=ram, vram=vram):
                self.assertEqual(next_step(Sample(ram * GIB, vram * GIB), ram_callback=False, **goals)[0], expected)

    def test_wake_budgets_for_cold_fallback(self):
        self.assertEqual(next_step(Sample(11 * GIB, 11 * GIB),
                                   ram_goal=FLOOR + max(2, 4) * GIB,
                                   vram_goal=max(10, 12) * GIB,
                                   ram_callback=False)[0], "ram-short")

    def test_unknown_start_requires_native_guard_idle_and_telemetry(self):
        good = Sample(10 * GIB, 14 * GIB)
        settings = dict(native_reserve=2 * GIB, idle=14 * GIB, pressure=False)
        self.assertTrue(initial_admission(good, **settings))
        for sample in [Sample(10 * GIB - 1, 14 * GIB), Sample(10 * GIB, 13 * GIB),
                       Sample(None, 14 * GIB), Sample(10 * GIB, None)]:
            self.assertFalse(initial_admission(sample, **settings))
        for change in [dict(native_reserve=0), dict(idle=None), dict(pressure=True),
                       dict(pressure=None), dict(known_ram=4 * GIB), dict(known_vram=15 * GIB)]:
            self.assertFalse(initial_admission(good, **(settings | change)))

    def test_auto_diagnostics_are_independent(self):
        self.assertEqual(auto_terminal(gpu_clear=True, ram=FLOOR), ("publish", False))
        self.assertEqual(auto_terminal(gpu_clear=True, ram=FLOOR - 1), ("ram-short", False))
        self.assertEqual(auto_terminal(gpu_clear=True, ram=None), ("ram-unobservable", False))
        self.assertEqual(auto_terminal(gpu_clear=False, ram=FLOOR), ("gpu-unverified", True))
        self.assertEqual(auto_terminal(gpu_clear=False, ram=FLOOR - 1), ("gpu-unverified", True))


if __name__ == "__main__":
    unittest.main(verbosity=2)
