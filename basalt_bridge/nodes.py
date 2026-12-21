"""ComfyUI V3 presentation. Importing the package does not load ComfyUI."""

import hashlib
import logging
from dataclasses import replace
from pathlib import Path

import folder_paths
from comfy_api.latest import ComfyExtension, io

from .config import load_server_config
from .generation import FLOAT_MAX, MAX_SEED, MAX_TOKENS, SAMPLING_DEFAULTS, chat_payload
from .integration.images import IMAGE_NAMES, encode_batch, encode_images, validate_image_batch
from .integration.models import KV_FORMATS, MAX_CONTEXT, PROFILE_FOLDER, VISION_OPTIONS, model_choices, model_spec, register_folders
from .messages import Message, append_message, compose, history_images, validate_history, with_images
from .types import BasaltError, ErrorCode, MemoryControl, MemoryPolicy, Mode, ModelSpec

BasaltModel = io.Custom("BASALT_MODEL")
MessagesIO = io.Custom("BASALT_MESSAGES")
_LOG = logging.getLogger(__name__)
_MEMORY_POLICIES = {policy.value.title(): policy for policy in MemoryPolicy}
_MEMORY_OPERATIONS = {operation.value.title(): operation for operation in MemoryControl}
_CONTROL_TYPES = (io.String, io.Image, MessagesIO)


def _memory_policy(config, value):
    if type(value) is not str or value not in _MEMORY_POLICIES:
        raise BasaltError(ErrorCode.CONFIG, "Select Auto, Keep, Sleep or Unload for Basalt memory policy.")
    policy = _MEMORY_POLICIES[value]
    if config.mode is Mode.EXTERNAL and policy is not MemoryPolicy.AUTO:
        raise BasaltError(ErrorCode.PERMISSION, "External generation only accepts the Auto memory policy.")
    return policy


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
                io.Combo.Input("memory_policy", options=list(_MEMORY_POLICIES), default="Auto", optional=True,
                               tooltip="Managed memory after generation. Auto hands memory back for other nodes."),
            ])
        return io.Schema(
            node_id="BasaltModelLoader", display_name="Basalt Model Loader", category="Basalt",
            inputs=inputs, outputs=[BasaltModel.Output(display_name="model")], accept_all_inputs=True,
        )

    @classmethod
    def execute(cls, model, profile="default", context_length=0, kv_cache="auto", vision="auto", memory_policy="Auto", **unsupported):
        if unsupported:
            raise BasaltError(ErrorCode.UNSUPPORTED, "Basalt Model Loader received an unsupported load setting.")
        config = load_server_config()
        policy = _memory_policy(config, memory_policy)
        spec = model_spec(folder_paths, config, model, profile, context_length, kv_cache, vision)
        return io.NodeOutput(replace(spec, memory_policy=policy))


    @classmethod
    def fingerprint_inputs(cls, model, profile="default", context_length=0, kv_cache="auto", vision="auto", memory_policy="Auto", **unsupported):
        from .integration.process import ProcessManager
        from .runtime import cache_available

        try:
            config = load_server_config()
            if unsupported or config.mode is Mode.EXTERNAL or not cache_available(config):
                return float("nan")
            _memory_policy(config, memory_policy)
            spec = model_spec(folder_paths, config, model, profile, context_length, kv_cache, vision, report=False)
            plan = ProcessManager(config).prepare(spec)
            inputs = (plan.root, plan.executable, plan.python, plan.port, config.stop_on_exit,
                      plan.config_json, plan.files, plan.environment, spec.vision, spec.profile_digest, spec.profile_identity)
            return hashlib.sha256(repr(inputs).encode("utf-8", errors="backslashreplace")).hexdigest()
        except (BasaltError, OSError):
            # Missing or linked selectors cannot authorize an older cached value.
            return float("nan")


def _generation_inputs():
    custom = [
        io.Float.Input("temperature", default=SAMPLING_DEFAULTS["temperature"], min=0, max=FLOAT_MAX),
        io.Int.Input("top_k", default=SAMPLING_DEFAULTS["top_k"], min=-1, max=MAX_TOKENS),
        io.Float.Input("top_p", default=SAMPLING_DEFAULTS["top_p"], min=0, max=1),
        io.Float.Input("min_p", default=SAMPLING_DEFAULTS["min_p"], min=0, max=1),
        io.Float.Input("repetition_penalty", default=SAMPLING_DEFAULTS["repetition_penalty"], min=0, max=FLOAT_MAX),
        io.Float.Input("presence_penalty", default=SAMPLING_DEFAULTS["presence_penalty"], min=-FLOAT_MAX, max=FLOAT_MAX),
        io.Float.Input("frequency_penalty", default=SAMPLING_DEFAULTS["frequency_penalty"], min=-FLOAT_MAX, max=FLOAT_MAX),
    ]
    return [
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
    ]


