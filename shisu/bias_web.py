"""/bias 画面（app.py に登録する Blueprint）。データ・検索・集計は shisu/bias.py。

  GET /bias      馬場バイアス調査（検索条件 → 似た開催日の一覧 → 採用日・重みを選んで再集計 → O/E の表と Markdown）
  GET /bias.md   同じ引数の集計結果の Markdown（ダウンロード）
状態（検索条件・採用日・重み・集計対象）は全部 GET の引数に持つ（サーバには覚えない）。?refresh=1 でデータを読み直す。
表が用意できるまで（最初の構築は外部指数の読み込みで数分かかることがある）は「準備中」を出して自動で再読込する。
"""
from __future__ import annotations

import math
import re
import unicodedata

from flask import Blueprint, Response, redirect, request, url_for

from . import bias
from .past_perf_indices import JRA_PLACES

MAX_KEYS = 5000                 # 採用日・重みとして読む引数の数の上限
SORTS = ("sim", "date")
_GOING_ARG = {"良": "良", "稍": "稍", "稍重": "稍", "重": "重", "不": "不", "不良": "不"}
_SURFACE_ARG = {"芝": "芝", "ダ": "ダ", "ダート": "ダ"}
# (引数, 表示, 下限, 上限)
LIMITS = {"day": ("開催日目", 1, 20), "day_tol": ("開催日目の幅", 0, 10), "cushion": ("クッション値", 0, 30),
          "cushion_tol": ("クッション値の幅", 0, 10), "moist": ("含水率", 0, 100), "moist_tol": ("含水率の幅", 0, 50),
          "temp_lo": ("気温の最低", -40, 60), "temp_hi": ("気温の最高", -40, 60), "wind_lo": ("風速の最低", 0, 60),
          "wind_hi": ("風速の最高", 0, 60), "min_n": ("最低母数（対象頭数）", 0, 100000),
          "min_e": ("最低母数（期待好走数）", 0, 10000), "top_n": ("掛け合わせの表示件数", 1, 50)}


ARG_NAMES = frozenset({"place", "sd", "going", "fence", "precip", "wind_dir", "band", "tier", "shinba", "sort", "mode", "picked",
                       "d", "hit"} | set(LIMITS))


def kept_pairs(args) -> list[tuple[str, str]]:
    """今の引数のうち、この画面のものだけ（リンクに引き継ぐ。url_for の予約引数 _anchor・_scheme などを通さない）。"""
    out: list[tuple[str, str]] = []
    for k in args.keys():
        if k in ARG_NAMES or re.fullmatch(r"w_\d{8}", k):
            out += [(k, str(v)[:40]) for v in args.getlist(k)[:MAX_KEYS]]
        if len(out) >= MAX_KEYS * 3:
            break
    return out


def _text(v) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", "" if v is None else str(v)))


def read_number(args, name: str, warnings: list[str], integer: bool = False):
    """引数の数（全角・カンマ区切りも受ける）。空は None。読めない値は無視して警告。範囲の外は端に寄せて警告。"""
    label, lo, hi = LIMITS[name]
    raw = args.get(name, "")
    t = _text(raw).replace(",", "").replace("−", "-").replace("ー", "-")
    if t == "":
        return None
    try:
        v = float(t)
    except ValueError:
        v = math.nan
    if not math.isfinite(v):
        warnings.append(f"{label} を数として読めません（無視しました）: {str(raw)[:20]}")
        return None
    if integer:
        v = float(round(v))
    if v < lo or v > hi:
        warnings.append(f"{label} は {lo}〜{hi} の範囲です（{bias.fmt_g(min(max(v, lo), hi))} として扱いました）")
        v = float(min(max(v, lo), hi))
    return int(v) if integer else v


def parse_query(args) -> tuple[bias.Query, list[str]]:
    """GET の引数 → (検索条件, 警告)。読めない値は無視する。"""
    w: list[str] = []
    place = _text(args.get("place"))
    if place and place not in JRA_PLACES:
        w.append("場所は JRA の10場から選んでください")
        place = ""
    surface = _SURFACE_ARG.get(_text(args.get("sd")), "")
    goings = {_GOING_ARG.get(_text(v)) for v in args.getlist("going")[:20]}
    fences = {_text(v).upper() for v in args.getlist("fence")[:20]}
    precip = set()
    for v in args.getlist("precip")[:20]:
        t = _text(v)
        if re.fullmatch(r"\d", t) and int(t) < len(bias.PRECIP_BINS):
            precip.add(int(t))
    dirs = {_text(v) for v in args.getlist("wind_dir")[:20]}
    band, tier = _text(args.get("band")), _text(args.get("tier"))
    hit = _text(args.get("hit"))
    if hit and hit not in bias.HIT_MODES:
        w.append("好走の定義は「バイアス好走」か「3着以内」です（バイアス好走として扱いました）")
    num = {k: read_number(args, k, w, integer=k in ("day", "day_tol", "top_n")) for k in LIMITS}
    q = bias.Query(
        place=place, surface=surface, goings=tuple(g for g in bias.GOINGS if g in goings),
        fences=tuple(f for f in bias.FENCES if f in fences), day=num["day"],
        day_tol=bias.DAY_TOL if num["day_tol"] is None else num["day_tol"], cushion=num["cushion"],
        cushion_tol=bias.CUSHION_TOL if num["cushion_tol"] is None else num["cushion_tol"], moist=num["moist"],
        moist_tol=num["moist_tol"], precip=tuple(sorted(precip)), temp_lo=num["temp_lo"], temp_hi=num["temp_hi"],
        wind_lo=num["wind_lo"], wind_hi=num["wind_hi"], wind_dirs=tuple(d for d in bias.WIND_DIRS if d in dirs),
        band=band if band in bias.BANDS else "", tier=tier if tier in bias.TIERS else "",
        shinba="1" in args.getlist("shinba")[:5], min_n=bias.MIN_N if num["min_n"] is None else num["min_n"],
        min_e=bias.MIN_E if num["min_e"] is None else num["min_e"], top_n=bias.TOP_N if num["top_n"] is None else num["top_n"],
        hit_mode=hit if hit in bias.HIT_MODES else "bias")
    return q, w


