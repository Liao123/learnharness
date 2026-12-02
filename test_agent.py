# 阅读顺序：先看两个 test_ 方法，再看 tool_response，最后看 FakeMessage。
# 核心：run_agent 是真实代码；模型客户端和工具执行器被换成可控制的假对象。
# 本文件不会访问模型 API，也不会读取真实项目文件。

# Python 自带的测试框架，提供 assertTrue 等检查方法。
import unittest
# 创建能用 obj.name 访问属性的小对象，类似 JS 的 {name: ...}。
from types import SimpleNamespace
# patch 在测试期间替换指定函数，测试结束后自动恢复。
from unittest.mock import patch
import json
from app import run_agent, stream_agent, cancel_task, cancelled_tasks, cancelled_tasks_lock


class FakeMessage:
    """模拟 SDK 返回的模型消息。"""

    # 创建假消息：有 tool_calls 表示请求工具，有 content 表示直接回答。
    def __init__(self, tool_calls=None, content=None):
        self.tool_calls = tool_calls
        self.content = content

    # run_agent 会调用 message.model_dump(...)，所以假消息也提供这个方法。
    # 这里只模拟测试需要的字段，不是 SDK 序列化功能的完整实现。
    def model_dump(self, exclude_none=True):
        message = {"role": "assistant"}

        if self.content is not None:
            message["content"] = self.content

        # 把工具调用对象转换成字典，供 messages 对话历史保存。
        if self.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {
                        "name": call.function.name,
                        "arguments": call.function.arguments,
                    },
                }
                # 列表推导式：遍历每个 call，生成上面的一个字典。
                for call in self.tool_calls
            ]

        return message


def tool_response(call_id):
    """模拟模型请求一次 list_files。"""
    # 调用 ID 不同，但工具名和业务参数相同，因此仍属于重复动作。
    # arguments 是 JSON 字符串：run_agent 会用 json.loads 解析它。
    call = SimpleNamespace(
        id=call_id,
        function=SimpleNamespace(
            name="list_files",
            arguments="{}",
        ),
    )

    # 做成 response.choices[0].message 的形状，匹配 run_agent 的读取方式。
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=FakeMessage(tool_calls=[call]))
        ]
    )


def final_response():
    """模拟模型结束调查。"""
    return SimpleNamespace(
        choices=[
            SimpleNamespace(message=FakeMessage(content="调查结束"))
        ]
    )


