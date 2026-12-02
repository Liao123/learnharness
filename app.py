import json
import os
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from fastapi import FastAPI
from pydantic import BaseModel, Field
from openai import OpenAI
from fastapi.responses import FileResponse, StreamingResponse
import time
import uuid
from threading import Lock
import sys
import re
# 可以让python 执行命令行
import subprocess

load_dotenv()

app = FastAPI(title="learnCodex Agent Demo")

# 工具只能访问这个目录，避免模型读取任意磁盘文件。
PROJECT_ROOT = Path(__file__).parent.resolve()

# 教学版任务管理：记录用户请求取消的任务 ID。
cancelled_tasks: set[str] = set()
cancelled_tasks_lock = Lock()

class AcceptanceCriterion(BaseModel):
    """一条验收条件：先记录要求，再关联测试证据。"""

    # 唯一编号，后续用来关联测试结果。
    id: str

    # 根据用户需求，描述应该达到的行为。
    description: str

    # 计划用哪个测试检查它；尚未选择时为空。
    test_name: str | None = None

    # 初始一定是待验证，不能因为模型说完成就变成通过。
    status: Literal["待验证", "通过", "失败", "证据不足"] = "待验证"

    # 修改业务代码前的测试结果。
    baseline_status: Literal[
        "未执行", "失败", "通过", "无法判断"
    ] = "未执行"

    # 修改业务代码后的测试结果。
    final_status: Literal[
        "未执行", "失败", "通过", "无法判断"
    ] = "未执行"

def create_acceptance_criteria(items: list[dict[str, Any]]) -> dict[str, Any]:
    """检查验收条件格式，统一初始化为待验证。"""
    try:
        if not isinstance(items, list) or not items:
            raise ValueError("至少需要一条验收条件")

        criteria = []
        used_ids = set()

        for item in items:
            if not isinstance(item, dict):
                raise ValueError("每条验收条件必须是一个对象")

            # 模型只能提交要求，不能提交通过状态或测试结果。
            if set(item) != {"id", "description"}:
                raise ValueError("每条条件只能包含 id 和 description")

            criterion = AcceptanceCriterion(**item)

            if not criterion.id.strip():
                raise ValueError("验收条件编号不能为空")

            if not criterion.description.strip():
                raise ValueError("验收条件描述不能为空")

            if criterion.id in used_ids:
                raise ValueError("验收条件编号不能重复")

            used_ids.add(criterion.id)
            criteria.append(criterion.model_dump())

        return {
            "ok": True,
            "content": criteria,
            "error": None,
        }

    except (ValueError, TypeError) as exc:
        return {
            "ok": False,
            "content": "",
            "error": str(exc),
        }

class AgentState(BaseModel):
    """Agent 在多轮调查中持续维护的状态。"""
    # 每个任务有自己的验收条件列表。
    acceptance_criteria: list[AcceptanceCriterion] = Field(
        default_factory=list
    )
    # 问题
    goal: str
    facts: list[str] = []
    hypotheses: list[str] = []
    history: list[str] = []
    status: Literal["调查中", "完成", "未完成"] = "调查中"
    stop_reason: str | None = None
    tool_calls: list[dict[str, Any]] = []

    # 已取得至少一条关联测试的修改前结果。
    baseline_established: bool = False
    #是否读代码
    has_read_code: bool = False
    #是否成功修改文件
    has_modified_file: bool = False
    # baseline 建立后，测试文件是否又被修改。
    # 一旦修改，之前的验证证据需要重新建立。
    test_modified_after_baseline: bool = False
    #是否运行了验证
    has_run_validation: bool = False
    #是否通过验证
    validation_passed: bool = False

import ast
def find_test(test_name: str) -> dict[str, Any]:
    """检查完整测试名称是否真实存在。"""

    parts = test_name.split(".")

    if len(parts) != 3:
        return {
            "ok": False,
            "content": "",
            "error": "测试名称必须是 模块名.类名.方法名",
        }

    module_name, class_name, method_name = parts

    # 只允许 test_xxx 形式的测试模块。
    if not module_name.startswith("test_"):
        return {
            "ok": False,
            "content": "",
            "error": "测试模块必须以 test_ 开头",
        }

    test_file = safe_path(f"练习项目/{module_name}.py")

    if not test_file.is_file():
        return {
            "ok": False,
            "content": "",
            "error": f"找不到测试文件：{module_name}.py",
        }

    try:
        source = test_file.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(test_file))

        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue

            if node.name != class_name:
                continue

            for child in node.body:
                if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if child.name == method_name:
                        return {
                            "ok": True,
                            "content": {
                                "test_name": test_name,
                                "path": str(
                                    test_file.relative_to(PROJECT_ROOT)
                                ),
                            },
                            "error": None,
                        }

        return {
            "ok": False,
            "content": "",
            "error": f"测试类或方法不存在：{test_name}",
        }

    except (OSError, UnicodeError, SyntaxError) as exc:
        return {
            "ok": False,
            "content": "",
            "error": f"{type(exc).__name__}: {exc}",
        }
    
