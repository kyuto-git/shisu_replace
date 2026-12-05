"""馬場バイアス調査（/bias）のデータ・検索・集計・Markdown。Flask に依らない（画面は shisu/bias_web.py）。

「今日の馬場に似た過去の開催日」を気象・馬場の値で探し、その日のレースで好走した馬の偏り（O/E）を、
脚質・枠・外部指数の上位・騎手の象限・血統と、その掛け合わせで出す。

好走の定義（Query.hit_mode。2026-12-03〜）:
  bias（既定・バイアス好走）: 人気の分かる馬だけが対象。1番人気は2着以内・2番人気は3着以内・3番人気以下は 5着以内かつ
        着順 ≦ 人気。ただし 3番人気以下で4角「後」（頭数別の1/3。front_limit）から3〜5着に来た馬は、そのレースが
        「差しバイアス成立」（4角「後」の馬が 1〜5着に2頭以上 かつ 1〜2着に1頭以上）でなければ好走にしない（2026-12-04〜。
        それまでは 4角10番手以下の単独の3〜5着だけを除いていた）
  top3（従来）: 人気を問わず3着以内

4角の位置（前・中・後。2026-12-04〜。掛け合わせ・7割ルール・後方の除外も同じ定義）: 出走頭数 n ごとの k（front_limit）で、
  前 = 1〜k 番手・後 = n−k+1〜n 番手・中 = その間（18頭 k=6／15〜17頭 k=5／11〜14頭 k=4／6〜10頭 k=3。5頭以下・4角不明は対象外）

逃げ残りチェック（2026-12-04〜）: 脚質（基本CSVの 脚質）が「逃げ」の馬と、4角「前」で逃げでない馬（先行（逃げ除く前））の O/E を、
  全体・クラス層別（下級／上級）・ペース別（レース印３ → 無ければ race_marks/ の pace*.csv。S系／M／H系）に並べる。
  逃げが有利・先行（逃げ除く前）が平常以下なら「逃げ残り馬場傾向（逃げだけ残る）」（先行が不利なら強シグナル）

入力（どれも無くても落ちない。無いものは info に残して画面に出す）:
  基本CSV        csv_files/全場_タイムM.csv など（選び方は past_perf_indices.base_csv_paths と同じ）。1行 = 1頭
  レース印       race_marks/ のクッション値・含水率（shisu/race_marks.py）と、気象3種（このモジュールで読む）:
                   avg_wind_speed*.csv  平均風速（m/s）。値の前のカラーコードから風向き（05・0E = 向風／03・00 = 追風／08 = 横風等）
                   temperature*.csv     気温（℃。負の値あり）
                   precipitation*.csv   24H降水量（mm）
  外部指数       ext_indices/ の StridePlus・安井式（各馬のレース内順位。作り方は過去側 replace_csv_ver3.process_ext →
                 process_frame と同じ関数: ext_indices.attach_filled → hensachi.compute_indicator）
  騎手マトリクス shisu/data/jockey_matrix_v2_0_20261021.csv（config.jockey_matrix_path()）

1頭1行の表（出走した馬だけ。取消・除外・障害は入れない）を master_csv/__bias_cache__.csv.gz に置き、元のファイルの
(相対パス, 大きさ, 更新時刻) が同じあいだは読み直すだけにする（STORE）。検索・集計はメモリの表に numpy/pandas で掛ける。

集計（2026-12-03〜）: O = Σ(w × 好走)、E = Σ(w × b)、O/E = O / E（w = その開催日の重み）。b = その馬の「普段の好走率」
= 過去全期間（この表の全部のレース）で、同じ条件のセル（軸ごとに 芝ダ・頭数帯・場所 などとその軸の値）の馬が好走した割合
（Baselines。セルの頭数が BASELINE_MIN_N 未満なら広いセルへ）。ランダムの基準（min(3, 頭数)/頭数）ではないので、もともと
好走しやすい馬群（指数の上位など）でも O/E は普段との差だけを表す。
"""
from __future__ import annotations

import csv
import dataclasses
import gc
import gzip
import hashlib
import io
import itertools
import json
import math
import os
import re
import threading
import time
import unicodedata
import zipfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable

import numpy as np
import pandas as pd

from . import config
from . import ext_indices
from . import race_marks
from .csvio import norm_series, norm_text
from .finish import DNF_PATTERN, parse_finish
from .hensachi import compute_indicator
from .indicators import spec_for
from .normalize import (distance_series, horse_race_id, race_id_without_horse, shinba_mask,
                        split_surface_distance)
from .past_perf_indices import JRA_PLACES, PLACE_OF_CODE, base_csv_paths

Logger = Callable[[str], None]

# 2026-12-03: 着順（fin）・人気（pop）の列を足した（2）／2026-12-04: 脚質（style）・ペース（pace）の列（3）／
# 2026-12-05: ダートの短距離を 1400m までに変えた（4。距離帯 band の列がキャッシュに入っているので、前の版の表は作り直す）
VERSION = 4
CACHE_FILE = "__bias_cache__.csv.gz"
CACHE_META = "__bias_cache__.json"
CHECK_INTERVAL = 60.0          # 元のファイルの確認（フォルダの走査）をこの秒数より頻繁にはしない
CLOCK = time.monotonic         # テストで差し替える
RID = "レースID(新)"
EPS = 1e-9

SURFACES = ("芝", "ダ")
GOINGS = ("良", "稍", "重", "不")
GOING_LABELS = {"良": "良", "稍": "稍重", "重": "重", "不": "不良"}
_GOING_MAP = {"良": "良", "稍": "稍", "稍重": "稍", "重": "重", "不": "不", "不良": "不"}
FENCES = ("A", "B", "C", "D")
BANDS = ("短距離", "マイル", "中距離", "長距離")
# 距離帯の上限（その距離まで）。芝は shisu.baselines.dist_band と同じ区切り。ダートは /bias だけ短距離を 1400m までにしている
# （短距離 〜1400・マイル 1401〜1600・中距離 1601〜2000・長距離 2001〜）。3着内基準値の shisu.baselines.dist_band（ダ短距離は
# 1300m まで）とは意図して違う区切りなので、そろえない（baselines の側も変えない）
BAND_EDGES = {"芝": (1400, 1800, 2400), "ダ": (1400, 1600, 2000)}
CLASS_KINDS = ("新馬", "未勝利", "1勝", "2勝", "3勝", "オープン", "重賞", "G1")
TIERS = ("下級", "上級")
TIER_OF = {"未勝利": "下級", "1勝": "下級", "2勝": "上級", "3勝": "上級", "オープン": "上級", "重賞": "上級", "G1": "上級"}
PLACE_CHAR = {"札幌": "札", "函館": "函", "福島": "福", "新潟": "新", "東京": "東", "中山": "中", "中京": "名", "京都": "京",
              "阪神": "阪", "小倉": "小"}

STRIDE_MAIN = ("先行", "追走", "持久", "持続", "瞬発")
STRIDE_REF = ("SAV", "ST指数", "仕上り", "展開", "合計値")
YASUI_MAIN = ("安井_スピード", "安井_スタミナ", "安井_パワー", "安井_根性", "安井_賢さ")
YASUI_REF = ("安井_ランク", "安井_体力", "安井_やる気")
INDICATORS = STRIDE_MAIN + STRIDE_REF + YASUI_MAIN + YASUI_REF
# 対立軸（逆向きの能力の組）。各組 (A, B) を「1〜3位 かつ 相手より上位」の重なりの無い2つの側に分けて比べる（pair_masks）
STRIDE_PAIRS = (("先行", "瞬発"), ("持久", "瞬発"), ("先行", "追走"))
YASUI_PAIRS = (("安井_スピード", "安井_スタミナ"), ("安井_スタミナ", "安井_根性"), ("安井_スピード", "安井_パワー"))
PAIRS = STRIDE_PAIRS + YASUI_PAIRS
PAIR_TITLE = "対立軸バランス（重複なし：1〜3位かつ相手より上位）"
RANK_PREFIX = "r_"
TOP_RANK = 3                   # 「1〜3位（同率含む）」= 順位 ≤ 3
QUADRANTS = ("技術", "支配", "悠々自適", "脳筋")

# 気象の印
WEATHER_KINDS = ("wind", "temp", "precip")
WEATHER_LABELS = {"wind": "平均風速", "temp": "気温", "precip": "24H降水量"}
_WEATHER_PREFIX = (("avg_wind_speed", "wind"), ("temperature", "temp"), ("precipitation", "precip"))
WIND_DIRS = ("向風", "追風", "横風等")
WIND_CODES = {"05": "向風", "0E": "向風", "03": "追風", "00": "追風", "08": "横風等"}
_COLOR_RE = re.compile(r"^[0-9A-Fa-f]{2}")
_NUM_RE = re.compile(r"^[-+]?\d+(?:\.\d+)?")

# 検索の既定と緩和の幅
DAY_TOL = 1
CUSHION_TOL = 0.5
MOIST_TOL = {"芝": 2.5, "ダ": 2.0}
TEMP_MARGIN = 1.0
WIND_MARGIN = 0.5
CALM_WIND = 2.5                # 風速の最高がこれ以下なら「この風速以下のレース全部」（風向きは見ない）
PRECIP_EDGES = (1.0, 5.5, 10.0, 20.0, 30.0)
PRECIP_BINS = ("0〜1", "1.5〜5.5", "6〜10", "10.5〜20", "20.5〜30", "30.5以上")
RELAX = {"day": 1, "cushion": 0.5, "temp": 1.0, "wind": 0.5}
# 含水率の幅の足し分は芝・ダで違う（既定の幅 芝 ±2.5／ダ ±2.0 が、どちらも依頼の「含水率±4.0」になるように）
RELAX_MOIST = {"芝": 1.5, "ダ": 2.0}
RELAX_MAX_DAYS = 2             # 完全一致の開催日がこの日数以下なら、条件を1段階ゆるめた候補を出す
MIN_N = 10
MIN_E = 2.0
TOP_N = 10
TRIPLE_MAX = 30                # 3軸は、満たした組がこれを超えたら上位・下位 各 TRIPLE_SIDE 件
TRIPLE_SIDE = 15
OE_HIGH = 1.15
OE_LOW = 0.85
IND_Z_MIN = 1.2                # 主要5指数の「有利／不利」に要る重みつき z 値の絶対値（相対 O/E の閾値は OE_HIGH・OE_LOW）
IND_GROUP_MIN = 3              # 主要5指数のうち最低母数を満たす指数がこの数以上あれば、その平均（全体倍率）で相対化する
RULE7_FRONT = 0.70
RULE7_BACK = 0.30
WAKU_MIN_HEADS = 12
WEIGHTS = (1.0, 0.5)
MODES = ("match", "all")

# 好走の定義（集計モード）
HIT_MODES = ("bias", "top3")
HIT_LABELS = {"bias": "バイアス好走", "top3": "3着以内"}
HIT_DESCRIPTIONS = {             # 画面の選択肢・Markdown の「好走の定義」の文言
    "bias": "バイアス好走（既定：5着内&着順≦人気・1人気2着/2人気3着・後方3-5着は差しバイアス成立レースのみ）",
    "top3": "3着以内（従来）",
}
# 4角の位置（前・中・後）: (頭数の下限, 上限, k)。前 = 1〜k 番手・後 = n−k+1〜n 番手・中 = その間。表に無い頭数は対象外
POS_K = ((18, 18, 6), (15, 17, 5), (11, 14, 4), (6, 10, 3))
POS_LABELS = ("前", "中", "後")
# 逃げ残りチェック
STYLES = ("逃げ", "先行", "中団", "後方")
_STYLE_OF = {"逃げ": "逃げ", "逃": "逃げ", "先行": "先行", "先": "先行", "中団": "中団", "中": "中団", "後方": "後方", "後": "後方"}
PACES = ("S系", "M", "H系")
_PACE_OF = {"SSS": "S系", "SS": "S系", "S": "S系", "M": "M", "H": "H系", "HH": "H系", "HHH": "H系"}
NIGE_LABELS = ("逃げ", "先行（逃げ除く前）")
NIGE_SIGNAL = "逃げ残り馬場傾向（逃げだけ残る）"
# 普段の好走率（ベースライン）
BASELINE_MIN_N = 100           # セルの頭数がこれ未満なら、広いセルへ
HEAD_BANDS = ("〜10頭", "11〜14頭", "15頭〜")

STR_COLS = ("rid16", "date", "place", "kaisai", "surface", "band", "fence", "going", "cls", "tier", "jockey", "sire", "bms",
            "wind_dir", "quad", "vert", "style", "pace")
INT_COLS = ("kai", "day", "R", "dist", "n", "p3", "waku", "uma", "c4", "fin", "pop")
FLOAT_COLS = ("cushion", "moist", "precip", "temp", "wind")
RACE_COLS = ("rid16", "date", "place", "kaisai", "kai", "day", "R", "surface", "dist", "band", "fence", "going", "cls", "tier",
             "n", "cushion", "moist", "precip", "temp", "wind", "wind_dir", "pace")
BASE_WANTED = frozenset({RID, "レースID(旧)", "レースID(新/馬番無)", "日付S", "開催", "場所", "距離", "芝・ダ", "芝ダ", "馬場状態", "馬場",
                         "クラス名", "クラス", "着順", "人気", "単勝人気", "枠番", "枠", "馬番", "騎手", "4角", "4角通過", "通過4",
                         "コース区分", "仮柵", "脚質", "レース印3",          # レース印３ は見出しの NFKC で レース印3
                         "父タイプ名", "母父タイプ名", "トラックコード(JV)"})


def short_name(indicator: str) -> str:
    """対立軸の表・判定の文言に使う指数の名前（安井式は 安井_ を付けない: 安井_スピード → スピード）。"""
    return indicator[3:] if indicator.startswith("安井_") else indicator


def pair_key(a: str, b: str) -> str:
    """対立軸の「a 優位」の側の普段の好走率の軸の名前（Baselines.b・select の b_ 列）。"""
    return f"pair:{a}>{b}"


def pair_masks(rank_a, rank_b) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """対立軸 (A, B) の重なりの無い2つの側: (両方の順位がある馬, A優位, B優位)。
    A優位 = A の順位が TOP_RANK 以内 かつ A の順位 < B の順位。B優位はその逆。同順位はどちらにも入れない
    （rA < rB と rB < rA は同時に成り立たないので、1頭が両側に入ることは無い）。"""
    ra, rb = np.asarray(rank_a, dtype=float), np.asarray(rank_b, dtype=float)
    with np.errstate(invalid="ignore"):
        both = ~np.isnan(ra) & ~np.isnan(rb)
        return both, both & (ra <= TOP_RANK) & (ra < rb), both & (rb <= TOP_RANK) & (rb < ra)


def rank_col(indicator: str) -> str:
    return RANK_PREFIX + indicator


def all_columns() -> list[str]:
    return list(STR_COLS) + list(INT_COLS) + list(FLOAT_COLS) + [rank_col(i) for i in INDICATORS]


# ---------------------------------------------------------------------------
# 小さな部品
# ---------------------------------------------------------------------------
def _hdr(name) -> str:
    """列の見出し（NFKC・空白除去。「４角」→「4角」）。"""
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", str(name)))


def _col(df: pd.DataFrame, *names: str) -> pd.Series:
    """別名のある列（人気／単勝人気 など）を行ごとに: names の順に、その行で最初に値のある列の値。
    地域別の基本CSVを縦につなぐと、ファイルごとに見出しの違う列が両方でき、片方の列は別のファイルの行で空になるため。"""
    out = None
    for n in names:
        if n not in df.columns:
            continue
        col = df[n]
        if out is None:
            out = col
            continue
        empty = out.isna() | (out.astype(str).str.strip() == "")
        if empty.any():
            out = out.where(~empty, col)
    return out if out is not None else pd.Series("", index=df.index, dtype=object)


def class_kind(cls) -> str:
    """クラス名 → 新馬 / 未勝利 / 1勝 / 2勝 / 3勝 / オープン / 重賞 / G1。障害・分からない値は ""。
    （500万 = 1勝・1000万 = 2勝・1600万 = 3勝、OP・OP(L)・L = オープン、G2・G3 = 重賞）"""
    t = norm_text(cls)
    u = t.upper()
    if not t or u.startswith("J") or "障" in t:
        return ""
    if "新馬" in t:
        return "新馬"
    if "未勝利" in t:
        return "未勝利"
    if u in ("G1", "GI"):
        return "G1"
    if u in ("G2", "G3", "GII", "GIII") or "重賞" in t:
        return "重賞"
    if u in ("OP", "OP(L)", "L", "(L)") or "オープン" in t or "リステッド" in t:
        return "オープン"
    for pat, name in ((r"500万|(?<!\d)1勝", "1勝"), (r"1000万|(?<!\d)2勝", "2勝"), (r"1600万|(?<!\d)3勝", "3勝")):
        if re.search(pat, t):
            return name
    return ""


