# -*- coding: utf-8 -*-
"""块构建 + 极大空闲空间 + 束搜索（block-building beam search）。

思路来自单箱装载问题（single container loading problem）的主流方法：
Fanslau & Bortfeldt (2010) CLTRS、Zhu & Lim (2012) ID-GLA、Araya & Riff (2014) BSG。

- 简单块：同一类、同一朝向的货物拼成 nx×ny×nz 的整齐长方体，成块摆放；
- 组合块：两个块沿长、宽或高拼接，外包长方体至少 99.5% 被货物填满时成为一个更大的块，
  可以把尺寸相近的不同货物拼在一起（种类多、每种件数少时尤其有用）；
- 空间：柜内剩余空间用相互重叠的「极大空闲空间」表示，放块后按差集更新，不漏可放位置；
- 选择：每步取离柜角最近的空间，在该角放「体积大、留下无用缝隙少」的块；
- 搜索：束搜索每层保留若干部分方案，按贪心补全后的装载体积排序；束宽逐轮加倍，
  时间到即返回目前最好的方案（时间越长结果越好）。

所有坐标为整数毫米。支撑规则（与几何内核一致）：非落地货物的底面中心必须落在
下方接触面的凸包内部，即重心有支撑、不会悬空倾倒。

叠放规则（可选，与几何内核一致）：每类货物带一个叠放属性 (比较值, 不可压)。
「不可压」的货物顶上不能放任何货物；比较值（重量或密度）不为 None 时，
上层货物的比较值不得大于它直接压着的任何一件货物。比较值为 None 的货物不参与比较。

装载稳定性（可选）：货物全部装得下时，继续搜索并取侧面空隙最小的方案——每件货物的侧面
前方空出多远才碰到别的货物或柜壁，侧壁方向（沿宽）与两端方向（沿长）各有一个参考值，
超出部分的侧面面积越小越稳。「凑满宽度」时额外生成少排几排、让剩下的宽度 / 长度
恰好能被剩余货物拼满的块。

块的内部表示：
  comps  = ((dx, dy, dz, a, b, c, nx, ny, nz, kind), ...)  相对块原点的若干简单子块
  counts = ((kind, 件数), ...)
候选块  = (评分, 体积, 并列次序, bx, by, bz, comps, counts)
"""
import time
from bisect import bisect_left, bisect_right
from operator import itemgetter

import numpy as np

# 填充顺序：先沿哪个轴排满（0=长 x，1=宽 y，2=高 z），得到不同形状的简单块
_FILL_ORDERS = ((0, 1, 2), (0, 2, 1), (1, 0, 2), (1, 2, 0), (2, 0, 1), (2, 1, 0))
# 按 (评分, 体积, 并列次序) 从大到小排序；简单块的并列次序为 (类别, 朝向, 件数排布)，
# 与最初版本完全一致，组合块在并列时排在简单块之后
_SCORE = itemgetter(0, 1, 2)
_GENERAL_TIE = (-1,)


# --------------------------------------------------------------------------- #
#                               支撑判断                                       #
# --------------------------------------------------------------------------- #
def _strictly_inside_hull(px, py, points):
    """点是否严格位于点集凸包内部（Andrew 单调链，整数精确计算）。"""
    pts = sorted(set(points))
    if len(pts) < 3:
        return False

    def cross(o, a, b):
        return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])

    lower = []
    for p in pts:
        while len(lower) >= 2 and cross(lower[-2], lower[-1], p) <= 0:
            lower.pop()
        lower.append(p)
    upper = []
    for p in reversed(pts):
        while len(upper) >= 2 and cross(upper[-2], upper[-1], p) <= 0:
            upper.pop()
        upper.append(p)
    hull = lower[:-1] + upper[:-1]  # 逆时针
    if len(hull) < 3:
        return False
    point = (px, py)
    for i in range(len(hull)):
        if cross(hull[i], hull[(i + 1) % len(hull)], point) <= 0:
            return False
    return True


def center_supported(x, y, l, w, rects):
    """底面中心是否被支撑：rects 为顶面恰好在本箱底面高度的矩形 (x1, y1, x2, y2)。

    中心点必须严格落在所有接触区域的凸包内部（横跨两箱的接缝也算有支撑）。
    坐标乘 2 后比较，避免奇数尺寸的半毫米中心。
    """
    cx, cy = 2 * x + l, 2 * y + w
    xe, ye = x + l, y + w
    corners = None
    for x1, y1, x2, y2 in rects:
        ix1 = x1 if x1 > x else x
        ix2 = x2 if x2 < xe else xe
        if ix2 <= ix1:
            continue
        iy1 = y1 if y1 > y else y
        iy2 = y2 if y2 < ye else ye
        if iy2 <= iy1:
            continue
        if 2 * ix1 < cx < 2 * ix2 and 2 * iy1 < cy < 2 * iy2:
            return True
        if corners is None:
            corners = []
        corners += ((2 * ix1, 2 * iy1), (2 * ix2, 2 * iy1), (2 * ix2, 2 * iy2), (2 * ix1, 2 * iy2))
    if corners is None or len(corners) < 8:
        return False
    return _strictly_inside_hull(cx, cy, corners)


# --------------------------------------------------------------------------- #
#                               叠放规则                                       #
# --------------------------------------------------------------------------- #
FREE_STACK = (None, False)  # 不受叠放规则限制的货物


