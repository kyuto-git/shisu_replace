"""馬場バイアス調査（shisu/bias.py・shisu/bias_web.py。/bias・/bias.md）。

合成データ（基本CSV・race_marks/ の印と気象・ext_indices/・騎手マトリクス）を一時フォルダに作って確かめる:
気象の読み方、検索の境目、条件緩和候補、重み、O/E（別に書いた素朴な計算と突き合わせ）、外部指数の順位（過去側の関数と同じ）、
キャッシュ、画面。"""
import gzip
import html
import io
import itertools
import json
import math
import random
import re
import sys
import unicodedata
import zipfile
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from shisu import bias, ext_indices, race_marks  # noqa: E402
from shisu import baselines  # noqa: E402

PLACE_CODE = {"東京": "05", "京都": "08", "新潟": "04"}
JOCKEYS = ["ルメール", "川田将雅", "武豊", "戸崎圭太", "横山武史", "坂井瑠星", "無名太郎", "Ｍ．デム"]
SIRES = ["サンデー系", "キングマンボ系", "ノーザンダンサー系", "<script>alert(1)</script>系"]
BMS = ["ロベルト系", "ミスプロ系", "その他"]
BASE_HEAD = ["日付S", "開催", "馬名", "場所", "Ｒ", "クラス名", "騎手", "頭数", "枠番", "馬番", "着順", "人気", "距離", "馬場状態", "4角",
             "脚質", "レース印３", "コース区分", "父タイプ名", "母父タイプ名", "レースID(新)", "トラックコード(JV)", "指数", "指数順位",
             "単勝オッズ"]
# 脚質の表記（TARGET の 逃げ・先行・中団・後方 と1文字の略記・前後の空白・対象外の値）
STYLE_TEXTS = ["逃げ", "先行", "中団", "後方", "逃", "先", "中", "後", " 逃げ ", "ﾏｸﾘ", ""]
MATRIX_TEXT = ("照合キー（TARGET 4文字）,騎手名,象限,縦軸3値（⑫）\n"
               "ルメール,Ｃ．ルメール,技術,高\n川田将雅,川田将雅,支配,高\n武豊,武豊,技術,中\n戸崎圭太,戸崎圭太,悠々自適,中\n"
               "横山武史,横山武史,脳筋,低\n,坂井瑠星,支配,<i>低</i>\nM.デム,Ｍ．デムーロ,脳筋,中\n")
MATRIX = {"ルメール": ("技術", "高"), "川田将雅": ("支配", "高"), "武豊": ("技術", "中"), "戸崎圭太": ("悠々自適", "中"),
          "横山武史": ("脳筋", "低"), "坂井瑠星": ("支配", "<i>低</i>"), "Ｍ．デム": ("脳筋", "中")}


# ---------------------------------------------------------------------------
# 合成データ
# ---------------------------------------------------------------------------
def race(date, place="東京", kai=1, day=1, R=1, surface="芝", dist=1600, cls="1勝クラス", going="良", heads=12, fence="A",
         wind=None, wcode="08", temp=None, precip=None, cushion=None, moist_t=None, moist_d=None, track="11", kaisai=None,
         horses=None, seed=None, pace=None, pace_mark=None):
    """1レースの定義。horses を省くと seed（無ければ レースID）から作る。pace = 基本CSVの レース印３ の値・
    pace_mark = race_marks/pace.csv の値（None なら行を書かない）。"""
    rid16 = f"{date}{PLACE_CODE[place]}{kai:02d}{day:02d}{R:02d}"
    r = dict(date=date, place=place, kai=kai, day=day, R=R, surface=surface, dist=dist, cls=cls, going=going, heads=heads,
             fence=fence, wind=wind, wcode=wcode, temp=temp, precip=precip, cushion=cushion, moist_t=moist_t, moist_d=moist_d,
             track=track, kaisai=kaisai if kaisai is not None else f"{kai}{place[0]}{day}", rid16=rid16, pace=pace,
             pace_mark=pace_mark)
    r["horses"] = horses if horses is not None else make_horses(r, random.Random(seed if seed is not None else int(rid16[2:])))
    return r


def make_horses(r, rng, cancel=0.04, dnf=0.02, no_c4=0.05):
    n = r["heads"]
    out = []
    for uma in range(1, n + 1):
        x = rng.random()
        state = "消" if x < cancel / 2 else "外" if x < cancel else "止" if x < cancel + dnf else "run"
        out.append({"uma": uma, "state": state, "jockey": rng.choice(JOCKEYS), "sire": rng.choice(SIRES), "bms": rng.choice(BMS)})
    runners = [h for h in out if h["state"] == "run"]
    for pos, h in enumerate(rng.sample(runners, len(runners)), 1):
        h["finish"] = str(pos)
    started = [h for h in out if h["state"] in ("run", "止")]
    for pos, h in enumerate(rng.sample(started, len(started)), 1):
        h["c4"] = "" if rng.random() < no_c4 else str(pos)
    for h in out:
        if h["state"] != "run":
            h["finish"] = h["state"]
        h.setdefault("c4", "")
        h["waku"] = min(8, (h["uma"] - 1) * 8 // n + 1)
    # 人気（出走した馬に 1〜頭数。3% は人気なし）。乱数はほかの値のあとで引く（前からある値を変えない）
    for h, p in zip(started, rng.sample(range(1, len(started) + 1), len(started))):
        h["pop"] = "" if rng.random() < 0.03 else str(p)
    for h in out:
        h.setdefault("pop", "")
    for h in out:                                             # 脚質（これも、ほかの値のあとで引く）
        h["style"] = rng.choice(STYLE_TEXTS)
    return out


def horse(uma, finish, c4="", waku=None, jockey="無名太郎", sire="サンデー系", bms="その他", pop="", style=""):
    return {"uma": uma, "finish": str(finish), "c4": str(c4), "waku": waku if waku is not None else min(8, uma),
            "jockey": jockey, "sire": sire, "bms": bms, "pop": str(pop), "style": style,
            "state": "run" if str(finish).isdigit() else str(finish)}


class World:
    def __init__(self, root, races):
        self.root = Path(root)
        self.races = races
        self.by_id = {r["rid16"]: r for r in races}

    @property
    def paths(self):
        return dict(csv_dir=self.root / "csv_files", marks_dir=self.root / "race_marks", ext_dir=self.root / "ext_indices",
                    matrix_path=self.root / "matrix.csv", master_dir=self.root / "master_csv")

    def load(self, **kw):
        return bias.load(**self.paths, **kw)

    def started(self, r):
        return [h for h in r["horses"] if h["state"] not in ("消", "外")]


def base_rows(races, fence_col=True, c4_name="4角"):
    head = [c for c in BASE_HEAD if fence_col or c != "コース区分"]
    head = [c4_name if c == "4角" else c for c in head]
    rows = []
    for r in races:
        for h in r["horses"]:
            rec = {"日付S": r["date"], "開催": r["kaisai"], "馬名": f"馬{r['rid16'][-6:]}{h['uma']:02d}", "場所": r["place"],
                   "Ｒ": str(r["R"]), "クラス名": r["cls"], "騎手": h["jockey"], "頭数": str(r["heads"]), "枠番": str(h["waku"]),
                   "馬番": str(h["uma"]), "着順": h["finish"], "人気": h.get("pop", ""), "距離": f"{r['surface']}{r['dist']}",
                   "馬場状態": r["going"], "脚質": h.get("style", ""), "レース印３": r.get("pace") or "",
                   c4_name: h["c4"], "コース区分": r["fence"] if r["surface"] == "芝" else "", "父タイプ名": h["sire"],
                   "母父タイプ名": h["bms"], "レースID(新)": f"{r['rid16']}{h['uma']:02d}", "トラックコード(JV)": r["track"],
                   "指数": str(50 + h["uma"]), "指数順位": str(h["uma"]), "単勝オッズ": "5.0"}
            rows.append([rec[c] for c in head])
    return head, rows


def write_csv(path, head, rows, encoding="cp932"):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [",".join(head)] if head else []
    lines += [",".join(f'"{c}"' if "," in str(c) else str(c) for c in row) for row in rows]
    path.write_bytes(("\r\n".join(lines) + "\r\n").encode(encoding))


def mark_line(r, value):
    rx = race_marks.rx_of(r["rid16"])
    return [f"{r['date'][:4]}年{r['kai']}回{r['place']}{r['day']}日目{r['R']:02d}R", rx, value]


def write_world(root, races, fence_col=True, c4_name="4角", matrix=True, base_name="全場_タイムM.csv"):
    root = Path(root)
    head, rows = base_rows(races, fence_col, c4_name)
    write_csv(root / "csv_files" / base_name, head, rows)
    marks = {"cushion.csv": [], "moistureG.csv": [], "avg_wind_speed.csv": [], "temperature.csv": [], "precipitation.csv": [],
             "pace_decision.csv": []}
    for r in races:
        if r.get("pace_mark") is not None:
            marks["pace_decision.csv"].append(mark_line(r, f"05{r['pace_mark']} "))
        if r["cushion"] is not None:
            marks["cushion.csv"].append(mark_line(r, f"00 {r['cushion']:.1f}"))
        if r["moist_t"] is not None or r["moist_d"] is not None:
            marks["moistureG.csv"].append(mark_line(r, "00----" if r["moist_t"] is None else f"00{r['moist_t']:.1f}"))
            marks["moistureG.csv"].append(mark_line(r, "0D----" if r["moist_d"] is None else f"0D {r['moist_d']:.1f}"))
        if r["wind"] is not None:
            marks["avg_wind_speed.csv"].append(mark_line(r, f"{r['wcode']} {r['wind']:.1f}"))
        if r["temp"] is not None:
            marks["temperature.csv"].append(mark_line(r, f"08{r['temp']:.1f}"))
        if r["precip"] is not None:
            marks["precipitation.csv"].append(mark_line(r, f"00 {r['precip']:.1f}"))
    for name, lines in marks.items():
        if lines:
            write_csv(root / "race_marks" / name, None, lines)
    if matrix:
        (root / "matrix.csv").write_text(MATRIX_TEXT, encoding="utf-8-sig")
    return World(root, races)


def day_of(tmp_path, specs, **kw):
    """1日1レースの小さな世界（境目の確認用）。specs = race() の引数の dict のリスト。日付は 2026-03-01 から1日ずつ。
    レース印は「年・場所・回・日・R」で引くので、R を1つずつ変えて別のレースにする。"""
    races = []
    for i, s in enumerate(specs):
        s = dict(s)
        s.setdefault("date", f"202603{i + 1:02d}")
        s.setdefault("day", 1)
        s.setdefault("R", i + 1)
        races.append(race(**s))
    return write_world(tmp_path, races, **kw)


def matched_days(data, q, **kw):
    return sorted(d.date for d in bias.search(data, q, **kw).exact_days)


Q = dict(place="東京", surface="芝", goings=("良",))


def big_world(root, seed=7, days=10, fence_col=True, matrix=True):
    """2場 × days 日 × 8R。気象・印・馬は乱数（一部のレースは値なし）。"""
    rng = random.Random(seed)
    races = []
    classes = ["新馬", "未勝利", "1勝クラス", "500万下", "2勝クラス", "3勝クラス", "オープン", "Ｇ３", "Ｇ１", "OP(L)"]
    for place in ("東京", "京都"):
        for d in range(days):
            date = f"2026{4 + d // 8:02d}{1 + d % 8 * 3:02d}"
            kai, day = 1 + d // 6, 1 + d % 6
            going_t, going_d = rng.choice(["良", "良", "稍", "重", "不"]), rng.choice(["良", "稍重", "重", "不良"])
            cushion = rng.choice([None, 8.6, 9.0, 9.4, 9.5, 10.0, 10.4])
            mt, md = rng.choice([None, 8.0, 10.5, 12.0, 14.5, 16.0]), rng.choice([None, 2.0, 4.0, 6.0, 9.0, 12.0])
            precip = rng.choice([None, 0.0, 1.0, 1.5, 5.5, 6.0, 12.0, 25.0, 40.0])
            t0, w0 = rng.uniform(2, 25), rng.uniform(0, 6)
            for R in range(1, 9):
                surface = "芝" if (R + d) % 2 else "ダ"
                races.append(race(
                    date, place, kai, day, R, surface, rng.choice([1200, 1400, 1600, 1800, 2000, 2400, 2500]),
                    rng.choice(classes), going_t if surface == "芝" else going_d, rng.choice([5, 7, 8, 9, 10, 12, 14, 15, 16, 18]),
                    rng.choice("ABC"), None if rng.random() < 0.1 else round(max(0.0, w0 + rng.uniform(-1, 1)), 1),
                    rng.choice(["05", "0e", "03", "00", "08", "0A"]), None if rng.random() < 0.1 else round(t0 + R * 0.4, 1),
                    precip, cushion, mt, md, seed=rng.randrange(10 ** 9)))
    # ペース（基本CSVの レース印３: 全角・前後の空白つきも。空のレースの一部は race_marks/ の pace*.csv で補う）。別の乱数で引く
    prng = random.Random(seed * 31 + 5)
    for r in races:
        r["pace"] = prng.choice([" Ｍ ", " Ｈ ", " SS ", "SSS ", "S", "HH", "ＨＨＨ", "M", "", "", "", "?"])
        r["pace_mark"] = prng.choice([None, None, "M", "HHH", "S", "SS", "H"])
    # 障害のレース（入れない）
    races.append(race("20260401", "東京", 1, 1, 9, "障", 3000, "障害オープン", "良", 10, track="52", seed=1))
    return write_world(root, races, fence_col=fence_col, matrix=matrix)


def write_ext(world, covered=lambda r: True):
    """外部指数: 先行・瞬発（形式B: 旧ID, 値, 順位）と 安井_スピード・安井_体力（形式A: レースID(新), 値）。
    戻り値: {指数: {レースID(新)18桁: 順位}}（出走した馬の、正しい順位）。"""
    rng = random.Random(99)
    truth = {k: {} for k in ("先行", "瞬発", "安井_スピード", "安井_体力")}
    files = {k: [] for k in truth}
    for r in world.races:
        if r["surface"] == "障" or not covered(r):
            continue
        hs = r["horses"]
        ran = world.started(r)
        for ind in ("先行", "瞬発"):
            if ind == "瞬発" and r["R"] % 3 == 0:                # 瞬発は一部のレースにデータなし
                continue
            vals = rng.sample(range(20, 99), len(hs))
            order = sorted(vals, reverse=True)
            for h, v in zip(hs, vals):
                rid = f"{r['rid16']}{h['uma']:02d}"
                files[ind].append([ext_indices.old_id_from_new(rid), str(v), str(order.index(v) + 1)])
                if h in ran:
                    truth[ind][rid] = order.index(v) + 1
        vals = rng.sample(range(10, 90), len(hs))
        order = sorted((v for h, v in zip(hs, vals) if h in ran), reverse=True)
        for h, v in zip(hs, vals):
            rid = f"{r['rid16']}{h['uma']:02d}"
            files["安井_スピード"].append([rid, str(v)])
            if h in ran:
                truth["安井_スピード"][rid] = order.index(v) + 1
        vals = [rng.randint(1, 5) for _ in hs]
        order = sorted((v for h, v in zip(hs, vals) if h in ran), reverse=True)
        for h, v in zip(hs, vals):
            rid = f"{r['rid16']}{h['uma']:02d}"
            files["安井_体力"].append([rid, str(v)])
            if h in ran and len(set(order)) > 1:                    # 全頭同値のレースは順位なし
                truth["安井_体力"][rid] = order.index(v) + 1
    ext = world.root / "ext_indices"
    write_csv(ext / "StridePlus" / "senko_2026.csv", None, files["先行"])
    write_csv(ext / "StridePlus" / "shunpatsu_2026.csv", None, files["瞬発"])
    write_csv(ext / "yasui" / "yasui_speed" / "20260401_yasui_speed.csv", ["レースID(新)", "ワーク1"], files["安井_スピード"])
    write_csv(ext / "yasui" / "yasui_tairyoku" / "20260401_yasui_tairyoku.csv", ["レースID(新)", "ワーク1"], files["安井_体力"])
    return truth


# ---------------------------------------------------------------------------
# 別に書いた素朴な計算（1頭ずつのループ）
# ---------------------------------------------------------------------------
N_GOING = {"良": "良", "稍": "稍", "稍重": "稍", "重": "重", "不": "不", "不良": "不"}
N_TIER = {"新馬": "", "未勝利": "下級", "1勝クラス": "下級", "500万下": "下級", "2勝クラス": "上級", "3勝クラス": "上級",
          "オープン": "上級", "Ｇ３": "上級", "Ｇ１": "上級", "OP(L)": "上級", "障害オープン": ""}
N_K = {6: 3, 7: 3, 8: 3, 9: 3, 10: 3, 11: 4, 12: 4, 13: 4, 14: 4, 15: 5, 16: 5, 17: 5, 18: 6}     # 前・後の頭数（頭数別の1/3）
N_STYLE = {"逃げ": "逃げ", "逃": "逃げ", "先行": "先行", "先": "先行", "中団": "中団", "中": "中団", "後方": "後方", "後": "後方"}
N_PACE = {"SSS": "S系", "SS": "S系", "S": "S系", "M": "M", "H": "H系", "HH": "H系", "HHH": "H系"}
N_EDGES = {"芝": [(1400, "短距離"), (1800, "マイル"), (2400, "中距離")], "ダ": [(1400, "短距離"), (1600, "マイル"), (2000, "中距離")]}
N_WIND = {"05": "向風", "0E": "向風", "03": "追風", "00": "追風", "08": "横風等"}


def n_band(r):
    return next((name for hi, name in N_EDGES[r["surface"]] if r["dist"] <= hi), "長距離")


def n_scope(r, q):
    if r["surface"] == "障" or r["place"] != q.place or r["surface"] != q.surface:
        return False
    if q.band and n_band(r) != q.band:
        return False
    if q.tier:
        return N_TIER[r["cls"]] == q.tier
    return q.shinba or r["cls"] != "新馬"


def n_precip_bin(v):
    return 0 if v <= 1.0 else 1 if v <= 5.5 else 2 if v <= 10.0 else 3 if v <= 20.0 else 4 if v <= 30.0 else 5


def n_match(r, q, has_fence=True):
    e = 1e-9
    if N_GOING[r["going"]] not in q.goings:
        return False
    turf = r["surface"] == "芝"
    if q.fences and turf and has_fence and r["fence"] not in q.fences:
        return False
    if q.day is not None and abs(r["day"] - q.day) > q.day_tol:
        return False
    if q.cushion is not None and turf and (r["cushion"] is None or abs(r["cushion"] - q.cushion) > q.cushion_tol + e):
        return False
    if q.moist is not None:
        m = r["moist_t"] if turf else r["moist_d"]
        tol = q.moist_tol if q.moist_tol is not None else (2.5 if turf else 2.0)
        if m is None or abs(m - q.moist) > tol + e:
            return False
    if q.precip and (r["precip"] is None or n_precip_bin(r["precip"]) not in q.precip):
        return False
    if q.temp_lo is not None or q.temp_hi is not None:
        lo = q.temp_lo if q.temp_lo is not None else q.temp_hi
        hi = q.temp_hi if q.temp_hi is not None else q.temp_lo
        if r["temp"] is None or not (min(lo, hi) - 1.0 - e <= r["temp"] <= max(lo, hi) + 1.0 + e):
            return False
    calm = False
    if q.wind_lo is not None or q.wind_hi is not None:
        lo = q.wind_lo if q.wind_lo is not None else q.wind_hi
        hi = q.wind_hi if q.wind_hi is not None else q.wind_lo
        lo, hi = min(lo, hi), max(lo, hi)
        if r["wind"] is None:
            return False
        calm = hi <= 2.5
        if calm:
            if r["wind"] > 2.5 + e:
                return False
        elif not (max(0.0, lo - 0.5) - e <= r["wind"] <= hi + 0.5 + e):
            return False
    if q.wind_dirs and not calm:
        if r["wind"] is None or N_WIND.get(r["wcode"].upper(), "") not in q.wind_dirs:
            return False
    return True


def n_fin(text):
    """確定着順（数で始まる表記の先頭の数。取消・除外・失格・中止は None）。"""
    m = re.match(r"^(\d+)", str(text))
    return int(m.group(1)) if m and int(m.group(1)) >= 1 else None


def n_norm(v):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(v or "")))


def n_bias_hits(hs):
    """バイアス好走（素朴に1頭ずつ）。hs = 1レースの出走馬の値（fin・pop・c4・n）。人気なしは None。
    3人気以下・3〜5着・4角「後」の馬は、そのレースが差しバイアス成立（「後」から1〜5着が2頭以上 かつ 1〜2着が1頭以上）でなければ除く。"""
    rear5 = sum(1 for t in hs if t_pos3(t) == "後" and t["fin"] is not None and t["fin"] <= 5)
    rear2 = sum(1 for t in hs if t_pos3(t) == "後" and t["fin"] is not None and t["fin"] <= 2)
    established = rear5 >= 2 and rear2 >= 1
    out = []
    for t in hs:
        f, p, c = t["fin"], t["pop"], t["c4"]
        if p is None:
            out.append(None)
            continue
        if f is None:
            hit = False
        elif p == 1:
            hit = f <= 2
        elif p == 2:
            hit = f <= 3
        else:
            hit = f <= 5 and f <= p
        if hit and p >= 3 and 3 <= f <= 5 and c is not None and t_pos3(t) == "後" and not established:
            hit = False
        out.append(hit)
    return out


def truth_horses(world, ranks=None):
    """出走した馬（取消・除外・障害を除く）の、素朴な計算に使う値。"""
    out = []
    for r in world.races:
        if r["surface"] == "障":
            continue
        st = world.started(r)
        mine = []
        pace = N_PACE.get(n_norm(r.get("pace")).upper(), "") or N_PACE.get(n_norm(r.get("pace_mark")).upper(), "")
        for h in st:
            rid = f"{r['rid16']}{h['uma']:02d}"
            quad, vert = MATRIX.get(h["jockey"], ("", ""))
            fin = n_fin(h["finish"]) if h["state"] not in ("止", "中", "失", "中止", "失格") else None
            pop = int(h["pop"]) if str(h.get("pop", "")).isdigit() and int(h["pop"]) >= 1 else None
            mine.append({"race": r, "rid": rid, "n": len(st), "p3": h["finish"].isdigit() and int(h["finish"]) <= 3,
                         "c4": int(h["c4"]) if h["c4"] not in ("", "0") else None, "waku": h["waku"], "quad": quad, "vert": vert,
                         "sire": h["sire"], "bms": h["bms"], "tier": N_TIER[r["cls"]], "fin": fin, "pop": pop,
                         "style": N_STYLE.get(n_norm(h.get("style")), ""), "pace": pace,
                         "ranks": {k: v.get(rid) for k, v in (ranks or {}).items()}})
        for t, hit in zip(mine, n_bias_hits(mine)):
            t["hit"] = hit
        out += mine
    return out


def t_pos3(t):
    """4角の位置（頭数別の1/3）: 前 = 1〜k・後 = n−k+1〜n・中 = その間。5頭以下・4角不明・4角が頭数より後ろは None。"""
    k = N_K.get(t["n"])
    if t["c4"] is None or k is None or not 1 <= t["c4"] <= t["n"]:
        return None
    return "前" if t["c4"] <= k else "後" if t["c4"] >= t["n"] - k + 1 else "中"


def t_nige(t):
    """逃げ残りチェックの区分: 逃げ（脚質が逃げ）／先行（逃げ除く前）（4角「前」で脚質が分かり逃げでない）。"""
    if t["style"] == "逃げ":
        return "逃げ"
    if t_pos3(t) == "前" and t["style"]:
        return "先行（逃げ除く前）"
    return None


def t_waku(t):
    if t["n"] < 12:
        return None
    return "内" if t["waku"] <= 3 else "中" if t["waku"] <= 6 else "外"


def t_top(t, ind):
    return t["ranks"].get(ind) is not None and t["ranks"][ind] <= 3


def n_valid(t, hit):
    return True if hit == "top3" else t["pop"] is not None


def n_y(t, hit):
    return (1 if t["p3"] else 0) if hit == "top3" else (1 if t["hit"] else 0)


def n_hb(t):
    return 0 if t["n"] <= 10 else 1 if t["n"] <= 14 else 2


N_LABEL = {"pos3": t_pos3, "waku": t_waku, "quad": lambda t: t["quad"] or None,
           "vert": lambda t: t["vert"] or None, "sire": lambda t: t["sire"] or None, "bms": lambda t: t["bms"] or None,
           "nige": t_nige, "nige_tier": t_nige, "nige_pace": t_nige}
N_LEVELS = {"pos3": [("pl", "s", "hb", "lab"), ("s", "hb", "lab"), ("s", "lab"), ("s",)],
            "nige": [("pl", "s", "hb", "lab"), ("s", "hb", "lab"), ("s", "lab"), ("s",)],
            "nige_tier": [("s", "tier", "lab"), ("s", "lab"), ("s",)],
            "nige_pace": [("s", "pace", "lab"), ("s", "lab"), ("s",)],
            "waku": [("pl", "s", "lab"), ("s", "lab"), ("s",)],
            "quad": [("s", "hb", "lab"), ("s", "lab"), ("s",)], "vert": [("s", "hb", "lab"), ("s", "lab"), ("s",)],
            "sire": [("s", "lab"), ("s",)], "bms": [("s", "lab"), ("s",)]}
N_TOP_LEVELS = [("s", "hb", "lab"), ("s", "lab"), ("s",)]
# 主要5指数・参考指数・対立軸（製品コードの定数を写さずに、依頼の文面から書く）
N_MAIN = {"stride": ("先行", "追走", "持久", "持続", "瞬発"),
          "yasui": ("安井_スピード", "安井_スタミナ", "安井_パワー", "安井_根性", "安井_賢さ")}
N_REF = {"stride": ("SAV", "ST指数", "仕上り", "展開", "合計値"), "yasui": ("安井_ランク", "安井_体力", "安井_やる気")}
N_PAIRS = {"stride": (("先行", "瞬発"), ("持久", "瞬発"), ("先行", "追走")),
           "yasui": (("安井_スピード", "安井_スタミナ"), ("安井_スタミナ", "安井_根性"), ("安井_スピード", "安井_パワー"))}


def t_pair(t, a, b):
    """対立軸の「a 優位」: a・b の順位が両方あり、a が1〜3位 かつ a の順位 < b の順位（同順位は入れない）。"""
    ra, rb = t["ranks"].get(a), t["ranks"].get(b)
    return ra is not None and rb is not None and ra <= 3 and ra < rb


def n_pair_axes(keys):
    return [f"pair:{x}>{y}" for ps in N_PAIRS.values() for a, b in ps if a in keys and b in keys for x, y in ((a, b), (b, a))]


def n_short(ind):
    return ind.replace("安井_", "")


class NBase:
    """普段の好走率（別に書いた素朴な計算: 1頭ずつ・辞書で数える）。truth = 全期間の馬（truth_horses）。"""

    def __init__(self, truth, hit, include_shinba=False, min_n=100):
        self.hit, self.min_n = hit, min_n
        self.pop = [t for t in truth if n_valid(t, hit) and (include_shinba or t["race"]["cls"] != "新馬")]
        self.cnt = {}
        for t in self.pop:
            for axis in list(N_LEVELS) + [f"top:{k}" for k in t["ranks"]] + n_pair_axes(t["ranks"]):
                for lv in self.levels(axis):
                    key = self.key(t, axis, lv)
                    if key is not None:
                        c = self.cnt.setdefault(key, [0, 0])
                        c[0] += 1
                        c[1] += n_y(t, hit)
            c = self.cnt.setdefault(("pall", t["race"]["surface"], n_hb(t)), [0, 0])
            c[0] += 1
            c[1] += n_y(t, hit)
        self.cross_cnt = {}

    @staticmethod
    def levels(axis):
        return N_TOP_LEVELS if axis.startswith(("top:", "pair:")) else N_LEVELS[axis]

    @staticmethod
    def label(t, axis):
        if axis.startswith("top:"):
            return True if t_top(t, axis[4:]) else None
        if axis.startswith("pair:"):
            return True if t_pair(t, *axis[5:].split(">")) else None
        return N_LABEL[axis](t)

    def key(self, t, axis, lv):
        lab = self.label(t, axis)
        if "lab" in lv and lab is None:
            return None
        vals = {"pl": t["race"]["place"], "s": t["race"]["surface"], "hb": n_hb(t), "lab": lab, "tier": t["tier"] or None,
                "pace": t["pace"] or None}
        if any(vals[x] is None for x in lv):
            return None
        return (axis, lv) + tuple(vals[x] for x in lv)

    def b(self, t, axis):
        if self.label(t, axis) is None:
            return None
        lvs = self.levels(axis)
        for i, lv in enumerate(lvs):
            n, h = self.cnt.get(self.key(t, axis, lv), (0, 0))
            if n > 0 and (n >= self.min_n or i == len(lvs) - 1):
                return h / n
        return None

    def p_all(self, t):
        n, h = self.cnt.get(("pall", t["race"]["surface"], n_hb(t)), (0, 0))
        return h / n if n else None

    def cross_b(self, t, label, parts, ctx_kind):
        """parts = [(述語, 単一軸の名前)]。全期間の (文脈, 組) の頭数が min_n 以上ならその率、足りなければ独立近似。"""
        ctx = (lambda u: (u["race"]["place"], u["race"]["surface"])) if ctx_kind == "ps" else (lambda u: (u["race"]["surface"],))
        if label not in self.cross_cnt:
            tab = {}
            for u in self.pop:
                if all(pred(u) for pred, _k in parts):
                    c = tab.setdefault(ctx(u), [0, 0])
                    c[0] += 1
                    c[1] += n_y(u, self.hit)
            self.cross_cnt[label] = tab
        n, h = self.cross_cnt[label].get(ctx(t), (0, 0))
        if n > 0 and n >= self.min_n:
            return h / n
        pa = self.p_all(t)
        if not pa:
            return 0.0
        v = pa
        for _pred, k in parts:
            v = v * (self.b(t, k) / pa)
        return min(1.0, v)


def n_sashi(hs):
    """差しバイアス成立（素朴に）: 1レースの馬のうち 4角「後」かつ 1〜5着 が2頭以上、かつ 4角「後」かつ 1〜2着 が1頭以上。"""
    back = [t for t in hs if t_pos3(t) == "後" and t["fin"] is not None]
    return sum(t["fin"] <= 5 for t in back) >= 2 and sum(t["fin"] <= 2 for t in back) >= 1


def n_signal(nige, senko):
    """逃げ残りの判定（素朴に）: 逃げ O/E ≥ 1.15・先行（逃げ除く前）O/E < 1.15（≤ 0.85 なら強）。最低母数を満たさなければ判定しない。"""
    if not nige["ok"] or not senko["ok"]:
        return {"level": "short", "text": "母数不足（判定できません）"}
    if nige["oe"] >= 1.15 - 1e-9 and senko["oe"] < 1.15 - 1e-9:
        if senko["oe"] <= 0.85 + 1e-9:
            return {"level": "strong", "text": "逃げ残り馬場傾向（逃げだけ残る）・強シグナル（先行（逃げ除く前）は不利）"}
        return {"level": "signal", "text": "逃げ残り馬場傾向（逃げだけ残る）"}
    return {"level": "none", "text": "シグナルなし"}


def n_oe(horses, weights, pred, bfun, hit="bias"):
    """(対象頭数, O, E, 重みなしの E, 重みの合計)。対象 = pred かつ その好走の定義の対象。bfun(t) = 普段の好走率。"""
    cnt, o, e, e_raw, sw = 0, 0.0, 0.0, 0.0, 0.0
    for t in horses:
        if pred(t) and n_valid(t, hit):
            w = weights[t["race"]["date"]]
            b = bfun(t)
            cnt += 1
            o += w * n_y(t, hit)
            e += w * b
            e_raw += b
            sw += w
    return cnt, o, e, e_raw, sw


def same(row, expected):
    cnt, o, e, e_raw, sw = expected
    assert row["n"] == cnt, (row, expected)
    assert row["o"] == pytest.approx(o) and row["e"] == pytest.approx(e) and row["e_raw"] == pytest.approx(e_raw), (row, expected)
    if e > 0:
        assert row["oe"] == pytest.approx(o / e), row
    else:
        assert row["oe"] is None, row
    if sw > 0:
        assert row["base_rate"] == pytest.approx(e / sw) and row["actual_rate"] == pytest.approx(o / sw), row
    else:
        assert row["base_rate"] is None and row["actual_rate"] is None, row


def n_abs_verdict(ok, oe):
    if not ok or oe is None:
        return "母数不足"
    return "有利" if oe >= 1.15 - 1e-9 else "不利" if oe <= 0.85 + 1e-9 else "平常"


