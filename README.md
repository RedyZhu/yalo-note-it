# Yalo Note It

对 AI 说“亚楼记一下”，把当前 Codex 会话原样存到本地。

这是用户主动返回的收尾信号，不代表认可所有答案或问题已经解决。保留可见人机对话、工具调用及实际收到的工具结果，不生成摘要、项目笔记或知识分类。

## 当前状态

早期版本。Codex 归档优先调用本机 `codex app-server` 的 `thread/read`，原有 rollout 文件解析作为备用。运行代码只依赖 Python 3.11+ 标准库；主方案另需本机 Codex 可执行程序。

主方案通过标准输入／输出读取已保存会话，不启动或恢复 AI 回合，不调用模型生成，不使用桌面 `read_thread` 工具的 20,000 字符上限。已在 Windows、Codex `0.158.0-alpha.2.1` 上读取到单条 108,135 字符的命令输出。

API 不可用、存在未知记录类型或明确缺失输出时，自动尝试原文件方案，并报告切换原因。备用方案支持经过 ordinal 和字节边界验证的 `history_base` 分支；歧义或无法核验时停止，不按修改时间猜测。身份不符、截止点内容改变、附件缺失或写入失败不会通过切换来源掩盖。

脚本优先在 PATH 查找 Codex；Windows 还支持唯一的桌面安装路径。找不到或有多个候选时，可以设置 `YALO_CODEX_BIN` 为 Codex 可执行程序的绝对路径。排查时可在 `probe`、`check`、`archive` 后指定 `--source app-server`（仅主方案）或 `--source rollout`（仅备用）；默认是 `--source auto`。

## 安装

将本仓库的 `skills/yalo-note-it` 文件夹安装到个人 Codex Skill 目录。Windows PowerShell 示例：

```powershell
git clone https://github.com/RedyZhu/yalo-note-it.git
cd yalo-note-it
$skillHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE '.codex' }
$skillTarget = Join-Path $skillHome 'skills\yalo-note-it'
if (Test-Path -LiteralPath $skillTarget) { throw 'Skill 已存在，请先检查已有版本。' }
New-Item -ItemType Directory -Path (Split-Path -Parent $skillTarget) -Force | Out-Null
Copy-Item -LiteralPath '.\skills\yalo-note-it' -Destination $skillTarget -Recurse
```

安装只复制 Skill 文件，不初始化归档目录、不扫描或保存会话。需要让 Codex 加载新 Skill 后再使用；自然语言唤起依赖模型选择 Skill，并非宿主的确定性命令钩子。

### 浏览器扩展

浏览器扩展是独立产品，不随 Codex Skill 安装。Chrome 或 Edge 开启开发者模式后，使用“加载已解压的扩展程序”选择：

```text
browser-extension/yalo-note-it
```

需要生成 Chrome 安装包时，也只把这个目录作为扩展程序根目录。目录内直接包含 `manifest.json`，无需复制到 Skill。

## 使用

在 Codex 对话中发送：

```text
亚楼记一下
```

首次使用会要求输入一个明确的本地绝对路径。例如：

```text
D:\MyData
```

确认后在该路径下创建 `YaloNote` 文件夹并保存配置，因此示例的实际归档根目录是 `D:\MyData\YaloNote\`。本工具不提供默认路径。已经配置的旧名称 `yalo note` 或 `yalo-note` 继续使用，不会自动改名或移动。后续使用同一路径；失效时明确报错。更改路径时会询问是否把原有内容全部迁移过去，未明确选择时不会切换配置。单独通过 `$yalo-note-it` 提及 Skill 时，会先询问是否要归档。

归档截止于用户发出请求的那条消息；执行归档的 AI 回合和首次路径确认消息不进入该次档案。

## 输出与隐私

```text
<用户路径>/YaloNote/sessions/codex/<YYYY-MM>/<session-id>/
  session.jsonl
  assets/          # 仅在需要复制临时附件时创建
```

首次归档月份取来源会话的开始时间；已有归档沿用原目录。同一会话重复归档，原子更新同一份 `session.jsonl`；写入失败保留上次成功档案。

新档案首行是 `archive_meta`（格式版本 2），记录实际来源、截止点与备用原因。API 主方案随后保存 `app_server_item` 行，其 `payload` 保留 API 原生对象，正文和长输出不总结、不截短；它不伪装成原始 rollout，也不补造逐条时间。备用方案随后保存经过筛选的 rollout 原始行，原字节不改写。旧档案仍可保留，只有再次归档时才更新为新格式。

- 排除隐藏推理、系统/开发者指令、遥测和内部上下文；`session_meta` 因内嵌基础指令整行排除，仅用于来源校验。
- 内嵌图片不重复复制，普通项目文件保留原引用，可识别的必要临时附件复制到 `assets`。
- 不上传、不分享、不自动脱敏。档案可能包含凭证、私有代码或个人信息，请选择合适的本地位置。
- 独立配置位于 `%USERPROFILE%\.ai-native-brand\archive-config.json`，升级 Skill 不覆盖配置。

## 开发与验证

```powershell
python -B -X utf8 -m unittest discover -s tests -v
```

CI 配置为在 Windows 的 Python 3.11 和 3.14 上运行同一套测试。测试使用临时目录及合成记录，不读取个人会话，不需要凭证或归档配置。

主要文件：

- `skills/yalo-note-it/SKILL.md`：触发、首次配置和执行说明。
- `skills/yalo-note-it/scripts/record_session.py`：主备路由、身份定位、截止点、配置及安全写入。
- `skills/yalo-note-it/scripts/app_server.py`：本地 JSON-RPC 读取与 API 记录筛选。
- `skills/yalo-note-it/scripts/codex_format.py`：已验证格式的记录筛选。
- `skills/yalo-note-it/scripts/session_assets.py`：本地临时附件识别及复制。
- `tests/test_session_record.py`：行为测试。
- `tests/test_app_server.py`：主备切换、长输出、截止点、附件和本地通信测试。
- `browser-extension/yalo-note-it/`：独立的 ChatGPT/DeepSeek 浏览器扩展，可直接加载或打包。

内部格式变化、历史分支与未知附件编码需要先验证再扩展适配，不应通过忽略未知记录让测试通过。详细兼容范围见 [格式说明](skills/yalo-note-it/references/format.md)。