def parse_state(args) -> tuple[set[str] | None, dict[str, float], str, str]:
    """採用日・重み・集計対象・並び。採用日は picked=1 のときだけ引数から（無ければ None = 既定）。"""
    picked = None
    if args.get("picked") == "1":
        picked = {d for d in args.getlist("d")[:MAX_KEYS] if re.fullmatch(r"\d{8}", d)}
    weights: dict[str, float] = {}
    for i, key in enumerate(args.keys()):
        if i >= MAX_KEYS * 2:
            break
        if re.fullmatch(r"w_\d{8}", key):
            try:
                v = float(_text(args.get(key)))
            except ValueError:
                continue
            if v in bias.WEIGHTS:
                weights[key[2:]] = v
    mode = args.get("mode") if args.get("mode") in bias.MODES else "match"
    sort = args.get("sort") if args.get("sort") in SORTS else "sim"
    return picked, weights, mode, sort


def query_pairs(q: bias.Query, sort: str = "sim") -> list[tuple[str, str]]:
    """検索条件を引数の (名前, 値) に戻す（再集計のフォームの hidden・Markdown のリンク用）。"""
    g = bias.fmt_g
    out = [("hit", q.mode_hit), ("place", q.place), ("sd", q.surface)]
    out += [("going", v) for v in q.goings] + [("fence", v) for v in q.fences]
    for name, v in (("day", q.day), ("day_tol", q.day_tol), ("cushion", q.cushion), ("cushion_tol", q.cushion_tol),
                    ("moist", q.moist), ("moist_tol", q.moist_tol), ("temp_lo", q.temp_lo), ("temp_hi", q.temp_hi),
                    ("wind_lo", q.wind_lo), ("wind_hi", q.wind_hi), ("min_n", q.min_n), ("min_e", q.min_e), ("top_n", q.top_n)):
        if v is not None:
            out.append((name, g(v)))
    out += [("precip", str(i)) for i in q.precip] + [("wind_dir", v) for v in q.wind_dirs]
    out += [("band", q.band), ("tier", q.tier)] + ([("shinba", "1")] if q.shinba else []) + [("sort", sort)]
    return [(k, v) for k, v in out if v != ""]


def state_pairs(an: bias.Analysis) -> list[tuple[str, str]]:
    """今の採用日・重み・集計対象を引数の (名前, 値) に。"""
    out = [("picked", "1"), ("mode", an.mode)]
    out += [("d", d.date) for d in an.res.days if d.checked]
    out += [(f"w_{d.date}", bias.fmt_g(d.weight) if d.weight != 1 else "1.0") for d in an.res.days]
    return out


def _url(endpoint: str, pairs: list[tuple[str, str]]) -> str:
    args: dict[str, list[str]] = {}
    for k, v in pairs:
        args.setdefault(k, []).append(v)
    return url_for(endpoint, **args)


def run(data: bias.Prepared, q: bias.Query, picked, weights, mode: str, sort: str) -> bias.Analysis:
    return bias.analyze(data, q, picked=picked, weights=weights, mode=mode, sort=sort)


def vclass(v: str) -> str:
    return {"有利": "v-good", "前有利": "v-good", "不利": "v-bad", "差し有利": "v-bad", "母数不足": "v-none",
            "データなし": "v-none"}.get(v, "")


def pclass(v: str) -> str:
    """対立軸バランスの判定の色（◯◯寄り = 強調・母数不足 = 薄く）。"""
    return "v-lean" if v.endswith("寄り") else vclass(v)


def sclass(level: str) -> str:
    """逃げ残りの判定（bias.nige_signal の level）の色。"""
    return {"strong": "v-good v-strong", "signal": "v-good", "short": "v-none"}.get(level, "")


STYLE = """
<style>
.v-good{color:#047857;font-weight:700} .v-bad{color:#b91c1c;font-weight:700} .v-none{color:#94a3b8}
.v-strong{background:#d1fae5;padding:0 4px} .v-lean{color:#1d4ed8;font-weight:700}
.zval{font-size:.82em;color:#64748b;margin-left:4px} .bias-group{margin:2px 0 6px}
table.pair tr.pair-first td{border-top:2px solid #cbd5e1}
tr.relaxed td{color:#6b7280;background:#f3f4f6}
.bias-in{width:5.5em} .bias-sec{margin-top:10px}
.bias-two{display:grid;grid-template-columns:repeat(auto-fit,minmax(420px,1fr));gap:14px}
.bias-guide{margin-top:10px} .bias-guide summary{cursor:pointer;font-weight:700} .bias-guide li{margin:3px 0}
</style>
"""

WAIT_BODY = STYLE + """
<meta http-equiv="refresh" content="2">
<div class="card"><h1>馬場バイアス調査：準備中（自動で再読込）</h1>
<div>過去レース・レース印・外部指数を読んで表を作っています。最初の1回は数分かかることがあります（2回目からは
<code>master_csv/__bias_cache__.csv.gz</code> を読むだけです）。このページは2秒ごとに再読込します。</div></div>
"""

EMPTY_BODY = STYLE + """
<div class="card"><h1>馬場バイアス調査</h1>
<div class="warn">{{ message }}</div>
{% if hint %}<div class="muted" style="margin-top:6px">{{ hint }}</div>{% endif %}
<div style="margin-top:8px"><a href="{{ refresh_url }}">データを読み直す</a></div></div>
"""