def can_stack(upper, lower):
    """叠放属性为 upper 的货物能否直接压在属性为 lower 的货物上。

    属性 = (比较值或 None, 不可压)。比较值相等时允许（同一种货可以互相叠放）；
    任一方没有比较值（如未填重量）时不比较。
    """
    if lower[1]:
        return False
    if upper[0] is None or lower[0] is None:
        return True
    return upper[0] <= lower[0] * (1 + 1e-9)


def stack_rank(attr):
    """自下而上的叠放次序：可压的在下、不可压的在顶；比较值大的在下。"""
    return (attr[1], -attr[0] if attr[0] is not None else float('-inf'))


def _overlap(ax1, ay1, ax2, ay2, bx1, by1, bx2, by2):
    return ax1 < bx2 and bx1 < ax2 and ay1 < by2 and by1 < ay2


# --------------------------------------------------------------------------- #
#                           侧面空隙（装载稳定性）                              #
# --------------------------------------------------------------------------- #
SLOT_IGNORE = 100           # 垂直于测量方向比这还窄的缝（mm）货物挤不进去，不算空隙
GAP_GRID_CELLS = 2_000_000  # 压缩网格的格数上限；超过时把坐标取整到更粗的精度


def _free_runs(occ, sizes, axis, reverse=False):
    """沿 axis 正向（reverse=True 时反向）：从每一格起到第一个有货的格（或柜壁）的空隙长度，有货的格为 0。"""
    occ = np.moveaxis(occ, axis, 0)
    runs = np.zeros(occ.shape, dtype=np.int32)
    run = np.zeros(occ.shape[1:], dtype=np.int32)
    order = range(occ.shape[0]) if reverse else range(occ.shape[0] - 1, -1, -1)
    for i in order:
        run = np.where(occ[i], 0, run + sizes[i])
        runs[i] = run
    return np.moveaxis(runs, 0, axis)


class _GapField:
    """按货物边界压缩的占用网格，以及沿长 / 宽两个方向、四个朝向的空隙长度。

    boxes: [(x, y, z, l, w, h), ...]（mm）。垂直于测量方向窄于 SLOT_IGNORE 的缝先视为填满。
    gaps[(axis, sign)][i, j, k] = 从格 (i, j, k) 起沿该朝向到货物或柜壁的空隙长度。
    """

    def __init__(self, container, boxes):
        L, W, H = (int(v) for v in container)
        step = 1
        while True:
            axes = [self._coords(boxes, axis, size, step) for axis, size in enumerate((L, W, H))]
            if (len(axes[0]) - 1) * (len(axes[1]) - 1) * (len(axes[2]) - 1) <= GAP_GRID_CELLS:
                break
            step *= 2  # 件数极多时降低精度，控制内存与耗时
        self.coords = axes
        self.sizes = [np.diff(c).astype(np.int32) for c in axes]
        occ = np.zeros(tuple(len(c) - 1 for c in axes), dtype=bool)
        self.cells = []
        for box in boxes:
            span = []
            for axis in range(3):
                lo = int(np.searchsorted(axes[axis], self._snap(box[axis], step)))
                hi = int(np.searchsorted(axes[axis], self._snap(box[axis] + box[axis + 3], step)))
                span.append((lo, max(hi, lo + 1)))
            (i1, i2), (j1, j2), (k1, k2) = span
            occ[i1:i2, j1:j2, k1:k2] = True
            self.cells.append((i1, i2, j1, j2, k1, k2))
        self.occ = occ
        dx, dy = self.sizes[0], self.sizes[1]
        self.gaps = {}
        for axis, other, d_other in ((0, 1, dy), (1, 0, dx)):
            # 沿另一水平方向测得的整段空隙宽度 < SLOT_IGNORE：窄缝，按填满处理
            width = _free_runs(occ, d_other, other) + _free_runs(occ, d_other, other, reverse=True)
            shape = [1, 1, 1]
            shape[other] = -1
            width -= np.where(occ, 0, d_other.reshape(shape))  # 正反两段都含本格，减去一次
            closed = occ | (width < SLOT_IGNORE)  # 有货的格宽度为 0，本来就算占用
            del width
            self.gaps[(axis, 1)] = _free_runs(closed, self.sizes[axis], axis)
            self.gaps[(axis, -1)] = _free_runs(closed, self.sizes[axis], axis, reverse=True)

    @staticmethod
    def _snap(value, step):
        return int(value) if step == 1 else int(round(value / step)) * step

    @classmethod
    def _coords(cls, boxes, axis, size, step):
        values = {0, size}
        for box in boxes:
            values.add(cls._snap(box[axis], step))
            values.add(cls._snap(box[axis] + box[axis + 3], step))
        return np.array(sorted(v for v in values if 0 <= v <= size), dtype=np.int64)

    def exposed_area(self, axis, limit):
        """沿 axis（0 = 两端方向，1 = 侧壁方向）前方空隙超过 limit 的货物侧面总面积（mm²）。"""
        occ = self.occ
        n = occ.shape[axis]
        if n < 2:
            return 0
        # 侧面上每一格的面积 = 另一水平方向的尺寸 × 高度
        shape = [1, 1, 1]
        shape[1 - axis] = -1
        cell_area = self.sizes[1 - axis].astype(np.int64).reshape(shape) * self.sizes[2].astype(np.int64)
        lower, upper = np.take(occ, range(n - 1), axis=axis), np.take(occ, range(1, n), axis=axis)
        total = 0
        for sign in (1, -1):
            gap = self.gaps[(axis, sign)]
            if sign == 1:  # 货物在前一格、前方（+axis）一格是空的
                face, ahead = lower & ~upper, np.take(gap, range(1, n), axis=axis)
            else:
                face, ahead = upper & ~lower, np.take(gap, range(n - 1), axis=axis)
            total += int((cell_area * (face & (ahead > limit))).sum())
        return total

    def face_gaps(self, index, axis, sign):
        """第 index 件货物在 axis / sign 朝向的侧面：(每格面积, 每格前方空隙)；贴柜壁时返回 None。"""
        i1, i2, j1, j2, k1, k2 = self.cells[index]
        gap = self.gaps[(axis, sign)]
        dz = self.sizes[2][k1:k2]
        if axis == 0:
            i = i2 if sign == 1 else i1 - 1
            if not 0 <= i < gap.shape[0]:
                return None
            ahead = gap[i, j1:j2, k1:k2]
            area = self.sizes[1][j1:j2, None].astype(np.int64) * dz[None, :]
        else:
            j = j2 if sign == 1 else j1 - 1
            if not 0 <= j < gap.shape[1]:
                return None
            ahead = gap[i1:i2, j, k1:k2]
            area = self.sizes[0][i1:i2, None].astype(np.int64) * dz[None, :]
        return area.ravel(), ahead.ravel()


