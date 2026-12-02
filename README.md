# 小工具管理体系（tools）

集中管理所有自制小工具：统一目录规范、统一界面模式、一键打包、工具箱统一启动。
**本文件是整个体系的"宪法"——无论是 WorkBuddy 自动生成还是手工修改，都必须遵守这里的约定。**

## 目录结构

```
tools\
├── README.md            ← 本文件（体系约定，勿删）
├── build.py             ← 一键流水线（new / dev / check / build / bump / list / release）
├── _shared\             ← 共享库（utils + guikit，工具 import，打包自动收集，勿删）
├── toolbox\
│   ├── toolbox.py       ← 工具箱主程序源码
│   ├── overrides.json   ← 工具信息自定义（名称/描述/图标/排序/隐藏，升级不丢）
│   └── dist\工具箱.exe   ← 工具箱成品（桌面快捷方式指向它）
├── template_gui\        ← GUI 工具模板（复制后改名使用）
├── template_cli\        ← 命令行脚本模板
├── template_web\        ← 网页工具模板（单文件 HTML）
└── <工具名>\             ← 每个工具一个目录，目录名 = 工具英文 id
    ├── core.py          ← 核心逻辑（与界面解耦，便于 CLI 复用和自测）
    ├── gui.py           ← GUI 入口（GUI 类工具）
    ├── meta.json        ← 工具元数据（工具箱扫描用，必填）
    ├── CHANGELOG.md     ← 版本记录（可选，分发前建议写）
    └── dist\<显示名>.exe ← 打包产物
```

## 共享库 _shared

- `_shared/utils.py`：human_size / human_time / load_json / save_json / open_path
- `_shared/guikit.py`：FONT / FONT_SMALL / FONT_BOLD / setup_style / center_window
- 工具接入：入口文件顶部加 sys.path 兜底（frozen 时不加，PyInstaller 经 --paths 自动收集），
  然后 `from _shared import utils, guikit`。模板未内置，新工具按需接入。
- 参考接入示例：file_finder/core.py、toolbox/toolbox.py、pdf_booklet/gui.py


## meta.json 字段约定

```json
{
  "name":        "pdf_booklet",          // 工具英文 id，= 目录名，必填
  "display":     "PDF小册子拼版工具",      // 显示名（也是 exe 文件名），必填
  "version":     "1.0.0",                // 语义化版本，发版时递增，必填
  "type":        "gui",                  // gui | cli | web，必填
  "description": "一句话说明",             // 工具箱列表展示，必填
  "entry":       "gui.py",               // 入口文件（gui/cli 用），必填
  "exe":         "dist/PDF小册子拼版工具.exe", // 打包产物相对路径（build 后自动回填）
  "last_build":  "2026-12-01 16:30:00"   // 打包时间（build 后自动回填）
}
```

## 新增工具

### 方式一：WorkBuddy 对话生成（推荐）

直接在对话里说需求即可（例如"做一个批量重命名图片的工具"）。
WorkBuddy 会按本约定自动完成：复制模板 → 写代码 → 写 meta.json → `build.py` 打包 → 工具箱里出现。
（该约定已写入工作区记忆，未来会话自动遵守。）

### 方式二：手动

```bash
cd D:\Demo\Text\tools
python build.py new <工具名> --type gui     # 从模板生成 tools\<工具名>\ 骨架
# 编辑 tools\<工具名>\core.py 和 gui.py，改 meta.json 的 display/version/description
python build.py build <工具名>              # 打包出 exe
python build.py list                        # 查看全部工具与产物状态
```

## 打包说明

- 打包用系统 Python 3.12（`%LOCALAPPDATA%\Programs\Python\Python312`，自带 tkinter）；
  WorkBuddy 捆绑 Python 无 tkinter，不能用。
- `build.py` 内置 PyInstaller 排除清单（torch/scipy/pandas/numpy 等）：
  本机 Python 装了 ML 重型包，不排除会被误收进 exe（曾有 400MB→38MB 的教训）。
