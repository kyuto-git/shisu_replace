"""結果指数（SP指数・ST指数）から「過去3走／5走の平均・最高」の8指数を作る。

SP指数・ST指数はレースのあとに確定する値なので、そのレースの値をそのレースの指数として使わない（未来の情報になる）。
ここで作るのは、各レース・各馬について「そのレースより前（発走日より前の日）で、600日以内の対象の走」の
直近3走・5走の平均と最高だけ。

入力
  result_indices/（config.result_indices_dir()。環境変数 RESULT_INDICES_DIR）の下を再帰的に探す:
    SP指数: 名前が SP で始まる CSV（SP01260101.csv）／ speed*.zip の中の SP*.csv
    ST指数: 名前が st_se で始まる CSV（st_se_20261010.csv）／ st_se*.zip の中の CSV
  中身は見出しなしの2列「レースID(新) 18桁, 指数値」（負の値も値。見出しの行があっても読む）
  過去走の履歴は csv_files/ の基本CSV（全場_タイムM.csv を優先。無ければ 全場_対戦M.csv、それも無ければ地域別の基本CSV）

作る指数（shisu/indicators.py の台帳に登録。0 は欠損 = zero_missing）
  過去SP_3走平均・過去SP_5走平均・過去SP_3走最高・過去SP_5走最高・過去ST_3走平均・過去ST_5走平均・過去ST_3走最高・過去ST_5走最高

対象の走の決め方（select_runs）
  1. その馬の走のうち、D − 600日 ≦ 走った日 ＜ D（D = 今走の日）で、その指数（SP か ST）の値がある走。新しい順
     （同じ日なら レースID の大きい順）。取消・除外で走っていないレース・障害は入れない
  2. 今走の 芝・ダ／距離／馬場状態3区分（良 / 稍・重 / 不）と比べて、次の順に、要る走数（下の 3）以上の走が
     見つかった最初の段階の走だけを使う（2026-11-23〜）:
       ① 同じ芝・ダ かつ 距離差400以内 かつ 同じ馬場状態（今走の馬場状態が分からなければ飛ばす）
       ② 同じ芝・ダ かつ 距離差400以内
       ③ 距離差400以内（今走の馬場状態が分かれば、同じ馬場状態も）
       ④ 同じ芝・ダ
       ⑤ 1 の全部
  3. 要る走数（MIN_RUNS_OLDER・MIN_RUNS_LIMITED）:
       古馬戦（2歳戦・3歳限定戦以外）= 3走。①〜④で3走に届かなければ次の段階へ緩め、⑤（全部）でも1〜2走しか
         無ければ、その1〜2走で計算する（0走なら欠損）
       2歳戦・3歳限定戦 = 1走。同じ①〜⑤の順で、1走以上ある最初の段階（2026-11-22 までは無条件で 1 の全部だった）
  4. 先頭から3走・5走の平均（小数第2位を四捨五入して小数第1位まで。54.0 は 54）と最高

過去側（replace_csv_ver3.py）の今走の馬場状態は、基本CSV の 馬場状態 の列（確定した実際の馬場）だけ。出馬表側の想定
（--baba-turf / --baba-dirt / --baba-place・past_perf_settings.json・entries_out/past_perf_baba.json。全体も場所別も）や、
想定の馬場で出した ext_indices/past_sp_st/ のファイルは、過去側の計算に入らない（replace を回すたびに、確定の馬場状態と
result_indices/ から全レースを計算し直す）。

出馬表側の想定の馬場状態（2026-11-30〜 場所別）: 各馬の 場所 と 芝・ダ について
  1. 場所別の指定 baba_by_place[場所][turf / dirt]（{"東京": {"turf": "良"}, "京都": {"turf": "稍・重", "dirt": "不"}}）が
     auto 以外ならそれ
  2. 無ければ全体の指定（baba_turf / baba_dirt）が auto 以外ならそれ
  3. それも auto なら 馬場状態 の列（無ければ指定なし = 段階①を飛ばして②から）

馬の見分け: 血統登録番号（10桁）を優先し、無ければ正規化した馬名。

使う側
  replace_csv_ver3.py   過去の基本CSVの全馬について計算して master を作る。履歴を master_csv/__horse_perf_history__.csv.gz に残す
  calc_entry_hensachi.py 出馬表の各馬について計算（--baba-turf / --baba-dirt / --baba-place で想定の馬場状態）
  /ingest・ingest.py    ベースCSVの各馬について計算し、TARGET 取込用CSV（ext_indices/past_sp_st/ にもコピー）を出す
"""
from __future__ import annotations

import csv
import datetime as _dt
import gzip
import hashlib
import io
import json
import os
import re
import unicodedata
import zipfile
import zlib
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Iterable, Iterator, Mapping

import pandas as pd

from . import config
from .csvio import norm_series
from .finish import parse_finish
from .indicators import parse_source_name
from .normalize import distance_series, split_surface_distance

Logger = Callable[[str], None]

RID = "レースID(新)"
KINDS = ("SP", "ST")
WINDOW_DAYS = 600           # 今走の日から遡る日数（D − 600日 ≦ 走った日 ＜ D）
DIST_TOL = 400              # 距離差の許容（メートル）
MAX_VALUE_DIGITS = 6        # 結果指数の値として読む整数部の桁数の上限（100万以上は壊れた行として飛ばす）
ZERO_SUBSTITUTE = "0.1"     # 平均・最高がちょうど 0 になった馬の値（0 は「対象の走なし」＝欠損の印なので、区別するために置き換える）
RUN_COUNTS = (3, 5)
# 指数名 → (結果指数の種類, 何走, 'avg' | 'max')。並びは台帳・画面の順
INDICATORS: dict[str, tuple[str, int, str]] = {
    f"過去{kind}_{n}走{label}": (kind, n, how)
    for kind in KINDS for how, label in (("avg", "平均"), ("max", "最高")) for n in RUN_COUNTS
}
# 指数名 → ファイル・フォルダの名前（ext_indices/past_sp_st/{key}/{YYYYMMDD}_{key}.csv）
KEYS: dict[str, str] = {name: f"past_{kind.lower()}_{how}{n}" for name, (kind, n, how) in INDICATORS.items()}
KEY_TO_INDICATOR = {v: k for k, v in KEYS.items()}
EXT_FOLDER = "past_sp_st"

BABA_AUTO = "auto"
# 想定の馬場状態の指定は4区分で持つ（保存も。2026-12-02〜）: 良 / 稍 / 重 / 不。過去SP・ST の段階①の判定は3区分
# （良 / 稍・重 / 不）なので、計算の直前に baba3 で丸める。基準値（baselines）は4区分のまま受けて、ダの 稍（良稍）と
# 重（重不良）を分ける。BABA_LEGACY = 前の形（3区分で保存していた）の値: 読める・そのまま持つ（芝 = 良以外・ダ = 良稍）
BABA_VALUES = ("良", "稍", "重", "不")
BABA_LEGACY = "稍・重"
BABA_CHOICES = (BABA_AUTO,) + BABA_VALUES
_BABA3 = {"良": "良", "稍": "稍・重", "稍重": "稍・重", "重": "稍・重", "稍・重": "稍・重", "不": "不", "不良": "不"}
_BABA_CHOICE = {"良": "良", "稍": "稍", "稍重": "稍", "重": "重", "稍・重": BABA_LEGACY, "不": "不", "不良": "不"}
# 場所別の想定の馬場状態（baba_by_place）: JRA の10場 × 芝（turf）・ダ（dirt）
JRA_PLACES = ("札幌", "函館", "福島", "新潟", "東京", "中山", "中京", "京都", "阪神", "小倉")
PLACE_SURFACES = (("turf", "芝"), ("dirt", "ダ"))           # (記録のキー, 芝・ダ の値)
PLACE_OF_CODE = {f"{i:02d}": p for i, p in enumerate(JRA_PLACES, 1)}   # レースID(新) の9〜10桁目の場所コード → 場所
_SURFACE_KEYS = {"turf": "turf", "芝": "turf", "dirt": "dirt", "ダ": "dirt", "ダート": "dirt"}

HISTORY_FILE = "__horse_perf_history__.csv.gz"
HISTORY_META = "__horse_perf_history__.json"
# 4: クラス（基準値のクラス。baselines.race_class）と 馬場4（良/稍/重/不）を持つ（3着内基準値と前走の基準比用）。
# 3: 結果指数の無い走も入れ、場所・着順を持つ（近5走の要約条件用）。2: UTF-8・印に中身の指紋
HISTORY_VERSION = 4
HISTORY_COLUMNS = ["馬ID", "馬名", "日付", RID, "場所", "芝・ダ", "距離", "馬場", "着順", "SP", "ST", "クラス", "馬場4"]
# 近5走の要約条件（conditions.RECENT_CONDITIONS）: 600日以内の直近 RECENT_RUNS 走のうち、条件の合う走の最高着順
RECENT_RUNS = 5
RECENT_DIST_TOL = 200       # 「同条件」の距離差の許容（メートル）
RECENT_COLUMNS = ("近5走同条件", "近5走同場")
BASE_INDICATORS = ("タイムM", "対戦M")
ALL_REGION = "全場"
# 基本CSVから読む列（これ以外は読まない。10年分の基本CSVを丸ごと読むとメモリを使うため）
BASE_USECOLS = ("レースID(新)", "馬番", "日付S", "血統登録番号", "馬名", "馬名S", "馬名1", "芝・ダ", "芝ダ", "距離",
                "馬場状態", "馬場", "着順", "トラックコード(JV)", "場所", "頭数", "頭",
                "クラス名", "クラス", "年齢限定", "年限定", "レース名")


