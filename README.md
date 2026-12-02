# learnCodex：最小 Agent 学习 Demo

这是一个用于学习 Agent 基本循环的 demo：

```text
用户问题 → 模型判断 → 调用工具 → 读取结果 → 模型继续判断 → 最终回答
```

## 运行

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
Copy-Item .env.example .env
# 编辑 .env，填写模型地址、Key、模型名
uvicorn app:app --reload
```

浏览器打开 http://127.0.0.1:8000。

## 代码重点

- `AgentState`：保存事实、假设和调查历史。
- `TOOLS`：模型可以选择的工具。
- `run_agent`：核心循环，每次只让模型选择一个下一步动作。
- `read_file` / `search_code`：两个用于调查代码的最小工具。

这是教学 demo，命令执行工具暂未加入，避免刚开始学习时误执行危险命令。


ai规划 其实是 通过自定义工具 发现线索工具（关键测试打包等文件检索）-ai规划 - 写入计划列表工具（变量） -前端流展示
ai观测 其实是 通过让ai返回每一步的想法总结和下一步的计划 通过流展示到前端 达到可观测链路