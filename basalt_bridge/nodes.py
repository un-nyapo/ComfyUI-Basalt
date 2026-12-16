"""ComfyUI V3 presentation. Importing the package does not load ComfyUI."""

import folder_paths
from comfy_api.latest import ComfyExtension, io

from .config import load_server_config
from .integration.models import KV_FORMATS, MAX_CONTEXT, PROFILE_FOLDER, model_choices, model_spec, register_folders
from .types import BasaltError, Mode

BasaltModel = io.Custom("BASALT_MODEL")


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
            ])
        return io.Schema(
            node_id="BasaltModelLoader", display_name="Basalt Model Loader", category="Basalt",
            inputs=inputs, outputs=[BasaltModel.Output(display_name="model")],
        )

    @classmethod
    def execute(cls, model, profile="default", context_length=0, kv_cache="auto"):
        config = load_server_config()
        return io.NodeOutput(model_spec(folder_paths, config, model, profile, context_length, kv_cache))


class BasaltExtension(ComfyExtension):
    async def on_load(self):
        register_folders(folder_paths)

    async def get_node_list(self):
        return [BasaltModelLoader]