def gap_exposure(container, boxes, side_limit, end_limit):
    """侧面悬空面积（mm²）：侧壁方向空隙 > side_limit、两端方向空隙 > end_limit 的货物侧面面积之和。

    用于比较同样全部装入的方案哪个更稳，越小越好。boxes 可以是逐件货物，也可以是整块。
    """
    if not boxes:
        return 0
    field = _GapField(container, boxes)
    return field.exposed_area(1, side_limit) + field.exposed_area(0, end_limit)


def gap_report(container, boxes, side_limit, end_limit):
    """空隙检查（给用户看）：两个方向各有多少件货物的侧面空隙超过参考值、最大空隙多少。

    一件货物某个侧面一半以上的面积前方空隙超过参考值，才算该件超出；空隙取该侧面
    各处空隙按面积的中位数。返回 {side_count, side_max, end_count, end_max}（长度为 mm）。
    """
    report = {'side_count': 0, 'side_max': 0, 'end_count': 0, 'end_max': 0}
    if not boxes:
        return report
    field = _GapField(container, boxes)
    for axis, limit, name in ((1, side_limit, 'side'), (0, end_limit, 'end')):
        for index in range(len(boxes)):
            worst = None
            for sign in (1, -1):
                face = field.face_gaps(index, axis, sign)
                if face is None:
                    continue
                area, ahead = face
                total = int(area.sum())
                if not total or int(area[ahead > limit].sum()) * 2 <= total:
                    continue
                order = np.argsort(ahead, kind='stable')
                median = int(ahead[order][np.searchsorted(np.cumsum(area[order]), total / 2)])
                worst = median if worst is None else max(worst, median)
            if worst is not None:
                report[f'{name}_count'] += 1
                report[f'{name}_max'] = max(report[f'{name}_max'], worst)
    return report


# --------------------------------------------------------------------------- #
#                              块构建搜索                                      #
# --------------------------------------------------------------------------- #
class _State:
    """部分装载方案。chain 为放置记录的链表 (placement, parent_chain)，复制开销为常数。

    marks 仅在启用叠放规则时使用：(under, over)，分别按高度记录货物的顶面和
    （离地的）底面 (x1, y1, x2, y2, 类别)，用于判断新块压着谁、又被谁压着。
    """
    __slots__ = ('spaces', 'remaining', 'tops', 'volume', 'count', 'chain', 'marks')

    def __init__(self, spaces, remaining, tops, volume, count, chain, marks=None):
        self.spaces = spaces
        self.remaining = remaining
        self.tops = tops
        self.volume = volume
        self.count = count
        self.chain = chain
        self.marks = marks

    def placements(self):
        """按放置先后返回 [(x, y, z, comps), ...]。"""
        out = []
        node = self.chain
        while node is not None:
            out.append(node[0])
            node = node[1]
        out.reverse()
        return out


