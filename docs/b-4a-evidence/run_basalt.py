"""Confirm additional memory-control status pairs using Basalt's upstream CPU fixture."""

from pathlib import Path
import json
import subprocess
import sys


root = Path(sys.argv[1]).resolve()
sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
assert sha in {"7bfd9828d1e3884098b591988b09e1d44c4429a0", "bb70ebecd4fa0a0413aceaa42922f36b3fe810b7"}
sys.path.insert(0, str(root))

from serve.tests.test_sleep_control import SleepControl


fixture = SleepControl()
fixture.setUp()
try:
    model = json.dumps({"model": fixture.svc.model}).encode()
    for route, body, expected in [
        ("/sleep", model, (200, "asleep")),
        ("/v1/load", model, (200, "loaded")),
        ("/sleep", b"{}", (200, "asleep")),
        ("/v1/unload", model, (200, "unloaded")),
        ("/v1/unload", model, (200, "not loaded")),
        ("/v1/load", model, (503, None)),
        ("/wake", b"{}", (200, "awake")),
    ]:
        status, response = fixture.post(route, body)
        assert (status, response.get("status")) == expected, (route, status, response)
        observed = fixture.svc.v1_status()
        if route == "/sleep":
            assert observed["external_sleep"] is (body == b"{}")
        if route == "/v1/unload":
            assert observed["external_sleep"] and not observed["loaded"]
            assert fixture.engine.wakes == 1
        print(f"{route}: {status} {response.get('status', 'refused')}; "
              f"loaded={observed['loaded']} asleep={observed['asleep']} held={observed['external_sleep']}")
    assert fixture.engine.starts == 1 and fixture.engine.discards == 1
    print(f"model-specific Sleep, whole Sleep, held Unload and Wake after Unload PASS ({sha})")
finally:
    fixture.tearDown()
