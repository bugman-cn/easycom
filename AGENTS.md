# easycom 贡献指南

## 项目结构

- `main.py` 启动 PySide6 应用，加载字体、主题和配置，并创建 `MainWindow`。
- `gui/` 存放界面组件；`gui/main_window.py` 负责跨面板流程和信号连接。
- `core/serial_worker.py` 通过 pyserial 异步收发数据。`core/data_converter.py` 和 `core/ansi_parser.py` 负责数据转换和 ANSI 解析。
- `core/text_matching.py` 和 `core/keyword_matching.py` 负责文本检索和关键字匹配。`gui/document_search.py` 管理检索任务与导航，`gui/selection_counter.py` 分片统计选区字节数。
- `config/app_config.py` 管理设置和历史记录，`config/shared_data.py` 提供文件监听、加锁和原子写入，`config/command_store.py` 管理扩展命令的配置索引和行数据。
- `config/` 下的 `defaults.py`、`runtime.py`、`theme.py`、`layout.py` 和 `ui.py` 分别存放默认值、运行限制、主题颜色、布局尺寸和界面常量。`debug_config.py` 仅兼容旧导入路径。
- `utils/` 存放主题、字体加载和异步文件日志相关工具。
- `resources/` 和 `icon/` 存放打包时使用的应用资源。

## 常用命令

```powershell
.\.venv\Scripts\Activate.ps1
python.exe -m pip install -r requirements.txt
python.exe .\main.py
python.exe -m py_compile gui\changed_file.py
python.exe scripts\build_exe.py
```

在资源管理器中运行 `run.bat`，或在 PowerShell 中运行 `./run.ps1`，可以一键启动。两者都会调用 `scripts/setup_env.py`，在 `.venv` 不存在时创建虚拟环境并安装依赖。对应的一键清理入口是 `clean.bat` 和 `./clean.ps1`；它们也会先检查环境，再清理运行时数据。

安装依赖、运行程序或执行验证前，始终先激活仓库中的 `.venv`。编译检查时将 `gui\changed_file.py` 替换为实际改动的 Python 文件路径。

## 实现约束

### 界面职责与组件复用

- 界面交互放在所属面板中。由 `MainWindow` 连接信号，协调跨面板操作、连接生命周期、模式切换和日志会话。终端面板按需创建，其信号在 `_ensure_terminal_panel()` 中连接一次。
- 优先复用主题、字体和现有的 `EmojiButton`、`DoubleClickEmojiButton`、`HoverPopup`、`ThemedDialog`、`ChoiceMenu`。不要为单个控件另建样式体系或增加依赖。
- 同一设置的菜单和右键入口复用同一处理方法。右键打开配置时，保留左键操作、快捷键和按钮选中状态。

### 串口收发与性能

- `SerialWorker` 只通过队列和信号向界面交付数据及状态，不直接操作 Qt 控件。由 UI 线程中的 `MainWindow._drain_received()` 分批消费接收队列，保留时间和字节预算，避免逐字节刷新。
- 发送通过 `SerialWorker.send()` 入队，禁止在 UI 线程同步写串口。TX 计数和回显以实际写入结果为准，保留队列满时的提示和写入未完成时跳过定时发送的行为。
- 切换模式时，已入队的数据仍交给原面板。断开或退出时保留串口线程、接收队列、终端分片和自动日志的收尾流程。退出时还需等待手动导出完成。

### 多窗口同步与数据持久化

- 用户设置通过 `config.app_config.config` 保存。历史记录和关键字配置复用已有的 `SharedJson` 子类，扩展命令使用 `CommandStore`。不要另建临时配置文件。
- 修改共享数据时，在锁内读取最新值、合并本次变更并原子写入。扩展命令按稳定的行 ID 合并，避免旧快照覆盖其他窗口的编辑或恢复已删除的行。
- 保留文件占用重试、损坏文件保护和关闭前的未保存确认。取消关闭后恢复重试。跨窗口刷新时保留本地草稿、撤销记录和独立的串口连接状态。

### 接收显示与后台导出

- `ReceivePanel` 按行显示普通接收数据。`TerminalReceivePanel` 解释终端控制序列，分片渲染时保留跨片解码、光标和样式状态。两个面板共用 `DocumentSearch`，保留各自的匹配规则。
- 同一窗口共用 `gui/text_export.py` 的 `TextExporter`。在 UI 线程打开文件选择框前获取已显示文本的快照，后台分块写入临时文件，成功后再替换目标。后台任务不得访问 Qt 文档或控件。
- 手动导出与自动日志相互独立。导出期间同步禁用两种模式的保存按钮，取消、失败或完成后恢复。

## 字体规则

