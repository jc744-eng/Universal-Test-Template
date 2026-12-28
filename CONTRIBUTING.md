# 参与开发

欢迎提交可复现的问题、语言适配、界面改进和文档修正。请先阅读[代码结构](ARCHITECTURE.md)和[数据与安全](SECURITY.md)。开发请使用独立源码副本，不在保存真实实验的数据目录里做回归。

## 建立开发环境

在解压目录中运行以下命令。Windows 激活命令为 `.\.venv\Scripts\Activate.ps1`，在 macOS 或 Linux 下可用 `source .venv/bin/activate`。如果无法激活，可以直接调用该环境中的 Python。

```sh
python -I -B setup_workbench.py
```

以下命令假定已经激活工作台环境。前两条检查都不调用模型。第一条检查安装和入口。第二条检查说明书资源、Notebook 单元、跨入口参数、时区校验、空间副本的基线与账本定位，并扫描 Java 和 Python 示例。它在临时目录为 Python 示例运行 5 个测试，解析 JUnit，并用同一次采集的覆盖率数据核对两种报告格式。第三条启动开发用后端。

```sh
python -I -B start.py --check
python -I -B check_project.py
python -I -B start.py --port 8020
```

可选的网页自检使用 Playwright 自带的 Chromium。第一次安装浏览器需要联网。已安装对应版本时可跳过第一条。

```sh
python -m playwright install chromium
python -I -B check_project.py --browser
```

该检查会另开一个只监听本机的临时端口和空白浏览器，使用临时数据目录创建空间，扫描包内示例，选择探索式，切换到环境监测再返回，核对选择和预览指纹。不会使用日常浏览器、提交推理、开机或把结果写进个人实验空间。

改前端时另开终端。从仓库根目录进入下列目录。验证环境使用 Node.js 22 和 npm 10。若依赖下载受限，请在有权限的机器准备与锁文件匹配的缓存。

```sh
cd Web_Platform_v3.6/v3.6.4/frontend
npm ci --ignore-scripts --no-audit --no-fund
npm run dev -- --host 127.0.0.1
```

Vite 默认从 5173 把 API 和说明书请求转给本机 8020。浏览器存储按端口隔离，开发入口和成品入口需要分别配置档案。生产构建运行 `npm run build`。构建会更新 `dist/` 内的资源、入口清单和依赖许可，保留 `package-lock.json`。桌面版验收以生产构建启动的页面为准。

## 修改和验证

- **语言适配**　补充项目识别、测试发现、报告解析和明确的失败状态。用独立的开源样本验证编译、执行、计数和路径。记录原始报告、版本以及需要用户安装的工具。
- **模型接入**　让端点、认证、模型、能力及预算可以替换。禁止以项目名、用户账号或固定测试结果作为分支。无法确定实际用量、费用和指标时保留缺失状态。对目录查询、连接测试、推理、额外修复和开机分别说明影响。
- **界面修改**　用干净浏览器检查空状态、已有数据、窄屏、键盘、切页与恢复。在模型管理修改参数，验证实践 1 和 2 的跟随及手填覆盖，检查实践 3 是否保留基线。必要时同步更新说明书。
- **证据**　把模型原稿、人工修改稿、执行轮次和生成失败分开。模拟样本只能用于其明确声明的检查，不应计作真实模型或计费验证。真实推理和付费资源需要明确授权。
- **历史测试**　配对内核与 Web 目录中保留多个版本的测试。一些浏览器测试依赖旧页面、专用服务或隔离脚本。检查旧版上传、连接档案或云端管理组件时，在安装前端依赖后从 `frontend` 运行 `node legacy-check.mjs`，用 `tests/legacy_check.py` 单独载入。产物位于 `node_modules/.legacy-test/`，生产网页不会访问它。旧版组件验证无法代替真实 AUP 的在线检查。请在独立副本阅读用例和前置条件后按改动选取。

### 回归检查

Linux 的离线驱动会把 HOME 与 XDG 缓存目录切换到临时空间。运行浏览器用例时，请将 `PLAYWRIGHT_BROWSERS_PATH` 显式设为已准备好的独立 Chromium 缓存绝对路径，并确认系统提供所需共享库。Debian 12 精简镜像上的 Playwright 驱动可能还需要 `libatomic1`。可用 `ldd .venv/lib/python*/site-packages/playwright/driver/node` 查询缺失库。普通网站服务不依赖此浏览器。

在独立副本的开发环境中运行。下面的测试使用 FastAPI 的 TestClient，另需安装测试依赖 `httpx`，验证环境使用 0.28.1。浏览器用例需要与 Playwright 匹配的 Chromium。先按上文在 `frontend` 安装依赖，在同一目录运行 `node legacy-check.mjs`，再回到解压根目录。测试使用包里的生产页面，前端修改后请先完成生产构建。

```sh
python -m pip install httpx==0.28.1
python -I -B Baseline_Template_v3.6/v3.6.4/scripts/run_isolated.py --cwd web --no-log -- python -B -m pytest -q -p no:cacheprovider tests/test_release_integrity.py tests/test_coverage_sources.py tests/test_workspaces_v4.py
```

要跑完整 Web 回归，将最后三个文件名换成 `tests`。如需保留日志，可把 `--no-log` 换成 `--log check1`，每次换一个新名字。测试驱动会将本地临时文件放在配对内核的 `_work/`，截图和其他证据写在 `evidence/`。只在可信副本中操作，日志和临时数据不要进入公开包。旧版云端用例采用隔离的测试响应。

新实验上的改动还要独立核对用例归属、原有测试和仅生成测试的执行证据、覆盖分母以及跨页面导出。若改了模型调用策略，分别统计首次请求、网络重试、格式纠正和执行失败后的修复。未发送、已发送未确认、明确失败要分开记录。

## 构建可分享的包

在根目录执行下面两步。构建脚本只依赖 Python 标准库。它使用当前生产网页，不会安装 npm 依赖或重建前端。

```sh
python -I -B check_project.py
python -I -B build_release.py
```

产物在 `release/`。重跑用 `--output` 指定新目录，已有同名归档不会被覆盖。脚本从 `deploy_sources.txt` 读取源码清单，从 `entrypoints.json` 读取页面资源，在临时目录内重建 `workspace.pyz`、`deployment/engine.zip` 和内核启动摘要。新增源码、说明书图片或许可证请显式登记。清单里的文件应为普通文件，避免软链接、目录联接和硬链接。Notebook 需要清除输出。

发布前完整解压生成的 ZIP，在空白目录验证安装、自检、三项实践入口及说明书。逐项复查 SHA-256 清单、截图、示例和许可。确认无真实实验、账号、密钥、个人目录、云端登录资料、日志或私有源码。哈希用于检查内容一致性，不能证明发布人身份。

问题反馈请提供系统、版本、最小步骤、预期与实际结果，以及去敏后的错误阶段和命令。请勿附带密钥、完整日志或私人项目。