# unittest 会自动运行这个类中所有以 test_ 开头的方法。
class AgentTests(unittest.TestCase):
    # 临时提供模型名称，只为满足 run_agent 读取环境变量的代码。
    @patch.dict("os.environ", {"MODEL_NAME": "test-model"})
    # 替换 app 模块里的 call_tool，阻止执行真实工具。
    @patch("app.call_tool")
    # 替换 app 模块里的 client，阻止创建真实模型客户端。
    # 装饰器从下往上注入参数：client 对应 mock_client，call_tool 对应 mock_call_tool。
    @patch("app.client")
    def test_successful_call_is_not_repeated(
        self, mock_client, mock_call_tool
    ):
        """成功后，同样的调用应被拦截。"""
        # client() 返回 mock_client.return_value（假客户端）。
        # 接着调用 .chat.completions.create()，按 side_effect 列表依次返回响应。
        # 第 1 轮请求工具，第 2 轮重复请求，第 3 轮回答并结束。
        mock_client.return_value.chat.completions.create.side_effect = [
            tool_response("call_1"),
            tool_response("call_2"),
            final_response(),
        ]

        # return_value：每次调用假工具，都固定返回下面这个成功结果。
        mock_call_tool.return_value = {
            "ok": True,
            "content": "app.py",
            "error": None,
        }

        # 运行真实 Agent 循环；它并不知道模型和工具已经被替换。
        result = run_agent("测试重复调用")
        # 取出 Agent 实际记录的执行轨迹，供后面的断言检查。
        records = result["state"]["tool_calls"]

        # 模型请求两次，但实际工具只执行一次。
        # call_count 是假工具实际被调用的次数；assertEqual 检查是否等于预期。
        self.assertEqual(mock_call_tool.call_count, 1)
        # assertFalse / assertTrue 分别要求值为假 / 真，否则报告测试失败。
        self.assertFalse(records[0]["is_duplicate"])
        self.assertTrue(records[1]["is_duplicate"])

    # 临时提供模型名称，只为满足 run_agent 读取环境变量的代码。
    @patch.dict("os.environ", {"MODEL_NAME": "test-model"})
    # 替换 app 模块里的 call_tool，阻止执行真实工具。
    @patch("app.call_tool")
    # 替换 app 模块里的 client，阻止创建真实模型客户端。
    # 装饰器从下往上注入参数：client 对应 mock_client，call_tool 对应 mock_call_tool。
    @patch("app.client")
    def test_failed_call_can_be_retried(
        self, mock_client, mock_call_tool
    ):
        """失败后，同样的调用仍允许重试。"""
        # client() 返回 mock_client.return_value（假客户端）。
        # 接着调用 .chat.completions.create()，按 side_effect 列表依次返回响应。
        # 第 1 轮请求工具，第 2 轮重复请求，第 3 轮回答并结束。
        mock_client.return_value.chat.completions.create.side_effect = [
            tool_response("call_1"),
            tool_response("call_2"),
            final_response(),
        ]

        # side_effect：假工具第 1 次返回失败，第 2 次返回成功。
        # 如果失败被误记成已完成，第二次就不会执行，下面的检查会发现问题。
        mock_call_tool.side_effect = [
            {
                "ok": False,
                "content": "",
                "error": "临时失败",
            },
            {
                "ok": True,
                "content": "app.py",
                "error": None,
            },
        ]

        # 运行真实 Agent 循环；它并不知道模型和工具已经被替换。
        result = run_agent("测试失败重试")
        # 取出 Agent 实际记录的执行轨迹，供后面的断言检查。
        records = result["state"]["tool_calls"]

        # 失败应允许重试，所以真实循环应调用假工具两次。
        self.assertEqual(mock_call_tool.call_count, 2)
        self.assertFalse(records[0]["ok"])
        self.assertTrue(records[1]["ok"])
        self.assertFalse(records[1]["is_duplicate"])

    @patch.dict("os.environ", {"MODEL_NAME": "test-model"})
    @patch("app.call_tool")
    @patch("app.client")
    def test_command_success_cannot_replace_tests(self, mock_client, mock_call_tool):
        """baseline 失败后，普通脚本成功仍不能代替 final 测试。"""
        def request_tool(call_id, name, arguments):
            call = SimpleNamespace(id=call_id, function=SimpleNamespace(
                name=name, arguments=json.dumps(arguments)))
            return SimpleNamespace(choices=[SimpleNamespace(
                message=FakeMessage(tool_calls=[call]))])

        mock_client.return_value.chat.completions.create.side_effect = [
            request_tool("criteria", "set_acceptance_criteria", {"items": [{"id": "AC-1", "description": "demo 可运行"}]}),
            request_tool("write_test", "write_file", {"path": "练习项目/test_demo.py", "content": "测试代码"}),
            request_tool("bind", "bind_acceptance_test", {"criterion_id": "AC-1", "test_name": "test_demo.DemoTests.test_addition"}),
            request_tool("baseline", "run_tests", {"path": "练习项目"}),
            request_tool("write_business", "write_file", {"path": "练习项目/demo.py", "content": "fixed"}),
            request_tool("command", "run_command", {"path": "练习项目/demo.py"}),
            final_response(),
            request_tool("final_tests", "run_tests", {"path": "练习项目"}),
            final_response(),
        ]
        mock_call_tool.side_effect = [
            {"ok": True, "content": [{"id": "AC-1", "description": "demo 可运行", "test_name": None, "status": "待验证", "baseline_status": "未执行", "final_status": "未执行"}], "error": None},
            {"ok": True, "content": "测试文件创建成功", "error": None},
            {"ok": False, "exit_code": 1, "tests_run": 1, "passed_tests": [], "failed_tests": ["test_demo.DemoTests.test_addition"], "content": "失败", "error": "测试失败"},
            {"ok": True, "content": "业务文件修改成功", "error": None},
            {"ok": True, "exit_code": 0, "content": "fixed", "error": None},
            {"ok": True, "exit_code": 0, "tests_run": 1, "passed_tests": ["test_demo.DemoTests.test_addition"], "failed_tests": [], "content": "通过", "error": None},
        ]
        events = list(stream_agent("创建代码并验证"))
        interventions = [e for e in events if e["type"] == "control_intervention"]
        self.assertEqual(len(interventions), 1)
        self.assertEqual(mock_call_tool.call_count, 6)
        self.assertEqual(events[-1]["type"], "finished")
        criterion = events[-1]["state"]["acceptance_criteria"][0]
        self.assertEqual(criterion["baseline_status"], "失败")
        self.assertEqual(criterion["final_status"], "通过")
        self.assertTrue(events[-1]["state"]["validation_passed"])


    @patch.dict("os.environ", {"MODEL_NAME": "test-model"})
    @patch("app.find_test")
    @patch("app.call_tool")
    @patch("app.client")
    def test_changed_test_invalidates_baseline(
        self, mock_client, mock_call_tool, mock_find_test
    ):
        """业务代码修改后再改测试，不能沿用旧 baseline 验收。"""
        def request_tool(call_id, name, arguments):
            call = SimpleNamespace(
                id=call_id,
                function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
            )
            return SimpleNamespace(choices=[
                SimpleNamespace(message=FakeMessage(tool_calls=[call]))
            ])

        test_name = "test_demo.DemoTests.test_addition"
        # 不读取真实文件；本测试只检查控制器的状态判断。
        mock_find_test.return_value = {
            "ok": True, "content": {"test_name": test_name}, "error": None,
        }
        mock_client.return_value.chat.completions.create.side_effect = [
            request_tool("criteria", "set_acceptance_criteria", {"items": [
                {"id": "AC-1", "description": "计算结果应符合要求"}
            ]}),
            request_tool("bind", "bind_acceptance_test", {
                "criterion_id": "AC-1", "test_name": test_name,
            }),
            request_tool("baseline", "run_tests", {"path": "练习项目"}),
            request_tool("edit_business", "replace_text", {
                "path": "练习项目/demo.py", "old_text": "旧实现", "new_text": "新实现",
            }),
            request_tool("edit_test", "replace_text", {
                "path": "练习项目/test_demo.py", "old_text": "旧断言", "new_text": "新断言",
            }),
            request_tool("final_tests", "run_tests", {"path": "练习项目"}),
            final_response(),
        ]
        # 绑定直接操作 state，不经过 call_tool；其余五次按顺序返回。
        mock_call_tool.side_effect = [
            {"ok": True, "content": [
                {"id": "AC-1", "description": "计算结果应符合要求"}
            ], "error": None},
            {"ok": False, "tests_run": 1, "passed_tests": [],
             "failed_tests": [test_name], "content": "测试失败", "error": "测试失败"},
            {"ok": True, "content": "业务代码已修改", "error": None},
            {"ok": True, "content": "测试已修改", "error": None},
            {"ok": True, "tests_run": 1, "passed_tests": [test_name],
             "failed_tests": [], "content": "测试通过", "error": None},
        ]

        events = list(stream_agent("修复计算问题"))
        self.assertEqual(mock_call_tool.call_count, 5)
        self.assertEqual(events[-1]["type"], "finished")
        state = events[-1]["state"]
        criterion = state["acceptance_criteria"][0]
        self.assertTrue(state["test_modified_after_baseline"])
        self.assertFalse(state["validation_passed"])
        self.assertEqual(criterion["status"], "证据不足")
        self.assertEqual(state["status"], "未完成")
        self.assertIn("证据已失效", state["stop_reason"])


    @patch.dict("os.environ", {"MODEL_NAME": "test-model"})
    @patch("app.find_test")
    @patch("app.call_tool")
    @patch("app.client")
    def test_test_change_before_business_edit_can_rebuild_baseline(
        self, mock_client, mock_call_tool, mock_find_test
    ):
        """原业务代码未变时，可以用调整后的测试重新建立 baseline。"""
        def request_tool(call_id, name, arguments):
            call = SimpleNamespace(
                id=call_id,
                function=SimpleNamespace(name=name, arguments=json.dumps(arguments)),
            )
            return SimpleNamespace(choices=[
                SimpleNamespace(message=FakeMessage(tool_calls=[call]))
            ])

        test_name = "test_demo.DemoTests.test_addition"
        mock_find_test.return_value = {
            "ok": True, "content": {"test_name": test_name}, "error": None,
        }
        mock_client.return_value.chat.completions.create.side_effect = [
            request_tool("criteria", "set_acceptance_criteria", {"items": [
                {"id": "AC-1", "description": "计算结果应符合要求"}
            ]}),
            request_tool("bind", "bind_acceptance_test", {
                "criterion_id": "AC-1", "test_name": test_name,
            }),
            request_tool("baseline", "run_tests", {"path": "练习项目"}),
            request_tool("edit_test", "replace_text", {
                "path": "练习项目/test_demo.py", "old_text": "旧断言", "new_text": "新断言",
            }),
            request_tool("rebuilt_baseline", "run_tests", {"path": "练习项目"}),
            request_tool("edit_business", "replace_text", {
                "path": "练习项目/demo.py", "old_text": "旧实现", "new_text": "新实现",
            }),
            request_tool("final_tests", "run_tests", {"path": "练习项目"}),
            final_response(),
        ]
        baseline_failure = {
            "ok": False, "tests_run": 1, "passed_tests": [],
            "failed_tests": [test_name], "content": "测试失败", "error": "测试失败",
        }
        mock_call_tool.side_effect = [
            {"ok": True, "content": [
                {"id": "AC-1", "description": "计算结果应符合要求"}
            ], "error": None},
            dict(baseline_failure),
            {"ok": True, "content": "测试已修改", "error": None},
            dict(baseline_failure),
            {"ok": True, "content": "业务代码已修改", "error": None},
            {"ok": True, "tests_run": 1, "passed_tests": [test_name],
             "failed_tests": [], "content": "测试通过", "error": None},
        ]

        events = []
        # 生成器每次发送工具结果时，检查当时的真实任务状态，
        # 确认证据先失效，再由新的 baseline 恢复，而非只检查最终结果。
        stream = stream_agent("修复计算问题")
        for event in stream:
            events.append(event)
            if event["type"] != "tool_result":
                continue
            record = event["record"]
            state = stream.gi_frame.f_locals["state"]
            if record["step"] == 4:
                self.assertTrue(state.test_modified_after_baseline)
                self.assertFalse(state.has_modified_file)
                self.assertFalse(state.validation_passed)
            elif record["step"] == 5:
                self.assertFalse(state.test_modified_after_baseline)
                self.assertTrue(state.baseline_established)
                self.assertEqual(state.acceptance_criteria[0].baseline_status, "失败")

        self.assertEqual(mock_call_tool.call_count, 6)
        self.assertEqual(events[-1]["type"], "finished")
        state = events[-1]["state"]
        criterion = state["acceptance_criteria"][0]
        self.assertFalse(state["test_modified_after_baseline"])
        self.assertEqual(criterion["baseline_status"], "失败")
        self.assertEqual(criterion["final_status"], "通过")
        self.assertTrue(state["validation_passed"])
        self.assertEqual(state["status"], "完成")


