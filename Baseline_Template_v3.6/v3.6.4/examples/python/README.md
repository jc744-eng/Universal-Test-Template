# Python 辅例 · 剩余座位

将含 pyproject.toml 的目录副本导入网站，选 Python / pytest，聚焦 src/capacity.py，测试目录填 tests。输入为两个整数。任意负数应抛出 ValueError，已占用达到或超过容量时返回 0，其余返回容量减去已占用数。例如容量 8、占用 3，剩余 5。

未预置测试。教学复验在隔离环境使用固定模拟回复，执行真实 pytest，核对 JUnit XML 和三种导出。不声称已经验证真实 Python 模型生成、变异或覆盖率。见网站 tests/test_v3520_python.py。