# ---------------------------------------------------------------------------
# 小さな部品
# ---------------------------------------------------------------------------
def _nfkc(v) -> str:
    if v is None or (isinstance(v, float) and v != v) or v is pd.NA:      # NaN・NA は空（"nan" という文字にしない）
        return ""
    return unicodedata.normalize("NFKC", str(v)).strip()


def baba3(v) -> str:
    """馬場状態 → 3区分（良 / 稍・重 / 不）。空・分からない値は ""。"""
    s = re.sub(r"\s+", "", _nfkc(v))
    return _BABA3.get(s, "")


def norm_baba_choice(v) -> str:
    """想定の馬場状態の指定（保存する形）: auto / 良 / 稍 / 重 / 不（4区分）と、前の形の 稍・重。
    「自動」「稍重」（→ 稍）「不良」（→ 不）も受ける。知らない値は ValueError。
    過去SP・ST の計算に使うときは choice3 で3区分に丸める（baselines は4区分のまま使う）。"""
    s = re.sub(r"\s+", "", _nfkc(v))
    if s in ("", BABA_AUTO, "自動", "指定なし"):
        return BABA_AUTO
    b = _BABA_CHOICE.get(s)
    if b is None:
        raise ValueError(f"想定の馬場状態は {' / '.join(BABA_CHOICES)} のどれかです（稍重・不良・前の形の 稍・重 も可）: {v!r}")
    return b


def choice3(v) -> str:
    """想定の馬場状態の指定 → 過去SP・ST の計算に使う3区分（auto / 良 / 稍・重 / 不）。稍・重・稍・重 はどれも 稍・重。"""
    c = norm_baba_choice(v)
    return c if c == BABA_AUTO else _BABA3[c]


def baba_record3(rec: Mapping | None) -> dict | None:
    """想定の記録（baba_turf・baba_dirt・by_place）を、過去SP・ST の計算に効く形（3区分）にしたもの。
    2つの想定で 過去SP・ST の値が同じになるか（稍 と 重 の違いは値に効かない）を比べるのに使う。"""
    if rec is None:
        return None
    return {"baba_turf": choice3(rec["baba_turf"]), "baba_dirt": choice3(rec["baba_dirt"]),
            "by_place": {p: {k: choice3(v) for k, v in d.items()}
                         for p, d in norm_baba_by_place(rec.get("by_place")).items()}}


def norm_place(v) -> str:
    """場所の名前（NFKC・空白除去）。"""
    return re.sub(r"\s+", "", _nfkc(v))


def target_places(targets: pd.DataFrame) -> pd.Series:
    """場所別の想定を当てる場所（target_frame の各行）: 場所 の列（NFKC・空白除去）。
    空の行（場所 の列の無いベースCSV など）は レースID(新) の9〜10桁目の場所コード（JRA の10場）から。分からなければ ""。"""
    if "場所" in targets.columns:
        places = targets["場所"].map(norm_place).astype(object)
    else:
        places = pd.Series("", index=targets.index, dtype=object)
    if RID in targets.columns:
        coded = targets[RID].astype(str).str[8:10].map(PLACE_OF_CODE).fillna("").astype(object)
        places = places.where(places != "", coded)
    return places


def _surface_key(v) -> str:
    k = _SURFACE_KEYS.get(re.sub(r"\s+", "", _nfkc(v)).lower())
    if k is None:
        raise ValueError(f"場所別の想定の馬場状態: 芝 か ダ で指定してください: {v!r}")
    return k


def _place_key(v) -> str:
    p = norm_place(v)
    if p not in JRA_PLACES:
        raise ValueError(f"場所別の想定の馬場状態: 知らない場所です: {v!r}（{'・'.join(JRA_PLACES)} のどれか）")
    return p


def norm_baba_by_place(value, norm: Callable | None = None, keep_auto: bool = False) -> dict[str, dict[str, str]]:
    """場所別の想定の馬場状態 → {場所: {"turf": 値, "dirt": 値}}（JRA_PLACES の順。auto のものは落とす ＝ 全体の指定に従う。
    keep_auto=True なら auto も残す: 「この場所のこの芝・ダは、前に保存した値でなく全体に従う」と書いた指定を伝えるため）。
    値は norm（既定 norm_baba_choice = 良 / 稍 / 重 / 不 と前の形の 稍・重。baselines.norm_baba_choice も同じ値）で正規化する。
    None は {}。形が違う・知らない場所・知らない値は ValueError。"""
    norm = norm or norm_baba_choice
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"場所別の想定の馬場状態は {{場所: {{turf: 値, dirt: 値}}}} の形です: {value!r}")
    got: dict[str, dict[str, str]] = {}
    for place, d in value.items():
        p = _place_key(place)
        if not isinstance(d, Mapping):
            raise ValueError(f"場所別の想定の馬場状態（{p}）は {{turf: 値, dirt: 値}} の形です: {d!r}")
        one = got.setdefault(p, {})
        for k, v in d.items():
            c = norm(v)
            if c != BABA_AUTO or keep_auto:
                one[_surface_key(k)] = c
    return {p: {k: got[p][k] for k, _s in PLACE_SURFACES if k in got[p]} for p in JRA_PLACES if got.get(p)}


def parse_baba_place(items: Iterable[str] | None, norm: Callable | None = None) -> dict[str, dict[str, str]]:
    """--baba-place の指定（複数可）→ {場所: {"turf": 値, "dirt": 値}}。書いたものだけ（auto と書いたものも残す）。
    書式: 場所:芝=値,ダ=値（片方だけでもよい。例 東京:芝=良,ダ=稍重 ／ 京都:芝=重）。全角の ：＝，、も受ける。
    同じ場所・同じ芝ダを2回書いたら後の値。書式が違う・知らない場所・知らない値は ValueError。"""
    out: dict[str, dict[str, str]] = {}
    for item in items or ():
        text = re.sub(r"\s+", "", _nfkc(item))
        place, sep, rest = text.partition(":")
        pairs = [x for x in re.split(r"[,、]", rest) if x]
        if not sep or not place or not pairs:
            raise ValueError(f"--baba-place は 場所:芝=値,ダ=値 の形で指定してください（例 東京:芝=良,ダ=稍重）: {item!r}")
        one = out.setdefault(_place_key(place), {})
        for pair in pairs:                         # 1組ずつ確かめて入れる（同じ芝・ダを別の書き方で2回書いても、後の値）
            k, eq, v = pair.partition("=")
            if not eq or not k or not v:
                raise ValueError(f"--baba-place は 場所:芝=値,ダ=値 の形で指定してください（例 東京:芝=良,ダ=稍重）: {item!r}")
            one[_surface_key(k)] = (norm or norm_baba_choice)(v)
    return {p: {k: out[p][k] for k, _s in PLACE_SURFACES if k in out[p]} for p in JRA_PLACES if out.get(p)}


def merge_baba_place(base, override, norm: Callable | None = None) -> dict[str, dict[str, str]]:
    """場所別の想定の重ね合わせ: override（--baba-place で書いたもの。auto も「全体に従う」という指定）に書いてある
    (場所, 芝・ダ) はその値、書いていないものは base（保存してある値）。戻り値は auto を落とした形。"""
    merged = {p: dict(d) for p, d in norm_baba_by_place(base, norm).items()}
    for p, d in norm_baba_by_place(override, norm, keep_auto=True).items():
        merged.setdefault(p, {}).update(d)
    return norm_baba_by_place(merged, norm)


def lenient_baba_by_place(value, norm: Callable | None = None) -> dict[str, dict[str, str]]:
    """保存してあるファイルの 場所別の想定（読めない場所・値は1つずつ捨てる。形が違えば {}）。"""
    if not isinstance(value, Mapping):
        return {}
    out: dict[str, dict[str, str]] = {}
    for place, d in value.items():
        if not isinstance(d, Mapping):
            continue
        for k, v in d.items():
            try:
                for p, one in norm_baba_by_place({place: {k: v}}, norm).items():
                    out.setdefault(p, {}).update(one)
            except (ValueError, TypeError):
                continue
    return norm_baba_by_place(out, norm)


_NAME_MARK = re.compile(r"^(?:[\(\[（［【〔<＜][^\)\]）］】〕>＞]{1,3}[\)\]）］】〕>＞]|[○□◎▲△☆★◇])+")