class CancellationTests(unittest.TestCase):
    """验证教学版取消：本轮可以跑完，下一轮不再请求模型。"""

    def setUp(self):
        # 每个测试使用自己的任务 ID，避免残留标记影响其他测试。
        self.task_id = "test-cancellation-task"
        self.addCleanup(self.clear_cancel_flag)
        self.clear_cancel_flag()

    def clear_cancel_flag(self):
        with cancelled_tasks_lock:
            cancelled_tasks.discard(self.task_id)

    @patch("app.client")
    def test_cancelled_task_does_not_request_model(self, mock_client):
        """调用取消处理函数后，Agent 应停止，不访问模型。"""
        response = cancel_task(self.task_id)
        self.assertTrue(response["ok"])

        # list 消费生成器，收集它依次发出的所有事件。
        events = list(stream_agent("测试取消", self.task_id))
        self.assertEqual(
            [event["type"] for event in events],
            ["started", "status", "status", "cancelled"],
        )
        mock_client.assert_not_called()
        self.assertNotIn(self.task_id, cancelled_tasks)

    @patch.dict("os.environ", {"MODEL_NAME": "test-model"})
    @patch("app.client")
    def test_uncancelled_task_finishes(self, mock_client):
        """有任务 ID 但没有取消标记时，应正常请求模型并完成。"""
        mock_client.return_value.chat.completions.create.return_value = final_response()
        events = list(stream_agent("正常调查", self.task_id))

        self.assertEqual(
            [event["type"] for event in events],
            [
                "started", "status", "status",
                "model_started", "model_finished", "status", "finished",
            ],
        )
        self.assertEqual(events[-1]["state"]["status"], "完成")
        mock_client.return_value.chat.completions.create.assert_called_once()


# 直接运行 python test_agent.py 时启动测试；被 import 时不启动。
if __name__ == "__main__":
    unittest.main()