def check_groups(r, sel, weights, nb, hit, n_chosen, min_n=0, min_e=0, seen=None):
    """StridePlus・安井式の行（rel_oe・z・判定）・グループの情報（全体倍率）・対立軸バランスを、素朴な計算と突き合わせる。
    seen = 出てきた判定・場合を数える辞書（テストが「どの場合も通った」ことを確かめるのに使う）。"""
    seen = {} if seen is None else seen
    avail = set(sel[0]["ranks"]) if sel else set()
    races_of = lambda pred: len({t["race"]["rid16"] for t in sel if pred(t)})            # noqa: E731

    def stat(pred, axis):
        got = n_oe(sel, weights, pred, lambda t: nb.b(t, axis), hit)
        cnt, o, e, e_raw, _sw = got
        return got, bool(cnt >= min_n and e_raw >= min_e - 1e-9 and e > 0), (o / e if e > 0 else None)
    for key in ("stride", "yasui"):
        rows = {x["label"]: x for x in r[key]}
        assert list(rows) == list(N_MAIN[key] + N_REF[key])                              # リストの並びは前と同じ
        meta = r[key + "_meta"]
        st = {ind: stat(lambda t, ind=ind: t_top(t, ind), "top:" + ind) for ind in rows
              if ind in avail and races_of(lambda t, ind=ind: t["ranks"][ind] is not None)}
        valid = [st[i][2] for i in N_MAIN[key] if i in st and st[i][1]]
        group = sum(valid) / len(valid) if len(valid) >= 3 else None
        assert meta["n_valid"] == len(valid)
        assert meta["group_oe"] == (pytest.approx(group) if group is not None else None)
        assert meta["relative"] == bool(group is not None and group > 0)
        seen["relative" if meta["relative"] else "fallback"] = seen.get("relative" if meta["relative"] else "fallback", 0) + 1
        for ind, row in rows.items():
            assert row["main"] == (ind in N_MAIN[key])
            if ind not in st:
                assert row["nodata"] and row["rel_oe"] is None and row["z"] is None and row["verdict"] == "データなし"
                continue
            got, ok, oe = st[ind]
            same(row, got)
            assert row["ok"] == ok
            if row["main"] and group is not None and group > 0 and oe is not None:
                o = e_adj = var = 0.0
                for t in sel:
                    if t_top(t, ind) and n_valid(t, hit):
                        w = weights[t["race"]["date"]]
                        pr = min(1.0, max(0.0, nb.b(t, "top:" + ind) * group))
                        o, e_adj, var = o + w * n_y(t, hit), e_adj + w * pr, var + w * w * pr * (1 - pr)
                z = (o - e_adj) / math.sqrt(var) if var > 0 else 0.0
                rel = oe / group
                assert row["rel_oe"] == pytest.approx(rel) and row["z"] == pytest.approx(z, abs=1e-9), (ind, row, rel, z)
                want = ("母数不足" if not ok else "有利" if rel >= 1.15 - 1e-9 and z >= 1.2 - 1e-9
                        else "不利" if rel <= 0.85 + 1e-9 and z <= -1.2 + 1e-9 else "平常")
                if ok and want != n_abs_verdict(ok, oe):
                    seen["changed"] = seen.get("changed", 0) + 1                        # 素の O/E とは違う判定になった行
            else:
                assert row["rel_oe"] is None and row["z"] is None, (ind, row)
                want = n_abs_verdict(ok, oe)
            assert row["verdict"] == want, (ind, row, want)
            seen["row:" + want] = seen.get("row:" + want, 0) + 1
        assert [(x["a_name"], x["b_name"]) for x in meta["pairs"]] == list(N_PAIRS[key])
        for x in meta["pairs"]:
            pa, pb = x["a_name"], x["b_name"]
            sa, sb = n_short(pa), n_short(pb)
            assert (x["label"], x["a"]["label"], x["b"]["label"]) == (f"{sa} vs {sb}", f"{sa}優位", f"{sb}優位")
            assert x["cover"] == (races_of(lambda t: t["ranks"].get(pa) is not None and t["ranks"].get(pb) is not None), n_chosen)
            assert not any(t_pair(t, pa, pb) and t_pair(t, pb, pa) for t in sel)          # 1頭が両側に入らない
            (ga, oka, oea), (gb, okb, oeb) = (stat(lambda t: t_pair(t, pa, pb), f"pair:{pa}>{pb}"),
                                             stat(lambda t: t_pair(t, pb, pa), f"pair:{pb}>{pa}"))
            same(x["a"], ga)
            same(x["b"], gb)
            assert (x["a"]["ok"], x["b"]["ok"]) == (oka, okb)
            if not (oka and okb):
                ratio, want = None, "母数不足"
            elif oeb <= 0:
                ratio, want = None, (f"{sa}寄り" if oea > 0 else "拮抗")
            else:
                ratio = oea / oeb
                want = f"{sa}寄り" if ratio >= 1.15 - 1e-9 else f"{sb}寄り" if ratio <= 1 / 1.15 + 1e-9 else "拮抗"
            assert x["ratio"] == (pytest.approx(ratio) if ratio is not None else None) and x["verdict"] == want, (x, ratio, want)
            kind = "pair:" + ("A寄り" if want == f"{sa}寄り" else "B寄り" if want == f"{sb}寄り" else want)
            seen[kind] = seen.get(kind, 0) + 1
    return seen


# ---------------------------------------------------------------------------
# 気象の印
# ---------------------------------------------------------------------------
def test_wind_direction_comes_from_the_color_code_and_values_are_parsed():
    pv = bias.parse_weather_value
    assert pv("wind", "05 3.2") == (3.2, "向風") and pv("wind", "0E 3.2") == (3.2, "向風")
    assert pv("wind", "03 1.0") == (1.0, "追風") and pv("wind", "00 0.0") == (0.0, "追風")
    assert pv("wind", "08 2.5") == (2.5, "横風等")
    assert pv("wind", "0e4.1") == (4.1, "向風")                                   # 小文字・空白なし
    assert pv("wind", "0A 4.1") == (4.1, "") and pv("wind", "FF 4.1") == (4.1, "")   # 知らないコードは風向き不明
    assert pv("wind", "05 ----") == (None, "向風") and pv("wind", "05 － ") == (None, "向風") and pv("wind", "") == (None, "")
    assert pv("wind", "05 -1.0")[0] is None                                       # 風速の負の値は値なし
    assert pv("wind", "05 ３．２")[0] == 3.2                                        # 全角
    # 気温: カラーコードの直後に空白なし・負の値・カラーコードなしの負の値
    assert pv("temp", "0810.0") == (10.0, "") and pv("temp", "08-0.7") == (-0.7, "") and pv("temp", "-0.7") == (-0.7, "")
    assert pv("temp", "08 25.3")[0] == 25.3 and pv("temp", "25.3")[0] == 25.3     # 小数点の前の2桁はカラーコードにしない
    assert pv("temp", "0D 0.0")[0] == 0.0 and pv("temp", "08----")[0] is None and pv("temp", "08")[0] is None
    assert pv("temp", "08 abc")[0] is None and pv("temp", None)[0] is None
    # 降水量
    assert pv("precip", "00 0.0") == (0.0, "") and pv("precip", "0312.5")[0] == 12.5 and pv("precip", "05 105.5")[0] == 105.5
    assert pv("precip", "00 ----")[0] is None and pv("precip", "00 -3")[0] is None
    assert bias.split_color("0810.0") == ("08", "10.0") and bias.split_color("25.3") == ("", "25.3")
    assert bias.split_color("0e 1") == ("0E", " 1") and bias.split_color("-0.7") == ("", "-0.7")
    # 名前（大文字小文字は問わない）
    k = bias.weather_kind_of
    assert k("avg_wind_speed_2026.csv") == "wind" and k("AVG_WIND_SPEED.CSV") == "wind" and k("Temperature01.csv") == "temp"
    assert k("precipitation24h.csv") == "precip" and k("wind.csv") is None and k("temperature.txt") is None
    assert k("cushion.csv") is None and race_marks.kind_of("avg_wind_speed.csv") is None      # 既存の5種とは別


def test_weather_files_in_subfolders_and_zips_and_later_files_win(tmp_path):
    root = tmp_path / "race_marks"
    (root / "2025").mkdir(parents=True)
    rx1, rx2, rx3 = "RX05261101", "RX05261102", "RX05261103"
    (root / "2025" / "temperature_a.csv").write_text(
        f'"開催名","レースID","値"\n"2026年1回東京1日目01R",{rx1},"0810.0"\n"x",{rx2},"0811.0"\n"x",BADID0001,"0812.0"\n',
        encoding="cp932")
    (root / "temperature_b.csv").write_bytes(
        f'"x",{rx1},"08-0.7"\n"x",{rx2},"08----"\n"x","{rx3.lower()}","08 5.5"\n'.encode("utf-8-sig"))
    with zipfile.ZipFile(root / "weather.zip", "w") as z:
        z.writestr("in/AVG_WIND_SPEED_1.csv", f'"x",{rx1},"05 3.0"\n"x",{rx2},"03 1.0"\n')
        z.writestr("in/avg_wind_speed_2.csv", f'"x",{rx1},"0A 4.0"\n"x",{rx2},"08 ----"\n')
        z.writestr("__MACOSX/precipitation.csv", f'"x",{rx1},"00 99.0"\n')
        z.writestr("precipitation.csv", f'"x",{rx1},"00 12.5"\n')
        z.writestr("readme.txt", "x")
    (root / "broken.zip").write_bytes(b"not a zip")
    (root / ".hidden").mkdir()
    (root / ".hidden" / "temperature.csv").write_text(f'"x",{rx1},"0899.0"\n', encoding="utf-8")
    logs = []
    files = bias.find_weather_files(root, logs.append)
    assert [(f.kind, f.label) for f in files] == [
        ("temp", "temperature_a.csv"), ("temp", "temperature_b.csv"), ("wind", "weather.zip:in/AVG_WIND_SPEED_1.csv"),
        ("wind", "weather.zip:in/avg_wind_speed_2.csv"), ("precip", "weather.zip:precipitation.csv")]
    assert any("broken.zip" in m for m in logs)
    logs.clear()
    w = bias.load_weather(root, logs.append)
    # 後のファイル（相対パスの名前順）が勝つ。値なしでは上書きしない。風向きは値と一緒に入れ替わる
    assert w[rx1] == {"temp": -0.7, "wind": 4.0, "wind_dir": "", "precip": 12.5}
    assert w[rx2] == {"temp": 11.0, "wind": 1.0, "wind_dir": "追風"}
    assert w[rx3] == {"temp": 5.5}
    assert any("読めない行 1 件" in m and "temperature_a.csv" in m for m in logs)          # 見出しは数えない
    assert bias.load_weather(tmp_path / "none") == {} and bias.find_weather_files(tmp_path / "none") == []


def test_small_helpers_agree_with_the_existing_rules():
    for cls in ("新馬", "未勝利", "1勝クラス", "500万下", "500万", "2勝クラス", "1000万下", "3勝クラス", "1600万下", "オープン", "OP",
                "OP(L)", "L", "ｵｰﾌﾟﾝ", "Ｇ１", "GI", "G2", "ＧⅢ", "GII", "重賞", "障害オープン", "J・G1", "", "なにか", "11勝"):
        tok = baselines.class_token(cls)
        assert bias.class_kind(cls) == {"OP": "オープン"}.get(tok, tok), cls
    assert [bias.class_tier(k) for k in bias.CLASS_KINDS] == ["", "下級", "下級", "上級", "上級", "上級", "上級", "上級"]
    dists = (0, 1000, 1300, 1301, 1400, 1401, 1500, 1600, 1601, 1800, 1801, 2000, 2001, 2400, 2401, 3600, "x", None)
    for sd in ("芝", "障", ""):                              # 芝は 3着内基準値（baselines.dist_band）と同じ区切り
        for d in dists:
            want = baselines.dist_band(sd, d)
            assert bias.dist_band(sd, d) == (want[1:] if want else ""), (sd, d)
    # ダートは /bias だけ短距離を 1400m まで（baselines.dist_band は 1300m までのまま = 意図して違う）
    assert bias.BAND_EDGES == {"芝": (1400, 1800, 2400), "ダ": (1400, 1600, 2000)}
    assert [bias.dist_band("ダ", d) for d in dists] == ["", "短距離", "短距離", "短距離", "短距離", "マイル", "マイル", "マイル", "中距離",
                                                         "中距離", "中距離", "中距離", "長距離", "長距離", "長距離", "長距離", "", ""]
    assert bias.dist_band("ダ", 1400) == "短距離" and bias.dist_band("ダ", 1500) == "マイル" and bias.dist_band("ダ", 1600) == "マイル"
    assert bias.dist_band("ダ", "1400") == "短距離" and bias.dist_band("ダ", 1400.0) == "短距離" and bias.dist_band("ダ", 1400.5) == "マイル"
    assert [baselines.dist_band("ダ", d) for d in (1300, 1301, 1400, 1401, 1600, 1601)] == \
        ["ダ短距離", "ダマイル", "ダマイル", "ダマイル", "ダマイル", "ダ中距離"]              # 基準値の側は変えていない
    for d in dists:                                          # 1301〜1400 のほかは、ダートも基準値の区切りと同じ
        want = baselines.dist_band("ダ", d)
        same = bias.dist_band("ダ", d) == (want[1:] if want else "")
        assert same == (not (isinstance(d, int) and 1300 < d <= 1400)), d
    assert [bias.front_limit(n) for n in range(4, 21)] == [None, None, 3, 3, 3, 3, 3, 4, 4, 4, 4, 5, 5, 5, 6, None, None]
    assert bias.front_limit("x") is None and bias.front_limit(None) is None and bias.front_limit(12.5) is None
    assert [bias.precip_bin(v) for v in (0, 1.0, 1.01, 1.5, 5.5, 5.6, 10.0, 10.5, 20.0, 20.5, 30.0, 30.5, 99)] == \
        [0, 0, 1, 1, 1, 2, 2, 3, 3, 4, 4, 5, 5]
    assert bias.precip_bin(None) is None and bias.precip_bin("x") is None and bias.precip_bin(float("nan")) is None
    assert bias.measure("9.5") == 9.5 and bias.measure("0") is None and bias.measure("-1") is None and bias.measure("") is None
    assert [bias.verdict(v) for v in (1.15, 1.1499, 0.85, 0.8501, 1.0, 0.0, None)] == \
        ["有利", "平常", "不利", "平常", "平常", "不利", "母数不足"]


# ---------------------------------------------------------------------------
# 検索の境目
# ---------------------------------------------------------------------------
def test_temperature_range_is_widened_by_one_degree(tmp_path):
    w = day_of(tmp_path, [dict(temp=t) for t in (8.9, 9.0, 10.5, 13.0, 13.1, None, -0.7)])
    d = w.load()
    days = lambda **kw: [x[-1] for x in matched_days(d, bias.Query(**Q, **kw))]          # noqa: E731
    assert days() == list("1234567")
    assert days(temp_lo=10, temp_hi=12) == ["2", "3", "4"]                 # [9.0, 13.0]。境目ちょうどは入る・値なしは不一致
    assert days(temp_lo=12, temp_hi=10) == ["2", "3", "4"]                 # 逆でも同じ
    assert days(temp_lo=10) == ["2", "3"] and days(temp_hi=12) == ["4"]    # 片方だけ = その値 ±1
    assert days(temp_lo=-1.7, temp_hi=-1.7) == ["7"] and days(temp_hi=0.4) == []
    assert bias.Query(temp_lo=3).temp_range == (3, 3) and bias.Query().temp_range is None


def test_wind_range_floor_calm_rule_and_direction(tmp_path):
    winds = [(0.0, "05"), (0.4, "03"), (0.5, "08"), (2.5, "0E"), (2.6, "05"), (3.0, "03"), (3.6, "05"), (None, "05"), (3.0, "0A")]
    w = day_of(tmp_path, [dict(wind=v, wcode=c) for v, c in winds])
    d = w.load()

    def days(**kw):
        res = bias.search(d, bias.Query(**Q, **kw))
        return "".join(x.date[-1] for x in sorted(res.exact_days, key=lambda x: x.date)), res.notes
    assert days(wind_lo=1.0, wind_hi=3.0)[0] == "34569"                    # [0.5, 3.5]
    assert days(wind_lo=0.2, wind_hi=3.0)[0] == "1234569"                  # 下限は 0 で止まる
    assert days(wind_lo=3.0)[0] == "4569" and days(wind_hi=2.6)[0] == "4569"       # 片方だけ = 最低・最高の両方（2.6 は通常の幅）
    # 特則: 最高が 2.5 以下 → 風速 2.5 以下のレース全部（最低は見ない・風向きも見ない）
    assert days(wind_lo=1.0, wind_hi=2.5)[0] == "1234" and days(wind_hi=2.5)[0] == "1234" and days(wind_hi=0.1)[0] == "1234"
    got, notes = days(wind_lo=2.0, wind_hi=2.5, wind_dirs=("向風",))
    assert got == "1234" and any("風向きの条件は無視" in n for n in notes)
    assert bias.Query(wind_hi=2.5).calm and not bias.Query(wind_hi=2.6).calm and not bias.Query().calm
    # 通常: 風向き（カラーコード 05・0E = 向風／03・00 = 追風／08 = 横風等。知らないコードは不明 = 不一致）
    got, notes = days(wind_lo=1.0, wind_hi=3.5, wind_dirs=("向風",))
    assert got == "457" and notes == []
    assert days(wind_lo=0.5, wind_hi=3.5, wind_dirs=("追風", "横風等"))[0] == "236"
    assert days(wind_dirs=("向風",))[0] == "1457" and days(wind_dirs=("追風",))[0] == "26"       # 風向きだけの指定
    assert d.races.sort_values("date")["wind_dir"].tolist() == ["向風", "追風", "横風等", "向風", "向風", "追風", "向風", "", ""]


def test_precipitation_bins(tmp_path):
    vals = [0.0, 1.0, 1.1, 5.5, 5.6, 10.0, 10.1, 20.0, 20.1, 30.0, 30.1, None]
    w = day_of(tmp_path, [dict(precip=v) for v in vals])
    d = w.load()
    days = lambda *b: [int(x[-2:]) for x in matched_days(d, bias.Query(**Q, precip=b))]       # noqa: E731
    assert [days(i) for i in range(6)] == [[1, 2], [3, 4], [5, 6], [7, 8], [9, 10], [11]]
    assert days(0, 5) == [1, 2, 11] and days() == list(range(1, 13))
    assert bias.PRECIP_BINS == ("0〜1", "1.5〜5.5", "6〜10", "10.5〜20", "20.5〜30", "30.5以上")


def test_day_cushion_moisture_fence_and_missing_values(tmp_path):
    specs = [dict(day=i, cushion=c, moist_t=m, fence=f) for i, c, m, f in (
        (1, 8.9, 9.4, "A"), (2, 9.0, 9.5, "B"), (3, 9.5, 12.0, "C"), (4, 10.0, 14.5, "A"), (5, 10.1, 14.6, "D"),
        (6, None, None, ""), (7, 9.5, 12.0, "A"), (8, 9.5, 12.0, "A"))]
    specs += [dict(surface="ダ", day=i, moist_d=m, moist_t=20.0, cushion=9.5) for i, m in
              ((1, 3.9), (2, 4.0), (3, 6.0), (4, 8.0), (5, 8.1), (6, None))]
    w = day_of(tmp_path / "a", specs)
    d = w.load()
    turf = lambda **kw: [int(x[-2:]) for x in matched_days(d, bias.Query(**Q, **kw))]          # noqa: E731
    dirt = lambda **kw: [int(x[-2:]) - 8 for x in matched_days(d, bias.Query(place="東京", surface="ダ", goings=("良",), **kw))]  # noqa: E731
    # 開催◯日目（既定 ±1。幅を変えられる）
    assert turf(day=4) == [3, 4, 5] and turf(day=4, day_tol=0) == [4] and turf(day=4, day_tol=2) == [2, 3, 4, 5, 6]
    assert turf(day=9) == [8] and turf(day=12) == []
    # クッション値（既定 ±0.5。境目は入る・値なしは不一致）
    assert turf(cushion=9.5) == [2, 3, 4, 7, 8] and turf(cushion=9.5, cushion_tol=0.2) == [3, 7, 8]
    assert turf(cushion=9.5, cushion_tol=0.6) == [1, 2, 3, 4, 5, 7, 8] and turf(cushion=8.4) == [1]
    # 含水率（既定: 芝 ±2.5／ダ ±2.0）
    assert turf(moist=12) == [2, 3, 4, 7, 8] and turf(moist=12, moist_tol=2.6) == [1, 2, 3, 4, 5, 7, 8]
    assert dirt(moist=6) == [2, 3, 4] and dirt(moist=6, moist_tol=2.5) == [1, 2, 3, 4, 5] and dirt(moist=20) == []
    assert bias.Query(surface="芝").moist_width == 2.5 and bias.Query(surface="ダ").moist_width == 2.0
    # 仮柵（芝だけ）
    assert turf(fences=("A",)) == [1, 4, 7, 8] and turf(fences=("B", "D")) == [2, 5] and d.has_fence
    res = bias.search(d, bias.Query(place="東京", surface="ダ", goings=("良",), fences=("A",), cushion=9.5))
    assert len(res.exact_days) == 6 and any("仮柵は芝だけ" in n for n in res.notes) and any("クッション値は芝だけ" in n for n in res.notes)
    # 条件の組み合わせは AND
    assert turf(day=3, cushion=9.5, moist=12, fences=("A", "C")) == [3, 4]
    # 仮柵の列が無い基本CSV → 仮柵の条件は使えない（無視して知らせる）
    w2 = day_of(tmp_path / "b", specs[:5], fence_col=False)
    d2 = w2.load()
    res = bias.search(d2, bias.Query(**Q, fences=("A",)))
    assert not d2.has_fence and len(res.exact_days) == 5 and any("コース区分（仮柵）の列が無い" in n for n in res.notes)
    assert any("コース区分" in n for n in d2.info["notes"]) and (d2.df["fence"] == "").all()


def test_scope_place_surface_going_band_tier_and_shinba(tmp_path):
    specs = [dict(dist=1400, cls="未勝利"), dict(dist=1401, cls="1勝クラス", going="稍重"), dict(dist=1800, cls="2勝クラス", going="重"),
             dict(dist=1801, cls="Ｇ１", going="不良"), dict(dist=2401, cls="新馬"), dict(dist=2400, cls="オープン", going="稍"),
             dict(place="京都", dist=1600), dict(surface="ダ", dist=1400), dict(surface="ダ", dist=1401, cls="3勝クラス"),
             dict(surface="障", dist=3000, cls="障害オープン", track="52"), dict(dist=1600, cls="なぞ"),
             dict(surface="ダ", dist=1300, day=2, R=1), dict(surface="ダ", dist=1500, day=2, R=2), dict(surface="ダ", dist=1600, day=2, R=3),
             dict(surface="ダ", dist=1601, day=2, R=4), dict(surface="ダ", dist=2000, day=2, R=5), dict(surface="ダ", dist=2001, day=2, R=6)]
    d = day_of(tmp_path, specs).load()
    assert len(d.races) == 16 and "障" not in set(d.df["surface"])                       # 障害は入れない
    days = lambda **kw: [int(x[-2:]) for x in matched_days(d, bias.Query(**{**Q, **kw}))]   # noqa: E731
    assert days() == [1, 11] and days(goings=("良", "稍", "重", "不")) == [1, 2, 3, 4, 6, 11]      # 新馬は既定で除外
    every = dict(goings=("良", "稍", "重", "不"))
    assert days(**every, shinba=True) == [1, 2, 3, 4, 5, 6, 11] and days(goings=("稍",)) == [2, 6]
    assert days(**every, band="短距離") == [1] and days(**every, band="マイル") == [2, 3, 11]
    assert days(**every, band="中距離") == [4, 6] and days(**every, band="長距離", shinba=True) == [5]
    assert days(**every, tier="下級") == [1, 2] and days(**every, tier="上級") == [3, 4, 6]
    assert days(**every, tier="下級", shinba=True) == [1, 2]                              # 新馬は 下級・上級 のどちらにも入れない
    assert days(place="京都") == [7] and days(surface="ダ") == [8, 9, 12, 13, 14, 15, 16, 17]
    # ダートの距離帯（表を通して）: 短距離は 1400m まで（1300・1400）・マイル 1401〜1600（1401・1500・1600）・中距離 1601〜2000・長距離 2001〜
    assert days(surface="ダ", band="短距離") == [8, 12] and days(surface="ダ", band="マイル") == [9, 13, 14]
    assert days(surface="ダ", band="中距離") == [15, 16] and days(surface="ダ", band="長距離") == [17]
    dirt = d.races[d.races["surface"] == "ダ"].sort_values("date")
    assert dirt["band"].tolist() == ["短距離", "マイル", "短距離", "マイル", "マイル", "中距離", "中距離", "長距離"]
    assert d.races.sort_values("date")["cls"].tolist()[:10] == ["未勝利", "1勝", "2勝", "G1", "新馬", "オープン", "1勝", "1勝", "3勝", ""]
    assert d.races.sort_values("date")["going"].tolist() == ["良", "稍", "重", "不", "良", "稍"] + ["良"] * 10
    assert not bias.Query(place="東京", surface="芝").ready and not bias.Query(place="大井", surface="芝", goings=("良",)).ready
    assert bias.Query(**Q).ready


def test_cancelled_horses_are_not_counted_and_column_name_variants(tmp_path):
    hs = [horse(u, u, c4=u) for u in range(1, 11)] + [horse(11, "消"), horse(12, "外"), horse(13, "止", c4=13),
                                                      horse(14, "取消"), horse(15, "3(降)", c4=0)]
    w = write_world(tmp_path / "a", [race("20260301", heads=15, horses=hs, cushion=9.5, moist_t=12.0, temp=10.0, wind=3.0,
                                          precip=0.0, going="稍重", fence="B")])
    d = w.load()
    # 取消・除外は出走していない（母数に入れない）。失格・中止は出走（3着内でない）。n は数えた出走頭数（頭数の列ではない）
    assert d.df["uma"].tolist() == [1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 13, 15] and (d.df["n"] == 12).all()
    assert d.df["p3"].tolist() == [1, 1, 1] + [0] * 8 + [1] and d.df["c4"].isna().tolist() == [False] * 11 + [True]   # 4角の 0 は不明
    r = d.races.iloc[0]
    assert (r["kaisai"], r["kai"], r["day"], r["R"], r["going"], r["fence"], r["band"], r["tier"]) == ("1東1", 1, 1, 1, "稍", "B", "マイル", "下級")
    assert (r["cushion"], r["moist"], r["temp"], r["wind"], r["precip"], r["wind_dir"]) == (9.5, 12.0, 10.0, 3.0, 0.0, "横風等")
    assert d.df["fin"].tolist()[:10] == list(range(1, 11)) and d.df["fin"].isna().tolist()[10] and d.df["fin"].tolist()[11] == 3
    an = bias.analyze(d, bias.Query(place="東京", surface="芝", goings=("稍",), min_n=0, min_e=0, hit_mode="top3"))
    # 普段の好走率: 全期間がこの1レース（12頭・3着内4頭（3(降) を含む））なので、どのセルも広いセル（芝の全馬 4/12）に落ちる。
    # 4角の位置が決まるのは 4角 1〜10 の10頭（中止の馬の 4角 13 は出走頭数 12 より後ろなので対象外・4角 0 は不明）
    assert an.result["n_horses"] == 12 and sum(x["e"] for x in an.result["pos"]["rows"]) == pytest.approx(10 * 4 / 12)
    assert sum(x["e"] for x in an.result["waku"]["rows"]) == pytest.approx(12 * 4 / 12)
    assert all(x["base_rate"] == pytest.approx(4 / 12) for x in an.result["pos"]["rows"] if x["n"])
    # 人気の列が空 → バイアス好走（既定）では対象が0頭: 行は母数不足、Markdown に注意
    an = bias.analyze(d, bias.Query(place="東京", surface="芝", goings=("稍",), min_n=0, min_e=0))
    assert an.result["hit_mode"] == "bias" and an.result["n_subject"] == 0
    assert all(x["n"] == 0 and x["verdict"] == "母数不足" for x in an.result["pos"]["rows"] + an.result["waku"]["rows"])
    assert "人気の分かる馬がいないので、バイアス好走では集計できません" in bias.to_markdown(an)
    # 列名のゆれ: ４角・仮柵・芝・ダ の列が別・馬場状態 の表記・レース単位（16桁）のレースID・開催 の列なし
    head, rows = base_rows(w.races)
    df = pd.DataFrame(rows, columns=head).rename(columns={"4角": "４角", "コース区分": "仮柵"}).drop(columns=["開催"])
    df["芝・ダ"], df["距離"] = df["距離"].str[0], df["距離"].str[1:]
    df["レースID(新)"] = df["レースID(新)"].str[:16]
    b = tmp_path / "b"
    write_csv(b / "csv_files" / "全場_対戦M.csv", list(df.columns), df.values.tolist(), encoding="utf-8-sig")
    d2 = bias.load(csv_dir=b / "csv_files", marks_dir=w.paths["marks_dir"], ext_dir=b / "x", matrix_path=b / "m.csv",
                   master_dir=b / "master_csv")
    pd.testing.assert_frame_equal(d2.df.drop(columns=["quad", "vert"]), d.df.drop(columns=["quad", "vert"]))
    assert d2.info["bases"] == ["全場_対戦M.csv"] and not d2.info["matrix"]["placed"]
    # 4角 の別名
    for name in ("4角通過", "通過4"):
        c = tmp_path / name
        w3 = write_world(c, w.races, c4_name=name)
        assert w3.load().df["c4"].tolist()[:3] == [1, 2, 3]


# ---------------------------------------------------------------------------
# 条件緩和候補・重み・集計対象
# ---------------------------------------------------------------------------
RELAX_SPECS = [dict(day=4, cushion=9.5, temp=10.0, wind=3.0, precip=0.5, moist_t=12.0),     # 1: 完全一致
               dict(day=5, cushion=9.9, temp=11.0, wind=3.4, precip=1.0, moist_t=13.0),     # 2: 完全一致
               dict(day=6, cushion=9.5, temp=10.0, wind=3.0, precip=0.5, moist_t=12.0),     # 3: 開催日目 +1
               dict(day=4, cushion=10.3, temp=10.0, wind=3.0, precip=0.5, moist_t=12.0),    # 4: クッション値 +0.3
               dict(day=7, cushion=9.5, temp=10.0, wind=3.0, precip=0.5, moist_t=12.0),     # 5: 緩和しても外（4±2）
               dict(day=4, cushion=None, temp=10.0, wind=3.0, precip=0.5, moist_t=12.0),    # 6: 値なし
               dict(day=4, cushion=9.5, temp=13.8, wind=3.0, precip=0.5, moist_t=12.0),     # 7: 気温 +0.8
               dict(day=4, cushion=9.5, temp=10.0, wind=4.4, precip=0.5, moist_t=12.0),     # 8: 風速 +0.4
               dict(day=4, cushion=9.5, temp=10.0, wind=3.0, precip=3.0, moist_t=12.0),     # 9: 降水量 隣の区分
               dict(day=4, cushion=9.5, temp=10.0, wind=3.0, precip=0.5, moist_t=16.0),     # 10: 含水率 +1.5
               dict(day=4, cushion=9.5, temp=10.0, wind=3.0, precip=8.0, moist_t=12.0)]     # 11: 降水量 2つ隣（外）
RELAX_Q = dict(day=4, cushion=9.5, temp_lo=10, temp_hi=12, wind_lo=3.0, wind_hi=3.5, precip=(0,), moist=12)


def test_relaxed_candidates_appear_only_when_few_exact_days(tmp_path):
    d = day_of(tmp_path / "a", RELAX_SPECS).load()
    q = bias.Query(**Q, **RELAX_Q, min_n=0, min_e=0)
    res = bias.search(d, q)
    assert res.relax_tried and [x.date[-2:] for x in res.exact_days] == ["01", "02"]
    assert sorted(x.date[-2:] for x in res.relaxed_days) == ["03", "04", "07", "08", "09", "10"]
    gaps = {x.date[-2:]: x.gaps for x in res.relaxed_days}
    assert gaps["03"] == ["開催日目 6（4±1 から +1）"] and gaps["04"] == ["クッション値 10.3（9.5±0.5 から +0.3）"]
    assert gaps["07"] == ["気温 13.8（10〜12±1 から +0.8）"] and gaps["08"] == ["風速 4.4（3〜3.5±0.5 から +0.4）"]
    assert gaps["09"] == ["降水量 3.0（区分 0〜1 の隣の区分 1.5〜5.5）"] and gaps["10"] == ["含水率 16.0（12±2.5 から +1.5）"]
    # 既定: 完全一致はチェックあり・重み 1.0、緩和候補は未チェック・重み 0.5。一覧は完全一致が先
    assert [(x.checked, x.weight) for x in res.exact_days] == [(True, 1.0)] * 2
    assert [(x.checked, x.weight) for x in res.relaxed_days] == [(False, 0.5)] * 6
    assert [x.relaxed for x in res.days] == [False] * 2 + [True] * 6
    an = bias.analyze(d, q)
    assert an.result["n_days"] == 2 and an.result["n_races"] == 2
    # チェックすれば集計に入る（その日の集計対象は、緩和した条件での一致レース）
    an = bias.analyze(d, q, picked=["20260301", "20260303", "20260304"])
    assert an.result["n_days"] == 3 and sorted(x.date[-2:] for x in an.res.days if x.checked) == ["01", "03", "04"]
    assert {x.date: x.weight for x in an.res.days if x.checked} == {"20260301": 1.0, "20260303": 0.5, "20260304": 0.5}
    truth = truth_horses(World(tmp_path, [race(**{**s, "date": f"202603{i + 1:02d}", "R": i + 1}) for i, s in enumerate(RELAX_SPECS)]))
    weights = {"20260301": 1.0, "20260303": 0.5, "20260304": 0.5}
    nb = NBase(truth, "bias")
    same(an.result["pos"]["rows"][0], n_oe(truth, weights, lambda t: t["race"]["date"] in weights and t_pos3(t) == "前",
                                           lambda t: nb.b(t, "pos3")))
    md = bias.to_markdown(an)
    assert "緩和: 開催日目 6（4±1 から +1）" in md and "| 0.5 |" in md and "## 採用した開催日（3日）" in md
    # 緩和した検索の中身（幅 +1・+0.5・含水率 芝 +1.5・気温 ±2.0・風速 ±1.0・降水量は隣の区分も）
    rq = bias.relaxed(q)
    assert (rq.day_tol, rq.cushion_tol, rq.moist_tol, rq.temp_margin, rq.wind_margin, rq.precip) == (2, 1.0, 4.0, 2.0, 1.0, (0, 1))
    # 含水率の緩和は、既定の幅なら芝もダも ±4.0（依頼の「含水率±4.0」。ダは既定 ±2.0 に +2.0）。幅を変えていれば、その幅から
    assert bias.relaxed(bias.Query(place="東京", surface="ダ", goings=("良",), moist=6)).moist_tol == 4.0
    assert bias.relaxed(bias.Query(place="東京", surface="ダ", goings=("良",), moist=6, moist_tol=1.0)).moist_tol == 3.0
    assert bias.relaxed(bias.Query(place="東京", surface="芝", goings=("良",), moist=12, moist_tol=1.0)).moist_tol == 2.5
    assert bias.relaxed(bias.Query(precip=(2, 5))).precip == (1, 2, 3, 4, 5)
    # 完全一致が3日あれば、緩和候補は出さない
    d3 = day_of(tmp_path / "b", RELAX_SPECS + [RELAX_SPECS[0]]).load()
    res = bias.search(d3, q)
    assert not res.relax_tried and len(res.exact_days) == 3 and res.relaxed_days == []
    # 完全一致が0日でも候補を出す。条件が無ければ、緩和しても候補は増えない
    res = bias.search(d, bias.Query(**Q, day=6, cushion=8.9, min_n=0))
    gaps = {x.date[-2:]: x.gaps for x in res.relaxed_days}
    assert res.relax_tried and res.exact_days == [] and sorted(gaps) == ["01", "02", "03", "05", "07", "08", "09", "10", "11"]
    assert gaps["03"] == ["クッション値 9.5（8.9±0.5 から +0.1）"]
    assert gaps["01"] == ["開催日目 4（6±1 から -1）", "クッション値 9.5（8.9±0.5 から +0.1）"]
    assert gaps["02"] == ["クッション値 9.9（8.9±0.5 から +0.5）"]
    res = bias.search(day_of(tmp_path / "c", RELAX_SPECS[:2]).load(), bias.Query(**Q))
    assert res.relax_tried and len(res.exact_days) == 2 and res.relaxed_days == []
    # 風速の特則の緩和（2.5 以下 → 3.0 以下）
    res = bias.search(d, bias.Query(**Q, wind_hi=2.0))
    assert res.exact_days == [] and len(res.relaxed_days) == 9 and "風速 3.0（2.5以下 から +0.5）" in res.relaxed_days[0].gaps


