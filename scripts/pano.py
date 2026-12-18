#!/usr/bin/env python3
"""vr360-studio 全景流水线核心脚本。

子命令:
  refs     从环形长卷裁出给生图模型参考的 3 张小图
  analyze  量长卷的弯拱畸变幅度、推荐接缝裁切位置
  crops    裁出长卷首/中/尾段与首尾对接图，肉眼确认裁切线落点
  compose  拉直长卷 + 周期化 + 天顶/天底合成 -> 2:1 等距柱状全景
  views    从等距柱状图渲染若干透视视角 / 拼成质检联系表
  html     把全景图内嵌进单文件 Pannellum 导览页（内联库 + Blob 补丁）
  tile     8192 高清增强用的分块/回拼（可选步骤）

所有子命令输出到 stdout 的 JSON 都以 "[vr360] " 开头，方便上游解析。
依赖: python3 + pillow + numpy + scipy
"""
import argparse
import base64
import io
import json
import math
import os
import sys

import numpy as np
from PIL import Image
from scipy.ndimage import gaussian_filter1d, gaussian_filter

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ASSETS = os.path.join(SKILL_DIR, "assets")

DEFAULTS = {
    "strip": {"cut0": None, "cut1": None},
    "rectify": {"enabled": True, "seam_top": None, "seam_bot": None, "min_amp": 6.0},
    "periodic": {"blend_w": None, "tone": True, "align": True, "align_iters": 2, "refine": True,
                 "refine_max": 2.5, "low_blend_w": 60, "low_sigma": 8.0, "residual_shifts": None},
    "caps": {"KU": 1.5, "KD": 1.56, "UP": [33.0, 36.0], "DN": [34.0, 38.0]},
    "out": {"w": 4096, "h": 2048},
}


def log(*a):
    print("[vr360]", *a, flush=True)