def class_tier(kind: str) -> str:
    """クラス層: 下級（未勝利・1勝）/ 上級（2勝以上）。新馬・分からないクラスは ""（「全体」にだけ入る）。"""
    return TIER_OF.get(kind, "")


def dist_band(surface, dist) -> str:
    """距離帯（短距離 / マイル / 中距離 / 長距離）。芝 〜1400/〜1800/〜2400/2401〜、ダ 〜1400/〜1600/〜2000/2001〜
    （ダートの短距離は 1400m まで。shisu.baselines.dist_band の 1300m とは意図して違う）。"""
    edges = BAND_EDGES.get(surface)
    try:
        d = float(dist)
    except (TypeError, ValueError):
        return ""
    if edges is None or not math.isfinite(d) or d <= 0:
        return ""
    return BANDS[sum(1 for e in edges if d > e)]


def front_limit(n) -> int | None:
    """4角の位置の k（頭数別の1/3）: 前 = 1〜k 番手・後 = n−k+1〜n 番手・中 = その間。18頭 6・15〜17頭 5・11〜14頭 4・
    6〜10頭 3。それ以外の頭数（5頭以下など）は None（前・中・後の対象外）。"""
    try:
        f = float(n)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or f != int(f):
        return None
    for lo, hi, k in POS_K:
        if lo <= f <= hi:
            return k
    return None


def pos_k_array(n) -> np.ndarray:
    """front_limit の配列版（対象外の頭数は NaN）。"""
    n = np.asarray(n, dtype=float)
    out = np.full(n.shape, np.nan)
    with np.errstate(invalid="ignore"):
        for lo, hi, k in POS_K:
            out = np.where((n >= lo) & (n <= hi), float(k), out)
    return out


def pos3_codes(c4, n) -> np.ndarray:
    """4角の位置の番号（0: 前・1: 中・2: 後・−1: 対象外）。前 = 1〜k・後 = n−k+1〜n・中 = その間（k = front_limit(n)）。
    4角が分からない・頭数が対象外（5頭以下など）・4角の番手が 1〜n の外の馬は −1。"""
    c4 = np.asarray(c4, dtype=float)
    n = np.asarray(n, dtype=float)
    k = pos_k_array(n)
    with np.errstate(invalid="ignore"):
        known = ~np.isnan(c4) & ~np.isnan(k) & (c4 >= 1) & (c4 <= n)
        front = known & (c4 <= k)
        back = known & ~front & (c4 >= n - k + 1)
    return np.where(front, 0, np.where(back, 2, np.where(known, 1, -1))).astype(np.int64)


def style_of(v) -> str:
    """脚質の表記 → 逃げ / 先行 / 中団 / 後方（逃・先・中・後 も）。それ以外（マクリ・空など）は ""。"""
    return _STYLE_OF.get(norm_text(v), "")


def pace_of(v) -> str:
    """レース印３・ペース判定の値 → S系（SSS・SS・S）/ M / H系（H・HH・HHH）。全角・前後の空白は除く。それ以外は ""。"""
    return _PACE_OF.get(norm_text(v).upper(), "")