def norm_horse_name(v) -> str:
    """馬名の比較用（NFKC・空白除去・先頭の記号（(外)・[地]・○ など）を除く）。"""
    s = re.sub(r"\s+", "", _nfkc(v))
    return _NAME_MARK.sub("", s)


def norm_horse_id(v) -> str:
    """血統登録番号 → 数字10桁。10桁でなければ ""。"""
    s = re.sub(r"\.0+$", "", _nfkc(v))
    s = re.sub(r"\D", "", s)
    return s if len(s) == 10 else ""


def date_ordinal(ymd: str) -> int | None:
    """'YYYYMMDD' → 日の通し番号。読めなければ None。"""
    if len(ymd) != 8 or not ymd.isdigit():
        return None
    try:
        return _dt.date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:])).toordinal()
    except ValueError:
        return None


def parse_value(v) -> Decimal | None:
    """指数値 → Decimal。負の値も 0 も値。空・数でない・無限大は None。"""
    s = _nfkc(v).replace(",", "")
    if not s:
        return None
    try:
        d = Decimal(s)
    except InvalidOperation:
        return None
    # 無限大・桁あふれ（ID が2つつながった行・1e30 など）は値として読まない。桁数で見る（abs() は巨大な指数であふれる）
    if not d.is_finite() or (d != 0 and d.adjusted() >= MAX_VALUE_DIGITS):
        return None
    return d


def fmt_value(d: Decimal) -> str:
    """小数第1位まで（小数第2位を四捨五入）。54.0 は 54、-0 は 0。"""
    q = d.quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    if q == q.to_integral_value():
        return str(int(q))
    return format(q, "f")


def aggregate(values: list[Decimal]) -> dict[tuple[int, str], str]:
    """新しい順の値 → {(3,'avg'), (5,'avg'), (3,'max'), (5,'max')} の文字列。値が無ければどれも ""。"""
    out: dict[tuple[int, str], str] = {}
    for n in RUN_COUNTS:
        part = values[:n]
        if not part:
            out[(n, "avg")] = out[(n, "max")] = ""
            continue
        out[(n, "avg")] = _nonzero(fmt_value(sum(part, Decimal(0)) / Decimal(len(part))))
        out[(n, "max")] = _nonzero(fmt_value(max(part)))
    return out


def _nonzero(text: str) -> str:
    """対象の走があるのに値が 0（丸めて 0）になったときは ZERO_SUBSTITUTE にする。
    0 は台帳で欠損（対象の走が無い馬）の印なので、そのままだと走のある馬が欠損に数えられ、レースごと使えなくなることがある。"""
    return ZERO_SUBSTITUTE if text == "0" else text


# ---------------------------------------------------------------------------
# 結果指数のファイル
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ResultFile:
    kind: str                # 'SP' | 'ST'
    path: Path               # CSV か ZIP
    member: str = ""         # ZIP の中のファイル名（CSV そのものなら ""）

    @property
    def label(self) -> str:
        return f"{self.path.name}:{self.member}" if self.member else self.path.name


def _csv_kind(name: str) -> str | None:
    n = name.casefold()
    if not n.endswith(".csv"):
        return None
    if n.startswith("st_se"):
        return "ST"
    if n.startswith("sp"):
        return "SP"
    return None


def _zip_kind(name: str) -> str | None:
    n = name.casefold()
    if not n.endswith(".zip"):
        return None
    if n.startswith("st_se"):
        return "ST"
    if n.startswith("speed"):
        return "SP"
    return None


def _walk(root: Path) -> Iterator[Path]:
    """root の下のファイルを、相対パス（/ 区切り）の名前順で。「.」で始まるもの・__MACOSX・__pycache__ は見ない。"""
    found: list[Path] = []
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".") and d.casefold() not in ("__macosx", "__pycache__")]
        found.extend(Path(dirpath) / f for f in files if not f.startswith("."))
    yield from sorted(found, key=lambda p: p.relative_to(root).as_posix())


def find_result_files(root: Path | str | None = None, log: Logger | None = None) -> list[ResultFile]:
    """result_indices/ の下の結果指数のファイル（相対パスの順。ZIP の中は名前の順）。フォルダが無ければ空。"""
    root = Path(root) if root is not None else config.result_indices_dir()
    log = log or (lambda m: None)
    out: list[ResultFile] = []
    if not root.is_dir():
        return out
    for p in _walk(root):
        kind = _csv_kind(p.name)
        if kind:
            out.append(ResultFile(kind, p))
            continue
        kind = _zip_kind(p.name)
        if not kind:
            continue
        try:
            with zipfile.ZipFile(p) as z:
                names = sorted(n for n in z.namelist() if not n.endswith("/"))
        except Exception as e:                               # 壊れた ZIP 1本で全体を止めない
            log(f"[WARN] 結果指数: {p.name} を ZIP として読めません（{type(e).__name__}: {e}）")
            continue
        for n in names:
            base = n.replace("\\", "/").rsplit("/", 1)[-1]
            if base.startswith(".") or not base.casefold().endswith(".csv"):
                continue
            if kind == "SP" and not base.casefold().startswith("sp"):
                continue
            out.append(ResultFile(kind, p, n))
    return out


