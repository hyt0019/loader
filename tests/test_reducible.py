"""「可少装」：装不下时只少装勾选的货物，其余货物保证全部装下；以及标准版加长的块束搜索。"""
import io
import json
import sys
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from packer_pro import ContainerPacker  # noqa: E402
from planner_core import (build_cargo_xlsx, build_json_bytes, constraint_labels,  # noqa: E402
                          default_reducible, load_plan_into_packer, parse_cargo_xlsx,
                          rows_reducible, run_packing, saved_plan_form_data)
from test_enhanced_packing import assert_valid_plan  # noqa: E402

CUBE = (1000, 1000, 1000)
# 7 个 0.5 m 大方块 + 20 个 0.25 m 小方块，体积超过集装箱：
# 尽量装满时两种都会少装；只许少装大方块时装 5 大 20 小，只许少装小方块时装 7 大 8 小。
BIG_SMALL = [(500, 500, 500, 7, 10.0, '0'), (250, 250, 250, 20, 1.0, '1')]
LIMITS = (150, 400)


def counts(packer):
    c = Counter(info['input_order'] for info in packer.box_colors)
    return [c.get(i, 0) for i in range(len(packer.boxes))]


class ReducibleStandardTests(unittest.TestCase):
    def test_only_flexible_kind_is_short(self):
        for reducible, expected in (([True, False], [5, 20]), ([False, True], [7, 8])):
            with self.subTest(reducible=reducible):
                packer = ContainerPacker(CUBE, BIG_SMALL, gap_limits=LIMITS, reducible=reducible)
                fits, message = packer.pack()
                self.assertFalse(fits)
                self.assertEqual(counts(packer), expected)
                self.assertEqual(packer.reduce_status, 'applied')
                self.assertIn('只少装了', message)
                assert_valid_plan(self, packer)

    def test_without_flags_or_all_flagged_nothing_changes(self):
        reference = ContainerPacker(CUBE, BIG_SMALL, gap_limits=LIMITS)
        reference.pack()
        for reducible in (None, [False, False], [True, True]):
            with self.subTest(reducible=reducible):
                packer = ContainerPacker(CUBE, BIG_SMALL, gap_limits=LIMITS, reducible=reducible)
                packer.pack()
                self.assertEqual(packer.packing_plan, reference.packing_plan)
                self.assertIsNone(packer.reduce_status)

    def test_flags_do_not_matter_when_everything_fits(self):
        boxes = [(500, 500, 500, 4, 10.0, '0'), (250, 250, 250, 16, 1.0, '1')]
        plans = []
        for reducible in (None, [False, True]):
            packer = ContainerPacker(CUBE, boxes, gap_limits=LIMITS, reducible=reducible)
            fits, _ = packer.pack()
            self.assertTrue(fits)
            self.assertIsNone(packer.reduce_status)
            plans.append(packer.packing_plan)
        self.assertEqual(plans[0], plans[1])

    def test_falls_back_to_fullest_plan_when_rule_is_impossible(self):
        # 两个 0.6 m 方块本身就放不进 1 m 的立方体，只许少装小方块做不到
        boxes = [(600, 600, 600, 2, 10.0, '0'), (300, 300, 300, 5, 1.0, '1')]
        reference = ContainerPacker(CUBE, boxes)
        reference.pack()
        packer = ContainerPacker(CUBE, boxes, reducible=[False, True])
        fits, message = packer.pack()
        self.assertFalse(fits)
        self.assertEqual(packer.reduce_status, 'impossible')
        self.assertTrue(message.startswith('就算「类别2（0.3×0.3×0.3 m）」一件不装'))
        self.assertEqual(packer.packing_plan, reference.packing_plan)

    def test_standard_is_repeatable(self):
        plans = []
        for _ in range(2):
            packer = ContainerPacker(CUBE, BIG_SMALL, gap_limits=LIMITS, reducible=[True, False])
            packer.pack()
            plans.append(list(packer.packing_plan))
        self.assertEqual(plans[0], plans[1])

    def test_manual_mode_ignores_flags(self):
        plans = []
        for reducible in (None, [True, False]):
            packer = ContainerPacker(CUBE, BIG_SMALL, bottom_metric='manual', priority=[1, 0],
                                     reducible=reducible)
            packer.pack()
            plans.append(packer.packing_plan)
            self.assertIsNone(packer.reduce_status)
        self.assertEqual(plans[0], plans[1])