def test_relaxed_moisture_on_dirt_reaches_four_points(tmp_path):
    """ダートの含水率: 完全一致は 6±2.0、緩和候補は 6±4.0（9.9 は候補（前の +1.5 ＝ ±3.5 では外れていた）・10.1 は候補にもならない）。"""
    specs = [dict(surface="ダ", moist_d=v, moist_t=12.0) for v in (7.5, 8.5, 9.9, 10.1)]
    d = day_of(tmp_path, specs).load()
    res = bias.search(d, bias.Query(place="東京", surface="ダ", goings=("良",), moist=6, min_n=0))
    assert [x.date[-2:] for x in res.exact_days] == ["01"]
    assert res.relax_tried and sorted(x.date[-2:] for x in res.relaxed_days) == ["02", "03"]
    gaps = {x.date[-2:]: x.gaps for x in res.relaxed_days}
    assert gaps["02"] == ["含水率 8.5（6±2 から +0.5）"] and gaps["03"] == ["含水率 9.9（6±2 から +1.9）"]


def test_similarity_and_sort_order(tmp_path):
    specs = [dict(date="20260301", R=1, cushion=9.5), dict(date="20260301", R=2, cushion=9.5), dict(date="20260301", R=3, cushion=None),
             dict(date="20260308", R=4, cushion=9.9, day=2), dict(date="20260315", R=5, cushion=9.5, day=3),
             dict(date="20260322", R=6, cushion=9.0, day=4)]
    d = day_of(tmp_path, specs).load()
    res = bias.search(d, bias.Query(**Q, cushion=9.5))
    got = {x.date[-2:]: (x.n_match, x.n_all, round(x.sim, 2)) for x in res.days}
    # 類似度 = 100 × 該当R/全R − 5 × min(1, |平均 − 中央| / 幅)
    assert got == {"01": (2, 3, round(200 / 3, 2)), "08": (1, 1, 96.0), "15": (1, 1, 100.0), "22": (1, 1, 95.0)}
    assert [x.date[-2:] for x in res.days] == ["15", "08", "22", "01"]                   # 類似度の高い順
    assert [x.date[-2:] for x in bias.search(d, bias.Query(**Q, cushion=9.5), sort="date").days] == ["22", "15", "08", "01"]
    assert bias.search(d, bias.Query(**Q)).days[0].sim == 100.0
    row = next(x for x in res.days if x.date == "20260301")
    assert (row.kaisai, row.day, row.fence, row.going, row.cushion, row.date_text) == ("1東1", 1, "A", "良", 9.5, "2026-03-01")


@pytest.fixture(scope="module")
def big(tmp_path_factory):
    root = tmp_path_factory.mktemp("bias_big")
    w = big_world(root)
    ranks = write_ext(w)
    return w, w.load(), truth_horses(w, ranks)


PARITY_QUERIES = [
    dict(place="東京", surface="芝", goings=("良", "稍", "重", "不")),
    dict(place="京都", surface="ダ", goings=("良", "稍", "重", "不"), shinba=True),
    dict(place="東京", surface="ダ", goings=("良", "稍"), band="マイル"),
    dict(place="京都", surface="芝", goings=("良", "稍", "重", "不"), tier="上級", fences=("A", "B")),
    dict(place="東京", surface="芝", goings=("良", "稍", "重", "不"), temp_lo=8, temp_hi=20, wind_lo=1, wind_hi=4),
    dict(place="京都", surface="芝", goings=("良", "稍", "重", "不"), cushion=9.4, moist=12, precip=(0, 1, 2), day=3, day_tol=2),
    dict(place="東京", surface="ダ", goings=("良", "稍", "重", "不"), wind_hi=2.5, wind_dirs=("向風",), moist=6, tier="下級"),
    dict(place="東京", surface="芝", goings=("良", "稍", "重", "不"), shinba=True, tier="下級"),     # 層を選ぶと新馬は範囲の外
]


def check_parity(w, d, truth, qd, mode, hit, min_n=100):
    """1つの検索条件で、一致レース・開催日・各表の O/E を、別に書いた素朴な計算（NBase・n_oe）と突き合わせる。"""
    q = bias.Query(**qd, min_n=0, min_e=0, top_n=50, hit_mode=hit)
    res = bias.search(d, q)
    # 一致レース・開催日の一覧が、素朴な条件判定と同じ
    in_scope = [r for r in w.races if n_scope(r, q)]
    hits_ = [r for r in in_scope if n_match(r, q)]
    assert sorted(x.date for x in res.exact_days) == sorted({r["date"] for r in hits_})
    for x in res.exact_days:
        assert (x.n_match, x.n_all) == (sum(r["date"] == x.date for r in hits_), sum(r["date"] == x.date for r in in_scope))
    if not hits_:
        return None
    dates = sorted({r["date"] for r in hits_})
    weights = {dt: (1.0 if i % 2 == 0 else 0.5) for i, dt in enumerate(dates)}
    an = bias.analyze(d, q, picked=dates, weights=weights, mode=mode)
    r = an.result
    chosen = {x["rid16"] for x in (in_scope if mode == "all" else hits_) if x["date"] in weights}
    sel = [t for t in truth if t["race"]["rid16"] in chosen]
    assert (r["n_horses"], r["n_races"], r["n_days"]) == (len(sel), len(chosen), len(dates))
    assert r["hit_mode"] == hit and r["n_subject"] == sum(n_valid(t, hit) for t in sel)
    nb = NBase(truth, hit, include_shinba=q.shinba and not q.tier, min_n=min_n)
    oe = lambda pred, axis: n_oe(sel, weights, pred, lambda t: nb.b(t, axis), hit)     # noqa: E731
    races_of = lambda pred: len({t["race"]["rid16"] for t in sel if pred(t)})            # noqa: E731
    # 1. 脚質・枠
    for row in r["pos"]["rows"]:
        same(row, oe(lambda t, k=row["label"]: t_pos3(t) == k, "pos3"))
    assert r["pos"]["cover"] == (races_of(lambda t: t_pos3(t) is not None), len(chosen))
    for row, k in zip(r["waku"]["rows"], "内中外"):
        assert row["label"].startswith(k)
        same(row, oe(lambda t, k=k: t_waku(t) == k, "waku"))
    assert r["waku"]["cover"] == (races_of(lambda t: t["n"] >= 12), len(chosen))
    for x, tier in zip(r["rule7"], ("", "下級", "上級")):
        placed = [t for t in sel if n_valid(t, hit) and n_y(t, hit) and t_pos3(t) and (not tier or t["tier"] == tier)]
        total = sum(weights[t["race"]["date"]] for t in placed)
        front = sum(weights[t["race"]["date"]] for t in placed if t_pos3(t) == "前")
        assert x["n"] == len(placed) and x["total"] == pytest.approx(total) and x["front"] == pytest.approx(front)
        assert x["n_front"] == sum(t_pos3(t) == "前" for t in placed)                 # 「うち前」は前だけ（中は数えない）
        if total:
            assert x["ratio"] == pytest.approx(front / total)
            assert x["verdict"] == ("前有利" if front / total >= 0.7 else "差し有利" if front / total <= 0.3 else "フラット")
        else:
            assert x["ratio"] is None and x["verdict"] == "データなし"
    # 差しバイアス発生レース（レースの数。重みなし）: 対象 = 4角の位置が決まる馬のいるレース
    by_race = {}
    for t in sel:
        by_race.setdefault(t["race"]["rid16"], []).append(t)
    target = [hs for hs in by_race.values() if any(t_pos3(t) for t in hs)]
    est = [hs for hs in target if n_sashi(hs)]
    assert (r["sashi"]["n"], r["sashi"]["of"]) == (len(est), len(target))
    assert r["sashi"]["ratio"] == (pytest.approx(len(est) / len(target)) if target else None)
    # 逃げ残りチェック（全体・クラス層別・ペース別。普段の率はそれぞれのセル）
    nc = r["nige"]
    groups = [(nc["all"], lambda t: True, "nige")]
    groups += [(g, (lambda t, k=k: t["tier"] == k), "nige_tier") for g, k in zip(nc["tier"], ("下級", "上級"))]
    groups += [(g, (lambda t, k=k: t["pace"] == k), "nige_pace") for g, k in zip(nc["pace"], ("S系", "M", "H系"))]
    assert [g["label"] for g, _p, _a in groups] == ["全体", "下級", "上級", "S系", "M", "H系"]
    for g, gp, axis in groups:
        for row, lab in zip(g["rows"], ("逃げ", "先行（逃げ除く前）")):
            assert row["label"] == lab
            same(row, oe(lambda t, gp=gp, lab=lab: gp(t) and t_nige(t) == lab, axis))
        assert g["signal"] == n_signal(*g["rows"])
    assert nc["has_style"] and nc["cover"] == (races_of(lambda t: t["style"] != ""), len(chosen))
    assert nc["pace_cover"] == (races_of(lambda t: t["pace"] != ""), len(chosen))
    # 2・3. 指数の順位1〜3位（データの無いレースは母数に入れない。データあり N R / 全 M R）
    for row in r["stride"] + r["yasui"]:
        ind = row["label"]
        if ind not in ("先行", "瞬発", "安井_スピード", "安井_体力"):
            assert row["nodata"] and row["cover"] == (0, len(chosen)) and row["verdict"] == "データなし"
            continue
        cover = races_of(lambda t: t["ranks"][ind] is not None)
        assert row["cover"] == (cover, len(chosen)) and row["main"] == (ind != "安井_体力")
        if cover:
            same(row, oe(lambda t: t_top(t, ind), "top:" + ind))
    # 主要5指数の相対化（この世界は主要指数が StridePlus 2つ・安井式 1つなので、いつも素の O/E の判定）と対立軸バランス
    got = check_groups(r, sel, weights, nb, hit, len(chosen))
    assert "relative" not in got and got["fallback"] == 2
    # 4. 騎手
    for row in r["jockey"]["quad"]:
        same(row, oe(lambda t, k=row["label"]: t["quad"] == k, "quad"))
    assert [x["label"] for x in r["jockey"]["quad"]] == ["技術", "支配", "悠々自適", "脳筋"]
    assert sorted(x["label"] for x in r["jockey"]["vert"]) == sorted({t["vert"] for t in sel if t["vert"]})
    for row in r["jockey"]["vert"]:
        same(row, oe(lambda t, k=row["label"]: t["vert"] == k, "vert"))
    assert r["jockey"]["cover"] == (races_of(lambda t: t["quad"] != ""), len(chosen))
    # 5. 血統（対象（人気のある馬）の値で並ぶ。行が出るのは、その系統の馬がいるとき）
    for key in ("sire", "bms"):
        assert sorted(x["label"] for x in r[key]) == sorted({t[key] for t in sel})
        for row in r[key]:
            same(row, oe(lambda t, k=row["label"]: t[key] == k, key))
        assert [x["oe"] if x["oe"] is not None else -1 for x in r[key]] == sorted(
            (x["oe"] if x["oe"] is not None else -1 for x in r[key]), reverse=True)
    # 6. 掛け合わせ（2軸・3軸）: 全期間の (文脈, 組) の率（足りなければ各軸の率からの独立近似）
    waku = {f"枠:{k}": ((lambda t, k=k: t_waku(t) == k), "waku") for k in "内中外"}
    pos = {f"脚質:{k}": ((lambda t, k=k: t_pos3(t) == k), "pos3") for k in "前中後"}
    stride = {f"{k}1〜3位": ((lambda t, k=k: t_top(t, k)), "top:" + k) for k in ("先行", "瞬発")}
    yasui = {"安井_スピード1〜3位": ((lambda t: t_top(t, "安井_スピード")), "top:安井_スピード")}
    quad = {f"騎手:{k}": ((lambda t, k=k: t["quad"] == k), "quad")
            for k in ["技術", "支配", "悠々自適", "脳筋"] + sorted({t["quad"] for t in sel if t["quad"]} - {"技術", "支配", "悠々自適", "脳筋"})}
    sire = {f"父:{k}": ((lambda t, k=k: t["sire"] == k), "sire") for k in SIRES}

    def expect(*axes, kind="s"):
        out = {}
        for combo in itertools.product(*(a.items() for a in axes)):
            label = " × ".join(lbl for lbl, _p in combo)
            parts = [pk for _l, pk in combo]
            got = n_oe(sel, weights, lambda t: all(pred(t) for pred, _k in parts),
                       lambda t: nb.cross_b(t, label, parts, kind), hit)
            if got[0] and got[2] > 0:
                out[label] = got
        return out
    want2 = {}
    for axes in ((waku, pos), (waku, stride), (pos, stride), (waku, yasui), (pos, yasui), (waku, quad), (pos, quad), (pos, sire),
                 (waku, sire)):
        want2.update(expect(*axes, kind="ps" if axes == (waku, pos) else "s"))
    c2 = r["cross2"]
    rows2 = {x["label"]: x for x in c2["top"] + c2["bottom"]}
    assert len(rows2) == len(c2["top"]) + len(c2["bottom"]) == c2["n_ok"] and set(rows2) == set(want2)
    for label, got in want2.items():
        same(rows2[label], got)
    want3 = {**expect(waku, pos, stride), **expect(waku, pos, yasui)}
    c3 = r["cross3"]
    rows3 = {x["label"]: x for x in c3["top"] + c3["bottom"]}
    assert set(rows3) == set(want3) and c3["n_ok"] == len(want3) and c3["n_tried"] == 27
    for label, got in want3.items():
        same(rows3[label], got)
    for rows in (c2["top"], c3["top"]):
        assert [x["oe"] for x in rows] == sorted((x["oe"] for x in rows), reverse=True)
    return an


@pytest.mark.parametrize("hit", ["bias", "top3"])
@pytest.mark.parametrize("mode", ["match", "all"])
@pytest.mark.parametrize("qi", range(len(PARITY_QUERIES)))
def test_oe_matches_a_naive_calculation(big, qi, mode, hit):
    w, d, truth = big
    check_parity(w, d, truth, PARITY_QUERIES[qi], mode, hit)


@pytest.mark.parametrize("min_n", [1, 15, 40])
def test_oe_matches_with_other_baseline_minimums(big, monkeypatch, min_n):
    """普段の好走率のセルの最低頭数を変えても（狭いセル・中間・広いセルへの落ち方が変わる）、素朴な計算と同じ。"""
    w, d, truth = big
    monkeypatch.setattr(bias, "BASELINE_MIN_N", min_n)
    for qi in (0, 1, 4):
        for hit in ("bias", "top3"):
            check_parity(w, d, truth, PARITY_QUERIES[qi], "all", hit, min_n=min_n)


def test_table_rows_agree_with_the_source_data(big):
    """表の1行1行（レースの値・各馬の値・指数の順位・騎手の象限）が、合成データの元の値と同じ。"""
    w, d, truth = big
    assert len(d.df) == len(truth) and len(d.races) == sum(r["surface"] != "障" for r in w.races) == d.info["races"]
    Rec = type("Rec", (dict,), {"__getattr__": dict.__getitem__})
    rows = {f"{r['rid16']}{int(r['uma']):02d}": Rec(r) for r in d.df.to_dict("records")}
    assert set(rows) == {t["rid"] for t in truth}
    nan = lambda v: v is None or v != v                                    # noqa: E731
    for t in truth:
        r, race_ = rows[t["rid"]], t["race"]
        assert (r.n, r.p3, r.waku, r.quad, r.vert, r.sire, r.bms) == (t["n"], int(t["p3"]), t["waku"], t["quad"], t["vert"],
                                                                      t["sire"], t["bms"])
        assert (nan(r.c4) and t["c4"] is None) or r.c4 == t["c4"]
        for ind, want in t["ranks"].items():
            got = r[bias.rank_col(ind)]
            assert (nan(got) and want is None) or got == want, (t["rid"], ind, got, want)
        assert (r.date, r.place, r.surface, r.kai, r.day, r.R, r.dist) == (race_["date"], race_["place"], race_["surface"],
                                                                         race_["kai"], race_["day"], race_["R"], race_["dist"])
        assert (r.going, r.tier, r.band, r.kaisai) == (N_GOING[race_["going"]], t["tier"], n_band(race_), race_["kaisai"])
        assert r.band == bias.dist_band(r.surface, r.dist) and r.tier == bias.class_tier(r.cls) == bias.class_tier(bias.class_kind(race_["cls"]))
        turf = race_["surface"] == "芝"
        for got, want in ((r.cushion, race_["cushion"] if turf else None), (r.moist, race_["moist_t"] if turf else race_["moist_d"]),
                          (r.temp, race_["temp"]), (r.wind, race_["wind"]), (r.precip, race_["precip"])):
            assert (nan(got) and want is None) or got == want, (t["rid"], got, want)
        assert r.fence == (race_["fence"] if turf else "")
        assert (r["style"], r["pace"]) == (t["style"], t["pace"])
        assert r.wind_dir == ("" if race_["wind"] is None else N_WIND.get(race_["wcode"].upper(), ""))
    assert d.info["indicators"] == {"先行": 160, "瞬発": 120, "安井_スピード": 160, "安井_体力": 160}
    assert d.info["style"] == sum(t["style"] != "" for t in truth) and d.info["pace"] == len({t["race"]["rid16"] for t in truth if t["pace"]})
    assert {t["pace"] for t in truth} == {"S系", "M", "H系", ""} and {t["style"] for t in truth} == {"逃げ", "先行", "中団", "後方", ""}
    assert d.info["matrix"]["matched"] == sum(t["quad"] != "" for t in truth) and d.info["has_fence"]


def test_markdown_lists_at_most_thirty_days(tmp_path):
    d = day_of(tmp_path, [dict(date=f"2026{4 + i // 28:02d}{1 + i % 28:02d}") for i in range(35)]).load()
    an = bias.analyze(d, bias.Query(**Q, min_n=0, min_e=0))
    md = bias.to_markdown(an)
    assert "## 採用した開催日（35日）" in md and md.count("| 2026-0") == 30 and "…ほか 5 日（該当 5R／全 5R。重み 0.5 の日 0 日）" in md
    assert "集計対象: 35日・35R・" in md
    for head in ("## 検索条件", "## 脚質・枠", "## StridePlus", "## 安井式", "## 騎手", "## 血統: 父タイプ", "## 血統: 母父タイプ",
                 "## 掛け合わせ 2軸", "## 掛け合わせ 3軸"):
        assert head in md, head
    assert md.endswith("\n") and "\n\n\n" not in md


def test_weights_mode_guard_and_cross_limits(big):
    w, d, truth = big
    q = bias.Query(place="東京", surface="芝", goings=("良", "稍", "重", "不"), cushion=9.4, cushion_tol=1.0)
    res = bias.search(d, q)
    dates = [x.date for x in res.exact_days]
    assert len(dates) >= 3
    one = bias.analyze(d, q, picked=dates, weights={x: 1.0 for x in dates}).result
    half = bias.analyze(d, q, picked=dates, weights={x: 0.5 for x in dates}).result
    mixed = bias.analyze(d, q, picked=dates, weights={x: (0.5 if i else 1.0) for i, x in enumerate(dates)}).result
    for a, b, c in zip(one["pos"]["rows"] + one["waku"]["rows"], half["pos"]["rows"] + half["waku"]["rows"],
                       mixed["pos"]["rows"] + mixed["waku"]["rows"]):
        # 全部同じ重みなら O・E は重み倍で、O/E と判定は変わらない（最低母数は重みなしで見る）
        assert b["o"] == pytest.approx(a["o"] / 2) and b["e"] == pytest.approx(a["e"] / 2) and b["oe"] == pytest.approx(a["oe"])
        assert (b["n"], b["ok"], b["verdict"]) == (a["n"], a["ok"], a["verdict"]) and c["n"] == a["n"]
    assert any(abs(c["oe"] - a["oe"]) > 1e-6 for a, c in zip(one["pos"]["rows"], mixed["pos"]["rows"]))    # 重みが違えば変わる
    # 既定（採用日を指定しない）= 完全一致の日を全部 1.0
    assert bias.analyze(d, q).result == one
    # 条件一致レースのみ／採用日の全レース
    q2 = bias.Query(place="東京", surface="芝", goings=("良", "稍", "重", "不"), temp_lo=10, temp_hi=12, min_n=0, min_e=0)
    m, a = bias.analyze(d, q2, mode="match"), bias.analyze(d, q2, mode="all")
    assert sum(x.n_match for x in m.res.exact_days) == m.result["n_races"] < a.result["n_races"] == sum(x.n_all for x in a.res.exact_days)
    assert bias.analyze(d, q2, mode="なにか").mode == "match"
    # 採用日なし → 集計なし
    none = bias.analyze(d, q, picked=[])
    assert none.result is None and "データなし（採用した開催日がありません）" in bias.to_markdown(none)
    # 最低母数ガードの境目（対象頭数・重みなしの期待値）
    sel = bias.select(d, res)
    base = bias.aggregate(sel, 0, 0)
    row = base["pos"]["rows"][0]
    nb = NBase(truth, "bias")
    e_raw = sum(nb.b(t, "pos3") for t in truth
                if t["race"]["rid16"] in set(sel["rid16"]) and t_pos3(t) == "前" and n_valid(t, "bias"))
    assert row["e_raw"] == pytest.approx(e_raw)
    for min_n, min_e, ok in ((row["n"], 0, True), (row["n"] + 1, 0, False), (0, e_raw, True), (0, e_raw + 0.001, False)):
        got = bias.aggregate(sel, min_n, min_e)["pos"]["rows"][0]
        assert got["ok"] is ok and (got["verdict"] == "母数不足") is (not ok) and got["n"] == row["n"]
    sel_half = sel.assign(w=0.5)
    assert bias.aggregate(sel_half, 0, e_raw * 0.75)["pos"]["rows"][0]["ok"]              # 重みつきの E（半分）ではなく重みなしで見る
    # 固定の区分の表は母数不足でも行を出し、血統・掛け合わせは出さない
    strict = bias.aggregate(sel, 10 ** 6, 0)
    assert [x["verdict"] for x in strict["pos"]["rows"] + strict["waku"]["rows"]] == ["母数不足"] * 6
    assert strict["sire"] == [] and strict["bms"] == [] and strict["cross2"]["top"] == [] and strict["cross3"]["top"] == []
    assert strict["cross2"]["n_tried"] == base["cross2"]["n_tried"] > 0
    # 2軸は上位・下位 各 N 件（重ならない）
    allrows = bias.aggregate(sel, 0, 0, top_n=1000)["cross2"]["top"]
    few = bias.aggregate(sel, 0, 0, top_n=3)["cross2"]
    assert [x["label"] for x in few["top"]] == [x["label"] for x in allrows[:3]]
    assert [x["label"] for x in few["bottom"]] == [x["label"] for x in allrows[::-1][:3]] and few["n_ok"] == len(allrows)
    n = len(allrows)
    odd = bias.aggregate(sel, 0, 0, top_n=n - 1)["cross2"]
    assert len(odd["top"]) == n - 1 and [x["label"] for x in odd["bottom"]] == [allrows[-1]["label"]]