def precip_bin(v) -> int | None:
    """24H降水量 → 区分の番号（0: ≤1.0／1: ≤5.5／2: ≤10.0／3: ≤20.0／4: ≤30.0／5: 30.0超）。値なしは None。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f):
        return None
    return sum(1 for e in PRECIP_EDGES if f > e + EPS)


def measure(v) -> float | None:
    """クッション値・含水率の数。読めない・0 以下（計測なしの印）は None（shisu.conditions の読み方と同じ）。"""
    try:
        f = float(norm_text(v).replace("%", ""))
    except ValueError:
        return None
    return f if math.isfinite(f) and f > 0 else None


def fmt(v, nd: int = 1) -> str:
    """数の表示（None・NaN は ""）。"""
    if v is None:
        return ""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(f):
        return ""
    return f"{f:.{nd}f}"


def fmt_g(v) -> str:
    """入力した値の表示（4 → 4、9.5 → 9.5）。"""
    if v is None:
        return ""
    f = float(v)
    return str(int(f)) if f == int(f) else f"{f:g}"


# ---------------------------------------------------------------------------
# 気象の印（平均風速＋風向き・気温・24H降水量）
# ---------------------------------------------------------------------------
def weather_kind_of(name: str) -> str | None:
    n = name.casefold()
    if not n.endswith(".csv"):
        return None
    for prefix, kind in _WEATHER_PREFIX:
        if n.startswith(prefix):
            return kind
    return None


def split_color(raw) -> tuple[str, str]:
    """第3列の値 → (カラーコード2桁（大文字。無ければ ""）, 残り)。
    先頭2文字が16進ならカラーコード。ただし残りが小数点で始まるとき（"25.3" など、カラーコードの付いていない値）は
    カラーコードなしとして全体を値にする。"""
    s = "" if raw is None else str(raw)
    if _COLOR_RE.match(s) and not s[2:].lstrip().startswith("."):
        return s[:2].upper(), s[2:]
    return "", s


def parse_number(text) -> float | None:
    """値の部分 → 数。---- ・－ ・空・数でないものは None。"""
    t = unicodedata.normalize("NFKC", "" if text is None else str(text)).strip().replace("−", "-")
    m = _NUM_RE.match(t)
    if not m:
        return None
    f = float(m.group())
    return f if math.isfinite(f) else None


def parse_weather_value(kind: str, raw) -> tuple[float | None, str]:
    """(値, 風向き)。風向きは平均風速だけ（カラーコードを除く前の先頭2桁から。知らないコードは ""）。
    風速・降水量の負の値は値なし。"""
    code, rest = split_color(raw)
    v = parse_number(rest)
    if v is not None and kind in ("wind", "precip") and v < 0:
        v = None
    return v, (WIND_CODES.get(code, "") if kind == "wind" else "")


def find_weather_files(root: Path | str | None = None, log: Logger | None = None) -> list[race_marks.MarkFile]:
    """race_marks/ の下の気象3種のファイル（相対パスの名前順。ZIP の中は名前の順）。フォルダが無ければ空。"""
    root = Path(root) if root is not None else config.race_marks_dir()
    log = log or (lambda m: None)
    out: list[race_marks.MarkFile] = []
    if not root.is_dir():
        return out
    for p in race_marks._walk(root):
        kind = weather_kind_of(p.name)
        if kind:
            out.append(race_marks.MarkFile(kind, p))
            continue
        if not p.name.casefold().endswith(".zip"):
            continue
        try:
            with zipfile.ZipFile(p) as z:
                names = sorted(n for n in z.namelist() if not n.endswith("/"))
        except Exception as e:
            log(f"[WARN] 気象の印: {p.name} を ZIP として読めません（{type(e).__name__}: {e}）")
            continue
        for n in names:
            parts = n.replace("\\", "/").split("/")
            if any(x.startswith(".") or x.casefold() == "__macosx" for x in parts):
                continue
            kind = weather_kind_of(parts[-1])
            if kind:
                out.append(race_marks.MarkFile(kind, p, n))
    return out


_RX_PLACE_RE = re.compile(r"^RX(\d{2})")
JRA_RX_PLACES = frozenset(f"{i:02d}" for i in range(1, 11))     # JRA の10場の場所コード（RX01〜RX10）


def parse_weather_text(kind: str, text: str) -> tuple[list[tuple[str, float | None, str]], int]:
    """「開催名, RX…, カラーコード+値」→ ([(RX, 値, 風向き)], 読めなかった行数)。
    気象3種のファイルには地方競馬の行（場所コードが01〜10以外・開催回が2桁などで RX の形も違う）がたくさん入っているので、
    JRA 以外の場所コードの行は読み飛ばし、「読めなかった行」にも数えない（警告は JRA の行が壊れているときだけ）。"""
    rows: list[tuple[str, float | None, str]] = []
    bad = 0
    for i, row in enumerate(csv.reader(io.StringIO(text))):
        if not row or not any(c.strip() for c in row):
            continue
        rx = unicodedata.normalize("NFKC", row[1]).strip().upper() if len(row) > 1 else ""
        m = _RX_PLACE_RE.match(rx)
        if m and m.group(1) not in JRA_RX_PLACES:              # 地方競馬など JRA 以外（形が合っていても使わない）
            continue
        if not race_marks._RX_RE.match(rx):
            if not (i == 0 and not re.search(r"\d{4,}", rx)):        # 1行目の見出しは数えない
                bad += 1
            continue
        v, d = parse_weather_value(kind, row[2] if len(row) > 2 else "")
        rows.append((rx, v, d))
    return rows, bad


def load_weather(root: Path | str | None = None, log: Logger | None = None) -> dict[str, dict]:
    """RX… → {"wind": 風速, "wind_dir": 風向き, "temp": 気温, "precip": 降水量}（値のあるものだけ）。
    同じレースが複数のファイルにあれば後のファイル（値なしでは上書きしない）。読めないファイルは飛ばして log に残す。"""
    log = log or (lambda m: None)
    table: dict[str, dict] = {}
    for mf in find_weather_files(root, log):
        try:
            rows, bad = parse_weather_text(mf.kind, race_marks._decode(race_marks._read_bytes(mf)))
        except Exception as e:
            log(f"[WARN] 気象の印（{WEATHER_LABELS[mf.kind]}）: {mf.label} を読めません（{type(e).__name__}: {e}）")
            continue
        if bad:
            log(f"[WARN] 気象の印（{WEATHER_LABELS[mf.kind]}）: {mf.label} の読めない行 {bad} 件を飛ばしました")
        for rx, v, d in rows:
            if v is None:
                continue
            rec = table.setdefault(rx, {})
            rec[mf.kind] = v
            if mf.kind == "wind":
                rec["wind_dir"] = d
    return table


# ---------------------------------------------------------------------------
# 騎手マトリクス
# ---------------------------------------------------------------------------
@dataclass
class JockeyMatrix:
    by_key: dict[str, tuple[str, str]] = field(default_factory=dict)      # 照合キー → (象限, 縦軸3値)
    by_name: dict[str, tuple[str, str]] = field(default_factory=dict)     # 騎手名 → (象限, 縦軸3値)
    placed: bool = False
    note: str = ""

    def get(self, jockey) -> tuple[str, str]:
        """基本CSVの 騎手 → (象限, 縦軸3値)。照合キー → 騎手名 の順に完全一致。無ければ ("", "")。"""
        j = norm_text(jockey)
        return self.by_key.get(j) or self.by_name.get(j) or ("", "")


def load_jockey_matrix(path: Path | str | None = None) -> JockeyMatrix:
    """騎手マトリクス（列は見出しの部分一致: 照合キー・騎手名・象限・縦軸3値）。無い・読めない・列が無いときは placed=False。"""
    path = Path(path) if path is not None else config.jockey_matrix_path()
    missing = f"騎手マトリクス未配置（{_matrix_label(path)}）"
    if not path.is_file():
        return JockeyMatrix(note=missing)
    df = None
    for enc in ("utf-8-sig", "utf-8", "cp932"):
        try:
            df = pd.read_csv(path, encoding=enc, dtype=str, keep_default_na=False)
            break
        except UnicodeDecodeError:
            continue
        except Exception as e:
            return JockeyMatrix(note=f"{missing}: 読めません（{type(e).__name__}: {e}）")
    if df is None:
        return JockeyMatrix(note=f"{missing}: 文字コードを読めません")
    heads = {c: _hdr(c) for c in df.columns}

    def find(word: str):
        return next((c for c, h in heads.items() if word in h), None)
    c_key, c_name, c_quad, c_vert = find("照合キー"), find("騎手名"), find("象限"), find("縦軸3値")
    if c_quad is None or (c_key is None and c_name is None):
        return JockeyMatrix(note=f"{missing}: 列（照合キー・騎手名・象限）が見つかりません")
    m = JockeyMatrix(placed=True)
    for rec in df.to_dict("records"):
        val = (norm_text(rec[c_quad]), norm_text(rec[c_vert]) if c_vert else "")
        if not any(val):
            continue
        k = norm_text(rec[c_key]) if c_key else ""
        n = norm_text(rec[c_name]) if c_name else ""
        if k:
            m.by_key.setdefault(k, val)
        if n:
            m.by_name.setdefault(n, val)
    if c_vert is None:
        m.note = "騎手マトリクスに 縦軸3値 の列がありません（象限だけを使います）"
    return m


def _matrix_label(path: Path) -> str:
    try:
        return path.resolve().relative_to(Path(__file__).resolve().parent.parent).as_posix()
    except (ValueError, OSError):
        return str(path)


# ---------------------------------------------------------------------------
# 元のファイルと印
# ---------------------------------------------------------------------------
@dataclass
class Sources:
    csv_dir: Path
    marks_dir: Path
    ext_dir: Path
    matrix_path: Path
    bases: list[Path] = field(default_factory=list)
    mark_files: list[Path] = field(default_factory=list)                 # race_marks/ の下の CSV・ZIP
    ext: dict[str, ext_indices.ExtSource] = field(default_factory=dict)  # 対象の指数だけ


def scan_sources(csv_dir=None, marks_dir=None, ext_dir=None, matrix_path=None) -> Sources:
    src = Sources(Path(csv_dir) if csv_dir is not None else config.csv_dir(),
                  Path(marks_dir) if marks_dir is not None else config.race_marks_dir(),
                  Path(ext_dir) if ext_dir is not None else config.ext_dir(),
                  Path(matrix_path) if matrix_path is not None else config.jockey_matrix_path())
    src.bases = base_csv_paths(src.csv_dir)
    if src.marks_dir.is_dir():
        src.mark_files = [p for p in race_marks._walk(src.marks_dir) if p.suffix.casefold() in (".csv", ".zip")]
    if src.ext_dir.is_dir():
        found, _skipped = ext_indices.discover(src.ext_dir, log=lambda m: None)
        src.ext = {k: v for k, v in found.items() if k in INDICATORS}
    return src


def _stat(path: Path, root: Path | None) -> list:
    try:
        st = path.stat()
        size, mtime = st.st_size, st.st_mtime_ns
    except OSError:
        size, mtime = -1, -1
    try:
        rel = path.relative_to(root).as_posix() if root is not None else path.name
    except ValueError:
        rel = path.name
    return [rel, size, mtime]


def signature(src: Sources) -> str:
    """元のファイル（基本CSV・race_marks/・対象の指数の ext_indices/・騎手マトリクス）の (相対パス, 大きさ, 更新時刻ns) の印。"""
    body = {"version": VERSION,
            "bases": [_stat(p, src.csv_dir) for p in src.bases],
            "marks": [_stat(p, src.marks_dir) for p in src.mark_files],
            "ext": {k: [_stat(p, src.ext_dir) for p in v.files] for k, v in sorted(src.ext.items())},
            "matrix": _stat(src.matrix_path, None) if src.matrix_path.is_file() else None}
    return hashlib.sha256(json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# 1頭1行の表を作る
# ---------------------------------------------------------------------------
def read_base(path: Path | str) -> pd.DataFrame:
    """基本CSVから要る列だけを文字列で読む（cp932 → utf-8-sig → utf-8。見出しは NFKC・空白除去にそろえる）。"""
    usecols = lambda c: _hdr(c) in BASE_WANTED          # noqa: E731
    df = None
    for enc in ("cp932", "utf-8-sig", "utf-8"):
        try:
            got = pd.read_csv(path, encoding=enc, dtype=str, keep_default_na=False, usecols=usecols)
        except UnicodeDecodeError:
            continue
        got.columns = [_hdr(c) for c in got.columns]
        if df is None or RID in got.columns:
            df = got
        if RID in got.columns:
            break
    if df is None:
        with open(path, encoding="cp932", errors="replace", newline="") as f:
            df = pd.read_csv(f, dtype=str, keep_default_na=False, usecols=usecols)
        df.columns = [_hdr(c) for c in df.columns]
    return df.loc[:, ~df.columns.duplicated()]


def indicator_ranks(raw: pd.DataFrame, keep: pd.Series, race_key: pd.Series, cls_raw: pd.Series,
                    lookup: ext_indices.ExtLookup) -> pd.Series:
    """外部指数のレース内順位（keep の行だけ。無ければ NA）。過去側（replace_csv_ver3.process_ext → process_frame）と同じ手順:
    基本CSVの全馬に attach_filled（ファイルに無い馬は 0・形式B/C はファイルの順位）→ 障害と取消・除外を外して compute_indicator。"""
    att = ext_indices.attach_filled(raw, lookup)
    ind = compute_indicator(att.values[keep], race_key[keep], spec_for(lookup.indicator), shinba_mask(cls_raw[keep]),
                            att.ranks[keep] if att.ranks is not None else None, att.absent[keep])
    return ind["順位"]


MAX_NOTES = 30                 # info["notes"] に残す警告の数の上限


def as_categories(frame: pd.DataFrame) -> pd.DataFrame:
    """文字の列をカテゴリにする（37万行 × 16列の文字列を持たない。カテゴリは値の名前順で、作り方に依らない）。"""
    for c in STR_COLS:
        frame[c] = pd.Categorical(frame[c].astype(object).where(frame[c].notna(), ""))
    return frame


def build_frame(src: Sources, log: Logger | None = None) -> tuple[pd.DataFrame, dict]:
    """元のファイル → (1頭1行の表（all_columns() の列）, info)。基本CSVが無ければ ValueError。"""
    out_log = log or (lambda m: None)
    notes: list[str] = []
    warned: list[str] = []

    def log(m: str) -> None:                             # 読めないファイル・行の警告は画面にも出す（info["notes"]）
        if m.startswith("[WARN]"):
            warned.append(m[len("[WARN]"):].strip())
        out_log(m)
    if not src.bases:
        raise ValueError("基本CSV（csv_files/全場_タイムM.csv）がありません")
    raws = [read_base(p) for p in src.bases]
    raw = raws[0] if len(raws) == 1 else pd.concat(raws, ignore_index=True, sort=False).fillna("")
    del raws
    if RID not in raw.columns:
        raise ValueError(f"基本CSV（{src.bases[0].name}）に {RID} 列がありません")
    rid18 = horse_race_id(norm_series(raw[RID]), _col(raw, "馬番"))
    ok = rid18.str.fullmatch(r"\d{18}").fillna(False).astype(bool) & ~rid18.duplicated()
    if not ok.all():
        notes.append(f"基本CSVの {int((~ok).sum())} 行は、レースID(新) を18桁にできない・同じ馬の重複なので使いません")
        raw = raw[ok].reset_index(drop=True)
    rid_raw = norm_series(raw[RID])
    rid18 = horse_race_id(rid_raw, _col(raw, "馬番"))
    rid16 = rid18.str.slice(0, 16)
    race_key = race_id_without_horse(rid_raw, raw["レースID(新/馬番無)"] if "レースID(新/馬番無)" in raw.columns else None)
    del rid_raw

    place = norm_series(_col(raw, "場所"))
    place = place.where(place != "", rid18.str.slice(8, 10).map(PLACE_OF_CODE).fillna("")).astype(object)
    surface, dist_txt = split_surface_distance(_col(raw, "芝・ダ", "芝ダ"), _col(raw, "距離"))
    dist = pd.to_numeric(distance_series(dist_txt), errors="coerce")
    track = pd.to_numeric(norm_series(_col(raw, "トラックコード(JV)")), errors="coerce")
    jump = (surface == "障") | (track >= 51).fillna(False)
    fin = parse_finish(_col(raw, "着順"))
    cls_raw = norm_series(_col(raw, "クラス名", "クラス"))
    keep = (fin["denom"] & ~jump).astype(bool)          # 出走した馬（取消・除外・障害を除く）

    use = keep & place.isin(JRA_PLACES) & surface.isin(SURFACES)
    out = pd.DataFrame(index=raw.index[use])
    out["rid16"] = rid16[use]
    out["date"] = rid18[use].str.slice(0, 8)
    out["place"] = place[use]
    kai = pd.to_numeric(rid18[use].str.slice(10, 12), errors="coerce")
    day = pd.to_numeric(rid18[use].str.slice(12, 14), errors="coerce")
    kaisai = norm_series(_col(raw, "開催"))[use]
    made = kai.astype(int).astype(str) + out["place"].map(PLACE_CHAR).fillna("") + day.astype(int).astype(str)
    out["kaisai"] = kaisai.where(kaisai != "", made).astype(object)
    out["surface"] = surface[use]
    d = dist[use]
    code = pd.Series(0, index=out.index)
    for sd, edges in BAND_EDGES.items():
        code = code.where(out["surface"] != sd, sum((d > e).astype(int) for e in edges))
    band = code.map(dict(enumerate(BANDS)))
    out["band"] = band.where(d.notna() & (d > 0), "").astype(object)
    has_fence_col = any(c in raw.columns for c in ("コース区分", "仮柵"))
    has_c4_col = any(c in raw.columns for c in ("4角", "4角通過", "通過4"))
    fence = norm_series(_col(raw, "コース区分", "仮柵"))[use].str.upper().str.extract(r"^([A-D])", expand=False).fillna("")
    out["fence"] = fence.where(out["surface"] == "芝", "").astype(object)
    out["going"] = norm_series(_col(raw, "馬場状態", "馬場"))[use].map(_GOING_MAP).fillna("").astype(object)
    kinds = {v: class_kind(v) for v in cls_raw[use].unique()}
    out["cls"] = cls_raw[use].map(kinds).astype(object)
    out["tier"] = out["cls"].map(TIER_OF).fillna("").astype(object)
    out["jockey"] = norm_series(_col(raw, "騎手"))[use]
    out["sire"] = norm_series(_col(raw, "父タイプ名"))[use]
    out["bms"] = norm_series(_col(raw, "母父タイプ名"))[use]
    out["kai"], out["day"] = kai, day
    out["R"] = pd.to_numeric(rid18[use].str.slice(14, 16), errors="coerce")
    out["dist"] = d
    out["n"] = out.groupby("rid16")["rid16"].transform("size")            # 出走頭数（取消・除外を除いて数える）
    out["p3"] = (fin["place"] & (fin["finish_num"] >= 1))[use].astype(int)      # 着順 0 などは3着内にしない（fin と同じ）
    # 確定着順（1以上）。取消・除外・失格・中止・読めない値は NaN（parse_finish は失格・中止を頭数に置き換えるので、ここで外す）
    dnf = norm_series(_col(raw, "着順")).str.contains(DNF_PATTERN, regex=True, na=False)
    fin_num = fin["finish_num"]
    out["fin"] = fin_num.where(fin["denom"] & ~dnf & (fin_num >= 1))[use]
    # 人気（1以上の整数。無い・読めない値は NaN）
    has_pop_col = any(c in raw.columns for c in ("人気", "単勝人気"))
    pop = pd.to_numeric(norm_series(_col(raw, "人気", "単勝人気")).str.extract(r"^(\d+)$", expand=False), errors="coerce")
    out["pop"] = pop.where(pop >= 1)[use]
    waku = pd.to_numeric(norm_series(_col(raw, "枠番", "枠"))[use], errors="coerce")
    out["waku"] = waku.where((waku >= 1) & (waku <= 8))
    out["uma"] = pd.to_numeric(rid18[use].str.slice(16, 18), errors="coerce")
    c4 = pd.to_numeric(norm_series(_col(raw, "4角", "4角通過", "通過4"))[use].str.extract(r"^(\d+)", expand=False), errors="coerce")
    out["c4"] = c4.where(c4 > 0)
    # 脚質（逃げ・先行・中団・後方。それ以外は空）とペース（レース印３ の S系・M・H系。レースの中で最初に値のある行の値）
    has_style_col = "脚質" in raw.columns
    has_pace_col = "レース印3" in raw.columns
    styles = norm_series(_col(raw, "脚質"))[use]
    out["style"] = styles.map({v: style_of(v) for v in styles.unique()}).fillna("").astype(object)
    paces = norm_series(_col(raw, "レース印3"))[use]
    pace = paces.map({v: pace_of(v) for v in paces.unique()}).fillna("")
    out["pace"] = pace.where(pace != "").groupby(out["rid16"]).transform("first").fillna("").astype(object)
    del styles, paces, pace
    del rid18, rid16, place, surface, dist_txt, dist, track, jump, fin, kai, day, kaisai, made, d, code, band, fence, waku, c4
    del dnf, fin_num, pop

    # レース印（クッション値・含水率）と気象（レース単位。RX… で引く）
    race_ids = pd.unique(out["rid16"])
    rx = {r: race_marks.rx_of(r) for r in race_ids}
    mark_kinds = {f.kind for f in race_marks.find_files(src.marks_dir)}
    weather_kinds = {f.kind for f in find_weather_files(src.marks_dir)}
    marks = race_marks.load_dir(src.marks_dir, log) if mark_kinds else race_marks.RaceMarks()
    weather = load_weather(src.marks_dir, log)
    surf_of = dict(zip(out["rid16"], out["surface"]))
    cushion, moist, wx = {}, {}, {k: {} for k in ("wind", "temp", "precip", "wind_dir")}
    pace_mark: dict[str, str] = {}
    for r in race_ids:
        rec = marks.table.get(rx[r])
        if rec:
            pm = pace_of(rec.get("pace"))
            if pm:
                pace_mark[r] = pm
            c = measure(rec.get("cushion")) if surf_of[r] == "芝" else None
            m = measure(rec.get("moist_turf" if surf_of[r] == "芝" else "moist_dirt"))
            if c is not None:
                cushion[r] = c
            if m is not None:
                moist[r] = m
        w = weather.get(rx[r])
        if w:
            for k in wx:
                if w.get(k) not in (None, ""):
                    wx[k][r] = w[k]
    out["cushion"] = out["rid16"].map(cushion).astype(float)
    out["moist"] = out["rid16"].map(moist).astype(float)
    for k in ("precip", "temp", "wind"):
        out[k] = out["rid16"].map(wx[k]).astype(float)
    out["wind_dir"] = out["rid16"].map(wx["wind_dir"]).fillna("").astype(object)
    # レース印３ の無いレースは、race_marks/ のペース判定（pace*.csv）で補う
    out["pace"] = out["pace"].where(out["pace"] != "", out["rid16"].map(pace_mark).fillna("")).astype(object)
    del marks, weather, surf_of, rx, pace_mark

    matrix = load_jockey_matrix(src.matrix_path)
    jk = {j: matrix.get(j) for j in out["jockey"].unique()} if matrix.placed else {}
    out["quad"] = out["jockey"].map({j: v[0] for j, v in jk.items()}).fillna("").astype(object)
    out["vert"] = out["jockey"].map({j: v[1] for j, v in jk.items()}).fillna("").astype(object)
    out = as_categories(out)

    # 外部指数の順位（過去側と同じ関数）。基本CSVは、照合に要る列だけを残す
    raw = raw[[c for c in (RID, "レースID(旧)", "馬番") if c in raw.columns]].copy()
    gc.collect()
    have: list[str] = []
    for ind in INDICATORS:
        s = src.ext.get(ind)
        col = np.full(len(out), np.nan)
        if s is not None:
            try:
                lookup = ext_indices.load_source(s, log=log)
                col = indicator_ranks(raw, keep, race_key, cls_raw, lookup).reindex(out.index).astype("float64").to_numpy()
                have.append(ind)
                del lookup
            except Exception as e:                       # 1つの指数が読めなくても、ほかは作る
                notes.append(f"外部指数 {ind} を読めません（{type(e).__name__}: {e}）")
            gc.collect()
            out_log(f"[INFO] 馬場バイアス: 外部指数 {ind} の順位を付けました")
        out[rank_col(ind)] = col
    del raw, keep, race_key, cls_raw

    out = out[all_columns()].sort_values(["rid16", "uma"], kind="stable").reset_index(drop=True)
    for c in list(INT_COLS) + list(FLOAT_COLS) + [rank_col(i) for i in INDICATORS]:
        out[c] = pd.to_numeric(out[c], errors="coerce").astype("float64")

    if not has_fence_col:
        notes.append("基本CSVに コース区分（仮柵）の列がありません（仮柵の条件は使えません）")
    if not has_c4_col:
        notes.append("基本CSVに 4角 の列がありません（脚質の集計はできません）")
    if not has_pop_col:
        notes.append("基本CSVに 人気 の列がありません（好走の定義「バイアス好走」では集計できません。「3着以内」を選んでください）")
    if not has_style_col:
        notes.append("基本CSVに 脚質 の列がありません（逃げ残りチェックはできません）")
    if not has_pace_col and "pace" not in mark_kinds:
        notes.append("基本CSVに レース印３ の列が無く、race_marks/ に pace*.csv もありません（逃げ残りチェックのペース別の内訳は出ません）")
    notes += warned
    if len(notes) > MAX_NOTES:
        notes = notes[:MAX_NOTES] + [f"…ほか {len(notes) - MAX_NOTES} 件"]
    missing = [f"{race_marks.KIND_LABELS[k]}（race_marks/{k}*.csv）" for k in ("cushion", "moisture") if k not in mark_kinds]
    missing += [f"{WEATHER_LABELS[k]}（race_marks/{p}*.csv）" for p, k in _WEATHER_PREFIX if k not in weather_kinds]
    absent = [i for i in INDICATORS if i not in src.ext]
    if absent:
        missing.append("外部指数（ext_indices/）: " + "・".join(absent))
    races = out.drop_duplicates("rid16")
    info = {"bases": [p.name for p in src.bases], "rows": int(len(out)), "races": int(len(races)),
            "dates": [str(out["date"].astype(object).min()), str(out["date"].astype(object).max())] if len(out) else ["", ""],
            "indicators": {i: int(out.loc[out[rank_col(i)].notna(), "rid16"].nunique()) for i in have},
            "has_fence": bool(has_fence_col and (out["fence"] != "").any()),
            "pop": int(out["pop"].notna().sum()),
            "style": int((out["style"] != "").sum()),
            "pace": int((races["pace"] != "").sum()),
            "matrix": {"placed": matrix.placed, "note": matrix.note, "path": _matrix_label(src.matrix_path),
                       "matched": int((out["quad"] != "").sum())},
            "marks": {"cushion": int(races["cushion"].notna().sum()), "moist": int(races["moist"].notna().sum())},
            "weather": {k: int(races[k].notna().sum()) for k in WEATHER_KINDS},
            "missing": missing, "notes": notes}
    return out, info


# ---------------------------------------------------------------------------
# 好走の判定（バイアス好走）と普段の好走率（ベースライン）
# ---------------------------------------------------------------------------
def _race_heads(race_code: np.ndarray) -> np.ndarray:
    """各馬のレースの頭数（その表の行の数 ＝ build_frame の n と同じ数え方）。"""
    size = int(race_code.max()) + 1 if len(race_code) else 0
    return np.bincount(race_code, minlength=size)[race_code].astype(float) if size else np.zeros(0)


def sashi_flags(fin, c4, n, race_code) -> tuple[np.ndarray, np.ndarray]:
    """差しバイアス成立（各馬のレースの値）: (成立, 対象)。
    対象 = 4角の位置（前・中・後）が決まる馬が1頭でもいるレース（6頭以上で4角のデータがある）。
    成立 = そのレースで 4角「後」（pos3_codes）かつ 1〜5着 の馬が2頭以上、かつ 4角「後」かつ 1〜2着 の馬が1頭以上（差しワンツーも成立）。"""
    fin = np.asarray(fin, dtype=float)
    race_code = np.asarray(race_code, dtype=np.int64)
    code = pos3_codes(c4, n)
    size = int(race_code.max()) + 1 if len(race_code) else 0
    if not size:
        return np.zeros(0, dtype=bool), np.zeros(0, dtype=bool)
    with np.errstate(invalid="ignore"):
        back = code == 2
        top5 = back & (fin >= 1) & (fin <= 5)
        top2 = back & (fin >= 1) & (fin <= 2)
    c5 = np.bincount(race_code[top5], minlength=size)
    c2 = np.bincount(race_code[top2], minlength=size)
    known = np.bincount(race_code[code >= 0], minlength=size)
    return ((c5 >= 2) & (c2 >= 1))[race_code], (known > 0)[race_code]


def bias_hits(fin, pop, c4, race_code, n=None) -> np.ndarray:
    """バイアス好走（モードA）の好走フラグ（1.0 / 0.0。人気の分からない馬は NaN = 対象外）。レース内の馬だけで決まる。
    fin = 確定着順（取消・除外・失格・中止は NaN）・pop = 人気・c4 = 4角の番手・race_code = レースの番号（0〜）・
    n = 出走頭数（省くと race_code ごとの行の数）。
      1番人気: 2着以内／2番人気: 3着以内／3番人気以下: 5着以内かつ 着順 ≦ 人気
      除外: 3番人気以下・3〜5着・4角「後」（頭数別の1/3。pos3_codes）の馬は、そのレースが差しバイアス成立（sashi_flags:
            「後」から1〜5着に2頭以上 かつ 1〜2着に1頭以上）でなければ好走にしない。1〜2着・1〜2番人気・4角が分からない馬・
            5頭以下のレース（前・中・後の対象外）は除外しない"""
    fin = np.asarray(fin, dtype=float)
    pop = np.asarray(pop, dtype=float)
    c4 = np.asarray(c4, dtype=float)
    race_code = np.asarray(race_code, dtype=np.int64)
    n = _race_heads(race_code) if n is None else np.asarray(n, dtype=float)
    with np.errstate(invalid="ignore"):
        valid = pop >= 1
        placed = fin >= 1
        raw = valid & placed & (((pop == 1) & (fin <= 2)) | ((pop == 2) & (fin <= 3))
                                | ((pop >= 3) & (fin <= 5) & (fin <= pop)))
        back = pos3_codes(c4, n) == 2
        established, _target = sashi_flags(fin, c4, n, race_code)
        drop = raw & (pop >= 3) & (fin >= 3) & (fin <= 5) & back & ~established
    return np.where(valid, (raw & ~drop).astype(float), np.nan)


def head_band_codes(n) -> np.ndarray:
    """頭数帯の番号（0: 〜10頭・1: 11〜14頭・2: 15頭〜。分からなければ −1）。"""
    n = np.asarray(n, dtype=float)
    with np.errstate(invalid="ignore"):
        return np.where(np.isnan(n), -1, np.where(n <= 10, 0, np.where(n <= 14, 1, 2))).astype(np.int64)


def _cc(*parts: tuple[np.ndarray, int]) -> np.ndarray:
    """いくつかの番号（0〜K−1、分からなければ −1）を1つの番号に（どれかが −1 なら −1）。"""
    code = np.zeros(len(parts[0][0]), dtype=np.int64)
    ok = np.ones(len(parts[0][0]), dtype=bool)
    for arr, k in parts:
        ok &= arr >= 0
        code = code * k + np.where(arr >= 0, arr, 0)
    return np.where(ok, code, -1)


def _counts(codes: np.ndarray, y: np.ndarray, pop: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """セルごとの (頭数, 好走数)。pop = 母集団に入る馬。"""
    ok = pop & (codes >= 0)
    size = int(codes.max()) + 1 if len(codes) and codes.max() >= 0 else 1
    return (np.bincount(codes[ok], minlength=size).astype(float),
            np.bincount(codes[ok], weights=y[ok], minlength=size))


def _chain_rates(levels: list[np.ndarray], y: np.ndarray, pop: np.ndarray, defined: np.ndarray, min_n: float) -> np.ndarray:
    """各馬の普段の好走率: levels（狭いセル → 広いセル）の順に、頭数が min_n 以上の最初のセルの好走率（最後のセルは頭数1以上なら
    そのまま使う）。defined でない馬（その軸の値が無い馬）は NaN。"""
    out = np.full(len(y), np.nan)
    done = ~defined
    for i, codes in enumerate(levels):
        last = i == len(levels) - 1
        cnt, hit = _counts(codes, y, pop)
        idx = np.where(codes >= 0, codes, 0)
        n_i = cnt[idx]
        take = ~done & (codes >= 0) & (n_i > 0) & ((n_i >= min_n) | last)
        out[take] = hit[idx][take] / n_i[take]
        done = done | take
    return out


@dataclass
class Baselines:
    """好走の定義（mode）と母集団（新馬を含めるか）ごとの普段の好走率。Prepared が1回だけ作って持つ。
    b[軸] = 各馬の、その馬の軸の値のセルの普段の好走率（全行ぶん。軸の値が無い馬は NaN）。軸 = pos3（4角位置帯 前/中/後。掛け合わせの
    脚質も同じ）・waku・quad・vert・sire・bms・top:{指数}（その指数の1〜3位）・pair:{A}>{B}（対立軸の「A優位」の側。PAIRS の
    6組 × 2側）・nige／nige_tier／nige_pace（逃げ残りチェックの逃げ・先行（逃げ除く前）の、全体・クラス層別・ペース別のセル）。
    p_all = 同じ芝ダ・頭数帯の全馬の好走率。
    cross[組の名前] = (文脈の種類 "s"（芝ダ）/ "ps"（場所 × 芝ダ）, 文脈ごとの好走率, 文脈ごとの頭数)。"""
    mode: str
    include_shinba: bool
    min_n: float
    b: dict[str, np.ndarray]
    p_all: np.ndarray
    cross: dict[str, tuple[str, np.ndarray, np.ndarray]]


# 掛け合わせ（2軸・3軸）の組。文脈は 芝ダ（"s"）、枠×脚質（2軸）だけ 場所 × 芝ダ（"ps"）
CROSS2 = (("waku", "pos"), ("waku", "stride"), ("pos", "stride"), ("waku", "yasui"), ("pos", "yasui"), ("waku", "quad"),
          ("pos", "quad"), ("pos", "sire"), ("waku", "sire"))
CROSS3 = (("waku", "pos", "stride"), ("waku", "pos", "yasui"))


def quad_values(values) -> list[str]:
    """騎手の象限の値の並び: 決まった4つ（QUADRANTS）→ それ以外にある値（名前順）。"""
    extra = {v for v in pd.unique(np.asarray(values, dtype=object)) if v} - set(QUADRANTS)
    return list(QUADRANTS) + sorted(extra)


def cross_context(axes: tuple[str, ...]) -> str:
    return "ps" if tuple(axes) == ("waku", "pos") else "s"

# ---------------------------------------------------------------------------
# キャッシュ（master_csv/__bias_cache__.csv.gz ＋ .json）
# ---------------------------------------------------------------------------
def save_cache(frame: pd.DataFrame, info: dict, sig: str, master_dir: Path | str) -> Path:
    """UTF-8・gzip（見出しに時刻・名前を入れない）。一時ファイルに少しずつ書いてから置き換える。"""
    d = Path(master_dir)
    d.mkdir(parents=True, exist_ok=True)
    path, meta = d / CACHE_FILE, d / CACHE_META
    tmp = d / (CACHE_FILE + ".part")
    try:
        with open(tmp, "wb") as f:
            with gzip.GzipFile(filename="", mode="wb", fileobj=f, compresslevel=4, mtime=0) as gz:
                with io.TextIOWrapper(gz, encoding="utf-8", newline="") as text:
                    frame.to_csv(text, index=False, float_format="%.10g", chunksize=50000)      # 3.0 ではなく 3 と書く
        os.replace(tmp, path)
        tmp = d / (CACHE_META + ".part")
        tmp.write_text(json.dumps({"version": VERSION, "signature": sig, "rows": int(len(frame)), "info": info},
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, meta)
    finally:
        for p in (d / (CACHE_FILE + ".part"), d / (CACHE_META + ".part")):
            try:
                p.unlink()
            except OSError:
                pass
    return path


def load_cache(master_dir: Path | str, sig: str) -> tuple[pd.DataFrame, dict] | None:
    """印が同じキャッシュ。無い・印や版が違う・読めない・列や行数が違うときは None（作り直す）。"""
    d = Path(master_dir)
    try:
        meta = json.loads((d / CACHE_META).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("version") != VERSION or meta.get("signature") != sig \
            or not isinstance(meta.get("info"), dict):
        return None
    try:
        df = pd.read_csv(d / CACHE_FILE, encoding="utf-8", dtype={c: str for c in STR_COLS}, keep_default_na=False,
                         na_values=[""])
    except Exception:
        return None
    cols = all_columns()
    if list(df.columns) != cols or len(df) != meta.get("rows"):
        return None
    try:
        df = as_categories(df)
        for c in cols[len(STR_COLS):]:
            df[c] = pd.to_numeric(df[c], errors="raise").astype("float64")
    except (ValueError, TypeError):
        return None
    return df, meta["info"]


# ---------------------------------------------------------------------------
# メモリの表
# ---------------------------------------------------------------------------
class Prepared:
    """検索・集計に使う形: 1頭1行の表 df と、レース単位の配列（r_…）・各馬のレースの番号 horse_race。"""

    def __init__(self, frame: pd.DataFrame, info: dict, origin: str = "built", signature: str = ""):
        self.df = frame
        self.info = info
        self.origin = origin                    # "built"（元から作った）/ "cache"（キャッシュを読んだ）
        self.signature = signature              # 元のファイルの印
        codes, _uniq = pd.factorize(frame["rid16"])
        self.horse_race = np.asarray(codes, dtype=np.int64)
        _u, first = np.unique(self.horse_race, return_index=True) if len(frame) else (np.array([]), np.array([], dtype=int))
        self.races = frame.iloc[first][list(RACE_COLS)].reset_index(drop=True)
        r = self.races
        self.r_date = r["date"].to_numpy(dtype=object)
        self.r_place = r["place"].to_numpy(dtype=object)
        self.r_surface = r["surface"].to_numpy(dtype=object)
        self.r_band = r["band"].to_numpy(dtype=object)
        self.r_tier = r["tier"].to_numpy(dtype=object)
        self.r_cls = r["cls"].to_numpy(dtype=object)
        self.r_going = r["going"].to_numpy(dtype=object)
        self.r_fence = r["fence"].to_numpy(dtype=object)
        self.r_wind_dir = r["wind_dir"].to_numpy(dtype=object)
        self.r_num = {c: r[c].to_numpy(dtype=float) for c in ("day", "cushion", "moist", "precip", "temp", "wind")}
        self._prepare_codes()
        self._base_lock = threading.Lock()
        self._base_cache: dict[tuple, Baselines] = {}
        for hm in HIT_MODES:                    # 既定の母集団（新馬を除く）の普段の好走率は、ここで1回だけ作る
            self.baselines(hm, False)

    @property
    def has_fence(self) -> bool:
        return bool(self.info.get("has_fence"))

    def _prepare_codes(self) -> None:
        """全行の番号（芝ダ・頭数帯・場所・各軸の値）と、好走の定義ごとの好走フラグ（y）・対象（valid）。"""
        df = self.df
        n = df["n"].to_numpy(dtype=float)
        self.c_s = np.where(df["surface"].astype(object).to_numpy() == "芝", 0, 1).astype(np.int64)
        self.c_hb = head_band_codes(n)
        self.c_pl = pd.Series(df["place"].astype(object)).map({p: i for i, p in enumerate(JRA_PLACES)}) \
            .fillna(-1).to_numpy(dtype=np.int64)
        self.c_ps = np.where(self.c_pl >= 0, self.c_pl * 2 + self.c_s, -1).astype(np.int64)
        c4 = df["c4"].to_numpy(dtype=float)
        pos3 = pos3_codes(c4, n)
        style = df["style"].astype(object).to_numpy()
        with np.errstate(invalid="ignore"):
            waku = df["waku"].to_numpy(dtype=float)
            wok = (n >= WAKU_MIN_HEADS) & ~np.isnan(waku)
            self.code = {
                "pos3": pos3,
                "waku": np.where(wok & (waku >= 1) & (waku <= 3), 0, np.where(wok & (waku >= 4) & (waku <= 6), 1,
                                 np.where(wok & (waku >= 7) & (waku <= 8), 2, -1))).astype(np.int64),
                # 逃げ残りチェック: 0 = 逃げ・1 = 先行（逃げ除く前）＝ 4角「前」で脚質が分かり逃げでない馬
                "nige": np.where(style == "逃げ", 0, np.where((pos3 == 0) & (style != "") & (style != "逃げ"), 1, -1)
                                 ).astype(np.int64),
            }
        self.labels: dict[str, list[str]] = {"pos3": list(POS_LABELS), "waku": ["内", "中", "外"], "nige": list(NIGE_LABELS)}
        tier = df["tier"].astype(object).to_numpy()
        self.c_tier = np.select([tier == t for t in TIERS], list(range(len(TIERS))), default=-1).astype(np.int64)
        pace = df["pace"].astype(object).to_numpy()
        self.c_pace = np.select([pace == p for p in PACES], list(range(len(PACES))), default=-1).astype(np.int64)
        for key, col, fixed in (("quad", "quad", QUADRANTS), ("vert", "vert", None), ("sire", "sire", None), ("bms", "bms", None)):
            vals = df[col].astype(object).to_numpy()
            # 象限は決まった4つを先に（マトリクスにそれ以外の表記があれば、その値も後ろに足す。外すと普段の率が無くなる）
            names = list(fixed or ()) + sorted({v for v in vals if v} - set(fixed or ()))
            pos = {v: i for i, v in enumerate(names)}
            self.code[key] = np.array([pos.get(v, -1) for v in vals], dtype=np.int64) if len(vals) else np.zeros(0, np.int64)
            self.labels[key] = names
        with np.errstate(invalid="ignore"):
            self.top = {ind: df[rank_col(ind)].to_numpy(dtype=float) <= TOP_RANK for ind in INDICATORS}
        self.pair: dict[str, np.ndarray] = {}        # 対立軸の各側（pair:{A}>{B}）に入る馬
        for pa, pb in PAIRS:
            _both, m_a, m_b = pair_masks(df[rank_col(pa)].to_numpy(dtype=float), df[rank_col(pb)].to_numpy(dtype=float))
            self.pair[pair_key(pa, pb)], self.pair[pair_key(pb, pa)] = m_a, m_b
        self.shinba = df["cls"].astype(object).to_numpy() == "新馬"
        p3 = df["p3"].to_numpy(dtype=float)
        hit_bias = bias_hits(df["fin"].to_numpy(dtype=float), df["pop"].to_numpy(dtype=float), c4, self.horse_race, n)
        self.y = {"top3": np.nan_to_num(p3), "bias": np.nan_to_num(hit_bias)}
        self.valid = {"top3": np.ones(len(df), dtype=bool), "bias": ~np.isnan(hit_bias)}

    def baselines(self, hit_mode: str = "bias", include_shinba: bool = False) -> Baselines:
        """普段の好走率（好走の定義・母集団ごとに1回だけ作って持つ。BASELINE_MIN_N を変えたら作り直す）。"""
        hit_mode = hit_mode if hit_mode in HIT_MODES else "bias"
        key = (hit_mode, bool(include_shinba), float(BASELINE_MIN_N))
        with self._base_lock:
            got = self._base_cache.get(key)
            if got is None:
                got = self._base_cache[key] = self._build_baselines(hit_mode, bool(include_shinba), float(BASELINE_MIN_N))
            return got

    def _build_baselines(self, hit_mode: str, include_shinba: bool, min_n: float) -> Baselines:
        """全期間のデータから、軸ごとのセルの好走率を数える（np.bincount。全行で数回ずつ）。
        母集団 = その定義の対象の馬（バイアス好走は人気の分かる馬）。新馬は include_shinba のときだけ入れる。
        セル（狭い → 広い。頭数が min_n 未満なら次へ。最後のセルはそのまま）:
          4角位置帯（前/中/後）: (場所, 芝ダ, 頭数帯) → (芝ダ, 頭数帯) → 芝ダ（その位置帯） → 芝ダの全馬
          逃げ残りチェック（逃げ／先行（逃げ除く前））: 全体 = 4角位置帯と同じ順。クラス層別 = (芝ダ, クラス層) → 芝ダ（その区分）
            → 芝ダの全馬。ペース別 = (芝ダ, ペース S系/M/H系) → 芝ダ（その区分） → 芝ダの全馬
          枠（内/中/外。12頭立て以上）: (場所, 芝ダ) → 芝ダ（その枠帯） → 芝ダの全馬
          指数の1〜3位・対立軸の各側（pair:{A}>{B}）・騎手の象限・縦軸3値: (芝ダ, 頭数帯) → 芝ダ（その区分） → 芝ダの全馬
          父タイプ名・母父タイプ名: 芝ダ（その系統） → 芝ダの全馬
          掛け合わせ: 文脈（芝ダ。枠×脚質の2軸は 場所 × 芝ダ）× その組。頭数の足りない組は、集計のときに各馬の単一軸の率から
          独立近似 min(1, p_all × Π(p_k / p_all))（p_all = 同じ芝ダ・頭数帯の全馬の好走率）"""
        y, pop = self.y[hit_mode], self.valid[hit_mode] & (include_shinba | ~self.shinba)
        s, hb, pl = (self.c_s, 2), (self.c_hb, 3), (self.c_pl, len(JRA_PLACES))
        all_s = self.c_s
        b: dict[str, np.ndarray] = {}
        for key in ("pos3", "nige"):
            c = (self.code[key], len(self.labels[key]))
            b[key] = _chain_rates([_cc(pl, s, hb, c), _cc(s, hb, c), _cc(s, c), all_s], y, pop, c[0] >= 0, min_n)
        c = (self.code["nige"], len(NIGE_LABELS))
        b["nige_tier"] = _chain_rates([_cc(s, (self.c_tier, len(TIERS)), c), _cc(s, c), all_s], y, pop, c[0] >= 0, min_n)
        b["nige_pace"] = _chain_rates([_cc(s, (self.c_pace, len(PACES)), c), _cc(s, c), all_s], y, pop, c[0] >= 0, min_n)
        c = (self.code["waku"], 3)
        b["waku"] = _chain_rates([_cc(pl, s, c), _cc(s, c), all_s], y, pop, c[0] >= 0, min_n)
        for key in ("quad", "vert"):
            c = (self.code[key], max(1, len(self.labels[key])))
            b[key] = _chain_rates([_cc(s, hb, c), _cc(s, c), all_s], y, pop, c[0] >= 0, min_n)
        for key in ("sire", "bms"):
            c = (self.code[key], max(1, len(self.labels[key])))
            b[key] = _chain_rates([_cc(s, c), all_s], y, pop, c[0] >= 0, min_n)
        for ind in INDICATORS:
            t = (np.where(self.top[ind], 0, -1).astype(np.int64), 1)
            b["top:" + ind] = _chain_rates([_cc(s, hb, t), _cc(s, t), all_s], y, pop, self.top[ind], min_n)
        for key, side in self.pair.items():
            t = (np.where(side, 0, -1).astype(np.int64), 1)
            b[key] = _chain_rates([_cc(s, hb, t), _cc(s, t), all_s], y, pop, side, min_n)
        p_all = _chain_rates([_cc(s, hb)], y, pop, self.c_hb >= 0, 0)
        return Baselines(hit_mode, include_shinba, min_n, b, p_all, self._cross_tables(y, pop))

    def cross_dims(self) -> dict[str, list[tuple[list[str], np.ndarray]]]:
        """掛け合わせの軸 → 次元のリスト（[(ラベルの並び, 番号の配列)]）。指数の軸は指数ごとに1つの次元（ラベル1つ）。"""
        dims = {"waku": [([f"枠:{v}" for v in self.labels["waku"]], self.code["waku"])],
                "pos": [([f"脚質:{v}" for v in self.labels["pos3"]], self.code["pos3"])],
                "quad": [([f"騎手:{v}" for v in self.labels["quad"]], self.code["quad"])],
                "sire": [([f"父:{v}" for v in self.labels["sire"]], self.code["sire"])]}
        for axis, names in (("stride", STRIDE_MAIN), ("yasui", YASUI_MAIN)):
            dims[axis] = [([f"{k}1〜3位"], np.where(self.top[k], 0, -1).astype(np.int64)) for k in names]
        return dims

    def _cross_tables(self, y: np.ndarray, pop: np.ndarray) -> dict[str, tuple[str, np.ndarray, np.ndarray]]:
        out: dict[str, tuple[str, np.ndarray, np.ndarray]] = {}
        dims = self.cross_dims()
        for axes in CROSS2 + CROSS3:
            kind = cross_context(axes)
            ctx, kctx = (self.c_ps, 2 * len(JRA_PLACES)) if kind == "ps" else (self.c_s, 2)
            for members in itertools.product(*(dims[a] for a in axes)):
                ks = [max(1, len(labels)) for labels, _codes in members]
                code = _cc((ctx, kctx), *((codes, k) for (_labels, codes), k in zip(members, ks)))
                ok = pop & (code >= 0)
                size = kctx * int(np.prod(ks))
                cnt = np.bincount(code[ok], minlength=size).astype(float).reshape([kctx] + ks)
                hit = np.bincount(code[ok], weights=y[ok], minlength=size).reshape([kctx] + ks)
                for idx in itertools.product(*(range(len(labels)) for labels, _codes in members)):
                    label = " × ".join(members[j][0][i] for j, i in enumerate(idx))
                    n_c = cnt[(slice(None),) + idx]
                    with np.errstate(invalid="ignore", divide="ignore"):
                        rate = np.where(n_c > 0, hit[(slice(None),) + idx] / np.where(n_c > 0, n_c, 1), np.nan)
                    out[label] = (kind, rate, n_c)
        return out


def load(csv_dir=None, marks_dir=None, ext_dir=None, matrix_path=None, master_dir=None, log: Logger | None = None,
         save: bool = True, rebuild: bool = False, src: Sources | None = None) -> Prepared:
    """表を用意する（同期）。印が同じキャッシュがあれば読み、無ければ元から作って書く。基本CSVが無ければ ValueError。"""
    log = log or (lambda m: None)
    src = src or scan_sources(csv_dir, marks_dir, ext_dir, matrix_path)
    if not src.bases:
        raise ValueError("基本CSV（csv_files/全場_タイムM.csv）がありません")
    mdir = Path(master_dir) if master_dir is not None else config.bias_cache_dir()
    sig = signature(src)
    if not rebuild:
        got = load_cache(mdir, sig)
        if got is not None:
            log(f"[INFO] 馬場バイアス: {CACHE_FILE} を読みました（{len(got[0])} 行）")
            return Prepared(got[0], got[1], "cache", sig)
    frame, info = build_frame(src, log)
    if save:
        try:
            save_cache(frame, info, sig, mdir)
        except OSError as e:
            log(f"[WARN] 馬場バイアス: {CACHE_FILE} を書けません（{e}）。メモリの表で続けます")
    return Prepared(frame, info, "built", sig)


@dataclass
class Snapshot:
    state: str                     # ready / preparing / nobase / error
    data: Prepared | None = None
    error: str = ""
    busy: bool = False             # 裏で読み込み・構築中（ready でも、元のファイルが変わって作り直している間は True）


class Store:
    """プロセスの中で1つの表を持つ。元のファイルの確認・読み込み・構築は裏のスレッドで行い、要求は待たせない。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._reset()

    def _reset(self, loc=None):
        self.loc = loc
        self.data: Prepared | None = None
        self.sig = ""
        self.checked: float | None = None
        self.thread: threading.Thread | None = None
        self.error = ""
        self.nobase = False
        self.loading = False       # 元のファイルが変わって、読み込み・構築をしている間
        self.builds = 0            # 表を用意した回数（読み込み・構築。テスト・確認用）
        self.scans = 0             # 元のファイルを確認した回数

    @staticmethod
    def location() -> tuple:
        return tuple(str(p) for p in (config.csv_dir(), config.race_marks_dir(), config.ext_dir(),
                                      config.jockey_matrix_path(), config.bias_cache_dir()))

    def reset(self) -> None:
        with self._lock:
            t = self.thread
        if t is not None:
            t.join()
        with self._lock:
            self._reset()

    def snapshot(self, refresh: bool = False, wait: bool = False) -> Snapshot:
        loc = self.location()
        with self._lock:
            if loc != self.loc:                      # 置き場所が変わった（環境変数）。前の表は使わない
                self._reset(loc)
            t = self.thread
            if t is None or not t.is_alive():
                now = CLOCK()
                if refresh or self.checked is None or now - self.checked >= CHECK_INTERVAL:
                    if not base_csv_paths(loc[0]):   # 基本CSVが無いことは、その場で分かる
                        self.data, self.sig, self.nobase, self.error, self.checked = None, "", True, "", now
                        t = None
                    else:
                        self.nobase = False
                        t = threading.Thread(target=self._work, args=(loc,), daemon=True, name="bias-build")
                        self.thread = t
                        t.start()
        if wait and t is not None:
            t.join()
        with self._lock:
            busy = self.thread is not None and self.thread.is_alive()
            if self.data is not None:
                return Snapshot("ready", self.data, self.error, busy and self.loading)
            if busy:
                return Snapshot("preparing", busy=True)
            if self.nobase:
                return Snapshot("nobase")
            return Snapshot("error", error=self.error or "表を用意できませんでした")

    def _work(self, loc: tuple) -> None:
        csv_dir, marks_dir, ext_dir, matrix_path, master_dir = loc
        try:
            src = scan_sources(csv_dir, marks_dir, ext_dir, matrix_path)
            with self._lock:
                if self.loc == loc:
                    self.scans += 1
            if not src.bases:
                with self._lock:
                    if self.loc == loc:
                        self.data, self.sig, self.nobase, self.error = None, "", True, ""
                return
            sig = signature(src)
            with self._lock:
                same = self.loc == loc and self.data is not None and self.sig == sig
            if same:
                return
            with self._lock:
                if self.loc == loc:
                    self.loading = True
            data = load(master_dir=master_dir, src=src)
            with self._lock:
                if self.loc == loc:
                    self.data, self.sig, self.error, self.nobase = data, sig, "", False
                    self.builds += 1
        except Exception as e:                       # どんな失敗でも画面に理由を出す（500 にしない）
            with self._lock:
                if self.loc == loc:
                    self.error = f"{type(e).__name__}: {e}"
        finally:
            with self._lock:
                if self.loc == loc:
                    self.checked = CLOCK()
                    self.loading = False


