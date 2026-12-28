# 代码 A · 包裹计费

这是一个独立 Maven 教学项目。源码见 [Parcel.java](src/main/java/lesson/Parcel.java)。项目不预置测试，便于确认指标来自本次生成的测试。平台按常规 Java 项目导入，无需项目专用配置。

| 输入克数（整数） | 约定结果 |
|---|---|
| 小于或等于零 | 抛出 IllegalArgumentException |
| 1 至 500（含两端） | 返回 500 分 |
| 大于 500 | 返回 800 分 |

测试文件应位于 `src/test/java/lesson/ParcelTest.java`，使用 JUnit Jupiter。先审阅生成的代码，确认没有网络请求、文件操作和外部进程，再在隔离的工作副本中执行。不要在原件或历史目录运行。

## 测量

需要 JDK 17 或更高版本和 Maven。断网前须备好 pom.xml 所列插件和全部传递依赖。每版测试在独立的干净目录执行相同命令。以下命令适用于依赖已备齐的离线教学环境。

```text
mvn -o test org.jacoco:jacoco-maven-plugin:0.8.13:report org.pitest:pitest-maven:1.19.4:mutationCoverage
```

1. 查阅 `target/surefire-reports/TEST-lesson.ParcelTest.xml` 的失败、异常与跳过数。测试失败时后两项测量可能根本没有执行。
2. 读取 `target/site/jacoco/jacoco.xml` 最外层 LINE、BRANCH 计数。只统计同一套测试。覆盖率等于 covered 除以 covered 与 missed 之和。
3. 读取 `target/pit-reports/mutations.xml`。分别统计 KILLED、SURVIVED 和 NO_COVERAGE。对比前核对方法签名、行号、算子、索引和基本块。相同的变异体数量不保证身份相同。

基线可以指定只生成一个普通输入的冒烟测试，以便演示后续反馈。请明确记录这一限制。此设计不能用于估计模型在自由生成时的质量。