class ReducibleEnhancedTests(unittest.TestCase):
    def test_enhanced_only_reduces_flexible_kind(self):
        packer = ContainerPacker(CUBE, BIG_SMALL, gap_limits=LIMITS, reducible=[True, False])
        fits, message, stats = packer.pack_enhanced(time_budget=10, verbose=False)
        self.assertFalse(fits)
        self.assertEqual(counts(packer)[1], 20)
        self.assertEqual(stats['placed'], len(packer.packing_plan))
        self.assertEqual(packer.reduce_status, 'applied')
        assert_valid_plan(self, packer)


class StandardSearchTests(unittest.TestCase):
    def test_standard_fits_tight_no_flip_customer_list(self):
        """20GP、全部禁止倒放：原先标准版只搜 100 次，DN20 基表少装 7 件；现在全部装下。"""
        boxes = [(270, 260, 200, 40, 0, '1'), (485, 400, 85, 573, 0, '1'),
                 (1250, 1050, 1350, 9, 0, '2'), (600, 260, 370, 44, 0, '1')]
        packer = ContainerPacker((5800, 2350, 2350), boxes, no_flip=[True] * 4, gap_limits=LIMITS)
        fits, message = packer.pack()
        self.assertTrue(fits, message)
        self.assertEqual(counts(packer), [40, 573, 9, 44])
        assert_valid_plan(self, packer)


class ReducibleDataTests(unittest.TestCase):
    ROWS = [
        {'l': 0.5, 'w': 0.5, 'h': 0.5, 'n': 7, 'wt': 10, 'type': '木箱', 'desc': '大件', 'reducible': True},
        {'l': 0, 'w': 0.5, 'h': 0.5, 'n': 3, 'wt': 1, 'type': '纸箱', 'reducible': True},  # 无效行
        {'l': 0.25, 'w': 0.25, 'h': 0.25, 'n': 20, 'wt': 1, 'type': '纸箱', 'desc': '小件'},
    ]

    def test_default_is_last_kind(self):
        self.assertEqual(default_reducible([False, False, False], 3), ([False, False, True], True))
        self.assertEqual(default_reducible(None, 2), ([False, True], True))
        self.assertEqual(default_reducible([True, False], 2), ([True, False], False))
        self.assertEqual(default_reducible([], 0), ([], False))

    def test_rows_reducible_skips_invalid_rows(self):
        self.assertEqual(rows_reducible(self.ROWS), [True, False])

    def test_run_packing_defaults_to_last_kind(self):
        packer, fits, message, _ = run_packing(CUBE, BIG_SMALL, 100, 'standard', 10)
        self.assertFalse(fits)
        self.assertEqual(counts(packer), [7, 8])
        self.assertTrue(packer.reduce_default)
        self.assertTrue(message.startswith('没有勾选「可少装」，默认只少装清单最后一种'))
        self.assertIn('只少装最后一种', constraint_labels(packer=packer))
        packer, _, message, _ = run_packing(CUBE, BIG_SMALL, 100, 'standard', 10,
                                            reducible=[True, False])
        self.assertEqual(counts(packer), [5, 20])
        self.assertFalse(packer.reduce_default)
        self.assertIn('可少装', constraint_labels(packer=packer))

    def test_flags_survive_json_plan_and_cargo_xlsx(self):
        packer, _, _, _ = run_packing(CUBE, BIG_SMALL, 100, 'standard', 10, reducible=[True, False])
        plan = json.loads(build_json_bytes(packer))
        self.assertEqual([box[10] for box in plan['boxes']], [True, False])
        restored = load_plan_into_packer(plan)
        self.assertEqual(saved_plan_form_data(restored)['reducible'], [True, False])

        data = parse_cargo_xlsx(io.BytesIO(build_cargo_xlsx(CUBE, self.ROWS)))
        self.assertEqual(data['reducible'], [True, False])


if __name__ == '__main__':
    unittest.main()