STORE = Store()


# ---------------------------------------------------------------------------
# 検索
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class Query:
    place: str = ""
    surface: str = ""
    goings: tuple[str, ...] = ()
    fences: tuple[str, ...] = ()
    day: int | None = None
    day_tol: int = DAY_TOL
    cushion: float | None = None
    cushion_tol: float = CUSHION_TOL
    moist: float | None = None
    moist_tol: float | None = None             # None = 既定（芝 ±2.5／ダ ±2.0）
    precip: tuple[int, ...] = ()
    temp_lo: float | None = None
    temp_hi: float | None = None
    temp_margin: float = TEMP_MARGIN
    wind_lo: float | None = None
    wind_hi: float | None = None
    wind_margin: float = WIND_MARGIN
    wind_dirs: tuple[str, ...] = ()
    band: str = ""
    tier: str = ""
    shinba: bool = False
    min_n: float = MIN_N
    min_e: float = MIN_E
    top_n: int = TOP_N
    hit_mode: str = "bias"                     # 好走の定義: bias（バイアス好走・既定）/ top3（3着以内）

    @property
    def ready(self) -> bool:
        return self.place in JRA_PLACES and self.surface in SURFACES and bool(self.goings)

    @property
    def moist_width(self) -> float:
        return MOIST_TOL.get(self.surface, 2.5) if self.moist_tol is None else self.moist_tol

    @property
    def temp_range(self) -> tuple[float, float] | None:
        """気温の 最低・最高（片方だけならその値を両方に。逆なら入れ替える）。指定なしは None。"""
        return _pair(self.temp_lo, self.temp_hi)

    @property
    def wind_range(self) -> tuple[float, float] | None:
        return _pair(self.wind_lo, self.wind_hi)

    @property
    def include_shinba(self) -> bool:
        """集計の範囲に新馬戦が入るか（scope_mask と同じ: 新馬を含めるにチェックがあり、クラス層が「全体」）。"""
        return bool(self.shinba and not self.tier)

    @property
    def mode_hit(self) -> str:
        return self.hit_mode if self.hit_mode in HIT_MODES else "bias"

    @property
    def calm(self) -> bool:
        """風速の特則: 最高が 2.5 以下なら「風速がその値以下のレース全部」（風向きは見ない）。"""
        w = self.wind_range
        return w is not None and w[1] <= CALM_WIND + EPS


