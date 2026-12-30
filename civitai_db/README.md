# civitai_db

Civitai 数据库管理面板 + 5 个 ComfyUI 节点。功能来自 `civitai_batch_metadata`
的「更新数据库」页和 `civitai_ckpt_inject` 的 PNG 注入，但在这里重新实现，
不依赖那两个项目。

## 节点

| 类型 | 显示名 | 作用 |
|---|---|---|
| `CivitaiDBPanel` | Civitai 数据库面板 | 节点按钮打开 Web 面板 |
| `CivitaiModelLookup` | 查询 Civitai AIR | 按文件名 / 相对路径 / 绝对路径查本地库 |
| `CivitaiDBUpdate` | Civitai 数据库维护 | 扫描、校验路径、增量/全量哈希、联网查询 |
| `CivitaiAirsFromWorkflow` | 从工作流提取 AIR | 读当前 `PROMPT` + `workflow`，输出 AIR 列表 |
| `CivitaiInjectImages` | Civitai PNG 注入 | 批量给 PNG 注入 AIR，并修复 Civitai 提示词 |

`CivitaiDBPanel` 节点上提供「打开 Civitai 数据库面板」「打开 PNG 注入」两个按钮，
在浏览器新标签页打开面板。`CivitaiInjectImages` 节点上也有「打开面板 · PNG 注入」
按钮。面板本身是独立页面，不在画布内嵌：

```
http://127.0.0.1:8188/db/
```

（端口以你的 ComfyUI 启动端口为准。）

## 面板

- **模型库**：筛选、排序、右键菜单、编辑抽屉、批量操作、体检、维护按钮。
  顶部「模型目录」按本地路径前缀筛选，默认显示全部目录。
  「全部」清空目录条件，「重置所有筛选」清除所有筛选条件。基座的 Other 和未知值分开统计。
- **PNG 注入**：输入/输出目录、后缀、覆盖、kinds、提示词修复。
  「预览」只报告；「执行注入」才写文件。已有输出默认跳过，勾选「覆盖已有输出」才重做。
- **视频转 PNG**：把视频容器里内嵌的 `workflow` / `prompt` 取出来，配视频首帧写成 PNG。
  取帧位置可填秒数（0 = 首帧），可限制最长边；「转换后处理」三选一：
  只转换 / 就地注入 / 另存注入版（保真 + `_comfy` 两张）。
  注入复用 PNG 注入那套逻辑，参数沿用设置里的 kinds、联网兜底、提示词修复。
  视频旁边已有同名 PNG（VHS 会存一张首帧图）时默认跳过，勾选覆盖才替换。
- **工作流整备**：工作流清洗删除 PNG 的 `tEXt` / `zTXt` / `iTXt` / `eXIf` 块，IDAT 像素块保持不变；
  工作流调换从源图取 `prompt` + `workflow` 成对写入目标图，可生成新文件或原地覆盖。

> 想法保留：后续可增加 `extract_image_workflow` 式导出，把 `prompt` + `workflow` 成对导出为 JSON，便于手工检查或复用。

- **设置**：DB 路径、ComfyUI 根目录（默认从插件安装位置推断，可手改）、API 地址、
  超时/重试/间隔、扫描类别/后缀、哈希缓存、备份。

维护顺序建议：`扫描登记` → `增量哈希` → `联网查询（新增）`。
之前查询过但 404 的记录会标成「未找到」，普通新增查询不会重复打；
需要时用「重查未找到」。

## 独立运行面板（不启动 ComfyUI）

面板本身是独立网页，`devserver.py` 只用标准库，随便一个 3.9+ 解释器都能跑：

```bat
<插件根>\.venv\Scripts\python.exe civitai_db\devserver.py --port 8099
```

或者直接双击 `civitai_db\run_panel.bat`（优先用 `.venv`，没有则回退到
`python\python.exe`）。默认打开 `http://127.0.0.1:8099/db/`。

- 指定浏览器：`--browser edge`（也支持 chrome / chromium / firefox / brave），
  或直接给 exe 完整路径。想双击也生效，先设一次环境变量：
  `setx CIVITAI_DB_BROWSER edge`。
- 和 ComfyUI 内是同一套前端、同一份 `service`、同一份 `model_db.json` /
  `hash_cache.json`：只读浏览安全，但不要两边同时跑「扫描 / 查询」这类写库任务。
- 「视频转 PNG」需要 PyAV。`.venv` 里装上即可：

  ```bat
  <插件根>\.venv\Scripts\python.exe -m pip install av
  ```

  ComfyUI 自带的 `python\python.exe` 已经装好；启动横幅会打印当前解释器能不能用。