def _node_runtime(config):
    from .runtime import get_runtime

    runtime = get_runtime()
    if config != runtime.config:
        raise BasaltError(ErrorCode.CONFIG, "Basalt server settings changed. Restart ComfyUI to apply them.")
    return runtime


def _generation_setup(model, system_prompt, prompt, max_tokens, sampling_mode, seed, extra, display_name):
    from comfy.model_management import throw_exception_if_processing_interrupted

    if extra.keys() - {"sampling_mode." + key for key in SAMPLING_DEFAULTS}:
        raise BasaltError(ErrorCode.UNSUPPORTED, f"{display_name} received an unsupported input.")
    if not isinstance(model, ModelSpec) or (model.mode is Mode.MANAGED and model.selection is None):
        raise BasaltError(ErrorCode.CONFIG, "Connect a Basalt Model Loader output.")
    payload = chat_payload(model, system_prompt, prompt, max_tokens, sampling_mode, seed)
    config = load_server_config()
    runtime = _node_runtime(config)

    def refresh():
        spec = model_spec(folder_paths, config, *model.selection, report=False)
        return replace(spec, memory_policy=model.memory_policy)

    return payload, runtime, refresh, throw_exception_if_processing_interrupted


def _image_inputs():
    return io.Autogrow.Input("images", io.Autogrow.TemplateNames(
        io.Image.Input("image"), names=list(IMAGE_NAMES), min=0), optional=True,
        tooltip="Send all connected images together in input and batch order.")


class BasaltMessages(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="BasaltMessages", display_name="Basalt Messages", category="Basalt",
            inputs=[
                io.Combo.Input("role", options=["user", "assistant", "system"], default="user"),
                io.String.Input("content", multiline=True, default=""),
                MessagesIO.Input("messages", optional=True),
                _image_inputs(),
            ],
            outputs=[MessagesIO.Output(display_name="messages")],
            accept_all_inputs=True,
        )

    @classmethod
    def execute(cls, role, content, messages=None, images=None, **extra):
        from comfy.model_management import throw_exception_if_processing_interrupted as interrupt

        if extra:
            raise BasaltError(ErrorCode.UNSUPPORTED, "Basalt Messages received an unsupported input.")
        history = validate_history(messages)
        encoded = encode_images(images, interrupt, retained=history_images(history))
        return io.NodeOutput(append_message(history, role, content, encoded))


class BasaltGenerate(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="BasaltGenerate", display_name="Basalt Generate", category="Basalt",
            inputs=[
                *_generation_inputs(),
                _image_inputs(),
                MessagesIO.Input("messages", optional=True),
            ],
            outputs=[io.String.Output(display_name="text"), io.String.Output(display_name="reasoning"),
                     MessagesIO.Output(display_name="messages")],
            accept_all_inputs=True,
        )

    @classmethod
    def execute(cls, model, system_prompt, prompt, max_tokens, sampling_mode, seed, images=None, messages=None, **extra):
        payload, runtime, refresh, interrupt = _generation_setup(
            model, system_prompt, prompt, max_tokens, sampling_mode, seed, extra, "Basalt Generate")
        history = validate_history(messages)
        encoded = encode_images(images, interrupt, retained=history_images(history))
        history = payload["messages"] = compose(history, system_prompt, prompt, encoded)

        def publish(answer):
            text, reasoning, limited = answer
            if limited:
                _LOG.warning("Basalt reached the output or context token limit.")
            return io.NodeOutput(text, reasoning, validate_history((*history, Message("assistant", text))))

        return runtime.generate(model, payload, refresh=refresh, interrupt=interrupt,
                                memory_policy=model.memory_policy, publish=publish)


class BasaltBatchGenerate(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="BasaltBatchGenerate", display_name="Basalt Batch Generate", category="Basalt",
            inputs=[*_generation_inputs(), io.Image.Input("images", tooltip="Generate independently for each frame."),
                    MessagesIO.Input("messages", optional=True)],
            outputs=[
                io.String.Output(display_name="text", is_output_list=True),
                io.String.Output(display_name="reasoning", is_output_list=True),
                MessagesIO.Output(display_name="messages", is_output_list=True),
            ],
            accept_all_inputs=True,
        )

    @classmethod
    def execute(cls, model, system_prompt, prompt, max_tokens, sampling_mode, seed, images, messages=None, **extra):
        payload, runtime, refresh, interrupt = _generation_setup(
            model, system_prompt, prompt, max_tokens, sampling_mode, seed, extra, "Basalt Batch Generate")
        history = compose(messages, system_prompt, prompt, new_user=True)
        encoded = encode_batch(images, interrupt, retained=history_images(history))
        payload["messages"] = history

        def publish(answers):
            text, reasoning, histories = [], [], []
            for image, (reply, thought, limited) in zip(encoded, answers, strict=True):
                if limited:
                    _LOG.warning("Basalt reached the output or context token limit.")
                text.append(reply)
                reasoning.append(thought)
                sent = with_images(history, (image,))
                histories.append(validate_history((*sent, Message("assistant", reply))))
            return io.NodeOutput(text, reasoning, histories)

        return runtime.generate_batch(model, payload, refresh=refresh, interrupt=interrupt, images=encoded,
                                      memory_policy=model.memory_policy, publish=publish)


