"""Exercise real Basalt nonstreaming responses and the read-only recovery contract."""

import argparse
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from basalt_bridge.config import ServerConfig
from basalt_bridge.generation import chat_payload
from basalt_bridge.integration.http import BasaltClient, ReadRoute, prepare_chat
from basalt_bridge.integration.images import EncodedImage
from basalt_bridge.integration.models import external_ids
from basalt_bridge.integration.process import MANAGED_NATIVE_RAM_MIB, ProcessManager
from basalt_bridge.runtime import Runtime
from basalt_bridge.types import BasaltError, ErrorCode, Mode, ModelSpec, Phase
from tools.b1_acceptance import linux

from .support import Installation


def run(root):
    with tempfile.TemporaryDirectory(prefix="basalt-upstream-") as directory:
        path = Path(directory)
        install_path = path / "managed-plan"
        install_path.mkdir()
        installation = Installation(install_path)
        plan = ProcessManager(installation.config()).prepare(installation.model)
        settings = path / "settings.json"
        settings.write_text(plan.config_json)
        settings.chmod(0o600)
        subprocess.run([
            sys.executable, "-B", "-c",
            "import sys; from serve.config import build_parser, model_settings; "
            "from serve.engine.flags import flag_value; "
            "parsed, = model_settings(build_parser(), ['--config', sys.argv[1], '--lazy']); "
            "options, _, file_flags, cli_flags = parsed; "
            "assert options.lazy and (options.min_free_vram_mib or 0) == 0; "
            "assert flag_value(file_flags + cli_flags, '--ram-reserve-mib') == sys.argv[2]",
            str(settings), str(MANAGED_NATIVE_RAM_MIB),
        ], cwd=root, check=True, timeout=10)
        log = path / "mock.log"
        port = linux.loopback_candidate()
        model = ModelSpec("acceptance-mock", None, mode=Mode.EXTERNAL)
        key = "independent-upstream-fixture"
        config = ServerConfig(mode=Mode.EXTERNAL, external_url=f"http://127.0.0.1:{port}", external_key=key)
        key_file = path / "key"
        key_file.touch(mode=0o600)
        key_file.write_text(key + "\n")
        command = [sys.executable, "-B", "-m", "serve.server", "--mock-engine",
                   "--alias", model.model_id, "--host", "127.0.0.1", "--port", str(port),
                   "--api-key-file", str(key_file), "--totals-file", "off"]
        with log.open("wb") as stream:
            child = subprocess.Popen(command, cwd=root, stdout=stream, stderr=subprocess.STDOUT,
                                     stdin=subprocess.DEVNULL, env=dict(os.environ, PYTHONNOUSERSITE="1"))

        client = BasaltClient(config.external_url, key)

        def ready():
            if child.poll() is not None:
                raise RuntimeError("Basalt mock engine exited")
            try:
                # Basalt can answer 200 with "starting" model placeholders.
                return model.model_id in external_ids(client, time.monotonic() + 1)
            except BasaltError:
                return False

        try:
            assert linux.wait_for(ready, 15)
            runtime = Runtime(config)
            for mode in ("model_default", "custom", "greedy"):
                payload = chat_payload(model, "", "Say hello.", 256, {"sampling_mode": mode}, 0)
                text, reasoning, _ = runtime.generate(model, payload, refresh=None, interrupt=lambda: None)
                assert text.strip() and isinstance(reasoning, str)

            images = (EncodedImage(b"cpu-fixture-a", 1), EncodedImage(b"cpu-fixture-b", 1))
            vision = prepare_chat(payload, images, 2 * 1024 * 1024, lambda: None)
            # Both upstream mocks deliberately advertise text only. Separately
            # exercise the real OpenAI adapter's ordered conversion of image parts.
            subprocess.run([
                sys.executable, "-B", "-c",
                "import json, sys; from serve.frontend import images_of, openai_to_messages, mark_think_literals; "
                "m, _, _ = openai_to_messages(json.load(sys.stdin)); "
                "assert images_of(m) == ['data:image/png;base64,Y3B1LWZpeHR1cmUtYQ==', "
                "'data:image/png;base64,Y3B1LWZpeHR1cmUtYg==']; "
                "assert m[-1]['content'][-1]['text'] == 'Say hello.'; "
                "m, _, _ = openai_to_messages({'messages': "
                "[{'role':'assistant', 'content':'<think>body</think> answer'}]}); "
                "assert 'reasoning_content' not in m[0]; "
                "assert mark_think_literals(m, None)[0][0]['content'].startswith('<think>body</think>')",
            ], input=vision.body, cwd=root, check=True, timeout=10)
            try:
                runtime.generate(model, payload, refresh=None, interrupt=lambda: None, images=images)
            except BasaltError as raised:
                assert raised.code is ErrorCode.UNSUPPORTED
            else:
                raise AssertionError("The text-only mock accepted an image request.")

            error = BasaltError(ErrorCode.RESPONSE, "Test output validation failure.")
            with (
                patch("basalt_bridge.runtime.chat_result", side_effect=error),
                patch.object(BasaltClient, "get", autospec=True, side_effect=BasaltClient.get) as calls,
                patch.object(BasaltClient, "post", autospec=True, side_effect=BasaltClient.post) as posts,
            ):
                try:
                    runtime.generate(model, payload, refresh=None, interrupt=lambda: None)
                except BasaltError as raised:
                    assert raised is error
                    assert "matching complete response" in error.message
                    assert "in_flight=" in error.message
                    assert runtime.status().phase is Phase.ERROR
                else:
                    raise AssertionError("The original response error was not propagated.")
                assert posts.call_count == 1
                assert [args.args[1] for args in calls.call_args_list][-1] is ReadRoute.STATUS
            print("Basalt mock: External modes, ordered image parts, Vision refusal and read-only recheck passed")
        except Exception:
            print(log.read_text()[-8000:], file=sys.stderr)
            raise
        finally:
            if child.poll() is None:
                child.send_signal(signal.SIGINT)
                try:
                    child.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    child.terminate()
                    child.wait(timeout=10)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("basalt", type=Path)
    run(parser.parse_args().basalt.resolve())