- `--comfy-root D:\...\ComfyUI` 可显式指定根目录，默认从插件位置推断。

## 数据

本机数据都在 `civitai_db/_local_config_ignore/`（已被 git 忽略）：

```
model_db.json       本地模型库（主键 AutoV2）
config.json         设置
hash_cache.json     (路径, 大小, mtime) -> SHA256 缓存
backups/            每次写库前的备份
app.log             日志
```

首次使用可以把旧的 `model_db.json` 放到这个目录；设置里的
「首次导入旧缓存」可以指向旧的 `sha256.json`，避免重新哈希大模型。
**不要把 `_local_config_ignore/` 提交到公共仓库**，里面有本机绝对路径。

## 行为说明

- 数据库损坏时拒绝覆盖，原文件不动；写库前会备份。
- 404 是终态，不自动重试；网络/429/5xx 归为「查询失败」，可单独重试。
- 连续 429 会暂停整批，剩余记录保持原状态。
- PNG 注入只替换 `prompt` / `workflow` 两个文本块，其余块逐字节保留；
  写盘前有块级自检，失败不落盘。
- 工作流清洗只删除 PNG 文本/EXIF 块，不重编码 IDAT；工作流调换会同时写入
  `prompt` 和 `workflow`，避免 ComfyUI 与 Civitai 读到不同次运行的数据。
- 视频转 PNG 只搬运元数据：`workflow` 原样搬运（与视频里字节一致），`prompt`
  只在遇到 VHS 的双层编码时解一层；写盘前会重新解析 PNG 并比对 workflow。
- `CivitaiInjectImages` 默认 `dry_run=True`；确认后再取消勾选执行。
- 旧 webui 链接目录属于正常路径，不会被当成错误清理。

## 依赖

PNG 相关功能只用 Python 标准库 + ComfyUI 自带依赖；**视频转 PNG** 额外用到
PyAV 与 Pillow，这两个也是 ComfyUI 自带依赖，不需要单独安装。
不依赖 `civitai_batch_metadata` / `civitai_ckpt_inject`。

## 资产管理

- 「检查重复与移动」按 SHA256 分组，复用哈希缓存。检查范围包括模型索引目录、额外目录和库中现存路径。不会删除模型。首次扫描可能耗时较长。
- 原路径全部失效、AutoV2 唯一匹配且新路径未被登记时，显示候选。确认后重新校验并备份数据库，保留旧路径。建议先检查，再做常规扫描登记。已登记为待哈希的文件可用增量哈希合并。
- 「扫描作品」递归读取指定目录的 PNG、工作流 JSON 和 API JSON，按内嵌引用检查缺失、路径变动、重名等情况。仅识别现有解析器支持的模型节点。引用不等于执行次数。扫描会在数据库旁保存最新一份 .usage.json（包含本地文件路径），重新扫描会替换旧快照。
- 在模型库右键「版本与使用记录」查看同一 modelId 的本地版本、触发词和最近一次扫描中匹配的作品。点击触发词复制。可在编辑窗口修改触发词和版本名，联网查询保留非空手工值。
- 预览图从模型旁读取。如 style.safetensors 对应 style.preview.png、style.png、style.jpg 或 style.webp。生成缩略图需要 Pillow，不联网下载。

### 资产管理 2.1

- 检查报告显示完整 SHA256、单份大小和独立副本估算，硬链接按同一文件计算。补登记前核对新旧路径，确认只写入数据库。
- 作品视图可切换按作品、按模型、明细列表。浏览器只记住视图选择。默认使用当前快照，分组列表每次加载 200 组，展开与收起作用于已显示的组。
- 版本按钮优先显示版本名，其次是文件名和版本 ID。所有登记路径都不存在时标记失效。触发词可点按复制或手工编辑。
- 在模型库勾选记录后点击「本地补全」或「联网补全缺失元数据」。没有勾选时处理筛选结果，范围包括其他页。可以用「上限」先小批量试用。
- 本地补全读取同名 .civitai.info 和 .json 中明确提供的版本名称及触发词。联网补全按已收录、未忽略且缺少元数据的模型 AutoV2 查询配置的 API，优先使用返回数据，本地配套文件兜底。不会推断训练标签，也不会提交作品文件、路径或提示词。
- 只填空缺，写入前备份。联网补全成功后记录查询时间，即使服务没有返回触发词也不会反复请求。需要再次获取时可用「重查选中」，该操作也会更新常规模型信息。取消补全不会写入本批次结果。