class BasaltMemoryControl(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        template = io.MatchType.Template("value", _CONTROL_TYPES)
        return io.Schema(
            node_id="BasaltMemoryControl", display_name="Basalt Memory Control", category="Basalt",
            is_input_list=True, not_idempotent=True,
            inputs=[
                io.MatchType.Input("value", template, extra_dict={"forceInput": True}),
                io.Combo.Input("operation", options=list(_MEMORY_OPERATIONS)),
            ],
            outputs=[io.MatchType.Output(template, id="value", is_output_list=True)],
        )

    @classmethod
    def validate_inputs(cls, input_types):
        from comfy_execution.validation import validate_node_input

        types, = input_types
        source = types.get("value")
        if source is None:
            return "Connect a STRING, IMAGE or BASALT_MESSAGES link to Basalt Memory Control."
        if not any(validate_node_input(source, kind.io_type) for kind in _CONTROL_TYPES):
            return "Basalt Memory Control accepts STRING, IMAGE or BASALT_MESSAGES."
        return True

    @classmethod
    def fingerprint_inputs(cls, **inputs):
        return float("nan")

    @classmethod
    def execute(cls, value, operation):
        import torch
        from comfy.model_management import throw_exception_if_processing_interrupted as interrupt

        if (not isinstance(operation, list) or len(operation) != 1 or type(operation[0]) is not str
                or operation[0] not in _MEMORY_OPERATIONS):
            raise BasaltError(ErrorCode.CONFIG, "Select one Basalt memory operation (Sleep, Unload or Shutdown).")
        if not isinstance(value, list) or not value:
            raise BasaltError(ErrorCode.CONFIG, "Connect a nonempty list to Basalt Memory Control.")
        kind = None
        for item in value:
            interrupt()
            if type(item) is str:
                current = io.String
            elif isinstance(item, torch.Tensor):
                validate_image_batch(item)
                current = io.Image
            elif type(item) is tuple:
                validate_history(item)
                current = MessagesIO
            else:
                raise BasaltError(ErrorCode.CONFIG, "Basalt Memory Control accepts STRING, IMAGE or BASALT_MESSAGES.")
            if kind is not None and current is not kind:
                raise BasaltError(ErrorCode.CONFIG, "Basalt Memory Control requires one type across the whole list.")
            kind = current
        runtime = _node_runtime(load_server_config())
        runtime.memory_control(_MEMORY_OPERATIONS[operation[0]], interrupt=interrupt)
        interrupt()
        return io.NodeOutput(value)


def _validate_prompt_types(data):
    """Leave malformed literals for standard validation, before its int/float/str coercion."""
    graph = data.get("prompt") if isinstance(data, dict) else None
    if not isinstance(graph, dict):
        return data
    for node in graph.values():
        if not isinstance(node, dict) or not isinstance(node.get("inputs"), dict):
            continue
        inputs = node["inputs"]
        node_type = node.get("class_type")
        if node_type == "BasaltModelLoader":
            types = {"context_length": (int,), "vision": (str,), "memory_policy": (str,)}
        elif node_type == "BasaltMemoryControl":
            types = {"operation": (str,)}
        elif node_type in ("BasaltGenerate", "BasaltBatchGenerate", "BasaltMessages"):
            types = ({"role": (str,), "content": (str,)} if node_type == "BasaltMessages" else
                     {"seed": (int,), "max_tokens": (int,), "prompt": (str,), "system_prompt": (str,)})
            if "messages" in inputs and not isinstance(inputs["messages"], list):
                inputs["messages"] = []
            if node_type != "BasaltBatchGenerate":
                # Autogrow groups are built by ComfyUI from typed, flat input links.
                if "images" in inputs:
                    del inputs["images"]
                    inputs["invalid_basalt_image_input"] = True
                for name in IMAGE_NAMES:
                    key = "images." + name
                    if key in inputs and not isinstance(inputs[key], list):
                        inputs[key] = []
            elif "images" in inputs and not isinstance(inputs["images"], list):
                inputs["images"] = []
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

        from .integration.memory import record_startup_contexts

        register_folders(folder_paths)
        try:
            if load_server_config().mode is Mode.MANAGED:
                record_startup_contexts(Path(__file__).resolve().parents[1], folder_paths.get_folder_paths("custom_nodes"))
        except BasaltError:
            # Configuration errors are reported through the normal nodes on execution.
            _LOG.debug("Skipped Managed startup context observation.")
        server = getattr(PromptServer, "instance", None)
        if server is not None:
            if _validate_prompt_types not in server.on_prompt_handlers:
                server.add_on_prompt_handler(_validate_prompt_types)

    async def get_node_list(self):
        return [BasaltModelLoader, BasaltGenerate, BasaltBatchGenerate, BasaltMessages, BasaltMemoryControl]