def test_front_limit_by_field_size_and_frames_need_twelve_runners(tmp_path):
    sizes = [5, 6, 8, 9, 10, 11, 12, 14, 15, 18]
    specs = [dict(heads=n, horses=[horse(u, u, c4=u, waku=min(8, (u - 1) * 8 // n + 1)) for u in range(1, n + 1)]) for n in sizes]
    w = day_of(tmp_path, specs)
    d = w.load()
    q = bias.Query(**Q, min_n=0, min_e=0, hit_mode="top3")
    nb = NBase(truth_horses(w), "top3")
    for i, n in enumerate(sizes):
        r = bias.analyze(d, q, picked=[f"202603{i + 1:02d}"]).result
        front = {5: 0, 6: 3, 8: 3, 9: 3, 10: 3, 11: 4, 12: 4, 14: 4, 15: 5, 18: 6}[n]
        back = front
        assert [x["n"] for x in r["pos"]["rows"]] == [front, (n - front - back) if front else 0, back], n
        assert r["pos"]["cover"] == ((1 if front else 0), 1)
        # 着順 = 4角 = 馬番 なので、3着内は前の3頭（どの頭数でも前は3頭以上）
        assert [x["o"] for x in r["pos"]["rows"]] == ([3, 0, 0] if front else [0, 0, 0])
        waku = [x["n"] for x in r["waku"]["rows"]]
        if n < 12:
            assert waku == [0, 0, 0] and r["waku"]["cover"] == (0, 1)
            assert not any("枠:" in x["label"] for x in r["cross2"]["top"] + r["cross2"]["bottom"] + r["cross3"]["top"])
        else:
            ws = [min(8, (u - 1) * 8 // n + 1) for u in range(1, n + 1)]
            assert waku == [sum(x <= 3 for x in ws), sum(4 <= x <= 6 for x in ws), sum(x >= 7 for x in ws)]
            assert sum(waku) == n and r["waku"]["cover"] == (1, 1)
            mine = [t for t in truth_horses(w) if t["race"]["date"] == f"202603{i + 1:02d}"]
            assert sum(x["e"] for x in r["waku"]["rows"]) == pytest.approx(sum(nb.b(t, "waku") for t in mine))
        assert r["rule7"][0]["ratio"] == (1.0 if front else None)


def test_seventy_percent_rule_boundaries(tmp_path):
    def field(c4s, cls="2勝クラス"):
        """12頭立て。c4s = 1〜3着の馬の4角（"" = 不明）。前 = 4番手まで。"""
        rest = iter([x for x in range(1, 13) if x not in c4s])
        return dict(cls=cls, heads=12, horses=[horse(u, u, c4=c4s[u - 1] if u <= 3 else next(rest)) for u in range(1, 13)])
    F, B, U = 1, 10, ""
    specs = [field((1, 2, 3), cls="未勝利"), field((1, 2, 3)), field((F, B, 11)), field((B, U, U)), field((B, 11, 12)),
             field((1, 2, B))]
    d = day_of(tmp_path, specs).load()
    q = bias.Query(**Q, min_n=0, min_e=0, hit_mode="top3")

    def rule(picked, weights=None):
        r = bias.analyze(d, q, picked=[f"2026030{i}" for i in picked],
                         weights={f"2026030{i}": v for i, v in (weights or {}).items()}).result["rule7"]
        return [(x["verdict"], None if x["ratio"] is None else round(x["ratio"], 4), x["n"], x["n_front"]) for x in r]
    assert rule([1, 2, 3, 4])[0] == ("前有利", 0.7, 10, 7)                    # ちょうど 70% は前有利（4角不明の2頭は数えない）
    assert rule([1, 3, 4])[0] == ("フラット", round(4 / 7, 4), 7, 4)
    assert rule([3, 4, 5, 6])[0] == ("差し有利", 0.3, 10, 3)                  # ちょうど 30% は差し有利
    assert rule([3, 5, 6])[0] == ("フラット", round(3 / 9, 4), 9, 3)
    assert rule([3, 4])[0] == ("差し有利", 0.25, 4, 1)
    # 下級（未勝利・1勝）・上級（2勝以上）は別々に
    assert rule([1, 5]) == [("フラット", 0.5, 6, 3), ("前有利", 1.0, 3, 3), ("差し有利", 0.0, 3, 0)]
    assert rule([4, 5])[1] == ("データなし", None, 0, 0)
    # 重みつきの割合
    assert rule([1, 5], {1: 0.5, 5: 1.0})[0] == ("フラット", round(1.5 / 4.5, 4), 6, 3)
    assert rule([1, 5], {1: 1.0, 5: 0.5})[0] == ("フラット", round(3 / 4.5, 4), 6, 3)
    assert rule([2, 5], {2: 1.0, 5: 0.5})[0][0] == "フラット" and rule([1, 2, 5], {5: 0.5})[0] == ("前有利", 0.8, 9, 6)


# ---------------------------------------------------------------------------
# 騎手マトリクス・外部指数の順位
# ---------------------------------------------------------------------------
def test_jockey_matrix_lookup_order_encodings_and_missing_file(tmp_path, monkeypatch):
    p = tmp_path / "m.csv"
    p.write_text("No,照合キー（TARGET 4文字）,騎手名,所属,象限,縦軸3値（⑫）\n1,ルメール,Ｃ．ルメール,美浦,技術,高\n"
                 "2,武豊,たけゆたか,栗東,支配,中\n3,別人,武豊,栗東,脳筋,低\n4,,坂井　瑠星,栗東,悠々自適,\n5,,,,,\n", encoding="cp932")
    m = bias.load_jockey_matrix(p)
    assert m.placed and m.note == ""
    assert m.get("ルメール") == ("技術", "高") and m.get("C.ルメール") == ("技術", "高")       # 照合キー → 騎手名（NFKC してから）
    assert m.get("武豊") == ("支配", "中")                                                     # 照合キーが先（騎手名の 武豊 = 脳筋 ではない）
    assert m.get("坂井瑠星") == ("悠々自適", "") and m.get(" 坂井 瑠星 ") == ("悠々自適", "")
    assert m.get("だれか") == ("", "") and m.get("") == ("", "") and m.get(None) == ("", "")
    p.write_text("照合キー,象限\nルメール,技術\n", encoding="utf-8-sig")                        # 縦軸3値 の列なし
    m = bias.load_jockey_matrix(p)
    assert m.placed and m.get("ルメール") == ("技術", "") and "縦軸3値" in m.note
    p.write_text("名前,区分\nルメール,技術\n", encoding="utf-8")
    m = bias.load_jockey_matrix(p)
    assert not m.placed and "騎手マトリクス未配置" in m.note and "列" in m.note and m.get("ルメール") == ("", "")
    p.write_bytes(b"\xff\xfe\x00\x81\x00")
    assert not bias.load_jockey_matrix(p).placed
    m = bias.load_jockey_matrix(tmp_path / "none.csv")
    assert not m.placed and m.note.startswith("騎手マトリクス未配置（") and "none.csv" in m.note
    # 置き場所: 既定は shisu/data/jockey_matrix_v2_0_20261021.csv。環境変数で変えられる
    from shisu import config
    monkeypatch.delenv("SHISU_JOCKEY_MATRIX", raising=False)
    assert config.jockey_matrix_path().as_posix().endswith("shisu/data/jockey_matrix_v2_0_20261021.csv")
    assert bias.load_jockey_matrix().note in ("", "騎手マトリクス未配置（shisu/data/jockey_matrix_v2_0_20261021.csv）")
    monkeypatch.setenv("SHISU_JOCKEY_MATRIX", str(p))
    assert config.jockey_matrix_path() == p
    # 未配置でも表は作れて、集計と Markdown に「未配置」が出る
    w = day_of(tmp_path / "w", [dict(), dict()], matrix=False)
    d = w.load()
    assert not d.info["matrix"]["placed"] and (d.df["quad"] == "").all()
    an = bias.analyze(d, bias.Query(**Q, min_n=0, min_e=0))
    assert "騎手マトリクス未配置（" in an.result["jockey"]["note"] and an.result["jockey"]["cover"][0] == 0
    md = bias.to_markdown(an)
    assert "騎手マトリクス未配置（" in md and "## StridePlus（順位1〜3位の馬）\nデータなし" in md


def test_external_index_ranks_are_the_same_as_the_past_side(tmp_path):
    """外部指数の順位が、過去側（replace_csv_ver3.process_ext が書く master の 順位）と同じ。
    ファイルに無い馬・0 の値・欠損2頭以上のレース・順位の欄が空のレース・取消の馬・小さいほど良い指数を混ぜる。"""
    import replace_csv_ver3 as R
    rng = random.Random(5)
    races = [race(f"202604{d:02d}", "東京", 1, d, r, "芝" if r % 2 else "ダ", 1600, "新馬" if r == 5 else "1勝クラス", "良",
                  rng.choice([10, 12, 16]), seed=rng.randrange(10 ** 6)) for d in (1, 2, 3) for r in range(1, 7)]
    w = write_world(tmp_path, races)
    ext = tmp_path / "ext_indices"
    files = {"senko": [], "tenkai": [], "st": [], "speed": [], "tairyoku": [], "rank": []}
    for i, r in enumerate(races):
        for h in r["horses"]:
            rid = f"{r['rid16']}{h['uma']:02d}"
            old = ext_indices.old_id_from_new(rid)
            v = rng.randint(30, 80)
            if not (i % 4 == 1 and h["uma"] in (2, 3)):                       # ファイルに無い馬（順位は最下位）
                files["senko"].append([old, str(v), "" if i % 5 == 2 else str(rng.randint(1, r["heads"]))])   # 順位の欄が空のレース
            if i % 3:
                files["tenkai"].append([old, str(rng.randint(1, 9)), str(h["uma"])])   # 小さいほど良い（展開）
            files["st"].append([old, "50" if i == 4 else str(v + h["uma"]), "1" if i == 4 else str(h["uma"])])   # 全頭同値のレース
            zero = (i % 4 == 0 and h["uma"] == 1) or (i % 4 == 2 and h["uma"] in (1, 2))
            if not (i % 6 == 3 and h["uma"] == 4):
                files["speed"].append([rid, "0" if zero else str(v)])        # 0 = 欠損（1頭 → その馬だけ・2頭 → レースごと）
            files["tairyoku"].append([rid, str(rng.randint(0, 5))])          # 0 も普通の値・同値あり
            if i < 9:
                files["rank"].append([rid, str(v)])
    write_csv(ext / "StridePlus" / "senko_a.csv", None, files["senko"])
    write_csv(ext / "StridePlus" / "tenkai_a.csv", None, files["tenkai"])
    write_csv(ext / "StridePlus" / "st_a.csv", None, files["st"])
    write_csv(ext / "yasui" / "yasui_speed" / "a_yasui_speed.csv", ["レースID(新)", "ワーク1"], files["speed"])
    write_csv(ext / "yasui" / "yasui_tairyoku" / "a_yasui_tairyoku.csv", ["レースID(新)", "ワーク1"], files["tairyoku"])
    write_csv(ext / "yasui" / "yasui_rank" / "a_yasui_rank.csv", ["レースID(新)", "ワーク1"], files["rank"])
    d = w.load()
    names = ("先行", "展開", "ST指数", "安井_スピード", "安井_体力", "安井_ランク")
    assert set(d.info["indicators"]) == set(names)
    rid18 = d.df["rid16"].astype(str) + d.df["uma"].astype(int).map("{:02d}".format)
    master_dir = tmp_path / "master_check"
    master_dir.mkdir()
    base = tmp_path / "csv_files" / "全場_タイムM.csv"
    seen = {"rank": 0, "blank": 0}
    for ind in names:
        msg = R.process_ext(str(base), ind, str(master_dir), None, None, str(ext))
        assert msg.startswith("[OK]"), msg
        m = pd.read_csv(master_dir / f"master_全場_{ind}.csv.gz", encoding="cp932", dtype=str, keep_default_na=False)
        want = dict(zip(m["レースID(新)"], m["順位"]))
        got = {k: ("" if pd.isna(v) else str(int(v))) for k, v in zip(rid18, d.df[bias.rank_col(ind)])}
        # 全レース10頭以上なので master に全馬がいる。master にだけある馬 = 取消・除外（順位なし）
        assert set(got) <= set(want) and all(want[k] == "" for k in set(want) - set(got))
        diff = {k: (want[k], got[k]) for k in got if want[k] != got[k]}
        assert not diff, (ind, list(diff.items())[:5])
        seen["rank"] += sum(v != "" for v in got.values())
        seen["blank"] += sum(v == "" for v in got.values())
    assert seen["rank"] > 500 and seen["blank"] > 100                        # 順位のある馬も無い馬も確かめている
    assert d.info["indicators"]["安井_ランク"] < d.info["indicators"]["安井_体力"] <= 18
    # 取消・除外の馬は表に無い（順位の計算にも入れていない）
    assert len(d.df) == sum(len(w.started(r)) for r in races)


def test_missing_inputs_do_not_break_the_table_and_are_reported(tmp_path):
    """基本CSVだけ（レース印・気象・外部指数・騎手マトリクスなし）でも表と集計ができ、無いものは info に残る。"""
    races = [race(f"202603{i + 1:02d}", R=i + 1, heads=12) for i in range(3)]
    head, rows = base_rows(races)
    write_csv(tmp_path / "csv_files" / "全場_タイムM.csv", head, rows)
    paths = dict(csv_dir=tmp_path / "csv_files", marks_dir=tmp_path / "race_marks", ext_dir=tmp_path / "ext_indices",
                 matrix_path=tmp_path / "none.csv", master_dir=tmp_path / "master_csv")
    d = bias.load(**paths)
    missing = "／".join(d.info["missing"])
    for word in ("クッション値（race_marks/cushion*.csv）", "ゴール前含水率（race_marks/moisture*.csv）",
                 "平均風速（race_marks/avg_wind_speed*.csv）", "気温（race_marks/temperature*.csv）",
                 "24H降水量（race_marks/precipitation*.csv）", "外部指数（ext_indices/）: 先行・追走・持久・持続・瞬発・SAV・ST指数"):
        assert word in missing, word
    assert d.info["indicators"] == {} and not d.info["matrix"]["placed"] and d.info["notes"] == []
    an = bias.analyze(d, bias.Query(**Q, min_n=0, min_e=0))
    assert an.result["n_races"] == 3 and all(x["nodata"] for x in an.result["stride"] + an.result["yasui"])
    assert bias.search(d, bias.Query(**Q, temp_lo=10)).exact_days == [] and bias.search(d, bias.Query(**Q, cushion=9.5)).exact_days == []
    md = bias.to_markdown(an)
    assert "## StridePlus（順位1〜3位の馬）\nデータなし" in md and "## 安井式（順位1〜3位の馬）\nデータなし" in md
    # 読めないファイルは飛ばして、警告を info に残す（画面に出る）
    marks = tmp_path / "race_marks"
    marks.mkdir()
    (marks / "broken.zip").write_bytes(b"not a zip")
    (marks / "temperature.csv").write_text('"x",RX05261101,"0810.0"\n"x",XX,"0811.0"\n', encoding="utf-8")
    (marks / "cushion.csv").write_text('"x",RX05261101,"00 9.5"\n', encoding="utf-8")
    ext = tmp_path / "ext_indices" / "StridePlus"
    write_csv(ext / "senko_a.csv", None, [["0526110101", "50", "1"], ["0526110102", "40", "2"], ["bad", "1", "1"]])
    d = bias.load(**paths)
    assert d.origin == "built" and any("broken.zip" in n for n in d.info["notes"])
    assert any("temperature.csv" in n and "読めない行 1 件" in n for n in d.info["notes"])
    assert any("senko_a.csv" in n for n in d.info["notes"]) and "先行" in d.info["indicators"]
    missing = "／".join(d.info["missing"])
    assert "クッション値" not in missing and "気温" not in missing and "平均風速" in missing and "先行" not in missing
    assert d.races["temp"].tolist()[0] == 10.0 and d.races["cushion"].tolist()[0] == 9.5
    assert d.races["cushion"].notna().sum() == 1 and d.races["temp"].notna().sum() == 1


# ---------------------------------------------------------------------------
# キャッシュ
# ---------------------------------------------------------------------------
def test_cache_is_reused_until_a_source_file_changes(tmp_path):
    w = big_world(tmp_path, days=3)
    write_ext(w)
    logs = []
    d1 = w.load(log=logs.append)
    cache, meta = tmp_path / "master_csv" / bias.CACHE_FILE, tmp_path / "master_csv" / bias.CACHE_META
    assert d1.origin == "built" and cache.exists() and meta.exists()
    assert sorted(p.name for p in (tmp_path / "master_csv").iterdir()) == [bias.CACHE_FILE, bias.CACHE_META]   # 一時ファイルを残さない
    raw = cache.read_bytes()
    assert raw[4:8] == b"\x00\x00\x00\x00"                                   # gzip の見出しに時刻を入れない
    assert gzip.decompress(raw).decode("utf-8").splitlines()[0].split(",") == bias.all_columns()
    info = json.loads(meta.read_text(encoding="utf-8"))
    assert info["version"] == bias.VERSION and info["rows"] == len(d1.df) and info["signature"] == d1.signature
    # 2回目は読むだけ（同じ表・同じ info）
    d2 = w.load(log=logs.append)
    assert d2.origin == "cache" and d2.info == d1.info and any("を読みました" in m for m in logs)
    pd.testing.assert_frame_equal(d2.df, d1.df)
    assert d2.df["rid16"].astype(object).map(type).eq(str).all() and str(d2.df["n"].dtype) == "float64"
    assert all(str(d2.df[c].dtype) == "category" for c in bias.STR_COLS)
    # 作り直しても同じバイト列
    assert w.load(rebuild=True).origin == "built" and cache.read_bytes() == raw
    # 元のファイルが変わると作り直す: レース印・外部指数・騎手マトリクス・基本CSV
    temp = tmp_path / "race_marks" / "temperature.csv"
    temp.write_bytes(temp.read_bytes().replace(b'08', b'05', 1))
    import os
    os.utime(temp, ns=(1, 1))
    d3 = w.load()
    assert d3.origin == "built" and d3.signature != d1.signature and w.load().origin == "cache"
    for path in (tmp_path / "ext_indices" / "StridePlus" / "senko_2026.csv", tmp_path / "matrix.csv",
                 tmp_path / "csv_files" / "全場_タイムM.csv"):
        os.utime(path, ns=(5, 5))
        assert w.load().origin == "built" and w.load().origin == "cache", path
    (tmp_path / "race_marks" / "new" ).mkdir()
    (tmp_path / "race_marks" / "new" / "precipitation_x.csv").write_text('"x",RX05261101,"00 1.0"\n', encoding="utf-8")
    assert w.load().origin == "built"
    # 対象でない指数のファイル・レース印でないファイルでは作り直さない
    write_csv(tmp_path / "ext_indices" / "OMEGA" / "20260401_omega.csv", ["レースID(新)", "ワーク1"], [["202604010501010101", "5"]])
    (tmp_path / "race_marks" / "memo.txt").write_text("x", encoding="utf-8")
    assert w.load().origin == "cache"
    # 壊れたキャッシュは使わずに作り直す
    good = cache.read_bytes()
    for breaker in (lambda: cache.write_bytes(good[:200]), lambda: cache.write_bytes(b"not gzip"),
                    lambda: meta.write_text("{broken", encoding="utf-8"), lambda: meta.write_text("[]", encoding="utf-8"),
                    lambda: cache.write_bytes(gzip.compress(b"a,b\n1,2\n")),
                    lambda: cache.write_bytes(gzip.compress(b"\n".join(gzip.decompress(good).split(b"\n")[:-3]))),
                    lambda: meta.write_text(json.dumps({**json.loads(meta.read_text(encoding="utf-8")), "version": 0}), encoding="utf-8"),
                    lambda: cache.unlink()):
        breaker()
        got = w.load()
        assert got.origin == "built" and len(got.df) == len(d1.df) and w.load().origin == "cache"
    # 書けない場所でも表は返す
    blocker = tmp_path / "file"
    blocker.write_text("x")
    logs.clear()
    got = bias.load(**{**w.paths, "master_dir": blocker / "sub"}, log=logs.append)
    assert got.origin == "built" and any("書けません" in m for m in logs)
    assert w.load(save=False, rebuild=True).origin == "built"
    # 基本CSVが無い
    with pytest.raises(ValueError, match="基本CSV"):
        bias.load(csv_dir=tmp_path / "none", marks_dir=tmp_path / "none", ext_dir=tmp_path / "none", matrix_path=tmp_path / "none",
                  master_dir=tmp_path / "m2")


@pytest.fixture
def site(tmp_path, monkeypatch):
    """SHISU_BASE_DIR を一時フォルダに向けた場所（基本CSVなどはテストが置く）。"""
    for k in ("RACE_MARKS_DIR", "SHISU_EXT_DIR", "RESULT_INDICES_DIR"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("SHISU_BASE_DIR", str(tmp_path))
    monkeypatch.setenv("NOTES_PATH", str(tmp_path / "notes.json"))
    monkeypatch.setenv("SHISU_JOCKEY_MATRIX", str(tmp_path / "matrix.csv"))
    bias.STORE.reset()
    yield tmp_path
    bias.STORE.reset()


def test_store_checks_sources_at_most_once_a_minute(site, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(bias, "CLOCK", lambda: now[0])
    store = bias.STORE
    assert store.snapshot().state == "nobase" and store.thread is None          # 基本CSVが無い: その場で分かる（スレッドを作らない）
    w = big_world(site, days=2)
    assert store.snapshot().state == "nobase"                                    # 60 秒以内は確認しない
    snap = store.snapshot(refresh=True, wait=True)                               # 「データを読み直す」
    assert snap.state == "ready" and snap.data.origin == "built" and (store.builds, store.scans) == (1, 1)
    first = snap.data
    temp = site / "race_marks" / "temperature.csv"
    temp.write_bytes(temp.read_bytes() + b'"x",RX05269901,"0810.0"\r\n')
    now[0] += 59
    assert store.snapshot(wait=True).data is first and (store.builds, store.scans) == (1, 1)     # 前の確認から 60 秒以内
    now[0] += 2
    snap = store.snapshot(wait=True)
    assert snap.state == "ready" and snap.data is not first and (store.builds, store.scans) == (2, 2)
    second = snap.data
    now[0] += 30
    assert store.snapshot(refresh=True, wait=True).data is second and (store.builds, store.scans) == (2, 3)   # 変わっていなければ読み直さない
    # プロセスを立ち上げ直しても、キャッシュのファイルから読むだけ
    fresh = bias.Store()
    snap = fresh.snapshot(wait=True)
    assert snap.state == "ready" and snap.data.origin == "cache" and len(snap.data.df) == len(second.df)
    # 待たない要求は、用意できるまで preparing
    slow = bias.Store()
    import threading
    gate = threading.Event()
    real = bias.scan_sources
    monkeypatch.setattr(bias, "scan_sources", lambda *a, **k: (gate.wait(10), real(*a, **k))[1])
    assert slow.snapshot().state == "preparing" and slow.snapshot().state == "preparing"
    gate.set()
    assert slow.snapshot(wait=True).state == "ready"
    monkeypatch.setattr(bias, "scan_sources", real)
    # 元のファイルが変わって作り直している間は、前の表で答える（busy）
    import time
    temp.write_bytes(temp.read_bytes() + b'"x",RX05269902,"0811.0"\r\n')
    gate2, real_load = threading.Event(), bias.load
    monkeypatch.setattr(bias, "load", lambda *a, **k: (gate2.wait(10), real_load(*a, **k))[1])
    assert store.snapshot(refresh=True).data is second
    for _ in range(500):
        if store.loading:
            break
        time.sleep(0.01)
    snap = store.snapshot()
    assert snap.state == "ready" and snap.data is second and snap.busy
    gate2.set()
    snap = store.snapshot(wait=True)
    assert snap.state == "ready" and snap.data is not second and not snap.busy and store.builds == 3
    monkeypatch.setattr(bias, "load", real_load)
    # 置き場所（環境変数）が変わったら前の表は使わない
    monkeypatch.setenv("SHISU_BASE_DIR", str(site / "elsewhere"))
    assert store.snapshot().state == "nobase" and store.data is None
    monkeypatch.setenv("SHISU_BASE_DIR", str(site))
    # 構築の失敗は理由を返す（例外にしない）。直して読み直せば戻る
    base = site / "csv_files" / "全場_タイムM.csv"
    good = base.read_bytes()
    base.write_text("a,b\n1,2\n", encoding="cp932")
    snap = store.snapshot(refresh=True, wait=True)
    assert snap.state == "error" and "レースID(新)" in snap.error
    base.write_bytes(good)
    assert store.snapshot(wait=True).state == "error"                           # 60 秒以内は確認しない
    assert store.snapshot(refresh=True, wait=True).state == "ready"
    assert w.races and store.snapshot().error == ""
    # 前の表があるときの失敗は、前の表のまま理由を残す
    base.write_text("a,b\n1,2\n", encoding="cp932")
    snap = store.snapshot(refresh=True, wait=True)
    assert snap.state == "ready" and "レースID(新)" in snap.error


# ---------------------------------------------------------------------------
# 画面（/bias・/bias.md）
# ---------------------------------------------------------------------------
@pytest.fixture
def client(site, monkeypatch):
    import app as am
    monkeypatch.setattr(am, "DB_PATH", str(site / "racing.db"))
    return am.app.test_client()


def page(client, url, status=200):
    r = client.get(url)
    assert r.status_code == status, (url, r.status_code, r.get_data(as_text=True)[:300])
    return r.get_data(as_text=True)


def ready(client):
    """最初の表示は「準備中」。構築が終わってから開き直す。"""
    text = page(client, "/bias")
    assert "準備中（自動で再読込）" in text and '<meta http-equiv="refresh" content="2">' in text
    assert bias.STORE.snapshot(wait=True).state == "ready"


SEARCH = "/bias?place=東京&sd=芝&going=良&going=稍&going=重&going=不"


def test_page_without_data_and_the_nav_link(client, site):
    text = page(client, "/bias")
    assert "基本CSV（csv_files/全場_タイムM.csv）がありません" in text and "データを読み直す" in text
    assert "検索条件" not in text and "準備中" not in text
    assert page(client, "/bias.md", 404).strip() == "基本CSV（csv_files/全場_タイムM.csv）がありません"
    # ナビのリンクが全ページにある
    for url in ("/", "/entries", "/ingest", "/bias"):
        r = client.get(url, follow_redirects=True)
        assert r.status_code == 200 and '<a href="/bias">馬場バイアス</a>' in r.get_data(as_text=True), url
    assert not (site / "master_csv").exists()                                    # 見るだけでは何も作らない


def test_page_search_reaggregate_and_markdown(client, site):
    w = big_world(site)
    write_ext(w)
    ready(client)
    # 必須が足りなければフォームだけ
    text = page(client, "/bias")
    assert "検索条件（今日の馬場に似た過去の開催日を探す）" in text and "該当した過去開催日一覧" not in text
    assert "場所・芝ダ・馬場状態を選んで「検索」を押してください" in text and "場所・芝ダ・馬場状態（1つ以上）を選んでください" not in text
    assert "騎手マトリクス: " in text and "安井_スタミナ <span class=\"v-none\">データなし</span>" in text and "先行 160R" in text
    text = page(client, "/bias?place=東京&sd=芝")
    assert "場所・芝ダ・馬場状態（1つ以上）を選んでください" in text and "該当した過去開催日一覧" not in text
    assert '<option value="東京" selected>' in text and page(client, "/bias.md?place=東京&sd=芝", 400).startswith("場所・芝ダ")
    # 検索結果
    data = bias.STORE.snapshot().data
    q = bias.Query(place="東京", surface="芝", goings=bias.GOINGS)
    an = bias.analyze(data, q)
    text = page(client, SEARCH)
    assert f"該当した過去開催日一覧（完全一致 {len(an.res.days)} 日）" in text and len(an.res.days) == 10
    assert text.count('<input type="checkbox" name="d" value="') == 10 == text.count('name="d" value="2026') == text.count(" checked></td>")
    assert text.count('<option value="1.0" selected>1.0（前日/重視）</option>') == 10 and "条件緩和候補" not in text
    r = an.result
    assert f"集計結果（{r['n_days']} 日・{r['n_races']} R・{r['n_horses']} 頭／条件一致レースのみ）" in text
    for head in ("1. 脚質・枠", "2. StridePlus", "3. 安井式", "4. 騎手", "5. 血統", "6. 掛け合わせ", "Markdownをコピー", ".md ダウンロード"):
        assert head in text, head
    assert f"データあり {r['stride'][0]['cover'][0]} R / 全 {r['n_races']} R" in text
    assert "類似度 = 100 × 該当R数/全R数" in text and "E = Σ(重み × 普段の好走率)" in text
    # Markdown: textarea の中身 = /bias.md の中身 = 集計の Markdown
    md = html.unescape(re.search(r'<textarea id="mdtext"[^>]*>(.*?)</textarea>', text, re.S).group(1))
    assert md == bias.to_markdown(an) and md.startswith("# 馬場バイアス調査: 東京 芝（良・稍重・重・不良）")
    href = html.unescape(re.search(r'<a href="(/bias\.md\?[^"]+)">\.md ダウンロード</a>', text).group(1))
    resp = client.get(href)
    assert resp.status_code == 200 and resp.get_data(as_text=True) == md
    assert resp.headers["Content-Type"] == "text/markdown; charset=utf-8"
    assert resp.headers["Content-Disposition"] == 'attachment; filename="bias_05_turf.md"'
    assert client.get(SEARCH.replace("/bias?", "/bias.md?")).get_data(as_text=True) == md
    # 再集計: 採用日・重み・集計対象を引数で（サーバに覚えない）
    days = sorted(x.date for x in an.res.days)
    url = SEARCH + f"&picked=1&d={days[0]}&d={days[2]}&w_{days[0]}=0.5&w_{days[1]}=0.5&mode=all&sort=date"
    text = page(client, url)
    an2 = bias.analyze(data, q, picked=[days[0], days[2]], weights={days[0]: 0.5, days[1]: 0.5}, mode="all", sort="date")
    assert an2.result["n_days"] == 2 and f"集計結果（2 日・{an2.result['n_races']} R・{an2.result['n_horses']} 頭／採用日の全レース）" in text
    assert text.count(" checked></td>") == 2 and text.count('<option value="0.5" selected>') == 2
    assert f'name="d" value="{days[0]}" checked>' in text and f'name="d" value="{days[1]}" >' in text
    assert '<input type="radio" name="mode" value="all" checked>' in text and '<option value="date" selected>' in text
    assert re.findall(r'name="d" value="(\d{8})"', text) == sorted(days, reverse=True)           # 日付の新しい順
    md2 = html.unescape(re.search(r'<textarea id="mdtext"[^>]*>(.*?)</textarea>', text, re.S).group(1))
    assert md2 == bias.to_markdown(an2) and "採用日の全レースを集計" in md2 and "| 0.5 |" in md2
    href = html.unescape(re.search(r'<a href="(/bias\.md\?[^"]+)">\.md ダウンロード</a>', text).group(1))
    assert client.get(href).get_data(as_text=True) == md2
    # 再集計のフォームは検索条件を hidden で持つ
    for k, v in (("place", "東京"), ("sd", "芝"), ("going", "良"), ("going", "不"), ("picked", "1")):
        assert f'<input type="hidden" name="{k}" value="{v}">' in text, (k, v)
    # 採用日なし
    text = page(client, SEARCH + "&picked=1")
    assert "採用した開催日がありません" in text and "集計結果（" not in text and text.count(" checked></td>") == 0
    # 条件に合う日が無い
    text = page(client, SEARCH + "&cushion=3&temp_lo=-30")
    assert "条件に合う開催日がありません" in text
    # 条件緩和候補（グレーの行・未チェック・重み 0.5・ズレの説明）
    cand = bias.search(data, bias.Query(place="東京", surface="芝", goings=bias.GOINGS, cushion=9.2, cushion_tol=0.1))
    assert cand.relax_tried and cand.relaxed_days and len(cand.exact_days) <= 2
    text = page(client, SEARCH + "&cushion=9.2&cushion_tol=0.1")
    assert text.count('<tr class="relaxed">') == len(cand.relaxed_days) and "条件緩和候補: クッション値 " in text
    assert f"・条件緩和候補 {len(cand.relaxed_days)} 日）" in text
    assert text.count(" checked></td>") == len(cand.exact_days)
    # データを読み直す: refresh を外した同じ URL に戻す
    resp = client.get(SEARCH + "&refresh=1")
    assert resp.status_code == 302 and "refresh" not in resp.headers["Location"] and "place=" in resp.headers["Location"]
    assert bias.STORE.snapshot(wait=True).state == "ready"
    assert "refresh=1" in page(client, SEARCH)


def test_page_escapes_names_and_survives_bad_arguments(client, site):
    races = [race(f"202603{i + 1:02d}", R=i + 1, heads=14, kaisai="<b>1東</b>", cushion=9.5, temp=10.0, wind=3.0, precip=0.0)
             for i in range(6)]
    write_world(site, races)
    ready(client)
    text = page(client, SEARCH + "&min_n=0&min_e=0")
    assert "集計結果（6 日" in text
    for raw in ("<script>alert(1)</script>", "<i>低</i>", "<b>1東</b>"):
        assert raw not in text, raw
    for esc in ("&lt;script&gt;alert(1)&lt;/script&gt;系", "&lt;i&gt;低&lt;/i&gt;", "&lt;b&gt;1東&lt;/b&gt;"):
        assert esc in text, esc
    md = client.get(SEARCH.replace("/bias?", "/bias.md?") + "&min_n=0&min_e=0").get_data(as_text=True)
    assert "<script>alert(1)</script>系" in md                                   # Markdown はそのままの文字（添付ファイル）
    # 全角の数字・カンマは読む
    text = page(client, SEARCH + "&day=１&cushion=９．５&min_n=１，０００")
    assert 'name="day" value="1"' in text and 'name="cushion" value="9.5"' in text and 'name="min_n" value="1000"' in text
    # 読めない値は無視して警告。範囲の外は端に寄せる。500 にしない
    bad = ("&day=abc&day_tol=999999&cushion=1e999&cushion_tol=-5&moist=nan&moist_tol=1e9&temp_lo=--3&temp_hi=inf&wind_lo=x"
           "&wind_hi=1e400&min_n=-5&min_e=1e30&top_n=100000&precip=99&precip=x&going=zzz&fence=Z&wind_dir=上&band=x&tier=y"
           "&sort=zzz&mode=zzz&picked=1&d=%27%20OR%201&d=20269999&d=<script>&w_20260301=nan&w_20260302=7&w_x=1&shinba=2")
    text = page(client, SEARCH + bad)
    assert "開催日目 を数として読めません" in text and "気温の最高 を数として読めません" in text
    assert "開催日目の幅 は 0〜10 の範囲です" in text and "掛け合わせの表示件数 は 1〜50 の範囲です" in text
    assert 'name="day_tol" value="10"' in text and 'name="top_n" value="50"' in text and 'name="min_n" value="0"' in text
    assert "<script>" not in text.replace("<script>\ndocument.getElementById", "")
    for url in ("/bias?place=<script>alert(1)</script>&sd=芝&going=良", "/bias?place=東京&sd=<b>&going=良",
                "/bias?" + "&".join(f"d={20260101 + i}" for i in range(3000)) + "&picked=1&place=東京&sd=芝&going=良",
                "/bias?place=東京&sd=ダート&going=不良&going=稍重&wind_hi=2.5&wind_dir=向風&fence=A&cushion=9",
                "/bias?place=東京&sd=芝&going=良&temp_lo=20&temp_hi=-20&wind_lo=60&wind_hi=0&day=20&moist=100&precip=5",
                "/bias?refresh=2&place=東京", "/bias?going=良", "/bias?place=%00&sd=%ff&going=%e3",
                SEARCH + "&_scheme=ftp&_external=1&_anchor=x&_method=POST&endpoint=index&zzz=1"):
        r = client.get(url)
        assert r.status_code == 200, (url[:60], r.status_code)
        assert "<script>alert(1)</script>" not in r.get_data(as_text=True)
    text = page(client, "/bias?place=東京&sd=ダート&going=不良&going=稍重&wind_hi=2.5&wind_dir=向風&fence=A&cushion=9")
    assert "仮柵は芝だけの条件なので無視しました" in text and "風向きの条件は無視しました" in text
    assert '<option value="ダ" selected>' in text and 'name="going" value="不" checked' in text
    assert "場所は JRA の10場から選んでください" in page(client, "/bias?place=大井&sd=芝&going=良")
    # リンクに引き継ぐのは、この画面の引数だけ（url_for の予約引数・知らない引数は通さない）
    loc = client.get(SEARCH + "&refresh=1&_scheme=ftp&_external=1&_anchor=x&zzz=1&day=4&w_20260301=0.5").headers["Location"]
    assert loc.startswith("/bias?") and "day=4" in loc and "w_20260301=0.5" in loc
    assert not any(x in loc for x in ("_scheme", "_external", "_anchor", "zzz", "refresh", "ftp", "#"))
    bias.STORE.snapshot(wait=True)
    for url in ("/bias.md?place=東京&sd=芝&going=良&day=abc&top_n=-1&d=x&picked=1", "/bias.md?place=x", "/bias.md"):
        assert client.get(url).status_code in (200, 400), url


def test_page_reports_a_build_failure_and_markdown_while_preparing(client, site, monkeypatch):
    write_csv(site / "csv_files" / "全場_タイムM.csv", ["a", "b"], [["1", "2"]])
    assert "準備中" in page(client, "/bias")
    bias.STORE.snapshot(wait=True)
    text = page(client, "/bias")
    assert "馬場バイアスの表を用意できませんでした" in text and "レースID(新)" in text and "データを読み直す" in text
    assert "用意できませんでした" in page(client, "/bias.md", 404)
    # 準備中の /bias.md は 503
    write_world(site, [race("20260301")])
    import threading
    gate = threading.Event()
    real = bias.scan_sources
    monkeypatch.setattr(bias, "scan_sources", lambda *a, **k: (gate.wait(10), real(*a, **k))[1])
    assert client.get("/bias?refresh=1").status_code == 302
    assert "準備中" in page(client, "/bias.md?place=東京&sd=芝&going=良", 503) and "準備中" in page(client, "/bias")
    gate.set()
    assert bias.STORE.snapshot(wait=True).state == "ready"
    assert page(client, "/bias.md?place=東京&sd=芝&going=良").startswith("# 馬場バイアス調査: 東京 芝（良）")


# ---------------------------------------------------------------------------
# 好走の定義（バイアス好走）と普段の好走率（2026-12-03〜）
# ---------------------------------------------------------------------------
def test_bias_hit_boundaries_by_popularity():
    """1人気は2着内・2人気は3着内・3人気以下は 5着内かつ 着順≦人気（3人気は3着内・4人気は4着内・5人気以下は5着内）。"""
    fin, pop, want = [], [], []
    for p in range(1, 9):
        for f in range(1, 8):
            fin.append(f)
            pop.append(p)
            want.append(1.0 if (p == 1 and f <= 2) or (p == 2 and f <= 3) or (p >= 3 and f <= min(5, p)) else 0.0)
    got = bias.bias_hits(fin, pop, [float("nan")] * len(fin), list(range(len(fin))))
    assert got.tolist() == want
    # 境目を並べて（1人気1〜3着・2人気1〜4着・3人気1〜4着・4人気1〜5着・5人気以上1〜6着）
    table = {(1, 1): 1, (1, 2): 1, (1, 3): 0, (2, 1): 1, (2, 3): 1, (2, 4): 0, (3, 1): 1, (3, 3): 1, (3, 4): 0,
             (4, 4): 1, (4, 5): 0, (5, 5): 1, (5, 6): 0, (12, 5): 1, (12, 6): 0}
    keys = list(table)
    got = bias.bias_hits([f for _p, f in keys], [p for p, _f in keys], [float("nan")] * len(keys), list(range(len(keys))))
    assert dict(zip(keys, got.tolist())) == {k: float(v) for k, v in table.items()}
    # 人気なし（NaN・0）は対象外（NaN）。人気があって着順なし（失格・中止）は対象で好走でない
    nan = float("nan")
    got = bias.bias_hits([1, 1, nan, nan], [nan, 0, 3, nan], [nan] * 4, [0, 1, 2, 3])
    assert pd.isna(got[0]) and pd.isna(got[1]) and got[2] == 0.0 and pd.isna(got[3])


# 12頭立て（k = 4: 前 = 4角1〜4番手・後 = 9〜12番手）。行 = (着順, 4角, 人気)
REAR_CASES = {
    # ① 「後」から3〜5着が1頭だけ（3着・6人気）→ 除外
    "single": ([(1, 1, 1), (2, 2, 2), (3, 10, 6), (4, 3, 5), (5, 4, 7), (6, 5, 3), (7, 6, 4), (8, 7, 8), (9, 8, 9), (10, 9, 10),
                (11, 11, 11), (12, 12, 12)], [1, 1, 0, 1, 1, 0, 0, 0, 0, 0, 0, 0], False),
    # ② 「後」から3〜5着が2頭でも、1〜2着に「後」の馬がいない → 2頭とも除外
    "two_no_top2": ([(1, 1, 1), (2, 2, 2), (3, 10, 6), (4, 11, 5), (5, 3, 7), (6, 4, 3), (7, 5, 4), (8, 6, 8), (9, 7, 9), (10, 8, 10),
                     (11, 9, 11), (12, 12, 12)], [1, 1, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0], False),
    # ③ 「後」から2着（4人気）＋ 3着（6人気）→ 成立。3着の馬も好走
    "top2_and_3rd": ([(1, 1, 1), (2, 10, 4), (3, 11, 6), (4, 2, 5), (5, 3, 7), (6, 4, 2), (7, 5, 3), (8, 6, 8), (9, 7, 9),
                      (10, 8, 10), (11, 9, 11), (12, 12, 12)], [1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0], True),
    # ④ 「後」の馬が1〜2着を独占（＋4着にも1頭）→ 成立。4着（6人気）の馬も好走
    "one_two": ([(1, 10, 5), (2, 11, 3), (3, 1, 1), (4, 12, 6), (5, 2, 2), (6, 3, 4), (7, 4, 7), (8, 5, 8), (9, 6, 9), (10, 7, 10),
                 (11, 8, 11), (12, 9, 12)], [1, 1, 0, 1, 0, 0, 0, 0, 0, 0, 0, 0], True),
}


def rear_race(rows, n=None):
    """rows = [(着順, 4角, 人気)]。1レース。戻り値: bias_hits の結果（行の順）。n を省くと行の数が頭数。"""
    nan = float("nan")
    fin = [f if f is not None else nan for f, _c, _p in rows]
    c4 = [c if c is not None else nan for _f, c, _p in rows]
    pop = [p if p is not None else nan for _f, _c, p in rows]
    return bias.bias_hits(fin, pop, c4, [0] * len(rows), None if n is None else [n] * len(rows)).tolist()


@pytest.mark.parametrize("case", sorted(REAR_CASES))
def test_rear_late_charges_count_only_in_races_with_a_closing_bias(case):
    """3人気以下・3〜5着・4角「後」（頭数別の1/3）の馬は、そのレースが差しバイアス成立（「後」から1〜5着が2頭以上 かつ
    1〜2着が1頭以上）のときだけ好走。① 3〜5着に1頭だけ・② 3〜5着に2頭でも1〜2着が0頭 → 除外、③ 2着以内1頭＋3〜5着1頭・
    ④ 1〜2着の独占 → 成立。"""
    rows, want, established = REAR_CASES[case]
    assert rear_race(rows) == want
    flag, target = bias.sashi_flags([f for f, _c, _p in rows], [c for _f, c, _p in rows], [12] * 12, [0] * 12)
    assert flag.tolist() == [established] * 12 and target.all()


def test_rear_rule_never_drops_the_top_two_favorites_unknown_corners_or_small_fields():
    """除外しないもの: 1〜2着・1〜2番人気・4角の分からない馬・5頭以下のレース。境目: 18頭は 4角13番手から「後」（12番手は中）。"""
    nan = None
    # 「後」から2着（成立していない: 5着内は その1頭だけ）→ 2着は残る。「後」の2番人気3着も残る
    assert rear_race([(1, 1, 1), (2, 12, 7), (3, 2, 3), (4, 3, 4), (5, 4, 5), (6, 5, 6), (7, 6, 8), (8, 7, 9), (9, 8, 10),
                      (10, 9, 11), (11, 10, 12), (12, 11, 2)]) == [1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0]
    assert rear_race([(1, 1, 1), (2, 2, 3), (3, 12, 2), (4, 3, 4), (5, 4, 5), (6, 5, 6), (7, 6, 7), (8, 7, 8), (9, 8, 9),
                      (10, 9, 10), (11, 10, 11), (12, 11, 12)])[:5] == [1, 1, 1, 1, 1]
    # 4角が分からない馬（3着・6人気）は除外しない
    assert rear_race([(1, 1, 1), (2, 2, 2), (3, nan, 6), (4, 3, 5), (5, 4, 7), (6, 5, 3), (7, 6, 4), (8, 7, 8), (9, 8, 9),
                      (10, 9, 10), (11, 10, 11), (12, 11, 12)])[:5] == [1, 1, 1, 1, 1]
    # 5頭以下は前・中・後の対象外（最後方から3着でも残る）。6頭は k = 3（後 = 4〜6番手・中なし）
    assert rear_race([(1, 1, 1), (2, 2, 2), (3, 5, 4), (4, 3, 3), (5, 4, 5)]) == [1, 1, 1, 0, 1]
    assert rear_race([(1, 1, 1), (2, 2, 2), (3, 6, 4), (4, 3, 3), (5, 4, 5), (6, 5, 6)]) == [1, 1, 0, 0, 0, 0]
    # 18頭: 4角12番手は中（残る）・13番手は後（単独なので除く）
    for c4, want in ((12, 1), (13, 0)):
        others = zip(range(4, 19), [c for c in range(3, 19) if c != c4], [p for p in range(3, 19) if p != 6])
        rows = [(1, 1, 1), (2, 2, 2), (3, c4, 6)] + list(others)
        assert len(rows) == 18 and sorted(c for _f, c, _p in rows) == list(range(1, 19))
        assert rear_race(rows)[2] == want, c4
    # 人気の分からない「後」の馬も、成立の数には入る（その馬自身は対象外）
    got = rear_race([(1, 1, 1), (2, 11, nan), (3, 12, 5), (4, 2, 4), (5, 3, 6), (6, 4, 2), (7, 5, 3), (8, 6, 7), (9, 7, 8),
                     (10, 8, 9), (11, 9, 10), (12, 10, 11)])
    assert got[0] == 1 and pd.isna(got[1]) and got[2] == 1
    # 4角の番手が頭数より後ろ（データの食い違い）は対象外
    assert bias.pos3_codes([13, 12, 9, 4, 5, float("nan"), 0], [12] * 7).tolist() == [-1, 2, 2, 0, 1, -1, -1]


def test_position_thirds_by_field_size():
    """4角の位置（前・中・後）の頭数別の1/3: 18頭 6・17頭 5・15頭 5・14頭 4・11頭 4・10頭 3・6頭 3（中なし）・5頭以下は対象外。"""
    for n, k in ((18, 6), (17, 5), (16, 5), (15, 5), (14, 4), (13, 4), (12, 4), (11, 4), (10, 3), (9, 3), (8, 3), (7, 3), (6, 3)):
        got = bias.pos3_codes(list(range(1, n + 1)), [n] * n).tolist()
        assert got == [0] * k + [1] * (n - 2 * k) + [2] * k, n
        assert bias.front_limit(n) == k
    for n in (1, 2, 3, 4, 5, 19, 20):
        assert bias.pos3_codes(list(range(1, n + 1)), [n] * n).tolist() == [-1] * n and bias.front_limit(n) is None
    # 依頼の表の境目そのもの
    rows = {18: (6, 7, 12, 13), 17: (5, 6, 12, 13), 15: (5, 6, 10, 11), 14: (4, 5, 10, 11), 11: (4, 5, 7, 8), 10: (3, 4, 7, 8)}
    for n, (f_hi, m_lo, m_hi, b_lo) in rows.items():
        assert bias.pos3_codes([f_hi, m_lo, m_hi, b_lo, n], [n] * 5).tolist() == [0, 1, 1, 2, 2], n
    assert bias.pos3_codes([3, 4], [6, 6]).tolist() == [0, 2]


def test_closing_bias_races_are_counted_on_the_page_and_markdown(tmp_path):
    """差しバイアス発生レース: 集計したレースのうち 4角の位置が決まるレース（対象）と、そのうち成立したレースの数。
    ③・④ は成立・①・② は不成立・5頭立てと 4角なしのレースは対象外 → 成立 2 R / 対象 4 R（50.0%）。"""
    def hs(rows):
        return [horse(u, f, c4="" if c is None else c, pop=p, waku=min(8, u)) for u, (f, c, p) in enumerate(rows, 1)]
    specs = [dict(heads=12, horses=hs(REAR_CASES[k][0])) for k in ("single", "two_no_top2", "top2_and_3rd", "one_two")]
    specs.append(dict(heads=5, horses=hs([(1, 1, 1), (2, 2, 2), (3, 5, 4), (4, 3, 3), (5, 4, 5)])))
    specs.append(dict(heads=12, horses=hs([(f, None, f) for f in range(1, 13)])))
    d = day_of(tmp_path, specs).load()
    an = bias.analyze(d, bias.Query(**Q, min_n=0, min_e=0))
    assert an.result["n_races"] == 6 and an.result["sashi"] == {"n": 2, "of": 4, "ratio": 0.5}
    md = bias.to_markdown(an)
    assert "- 差しバイアス発生レース：成立 2 R / 対象 4 R（50.0%）" in md
    # 好走の定義に依らない
    assert bias.analyze(d, bias.Query(**Q, min_n=0, min_e=0, hit_mode="top3")).result["sashi"]["n"] == 2
    # 対象が無ければ割合は出さない
    only = bias.analyze(d, bias.Query(**Q, min_n=0, min_e=0), picked=["20260305", "20260306"]).result
    assert only["sashi"] == {"n": 0, "of": 0, "ratio": None}
    assert "差しバイアス発生レース：成立 0 R / 対象 0 R\n" in bias.to_markdown(
        bias.analyze(d, bias.Query(**Q, min_n=0, min_e=0), picked=["20260305", "20260306"]))


def test_a_version_3_cache_with_the_old_dirt_bands_is_discarded_and_rebuilt(tmp_path):
    """版 3 のキャッシュ（ダートの短距離が 1300m まで = 1400m が「マイル」の表）は読み捨てて、今の区切りで作り直す。"""
    specs = [dict(surface="ダ", dist=d) for d in (1200, 1300, 1400, 1500, 1600, 1700)] + [dict(dist=1400), dict(dist=1600)]
    w = day_of(tmp_path, specs)
    d1 = w.load()
    want = ["短距離", "短距離", "短距離", "マイル", "マイル", "中距離", "短距離", "マイル"]
    assert d1.origin == "built" and d1.races.sort_values("date")["band"].tolist() == want
    cache, meta_path = tmp_path / "master_csv" / bias.CACHE_FILE, tmp_path / "master_csv" / bias.CACHE_META
    assert w.load().origin == "cache"
    # 前の版が書いたキャッシュに作り替える: 版 3・ダート 1301〜1400m の band が「マイル」（印は今の元ファイルのまま）
    frame = pd.read_csv(io.BytesIO(gzip.decompress(cache.read_bytes())), dtype=str, keep_default_na=False, encoding="utf-8")
    stale = (frame["surface"] == "ダ") & (frame["dist"].astype(float) == 1400)
    assert stale.sum() > 0 and set(frame.loc[stale, "band"]) == {"短距離"}
    frame.loc[stale, "band"] = "マイル"
    cache.write_bytes(gzip.compress(frame.to_csv(index=False).encode("utf-8"), mtime=0))
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    for version, origin in ((bias.VERSION, "cache"), (3, "built")):
        meta["version"] = version
        meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        got = w.load()
        assert got.origin == origin, version
        bands = got.races.sort_values("date")["band"].tolist()
        if version == 3:                                      # 版 3 は使わない → 元から作り直して、1400m は「短距離」
            assert bands == want and len(got.df) == len(d1.df)
        else:                                                 # 版が今と同じなら中身を信じて読む（＝ 版を上げないと古い帯のまま残る）
            assert bands == ["短距離", "短距離", "マイル", "マイル", "マイル", "中距離", "短距離", "マイル"]
    assert json.loads(meta_path.read_text(encoding="utf-8"))["version"] == bias.VERSION == 4
    again = w.load()
    assert again.origin == "cache" and again.races.sort_values("date")["band"].tolist() == want
    q = bias.Query(place="東京", surface="ダ", goings=("良",))
    assert [int(x[-2:]) for x in matched_days(again, bias.Query(place="東京", surface="ダ", goings=("良",), band="短距離"))] == [1, 2, 3]
    assert [int(x[-2:]) for x in matched_days(again, bias.Query(place="東京", surface="ダ", goings=("良",), band="マイル"))] == [4, 5]
    assert len(matched_days(again, q)) == 6


def test_bias_hits_through_the_table_and_cache_version(tmp_path):
    """基本CSVの 着順・人気 から fin・pop を作り、Prepared がレースごとに好走を決める。キャッシュの版は 4（前の版は作り直す）。"""
    hs = [horse(1, 1, c4=1, pop="１"), horse(2, 2, c4=2, pop=2), horse(3, 3, c4=7, pop=3), horse(4, 4, c4=3, pop=4),
          horse(5, "止", c4=5, pop=5), horse(6, 6, c4=6, pop=""), horse(7, "3(降)", c4=4, pop="abc"), horse(8, "消", pop=8),
          horse(9, 5, c4=8, pop=0)]
    w = write_world(tmp_path, [race("20260301", heads=9, horses=hs)])
    d = w.load()
    assert d.df["uma"].tolist() == [1, 2, 3, 4, 5, 6, 7, 9]
    fin = [None if v != v else int(v) for v in d.df["fin"]]
    pop = [None if v != v else int(v) for v in d.df["pop"]]
    assert fin == [1, 2, 3, 4, None, 6, 3, 5] and pop == [1, 2, 3, 4, 5, None, None, None]
    assert d.valid["bias"].tolist() == [True] * 5 + [False] * 3 and d.y["top3"].tolist() == [1, 1, 1, 0, 0, 0, 1, 0]
    # 出走8頭（k = 3: 後 = 4角6〜8番手）。3番人気・3着・4角7番手: 「後」から5着内は その馬と 9番（5着・4角8番手）の2頭だが、
    # 1〜2着に「後」の馬がいない → 差しバイアス不成立 → 除外
    assert d.y["bias"].tolist()[:5] == [1, 1, 0, 1, 0] and d.info["pop"] == 5
    meta = json.loads((tmp_path / "master_csv" / bias.CACHE_META).read_text(encoding="utf-8"))
    assert bias.VERSION == 4 and meta["version"] == 4
    assert w.load().origin == "cache"
    meta_path = tmp_path / "master_csv" / bias.CACHE_META
    for old in (1, 2, 3):                                     # 前の版（脚質・ペースの無い表／ダートの短距離が 1300m までの表）は使わない
        meta["version"] = old
        meta_path.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        assert w.load().origin == "built"
        assert json.loads(meta_path.read_text(encoding="utf-8"))["version"] == 4 and w.load().origin == "cache"   # 今の版で書き直す
    # 人気の列が無い基本CSV: 注意を出し、バイアス好走の対象は0頭
    head, rows = base_rows(w.races)
    i = head.index("人気")
    write_csv(tmp_path / "b" / "csv_files" / "全場_タイムM.csv", head[:i] + head[i + 1:], [r[:i] + r[i + 1:] for r in rows])
    d2 = bias.load(csv_dir=tmp_path / "b" / "csv_files", marks_dir=tmp_path / "x", ext_dir=tmp_path / "x",
                   matrix_path=tmp_path / "x.csv", master_dir=tmp_path / "b" / "master_csv")
    assert any("人気 の列がありません" in n for n in d2.info["notes"]) and d2.info["pop"] == 0 and not d2.valid["bias"].any()


def scripted_world(root, specs, ext=True):
    """手で決めたレース。spec = dict(date, going, heads, placed（1〜3着の馬番の並び）, sen（先行の1〜3位）, shun（瞬発の1〜3位）)。
    着順 = placed の順のあと残りの馬番順・4角 = 馬番・人気 = 馬番。指数の順位は 1〜3位の馬に 1・2・3、残りは 4位〜。"""
    races, files = [], {"先行": [], "瞬発": []}
    for i, sp in enumerate(specs):
        n = sp.get("heads", 12)
        order = list(sp["placed"]) + [u for u in range(1, n + 1) if u not in sp["placed"]]
        hs = [horse(u, order.index(u) + 1, c4=u, waku=min(8, (u - 1) * 8 // n + 1), pop=u) for u in range(1, n + 1)]
        r = race(sp["date"], R=1 + i % 12, kai=1, day=1, going=sp.get("going", "良"), heads=n, horses=hs)
        races.append(r)
        for ind, key in (("先行", "sen"), ("瞬発", "shun")):
            top = list(sp.get(key, ()))
            rest = [u for u in range(1, n + 1) if u not in top]
            for rank, u in enumerate(top + rest, 1):
                rid = f"{r['rid16']}{u:02d}"
                files[ind].append([ext_indices.old_id_from_new(rid), str(100 - rank), str(rank)])
    w = write_world(root, races)
    if ext:
        write_csv(w.root / "ext_indices" / "StridePlus" / "senko_x.csv", None, files["先行"])
        write_csv(w.root / "ext_indices" / "StridePlus" / "shunpatsu_x.csv", None, files["瞬発"])
    return w


def day_list(k, start=0):
    """2026-01-01 から1日ずつ k 日（同じ日に2レースを置かない。レース印は場所・回・日・R で引くので R も変える）。"""
    import datetime
    d0 = datetime.date(2026, 1, 1)
    return [(d0 + datetime.timedelta(days=start + i)).strftime("%Y%m%d") for i in range(k)]


def stride_row(result, name):
    return next(x for x in result["stride"] if x["label"] == name)


def test_strong_index_is_normal_against_its_own_usual_rate(tmp_path):
    """もともと好走しやすい指数（全期間で1〜3位の半分が3着内）は、全期間と同じ傾向の開催日を集めても O/E は 1.00（平常）。
    ランダムの基準（3/頭数 = 0.25）なら O/E 2.0 の「有利」に見えていた。"""
    days = day_list(40)
    specs = [dict(date=dt, placed=(1, 2, 6) if i % 2 == 0 else (1, 6, 7), sen=(1, 2, 3), shun=(1, 4, 5)) for i, dt in enumerate(days)]
    d = scripted_world(tmp_path, specs).load()
    q = bias.Query(**Q, hit_mode="top3")
    an = bias.analyze(d, q, picked=days[:20])                         # 前半20日（全期間と同じ 2頭・1頭 の交互）
    sen = stride_row(an.result, "先行")
    assert sen["n"] == 60 and sen["o"] == 30 and sen["base_rate"] == pytest.approx(0.5) and sen["actual_rate"] == pytest.approx(0.5)
    assert sen["oe"] == pytest.approx(1.0) and sen["verdict"] == "平常"
    assert sen["o"] / (60 * 3 / 12) == pytest.approx(2.0)          # ランダムの基準なら 2.0
    shun = stride_row(an.result, "瞬発")
    assert shun["oe"] == pytest.approx(1.0) and shun["base_rate"] == pytest.approx(1 / 3) and shun["verdict"] == "平常"


def test_only_the_index_that_fits_the_going_turns_favorable_or_unfavorable(tmp_path):
    """先行の1〜3位は 重 の日に3頭とも3着内・良 の日は 2頭/1頭 の交互（全期間 0.625）。瞬発の1〜3位は毎回1頭（1/3）。
    → 重 の日だけを集めると 先行は 有利（1.6）・良 の日だけなら 不利（0.8）。瞬発は どちらも 平常（1.0）。"""
    days = day_list(40)
    specs = []
    for i, dt in enumerate(days):
        if i < 10:
            specs.append(dict(date=dt, going="重", placed=(1, 2, 3), sen=(1, 2, 3), shun=(1, 4, 5)))
        else:
            specs.append(dict(date=dt, going="良", placed=(1, 2, 6) if i % 2 == 0 else (1, 6, 7), sen=(1, 2, 3), shun=(1, 4, 5)))
    d = scripted_world(tmp_path, specs).load()
    heavy = bias.analyze(d, bias.Query(place="東京", surface="芝", goings=("重",), hit_mode="top3")).result
    good = bias.analyze(d, bias.Query(place="東京", surface="芝", goings=("良",), hit_mode="top3")).result
    base = 75 / 120                                                     # 全期間の 先行1〜3位の3着内率（120頭 ≥ 100: 芝・11〜14頭のセル）
    s_h, s_g = stride_row(heavy, "先行"), stride_row(good, "先行")
    assert s_h["base_rate"] == pytest.approx(base) and s_h["actual_rate"] == pytest.approx(1.0)
    assert s_h["oe"] == pytest.approx(1.0 / base) and s_h["verdict"] == "有利"
    assert s_g["oe"] == pytest.approx(0.5 / base) and s_g["verdict"] == "不利"
    for r in (heavy, good):
        sh = stride_row(r, "瞬発")
        assert sh["oe"] == pytest.approx(1.0) and sh["verdict"] == "平常"
    # Markdown・画面の列: 普段の率 → 今回率
    md = bias.to_markdown(bias.analyze(d, bias.Query(place="東京", surface="芝", goings=("重",), hit_mode="top3")))
    assert "| 対象頭数 | 3着内 | 期待値 | 普段の率 | 今回率 | O/E | 判定 |" in md and "| 62.5% | 100.0% | 1.60 | 有利 |" in md
    assert "- 好走の定義: 3着以内（従来）" in md


def test_baseline_falls_back_to_wider_cells_below_the_minimum(tmp_path, monkeypatch):
    """普段の好走率のセルが BASELINE_MIN_N 頭に満たなければ広いセルへ: (芝ダ, 頭数帯)×1〜3位 → 芝ダ×1〜3位 → 芝ダの全馬。"""
    days = day_list(40)
    specs = [dict(date=dt, heads=12, placed=(1, 2, 3), sen=(1, 2, 3)) for dt in days[:20]]          # 11〜14頭: 1〜3位は全部3着内
    specs += [dict(date=dt, heads=16, placed=(1, 9, 10), sen=(1, 2, 3)) for dt in days[20:]]         # 15頭〜: 1〜3位は1頭だけ
    d = scripted_world(tmp_path, specs).load()
    q = bias.Query(**Q, hit_mode="top3", min_n=0, min_e=0)
    # 既定（100頭）: 頭数帯のセルは60頭ずつで足りない → 芝×1〜3位（120頭）= 80/120
    r = bias.analyze(d, q, picked=days[:20]).result
    assert stride_row(r, "先行")["base_rate"] == pytest.approx(80 / 120)
    # 50頭なら 頭数帯のセル（11〜14頭 = 1.0）
    monkeypatch.setattr(bias, "BASELINE_MIN_N", 50)
    r = bias.analyze(d, q, picked=days[:20]).result
    assert stride_row(r, "先行")["base_rate"] == pytest.approx(1.0) and stride_row(r, "先行")["oe"] == pytest.approx(1.0)
    # 200頭なら 芝の全馬（3着内 120 / 560頭）
    monkeypatch.setattr(bias, "BASELINE_MIN_N", 200)
    r = bias.analyze(d, q, picked=days[:20]).result
    assert stride_row(r, "先行")["base_rate"] == pytest.approx(120 / 560)
    # 掛け合わせ: 全期間でも頭数の足りない組は、各軸の率からの独立近似 min(1, p_all × Π(p_k / p_all))
    monkeypatch.setattr(bias, "BASELINE_MIN_N", 100)
    sel = bias.select(d, bias.search(d, q))
    base = d.baselines("top3", False)
    row = bias.aggregate(sel, 0, 0, top_n=100, base=base)
    x = next(c for c in row["cross2"]["top"] + row["cross2"]["bottom"] if c["label"] == "脚質:前 × 先行1〜3位")
    m = (sel["c4"].to_numpy() <= sel["n"].map(lambda n: 4 if n <= 14 else 5).to_numpy()) & (sel["r_先行"].to_numpy() <= 3)
    pa, b2, bt = sel["p_all"].to_numpy()[m], sel["b_pos3"].to_numpy()[m], sel["b_top:先行"].to_numpy()[m]
    kind, rate, cnt = base.cross["脚質:前 × 先行1〜3位"]
    assert kind == "s" and cnt[0] == 120                               # 120頭 ≥ 100 → その組の率
    assert x["e"] == pytest.approx(len(pa) * rate[0])
    # 121頭なら その組（120頭）は足りない → 近似。脚質:前 は 芝×前（180頭: 80/180）、先行1〜3位 は 芝の全馬（120/560）、
    # p_all は (芝, 頭数帯) の全馬（12頭: 60/240・16頭: 60/320）
    monkeypatch.setattr(bias, "BASELINE_MIN_N", 121)
    base = d.baselines("top3", False)
    sel = bias.select(d, bias.search(d, q))
    row = bias.aggregate(sel, 0, 0, top_n=100, base=base)
    x = next(c for c in row["cross2"]["top"] + row["cross2"]["bottom"] if c["label"] == "脚質:前 × 先行1〜3位")
    pa, b2, bt = sel["p_all"].to_numpy()[m], sel["b_pos3"].to_numpy()[m], sel["b_top:先行"].to_numpy()[m]
    assert set(np.round(pa, 6)) == {0.25, 0.1875} and set(np.round(b2, 6)) == {round(80 / 180, 6)}
    assert set(np.round(bt, 6)) == {round(120 / 560, 6)}
    want = 60 * min(1.0, (80 / 180) * (120 / 560) / 0.25) + 60 * min(1.0, (80 / 180) * (120 / 560) / 0.1875)
    assert x["e"] == pytest.approx(want) == pytest.approx(float(np.minimum(1.0, pa * (b2 / pa) * (bt / pa)).sum()))
    assert x["n"] == 120 and x["o"] == 80 and x["base_rate"] == pytest.approx(want / 120)
    # 普段の率が1を超える近似は 1 で頭打ち（BASELINE_MIN_N を大きくして、どの軸も芝の全馬の率に落とすと Π が p_all を上回らない）
    monkeypatch.setattr(bias, "BASELINE_MIN_N", 10_000)
    sel = bias.select(d, bias.search(d, q))
    row = bias.aggregate(sel, 0, 0, top_n=100, base=d.baselines("top3", False))
    x = next(c for c in row["cross2"]["top"] + row["cross2"]["bottom"] if c["label"] == "脚質:前 × 先行1〜3位")
    assert x["e"] == pytest.approx(60 * min(1.0, (120 / 560) ** 2 / 0.25) + 60 * min(1.0, (120 / 560) ** 2 / 0.1875))


def test_seventy_percent_rule_follows_the_hit_definition(tmp_path):
    """7割ルール: バイアス好走では「好走した馬」の前の割合、3着以内では「3着内の馬」の前の割合。"""
    # 12頭: 1着 5人気・4角11番手（後方）・2着 1人気・4角1・3着 8人気・4角2・4着 3人気・4角3（3人気4着は好走でない）・
    #       5着 9人気・4角4（前）
    rows = [(1, 11, 5), (2, 1, 1), (3, 2, 8), (4, 3, 3), (5, 4, 9)] + [(f, f, f + 4) for f in range(6, 13)]
    hs = [horse(u, f, c4=c, pop=p, waku=min(8, (u - 1) * 8 // 12 + 1)) for u, (f, c, p) in enumerate(rows, 1)]
    d = write_world(tmp_path, [race("20260301", heads=12, horses=hs)]).load()
    top3 = bias.analyze(d, bias.Query(**Q, min_n=0, min_e=0, hit_mode="top3")).result["rule7"][0]
    hit = bias.analyze(d, bias.Query(**Q, min_n=0, min_e=0)).result["rule7"][0]
    assert (top3["n"], top3["n_front"], top3["ratio"]) == (3, 2, pytest.approx(2 / 3))     # 3着内: 後方1・前2
    assert (hit["n"], hit["n_front"], hit["ratio"]) == (4, 3, pytest.approx(3 / 4))        # 好走: 1・2・3・5着
    md = bias.to_markdown(bias.analyze(d, bias.Query(**Q, min_n=0, min_e=0)))
    assert "## 脚質・枠（好走の定義: バイアス好走）" in md and "7割ルール（好走数の馬のうち4角「前」の割合" in md
    assert "（前 75%・好走数 4頭）" in md and "| 対象頭数 | 好走数 | 期待値 | 普段の率 | 今回率 | O/E | 判定 |" in md


def test_local_racing_rows_in_weather_files_are_skipped_without_warnings(tmp_path):
    """気象3種のファイルの地方競馬の行（場所コード 01〜10 以外・開催回2桁などで RX の形が違う）は、読めない行に数えない。"""
    text = ('"2026年1回東京1日目01R",RX05261101,"0810.0"\n'
            '"門別",RX30261101,"0812.0"\n"大井（開催回2桁）",RX4426111201,"0813.0"\n"川崎",rx45261101,"0814.0"\n'
            '"JRA の壊れた行",RX05XX,"0811.0"\n"JRA の桁違い",RX0526110,"0811.0"\n"中京",RX07261102,"0815.5"\n')
    rows, bad = bias.parse_weather_text("temp", text)
    assert [(rx, v) for rx, v, _d in rows] == [("RX05261101", 10.0), ("RX07261102", 15.5)] and bad == 2
    # 場所コードの両端: RX01（札幌）・RX10（小倉）は読む。RX00・RX11 は地方の行として数えずに飛ばす
    edge = '"札幌",RX01261101,"0810.0"\n"小倉",RX10261101,"0811.0"\n"x",RX00261101,"0812.0"\n"y",RX11261101,"0813.0"\n'
    rows, bad = bias.parse_weather_text("temp", edge)
    assert [(rx, v) for rx, v, _d in rows] == [("RX01261101", 10.0), ("RX10261101", 11.0)] and bad == 0
    assert bias.JRA_RX_PLACES == frozenset(f"{i:02d}" for i in range(1, 11))
    # 地方の行だけのファイルは警告なし。JRA の壊れた行があれば、その数だけ
    marks = tmp_path / "race_marks"
    marks.mkdir()
    (marks / "temperature_local.csv").write_text('"門別",RX30261101,"0812.0"\n"大井",RX4426111201,"0813.0"\n', encoding="utf-8")
    (marks / "precipitation.csv").write_text(text.replace('"08', '"00'), encoding="utf-8")
    logs = []
    table = bias.load_weather(marks, logs.append)
    assert not any("temperature_local.csv" in m for m in logs)
    assert [m for m in logs if "precipitation.csv" in m] == ["[WARN] 気象の印（24H降水量）: precipitation.csv の読めない行 2 件を飛ばしました"]
    assert set(table) == {"RX05261101", "RX07261102"} and table["RX05261101"]["precip"] == 10.0


def test_page_switches_the_hit_definition_and_shows_usual_rates_and_the_guide(client, site):
    w = big_world(site)
    write_ext(w)
    ready(client)
    data = bias.STORE.snapshot().data
    # 既定 = バイアス好走（選択肢は2つ・既定が選ばれている）。列は 好走数・普段の率・今回率
    text = page(client, SEARCH)
    assert '<select name="hit" style="width:auto">' in text
    assert '<option value="bias" selected>バイアス好走（既定：5着内&amp;着順≦人気・1人気2着/2人気3着・後方3-5着は差しバイアス成立レースのみ）</option>' in text
    assert '<option value="top3" >3着以内（従来）</option>' in text
    assert '<th class="num">好走数</th>' in text and '<th class="num">普段の率</th>' in text and '<th class="num">今回率</th>' in text
    assert "1. 脚質・枠（好走の定義: バイアス好走）" in text and "7割ルール（バイアス好走）" in text
    assert "最低母数: 期待好走数" in text and "最低母数: 期待3着内数" not in text
    assert "バイアス好走の対象（人気の分かる馬）:" in text
    # 数値の見方のガイド（開閉できる）
    for word in ('<details class="bias-guide"><summary>数値の見方・使い方の目安</summary>', "O/E（好走数 ÷ 期待値）",
                 "1.15 以上 = 有利", "0.85 以下 = 不利", "ランダムの基準（3/頭数）ではない", "着狙いの紛れ", "差しバイアス成立",
                 "4角の前・中・後", "逃げ残りチェック",
                 "最低母数（対象頭数／期待好走数）", "15〜30R 以上", "上位 N 件・下位 N 件だけを抜き出す表示の上限"):
        assert word in text, word
    an = bias.analyze(data, bias.Query(place="東京", surface="芝", goings=bias.GOINGS))
    x = an.result["pos"]["rows"][0]
    assert f'<td class="num muted">{bias.pct(x["base_rate"])}</td><td class="num">{bias.pct(x["actual_rate"])}</td>' in text
    # 1. 脚質・枠: 差しバイアス発生レースの行と、逃げ残りチェック（判定・全体・クラス層別・ペース別の3表）
    sashi = an.result["sashi"]
    assert f"差しバイアス発生レース：成立 {sashi['n']} R / 対象 {sashi['of']} R（{sashi['ratio'] * 100:.1f}%）" in text
    nc = an.result["nige"]
    assert "逃げ vs 先行（逃げ除く前）チェック（全体・クラス別・ペース別）" in text and "判定（全体）: <span class" in text
    assert html.escape(nc["all"]["signal"]["text"]) in text
    for first in ("<th>区分</th>", "<th>クラス層：区分</th>", "<th>ペース：区分</th>"):
        assert first in text, first
    for g in nc["tier"] + nc["pace"]:
        x = g["rows"][0]
        assert (f'<tr><td>{g["label"]}：逃げ</td><td class="num">{x["n"]}</td><td class="num">{bias.fmt(x["o"])}</td>'
                f'<td class="num">{bias.fmt(x["e"], 2)}</td>') in text, g["label"]
    assert "脚質（前/中/後。頭数別の1/3）を使う軸" in text
    md = html.unescape(re.search(r'<textarea id="mdtext"[^>]*>(.*?)</textarea>', text, re.S).group(1))
    assert md == bias.to_markdown(an) and "- 好走の定義: バイアス好走（既定：5着内&着順≦人気・1人気2着/2人気3着・後方3-5着は差しバイアス成立レースのみ）" in md
    # 3着以内に切り替える: 列名・7割ルール・Markdown・再集計のフォーム・.md のリンクに引き継ぐ
    text = page(client, SEARCH + "&hit=top3")
    assert '<option value="top3" selected>' in text and '<th class="num">3着内</th>' in text and '<th class="num">好走数</th>' not in text
    assert "7割ルール（3着以内）" in text and '<input type="hidden" name="hit" value="top3">' in text
    an3 = bias.analyze(data, bias.Query(place="東京", surface="芝", goings=bias.GOINGS, hit_mode="top3"))
    md3 = html.unescape(re.search(r'<textarea id="mdtext"[^>]*>(.*?)</textarea>', text, re.S).group(1))
    assert md3 == bias.to_markdown(an3) and md3 != md and "| 対象頭数 | 3着内 |" in md3
    href = html.unescape(re.search(r'<a href="(/bias\.md\?[^"]+)">\.md ダウンロード</a>', text).group(1))
    assert "hit=top3" in href and client.get(href).get_data(as_text=True) == md3
    assert client.get(SEARCH.replace("/bias?", "/bias.md?") + "&hit=top3").get_data(as_text=True) == md3
    # 再集計（採用日・重み）でも定義は残る
    days = sorted(x.date for x in an3.res.days)
    text = page(client, SEARCH + f"&hit=top3&picked=1&d={days[0]}&w_{days[0]}=0.5")
    an4 = bias.analyze(data, bias.Query(place="東京", surface="芝", goings=bias.GOINGS, hit_mode="top3"), picked=[days[0]],
                       weights={days[0]: 0.5})
    assert html.unescape(re.search(r'<textarea id="mdtext"[^>]*>(.*?)</textarea>', text, re.S).group(1)) == bias.to_markdown(an4)
    # 知らない値はバイアス好走として扱い、警告
    text = page(client, SEARCH + "&hit=なにか")
    assert '<option value="bias" selected>' in text and "好走の定義は「バイアス好走」か「3着以内」です" in text


def test_quadrant_names_outside_the_fixed_four_still_get_usual_rates(tmp_path):
    """マトリクスの象限が決まった4つと違う表記（技術型・支配型）でも、普段の率・O/E が付く。4つの表記の世界と同じ数になる。"""
    w1 = big_world(tmp_path / "a", days=12)
    w2 = big_world(tmp_path / "b", days=12)
    (w2.root / "matrix.csv").write_text(MATRIX_TEXT.replace(",技術,", ",技術型,").replace(",支配,", ",支配型,"), encoding="utf-8-sig")
    q = bias.Query(place="東京", surface="芝", goings=bias.GOINGS, min_n=0, min_e=0, top_n=50)
    r1 = bias.analyze(w1.load(), q, mode="all").result
    r2 = bias.analyze(w2.load(), q, mode="all").result
    keys = ("n", "o", "e", "e_raw", "base_rate", "actual_rate", "oe", "verdict")
    q1 = {x["label"]: x for x in r1["jockey"]["quad"]}
    q2 = {x["label"]: x for x in r2["jockey"]["quad"]}
    assert set(q2) == {"技術", "支配", "悠々自適", "脳筋", "技術型", "支配型"} and q2["技術"]["n"] == q2["支配"]["n"] == 0
    for old, new in (("技術", "技術型"), ("支配", "支配型"), ("悠々自適", "悠々自適"), ("脳筋", "脳筋")):
        assert q1[old]["n"] > 0 and q1[old]["verdict"] != "母数不足"
        assert all(q2[new][k] == (pytest.approx(q1[old][k]) if isinstance(q1[old][k], float) else q1[old][k]) for k in keys), new
    # 掛け合わせ（騎手:技術型 × …）も同じ数
    c1 = {x["label"]: x for x in r1["cross2"]["top"] + r1["cross2"]["bottom"]}
    c2 = {x["label"].replace("技術型", "技術").replace("支配型", "支配"): x for x in r2["cross2"]["top"] + r2["cross2"]["bottom"]
          if "騎手:技術 " not in x["label"] + " " and "騎手:支配 " not in x["label"] + " "}
    shared = [k for k in c1 if k.startswith("騎手:") or " × 騎手:" in k]
    assert shared and all(k in c2 and c2[k]["e"] == pytest.approx(c1[k]["e"]) and c2[k]["o"] == c1[k]["o"] for k in shared)
    assert r2["cross2"]["n_tried"] == r1["cross2"]["n_tried"] + 2 * (3 + 3)      # 枠×騎手・脚質（前/中/後）×騎手 が 2 象限ぶん増える


def test_cross_approximation_is_capped_at_one(tmp_path):
    """掛け合わせの組が全期間で100頭に満たないときの近似 min(1, p_all × Π(p_k / p_all)) は 1 で頭打ち。
    12頭・40日。1〜3着は 馬番1・2・5、先行の1〜3位は 馬番1・5・6、4角 = 馬番（前 = 1〜4番手）。
    脚質:前 × 先行1〜3位 = 馬番1（40頭）→ 近似。p_all = 3/12、脚質:前 = 80/160、先行1〜3位 = 80/120 → 0.25 × 2 × 2.667 = 1.333 → 1"""
    days = day_list(40)
    d = scripted_world(tmp_path, [dict(date=dt, placed=(1, 2, 5), sen=(1, 5, 6)) for dt in days]).load()
    q = bias.Query(**Q, hit_mode="top3", min_n=0, min_e=0, top_n=100)
    base = d.baselines("top3", False)
    assert base.cross["脚質:前 × 先行1〜3位"][2][0] == 40
    sel = bias.select(d, bias.search(d, q))
    assert set(np.round(sel["p_all"], 6)) == {0.25}
    m = (sel["c4"] <= 4) & (sel["r_先行"] <= 3)
    assert set(np.round(sel.loc[m, "b_pos3"], 6)) == {0.5} and set(np.round(sel.loc[m, "b_top:先行"], 6)) == {round(80 / 120, 6)}
    r = bias.aggregate(sel, 0, 0, top_n=100, base=base)
    x = next(c for c in r["cross2"]["top"] + r["cross2"]["bottom"] if c["label"] == "脚質:前 × 先行1〜3位")
    assert (x["n"], x["o"]) == (40, 40) and x["e"] == pytest.approx(40.0) and x["base_rate"] == pytest.approx(1.0)
    assert x["oe"] == pytest.approx(1.0) and x["verdict"] == "平常"                    # 頭打ちが無いと 1.333 → O/E 0.75（不利）


def test_popularity_and_other_alias_columns_are_read_per_row(tmp_path):
    '''地域別の基本CSVが2本で、片方の見出しが「人気」・もう片方が「単勝人気」でも、どちらの馬も人気が付く（列は行ごとに選ぶ）。
    「単勝人気」だけのファイルも読む。'''
    rng = random.Random(3)
    tokyo = [race("20260301", place="東京", R=1, seed=1), race("20260301", place="東京", R=2, seed=2)]
    niigata = [race("20260301", place="新潟", R=1, seed=3), race("20260301", place="新潟", R=2, seed=4)]
    for r in tokyo + niigata:
        started = [h for h in r["horses"] if h["state"] in ("run", "止")]
        for h, k in zip(started, rng.sample(range(1, len(started) + 1), len(started))):
            h["pop"] = str(k)
    head, rows_t = base_rows(tokyo)
    _h, rows_n = base_rows(niigata)
    i = head.index("人気")
    head_n = head[:i] + ["単勝人気"] + head[i + 1:]
    write_csv(tmp_path / "csv_files" / "主５場_タイムM.csv", head, rows_t)
    write_csv(tmp_path / "csv_files" / "ローカル５場_タイムM.csv", head_n, rows_n)
    d = bias.load(csv_dir=tmp_path / "csv_files", marks_dir=tmp_path / "x", ext_dir=tmp_path / "x", matrix_path=tmp_path / "x.csv",
                  master_dir=tmp_path / "master_csv")
    want = {(f"{r['rid16']}", h["uma"]): int(h["pop"]) for r in tokyo + niigata for h in r["horses"] if h["state"] in ("run", "止")}
    got = {(rid, int(u)): int(p) for rid, u, p in zip(d.df["rid16"], d.df["uma"], d.df["pop"])}
    assert got == want and d.df.groupby("place", observed=True)["pop"].count().to_dict() == {"新潟": len(rows_n) - sum(
        h["state"] not in ("run", "止") for r in niigata for h in r["horses"]), "東京": len(rows_t) - sum(
        h["state"] not in ("run", "止") for r in tokyo for h in r["horses"])}
    assert not any("人気 の列がありません" in n for n in d.info["notes"])
    # 「単勝人気」だけのファイル
    write_csv(tmp_path / "b" / "csv_files" / "全場_タイムM.csv", head_n, rows_t + rows_n)
    d2 = bias.load(csv_dir=tmp_path / "b" / "csv_files", marks_dir=tmp_path / "x", ext_dir=tmp_path / "x",
                   matrix_path=tmp_path / "x.csv", master_dir=tmp_path / "b" / "master_csv")
    assert {(rid, int(u)): int(p) for rid, u, p in zip(d2.df["rid16"], d2.df["uma"], d2.df["pop"])} == want
    # 別名の列を行ごとに: 最初の列が空・NaN の行だけ次の列
    df = pd.DataFrame({"a": ["1", "", None, " "], "b": ["x", "2", "3", "4"]})
    assert bias._col(df, "a", "b").tolist() == ["1", "2", "3", "4"] and bias._col(df, "c", "b").tolist() == ["x", "2", "3", "4"]
    assert bias._col(df, "c").tolist() == ["", "", "", ""]


def test_finish_zero_is_not_a_top3_hit(tmp_path):
    '''着順「0」（取消などを 0 で書いた行）は、3着以内でもバイアス好走でもない（fin と p3 をそろえる）。'''
    hs = [horse(1, 1, c4=1, pop=1), horse(2, 2, c4=2, pop=2), horse(3, 3, c4=3, pop=3), horse(4, 0, c4=4, pop=4)]
    hs += [horse(u, u - 1, c4=u, pop=u) for u in range(5, 13)]
    d = write_world(tmp_path, [race("20260301", heads=12, horses=hs)]).load()
    row = d.df[d.df["uma"] == 4].iloc[0]
    assert pd.isna(row["fin"]) and row["p3"] == 0
    assert d.y["top3"].tolist()[:4] == [1, 1, 1, 0] and int(d.y["top3"].sum()) == 3
    r7 = bias.analyze(d, bias.Query(**Q, min_n=0, min_e=0, hit_mode="top3")).result["rule7"][0]
    assert r7["n"] == 3


class _Tables:
    """画面の表を (セルの文字, colspan) の行に分ける（列の数・並びの確認用）。"""

    def __init__(self, text):
        from html.parser import HTMLParser
        tables, stack = [], []

        class P(HTMLParser):
            def handle_starttag(self, tag, attrs):
                if tag == "table":
                    stack.append([])
                    tables.append(stack[-1])
                elif tag == "tr" and stack:
                    stack[-1].append([])
                elif tag in ("td", "th") and stack and stack[-1]:
                    stack[-1][-1].append([tag, int(dict(attrs).get("colspan") or 1), ""])

            def handle_endtag(self, tag):
                if tag == "table" and stack:
                    stack.pop()

            def handle_data(self, data):
                if stack and stack[-1] and stack[-1][-1]:
                    stack[-1][-1][-1][2] += data

        P().feed(text)
        self.tables = [[[(t, c, x.strip()) for t, c, x in row] for row in tb if row] for tb in tables]


def test_page_tables_have_the_columns_in_order_and_every_row_fits(client, site):
    """O/E の表は どれも 区分 / 対象頭数 / 好走数（3着以内なら 3着内）/ 期待値 / 普段の率 / 今回率 / O/E / 判定 の順。
    「データなし」の行も含めて、どの行も見出しと同じ列の数（colspan 込み）。Markdown の表も同じ並び。"""
    w = big_world(site)
    write_ext(w)
    ready(client)
    data = bias.STORE.snapshot().data
    for hit, word in (("bias", "好走数"), ("top3", "3着内")):
        for min_n in (0, 100000):
            text = page(client, SEARCH + f"&hit={hit}&min_n={min_n}")
            tabs = _Tables(text).tables
            oe_tabs = [tb for tb in tabs if any(x == "対象頭数" for _t, _c, x in tb[0])]
            assert len(oe_tabs) >= 11
            for tb in tabs:
                width = sum(c for _t, c, _x in tb[0])
                assert all(sum(c for _t, c, _x in row) == width for row in tb), [r for r in tb if sum(c for _t, c, _x in r) != width][:1]
            kinds = []
            for tb in oe_tabs:
                heads = [x for _t, _c, x in tb[0]]
                kinds.append(heads[0])
                if heads[0] == "対立軸":                 # 対立軸バランス
                    assert heads == ["対立軸", "側", "対象頭数", word, "期待値", "普段の率", "今回率", "O/E", "対立判定", "データレース数"]
                elif heads[0] == "指数":                 # StridePlus・安井式（O/E の右隣に 相対O/E）
                    assert heads == ["指数", "対象頭数", word, "期待値", "普段の率", "今回率", "O/E", "相対O/E", "判定", "データ"]
                else:
                    assert heads[1:8] == ["対象頭数", word, "期待値", "普段の率", "今回率", "O/E", "判定"]
            assert kinds.count("対立軸") == 2 and kinds.count("指数") == 2
            an = bias.analyze(data, bias.Query(place="東京", surface="芝", goings=bias.GOINGS, min_n=min_n, hit_mode=hit))
            x = an.result["pos"]["rows"][0]
            pos = next(tb for tb in oe_tabs if tb[0][0][2] == "4角")
            row = next(r for r in pos[1:] if r[0][2] == "前")
            assert [c for _t, _c, c in row[1:]] == [str(x["n"]), bias.fmt(x["o"]), bias.fmt(x["e"], 2), bias.pct(x["base_rate"]),
                                                    bias.pct(x["actual_rate"]), bias.fmt(x["oe"], 2), x["verdict"]]
            md = bias.to_markdown(an)
            assert f"| 区分 | 対象頭数 | {word} | 期待値 | 普段の率 | 今回率 | O/E | 判定 |" in md
            assert (f"| 4角 前 | {x['n']} | {bias.fmt(x['o'])} | {bias.fmt(x['e'], 2)} | {bias.pct(x['base_rate'])} | "
                    f"{bias.pct(x['actual_rate'])} | {bias.fmt(x['oe'], 2)} | {x['verdict']} |") in md
            assert f"| 指数 | 対象頭数 | {word} | 期待値 | 普段の率 | 今回率 | O/E | 相対O/E | 判定 | データ |" in md
            assert f"| 対立軸 | 側 | 対象頭数 | {word} | 期待値 | 普段の率 | 今回率 | O/E | 対立判定 | データレース数 |" in md
            tables, cur = [], None                       # Markdown の表も、どの行も見出しと同じ列の数
            for line in md.splitlines():
                if line.startswith("|"):
                    cur = cur if cur is not None else []
                    cur.append(line.count("|"))
                elif cur is not None:
                    tables.append(cur)
                    cur = None
            assert tables and all(len(set(tb)) == 1 for tb in tables), [tb for tb in tables if len(set(tb)) != 1][:1]
    # 「データを読み直す」のリダイレクトも 好走の定義 を残す
    loc = client.get(SEARCH + "&hit=top3&refresh=1").headers["Location"]
    assert "hit=top3" in loc and "refresh" not in loc
    assert bias.STORE.snapshot(wait=True).state == "ready"
    # ガイドの中身（依頼の文面のとおり）
    text = page(client, SEARCH)
    for line in ("<b>O/E（好走数 ÷ 期待値）</b>: <code>1.00</code> がその条件の普段どおり。<b>1.15 以上 = 有利</b>（普段以上に好走。高いほど強い）、"
                 "<b>0.85 以下 = 不利</b>（普段より不振。低いほど消し寄り）。",
                 "過去全期間（同じ芝ダ・頭数帯。枠・4角は同じ場所）で、その条件の馬が普段どれくらい好走するかの実績から出します",
                 "ランダムの基準（3/頭数）ではないので、もともと好走しやすい強い指数どうしでも、馬場との相性の差だけが出ます。",
                 "1番人気は2着内、2番人気は3着内、3〜4番人気は人気以内の着順、5番人気以下は5着内。",
                 "ただし3番人気以下で4角「後」から3〜5着に入った馬は、そのレースが<b>差しバイアス成立</b>（4角「後」の馬が1〜5着に2頭以上 "
                 "かつ 1〜2着に1頭以上。差しのワンツーも成立）のときだけ好走に数えます",
                 "頭数別の1/3。18頭は前 1〜6番手・後 13〜18番手、15〜17頭は前5頭・後5頭、11〜14頭は前4頭・後4頭、6〜10頭は前3頭・後3頭（6頭は中なし）",
                 "「Sペースだから残っただけか、M〜Hペースでも残る本物の逃げ残り馬場か」を見分けられます。",
                 "全期間でも 100 頭に満たない条件は、広い条件（芝ダだけ など）の実績で代わりにします。",
                 "サンプルが少ないことによる偶然のブレを防ぐ足切り。高くするほど信頼度が上がり、表示される組は減ります。",
                 "距離帯を「全体」にするか条件を緩めて 15〜30R 以上集めるのが目安です。",
                 "最低母数を満たした組が多いとき、O/E の上位 N 件・下位 N 件だけを抜き出す表示の上限です（集計そのものには影響しません）。"):
        assert line in text, line


def test_page_warns_when_the_base_csv_has_no_popularity(client, site):
    """基本CSVに 人気 の列が無いと、データの欄は 人気の分かる馬 0 頭・フォームに注意（バイアス好走のとき）・結果にも注意。"""
    w = big_world(site)
    head, rows = base_rows(w.races)
    i = head.index("人気")
    write_csv(site / "csv_files" / "全場_タイムM.csv", head[:i] + head[i + 1:], [r[:i] + r[i + 1:] for r in rows])
    ready(client)
    assert bias.STORE.snapshot().data.info["pop"] == 0
    warn = "基本CSVに人気の分かる馬がいないので、バイアス好走では集計できません（「3着以内」を選んでください）"
    text = page(client, SEARCH)
    assert "人気の分かる馬 0 頭）" in text and "built-in method" not in text and warn in text
    assert "バイアス好走の対象（人気の分かる馬）: 0 頭" in text and "人気の分かる馬がいないので集計できません" in text
    assert "人気 の列がありません" in text
    text = page(client, SEARCH + "&hit=top3")
    assert warn not in text and "バイアス好走の対象" not in text


def test_page_shows_the_count_of_horses_with_popularity(client, site):
    big_world(site)
    ready(client)
    d = bias.STORE.snapshot().data
    n = d.info["pop"]
    assert n > 0 and n == int(d.df["pop"].notna().sum()) and n < len(d.df)       # 合成データの3%は人気なし
    text = page(client, SEARCH)
    assert f"人気の分かる馬 {n} 頭）" in text and "built-in method" not in text
    assert "基本CSVに人気の分かる馬がいないので" not in text


# ---------------------------------------------------------------------------
# 逃げ残りチェック（2026-12-04〜）
# ---------------------------------------------------------------------------
def nige_world(root, specs, style_col=True, pace_col=True):
    """12頭立て・4角 = 馬番・人気 = 馬番。脚質: 1番 逃げ・2〜4番 先行（4角「前」）・5〜8番 中団・9〜12番 後方。
    spec = dict(date, going, cls, placed（1〜3着の馬番）, pace（レース印３）, mark（pace*.csv の値。None なら書かない）)。"""
    styles = ["逃げ"] + ["先行"] * 3 + ["中団"] * 4 + ["後方"] * 4
    races = []
    for i, sp in enumerate(specs):
        order = list(sp["placed"]) + [u for u in range(1, 13) if u not in sp["placed"]]
        hs = [horse(u, order.index(u) + 1, c4=u, waku=min(8, (u - 1) * 8 // 12 + 1), pop=u, style=styles[u - 1]) for u in range(1, 13)]
        # レース印は「年・場所・回・日・R」で引くので、日と R でレースを分ける（日付は RX に入らない）
        races.append(race(sp["date"], day=1 + i // 12, R=1 + i % 12, going=sp.get("going", "良"), cls=sp.get("cls", "1勝クラス"),
                          heads=12, horses=hs, pace=sp.get("pace", ""), pace_mark=sp.get("mark")))
    w = write_world(root, races)
    head, rows = base_rows(races)
    drop = [c for c, on in (("脚質", style_col), ("レース印３", pace_col)) if not on]
    if drop:
        keep = [i for i, c in enumerate(head) if c not in drop]
        write_csv(w.root / "csv_files" / "全場_タイムM.csv", [head[i] for i in keep], [[r[i] for i in keep] for r in rows])
    return w


def nige_specs():
    """重の日（10日 S ペースで逃げが勝つ・10日 H ペース（レース印３ は空で pace*.csv）で逃げが負ける）と、良の日（20日 M）。
    全期間: 逃げ（1番）の3着内 10/40 = 0.25・先行（2〜4番）30/120 = 0.25。"""
    days = day_list(40)
    specs = []
    for i, dt in enumerate(days):
        cls = "未勝利" if i % 2 == 0 else "2勝クラス"
        if i < 10:
            specs.append(dict(date=dt, going="重", cls=cls, placed=(1, 9, 10), pace=" SS ", mark="H"))     # レース印３ が先（pace*.csv は使わない）
        elif i < 20:
            specs.append(dict(date=dt, going="重", cls=cls, placed=(2, 9, 10), pace="", mark="HH"))        # pace*.csv で補う
        else:
            specs.append(dict(date=dt, going="良", cls=cls, placed=(2, 9, 10), pace=" Ｍ "))
    return specs


def test_nige_check_signal_and_pace_breakdown(tmp_path):
    """重の日だけを集める: 全体は 逃げ 有利（O/E 2.0）・先行（逃げ除く前）不利（0.67）→ 強シグナル。ペース別では S系 だけ逃げが残り
    （逃げ 4.0・先行 0）、H系 は逃げが不利・先行が有利 → 「Sペースだから残っただけ」と分かる。"""
    d = nige_world(tmp_path, nige_specs()).load()
    assert d.info["style"] == 480 and d.info["pace"] == 40
    assert sorted(d.races["pace"].value_counts().items()) == [("H系", 10), ("M", 20), ("S系", 10)]
    an = bias.analyze(d, bias.Query(place="東京", surface="芝", goings=("重",), hit_mode="top3"))
    c = an.result["nige"]
    nige, senko = c["all"]["rows"]
    assert (nige["n"], nige["o"], nige["e"], nige["oe"], nige["verdict"]) == (20, 10, pytest.approx(5.0), pytest.approx(2.0), "有利")
    assert (senko["n"], senko["o"], senko["e"], senko["verdict"]) == (60, 10, pytest.approx(15.0), "不利")
    assert c["all"]["signal"] == {"level": "strong", "text": "逃げ残り馬場傾向（逃げだけ残る）・強シグナル（先行（逃げ除く前）は不利）"}
    pace = {g["label"]: g for g in c["pace"]}
    s_n, s_s = pace["S系"]["rows"]
    assert (s_n["n"], s_n["o"], s_n["oe"], s_s["n"], s_s["o"], s_s["oe"]) == (10, 10, pytest.approx(4.0), 30, 0, pytest.approx(0.0))
    assert pace["S系"]["signal"]["level"] == "strong"
    h_n, h_s = pace["H系"]["rows"]
    assert (h_n["verdict"], h_s["verdict"], pace["H系"]["signal"]["level"]) == ("不利", "有利", "none")
    assert [x["n"] for x in pace["M"]["rows"]] == [0, 0] and pace["M"]["signal"]["level"] == "short"
    # クラス層別（重の日の 下級5日・上級5日ずつに S・H が入る）
    tier = {g["label"]: g for g in c["tier"]}
    assert [x["n"] for x in tier["下級"]["rows"]] == [10, 30] and [x["n"] for x in tier["上級"]["rows"]] == [10, 30]
    # 良の日だけ: 逃げは負け続け・先行は普段どおり → シグナルなし
    good = bias.analyze(d, bias.Query(place="東京", surface="芝", goings=("良",), hit_mode="top3")).result["nige"]
    assert good["all"]["rows"][0]["verdict"] == "不利" and good["all"]["signal"] == {"level": "none", "text": "シグナルなし"}
    # 逃げ有利・先行が平常（不利でない）→ 強でないシグナル
    sig = bias.nige_signal({"ok": True, "verdict": "有利", "oe": 1.3}, {"ok": True, "verdict": "平常", "oe": 1.0})
    assert sig == {"level": "signal", "text": "逃げ残り馬場傾向（逃げだけ残る）"}
    assert bias.nige_signal({"ok": True, "verdict": "有利"}, {"ok": True, "verdict": "有利"})["level"] == "none"
    assert bias.nige_signal({"ok": False, "verdict": "母数不足"}, {"ok": True, "verdict": "不利"})["level"] == "short"
    # Markdown: 判定と3つの表
    md = bias.to_markdown(an)
    for line in ("### 逃げ vs 先行（逃げ除く前）チェック（全体・クラス別・ペース別）",
                 "- 判定（全体）: 逃げ残り馬場傾向（逃げだけ残る）・強シグナル（先行（逃げ除く前）は不利）",
                 "#### 全体", "#### クラス層別（下級 = 未勝利・1勝／上級 = 2勝以上）", "#### ペース別（S系 = SSS・SS・S／M／H系 = H・HH・HHH）",
                 "| 区分 | 対象頭数 | 3着内 | 期待値 | 普段の率 | 今回率 | O/E | 判定 | 逃げ残りの判定 |",
                 "| 逃げ | 20 | 10.0 | 5.00 | 25.0% | 50.0% | 2.00 | 有利 | 逃げ残り馬場傾向（逃げだけ残る）・強シグナル（先行（逃げ除く前）は不利） |",
                 "| S系：逃げ | 10 | 10.0 | 2.50 | 25.0% | 100.0% | 4.00 | 有利 |", "| H系：先行（逃げ除く前） | 30 | 10.0 |"):
        assert line in md, line


def test_nige_baselines_use_their_own_cells(tmp_path, monkeypatch):
    """普段の率: 全体 = (場所, 芝ダ, 頭数帯) → (芝ダ, 頭数帯) → 芝ダ（その区分）→ 芝ダの全馬、クラス層別 = (芝ダ, クラス層)、
    ペース別 = (芝ダ, ペース) のセル（頭数が BASELINE_MIN_N 以上なら）。"""
    d = nige_world(tmp_path, nige_specs()).load()
    monkeypatch.setattr(bias, "BASELINE_MIN_N", 10)
    q = bias.Query(place="東京", surface="芝", goings=("重",), hit_mode="top3", min_n=0, min_e=0)
    c = bias.analyze(d, q).result["nige"]
    # 全体: 逃げ 40頭 ≥ 10 → (東京, 芝, 11〜14頭, 逃げ) = 10/40・先行 120頭 = 30/120
    assert [x["base_rate"] for x in c["all"]["rows"]] == [pytest.approx(0.25), pytest.approx(0.25)]
    # ペース別: (芝, S系, 逃げ) = 10/10・(芝, S系, 先行) = 0/30・(芝, H系, 逃げ) = 0/10・(芝, H系, 先行) = 10/30
    pace = {g["label"]: g["rows"] for g in c["pace"]}
    assert [x["base_rate"] for x in pace["S系"]] == [pytest.approx(1.0), pytest.approx(0.0)]
    assert [x["base_rate"] for x in pace["H系"]] == [pytest.approx(0.0), pytest.approx(1 / 3)]
    assert [x["oe"] for x in pace["S系"]] == [pytest.approx(1.0), None]          # 普段どおり（S ペースの日はいつも逃げが残る）
    # クラス層別: (芝, 下級, 逃げ) = 5/20（下級の S 5日）
    tier = {g["label"]: g["rows"] for g in c["tier"]}
    assert tier["下級"][0]["base_rate"] == pytest.approx(5 / 20) and tier["上級"][1]["base_rate"] == pytest.approx(15 / 60)


def test_nige_check_without_style_or_pace_columns(tmp_path):
    """脚質の列が無い → 逃げ残りチェックは「データなし」（落ちない）。レース印３ の列が無く pace*.csv も無い → ペース別は空。"""
    specs = nige_specs()
    d = nige_world(tmp_path / "a", specs, style_col=False).load()
    assert d.info["style"] == 0 and any("脚質 の列がありません" in n for n in d.info["notes"])
    an = bias.analyze(d, bias.Query(place="東京", surface="芝", goings=("重",), hit_mode="top3"))
    c = an.result["nige"]
    assert not c["has_style"] and all(x["n"] == 0 for x in c["all"]["rows"])
    assert "データなし（基本CSVに 脚質 の列が無い・脚質の分かる馬がいない）" in bias.to_markdown(an)
    # レース印３ の列なし・pace*.csv なし
    d2 = nige_world(tmp_path / "b", [dict(s, mark=None) for s in specs], pace_col=False).load()
    assert d2.info["pace"] == 0 and any("レース印３ の列が無く" in n for n in d2.info["notes"])
    c2 = bias.analyze(d2, bias.Query(place="東京", surface="芝", goings=("重",), hit_mode="top3")).result["nige"]
    assert all(x["n"] == 0 for g in c2["pace"] for x in g["rows"]) and c2["all"]["rows"][0]["n"] == 20
    # レース印３ の列が無くても pace*.csv があれば、そのペース
    d3 = nige_world(tmp_path / "c", specs, pace_col=False).load()
    assert sorted(d3.races["pace"].value_counts().items()) == [("", 20), ("H系", 20)]          # pace*.csv の無い良の日は空
    assert not any("レース印３ の列が無く" in n for n in d3.info["notes"])


def test_style_and_pace_values_are_normalized():
    assert [bias.style_of(v) for v in ("逃げ", "逃", " 逃げ ", "先行", "先", "中団", "中", "後方", "後", "ﾏｸﾘ", "差し", "", None)] == \
        ["逃げ", "逃げ", "逃げ", "先行", "先行", "中団", "中団", "後方", "後方", "", "", "", ""]
    assert [bias.pace_of(v) for v in (" Ｍ ", " Ｈ ", " SS ", "SSS ", "S", "ｓ", "HH", "ＨＨＨ", "M", "MM", "?", "----", "", None)] == \
        ["M", "H系", "S系", "S系", "S系", "S系", "H系", "H系", "M", "", "", "", "", ""]


# ---------------------------------------------------------------------------
# 実フォーマット（TARGET ★6タブの基本CSV・race_marks/ のレース印）でのエンドツーエンド
# ---------------------------------------------------------------------------
REAL_HEAD = ["レースID(新)", "日付S", "曜日", "場所", "開催", "Ｒ", "レース名", "クラス名", "年齢限定", "距離", "芝・ダ", "馬場状態", "コース区分",
             "頭数", "枠番", "馬番", "馬名", "性別", "年齢", "騎手", "斤量", "人気", "単勝オッズ", "着順", "着差", "4角", "上り3F", "脚質",
             "レース印３", "父タイプ名", "母父タイプ名", "トラックコード(JV)", "指数", "指数順位"]


def real_rows():
    """2日・中山 芝（16頭・11頭・6頭・5頭）と ダ（12頭）。値は TARGET の出力の形（全角・前後の空白・クォート・着順の 取消/中止/3(降)）。"""
    rng = random.Random(2026)
    races = [("20260104", "06", 1, 1, 1, "芝", 2000, "未勝利", "良", 16, " SS "), ("20260104", "06", 1, 1, 2, "芝", 1600, "１勝クラス", "良", 11, " Ｍ "),
             ("20260104", "06", 1, 1, 3, "ダ", 1200, "未勝利", "重", 12, ""), ("20260104", "06", 1, 1, 4, "芝", 1200, "新馬", "良", 6, "SSS "),
             ("20260105", "06", 1, 2, 1, "芝", 2000, "２勝クラス", "稍重", 16, " Ｈ "), ("20260105", "06", 1, 2, 2, "芝", 1800, "未勝利", "稍重", 5, " Ｍ "),
             ("20260105", "06", 1, 2, 3, "芝", 2200, "３勝クラス", "稍重", 11, "")]
    styles = ["逃げ", "先行", "先行", "中団", "中団", "後方", "後方", "ﾏｸﾘ"]
    rows, truth = [], []
    for date, pc, kai, day, R, sd, dist, cls, going, n, pace in races:
        rid16 = f"{date}{pc}{kai:02d}{day:02d}{R:02d}"
        fins = rng.sample(range(1, n + 1), n)
        c4s = rng.sample(range(1, n + 1), n)
        pops = rng.sample(range(1, n + 1), n)
        for u in range(1, n + 1):
            fin, c4, pop = fins[u - 1], c4s[u - 1], pops[u - 1]
            st = styles[(u * 7 + R) % len(styles)]
            fin_text = {1: " 1", 3: "3(降)"}.get(fin, unicodedata.normalize("NFKC", str(fin)))
            if u == n and n >= 11:
                fin_text, c4 = "中止", c4                        # 失格・中止も出走（4角あり）
            rows.append([f"{rid16}{u:02d}", date, "日" if day == 1 else "月", "中山", f"{kai}中{day}", str(R), "テスト", cls, "3歳",
                         f"{sd}{dist}", sd, going, "Ｃ" if sd == "芝" else "", str(n), str(min(8, (u - 1) * 8 // n + 1)), str(u),
                         f"馬{rid16[-4:]}{u}", "牡", "3", "騎手" + "ＡＢＣＤ"[u % 4], "57", "".join(chr(ord(ch) + 0xFEE0) for ch in str(pop)) if pop >= 10 else str(pop),
                         "5.0", fin_text, "0.1", str(c4), "35.0", st, pace, "サンデー系", "ミスプロ系", "11" if sd == "芝" else "23", "50",
                         str(u)])
            truth.append(dict(rid16=rid16, uma=u, n=n, fin=None if fin_text == "中止" else fin, c4=c4, pop=pop,
                              style={"逃げ": "逃げ", "先行": "先行", "中団": "中団", "後方": "後方"}.get(st, ""),
                              pace=N_PACE.get(pace.strip().upper().replace("Ｍ", "M").replace("Ｈ", "H"), "")))
        if n >= 12:                                             # 取消の馬（出走していない）
            rows.append([f"{rid16}{n + 1:02d}", date, "日", "中山", f"{kai}中{day}", str(R), "テスト", cls, "3歳", f"{sd}{dist}", sd, going,
                         "", str(n), "8", str(n + 1), "取消馬", "牡", "3", "騎手Ｚ", "57", "", "", "取消", "", "", "", "", pace,
                         "サンデー系", "ミスプロ系", "11", "0", "0"])
    return rows, truth


def test_real_format_end_to_end(tmp_path):
    """cp932・全部クォート・CRLF の ★6タブCSV と、race_marks/ の実際の形（カラーコードつき・クォート・pace*.csv）で、
    読み込み → キャッシュ保存・復元 → 検索 → 集計 → Markdown まで通す。"""
    rows, truth = real_rows()
    csv_dir = tmp_path / "csv_files"
    csv_dir.mkdir()
    text = "\r\n".join(",".join(f'"{c}"' for c in r) for r in [REAL_HEAD] + rows) + "\r\n"
    (csv_dir / "全場_タイムM.csv").write_bytes(text.encode("cp932"))
    marks = tmp_path / "race_marks"
    marks.mkdir()
    # ペース判定: レース印３ が空のレース（20260104 3R・20260105 3R）を補う。印のあるレースにも別の値（使われない）
    (marks / "pace_decision_2026.csv").write_bytes((
        '"2026年1回中山1日目03R",RX06261103,"05HHH "\r\n"2026年1回中山2日目03R","RX06261203","03 S "\r\n'
        '"2026年1回中山1日目01R",RX06261101,"05HHH "\r\n').encode("cp932"))
    (marks / "cushion_2026.csv").write_bytes('"2026年1回中山1日目01R",RX06261101,"00 9.4"\r\n'.encode("cp932"))
    d = bias.load(csv_dir=csv_dir, marks_dir=marks, ext_dir=tmp_path / "ext", matrix_path=tmp_path / "m.csv",
                  master_dir=tmp_path / "master_csv")
    assert d.origin == "built"
    want = {(t["rid16"], t["uma"]): t for t in truth}
    got = {(r.rid16, int(r.uma)): r for r in d.df.itertuples()}
    assert set(got) == set(want)                               # 取消の馬は入らない
    for k, t in want.items():
        r = got[k]
        assert int(r.n) == t["n"] and int(r.c4) == t["c4"] and int(r.pop) == t["pop"] and r.style == t["style"], k
        assert (pd.isna(r.fin) and t["fin"] is None) or r.fin == t["fin"], k
    pace = dict(zip(d.races["rid16"], d.races["pace"]))
    for t in truth:                                            # レース印３ の空のレースは pace*.csv の値（1日目3R = HHH・2日目3R = S）
        t["pace"] = t["pace"] or {"2026010406010103": "H系", "2026010506010203": "S系"}.get(t["rid16"], "")
    assert pace == {"2026010406010101": "S系", "2026010406010102": "M", "2026010406010103": "H系", "2026010406010104": "S系",
                    "2026010506010201": "H系", "2026010506010202": "M", "2026010506010203": "S系"}
    assert d.info["style"] == sum(t["style"] != "" for t in truth) and d.info["pace"] == 7
    assert dict(zip(d.races["rid16"], d.races["cushion"]))["2026010406010101"] == 9.4
    # コース区分 は全角の「Ｃ」（芝だけ）→ 仮柵 C。ダートは空
    assert d.has_fence
    fence = dict(zip(d.races["rid16"], d.races["fence"]))
    assert {k: v for k, v in fence.items()} == {r: ("" if r == "2026010406010103" else "C") for r in fence}
    # キャッシュから読み直しても同じ表
    d2 = bias.load(csv_dir=csv_dir, marks_dir=marks, ext_dir=tmp_path / "ext", matrix_path=tmp_path / "m.csv",
                   master_dir=tmp_path / "master_csv")
    assert d2.origin == "cache"
    pd.testing.assert_frame_equal(d2.df.reset_index(drop=True), d.df.reset_index(drop=True), check_categorical=False)
    assert d2.info == json.loads(json.dumps(d.info, ensure_ascii=False))
    # 好走（バイアス好走）と前・中・後・差しバイアスを、素朴な計算と突き合わせる
    by_race = {}
    for t in truth:
        t["pos"] = None if t["n"] not in N_K or t["c4"] > t["n"] else (
            "前" if t["c4"] <= N_K[t["n"]] else "後" if t["c4"] >= t["n"] - N_K[t["n"]] + 1 else "中")
        by_race.setdefault(t["rid16"], []).append(t)
    for rid, hs in by_race.items():
        back = [t for t in hs if t["pos"] == "後" and t["fin"] is not None]
        est = sum(t["fin"] <= 5 for t in back) >= 2 and sum(t["fin"] <= 2 for t in back) >= 1
        for t in hs:
            f, p = t["fin"], t["pop"]
            hit = f is not None and ((p == 1 and f <= 2) or (p == 2 and f <= 3) or (p >= 3 and f <= 5 and f <= p))
            if hit and p >= 3 and 3 <= f <= 5 and t["pos"] == "後" and not est:
                hit = False
            t["hit"], t["est"] = hit, est
    order = [(r, int(u)) for r, u in zip(d.df["rid16"], d.df["uma"])]
    assert d.y["bias"].tolist() == [float(want[k]["hit"]) for k in order]
    assert [("前", "中", "後")[c] if c >= 0 else None for c in d.code["pos3"]] == [want[k]["pos"] for k in order]
    # 検索 → 集計 → Markdown（中山・芝・良と稍重）
    q = bias.Query(place="中山", surface="芝", goings=("良", "稍"), shinba=True, min_n=0, min_e=0)
    an = bias.analyze(d2, q)
    r = an.result
    turf = [t for t in truth if t["rid16"] in {"2026010406010101", "2026010406010102", "2026010406010104", "2026010506010201",
                                                "2026010506010202", "2026010506010203"}]
    races = {t["rid16"] for t in turf}
    target = {t["rid16"] for t in turf if t["pos"]}
    assert r["n_races"] == 6 and r["sashi"]["of"] == len(target) == 5
    assert r["sashi"]["n"] == len({t["rid16"] for t in turf if t["est"] and t["rid16"] in target})
    assert [x["n"] for x in r["pos"]["rows"]] == [sum(t["pos"] == k for t in turf) for k in ("前", "中", "後")]
    nige, senko = r["nige"]["all"]["rows"]
    assert nige["n"] == sum(t["style"] == "逃げ" for t in turf)
    assert senko["n"] == sum(t["pos"] == "前" and t["style"] not in ("", "逃げ") for t in turf)
    assert [g["rows"][0]["n"] for g in r["nige"]["pace"]] == [
        sum(t["style"] == "逃げ" and t["pace"] == p for t in turf) for p in ("S系", "M", "H系")]
    assert len(races) == 6
    # 仮柵 C で絞っても芝の6レースは全部残り、A では0（全角の Ｃ を C として読んでいる）
    assert bias.analyze(d2, bias.Query(place="中山", surface="芝", goings=("良", "稍"), shinba=True, min_n=0, min_e=0,
                                       fences=("C",))).result["n_races"] == 6
    assert bias.search(d2, bias.Query(place="中山", surface="芝", goings=("良", "稍"), shinba=True, fences=("A",))).days == []
    md = bias.to_markdown(an)
    assert md == bias.to_markdown(bias.analyze(d, q))           # 作った表とキャッシュの表で同じ Markdown
    for line in ("## 脚質・枠（好走の定義: バイアス好走）", "差しバイアス発生レース：成立", "### 逃げ vs 先行（逃げ除く前）チェック",
                 "| 4角 前 |", "| S系：逃げ |", "| H系：先行（逃げ除く前） |"):
        assert line in md, line


def test_rule7_front_count_and_the_position_card_on_the_page(client, site):
    """7割ルールの「うち前」は新定義の「前」（12頭なら4角1〜4番手）だけを数える（中は数えない）。画面の「1. 脚質・枠」のカード
    （Markdown の textarea の外）に、頭数別の1/3の説明と「差しバイアス発生レース」の行が出る。"""
    import re
    # 12頭（k = 4）: 1着 4角1（前）・2着 4角5（中）・3着 4角6（中）。2着内の「後」がいないので差しバイアスは不成立
    rows = [(1, 1, 1), (2, 5, 2), (3, 6, 3), (4, 2, 4), (5, 3, 5), (6, 4, 6), (7, 7, 7), (8, 8, 8), (9, 9, 9), (10, 10, 10),
            (11, 11, 11), (12, 12, 12)]
    hs = [horse(u, f, c4=c, pop=p, waku=min(8, (u - 1) * 8 // 12 + 1)) for u, (f, c, p) in enumerate(rows, 1)]
    w = day_of(site, [dict(heads=12, horses=hs)])
    ready(client)
    d = bias.STORE.snapshot().data
    x = bias.analyze(d, bias.Query(**Q, min_n=0, min_e=0, hit_mode="top3")).result["rule7"][0]
    assert (x["n"], x["n_front"], x["verdict"]) == (3, 1, "フラット") and x["ratio"] == pytest.approx(1 / 3)
    text = page(client, "/bias?place=東京&sd=芝&going=良&hit=top3&min_n=0&min_e=0")
    tabs = _Tables(text).tables
    rule = next(tb for tb in tabs if tb[0][0][2].startswith("7割ルール"))
    assert [c for _t, _c, c in rule[0]] == ["7割ルール（3着以内）", "判定", "前の割合", "3着内（4角あり）", "うち前"]
    assert [c for _t, _c, c in rule[1]] == ["全体", "フラット", "33.3%", "3", "1"]
    body = re.sub(r'<textarea id="mdtext".*?</textarea>', "", text, flags=re.S)      # Markdown の中の同じ文を除く
    assert "4角の位置 = 頭数別の1/3（前 = 先頭 k 頭・後 = 最後の k 頭・中 = その間。k = 18頭 6・15〜17頭 5・11〜14頭 4・" \
           "6〜10頭 3。5頭以下・4角不明は対象外）" in body
    assert "差しバイアス発生レース：成立 0 R / 対象 1 R（0.0%）（差しバイアス成立 = 4角「後」の馬が1〜5着に2頭以上 かつ " \
           "1〜2着に1頭以上）" in body
    assert w is not None


def test_pace_is_one_value_per_race_even_when_the_rows_disagree(tmp_path):
    """レース印３ は同じレースの全馬で同じ値のはずだが、値が割れていても、そのレースで最初に値のある行の値にそろえる
    （空の行に pace*.csv の値を混ぜない）。そのレースに値が1つも無いときだけ pace*.csv で補う。"""
    hs = [horse(u, u, c4=u, pop=u, style="逃げ" if u == 1 else "先行") for u in range(1, 13)]
    w = day_of(tmp_path, [dict(heads=12, horses=[dict(h) for h in hs], pace_mark="S"),
                          dict(heads=12, horses=[dict(h) for h in hs], pace_mark="S"),
                          dict(heads=12, horses=[dict(h) for h in hs], pace_mark="H")])
    head, rows = base_rows(w.races)
    col, rid = head.index("レース印３"), head.index("レースID(新)")
    for row in rows:
        r, uma = row[rid][:16], int(row[rid][16:])
        if r == w.races[0]["rid16"]:
            row[col] = "" if uma <= 2 else " Ｈ "        # 1〜2番は空・3〜12番は H → レースは H系（pace*.csv の S は使わない）
        elif r == w.races[1]["rid16"]:
            row[col] = " SS " if uma <= 3 else "HHH"     # 割れている → 最初の行の値（S系）
        else:
            row[col] = ""                                # 全部空 → pace*.csv の H
    write_csv(tmp_path / "csv_files" / "全場_タイムM.csv", head, rows)
    d = w.load()
    got = {r: sorted(set(d.df.loc[d.df["rid16"] == r, "pace"])) for r in d.races["rid16"]}
    want = {w.races[0]["rid16"]: ["H系"], w.races[1]["rid16"]: ["S系"], w.races[2]["rid16"]: ["H系"]}
    assert got == want
    assert dict(zip(d.races["rid16"], d.races["pace"])) == {k: v[0] for k, v in want.items()}
    # 逃げ残りチェックのペース別も、そのレースの値で数える（各レースに逃げ1頭: S系 1・M 0・H系 2）
    r = bias.analyze(d, bias.Query(**Q, min_n=0, min_e=0, hit_mode="top3")).result
    assert [g["rows"][0]["n"] for g in r["nige"]["pace"]] == [1, 0, 2]
    assert [g["rows"][1]["n"] for g in r["nige"]["pace"]] == [3, 0, 6]          # 先行（逃げ除く前）= 4角2〜4番手


# ---------------------------------------------------------------------------
# 主要5指数の相対 O/E ＋ 重みつき z 値・対立軸バランス（2026-12-05）
# ---------------------------------------------------------------------------
EXT_STRIDE = {"先行": "senko", "追走": "tsuiso", "持久": "jikyu", "持続": "jizoku", "瞬発": "shunpatsu", "SAV": "sav"}
EXT_YASUI = {"安井_スピード": "speed", "安井_スタミナ": "stamina", "安井_パワー": "power", "安井_根性": "konjo",
             "安井_賢さ": "kashikosa", "安井_体力": "tairyoku"}


def write_ext_full(world, seed=5):
    """主要5指数がそろった外部指数: StridePlus の主5 ＋ SAV（形式B: 旧ID, 値, 順位）と 安井式の主5 ＋ 体力（形式A: 値。同値あり）。
    指数ごとに一部のレースはデータなし。戻り値: {指数: {レースID(新)18桁: 順位}}（出走した馬の、正しい順位）。"""
    rng = random.Random(seed)
    truth = {k: {} for k in list(EXT_STRIDE) + list(EXT_YASUI)}
    files = {k: [] for k in truth}
    for r in world.races:
        if r["surface"] == "障":
            continue
        hs, ran = r["horses"], world.started(r)
        for j, ind in enumerate(EXT_STRIDE):
            if (r["R"] + j) % 7 == 0:
                continue
            vals = rng.sample(range(20, 99), len(hs))
            order = sorted(vals, reverse=True)
            for h, v in zip(hs, vals):
                rid = f"{r['rid16']}{h['uma']:02d}"
                files[ind].append([ext_indices.old_id_from_new(rid), str(v), str(order.index(v) + 1)])
                if h in ran:
                    truth[ind][rid] = order.index(v) + 1
        for j, ind in enumerate(EXT_YASUI):
            if (r["R"] + 2 * j) % 9 == 0:
                continue
            vals = [rng.randint(1, 5) if ind == "安井_体力" else rng.randint(30, 45) for _ in hs]      # 同値（同順位）が出る
            order = sorted((v for h, v in zip(hs, vals) if h in ran), reverse=True)
            for h, v in zip(hs, vals):
                rid = f"{r['rid16']}{h['uma']:02d}"
                files[ind].append([rid, str(v)])
                if h in ran and len(set(order)) > 1:
                    truth[ind][rid] = order.index(v) + 1
    ext = world.root / "ext_indices"
    for ind, name in EXT_STRIDE.items():
        write_csv(ext / "StridePlus" / f"{name}_2026.csv", None, files[ind])
    for ind, name in EXT_YASUI.items():
        write_csv(ext / "yasui" / f"yasui_{name}" / f"20260401_yasui_{name}.csv", ["レースID(新)", "ワーク1"], files[ind])
    return truth


@pytest.fixture(scope="module")
def big5(tmp_path_factory):
    root = tmp_path_factory.mktemp("bias_big5")
    w = big_world(root, seed=23, days=14)
    ranks = write_ext_full(w)
    return w, w.load(), truth_horses(w, ranks)


def test_new_constants_follow_the_request():
    assert bias.STRIDE_PAIRS == N_PAIRS["stride"] and bias.YASUI_PAIRS == N_PAIRS["yasui"]
    assert bias.PAIRS == N_PAIRS["stride"] + N_PAIRS["yasui"]
    assert (bias.STRIDE_MAIN, bias.YASUI_MAIN) == (N_MAIN["stride"], N_MAIN["yasui"])
    assert (bias.STRIDE_REF, bias.YASUI_REF) == (N_REF["stride"], N_REF["yasui"])
    assert bias.IND_Z_MIN == 1.2 and bias.IND_GROUP_MIN == 3 and (bias.OE_HIGH, bias.OE_LOW) == (1.15, 0.85)
    assert bias.VERSION == 4                                           # 2026-12-05: ダートの短距離を 1400m までにした（3 → 4）
    assert bias.PAIR_TITLE == "対立軸バランス（重複なし：1〜3位かつ相手より上位）"
    assert [bias.short_name(x) for x in ("先行", "安井_スピード", "安井_根性")] == ["先行", "スピード", "根性"]
    assert bias.pair_key("先行", "瞬発") == "pair:先行>瞬発"


@pytest.mark.parametrize("hit", ["bias", "top3"])
@pytest.mark.parametrize("mode", ["match", "all"])
def test_relative_oe_z_and_pair_balance_match_a_naive_calculation(big5, mode, hit):
    """主要5指数がそろった世界で、全体倍率・相対 O/E・重みつき z・判定・対立軸バランス（各側の O/E・普段の率・比・判定・
    データレース数）が、1頭ずつ数える素朴な計算と同じ。最低母数は 0 と、既定（対象頭数 10・期待好走数 2.0）の両方。"""
    w, d, truth = big5
    seen = {}
    for qd in PARITY_QUERIES:
        for min_n, min_e in ((0, 0), (10, 2.0)):
            q = bias.Query(**qd, min_n=min_n, min_e=min_e, hit_mode=hit)
            res = bias.search(d, q)
            dates = sorted(x.date for x in res.exact_days)
            if not dates:
                continue
            weights = {dt: (1.0 if i % 2 == 0 else 0.5) for i, dt in enumerate(dates)}
            r = bias.analyze(d, q, picked=dates, weights=weights, mode=mode).result
            in_scope = [x for x in w.races if n_scope(x, q)]
            chosen = {x["rid16"] for x in in_scope if x["date"] in weights and (mode == "all" or n_match(x, q))}
            sel = [t for t in truth if t["race"]["rid16"] in chosen]
            assert (r["n_horses"], r["n_races"]) == (len(sel), len(chosen))
            nb = NBase(truth, hit, include_shinba=q.shinba and not q.tier)
            check_groups(r, sel, weights, nb, hit, len(chosen), min_n, min_e, seen)
    # 相対化した場合・しなかった場合・母数不足・対立軸の3つの判定のどれも通っている
    assert seen.get("relative", 0) >= 4 and seen.get("fallback", 0) >= 1, seen
    assert seen.get("row:平常", 0) and seen.get("row:母数不足", 0) and seen.get("pair:母数不足", 0), seen
    assert seen.get("row:有利", 0) and seen.get("row:不利", 0) and seen.get("changed", 0), seen     # 素の O/E と違う判定の行もある
    assert seen.get("pair:A寄り", 0) and seen.get("pair:B寄り", 0) and seen.get("pair:拮抗", 0), seen


def test_pair_baselines_follow_the_minimum_cell_size(big5, monkeypatch):
    """対立軸の各側の普段の率も、セルの最低頭数（BASELINE_MIN_N）に従って (芝ダ, 頭数帯) → 芝ダ → 芝ダの全馬 と広げる。"""
    w, d, truth = big5
    for min_cell in (1, 15, 40, 100000):
        monkeypatch.setattr(bias, "BASELINE_MIN_N", min_cell)
        for hit in ("bias", "top3"):
            q = bias.Query(**PARITY_QUERIES[0], min_n=0, min_e=0, hit_mode=hit)
            dates = sorted(x.date for x in bias.search(d, q).exact_days)
            weights = {dt: 1.0 for dt in dates}
            r = bias.analyze(d, q, picked=dates, weights=weights, mode="all").result
            chosen = {x["rid16"] for x in w.races if n_scope(x, q) and x["date"] in weights}
            sel = [t for t in truth if t["race"]["rid16"] in chosen]
            check_groups(r, sel, weights, NBase(truth, hit, min_n=min_cell), hit, len(chosen))
    # 普段の率の配列: その側の馬にだけ値があり、ほかは NaN。全部の組 × 2側がある
    base = d.baselines("top3")
    for pa, pb in bias.PAIRS:
        for x, y in ((pa, pb), (pb, pa)):
            arr = base.b[bias.pair_key(x, y)]
            side = d.pair[bias.pair_key(x, y)]
            assert not np.isnan(arr[side]).any() and np.isnan(arr[~side]).all()
        assert not (d.pair[bias.pair_key(pa, pb)] & d.pair[bias.pair_key(pb, pa)]).any()
    sel = bias.select(d, bias.search(d, bias.Query(**PARITY_QUERIES[0])))
    assert {"b_" + bias.pair_key(a, b) for a, b in bias.PAIRS} | {"b_" + bias.pair_key(b, a) for a, b in bias.PAIRS} <= set(sel.columns)


def hand_sel(horses, hit="top3"):
    """aggregate に直接渡す表（select の結果と同じ列）。horses = [dict(y, w, ranks={指数: 順位}, b={軸: 普段の率}, race, valid)]。
    12頭立て。普段の率の列（b_…）は、どれかの馬に値のある軸だけ（無い軸は aggregate がランダムの基準 3/12 を使う）。"""
    n = len(horses)
    cols = {"w": [float(h.get("w", 1.0)) for h in horses], "n": [12.0] * n, "y": [float(h["y"]) for h in horses],
            "valid": [bool(h.get("valid", True)) for h in horses], "hit_mode": [hit] * n,
            "rid16": [h.get("race", f"R{i // 12:05d}") for i, h in enumerate(horses)], "date": ["20260101"] * n,
            "c4": [np.nan] * n, "fin": [np.nan] * n, "style": [""] * n, "pace": [""] * n, "waku": [np.nan] * n, "tier": [""] * n,
            "quad": [""] * n, "vert": [""] * n, "sire": [""] * n, "bms": [""] * n, "p_all": [0.25] * n, "ctx_s": [0] * n,
            "ctx_ps": [0] * n, "p3": [float(h["y"]) for h in horses]}
    for ind in bias.INDICATORS:
        cols[bias.rank_col(ind)] = [float(h.get("ranks", {}).get(ind, np.nan)) for h in horses]
    for axis in sorted({k for h in horses for k in h.get("b", {})}):
        cols["b_" + axis] = [float(h.get("b", {}).get(axis, np.nan)) for h in horses]
    return pd.DataFrame(cols)


def group_horses(specs, names=None, others=9):
    """指数ごとの「1〜3位の馬」の集まり。specs = [(頭数, 好走数, 普段の率)]（names の順。4つ目に重みの並びを書ける）。
    その指数の順位は 1、同じグループのほかの指数の順位は others（データはあるが4位以下）。"""
    names = names or N_MAIN["stride"]
    out = []
    for name, sp in zip(names, specs):
        k, hits, b = sp[:3]
        ws = sp[3] if len(sp) > 3 else [1.0] * k
        for j in range(k):
            out.append({"y": 1 if j < hits else 0, "w": ws[j], "ranks": {m: (1 if m == name else others) for m in names},
                        "b": {"top:" + name: b}})
    return out


def rows_of(result, key="stride"):
    return {x["label"]: x for x in result[key]}


def test_a_uniformly_lifted_meeting_is_flat_in_relative_oe():
    """全体が 1.4 倍に底上げされた開催: 素の O/E は主要5指数とも 1.40（前は全部「有利」）。相対 O/E は 1.00・z は 0 で、
    「有利」は1つも出ない。全体倍率は 1.40（上位勢が好走しやすい開催）。"""
    r = bias.aggregate(hand_sel(group_horses([(100, 42, 0.3)] * 5)))
    meta = r["stride_meta"]
    assert meta["group_oe"] == pytest.approx(1.4) and meta["n_valid"] == 5 and meta["relative"] is True
    assert meta["comment"] == "上位勢が好走しやすい開催"
    for name in N_MAIN["stride"]:
        x = rows_of(r)[name]
        assert x["ok"] and x["oe"] == pytest.approx(1.4) and x["oe"] >= 1.2 and bias.verdict(x["oe"]) == "有利"
        assert x["rel_oe"] == pytest.approx(1.0) and x["z"] == pytest.approx(0.0, abs=1e-9) and x["verdict"] == "平常"
    assert [x["verdict"] for x in r["stride"]].count("有利") == 0
    # 丸め誤差で負の側に出たごく小さい z も「z=+0.00」と出す（「z=-0.00」にしない）
    assert [bias.rel_text(rows_of(r)[name]) for name in N_MAIN["stride"]] == ["1.00（z=+0.00）"] * 5
    # 行の、前からあるキーはそのまま（rel_oe・z が増えただけ）
    assert set(rows_of(r)["先行"]) == {"label", "n", "o", "e", "e_raw", "oe", "ok", "base_rate", "actual_rate", "verdict", "main",
                                     "nodata", "cover", "rel_oe", "z"}
    # 全体が 0.7 倍に沈んだ開催も同じ（素では全部「不利」・相対では平常）。全体倍率の読み方は 3通り
    low = bias.aggregate(hand_sel(group_horses([(100, 21, 0.3)] * 5)))
    assert low["stride_meta"]["group_oe"] == pytest.approx(0.7) and low["stride_meta"]["comment"] == "波乱寄り・上位勢が不振"
    assert all(bias.verdict(x["oe"]) == "不利" and x["verdict"] == "平常" for x in low["stride"][:5])
    flat = bias.aggregate(hand_sel(group_horses([(100, 30, 0.3)] * 5)))
    assert flat["stride_meta"]["comment"] == "普段どおり"
    assert [bias.group_comment(v) for v in (1.15, 1.1499, 0.85, 0.8501, None)] == [
        "上位勢が好走しやすい開催", "普段どおり", "波乱寄り・上位勢が不振", "普段どおり", ""]


def test_only_the_item_that_really_stands_out_is_favorable():
    """底上げ（ほかの4指数は素の O/E 1.40）の中で、先行だけ 2.10: 全体倍率 1.54・先行の相対 O/E 1.364・z 3.37 → 先行だけ「有利」。
    ほかの4指数は相対 0.909・z −0.84 で「平常」（素の O/E なら5つとも「有利」）。逆に1つだけ沈めば、それだけ「不利」。"""
    r = bias.aggregate(hand_sel(group_horses([(100, 63, 0.3)] + [(100, 42, 0.3)] * 4)))
    g = (2.1 + 1.4 * 4) / 5
    assert r["stride_meta"]["group_oe"] == pytest.approx(g) == pytest.approx(1.54)
    rows = rows_of(r)
    p = 0.3 * g                                                        # 底上げした普段の率 0.462
    assert rows["先行"]["rel_oe"] == pytest.approx(2.1 / 1.54)
    assert rows["先行"]["z"] == pytest.approx((63 - 100 * p) / math.sqrt(100 * p * (1 - p))) == pytest.approx(3.3695, abs=1e-3)
    assert rows["先行"]["verdict"] == "有利"
    for name in N_MAIN["stride"][1:]:
        assert rows[name]["rel_oe"] == pytest.approx(1.4 / 1.54) and rows[name]["verdict"] == "平常"
        assert rows[name]["z"] == pytest.approx((42 - 100 * p) / math.sqrt(100 * p * (1 - p))) and rows[name]["z"] < 0
        assert bias.verdict(rows[name]["oe"]) == "有利"
    # 1つだけ沈む（素の O/E 0.70。ほかは 1.40）: 全体倍率 1.26・相対 0.556・z は大きく負 → それだけ「不利」
    r = bias.aggregate(hand_sel(group_horses([(100, 42, 0.3)] * 4 + [(100, 21, 0.3)])))
    rows = rows_of(r)
    assert rows["瞬発"]["rel_oe"] == pytest.approx(0.7 / 1.26) and rows["瞬発"]["z"] < -1.2 and rows["瞬発"]["verdict"] == "不利"
    assert [rows[k]["verdict"] for k in N_MAIN["stride"][:4]] == ["平常"] * 4
    assert all(rows[k]["rel_oe"] == pytest.approx(1.4 / 1.26) for k in N_MAIN["stride"][:4])       # 1.111（1.15 未満）


def test_relative_oe_and_z_must_both_clear_their_thresholds():
    """相対 O/E だけ高くても件数が少なくて z が 1.2 に届かなければ「平常」。z だけ大きくても相対 O/E が 1.15 未満なら「平常」。"""
    # 先行は 20頭で好走 11（素 1.833・相対 1.233）。z = (11 − 8.92) / √4.94 = 0.936 < 1.2
    r = bias.aggregate(hand_sel(group_horses([(20, 11, 0.3)] + [(100, 42, 0.3)] * 4)))
    x = rows_of(r)["先行"]
    g = (11 / 6 + 5.6) / 5
    assert x["ok"] and x["rel_oe"] == pytest.approx((11 / 6) / g) and x["rel_oe"] >= 1.15
    assert x["z"] == pytest.approx((11 - 20 * 0.3 * g) / math.sqrt(20 * 0.3 * g * (1 - 0.3 * g))) and 0.9 < x["z"] < 1.2
    assert x["verdict"] == "平常"
    # 先行は 2000頭で好走 960（素 1.60・相対 1.111）。z は 4.3 だが相対 O/E が 1.15 に届かない
    r = bias.aggregate(hand_sel(group_horses([(2000, 960, 0.3)] + [(100, 42, 0.3)] * 4)))
    x = rows_of(r)["先行"]
    assert x["rel_oe"] == pytest.approx(1.6 / 1.44) and x["z"] > 4 and x["verdict"] == "平常"
    # 不利の側も同じ（相対 0.85 以下でも z が −1.2 より上なら平常）
    r = bias.aggregate(hand_sel(group_horses([(20, 6, 0.3)] + [(100, 42, 0.3)] * 4)))
    x = rows_of(r)["先行"]
    assert x["rel_oe"] <= 0.85 and -1.2 < x["z"] < 0 and x["verdict"] == "平常"
    # 境目（relative_verdict）
    rv = bias.relative_verdict
    assert rv(1.15, 1.2) == "有利" and rv(1.1499, 9.0) == "平常" and rv(9.0, 1.1999) == "平常"
    assert rv(0.85, -1.2) == "不利" and rv(0.8501, -9.0) == "平常" and rv(0.1, -1.1999) == "平常"
    assert rv(1.0, 0.0) == "平常" and rv(None, None) == "平常" and rv(1.3, -5.0) == "平常" and rv(0.5, 5.0) == "平常"


def test_weighted_variance_uses_squared_weights():
    """重み 1.0 と 0.5 が混ざるときの z: 期待は Σ w×p・分散は Σ w²×p×(1−p)（手計算と同じ）。"""
    ws = [1.0] * 50 + [0.5] * 50
    first = [dict(h) for h in group_horses([(100, 0, 0.3, ws)])]
    for j, h in enumerate(first):                                      # 重み 1.0 の馬 40頭・重み 0.5 の馬 20頭が好走
        h["y"] = 1 if j < 40 or 50 <= j < 70 else 0
    rest = group_horses([(100, 42, 0.3)] * 4, names=N_MAIN["stride"][1:])
    for h in first:
        h["ranks"] = {m: (1 if m == "先行" else 9) for m in N_MAIN["stride"]}
    for h in rest:
        h["ranks"]["先行"] = 9
    r = bias.aggregate(hand_sel(first + rest))
    x = rows_of(r)["先行"]
    assert x["o"] == pytest.approx(50.0) and x["e"] == pytest.approx(22.5) and x["oe"] == pytest.approx(50 / 22.5)
    g = (50 / 22.5 + 1.4 * 4) / 5
    p = 0.3 * g
    assert r["stride_meta"]["group_oe"] == pytest.approx(g)
    z = (50 - 75 * p) / math.sqrt((50 * 1.0 + 50 * 0.25) * p * (1 - p))        # Σ w = 75・Σ w² = 62.5
    assert x["z"] == pytest.approx(z) == pytest.approx(3.7513, abs=1e-3)
    assert x["z"] != pytest.approx((50 - 75 * p) / math.sqrt(75 * p * (1 - p)), abs=1e-3)         # Σ w で割った値ではない
    # 全部の馬の重みを 0.5 にしても、z は重み 1.0 のときと同じ（O も期待も標準偏差も半分になる）。
    # 40頭・好走 22: z = 1.323（有利）。分散を Σ w×p×(1−p) で数えると 0.936 で「平常」になってしまう
    for wt in (1.0, 0.5):
        r = bias.aggregate(hand_sel(group_horses([(40, 22, 0.3, [wt] * 40)] + [(100, 42, 0.3)] * 4)))
        x = rows_of(r)["先行"]
        g = (22 / 12 + 5.6) / 5
        p = 0.3 * g
        assert x["z"] == pytest.approx((22 - 40 * p) / math.sqrt(40 * p * (1 - p))) == pytest.approx(1.3235, abs=1e-3)
        assert x["rel_oe"] == pytest.approx((22 / 12) / g) and x["verdict"] == "有利"


def test_fewer_than_three_valid_main_indices_fall_back_to_the_raw_oe():
    """最低母数を満たす主要指数が2個以下なら、相対化しない（group_oe は None・判定は素の O/E・rel_oe と z は None）。
    3個あれば相対化する（母数不足の行は 母数不足 のまま）。"""
    two = group_horses([(100, 42, 0.3)] * 2, names=("先行", "瞬発"))          # ほかの3指数はデータなし
    r = bias.aggregate(hand_sel(two))
    assert r["stride_meta"]["group_oe"] is None and r["stride_meta"]["n_valid"] == 2 and r["stride_meta"]["relative"] is False
    rows = rows_of(r)
    for name in ("先行", "瞬発"):
        assert rows[name]["verdict"] == "有利" and rows[name]["rel_oe"] is None and rows[name]["z"] is None
    assert [rows[k]["verdict"] for k in ("追走", "持久", "持続")] == ["データなし"] * 3
    assert "3 個に満たない" in bias.group_text(r["stride_meta"]) and "素の O/E で判定" in bias.group_text(r["stride_meta"])
    # データはあるが、3指数は最低母数に届かない（5頭ずつ）→ 有効は2個 → やはり素の O/E
    r = bias.aggregate(hand_sel(group_horses([(100, 42, 0.3), (5, 5, 0.3), (5, 5, 0.3), (5, 5, 0.3), (100, 42, 0.3)])))
    rows = rows_of(r)
    assert r["stride_meta"]["group_oe"] is None and r["stride_meta"]["n_valid"] == 2
    assert rows["先行"]["verdict"] == "有利" and rows["追走"]["verdict"] == "母数不足" and rows["追走"]["rel_oe"] is None
    # 有効が3個（先行 2.10・持続 1.40・瞬発 1.40）: 全体倍率はその3個の平均。母数不足の行にも相対 O/E は付くが、判定は 母数不足
    r = bias.aggregate(hand_sel(group_horses([(100, 63, 0.3), (5, 5, 0.3), (5, 0, 0.3), (100, 42, 0.3), (100, 42, 0.3)])))
    rows, meta = rows_of(r), r["stride_meta"]
    g = (2.1 + 1.4 + 1.4) / 3
    assert meta["group_oe"] == pytest.approx(g) and meta["n_valid"] == 3 and meta["relative"] is True
    assert rows["先行"]["rel_oe"] == pytest.approx(2.1 / g) and rows["先行"]["verdict"] == "有利"
    assert rows["持続"]["verdict"] == "平常" and rows["持続"]["rel_oe"] == pytest.approx(1.4 / g)
    assert not rows["追走"]["ok"] and rows["追走"]["verdict"] == "母数不足" and rows["追走"]["rel_oe"] == pytest.approx((5 / 1.5) / g)
    assert rows["持久"]["verdict"] == "母数不足" and rows["持久"]["rel_oe"] == pytest.approx(0.0)
    # 全部の指数の好走が 0（全体倍率 0）: 割れないので相対化しない。素の O/E 0 で「不利」
    r = bias.aggregate(hand_sel(group_horses([(100, 0, 0.3)] * 5)))
    assert r["stride_meta"]["group_oe"] == 0.0 and r["stride_meta"]["relative"] is False
    assert all(x["verdict"] == "不利" and x["rel_oe"] is None and x["z"] is None for x in r["stride"][:5])
    assert "相対化せず" in bias.group_text(r["stride_meta"])
    # 相対化したグループに「データなし」の主要指数が混ざる（主要5指数のうち4つだけ取り込んだ）: その行は データなし のまま
    r = bias.aggregate(hand_sel(group_horses([(100, 63, 0.3)] + [(100, 42, 0.3)] * 3, names=N_MAIN["stride"][:4])))
    rows, meta = rows_of(r), r["stride_meta"]
    g = (2.1 + 1.4 * 3) / 4
    assert meta["relative"] is True and meta["n_valid"] == 4 and meta["group_oe"] == pytest.approx(g)
    assert rows["瞬発"]["nodata"] and rows["瞬発"]["verdict"] == "データなし" and rows["瞬発"]["rel_oe"] is None and rows["瞬発"]["z"] is None
    assert rows["先行"]["rel_oe"] == pytest.approx(2.1 / g) and rows["先行"]["verdict"] == "有利"
    # 相対化したグループに「データはあるが O/E の出ない」行が混ざる（1〜3位の馬が全部 対象外／普段の率の合計が 0）:
    # 例外にならず 母数不足・rel_oe と z は None（表示は空）
    hs = group_horses([(100, 42, 0.3)] * 3 + [(20, 0, 0.3), (20, 5, 0.0)])
    for h in hs:
        if h["ranks"]["持続"] == 1:
            h["valid"] = False
    r = bias.aggregate(hand_sel(hs, hit="bias"))
    rows, meta = rows_of(r), r["stride_meta"]
    assert meta["relative"] is True and meta["n_valid"] == 3 and meta["group_oe"] == pytest.approx(1.4)
    for name in ("持続", "瞬発"):
        x = rows[name]
        assert not x["nodata"] and x["oe"] is None and x["verdict"] == "母数不足" and x["rel_oe"] is None and x["z"] is None
        assert bias.rel_text(x) == ""
    assert (rows["持続"]["n"], rows["瞬発"]["n"], rows["瞬発"]["e"]) == (0, 20, 0.0)


def test_reference_indices_keep_the_raw_oe_verdict_and_groups_are_independent():
    """参考指数（SAV など）は、主要5指数が相対化されても素の O/E の判定のまま（rel_oe・z は None）。
    StridePlus と 安井式は別々に相対化する（片方の底上げが、もう片方の全体倍率に入らない）。"""
    names = N_MAIN["stride"] + ("SAV",)
    hs = group_horses([(100, 42, 0.3)] * 5 + [(100, 42, 0.3)], names=names)
    hs += group_horses([(100, 30, 0.3)] * 4 + [(100, 45, 0.3)], names=N_MAIN["yasui"])
    hs += group_horses([(100, 15, 0.3)], names=("安井_体力",))
    r = bias.aggregate(hand_sel(hs))
    s, y = rows_of(r), rows_of(r, "yasui")
    assert s["SAV"]["oe"] == pytest.approx(1.4) and s["SAV"]["verdict"] == "有利" and s["SAV"]["rel_oe"] is None and s["SAV"]["z"] is None
    assert not s["SAV"]["main"] and [s[k]["verdict"] for k in N_MAIN["stride"]] == ["平常"] * 5
    assert r["stride_meta"]["group_oe"] == pytest.approx(1.4)
    assert r["yasui_meta"]["group_oe"] == pytest.approx((1.0 * 4 + 1.5) / 5) and r["yasui_meta"]["comment"] == "普段どおり"
    assert y["安井_賢さ"]["rel_oe"] == pytest.approx(1.5 / 1.1) and y["安井_賢さ"]["verdict"] == "有利"
    assert [y[k]["verdict"] for k in N_MAIN["yasui"][:4]] == ["平常"] * 4
    assert y["安井_体力"]["oe"] == pytest.approx(0.5) and y["安井_体力"]["verdict"] == "不利" and y["安井_体力"]["rel_oe"] is None
    assert [x["label"] for x in r["stride"]] == list(N_MAIN["stride"] + N_REF["stride"])
    assert [x["label"] for x in r["yasui"]] == list(N_MAIN["yasui"] + N_REF["yasui"])


def test_z_clips_the_lifted_rate_and_is_zero_without_variance():
    """底上げした普段の率は 1 で頭打ち（clip）。分散が 0（全部の馬の率が 1 か 0）なら z は 0.0 で、判定は「平常」。
    普段の率の無い馬（NaN）は z の対象に入れない。"""
    r = bias.aggregate(hand_sel(group_horses([(100, 100, 0.5)] + [(100, 100, 0.9)] * 4)))
    rows = rows_of(r)
    g = (2.0 + (1 / 0.9) * 4) / 5
    assert r["stride_meta"]["group_oe"] == pytest.approx(g) and 0.9 * g > 1
    for name in N_MAIN["stride"][1:]:
        assert rows[name]["z"] == 0.0 and rows[name]["rel_oe"] == pytest.approx((1 / 0.9) / g) and rows[name]["verdict"] == "平常"
    p = 0.5 * g
    assert rows["先行"]["z"] == pytest.approx((100 - 100 * p) / math.sqrt(100 * p * (1 - p))) and rows["先行"]["verdict"] == "有利"
    # _Arrays.zscore: 普段の率が NaN の馬・対象でない馬（valid でない）は数えない
    hs = group_horses([(10, 6, 0.3)], names=("先行",))
    hs[0]["b"] = {"top:先行": float("nan")}
    hs[1]["valid"] = False
    a = bias._Arrays(hand_sel(hs), 0, 0)
    z = a.zscore(a.top("先行"), a.bcol("top:先行"), 1.5)
    assert z == pytest.approx((4 - 8 * 0.45) / math.sqrt(8 * 0.45 * 0.55))
    assert a.zscore(np.zeros(10, dtype=bool), a.bcol("top:先行"), 1.5) == 0.0
    # 頭打ちになった馬（普段の率 0.7 × 1.5 > 1）は、分散には入らないが分子には入る: 好走しなければ1頭につき −重み。
    # （頭打ちの馬を分子から外す計算なら 0.0・頭打ちにしない計算なら別の値になる）
    lifted = [{"y": y, "ranks": {"先行": 1}, "b": {"top:先行": 0.7}} for y in (0,) * 10]
    a = bias._Arrays(hand_sel(group_horses([(100, 45, 0.3)], names=("先行",)) + lifted), 0, 0)
    assert a.zscore(a.top("先行"), a.bcol("top:先行"), 1.5) == pytest.approx(-10 / math.sqrt(100 * 0.45 * 0.55)) == pytest.approx(-2.0101, abs=1e-4)
    for h in lifted[:5]:
        h["y"] = 1                                                      # 半分が好走 → −5
    a = bias._Arrays(hand_sel(group_horses([(100, 45, 0.3)], names=("先行",)) + lifted), 0, 0)
    assert a.zscore(a.top("先行"), a.bcol("top:先行"), 1.5) == pytest.approx(-5 / math.sqrt(100 * 0.45 * 0.55))
    # aggregate を通しても同じ式で、判定まで変わる（頭打ちの10頭が全部凡走 → 不利）
    hs = group_horses([(100, 42, 0.3)] + [(100, 45, 0.3)] * 4)
    hs += [{"y": 0, "ranks": {m: (1 if m == "先行" else 9) for m in N_MAIN["stride"]}, "b": {"top:先行": 0.8}} for _ in range(10)]
    r = bias.aggregate(hand_sel(hs))
    g = (42 / 38 + 1.5 * 4) / 5
    p = 0.3 * g
    x = rows_of(r)["先行"]
    assert r["stride_meta"]["group_oe"] == pytest.approx(g) and 0.8 * g > 1 and x["n"] == 110
    assert x["rel_oe"] == pytest.approx((42 / 38) / g)
    assert x["z"] == pytest.approx((42 - (100 * p + 10)) / math.sqrt(100 * p * (1 - p))) == pytest.approx(-2.1498, abs=1e-4)
    assert x["verdict"] == "不利"


def test_pair_sides_are_exclusive_and_ties_belong_to_neither():
    ra = [1, 2, 3, 3, 4, 1, np.nan, 2, 5, 1]
    rb = [2, 2, 1, 3, 1, np.nan, 1, 9, 4, 1]
    both, a, b = bias.pair_masks(ra, rb)
    assert both.tolist() == [True, True, True, True, True, False, False, True, True, True]
    assert a.tolist() == [True, False, False, False, False, False, False, True, False, False]      # 1位<2位・2位<9位
    assert b.tolist() == [False, False, True, False, True, False, False, False, False, False]      # 1位<3位・1位<4位
    assert not (a & b).any()
    # 同順位（2-2・3-3・1-1）はどちらにも入らない。片方の順位が無い馬も入らない。相手より上でも4位以下（5 と 4）は入らない
    rng = np.random.default_rng(3)
    ra = rng.integers(1, 9, 5000).astype(float)
    rb = rng.integers(1, 9, 5000).astype(float)
    ra[rng.random(5000) < 0.1] = np.nan
    both, a, b = bias.pair_masks(ra, rb)
    assert not (a & b).any() and not (a | b)[ra == rb].any() and not (a | b)[~both].any()
    for i in range(5000):
        want_a = not np.isnan(ra[i]) and not np.isnan(rb[i]) and ra[i] <= 3 and ra[i] < rb[i]
        want_b = not np.isnan(ra[i]) and not np.isnan(rb[i]) and rb[i] <= 3 and rb[i] < ra[i]
        assert (bool(a[i]), bool(b[i])) == (want_a, want_b)


def test_pair_verdict_ratio_boundaries_and_zero_division():
    row = lambda oe, ok=True: {"ok": ok, "oe": oe}                     # noqa: E731
    pv = bias.pair_verdict
    assert pv("先行", "瞬発", row(1.15), row(1.0)) == (pytest.approx(1.15), "先行寄り")
    assert pv("先行", "瞬発", row(1.1499), row(1.0)) == (pytest.approx(1.1499), "拮抗")
    assert pv("先行", "瞬発", row(1.0), row(1.15)) == (pytest.approx(1 / 1.15), "瞬発寄り")
    assert pv("先行", "瞬発", row(1.0), row(1.1499)) == (pytest.approx(1 / 1.1499), "拮抗")
    assert pv("先行", "瞬発", row(1.0), row(1.0)) == (pytest.approx(1.0), "拮抗")
    assert pv("先行", "瞬発", row(2.0), row(0.5)) == (pytest.approx(4.0), "先行寄り")
    assert pv("先行", "瞬発", row(0.0), row(0.5)) == (pytest.approx(0.0), "瞬発寄り")
    # 片方でも最低母数に届かなければ 母数不足（比も出さない）
    assert pv("先行", "瞬発", row(2.0, False), row(0.5)) == (None, "母数不足")
    assert pv("先行", "瞬発", row(2.0), row(0.5, False)) == (None, "母数不足")
    assert pv("先行", "瞬発", row(None, False), row(None, False)) == (None, "母数不足")
    # B優位の O/E が 0: 比は出せない。A優位が正なら A寄り・両方 0 なら 拮抗
    assert pv("先行", "瞬発", row(0.4), row(0.0)) == (None, "先行寄り")
    assert pv("先行", "瞬発", row(0.0), row(0.0)) == (None, "拮抗")
    # 安井式は 安井_ を付けない名前で
    assert pv("安井_スピード", "安井_スタミナ", row(1.5), row(1.0)) == (pytest.approx(1.5), "スピード寄り")
    assert pv("安井_スピード", "安井_スタミナ", row(1.0), row(1.5))[1] == "スタミナ寄り"
    assert bias.pair_verdict_text({"verdict": "先行寄り", "ratio": 1.324}) == "先行寄り（比 1.32）"
    assert bias.pair_verdict_text({"verdict": "母数不足", "ratio": None}) == "母数不足"
    # 比がちょうど 0.87 は 拮抗（境目は 1÷1.15 = 0.8696…）。説明の文の境目は式つきで書く
    assert pv("先行", "瞬発", row(0.87), row(1.0)) == (pytest.approx(0.87), "拮抗")
    assert pv("先行", "瞬発", row(0.8695), row(1.0)) == (pytest.approx(0.8695), "瞬発寄り")
    assert bias.pair_low_text() == "0.87（1÷1.15）"
    # z・相対 O/E の表示（符号つき小数2桁。丸めて 0 になる値は +0.00）
    assert (bias.z_text(1.416), bias.z_text(-1.416), bias.z_text(-0.5), bias.z_text(0.0)) == ("z=+1.42", "z=-1.42", "z=-0.50", "z=+0.00")
    assert bias.z_text(-1e-15) == bias.z_text(-0.0) == bias.z_text(-0.004) == "z=+0.00" and bias.z_text(-0.0051) == "z=-0.01"
    assert bias.z_text(None) == "" and bias.z_text(float("nan")) == "" and bias.z_text(float("inf")) == ""
    assert bias.rel_text({"rel_oe": 1.214, "z": 1.416}) == "1.21（z=+1.42）"
    assert bias.rel_text({"rel_oe": 0.556, "z": -3.2}) == "0.56（z=-3.20）"
    assert bias.rel_text({"rel_oe": None, "z": None}) == ""


def pair_horses(k, hits, ra, rb, b, a="先行", bname="瞬発", side=None):
    key = bias.pair_key(a, bname) if side != "b" else bias.pair_key(bname, a)
    return [{"y": 1 if j < hits else 0, "ranks": {a: ra, bname: rb}, "b": {key: b}} for j in range(k)]


def test_pair_balance_rows_from_a_hand_made_table():
    """対立軸の2つの側は重ならない馬の集まりで、普段の率はそれぞれの側の列（b_pair:…）。両方の指数が1〜3位の馬も、
    順位が上のほうの側にだけ入る（同順位はどちらにも入らない）。"""
    hs = pair_horses(40, 24, 1, 5, 0.4)                                 # 先行優位: 40頭・好走 24・普段 0.4 → O/E 1.5
    hs += pair_horses(40, 8, 6, 2, 0.4, side="b")                       # 瞬発優位: 40頭・好走 8 → O/E 0.5
    hs += pair_horses(30, 30, 2, 2, 0.4)                                # 同順位（両方2位）: どちらにも入らない
    hs += pair_horses(20, 20, 2, 3, 0.5)                                # 両方1〜3位でも、先行が上 → 先行優位だけ
    hs += [{"y": 1, "ranks": {"先行": 1}, "b": {}} for _ in range(25)]     # 瞬発の順位が無い馬: 対象外
    hs += pair_horses(10, 10, 5, 4, 0.4, side="b")                      # 瞬発が上でも4位: どちらにも入らない
    sel = hand_sel(hs)
    sel["rid16"] = [f"R{i // 10:04d}" for i in range(len(sel))]
    r = bias.aggregate(sel)
    p = r["stride_meta"]["pairs"][0]
    assert (p["a_name"], p["b_name"], p["label"]) == ("先行", "瞬発", "先行 vs 瞬発")
    assert (p["a"]["label"], p["a"]["n"], p["a"]["o"], p["a"]["e"]) == ("先行優位", 60, 44.0, pytest.approx(40 * 0.4 + 20 * 0.5))
    assert (p["b"]["label"], p["b"]["n"], p["b"]["o"], p["b"]["e"]) == ("瞬発優位", 40, 8.0, pytest.approx(16.0))
    assert p["ratio"] == pytest.approx((44 / 26) / 0.5) and p["verdict"] == "先行寄り"
    # データレース数 = 両方の順位がある馬が1頭でもいるレース（10頭ずつ 17R。片方だけの25頭は 14〜16R目で、16R目は半分が両方あり）
    assert p["cover"] == (15, 17)
    # ほかの組（持久 vs 瞬発・先行 vs 追走）は片方のデータが無い → 0頭・母数不足・データあり 0R
    for q in r["stride_meta"]["pairs"][1:]:
        assert (q["a"]["n"], q["b"]["n"], q["verdict"], q["ratio"], q["cover"]) == (0, 0, "母数不足", None, (0, 17))
    assert [q["label"] for q in r["yasui_meta"]["pairs"]] == ["スピード vs スタミナ", "スタミナ vs 根性", "スピード vs パワー"]
    # データのある指数（indicators）だけの順位の列を持つ表でも同じ（データの無い指数の列は読まない）
    slim = sel.drop(columns=[bias.rank_col(i) for i in bias.INDICATORS if i not in ("先行", "瞬発")])
    r2 = bias.aggregate(slim, indicators=["先行", "瞬発"])
    assert r2["stride_meta"]["pairs"][0]["a"] == p["a"] and r2["stride_meta"]["pairs"][0]["cover"] == (15, 17)
    for q in r2["stride_meta"]["pairs"][1:] + r2["yasui_meta"]["pairs"]:
        assert (q["a"]["n"], q["b"]["n"], q["verdict"], q["ratio"], q["cover"]) == (0, 0, "母数不足", None, (0, 17))
    # 逆向き・拮抗・0 除算
    rev = bias.aggregate(hand_sel(pair_horses(40, 8, 1, 5, 0.4) + pair_horses(40, 24, 6, 2, 0.4, side="b")))
    assert rev["stride_meta"]["pairs"][0]["verdict"] == "瞬発寄り" and rev["stride_meta"]["pairs"][0]["ratio"] == pytest.approx(1 / 3)
    even = bias.aggregate(hand_sel(pair_horses(40, 18, 1, 5, 0.4) + pair_horses(40, 16, 6, 2, 0.4, side="b")))
    assert even["stride_meta"]["pairs"][0]["verdict"] == "拮抗" and even["stride_meta"]["pairs"][0]["ratio"] == pytest.approx(18 / 16)
    zero = bias.aggregate(hand_sel(pair_horses(40, 8, 1, 5, 0.4) + pair_horses(40, 0, 6, 2, 0.4, side="b")))
    assert (zero["stride_meta"]["pairs"][0]["verdict"], zero["stride_meta"]["pairs"][0]["ratio"]) == ("先行寄り", None)
    none = bias.aggregate(hand_sel(pair_horses(40, 0, 1, 5, 0.4) + pair_horses(40, 0, 6, 2, 0.4, side="b")))
    assert (none["stride_meta"]["pairs"][0]["verdict"], none["stride_meta"]["pairs"][0]["ratio"]) == ("拮抗", None)
    short = bias.aggregate(hand_sel(pair_horses(40, 24, 1, 5, 0.4) + pair_horses(5, 1, 6, 2, 0.4, side="b")))
    assert (short["stride_meta"]["pairs"][0]["verdict"], short["stride_meta"]["pairs"][0]["ratio"]) == ("母数不足", None)
    # 安井式の組は、普段の率の列の名前は 安井_ つき・表示は 安井_ なし
    ys = bias.aggregate(hand_sel(pair_horses(40, 24, 1, 5, 0.4, "安井_スピード", "安井_スタミナ")
                                 + pair_horses(40, 8, 6, 2, 0.4, "安井_スピード", "安井_スタミナ", side="b")))
    y0 = ys["yasui_meta"]["pairs"][0]
    assert (y0["a_name"], y0["b_name"], y0["a"]["label"], y0["b"]["label"]) == ("安井_スピード", "安井_スタミナ", "スピード優位", "スタミナ優位")
    assert y0["verdict"] == "スピード寄り" and y0["a"]["e"] == pytest.approx(16.0) and y0["ratio"] == pytest.approx(3.0)


def test_pair_baselines_come_from_all_history(tmp_path):
    """対立軸の各側の普段の率は全期間の実績。先行 1〜3位 = 馬番 1・2・3、瞬発 1〜3位 = 馬番 1・4・5 → 先行優位 = 2・3、
    瞬発優位 = 4・5（馬番 1 は両方 1位の同順位で、どちらにも入らない）。全期間ではどちらの側も 120頭中 60頭が3着内（0.5）。
    重 の日は 先行優位が2頭とも・良 の日は 瞬発優位が多い → 重 = 先行寄り（瞬発優位の O/E は 0）・良 = 瞬発寄り・全部 = 拮抗。"""
    days = day_list(60)
    specs = []
    for i, dt in enumerate(days):
        if i < 20:
            specs.append(dict(date=dt, going="重", placed=(2, 3, 7), sen=(1, 2, 3), shun=(1, 4, 5)))
        else:
            specs.append(dict(date=dt, going="良", placed=(4, 5, 2) if i % 2 == 0 else (4, 8, 9), sen=(1, 2, 3), shun=(1, 4, 5)))
    d = scripted_world(tmp_path, specs).load()
    base = d.baselines("top3")
    uma = d.df["uma"].to_numpy()
    for key, members in (("pair:先行>瞬発", (2, 3)), ("pair:瞬発>先行", (4, 5))):
        arr = base.b[key]
        assert d.pair[key].tolist() == np.isin(uma, members).tolist()
        assert arr[np.isin(uma, members)] == pytest.approx(0.5) and np.isnan(arr[~np.isin(uma, members)]).all()
    get = lambda goings: bias.analyze(d, bias.Query(place="東京", surface="芝", goings=goings, hit_mode="top3")).result   # noqa: E731
    heavy = get(("重",))["stride_meta"]["pairs"][0]
    assert (heavy["a"]["n"], heavy["a"]["o"], heavy["a"]["base_rate"], heavy["a"]["oe"]) == (40, 40.0, pytest.approx(0.5), pytest.approx(2.0))
    assert (heavy["b"]["n"], heavy["b"]["o"], heavy["b"]["oe"]) == (40, 0.0, pytest.approx(0.0))
    assert (heavy["ratio"], heavy["verdict"], heavy["cover"]) == (None, "先行寄り", (20, 20))
    good = get(("良",))["stride_meta"]["pairs"][0]
    assert (good["a"]["n"], good["a"]["oe"], good["b"]["oe"]) == (80, pytest.approx(0.5), pytest.approx(1.5))
    assert good["ratio"] == pytest.approx(1 / 3) and good["verdict"] == "瞬発寄り"
    both = get(("良", "重"))["stride_meta"]["pairs"][0]
    assert both["ratio"] == pytest.approx(1.0) and both["verdict"] == "拮抗" and both["a"]["n"] == both["b"]["n"] == 120
    # 素の「1〜3位」の表では、馬番 1（両方 1位）が両方の指数に数えられている（60頭ずつ）。対立軸では 40頭ずつで重ならない
    r = get(("重",))
    assert stride_row(r, "先行")["n"] == stride_row(r, "瞬発")["n"] == 60
    # 主要指数は2つだけなので、相対化はしない（素の O/E で判定）
    assert r["stride_meta"]["group_oe"] is None and r["stride_meta"]["n_valid"] == 2
    assert stride_row(r, "先行")["rel_oe"] is None and stride_row(r, "先行")["verdict"] == bias.verdict(stride_row(r, "先行")["oe"])
    md = bias.to_markdown(bias.analyze(d, bias.Query(place="東京", surface="芝", goings=("重",), hit_mode="top3")))
    assert "- 主要5指数の全体倍率: —（最低母数を満たす主要指数が 2 個で 3 個に満たないので、相対化せず素の O/E で判定）" in md
    assert "| 先行 vs 瞬発 | 先行優位 | 40 | 40.0 | 20.00 | 50.0% | 100.0% | 2.00 | 先行寄り | 20/20R |" in md
    assert "| 先行 vs 瞬発 | 瞬発優位 | 40 | 0.0 | 20.00 | 50.0% | 0.0% | 0.00 |  |  |" in md
    assert "| 持久 vs 瞬発 | 持久優位 | 0 | 0.0 | 0.00 |  |  |  | 母数不足 | 0/20R |" in md


def outside_textarea(text):
    """画面の HTML から Markdown の textarea の中身を除いたもの（Markdown に同じ文字があっても、画面の確認にならないように）。"""
    return re.sub(r"<textarea[^>]*>.*?</textarea>", "", text, flags=re.S)


def test_page_and_markdown_show_the_group_ratio_relative_oe_and_pair_balance(client, site):
    w = big_world(site, seed=23, days=14)
    write_ext_full(w)
    ready(client)
    data = bias.STORE.snapshot().data
    for hit, word in (("bias", "好走数"), ("top3", "3着内")):
        text = page(client, SEARCH + f"&hit={hit}")
        body = outside_textarea(text)
        an = bias.analyze(data, bias.Query(place="東京", surface="芝", goings=bias.GOINGS, hit_mode=hit))
        r = an.result
        md = bias.to_markdown(an)
        assert html.unescape(re.search(r"<textarea[^>]*>(.*?)</textarea>", text, flags=re.S).group(1)) == md
        tabs = _Tables(body).tables
        ind_tabs = [tb for tb in tabs if tb[0][0][2] == "指数"]
        pair_tabs = [tb for tb in tabs if tb[0][0][2] == "対立軸"]
        assert len(ind_tabs) == 2 and len(pair_tabs) == 2
        assert body.count("<h2 style=\"margin-top:12px\">対立軸バランス（重複なし：1〜3位かつ相手より上位）</h2>") == 2
        assert md.count("### 対立軸バランス（重複なし：1〜3位かつ相手より上位）") == 2
        for key, itab, ptab in zip(("stride", "yasui"), ind_tabs, pair_tabs):
            meta = r[key + "_meta"]
            assert meta["relative"] and meta["n_valid"] == 5                    # この世界は主要5指数がそろっている
            line = f"主要5指数の全体倍率: {bias.fmt(meta['group_oe'], 2)}（{meta['comment']}）"
            assert line == bias.group_text(meta) and line in body and f"- {line}" in md
            assert [x for _t, _c, x in itab[0]] == ["指数", "対象頭数", word, "期待値", "普段の率", "今回率", "O/E", "相対O/E", "判定", "データ"]
            assert len(itab) == 1 + len(r[key])
            for x, row in zip(r[key], itab[1:]):
                cells = [c for _t, _c, c in row]
                name = x["label"] + ("" if x["main"] else "参考")
                assert cells[0] == name
                if x["nodata"]:
                    assert cells[1] == "データなし" and row[1][1] == 8
                    continue
                rel = (bias.fmt(x["rel_oe"], 2) + bias.z_text(x["z"])) if x["rel_oe"] is not None else ("—" if x["main"] else "")
                assert cells[1:9] == [str(x["n"]), bias.fmt(x["o"]), bias.fmt(x["e"], 2), bias.pct(x["base_rate"]),
                                      bias.pct(x["actual_rate"]), bias.fmt(x["oe"], 2), rel, x["verdict"]]
                assert x["main"] == (x["rel_oe"] is not None)
                md_rel = "" if x["rel_oe"] is None else f"{bias.fmt(x['rel_oe'], 2)}（{bias.z_text(x['z'])}）"
                assert (f"| {x['label']}{'' if x['main'] else '（参考）'} | {x['n']} | {bias.fmt(x['o'])} | {bias.fmt(x['e'], 2)} | "
                        f"{bias.pct(x['base_rate'])} | {bias.pct(x['actual_rate'])} | {bias.fmt(x['oe'], 2)} | {md_rel} | "
                        f"{x['verdict']} | {x['cover'][0]}/{x['cover'][1]}R |") in md
            assert [x for _t, _c, x in ptab[0]] == ["対立軸", "側", "対象頭数", word, "期待値", "普段の率", "今回率", "O/E", "対立判定",
                                                    "データレース数"]
            assert len(ptab) == 1 + 2 * len(meta["pairs"])
            for i, p in enumerate(meta["pairs"]):
                for j, x in enumerate((p["a"], p["b"])):
                    cells = [c for _t, _c, c in ptab[1 + 2 * i + j]]
                    nums = [str(x["n"]), bias.fmt(x["o"]), bias.fmt(x["e"], 2), bias.pct(x["base_rate"]), bias.pct(x["actual_rate"]),
                            bias.fmt(x["oe"], 2)]
                    v = bias.pair_verdict_text(p)
                    cover = f"データあり {p['cover'][0]} R / 全 {p['cover'][1]} R"
                    assert cells == [p["label"] if j == 0 else "", x["label"]] + nums + ([v, cover] if j == 0 else ["", ""])
                    assert ("| " + " | ".join([p["label"], x["label"]] + nums
                                              + ([v, f"{p['cover'][0]}/{p['cover'][1]}R"] if j == 0 else ["", ""])) + " |") in md
        assert f"| 指数 | 対象頭数 | {word} | 期待値 | 普段の率 | 今回率 | O/E | 相対O/E | 判定 | データ |" in md
        assert "相対O/E（= O/E ÷ 主要5指数の全体倍率）が 1.15 以上 かつ z が 1.2 以上で 有利、0.85 以下 かつ z が −1.2 以下で 不利" in md
        # z は相対 O/E と同じセルの中に小さく（z=+1.42 の形）
        assert re.search(r'<td class="num rel">\d+\.\d\d<span class="zval">z=[+-]\d+\.\d\d</span></td>', body)
    # ガイド（数値の見方）
    for line in ("<b>StridePlus・安井式の主要5指数（相対O/E と z）</b>", "<b>相対O/E = O/E ÷ 全体倍率</b>",
                 "<b>相対O/E が 1.15 以上 かつ z が 1.2 以上 = 有利</b>、<b>0.85 以下 かつ z が −1.2 以下 = 不利</b>、それ以外は平常です",
                 "最低母数を満たす主要指数が 3 項目に満たないときと、参考指数は、素の O/E で判定します。",
                 "<b>対立軸バランス</b>: 逆向きの能力の組（先行 vs 瞬発 など）を、「1〜3位 かつ 相手の指数より順位が上」の馬どうしで比べます。",
                 "<b>A優位の O/E ÷ B優位の O/E</b> が 1.15 以上なら「A寄り」、0.87（1÷1.15） 以下なら「B寄り」、その間は「拮抗」。",
                 "対立判定 = A優位の O/E ÷ B優位の O/E が 1.15 以上なら A寄り・0.87（1÷1.15） 以下なら B寄り・その間は 拮抗</div>"):
        assert line in body, line
    assert "0.87 以下" not in body and "0.87 以下" not in md
    assert md.count("（各組の2つの指数の順位が両方ある馬が対象。A優位 = A が1〜3位 かつ A の順位 < B の順位（同順位はどちらにも入れない）。"
                    "比 = A優位の O/E ÷ B優位の O/E。1.15 以上 = A寄り・0.87（1÷1.15） 以下 = B寄り・その間 = 拮抗）") == 2
    # /bias.md も同じ Markdown
    got = client.get("/bias.md?place=東京&sd=芝&going=良&going=稍&going=重&going=不&hit=top3")
    assert got.status_code == 200 and got.get_data(as_text=True) == md


def test_page_says_when_the_group_cannot_be_made_relative(client, site):
    """主要指数が2つしか無いデータ（先行・瞬発）では、全体倍率の行に「相対化せず素の O/E で判定」と出し、相対O/E の欄は「—」。"""
    w = big_world(site)
    write_ext(w)
    ready(client)
    body = outside_textarea(page(client, SEARCH + "&hit=top3"))
    assert "主要5指数の全体倍率: —（最低母数を満たす主要指数が 2 個で 3 個に満たないので、相対化せず素の O/E で判定）" in body
    assert "主要5指数の全体倍率: —（最低母数を満たす主要指数が 1 個で 3 個に満たないので、相対化せず素の O/E で判定）" in body
    tabs = _Tables(body).tables
    stride = next(tb for tb in tabs if tb[0][0][2] == "指数")
    row = next(r for r in stride[1:] if r[0][2] == "先行")
    assert row[7][2] == "—" and 'class="zval"' not in body
    pair = next(tb for tb in tabs if tb[0][0][2] == "対立軸")
    assert [r[0][2] for r in pair[1:]] == ["先行 vs 瞬発", "", "持久 vs 瞬発", "", "先行 vs 追走", ""]
    assert [r[8][2] for r in pair[1:]][2::2] == ["母数不足", "母数不足"]             # データの無い組