def _decode(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return data[3:].decode("utf-8", errors="replace")
    for enc in ("utf-8", "cp932"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("cp932", errors="replace")


def _read_bytes(rf: ResultFile) -> bytes:
    if not rf.member:
        return rf.path.read_bytes()
    with zipfile.ZipFile(rf.path) as z:
        return z.read(rf.member)


def parse_result_text(text: str) -> tuple[dict[str, Decimal], int, list[str]]:
    """「レースID(新) 18桁, 指数値」の行 → ({ID: 値}, 読めなかった行数, その例)。
    値が空の行は入れない。ID が18桁でない行・値が数でない行は読めなかった行に数える（1行目の見出しは数えない）。"""
    values: dict[str, Decimal] = {}
    bad, examples = 0, []
    for i, row in enumerate(csv.reader(io.StringIO(text))):
        if not row or not any(c.strip() for c in row):
            continue
        rid = re.sub(r"\.0+$", "", _nfkc(row[0]))
        raw = row[1] if len(row) > 1 else ""
        if not (len(rid) == 18 and rid.isdigit()):
            if i == 0 and not re.search(r"\d{6,}", rid):          # 見出しの行
                continue
            bad += 1
            if len(examples) < 3:
                examples.append(f"{i + 1}行目 {rid[:24]!r}")
            continue
        if not _nfkc(raw):
            continue
        v = parse_value(raw)
        if v is None:
            bad += 1
            if len(examples) < 3:
                examples.append(f"{i + 1}行目 値 {str(raw)[:16]!r}")
            continue
        values[rid] = v
    return values, bad, examples


def load_results(files: Iterable[ResultFile], log: Logger | None = None) -> dict[str, dict[str, Decimal]]:
    """結果指数を読む → {'SP': {レースID(新): 値}, 'ST': {…}}。同じ馬の値が複数あれば、後のファイルの値。"""
    log = log or (lambda m: None)
    out: dict[str, dict[str, Decimal]] = {k: {} for k in KINDS}
    n_files = {k: 0 for k in KINDS}
    for rf in files:
        try:
            values, bad, examples = parse_result_text(_decode(_read_bytes(rf)))
        except Exception as e:      # 読めないファイル（パスワードつきの ZIP・途中で切れた ZIP など）は、その1本だけ飛ばす
            log(f"[WARN] 結果指数（{rf.kind}）: {rf.label} を読めません（{type(e).__name__}: {e}）")
            continue
        if bad:
            log(f"[WARN] 結果指数（{rf.kind}）: {rf.label} の「レースID(新) 18桁, 指数値」として読めない行 {bad} 件を"
                f"飛ばしました（{', '.join(examples)}）")
        out[rf.kind].update(values)
        n_files[rf.kind] += 1
    for k in KINDS:
        if n_files[k]:
            log(f"[INFO] 結果指数 {k}指数: {n_files[k]} ファイル → {len(out[k])} 頭分")
    return out


# ---------------------------------------------------------------------------
# 基本CSV・出馬表の列 → 計算に使う形
# ---------------------------------------------------------------------------
def _col(df: pd.DataFrame, *names: str) -> pd.Series:
    """names のうち df にある列。複数あれば行ごとに、値のある最初の列（列の名前の違うファイルを縦につないだ表で、
    片方のファイルの行が NaN になっていても、もう片方の名前の列から読む）。NaN は ""。"""
    out = None
    for n in names:
        if n not in df.columns:
            continue
        s = df[n]
        if isinstance(s, pd.DataFrame):          # 同じ見出しが2列あれば最初の列
            s = s.iloc[:, 0]
        s = s.astype(object).where(s.notna(), "")
        out = s if out is None else out.where(out.map(lambda v: str(v).strip() != ""), s)
    return out if out is not None else pd.Series("", index=df.index, dtype=object)


def _rid18(df: pd.DataFrame) -> pd.Series:
    from .ext_indices import _rid18_series
    return _rid18_series(df)


def _dates(df: pd.DataFrame, rid18: pd.Series) -> pd.Series:
    """日付（YYYYMMDD）。レースID(新) の先頭8桁。無ければ 日付S・日付。"""
    d = rid18.str.slice(0, 8)
    for name in ("日付S", "日付"):
        if name in df.columns:
            alt = norm_series(df[name]).str.replace(r"\D", "", regex=True).str.slice(0, 8)
            d = d.where(d != "", alt)
    return d.where(d.str.fullmatch(r"(19|20)\d{6}").fillna(False).astype(bool), "").astype(object)


_AGE_OPEN = re.compile(r"[34]歳?(?:以上|上)|古馬")
_AGE_LIMITED = re.compile(r"[23]歳(?!以上|上)")


def age_limited(age, cls="", race_name="") -> bool:
    """今走が2歳戦・3歳限定戦か。年齢限定（年限定）の列に値があればそれで決める（2歳・3歳 → 限定。3上・3歳以上・4上・
    4歳以上 → 古馬戦）。空なら クラス名・レース名 から（新馬・未勝利、または「2歳」「3歳」を含み「以上・上」が続かない）。"""
    a = re.sub(r"\s+", "", _nfkc(age))
    if a:
        if _AGE_OPEN.search(a) or "上" in a:
            return False
        if _AGE_LIMITED.search(a) or a in ("2", "3"):
            return True
        # 年齢として読めない値（別の内容の列など）は、列が空のときと同じに クラス名・レース名 から
    text = re.sub(r"\s+", "", _nfkc(cls)) + " " + re.sub(r"\s+", "", _nfkc(race_name))
    if _AGE_OPEN.search(text):
        return False
    c = re.sub(r"\s+", "", _nfkc(cls))
    return "新馬" in c or "未勝利" in c or bool(_AGE_LIMITED.search(text))


def target_frame(raw: pd.DataFrame) -> pd.DataFrame:
    """基本CSV・出馬表・ベースCSVの列 → 計算に使う列（index は raw のまま）:
    レースID(新)（18桁。読めなければ ""）・日付・馬ID・馬名・場所・芝・ダ・距離（数。無ければ NaN）・馬場（3区分。列が無ければ ""）・限定。"""
    out = pd.DataFrame(index=raw.index)
    out[RID] = _rid18(raw)
    out["日付"] = _dates(raw, out[RID])
    out["馬ID"] = _col(raw, "血統登録番号").map(norm_horse_id)
    out["馬名"] = _col(raw, "馬名", "馬名S", "馬名1").map(norm_horse_name)
    out["場所"] = _col(raw, "場所").map(lambda v: re.sub(r"\s+", "", _nfkc(v)))
    surface, dist_raw = split_surface_distance(_col(raw, "芝・ダ", "芝ダ"), _col(raw, "距離"))
    out["芝・ダ"] = surface
    out["距離"] = pd.to_numeric(distance_series(dist_raw), errors="coerce")
    out["馬場"] = _col(raw, "馬場状態", "馬場").map(baba3)
    out["限定"] = [age_limited(a, c, n) for a, c, n in zip(_col(raw, "年齢限定", "年限定"), _col(raw, "クラス名", "クラス"),
                                                            _col(raw, "レース名"))]
    return out


def column_notes(columns: Iterable[str], side: str = "") -> list[str]:
    """計算に使う列が無いときの注意書き（ログ用。side = どのファイルか）。
    年齢限定（年限定）が無いと 2歳・3歳限定戦を 新馬・未勝利・レース名でしか見分けられず、馬場状態が無いと段階①を使えず、
    血統登録番号が無いと馬名で見分ける。過去側と出馬表側で列がそろっていないと、同じレースでも対象の走が変わる。"""
    cols = {str(c).strip() for c in columns}
    head = f"{side}: " if side else ""
    out = []
    if not cols & {"年齢限定", "年限定"}:
        out.append(f"[WARN] {head}年齢限定（年限定）の列が無いので、2歳・3歳限定戦は クラス名が 新馬・未勝利 のレースと、クラス名・レース名に"
                   "「2歳」「3歳」のあるレースだけになります（3歳限定の1勝クラス・オープン・重賞は古馬戦として絞り込みます。"
                   "年限定 の列のある出馬表側と条件がずれるので、基本CSVに 年齢限定 の列を入れてください）")
    if not cols & {"馬場状態", "馬場"}:
        out.append(f"[INFO] {head}馬場状態 の列が無いので、今走の馬場状態は指定（想定馬場状態）が無ければ「指定なし」です"
                   "（段階①を飛ばして ② 同じ芝ダ・距離差400以内 から）")
    if "血統登録番号" not in cols:
        out.append(f"[INFO] {head}血統登録番号 の列が無いので、馬は馬名で見分けます")
    return out


def history_rows(raw: pd.DataFrame, results: dict[str, dict[str, Decimal]]) -> pd.DataFrame:
    """基本CSV（過去レース）の行 → 履歴の行（HISTORY_COLUMNS）。取消・除外で走っていない走、障害、
    レースID(新)・日付が読めない行、馬を見分けられない行（血統登録番号も馬名も無い）は入れない。
    結果指数（SP・ST）の無い走も入れる（SP・ST は空。近5走の要約条件が使う）。
    着順: 確定着順（数）。失格・中止は 頭数（分からなければ18。走ったが着は無い = 4着以下に数える）。空・読めない着順は ""。"""
    t = target_frame(raw)
    if "着順" in raw.columns:
        heads = _col(raw, "頭数", "頭")
        fl = parse_finish(_col(raw, "着順"), heads if (heads.map(_nfkc) != "").any() else None)
        ran, num = fl["denom"], fl["finish_num"]
    else:
        ran, num = pd.Series(True, index=raw.index), pd.Series(float("nan"), index=raw.index)
    track = pd.to_numeric(norm_series(_col(raw, "トラックコード(JV)")), errors="coerce")
    jump = (t["芝・ダ"] == "障") | (track >= 51).fillna(False)
    sp, st = results.get("SP", {}), results.get("ST", {})
    rids = t[RID].tolist()
    t["SP"] = [fmt_raw(sp.get(r)) for r in rids]
    t["ST"] = [fmt_raw(st.get(r)) for r in rids]
    t["着順"] = [("" if v != v or v < 1 else str(int(v))) for v in num.tolist()]
    from . import baselines                      # 基準値のクラス（年齢限定で分けた区分）と馬場の4区分
    t["クラス"] = [baselines.race_class(c, a, n) for c, a, n in zip(_col(raw, "クラス名", "クラス"),
                                                                   _col(raw, "年齢限定", "年限定"), _col(raw, "レース名"))]
    t["馬場4"] = _col(raw, "馬場状態", "馬場").map(baselines.baba4)
    keep = ran & ~jump & (t[RID] != "") & (t["日付"] != "") & ((t["馬ID"] != "") | (t["馬名"] != ""))
    h = t[keep].copy()
    h["距離"] = h["距離"].map(lambda v: "" if pd.isna(v) else str(int(v)))
    return h[HISTORY_COLUMNS].reset_index(drop=True)


def fmt_raw(d: Decimal | None) -> str:
    """結果指数の値をそのまま文字列に（履歴のファイルに書く形。丸めない）。"""
    if d is None:
        return ""
    s = format(d.normalize(), "f")
    return "0" if s in ("-0", "") else s


# ---------------------------------------------------------------------------
# 履歴（馬ごとの走）
# ---------------------------------------------------------------------------
Run = tuple  # (日の通し番号, レースID(新), 芝・ダ, 距離 or None, 馬場, 値)
# 履歴の1走: (日の通し番号, レースID(新), 芝・ダ, 距離 or None, 馬場, SP or None, ST or None, 場所, 着順 or None, クラス, 馬場4)
FullRun = tuple
_F_SP, _F_ST, _F_PLACE, _F_FINISH, _F_CLASS, _F_BABA4 = 5, 6, 7, 8, 9, 10


def _RUN_ORDER(r: tuple) -> tuple:
    return (r[0], r[1])


class History:
    """馬ごとの走（新しい順）。1走を1つのタプル（FullRun）で持ち、結果指数（SP・ST）と着順は同じ走に載せる。
    runs(kind, …) は、その指数の値がある走だけ（SP・ST は別々の母集団）。form_runs(…) は着順のある走。"""

    def __init__(self, frame: pd.DataFrame):
        self.rows = len(frame)
        self.by_id: dict[str, list[FullRun]] = {}
        self.by_name: dict[str, list[FullRun]] = {}          # その馬名の全部の走
        self.by_name_noid: dict[str, list[FullRun]] = {}     # 血統登録番号の無い行だけ
        self.result_rows = {k: 0 for k in KINDS}             # 結果指数のある走の数
        n = len(frame)
        cols = [frame[c].tolist() if c in frame.columns else [""] * n for c in HISTORY_COLUMNS]
        words: dict[str, str] = {}                           # 同じ文字列（芝・良・東京 …）は1つを使い回す
        nums: dict[int, int] = {}

        def word(v) -> str:
            t = "" if v is None or v != v else str(v)
            return words.setdefault(t, t)

        def number(v) -> int | None:
            try:
                k = int(float(v)) if str(v) != "" else None
            except (TypeError, ValueError):
                return None
            return None if k is None else nums.setdefault(k, k)

        for hid, name, date, rid, place, surface, dist, baba, fin, sp, st, cls, baba_raw in zip(*cols):
            o = date_ordinal(str(date))
            if o is None:
                continue
            vs, vt = parse_value(sp), parse_value(st)
            f = number(fin)
            run = (o, str(rid), word(surface), number(dist), word(baba), vs, vt, word(place), f if f and f >= 1 else None,
                   word(cls), word(baba_raw))
            if vs is not None:
                self.result_rows["SP"] += 1
            if vt is not None:
                self.result_rows["ST"] += 1
            hid, name = word(hid), word(name)
            if hid:
                self.by_id.setdefault(hid, []).append(run)
            elif name:
                self.by_name_noid.setdefault(name, []).append(run)
            if name:
                self.by_name.setdefault(name, []).append(run)
        for table in (self.by_id, self.by_name, self.by_name_noid):
            for runs in table.values():
                runs.sort(key=_RUN_ORDER, reverse=True)

    @property
    def has_results(self) -> bool:
        """結果指数（SP・ST）のある走が1つでもあるか（無ければ 過去SP・ST の8指数は作れない）。"""
        return any(self.result_rows.values())

    def all_runs(self, horse_id: str, name: str) -> list[FullRun]:
        """この馬の走（新しい順）。
        - 今走に血統登録番号があれば、その番号の走 ＋ 同じ馬名で番号の無い行の走（番号の列が無い期間の基本CSVの分）。
          同じ馬名でも別の番号の行（別の馬）は入れない
        - 今走に番号が無ければ（番号の列の無い出馬表など）、その馬名の全部の走"""
        if not horse_id:
            return self.by_name.get(name, []) if name else []
        own = self.by_id.get(horse_id, [])
        extra = self.by_name_noid.get(name, []) if name else []
        if not extra:
            return own
        if not own:
            return extra
        return sorted(own + extra, key=_RUN_ORDER, reverse=True)

    def run_at(self, horse_id: str, name: str, rid16: str) -> FullRun | None:
        """この馬の、レースID(新)の先頭16桁が rid16 のレースの走（前走の指数・前走の条件を引く）。無ければ None。"""
        if not rid16:
            return None
        for r in self.all_runs(horse_id, name):
            if r[1][:16] == rid16:
                return r
        return None

    def runs(self, kind: str, horse_id: str, name: str) -> list[Run]:
        """この馬の、結果指数 kind（SP / ST）の値がある走（新しい順）。値は r[5]。"""
        i = _F_SP if kind == "SP" else _F_ST
        return [(r[0], r[1], r[2], r[3], r[4], r[i]) for r in self.all_runs(horse_id, name) if r[i] is not None]

    def form_runs(self, horse_id: str, name: str) -> list[FullRun]:
        """この馬の、着順のある走（新しい順）。近5走の要約条件の母集団（結果指数の有無は問わない）。"""
        return [r for r in self.all_runs(horse_id, name) if r[_F_FINISH] is not None]


def _form_label(best: int | None, word: str) -> str:
    if best is None:
        return ""
    if best <= 2:
        return f"{word}連対あり"
    return f"{word}3着あり" if best == 3 else f"{word}4着以下"


def recent_form(targets: pd.DataFrame, history: History | None) -> pd.DataFrame:
    """近5走の要約条件（RECENT_COLUMNS。index は targets と同じ。値は文字列、分からなければ ""）。
    今走の日 D に対して D − 600日 ≦ 走った日 ＜ D の、着順のある走を新しい順に RECENT_RUNS（5）走まで取り、
      近5走同条件: その中で「同じ芝・ダ かつ 距離差 RECENT_DIST_TOL（200）以内」の走の最高着順
      近5走同場  : その中で「同じ場所 かつ 同じ芝・ダ」の走の最高着順
    を 連対あり（1〜2着）/ 3着あり / 4着以下 にする（合う走が無ければ ""）。過去側（replace）と出馬表側（build_db）で共通。"""
    out = {c: [""] * len(targets) for c in RECENT_COLUMNS}
    if history is None or not len(targets):
        return pd.DataFrame(out, index=targets.index, dtype=object)
    days = [date_ordinal(str(d)) for d in targets["日付"].tolist()]
    ids, names = targets["馬ID"].tolist(), targets["馬名"].tolist()
    surfaces = targets["芝・ダ"].tolist()
    places = targets["場所"].tolist() if "場所" in targets.columns else [""] * len(targets)
    dists = [None if pd.isna(v) else float(v) for v in targets["距離"].tolist()]
    cond, place_col = out[RECENT_COLUMNS[0]], out[RECENT_COLUMNS[1]]
    for i in range(len(targets)):
        day, surface = days[i], surfaces[i]
        if day is None or not surface:
            continue
        lo, dist, place = day - WINDOW_DAYS, dists[i], places[i]
        best_c = best_p = None
        taken = 0
        for r in history.all_runs(ids[i], names[i]):
            if r[0] >= day:
                continue
            if r[0] < lo or taken >= RECENT_RUNS:
                break
            f = r[_F_FINISH]
            if f is None:                        # 着順の分からない走は数えない
                continue
            taken += 1
            if r[2] != surface:
                continue
            if dist is not None and r[3] is not None and abs(r[3] - dist) <= RECENT_DIST_TOL:
                best_c = f if best_c is None or f < best_c else best_c
            if place and r[_F_PLACE] == place:
                best_p = f if best_p is None or f < best_p else best_p
        cond[i] = _form_label(best_c, "同条件")
        place_col[i] = _form_label(best_p, "同場")
    return pd.DataFrame(out, index=targets.index, dtype=object)


MIN_RUNS_OLDER = 3          # 古馬戦: この走数がそろう最初の段階（最後の段階でも足りなければ、ある分で計算）
MIN_RUNS_LIMITED = 1        # 2歳戦・3歳限定戦: 1走以上ある最初の段階
LIMITED_STAGE = 10          # 2歳戦・3歳限定戦の段階の番号 = LIMITED_STAGE + 段階（11〜15）。古馬戦は 1〜5


def select_runs(runs: list[Run], day: int, surface: str, dist: float | None, baba: str, limited: bool
                ) -> tuple[list[Run], int]:
    """対象の走（新しい順）と、採用した段階（0 = 対象なし・1〜5 = 古馬戦の段階①〜⑤・11〜15 = 2歳戦・3歳限定戦の段階①〜⑤）。
    古馬戦は MIN_RUNS_OLDER（3）走以上、2歳戦・3歳限定戦は MIN_RUNS_LIMITED（1）走以上の走がある最初の段階を採る。
    最後の段階⑤（600日以内の全部の走）は、走が1つでもあれば採る（古馬戦で1〜2走しか無いときも、その走で計算する）。"""
    lo = day - WINDOW_DAYS
    cand = [r for r in runs if lo <= r[0] < day]
    if not cand:
        return [], 0
    need = MIN_RUNS_LIMITED if limited else MIN_RUNS_OLDER
    offset = LIMITED_STAGE if limited else 0

    def near(r: Run) -> bool:
        return dist is not None and r[3] is not None and abs(r[3] - dist) <= DIST_TOL

    def same_surface(r: Run) -> bool:
        return surface != "" and r[2] == surface

    def same_baba(r: Run) -> bool:
        return r[4] == baba

    if baba:                                                    # ① 今走の馬場状態が分からなければ飛ばす
        got = [r for r in cand if same_surface(r) and near(r) and same_baba(r)]
        if len(got) >= need:
            return got, offset + 1
    got = [r for r in cand if same_surface(r) and near(r)]      # ②
    if len(got) >= need:
        return got, offset + 2
    got = [r for r in cand if near(r) and (not baba or same_baba(r))]   # ③
    if len(got) >= need:
        return got, offset + 3
    got = [r for r in cand if same_surface(r)]                  # ④
    if len(got) >= need:
        return got, offset + 4
    return cand, offset + 5                                     # ⑤ 走数が足りなくても、ある分で計算する


@dataclass
class Computed:
    """compute の結果。values: 指数名 → 値（文字列。対象の走が無ければ ""。index は targets と同じ）。"""
    values: dict[str, pd.Series]
    stages: dict[str, dict[int, int]] = field(default_factory=dict)     # 種類 → 段階 → 馬の数
    total: int = 0

    def hit(self, indicator: str) -> int:
        return int((self.values[indicator] != "").sum())

    def lookups(self, rid18: pd.Series) -> dict:
        """指数名 → ExtLookup（形式A。レースID(新) → 値）。値のある馬だけ。"""
        from .ext_indices import ExtLookup
        out = {}
        rids = rid18.tolist()
        for name, s in self.values.items():
            vals = {r: v for r, v in zip(rids, s.tolist()) if r and v}
            out[name] = ExtLookup(name, "A", vals, None, [])
        return out


def resolve_baba(targets: pd.DataFrame, baba_turf: str = BABA_AUTO, baba_dirt: str = BABA_AUTO,
                 baba_by_place: Mapping[str, Mapping[str, str]] | None = None) -> pd.Series:
    """今走の馬場状態3区分。各行の 場所 と 芝・ダ について、
    1. 場所別の指定 baba_by_place[場所][turf / dirt]（良 / 稍 / 重 / 不）があればその値
    2. 無ければ全体の指定（baba_turf / baba_dirt）があればその値
    3. どちらも auto なら列の値（無ければ ""）。
    指定は4区分で受けて、ここで3区分（良 / 稍・重 / 不）に丸める（段階①の「同じ馬場状態」は3区分で見る）。
    場所は target_places（場所 の列。空なら レースID(新) の場所コード）。"""
    turf, dirt = choice3(baba_turf), choice3(baba_dirt)
    by_place = {p: {k: choice3(v) for k, v in d.items()} for p, d in norm_baba_by_place(baba_by_place).items()}
    b = targets["馬場"].astype(object)
    if turf != BABA_AUTO:
        b = b.where(targets["芝・ダ"] != "芝", turf)
    if dirt != BABA_AUTO:
        b = b.where(targets["芝・ダ"] != "ダ", dirt)
    if by_place:
        places = target_places(targets)
        for place, d in by_place.items():
            here = places == place
            for key, surface in PLACE_SURFACES:
                if key in d:
                    b = b.where(~(here & (targets["芝・ダ"] == surface)), d[key])
    return b


def compute(targets: pd.DataFrame, history: History, baba_turf: str = BABA_AUTO, baba_dirt: str = BABA_AUTO,
            kinds: Iterable[str] = KINDS, baba_by_place: Mapping[str, Mapping[str, str]] | None = None) -> Computed:
    """targets（target_frame の結果）の各行について8指数を計算する。
    baba_turf・baba_dirt・baba_by_place は今走の馬場状態の想定（resolve_baba。出馬表側だけが渡す）。"""
    kinds = [k for k in KINDS if k in set(kinds)]
    baba = resolve_baba(targets, baba_turf, baba_dirt, baba_by_place).tolist()
    days = [date_ordinal(str(d)) for d in targets["日付"].tolist()]
    ids, names = targets["馬ID"].tolist(), targets["馬名"].tolist()
    surfaces = targets["芝・ダ"].tolist()
    dists = [None if pd.isna(v) else float(v) for v in targets["距離"].tolist()]
    limited = targets["限定"].tolist()
    cols: dict[str, list[str]] = {name: [] for name, (k, _n, _h) in INDICATORS.items() if k in kinds}
    stages: dict[str, dict[int, int]] = {k: {} for k in kinds}
    for i in range(len(targets)):
        day = days[i]
        for kind in kinds:
            if day is None:
                picked, stage = [], 0
            else:
                picked, stage = select_runs(history.runs(kind, ids[i], names[i]), day, surfaces[i], dists[i], baba[i],
                                            bool(limited[i]))
            stages[kind][stage] = stages[kind].get(stage, 0) + 1
            agg = aggregate([r[5] for r in picked])
            for n in RUN_COUNTS:
                for how, label in (("avg", "平均"), ("max", "最高")):
                    cols[f"過去{kind}_{n}走{label}"].append(agg[(n, how)])
    values = {name: pd.Series(v, index=targets.index, dtype=object) for name, v in cols.items()}
    return Computed(values, stages, len(targets))


_STAGE_NAMES = {1: "①同じ芝ダ・距離差400以内・同じ馬場", 2: "②同じ芝ダ・距離差400以内", 3: "③距離差400以内", 4: "④同じ芝ダ",
                5: "⑤600日以内の全走"}
STAGE_LABELS = {0: "対象の走なし", **_STAGE_NAMES,
                **{LIMITED_STAGE + s: f"2歳・3歳限定{name}" for s, name in _STAGE_NAMES.items()}}
STAGE_RULE = (f"古馬戦は{MIN_RUNS_OLDER}走以上そろう最初の段階（⑤は1〜2走でも）・"
              f"2歳/3歳限定戦は{MIN_RUNS_LIMITED}走以上ある最初の段階")


def stage_text(stages: dict[int, int]) -> str:
    """段階ごとの馬の数（ログ用）。例: 対象の走なし 120・①… 800・…・2歳・3歳限定②… 60／古馬戦は3走以上…"""
    parts = "・".join(f"{STAGE_LABELS[s]} {n}" for s, n in sorted(stages.items()) if n)
    return f"{parts}／{STAGE_RULE}" if parts else parts


# ---------------------------------------------------------------------------
# 履歴の元（基本CSV・結果指数）とキャッシュ
# ---------------------------------------------------------------------------
def base_csv_paths(csv_dir: Path | str | None = None) -> list[Path]:
    """履歴を作る基本CSV。全場_タイムM.csv → 全場_対戦M.csv の順に、あれば1本だけ。どちらも無ければ、
    地域ごとの基本CSV（タイムM を優先、無ければ 対戦M）を全部。"""
    d = Path(csv_dir) if csv_dir is not None else config.csv_dir()
    if not d.is_dir():
        return []
    best: dict[str, tuple[int, Path]] = {}
    for p in sorted(d.glob("*.csv")):
        region, indicator = parse_source_name(p.stem)
        if indicator not in BASE_INDICATORS:
            continue
        prio = BASE_INDICATORS.index(indicator)
        if region not in best or prio < best[region][0]:
            best[region] = (prio, p)
    if ALL_REGION in best:
        return [best[ALL_REGION][1]]
    return [p for _prio, p in (best[r] for r in sorted(best))]


def read_base_columns(path: Path | str, log: Logger | None = None) -> pd.DataFrame:
    """基本CSVから、履歴に要る列だけを文字列で読む（cp932 → utf-8-sig → utf-8）。どれでも読めない文字があれば、
    その文字だけを置き換えて読む（master を作る読み方 csvio.read_csv_any と同じ。1文字のために履歴ごと落とさない）。"""
    usecols = lambda c: str(c).strip() in BASE_USECOLS
    for enc in ("cp932", "utf-8-sig", "utf-8"):
        try:
            return pd.read_csv(path, encoding=enc, dtype=str, keep_default_na=False, usecols=usecols)
        except UnicodeDecodeError:
            continue
    if log is not None:
        log(f"[WARN] 過去走の履歴: {Path(path).name} に cp932・UTF-8 のどちらでも読めない文字があります（その文字だけ置き換えて読みます）")
    with open(path, encoding="cp932", errors="replace", newline="") as f:
        return pd.read_csv(f, dtype=str, keep_default_na=False, usecols=usecols)


def file_crc(path: Path) -> int:
    """ファイルの中身の CRC32（少しずつ読む）。"""
    crc = 0
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            crc = zlib.crc32(block, crc)
    return crc


def source_signature(bases: list[Path], files: list[ResultFile]) -> str:
    """履歴の元（基本CSV・結果指数のファイル）の名前・大きさ・中身の CRC32 から作る印。元が変わったら履歴を作り直すために比べる。
    大きさが同じまま値だけ直したファイル（訂正版の結果指数・馬場状態の直し）も見分ける。更新時刻は、コピー・Docker の
    マウントで変わるので使わない。"""
    return _signatures(bases, files)[0]


def _signatures(bases: list[Path], files: list[ResultFile]) -> tuple[str, str]:
    """(元の全部の印, 基本CSVだけの印)。結果指数のファイルが無ければ2つは同じ。"""
    h = hashlib.sha1()
    h.update(f"v{HISTORY_VERSION}|{WINDOW_DAYS}\n".encode())
    for p in bases:
        h.update(f"B|{p.name}|{p.stat().st_size}|{file_crc(p)}\n".encode())
    base_sig = h.hexdigest()
    seen: set[Path] = set()
    for rf in files:
        if rf.path in seen:
            continue
        seen.add(rf.path)
        h.update(f"R|{rf.kind}|{rf.path.name}|{rf.path.stat().st_size}|{file_crc(rf.path)}\n".encode())
    return h.hexdigest(), base_sig


def build_history_frame(bases: list[Path], files: list[ResultFile], log: Logger | None = None) -> pd.DataFrame:
    """基本CSVと結果指数から履歴の表（HISTORY_COLUMNS）を作る。同じ レースID(新) の行は後のファイルの行。"""
    log = log or (lambda m: None)
    results = load_results(files, log)
    frames = []
    for p in bases:
        raw = read_base_columns(p, log)
        raw.columns = [str(c).strip() for c in raw.columns]
        if not {"馬場状態", "馬場"} & set(raw.columns):
            log(f"[WARN] 過去走の履歴: {p.name} に 馬場状態 の列が無いので、過去走の馬場状態が分かりません"
                "（「同じ馬場状態」の段階 ①・③ には当たらず、② 同じ芝ダ・距離差400以内 からになります）")
        if "血統登録番号" not in raw.columns:
            log(f"[INFO] 過去走の履歴: {p.name} に 血統登録番号 の列が無いので、馬は馬名で見分けます")
        h = history_rows(raw, results)
        with_result = int(((h["SP"] != "") | (h["ST"] != "")).sum())
        log(f"[INFO] 過去走の履歴: {p.name} {len(raw)} 行 → {len(h)} 走（うち結果指数のある走 {with_result}）")
        frames.append(h)
    if not frames:
        return pd.DataFrame(columns=HISTORY_COLUMNS, dtype=object)
    out = pd.concat(frames, ignore_index=True)
    return out.drop_duplicates(subset=[RID], keep="last").reset_index(drop=True)


def save_history(frame: pd.DataFrame, master_dir: Path | str, signature: str, base_signature: str = "") -> Path:
    """履歴の表と印を master_csv/ に書く（一時ファイルから置き換える）。base_signature は基本CSVだけの印
    （結果指数のファイルが無くなったあとに、基本CSVが変わったかを見分けるため）。"""
    d = Path(master_dir)
    d.mkdir(parents=True, exist_ok=True)
    path = d / HISTORY_FILE
    tmp = d / (HISTORY_FILE + ".part")
    # 内部のファイルなので UTF-8 で書く（cp932 で書けない文字のある馬名を落とすと、馬名で引けなくなる）。時刻は入れない
    data = frame[HISTORY_COLUMNS].to_csv(index=False).encode("utf-8")
    tmp.write_bytes(gzip.compress(data, compresslevel=6, mtime=0))
    os.replace(tmp, path)
    meta = d / HISTORY_META
    mtmp = d / (HISTORY_META + ".part")
    mtmp.write_text(json.dumps({"version": HISTORY_VERSION, "signature": signature, "bases": base_signature,
                                "rows": int(len(frame))}, ensure_ascii=False), encoding="utf-8")
    os.replace(mtmp, meta)
    return path


def load_history_cache(master_dir: Path | str) -> tuple[pd.DataFrame, str] | None:
    """master_csv/ の履歴（表, 印）。無い・読めない・版が違えば None。"""
    d = Path(master_dir)
    path, meta = d / HISTORY_FILE, d / HISTORY_META
    if not path.exists():
        return None
    sig, rows = "", None
    try:
        m = json.loads(meta.read_text(encoding="utf-8"))
        if m.get("version") != HISTORY_VERSION:
            return None
        sig = str(m.get("signature") or "")
        rows = m.get("rows")
    except (OSError, ValueError, AttributeError):
        sig = ""
    try:
        frame = pd.read_csv(path, encoding="utf-8", dtype=str, keep_default_na=False)
    except Exception:
        return None
    if any(c not in frame.columns for c in HISTORY_COLUMNS):
        return None
    if rows is not None and rows != len(frame):           # 途中で切れた・別のファイルと入れ替わった履歴は、元と違うものとして扱う
        sig = ""
    return frame[HISTORY_COLUMNS], sig


def _cached_base_signature(master_dir: Path | str) -> str:
    """前に作った履歴の、基本CSVだけの印（無い・読めない・前の版の記録なら空）。"""
    try:
        m = json.loads((Path(master_dir) / HISTORY_META).read_text(encoding="utf-8"))
        return str(m.get("bases") or "") if m.get("version") == HISTORY_VERSION else ""
    except (OSError, ValueError, AttributeError):
        return ""


LEGACY_NEW_COLUMNS = ("クラス", "馬場4")          # 版4で増えた列（基本CSVから作る。前の版の履歴には無い）


def _legacy_frame(master_dir: Path | str) -> pd.DataFrame | None:
    """前の版（版3）の履歴の表（増えた列 クラス・馬場4 は空にして HISTORY_COLUMNS の形に）。無い・読めない・形が違えば None。"""
    d = Path(master_dir)
    try:
        m = json.loads((d / HISTORY_META).read_text(encoding="utf-8"))
        if m.get("version") != HISTORY_VERSION - 1:
            return None
        frame = pd.read_csv(d / HISTORY_FILE, encoding="utf-8", dtype=str, keep_default_na=False)
    except Exception:
        return None
    if any(c not in frame.columns for c in HISTORY_COLUMNS if c not in LEGACY_NEW_COLUMNS):
        return None
    for c in LEGACY_NEW_COLUMNS:
        frame[c] = ""
    return frame[HISTORY_COLUMNS]


def _legacy_results(master_dir: Path | str) -> pd.DataFrame | None:
    """前の版（版3）の履歴にある結果指数の値（レースID(新)・SP・ST）。無い・読めない・結果指数の値が1つも無ければ None。
    版4で列（クラス・馬場4）が増えたが、その2列は基本CSVから作れるので、結果指数の値だけは引き継げる。"""
    frame = _legacy_frame(master_dir)
    if frame is None or not _frame_has_results(frame):
        return None
    return frame[[RID, "SP", "ST"]]


def _carry_results(frame: pd.DataFrame, old: pd.DataFrame) -> pd.DataFrame:
    """基本CSVから作った履歴 frame に、前の履歴 old の結果指数の値を レースID(新) で入れる。"""
    old = old.drop_duplicates(subset=[RID], keep="last").set_index(RID)
    for c in ("SP", "ST"):
        frame[c] = frame[RID].map(old[c]).fillna("")
    return frame


def has_result_files(result_dir: Path | str | None = None) -> bool:
    return bool(find_result_files(result_dir))


def _frame_has_results(frame: pd.DataFrame) -> bool:
    return bool(((frame["SP"] != "") | (frame["ST"] != "")).any())


def get_history(csv_dir: Path | str | None = None, result_dir: Path | str | None = None,
                master_dir: Path | str | None = None, log: Logger | None = None, rebuild: bool = False,
                save: bool = True) -> History | None:
    """履歴を用意する。戻り値が None なら、履歴を作る元（基本CSV）も前に作った履歴も無い。
    過去SP・ST の8指数に使えるかは History.has_results（結果指数のある走があるか）で見る。近5走の要約条件は結果指数が無くても使える。

    - 基本CSVがあり、master_csv/ の履歴の印が元（基本CSV・結果指数のファイル）と同じなら、履歴のファイルを読む
    - 印が違う・履歴が無い・rebuild=True なら、元から作り直して master_csv/ に書く（save=False なら書かない）
    - 結果指数のファイルが無いとき: 前に作った履歴に結果指数の値があれば、それを使う（別の場所に master_csv と csv_files だけ
      持ってきたときに、8指数を落とさない）。そのあと基本CSVが変わっていれば（行数の合わない履歴も）、走は基本CSVから作り直して、
      結果指数の値だけを前の履歴から引き継ぐ（近5走の条件を古い走のままにしない）。
      rebuild=True（replace）のときは、今ある元から作り直す（結果指数なしの履歴になる）
    - 基本CSVが無く履歴のファイルだけあれば、それを使う"""
    log = log or (lambda m: None)
    master_dir = Path(master_dir) if master_dir is not None else config.master_dir()
    files = find_result_files(result_dir, log)
    bases = base_csv_paths(csv_dir)
    cached = load_history_cache(master_dir)
    keep_cached = (not files and cached is not None and not rebuild and _frame_has_results(cached[0]))
    if bases and keep_cached:
        base_sig = _signatures(bases, [])[1]
        if not cached[1] or _cached_base_signature(master_dir) != base_sig:
            # 基本CSVが変わった（か、行数の合わない履歴）: 走は基本CSVから作り直し、結果指数の値は前の履歴から引き継ぐ
            log("[INFO] 過去走の履歴: 結果指数のファイルが無く、基本CSVが前と違うので、走は基本CSVから作り直します"
                "（結果指数の値は、前に作った履歴から引き継ぎます）")
            frame = _carry_results(build_history_frame(bases, [], log), cached[0])
            log(f"[INFO] 過去走の履歴: {len(frame)} 走（うち結果指数を引き継いだ走 "
                f"{int(((frame['SP'] != '') | (frame['ST'] != '')).sum())}）")
            if save:
                try:
                    save_history(frame, master_dir, base_sig, base_sig)
                except OSError as e:
                    log(f"[WARN] 過去走の履歴を {master_dir} に書けませんでした（{type(e).__name__}: {e}）。計算は続けます")
            return History(frame)
    if bases and cached is None and not files and not rebuild:
        legacy = _legacy_results(master_dir)
        if legacy is not None:
            # 前の版の履歴（結果指数つき）しか無く、結果指数のファイルも無い: 捨てずに、結果指数の値を引き継ぐ
            base_sig = _signatures(bases, [])[1]
            log("[INFO] 過去走の履歴: 前の版の履歴（結果指数つき）があり、結果指数のファイルが無いので、走は基本CSVから作り直して、"
                "結果指数の値を前の履歴から引き継ぎます")
            frame = _carry_results(build_history_frame(bases, [], log), legacy)
            log(f"[INFO] 過去走の履歴: {len(frame)} 走（うち結果指数を引き継いだ走 "
                f"{int(((frame['SP'] != '') | (frame['ST'] != '')).sum())}）")
            if save:
                try:
                    save_history(frame, master_dir, base_sig, base_sig)
                except OSError as e:
                    log(f"[WARN] 過去走の履歴を {master_dir} に書けませんでした（{type(e).__name__}: {e}）。計算は続けます")
            return History(frame)
    if bases and not keep_cached:
        sig, base_sig = _signatures(bases, files)
        if cached is not None and cached[1] == sig and not rebuild:
            log(f"[INFO] 過去走の履歴: {HISTORY_FILE}（{len(cached[0])} 走）を使います")
            return History(cached[0])
        if cached is not None and not rebuild:
            log("[INFO] 過去走の履歴: 基本CSV・結果指数のファイルが変わったので作り直します")
        if not files:
            log("[INFO] 過去走の履歴: 結果指数（result_indices）のファイルが無いので、着順だけの履歴を作ります"
                "（近5走の条件には使えます。過去SP・ST の8指数は付きません）")
        frame = build_history_frame(bases, files, log)
        if save:
            try:
                save_history(frame, master_dir, sig, base_sig)
                log(f"[INFO] 過去走の履歴 {len(frame)} 走を {master_dir.name}/{HISTORY_FILE} に書きました")
            except OSError as e:
                log(f"[WARN] 過去走の履歴を {master_dir} に書けませんでした（{type(e).__name__}: {e}）。計算は続けます")
        return History(frame)
    if cached is not None:
        why = "結果指数のファイルが無い" if bases else "基本CSV（csv_files の タイムM・対戦M）が無い"
        log(f"[INFO] 過去走の履歴: {why}ので、前に作った {HISTORY_FILE}（{len(cached[0])} 走）を使います")
        return History(cached[0])
    if not bases:
        legacy = _legacy_frame(master_dir)
        if legacy is not None:
            # 前の版の履歴だけがある（基本CSVも無い）: 過去SP・ST の8指数と近5走の条件には使える（前の版と同じ）
            log(f"[INFO] 過去走の履歴: 基本CSV（csv_files の タイムM・対戦M）が無いので、前の版で作った {HISTORY_FILE}"
                f"（{len(legacy)} 走）を使います（クラス・馬場状態の列が無いので、前走SP基準比・前走ST基準比は付きません。"
                "csv_files に基本CSVを置けば作り直します）")
            return History(legacy)
    if (master_dir / HISTORY_FILE).exists():
        log(f"[WARN] 過去走の履歴 {master_dir.name}/{HISTORY_FILE} を読めません（壊れている・前の版のファイル）。作り直す元"
            "（csv_files の基本CSV）も無いので、過去SP・ST の8指数と近5走の条件は付けません。"
            "replace_csv_ver3.py を回して作り直してください")
    if files and not bases:
        log("[WARN] 結果指数（result_indices）はありますが、過去走の履歴を作る基本CSV（csv_files の {地域}_タイムM.csv / "
            "{地域}_対戦M.csv）がありません。過去SP・ST の8指数は作りません")
    return None


def history_frame(csv_dir: Path | str | None = None, result_dir: Path | str | None = None,
                  master_dir: Path | str | None = None, log: Logger | None = None) -> pd.DataFrame | None:
    """過去走の履歴の表（HISTORY_COLUMNS）。get_history と同じ決まりで用意して（元が変わっていれば作り直す）、表のまま返す。
    基本CSVも前に作った履歴も無ければ None。3着内基準値の更新（shisu/baselines.py）が使う。"""
    master_dir = Path(master_dir) if master_dir is not None else config.master_dir()
    if get_history(csv_dir, result_dir, master_dir, log=log) is None:
        return None
    cached = load_history_cache(master_dir)
    if cached is not None:
        return cached[0]
    bases = base_csv_paths(csv_dir)              # 履歴を書けなかった（書けない場所）ときは、その場で作る
    return build_history_frame(bases, find_result_files(result_dir), log) if bases else None


# ---------------------------------------------------------------------------
# 想定の馬場状態の設定（/ingest の画面で選んだ値を、calc_entry_hensachi が既定として読む）
# ---------------------------------------------------------------------------
def load_settings(path: Path | str | None = None) -> dict:
    """{'baba_turf': …, 'baba_dirt': …, 'by_place': {場所: {'turf': …, 'dirt': …}}}。
    ファイルが無い・読めない・値が違えば auto（場所別は、読めない場所・値だけ捨てる）。
    by_place の無い前の形（baba_turf / baba_dirt だけ）のファイルは、場所別の指定なしとして読む。"""
    p = Path(path) if path is not None else config.past_perf_settings_path()
    out: dict = {"baba_turf": BABA_AUTO, "baba_dirt": BABA_AUTO, "by_place": {}}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return out
    if isinstance(data, dict):
        for k in ("baba_turf", "baba_dirt"):
            try:
                out[k] = norm_baba_choice(data.get(k))
            except ValueError:
                pass
        out["by_place"] = lenient_baba_by_place(data.get("by_place"))
    return out


def _baba_record(baba_turf: str, baba_dirt: str, by_place=None) -> dict:
    return {"baba_turf": norm_baba_choice(baba_turf), "baba_dirt": norm_baba_choice(baba_dirt),
            "by_place": norm_baba_by_place(by_place)}


def save_settings(baba_turf: str, baba_dirt: str, path: Path | str | None = None, by_place=None) -> Path:
    """想定の馬場状態（全体の 芝・ダ と、場所別の上書き）を保存する。知らない値は ValueError（何も書かない）。"""
    p = Path(path) if path is not None else config.past_perf_settings_path()
    data = _baba_record(baba_turf, baba_dirt, by_place)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)
    return p


USED_BABA_FILE = "past_perf_baba.json"


def save_used_baba(out_dir: Path | str, baba_turf: str, baba_dirt: str, by_place=None) -> Path:
    """calc_entry_hensachi が 過去SP・ST の計算に使った想定の馬場状態（全体と場所別）を、出力のフォルダ（entries_out/）に残す。
    build_db が同じ想定で今走の基準値を引くため（同じ引数を2つのコマンドに付け忘れても食い違わない）。"""
    p = Path(out_dir) / USED_BABA_FILE
    data = _baba_record(baba_turf, baba_dirt, by_place)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".part")
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, p)
    return p


