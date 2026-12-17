"""ComfyUI V3 presentation. Importing the package does not load ComfyUI."""

import hashlib
import logging

import folder_paths
from comfy_api.latest import ComfyExtension, io

from .config import load_server_config
from .generation import FLOAT_MAX, MAX_SEED, MAX_TOKENS, SAMPLING_DEFAULTS, chat_payload
from .integration.images import IMAGE_NAMES, encode_images
from .integration.models import KV_FORMATS, MAX_CONTEXT, PROFILE_FOLDER, VISION_OPTIONS, model_choices, model_spec, register_folders
from .types import BasaltError, ErrorCode, Mode, ModelSpec

BasaltModel = io.Custom("BASALT_MODEL")
_LOG = logging.getLogger(__name__)


class BasaltModelLoader(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        try:
            config = load_server_config()
            choices = model_choices(folder_paths, config)
            managed = config.mode is Mode.MANAGED
        except (BasaltError, OSError):
            choices = ["(Basalt settings or model listing unavailable)"]
            managed = True
        inputs = [io.Combo.Input("model", options=choices)]
        if managed:
            try:
                profiles = folder_paths.get_filename_list(PROFILE_FOLDER)
            except OSError:
                profiles = []
            inputs.extend([
                io.Combo.Input("profile", options=["default", *profiles]),
                io.Int.Input("context_length", default=0, min=0, max=MAX_CONTEXT),
                io.Combo.Input("kv_cache", options=["auto", *KV_FORMATS]),
                io.Combo.Input("vision", options=list(VISION_OPTIONS), default="auto", optional=True),
            ])
        return io.Schema(
            node_id="BasaltModelLoader", display_name="Basalt Model Loader", category="Basalt",
            inputs=inputs, outputs=[BasaltModel.Output(display_name="model")], accept_all_inputs=True,
        )

    @classmethod
    def execute(cls, model, profile="default", context_length=0, kv_cache="auto", vision="auto", **unsupported):
        if unsupported:
            raise BasaltError(ErrorCode.UNSUPPORTED, "Basalt Model Loader received an unsupported load setting.")
        config = load_server_config()
        return io.NodeOutput(model_spec(folder_paths, config, model, profile, context_length, kv_cache, vision))


    @classmethod
    def fingerprint_inputs(cls, model, profile="default", context_length=0, kv_cache="auto", vision="auto", **unsupported):
        from .integration.process import ProcessManager
        from .runtime import cache_available

        try:
            config = load_server_config()
            if unsupported or config.mode is Mode.EXTERNAL or not cache_available(config):
                return float("nan")
            spec = model_spec(folder_paths, config, model, profile, context_length, kv_cache, vision, report=False)
            plan = ProcessManager(config).prepare(spec)
            inputs = (plan.root, plan.executable, plan.python, plan.port, config.stop_on_exit,
                      plan.config_json, plan.files, plan.environment, spec.vision, spec.profile_digest, spec.profile_identity)
            return hashlib.sha256(repr(inputs).encode("utf-8", errors="backslashreplace")).hexdigest()
        except (BasaltError, OSError):
            # Missing or linked selectors cannot authorize an older cached value.
            return float("nan")


class BasaltGenerate(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        custom = [
            io.Float.Input("temperature", default=SAMPLING_DEFAULTS["temperature"], min=0, max=FLOAT_MAX),
            io.Int.Input("top_k", default=SAMPLING_DEFAULTS["top_k"], min=-1, max=MAX_TOKENS),
            io.Float.Input("top_p", default=SAMPLING_DEFAULTS["top_p"], min=0, max=1),
            io.Float.Input("min_p", default=SAMPLING_DEFAULTS["min_p"], min=0, max=1),
            io.Float.Input("repetition_penalty", default=SAMPLING_DEFAULTS["repetition_penalty"], min=0, max=FLOAT_MAX),
            io.Float.Input("presence_penalty", default=SAMPLING_DEFAULTS["presence_penalty"], min=-FLOAT_MAX, max=FLOAT_MAX),
            io.Float.Input("frequency_penalty", default=SAMPLING_DEFAULTS["frequency_penalty"], min=-FLOAT_MAX, max=FLOAT_MAX),
        ]
        return io.Schema(
            node_id="BasaltGenerate", display_name="Basalt Generate", category="Basalt",
            inputs=[
                BasaltModel.Input("model"),
                io.String.Input("system_prompt", multiline=True, default=""),
                io.String.Input("prompt", multiline=True, default=""),
                io.Int.Input("max_tokens", default=1024, min=0, max=MAX_TOKENS),
                io.DynamicCombo.Input("sampling_mode", [
                    io.DynamicCombo.Option("model_default", []),
                    io.DynamicCombo.Option("custom", custom),
                    io.DynamicCombo.Option("greedy", []),
                ]),
                io.Int.Input("seed", default=0, min=0, max=MAX_SEED, control_after_generate=io.ControlAfterGenerate.fixed),
                io.Autogrow.Input("images", io.Autogrow.TemplateNames(
                    io.Image.Input("image"), names=list(IMAGE_NAMES), min=0), optional=True,
                    tooltip="Send all connected images together in input and batch order."),
            ],
            outputs=[io.String.Output(display_name="text"), io.String.Output(display_name="reasoning")],
            accept_all_inputs=True,
        )

    @classmethod
    def execute(cls, model, system_prompt, prompt, max_tokens, sampling_mode, seed, images=None, **extra):
        from comfy.model_management import throw_exception_if_processing_interrupted

        from .runtime import get_runtime

        if extra.keys() - {"sampling_mode." + key for key in SAMPLING_DEFAULTS}:
            raise BasaltError(ErrorCode.UNSUPPORTED, "Basalt Generate received an unsupported input.")
        if not isinstance(model, ModelSpec) or (model.mode is Mode.MANAGED and model.selection is None):
            raise BasaltError(ErrorCode.CONFIG, "Connect a Basalt Model Loader output.")
        payload = chat_payload(model, system_prompt, prompt, max_tokens, sampling_mode, seed)
        config = load_server_config()
        runtime = get_runtime()
        if config != runtime.config:
            raise BasaltError(ErrorCode.CONFIG, "Basalt server settings changed. Restart ComfyUI to apply them.")

        def refresh():
            return model_spec(folder_paths, config, *model.selection, report=False)

        encoded = encode_images(images, throw_exception_if_processing_interrupted)
        text, reasoning, limited = runtime.generate(
            model, payload, refresh=refresh, interrupt=throw_exception_if_processing_interrupted, images=encoded)
        if limited:
            _LOG.warning("Basalt reached the output or context token limit.")
        return io.NodeOutput(text, reasoning)


def _validate_prompt_types(data):
    """Leave malformed literals for standard validation, before its int/float/str coercion."""
    graph = data.get("prompt") if isinstance(data, dict) else None
    if not isinstance(graph, dict):
        return data
    for node in graph.values():
        if not isinstance(node, dict) or not isinstance(node.get("inputs"), dict):
            continue
        inputs = node["inputs"]
        if node.get("class_type") == "BasaltModelLoader":
            types = {"context_length": (int,), "vision": (str,)}
        elif node.get("class_type") == "BasaltGenerate":
            types = {"seed": (int,), "max_tokens": (int,), "prompt": (str,), "system_prompt": (str,)}
            # Autogrow groups are built by ComfyUI from typed, flat input links.
            if "images" in inputs:
                del inputs["images"]
                inputs["invalid_basalt_image_input"] = True
            for name in IMAGE_NAMES:
                key = "images." + name
                if key in inputs and not isinstance(inputs[key], list):
                    inputs[key] = []
            if inputs.get("sampling_mode") == "custom":
                types.update({"sampling_mode." + key: (int,) if key == "top_k" else (int, float)
                              for key in SAMPLING_DEFAULTS})
        else:
            continue
        # ComfyUI accepts pre-filled "is_changed" in otherwise valid prompt
        # dictionaries. Basalt's file/External safety checks must run locally.
        node.pop("is_changed", None)
        for name, accepted in types.items():
            if name not in inputs:
                continue
            value = inputs[name]
            if isinstance(value, dict) and "__value__" in value:
                value = value["__value__"]
                linked = False
            else:
                linked = isinstance(value, list)
            if not linked and type(value) not in accepted:
                inputs[name] = [] if accepted == (str,) else "(Invalid Basalt numeric input)"
    return data


class BasaltExtension(ComfyExtension):
    async def on_load(self):
        from server import PromptServer

        register_folders(folder_paths)
        server = getattr(PromptServer, "instance", None)
        if server is not None:
            if _validate_prompt_types not in server.on_prompt_handlers:
                server.add_on_prompt_handler(_validate_prompt_types)

    async def get_node_list(self):
        return [BasaltModelLoader, BasaltGenerate]