def _pair(lo, hi):
    if lo is None and hi is None:
        return None
    lo = hi if lo is None else lo
    hi = lo if hi is None else hi
    return (min(lo, hi), max(lo, hi))


def relaxed(q: Query) -> Query:
    """任意の数値条件を1段階ゆるめた検索: 開催日目の幅 +1・クッション値の幅 +0.5・含水率の幅 芝 +1.5／ダ +2.0（既定の幅なら
    どちらも ±4.0）・気温の上下 +1.0・風速の上下 +0.5・降水量は選んだ区分の隣の区分も。"""
    near = sorted({j for i in q.precip for j in (i - 1, i, i + 1) if 0 <= j < len(PRECIP_BINS)})
    return dataclasses.replace(q, day_tol=q.day_tol + RELAX["day"], cushion_tol=q.cushion_tol + RELAX["cushion"],
                               moist_tol=q.moist_width + RELAX_MOIST.get(q.surface, RELAX_MOIST["芝"]), temp_margin=q.temp_margin + RELAX["temp"],
                               wind_margin=q.wind_margin + RELAX["wind"], precip=tuple(near))


@dataclass
class Cond:
    key: str                 # going / fence / day / cushion / moist / precip / temp / wind / wind_dir
    ok: np.ndarray           # 範囲のレースごとの 一致
    values: np.ndarray | None = None      # 数の条件の値
    lo: float | None = None
    hi: float | None = None
    penalize: bool = True    # 類似度の減点に使うか（風速の特則は「以下なら全部」なので使わない）

    @property
    def center(self):
        return None if self.lo is None else (self.lo + self.hi) / 2

    @property
    def tol(self):
        return None if self.lo is None else (self.hi - self.lo) / 2


def _between(v: np.ndarray, lo: float, hi: float) -> np.ndarray:
    with np.errstate(invalid="ignore"):
        return (v >= lo - EPS) & (v <= hi + EPS)


def wind_limits(q: Query) -> tuple[float, float] | None:
    """風速の範囲: 特則なら [0, 最高（緩和したぶん広げる）]、それ以外は [max(0, 最低 − 幅), 最高 + 幅]。"""
    w = q.wind_range
    if w is None:
        return None
    if q.calm:
        return (0.0, CALM_WIND + (q.wind_margin - WIND_MARGIN))
    return (max(0.0, w[0] - q.wind_margin), w[1] + q.wind_margin)


def conditions(data: Prepared, q: Query, ix: np.ndarray) -> list[Cond]:
    """「似ているか」の条件（レース単位。指定したものだけ）。値がそのレースに無ければ不一致。"""
    out = [Cond("going", np.isin(data.r_going[ix], list(q.goings)))]
    turf = q.surface == "芝"
    if q.fences and turf and data.has_fence:
        out.append(Cond("fence", np.isin(data.r_fence[ix], list(q.fences))))
    if q.day is not None:
        v = data.r_num["day"][ix]
        out.append(Cond("day", _between(v, q.day - q.day_tol, q.day + q.day_tol), v, q.day - q.day_tol, q.day + q.day_tol))
    if q.cushion is not None and turf:
        v = data.r_num["cushion"][ix]
        lo, hi = q.cushion - q.cushion_tol, q.cushion + q.cushion_tol
        out.append(Cond("cushion", _between(v, lo, hi), v, lo, hi))
    if q.moist is not None:
        v = data.r_num["moist"][ix]
        lo, hi = q.moist - q.moist_width, q.moist + q.moist_width
        out.append(Cond("moist", _between(v, lo, hi), v, lo, hi))
    if q.precip:
        v = data.r_num["precip"][ix]
        with np.errstate(invalid="ignore"):
            b = sum((v > e + EPS).astype(int) for e in PRECIP_EDGES)
        out.append(Cond("precip", np.isin(b, list(q.precip)) & ~np.isnan(v), v))
    t = q.temp_range
    if t is not None:
        v = data.r_num["temp"][ix]
        lo, hi = t[0] - q.temp_margin, t[1] + q.temp_margin
        out.append(Cond("temp", _between(v, lo, hi), v, lo, hi))
    w = wind_limits(q)
    if w is not None:
        v = data.r_num["wind"][ix]
        out.append(Cond("wind", _between(v, w[0], w[1]), v, w[0], w[1], penalize=not q.calm))
    if q.wind_dirs and not q.calm:
        out.append(Cond("wind_dir", np.isin(data.r_wind_dir[ix], list(q.wind_dirs))))
    return out


def scope_mask(data: Prepared, q: Query) -> np.ndarray:
    """集計の範囲（その場所・その芝ダの、距離帯・クラス層・新馬の指定に入るレース）。"""
    m = (data.r_place == q.place) & (data.r_surface == q.surface)
    if q.band:
        m &= data.r_band == q.band
    if q.tier:
        m &= data.r_tier == q.tier                   # 新馬は 下級・上級 のどちらにも入らない
    elif not q.shinba:
        m &= data.r_cls != "新馬"
    return m


def ignored_notes(data: Prepared, q: Query) -> list[str]:
    """指定したが使わなかった条件の説明。"""
    out = []
    if q.fences and q.surface != "芝":
        out.append("仮柵は芝だけの条件なので無視しました")
    elif q.fences and not data.has_fence:
        out.append("基本CSVに コース区分（仮柵）の列が無いので、仮柵の条件は無視しました")
    if q.cushion is not None and q.surface != "芝":
        out.append("クッション値は芝だけの条件なので無視しました")
    if q.calm and q.wind_dirs:
        out.append(f"風速の最高が {CALM_WIND} m/s 以下なので、風速 {CALM_WIND} m/s 以下のレース全部を対象にし、風向きの条件は無視しました")
    return out


@dataclass
class DayRow:
    date: str
    kaisai: str = ""
    day: int | None = None
    fence: str = ""
    going: str = ""
    n_match: int = 0
    n_all: int = 0
    cushion: float | None = None
    moist: float | None = None
    precip: float | None = None
    temp_lo: float | None = None
    temp_hi: float | None = None
    wind_lo: float | None = None
    wind_hi: float | None = None
    wind_dir: str = ""
    sim: float = 0.0
    relaxed: bool = False
    gaps: list[str] = field(default_factory=list)
    checked: bool = False
    weight: float = 1.0

    @property
    def date_text(self) -> str:
        return f"{self.date[:4]}-{self.date[4:6]}-{self.date[6:8]}" if len(self.date) == 8 else self.date


@dataclass
class SearchResult:
    q: Query
    days: list[DayRow]
    scope: np.ndarray            # 範囲のレースの番号
    exact: np.ndarray            # scope と同じ長さ: 完全一致
    loose: np.ndarray            # scope と同じ長さ: 緩和した条件での一致（緩和しなければ exact と同じ）
    relax_tried: bool = False
    notes: list[str] = field(default_factory=list)

    @property
    def exact_days(self) -> list[DayRow]:
        return [d for d in self.days if not d.relaxed]

    @property
    def relaxed_days(self) -> list[DayRow]:
        return [d for d in self.days if d.relaxed]


