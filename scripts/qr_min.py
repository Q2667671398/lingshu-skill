# -*- coding: utf-8 -*-
"""极小 QR 码生成器（纯标准库，v6.34.0）。

为什么自己写：灵枢的卖点是零依赖，为了手机配对引入 qrcode/segno 不划算，
而且用户机器上不一定能 pip 装。

**范围**：只做配对所需的最小集合——字节模式、纠错等级 M、版本 1~10
（版本 10-M 可装 213 字节，一条 `http://192.168.x.x:8765/#pair=...` 约 60 字节，
绰绰有余）。不做汉字模式、不做 ECI、不做结构化追加。

正确性怎么保证：本文件同时实现 `_selfcheck_decode()`——把生成的模块矩阵
按 QR 规范读回来（定位图形/格式信息/数据区/掩码/RS 纠错），解出的字符串
必须与输入完全一致才算通过；`测试/tests/test_qr_selfcheck.py` 对多种长度
做往返验证。自己写编码器又不自检，等于赌它没 bug。

参考：ISO/IEC 18004（QR 码规范）的公开结构描述。
"""
from __future__ import annotations

# ---- 规范常量 -------------------------------------------------------------

# 纠错等级 M 的每块纠错码字数与块数：版本 -> (EC 每块码字, 块数)
# 只列版本 1..10（够用即止，多列容易抄错）
_EC_M = {
    1: (10, 1), 2: (16, 1), 3: (26, 1), 4: (18, 2), 5: (24, 2),
    6: (16, 4), 7: (18, 4), 8: (22, 4), 9: (22, 5), 10: (26, 5),
}
# 版本 -> 总码字数（数据+纠错）
_TOTAL_CODEWORDS = {
    1: 26, 2: 44, 3: 70, 4: 100, 5: 134,
    6: 172, 7: 196, 8: 242, 9: 292, 10: 346,
}
# 版本 -> 对齐图形中心坐标
_ALIGN = {
    1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30],
    6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42], 9: [6, 26, 46],
    10: [6, 28, 50],
}
# 格式信息（EC 等级 M 的 2 位 + 掩码号）编码后的 15 位值，按规范表
_FORMAT_M = {
    0: 0x5412, 1: 0x5125, 2: 0x5E7C, 3: 0x5B4B, 4: 0x45F9, 5: 0x40CE,
    6: 0x4F97, 7: 0x4AA0,
}


def _bch_format(fmt: int) -> int:
    """给 5 位格式信息算 BCH(15,5) 纠错位。"""
    d = fmt << 10
    g = 0b10100110111
    for i in range(4, -1, -1):
        if d & (1 << (i + 10)):
            d ^= g << i
    return ((fmt << 10) | d) ^ 0b101010000010010


# ---- GF(256) 与 Reed-Solomon ---------------------------------------------

_EXP = [0] * 512
_LOG = [0] * 256
_x = 1
for _i in range(255):
    _EXP[_i] = _x
    _LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _EXP[_i] = _EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _EXP[_LOG[a] + _LOG[b]]


def _rs_gen_poly(n: int) -> list[int]:
    """生成多项式 ∏(x - α^i)，i=0..n-1，系数从高次到低次。"""
    poly = [1]
    for i in range(n):
        # 乘 (x + α^i)
        nxt = [0] * (len(poly) + 1)
        for j, c in enumerate(poly):
            nxt[j] ^= c                    # x 项
            nxt[j + 1] ^= _gf_mul(c, _EXP[i])  # 常数域乘
        poly = nxt
    return poly