def bind_acceptance_test(
    state: AgentState,
    criterion_id: str,
    test_name: str,
) -> dict[str, Any]:
    """给当前任务的一条验收条件关联测试，不授予通过状态。"""

    if not isinstance(test_name, str) or not test_name.strip():
        return {
            "ok": False,
            "content": "",
            "error": "测试名称不能为空",
        }

    # 从当前任务的验收条件中寻找对应编号。
    for criterion in state.acceptance_criteria:
        if criterion.id == criterion_id:
            test_name = test_name.strip()

            # 先确认测试文件、测试类和测试方法真实存在。
            test_result = find_test(test_name)

            if not test_result["ok"]:
                return test_result

            criterion.test_name = test_name

            # 更换对应测试后，需要重新验证。
            criterion.status = "待验证"

            return {
                "ok": True,
                "content": criterion.model_dump(),
                "error": None,
            }

    return {
        "ok": False,
        "content": "",
        "error": f"找不到验收条件：{criterion_id}",
    }


class AskRequest(BaseModel):
    question: str
    task_id: str | None = None


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": "列出项目中的文件，用于了解项目结构。",
            "parameters": {"type": "object", "properties": {
                "observation": {
                    "type": "string",
                    "description": "上一步观察到了什么"
                },
                "purpose": {
                    "type": "string",
                    "description": "为什么现在调用这个工具"
                },
                "expected_evidence": {
                    "type": "string",
                    "description": "希望从工具结果中确认什么"
                },
                "new_facts": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "本次工具结果确认了哪些事实"
                },
                "updated_hypotheses": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "基于当前证据形成或更新的判断"
                }
            }, "required": [],"reason": {
                "type": "string",
                "description": "用一句话说明为什么现在读取这个文件"
            }},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": (
                "在练习项目目录内创建 UTF-8 文本文件。"
                "文件已存在时拒绝覆盖。创建后可用 read_file 检查内容。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "以 练习项目/ 开头的相对文件路径"
                    },
                    "content": {
                        "type": "string",
                        "description": "要写入的完整文件内容"
                    },
                    "observation": {
                        "type": "string",
                        "description": "已有证据或当前任务背景"
                    },
                    "purpose": {
                        "type": "string",
                        "description": "本次创建文件的目的"
                    },
                    "expected_evidence": {
                        "type": "string",
                        "description": "创建后准备检查什么"
                    }
                },
                "required": ["path", "content"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "replace_text",
            "description": (
                "精确修改练习项目中的已有文件。"
                "请先读取文件；old_text 必须恰好出现一次，且不能包含显示行号。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "以 练习项目/ 开头的相对文件路径"
                    },
                    "old_text": {
                        "type": "string",
                        "description": "需要替换的原始文本，保留准确的空格和换行"
                    },
                    "new_text": {
                        "type": "string",
                        "description": "替换后的文本"
                    },
                    "observation": {
                        "type": "string",
                        "description": "已有证据或当前任务背景"
                    },
                    "purpose": {
                        "type": "string",
                        "description": "本次修改的目的"
                    },
                    "expected_evidence": {
                        "type": "string",
                        "description": "修改后准备验证什么"
                    }
                },
                "required": ["path", "old_text", "new_text"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取项目中的一个文本文件，用于了解实现细节。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "相对项目根目录的文件路径"
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "开始行号，从 1 开始",
                        "minimum": 1
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "结束行号，包含这一行",
                        "minimum": 1
                    },
                    "observation": {
                        "type": "string",
                        "description": "上一步观察到了什么"
                    },
                    "purpose": {
                        "type": "string",
                        "description": "为什么现在调用这个工具"
                    },
                    "expected_evidence": {
                        "type": "string",
                        "description": "希望从工具结果中确认什么"
                    },
                    "new_facts": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "本次工具结果确认了哪些事实"
                    },
                    "updated_hypotheses": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "基于当前证据形成或更新的判断"
                    }
                },
                "required": ["path"]
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_code",
            "description": "在项目文本文件中搜索关键词，定位相关代码。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string"},
                    "observation": {
                        "type": "string",
                        "description": "上一步观察到了什么"
                    },
                    "purpose": {
                        "type": "string",
                        "description": "为什么现在调用这个工具"
                    },
                    "expected_evidence": {
                        "type": "string",
                        "description": "希望从工具结果中确认什么"
                    },
                    "new_facts": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "本次工具结果确认了哪些事实"
                    },
                    "updated_hypotheses": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "基于当前证据形成或更新的判断"
                    }
                },
                "required": ["keyword"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": (
                "运行练习项目中的 Python 文件，验证修改是否有效。"
                "只能运行练习项目目录内的 .py 文件。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "以 练习项目/ 开头的 Python 文件路径"
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "最多运行多少秒，范围 1～30",
                        "minimum": 1,
                        "maximum": 30
                    },
                    "observation": {
                        "type": "string",
                        "description": "之前观察到的现象"
                    },
                    "purpose": {
                        "type": "string",
                        "description": "为什么现在运行这个文件"
                    },
                    "expected_evidence": {
                        "type": "string",
                        "description": "希望通过运行确认什么"
                    }
                },
                "required": ["path"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "run_tests",
            "description": (
                "在练习项目的指定目录中发现并执行 unittest 测试。"
                "修改代码后使用此工具验证。"
                "测试失败或没有执行任何测试，都不能算验证通过。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": (
                            "测试所在目录，例如 练习项目，"
                            "不是某个 Python 文件路径"
                        ),
                    },
                    "timeout_seconds": {
                        "type": "integer",
                        "description": "最多运行多少秒，默认 10 秒",
                        "minimum": 1,
                        "maximum": 30,
                    },
                    "observation": {
                        "type": "string",
                        "description": "已有证据或刚完成的修改",
                    },
                    "purpose": {
                        "type": "string",
                        "description": "本次运行测试的目的",
                    },
                    "expected_evidence": {
                        "type": "string",
                        "description": "希望测试确认什么",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_acceptance_criteria",
            "description": (
                "根据用户需求登记可检查的验收条件。"
                "描述具体输入、操作和预期行为，不要凭空增加需求。"
                "登记条件不代表验证通过。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {
                                    "type": "string",
                                    "description": "唯一编号，例如 AC-1",
                                },
                                "description": {
                                    "type": "string",
                                    "description": "具体、可检查的预期行为",
                                },
                            },
                            "required": ["id", "description"],
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["items"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "bind_acceptance_test",
            "description": (
                "将已登记的验收条件关联到一个 unittest 测试。"
                "应先读取或编写测试，再提供准确的完整测试名称。"
                "关联不代表测试存在或验证通过。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "criterion_id": {
                        "type": "string",
                        "description": "已有验收条件编号，例如 AC-1",
                    },
                    "test_name": {
                        "type": "string",
                        "description": (
                            "完整测试名称：模块名.类名.方法名，"
                            "例如 test_cart.CartTests.test_total"
                        ),
                    },
                },
                "required": ["criterion_id", "test_name"],
                "additionalProperties": False,
            },
        },
    },
]



