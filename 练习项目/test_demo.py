import unittest


class DemoTests(unittest.TestCase):
    def test_addition(self):
        # 检查实际结果是否等于预期结果。
        self.assertEqual(1 + 3, 4)