BODY = STYLE + """
{% macro oe_head(first, extra='') %}<thead><tr><th>{{ first }}</th><th class="num">対象頭数</th><th class="num">{{ hit_word }}</th><th class="num">期待値</th><th class="num">普段の率</th><th class="num">今回率</th><th class="num">O/E</th><th>判定</th>{% if extra %}<th>{{ extra }}</th>{% endif %}</tr></thead>{% endmacro %}
{% macro oe_cells(r) %}<td class="num">{{ r.n }}</td><td class="num">{{ fmt(r.o) }}</td><td class="num">{{ fmt(r.e, 2) }}</td><td class="num muted">{{ pct(r.base_rate) }}</td><td class="num">{{ pct(r.actual_rate) }}</td><td class="num">{{ fmt(r.oe, 2) }}</td><td class="{{ vclass(r.verdict) }}">{{ r.verdict }}</td>{% endmacro %}
{% macro ind_head(first, extra='') %}<thead><tr><th>{{ first }}</th><th class="num">対象頭数</th><th class="num">{{ hit_word }}</th><th class="num">期待値</th><th class="num">普段の率</th><th class="num">今回率</th><th class="num">O/E</th><th class="num">相対O/E</th><th>判定</th>{% if extra %}<th>{{ extra }}</th>{% endif %}</tr></thead>{% endmacro %}
{% macro ind_cells(r) %}<td class="num">{{ r.n }}</td><td class="num">{{ fmt(r.o) }}</td><td class="num">{{ fmt(r.e, 2) }}</td><td class="num muted">{{ pct(r.base_rate) }}</td><td class="num">{{ pct(r.actual_rate) }}</td><td class="num">{{ fmt(r.oe, 2) }}</td><td class="num rel">{% if r.rel_oe is not none %}{{ fmt(r.rel_oe, 2) }}{% if r.z is not none %}<span class="zval">{{ z_text(r.z) }}</span>{% endif %}{% elif r.main %}—{% endif %}</td><td class="{{ vclass(r.verdict) }}">{{ r.verdict }}</td>{% endmacro %}
{% macro pair_cells(r) %}<td>{{ r.label }}</td><td class="num">{{ r.n }}</td><td class="num">{{ fmt(r.o) }}</td><td class="num">{{ fmt(r.e, 2) }}</td><td class="num muted">{{ pct(r.base_rate) }}</td><td class="num">{{ pct(r.actual_rate) }}</td><td class="num">{{ fmt(r.oe, 2) }}</td>{% endmacro %}
<div class="card"><h1>データ</h1>
<div class="muted">基本CSV {{ info.bases|join('・') }}：{{ info.rows }} 頭・{{ info.races }} レース（{{ info.dates[0] }}〜{{ info.dates[1] }}。取消・除外・障害を除く。人気の分かる馬 {{ info.get('pop', 0) }} 頭）
／クッション値 {{ info.marks.cushion }}R・含水率 {{ info.marks.moist }}R・風速 {{ info.weather.wind }}R・気温 {{ info.weather.temp }}R・降水量 {{ info.weather.precip }}R</div>
<div class="muted">外部指数（順位のあるレース数）: {% for i in indicators %}{{ i }} {% if i in info.indicators %}{{ info.indicators[i] }}R{% else %}<span class="v-none">データなし</span>{% endif %}{{ '／' if not loop.last else '' }}{% endfor %}</div>
<div class="muted">騎手マトリクス: {% if info.matrix.placed %}{{ info.matrix.path }}（照合できた馬 {{ info.matrix.matched }} 頭）{% else %}<span class="warn">{{ info.matrix.note or '騎手マトリクス未配置' }}</span>{% endif %}
{% if info.matrix.placed and info.matrix.note %}<span class="warn">{{ info.matrix.note }}</span>{% endif %}</div>
{% if info.missing %}<div class="muted">未配置（無くても動きます。その条件・その軸が「データなし」になります）: <span class="warn">{{ info.missing|join('／') }}</span></div>{% endif %}
{% for n in info.notes %}<div class="warn">{{ n }}</div>{% endfor %}
{% if store_error %}<div class="warn">データの読み直しに失敗しました（前の表で表示しています）: {{ store_error }}</div>{% endif %}
{% if store_busy %}<div class="warn">元のファイルを確認・読み直し中です（終わるまで前の表で表示しています。少し待ってから再読込してください）</div>{% endif %}
<div style="margin-top:6px"><a href="{{ refresh_url }}">データを読み直す</a><span class="muted">（元のファイルの確認は {{ check_interval }} 秒に1回。置き換えた直後はこのリンクで読み直せます）</span></div></div>

<div class="card"><h1>検索条件（今日の馬場に似た過去の開催日を探す）</h1>
<form method="get" action="{{ url_for('bias.index') }}">
<div class="bias-sec" style="margin-top:0"><label>好走の定義</label><br><select name="hit" style="width:auto">
{% for h in hit_modes %}<option value="{{ h }}" {{ 'selected' if h == q.mode_hit else '' }}>{{ hit_descriptions[h] }}</option>{% endfor %}</select>
{% if q.mode_hit == 'bias' and not info.get('pop', 0) %}<span class="warn">基本CSVに人気の分かる馬がいないので、バイアス好走では集計できません（「3着以内」を選んでください）</span>{% endif %}</div>
<div class="grid">
  <div><label>場所（必須）</label><select name="place"><option value="">（選ぶ）</option>{% for p in places %}<option value="{{ p }}" {{ 'selected' if p == q.place else '' }}>{{ p }}</option>{% endfor %}</select></div>
  <div><label>芝・ダ（必須）</label><select name="sd"><option value="">（選ぶ）</option>{% for s in surfaces %}<option value="{{ s }}" {{ 'selected' if s == q.surface else '' }}>{{ s }}</option>{% endfor %}</select></div>
  <div><label>距離帯（集計の範囲）</label><select name="band"><option value="">全体</option>{% for b in bands %}<option value="{{ b }}" {{ 'selected' if b == q.band else '' }}>{{ b }}</option>{% endfor %}</select></div>
  <div><label>クラス層（集計の範囲）</label><select name="tier"><option value="">全体</option>{% for t in tiers %}<option value="{{ t }}" {{ 'selected' if t == q.tier else '' }}>{{ t }}{{ '（未勝利・1勝）' if t == '下級' else '（2勝以上）' }}</option>{% endfor %}</select></div>
</div>
<div class="bias-sec"><label>馬場状態（必須・複数可）</label><div class="cbs">
  {% for g in goings %}<label class="cb"><input type="checkbox" name="going" value="{{ g }}" {{ 'checked' if g in q.goings else '' }}>{{ going_labels[g] }}</label>{% endfor %}
  <label class="cb"><input type="checkbox" name="shinba" value="1" {{ 'checked' if q.shinba else '' }}>新馬戦を含める（「全体」にだけ入る）</label></div></div>
<div class="bias-sec"><label>仮柵（芝だけ・複数可）</label><div class="cbs">
  {% for f in fences %}<label class="cb"><input type="checkbox" name="fence" value="{{ f }}" {{ 'checked' if f in q.fences else '' }}>{{ f }}</label>{% endfor %}
  {% if not has_fence %}<span class="muted">基本CSVに コース区分（仮柵）の列が無いので、仮柵の条件は使えません</span>{% endif %}</div></div>
<div class="grid bias-sec">
  <div><label>開催◯日目 ／ 前後幅（既定 ±{{ defaults.day_tol }}）</label><br><input class="bias-in" name="day" value="{{ g(q.day) }}" inputmode="numeric" placeholder="例 4"> ± <input class="bias-in" name="day_tol" value="{{ g(q.day_tol) }}" inputmode="numeric"></div>
  <div><label>クッション値 ／ 許容幅（芝だけ。既定 ±{{ defaults.cushion_tol }}）</label><br><input class="bias-in" name="cushion" value="{{ g(q.cushion) }}" inputmode="decimal" placeholder="例 9.5"> ± <input class="bias-in" name="cushion_tol" value="{{ g(q.cushion_tol) }}" inputmode="decimal"></div>
  <div><label>ゴール前含水率 ／ 許容幅（既定 芝 ±{{ defaults.moist_turf }}／ダ ±{{ defaults.moist_dirt }}）</label><br><input class="bias-in" name="moist" value="{{ g(q.moist) }}" inputmode="decimal" placeholder="例 12.0"> ± <input class="bias-in" name="moist_tol" value="{{ g(q.moist_tol) }}" inputmode="decimal" placeholder="既定"></div>
  <div><label>気温 最低 〜 最高（℃。上下 ±{{ defaults.temp }} を含める）</label><br><input class="bias-in" name="temp_lo" value="{{ g(q.temp_lo) }}" inputmode="decimal"> 〜 <input class="bias-in" name="temp_hi" value="{{ g(q.temp_hi) }}" inputmode="decimal"></div>
  <div><label>風速 最低 〜 最高（m/s。上下 ±{{ defaults.wind }}。最高 {{ defaults.calm }} 以下なら {{ defaults.calm }} 以下の全部）</label><br><input class="bias-in" name="wind_lo" value="{{ g(q.wind_lo) }}" inputmode="decimal"> 〜 <input class="bias-in" name="wind_hi" value="{{ g(q.wind_hi) }}" inputmode="decimal"></div>
</div>
<div class="bias-sec"><label>24H降水量（mm・複数可）</label><div class="cbs">
  {% for b in precip_bins %}<label class="cb"><input type="checkbox" name="precip" value="{{ loop.index0 }}" {{ 'checked' if loop.index0 in q.precip else '' }}>{{ b }}</label>{% endfor %}</div></div>
<div class="bias-sec"><label>風向き（複数可。風速の最高が {{ defaults.calm }} 以下のときは見ない）</label><div class="cbs">
  {% for d in wind_dirs %}<label class="cb"><input type="checkbox" name="wind_dir" value="{{ d }}" {{ 'checked' if d in q.wind_dirs else '' }}>{{ d }}</label>{% endfor %}</div></div>
<div class="grid bias-sec">
  <div><label>最低母数: 対象頭数</label><br><input class="bias-in" name="min_n" value="{{ g(q.min_n) }}" inputmode="numeric"></div>
  <div><label>最低母数: 期待好走数</label><br><input class="bias-in" name="min_e" value="{{ g(q.min_e) }}" inputmode="decimal"></div>
  <div><label>掛け合わせ（2軸）の上位・下位の件数</label><br><input class="bias-in" name="top_n" value="{{ g(q.top_n) }}" inputmode="numeric"></div>
</div>
<input type="hidden" name="sort" value="{{ sort }}">
{% for w in warnings %}<div class="warn" style="margin-top:6px">{{ w }}</div>{% endfor %}
{% if submitted and not q.ready %}<div class="warn" style="margin-top:6px">場所・芝ダ・馬場状態（1つ以上）を選んでください</div>{% endif %}
<div style="margin-top:12px"><button type="submit">検索</button>
<span class="muted">一致はレース単位。指定した条件の値がそのレースに無ければ不一致。距離帯・クラス層・新馬は集計の範囲、それ以外が「似ているか」の条件です</span></div>
</form>
<details class="bias-guide"><summary>数値の見方・使い方の目安</summary>
<ul>
<li><b>O/E（好走数 ÷ 期待値）</b>: <code>1.00</code> がその条件の普段どおり。<b>{{ oe_high }} 以上 = 有利</b>（普段以上に好走。高いほど強い）、<b>{{ oe_low }} 以下 = 不利</b>（普段より不振。低いほど消し寄り）。</li>
<li><b>期待値・普段の率</b>: 過去全期間（同じ芝ダ・頭数帯。枠・4角は同じ場所）で、その条件の馬が普段どれくらい好走するかの実績から出します（重み × 各馬の普段の好走率 の合計 = 期待値。普段の率 = 期待値 ÷ 重みの合計）。
ランダムの基準（3/頭数）ではないので、もともと好走しやすい強い指数どうしでも、馬場との相性の差だけが出ます。「普段 38.4% → 今回 49.5%」なら、普段より好走している条件です。
頭数帯は 〜10頭・11〜14頭・15頭〜。全期間でも {{ base_min }} 頭に満たない条件は、広い条件（芝ダだけ など）の実績で代わりにします。掛け合わせで {{ base_min }} 頭に満たない組は、各軸の普段の率を掛け合わせた近似です。</li>
<li><b>4角の前・中・後</b>: 頭数別の1/3。18頭は前 1〜6番手・後 13〜18番手、15〜17頭は前5頭・後5頭、11〜14頭は前4頭・後4頭、6〜10頭は前3頭・後3頭（6頭は中なし）、その間が中。
5頭以下のレース・4角の分からない馬は対象外です。7割ルール・掛け合わせの脚質（前/中/後）・下の後方の扱いも同じ定義です。</li>
<li><b>好走の定義「バイアス好走」（既定）</b>: 1番人気は2着内、2番人気は3着内、3〜4番人気は人気以内の着順、5番人気以下は5着内。
ただし3番人気以下で4角「後」から3〜5着に入った馬は、そのレースが<b>差しバイアス成立</b>（4角「後」の馬が1〜5着に2頭以上 かつ 1〜2着に1頭以上。差しのワンツーも成立）のときだけ好走に数えます
（「後」から3〜5着が1頭だけ・2頭いても1〜2着に「後」の馬がいないレースは、着狙いの紛れとして数えません）。1〜2着・1〜2番人気・4角の分からない馬・5頭以下のレースは除きません。
人気の分からない馬は対象外です。「3着以内」は人気を問わず3着以内（従来の定義）。7割ルールも選んだ定義の好走馬で数えます。
「差しバイアス発生レース」は、集計したレースのうち4角の位置が決まるレース（対象）と、そのうち差しバイアス成立のレースの数です（好走の定義に依りません）。</li>
<li><b>逃げ残りチェック</b>: 逃げ（脚質が逃げ）と 先行（逃げ除く前）（4角「前」で脚質が逃げでない馬）の O/E を比べます。逃げが有利（{{ oe_high }} 以上）で先行が平常以下なら「逃げ残り馬場傾向（逃げだけ残る）」、先行が不利（{{ oe_low }} 以下）なら強シグナル。
クラス層別（下級／上級）とペース別（レース印３ の S系・M・H系。無ければ race_marks/ の pace*.csv）の内訳を別々に出すので、「Sペースだから残っただけか、M〜Hペースでも残る本物の逃げ残り馬場か」を見分けられます。普段の率もそれぞれの内訳の条件（芝ダ × クラス層・芝ダ × ペース）の実績です。</li>
<li><b>StridePlus・安井式の主要5指数（相対O/E と z）</b>: 指数の1〜3位どうしは同じ馬が重なるので、強い馬が順当に走った開催では5項目の O/E がそろって上がります。
そこで、最低母数を満たす主要指数の O/E の平均を<b>全体倍率</b>とし（{{ group_min }} 項目以上あるとき）、各項目は <b>相対O/E = O/E ÷ 全体倍率</b> で見ます。
全体倍率が {{ oe_high }} 以上なら「上位勢が好走しやすい開催」、{{ oe_low }} 以下なら「波乱寄り・上位勢が不振」。
<b>z</b> は、全体倍率で底上げした普段の率から見て、その項目の好走数が偶然のブレ（標準偏差）の何個ぶん離れているか（重みつき）。
<b>相対O/E が {{ oe_high }} 以上 かつ z が {{ g(z_min) }} 以上 = 有利</b>、<b>{{ oe_low }} 以下 かつ z が −{{ g(z_min) }} 以下 = 不利</b>、それ以外は平常です
（全体が底上げされただけの項目・件数が少なくて差が偶然の範囲の項目は平常のまま）。最低母数を満たす主要指数が {{ group_min }} 項目に満たないときと、参考指数は、素の O/E で判定します。</li>
<li><b>対立軸バランス</b>: 逆向きの能力の組（先行 vs 瞬発 など）を、「1〜3位 かつ 相手の指数より順位が上」の馬どうしで比べます。1頭はどちらか片方にしか入らない（同順位はどちらにも入れない）ので、
両方の指数が上位の馬で両側が同時に上がることがありません。<b>A優位の O/E ÷ B優位の O/E</b> が {{ oe_high }} 以上なら「A寄り」、{{ pair_low }} 以下なら「B寄り」、その間は「拮抗」。普段の率は、それぞれの側の馬の全期間の実績です。</li>
<li><b>最低母数（対象頭数／期待好走数）</b>: サンプルが少ないことによる偶然のブレを防ぐ足切り。高くするほど信頼度が上がり、表示される組は減ります。
該当レースが少ない（数R程度）と掛け合わせや血統は足切りで少なくなるので、距離帯を「全体」にするか条件を緩めて 15〜30R 以上集めるのが目安です。</li>
<li><b>掛け合わせ（2軸）の上位・下位の件数</b>: 最低母数を満たした組が多いとき、O/E の上位 N 件・下位 N 件だけを抜き出す表示の上限です（集計そのものには影響しません）。</li>
</ul></details>
</div>

{% if an %}
{% for n in an.res.notes %}<div class="card warn">{{ n }}</div>{% endfor %}
<div class="card"><h1>該当した過去開催日一覧（完全一致 {{ an.res.exact_days|length }} 日{% if an.res.relax_tried %}・条件緩和候補 {{ an.res.relaxed_days|length }} 日{% endif %}）</h1>
{% if an.res.relax_tried %}<div class="muted">完全一致の開催日が {{ relax_max }} 日以下なので、任意の数値条件を1段階ゆるめた候補（グレーの行。既定は未チェック）も出しています:
開催日目の幅 +1・クッション値の幅 +0.5・含水率の幅 芝 +1.5／ダ +2.0（既定ならどちらも ±4.0）・気温の上下 +1.0・風速の上下 +0.5・降水量は隣の区分も</div>{% endif %}
{% if an.res.days %}
<form method="get" action="{{ url_for('bias.index') }}">
{% for k, v in hidden %}<input type="hidden" name="{{ k }}" value="{{ v }}">{% endfor %}
<input type="hidden" name="picked" value="1">
<div class="scroll"><table><thead><tr><th>採用</th><th>重み</th><th>日付</th><th>開催</th><th class="num">日目</th><th>仮柵</th><th>馬場</th><th class="num">該当R/全R</th><th class="num">クッション値</th><th class="num">含水率</th><th class="num">降水量</th><th>気温</th><th>風速</th><th>主風向</th><th class="num">類似度</th><th>条件緩和のズレ</th></tr></thead><tbody>
{% for d in an.res.days %}<tr{% if d.relaxed %} class="relaxed"{% endif %}>
<td><input type="checkbox" name="d" value="{{ d.date }}" {{ 'checked' if d.checked else '' }}></td>
<td><select name="w_{{ d.date }}" style="width:auto"><option value="1.0" {{ 'selected' if d.weight == 1.0 else '' }}>1.0（前日/重視）</option><option value="0.5" {{ 'selected' if d.weight == 0.5 else '' }}>0.5（似た日）</option></select></td>
<td>{{ d.date_text }}</td><td>{{ d.kaisai }}</td><td class="num">{{ d.day if d.day is not none else '' }}</td><td>{{ d.fence }}</td><td>{{ d.going }}</td>
<td class="num">{{ d.n_match }}/{{ d.n_all }}</td><td class="num">{{ fmt(d.cushion) }}</td><td class="num">{{ fmt(d.moist) }}</td><td class="num">{{ fmt(d.precip) }}</td>
<td>{{ rng(d.temp_lo, d.temp_hi) }}</td><td>{{ rng(d.wind_lo, d.wind_hi) }}</td><td>{{ d.wind_dir }}</td><td class="num">{{ fmt(d.sim) }}</td>
<td>{% if d.relaxed %}条件緩和候補{% if d.gaps %}: {{ d.gaps|join('、') }}{% endif %}{% endif %}</td></tr>{% endfor %}
</tbody></table></div>
<div class="bias-sec"><label>集計対象</label><div class="cbs">
<label class="cb"><input type="radio" name="mode" value="match" {{ 'checked' if an.mode == 'match' else '' }}>条件一致レースのみ集計</label>
<label class="cb"><input type="radio" name="mode" value="all" {{ 'checked' if an.mode == 'all' else '' }}>採用日の全レース集計</label>
<label class="cb">一覧の並び <select name="sort" style="width:auto"><option value="sim" {{ 'selected' if sort == 'sim' else '' }}>類似度の高い順</option><option value="date" {{ 'selected' if sort == 'date' else '' }}>日付の新しい順</option></select></label></div></div>
<div style="margin-top:10px"><button type="submit">再集計</button>
<span class="muted">類似度 = 100 × 該当R数/全R数 − Σ（指定した数値条件ごとに）5 × min(1, |その日の該当レースの平均 − 指定の中央| / 許容幅)。全R = その日・その場所・その芝ダの、集計の範囲に入るレース</span></div>
</form>
{% else %}<div class="warn">条件に合う開催日がありません。条件をゆるめてください。</div>{% endif %}
</div>

{% if an.result %}{% set r = an.result %}
<div class="card"><h1>集計結果（{{ r.n_days }} 日・{{ r.n_races }} R・{{ r.n_horses }} 頭／{{ '採用日の全レース' if an.mode == 'all' else '条件一致レースのみ' }}）</h1>
<div><button type="button" id="mdcopy">Markdownをコピー</button> <a href="{{ md_url }}">.md ダウンロード</a>
<span class="muted">好走の定義: {{ hit_descriptions[r.hit_mode] }}。O = Σ(重み × 好走)、E = Σ(重み × 普段の好走率)、O/E = O ÷ E（1.00 = 普段どおり）。{{ oe_high }} 以上 = 有利・{{ oe_low }} 以下 = 不利。対象頭数 {{ g(q.min_n) }} 未満・期待好走数（重みなし）{{ g(q.min_e) }} 未満は 母数不足</span></div>
{% if r.hit_mode == 'bias' %}<div class="muted">バイアス好走の対象（人気の分かる馬）: {{ r.n_subject }} 頭{% if r.n_subject == 0 %} <span class="warn">— 人気の分かる馬がいないので集計できません。好走の定義を「3着以内」にしてください</span>{% endif %}</div>{% endif %}
<textarea id="mdtext" class="ids" readonly style="margin-top:8px">{{ md }}</textarea>
<script>
document.getElementById('mdcopy').addEventListener('click', function () {
  var t = document.getElementById('mdtext'), b = this;
  function done() { b.textContent = 'コピーしました'; }
  if (navigator.clipboard && navigator.clipboard.writeText) { navigator.clipboard.writeText(t.value).then(done, function () { t.select(); }); }
  else { t.select(); try { document.execCommand('copy'); done(); } catch (e) {} }
});
</script></div>

<div class="card"><h1>1. 脚質・枠（好走の定義: {{ hit_labels[r.hit_mode] }}）</h1>
<div class="muted">4角の位置 = 頭数別の1/3（前 = 先頭 k 頭・後 = 最後の k 頭・中 = その間。k = 18頭 6・15〜17頭 5・11〜14頭 4・6〜10頭 3。5頭以下・4角不明は対象外）。
7割ルール = {{ hit_word }}の馬（4角の分かる馬・重みつき）のうち「前」の割合が 70% 以上なら前有利・30% 以下なら差し有利・その間はフラット</div>
<table style="margin-top:6px"><thead><tr><th>7割ルール（{{ hit_labels[r.hit_mode] }}）</th><th>判定</th><th class="num">前の割合</th><th class="num">{{ hit_word }}（4角あり）</th><th class="num">うち前</th></tr></thead><tbody>
{% for x in r.rule7 %}<tr><td>{{ x.label }}</td><td class="{{ vclass(x.verdict) }}">{{ x.verdict }}</td><td class="num">{% if x.ratio is not none %}{{ fmt(x.ratio * 100) }}%{% endif %}</td><td class="num">{{ x.n }}</td><td class="num">{{ x.n_front }}</td></tr>{% endfor %}</tbody></table>
<div class="bias-two">
<div><h2>4角位置帯（データあり {{ r.pos.cover[0] }} R / 全 {{ r.pos.cover[1] }} R）</h2>
<table>{{ oe_head('4角') }}<tbody>{% for x in r.pos.rows %}<tr><td>{{ x.label }}</td>{{ oe_cells(x) }}</tr>{% endfor %}</tbody></table>
<div class="muted">{{ sashi_text(r.sashi) }}（差しバイアス成立 = 4角「後」の馬が1〜5着に2頭以上 かつ 1〜2着に1頭以上）</div></div>
<div><h2>枠（12頭立て以上 {{ r.waku.cover[0] }} R / 全 {{ r.waku.cover[1] }} R）</h2>
<table>{{ oe_head('枠') }}<tbody>{% for x in r.waku.rows %}<tr><td>{{ x.label }}</td>{{ oe_cells(x) }}</tr>{% endfor %}</tbody></table></div>
</div>
{% set c = r.nige %}
<h2 style="margin-top:12px">逃げ vs 先行（逃げ除く前）チェック（全体・クラス別・ペース別）</h2>
{% if not c.has_style %}<div class="v-none">データなし（基本CSVに 脚質 の列が無い・脚質の分かる馬がいない）</div>
{% else %}
<div>判定（全体）: <span class="{{ sclass(c.all.signal.level) }}">{{ c.all.signal.text }}</span></div>
<div class="muted">逃げ = 脚質が逃げの馬・先行（逃げ除く前）= 4角「前」で脚質が逃げでない馬。逃げが有利（O/E {{ oe_high }} 以上）で先行（逃げ除く前）が平常以下ならシグナル、先行が不利（{{ oe_low }} 以下）なら強シグナル。
脚質あり {{ c.cover[0] }} R・ペースあり {{ c.pace_cover[0] }} R / 全 {{ c.cover[1] }} R</div>
<div class="bias-two">
{% for title, first, groups, named in (('全体', '区分', [c.all], False), ('クラス層別（下級 = 未勝利・1勝／上級 = 2勝以上）', 'クラス層：区分', c.tier, True), ('ペース別（レース印３: S系 = SSS・SS・S／M／H系 = H・HH・HHH）', 'ペース：区分', c.pace, True)) %}
<div><h2>{{ title }}</h2>
<table class="nige">{{ oe_head(first, '逃げ残りの判定') }}<tbody>
{% for g in groups %}{% for x in g.rows %}<tr><td>{{ g.label ~ '：' if named else '' }}{{ x.label }}</td>{{ oe_cells(x) }}<td class="{{ sclass(g.signal.level) if loop.first else '' }}">{{ g.signal.text if loop.first else '' }}</td></tr>{% endfor %}{% endfor %}
</tbody></table></div>
{% endfor %}</div>{% endif %}
</div>

{% for title, key in (('2. StridePlus（各指数の順位1〜3位の馬）', 'stride'), ('3. 安井式（各指数の順位1〜3位の馬）', 'yasui')) %}
{% set meta = r[key ~ '_meta'] %}
<div class="card"><h1>{{ title }}</h1>
<div class="bias-group">{{ group_text(meta) }}
<span class="muted">主要5指数の判定 = 相対O/E（O/E ÷ 全体倍率）が {{ oe_high }} 以上 かつ z が {{ g(z_min) }} 以上で 有利、{{ oe_low }} 以下 かつ z が −{{ g(z_min) }} 以下で 不利。参考指数は素の O/E</span></div>
<table class="ind">{{ ind_head('指数', 'データ') }}<tbody>
{% for x in r[key] %}<tr><td>{{ x.label }}{% if not x.main %}<span class="tag">参考</span>{% endif %}</td>
{% if x.nodata %}<td colspan="8" class="v-none">データなし</td>{% else %}{{ ind_cells(x) }}{% endif %}
<td class="muted">データあり {{ x.cover[0] }} R / 全 {{ x.cover[1] }} R</td></tr>{% endfor %}</tbody></table>
<h2 style="margin-top:12px">{{ pair_title }}</h2>
<div class="muted">2つの指数の順位が両方ある馬を、「A優位 = A が1〜3位 かつ A の順位が B より上」「B優位 = その逆」に分けます（同順位はどちらにも入れないので、1頭が両側に入ることはありません）。
対立判定 = A優位の O/E ÷ B優位の O/E が {{ oe_high }} 以上なら A寄り・{{ pair_low }} 以下なら B寄り・その間は 拮抗</div>
<table class="pair"><thead><tr><th>対立軸</th><th>側</th><th class="num">対象頭数</th><th class="num">{{ hit_word }}</th><th class="num">期待値</th><th class="num">普段の率</th><th class="num">今回率</th><th class="num">O/E</th><th>対立判定</th><th>データレース数</th></tr></thead><tbody>
{% for p in meta.pairs %}{% for x in (p.a, p.b) %}<tr{% if loop.first %} class="pair-first"{% endif %}><td>{{ p.label if loop.first else '' }}</td>{{ pair_cells(x) }}<td class="{{ pclass(p.verdict) if loop.first else '' }}">{{ pair_verdict_text(p) if loop.first else '' }}</td><td class="muted">{% if loop.first %}データあり {{ p.cover[0] }} R / 全 {{ p.cover[1] }} R{% endif %}</td></tr>{% endfor %}{% endfor %}</tbody></table></div>
{% endfor %}

<div class="card"><h1>4. 騎手（象限・縦軸3値）</h1>
{% if r.jockey.note %}<div class="warn">{{ r.jockey.note }}</div>{% endif %}
{% if r.jockey.cover[0] %}<div class="muted">データあり {{ r.jockey.cover[0] }} R / 全 {{ r.jockey.cover[1] }} R</div>
<div class="bias-two">
<div><table>{{ oe_head('象限') }}<tbody>{% for x in r.jockey.quad %}<tr><td>{{ x.label }}</td>{{ oe_cells(x) }}</tr>{% endfor %}</tbody></table></div>
<div><table>{{ oe_head('縦軸3値') }}<tbody>{% for x in r.jockey.vert %}<tr><td>{{ x.label }}</td>{{ oe_cells(x) }}</tr>{% else %}<tr><td colspan="8" class="v-none">データなし</td></tr>{% endfor %}</tbody></table></div>
</div>{% elif not r.jockey.note %}<div class="v-none">データなし（騎手マトリクスと照合できた騎手がいません）</div>{% endif %}</div>

<div class="card"><h1>5. 血統（最低母数を満たす系統・O/E の高い順）</h1>
<div class="bias-two">
{% for title, key in (('父タイプ名', 'sire'), ('母父タイプ名', 'bms')) %}
<div><h2>{{ title }}</h2><div class="scroll"><table>{{ oe_head('系統') }}<tbody>{% for x in r[key] %}<tr><td>{{ x.label }}</td>{{ oe_cells(x) }}</tr>{% else %}<tr><td colspan="8" class="v-none">データなし</td></tr>{% endfor %}</tbody></table></div></div>
{% endfor %}</div></div>

<div class="card"><h1>6. 掛け合わせ</h1>
<div class="muted">枠を使う軸は12頭立て以上・脚質（前/中/後。頭数別の1/3）を使う軸は4角の位置が決まる馬だけ（5頭以下のレースは入りません）。指数は主5項目の順位1〜3位。最低母数を満たす組だけ</div>
{% for title, key in (('2軸', 'cross2'), ('3軸（枠×脚質×指数1〜3位）', 'cross3')) %}{% set c = r[key] %}
<h2>{{ title }}：最低母数を満たす {{ c.n_ok }} 組 / {{ c.n_tried }} 組{% if c.bottom %}（O/E の上位 {{ c.top|length }}・下位 {{ c.bottom|length }}）{% endif %}</h2>
<div class="bias-two">
<div><table>{{ oe_head('組み合わせ（O/E 上位）' if c.bottom else '組み合わせ') }}<tbody>{% for x in c.top %}<tr><td>{{ x.label }}</td>{{ oe_cells(x) }}</tr>{% else %}<tr><td colspan="8" class="v-none">データなし</td></tr>{% endfor %}</tbody></table></div>
{% if c.bottom %}<div><table>{{ oe_head('組み合わせ（O/E 下位）') }}<tbody>{% for x in c.bottom %}<tr><td>{{ x.label }}</td>{{ oe_cells(x) }}</tr>{% endfor %}</tbody></table></div>{% endif %}
</div>{% endfor %}</div>
{% elif an.res.days %}<div class="card warn">採用した開催日がありません。一覧でチェックを入れて「再集計」を押してください。</div>{% endif %}
{% elif not submitted %}<div class="card muted">場所・芝ダ・馬場状態を選んで「検索」を押してください。</div>{% endif %}
"""