def deep_merge(base, over):
    out = dict(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_rgb(path):
    return np.asarray(Image.open(path).convert("RGB"), dtype=np.float32)


# ----------------------------------------------------------------------------
# 采样
# ----------------------------------------------------------------------------
def sample_bilinear(img, x, y, wrap_x=False):
    H, W, _ = img.shape
    x0 = np.floor(x).astype(np.int64)
    y0 = np.floor(y).astype(np.int64)
    fx = (x - x0)[..., None].astype(np.float32)
    fy = np.clip(y - y0, 0, 1)[..., None].astype(np.float32)
    if wrap_x:
        x0w = x0 % W; x1w = (x0 + 1) % W
    else:
        x0w = np.clip(x0, 0, W - 1); x1w = np.clip(x0 + 1, 0, W - 1)
    y0c = np.clip(y0, 0, H - 1); y1c = np.clip(y0 + 1, 0, H - 1)
    c00 = img[y0c, x0w]; c10 = img[y0c, x1w]
    c01 = img[y1c, x0w]; c11 = img[y1c, x1w]
    top = c00 * (1 - fx) + c10 * fx
    bot = c01 * (1 - fx) + c11 * fx
    return top * (1 - fy) + bot * fy


# ----------------------------------------------------------------------------
# 长卷弯拱纠偏（rectify）
# ----------------------------------------------------------------------------
def _block_shift(L, x, step, y0, y1, bw, maxs):
    """块匹配: 列块[x,x+bw) 与 列块[x+step,x+step+bw) 在行带[y0,y1) 上的最佳垂直位移。
    返回值 = 右侧块内容需要向下移动多少像素才能与左侧块对齐（亚像素，抛物线拟合）。"""
    H, W = L.shape
    a = L[y0:y1, x:x + bw]; a = a - a.mean(); na = math.sqrt(float((a * a).sum())) + 1e-6
    errs = []
    for dy in range(-maxs, maxs + 1):
        yy0, yy1 = y0 + dy, y1 + dy
        if yy0 < 0 or yy1 > H or x + step + bw > W:
            errs.append(9e9); continue
        b = L[yy0:yy1, x + step:x + step + bw]; b = b - b.mean()
        nb = math.sqrt(float((b * b).sum())) + 1e-6
        errs.append(float(-(a * b).sum() / (na * nb)))
    k = int(np.argmin(errs))
    if 0 < k < len(errs) - 1 and errs[k - 1] < 1e8 and errs[k + 1] < 1e8:
        e0, e1, e2 = errs[k - 1], errs[k], errs[k + 1]
        den = e0 - 2 * e1 + e2
        off = 0.5 * (e0 - e2) / den if abs(den) > 1e-9 else 0.0
    else:
        off = 0.0
    return (k - maxs) + off


def drift_curve(L, y0, y1, anchor, bw, step, maxs):
    """从锚点列向左右累加块位移，得到整条长卷的累计垂直漂移曲线 D(x)。"""
    H, W = L.shape
    pos = [anchor]; D = [0.0]; x = anchor
    while x + step + bw <= W:
        d = _block_shift(L, x, step, y0, y1, bw, maxs)
        x += step
        pos.append(x); D.append(D[-1] + d)
    x = anchor - step; cur = 0.0; p2 = []; d2 = []
    while x >= 0:
        d = _block_shift(L, x, step, y0, y1, bw, maxs)
        cur -= d
        p2.append(x); d2.append(cur); x -= step
    xs = np.array(list(reversed(p2)) + pos, float) + bw / 2
    dd = np.array(list(reversed(d2)) + D, float)
    return xs, dd


def rectify_strip(S, cut0, cut1, cfg, report=None):
    """把长卷拉直：顶部带/底部带各测一条漂移曲线，逐列做纵向仿射，使檐口与地面线水平。"""
    H, W, _ = S.shape
    sc = W / 4096.0
    yt = 160.0 / 1024.0 * H; yb = 890.0 / 1024.0 * H
    L = gaussian_filter1d(S.mean(2), 1.0, axis=0)
    bw = max(32, int(round(128 * sc))); step = max(12, int(round(48 * sc)))
    maxs = max(6, int(round(10 * H / 1024.0)))
    anchor = W // 2
    xs_t, Dt = drift_curve(L, int(round(50 / 1024.0 * H)), int(round(270 / 1024.0 * H)), anchor, bw, step, maxs)
    xs_b, Db = drift_curve(L, int(round(760 / 1024.0 * H)), int(round(1020 / 1024.0 * H)), anchor, bw, step, maxs)
    gx = np.arange(W, dtype=np.float32)
    sig = 40.0 * W / 4096.0
    Dt_g = gaussian_filter1d(np.interp(gx, xs_t, Dt, left=Dt[0], right=Dt[-1]), sig, mode="nearest")
    Db_g = gaussian_filter1d(np.interp(gx, xs_b, Db, left=Db[0], right=Db[-1]), sig, mode="nearest")
    amp_top = float(np.abs(Dt_g - Dt_g[anchor]).max())
    amp_bot = float(np.abs(Db_g - Db_g[anchor]).max())
    info = {"drift_top": round(amp_top, 1), "drift_bot": round(amp_bot, 1)}
    if report is not None:
        report.update(info)

    if amp_top < cfg.get("min_amp", 6.0) and amp_bot < cfg.get("min_amp", 6.0):
        log("漂移幅度 %.1f/%.1f px < 阈值，跳过拉直" % (amp_top, amp_bot))
        info["applied"] = False
        return S.astype(np.uint8), Dt_g, Db_g, info

    ramp = np.clip((gx - cut0) / float(cut1 - cut0), 0, 1.2)
    # 接缝两端目标差：None = 用实测曲线在裁切区间两端的自然差值
    st = cfg.get("seam_top"); sb = cfg.get("seam_bot")
    cur_t = float(Dt_g[cut1] - Dt_g[cut0]); cur_b = float(Db_g[cut1] - Db_g[cut0])
    tgt_t = cur_t if st is None else float(st)
    tgt_b = cur_b if sb is None else float(sb)
    Dt_g = Dt_g + (tgt_t - cur_t) * ramp
    Db_g = Db_g + (tgt_b - cur_b) * ramp
    info.update({"seam_top": round(tgt_t, 1), "seam_bot": round(tgt_b, 1), "applied": True})

    Y = np.arange(H, dtype=np.float32)[:, None]
    k = (Db_g - Dt_g) / (yb - yt)
    const = (Db_g - Dt_g) * yt / (yb - yt)
    y_src = (Y + Dt_g[None, :] - const[None, :]) / (1.0 - k[None, :])
    # 反射边界，避免顶部/底部拉伸涂抹
    y_src = np.abs(y_src)
    y_src = np.where(y_src > H - 1, 2 * (H - 1) - y_src, y_src)
    y_src = np.clip(y_src, 0, H - 1)
    y0 = np.floor(y_src).astype(np.int32); y1 = np.minimum(y0 + 1, H - 1)
    fy = (y_src - y0)[..., None]
    X = np.broadcast_to(np.arange(W)[None, :], (H, W))
    out = S[y0, X, :] * (1 - fy) + S[y1, X, :] * fy
    log("拉直完成: 顶部漂移 %.1fpx 底部 %.1fpx, 接缝差 top=%.1f bot=%.1f" % (amp_top, amp_bot, tgt_t, tgt_b))
    return np.clip(out, 0, 255).astype(np.uint8), Dt_g, Db_g, info


# ----------------------------------------------------------------------------
# 裁切位置推荐（analyze 用）
# ----------------------------------------------------------------------------
def suggest_cut(S):
    """在长卷头尾各找一个「低频素面」的竖直切线，尽量不对着柱/门/展柜等硬边。
    返回 (cut0, cut1)。逻辑: 计算每列竖直边能量（相邻列差分的行均值），
    在 [0.06W,0.22W] 选 cut0、在 [0.86W,0.985W] 选 cut1，使两者能量之和最小且保留宽度 >= 0.78W。"""
    H, W, _ = S.shape
    L = S.mean(2).astype(np.float32)
    col_energy = np.abs(np.diff(L, axis=1)).mean(axis=0)
    col_energy = gaussian_filter1d(col_energy, 12.0)
    lo0, hi0 = int(0.06 * W), int(0.22 * W)
    lo1, hi1 = int(0.86 * W), int(0.985 * W)
    best = None
    minkeep = int(0.78 * W)
    for c0 in range(lo0, hi0 + 1, 2):
        for c1 in range(max(lo1, c0 + minkeep), hi1 + 1, 2):
            c0i = min(c0, W - 1); c1i = min(c1, W - 1)
            e = col_energy[c0i] + col_energy[c1i - 1]
            # 首尾裁切掉的量越均衡越好（轻微惩罚）
            e += 0.002 * col_energy.mean() * abs((c0) - (W - c1)) / 50.0
            if best is None or e < best[0]:
                best = (e, c0, c1)
    return int(best[1]), int(best[2])


# ----------------------------------------------------------------------------
# 周期化（make_periodic）
# ----------------------------------------------------------------------------
def _seam_row_shift(L, cut0, cut1, yc, bw, maxs):
    """在行 yc±40 的小带上量「尾端相对首端」还需向下移动多少像素。"""
    H = L.shape[0]
    y0 = max(0, int(yc - 40)); y1 = min(H, int(yc + 40))
    bw = min(bw, L.shape[1] - cut1)
    if bw < 24:
        return 0.0
    return _block_shift(L, cut0, cut1 - cut0, y0, y1, bw, maxs)


def _edge_pair_residual(P, bw=40, min_grad=3.0, search=12):
    """比较接缝两侧（尾端末端列带 vs 首端起始列带）的水平棱边行位置。
    返回 (ys, dy, w)：dy = y_tail - y_head（>0 表示尾端棱边更低、需把尾端上移）。"""
    from scipy.signal import find_peaks
    H, PW, _ = P.shape
    L = gaussian_filter1d(P.mean(2), 1.0, axis=0)
    bw = int(min(bw, max(8, PW // 8)))
    A = np.median(L[:, PW - 4 - bw:PW - 4], axis=1)   # 接缝左侧（尾端）
    B = np.median(L[:, 4:4 + bw], axis=1)             # 接缝右侧（首端）
    gA = gaussian_filter1d(np.gradient(gaussian_filter1d(A, 1.5)), 2.0)
    gB = gaussian_filter1d(np.gradient(gaussian_filter1d(B, 1.5)), 2.0)
    pkA, _ = find_peaks(np.abs(gA), height=min_grad, distance=8)
    pkB, _ = find_peaks(np.abs(gB), height=min_grad, distance=8)
    ys, dys, ws = [], [], []
    for ya in pkA:
        cand = [yb for yb in pkB if abs(yb - ya) <= search and np.sign(gB[yb]) == np.sign(gA[ya])]
        if not cand:
            continue
        yb = min(cand, key=lambda v: abs(v - ya))
        ys.append(ya); dys.append(float(ya - yb)); ws.append(float(min(abs(gA[ya]), abs(gB[yb]))))
    return np.array(ys, float), np.array(dys, float), np.array(ws, float)


def _edge_ncc_warp(P, max_shift=24, report=None):
    """用边缘图归一化相关找使「尾端棱边对齐首端」的平滑纵向位移 s(t)=a+b*t+c*t^2。
    尾端按 y+s(y) 采样（s>0 内容上移）。返回 (coef, info)。"""
    H, PW, _ = P.shape
    L = gaussian_filter1d(P.mean(2), 1.5, axis=0)
    bw = max(24, int(round(80 * PW / 3358.0)))
    T = L[:, PW - 8 - bw:PW - 8]
    B = L[:, 8:8 + bw]
    ET = np.gradient(gaussian_filter1d(T, 1.0, axis=0), axis=0)
    EB = np.gradient(gaussian_filter1d(B, 1.0, axis=0), axis=0)
    ys = np.arange(H, dtype=np.float32)
    t = ys / max(H - 1.0, 1.0)
    X = np.broadcast_to(np.arange(bw)[None, :], (H, bw))
    eb0 = EB - EB.mean()
    den_eb = float(np.linalg.norm(eb0)) + 1e-9

    def ncc_of(coef):
        s = coef[0] + coef[1] * t + coef[2] * t * t
        yy = np.clip(ys[:, None] + s[:, None], 0, H - 1.001)
        y0 = np.floor(yy).astype(np.int32)
        fy = yy - y0
        y1 = np.minimum(y0 + 1, H - 1)
        Wt = ET[y0, X] * (1 - fy) + ET[y1, X] * fy
        a = Wt - Wt.mean()
        return float((a * eb0).sum() / (float(np.linalg.norm(a)) * den_eb + 1e-9))

    best_sc, best_c = -9.0, (0.0, 0.0, 0.0)
    for a in range(-max_shift, max_shift + 1, 2):
        for b in range(-max_shift // 2, max_shift // 2 + 1, 4):
            sc = ncc_of((a, b, 0.0))
            if sc > best_sc:
                best_sc, best_c = sc, (float(a), float(b), 0.0)
    c = list(best_c)
    for steps in [(2, 2, 4), (1, 1, 2)]:
        improved, guard = True, 0
        while improved and guard < 14:
            improved, guard = False, guard + 1
            for i in range(3):
                for d in (-steps[i], steps[i]):
                    cc = c[:]; cc[i] += d
                    sc = ncc_of(cc)
                    if sc > best_sc + 1e-6:
                        best_sc, c, improved = sc, cc, True
    info = {"ncc": round(best_sc, 3), "s_top": round(c[0], 1),
            "s_mid": round(c[0] + 0.5 * c[1] + 0.25 * c[2], 1),
            "s_bot": round(c[0] + c[1] + c[2], 1)}
    if report is not None:
        report.update(info)
    return c, info


def _warp_tail_rows(P, s_vals, cols_ramp, ys):
    """按行位移 s(y)*ramp(col) 采样（s>0 内容上移）。"""
    H, PW, _ = P.shape
    yy = np.clip(ys[:, None] + s_vals[:, None] * cols_ramp, 0, H - 1.001)
    y0 = np.floor(yy).astype(np.int32)
    fy = (yy - y0)[..., None]
    y1 = np.minimum(y0 + 1, H - 1)
    X = np.broadcast_to(np.arange(PW)[None, :], (H, PW))
    return P[y0, X, :] * (1 - fy) + P[y1, X, :] * fy


def _seam_align(P, cfg, sc, report=None):
    """接缝两侧纵向自动对齐：粗对齐（边缘图 NCC，二次多项式，最多 N 轮）+ 精修（实测棱边对，核平滑，有界）。"""
    H, PW, _ = P.shape
    ys = np.arange(H, dtype=np.float32)
    ramp_w = max(120, int(round(500 * sc)))
    cr = np.clip((np.arange(PW, dtype=np.float32) - (PW - ramp_w)) / float(ramp_w), 0, 1)
    cols_ramp = (cr * cr * (3 - 2 * cr))[None, :]
    info_all = {"coarse": [], "refine": None}

    for it in range(int(cfg.get("align_iters", 2))):
        c, info = _edge_ncc_warp(P, int(cfg.get("max_shift", 24)))
        info_all["coarse"].append(info)
        t = ys / max(H - 1.0, 1.0)
        s = c[0] + c[1] * t + c[2] * t * t
        P = _warp_tail_rows(P, s, cols_ramp, ys)
        if abs(c[0]) < 0.4 and abs(c[1]) < 0.4 and abs(c[2]) < 0.4:
            break

    if cfg.get("refine", True):
        ye, dy, wt = _edge_pair_residual(P)
        if len(ye) >= 5:
            rms0 = float(np.sqrt((wt * dy * dy).sum() / max(wt.sum(), 1e-9)))
            if rms0 > 0.7:
                t = ye / max(H - 1.0, 1.0)
                ts = np.linspace(0.0, 1.0, 17)
                vals = []
                for x in ts:
                    w = wt * np.exp(-0.5 * ((t - x) / 0.18) ** 2)
                    vals.append(float((w * dy).sum() / (w.sum() + 1e-9)))
                vals = gaussian_filter1d(np.array(vals, dtype=np.float32), 1.0, mode="nearest")
                cap = float(cfg.get("refine_max", 2.5))
                vals = np.clip(vals, -cap, cap)
                corr = np.interp(ys / max(H - 1.0, 1.0), ts, vals).astype(np.float32)
                P = _warp_tail_rows(P, corr, cols_ramp, ys)
                ye2, dy2, wt2 = _edge_pair_residual(P)
                rms1 = float(np.sqrt((wt2 * dy2 * dy2).sum() / max(wt2.sum(), 1e-9))) if len(ye2) else 0.0
                info_all["refine"] = {"pairs": int(len(ye)), "rms_before": round(rms0, 2),
                                      "rms_after": round(rms1, 2), "max_corr": round(float(cap), 1)}
    if report is not None:
        report["align"] = info_all
    return P


def _fold_blend(P, w, sc, low_w, low_sig):
    """接缝融合：低频带用宽过渡（low_w 列），细节用窄过渡（w 列），消除亮度/色温接缝同时不糊细节。"""
    H, PW, _ = P.shape
    Wlow = int(round(low_w * sc))
    if Wlow >= 8 and Wlow * 2 < PW:
        Wlow = min(Wlow, PW // 2)
        sig = float(low_sig) * sc
        lowP = gaussian_filter(P, sigma=(sig, sig, 0), mode="nearest")
        highP = P - lowP
        A_low = lowP[:, PW - Wlow:]; B_low = lowP[:, :Wlow]
        A_hi = highP[:, PW - Wlow:]; B_hi = highP[:, :Wlow]
        tw = np.arange(Wlow, dtype=np.float32) / max(Wlow - 1, 1)
        tw = (tw * tw * (3 - 2 * tw))[None, :, None]
        th = np.clip((np.arange(Wlow, dtype=np.float32) + 0.5) / max(w, 1), 0, 1)
        th = (th * th * (3 - 2 * th))[None, :, None]
        P[:, :Wlow] = A_low * (1 - tw) + B_low * tw + A_hi * (1 - th) + B_hi * th
    if w >= 2:
        t = (np.arange(w, dtype=np.float32) + 0.5) / w
        t = (t * t * (3 - 2 * t))[None, :, None]
        Aa = P[:, PW - w:PW, :].copy(); Bb = P[:, :w, :].copy()
        P[:, :w, :] = Aa * (1 - t) + Bb * t
    return P


def make_periodic(S, cut0, cut1, cfg, report=None):
    """保留 S[cut0:cut1] 作为 360° 周期条带：
    (0) 接缝两侧纵向自动对齐（先测后修：边缘图 NCC 粗对齐 + 实测水平棱边精修，有界）；
    (1) 全高首尾色调匹配（尾部向首部靠拢，逐行段平移 RGB 均值）；
    (2) 首尾折叠融合：低频宽带过渡 + 细节窄带交叉淡化；
    (3) 兼容旧参数 residual_shifts（仅 align=False 时生效）。
    返回 P, c0, PW。"""
    P = S[:, cut0:cut1].copy().astype(np.float32)
    H, PW, _ = P.shape
    ys = np.arange(H, dtype=np.float32)
    sc = PW / 3358.0
    w = cfg.get("blend_w")
    if w is None:
        w = max(4, int(round(8 * sc)))
    w = int(w)
    if w % 2 == 1:
        w += 1  # 偶数宽度让接缝落在两像素之间，避免单列奇偶偏差
    subtotal = {}

    align_on = bool(cfg.get("align", True))
    if align_on:
        ye, dy, wt = _edge_pair_residual(P)
        if len(ye) >= 3:
            subtotal["seam_before"] = {"pairs": int(len(ye)),
                                       "med_abs": round(float(np.median(np.abs(dy))), 2),
                                       "max_abs": round(float(np.abs(dy).max()), 2)}
        P = _seam_align(P, cfg, sc, report)

    xramp = np.clip((np.arange(PW, dtype=np.float32) - (PW - 1 - 650 * sc)) / (650 * sc), 0, 1)
    xramp = (xramp * xramp * (3 - 2 * xramp))[None, :]
    if cfg.get("tone", True):
        # 头带与尾带（各取内侧 42*sc 列的均值）逐行比较，尾部向首部靠拢（全高 0..H）
        bw_t = max(8, int(round(42 * sc)))
        t0 = max(2, int(round(PW - 8 * sc))); t1 = max(t0 + 2, int(round(PW - 2 * sc)))
        Ah = P[:, 2:2 + bw_t].mean(axis=1)
        Bt = P[:, t0:t1].mean(axis=1)
        step = max(12, int(round(36 * sc)))
        r0 = int(round(8 / 1024.0 * H)); r1 = int(round((1024 - 8) / 1024.0 * H))
        ctrs = np.arange(r0 + step // 2, r1, step, dtype=np.float32)
        dl = []
        for c in ctrs:
            y0 = max(r0, int(c - step // 2)); y1 = min(r1, int(c + step // 2))
            dl.append(Ah[y0:y1].mean(axis=0) - Bt[y0:y1].mean(axis=0))
        dl = gaussian_filter1d(np.array(dl), 1.2, axis=0)
        delta_y = np.stack([np.interp(ys, ctrs, dl[:, k]) for k in range(3)], axis=1)
        delta_y = gaussian_filter1d(delta_y, 10.0, axis=0)
        P = P + delta_y[:, None, :] * xramp[:, :, None]
        subtotal["tone_delta"] = [np.round(delta_y[int(f * (H - 1))], 1).tolist() for f in (0.12, 0.25, 0.5, 0.75)]

    rs = cfg.get("residual_shifts", None)
    if (not align_on) and rs is not None and len(rs) > 0:
        # 旧参数兼容：按行高比例列出 9 个控制行的残差位移(px)
        ctry = np.array([0, 150, 230, 325, 450, 600, 745, 850, 1024], dtype=np.float32) * (H / 1024.0)
        shifts = np.array(rs, dtype=np.float32)
        if len(shifts) != len(ctry):
            raise ValueError("residual_shifts 需要 %d 个数" % len(ctry))
        sy = np.interp(ys, ctry, shifts).astype(np.float32)
        src = np.clip(ys[:, None] - sy[:, None] * xramp, 0, H - 1.001)
        y0 = np.floor(src).astype(np.int32); y1 = np.minimum(y0 + 1, H - 1)
        fy = (src - y0)[..., None]
        X = np.broadcast_to(np.arange(PW)[None, :], (H, PW))
        P = P[y0, X, :] * (1 - fy) + P[y1, X, :] * fy

    P = _fold_blend(P, w, sc, float(cfg.get("low_blend_w", 60)), float(cfg.get("low_sigma", 8.0)))

    # 成品接缝核验：强水平棱边高差
    ye, dy, wt = _edge_pair_residual(P)
    if len(ye):
        subtotal["seam_check"] = {"pairs": int(len(ye)),
                                  "med_abs": round(float(np.median(np.abs(dy))), 2),
                                  "max_abs": round(float(np.abs(dy).max()), 2)}
        log("接缝对齐: 配对强棱边 %d 条, 高差中位 %.1fpx, 最大 %.1fpx"
            % (len(ye), float(np.median(np.abs(dy))), float(np.abs(dy).max())))
    if report is not None:
        report.update(subtotal)
    c0 = int((2048 - cut0) % PW)
    return np.clip(P, 0, 255), c0, PW


# ----------------------------------------------------------------------------
# 合成（compose）
# ----------------------------------------------------------------------------
def smooth(t):
    t = np.clip(t, 0, 1)
    return t * t * (3 - 2 * t)


def compose_equirect(strip, up, dn, cut0, cut1, cfg, do_rectify=True, report=None):
    H, W, _ = strip.shape
    out_w = int(cfg["out"]["w"]); out_h = int(cfg["out"]["h"])
    if do_rectify:
        strip, _, _, rinfo = rectify_strip(strip, cut0, cut1, cfg["rectify"], report)
    else:
        rinfo = {"applied": False}
    P, c0, PW = make_periodic(strip, cut0, cut1, cfg["periodic"], report=report)
    fP = PW / (2 * math.pi)
    CU, CD = cfg["caps"]["KU"], cfg["caps"]["KD"]
    UP0, UP1 = cfg["caps"]["UP"]; DN0, DN1 = cfg["caps"]["DN"]

    px = (np.arange(out_w) + 0.5)[None, :]
    py = (np.arange(out_h) + 0.5)[:, None]
    theta = (px / out_w - 0.5) * 2 * math.pi
    phi = (0.5 - py / out_h) * math.pi
    TH = np.broadcast_to(theta, (out_h, out_w))
    PH = np.broadcast_to(phi, (out_h, out_w))
    dx = np.cos(PH) * np.sin(TH)
    dy = np.sin(PH)
    dz = np.cos(PH) * np.cos(TH)

    sx = c0 + TH / (2 * math.pi) * PW
    sy = (H / 2.0) - fP * np.tan(PH)
    strip_col = sample_bilinear(P, sx, sy, wrap_x=True)

    N = up.shape[0]
    depthU = np.maximum(dy, 1e-6)
    nu_x = dx / (CU * depthU); nu_y = -dz / (CU * depthU)
    validU = (dy > 1e-4) & (np.abs(nu_x) <= 1.0) & (np.abs(nu_y) <= 1.0)
    uu = (nu_x + 1) / 2 * N - 0.5; vu = (1 - nu_y) / 2 * N - 0.5
    up_col = sample_bilinear(up, uu, vu)

    depthD = np.maximum(-dy, 1e-6)
    nd_x = dx / (CD * depthD); nd_y = dz / (CD * depthD)
    validD = (dy < -1e-4) & (np.abs(nd_x) <= 1.0) & (np.abs(nd_y) <= 1.0)
    ud = (nd_x + 1) / 2 * N - 0.5; vd = (1 - nd_y) / 2 * N - 0.5
    dn_col = sample_bilinear(dn, ud, vd)

    phi_deg = np.degrees(PH)

    def ring_mean(arr, mask):
        return arr[mask].reshape(-1, 3).mean(axis=0)

    mU = validU & (phi_deg >= UP0) & (phi_deg <= UP1)
    mD = validD & (phi_deg <= -DN0) & (phi_deg >= -DN1)
    if mU.sum() < 10:
        raise ValueError("天顶融合带 UP=%s 内没有有效采样（调大 KU 或把 UP 下移）" % (cfg["caps"]["UP"],))
    if mD.sum() < 10:
        raise ValueError("天底融合带 DN=%s 内没有有效采样（调大 KD 或把 DN 下移）" % (cfg["caps"]["DN"],))
    gU = ring_mean(strip_col, mU) / np.maximum(ring_mean(up_col, mU), 1e-3)
    gD = ring_mean(strip_col, mD) / np.maximum(ring_mean(dn_col, mD), 1e-3)
    up_col *= gU; dn_col *= gD

    tU = smooth((phi_deg - UP0) / max(UP1 - UP0, 1e-3))
    wU = np.where(validU, tU, 0.0)[..., None]
    tD = smooth((-phi_deg - DN0) / max(DN1 - DN0, 1e-3))
    wD = np.where(validD, tD, 0.0)[..., None]
    wS = np.clip(1.0 - wU - wD, 0, 1)
    out = strip_col * wS + up_col * wU + dn_col * wD
    out = np.clip(out, 0, 255).astype(np.uint8)

    yaw_seam = (-c0 / float(PW) * 360.0 + 180.0) % 360.0 - 180.0
    if report is not None:
        report.update({
            "cap_valid": {"top_from": round(math.degrees(math.atan(1.0 / CU)), 1),
                          "bot_from": round(math.degrees(math.atan(1.0 / CD)), 1)},
            "gain_up": np.round(gU, 3).tolist(), "gain_dn": np.round(gD, 3).tolist(),
            "c0": c0, "PW": PW, "seam_yaw": round(yaw_seam, 1),
            "out": [int(out_w), int(out_h)],
        })
    log("合成完成 %dx%d 接缝方位 yaw=%.1f° 天顶cap自%.1f° 天底cap自%.1f°" %
        (out_w, out_h, yaw_seam, math.degrees(math.atan(1.0 / CU)), math.degrees(math.atan(1.0 / CD))))
    return out, {"seam_yaw": yaw_seam, "c0": c0, "PW": PW}


# ----------------------------------------------------------------------------
# 透视视图（质检/热点定位用，等价 Pannellum 直线渲染）
# ----------------------------------------------------------------------------
def render_view(equirect, yaw_deg, pitch_deg, hfov_deg, out_w=720, aspect=None):
    W, H = equirect.size
    out_h = int(round(out_w / (aspect if aspect else 16 / 10)))
    f = (out_w / 2.0) / math.tan(math.radians(hfov_deg) / 2.0)
    xs = (np.arange(out_w) + 0.5 - out_w / 2.0)[None, :]
    ys = (out_h / 2.0 - (np.arange(out_h) + 0.5))[:, None]
    cam = np.stack([xs * np.ones_like(ys), ys * np.ones_like(xs), np.full((out_h, out_w), f)], -1)
    cam /= np.linalg.norm(cam, axis=-1, keepdims=True)
    yaw = math.radians(yaw_deg); pitch = math.radians(pitch_deg)
    F = np.array([math.cos(pitch) * math.sin(yaw), math.sin(pitch), math.cos(pitch) * math.cos(yaw)])
    R = np.array([math.cos(yaw), 0.0, -math.sin(yaw)])
    U = np.array([-math.sin(pitch) * math.sin(yaw), math.cos(pitch), -math.sin(pitch) * math.cos(yaw)])
    d = cam[..., 0:1] * R + cam[..., 1:2] * U + cam[..., 2:3] * F
    dx, dy, dz = d[..., 0], d[..., 1], d[..., 2]
    yaw_d = np.arctan2(dx, dz); pitch_d = np.arcsin(np.clip(dy, -1, 1))
    src_x = (yaw_d / (2 * np.pi) + 0.5) * W - 0.5
    src_y = (0.5 - pitch_d / np.pi) * H - 0.5
    x0 = np.floor(src_x).astype(np.int64); y0 = np.floor(src_y).astype(np.int64)
    fx = (src_x - x0)[..., None]; fy = (np.clip(src_y - y0, 0, 1))[..., None]
    y0c = np.clip(y0, 0, H - 1); y1c = np.clip(y0 + 1, 0, H - 1)
    a = np.asarray(equirect, dtype=np.float32)
    x0m = x0 % W; x1m = (x0 + 1) % W
    top = a[y0c, x0m] * (1 - fx) + a[y0c, x1m] * fx
    bot = a[y1c, x0m] * (1 - fx) + a[y1c, x1m] * fx
    out = top * (1 - fy) + bot * fy
    return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8))


# ----------------------------------------------------------------------------
# 子命令
# ----------------------------------------------------------------------------
def cmd_refs(a):
    os.makedirs(a.outdir, exist_ok=True)
    im = Image.open(a.strip).convert("RGB")
    W, H = im.size
    # 1) 整幅长卷（宽度压到 <=1600，给天底/天顶做整体风格参考）
    full = im.resize((1536, int(round(H * 1536 / W))), Image.LANCZOS)
    full.save(os.path.join(a.outdir, "ref_strip_full.jpg"), quality=92)
    # 2) 墙顶檐口局部（长卷横向中段 33%~66%，取顶部 28% 高度）
    x0 = int(W * 0.33); x1 = int(W * 0.66); y1 = int(H * 0.28)
    top = im.crop((x0, 0, x1, y1))
    top.save(os.path.join(a.outdir, "ref_strip_top.jpg"), quality=92)
    # 3) 天底参考用一张中等宽度长卷
    mid = im.resize((1400, int(round(H * 1400 / W))), Image.LANCZOS)
    mid.save(os.path.join(a.outdir, "ref_strip.jpg"), quality=90)
    log(json.dumps({"ok": True, "files": ["ref_strip_full.jpg", "ref_strip_top.jpg", "ref_strip.jpg"],
                    "strip_size": [W, H]}, ensure_ascii=False))


def cmd_analyze(a):
    S = load_rgb(a.strip)
    H, W, _ = S.shape
    rep = {}
    cut0, cut1 = suggest_cut(S)
    if a.cut0 is not None:
        cut0 = a.cut0
    if a.cut1 is not None:
        cut1 = a.cut1
    # 试算漂移幅度（用同一套锚点算法，但不改图）
    L = gaussian_filter1d(S.mean(2), 1.0, axis=0)
    sc = W / 4096.0
    bw = max(32, int(round(128 * sc))); step = max(12, int(round(48 * sc)))
    maxs = max(6, int(round(10 * H / 1024.0)))
    xs_t, Dt = drift_curve(L, int(round(50 / 1024.0 * H)), int(round(270 / 1024.0 * H)), W // 2, bw, step, maxs)
    xs_b, Db = drift_curve(L, int(round(760 / 1024.0 * H)), int(round(1020 / 1024.0 * H)), W // 2, bw, step, maxs)
    gx = np.arange(W, dtype=np.float32)
    Dt_g = gaussian_filter1d(np.interp(gx, xs_t, Dt, left=Dt[0], right=Dt[-1]), 40.0 * sc, mode="nearest")
    Db_g = gaussian_filter1d(np.interp(gx, xs_b, Db, left=Db[0], right=Db[-1]), 40.0 * sc, mode="nearest")
    rep = {
        "ok": True, "strip": [W, H], "ratio": round(W / H, 2),
        "suggest_cut": [cut0, cut1], "kept_width": cut1 - cut0,
        "drift_top_amp": round(float(np.abs(Dt_g - Dt_g[W // 2]).max()), 1),
        "drift_bot_amp": round(float(np.abs(Db_g - Db_g[W // 2]).max()), 1),
        "seam_yaw_deg": round(-((2048 - cut0) % (cut1 - cut0)) / float(cut1 - cut0) * 360.0, 1),
    }
    log(json.dumps(rep, ensure_ascii=False))


def cmd_compose(a):
    cfg = json.loads(json.dumps(DEFAULTS))
    if a.config:
        with open(a.config, encoding="utf-8") as f:
            cfg = deep_merge(cfg, json.load(f))
    strip = load_rgb(a.strip)
    up = load_rgb(a.up); dn = load_rgb(a.down)
    H, W, _ = strip.shape
    cut0 = a.cut0 if a.cut0 is not None else cfg["strip"].get("cut0")
    cut1 = a.cut1 if a.cut1 is not None else cfg["strip"].get("cut1")
    if cut0 is None or cut1 is None:
        c0, c1 = suggest_cut(strip)
        cut0 = c0 if cut0 is None else cut0
        cut1 = c1 if cut1 is None else cut1
        log("未指定裁切，自动推荐 cut=%d..%d" % (cut0, cut1))
    report = {"cut": [int(cut0), int(cut1)], "strip": [int(W), int(H)]}
    out, extra = compose_equirect(strip, up, dn, int(cut0), int(cut1), cfg,
                                  do_rectify=bool(cfg["rectify"].get("enabled", True)), report=report)
    Image.fromarray(out).save(a.out)
    report.update(extra); report["ok"] = True; report["file"] = os.path.abspath(a.out)
    log(json.dumps(report, ensure_ascii=False))


def cmd_views(a):
    im = Image.open(a.equirect).convert("RGB")
    specs = []
    if a.view:
        for v in a.view:
            parts = [p.strip() for p in v.split(",")]
            yaw = float(parts[0]); pitch = float(parts[1])
            hfov = float(parts[2]) if len(parts) > 2 else 110.0
            label = parts[3] if len(parts) > 3 else "y%s_p%s" % (parts[0], parts[1])
            specs.append((label, yaw, pitch, hfov))
    if a.preset or not specs:
        specs += [
            ("front", 0, 5, 108), ("back", 180, 5, 108), ("left", -90, 5, 108), ("right", 90, 5, 108),
            ("up45", 0, 45, 100), ("up65", 0, 65, 100), ("up82", 0, 82, 100),
            ("dn45", 0, -45, 100), ("dn62", 0, -62, 100), ("dn82", 0, -82, 100),
        ]
    os.makedirs(a.outdir, exist_ok=True)
    ims = []
    for (label, yaw, pitch, hfov) in specs:
        v = render_view(im, yaw, pitch, hfov, a.width)
        v.save(os.path.join(a.outdir, "view_%s.jpg" % label), quality=88)
        ims.append((label, v))
    if a.sheet and len(ims) > 1:
        cols = 2 if len(ims) <= 4 else 3
        tw, th = 520, int(round(520 / 1.6))
        rows = (len(ims) + cols - 1) // cols
        sheet = Image.new("RGB", (cols * tw, rows * th), (245, 247, 251))
        for i, (label, v) in enumerate(ims):
            sheet.paste(v.resize((tw, th), Image.LANCZOS), ((i % cols) * tw, (i // cols) * th))
        sheet.save(a.sheet, quality=85)
    log(json.dumps({"ok": True, "views": [s[0] for s in specs], "dir": os.path.abspath(a.outdir),
                    "sheet": os.path.abspath(a.sheet) if a.sheet else None}, ensure_ascii=False))


def _css_tint(css, accent):
    rgb = tuple(int(accent[i:i + 2], 16) for i in (1, 3, 5))
    css = css.replace("#2C6BED", accent.upper()).replace("#1f56cc", accent.upper())
    css = css.replace("rgba(44, 107, 237,", "rgba(%d, %d, %d," % rgb)
    return css


def cmd_html(a):
    cfg = {}
    if a.config:
        with open(a.config, encoding="utf-8") as f:
            cfg = json.load(f)
    title = cfg.get("title") or a.title or "360° 全景导览"
    eyebrow = cfg.get("eyebrow", "展点讲解")
    tip = cfg.get("tip", "拖动查看四周，点击圆点看讲解")
    accent = cfg.get("accent", "#2C6BED")
    start = {"yaw": 0, "pitch": 5, "hfov": 108, "minHfov": 42, "maxHfov": 125, "minPitch": -80, "maxPitch": 82}
    start.update(cfg.get("start", {}))
    spots = cfg.get("hotspots", [])
    if not spots:
        raise SystemExit("配置里没有 hotspots；至少给 1 个 {id,yaw,pitch,title,text}")

    img_path = a.image
    ext = os.path.splitext(img_path)[1].lower()
    mime = "image/png" if ext == ".png" else "image/jpeg"
    raw = open(img_path, "rb").read()
    if ext == ".png" and len(raw) > 4 * 1024 * 1024:
        log("提示: PNG 体积较大（%.1fMB），建议先转 JPEG(q91) 以缩小 HTML" % (len(raw) / 1048576.0))
    b64 = base64.b64encode(raw).decode()
    lines = "\n".join(b64[i:i + 120] for i in range(0, len(b64), 120))

    pcss = _css_tint(open(os.path.join(ASSETS, "pannellum.css"), encoding="utf-8").read(), accent)
    page = _css_tint(open(os.path.join(ASSETS, "page.css"), encoding="utf-8").read(), accent)
    pjs = open(os.path.join(ASSETS, "pannellum.js"), encoding="utf-8").read()

    info_js = []
    for s in spots:
        info_js.append("        %s: {\n          title: %s,\n          text: %s\n        }" % (
            json.dumps(str(s["id"])), json.dumps(s["title"], ensure_ascii=False), json.dumps(s.get("text", ""), ensure_ascii=False)))
    spots_js = []
    for s in spots:
        spots_js.append("""          {
            pitch: %s,
            yaw: %s,
            cssClass: "guide-dot",
            clickHandlerFunc: function (event, key) { openInfo(key); },
            clickHandlerArgs: %s
          }""" % (json.dumps(float(s.get("pitch", 0))), json.dumps(float(s.get("yaw", 0))), json.dumps(str(s["id"]))))

    html = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>%(title)s</title>
  <style>
%(pcss)s
  </style>
  <style>
%(page)s
  </style>
</head>
<body>
  <header class="topbar">
    <span class="mark" aria-hidden="true"></span>
    <h1>%(title)s</h1>
  </header>

  <main class="stage">
    <div class="viewer-wrap">
      <div id="panorama"></div>

      <aside class="info-card" id="infoCard" role="dialog" aria-live="polite" aria-label="展点讲解">
        <button class="card-close" id="cardClose" type="button" aria-label="关闭讲解">&times;</button>
        <span class="card-eyebrow">%(eyebrow)s</span>
        <h2 id="cardTitle"></h2>
        <p id="cardText"></p>
      </aside>
    </div>
  </main>

  <footer class="tipbar">
    <p class="tip"><span class="tip-dot" aria-hidden="true"></span>%(tip)s</p>
  </footer>

  <script id="pano-data" type="application/octet-stream">
%(b64lines)s
</script>
  <script>
%(pjs)s
  </script>
  <script>
    (function () {
      var HOTSPOT_INFO = {
%(info)s
      };

      var card = document.getElementById("infoCard");
      var cardTitle = document.getElementById("cardTitle");
      var cardText = document.getElementById("cardText");
      var cardClose = document.getElementById("cardClose");

      function openInfo(key) {
        var info = HOTSPOT_INFO[key];
        if (!info) { return; }
        cardTitle.textContent = info.title;
        cardText.textContent = info.text;
        card.classList.add("open");
      }

      function closeInfo() {
        card.classList.remove("open");
      }

      cardClose.addEventListener("click", closeInfo);

      // 内嵌全景图：直接解码成 Blob 交给内联的 Pannellum（不走 XHR），离线单文件也能加载
      var panoUrl = (function () {
        var node = document.getElementById("pano-data");
        var b64 = node.textContent.replace(/\\s+/g, "");
        var bin = atob(b64);
        var bytes = new Uint8Array(bin.length);
        for (var i = 0; i < bin.length; i++) {
          bytes[i] = bin.charCodeAt(i);
        }
        window.__PANORAMA_BLOB__ = new Blob([bytes], { type: "%(mime)s" });
        return "blob:embedded-panorama";
      })();

      pannellum.viewer("panorama", {
        type: "equirectangular",
        panorama: panoUrl,
        autoLoad: true,
        draggable: true,
        mouseZoom: true,
        showZoomCtrl: true,
        showFullscreenCtrl: true,
        compass: false,
        yaw: %(yaw)s,
        pitch: %(pitch)s,
        hfov: %(hfov)s,
        minHfov: %(minHfov)s,
        maxHfov: %(maxHfov)s,
        minPitch: %(minPitch)s,
        maxPitch: %(maxPitch)s,
        hotSpots: [
%(spots)s
        ]
      });
    })();
  </script>
</body>
</html>
""" % {
        "title": title, "eyebrow": eyebrow, "tip": tip,
        "pcss": pcss, "page": page, "pjs": pjs, "b64lines": lines, "mime": mime,
        "info": ",\n".join(info_js), "spots": ",\n".join(spots_js),
        "yaw": json.dumps(start["yaw"]), "pitch": json.dumps(start["pitch"]), "hfov": json.dumps(start["hfov"]),
        "minHfov": json.dumps(start["minHfov"]), "maxHfov": json.dumps(start["maxHfov"]),
        "minPitch": json.dumps(start["minPitch"]), "maxPitch": json.dumps(start["maxPitch"]),
    }
    with open(a.out, "w", encoding="utf-8") as f:
        f.write(html)
    log(json.dumps({"ok": True, "file": os.path.abspath(a.out), "html_mb": round(len(html) / 1048576.0, 2),
                    "embed_mb": round(len(raw) / 1048576.0, 2), "hotspots": len(spots)}, ensure_ascii=False))


def cmd_crops(a):
    """把长卷首段 / 中段 / 尾段裁出来存 jpg，方便肉眼确认裁切线落点（素墙 / 断柱 / 重复内容）。"""
    im = Image.open(a.strip).convert("RGB")
    W, H = im.size
    os.makedirs(a.outdir, exist_ok=True)
    seg = int(W * a.pct / 100.0)
    pieces = {"head": (0, seg), "mid": (W // 2 - seg // 2, W // 2 + seg // 2), "tail": (W - seg, W)}
    for k, (x0, x1) in pieces.items():
        c = im.crop((x0, 0, x1, H))
        c.save(os.path.join(a.outdir, "strip_%s.jpg" % k), quality=92)
    # 头尾拼接对照：把尾段接在首段左边，模拟 wrap 后接缝两侧的样子
    hw = seg // 2
    seam = Image.new("RGB", (hw * 2, H))
    seam.paste(im.crop((W - hw, 0, W, H)), (0, 0))
    seam.paste(im.crop((0, 0, hw, H)), (hw, 0))
    seam.save(os.path.join(a.outdir, "strip_seam_join.jpg"), quality=92)
    log(json.dumps({"ok": True, "dir": os.path.abspath(a.outdir),
                    "files": ["strip_head.jpg", "strip_mid.jpg", "strip_tail.jpg", "strip_seam_join.jpg"],
                    "note": "strip_seam_join.jpg 中间竖线就是 x=0 处的天然接缝；把它对到素墙上再定 cut0/cut1"},
                   ensure_ascii=False))


def cmd_tile(a):
    if a.action == "split":
        im = Image.open(a.equirect).convert("RGB")
        W, H = im.size
        if (W, H) != (4096, 2048):
            log("警告: 分块按 4096x2048 设计，当前 %dx%d，将按比例切" % (W, H))
        ry, rx = H // 4, W // 4
        arr = np.asarray(im)
        rolled = np.roll(arr, (ry, rx), axis=(0, 1))
        imr = Image.fromarray(rolled)
        os.makedirs(a.outdir, exist_ok=True)
        hw, hh = W // 2, H // 2
        names = {"tl": (0, 0), "tr": (hw, 0), "bl": (0, hh), "br": (hw, hh)}
        for k, (x, y) in names.items():
            t = imr.crop((x, y, x + hw, y + hh))
            t.save(os.path.join(a.outdir, "tile_%s.jpg" % k), quality=95, subsampling=0)
        log(json.dumps({"ok": True, "tiles": ["tile_tl.jpg", "tile_tr.jpg", "tile_bl.jpg", "tile_br.jpg"],
                        "tile_size": [hw, hh], "roll": [ry, rx], "axis_note": "roll=(y,x)"}, ensure_ascii=False))
    elif a.action == "stitch":
        tl = Image.open(os.path.join(a.tiles, "tile_tl.jpg")); hw, hh = tl.size
        W2, H2 = hw * 2, hh * 2
        tiles = {"tl": (0, 0), "tr": (hw, 0), "bl": (0, hh), "br": (hw, hh)}
        big = np.zeros((H2, W2, 3), dtype=np.float32)
        for k, (x, y) in tiles.items():
            t = Image.open(os.path.join(a.tiles, "tile_%s.jpg" % k)).convert("RGB")
            if t.size != (hw, hh):
                t = t.resize((hw, hh), Image.LANCZOS)
            big[y:y + hh, x:x + hw] = np.asarray(t, dtype=np.float32)
        # 四条分块缝做 ±fw 像素线性羽化（增强模型拼缝常见 1-2px 亮线）
        fw = 10
        for (axis, pos) in ((1, hw), (0, hh)):
            if axis == 1:
                for i in range(1, fw + 1):
                    a_col = big[:, pos - i, :]; b_col = big[:, pos + i - 1, :]
                    m = (a_col + b_col) * 0.5
                    wgt = 1.0 - i / float(fw + 1)
                    big[:, pos - i, :] = a_col * (1 - wgt * 0.5) + m * (wgt * 0.5)
                    big[:, pos + i - 1, :] = b_col * (1 - wgt * 0.5) + m * (wgt * 0.5)
            else:
                for i in range(1, fw + 1):
                    a_row = big[pos - i, :, :]; b_row = big[pos + i - 1, :, :]
                    m = (a_row + b_row) * 0.5
                    wgt = 1.0 - i / float(fw + 1)
                    big[pos - i, :, :] = a_row * (1 - wgt * 0.5) + m * (wgt * 0.5)
                    big[pos + i - 1, :, :] = b_row * (1 - wgt * 0.5) + m * (wgt * 0.5)
        ry, rx = H2 // 4, W2 // 4
        back = np.roll(big, (-ry, -rx), axis=(0, 1))
        Image.fromarray(np.clip(back, 0, 255).astype(np.uint8)).save(a.out)
        log(json.dumps({"ok": True, "file": os.path.abspath(a.out), "size": [W2, H2],
                        "note": "如某区域不如增强前（如低对比地面），可把原图该区域 2x 平滑插值贴回"}, ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser(prog="pano.py", description="vr360-studio 全景流水线")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("refs"); p.add_argument("--strip", required=True); p.add_argument("--outdir", required=True)
    p.set_defaults(fn=cmd_refs)

    p = sub.add_parser("analyze"); p.add_argument("--strip", required=True)
    p.add_argument("--cut0", type=int); p.add_argument("--cut1", type=int)
    p.set_defaults(fn=cmd_analyze)

    p = sub.add_parser("compose"); p.add_argument("--strip", required=True)
    p.add_argument("--up", required=True); p.add_argument("--down", required=True)
    p.add_argument("--out", required=True); p.add_argument("--config")
    p.add_argument("--cut0", type=int); p.add_argument("--cut1", type=int)
    p.set_defaults(fn=cmd_compose)

    p = sub.add_parser("views"); p.add_argument("--equirect", required=True); p.add_argument("--outdir", required=True)
    p.add_argument("--view", action="append"); p.add_argument("--preset", action="store_true")
    p.add_argument("--sheet"); p.add_argument("--width", type=int, default=720)
    p.set_defaults(fn=cmd_views)

    p = sub.add_parser("html"); p.add_argument("--image", required=True); p.add_argument("--out", required=True)
    p.add_argument("--config"); p.add_argument("--title", default=None)
    p.set_defaults(fn=cmd_html)

    p = sub.add_parser("crops"); p.add_argument("--strip", required=True); p.add_argument("--outdir", required=True)
    p.add_argument("--pct", type=float, default=25.0)
    p.set_defaults(fn=cmd_crops)

    p = sub.add_parser("tile"); p.add_argument("action", choices=["split", "stitch"])
    p.add_argument("--equirect"); p.add_argument("--tiles"); p.add_argument("--outdir"); p.add_argument("--out")
    p.set_defaults(fn=cmd_tile)

    args = ap.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()