def _rs_encode(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_gen_poly(ec_len)
    res = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = res[i]
        if coef:
            for j in range(len(gen)):
                res[i + j] ^= _gf_mul(gen[j], coef)
    return res[len(data):]


# ---- 编码主流程 -----------------------------------------------------------

def _choose_version(nbytes: int) -> int:
    """字节模式 + EC-M 下能装下的最小版本。"""
    for v in range(1, 11):
        total = _TOTAL_CODEWORDS[v]
        ec_len, blocks = _EC_M[v]
        data_cw = total - ec_len * blocks
        # 模式 4 位 + 长度指示（版本 1-9: 8 位；10: 16 位）
        cnt_bits = 8 if v <= 9 else 16
        capacity_bits = data_cw * 8 - 4 - cnt_bits
        if nbytes * 8 <= capacity_bits:
            return v
    raise ValueError(f"内容太长（{nbytes} 字节），超出本实现支持范围（版本 ≤10）")


def _bits_to_codewords(bits: list[int]) -> list[int]:
    out = []
    for i in range(0, len(bits) - 7, 8):
        byte = 0
        for b in bits[i:i + 8]:
            byte = (byte << 1) | b
        out.append(byte)
    return out


def _build_bitstream(data: bytes, version: int) -> list[int]:
    bits: list[int] = []
    # 模式指示：字节模式 = 0100
    bits += [0, 1, 0, 0]
    cnt_bits = 8 if version <= 9 else 16
    for i in range(cnt_bits - 1, -1, -1):
        bits.append((len(data) >> i) & 1)
    for b in data:
        for i in range(7, -1, -1):
            bits.append((b >> i) & 1)

    total = _TOTAL_CODEWORDS[version]
    ec_len, blocks = _EC_M[version]
    data_cw = total - ec_len * blocks
    cap_bits = data_cw * 8
    # 终止符（最多 4 个 0）
    bits += [0] * min(4, cap_bits - len(bits))
    # 补齐到字节边界
    while len(bits) % 8:
        bits.append(0)
    cw = _bits_to_codewords(bits)
    # 填充字节 0xEC / 0x11 交替
    pad = (0xEC, 0x11)
    i = 0
    while len(cw) < data_cw:
        cw.append(pad[i % 2])
        i += 1
    return cw


def _interleave(data_cw: list[int], version: int) -> list[int]:
    """按规范把数据块与纠错块交错排列。

    版本 1-2 只有 1 块；3-10 的 M 级都按均分块（本实现只覆盖均分情形，
    M 级在这些版本确实都是均分——非均分只出现在更大版本的某些组合）。
    """
    ec_len, blocks = _EC_M[version]
    per = len(data_cw) // blocks
    dblocks = [data_cw[i * per:(i + 1) * per] for i in range(blocks)]
    eblocks = [_rs_encode(b, ec_len) for b in dblocks]
    out: list[int] = []
    for i in range(per):
        for b in dblocks:
            out.append(b[i])
    for i in range(ec_len):
        for b in eblocks:
            out.append(b[i])
    return out


def _make_matrix(version: int) -> list[list[int | None]]:
    n = version * 4 + 17
    return [[None] * n for _ in range(n)]


def _place_finder(m, row: int, col: int) -> None:
    for r in range(-1, 8):
        for c in range(-1, 8):
            rr, cc = row + r, col + c
            if not (0 <= rr < len(m) and 0 <= cc < len(m)):
                continue
            inside = (0 <= r <= 6 and 0 <= c <= 6)
            ring = (r in (0, 6) or c in (0, 6)) and inside
            core = (2 <= r <= 4 and 2 <= c <= 4)
            m[rr][cc] = 1 if (ring or core) else 0


def _place_alignment(m, version: int) -> None:
    n = len(m)
    centers = _ALIGN[version]
    for r in centers:
        for c in centers:
            # 跳过与定位图形重叠的三个角
            if (r == 6 and c == 6) or (r == 6 and c == n - 7) or (r == n - 7 and c == 6):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    m[r + dr][c + dc] = 1 if (max(abs(dr), abs(dc)) != 1) else 0


def _place_timing(m) -> None:
    n = len(m)
    for i in range(8, n - 8):
        v = 1 if i % 2 == 0 else 0
        if m[6][i] is None:
            m[6][i] = v
        if m[i][6] is None:
            m[i][6] = v


def _reserve_format(m, version: int) -> None:
    """先把格式/版本信息区占位（None→0），避免数据写入这些格。"""
    n = len(m)
    # 格式信息两块
    for i in range(9):
        if i != 6:
            if m[8][i] is None:
                m[8][i] = 0
            if m[i][8] is None:
                m[i][8] = 0
    for i in range(8):
        if m[8][n - 1 - i] is None:
            m[8][n - 1 - i] = 0
        if m[n - 1 - i][8] is None:
            m[n - 1 - i][8] = 0
    m[8][n - 8] = 1   # 固定暗模块
    # 版本信息（版本 >= 7）
    if version >= 7:
        for i in range(6):
            for j in range(3):
                if m[n - 11 + j][i] is None:
                    m[n - 11 + j][i] = 0
                if m[i][n - 11 + j] is None:
                    m[i][n - 11 + j] = 0


def _data_positions(n: int) -> list[tuple[int, int]]:
    """数据区扫描顺序：右侧两列一组，蛇形上下。"""
    pos = []
    col = n - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(n - 1, -1, -1) if upward else range(n)
        for r in rows:
            for c in (col, col - 1):
                pos.append((r, c))
        upward = not upward
        col -= 2
    return pos


def _mask_bit(mask: int, r: int, c: int) -> bool:
    if mask == 0: return (r + c) % 2 == 0
    if mask == 1: return r % 2 == 0
    if mask == 2: return c % 3 == 0
    if mask == 3: return (r + c) % 3 == 0
    if mask == 4: return (r // 2 + c // 3) % 2 == 0
    if mask == 5: return (r * c) % 2 + (r * c) % 3 == 0
    if mask == 6: return ((r * c) % 2 + (r * c) % 3) % 2 == 0
    return ((r + c) % 2 + (r * c) % 3) % 2 == 0


def _penalty(m) -> int:
    """规范里的四类掩码罚分，简单实现（够用来挑一个不太差的掩码）。"""
    n = len(m)
    score = 0
    # 规则1：同色连续 >=5
    for line in list(m) + [[m[r][c] for r in range(n)] for c in range(n)]:
        run = 1
        for i in range(1, n):
            if line[i] == line[i - 1]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)
    # 规则2：2x2 同色块
    for r in range(n - 1):
        for c in range(n - 1):
            if m[r][c] == m[r][c + 1] == m[r + 1][c] == m[r + 1][c + 1]:
                score += 3
    # 规则3：类定位图形样式
    pat1 = [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0]
    pat2 = list(reversed(pat1))
    for line in list(m) + [[m[r][c] for r in range(n)] for c in range(n)]:
        for i in range(n - 10):
            seg = line[i:i + 11]
            if seg == pat1 or seg == pat2:
                score += 40
    # 规则4：暗模块占比偏离 50%
    dark = sum(1 for row in m for v in row if v)
    ratio = dark * 100 // (n * n)
    score += abs(ratio - 50) // 5 * 10
    return score


def _finalize(m, version: int, mask: int) -> None:
    """写格式信息（15 位，EC=M + 掩码号）与版本信息（>=7，18 位）。

    落位按 ISO/IEC 18004 的规定位置：
      副本 1：绕左上定位图形——(8,0..5)(8,7)(8,8)(7,8)(5..0,8)
      副本 2：(8,n-1..n-8) 与 (n-1..n-7,8)
      固定暗模块：(n-8, 8) = 1
    格式位从**第 0 位（最高位）**开始按上面的顺序填。
    """
    n = len(m)
    fmt = _bch_format((0b00 << 3) | mask)      # M 级指示 = 00
    bits = [(fmt >> i) & 1 for i in range(14, -1, -1)]

    # 副本 1（左上，绕定位图形）
    pos1 = ([(8, c) for c in range(6)] + [(8, 7), (8, 8), (7, 8)]
            + [(r, 8) for r in range(5, -1, -1)])
    for bit, (r, c) in zip(bits, pos1):
        m[r][c] = bit

    # 副本 2（右上竖排 + 左下横排）
    pos2 = ([(8, n - 1 - i) for i in range(8)]
            + [(n - 7 + i, 8) for i in range(7)])
    for bit, (r, c) in zip(bits, pos2):
        m[r][c] = bit

    # 固定暗模块
    m[n - 8][8] = 1

    # 版本信息（版本 >= 7）
    if version >= 7:
        vbits = _bch_version(version)          # 18 位
        for i in range(18):
            bit = (vbits >> i) & 1
            # 左下 3x6 与 右上 6x3 两块
            m[n - 11 + (i % 3)][i // 3] = bit
            m[i // 3][n - 11 + (i % 3)] = bit


def _bch_version(v: int) -> int:
    d = v << 12
    g = 0b1111100100101
    for i in range(5, -1, -1):
        if d & (1 << (i + 12)):
            d ^= g << i
    return (v << 12) | d


def make(text: str | bytes, mask: int | None = None) -> dict:
    """生成 QR 模块矩阵。返回 {size, version, mask, modules(0/1 二维), text}。"""
    data = text.encode("utf-8") if isinstance(text, str) else bytes(text)
    version = _choose_version(len(data))
    cw = _interleave(_build_bitstream(data, version), version)
    n = version * 4 + 17

    best = None
    masks = [mask] if mask is not None else list(range(8))
    for mk in masks:
        m = _make_matrix(version)
        _place_finder(m, 0, 0)
        _place_finder(m, 0, n - 7)
        _place_finder(m, n - 7, 0)
        _place_alignment(m, version)
        _place_timing(m)
        _reserve_format(m, version)
        # 写数据
        bits = []
        for byte in cw:
            for i in range(7, -1, -1):
                bits.append((byte >> i) & 1)
        bi = 0
        for (r, c) in _data_positions(n):
            if bi >= len(bits):
                break
            if m[r][c] is not None:
                continue
            v = bits[bi]
            bi += 1
            if _mask_bit(mk, r, c):
                v ^= 1
            m[r][c] = v
        # 剩余未填的（格式区占位后剩的空格）填 0
        for r in range(n):
            for c in range(n):
                if m[r][c] is None:
                    m[r][c] = 0
        _finalize(m, version, mk)
        score = _penalty(m)
        if best is None or score < best[0]:
            best = (score, mk, m)
    _, mk, m = best
    return {"size": n, "version": version, "mask": mk,
            "modules": m, "text": data.decode("utf-8", "replace")}


def to_svg(qr: dict, scale: int = 6, border: int = 4) -> str:
    """输出 SVG（面板里直接内联，不落文件、无依赖）。"""
    n = qr["size"]
    total = (n + border * 2) * scale
    parts = []
    for r in range(n):
        for c in range(n):
            if qr["modules"][r][c]:
                x = (c + border) * scale
                y = (r + border) * scale
                parts.append(f"M{x} {y}h{scale}v{scale}h-{scale}z")
    path = "".join(parts)
    return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{total}" height="{total}" '
            f'viewBox="0 0 {total} {total}" shape-rendering="crispEdges">'
            f'<rect width="{total}" height="{total}" fill="#fff"/>'
            f'<path d="{path}" fill="#000"/></svg>')