def safe_path(relative_path: str) -> Path:
    """把相对路径限制在项目目录内。"""
    target = (PROJECT_ROOT / relative_path).resolve()
    if PROJECT_ROOT not in target.parents and target != PROJECT_ROOT:
        raise ValueError("不允许访问项目目录之外的文件")
    return target


def list_files() -> dict[str, Any]:
    """列出项目目录下的所有文件，排除隐藏目录和虚拟环境。"""
    print("list_files 被调用")
    files = []
    for path in PROJECT_ROOT.rglob("*"):
        if not path.is_file():
            continue
        if any(part.startswith(".") for part in path.relative_to(PROJECT_ROOT).parts):
            continue
        if ".venv" in path.parts or "__pycache__" in path.parts:
            continue
        files.append(str(path.relative_to(PROJECT_ROOT)))
    return {"ok": True, "content": "\n".join(sorted(files)) or "项目中没有找到文件", "error": None}

def write_file(path: str, content: str) -> dict[str, Any]:
    """只允许在练习项目目录中创建新文件。"""
    try:
        target = safe_path(path)
        allowed_root = safe_path("练习项目")

        # 目标必须是练习目录内的文件。
        if allowed_root not in target.parents:
            raise ValueError("只允许在练习项目目录内创建文件")

        target.parent.mkdir(parents=True, exist_ok=True)

        # x 模式：创建新文件；文件已经存在时抛出异常。
        with target.open("x", encoding="utf-8") as file:
            file.write(content)

        return {
            "ok": True,
            "content": f"已创建文件：{target.relative_to(PROJECT_ROOT)}",
            "error": None,
        }

    except (OSError, UnicodeError, ValueError) as exc:
        return {
            "ok": False,
            "content": "",
            "error": f"{type(exc).__name__}: {exc}",
        }

