# 人物回忆视频生成 Skill

把人物阶段照片与精确到年月日的事件，编排成人物资产、逐秒分镜、短视频、旁白、日期字幕和完整MP4。支持真人与Q版两条视觉路线，使用可恢复账本限制费用和重复提交。

当前为 **0.1.0 可运行试用版**：离线演示能够完整产出视频；真实模型适配器经过模拟接口测试，尚未用真实账号验证人物保真与费用。真实输出默认停在 `REVIEW_REQUIRED`，人工确认本人身份与事实后才记为 `DELIVERED`。没有“一次模型调用必然高保真”的承诺。

## 已实现的流程

1. 检查日期、生日、人物阶段、单人照片与素材引用。
2. 生成或读取旁白，测量实际音频时长。
3. 用通用视觉模型分析每阶段原图，再通过参考图生图建立阶段人像。
4. 按实际旁白生成结构化导演工程，校验事件覆盖、模型时长和逐秒动作。
5. 生成人物锚图约束的关键帧，再调用首帧生视频；每个镜头不超过30秒。
6. 比较原图、阶段锚图、前一镜头与候选帧；失败时在候选额度内尝试新候选。
7. FFmpeg按帧剪辑，加入旁白、日期、字幕、可选背景音乐和本地音效，检查总帧数、尺寸和解码。
8. 交付MP4、SRT、ASS、混音、提示词、导演工程、时间线、检查证据和费用预占账本。

逐秒动作与运镜会合并进实际视频请求；超出账号提示词长度限制时停止，不静默截断。参考图生图默认使用高画质及 `input_fidelity=high`，不支持该参数的兼容端点需显式设为 `null`。

生成视频使用语义运镜；字幕与剪切按帧执行。`sound`字段是导演声音意图，本地 `sound_cues` 才是实际音效素材；不会把尚未生成的音效当作已完成。

## 安装与离线演示

运行环境：Linux或macOS、Python 3.11+、FFmpeg/FFprobe（需libx264、libass）、中文字体如Noto Sans CJK SC。Windows原生文件锁暂不支持，可使用WSL。

```bash
pip install -e .
biography-video demo --style realistic --out /tmp/biography-realistic
biography-video demo --style chibi --out /tmp/biography-chibi
```

演示会创建几何合成人物、三个年龄阶段、提示音和带日期字幕的MP4。**它不使用真实人脸，也不生成真实旁白；`DEMO_ONLY`不能转为正式交付。** 结果入口是输出目录的 `result.json`；`path`字段指向实际视频。

作为Agent skill使用时，加载仓库中的 [SKILL.md](skills/biography-video/SKILL.md)。skill目录可以安装到Agent支持的skills目录，CLI需先按上述方式安装。这个仓库没有强制联网安装其他导演skill。

## 接入真实素材与模型

先收集人物各阶段照片、写完整生平与关键转折，再决定哪些事件入片。照片拍摄日期与事件日期分开记录。网页体验项目也可作为制作入口，无需把不存在的API能力标成已验证：

```bash
biography-video schema dossier
biography-video prepare ./input/dossier.json --report ./input/preproduction.json
biography-video schema studio-export
biography-video inspect-export ./input/shot-export.json --report ./input/shot-check.json
biography-video schema edit-timeline
biography-video edit ./input/timeline.json --out ./outputs/browser-film
```

`dossier`保留年、月、日三种精度与来源，检查阶段照片和原图裁剪；`studio-export`绑定实际提交提示词、参考图、页面观察及导出媒体。`edit`使用已导出视频和实测旁白合成完整影片，默认去掉生成音轨，可逐段选择保留环境声。输出目录须为空，结果保留`REVIEW_REQUIRED`。检查只能证明本地证据完整与媒体可读，不能认证提供者来源、人物相似度或艺术质量。操作规程见[网页制作与前期资料](skills/biography-video/references/browser-production.md)。

以下`run`与`resume`是独立的API执行路径，仍使用日级Project格式；不要将年份未知的日期补成1月1日，也不要为公共人物传记虚填本人授权。

用 [project.json](examples/project.json) 和 [settings.json](examples/settings.json) 建立项目。照片路径相对于项目JSON文件；照片须先裁剪到已确认的单个人物。人物阶段的 `date` 是开始日期，下一阶段日期是其结束边界；事件不能引用其他年龄阶段。

默认适配组合如下，模型名称只是可配置初始值，不代表当前账号一定可用：

| 能力 | 接口 | 默认模型 |
| --- | --- | --- |
| 通用规划、图像分析和辅助质检 | OpenAI兼容 `/chat/completions`，JSON输出及图片输入 | `gpt-4.1` |
| 参考图生图 | OpenAI兼容 `/images/edits`，multipart `image[]` | `gpt-image-1` |
| 旁白 | OpenAI兼容 `/audio/speech`，WAV | `gpt-4o-mini-tts` |
| 首帧生视频 | Runway `/image_to_video`、`/tasks/{id}` | `gen4_turbo` |

