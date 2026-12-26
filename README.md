# 漫剧 Agent · Manju Agent · v1.1

一个把中文剧本转成漫剧短片的 Windows 导演工作台。默认使用本地 ComfyUI 生成画面，也可选择阿里云百炼全云端制作。两种模式都在本机管理项目并使用 FFmpeg 合成导出。

## 可以做什么

- 从剧本提取人物、场景、台词和道具，校验分镜引用与镜头连续性。
- 固定角色身份和服装版本，为镜头绑定已经确认的参考图。
- 通过时间线查看分镜和素材，逐镜审片、采用结果或发起返工。
- 将模型调用、任务依赖和素材版本记录在 SQLite 中，支持恢复和局部重做。
- 支持漫画运镜，以及基于可用 ComfyUI 工作流的首帧、首尾帧和参考视频生成。

## 离线演示

需要 Windows、Python 3.11 或更高版本，以及可从 PATH 调用的 `ffmpeg` 和 `ffprobe`。在仓库根目录用 PowerShell 运行以下命令。

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m manju_agent init
.\.venv\Scripts\python.exe -m manju_agent demo
```

演示用测试画面和模拟音频生成约 6 秒的 MP4，附带字幕与时间线。命令会打印输出位置，演示全程可离线运行。

## 使用自己的剧本

1. 在初始化生成的 `.env` 中填写 `DASHSCOPE_API_KEY`。在 `config.json` 中配置 DashScope API 根地址、编剧模型、视觉模型、配音模型和音色。
2. 本地制作时，启动 ComfyUI，在 `config.json` 的 `comfyui` 下填写服务地址和 `models_path`。按选用的工作流安装对应节点和模型。 全云端制作可跳过这一步。
3. 双击 `启动漫剧.cmd`，导入 TXT、Markdown 或 DOCX，先生成分镜，再进行角色定妆与制作。 全云端制作请先在剧本页选择全云端模式、清晰度和兼容模型，关闭漫画运镜并保存项目，检查云端环境和费用后再开始。

`examples/story.txt` 提供演示剧本。生成分镜、视觉审查和配音会调用已配置的云端模型，费用按供应商规则计算。

如需在 ComfyUI 画布中使用配音节点，把 `comfy_nodes/manju_voice` 复制到 ComfyUI 的 `custom_nodes`，将 `bridge.example.json` 另存为 `bridge.json`，填入仓库和 Python 解释器的绝对路径，再重启 ComfyUI。

## v1.1 使用提示

- 暂停后停止派发后续任务，已提交的云端任务仍可能完成并产生费用。
- 在「项目 → 找回草稿」中打开切换项目或新建前保留的剧本。
- 编辑动作或台词后，按提示核对新版分镜。云端制作需重新检查环境和费用。
- 仓库包含默认模型规格和配置模板。密钥、本机配置、草稿和作品由用户在本地管理。

## 代码结构

| 路径 | 内容 |
| --- | --- |
| `manju_agent/` | 规划与校验、任务编排、供应商适配、本地工作台 |
| `manju_agent/web/` | 剧本、时间线、角色定妆与逐镜审片界面 |
| `workflows/` | ComfyUI 工作流及 API 参数映射 |
| `tests/` | 使用模拟供应商和临时工作区的回归测试 |

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests
```