def replace_text(
    path: str,
    old_text: str,
    new_text: str,
) -> dict[str, Any]:
    """在练习项目内精确替换一处文本。"""
    try:
        target = safe_path(path)
        allowed_root = safe_path("练习项目")

        if allowed_root not in target.parents:
            raise ValueError("只允许修改练习项目目录内的文件")

        if not old_text:
            raise ValueError("old_text 不能为空")

        if old_text == new_text:
            raise ValueError("新旧文本相同，无需修改")

        text = target.read_text(encoding="utf-8")
        count = text.count(old_text)

        if count == 0:
            raise ValueError("找不到旧文本，请重新读取文件并提供准确内容")

        if count > 1:
            raise ValueError(
                f"旧文本匹配了 {count} 处，请提供更多上下文以定位唯一位置"
            )

        updated = text.replace(old_text, new_text, 1)
        target.write_text(updated, encoding="utf-8")

        return {
            "ok": True,
            "content": f"已修改文件：{target.relative_to(PROJECT_ROOT)}",
            "error": None,
        }

    except (OSError, UnicodeError, ValueError) as exc:
        return {
            "ok": False,
            "content": "",
            "error": f"{type(exc).__name__}: {exc}",
        }

def read_file(path: str, start_line: int = 1, end_line: int = 100) -> dict[str, Any]:
    if start_line < 1 or end_line < start_line:
        return {"ok": False, "content": "", "error": "行号不合法：需要 1 ≤ start_line ≤ end_line"}

    try:
        target = safe_path(path)
        results = []
        with target.open("r", encoding="utf-8") as file:
            for number, line in enumerate(file, start=1):
                if number < start_line:
                    continue
                results.append(f"{number}: {line.rstrip(chr(10))}")
                if number >= end_line:
                    break
        print(f"read_file 被调用：path={path}, start_line={start_line}, end_line={end_line} ")
        return {"ok": True, "content": "\n".join(results) or "指定范围内没有内容", "error": None}
    except (OSError, UnicodeError, ValueError) as exc:
        # 失败返回结构化结果，让重复检测保留重试机会。
        return {"ok": False, "content": "", "error": f"{type(exc).__name__}: {exc}"}

def run_command(
    path: str,
    timeout_seconds: int = 10,
) -> dict[str, Any]:
    """运行练习项目中的 Python 文件，用于验证修改结果。"""
    try:
        target = safe_path(path)
        allowed_root = safe_path("练习项目")

        if allowed_root not in target.parents:
            raise ValueError("只允许运行练习项目目录内的文件")

        if target.suffix != ".py":
            raise ValueError("目前只允许运行 Python 文件")

        if timeout_seconds < 1 or timeout_seconds > 30:
            raise ValueError("超时时间必须在 1～30 秒之间")

        completed = subprocess.run(
            ["python", str(target)],
            cwd=str(PROJECT_ROOT),
            capture_output=True, #收集程序输出和错误。
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            timeout=timeout_seconds, #设置超时 防止练习程序无限运行。
        )

        output = "\n".join(
            part for part in [completed.stdout, completed.stderr] if part
        )

        if completed.returncode == 0:
            return {
                "ok": True,
                "exit_code": completed.returncode,
                "content": output[-5000:] or "程序运行成功，没有输出。",
                "error": None,
            }

        return {
            "ok": False,
            "exit_code": completed.returncode,
            "content": output[-5000:],
            "error": f"程序退出码：{completed.returncode}",
        }

    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            # 没有取得正常结束时的退出码，不要编造一个。
            "exit_code": None,
            "content": "",
            "error": f"运行超过 {timeout_seconds} 秒，已停止。",
        }
    except (OSError, UnicodeError, ValueError) as exc:
        return {
            "ok": False,
            "exit_code": None,
            "content": "",
            "error": f"{type(exc).__name__}: {exc}",
        }

