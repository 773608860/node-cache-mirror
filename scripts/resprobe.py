"""从 TS 分片里直接读出视频真实分辨率。

为什么需要它：m3u8 的 RESOLUTION 是上游自己填的，专网里大量线路干脆不填，
填了的也有错的——北京卫视4K 的备线标 1280x720 却在跑 24.9 Mbps。
要按画质排序、要设「不低于 1080p」的门槛，就只能自己解 SPS。

只解宽高，不碰其余参数。解析失败一律返回 None，调用方按「未知」处理，
绝不能让一次解析异常影响整条线路的判定。
"""
from __future__ import annotations


class _BR:
    """按位读取的游标。"""

    __slots__ = ("d", "p", "n")

    def __init__(self, data: bytes):
        self.d = data
        self.p = 0
        self.n = len(data) * 8

    def bit(self) -> int:
        if self.p >= self.n:
            raise EOFError
        v = (self.d[self.p >> 3] >> (7 - (self.p & 7))) & 1
        self.p += 1
        return v

    def bits(self, k: int) -> int:
        v = 0
        for _ in range(k):
            v = (v << 1) | self.bit()
        return v

    def ue(self) -> int:
        """无符号指数哥伦布。"""
        z = 0
        while self.bit() == 0:
            z += 1
            if z > 31:
                raise ValueError("ue too long")
        return ((1 << z) - 1) + (self.bits(z) if z else 0)

    def se(self) -> int:
        k = self.ue()
        return (k + 1) // 2 if k & 1 else -(k // 2)


def _unescape(b: bytes) -> bytes:
    """去掉防竞争字节 00 00 03 → 00 00。"""
    out = bytearray()
    i, n = 0, len(b)
    while i < n:
        if i + 2 < n and b[i] == 0 and b[i + 1] == 0 and b[i + 2] == 3:
            out += b[i:i + 2]
            i += 3
        else:
            out.append(b[i])
            i += 1
    return bytes(out)


def _split_nals(data: bytes):
    """按 Annex-B 起始码切分。"""
    n = len(data)
    starts = []
    i = 0
    while i < n - 3:
        if data[i] == 0 and data[i + 1] == 0 and data[i + 2] == 1:
            starts.append(i + 3)
            i += 3
        else:
            i += 1
    for k, s in enumerate(starts):
        e = starts[k + 1] - 3 if k + 1 < len(starts) else n
        if e > s:
            yield data[s:e]


# 这些 profile 的 SPS 里多一段 chroma_format / scaling list
_H264_HIGH = frozenset((100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135))


def _h264_sps(payload: bytes):
    br = _BR(_unescape(payload))
    profile = br.bits(8)
    br.bits(8)              # constraint flags
    br.bits(8)              # level_idc
    br.ue()                 # seq_parameter_set_id
    chroma = 1
    if profile in _H264_HIGH:
        chroma = br.ue()
        if chroma == 3:
            br.bit()        # separate_colour_plane_flag
        br.ue()             # bit_depth_luma_minus8
        br.ue()             # bit_depth_chroma_minus8
        br.bit()            # qpprime_y_zero_transform_bypass
        if br.bit():        # seq_scaling_matrix_present
            for i in range(8 if chroma != 3 else 12):
                if br.bit():
                    size = 16 if i < 6 else 64
                    last = nxt = 8
                    for _ in range(size):
                        if nxt:
                            nxt = (last + br.se() + 256) % 256
                        last = nxt
    br.ue()                 # log2_max_frame_num_minus4
    poc = br.ue()
    if poc == 0:
        br.ue()
    elif poc == 1:
        br.bit()
        br.se()
        br.se()
        for _ in range(br.ue()):
            br.se()
    br.ue()                 # max_num_ref_frames
    br.bit()                # gaps_in_frame_num
    w_mbs = br.ue() + 1
    h_map = br.ue() + 1
    fmo = br.bit()          # frame_mbs_only_flag
    if not fmo:
        br.bit()            # mb_adaptive_frame_field
    br.bit()                # direct_8x8_inference
    cl = cr = ct = cb = 0
    if br.bit():            # frame_cropping_flag
        cl = br.ue()
        cr = br.ue()
        ct = br.ue()
        cb = br.ue()
    sub_w = 2 if chroma != 3 else 1
    sub_h = 2 if chroma != 3 else 1
    w = w_mbs * 16 - sub_w * (cl + cr)
    h = (2 - fmo) * h_map * 16 - sub_h * (2 - fmo) * (ct + cb)
    return int(w), int(h)


def _skip_ptl(br: "_BR", max_sub: int) -> None:
    """跳过 profile_tier_level：general 段固定 96 bit。"""
    br.bits(96)
    pf, lf = [], []
    for _ in range(max_sub):
        pf.append(br.bit())
        lf.append(br.bit())
    if max_sub > 0:
        for _ in range(max_sub, 8):
            br.bits(2)
    for p in pf:
        if p:
            br.bits(88)
    for l in lf:
        if l:
            br.bits(8)


def _hevc_sps(payload: bytes):
    br = _BR(_unescape(payload))
    br.bits(4)              # sps_video_parameter_set_id
    max_sub = br.bits(3)
    br.bit()                # sps_temporal_id_nesting
    _skip_ptl(br, max_sub)
    br.ue()                 # sps_seq_parameter_set_id
    chroma = br.ue()
    if chroma == 3:
        br.bit()            # separate_colour_plane_flag
    w = br.ue()
    h = br.ue()
    if br.bit():            # conformance_window_flag
        l = br.ue(); r = br.ue(); t = br.ue(); b = br.ue()
        sw = 2 if chroma in (1, 2) else 1
        sh = 2 if chroma == 1 else 1
        w -= sw * (l + r)
        h -= sh * (t + b)
    return int(w), int(h)


def from_ts(data: bytes):
    """从 TS/裸流里找视频 SPS，返回 (w, h, codec) 或 None。

    取「出现次数最多」的那个，而不是第一个。直播分片开头常残留上一个 GOP 甚至
    上一套节目的 SPS，切台瞬间尤其容易混进来；按出现次数投票能压掉这种噪声，
    次数打平时取像素面积大的（宁可报高不报低，避免把真 1080p 报成 720p）。
    """
    if not data:
        return None
    counts: dict[tuple, int] = {}
    order: list[tuple] = []

    def _hit(k) -> None:
        counts[k] = counts.get(k, 0) + 1
        if k not in order:
            order.append(k)

    for nal in _split_nals(data):
        if len(nal) < 4:
            continue
        t = nal[0] & 0x1F
        if t == 7:          # H.264 SPS
            try:
                w, h = _h264_sps(nal[1:])
                if 100 <= w <= 8000 and 100 <= h <= 5000:
                    _hit((w, h, "h264"))
            except Exception:
                pass
        # HEVC 的 NAL 头两字节，最高位必为 0
        if (nal[0] & 0x80) == 0:
            htype = (nal[0] >> 1) & 0x3F
            if htype == 33:  # HEVC SPS
                try:
                    w, h = _hevc_sps(nal[2:])
                    if 100 <= w <= 8000 and 100 <= h <= 5000:
                        _hit((w, h, "hevc"))
                except Exception:
                    pass
    if not order:
        return None
    return max(order, key=lambda k: (counts[k], k[0] * k[1]))
