# 批量带货视频工作流

改一张脚本表，一次产出几十条不同的口播带货视频。

```
脚本表 + 人物 + 场景 → 排片 → 生成镜头 → 自动质检 → 人工挑片 → 批量合成 → 数据表
```

**为什么便宜**：先生成一个镜头库，再组合成片。默认 16 个镜头可以组合出 192 种，从中选 20 条，保证任意两条至少有 2 段不同。

## 安装

需要 Python 3.10+ 和 ffmpeg。

```bash
pip install -r requirements.txt
```

## 先免费预览

不调用 API，用人物静图占位，检查排版、节奏和组合。

```bash
python3 run.py all --mock --count 3
```

结果在 `runs/cemoy_v1_mock/final/`。

## 开通 HappyWan API

1. 用阿里云账号登录[百炼控制台](https://bailian.console.aliyun.com/)，地域选**华北2（北京）**，按提示开通服务并完成实名认证。
2. 进入"密钥管理 / API-Key"，点"创建 API Key"并复制。需要主账号或有权限的子账号。
3. 确认账户有余额，然后在自己的终端设置密钥：

```bash
export DASHSCOPE_API_KEY="你的密钥"
```

4. 免费检查密钥和地址：

```bash
python3 run.py ping
```

5. 付费试一条 3 秒 480P 短片（按 0.3 元/秒约 0.9 元，不计入预算上限）：

```bash
python3 run.py try
```

密钥和 `base_url` 必须属于同一地域。单价以控制台显示为准。

## 正式生产

1. 设置密钥（不要写进文件或提交）：HappyWan 用 `DASHSCOPE_API_KEY`，Seedance 和生图用 `ARK_API_KEY`。
2. `config/campaign.yaml`：填直播间、直播时间、条数、预算。
3. `config/personas.yaml`：放入授权声音样本；确认肖像和声音授权后，把 `cleared` 改为 `true`。
4. 依次运行：

| 命令 | 作用 |
|---|---|
| `python3 run.py assets` | 可选，付费（不计入预算上限）。补齐虚拟人物图和场景图 |
| `python3 run.py plan` | 免费。看排片表和预计费用 |
| `python3 run.py generate` | 付费。生成镜头 |
| `python3 run.py review` | 自动质检，生成挑片页面 `review.html` |
| `python3 run.py compose` | 批量合成成片 |
| `python3 run.py report` | 生成数据表，投放后填入曝光、点击、完播、成交 |

第一次请把 `takes` 设为 1、`count` 设为 1，确认效果再放量。
在 `assets` 之后新增场景图会改变镜头指纹，所以要在 `generate` 之前跑。

## 日常怎么改

| 想要 | 改哪里 |
|---|---|
| 新开头、新话术 | `scripts.csv` 加行，并调大该段的 `pool` |
| 换产品 | `scripts.csv`、`overlays.yaml`，并把 `campaign.yaml` 的 `name` 改成新名字 |
| 换人、多人 | `personas.yaml` 加人物，写进 `personas: [p1, v1]` |
| 新场景 | `scenes.yaml` |
| 某段换模型 | `provider_by_segment: {hook: seedance}` |
| 只改字幕、价格图、贴图 | 改完重跑 `compose`，不会重新生成镜头 |

`scripts.csv`：`|` 分句，`*重点*` 变黄放大；`spoken` 是给模型念的，数字写成汉字；
`overlay` 里 `mechanism` 是底部机制图，`cream@1` 是第 2 句时弹出面霜，`date` 是顶部直播时间。

## 怎么最省钱

- 默认 480P（0.3 元/秒），是 720P 的一半；只给开头手持产品那一段写 `resolution: 720P`。
- `takes: 1` 先抽一条，在 `review.html` 看过再补，不要一开始就抽 3 条。
- 虚构人物 `v2` 已备好（`assets/v2/`），不必重跑 `cast`。
- 先用 `--mock` 免费核对话术和排版，再付费。

试跑一条：`python3 run.py generate --config config/trial.yaml`，再依次 `review`、`compose`。

## 省钱和防错

- 提交前先占预算，超出就停；重跑只补没完成的镜头。
- 中断后继续查询原任务。提交结果不明的任务不会自动重交，需要去控制台核对。
- 禁用词、缺直播信息、未确认授权时，不允许正式生成。
- 成片固定带"AI生成"标识，发布时仍要在平台勾选 AI 声明。

## 自动质检的边界

自动检查画幅、时长、黑屏、卡住、有没有声音。填写 `qc.asr_model_dir` 并安装 `sherpa-onnx numpy pypinyin` 后，还会核对台词。
**强烈建议开启**：实测模型说完台词后会偶尔自己加话，开启后会自动剪掉。模型下载：
https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-2024-07-17.tar.bz2

脸像不像、口型、手指、背景人物变形需要人工在 `review.html` 里挑。

## 测试

```bash
python3 -m unittest
```