def run_tests(path: str, timeout_seconds: int = 10) -> dict[str, Any]:
    """在指定目录中发现并运行 unittest 测试。"""
    try:
        target = safe_path(path)
        allowed_root = safe_path("练习项目")

        # 可以选择练习项目本身，或者它里面的子目录。
        if target != allowed_root and allowed_root not in target.parents:
            raise ValueError("只允许检查练习项目目录")

        if not target.is_dir():
            raise ValueError("path 必须是测试所在的目录")

        if not 1 <= timeout_seconds <= 30:
            raise ValueError("超时时间必须在 1～30 秒之间")

        completed = subprocess.run(
            [
                sys.executable,
                "-m",
                "unittest",
                "discover",
                "-v",
                "-s",
                str(target),
                "-p",
                "test_*.py",
            ],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            timeout=timeout_seconds,
        )

        output = "\n".join(
            part for part in [completed.stdout, completed.stderr] if part
        )

        # unittest 会输出类似：Ran 3 tests in 0.001s
        # 从完整输出中提取数量，再对展示内容做截断。
        match = re.search(
            r"^Ran (\d+) tests? in ",
            output,
            flags=re.MULTILINE,
        )

        # 没有识别到摘要时用 None，不能假装知道测试数量。
        tests_run = int(match.group(1)) if match else None
        passed_tests = []
        failed_tests = []

        for line in output.splitlines():
            passed_match = re.search(
                r"^(test_\w+) \(([\w.]+)\) \.\.\. ok$",
                line.strip(),
            )
            failed_match = re.search(
                r"^(test_\w+) \(([\w.]+)\) \.\.\. FAIL$",
                line.strip(),
            )

            if passed_match:
                method_name, full_name = passed_match.groups()
                passed_tests.append(full_name)

            elif failed_match:
                method_name, full_name = failed_match.groups()
                failed_tests.append(full_name)

        passed = completed.returncode == 0 and (
            tests_run is not None and tests_run > 0
        )

        if completed.returncode != 0:
            error = "测试执行失败，请查看输出"
        elif tests_run is None:
            error = "未能识别测试数量，不能确认验证通过"
        elif tests_run == 0:
            error = "没有执行任何测试，不能判定验证通过"
        else:
            error = None


        return {
            "ok": passed,
            "exit_code": completed.returncode,
            "tests_run": tests_run,
            "passed_tests": passed_tests,
            "failed_tests": failed_tests,
            "content": output[-5000:],
            "error": error,
        }

    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "exit_code": None,
            "tests_run": None,
            "content": "",
            "passed_tests": [],
            "failed_tests": [],
            "error": f"测试运行超过 {timeout_seconds} 秒",
        }

    except (OSError, UnicodeError, ValueError) as exc:
        return {
            "ok": False,
            "exit_code": None,
            "tests_run": None,
            "content": "",
            "passed_tests": [],
            "failed_tests": [],
            "error": f"{type(exc).__name__}: {exc}",
        }

def search_code(keyword: str) -> dict[str, Any]:
    results: list[str] = []
    for path in PROJECT_ROOT.rglob("*"):
        if not path.is_file() or path.name.startswith(".") or ".venv" in path.parts:
            continue
        try:
            for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if keyword.lower() in line.lower():
                    results.append(f"{path.relative_to(PROJECT_ROOT)}:{number}: {line[:300]}")
        except (UnicodeDecodeError, OSError):
            continue
    print(f"search_code 被调用：keyword={keyword}, 匹配行数={len(results)}")
    return {"ok": True, "content": "\n".join(results[:100]) or "没有找到匹配内容", "error": None}




def call_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if name == "list_files":
        return list_files()
    if name == "write_file":
        return write_file(
            path=arguments["path"],
            content=arguments["content"],
        )
    if name == "replace_text":
        return replace_text(
            path=arguments["path"],
            old_text=arguments["old_text"],
            new_text=arguments["new_text"],
        )
    if name == "read_file":
        return read_file(
            arguments["path"],
            arguments.get("start_line", 1),
            arguments.get("end_line", 100),
        )
    if name == "search_code":
        return search_code(arguments["keyword"])
    if name == "run_command":
        return run_command(
            path=arguments["path"],
            timeout_seconds=arguments.get("timeout_seconds", 10),
        )
    if name == "run_tests":
        return run_tests(
            path=arguments["path"],
            timeout_seconds=arguments.get("timeout_seconds", 10),
        )
    if name == "set_acceptance_criteria":
        return create_acceptance_criteria(arguments["items"])

    return {"ok": False, "content": "", "error": f"未知工具：{name}"}


def client() -> OpenAI:
    return OpenAI(
        api_key=os.environ["MODEL_API_KEY"],
        base_url=os.getenv("MODEL_BASE_URL", "https://api.openai.com/v1"),
        # 防止上游网络请求无限等待；教学版先设置 60 秒。
        timeout=60.0,
        max_retries=0,
    )

def run_agent(question: str) -> dict[str, Any]:
    # 不需要实时展示时，消费全部事件并取最终结果。
    for event in stream_agent(question):
        if event["type"] == "finished":
            return {
                "answer": event["answer"],
                "state": event["state"],
            }

    raise RuntimeError("Agent 没有返回结束事件")