- GUI 工具 = onefile + windowed；CLI 工具 = onefile + 控制台；web 工具不打包。

## GUI 工具编码约定（踩坑沉淀，模板已内置）

1. 核心逻辑放 core.py，只抛异常不 sys.exit（GUI 要捕获弹窗）；
2. 界面只用 grid 布局，**同一父容器禁止混用 pack/grid**；
3. 耗时操作放后台线程 + queue 轮询刷新 UI；
4. 带 `--selftest` 无头自测：构建窗口→自动跑一次核心流程→打印结果退出；
5. 弹窗经 silent 开关抑制，自测时静默。

## 分发

- 单个工具：把 `tools\<工具名>\dist\<显示名>.exe` 直接发人，或连同 CHANGELOG 打 zip。
- exe 免安装、目标机器无需 Python。首次运行可能触发 SmartScreen：更多信息 → 仍要运行。
- 版本升级：改代码 → meta.json 里 version+1 → 重新 build → 发新版。

## 工具箱

- 位置必须在 `tools\toolbox\`（它按"exe 上两级目录"找工具根目录）。
- 启动时扫描所有 `tools\<工具名>\meta.json`，双击或点「启动」运行：
  gui → 启动 exe（没有则用本机 Python 跑 entry）；cli → 新控制台运行；web → 浏览器打开 index.html。
- 自更新：`toolbox.py`（界面）+ `updater.py`（引擎，纯标准库）。
  「检查更新」拉取 Release 的 manifest.json 与本地版本对比，勾选安装；
  工具 exe 直接覆盖（运行中提示先关闭）；工具箱本体自我替换 =
  运行中的 exe 改名 `.old` → 新 exe 放回原路径 → 重启，启动时自动清理 `.old`。

## 发布与自更新（GitHub Releases）

- 仓库：https://github.com/xiaowulai-s/Office-tools
- 发布一条命令：`python build.py release v<版本> [--notes "..."] [--draft] [--dry-run] [--no-commit]`
  - 自动：git 提交推送源码（--no-commit 跳过）→ build all → 增量比对上一版
    （sha256 相同的 exe 不重新上传，manifest 内嵌旧下载链接）→ 创建 Release 上传变化资产
  - manifest.json 每个条目带 `url` 字段（指向该资产实际所在 Release），下载端优先使用
  - **资产一律 ASCII 名**：`toolbox.exe` / `<工具id>.exe` / `manifest.json`（中文文件名进下载 URL 有编码坑，落地后由 manifest 映射回中文名）
  - 上传凭据二选一：gh CLI（`gh auth login`）或环境变量 `GITHUB_TOKEN`（PAT，需 repo 读写权限）
  - 仓库必须非空（至少一个 commit），空仓库会预检报错并给出推送指引
- 全新机器裸装：只下载 `toolbox.exe` 放任意目录运行 → 「检查更新」自动补装全部工具（含 meta.json）
- 网络：默认走系统代理（urllib 自动读环境变量/注册表代理，Clash 开系统代理即生效）；
  直连失败可在工具箱「设置」里配镜像前缀（如 `https://ghproxy.net/`，前缀 + 完整原始 URL）
- `toolbox\toolbox_settings.json` 是机器本地配置（repo / mirror_prefix / auto_check），已入 .gitignore 不入库
- 版本约定：各工具独立 semver（`build.py bump <工具> --patch/--minor/--major` 管理）；
  Release tag 为聚合标记，建议递增；更新对比按 manifest 版本逐段比较，本地缺 exe 视为"未安装"可补装

## 日常开发命令速查

```bash
python build.py dev <工具名>            # 直接跑源码（秒级调试），可透传参数如 -- --selftest
python build.py check                   # 编译检查 + 全部工具 --selftest（约定入口支持）
python build.py bump <工具名> --patch    # 版本 +0.0.1（--minor / --major 同理）
python build.py build <工具名|all>       # 打包
python build.py release v0.0.x --notes "..."   # 提交推送 + 打包 + 增量发版（一条龙）
python build.py list                    # 查看全部工具与产物状态
```
