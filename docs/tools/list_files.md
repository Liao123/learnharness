# `list_files`

## 用途

列出项目文件，让 Agent 先了解项目结构。

## 为什么需要

`read_file` 必须先知道文件路径。Agent 第一次接触项目时可能不知道入口文件和目录结构，所以需要先用 `list_files` 建立项目地图。

```text
list_files  → 知道有哪些文件
read_file   → 阅读具体文件
```

## 为什么不用命令行代替

当然可以执行：

```powershell
Get-ChildItem -Recurse -File
```

但专门工具更适合 Agent：

- 跨平台；
- 输出格式固定；
- 只负责列文件；
- 可以过滤 `.venv`、缓存和隐藏文件；
- 权限比通用命令行更容易控制。

命令行工具以后用于测试、构建和 git 等操作。

## 在调查流程中的位置

```text
list_files → search_code → read_file → run_command
探索项目  → 定位代码  → 阅读代码 → 验证结果
```

## 验证

输入：

```text
请列出项目中的所有文件，并说明它们可能的作用。
```

观察模型是否调用 `list_files`，以及是否根据结果继续调用 `read_file`。
