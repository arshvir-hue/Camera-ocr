import re

import cv2, numpy as np
def stacked_columns(crop, min_chars=4):
    """Find vertical stacks of upright characters (trailer-nose numbers); each stack is re-drawn as one horizontal line
    (each character = its own connected component, black on white) so an ordinary OCR engine can read it."""
    g = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY); H, W = g.shape; res = []
    for inv in (True, False):
        b = cv2.adaptiveThreshold(g, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV if inv else cv2.THRESH_BINARY, 31, 10)
        n, lab, st, cen = cv2.connectedComponentsWithStats(b, 8)
        comps = []
        for i in range(1, n):
            x, y, w, h, a = st[i]
            if h < 12 or h > 0.25 * H or w > 1.6 * h or w < 0.15 * h or a < 0.15 * w * h: continue
            comps.append((x, y, w, h, i))
        comps.sort(key=lambda c: c[1]); used = set()
        for i, c in enumerate(comps):
            if i in used: continue
            grp = [c]; last = c; idx = []
            for j in range(i + 1, len(comps)):
                if j in used: continue
                d = comps[j]; cx_l, cx_d = last[0] + last[2] / 2, d[0] + d[2] / 2
                if abs(cx_l - cx_d) < 0.5 * max(last[2], d[2], 0.5 * last[3]) and 0.6 < d[3] / last[3] < 1.6 and 0 <= d[1] - (last[1] + last[3]) < 0.9 * last[3]:
                    grp.append(d); idx.append(j); last = d
            if len(grp) < min_chars: continue
            used.update(idx); used.add(i)
            hmax = max(c[3] for c in grp); T = hmax * 2; tiles = []; gap = np.full((T, max(4, T // 4)), 255, np.uint8)
            for x, y, w, h, li in grp:
                m = np.where(lab[y:y + h, x:x + w] == li, 0, 255).astype(np.uint8)
                sc = (T * 0.8) / h; m = cv2.resize(m, (max(1, int(w * sc)), int(h * sc)), interpolation=cv2.INTER_AREA)
                t = np.full((T, m.shape[1]), 255, np.uint8); o = (T - m.shape[0]) // 2; t[o:o + m.shape[0]] = m
                tiles += [t, gap]
            line = cv2.copyMakeBorder(np.hstack(tiles), T // 2, T // 2, T // 2, T // 2, cv2.BORDER_CONSTANT, value=255)
            res.append({"line": cv2.cvtColor(line, cv2.COLOR_GRAY2BGR), "n": len(grp), "inv": inv,
                        "box": (min(c[0] for c in grp), grp[0][1], max(c[0] + c[2] for c in grp), grp[-1][1] + grp[-1][3])})
    return res
HOMO = str.maketrans("АВСЕНІКМОРТХУаеоросхуМНІ", "ABCEHIKMOPTXYaeopocxyMHI")
def read_stacked(crop, ocr, min_chars=4):
    out = []
    for r in stacked_columns(crop, min_chars):
        its = sorted(ocr.items(r["line"]), key=lambda i: i["x"])
        txt = "".join(i["text"] for i in its).replace(" ", "").translate(HOMO).upper()
        if txt: out.append({"text": txt, "n": r["n"], "box": r["box"]})
    return out


TRL_FORMATS = [r"\d{4,6}[A-Z]{1,3}", r"\d{5,7}", r"[A-Z]{1,3}\d{4,6}"]
def clean_stacked(t):
    t = re.sub(r"[^A-Z0-9]", "", t.upper())
    m = re.match(r"^([0-9IOL]{4,7})(.*)$", t)               # digit run: I/O/L read for 1/0/1
    if m: t = m.group(1).replace("I", "1").replace("L", "1").replace("O", "0") + m.group(2)
    return t
def stacked_vote(reads, min_frames=2, min_share=0.4):
    """reads: list of (frame_tag, text). Strict gate: a valid trailer-number format, the exact same string in >= min_frames frames,
    and >= min_share of all stacked reads of that column. Longest valid prefix is tried so one junk trailing glyph is tolerated."""
    import collections
    cnt = collections.Counter(); frames = collections.defaultdict(set)
    for tag, t in reads:
        t = clean_stacked(t); cands = set()
        dg = re.sub(r"\D", "", t)
        if len(dg) >= 3 and len(set(dg)) <= 1: continue          # 11111 / 00000 junk (fence, glare) - never a trailer number
        for k in range(len(t), 4, -1):
            if any(re.fullmatch(p, t[:k]) for p in TRL_FORMATS): cands.add(t[:k]); break
        for c in cands: cnt[c] += 1; frames[c].add(tag)
    if not cnt: return None, 0
    best, n = cnt.most_common(1)[0]
    if len(frames[best]) >= min_frames and n >= min_share * len(reads): return best, len(frames[best])
    return None, 0