视频接口目前只实现首帧模式。身份图先进入关键帧生成，关键帧再作为视频首帧；**没有把首帧输入冒充视频模型的多图身份参考能力**。需要别的供应商时，以现有适配器接口新增实现，并补齐契约测试。

真实调用前需完成以下配置：

- 在运行进程的环境变量中配置 `OPENAI_API_KEY` 与 `RUNWAY_API_KEY`；不把密钥写进JSON或Git。CLI不自动读取`.env`。
- 项目中确认 `consent_confirmed`，逐阶段确认 `single_subject_confirmed`。缺少年龄原照而需要推演时明确标记 `age_inference` 并允许该模式。
- 核对账号的模型、输入参考图数量、时长、尺寸、真人和儿童素材支持；填入 `capabilities.verified_at`、`evidence_id`，确认后才设置 `verified=true`。
- 填写实际可接受的单请求费用上界与项目 `budget_usd`。价格表是预算配置，不是提供商发票；若填低于真实收费的上界，程序无法保证实际账单不超预算。

```bash
biography-video validate ./project.json --settings ./settings.json
biography-video estimate ./project.json --settings ./settings.json
biography-video run ./project.json --settings ./settings.json --out ./outputs/family --allow-paid
biography-video resume ./project.json --settings ./settings.json --out ./outputs/family --allow-paid
biography-video status --out ./outputs/family
```

需要人工调整分镜时，把输出的 `storyboard.json` 复制到项目目录，编辑后通过项目 `storyboard_file` 指定；仍须通过逐秒覆盖、时长、事件和提示词长度检查。

`run`和`resume`使用相同恢复机制。已完成且内容一致的模型任务复用；音乐或字幕字体变化不重生人物。改变原始照片内容会使相关缓存失效，即使文件名、大小、修改时间没有改变。

真实接口输出需要检查 `result.json`、成片与 `qc-evidence.json`。人工完整观看并确认人物、日期、旁白和观感后记录审核：

```bash
biography-video approve --out ./outputs/family --reviewer "实际审核人" \
  --note "已观看完整视频并核对人物与事件" --confirm-identity-and-facts
```

此命令只记录实际完成的人工审核，不会自动认证人物身份；成片和质检文件被改动时拒绝复用旧审核。

## 旁白、配乐和音效

`narration_audio`可按事件ID指定已录制旁白，优先于TTS。`pronunciations`提供人名与日期读法映射；显示字幕保留原叙事文本。字幕按实测句长分配时段，目前未集成强制词级对齐，不能宣称逐字声学精确。

```json
{
  "music": "audio/music.wav",
  "narration_audio": {"leaving_home": "audio/narration.wav"},
  "pronunciations": {"2002年7月1日": "二零零二年七月一日"},
  "sound_cues": [
    {"event_id": "leaving_home", "file": "audio/station.wav",
     "offset_seconds": 0, "duration_seconds": 4, "gain_db": -18}
  ]
}
```

音效必须落在对应事件区间内。配乐对旁白做侧链压低；混音用单遍响度归一化，目标为-16 LUFS、-1 dBTP，不等同于已通过平台音频标准认证。模型原生音轨默认不混入，避免重复台词和随机音乐。

## 费用与恢复边界

SQLite事务同时记录任务与预算预占。没有把提交成功当作生成成功：视频任务依次经历 `RESERVED → SUBMITTING → PENDING → SUCCEEDED`；失败或不确定分别保留 `FAILED`、`UNKNOWN`。

- 提交超时或5xx时不自动重发收费请求。进程在提交中崩溃，恢复时标为UNKNOWN。
- 视频返回任务ID后，查询失败、轮询到限或下载失败仍保留同一ID。再次resume只查询原任务。
- 若从提供商控制台核实UNKNOWN请求已创建视频任务，可显式绑定已有ID；不允许用该命令恢复图像或语音请求。
- 同步图像、TTS或通用模型请求状态未知时，首版停止自动处理。需要核对服务端记录，不能因为本地没有文件就宣称未收费。
- 预占费用保守保留，失败也不假定退款；未实现自动发票对账、跨进程任务队列或自动取消退款。

```bash
biography-video reconcile --out ./outputs/family --fingerprint "status中的完整请求指纹" \
  --remote-id "已核实的任务ID" --confirmed-existing-video-task
```

## 验证

```bash
python -m unittest discover -s tests -v
python scripts/check_demo.py --out /tmp/biography-integration
```

单元测试覆盖日期、阶段、逐秒分镜、预算事务、缓存、未知提交、恢复与真实接口请求格式；CI另外验证双风格成片、混音、读法替换与恢复不重复生成。设置 `BIOGRAPHY_TEST_TMP` 可指定测试临时目录。

[架构与限制](docs/architecture.md)说明接口边界、证据和未实现项目；[来源说明](docs/sources.md)记录方法参考。代码为独立实现，没有复制研究模型权重或外部导演skill正文。
