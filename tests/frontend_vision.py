"""Optional headless workflow round trip on the installed ComfyUI Frontend."""

import json

from .support import ROOT


def run_frontend(port, chromium):
    from playwright.sync_api import sync_playwright

    legacy = json.loads((ROOT / "examples/b-2-text-workflow.json").read_text())
    with sync_playwright() as browser_tools:
        browser = browser_tools.chromium.launch(executable_path=chromium, args=["--no-sandbox", "--disable-dev-shm-usage"])
        page = browser.new_page()
        page.goto(f"http://127.0.0.1:{port}/", wait_until="domcontentloaded")
        page.wait_for_function(
            "'BasaltGenerate' in (window.LiteGraph?.registered_node_types ?? {}) && window.comfyAPI?.app?.app?.graph",
            timeout=45000,
        )
        page.evaluate("""async (legacy) => {
            const { app } = await import('/scripts/app.js')
            const { LiteGraph } = window
            const check = (value, message) => { if (!value) throw Error(message) }
            const tick = () => new Promise(resolve => requestAnimationFrame(resolve))
            const node = (type) => app.graph.nodes.find(n => n.type === type)
            await app.loadGraphData(legacy)
            let generate = node('BasaltGenerate')
            const loader = node('BasaltModelLoader')
            check(generate && loader, 'Both legacy nodes should load')
            check(loader.widgets.find(w => w.name === 'vision')?.value === 'auto', 'Legacy Loader should use auto')
            check(generate.widgets.find(w => w.name === 'seed')?.value === 0, 'Legacy Seed should stay fixed at 0')
            const ports = () => generate.inputs.filter(slot => slot.name.startsWith('images.'))
            const serialized = async () => Object.values((await app.graphToPrompt()).output)
                .find(n => n.class_type === 'BasaltGenerate').inputs
            check(ports().length === 1 && ports()[0].name === 'images.image_1', 'First slot should start available')
            check(!(ports()[0].name in await serialized()), 'An unconnected slot should be omitted from API')
            const source = LiteGraph.createNode('B3CpuVisionFixture')
            app.graph.add(source)
            source.connect(0, generate, generate.findInputSlot('images.image_1'))
            await tick()
            check(ports().length === 2, 'Connecting the first image should grow the next slot')
            const source2 = LiteGraph.createNode('B3CpuVisionFixture')
            app.graph.add(source2)
            source2.widgets.find(w => w.name === 'fixture').value = 'blue'
            source2.connect(0, generate, generate.findInputSlot('images.image_2'))
            await tick()
            check(ports().length === 3, 'Two connected images should expose a third slot')
            let request = await serialized()
            check(request['images.image_1'][0] === String(source.id), 'First API link should keep its source')
            check(request['images.image_2'][0] === String(source2.id), 'Second API link should keep its source')
            const saved = JSON.parse(JSON.stringify(app.graph.serialize()))
            await app.loadGraphData(saved)
            await tick()
            generate = node('BasaltGenerate')
            request = await serialized()
            check(request['images.image_1'][0] === String(source.id), 'First link should survive reload')
            check(request['images.image_2'][0] === String(source2.id), 'Second link should survive reload')
            generate.disconnectInput(generate.findInputSlot('images.image_2'))
            await tick()
            check(ports().length === 2, 'Disconnecting the second image should shrink the slots')
            check(!('images.image_2' in await serialized()), 'Disconnected image should be omitted from API')

            const batch = LiteGraph.createNode('BasaltBatchGenerate')
            const sink = LiteGraph.createNode('B3CpuBatchSink')
            app.graph.add(batch)
            app.graph.add(sink)
            node('BasaltModelLoader').connect(0, batch, batch.findInputSlot('model'))
            app.graph.getNodeById(source.id).connect(0, batch, batch.findInputSlot('images'))
            check(batch.inputs.filter(slot => slot.type === 'IMAGE').map(slot => slot.name).join() === 'images',
                'Batch Generate should expose a single IMAGE input')
            check(batch.outputs.map(port => port.type).join() === 'STRING,STRING,BASALT_MESSAGES',
                'Batch output types should match text, reasoning and messages')
            check(batch.widgets.find(w => w.name === 'seed')?.value === 0, 'Batch Seed should start at zero')
            batch.outputs.forEach((_, index) => batch.connect(index, sink, index))
            const savedBatch = JSON.parse(JSON.stringify(app.graph.serialize()))
            await app.loadGraphData(savedBatch)
            await tick()
            const batchPrompt = Object.values((await app.graphToPrompt()).output)
                .find(n => n.class_type === 'BasaltBatchGenerate').inputs
            check(batchPrompt.images?.[0] === String(source.id), 'Batch IMAGE link should survive save and reload')
            check(batchPrompt.seed === 0, 'The serialized Batch Seed should stay fixed at zero')
        }""", legacy)
        conversation = json.loads((ROOT / "examples/b-3-conversation-workflow.json").read_text())
        page.evaluate("""async (workflow) => {
            const { app } = await import('/scripts/app.js')
            await app.loadGraphData(workflow)
            await app.loadGraphData(JSON.parse(JSON.stringify(app.graph.serialize())))
            const graph = (await app.graphToPrompt()).output
            if (graph["2"].class_type !== "BasaltMessages" ||
                JSON.stringify(graph["3"].inputs.messages) !== '["2",0]' ||
                JSON.stringify(graph["4"].inputs.messages) !== '["3",2]') {
                throw Error("Conversation sample should preserve both messages links after reload")
            }
        }""", conversation)
        batch_workflow = json.loads((ROOT / "examples/b-3-batch-workflow.json").read_text())
        page.evaluate("""async (workflow) => {
            const { app } = await import('/scripts/app.js')
            await app.loadGraphData(workflow)
            await app.loadGraphData(JSON.parse(JSON.stringify(app.graph.serialize())))
            const graph = (await app.graphToPrompt()).output
            if (graph["7"].class_type !== "BasaltBatchGenerate" ||
                graph["7"].inputs.seed !== 4294967295 ||
                JSON.stringify(graph["7"].inputs.images) !== '["6",0]' ||
                graph["4"].inputs.image !== "basalt-b3/green.png") {
                throw Error("Batch fixture must retain its saved images, seed, and typed links")
            }
        }""", batch_workflow)
        browser.close()
    print("Frontend legacy workflow, Autogrow and Batch ports, save/reload and API export passed")