- 字体族、回退顺序和默认字号统一在 `config/ui.py` 配置，由 `utils/font_manager.py` 加载并提供给界面；不要在新控件中硬编码字体族或自行拼接回退链。
- 为 Qt 控件设置字体时，复用 `get_default_font()`、`get_display_font()` 或 `apply_display_fallbacks()`；在样式表中指定字体族时，使用 `get_display_font_css_stack()`。需要单独显示 emoji 的控件使用现有 emoji 字体辅助方法或 `EmojiButton`。
- 字号使用点数（`pt`）；新增默认字号放在 `config/ui.py`。接收、发送和终端文本的用户可调字号应继续通过 `config.font_size` 和各面板的 `set_display_font()` 应用，不要另设独立状态。
- 扩展命令正文和悬浮预览使用 `EXT_CMD_FONT_SIZE_PT`，注释和编号使用 `EXT_CMD_NOTE_FONT_SIZE_PT`。两者独立于接收和发送文本的可调字号。
- `QPlainTextEdit` 和 `QTextEdit` 的字体需要显式设置。修改字体或样式表后，检查字号调整是否生效，并手动查看英文、中文和 emoji 的显示效果。
- 新增内置字体文件放在 `resources/fonts/`，同时检查字体加载、回退配置和打包后的显示效果。

## 修改规则

- 修改前先确认功能所属模块及调用关系；只改完成当前需求必需的文件，避免顺带重构、批量格式化或修改无关行为。
- 修改现有设置、默认值或历史记录格式时，同时检查读取与写入路径，确保旧配置仍能加载；新增用户设置应有明确的默认值。
- 修改启动命令、配置行为或用户可见功能时，同步更新相关说明文档；新增运行时资源时检查打包配置。

## 验证要求

- 每次修改代码后，对改动的 Python 模块执行 `py_compile`，并从仓库虚拟环境运行 `python.exe .\main.py`。确认主窗口成功打开，手动验证受影响的交互后正常关闭。辅助测试脚本已移除。仅修改文档时无需启动程序。
- 修改串口收发或数据转换时，用模拟数据检查字节内容、编码、换行和十六进制模式等受影响路径。
- 修改界面交互时，检查相关面板、模式切换和状态变化。涉及接收显示时分别检查普通接收与终端模式。涉及后台导出时检查取消、失败、切换模式和退出路径。
- 修改共享数据时，在隔离的测试副本中使用两个共享同一测试数据目录的窗口，检查并发编辑、同步、文件占用重试及取消关闭后的行为。
- 验证完成后说明改动内容、执行过的检查和未验证的场景；如果程序未能成功启动，不要将修改标记为已验证。

## 运行时文件与安全

- 从源码运行时，数据位于项目根目录的 `auto-gen/`，打包后位于 EXE 旁的 `auto-gen/`。其中 `cmd/` 保存扩展命令，`uart-log/` 是默认串口日志目录，`diagnostics/` 保存运行诊断日志。
- `utils/diagnostics.py` 记录运行状态和异常，避免写入串口收发正文。排查故障时保留现有诊断日志。
- 除非任务明确涉及运行时数据，否则不要编辑、删除或提交 `auto-gen/`。`scripts/clean.py` 会删除它以及所有 `__pycache__` 目录。
- `SerialWorker` 管理真实串口硬件。仅验证代码时，不要打开或关闭串口、切换 DTR/RTS，也不要发送数据；除非任务明确要求硬件交互。

## 打包与在线升级

- `scripts/build_exe.py` 使用 `scripts/easycom.spec` 打包。新增运行时资源优先放在 `resources/` 或 `icon/` 下，其他位置需同步更新 spec 的 `datas`。
- Windows 默认打包为 `onedir`。仅在需要单文件版时加 `--onefile`。使用 `scripts/release.bat` 或 `scripts/release.ps1` 生成发行包，程序名固定为 `easycom.exe`。
- `config/version.py` 定义 `APP_VERSION` 和 `UPDATE_REPO`。x64 目录版命名为 `easycom-v<version>-win64.zip`，单文件版为 `easycom-v<version>-win64-onefile.zip`。修改打包逻辑时核对 `core/updates.py` 的选包规则。
- 修改更新流程时保留 `MainWindow.update_blocked()` 的状态检查。安装前需结束串口会话、自动重连和定时发送，并等待手动导出及日志收尾。

## Git 与版本管理

- 日常开发使用本地 `codex_dev`。整理正式版本时，先备份开发历史，按功能归组提交，核对文件差异并验证后再合入 `main`。
- 功能合入后，复核相关 Markdown 文档，单独提交发布文档变更。最后一笔提交只更新 `config/version.py` 中的 `APP_VERSION`。
- 未经用户明确要求，不推送远程、不创建版本标签、不发布 Release。

## 相关文档

- [使用指南](README.md)和[框架说明](doc/框架说明.md)分别介绍用户操作与模块协作。
- [脚本说明](scripts/README.md)和[在线升级设计](doc/在线升级设计.md)说明构建、发布、选包和恢复流程。
