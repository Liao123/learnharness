# test_tools.py
import unittest

from app import call_tool, list_files, read_file
from app import (
    AgentState,
    AcceptanceCriterion,
    bind_acceptance_test,
)

class ToolTests(unittest.TestCase):
    def test_read_existing_file(self):
        """正常文件应读取成功，并带行号。"""
        result = read_file("app.py", 1, 5)

        self.assertTrue(result["ok"])
        self.assertIsNone(result["error"])
        self.assertTrue(result["content"].startswith("1: "))
        self.assertEqual(len(result["content"].splitlines()), 5)

    def test_read_missing_file(self):
        """文件不存在时，应返回失败而不是让程序崩溃。"""
        result = read_file("__missing_for_test__.py")

        self.assertFalse(result["ok"])
        self.assertEqual(result["content"], "")
        self.assertIsInstance(result["error"], str)

    def test_invalid_line_range(self):
        """非法行号应被拒绝。"""
        result = read_file("app.py", 0, 5)

        self.assertFalse(result["ok"])
        self.assertIsNotNone(result["error"])

    def test_path_outside_project(self):
        """不能读取项目外的文件。"""
        result = read_file("../outside.txt")

        self.assertFalse(result["ok"])
        self.assertIn("不允许访问", result["error"])

    def test_list_files(self):
        """文件列表应包含入口文件，并排除虚拟环境和缓存。"""
        result = list_files()
        paths = result["content"].splitlines()

        self.assertTrue(result["ok"])
        self.assertIn("app.py", paths)

        for path in paths:
            self.assertNotIn(".venv", path)
            self.assertNotIn("__pycache__", path)

    def test_unknown_tool(self):
        """未知工具应返回明确失败。"""
        result = call_tool("unknown_tool", {})

        self.assertFalse(result["ok"])
        self.assertIn("未知工具", result["error"])

        def test_bind_existing_acceptance_test(self):
            """真实存在的测试可以关联。"""
            state = AgentState(goal="测试验收条件")
            state.acceptance_criteria.append(
                AcceptanceCriterion(
                    id="AC-1",
                    description="total(10, 3) 应返回 30",
                )
            )

            result = bind_acceptance_test(
                state,
                "AC-1",
                "test_cart.TestCartTotal.test_total_for_unit_price_10_and_quantity_3",
            )

            self.assertTrue(result["ok"])
            self.assertEqual(
                state.acceptance_criteria[0].test_name,
                "test_cart.TestCartTotal.test_total_for_unit_price_10_and_quantity_3",
            )
            self.assertEqual(
                state.acceptance_criteria[0].status,
                "待验证",
            )

    def test_bind_missing_test_is_rejected(self):
        """不存在的测试不能关联。"""
        state = AgentState(goal="测试验收条件")
        state.acceptance_criteria.append(
            AcceptanceCriterion(
                id="AC-1",
                description="total(10, 3) 应返回 30",
            )
        )

        result = bind_acceptance_test(
            state,
            "AC-1",
            "test_cart.TestCartTotal.test_not_exist",
        )

        self.assertFalse(result["ok"])
        self.assertIsNone(
            state.acceptance_criteria[0].test_name
        )

    def apply_test_result(self, criteria, tool_result):
        passed_tests = tool_result.get("passed_tests", [])
        failed_tests = tool_result.get("failed_tests", [])

        for criterion in criteria:
            if not criterion.test_name:
                criterion.status = "证据不足"
            elif criterion.test_name in passed_tests:
                criterion.status = "通过"
            elif criterion.test_name in failed_tests:
                criterion.status = "失败"
            else:
                criterion.status = "证据不足"

    def test_each_acceptance_criterion_matches_its_own_test(self):
        """每条验收条件只根据自己绑定的测试更新。"""
        criteria = [
            AcceptanceCriterion(
                id="AC-1",
                description="加法正确",
                test_name="test_math.MathTests.test_add",
            ),
            AcceptanceCriterion(
                id="AC-2",
                description="减法正确",
                test_name="test_math.MathTests.test_subtract",
            ),
        ]

        self.apply_test_result(
            criteria,
            {
                "passed_tests": [
                    "test_math.MathTests.test_add",
                ],
                "failed_tests": [
                    "test_math.MathTests.test_subtract",
                ],
            },
        )

        self.assertEqual(criteria[0].status, "通过")
        self.assertEqual(criteria[1].status, "失败")

if __name__ == "__main__":
    unittest.main()
