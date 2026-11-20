from __future__ import annotations

import copy
import json
from pathlib import Path

from PIL import Image

from .util import AgentError, digest, read_json, write_json


def ancestor_graph(graph: dict, target: str) -> dict:
    selected = set()

    def visit(node_id):
        if node_id in selected:
            return
        if node_id not in graph:
            raise AgentError(f"工作流缺少节点 {node_id}")
        selected.add(node_id)
        for value in graph[node_id]["inputs"].values():
            if isinstance(value, list) and len(value) == 2 and isinstance(value[0], str) and isinstance(value[1], int) and value[0] in graph:
                visit(value[0])
    visit(target)
    return {k: copy.deepcopy(v) for k, v in graph.items() if k in selected}


class Workflow:
    def __init__(self, manifest_path: Path):
        self.path = manifest_path
        self.manifest = read_json(manifest_path)
        api_path = manifest_path.parent / self.manifest["api_workflow"]
        self.graph = read_json(api_path)
        if not isinstance(self.graph, dict) or not self.graph or "nodes" in self.graph:
            raise AgentError("需要 ComfyUI API 执行图，不能直接提交编辑器 JSON")
        self.target = str(self.manifest["output_node"])
        self.hash = digest([self.manifest, self.graph])
        self.enums = {}
        for semantic, bindings in self.manifest["bindings"].items():
            for binding in bindings:
                node = self.graph.get(binding["node_id"])
                if not node or node.get("class_type") != binding["class_type"] or binding["input_name"] not in node.get("inputs", {}):
                    raise AgentError(f"工作流映射失效：{semantic}")
        ancestor_graph(self.graph, self.target)

    def build(self, values: dict) -> dict:
        graph = copy.deepcopy(self.graph)
        for semantic, consumer in self.manifest.get("optional_media", {}).items():
            if semantic not in values:
                graph[consumer["node_id"]]["inputs"].pop(consumer["input_name"], None)
                for other in self.manifest.get("optional_media_also", {}).get(semantic, []):
                    graph[other["node_id"]]["inputs"].pop(other["input_name"], None)
        for semantic, value in values.items():
            if semantic not in self.manifest["bindings"]:
                raise AgentError(f"工作流未登记参数 {semantic}")
            for binding in self.manifest["bindings"][semantic]:
                mapped = value
                options = self.enums.get((binding["node_id"], binding["input_name"]))
                uploaded_file = (binding["class_type"], binding["input_name"]) in {("LoadImage", "image"), ("LoadVideo", "file")}
                if options and mapped not in options and not uploaded_file:
                    matches = [option for option in options if semantic == "aspect_ratio" and isinstance(option, str) and option.split(" ", 1)[0] == str(value)]
                    if len(matches) != 1:
                        raise AgentError(f"节点不支持 {semantic}={value}")
                    mapped = matches[0]
                graph[binding["node_id"]]["inputs"][binding["input_name"]] = mapped
        return ancestor_graph(graph, self.target)

    def require_media_slots(self, prefix, count, *, numbered=True):
        from .diagnostics import fail
        reachable = ancestor_graph(self.graph, self.target)
        occupied = set()
        for index in range(1, count + 1):
            semantic = f"{prefix}_{index}" if numbered else prefix
            bindings = self.manifest["bindings"].get(semantic, [])
            slots = {(b["node_id"], b["input_name"]) for b in bindings}
            if not bindings or occupied.intersection(slots) or any(b["node_id"] not in reachable for b in bindings):
                fail("workflow_media_slot", "工作流缺少实际媒体输入或复用了输入槽", category="execution_mapping", objects=[semantic])
            occupied.update(slots)
            consumer = self.manifest.get("optional_media", {}).get(semantic)
            if consumer:
                name = consumer["input_name"]
                node = reachable.get(consumer["node_id"], {})
                link = node.get("inputs", {}).get(name)
                expected = f"ref_images.ref_image_{index}" if prefix == "reference" else f"ref_videos.ref_video_{index}"
                if node.get("class_type") == "MiniMaxH3ReferenceToVideo":
                    if name != expected or not isinstance(link, list) or not all(b["node_id"] in ancestor_graph(self.graph, link[0]) for b in bindings):
                        fail("workflow_reference_order", "Ref2VA 实际参考编号与登记顺序不符", category="execution_mapping", objects=[semantic])
            else:
                input_name = {"source_video": "video", "first_frame": "first_frame", "last_frame": "last_frame"}.get(prefix)
                if input_name and not any(isinstance(n["inputs"].get(input_name), list) and all(b["node_id"] in ancestor_graph(self.graph, n["inputs"][input_name][0]) for b in bindings) for n in reachable.values()):
                    fail("workflow_media_disconnected", "媒体输入没有进入所需工作流能力", category="execution_mapping", objects=[semantic])

    def require(self, capability):
        declared = self.manifest.get("capabilities", [])
        reachable=ancestor_graph(self.graph,self.target)
        kinds = {n["class_type"] for n in reachable.values()}
        def bound_enters(semantic,class_types,input_names):
            bindings=self.manifest["bindings"].get(semantic,[])
            if not bindings:return False
            for node in reachable.values():
                if node["class_type"] not in class_types:continue
                for name,link in node["inputs"].items():
                    if not input_names(name) or not isinstance(link,list) or len(link)!=2 or link[0] not in reachable:continue
                    upstream=ancestor_graph(self.graph,link[0])
                    if all(b["node_id"] in upstream for b in bindings):return True
            return False
        if capability == "reference_image":
            consumer = self.manifest.get("optional_media", {}).get("reference_1", {})
            encoder_id = consumer.get("node_id")
            encoder = reachable.get(encoder_id, {})
            link = encoder.get("inputs", {}).get(consumer.get("input_name"))
            bindings = self.manifest["bindings"].get("reference_1", [])
            valid = (encoder.get("class_type") in {"TextEncodeQwenImageEdit", "TextEncodeQwenImageEditPlus"}
                     and isinstance(link, list) and bool(bindings)
                     and all(b["node_id"] in ancestor_graph(self.graph, link[0]) for b in bindings))
            # A Qwen encoder connected only to negative conditioning does not
            # prove that the image accompanies the actual edit instruction.
            valid = valid and any(encoder_id in ancestor_graph(self.graph, n["inputs"]["positive"][0])
                                      for n in reachable.values() if isinstance(n["inputs"].get("positive"), list))
            valid = valid and any(b["node_id"] == encoder_id and b["input_name"] == "prompt" for b in self.manifest["bindings"].get("prompt", []))
            model_names = " ".join(str(n["inputs"].get("unet_name","")) for n in reachable.values()).lower()
            valid = valid and "qwen" in model_names and "edit" in model_names
            valid=valid and bound_enters("reference_1",{"TextEncodeQwenImageEdit","TextEncodeQwenImageEditPlus"},lambda name:name.startswith("image"))
        elif capability == "ref2va":
            valid = "MiniMaxH3ReferenceToVideo" in kinds and any("ref2va" in str(n["inputs"].get("unet_name","")).lower() for n in reachable.values())
            valid=valid and bound_enters("reference_1",{"MiniMaxH3ReferenceToVideo"},lambda name:name.startswith("ref_images."))
            if any("fl2v" in str(n["inputs"].get("lora_name","")).lower() for n in reachable.values()):
                raise AgentError("Ref2VA 不能使用 FL2VA 的 Turbo LoRA，请使用独立匹配工作流")
        elif capability == "video_upscale":
            valid = "SeedVR2Conditioning" in kinds and "CreateVideo" in kinds
            valid = valid and any("seedvr2" in str(n["inputs"].get("unet_name", "")).lower() for n in reachable.values())
            valid = valid and bound_enters("source_video", {"GetVideoComponents"}, lambda name: name == "video")
            valid = valid and all(name in self.manifest["bindings"] for name in ("multiplier", "seed", "split_latent"))
            # Output must carry the soundtrack and frame rate of the same source.
            valid = valid and any(
                n["class_type"] == "CreateVideo"
                and isinstance(n["inputs"].get("audio"), list)
                and n["inputs"].get("fps") == [n["inputs"]["audio"][0], 2]
                and n["inputs"]["audio"][1] == 1
                and reachable.get(n["inputs"]["audio"][0], {}).get("class_type") == "GetVideoComponents"
                for n in reachable.values()
            )
        else:
            valid = capability == "first_last" and "last_frame" in self.manifest["bindings"] and "MiniMaxH3ImageToVideo" in kinds
            valid=valid and bound_enters("last_frame",{"MiniMaxH3ImageToVideo"},lambda name:name=="last_frame") and bound_enters("first_frame",{"MiniMaxH3ImageToVideo"},lambda name:name=="first_frame")
        if capability not in declared or not valid:
            if capability == "video_upscale":
                raise AgentError(f"{self.path.name} 未证明支持 SeedVR2 视频放大；需登记视频输入、倍数、种子、分块及原声/帧率连接")
            raise AgentError(f"{self.path.name} 未证明支持 {capability}；普通文生图不能通过上传图片成为参考生成",code="workflow_capability",category="execution_mapping",objects=[self.path.name],actions=["configure_verified_workflow"])

    def require_reference_count(self, count):
        self.require("reference_image")
        if not 1 <= count <= 3:
            raise AgentError("Qwen 参考编辑必须输入 1–3 张图片，不能丢弃超出容量的参考")
        reachable = ancestor_graph(self.graph, self.target)
        occupied = set()
        encoder = None
        for index in range(1, count + 1):
            semantic = f"reference_{index}"
            bindings = self.manifest["bindings"].get(semantic, [])
            consumer = self.manifest.get("optional_media", {}).get(semantic, {})
            node = reachable.get(consumer.get("node_id"), {})
            expected = f"image{index}" if node.get("class_type") == "TextEncodeQwenImageEditPlus" else "image"
            link = node.get("inputs", {}).get(expected)
            slots = {(b["node_id"], b["input_name"]) for b in bindings}
            if occupied.intersection(slots) or (encoder is not None and encoder != consumer.get("node_id")):
                raise AgentError(f"参考编号 {index} 复用了其他图片输入或进入不同编码器，不能保证图片顺序")
            occupied.update(slots)
            encoder = consumer.get("node_id")
            if (not bindings or consumer.get("input_name") != expected or not isinstance(link, list)
                    or any(b["node_id"] not in ancestor_graph(self.graph, link[0]) for b in bindings)
                    or node.get("class_type") not in {"TextEncodeQwenImageEdit", "TextEncodeQwenImageEditPlus"}
                    or not all(name in node.get("inputs", {}) for name in ("clip", "vae"))):
                raise AgentError(f"参考编号 {index} 未正确进入 Qwen {expected} 的视觉编码与 VAE 输入，请修复工作流映射")
            if index > 1 and node.get("class_type") != "TextEncodeQwenImageEditPlus":
                raise AgentError("当前 Qwen 节点不支持多图输入")
            for other in self.manifest.get("optional_media_also", {}).get(semantic, []):
                other_node = reachable.get(other.get("node_id"), {})
                if (other_node.get("class_type") != node["class_type"] or other.get("input_name") != expected
                        or other_node.get("inputs", {}).get(expected) != link):
                    raise AgentError(f"参考编号 {index} 的负向图片映射与正向不一致")


