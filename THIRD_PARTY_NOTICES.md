# 第三方组件与许可文件

工作台应用代码的许可见 [LICENSE](LICENSE)。源码目录、预构建网页、安装依赖和用户接入的模型分别管理。

## 网页和构建工具

| 组件 | 当前锁定版本 | 许可 | 随包文件 |
| --- | --- | --- | --- |
| Vue | 3.5.47 | MIT | [third_party/vue.txt](third_party/vue.txt) |
| Element Plus | 2.14.10 | MIT | [third_party/element-plus.txt](third_party/element-plus.txt) |
| @element-plus/icons-vue | 2.3.2 | MIT | [third_party/element-plus-icons-vue.txt](third_party/element-plus-icons-vue.txt) |
| Marked | 15.0.12 | MIT | [third_party/marked.txt](third_party/marked.txt) |
| DOMPurify | 3.5.1 | Apache-2.0 或 MPL-2.0，本包选用 Apache-2.0 | [third_party/dompurify.txt](third_party/dompurify.txt) |
| Vite 构建工具 | 6.4.6 | MIT 及其依赖许可 | [third_party/vite.txt](third_party/vite.txt) |

生产 JavaScript 中实际包含的模块及其余许可文本见 [构建生成的依赖清单](Web_Platform_v3.6/v3.6.4/frontend/dist/frontend-dependencies.txt)。该清单由 [bundle-licenses.mjs](Web_Platform_v3.6/v3.6.4/frontend/bundle-licenses.mjs) 生成。全部前端包的版本与完整性信息见 [package-lock.json](Web_Platform_v3.6/v3.6.4/frontend/package-lock.json)。更新依赖后请同步核对本页及许可原文。

## 安装时获取的组件

[后端依赖](Web_Platform_v3.6/v3.6.4/backend/requirements.txt) 包括 FastAPI、Uvicorn、python-multipart、cryptography、Playwright、packaging、requests、websocket-client、pytest 和 coverage。Python 安装包、Chromium、Jupyter、语言运行时、编译器、测试与变异工具由使用者另行安装。具体许可证请查看所装版本的发行包。

本发布包不分发模型权重、AUP 环境、外部 API 账号、真实用户项目或实验数据。接入第三方服务或模型时，请单独核对服务条款、模型许可和被测代码的使用权限。