def load_used_baba(entries_dir: Path | str) -> dict | None:
    """save_used_baba の記録（baba_turf・baba_dirt・by_place）。無い・読めない・知らない値なら None。
    by_place の無い前の形の記録は、場所別の指定なしとして読む。"""
    try:
        data = json.loads((Path(entries_dir) / USED_BABA_FILE).read_text(encoding="utf-8"))
        return _baba_record(data["baba_turf"], data["baba_dirt"], data.get("by_place"))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


def baba_text(baba_turf: str, baba_dirt: str, by_place=None, norm: Callable | None = None) -> str:
    """想定の馬場状態の表示。場所別の指定が無ければ「芝 自動・ダ 良」、あれば
    「全体: 芝 自動・ダ 自動 ／ 場所別: 東京(芝 良・ダ 良), 京都(芝 稍・重・ダ 不)」。"""
    norm = norm or norm_baba_choice

    def one(v: str) -> str:
        return "自動" if v == BABA_AUTO else v
    whole = f"芝 {one(norm(baba_turf))}・ダ {one(norm(baba_dirt))}"
    places = norm_baba_by_place(by_place, norm)
    if not places:
        return whole
    names = dict((k, label) for k, label in PLACE_SURFACES)
    each = ", ".join(f"{p}({'・'.join(f'{names[k]} {v}' for k, v in d.items())})" for p, d in places.items())
    return f"全体: {whole} ／ 場所別: {each}"


