import json
import time
import unittest

from tools import b4r3c as control
from tools.b2_acceptance import api


def run_upstream(call, log, installation):
    """Real ComfyUI cache, V3 execution, observer and history on the existing CPU host."""
    installation.behavior("b2_ready")
    operations = installation.root / "operations"
    prior = {}
    for case, (_, _, expected, _) in control.CASES.items():
        start = log.stat().st_size
        before = operations.stat().st_size
        status, job = api.enqueue(call, control.graph(case, "test.basalt", "test.json"))
        assert status == 200 and job, case
        entry = api.history(call, job, time.monotonic() + 25)
        records = control.trace(log, start, log.stat().st_size)
        result = control.check_execution(case, job, entry, records, prior)
        prior = dict(result=result)
        routes = [json.loads(row)[0] for row in operations.read_bytes()[before:].splitlines()]
        assert routes == expected, (case, routes)
    print("B-4R-3C graphs, Control boundaries, cache, lists and POST orders passed on CPU")
