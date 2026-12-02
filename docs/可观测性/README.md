# Agent 可观测性

## 作用

可观测性让我们看到 Agent 如何调查问题，而不只看到最终答案。

## 逻辑链路

```text
模型决定调用工具
→ 工具参数携带调查信息
→ Python 拆出调查字段和业务参数
→ Python 执行工具
→ 收集工具结果摘要
→ 保存本轮完整记录
→ 任务结束后批量返回前端
```

例如模型调用 `read_file` 时，参数可以包含：

```json
{
  "path": "app.py",
  "start_line": 1,
  "end_line": 100,
  "observation": "搜索找到了模型调用位置",
  "purpose": "读取完整上下文",
  "expected_evidence": "确认模型调用循环"
}
```

Python 会把 `path`、`start_line`、`end_line` 传给 `read_file`，把其他字段保存到观测记录中。

## 每步收集的字段

```text
step                → 第几步
tool                → 调用了什么工具
arguments           → 实际工具参数
observation         → 上一步观察到了什么
purpose             → 为什么调用当前工具
expected_evidence   → 希望确认什么
new_facts           → 本轮确认的事实
updated_hypotheses  → 当前待验证的判断
result_preview      → 工具结果摘要
result_length       → 结果总长度
```

## 为什么批量记录

工具调用可能有多步。每一步执行后先保存到 `state.tool_calls`，任务结束时再统一返回：

```text
第 1 步 → 保存
第 2 步 → 保存
第 3 步 → 保存
任务结束 → 一次性返回全部记录
```

这样前端可以按顺序显示完整调查链，也方便之后写日志、做评测和排查重复调用。

## 调查链

```text
观察结果
→ 选择下一步工具
→ 获得新证据
→ 更新事实和假设
```

## 为什么需要

没有可观测性时，只能看到模型的最终回答，无法判断它是否搜索错了、重复读取、证据不足或过早结束。

## 当前边界

这里记录的是简短的决策摘要和工具结果，不是模型的完整内部推理过程。