class BlockSearch:
    """kinds: [(允许朝向列表 [(a, b, c), ...], 件数), ...]；朝向第三维为高度。

    general=True 时额外生成组合块（不同货物拼成的块），最多 max_general 个。
    stack: 每类的叠放属性 [(比较值或 None, 不可压), ...]；为 None 时不启用叠放规则。
    rank_first: 启用叠放规则时，候选块先按叠放次序（重 / 密度大的优先）再按评分排序，
                让需要压在下面的货物先占底层。它常能多装件数，但不一定多装体积，
                因此作为额外候选与默认排序比较，取更优者。
    gaps: (侧壁方向, 两端方向) 空隙参考值（mm）。给出时，全部装入的方案再按侧面悬空面积
          比较（越小越好），束搜索在找到全部装入的方案后继续搜索，直到预算用完或没有悬空。
    fill_rows: 「凑满宽度」：每个块额外考虑少排几排、使剩下的宽度 / 长度恰好能被剩余货物
               拼满的排法（如 5 排 270 + 5 排 200 = 2350）。
    """

    MIN_FILL = 0.995     # 组合块外包长方体的最低填充率（BR 测试集上 0.995 优于 0.98）
    SEED_MAX = 4         # 组合块种子：每类最多几件排成一行 / 一列 / 一叠
    GENERAL_ROUNDS = 2   # 组合轮数（每轮把两个块拼成一个）
    MAX_GENERAL = 500    # 组合块池上限：块池越大，每步扫描越慢、搜索次数越少
    FILL_SLACK = 20      # 「凑满宽度」的排法拼完后最多留下的缝（mm）

    def __init__(self, container, kinds, general=False, max_general=None, stack=None,
                 rank_first=False, gaps=None, fill_rows=False):
        self.L, self.W, self.H = (int(v) for v in container)
        self.stack = list(stack) if stack is not None else None
        self.ranks = [stack_rank(attr) for attr in self.stack] if rank_first and stack is not None else None
        self.gaps = tuple(int(v) for v in gaps) if gaps is not None else None
        self.fill_rows = fill_rows
        self._reach = {}
        self.orients = [tuple(sorted(set(o))) for o, _ in kinds]
        self.counts = tuple(int(n) for _, n in kinds)
        self.volumes = [o[0][0] * o[0][1] * o[0][2] if o else 0 for o in self.orients]
        self.kind_mins = [
            (min(a for a, _, _ in o), min(b for _, b, _ in o), min(c for _, _, c in o)) if o else None
            for o in self.orients]
        self.total_volume = sum(v * n for v, n in zip(self.volumes, self.counts))
        self.evaluations = 0
        self.pool = self._general_pool(max_general or self.MAX_GENERAL) if general else []

    # ---------------- 组合块 ---------------- #
    def _general_pool(self, limit):
        """生成组合块池：种子为每类的单件 / 短行 / 短列 / 短叠，逐轮两两拼接。

        只保留至少含两个子块的组合（单一简单块在搜索时按空间现场生成）。
        """
        L, W, H = self.L, self.W, self.H
        seeds = []
        for k, n in enumerate(self.counts):
            if not n:
                continue
            unit = self.volumes[k]
            for a, b, c in self.orients[k]:
                shapes = {(1, 1, 1)}
                for m in range(2, min(n, self.SEED_MAX) + 1):
                    if self._no_stack(k):
                        shapes.update(((m, 1, 1), (1, m, 1)))
                    else:
                        shapes.update(((m, 1, 1), (1, m, 1), (1, 1, m)))
                for nx, ny, nz in shapes:
                    bx, by, bz = nx * a, ny * b, nz * c
                    if bx > L or by > W or bz > H:
                        continue
                    count = nx * ny * nz
                    seeds.append((bx, by, bz, count * unit,
                                  ((0, 0, 0, a, b, c, nx, ny, nz, k),), ((k, count),), True))
        if len(self.counts) < 2 or not seeds:
            return []

        known = {(s[0], s[1], s[2], s[5]) for s in seeds}
        combos = []
        level = seeds
        base = list(seeds)
        for _ in range(self.GENERAL_ROUNDS):
            produced = []
            for axis in (0, 1, 2):
                produced.extend(self._combine_all(level, base, axis, known))
            if not produced:
                break
            produced.sort(key=lambda blk: blk[3], reverse=True)
            produced = produced[:limit]
            combos.extend(produced)
            base.extend(produced)
            level = produced
        combos.sort(key=lambda blk: blk[3], reverse=True)
        # 存为 (bx, by, bz, 体积, comps, counts)
        return [blk[:6] for blk in combos[:limit]]

    def _combine_all(self, level, base, axis, known):
        """把 level 中每个块与 base 中接触面尺寸相近的块沿 axis 拼接。"""
        L, W, H = self.L, self.W, self.H
        fill = self.MIN_FILL
        # 接触面的两个尺寸（axis=2 时为上下两块的底面）
        if axis == 0:
            fa, fb = 1, 2
        elif axis == 1:
            fa, fb = 0, 2
        else:
            fa, fb = 0, 1
        ordered = sorted(base, key=itemgetter(fa))
        keys = [blk[fa] for blk in ordered]
        out = []
        for b1 in level:
            low = b1[fa] * fill
            high = b1[fa] / fill if axis < 2 else b1[fa]
            for b2 in ordered[bisect_left(keys, low):bisect_right(keys, high)]:
                if axis < 2:
                    if not (b1[fb] * fill <= b2[fb] <= b1[fb] / fill):
                        continue
                else:
                    # 叠放：上块必须完全落在下块平整的顶面内
                    if not b1[6] or b2[fb] > b1[fb]:
                        continue
                combo = self._combine(b1, b2, axis, known, L, W, H, fill)
                if combo is not None:
                    out.append(combo)
        return out

    def _combine(self, b1, b2, axis, known, L, W, H, fill):
        x1, y1, z1, v1, comps1, counts1, flat1 = b1
        x2, y2, z2, v2, comps2, counts2, flat2 = b2
        # flat：顶面在最高处完全被货物覆盖，之后才允许在上面叠放其他块
        if axis == 0:
            bx, by, bz, off = x1 + x2, max(y1, y2), max(z1, z2), (x1, 0, 0)
            flat = flat1 and flat2 and z1 == z2 and y1 == y2
        elif axis == 1:
            bx, by, bz, off = max(x1, x2), y1 + y2, max(z1, z2), (0, y1, 0)
            flat = flat1 and flat2 and z1 == z2 and x1 == x2
        else:
            bx, by, bz, off = x1, y1, z1 + z2, (0, 0, z1)
            flat = flat2 and x2 == x1 and y2 == y1
        if bx > L or by > W or bz > H:
            return None
        volume = v1 + v2
        if volume < fill * bx * by * bz:
            return None
        if axis == 2 and self.stack is not None and not self._stack_inside(comps1, z1, comps2):
            return None
        merged = dict(counts1)
        for k, n in counts2:
            merged[k] = merged.get(k, 0) + n
            if merged[k] > self.counts[k]:
                return None
        counts = tuple(sorted(merged.items()))
        ox, oy, oz = off
        comps = comps1 + tuple((dx + ox, dy + oy, dz + oz) + comp[3:] for comp in comps2
                               for dx, dy, dz in [comp[:3]])
        key = (bx, by, bz, counts)  # 同样外形、同样货物组成的块只保留一个
        if key in known:
            return None
        known.add(key)
        return (bx, by, bz, volume, comps, counts, flat)

    # ---------------- 叠放规则 ---------------- #
    def _no_stack(self, kind):
        return self.stack is not None and self.stack[kind][1]

    def _stack_inside(self, lower_comps, lower_height, upper_comps):
        """组合块上下拼接时，上块底层的每个子块都要能压在它接触到的下块顶层子块上。"""
        stack = self.stack
        for ux, uy, uz, ua, ub, _, unx, uny, _, uk in upper_comps:
            if uz:
                continue
            ux2, uy2 = ux + unx * ua, uy + uny * ub
            for lx, ly, lz, la, lb, lc, lnx, lny, lnz, lk in lower_comps:
                if lz + lnz * lc != lower_height:
                    continue
                if (_overlap(ux, uy, ux2, uy2, lx, ly, lx + lnx * la, ly + lny * lb)
                        and not can_stack(stack[uk], stack[lk])):
                    return False
        return True

    def _stack_ok(self, px, py, z, comps, marks):
        """块放在 (px, py, z) 时：底层子块压着的货物、以及恰好压在子块顶面上的已有货物
        （悬挑部分下方后放入的块）都必须符合叠放规则。"""
        stack = self.stack
        under, over = marks
        below = under.get(z, ()) if z else ()
        for dx, dy, dz, a, b, c, nx, ny, nz, k in comps:
            x1, y1 = px + dx, py + dy
            x2, y2 = x1 + nx * a, y1 + ny * b
            attr = stack[k]
            if not dz:
                for ux1, uy1, ux2, uy2, uk in below:
                    if _overlap(x1, y1, x2, y2, ux1, uy1, ux2, uy2) and not can_stack(attr, stack[uk]):
                        return False
            for ox1, oy1, ox2, oy2, ok in over.get(z + dz + nz * c, ()):
                if _overlap(x1, y1, x2, y2, ox1, oy1, ox2, oy2) and not can_stack(stack[ok], attr):
                    return False
        return True

    @staticmethod
    def _copy_marks(marks):
        return None if marks is None else (dict(marks[0]), dict(marks[1]))

    # ---------------- 凑满宽度 ---------------- #
    def _fill_context(self, axis, remaining):
        """沿 axis 的「凑满」信息：(能拼出的长度位图, 各类最小尺寸升序, 对应的剩余体积累计)。

        位图第 n 位为 1 表示剩余货物沿 axis 的尺寸能恰好拼出 n mm（每种尺寸可重复使用）。
        """
        live = tuple(k for k, r in enumerate(remaining) if r)
        key = (axis, live)
        reach = self._reach.get(key)
        if reach is None:
            limit = self.L if axis == 0 else self.W
            mask = (1 << (limit + 1)) - 1
            reach = 1
            for d in sorted({o[axis] for k in live for o in self.orients[k]}):
                for _ in range(limit // d):
                    grown = reach | ((reach << d) & mask)
                    if grown == reach:
                        break
                    reach = grown
            self._reach[key] = reach
        sizes = sorted((min(o[axis] for o in self.orients[k]), remaining[k] * self.volumes[k]) for k in live)
        dims, cumulative, total = [], [0], 0
        for d, volume in sizes:
            total += volume
            dims.append(d)
            cumulative.append(total)
        return reach, dims, cumulative

    @staticmethod
    def _leftover(reach, length):
        """长度 length 用剩余货物拼到最满后还剩的缝（mm）。"""
        if length <= 0:
            return 0
        return length - ((reach & ((1 << (length + 1)) - 1)).bit_length() - 1)

    def _slab_waste(self, axis, length, face, fill, kind, count):
        """块沿 axis 方向剩下宽 length、截面积 face 的一条缝：拼不满的部分，加上能塞进去的
        剩余货物（不含本块用掉的）总体积也填不满的部分，都算浪费。"""
        if length <= 0:
            return 0
        reach, dims, cumulative = fill[axis]
        slab = length * face
        usable = (length - self._leftover(reach, length)) * face
        fits = cumulative[bisect_right(dims, length)]
        if min(o[axis] for o in self.orients[kind]) <= length:
            fits -= count * self.volumes[kind]
        return slab - min(usable, max(fits, 0))

    def _fill_shapes(self, caps, dims, sizes, count, fill):
        """沿长 / 宽排满后剩下的缝拼不满时，找最多的排数 m，使剩下的长度能被剩余货物拼满。"""
        out = set()
        for axis in (0, 1):
            d, size, cap = dims[axis], sizes[axis], caps[axis]
            reach = fill[axis][0]
            if self._leftover(reach, size - cap * d) <= self.FILL_SLACK:
                continue
            for m in range(cap - 1, 0, -1):
                if self._leftover(reach, size - m * d) <= self.FILL_SLACK:
                    other = 1 - axis
                    n = list(caps)
                    n[axis] = m
                    n[other] = min(caps[other], max(1, count // (m * caps[2])))
                    n[2] = min(caps[2], count // (m * n[other]))
                    if n[2]:
                        out.add(tuple(n))
                    break
        return out

    # ---------------- 装载稳定性 ---------------- #
    def boxes_of(self, state):
        """方案中每个简单子块的外包长方体 (x, y, z, l, w, h)。"""
        out = []
        for x, y, z, comps in state.placements():
            for dx, dy, dz, a, b, c, nx, ny, nz, _ in comps:
                out.append((x + dx, y + dy, z + dz, nx * a, ny * b, nz * c))
        return out

    def exposure(self, state):
        """方案的侧面悬空面积（mm²），见 gap_exposure。"""
        return gap_exposure((self.L, self.W, self.H), self.boxes_of(state), *self.gaps)

    def _rank(self, state):
        """方案优劣：装载体积、件数；全部装入且启用 gaps 时再比侧面悬空面积（越小越好）。"""
        if self.gaps is None or state.volume < self.total_volume:
            return (state.volume, state.count, 0)
        return (state.volume, state.count, -self.exposure(state))

    def _settled(self, key):
        """已全部装入，且（启用 gaps 时）没有悬空的侧面：无需继续搜索。"""
        return key[0] >= self.total_volume and key[2] == 0

    # ---------------- 基本操作 ---------------- #
    def root(self):
        spaces = [(0, 0, 0, self.L, self.W, self.H)] if min(self.L, self.W, self.H) > 0 else []
        marks = ({}, {}) if self.stack is not None else None
        return _State(spaces, list(self.counts), {}, 0, 0, None, marks)

    def _mins(self, remaining):
        """剩余货物在三个方向上可能的最小尺寸；货物已全部装完时返回 None。"""
        mx = my = mz = None
        for k, r in enumerate(remaining):
            if r and self.kind_mins[k] is not None:
                a, b, c = self.kind_mins[k]
                if mx is None:
                    mx, my, mz = a, b, c
                else:
                    if a < mx:
                        mx = a
                    if b < my:
                        my = b
                    if c < mz:
                        mz = c
        return None if mx is None else (mx, my, mz)

    def _pick_space(self, spaces):
        """离柜角最近的空间（只看底面四角，三向距离从小到大比较），同距离取体积大者。"""
        L, W = self.L, self.W
        best_i, best_key = -1, None
        for i, (x1, y1, z1, x2, y2, z2) in enumerate(spaces):
            dx = x1 if x1 <= L - x2 else L - x2
            dy = y1 if y1 <= W - y2 else W - y2
            if dx <= dy:
                a, b = dx, dy
            else:
                a, b = dy, dx
            if z1 < a:
                key = (z1, a, b)
            elif z1 < b:
                key = (a, z1, b)
            else:
                key = (a, b, z1)
            key = key + (-(x2 - x1) * (y2 - y1) * (z2 - z1),)
            if best_key is None or key < best_key:
                best_i, best_key = i, key
        return best_i

    def _candidates(self, space, remaining, mins):
        """为空间生成候选块（简单块 + 放得下的组合块），按评分从高到低排序。

        评分 = 块体积 - 估计浪费：块与空间之间若剩下的缝隙比任何剩余货物都窄，
        这条缝就再也用不上，按缝隙体积扣分。
        """
        x1, y1, z1, x2, y2, z2 = space
        sx, sy, sz = x2 - x1, y2 - y1, z2 - z1
        mnx, mny, mnz = mins
        out = []
        reach = None
        if self.fill_rows:
            reach = (self._fill_context(0, remaining), self._fill_context(1, remaining))
        for k, r in enumerate(remaining):
            if not r:
                continue
            unit = self.volumes[k]
            for a, b, c in self.orients[k]:
                if a > sx or b > sy or c > sz:
                    continue
                caps = (sx // a, sy // b, sz // c if not self._no_stack(k) else min(1, sz // c))
                if caps[0] * caps[1] * caps[2] <= r:
                    shapes = (caps,)
                else:
                    shapes = set()
                    for first, second, third in _FILL_ORDERS:
                        n = [0, 0, 0]
                        n[first] = min(caps[first], r)
                        n[second] = min(caps[second], r // n[first])
                        n[third] = min(caps[third], r // (n[first] * n[second]))
                        shapes.add((n[0], n[1], n[2]))
                if reach is not None:
                    shapes = set(shapes) | self._fill_shapes(caps, (a, b), (sx, sy), r, reach)
                for nx, ny, nz in shapes:
                    bx, by, bz = nx * a, ny * b, nz * c
                    count = nx * ny * nz
                    volume = count * unit
                    waste = 0
                    rx, ry, rz = sx - bx, sy - by, sz - bz
                    if reach is not None:
                        # 凑满宽度：长 / 宽方向剩下的缝按「实际能塞进去多少货」估算浪费
                        waste += self._slab_waste(0, rx, by * bz, reach, k, count)
                        waste += self._slab_waste(1, ry, bx * bz, reach, k, count)
                    else:
                        if 0 < rx < mnx:
                            waste += rx * by * bz
                        if 0 < ry < mny:
                            waste += bx * ry * bz
                    if 0 < rz < mnz:
                        waste += bx * by * rz
                    out.append((volume - waste, volume, (k, a, b, c, nx, ny, nz), bx, by, bz,
                                ((0, 0, 0, a, b, c, nx, ny, nz, k),), ((k, count),)))
        for bx, by, bz, volume, comps, counts in self.pool:
            if bx > sx or by > sy or bz > sz:
                continue
            for k, n in counts:
                if remaining[k] < n:
                    break
            else:
                waste = bx * by * bz - volume  # 组合块内部的空隙
                rx, ry, rz = sx - bx, sy - by, sz - bz
                if 0 < rx < mnx:
                    waste += rx * by * bz
                if 0 < ry < mny:
                    waste += bx * ry * bz
                if 0 < rz < mnz:
                    waste += bx * by * rz
                out.append((volume - waste, volume, _GENERAL_TIE, bx, by, bz, comps, counts))
        out.sort(key=_SCORE, reverse=True)
        if self.ranks is not None:
            ranks = self.ranks  # 稳定排序：同一叠放层级内仍按评分
            out.sort(key=lambda cand: max(ranks[k] for k, _ in cand[7]))
        return out

    def _position(self, space, cand, tops, marks=None):
        """在空间底面四角中依次尝试（离柜角近的优先），返回第一个底层全部有支撑、
        且（启用时）符合叠放规则的位置。"""
        x1, y1, z1, x2, y2, z2 = space
        bx, by, comps = cand[3], cand[4], cand[6]
        left = x1 <= self.L - x2
        front = y1 <= self.W - y2
        xs = (x1, x2 - bx) if left else (x2 - bx, x1)
        ys = (y1, y2 - by) if front else (y2 - by, y1)
        if z1 == 0 and marks is None:
            return xs[0], ys[0]
        rects = tops.get(z1) if z1 else None
        if z1 and not rects:
            return None
        tried = set()
        for px in xs:
            for py in ys:
                if (px, py) in tried:
                    continue
                tried.add((px, py))
                if z1 and not self._block_supported(px, py, bx, by, comps, rects):
                    continue
                if marks is not None and not self._stack_ok(px, py, z1, comps, marks):
                    continue
                return px, py
        return None

    @staticmethod
    def _block_supported(px, py, bx, by, comps, rects):
        qx, qy = px + bx, py + by
        for x1, y1, x2, y2 in rects:  # 整块底面落在同一个支撑面内：每件都有支撑
            if x1 <= px and y1 <= py and qx <= x2 and qy <= y2:
                return True
        for dx, dy, dz, a, b, _, nx, ny, _, _ in comps:
            if dz:
                continue  # 叠在其他子块上的子块由块内部支撑
            ox, oy = px + dx, py + dy
            for i in range(nx):
                for j in range(ny):
                    if not center_supported(ox + i * a, oy + j * b, a, b, rects):
                        return False
        return True

    @staticmethod
    def _update_spaces(spaces, box, mins):
        """放入长方体 box 后更新极大空闲空间：与之相交的空间切成至多 6 块，去掉被包含和过小的。"""
        bx1, by1, bz1, bx2, by2, bz2 = box
        mnx, mny, mnz = mins
        kept, fresh = [], []
        for s in spaces:
            x1, y1, z1, x2, y2, z2 = s
            if bx1 >= x2 or bx2 <= x1 or by1 >= y2 or by2 <= y1 or bz1 >= z2 or bz2 <= z1:
                kept.append(s)
                continue
            sy_ok, sz_ok, sx_ok = y2 - y1 >= mny, z2 - z1 >= mnz, x2 - x1 >= mnx
            if bx1 - x1 >= mnx and sy_ok and sz_ok:
                fresh.append((x1, y1, z1, bx1, y2, z2))
            if x2 - bx2 >= mnx and sy_ok and sz_ok:
                fresh.append((bx2, y1, z1, x2, y2, z2))
            if by1 - y1 >= mny and sx_ok and sz_ok:
                fresh.append((x1, y1, z1, x2, by1, z2))
            if y2 - by2 >= mny and sx_ok and sz_ok:
                fresh.append((x1, by2, z1, x2, y2, z2))
            if bz1 - z1 >= mnz and sx_ok and sy_ok:
                fresh.append((x1, y1, z1, x2, y2, bz1))
            if z2 - bz2 >= mnz and sx_ok and sy_ok:
                fresh.append((x1, y1, bz2, x2, y2, z2))
        # 原有空间彼此不包含，新空间也不可能包含原有空间；只需剔除被包含的新空间
        result = kept
        fresh = sorted(set(fresh), key=lambda s: (s[3] - s[0]) * (s[4] - s[1]) * (s[5] - s[2]),
                       reverse=True)
        accepted = []
        for f in fresh:
            f0, f1, f2, f3, f4, f5 = f
            contained = False
            for t in accepted:
                if t[0] <= f0 and t[1] <= f1 and t[2] <= f2 and f3 <= t[3] and f4 <= t[4] and f5 <= t[5]:
                    contained = True
                    break
            if not contained:
                for t in kept:
                    if t[0] <= f0 and t[1] <= f1 and t[2] <= f2 and f3 <= t[3] and f4 <= t[4] and f5 <= t[5]:
                        contained = True
                        break
            if not contained:
                accepted.append(f)
        result.extend(accepted)
        return result

    def _apply(self, spaces, remaining, tops, space, cand, pos, mins, marks=None):
        """把候选块放到 pos，原地更新 remaining / tops / marks，返回新的空间列表、放置记录与件数。"""
        _, volume, _, bx, by, bz, comps, counts = cand
        px, py = pos
        z = space[2]
        placed = 0
        for k, n in counts:
            remaining[k] -= n
            placed += n
        for dx, dy, dz, a, b, c, nx, ny, nz, k in comps:
            top = z + dz + nz * c
            rect = (px + dx, py + dy, px + dx + nx * a, py + dy + ny * b)
            tops[top] = tops.get(top, ()) + (rect,)
            if marks is not None:
                under, over = marks
                under[top] = under.get(top, ()) + (rect + (k,),)
                if z + dz:
                    over[z + dz] = over.get(z + dz, ()) + (rect + (k,),)
        box = (px, py, z, px + bx, py + by, z + bz)
        new_mins = self._mins(remaining) or mins
        return self._update_spaces(spaces, box, new_mins), (px, py, z, comps), volume, placed

    # ---------------- 贪心补全 ---------------- #
    def complete(self, state, deadline=None):
        """从部分方案出发，每步取最高分的可行块，直到放不下为止。"""
        spaces = list(state.spaces)
        remaining = list(state.remaining)
        tops = dict(state.tops)
        marks = self._copy_marks(state.marks)
        volume, count, chain = state.volume, state.count, state.chain
        while spaces:
            mins = self._mins(remaining)
            if mins is None or (deadline is not None and time.time() > deadline):
                break
            placed = False
            while spaces:
                i = self._pick_space(spaces)
                space = spaces[i]
                for cand in self._candidates(space, remaining, mins):
                    pos = self._position(space, cand, tops, marks)
                    if pos is not None:
                        spaces, record, gained, pieces = self._apply(
                            spaces, remaining, tops, space, cand, pos, mins, marks)
                        volume += gained
                        count += pieces
                        chain = (record, chain)
                        placed = True
                        break
                if placed:
                    break
                spaces.pop(i)  # 该空间放不下任何剩余货物
        self.evaluations += 1
        return _State(spaces, remaining, tops, volume, count, chain, marks)

    def _children(self, state, width):
        """在当前选中的空间里展开前 width 个可行块，得到子方案。"""
        spaces = list(state.spaces)
        mins = self._mins(state.remaining)
        if mins is None:
            return []
        while spaces:
            i = self._pick_space(spaces)
            space = spaces[i]
            children = []
            for cand in self._candidates(space, state.remaining, mins):
                pos = self._position(space, cand, state.tops, state.marks)
                if pos is None:
                    continue
                remaining = list(state.remaining)
                tops = dict(state.tops)
                marks = self._copy_marks(state.marks)
                new_spaces, record, gained, pieces = self._apply(
                    spaces, remaining, tops, space, cand, pos, mins, marks)
                children.append(_State(new_spaces, remaining, tops, state.volume + gained,
                                       state.count + pieces, (record, state.chain), marks))
                if len(children) >= width:
                    break
            if children:
                return children
            spaces.pop(i)
        return []

    # ---------------- 对外 ---------------- #
    def greedy(self):
        return self.complete(self.root())

    def beam_search(self, deadline=None, best=None, max_evaluations=None, min_evaluations=0):
        """束搜索：每层每个方案展开若干块，子方案以贪心补全后的体积排序保留前 w 个。

        束宽 w 逐轮加倍，直到 deadline 或贪心补全次数达到 max_evaluations（二者至少给一个；
        只给次数上限时结果完全可复现）；min_evaluations 次以内不看 deadline。全部装入时
        提前结束；启用 gaps 时改为全部装入且没有悬空侧面才提前结束，其间全部装入的方案
        按悬空面积排序。若某轮束宽并未截断任何子方案，说明加宽无效，改为增加每个方案
        展开的块数；两者都未起限制作用时，搜索已经穷尽，直接结束。
        返回 (最好的完整方案, 已完成的最大束宽)。
        """
        if best is None:
            best = self.greedy()
        best_key = self._rank(best)
        limit = None if max_evaluations is None else self.evaluations + max_evaluations
        floor = self.evaluations + min_evaluations

        def cutoff():
            return deadline if self.evaluations >= floor else None

        def out_of_budget():
            stop = cutoff()
            return ((stop is not None and time.time() >= stop)
                    or (limit is not None and self.evaluations >= limit))

        width, branch, finished = 1, 2, 0
        while not out_of_budget() and not self._settled(best_key):
            beam = [self.root()]
            truncated = branched = False
            while beam and not out_of_budget():
                scored = []
                for node in beam:
                    children = self._children(node, branch)
                    if len(children) >= branch:
                        branched = True
                    for child in children:
                        final = self.complete(child, cutoff())
                        key = self._rank(final)
                        if key > best_key:
                            best, best_key = final, key
                        scored.append((key, child))
                        if out_of_budget() or self._settled(best_key):
                            return best, finished
                scored.sort(key=itemgetter(0), reverse=True)
                beam, seen = [], set()
                for _, child in scored:
                    signature = (tuple(child.remaining), child.volume, len(child.spaces))
                    if signature in seen:
                        continue
                    if len(beam) >= width:
                        truncated = True
                        break
                    seen.add(signature)
                    beam.append(child)
            if out_of_budget():
                break
            finished = width
            if truncated:
                width *= 2
                branch = max(branch, min(width, 6))
            elif branched:
                branch *= 2
            else:
                break
        return best, finished