def _mean(v: np.ndarray) -> float | None:
    v = v[~np.isnan(v)]
    return float(v.mean()) if len(v) else None


def _mode(values: Iterable[str]) -> str:
    c: dict[str, int] = {}
    for v in values:
        if v:
            c[v] = c.get(v, 0) + 1
    return max(c, key=lambda k: (c[k], k)) if c else ""


def similarity(n_match: int, n_all: int, conds: list[Cond], rows: np.ndarray) -> float:
    """類似度 = 100 × 該当R数/全R数 − Σ（数の条件ごとに）5 × min(1, |その日の該当レースの平均 − 指定の中央| / 許容幅)。0 未満は 0。"""
    s = 100.0 * n_match / n_all if n_all else 0.0
    for c in conds:
        if c.lo is None or not c.penalize:
            continue
        m = _mean(c.values[rows])
        if m is None:
            continue
        diff = abs(m - c.center)
        s -= 5.0 * (min(1.0, diff / c.tol) if c.tol > EPS else (0.0 if diff <= EPS else 1.0))
    return max(0.0, s)


def _gap_text(key: str, q: Query, value: float, lo: float | None, hi: float | None) -> str:
    """緩和候補のズレの説明（例「開催日目 6（4±1 から +1）」）。"""
    delta = 0.0 if lo is None else (value - hi if value > hi else value - lo)
    if key == "day":
        return f"開催日目 {value:.0f}（{q.day}±{q.day_tol} から {delta:+.0f}）"
    if key == "cushion":
        return f"クッション値 {value:.1f}（{fmt_g(q.cushion)}±{fmt_g(q.cushion_tol)} から {delta:+.1f}）"
    if key == "moist":
        return f"含水率 {value:.1f}（{fmt_g(q.moist)}±{fmt_g(q.moist_width)} から {delta:+.1f}）"
    if key == "temp":
        t = q.temp_range
        rng = fmt_g(t[0]) if t[0] == t[1] else f"{fmt_g(t[0])}〜{fmt_g(t[1])}"
        return f"気温 {value:.1f}（{rng}±{fmt_g(q.temp_margin)} から {delta:+.1f}）"
    if key == "wind":
        w = q.wind_range
        if q.calm:
            return f"風速 {value:.1f}（{fmt_g(CALM_WIND)}以下 から {delta:+.1f}）"
        rng = fmt_g(w[0]) if w[0] == w[1] else f"{fmt_g(w[0])}〜{fmt_g(w[1])}"
        return f"風速 {value:.1f}（{rng}±{fmt_g(q.wind_margin)} から {delta:+.1f}）"
    if key == "precip":
        b = precip_bin(value)
        chosen = "・".join(PRECIP_BINS[i] for i in q.precip)
        return f"降水量 {value:.1f}（区分 {chosen} の隣の区分 {PRECIP_BINS[b] if b is not None else ''}）"
    return ""


def search(data: Prepared, q: Query, sort: str = "sim") -> SearchResult:
    """条件に合うレースのある開催日の一覧。完全一致が RELAX_MAX_DAYS 日以下なら、1段階ゆるめた候補も足す。"""
    scope = np.flatnonzero(scope_mask(data, q))
    conds = conditions(data, q, scope)
    exact = np.logical_and.reduce([c.ok for c in conds]) if len(scope) else np.zeros(0, dtype=bool)
    dates = data.r_date[scope]
    exact_dates = set(dates[exact].tolist())
    res = SearchResult(q, [], scope, exact, exact, notes=ignored_notes(data, q))
    if len(exact_dates) <= RELAX_MAX_DAYS and len(scope):
        res.loose = np.logical_and.reduce([c.ok for c in conditions(data, relaxed(q), scope)])
        res.relax_tried = True
    order: dict[str, list[int]] = {}
    for i, d in enumerate(dates.tolist()):
        order.setdefault(d, []).append(i)
    races = data.races
    for d, rows_l in order.items():
        rows = np.asarray(rows_l)
        is_exact = d in exact_dates
        hit = rows[(exact if is_exact else res.loose)[rows]]
        if not len(hit):
            continue
        sub = races.iloc[scope[rows]]
        num = {k: data.r_num[k][scope[rows]] for k in ("cushion", "moist", "precip", "temp", "wind")}
        day_v = data.r_num["day"][scope[rows]]
        row = DayRow(date=d, kaisai=_mode(sub["kaisai"]), day=int(day_v[0]) if not np.isnan(day_v[0]) else None,
                     fence="/".join(sorted({f for f in sub["fence"] if f})),
                     going="/".join(GOING_LABELS[g] for g in GOINGS if g in set(sub["going"])),
                     n_match=int(len(hit)), n_all=int(len(rows)), cushion=_mean(num["cushion"]), moist=_mean(num["moist"]),
                     precip=_mean(num["precip"]), wind_dir=_mode(sub["wind_dir"]), relaxed=not is_exact)
        for k in ("temp", "wind"):
            v = num[k][~np.isnan(num[k])]
            if len(v):
                setattr(row, f"{k}_lo", float(v.min()))
                setattr(row, f"{k}_hi", float(v.max()))
        row.sim = similarity(len(hit), len(rows), conds, hit)
        row.checked = is_exact
        row.weight = 1.0 if is_exact else 0.5
        if not is_exact:
            for c in conds:                                # 緩和で初めて合ったレースの、もとの条件から外れた値
                if c.values is None:
                    continue
                off = hit[~c.ok[hit]]
                m = _mean(c.values[off]) if len(off) else None
                if m is not None:
                    row.gaps.append(_gap_text(c.key, q, m, c.lo, c.hi))
        res.days.append(row)
    if sort == "date":
        res.days.sort(key=lambda r: (r.relaxed, -int(r.date)))
    else:
        res.days.sort(key=lambda r: (r.relaxed, -r.sim, -int(r.date)))
    return res


def apply_picks(res: SearchResult, picked: Iterable[str] | None = None, weights: dict[str, float] | None = None) -> None:
    """採用日と重みを一覧に反映する。picked = 採用する日付（None なら既定: 完全一致の日を全部・緩和候補は不採用）。
    weights = {日付: 重み}（無い日は既定: 完全一致 1.0・緩和候補 0.5）。"""
    chosen = None if picked is None else set(picked)
    for d in res.days:
        if weights and d.date in weights:
            d.weight = float(weights[d.date])
        if chosen is not None:
            d.checked = d.date in chosen


def select(data: Prepared, res: SearchResult, mode: str = "match") -> pd.DataFrame:
    """採用した開催日の集計対象の馬（表の行に、その日の重み w を足したもの）。
    mode "match" = 条件一致レースのみ（緩和候補の日は緩和した条件での一致）／"all" = 採用日の全レース（集計の範囲の中）。
    検索条件の好走の定義（res.q.hit_mode）の列も足す: y（好走 1/0）・valid（対象。バイアス好走は人気の分かる馬）・
    b_{軸}（普段の好走率。Baselines.b）・p_all・ctx_s・ctx_ps（掛け合わせの文脈）・hit_mode。"""
    weight = np.zeros(len(data.races))
    dates = data.r_date[res.scope]
    for d in res.days:
        if not d.checked:
            continue
        m = dates == d.date
        if mode != "all":
            m = m & (res.loose if d.relaxed else res.exact)
        weight[res.scope[m]] = d.weight
    w = weight[data.horse_race]
    keep = w > 0
    pos = np.flatnonzero(keep)
    hm = res.q.mode_hit
    base = data.baselines(hm, res.q.include_shinba)
    extra = {"w": w[keep], "y": data.y[hm][pos], "valid": data.valid[hm][pos], "p_all": base.p_all[pos],
             "ctx_s": data.c_s[pos], "ctx_ps": data.c_ps[pos]}
    extra.update({"b_" + k: v[pos] for k, v in base.b.items()})
    sel = data.df[keep]
    sel = pd.concat([sel, pd.DataFrame(extra, index=sel.index)], axis=1)
    sel["hit_mode"] = hm
    return sel


# ---------------------------------------------------------------------------
# 集計（O/E）
# ---------------------------------------------------------------------------
def verdict(oe: float | None) -> str:
    if oe is None:
        return "母数不足"
    if oe >= OE_HIGH - EPS:
        return "有利"
    if oe <= OE_LOW + EPS:
        return "不利"
    return "平常"


def relative_verdict(rel_oe: float | None, z: float | None) -> str:
    """主要5指数の判定（全体倍率で相対化できたとき）: 相対 O/E が OE_HIGH 以上 かつ z が IND_Z_MIN 以上なら 有利、
    相対 O/E が OE_LOW 以下 かつ z が −IND_Z_MIN 以下なら 不利、それ以外は 平常。"""
    if rel_oe is None or z is None:
        return "平常"
    if rel_oe >= OE_HIGH - EPS and z >= IND_Z_MIN - EPS:
        return "有利"
    if rel_oe <= OE_LOW + EPS and z <= -IND_Z_MIN + EPS:
        return "不利"
    return "平常"


def pair_verdict(a_name: str, b_name: str, row_a: dict, row_b: dict) -> tuple[float | None, str]:
    """対立軸 (A, B) の (比 = A優位の O/E ÷ B優位の O/E, 判定)。片方でも最低母数に届かなければ 母数不足。
    比が OE_HIGH 以上 → 「A寄り」・1/OE_HIGH 以下 → 「B寄り」・その間 → 拮抗。
    B優位の O/E が 0 のとき（比を出せない）: A優位の O/E が正なら「A寄り」・両方 0 なら 拮抗。名前は short_name。"""
    if not row_a["ok"] or not row_b["ok"] or row_a["oe"] is None or row_b["oe"] is None:
        return None, "母数不足"
    oe_a, oe_b = row_a["oe"], row_b["oe"]
    lean_a, lean_b = f"{short_name(a_name)}寄り", f"{short_name(b_name)}寄り"
    if oe_b <= 0:
        return None, lean_a if oe_a > 0 else "拮抗"
    ratio = oe_a / oe_b
    if ratio >= OE_HIGH - EPS:
        return ratio, lean_a
    if ratio <= (1.0 / OE_HIGH) + EPS:
        return ratio, lean_b
    return ratio, "拮抗"


def group_comment(group_oe: float | None) -> str:
    """主要5指数の全体倍率の読み方（画面・Markdown の1行サマリの括弧の中）。"""
    if group_oe is None:
        return ""
    if group_oe >= OE_HIGH - EPS:
        return "上位勢が好走しやすい開催"
    if group_oe <= OE_LOW + EPS:
        return "波乱寄り・上位勢が不振"
    return "普段どおり"


class _Arrays:
    """集計に使う配列（選んだ馬ごと）。select が足した列（y・valid・b_…）があればそれを使い、無ければ（その列の無い表）
    従来どおり 3着以内・全馬が対象・ランダムの基準 min(3, 頭数)/頭数 で数える。"""

    def __init__(self, sel: pd.DataFrame, min_n: float, min_e: float, base: Baselines | None = None):
        self.sel = sel
        self.base = base
        self.min_n, self.min_e = min_n, min_e
        self.w = sel["w"].to_numpy(dtype=float)
        n = sel["n"].to_numpy(dtype=float)
        self.n = n
        with np.errstate(divide="ignore", invalid="ignore"):
            self.e_rand = np.where(n > 0, np.minimum(3.0, n) / n, 0.0)
        if "y" in sel.columns:
            self.y = sel["y"].to_numpy(dtype=float)
            self.valid = sel["valid"].to_numpy(dtype=bool)
            self.hit_mode = str(sel["hit_mode"].iloc[0]) if len(sel) and "hit_mode" in sel.columns else "bias"
        else:
            self.y = sel["p3"].to_numpy(dtype=float)
            self.valid = np.ones(len(sel), dtype=bool)
            self.hit_mode = "top3"
        self.wy = self.w * self.y
        self.race = sel["rid16"].to_numpy(dtype=object)
        c4 = sel["c4"].to_numpy(dtype=float)
        pos = pos3_codes(c4, n)                                            # 頭数別の1/3（前 = 1〜k・後 = n−k+1〜n）
        self.pos_known = pos >= 0
        self.front, self.mid, self.back = pos == 0, pos == 1, pos == 2
        race_code = np.asarray(pd.factorize(self.race)[0], dtype=np.int64)
        self.sashi, self.sashi_target = sashi_flags(sel["fin"].to_numpy(dtype=float) if "fin" in sel.columns
                                                    else np.full(len(sel), np.nan), c4, n, race_code)
        self.style = (sel["style"].astype(object).to_numpy() if "style" in sel.columns
                      else np.full(len(sel), "", dtype=object))
        self.pace = (sel["pace"].astype(object).to_numpy() if "pace" in sel.columns
                     else np.full(len(sel), "", dtype=object))
        self.nige = self.style == "逃げ"
        self.senko = self.front & (self.style != "") & (self.style != "逃げ")
        with np.errstate(invalid="ignore"):
            waku = sel["waku"].to_numpy(dtype=float)
            ok = (n >= WAKU_MIN_HEADS) & ~np.isnan(waku)
            self.waku = {"内": ok & (waku >= 1) & (waku <= 3), "中": ok & (waku >= 4) & (waku <= 6),
                         "外": ok & (waku >= 7) & (waku <= 8)}
            self.waku_ok = ok
        self.tier = sel["tier"].to_numpy(dtype=object)
        self.quad = sel["quad"].to_numpy(dtype=object)
        self.vert = sel["vert"].to_numpy(dtype=object)
        self.sire = sel["sire"].to_numpy(dtype=object)
        self.bms = sel["bms"].to_numpy(dtype=object)
        self.n_races = int(pd.unique(self.race).size)
        self.p_all = sel["p_all"].to_numpy(dtype=float) if "p_all" in sel.columns else self.e_rand
        self.ctx = {"s": sel["ctx_s"].to_numpy(dtype=np.int64) if "ctx_s" in sel.columns else None,
                    "ps": sel["ctx_ps"].to_numpy(dtype=np.int64) if "ctx_ps" in sel.columns else None}

    def bcol(self, key: str) -> np.ndarray:
        """軸の普段の好走率（各馬）。select の列が無ければランダムの基準。"""
        name = "b_" + key
        return self.sel[name].to_numpy(dtype=float) if name in self.sel.columns else self.e_rand

    def races_of(self, mask: np.ndarray) -> int:
        return int(pd.unique(self.race[mask]).size)

    def row(self, label: str, mask: np.ndarray, b: np.ndarray) -> dict:
        """1行の O/E。対象 = mask かつ その好走の定義の対象（valid）。b = 各馬の普段の好走率。"""
        m = mask & self.valid
        cnt = int(m.sum())
        w, bb = self.w[m], b[m]
        sw = float(w.sum())
        o, e = float(self.wy[m].sum()), float((w * bb).sum())
        e_raw = float(bb.sum())
        ok = cnt >= self.min_n and e_raw >= self.min_e - EPS and e > 0
        oe = o / e if e > 0 else None
        return {"label": label, "n": cnt, "o": o, "e": e, "e_raw": e_raw, "oe": oe, "ok": bool(ok),
                "base_rate": e / sw if sw > 0 else None, "actual_rate": o / sw if sw > 0 else None,
                "verdict": verdict(oe) if ok else "母数不足"}

    def top(self, indicator: str) -> np.ndarray:
        r = self.sel[rank_col(indicator)].to_numpy(dtype=float)
        with np.errstate(invalid="ignore"):
            return r <= TOP_RANK

    def has_rank(self, indicator: str) -> np.ndarray:
        return ~np.isnan(self.sel[rank_col(indicator)].to_numpy(dtype=float))

    def zscore(self, mask: np.ndarray, b: np.ndarray, factor: float) -> float:
        """重みつきの z 値: 各馬の普段の好走率を全体倍率 factor で底上げした率 p = clip(b × factor, 0, 1) を「この開催の
        普段」と見て、好走数 O = Σ w×好走 が、期待 Σ w×p から標準偏差 √(Σ w²×p×(1−p)) の何個ぶん離れているか。
        対象 = mask かつ valid かつ b のある馬。分散が 0 以下なら 0.0。"""
        m = mask & self.valid & ~np.isnan(b)
        w = self.w[m]
        p_adj = np.clip(b[m] * factor, 0.0, 1.0)
        e_adj = float(np.sum(w * p_adj))
        var = float(np.sum((w ** 2) * p_adj * (1.0 - p_adj)))
        o = float(self.wy[m].sum())
        return (o - e_adj) / math.sqrt(var) if var > 0 else 0.0

    def pair(self, ind_a: str, ind_b: str) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """対立軸 (A, B) の (両方の順位がある馬, A優位, B優位)。"""
        return pair_masks(self.sel[rank_col(ind_a)].to_numpy(dtype=float), self.sel[rank_col(ind_b)].to_numpy(dtype=float))

    def cross_b(self, label: str, parts: list[tuple[str, np.ndarray, str]]) -> np.ndarray:
        """掛け合わせの組の、各馬の普段の好走率: 全期間の (文脈, その組) の頭数が BASELINE_MIN_N 以上ならその率、足りなければ
        各馬の単一軸の率からの独立近似 min(1, p_all × Π(p_k / p_all))。"""
        p_all = self.p_all
        with np.errstate(invalid="ignore", divide="ignore"):
            approx = p_all.copy()
            for _label, _mask, key in parts:
                approx = approx * np.where(p_all > 0, self.bcol(key) / np.where(p_all > 0, p_all, 1), 0.0)
            approx = np.minimum(1.0, np.where(p_all > 0, approx, 0.0))
        got = self.base.cross.get(label) if self.base is not None else None
        if got is None:
            return approx
        kind, rate, cnt = got
        ctx = self.ctx[kind]
        if ctx is None:
            return approx
        idx = np.where(ctx >= 0, ctx, 0)
        enough = (ctx >= 0) & (cnt[idx] >= self.base.min_n) & ~np.isnan(rate[idx])
        return np.where(enough, rate[idx], approx)