__all__ = [
    "INDICATORS", "KEYS", "KEY_TO_INDICATOR", "EXT_FOLDER", "KINDS", "WINDOW_DAYS", "DIST_TOL", "BABA_AUTO", "BABA_CHOICES",
    "HISTORY_FILE", "HISTORY_META", "HISTORY_COLUMNS", "ResultFile", "History", "Computed",
    "find_result_files", "load_results", "parse_result_text", "target_frame", "history_rows", "select_runs", "aggregate",
    "compute", "resolve_baba", "target_places", "PLACE_OF_CODE", "age_limited", "baba3", "norm_baba_choice", "choice3", "baba_record3", "BABA_VALUES", "BABA_LEGACY", "base_csv_paths", "source_signature",
    "build_history_frame", "save_history", "load_history_cache", "get_history", "has_result_files",
    "load_settings", "save_settings", "save_used_baba", "load_used_baba", "USED_BABA_FILE", "baba_text",
    "JRA_PLACES", "PLACE_SURFACES", "norm_place", "norm_baba_by_place", "parse_baba_place", "merge_baba_place",
    "lenient_baba_by_place", "stage_text", "STAGE_LABELS", "STAGE_RULE", "MIN_RUNS_OLDER",
    "MIN_RUNS_LIMITED", "LIMITED_STAGE", "column_notes", "recent_form", "RECENT_COLUMNS",
    "RECENT_RUNS", "RECENT_DIST_TOL", "history_frame",
]