def extract_local_workflows(png: Path, destination: Path):
    """Use an expanded API prompt, never guess how to convert a nested UI graph."""
    with Image.open(png) as im:
        prompt = im.info.get("prompt")
    if not prompt:
        raise AgentError("PNG 中没有 prompt 元数据；请从 ComfyUI 导出 API 格式")
    graph = json.loads(prompt)
    expected = {"57:27": "CLIPTextEncode", "57:3": "KSampler", "146": "ResolutionSelector", "143:131": "MiniMaxH3ImageToVideo", "143:129": "RandomNoise", "143:133": "PrimitiveFloat", "9": "SaveImage", "141": "SaveVideo"}
    for node_id, class_type in expected.items():
        if graph.get(node_id, {}).get("class_type") != class_type:
            raise AgentError(f"此快照不匹配已核对工作流：{node_id}")
    destination.mkdir(parents=True, exist_ok=True)
    paths = [destination / name for name in ("local-image.api.json", "local-image.json", "local-video.api.json", "local-video.json")]
    if any(p.exists() for p in paths):
        raise AgentError("工作流登记文件已存在；另选输出目录，避免覆盖修改")
    def bind(node_id, name):
        return [{"node_id": node_id, "input_name": name, "class_type": graph[node_id]["class_type"]}]
    common = {"aspect_ratio": bind("146", "aspect_ratio"), "megapixels": bind("146", "megapixels")}
    if graph.get("57:13", {}).get("class_type") != "EmptySD3LatentImage":
        raise AgentError("图片尺寸节点与已核对快照不匹配")
    image_source = copy.deepcopy(graph)
    # The PNG snapshot has literal image dimensions; explicitly connect the
    # registered selector in the derived workflow to control both stages.
    image_source["57:13"]["inputs"]["width"] = ["146", 0]
    image_source["57:13"]["inputs"]["height"] = ["146", 1]
    image = ancestor_graph(image_source, "9")
    # Strip old image prompts from the imported reusable template.
    image["57:27"]["inputs"]["text"] = "待填写镜头提示词"
    image["9"]["inputs"]["filename_prefix"] = "manju/image"
    write_json(paths[0], image)
    write_json(paths[1], {"kind": "text_to_image", "api_workflow": paths[0].name, "output_node": "9", "output_kind": "image", "bindings": {**common, "prompt": bind("57:27", "text"), "seed": bind("57:3", "seed"), "prefix": bind("9", "filename_prefix")}})
    video = copy.deepcopy(graph)
    video["agent_first_frame"] = {"class_type": "LoadImage", "inputs": {"image": "待上传首帧.png"}}
    video["143:131"]["inputs"]["first_frame"] = ["agent_first_frame", 0]
    video["143:131"]["inputs"]["prompt"] = "待填写镜头动作"
    video["141"]["inputs"]["filename_prefix"] = "manju/video"
    video = ancestor_graph(video, "141")
    write_json(paths[2], video)
    write_json(paths[3], {"kind": "image_to_video", "api_workflow": paths[2].name, "output_node": "141", "output_kind": "video", "bindings": {**common, "prompt": bind("143:131", "prompt"), "seed": bind("143:129", "noise_seed"), "duration": bind("143:133", "value"), "prefix": bind("141", "filename_prefix"), "first_frame": [{"node_id": "agent_first_frame", "input_name": "image", "class_type": "LoadImage"}]}})
    return {"image_nodes": len(image), "video_nodes": len(video), "manifests": [str(paths[1]), str(paths[3])]}