def _rule7(a: _Arrays) -> list[dict]:
    """7割ルール: 好走した馬（4角の位置が分かる馬・重みつき）のうち「前」の割合。70% 以上 = 前有利・30% 以下 = 差し有利。
    好走 = 選んだ好走の定義（バイアス好走 / 3着以内）。"""
    out = []
    for label, m in (("全体", np.ones(len(a.w), dtype=bool)), ("下級", a.tier == "下級"), ("上級", a.tier == "上級")):
        placed = m & a.valid & a.pos_known & (a.y > 0)
        total = float(a.w[placed].sum())
        front = float(a.w[placed & a.front].sum())
        ratio = front / total if total > 0 else None
        if ratio is None:
            v = "データなし"
        elif ratio >= RULE7_FRONT - EPS:
            v = "前有利"
        elif ratio <= RULE7_BACK + EPS:
            v = "差し有利"
        else:
            v = "フラット"
        out.append({"label": label, "ratio": ratio, "front": front, "total": total, "n": int(placed.sum()),
                    "n_front": int((placed & a.front).sum()), "verdict": v})
    return out


def sashi_summary(a: _Arrays) -> dict:
    """差しバイアス発生レース: 集計したレースのうち、4角の位置が決まるレース（対象）と、そのうち差しバイアス成立のレース
    （sashi_flags）の数（重みなし）。ratio = 成立 ÷ 対象（対象が無ければ None）。"""
    n = a.races_of(a.sashi & a.sashi_target)
    of = a.races_of(a.sashi_target)
    return {"n": n, "of": of, "ratio": n / of if of else None}


def nige_signal(nige: dict, senko: dict) -> dict:
    """逃げ残りの判定: 逃げ が有利（最低母数を満たし O/E ≥ OE_HIGH）かつ 先行（逃げ除く前）が平常以下（最低母数を満たし O/E < OE_HIGH）
    なら「逃げ残り馬場傾向（逃げだけ残る）」。先行が不利（O/E ≤ OE_LOW）なら強シグナル。level = strong / signal / none / short。"""
    if not nige["ok"] or not senko["ok"]:
        return {"level": "short", "text": "母数不足（判定できません）"}
    if nige["verdict"] == "有利" and senko["verdict"] in ("平常", "不利"):
        if senko["verdict"] == "不利":
            return {"level": "strong", "text": NIGE_SIGNAL + "・強シグナル（先行（逃げ除く前）は不利）"}
        return {"level": "signal", "text": NIGE_SIGNAL}
    return {"level": "none", "text": "シグナルなし"}


def nige_check(a: _Arrays) -> dict:
    """逃げ残りチェック: 逃げ と 先行（逃げ除く前）の O/E を、全体・クラス層別（下級／上級）・ペース別（S系／M／H系）に。
    普段の好走率は全体 = b_nige・クラス層別 = b_nige_tier・ペース別 = b_nige_pace（Prepared._build_baselines）。
    クラス × ペースの掛け合わせにはしない（独立した内訳）。各組に判定（nige_signal）を付ける。"""
    def group(label: str, m: np.ndarray, key: str) -> dict:
        b = a.bcol(key)
        rows = [a.row(NIGE_LABELS[0], m & a.nige, b), a.row(NIGE_LABELS[1], m & a.senko, b)]
        return {"label": label, "rows": rows, "signal": nige_signal(rows[0], rows[1])}
    everyone = np.ones(len(a.w), dtype=bool)
    has_style = bool((a.style != "").any())
    return {"all": group("全体", everyone, "nige"),
            "tier": [group(t, a.tier == t, "nige_tier") for t in TIERS],
            "pace": [group(p, a.pace == p, "nige_pace") for p in PACES],
            "has_style": has_style, "cover": (a.races_of(a.style != ""), a.n_races),
            "pace_cover": (a.races_of(a.pace != ""), a.n_races)}


def _groups(a: _Arrays, labels: np.ndarray, key: str, prefix: str = "", only_ok: bool = True,
            order: Iterable[str] = ()) -> list[dict]:
    """labels の値ごとの O/E（空の値は入れない）。key = 普段の好走率の軸。only_ok = 最低母数を満たすものだけ。
    order の値は、無くても行を出す。"""
    values = [v for v in pd.unique(labels) if v]
    fixed = list(order)
    b = a.bcol(key)
    rows = []
    for v in fixed + sorted(set(values) - set(fixed)):
        r = a.row(prefix + v, labels == v, b)
        if r["ok"] or not only_ok or v in fixed:
            rows.append(r)
    return rows


def _by_oe(rows: list[dict]) -> list[dict]:
    return sorted(rows, key=lambda r: (-(r["oe"] if r["oe"] is not None else -1.0), r["label"]))


def _cross(a: _Arrays, axes: list[list[list[tuple[str, np.ndarray, str]]]]) -> tuple[list[dict], int]:
    """軸の組（axes の各要素 = 掛け合わせる軸のリスト。軸 = [(ラベル, 馬の mask, 普段の好走率の軸)]）の全部の組み合わせの O/E。
    戻り値: (最低母数を満たす行, 調べた組の数)。"""
    rows, tried = [], 0
    for combo in axes:
        for parts in itertools.product(*combo):
            mask = parts[0][1]
            for _label, m, _key in parts[1:]:
                mask = mask & m
            tried += 1
            label = " × ".join(p[0] for p in parts)
            r = a.row(label, mask, a.cross_b(label, list(parts)))
            if r["ok"]:
                rows.append(r)
    return _by_oe(rows), tried


def _ends(rows: list[dict], side: int) -> tuple[list[dict], list[dict]]:
    """O/E の高い順に並んだ行 → (上位 side 件, 下位 side 件（上位と重ならない。低い順）)。"""
    top = rows[:side]
    rest = rows[side:]
    return top, list(reversed(rest[-side:])) if rest else []


def aggregate(sel: pd.DataFrame, min_n: float = MIN_N, min_e: float = MIN_E, top_n: int = TOP_N,
              indicators: Iterable[str] | None = None, matrix_note: str = "", base: Baselines | None = None) -> dict:
    """選んだ馬（select の結果）の O/E。indicators = データのある指数（None なら列に値のあるもの）。
    base = 普段の好走率（Prepared.baselines。掛け合わせの組の率に使う。無ければ掛け合わせは単一軸からの独立近似）。
    各行: n（対象頭数）・o（重みつきの好走数）・e（重みつきの期待値 Σ w×b）・e_raw（Σ b。最低母数の判定用）・oe・
    base_rate（普段の率 Σ w×b / Σ w）・actual_rate（今回率 Σ w×好走 / Σ w）・ok・verdict。
    stride・yasui の各行には rel_oe（相対 O/E = oe ÷ 全体倍率）・z（重みつき z 値）も（主要5指数で相対化できたときだけ値。
    ほかは None）。stride_meta・yasui_meta = {group_oe（主要5指数の全体倍率。最低母数を満たす主要指数の O/E の単純平均。
    IND_GROUP_MIN 個に満たなければ None）, n_valid（その個数）, relative（相対化したか）, comment, pairs（対立軸バランス）}。
    主要5指数の verdict は、相対化できたら相対 O/E と z（relative_verdict）、できなければ素の O/E。参考指数はいつも素の O/E。"""
    a = _Arrays(sel, min_n, min_e, base)
    have = set(INDICATORS if indicators is None else indicators)
    out: dict = {"n_horses": int(len(sel)), "n_races": a.n_races, "n_days": int(sel["date"].nunique()), "min_n": min_n,
                 "min_e": min_e, "hit_mode": a.hit_mode, "n_subject": int(a.valid.sum())}
    out["rule7"] = _rule7(a)
    b3 = a.bcol("pos3")
    out["pos"] = {"rows": [a.row("前", a.front, b3), a.row("中", a.mid, b3), a.row("後", a.back, b3)],
                  "cover": (a.races_of(a.pos_known), a.n_races)}
    out["sashi"] = sashi_summary(a)
    out["nige"] = nige_check(a)
    bw = a.bcol("waku")
    out["waku"] = {"rows": [a.row(f"{k}（{r}）", a.waku[k], bw) for k, r in (("内", "1〜3枠"), ("中", "4〜6枠"), ("外", "7〜8枠"))],
                   "cover": (a.races_of(a.waku_ok), a.n_races)}

    def ind_rows(names: Iterable[str], main: bool) -> list[dict]:
        rows = []
        for name in names:
            has = a.has_rank(name) if name in have else np.zeros(len(a.w), dtype=bool)
            cover = (a.races_of(has), a.n_races)
            if cover[0] == 0:
                rows.append({"label": name, "main": main, "nodata": True, "cover": cover, "n": 0, "o": 0.0, "e": 0.0,
                             "e_raw": 0.0, "oe": None, "ok": False, "base_rate": None, "actual_rate": None,
                             "verdict": "データなし"})
                continue
            r = a.row(name, a.top(name), a.bcol("top:" + name))
            r.update(main=main, nodata=False, cover=cover)
            rows.append(r)
        for r in rows:
            r.update(rel_oe=None, z=None)
        return rows

    def relativize(rows: list[dict]) -> dict:
        """主要5指数の行に rel_oe・z を足し、判定を相対 O/E ＋ z に替える。戻り値 = グループの情報。"""
        valid = [r for r in rows if r["ok"] and r["oe"] is not None]
        group = math.fsum(r["oe"] for r in valid) / len(valid) if len(valid) >= IND_GROUP_MIN else None
        relative = group is not None and group > 0          # 全体倍率が 0（全部の指数が好走 0）のときは相対化できない
        if relative:
            for r in rows:
                if r["nodata"] or r["oe"] is None:
                    continue
                r["rel_oe"] = r["oe"] / group
                r["z"] = a.zscore(a.top(r["label"]), a.bcol("top:" + r["label"]), group)
                if r["ok"]:
                    r["verdict"] = relative_verdict(r["rel_oe"], r["z"])
        return {"group_oe": group, "n_valid": len(valid), "relative": bool(relative), "comment": group_comment(group)}

    def pair_rows(pairs: Iterable[tuple[str, str]]) -> list[dict]:
        """対立軸バランス: 各組の「A優位」「B優位」の O/E と、その比の判定。"""
        got = []
        for pa, pb in pairs:
            if pa in have and pb in have:
                both, m_a, m_b = a.pair(pa, pb)
            else:                   # データの無い指数の組は、順位の列を読まずに 0 頭（ind_rows と同じ扱い）
                both, m_a, m_b = (np.zeros(len(a.w), dtype=bool),) * 3
            sa, sb = short_name(pa), short_name(pb)
            row_a = a.row(f"{sa}優位", m_a, a.bcol(pair_key(pa, pb)))
            row_b = a.row(f"{sb}優位", m_b, a.bcol(pair_key(pb, pa)))
            ratio, v = pair_verdict(pa, pb, row_a, row_b)
            got.append({"a_name": pa, "b_name": pb, "label": f"{sa} vs {sb}", "a": row_a, "b": row_b,
                        "cover": (a.races_of(both), a.n_races), "ratio": ratio, "verdict": v})
        return got
    for key, main, ref, pairs in (("stride", STRIDE_MAIN, STRIDE_REF, STRIDE_PAIRS), ("yasui", YASUI_MAIN, YASUI_REF, YASUI_PAIRS)):
        main_rows = ind_rows(main, True)
        meta = relativize(main_rows)
        meta["pairs"] = pair_rows(pairs)
        out[key] = main_rows + ind_rows(ref, False)
        out[key + "_meta"] = meta
    out["jockey"] = {"quad": _groups(a, a.quad, "quad", only_ok=False, order=QUADRANTS),
                     "vert": _groups(a, a.vert, "vert", only_ok=False),
                     "cover": (a.races_of(a.quad != ""), a.n_races), "note": matrix_note}
    out["sire"] = _by_oe(_groups(a, a.sire, "sire"))
    out["bms"] = _by_oe(_groups(a, a.bms, "bms"))

    waku = [(f"枠:{k}", a.waku[k], "waku") for k in ("内", "中", "外")]
    pos = [("脚質:前", a.front, "pos3"), ("脚質:中", a.mid, "pos3"), ("脚質:後", a.back, "pos3")]
    stride = [(f"{n}1〜3位", a.top(n), "top:" + n) for n in STRIDE_MAIN if n in have]
    yasui = [(f"{n}1〜3位", a.top(n), "top:" + n) for n in YASUI_MAIN if n in have]
    quad = [(f"騎手:{v}", a.quad == v, "quad") for v in quad_values(a.quad)]
    sire = [(f"父:{v}", a.sire == v, "sire") for v in sorted(v for v in pd.unique(a.sire) if v)]
    rows2, tried2 = _cross(a, [[waku, pos], [waku, stride], [pos, stride], [waku, yasui], [pos, yasui], [waku, quad],
                               [pos, quad], [pos, sire], [waku, sire]])
    top, bottom = _ends(rows2, max(1, int(top_n)))
    out["cross2"] = {"top": top, "bottom": bottom, "n_ok": len(rows2), "n_tried": tried2}
    rows3, tried3 = _cross(a, [[waku, pos, stride], [waku, pos, yasui]])
    if len(rows3) > TRIPLE_MAX:
        top3, bottom3 = _ends(rows3, TRIPLE_SIDE)
    else:
        top3, bottom3 = rows3, []
    out["cross3"] = {"top": top3, "bottom": bottom3, "n_ok": len(rows3), "n_tried": tried3}
    return out


@dataclass
class Analysis:
    q: Query
    res: SearchResult
    mode: str
    result: dict | None            # 採用日が無ければ None


def analyze(data: Prepared, q: Query, picked: Iterable[str] | None = None, weights: dict[str, float] | None = None,
            mode: str = "match", sort: str = "sim") -> Analysis:
    """検索 → 採用日・重みの反映 → 集計。"""
    mode = mode if mode in MODES else "match"
    res = search(data, q, sort)
    apply_picks(res, picked, weights)
    sel = select(data, res, mode)
    result = None
    if len(sel):
        matrix = data.info.get("matrix") or {}
        result = aggregate(sel, q.min_n, q.min_e, q.top_n, indicators=list(data.info.get("indicators") or {}),
                           matrix_note="" if matrix.get("placed") else (matrix.get("note") or "騎手マトリクス未配置"),
                           base=data.baselines(q.mode_hit, q.include_shinba))
    return Analysis(q, res, mode, result)


# ---------------------------------------------------------------------------
# Markdown
# ---------------------------------------------------------------------------
def condition_lines(q: Query) -> list[str]:
    """検索条件の説明（指定したものだけ）。"""
    out = []
    if q.fences:
        out.append("仮柵 " + "・".join(q.fences))
    if q.day is not None:
        out.append(f"開催 {q.day}日目 ±{q.day_tol}")
    if q.cushion is not None:
        out.append(f"クッション値 {fmt_g(q.cushion)} ±{fmt_g(q.cushion_tol)}")
    if q.moist is not None:
        out.append(f"ゴール前含水率 {fmt_g(q.moist)} ±{fmt_g(q.moist_width)}")
    if q.precip:
        out.append("24H降水量 " + "・".join(PRECIP_BINS[i] for i in q.precip))
    t = q.temp_range
    if t is not None:
        out.append(f"気温 {fmt_g(t[0] - q.temp_margin)}〜{fmt_g(t[1] + q.temp_margin)}℃")
    w = wind_limits(q)
    if w is not None:
        out.append(f"風速 {fmt_g(CALM_WIND)}m/s 以下（風向き不問）" if q.calm else f"風速 {fmt_g(w[0])}〜{fmt_g(w[1])}m/s")
    if q.wind_dirs and not q.calm:
        out.append("風向き " + "・".join(q.wind_dirs))
    return out


def _md_cell(v) -> str:
    return str(v).replace("|", "｜").replace("\n", " ").replace("\r", " ")