def stream_agent(question: str, task_id: str | None = None):
    state = AgentState(goal=question)
    yield {
        "type": "started",
        "message": "开始调查",
    }
    yield {"type": "status", "status": "queued"}
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": (
                "你是一个代码问题调查 Agent。不要一开始就猜答案，要先收集证据。\n"
                "对于创建或修改代码的任务，先根据用户需求调用 "
                "set_acceptance_criteria 登记验收条件。\n"
                "验收条件要描述具体输入或操作，以及预期结果，"
                "不能只复述问题，也不能把未经确认的猜测当作需求。\n"
                "例如：用户要求计算两件单价10元的商品总价，"
                "验收条件应写成“两件商品单价均为10元时，总价应为20元”。\n"
                "需求不明确时先向用户澄清，不要自行编造预期结果。\n"
                "每轮最多调用一个工具。工具返回后，更新事实和假设。\n"
                "当证据足够时给出根因、修复建议和验证方式；否则继续调查。\n"
                "项目根目录是当前 demo 所在目录。"
                "调用工具时，如果可以，请提供 observation、purpose、expected_evidence，"
                "分别说明上一步观察、当前目的和预期证据。每项用一句话即可。\n"
                "如果可以，请提供 new_facts 和 updated_hypotheses。"
                "new_facts 表示本轮确认的事实，updated_hypotheses 表示当前待验证判断。"
                "它们都使用字符串数组，每项保持简短。"
            ),
        },
        {"role": "user", "content": question},
    ]

    max_steps = 8
    completed_calls: set[str] = set()
    for step in range(max_steps):
        # 每轮开始前检查取消标记。当前正在进行的模型请求不会被强制中断。
        if task_id:
            with cancelled_tasks_lock:
                if task_id in cancelled_tasks:
                    cancelled_tasks.discard(task_id)
                    yield {"type": "status", "status": "cancelled"}
                    yield {"type": "cancelled", "message": "任务已取消"}
                    return

        # 这是模型请求轮号，与工具执行步号不同。
        round_id = step + 1
        yield {"type": "status", "status": "waiting_model"}

        yield {
            "type": "model_started",
            "round": round_id,
        }

        model_started_at = time.perf_counter()

        response = client().chat.completions.create(
            model=os.environ["MODEL_NAME"], messages=messages, tools=TOOLS, tool_choice="auto"
        )

        yield {
            "type": "model_finished",
            "round": round_id,
            "duration_ms": round(
                (time.perf_counter() - model_started_at) * 1000,
                1,
            ),
        }


        message = response.choices[0].message
        messages.append(message.model_dump(exclude_none=True))

        if not message.tool_calls:

            if state.test_modified_after_baseline:
                # 修改后的测试不能继续使用旧 baseline 作为修复证据。
                state.validation_passed = False
                state.status = "未完成"
                state.stop_reason = "baseline 建立后测试发生变化，原验证证据已失效"

                yield {"type": "status", "status": "failed"}
                yield {
                    "type": "finished",
                    "answer": (
                        "测试文件在 baseline 建立后发生了修改，"
                        "因此不能确认修复已经通过验收。"
                        "需要在原始业务代码上运行修改后的测试，"
                        "重新建立 baseline，再验证修复。"
                    ),
                    "state": state.model_dump(),
                }
                return

            if (
                state.has_modified_file
                and state.acceptance_criteria
                and any(
                    criterion.status != "通过"
                    for criterion in state.acceptance_criteria
                )
            ):
                state.validation_passed = False
            # 如果修改过文件，但没有验证成功，不允许直接完成。
            if state.has_modified_file and not state.validation_passed:
                # 记录一次 harness 主动拦截。
                control_event = {
                    "type": "control_intervention",
                    "reason": "文件已经修改，但修改后没有验证通过，禁止直接完成。",
                    "required_action": "run_tests",
                }
                # 保存到后端历史，最终状态里也能看到。
                state.history.append(
                    "控制器拦截了模型的结束请求，要求运行脚本验证"
                )
                # 立即发送给前端，让页面显示这不是模型主动调用。
                yield control_event
                # 把控制要求放回对话，让模型继续工作。
                messages.append({
                    "role": "user",
                    "content": (
                        "你已经修改了文件，但修改后尚未通过测试。"
                        "请调用 run_tests，path 传入测试所在目录，执行相关测试。"
                        "测试失败时根据结果继续修复；"
                        "没有测试时应补充与用户需求相关的测试，不能把普通脚本运行成功当作验证通过。"
                        "不要删除测试或削弱断言来获得通过。"
                    ),
                })
                continue


            state.status = "完成"
            state.stop_reason = "模型认为已经获得足够信息"
            yield {"type": "status", "status": "completed"}
            yield {
                "type": "finished",
                "answer": message.content or "模型没有返回内容",
                "state": state.model_dump(),
            }
            return
        # 一条 assistant 消息可能包含多个工具调用。必须为每个调用都返回
        # 一个对应的 tool 消息，否则 API 会报“缺少工具输出”。
        for tool_call in message.tool_calls:
            # 加开始时间和步号 用来记录耗时
            step_id = len(state.tool_calls) + 1
            started_at = time.perf_counter()


            # 先初始化记录字段，参数解析失败也能留下完整轨迹。
            arguments = {}
            observation = purpose = expected_evidence = "模型未提供"
            new_facts = []
            updated_hypotheses = None
            is_duplicate = False
            try:
                arguments = json.loads(tool_call.function.arguments or "{}")
                if not isinstance(arguments, dict):
                    raise ValueError("工具参数必须是 JSON 对象")
                observation = arguments.pop("observation", "模型未提供")
                purpose = arguments.pop("purpose", "模型未提供")
                expected_evidence = arguments.pop("expected_evidence", "模型未提供")
                arguments.pop("reason", None)
                new_facts = arguments.pop("new_facts", [])
                updated_hypotheses = arguments.pop("updated_hypotheses", None)
                if updated_hypotheses is not None:
                    state.hypotheses = updated_hypotheses
                for fact in new_facts:
                    if fact not in state.facts:
                        state.facts.append(fact)


                yield {
                    "type": "tool_started",
                    "record": {
                        "step": step_id,
                        "tool": tool_call.function.name,
                        "arguments": dict(arguments),
                        "purpose": purpose,
                        "status": "执行中",
                    },
                }
                yield {"type": "status", "status": "running_tool"}

                signature = json.dumps(
                    {"tool": tool_call.function.name, "arguments": arguments},
                    sort_keys=True, ensure_ascii=False,
                )
                is_duplicate = signature in completed_calls
                if is_duplicate:
                    tool_result = {
                        "ok": False, "content": "",
                        "error": "本次任务已成功执行过相同调用，请利用已有结果或调整参数。",
                    }
                else:
                    tool_name = tool_call.function.name
                    if tool_name == "bind_acceptance_test":
                        # state 来自当前任务，不能由模型提供。
                        tool_result = bind_acceptance_test(
                            state=state,
                            criterion_id=arguments["criterion_id"],
                            test_name=arguments["test_name"],
                        )
                    else:
                        # 判断当前操作是否修改业务文件。
                        is_file_edit = tool_name in ("write_file", "replace_text")

                        path = arguments.get("path", "")
                        file_name = Path(path).name
                        is_test_file = file_name.startswith("test_")

                        needs_baseline = (
                            is_file_edit
                            and not is_test_file
                            and state.acceptance_criteria
                            and any(
                                criterion.baseline_status == "未执行"
                                for criterion in state.acceptance_criteria
                            )
                        )

                        if needs_baseline:
                            tool_result = {
                                "ok": False,
                                "content": "",
                                "error": "修改业务代码前必须先运行关联测试，建立 baseline 结果",
                            }
                            # 工具调用本身仍返回失败，同时单独发出控制器事件，
                            # 让前端和任务记录明确知道这是规则拦截。
                            yield {
                                "type": "control_intervention",
                                "reason": "修改业务代码前必须先运行关联测试，建立 baseline 结果。",
                                "required_action": "run_tests",
                            }
                        else:
                            tool_result = call_tool(tool_name, arguments)

                    if tool_name == "set_acceptance_criteria" and tool_result["ok"]:
                        # 把检查后的条件保存到当前任务。
                        state.acceptance_criteria = [
                            AcceptanceCriterion(**item)
                            for item in tool_result["content"]
                        ]

                    # 只有成功调用进入集合，失败调用仍可重试。
                    if tool_result["ok"]:
                        if tool_name in ("write_file", "replace_text"):
                            # 文件变化后，允许重新搜索和读取。
                            completed_calls.clear()
                        else:
                            completed_calls.add(signature)
                    if tool_name == "read_file" and tool_result["ok"]:
                        state.has_read_code = True

                    elif tool_name in ("write_file", "replace_text") and tool_result["ok"]:
                        edited_path = arguments.get("path", "")
                        edited_file_name = Path(edited_path).name

                        if edited_file_name.startswith("test_"):
                            if state.baseline_established:
                                state.test_modified_after_baseline = True
                                # 页面也不能继续显示旧的“通过”。
                                for criterion in state.acceptance_criteria:
                                    criterion.status = "证据不足"
                                    criterion.final_status = "无法判断"
                        else:
                            state.has_modified_file = True

                        state.has_run_validation = False
                        state.validation_passed = False

                    elif tool_name == "run_tests":
                        state.has_run_validation = True

                        passed_tests = tool_result.get("passed_tests", [])
                        failed_tests = tool_result.get("failed_tests", [])
                        is_baseline = not state.has_modified_file
                        if is_baseline:
                            state.test_modified_after_baseline = False

                        for criterion in state.acceptance_criteria:
                            if not criterion.test_name:
                                # 没有关联测试，无法证明这条要求。
                                result_status = "证据不足"

                            elif criterion.test_name in passed_tests:
                                result_status = "通过"

                            elif criterion.test_name in failed_tests:
                                result_status = "失败"

                            else:
                                # 有关联名称，但这次没有找到对应执行结果。
                                result_status = "证据不足"

                            if is_baseline:
                                # 阶段状态用“无法判断”，汇总状态用“证据不足”。
                                criterion.baseline_status = (
                                    "无法判断" if result_status == "证据不足" else result_status
                                )
                                # 修改前的结果不能直接作为最终通过依据。
                                criterion.status = "待验证"
                            else:
                                criterion.final_status = (
                                    "无法判断" if result_status == "证据不足" else result_status
                                )
                                criterion.status = result_status

                        if is_baseline:
                            # 至少一个关联测试取得了明确结果，才算建立过 baseline。
                            state.baseline_established = any(
                                criterion.baseline_status in ("通过", "失败")
                                for criterion in state.acceptance_criteria
                            )
                        # 测试变化后，final 通过也不能恢复旧 baseline 的效力。
                        if state.test_modified_after_baseline:
                            for criterion in state.acceptance_criteria:
                                criterion.status = "证据不足"

                        # 修改后，每条验收条件都明确通过，任务才算验证通过。
                        if state.acceptance_criteria:
                            state.validation_passed = (
                                not is_baseline
                                and not state.test_modified_after_baseline
                                and tool_result["ok"]
                                and all(
                                    criterion.status == "通过"
                                    for criterion in state.acceptance_criteria
                                )
                            )
                        else:
                            # 没有验收条件时，只能退回测试工具的整体结果。
                            state.validation_passed = False

            except Exception as exc:
                tool_result = {"ok": False, "content": "", "error": f"{type(exc).__name__}: {exc}"}

            # 包含参数处理、重复检测和工具执行，不包含等待模型的时间。
            duration_ms = round((time.perf_counter() - started_at) * 1000, 1)

            # API 的工具消息需要字符串，而内部使用字典判断成功或失败。
            result = json.dumps(tool_result, ensure_ascii=False)
            state.tool_calls.append({
                "step": step_id,
                "duration_ms": duration_ms,
                "status": (
                    "已拦截" if is_duplicate
                    else "成功" if tool_result["ok"]
                    else "失败"
                ),
                "tool": tool_call.function.name,
                "arguments": arguments,
                "ok": tool_result["ok"],
                "error": tool_result["error"],
                "is_duplicate": is_duplicate,
                "result_preview": result[:500],
                "result_length": len(result),
                "observation": observation,
                "purpose": purpose,
                "expected_evidence": expected_evidence,
                "new_facts": new_facts,
                "updated_hypotheses": updated_hypotheses,
            })
            yield {
                "type": "tool_result",
                "record": state.tool_calls[-1],
            }
            state.history.append(f"调用 {tool_call.function.name}({arguments})，成功={tool_result['ok']}")
            messages.append({"role": "tool", "tool_call_id": tool_call.id, "content": result})

    state.status = "未完成"
    state.stop_reason = f"达到最大调查轮数（{max_steps}）"
    yield {"type": "status", "status": "timeout"}
    yield {
        "type": "finished",
        "answer": "调查轮数已达到上限，请缩小问题范围后重试。",
        "state": state.model_dump(),
    }
    return
@app.post("/api/ask")
def ask(request: AskRequest):
    task_id = request.task_id or str(uuid.uuid4())

    def events():
        try:
            for event in stream_agent(request.question, task_id):
                # 每行一个 JSON，前端用换行区分事件。
                yield json.dumps(event, ensure_ascii=False) + "\n"
        except Exception as exc:
            yield json.dumps(
                {
                    "type": "error",
                    "message": f"{type(exc).__name__}: {exc}",
                },
                ensure_ascii=False,
            ) + "\n"

    return StreamingResponse(
        events(),
        media_type="application/x-ndjson",
    )


@app.post("/api/cancel/{task_id}")
def cancel_task(task_id: str):
    """教学版取消：标记任务，Agent 下一轮开始前会停止。"""
    with cancelled_tasks_lock:
        cancelled_tasks.add(task_id)
    return {"ok": True, "task_id": task_id, "message": "已请求取消任务"}

@app.get("/")
def home():
    return FileResponse(PROJECT_ROOT / "static" / "index.html")








