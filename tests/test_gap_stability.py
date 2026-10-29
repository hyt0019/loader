"""装载稳定性：侧面空隙检查，以及全部装得下时取侧面空隙最小的方案（含「凑满宽度」）。

运行：python -m unittest discover -s tests
"""
import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from block_engine import gap_exposure, gap_report  # noqa: E402
from packer_pro import ContainerPacker  # noqa: E402
from planner_core import (build_excel_bytes, build_json_bytes, gap_stats,  # noqa: E402
                          load_saved_plan, run_packing)
from test_stacking_rules import CONTAINER_20GP, assert_rules_hold  # noqa: E402

# 客户 HT2633B 清单（20 尺柜，按重量严格执行）：原方案把防磁环摆成 8 排共 2.16 m，贴侧壁剩
# 0.19 m 宽的一长条，里面只放了几件矮货，旁边 2.3 m 高的防磁环侧面整片悬空。
HT2633B = [
    (600, 260, 370, 228, 23.0, '1'),   # DN20 防水执行器（禁止倒放）
    (365, 365, 350, 3, 10.0, '1'),     # 方形密封圈（不可压）
    (320, 280, 160, 19, 15.0, '1'),    # 7 种螺钉
    (350, 280, 350, 139, 12.0, '1'),   # 电池（禁止倒放）
    (270, 260, 200, 750, 80.0, '1'),   # 防磁环
    (400, 320, 170, 2, 5.0, '0'),      # 电机密封圈（不可压）
]
HT2633B_OPTIONS = dict(no_flip=[True, False, False, True, False, False],
                       no_stack=[False, True, False, False, False, True],
                       bottom_metric='weight', strict_stack=True)
LIMITS = (150, 400)


def exposure_m2(packer):
    return gap_exposure(packer.container, packer.packing_plan, *LIMITS) / 1e6


class GapMetricTests(unittest.TestCase):
    def test_strip_along_side_wall(self):
        container = (1000, 1000, 1000)
        wide = [(0, 0, 0, 1000, 800, 1000)]   # 侧壁方向留 0.2 m
        self.assertEqual(gap_exposure(container, wide, *LIMITS), 1000 * 1000)
        self.assertEqual(gap_report(container, wide, *LIMITS),
                         {'side_count': 1, 'side_max': 200, 'end_count': 0, 'end_max': 0})
        narrow = [(0, 0, 0, 1000, 900, 1000)]  # 只留 0.1 m：不超过参考值
        self.assertEqual(gap_exposure(container, narrow, *LIMITS), 0)

    def test_only_the_exposed_part_counts(self):
        # 高 1 m 的货旁边有一件 0.4 m 高的矮货：只有上面 0.6 m 的侧面悬空
        container = (1000, 1000, 1000)
        boxes = [(0, 0, 0, 1000, 500, 1000), (0, 500, 0, 1000, 500, 400)]
        self.assertEqual(gap_exposure(container, boxes, *LIMITS), 1000 * 600)

    def test_end_direction_uses_its_own_limit(self):
        container = (2000, 1000, 1000)
        boxes = [(0, 0, 0, 1700, 1000, 1000)]  # 两端方向留 0.3 m，不超过 0.4 m
        self.assertEqual(gap_exposure(container, boxes, *LIMITS), 0)
        boxes = [(0, 0, 0, 1500, 1000, 1000)]  # 留 0.5 m
        self.assertEqual(gap_report(container, boxes, *LIMITS)['end_max'], 500)

    def test_thin_slot_is_not_a_gap(self):
        # 两件货之间沿长度方向只有 30 mm 的缝，上面整排货的侧面正对着这条缝：缝太窄，不算悬空
        container = (2030, 2000, 1000)
        boxes = [(0, 0, 0, 1000, 1000, 1000), (1030, 0, 0, 1000, 1000, 1000),
                 (0, 1000, 0, 2030, 1000, 1000)]
        self.assertEqual(gap_exposure(container, boxes, *LIMITS), 0)


class StabilitySearchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.plain = ContainerPacker(CONTAINER_20GP, HT2633B, **HT2633B_OPTIONS)
        cls.plain.pack()
        cls.stable = ContainerPacker(CONTAINER_20GP, HT2633B, gap_limits=LIMITS, **HT2633B_OPTIONS)
        cls.stable.pack()
        cls.filled = ContainerPacker(CONTAINER_20GP, HT2633B, gap_limits=LIMITS, fill_rows=True,
                                     **HT2633B_OPTIONS)
        cls.filled.pack()

    def test_everything_still_fits_and_rules_hold(self):
        for packer in (self.plain, self.stable, self.filled):
            self.assertEqual(len(packer.packing_plan), packer.total_units)
            assert_rules_hold(self, packer)

    def test_long_strip_along_the_wall_is_gone(self):
        before, after, filled = (exposure_m2(p) for p in (self.plain, self.stable, self.filled))
        self.assertGreater(before, 6.0)
        self.assertLess(after, before / 2)
        self.assertLess(filled, after)  # 「凑满宽度」不会更差，这份清单明显更好
        self.assertLess(filled, 1.5)

    def test_standard_mode_is_repeatable(self):
        again = ContainerPacker(CONTAINER_20GP, HT2633B, gap_limits=LIMITS, fill_rows=True, **HT2633B_OPTIONS)
        again.pack()
        self.assertEqual(again.packing_plan, self.filled.packing_plan)

    def test_nothing_changes_when_not_everything_fits(self):
        boxes = [(300, 300, 300, 50, 10.0, '0'), (450, 200, 250, 30, 5.0, '0')]
        plans = []
        for gaps in (None, LIMITS):
            packer = ContainerPacker((1000, 1000, 1000), boxes, gap_limits=gaps, fill_rows=bool(gaps))
            fits, _ = packer.pack()
            self.assertFalse(fits)
            plans.append(packer.packing_plan)
        self.assertEqual(plans[0], plans[1])

    def test_enhanced_is_not_worse_than_standard(self):
        packer = ContainerPacker(CONTAINER_20GP, HT2633B, gap_limits=LIMITS, fill_rows=True, **HT2633B_OPTIONS)
        fits, _, _ = packer.pack_enhanced(time_budget=10, verbose=False)
        self.assertTrue(fits)
        assert_rules_hold(self, packer)
        self.assertLessEqual(exposure_m2(packer), exposure_m2(self.filled) + 1e-9)


class GapReportTests(unittest.TestCase):
    def test_run_packing_reports_gaps_and_plan_keeps_limits(self):
        boxes = [(1000, 1000, 1000, 2, 10.0, '1')]
        packer, fits, _, stats = run_packing((2000, 2000, 1000), boxes, 100, 'standard', 10,
                                             gap_limits=(200, 500))
        self.assertTrue(fits)
        self.assertEqual(stats['gaps'], {'side_limit': 0.2, 'end_limit': 0.5, 'side_count': 2,
                                         'side_max': 1.0, 'end_count': 0, 'end_max': 0.0})
        plan = json.loads(build_json_bytes(packer))
        self.assertEqual(plan['gap_limits'], [0.2, 0.5])
        loaded, _ = load_saved_plan('plan.json', json.dumps(plan).encode('utf-8'))
        self.assertEqual(loaded.gap_limits, (200, 500))
        self.assertEqual(gap_stats(loaded), stats['gaps'])
        # Excel 汇总写出检查结果，再导入 XLSX 方案时取回参考值
        excel = build_excel_bytes(packer, stats)
        from openpyxl import load_workbook
        summary = {row[0]: row[1] for row in load_workbook(io.BytesIO(excel))['汇总'].iter_rows(values_only=True)}
        self.assertEqual(summary['侧壁方向空隙'], '2 件超过 0.2 m（最大 1.00 m）')
        self.assertEqual(summary['两端方向空隙'], '全部不超过 0.5 m')
        reloaded, _ = load_saved_plan('plan.xlsx', excel)
        self.assertEqual(reloaded.gap_limits, (200, 500))

    def test_old_plan_uses_default_limits(self):
        boxes = [(1000, 1000, 1000, 1, 10.0, '1')]
        packer, _, _, _ = run_packing((2000, 1000, 1000), boxes, 100, 'standard', 10)
        plan = json.loads(build_json_bytes(packer))
        del plan['gap_limits']
        loaded, _ = load_saved_plan('plan.json', json.dumps(plan).encode('utf-8'))
        self.assertEqual(gap_stats(loaded)['end_limit'], 0.4)
        self.assertEqual(gap_stats(loaded)['end_count'], 1)


if __name__ == '__main__':
    unittest.main()