def make_blueprint(render) -> Blueprint:
    bp = Blueprint("bias", __name__)

    def rng(lo, hi) -> str:
        if lo is None:
            return ""
        return bias.fmt(lo) if abs(hi - lo) < 0.05 else f"{bias.fmt(lo)}〜{bias.fmt(hi)}"

    def refresh_url() -> str:
        return _url("bias.index", kept_pairs(request.args) + [("refresh", "1")])

    def blank(message: str, hint: str = "", status: int = 200):
        return render("馬場バイアス調査", EMPTY_BODY, message=message, hint=hint, refresh_url=refresh_url()), status

    @bp.route("/bias", methods=["GET"])
    def index():
        if request.args.get("refresh") == "1":           # 読み直しを始めてから、refresh の無い同じ URL へ戻す
            bias.STORE.snapshot(refresh=True)
            return redirect(_url("bias.index", kept_pairs(request.args)), code=302)
        snap = bias.STORE.snapshot()
        if snap.state == "preparing":
            return render("馬場バイアス調査", WAIT_BODY)
        if snap.state == "nobase":
            return blank("基本CSV（csv_files/全場_タイムM.csv）がありません",
                         "TARGET ★6タブの基本CSVを raw_csv/ に置いて統合する（/ingest の「統合する」・replace）か、"
                         "csv_files/全場_タイムM.csv を置いてから「データを読み直す」を押してください。")
        if snap.state != "ready":
            return blank(f"馬場バイアスの表を用意できませんでした: {snap.error}")
        data = snap.data
        q, warnings = parse_query(request.args)
        picked, weights, mode, sort = parse_state(request.args)
        submitted = bool(request.args.get("place") or request.args.get("sd") or request.args.getlist("going"))
        an, md, md_url, hidden = None, "", "", []
        if q.ready:
            try:
                an = run(data, q, picked, weights, mode, sort)
                md = bias.to_markdown(an)
                md_url = _url("bias.markdown", query_pairs(q, sort) + state_pairs(an))
                hidden = [(k, v) for k, v in query_pairs(q, sort) if k != "sort"]
            except Exception as e:                       # 集計の失敗で 500 にしない
                an = None
                warnings.append(f"集計に失敗しました（{type(e).__name__}: {e}）")
        return render("馬場バイアス調査", BODY, info=data.info, indicators=bias.INDICATORS, q=q, an=an, md=md, md_url=md_url,
                      hidden=hidden, warnings=warnings, submitted=submitted, sort=sort, places=JRA_PLACES,
                      surfaces=bias.SURFACES, bands=bias.BANDS, tiers=bias.TIERS, goings=bias.GOINGS,
                      going_labels=bias.GOING_LABELS, fences=bias.FENCES, precip_bins=bias.PRECIP_BINS,
                      wind_dirs=bias.WIND_DIRS, has_fence=data.has_fence, fmt=bias.fmt, g=bias.fmt_g, rng=rng, vclass=vclass,
                      refresh_url=refresh_url(), check_interval=int(bias.CHECK_INTERVAL), store_error=snap.error, store_busy=snap.busy,
                      relax_max=bias.RELAX_MAX_DAYS, oe_high=bias.OE_HIGH, oe_low=bias.OE_LOW, pct=bias.pct,
                      hit_modes=bias.HIT_MODES, hit_labels=bias.HIT_LABELS, hit_descriptions=bias.HIT_DESCRIPTIONS,
                      hit_word=bias.hit_word(an.result["hit_mode"] if an is not None and an.result else q.mode_hit),
                      base_min=int(bias.BASELINE_MIN_N), sclass=sclass, sashi_text=bias.sashi_text, pclass=pclass,
                      z_text=bias.z_text, z_min=bias.IND_Z_MIN, group_min=bias.IND_GROUP_MIN, group_text=bias.group_text, pair_low=bias.pair_low_text(),
                      pair_title=bias.PAIR_TITLE, pair_verdict_text=bias.pair_verdict_text,
                      defaults={"day_tol": bias.DAY_TOL, "cushion_tol": bias.CUSHION_TOL, "moist_turf": bias.MOIST_TOL["芝"],
                                "moist_dirt": bias.MOIST_TOL["ダ"], "temp": bias.TEMP_MARGIN, "wind": bias.WIND_MARGIN,
                                "calm": bias.CALM_WIND})

    @bp.route("/bias.md", methods=["GET"])
    def markdown():
        def plain(msg: str, status: int):
            return Response(msg + "\n", status=status, mimetype="text/plain")
        snap = bias.STORE.snapshot()
        if snap.state == "preparing":
            return plain("準備中です。少し待ってからやり直してください", 503)
        if snap.state != "ready":
            return plain("基本CSV（csv_files/全場_タイムM.csv）がありません" if snap.state == "nobase"
                         else f"馬場バイアスの表を用意できませんでした: {snap.error}", 404)
        q, _warnings = parse_query(request.args)
        if not q.ready:
            return plain("場所・芝ダ・馬場状態（1つ以上）を指定してください", 400)
        picked, weights, mode, sort = parse_state(request.args)
        try:
            md = bias.to_markdown(run(snap.data, q, picked, weights, mode, sort))
        except Exception as e:
            return plain(f"集計に失敗しました（{type(e).__name__}: {e}）", 500)
        name = f"bias_{JRA_PLACES.index(q.place) + 1:02d}_{'turf' if q.surface == '芝' else 'dirt'}.md"
        return Response(md, mimetype="text/markdown", headers={"Content-Disposition": f'attachment; filename="{name}"'})

    return bp
