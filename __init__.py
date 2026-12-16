"""ComfyUI's custom-node package entry."""

import os

NODE_CLASS_MAPPINGS = {}

if os.environ.get("COMFYUI_BASALT_TEST_SOCKET_DIR"):
    from .basalt_bridge.testing import enable_comfy_test_control

    enable_comfy_test_control()