def _md_table(head: list[str], rows: list[list]) -> list[str]:
    out = ["| " + " | ".join(head) + " |", "|" + "|".join("---" for _ in head) + "|"]
    out += ["| " + " | ".join(_md_cell(c) for c in r) + " |" for r in rows]
    return out


def pct(v) -> str:
    """割合の表示（0.384 → 38.4%。None は ""）。"""
    if v is None:
        return ""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return ""
    return f"{f * 100:.1f}%" if math.isfinite(f) else ""


def hit_word(hit_mode: str) -> str:
    """表の「好走数」の列の見出し（3着以内の定義では 3着内）。"""
    return "3着内" if hit_mode == "top3" else "好走数"


def oe_head(hit_mode: str) -> list[str]:
    return ["対象頭数", hit_word(hit_mode), "期待値", "普段の率", "今回率", "O/E", "判定"]


def _oe_cells(r: dict) -> list[str]:
    return [str(r["n"]), fmt(r["o"]), fmt(r["e"], 2), pct(r.get("base_rate")), pct(r.get("actual_rate")), fmt(r["oe"], 2),
            r["verdict"]]


def ind_head(hit_mode: str) -> list[str]:
    """StridePlus・安井式の表の列（O/E の右隣に 相対O/E）。"""
    h = oe_head(hit_mode)
    return h[:-1] + ["相対O/E"] + h[-1:]


def z_text(z) -> str:
    """z 値の表示（z=+1.42。None は ""）。小数2桁に丸めて 0 になる値は、負の側の丸め誤差（−1e-15 など）でも z=+0.00
    （「z=-0.00」は出さない。判定は丸める前の z で決めるので変わらない）。"""
    if z is None:
        return ""
    try:
        f = float(z)
    except (TypeError, ValueError):
        return ""
    if not math.isfinite(f):
        return ""
    return f"z={round(f, 2) + 0.0:+.2f}"


def rel_text(r: dict) -> str:
    """相対 O/E のセル（Markdown）: 1.21（z=+1.42）。相対化していない行（参考指数・全体倍率なし）は ""。"""
    if r.get("rel_oe") is None:
        return ""
    z = z_text(r.get("z"))
    return fmt(r["rel_oe"], 2) + (f"（{z}）" if z else "")


def _ind_cells(r: dict) -> list[str]:
    c = _oe_cells(r)
    return c[:-1] + [rel_text(r)] + c[-1:]


def group_text(meta: dict) -> str:
    """「主要5指数の全体倍率: 1.38（上位勢が好走しやすい開催）」。全体倍率が無いとき（最低母数を満たす主要指数が
    IND_GROUP_MIN 個に満たない）は、その旨。"""
    if meta.get("group_oe") is None:
        return (f"主要5指数の全体倍率: —（最低母数を満たす主要指数が {meta.get('n_valid', 0)} 個で {IND_GROUP_MIN} 個に満たないので、"
                "相対化せず素の O/E で判定）")
    text = f"主要5指数の全体倍率: {fmt(meta['group_oe'], 2)}（{meta.get('comment') or group_comment(meta['group_oe'])}）"
    return text if meta.get("relative", True) else text + "（全体倍率が 0 なので相対化せず素の O/E で判定）"


def pair_head(hit_mode: str) -> list[str]:
    """対立軸バランスの表の列。"""
    return ["対立軸", "側"] + oe_head(hit_mode)[:-1] + ["対立判定", "データレース数"]


def pair_low_text() -> str:
    """対立判定の「B寄り」の境目の書き方: 0.87（1÷1.15）。境目は 1/OE_HIGH = 0.8696… で、小数2桁に丸めた 0.87 そのものではない
    （比 0.87 は 拮抗）ので、説明の文には式も添える。"""
    return f"{fmt(1.0 / OE_HIGH, 2)}（1÷{OE_HIGH}）"


def pair_verdict_text(p: dict) -> str:
    """対立判定のセル: 先行寄り（比 1.32）。比を出せないときは判定だけ。"""
    return p["verdict"] + ("" if p.get("ratio") is None else f"（比 {fmt(p['ratio'], 2)}）")


def pair_markdown(pairs: list[dict], hit_mode: str) -> list[str]:
    """対立軸バランスの節（Markdown）。判定とデータレース数は各組の1行目に。"""
    L = ["", f"### {PAIR_TITLE}"]
    rows = []
    for p in pairs:
        cover = f"{p['cover'][0]}/{p['cover'][1]}R"
        for i, x in enumerate((p["a"], p["b"])):
            rows.append([p["label"], x["label"]] + _oe_cells(x)[:-1] + ([pair_verdict_text(p), cover] if i == 0 else ["", ""]))
    L += _md_table(pair_head(hit_mode), rows)
    L.append(f"（各組の2つの指数の順位が両方ある馬が対象。A優位 = A が1〜3位 かつ A の順位 < B の順位（同順位はどちらにも入れない）。"
             f"比 = A優位の O/E ÷ B優位の O/E。{OE_HIGH} 以上 = A寄り・{pair_low_text()} 以下 = B寄り・その間 = 拮抗）")
    return L


OE_HEAD = oe_head("bias")
MD_MAX_DAYS = 30               # Markdown に並べる採用日の数の上限（超えたぶんは日数とレース数だけ）


def _temp_text(lo, hi, unit: str = "") -> str:
    if lo is None:
        return ""
    return f"{fmt(lo)}{unit}" if abs(hi - lo) < 0.05 else f"{fmt(lo)}〜{fmt(hi)}{unit}"


def sashi_text(s: dict) -> str:
    """「差しバイアス発生レース：成立 N R / 対象 M R（XX.X%）」。"""
    ratio = "" if s.get("ratio") is None else f"（{s['ratio'] * 100:.1f}%）"
    return f"差しバイアス発生レース：成立 {s['n']} R / 対象 {s['of']} R{ratio}"


def nige_markdown(c: dict, head: list[str]) -> list[str]:
    """逃げ残りチェックの節（Markdown）。"""
    L = ["", "### 逃げ vs 先行（逃げ除く前）チェック（全体・クラス別・ペース別）"]
    if not c["has_style"]:
        L.append("データなし（基本CSVに 脚質 の列が無い・脚質の分かる馬がいない）")
        return L
    L.append(f"- 判定（全体）: {c['all']['signal']['text']}")
    L.append(f"- 逃げ = 脚質が逃げ・先行（逃げ除く前）= 4角「前」で脚質が逃げでない馬。脚質あり {c['cover'][0]}R・"
             f"ペースあり {c['pace_cover'][0]}R / 全 {c['cover'][1]}R")
    for title, first, groups, named in (("全体", "区分", [c["all"]], False),
                                        ("クラス層別（下級 = 未勝利・1勝／上級 = 2勝以上）", "クラス層：区分", c["tier"], True),
                                        ("ペース別（S系 = SSS・SS・S／M／H系 = H・HH・HHH）", "ペース：区分", c["pace"], True)):
        L += ["", f"#### {title}"]
        L += _md_table([first] + head + ["逃げ残りの判定"],
                       [[(g["label"] + "：" if named else "") + x["label"]] + _oe_cells(x) + [g["signal"]["text"] if i == 0 else ""]
                        for g in groups for i, x in enumerate(g["rows"])])
    return L


def to_markdown(an: Analysis) -> str:
    """集計結果の Markdown（予想のチャットに貼る用）。空の節は「データなし」と1行。"""
    q, res, r = an.q, an.res, an.result
    going = "・".join(GOING_LABELS[g] for g in GOINGS if g in q.goings)
    L = [f"# 馬場バイアス調査: {q.place} {q.surface}（{going}）", "", "## 検索条件",
         f"- 場所 {q.place}／{q.surface}／馬場状態 {going}"]
    conds = condition_lines(q)
    L.append("- 任意条件: " + ("、".join(conds) if conds else "なし"))
    L.append(f"- 集計の範囲: 距離帯 {q.band or '全体'}・クラス層 {q.tier or '全体'}・新馬 {'含める' if q.shinba and not q.tier else '除外'}"
             f"／{'採用日の全レース' if an.mode == 'all' else '条件一致レースのみ'}を集計")
    L.append(f"- 好走の定義: {HIT_DESCRIPTIONS[q.mode_hit]}")
    L.append(f"- O/E = Σ(重み×好走) ÷ Σ(重み×普段の好走率)。普段の好走率 = 過去全期間の同じ条件（同じ芝ダ・頭数帯、枠・4角は同じ場所）"
             f"の実績。1.00 = 普段どおり・{OE_HIGH} 以上 = 有利・{OE_LOW} 以下 = 不利。"
             f"最低母数: 対象頭数 {fmt_g(q.min_n)}・期待好走数 {fmt_g(q.min_e)}（満たさない行は 母数不足）")
    L.append(f"- StridePlus・安井式の主要5指数は、相対O/E（= O/E ÷ 主要5指数の全体倍率）が {OE_HIGH} 以上 かつ z が "
             f"{fmt_g(IND_Z_MIN)} 以上で 有利、{OE_LOW} 以下 かつ z が −{fmt_g(IND_Z_MIN)} 以下で 不利（全体倍率 = 最低母数を満たす"
             f"主要指数の O/E の平均。{IND_GROUP_MIN} 個に満たなければ素の O/E で判定）。参考指数は素の O/E で判定")
    for n in res.notes:
        L.append(f"- 注意: {n}")
    picked = [d for d in res.days if d.checked]
    L += ["", f"## 採用した開催日（{len(picked)}日）"]
    if not picked:
        L.append("データなし")
    else:
        rows = []
        for d in picked[:MD_MAX_DAYS]:
            rows.append([d.date_text, d.kaisai, "" if d.day is None else d.day, fmt_g(d.weight) if d.weight != 1 else "1.0",
                         f"{d.n_match}/{d.n_all}", d.fence, d.going, fmt(d.cushion), fmt(d.moist), fmt(d.precip),
                         _temp_text(d.temp_lo, d.temp_hi), _temp_text(d.wind_lo, d.wind_hi), d.wind_dir,
                         ("緩和: " + "、".join(d.gaps)) if d.relaxed else ""])
        L += _md_table(["日付", "開催", "日目", "重み", "該当R/全R", "仮柵", "馬場", "クッション", "含水率", "降水量", "気温", "風速",
                        "主風向", "備考"], rows)
        if len(picked) > MD_MAX_DAYS:
            rest = picked[MD_MAX_DAYS:]
            L.append(f"…ほか {len(rest)} 日（該当 {sum(d.n_match for d in rest)}R／全 {sum(d.n_all for d in rest)}R。"
                     f"重み 0.5 の日 {sum(d.weight != 1 for d in rest)} 日）")
    if r is None:
        L += ["", "## 集計", "データなし（採用した開催日がありません）"]
        return "\n".join(L) + "\n"
    hm = r.get("hit_mode", q.mode_hit)
    head, word = oe_head(hm), hit_word(hm)
    L.append(f"\n集計対象: {r['n_days']}日・{r['n_races']}R・{r['n_horses']}頭"
             + (f"（バイアス好走の対象 = 人気の分かる馬 {r['n_subject']}頭）" if hm == "bias" else ""))
    if hm == "bias" and r["n_subject"] == 0:
        L.append("- 注意: 人気の分かる馬がいないので、バイアス好走では集計できません（好走の定義を「3着以内」にしてください）")

    L += ["", f"## 脚質・枠（好走の定義: {HIT_LABELS[hm]}）"]
    L.append(f"- 7割ルール（{word}の馬のうち4角「前」の割合。70%以上 = 前有利・30%以下 = 差し有利）: " + "／".join(
        f"{x['label']} {x['verdict']}" + ("" if x["ratio"] is None else f"（前 {x['ratio'] * 100:.0f}%・{word} {x['n']}頭）")
        for x in r["rule7"]))
    L += _md_table(["区分"] + head, [[f"4角 {x['label']}"] + _oe_cells(x) for x in r["pos"]["rows"]]
                   + [[f"枠 {x['label']}"] + _oe_cells(x) for x in r["waku"]["rows"]])
    L.append(f"（4角: データあり {r['pos']['cover'][0]}R / 全 {r['pos']['cover'][1]}R。枠は12頭立て以上 {r['waku']['cover'][0]}R。"
             "4角の前・中・後 = 頭数別の1/3: 18頭 6頭・15〜17頭 5頭・11〜14頭 4頭・6〜10頭 3頭ずつ前と後。5頭以下は対象外）")
    L.append(f"- {sashi_text(r['sashi'])}")
    L += nige_markdown(r["nige"], head)

    for title, key in (("StridePlus（順位1〜3位の馬）", "stride"), ("安井式（順位1〜3位の馬）", "yasui")):
        L += ["", f"## {title}"]
        rows = [x for x in r[key] if not x["nodata"]]
        if not rows:
            L.append("データなし")
            continue
        meta = r.get(key + "_meta") or {}
        if meta:
            L.append(f"- {group_text(meta)}")
        L += _md_table(["指数"] + ind_head(hm) + ["データ"],
                       [[x["label"] + ("" if x["main"] else "（参考）")] + _ind_cells(x) + [f"{x['cover'][0]}/{x['cover'][1]}R"]
                        for x in rows])
        none = [x["label"] for x in r[key] if x["nodata"]]
        if none:
            L.append("データなし: " + "・".join(none))
        if meta.get("pairs"):
            L += pair_markdown(meta["pairs"], hm)

    L += ["", "## 騎手（象限・縦軸3値）"]
    j = r["jockey"]
    if j["note"] and j["cover"][0] == 0:
        L.append(j["note"])
    elif j["cover"][0] == 0:
        L.append("データなし")
    else:
        L += _md_table(["区分"] + head, [[f"象限 {x['label']}"] + _oe_cells(x) for x in j["quad"]]
                       + [[f"縦軸 {x['label']}"] + _oe_cells(x) for x in j["vert"]])
        L.append(f"（データあり {j['cover'][0]}R / 全 {j['cover'][1]}R）")

    for title, key in (("血統: 父タイプ", "sire"), ("血統: 母父タイプ", "bms")):
        L += ["", f"## {title}（最低母数を満たすもの・O/E の高い順）"]
        L += _md_table(["系統"] + head, [[x["label"]] + _oe_cells(x) for x in r[key]]) if r[key] else ["データなし"]

    for title, key in (("掛け合わせ 2軸", "cross2"), ("掛け合わせ 3軸（枠×脚質×指数1〜3位）", "cross3")):
        c = r[key]
        L += ["", f"## {title}（最低母数を満たす {c['n_ok']} 組 / {c['n_tried']} 組）"]
        if not c["top"]:
            L.append("データなし")
            continue
        both = bool(c["bottom"])
        L += _md_table(["組み合わせ"] + head, [[("▲ " if both else "") + x["label"]] + _oe_cells(x) for x in c["top"]]
                       + [["▼ " + x["label"]] + _oe_cells(x) for x in c["bottom"]])
        if both:
            L.append("（▲ = O/E 上位・▼ = O/E 下位）")
    return "\n".join(L) + "\n"


__all__ = ["VERSION", "CACHE_FILE", "CACHE_META", "INDICATORS", "STRIDE_MAIN", "STRIDE_REF", "YASUI_MAIN", "YASUI_REF", "Query",
           "Prepared", "Store", "STORE", "Snapshot", "Sources", "DayRow", "SearchResult", "Analysis", "JockeyMatrix",
           "scan_sources", "signature", "build_frame", "load", "save_cache", "load_cache", "search", "select", "aggregate",
           "analyze", "apply_picks", "relaxed", "conditions", "scope_mask", "to_markdown", "condition_lines", "class_kind",
           "class_tier", "dist_band", "front_limit", "pos3_codes", "pos_k_array", "sashi_flags", "style_of", "pace_of",
           "nige_check", "nige_signal", "sashi_summary", "sashi_text", "POS_K", "POS_LABELS", "PACES", "STYLES", "NIGE_LABELS",
           "NIGE_SIGNAL", "precip_bin", "measure", "load_weather", "find_weather_files",
           "parse_weather_value", "parse_weather_text", "split_color", "weather_kind_of", "load_jockey_matrix", "verdict",
           "similarity", "wind_limits", "rank_col", "all_columns", "fmt", "fmt_g", "pct", "HIT_MODES", "HIT_LABELS",
           "HIT_DESCRIPTIONS", "BASELINE_MIN_N", "HEAD_BANDS", "Baselines", "bias_hits", "head_band_codes",
           "oe_head", "hit_word", "CROSS2", "CROSS3", "cross_context", "quad_values", "STRIDE_PAIRS", "YASUI_PAIRS", "PAIRS",
           "PAIR_TITLE", "IND_Z_MIN", "IND_GROUP_MIN", "short_name", "pair_key", "pair_masks", "pair_verdict",
           "relative_verdict", "group_comment", "group_text", "ind_head", "pair_head", "pair_verdict_text", "pair_markdown",
           "rel_text", "z_text", "pair_low_text"]
