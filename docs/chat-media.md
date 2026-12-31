# 工作台图片、视频和文件

## 在对话中使用

把文件拖入对话区，点击回形针多选文件，或在输入框粘贴截图。发送前可移除附件。仅发送附件时，工作台会补上“请查看附件。”。文件侧栏的上传仍直接写入工作区。点击工作区文件旁的加号，或在预览器中点击“添加到消息”，可再次引用该文件，无需重复上传。

图片可点击缩放，视频由浏览器播放。用左右方向键切换媒体，按 Esc 退出。点击普通文件链接直接下载，图片和视频也可以用预览器下载或右键另存。预览取决于浏览器能否解码该格式。

## 让模型看图或生图

Chat Completions、Responses 和 Anthropic Messages 默认尝试传入 JPEG、PNG、WebP 和 GIF 图片。历史消息保存工作区路径，每次请求优先读取最近的图片，最多 6 张、单张 5 MiB、合计 12 MiB。文件被覆盖时，后续请求和历史预览都使用当前内容。缺失、超限或不支持的文件仅有路径。视频仅供预览，模型可以通过已授权的工具提取帧。

在模型设置的「部署能力 JSON」里可以添加下列字段。

- `{"vision": false}` 让纯文本模型只接收文件路径。未指定时，若模型明确拒绝图片输入，运行时会尝试改用文本和工具，并向工作台发出 `media_notice`。
- `{"image_generation": true}` 在支持该能力且启用了工具的 Responses 部署上开放原生生图。默认关闭，使用可能额外计费。兼容 Chat 接口直接返回的 `delta.images[].image_url.url` 图片数据和 Responses 返回的 `image_generation_call.result` 会写入工作区。每次运行最多保存 6 张，每张最多 5 MiB。
- 模型也可使用已授权的沙箱工具生成图表和插画。沙箱中的包、可用工具和网络权限不变。未开放工具且模型不能原生生图时，不会凭空生成文件。

请将产物保存到工作区的 `work/` 目录，并在回复中使用 Markdown。例如：

```markdown
![趋势图](work/charts/trend.png)
[查看视频](work/demo.mp4)
[下载数据](<work/销售 明细.csv>)
```

工作台只匹配当前会话文件清单。可使用 `/workspace/work/` 和 `sandbox:/mnt/data/` 前缀。外部 HTTP(S) 图片显示为可点击链接，不自动向远端请求资源。

## 接口与回退

1. 使用已有的 `POST /api/v1/agent/files/upload?session_id=...` 上传文件，读取返回的 `data.file_id`。
2. 调用 `POST /api/v1/agent/chat` 时，可在原有请求体中传入 `file_ids`，最多 24 个当前工作区文件 ID。无附件时可以省略。已提交的用户消息和历史记录通过可选的 `attached_files` 返回相对路径。
3. 使用认证请求访问 `GET /api/v1/agent/files/{file_id}/link?session_id=...`，取得 `data.ticket` 和 `data.expires_in`。通过 `GET /api/v1/agent/files/{file_id}/download?session_id=...&ticket=...` 下载或读取视频片段。凭证仅用于指定会话和文件，有效期 30 分钟。持有者在有效期内可以读取文件，请勿公开分享。
4. 回退时先恢复旧版前端，再恢复旧版后端。旧客户端可以继续使用原有上传和认证下载接口。旧版不显示附件缩略图，工作区文件仍在。没有新增环境变量、数据库迁移或默认端口变更。
