import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

from cart import total


class TestCartTotal(unittest.TestCase):
    def test_total_for_unit_price_10_and_quantity_3(self):
        self.assertEqual(total(10, 3), 30)


if __name__ == "__main__":
    unittest.main()
