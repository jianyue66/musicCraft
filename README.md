# musicCraft

在浏览器里把中英文描述变成可试听、可下载的 MIDI 草稿。远程聊天模型生成结构化编曲计划和种子旋律，完整编曲和导出在本机 CPU 上完成。

## 启动

```bash
uv run --locked musiccraft
```

打开 <http://127.0.0.1:8000>。如果服务运行在远程服务器，可转发 8000 端口。端口冲突时可在启动命令末尾加 `--port 8080`。

在侧栏点击 **远程模型**，选择 DeepSeek、GLM 或 OpenAI，填写 API Key 并保存。页面会提供默认地址和模型 ID，也可以改成服务商提供的值。Base URL 可以是 API 根地址，也可以是完整的 `/chat/completions` 地址。模型和网关需支持 Chat Completions 的 JSON 模式。

配置即时生效，并保存到本地项目数据库。配置接口不会返回 API Key；数据库中仍保存密钥，请勿公开分享数据库文件。更换 API 格式或 Base URL 时，需要输入对应的密钥。

**上下文长度限制**默认是 128,000 字符，涵盖发送给模型的系统指令、最新乐谱、对话历史和本次输入，以序列化后的 `messages` 计算，不等于供应商的 token 上限。历史过长时按完整问答轮次从最早开始省略，本地记录仍保留；如果乐谱和本次输入本身就超出限制，页面会提示调高设置。

没有网页保存的配置时，仍可用 `uv run --locked --env-file .env musiccraft` 加载已有的 DeepSeek 环境变量：

- `DEEPSEEK_BASE_URL`：服务商的 API 根地址，比如 `https://your-provider.example/v1`。程序会追加 `/chat/completions`，也接受已经包含该路径的地址。
- `DEEPSEEK_API_KEY`：服务商的 API Key，只在服务端使用。`.env` 已加入 Git 忽略列表。
- `DEEPSEEK_MODEL`：服务商接受的模型 ID，默认 `deepseek-flash`；如果网关提供的是 `deepseek-chat` 等其他 ID，请填写实际值。
- `DEEPSEEK_TIMEOUT_SECONDS`：HTTP 超时配置，默认 20 秒。
- `DEEPSEEK_MAX_TOKENS`：模型单次最大输出 token 数，默认 8192，允许范围 256–131072。

音乐描述通过配置的 Chat Completions JSON 模式发送至远程服务，模型结果通过本地校验后才会进入编曲。未配置时仍可打开工作台和手动编辑 MIDI，发送创作请求时会提示配置。超时时返回 HTTP 504，接口报错或结果无效时返回 HTTP 502。

## 使用

启动后先新建一个 MIDI 项目。AI 音乐助手面板支持新建、切换和重命名会话。各会话独立保留聊天记录，共用项目的 MIDI 版本历史；已有聊天会自动归入项目的「默认会话」。按 Enter 发送，Shift + Enter 换行，例如：

```text
做一段 90 BPM、C 小调、4/4 拍、八小节的 Lo-fi，包含钢琴、贝斯、旋律和鼓。
保留和弦走向，把速度降到 82 BPM，去掉鼓，让旋律更稀疏。
恢复鼓组，但只在第二半段进入，并把钢琴改成更明亮的分解和弦。
```

每次消息都会把项目最新保存的 `MusicPlan`、`MusicScore` 和所选会话的历史发给远程模型。项目、会话、对话和 MIDI 版本保存到 SQLite，默认路径为 `~/.local/share/musiccraft/projects.sqlite3`，可以通过 `MUSICCRAFT_DB_PATH` 修改。

新项目首次生成时，模型返回受约束的结构化 `MusicPlan` 和 `seed_melody`。`seed_melody` 只描述核心音高轮廓、起点和时值，服务端会将它与和弦、贝斯、鼓和风格模板结合，展开为完整 `MusicScore`，再写入 MIDI。已有项目继续使用受约束的编辑操作：更新计划、修改音符、删除音符、插入音符或移调。服务端会校验结果后保存新版本。模型也可以返回一个反问；反问会保存到对话记录，用户直接在同一个输入框回答即可继续。

每个版本都可以单独查看、试听和下载。点击 **试听** 可用浏览器内置的合成音色播放；点击 **下载 .mid** 可把标准 Type 1 MIDI 导入 DAW 分轨编辑。MIDI 保存的是音符和演奏事件，实际音色由播放器或 DAW 决定。

编曲引擎支持 40–220 BPM、1–32 小节、大小调、3/4、4/4、6/8，以及流行、Lo-fi、爵士、摇滚、氛围和电影配乐模板。可用乐器包括钢琴、贝斯、弦乐合奏、鼓组、电钢琴、尼龙弦吉他、小提琴、大提琴、长笛和合成器 Pad。MusicPlan 暂不支持段落级指令。BPM 统一按四分音符计算。

打开已有版本后，在卷帘窗上方用 **当前轨道音色** 换乐器，原音符会保留；也可用 **新增轨道** 加一个空白声部，再双击网格添加音符。试听可直接听到改动，点击 **保存 MIDI 修改** 后可下载包含新音色的 MIDI 版本。也可以让 AI 助手换音色或添加带编曲的新轨道。

```text
自然语言 → MusicPlan → MusicScore ┬→ Mido 导出 .mid
                                  └→ Web Audio 试听
```

试听与导出使用同一份 `MusicScore` 音符数据。`GET /api/projects/:id` 返回会话列表；`POST /api/projects/:id/sessions` 创建会话，`GET` / `PUT /api/projects/:id/sessions/:session_id` 读取或重命名。`POST /api/projects/:id/messages` 接收 `text` 和可选的 `session_id`，未指定时使用默认会话。版本下载接口为 `GET /api/projects/:id/versions/:version/midi`。
