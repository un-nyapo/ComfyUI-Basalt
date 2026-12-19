"""Synthetic nodes for the B-4A CPU experiment. No Basalt or GPU operations."""

from collections import Counter

import torch

from comfy_api.latest import ComfyExtension, io
from server import PromptServer

MESSAGES = io.Custom("BASALT_MESSAGES")
COUNTS = Counter()
VALUES = {}
STATE = {"resident": False}


class PolicyLoader(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="B4AProbeLoader",
            inputs=[io.Combo.Input("policy", options=["Auto", "Keep", "Sleep", "Unload"], optional=True)],
            outputs=[io.String.Output()],
        )

    @classmethod
    def execute(cls, policy="Auto"):
        COUNTS["loader"] += 1
        return io.NodeOutput(policy)

    @classmethod
    def fingerprint_inputs(cls, policy="Auto"):
        return "same-effective-load-plan"


class Generate(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="B4AProbeGenerate",
            inputs=[io.String.Input("policy", force_input=True), io.Int.Input("seed")],
            outputs=[
                io.String.Output(is_output_list=True), io.Image.Output(is_output_list=True),
                MESSAGES.Output(is_output_list=True),
            ],
        )

    @classmethod
    def execute(cls, policy, seed):
        COUNTS["generate"] += 1
        COUNTS["policy:" + policy] += 1
        STATE["resident"] = policy == "Keep"
        texts = [f"{seed}:first", f"{seed}:second", f"{seed}:third"]
        images = [torch.full((2, 2, 3, 3), 0.25), torch.full((1, 3, 2, 3), 0.75)]
        messages = [(("user", texts[0]),), (("user", texts[1]), ("assistant", texts[2]))]
        VALUES.update(STRING=texts, IMAGE=images, BASALT_MESSAGES=messages)
        return io.NodeOutput(texts, images, messages)


class ControlFixture:
    @classmethod
    def schema(cls, node_id, *, terminal=False):
        template = io.MatchType.Template("value", [io.String, io.Image, MESSAGES])
        return io.Schema(
            node_id=node_id, is_input_list=True, not_idempotent=True, is_output_node=terminal,
            inputs=[
                io.MatchType.Input("value", template),
                io.Combo.Input("operation", options=["No-op", "Sleep", "Unload", "Shutdown"]),
                io.Combo.Input("fingerprint", options=["always", "stable"]),
            ],
            outputs=[io.MatchType.Output(template, id="value", is_output_list=True)],
        )

    @classmethod
    def fingerprint_inputs(cls, value, operation, fingerprint):
        assert tuple(value) == (None,)  # linked value is absent during fingerprinting
        return float("nan") if fingerprint == ["always"] else "stable"

    @classmethod
    def execute(cls, value, operation, fingerprint):
        selected, = operation
        COUNTS["control:" + selected] += 1
        if selected != "No-op":
            STATE["resident"] = False
        return io.NodeOutput(value)


class Control(ControlFixture, io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return cls.schema("B4AProbeControl")


class TerminalControl(ControlFixture, io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return cls.schema("B4AProbeTerminalControl", terminal=True)


class Sink(io.ComfyNode):
    kind = io.String

    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="B4AProbeSink" + cls.kind.io_type, is_input_list=True, is_output_node=True,
            inputs=[cls.kind.Input("value", extra_dict={"forceInput": True}), io.String.Input("label")],
        )

    @classmethod
    def execute(cls, value, label):
        name, = label
        COUNTS["sink:" + name] += 1
        expected = VALUES[cls.kind.io_type]
        assert len(value) == len(expected) and all(a is b for a, b in zip(value, expected))
        if cls.kind is io.Image:
            assert [tuple(t.shape) for t in value] == [(2, 2, 3, 3), (1, 3, 2, 3)]
            assert [t[0, 0, 0, 0].item() for t in value] == [0.25, 0.75]
        return io.NodeOutput()


class ImageSink(Sink):
    kind = io.Image


class MessagesSink(Sink):
    kind = MESSAGES


class Independent(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id="B4AProbeIndependent", is_output_node=True, inputs=[io.Int.Input("seed")])

    @classmethod
    def execute(cls, seed):
        COUNTS["independent"] += 1
        return io.NodeOutput()


class Empty(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(node_id="B4AProbeEmpty", outputs=[io.String.Output(is_output_list=True)])

    @classmethod
    def execute(cls):
        return io.NodeOutput([])


class EmptySink(Sink):
    @classmethod
    def define_schema(cls):
        schema = super().define_schema()
        schema.node_id = "B4AProbeEmptySink"
        return schema

    @classmethod
    def execute(cls, value, label):
        assert value == []
        COUNTS["empty"] += 1
        return io.NodeOutput()


class ReviewSink(io.ComfyNode):
    @classmethod
    def define_schema(cls):
        return io.Schema(
            node_id="B4AProbeReviewSink", is_output_node=True, is_input_list=True,
            inputs=[io.String.Input("value", force_input=True), io.Int.Input("image_seed"),
                    io.Boolean.Input("needs_release", default=True, optional=True)],
        )

    @classmethod
    def execute(cls, value, image_seed, needs_release=(True,)):
        assert len(value) == 3 and all(text.startswith(("41:", "42:")) for text in value)
        if needs_release[0] and STATE["resident"]:
            COUNTS["review:blocked-image-work"] += 1
            raise RuntimeError("Synthetic image processing requires a free GPU")
        COUNTS["review:image-work"] += 1
        return io.NodeOutput()


class Fixture(ComfyExtension):
    async def get_node_list(self):
        return [PolicyLoader, Generate, Control, TerminalControl, Sink, ImageSink, MessagesSink, Independent,
                Empty, EmptySink, ReviewSink]


async def comfy_entrypoint():
    return Fixture()


@PromptServer.instance.routes.get("/b4a-probe-counts")
async def counts(request):
    from aiohttp import web

    return web.json_response(dict(COUNTS))


@PromptServer.instance.routes.get("/b4a-probe-state")
async def state(request):
    from aiohttp import web

    return web.json_response(STATE)
