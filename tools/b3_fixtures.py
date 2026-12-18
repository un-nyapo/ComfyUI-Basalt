"""Generate synthetic images and standard ComfyUI graphs for B-3 acceptance."""

import argparse
from copy import deepcopy
import json
import struct
import zlib
from pathlib import Path


IMAGE_DIR = "basalt-b3"
FILES = ("red.png", "blue.png", "green.png", "wide.png", "strip.png")
VISUAL = "For each image in input order state the number, color, and shape of the objects. Do not count the background."


def png(width, height, pixel):
    def chunk(name, data):
        return struct.pack(">I", len(data)) + name + data + struct.pack(">I", zlib.crc32(name + data))

    rows = [b"\0" + bytes(channel for x in range(width) for channel in pixel(x, y)) for y in range(height)]
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"".join(rows))) + chunk(b"IEND", b"")


def pixel(shape, x, y):
    white = (255, 255, 255)
    if shape == "red":
        return (225, 25, 30) if 60 <= x < 196 and 60 <= y < 196 else white
    if shape == "blue":
        return (30, 70, 225) if any((x - center)**2 + (y - 128)**2 <= 43**2 for center in (66, 190)) else white
    if shape == "green":
        return (25, 148, 60) if any(87 <= y < 169 and abs(x-center)*2 <= y-87 for center in (46, 128, 210)) else white
    if shape == "wide":
        return (246, 194, 19) if 76 <= x < 308 and 90 <= y < 166 else white
    return pixel(("red", "blue", "green")[x // 256], x % 256, y)


def make_images(target):
    target.mkdir(parents=True)
    for filename, width in zip(FILES, (256, 256, 256, 384, 768), strict=True):
        shape = filename.removesuffix(".png")
        (target / filename).write_bytes(png(width, 256, lambda x, y: pixel(shape, x, y)))


class Graph:
    def __init__(self, directory, model, profile=None, vision="auto"):
        fields = {"model": model}
        if profile is not None:
            fields.update(profile=profile, context_length=0, kv_cache="auto", vision=vision)
        self.nodes = {}
        self.next_id = 1
        self.directory = directory
        self.model = self.add("BasaltModelLoader", **fields)

    def add(self, kind, **inputs):
        key = str(self.next_id)
        self.next_id += 1
        self.nodes[key] = {"class_type": kind, "inputs": inputs}
        return [key, 0]

    def load(self, name):
        return self.add("LoadImage", image=f"{IMAGE_DIR}/{name}.png")

    def batch(self):
        pair = self.add("ImageBatch", image1=self.load("red"), image2=self.load("blue"))
        return pair, self.add("ImageBatch", image1=pair, image2=self.load("green"))

    def generate(self, seed, prompt=VISUAL, *, system="", max_tokens=192, batch=None, **links):
        fields = dict(model=self.model, system_prompt=system, prompt=prompt, max_tokens=max_tokens,
                      sampling_mode="model_default", seed=seed) | links
        if batch is None:
            return self.add("BasaltGenerate", **fields)
        return self.add("BasaltBatchGenerate", **fields, images=batch)

    def message(self, role, content, **links):
        return self.add("BasaltMessages", role=role, content=content, **links)

    def save(self, target, case):
        for index, suffix in enumerate(("text", "reasoning")):
            self.add("SaveText", text=[target[0], index], filename_prefix=f"basalt-b3/{case}-{suffix}", format="txt")
        (self.directory / f"{case}.json").write_text(json.dumps(self.nodes, indent=2) + "\n")


def make_graphs(directory, model, profile, text_model, text_profile, external_id):
    def graph(*args, **kwargs):
        return Graph(directory, *args, **kwargs)

    text = graph(text_model, text_profile, "off")
    text.save(text.generate(11, "Give exactly one name of a planet."), "G01")

    def photo(case, name, seed, vision="auto", *, loader_profile=profile, limit=192):
        g = graph(model, loader_profile, vision)
        g.save(g.generate(seed, max_tokens=limit, **{"images.image_1": g.load(name)}), case)

    photo("G02", "red", 21)
    for mode, seed in (("auto", 31), ("off", 32), ("dynamic", 33)):
        g = graph(model, "default", mode)
        history = g.message("user", VISUAL, **{"images.image_1": g.load("blue")})
        g.save(g.generate(seed, "", messages=history), f"G03-{mode}")
    photo("G03-profile", "blue", 34, loader_profile=profile)
    photo("G04-off", "red", 41, "off")
    g = graph(model, profile)
    many = g.add("RepeatImageBatch", image=g.load("red"), amount=17)
    g.save(g.generate(42, **{"images.image_1": many}), "G04-limit")
    g = graph(model, profile)
    g.save(g.generate(51, **{"images.image_1": g.load("red"), "images.image_2": g.load("wide")}), "G05")
    g = graph(model, profile)
    pair = g.add("ImageBatch", image1=g.load("red"), image2=g.load("blue"))
    g.save(g.generate(61, **{"images.image_1": pair, "images.image_2": g.load("green")}), "G06")

    def batch(case, seed, *, limit=192, prompt=VISUAL, target_model=model, loader_profile=profile):
        g = graph(target_model, loader_profile)
        _, images = g.batch()
        g.save(g.generate(seed, prompt, max_tokens=limit, batch=images), case)

    batch("G07", 2**32 - 1)
    g = graph(model, profile)
    strip = g.load("strip")
    tiles = g.add("SplitImageToTileList", image=strip, tile_width=256, tile_height=256, overlap=0)
    g.save(g.generate(81, batch=tiles), "G08")
    g = graph(text_model, text_profile, "off")
    first = g.generate(91, "Reply with exactly MINT.", system="Use only the requested word.")
    g.save(g.generate(92, "Which word did I request? Reply only with that word.", messages=[first[0], 2]), "G09")
    g = graph(model, "default")
    first = g.generate(101, "What color is the shape?", **{"images.image_1": g.load("red")})
    g.save(g.generate(102, "How many shapes were in my first image?", messages=[first[0], 2]), "G10")
    g = graph(model, profile)
    system = g.message("system", "Report each requested color, shape and count.")
    user = g.message("user", "Example: two orange stars.", messages=system)
    history = g.message("assistant", "Two orange stars.", messages=user)
    _, images = g.batch()
    first = g.generate(111, batch=images, messages=history, system="Use one short sentence for this frame.")
    source_ids = set(g.nodes)
    g.save(first, "G11")
    for node_id in g.nodes.keys() - source_ids:
        del g.nodes[node_id]
    follow = g.generate(114, "What was the example, and how many shapes of what color were in my actual image?",
                        messages=[first[0], 2])
    # The follow-up graph exposes just the follow-up save nodes.
    g.save(follow, "G11-follow")
    reference = json.loads((directory / "G02.json").read_text(encoding="utf-8"))
    for variant in ("warm", "downstream", "seed", "image", "history"):
        sample = deepcopy(reference)
        for node in sample.values():
            if node["class_type"] == "SaveText":
                node["inputs"]["filename_prefix"] = f"basalt-b3/G12-{variant}-{node['inputs']['text'][1]}"
            elif node["class_type"] == "LoadImage" and variant == "image":
                node["inputs"]["image"] = f"{IMAGE_DIR}/blue.png"
            elif node["class_type"] == "BasaltGenerate":
                if variant == "seed":
                    node["inputs"]["seed"] = 121
                if variant == "history":
                    node["inputs"]["messages"] = ["90", 0]
        if variant == "history":
            sample["90"] = {"class_type": "BasaltMessages", "inputs": {"role": "system", "content": "Answer in French."}}
        (directory / f"G12-{variant}.json").write_text(json.dumps(sample, indent=2) + "\n")
    batch("G13", 131)
    photo("G14", "green", 141)
    batch("G15", 151, limit=1536, prompt="Describe the image carefully. Explain how you counted and recognized the shapes.")
    batch("G15-fixture", 154, target_model="sample", loader_profile=None)
    batch("G16", 161, target_model=external_id, loader_profile=None)
    photo("G17-ready", "red", 171)
    photo("G17-running", "blue", 172, limit=1536)
    photo("G18", "wide", 181)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New directory for API JSON files")
    parser.add_argument("--input-dir", type=Path, required=True, help="Trial ComfyUI input directory")
    parser.add_argument("--model", required=True, help="Managed Vision model selector in models/basalt")
    parser.add_argument("--profile", default="default")
    parser.add_argument("--text-model", help="Managed text model selector, defaults to --model")
    parser.add_argument("--text-profile", default="default")
    parser.add_argument("--external-id", default="sample")
    args = parser.parse_args()
    images = args.input_dir / IMAGE_DIR
    if args.output.exists() or images.exists():
        parser.error("use a fresh output directory and trial input directory")
    args.output.mkdir(parents=True)
    make_images(images)
    make_graphs(args.output, args.model, args.profile, args.text_model or args.model, args.text_profile, args.external_id)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
