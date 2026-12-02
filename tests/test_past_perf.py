"""結果指数（SP指数・ST指数）から作る「過去3走／5走の平均・最高」の8指数（shisu/past_perf_indices.py）と、
replace・calc_entry_hensachi・/ingest への組み込み。"""
import datetime as dt
import io
import json
import random
import zipfile
from decimal import Decimal as D

import pandas as pd
import pytest

from shisu import ext_indices, indicators
from shisu import past_perf_indices as PP

RID = "レースID(新)"


def ordinal(ymd: str) -> int:
    return dt.date(int(ymd[:4]), int(ymd[4:6]), int(ymd[6:])).toordinal()


def run(ymd, value, surface="芝", dist=1600, baba="良", rid=None):
    return (ordinal(ymd), rid or f"{ymd}0501010101", surface, dist, baba, D(str(value)))


# ---------------------------------------------------------------- 台帳・小さな部品
def test_eight_indicators_are_registered_with_zero_as_missing():
    names = ["過去SP_3走平均", "過去SP_5走平均", "過去SP_3走最高", "過去SP_5走最高",
             "過去ST_3走平均", "過去ST_5走平均", "過去ST_3走最高", "過去ST_5走最高"]
    assert list(PP.INDICATORS) == names == list(indicators.PAST_PERF_INDICATORS)
    assert PP.INDICATORS["過去SP_3走平均"] == ("SP", 3, "avg") and PP.INDICATORS["過去ST_5走最高"] == ("ST", 5, "max")
    for n in names:
        spec = indicators.spec_for(n)
        assert spec.name == n and spec.zero_missing and not spec.reverse and not spec.zi and not spec.exclude_shinba
        assert indicators.is_known_indicator(n) and not indicators.is_discontinued(n)
        assert indicators.parse_source_name(f"全場_{n}") == ("全場", n)
        assert n in ext_indices.SUPPORTED and ext_indices.PATTERN_OF[n] == "A" and n in indicators.INDICATOR_ORDER
    assert PP.KEYS["過去SP_3走平均"] == "past_sp_avg3" and PP.KEYS["過去ST_5走最高"] == "past_st_max5"
    assert len(set(PP.KEYS.values())) == 8
    # ext_indices/past_sp_st/{key}/{日付}_{key}.csv は、その指数のファイルとして見つかる（フォルダ名 past_sp_st だけでは決めない）
    for n, key in PP.KEYS.items():
        assert ext_indices._name_indicator(f"20261115_{key}") == n and ext_indices._name_indicator(key) == n
    assert ext_indices._name_indicator("past_sp_st") is None and ext_indices._name_indicator("past_sp_avg30") is None


def test_going_age_and_name_helpers():
    assert [PP.baba3(v) for v in ("良", "稍", "稍重", "重", "不", "不良", "", "?", None, " 良 ", "稍・重")] == [
        "良", "稍・重", "稍・重", "稍・重", "不", "不", "", "", "", "良", "稍・重"]
    # 想定の指定は4区分で持つ（稍重 → 稍・不良 → 不。前の形の 稍・重 はそのまま）。計算に使うときに3区分へ丸める（choice3）
    given = ("auto", "", None, "自動", "良", "稍・重", "稍重", "重", "不", "不良", "稍", " 重 ")
    assert [PP.norm_baba_choice(v) for v in given] == [
        "auto", "auto", "auto", "auto", "良", "稍・重", "稍", "重", "不", "不", "稍", "重"]
    assert [PP.choice3(v) for v in given] == [
        "auto", "auto", "auto", "auto", "良", "稍・重", "稍・重", "稍・重", "不", "不", "稍・重", "稍・重"]
    assert PP.BABA_VALUES == ("良", "稍", "重", "不") and PP.BABA_LEGACY == "稍・重"
    from shisu import baselines as _bl
    assert all(PP.norm_baba_choice(v) == _bl.norm_baba_choice(v) for v in given)        # 基準値の側と同じ値で持つ
    rec = {"baba_turf": "重", "baba_dirt": "稍", "by_place": {"京都": {"turf": "稍・重", "dirt": "不良"}, "東京": {"dirt": "重"}}}
    assert PP.baba_record3(rec) == {"baba_turf": "稍・重", "baba_dirt": "稍・重",
                                    "by_place": {"東京": {"dirt": "稍・重"}, "京都": {"turf": "稍・重", "dirt": "不"}}}
    assert PP.baba_record3(None) is None
    with pytest.raises(ValueError):
        PP.norm_baba_choice("晴")
    cases = [(("2歳", "", ""), True), (("3歳", "", ""), True), (("３歳", "", ""), True), (("3上", "", ""), False),
             (("3歳以上", "", ""), False), (("4上", "", ""), False), (("4歳以上", "", ""), False), (("3歳上", "", ""), False),
             (("3上", "未勝利", "3歳未勝利"), False),                       # 列に値があれば、その値で決める
             (("", "新馬", ""), True), (("", "未勝利", ""), True), (("", "1勝", "3歳1勝クラス"), True),
             (("", "ｵｰﾌﾟﾝ", "札幌2歳S"), True), (("", "1勝", "3歳以上1勝クラス"), False), (("", "2勝", "4歳以上2勝クラス"), False),
             (("", "ｵｰﾌﾟﾝ", "皐月賞"), False), (("", "", ""), False), ((None, None, None), False),
             (("牝", "未勝利", "3歳未勝利"), True), (("牝", "1勝", "3歳以上1勝クラス"), False),      # 年齢として読めない値は、列が空のときと同じ
             (("3才", "", ""), False), (("国際", "新馬", ""), True)]
    for args, want in cases:
        assert PP.age_limited(*args) is want, args
    assert PP.norm_horse_name(" (外)エア ジハード ") == "エアジハード" and PP.norm_horse_name("[地]○ハルウララ") == "ハルウララ"
    assert PP.norm_horse_name("ウマ") == "ウマ" and PP.norm_horse_name(None) == ""
    assert PP.norm_horse_id("2019104567") == "2019104567" and PP.norm_horse_id("2019104567.0") == "2019104567"
    assert PP.norm_horse_id("123") == "" and PP.norm_horse_id("") == ""


def test_result_text_values_and_rounding():
    text = "レースID(新),値\n202610100504030705,80\n202610100504030706,-10\n202610100504030707, 52.5 \n" \
           "202610100504030708,\n0520380101,54\n202610100504030709,abc\n２０２６１０１００５０４０３０７１０,７１\n202610100504030711,0\n"
    values, bad, examples = PP.parse_result_text(text)
    assert values == {"202610100504030705": D("80"), "202610100504030706": D("-10"), "202610100504030707": D("52.5"),
                      "202610100504030710": D("71"), "202610100504030711": D("0")}       # 負の値・0 も値。空の値は入れない
    assert bad == 2 and "0520380101" in examples[0] and "abc" in examples[1]              # 18桁でない ID・数でない値
    assert PP.parse_result_text("")[0] == {} and PP.parse_result_text("202610100504030705,80")[0] == {"202610100504030705": D("80")}
    # 依頼の例: 古い順に 65, 48, 50, 55, 52 → 新しい順 52, 55, 50, 48, 65
    agg = PP.aggregate([D(52), D(55), D(50), D(48), D(65)])
    assert agg == {(3, "avg"): "52.3", (5, "avg"): "54", (3, "max"): "55", (5, "max"): "65"}
    assert PP.aggregate([]) == {(3, "avg"): "", (5, "avg"): "", (3, "max"): "", (5, "max"): ""}
    assert PP.aggregate([D(70)]) == {(3, "avg"): "70", (5, "avg"): "70", (3, "max"): "70", (5, "max"): "70"}
    assert PP.aggregate([D(60), D(61)])[(3, "avg")] == "60.5" and PP.aggregate([D(60), D(61)])[(5, "max")] == "61"
    # 小数第2位を四捨五入（ROUND_HALF_UP。偶数丸めではない）
    assert PP.aggregate([D("1"), D("1.1")])[(3, "avg")] == "1.1"              # 1.05 → 1.1
    assert PP.aggregate([D("1.2"), D("1.3")])[(3, "avg")] == "1.3"            # 1.25 → 1.3（偶数丸めなら 1.2）
    assert PP.aggregate([D(1), D(1), D(2)])[(3, "avg")] == "1.3" and PP.aggregate([D(1), D(2), D(2)])[(3, "avg")] == "1.7"
    assert PP.aggregate([D(-10), D(-11)])[(3, "avg")] == "-10.5" and PP.aggregate([D(-10), D(-11)])[(3, "max")] == "-10"
    # 対象の走があるのに 0（丸めて 0）になる値は 0.1 にする（0 は「対象の走なし」＝欠損の印なので、区別する）
    assert PP.aggregate([D(-5), D(5)])[(3, "avg")] == "0.1" and PP.aggregate([D(0)]) == {k: "0.1" for k in PP.aggregate([D(0)])}
    assert PP.aggregate([D("0.04")])[(3, "max")] == "0.1" and PP.aggregate([D("-0.04"), D("-9")])[(5, "max")] == "0.1"
    assert PP.aggregate([D(-3)])[(3, "avg")] == "-3" and PP.aggregate([D("0.05")])[(3, "avg")] == "0.1"
    # 桁あふれ・無限大（ID が2つつながった行・1e30 など）は読めない行に数える（あとの計算を止めない）
    junk = "202601010501010101,202601010501010102202601010501010103\n202601010501010102,1e30\n202601010501010103,1e1000000\n" \
           "202601010501010104,inf\n202601010501010105,nan\n202601010501010106,1000000\n202601010501010107,999999.9\n" \
           "202601010501010108,1e3\n202601010501010109,-999999\n"
    values, bad, _ex = PP.parse_result_text(junk)
    assert bad == 6 and values == {"202601010501010107": D("999999.9"), "202601010501010108": D("1e3"), "202601010501010109": D(-999999)}
    assert PP.aggregate(list(values.values()))[(3, "avg")] == "333.6"                  # (999999.9 + 1000 − 999999) / 3
    assert [PP.fmt_value(D(v)) for v in ("54.0", "54.04", "54.05", "-0.04", "100")] == ["54", "54", "54.1", "0", "100"]


def test_result_files_are_found_in_subfolders_and_zips(tmp_path):
    root = tmp_path / "result_indices"
    (root / "2026" / "deep").mkdir(parents=True)
    a, b, c, d = "202601050501010101", "202601050501010102", "202601050501010103", "202601050501010104"
    (root / "SP01260105.csv").write_text(f"{a},80\n{b},70\n", encoding="cp932")
    (root / "zz").mkdir()
    (root / "zz" / "sp_lower.CSV").write_text(f"{b},71\n", encoding="utf-8-sig")                # 相対パスの名前順で後のファイルが優先
    (root / "2026" / "sp_early.csv").write_text(f"{a},1\n", encoding="utf-8")                   # 2026/… は SP0126… より前
    (root / "2026" / "deep" / "st_se_20260105.csv").write_text(f"{a},-10\n", encoding="utf-8")
    (root / "ST_SE_upper.csv").write_text(f"{b},33\n", encoding="cp932")
    with zipfile.ZipFile(root / "2026" / "Speed_2026.zip", "w") as z:
        z.writestr("inner/SP02260105.csv", f"{c},60\n")
        z.writestr("readme.csv", f"{d},1\n")                                                    # SP で始まらない → 使わない
        z.writestr("SP_note.txt", "x")
    with zipfile.ZipFile(root / "st_se_2026.zip", "w") as z:
        z.writestr("anything.csv", f"{c},44\n")
        z.writestr("memo.txt", "x")
    for name in ("other.csv", "st_20260105.csv", "speed_notes.txt", "SP.txt", ".hidden.csv"):
        (root / name).write_text(f"{d},99\n", encoding="utf-8")
    (root / "other.zip").write_bytes(b"not a zip")
    (root / "speed_broken.zip").write_bytes(b"not a zip")
    logs = []
    files = PP.find_result_files(root, logs.append)
    got = sorted((f.kind, f.path.name, f.member) for f in files)
    assert got == [("SP", "SP01260105.csv", ""), ("SP", "Speed_2026.zip", "inner/SP02260105.csv"), ("SP", "sp_early.csv", ""),
                   ("SP", "sp_lower.CSV", ""),
                   ("ST", "ST_SE_upper.csv", ""), ("ST", "st_se_2026.zip", "anything.csv"), ("ST", "st_se_20260105.csv", "")]
    assert any("speed_broken.zip" in m and "[WARN]" in m for m in logs)
    res = PP.load_results(files, logs.append)
    assert res["SP"] == {a: D(80), b: D(71), c: D(60)} and res["ST"] == {a: D(-10), b: D(33), c: D(44)}
    assert PP.has_result_files(root) and not PP.has_result_files(tmp_path / "nope") and PP.find_result_files(tmp_path / "nope") == []


# ---------------------------------------------------------------- 対象の走の決め方
def test_runs_must_be_strictly_before_the_race_day_and_within_600_days():
    day = ordinal("20260601")
    first = (dt.date(2026, 6, 1) - dt.timedelta(days=600)).strftime("%Y%m%d")
    before = (dt.date(2026, 6, 1) - dt.timedelta(days=601)).strftime("%Y%m%d")
    runs = [run("20260608", 99), run("20260601", 98), run("20260531", 70), run("20260101", 60), run(first, 50), run(before, 40)]
    got, stage = PP.select_runs(runs, day, "芝", 1600, "良", True)
    assert [r[5] for r in got] == [D(70), D(60), D(50)] and stage == 11         # 当日・未来・601日前は入らない。600日前は入る
    assert PP.select_runs(runs, day, "芝", 1600, "良", False) == (got, 1)        # 古馬戦でも窓は同じ（3走そろうので ①）
    assert PP.select_runs(runs[:2], day, "芝", 1600, "良", True) == ([], 0)
    assert PP.select_runs([], day, "芝", 1600, "良", False) == ([], 0)
    # 新しい順（同じ日なら レースID の大きい順）は History が並べる
    frame = pd.DataFrame([["", "ウマ", "20260101", "202601010501010201", "東京", "芝", "1600", "良", "1", "10", "", "2勝", "良"],
                          ["", "ウマ", "20260301", "202603010501010101", "東京", "芝", "1600", "良", "2", "30", "", "2勝", "良"],
                          ["", "ウマ", "20260101", "202601010501011101", "東京", "芝", "1600", "良", "3", "20", "", "2勝", "良"]],
                         columns=PP.HISTORY_COLUMNS)
    assert [r[5] for r in PP.History(frame).runs("SP", "", "ウマ")] == [D(30), D(20), D(10)]


def _pick(rs, day, **kw):
    a = {"surface": "芝", "dist": 1600, "baba": "良", "limited": False, **kw}
    got, stage = PP.select_runs(rs, day, a["surface"], a["dist"], a["baba"], a["limited"])
    return [int(r[5]) for r in got], stage


def test_older_horse_races_relax_the_filters_until_three_runs_are_found():
    """古馬戦（2026-11-23〜）: ①→②→③→④→⑤ の順に、3走以上そろう最初の段階の走だけを使う。
    ⑤（600日以内の全部の走）でも1〜2走しか無ければ、その1〜2走で計算する。"""
    assert (PP.MIN_RUNS_OLDER, PP.MIN_RUNS_LIMITED, PP.LIMITED_STAGE) == (3, 1, 10)
    day = ordinal("20260601")
    a1, a2, a3 = (run(f"202605{d:02d}", v, "芝", 1600, "良") for d, v in ((20, 1), (19, 2), (18, 3)))       # ① に入る走
    a_far = run("20260517", 4, "芝", 2000, "良")                 # 距離差 400 ちょうど → ① に入る
    b1, b2 = run("20260510", 11, "芝", 1800, "稍・重"), run("20260509", 12, "芝", 1400, "不")              # ② で入る（馬場が違う）
    c1, c2 = run("20260501", 21, "ダ", 1600, "良"), run("20260430", 22, "ダ", 1200, "良")                  # ③ で入る（芝ダが違う・同じ馬場）
    c_other = run("20260429", 23, "ダ", 1800, "不")              # ③ には入らない（馬場が違う）。今走の馬場が無ければ ③ に入る
    d1, d2 = run("20260420", 31, "芝", 2001, "良"), run("20260419", 32, "芝", 2600, "不")                  # ④ で入る（距離差 401〜）
    e1 = run("20260410", 41, "ダ", 2400, "不")                   # ⑤ だけ
    pick = lambda rs, **kw: _pick(rs, day, **kw)
    # ① 3走そろえばそこで止める（4走以上あれば全部。平均・最高は先頭の3走・5走）
    assert pick([a1, a2, a3, b1, c1, d1, e1]) == ([1, 2, 3], 1)
    assert pick([a1, a2, a3, a_far, b1, b2, c1]) == ([1, 2, 3, 4], 1)
    # ① が2走以下 → ②（①の走も入る。② が3走以上）
    assert pick([a1, a2, b1, c1, d1, e1]) == ([1, 2, 11], 2)
    assert pick([a1, b1, b2, c1, c2, d1]) == ([1, 11, 12], 2)
    assert pick([b1, b2, a_far, e1]) == ([11, 12, 4], 2)                              # 並びは新しい順のまま
    # ② も2走以下 → ③（距離差400以内 かつ 同じ馬場。芝ダは問わない）
    assert pick([a1, b1, c1, c2, c_other, d1, e1]) == ([1, 21, 22], 3)
    assert pick([a1, a2, c1, d1, d2]) == ([1, 2, 21], 3)
    # ③ も2走以下 → ④（同じ芝ダ。距離は問わない）
    assert pick([a1, b1, c1, d1, d2, e1]) == ([1, 11, 31, 32], 4)
    assert pick([a1, c_other, d1, d2, e1]) == ([1, 31, 32], 4)
    # ④ も2走以下 → ⑤（600日以内の全部の走）
    assert pick([a1, b1, c1, c_other, e1]) == ([1, 11, 21, 23, 41], 5)
    assert pick([c_other, e1, d1]) == ([23, 41, 31], 5)
    # ⑤ でも1〜2走しか無ければ、その1〜2走で計算する（①に合う走だけの馬でも、段階は ⑤）
    assert pick([a1, a2]) == ([1, 2], 5) and pick([a1]) == ([1], 5) and pick([e1]) == ([41], 5) and pick([a1, e1]) == ([1, 41], 5)
    assert pick([]) == ([], 0)
    # 2走の段階では止めない（2026-11-22 までは「1走でもあればその段階」だった）
    assert pick([a1, a2, e1, c_other, d2]) == ([1, 2, 32], 4)                         # ①②③ は2走（a1・a2）→ ④ で3走
    # 今走の馬場状態が分からなければ ① を飛ばし、③ は距離差だけ
    assert pick([a1, a2, a3, b1], baba="") == ([1, 2, 3, 11], 2)
    assert pick([a1, c1, c_other, d1, e1], baba="") == ([1, 21, 23], 3)
    assert pick([a1, c1, c_other, d1, e1]) == ([1, 21, 23, 31, 41], 5)                # 馬場が分かれば ③ は a1・c1 の2走 → ④ も2走 → ⑤
    # 今走の馬場に合う走が3走に届かない（芝で不 は b2・d2 だけ）→ ②
    assert pick([a1, a2, a3, b2, d2], baba="不") == ([1, 2, 3, 12], 2)
    # 今走の芝・ダ・距離が分からないときは、その条件の段階に当たらない
    assert pick([a1, a2, a3, b1, c1, c2], surface="") == ([1, 2, 3, 21, 22], 3)       # ①②④ は無し → ③（距離差・同じ馬場）
    assert pick([a1, a2, a3, b1, c1, d1], dist=None) == ([1, 2, 3, 11, 31], 4)        # ①②③ は無し → ④（同じ芝ダ）
    assert pick([a1, a2, a3, b1, c1, d1], surface="", dist=None) == ([1, 2, 3, 11, 21, 31], 5)
    # 過去走の距離・馬場状態が分からない走は、その条件の段階に入らない
    blank = (ordinal("20260525"), "x", "芝", None, "", D(9))
    assert pick([blank, a1, a2, a3]) == ([1, 2, 3], 1) and pick([blank, a1, a2]) == ([9, 1, 2], 4)
    assert pick([blank]) == ([9], 5)


def test_two_and_three_year_old_races_use_the_same_stages_with_one_run():
    """2歳戦・3歳限定戦（2026-11-23〜）: 無条件の全走をやめ、同じ ①〜⑤ の順で、1走以上ある最初の段階の走だけを使う。
    段階の番号は 11〜15（古馬戦の 1〜5 と分けて数える）。"""
    day = ordinal("20260601")
    a1 = run("20260520", 1, "芝", 1600, "良")
    a_far = run("20260517", 4, "芝", 2000, "良")
    b1 = run("20260510", 11, "芝", 1800, "稍・重")
    c1 = run("20260501", 21, "ダ", 1600, "良")
    c_other = run("20260429", 23, "ダ", 1800, "不")
    d1 = run("20260420", 31, "芝", 2001, "良")
    e1 = run("20260410", 41, "ダ", 2400, "不")
    everything = [a1, a_far, b1, c1, c_other, d1, e1]
    pick = lambda rs, **kw: _pick(rs, day, limited=True, **kw)
    assert pick(everything) == ([1, 4], 11)                                           # ① 1走でもあれば、そこで止める（全走にしない）
    assert pick([a1, b1, c1, d1, e1]) == ([1], 11)
    assert pick([b1, c1, c_other, d1, e1]) == ([11], 12)                              # ② 馬場を緩める
    assert pick([c1, c_other, d1, e1]) == ([21], 13)                                  # ③ 芝ダを緩める（距離差・同じ馬場）
    assert pick([c_other, d1, e1]) == ([31], 14)                                      # ④ 同じ芝ダ
    assert pick([c_other, e1]) == ([23, 41], 15)                                      # ⑤ 全部
    assert pick([e1]) == ([41], 15) and pick([]) == ([], 0)
    assert pick(everything, baba="") == ([1, 4, 11], 12)                              # 今走の馬場が分からなければ ① を飛ばす
    assert pick([c1, c_other, d1], baba="") == ([21, 23], 13)                         # ③ は距離差だけ
    assert pick(everything, baba="不") == ([1, 4, 11], 12)                            # 芝で不 の走は無い → ②
    assert pick(everything, surface="") == ([1, 4, 21], 13) and pick(everything, dist=None) == ([1, 4, 11, 31], 14)
    assert pick(everything, surface="", dist=None) == ([1, 4, 11, 21, 23, 31, 41], 15)
    # 同じ走でも、古馬戦は3走そろうまで緩める（2歳・3歳限定戦と段階が違う）
    assert _pick(everything, day) == ([1, 4, 11], 2) and _pick([a1, b1, c1, d1, e1], day) == ([1, 11, 31], 4)
    # 段階の名前（ログ）: 古馬戦 1〜5・2歳/3歳限定 11〜15・0 = 対象の走なし
    assert sorted(PP.STAGE_LABELS) == [0, 1, 2, 3, 4, 5, 11, 12, 13, 14, 15]
    assert PP.STAGE_LABELS[5] == "⑤600日以内の全走" and PP.STAGE_LABELS[11] == "2歳・3歳限定①同じ芝ダ・距離差400以内・同じ馬場"
    assert all(PP.STAGE_LABELS[10 + s] == "2歳・3歳限定" + PP.STAGE_LABELS[s] for s in range(1, 6))
    text = PP.stage_text({0: 3, 1: 10, 5: 2, 12: 4, 15: 0})
    assert text.startswith("対象の走なし 3・①同じ芝ダ・距離差400以内・同じ馬場 10・⑤600日以内の全走 2・2歳・3歳限定②同じ芝ダ・距離差400以内 4／")
    assert "古馬戦は3走以上そろう最初の段階（⑤は1〜2走でも）" in text and "2歳/3歳限定戦は1走以上ある最初の段階" in text
    assert PP.stage_text({}) == "" and PP.stage_text({3: 0}) == ""


# ---------------------------------------------------------------- 履歴と計算
def base_row(date, r, uma, name, hid="", sd="芝", dist=1600, baba="良", fin=None, age="3上", cls="1勝", code="05", **more):
    return {RID: f"{date}{code}0101{r:02d}{uma:02d}", "場所": "東京", "距離": f"{sd}{dist}", "馬場状態": baba, "頭数": "12",
            "枠番": str(min(8, (uma + 1) // 2)), "馬番": str(uma), "馬名": name, "血統登録番号": hid, "騎手": f"騎手{uma}",
            "指数": str(40 + uma), "指数順位": str(uma), "着順": str(uma) if fin is None else fin, "単勝オッズ": "5.0",
            "クラス名": cls, "重量種別": "定量", "年齢限定": age, "レース名": "", **more}


def test_history_rows_keep_only_real_runs_with_a_result_index():
    rows = [base_row("20260101", 1, 1, "アルファ", "2020100001"), base_row("20260101", 1, 2, "ベータ", "", fin="取消"),
            base_row("20260101", 1, 3, "ガンマ", "", fin="除外"), base_row("20260101", 1, 4, "デルタ", "", fin="中止"),
            base_row("20260101", 1, 5, "イプシロン"), base_row("20260101", 1, 6, "", ""),
            base_row("20260101", 2, 1, "ジャンプ", sd="障", dist=3000), base_row("20260101", 3, 1, "コード", **{"トラックコード(JV)": "52"}),
            base_row("20260108", 1, 7, "(外)アルファ", "2020100001", sd="ダ", dist=1400, baba="重")]
    raw = pd.DataFrame(rows)
    results = {"SP": {r[RID]: D(50 + i) for i, r in enumerate(rows) if r["馬名"] != "イプシロン"},
               "ST": {rows[0][RID]: D("-3.50"), rows[4][RID]: D(7)}}
    h = PP.history_rows(raw, results)
    assert list(h.columns) == PP.HISTORY_COLUMNS
    assert h["馬名"].tolist() == ["アルファ", "デルタ", "イプシロン", "アルファ"]           # 取消・除外・障害・馬の分からない行は入れない。中止は走った
    assert h["馬ID"].tolist() == ["2020100001", "", "", "2020100001"] and h["日付"].tolist() == ["20260101"] * 3 + ["20260108"]
    assert h[["芝・ダ", "距離", "馬場"]].values.tolist() == [["芝", "1600", "良"]] * 3 + [["ダ", "1400", "稍・重"]]
    assert h["SP"].tolist() == ["50", "53", "", "58"] and h["ST"].tolist() == ["-3.5", "", "7", ""]
    hist = PP.History(h)
    assert [r[5] for r in hist.runs("SP", "2020100001", "")] == [D(58), D(50)]                 # 血統登録番号で
    assert [r[5] for r in hist.runs("SP", "", "アルファ")] == [D(58), D(50)]                   # 馬名で
    assert hist.runs("SP", "9999999999", "アルファ") == []                                       # 同じ馬名でも別の番号の行は別の馬
    assert hist.runs("SP", "", "イプシロン") == [] and [r[5] for r in hist.runs("ST", "", "イプシロン")] == [D(7)]
    assert hist.runs("SP", "", "") == [] and hist.runs("SP", "", "いない") == []


def test_compute_uses_only_earlier_runs_and_the_assumed_going():
    """そのレースの結果指数は、そのレースの値に使わない（未来の情報）。想定の馬場状態は芝・ダ別に指定できる。"""
    spec = [("20260105", "芝", 1600, "良", 60), ("20260112", "芝", 1600, "良", 62), ("20260119", "芝", 1600, "良", 64),
            ("20260201", "芝", 1800, "重", 70), ("20260208", "芝", 1800, "稍", 72), ("20260215", "芝", 1800, "重", 74),
            ("20260301", "ダ", 1600, "良", 80),
            ("20260308", "芝", 1600, "不", 90), ("20260315", "芝", 1600, "不", 92), ("20260322", "芝", 1600, "不", 94)]
    past = [base_row(d, 1, 1, "ウマA", sd=sd, dist=dist, baba=baba) for d, sd, dist, baba, _v in spec]
    today = base_row("20260501", 1, 1, "ウマA", sd="芝", dist=1600, baba="")
    raw = pd.DataFrame(past + [today])
    results = {"SP": dict(zip(raw[RID], [D(v) for *_x, v in spec] + [D(999)])), "ST": {}}
    hist = PP.History(PP.history_rows(raw, results))
    t = PP.target_frame(raw)

    def val(name, **kw):
        return PP.compute(t, hist, **kw).values[name].tolist()
    # 馬場状態の列のある過去のレース: その日の前の走だけ・その日の（確定の）馬場状態で。古馬戦は3走そろう段階まで緩める
    assert val("過去SP_3走平均") == [
        "",          # 最初の走: 対象の走なし
        "60",        # 1走だけ → ⑤ の1走で
        "61",        # 2走だけ → ⑤ の2走で
        "62",        # 芝1800 稍・重: ① 0走 → ② 芝・距離差400以内の3走（60・62・64）
        "65.3",      # 芝1800 稍: ① 1走（70）→ ② 70・64・62
        "68.7",      # 芝1800 重: ① 2走（72・70）→ ② 72・70・64
        "62",        # ダ1600 良: ①② 0走 → ③ 距離差400以内・同じ馬場（良）の3走（64・62・60）
        "72",        # 芝1600 不: ① 0走 → ② 74・72・70（ダの 80 は入らない）
        "78.7",      # 芝1600 不: ① 1走（90）→ ② 90・74・72
        "85.3",      # 芝1600 不: ① 2走（92・90）→ ② 92・90・74
        "92"]        # 今走（馬場状態の列が空）: ① を飛ばして ② 94・92・90
    assert val("過去SP_3走最高")[-1] == "94" and val("過去SP_5走平均")[-1] == "84.4"            # 94・92・90・74・72
    assert val("過去ST_3走平均") == [""] * 11                            # ST の値が無ければ空
    # 想定の馬場状態（芝）を指定: ① にその馬場の3走があれば、その走だけ
    assert val("過去SP_3走平均", baba_turf="良")[-1] == "62" and val("過去SP_5走最高", baba_turf="良")[-1] == "64"
    assert val("過去SP_3走平均", baba_turf="稍・重")[-1] == "72" and val("過去SP_3走平均", baba_turf="不")[-1] == "92"
    assert val("過去SP_5走最高", baba_turf="不")[-1] == "94" and val("過去SP_5走平均", baba_turf="不")[-1] == "92"
    assert val("過去SP_3走平均", baba_dirt="不")[-1] == "92"                                     # ダの指定は芝のレースに効かない
    # ダのレース（7行目）: 指定の馬場（不）の走がまだ無い → ①〜④ は3走に届かず、⑤ の全部（74・72・70）
    assert val("過去SP_3走平均", baba_dirt="不")[6] == "72" and val("過去SP_3走平均")[6] == "62"
    # 列のある過去のレースも、その芝のレースは指定の値で見る（5行目: 稍 → 良 の指定なら ① 64・62・60）
    assert val("過去SP_3走平均", baba_turf="良")[4] == "62" and val("過去SP_3走平均")[4] == "65.3"
    with pytest.raises(ValueError):
        PP.compute(t, hist, baba_turf="晴")
    # 段階ごとの馬の数（ログ）
    comp = PP.compute(t, hist)
    assert comp.stages["SP"] == {0: 1, 5: 2, 2: 7, 3: 1} and comp.stages["ST"] == {0: 11}
    # kinds で絞れる・Computed.lookups は値のある馬だけの形式A
    comp = PP.compute(t, hist, kinds=["SP"])
    assert set(comp.values) == {n for n in PP.INDICATORS if "SP" in n} and comp.hit("過去SP_3走平均") == 10
    look = comp.lookups(t[RID])["過去SP_5走平均"]
    assert look.pattern == "A" and look.ranks is None and look.files == [] and look.values[today[RID]] == "84.4"
    assert past[0][RID] not in look.values
    # 日付の読めない行は空
    bad = pd.DataFrame([{**today, RID: "xx"}])
    assert PP.compute(PP.target_frame(bad), hist).values["過去SP_3走平均"].tolist() == [""]


def test_limited_races_stop_at_the_first_stage_with_a_run_in_compute():
    """2歳戦・3歳限定戦は、1走以上ある最初の段階で止める（古馬戦なら3走そろうまで緩める同じ走で、値が違う）。"""
    spec = [("20260105", "ダ", 1200, "良", 40), ("20260112", "芝", 2400, "良", 50), ("20260119", "芝", 1800, "重", 60),
            ("20260201", "芝", 1600, "良", 90)]
    past = [base_row(d, 1, 1, "ウマB", sd=sd, dist=dist, baba=baba, age="3歳", cls="未勝利") for d, sd, dist, baba, _v in spec]
    rows = past + [base_row("20260301", 1, 1, "ウマB", sd="芝", dist=1600, baba="良", age="3歳", cls="1勝"),
                   base_row("20260301", 2, 1, "ウマB", sd="芝", dist=1600, baba="良", age="3上", cls="1勝"),
                   base_row("20260301", 3, 1, "ウマB", sd="芝", dist=1600, baba="不", age="3歳", cls="1勝"),
                   base_row("20260301", 4, 1, "ウマB", sd="ダ", dist=1800, baba="不", age="2歳", cls="新馬")]
    raw = pd.DataFrame(rows)
    results = {"SP": dict(zip(raw[RID], [D(v) for *_x, v in spec])), "ST": {}}
    comp = PP.compute(PP.target_frame(raw), PP.History(PP.history_rows(raw, results)))
    got = {n: comp.values[n].tolist()[4:] for n in ("過去SP_3走平均", "過去SP_5走最高")}
    # 3歳限定・芝1600 良: ① の1走（90）だけ ／ 古馬戦・同じ条件: ①②③ は3走に届かず ④ 同じ芝ダの3走（90・60・50）
    # 3歳限定・芝1600 不: ① 0走 → ② 90・60 ／ 2歳・ダ1800 不: ①②③④（ダは 1200 の1走）→ ④ の 40
    assert got["過去SP_3走平均"] == ["90", "66.7", "75", "40"] and got["過去SP_5走最高"] == ["90", "90", "90", "40"]
    assert comp.stages["SP"] == {0: 1, 15: 1, 14: 2, 12: 2, 11: 1, 4: 1}


def test_horse_is_identified_by_id_plus_id_less_rows_of_the_same_name():
    """血統登録番号を優先する。番号の列が無い期間の行（番号が空）は、同じ馬名ならその馬の走に数える。
    同じ馬名でも別の番号の行は別の馬。番号の無い今走（出馬表など）は馬名で引く。"""
    rows = [base_row("20260101", 1, 1, "アルファ", ""), base_row("20260201", 1, 1, "アルファ", ""),          # 古い基本CSV（番号の列なし）
            base_row("20260301", 1, 1, "アルファ", "2020100001"), base_row("20260401", 1, 1, "アルファ", "2020100001"),
            base_row("20260115", 2, 2, "ベータ", "2020100002"), base_row("20260410", 2, 2, "ベータ", "2021100003")]   # 同じ馬名の別の馬
    raw = pd.DataFrame(rows)
    results = {"SP": dict(zip(raw[RID], [D(90), D(80), D(10), D(5), D(77), D(66)])), "ST": {}}
    hist = PP.History(PP.history_rows(raw, results))
    comp = PP.compute(PP.target_frame(raw), hist)
    assert comp.values["過去SP_3走平均"].tolist() == ["", "90", "85", "60", "", ""]          # 3走目 = 90・80、4走目 = 10・80・90
    assert comp.values["過去SP_5走最高"].tolist() == ["", "90", "90", "90", "", ""]          # ベータ（番号 …003）に 別の馬（…002）の 77 を使わない
    assert [r[5] for r in hist.runs("SP", "2020100001", "アルファ")] == [D(5), D(10), D(80), D(90)]
    assert [r[5] for r in hist.runs("SP", "2020100001", "")] == [D(5), D(10)]
    assert [r[5] for r in hist.runs("SP", "", "アルファ")] == [D(5), D(10), D(80), D(90)]
    assert [r[5] for r in hist.runs("SP", "", "ベータ")] == [D(66), D(77)]                    # 番号の無い今走は馬名（見分けられない）
    assert [r[5] for r in hist.runs("SP", "2021100003", "ベータ")] == [D(66)] and hist.runs("SP", "2029999999", "ベータ") == []
    # 出馬表（番号の列なし）の同じレースは、過去側と同じ値
    ent = raw.drop(columns=["血統登録番号"]).iloc[[2, 3]]
    comp2 = PP.compute(PP.target_frame(ent), hist)
    assert comp2.values["過去SP_3走平均"].tolist() == ["85", "60"]


def test_columns_with_different_names_are_read_row_by_row():
    """列の名前が違うファイルを縦につないだ表（片方の行は NaN）でも、行ごとに値のある列から読む。NaN は "nan" にしない。"""
    raw = pd.DataFrame({RID: ["202605300501010101", "202605300501010102", "202605300501010103"],
                        "馬名": ["アルファ", float("nan"), float("nan")], "馬名S": [float("nan"), "(外)ベータ", float("nan")],
                        "年齢限定": [float("nan"), float("nan"), float("nan")], "年限定": ["3歳", float("nan"), "3上"],
                        "クラス": ["1勝", "未勝利", "1勝"], "芝・ダ": ["芝", float("nan"), float("nan")],
                        "芝ダ": [float("nan"), "ダ", float("nan")], "距離": ["1600", "1400", float("nan")],
                        "血統登録番号": [float("nan"), "2021100001", float("nan")], "馬場状態": [float("nan"), "稍重", pd.NA]})
    t = PP.target_frame(raw)
    assert t["馬名"].tolist() == ["アルファ", "ベータ", ""] and t["馬ID"].tolist() == ["", "2021100001", ""]
    assert t["芝・ダ"].tolist() == ["芝", "ダ", ""] and t["馬場"].tolist() == ["", "稍・重", ""]
    assert t["限定"].tolist() == [True, True, False]
    assert t["距離"].tolist()[:2] == [1600, 1400] and pd.isna(t["距離"].iloc[2])
    assert PP.norm_horse_name(float("nan")) == "" and PP.baba3(None) == "" and PP.age_limited(float("nan"), "1勝") is False


def test_column_notes_warn_about_missing_columns():
    full = ["レースID(新)", "年齢限定", "馬場状態", "血統登録番号"]
    assert PP.column_notes(full) == [] and PP.column_notes(["年限定", "馬場", "血統登録番号"]) == []
    notes = PP.column_notes(["レースID(新)", "馬名"], "base.csv")
    assert len(notes) == 3 and notes[0].startswith("[WARN] base.csv: 年齢限定（年限定）の列が無い")
    assert "馬場状態" in notes[1] and "血統登録番号" in notes[2] and all(n.startswith("[INFO] base.csv: ") for n in notes[1:])


# ---------------------------------------------------------------- 合成データ（複数回走る馬）と、別に書いた照合用の計算
HORSES = [(f"{2019100000 + i}", f"ホース{i:02d}") for i in range(36)]
CONDS = [("東京", "05", "芝", 1600), ("東京", "05", "ダ", 1400), ("中山", "06", "芝", 2000), ("中山", "06", "ダ", 1800),
         ("東京", "05", "芝", 2400), ("中山", "06", "芝", 1200)]
AGES = [("3上", "1勝"), ("4上", "2勝"), ("3歳", "未勝利"), ("2歳", "新馬"), ("", "未勝利"), ("", "2勝")]


def make_base(seed=3, days=46, with_ids=True) -> tuple[pd.DataFrame, dict, dict]:
    rng = random.Random(seed)
    rows, sp, st = [], {}, {}
    day0 = dt.date(2024, 3, 2)
    for d in range(days):
        date = (day0 + dt.timedelta(days=13 * d)).strftime("%Y%m%d")
        for r in range(1, 4):
            place, code, sd, dist = rng.choice(CONDS)
            baba = rng.choice(["良", "良", "稍", "重", "不", ""])
            age, cls = rng.choice(AGES)
            for uma, (hid, name) in enumerate(rng.sample(HORSES, 12), 1):
                rid = f"{date}{code}0101{r:02d}{uma:02d}"
                fin = rng.choice(["取消", "除外"]) if rng.random() < 0.04 else ("中止" if rng.random() < 0.02 else str(uma))
                rows.append({RID: rid, "場所": place, "距離": f"{sd}{dist}", "馬場状態": baba, "頭数": "12",
                             "枠番": str(min(8, (uma + 1) // 2)), "馬番": str(uma), "馬名": name,
                             "血統登録番号": hid if with_ids else "", "騎手": f"騎手{uma}", "指数": str(rng.randint(40, 90)),
                             "指数順位": str(uma), "着順": fin, "単勝オッズ": f"{rng.uniform(1.5, 80):.1f}", "クラス名": cls,
                             "重量種別": "定量", "年齢限定": age, "レース名": ""})
                if rng.random() < 0.93:
                    sp[rid] = rng.randint(30, 100)
                if rng.random() < 0.8:
                    st[rid] = rng.choice([rng.randint(-10, 90), rng.randint(-10, 90) + 0.5])
    return pd.DataFrame(rows), sp, st


def oracle(base: pd.DataFrame, results: dict, kind: str, n: int, how: str, baba_turf="auto", baba_dirt="auto",
           baba_by_place=None) -> list[str]:
    """別に書いた計算（1頭ずつ、素直に）。base の各行の値（文字列。対象の走が無ければ ""）。"""
    b3 = {"良": "良", "稍": "稍・重", "重": "稍・重", "不": "不"}
    df = base.copy()
    df["date"] = pd.to_datetime(df[RID].str[:8])
    df["sd"] = df["距離"].str[0].fillna("")                  # 芝ダ・距離の分からない行（""）は、その条件のどの段階にも当たらない
    df["dist"] = pd.to_numeric(df["距離"].str[1:], errors="coerce")
    df["baba"] = df["馬場状態"].map(lambda v: b3.get(v, ""))
    df["val"] = df[RID].map(results)
    df["ok"] = ~df["着順"].isin(["取消", "除外"]) & df["val"].notna()
    out = []
    for _, t in df.iterrows():
        mine = df[(df["馬名"] == t["馬名"]) & df["ok"] & (df["date"] < t["date"])
                  & (df["date"] >= t["date"] - pd.Timedelta(days=600))].sort_values(["date", RID], ascending=False)
        limited = t["年齢限定"] in ("2歳", "3歳") or (t["年齢限定"] == "" and t["クラス名"] in ("新馬", "未勝利"))
        baba = t["baba"]
        if t["sd"] == "芝" and baba_turf != "auto":
            baba = baba_turf
        if t["sd"] == "ダ" and baba_dirt != "auto":
            baba = baba_dirt
        here = (baba_by_place or {}).get(t.get("場所", ""), {})   # 場所別の想定は、全体の想定より先
        if t["sd"] in ("芝", "ダ") and here.get("turf" if t["sd"] == "芝" else "dirt"):
            baba = here["turf" if t["sd"] == "芝" else "dirt"]
        baba = b3.get(baba, baba)                            # 想定は4区分で受けて、段階①は3区分で見る（稍・重 はそのまま）
        if len(mine):                                        # 古馬戦は3走以上・2歳/3歳限定戦は1走以上の最初の段階。無ければ全部
            near = (mine["dist"] - t["dist"]).abs() <= 400
            same = (mine["sd"] == t["sd"]) & (t["sd"] != "")
            sb = mine["baba"] == baba
            steps = ([same & near & sb] if baba else []) + [same & near, near & sb if baba else near, same]
            for m in steps:
                if int(m.sum()) >= (1 if limited else 3):
                    mine = mine[m]
                    break
        vals = [D(str(v)) for v in mine["val"].tolist()[:n]]
        if not vals:
            out.append("")
            continue
        x = max(vals) if how == "max" else sum(vals) / len(vals)
        s = str(x.quantize(D("0.1"), rounding="ROUND_HALF_UP"))
        s = s[:-2] if s.endswith(".0") else s
        out.append("0.1" if s in ("0", "-0") else s)            # 対象の走がある馬の 0 は 0.1（0 は欠損の印）
    return out


def test_compute_agrees_with_an_independent_reimplementation():
    base, sp, st = make_base()
    results = {"SP": {k: D(str(v)) for k, v in sp.items()}, "ST": {k: D(str(v)) for k, v in st.items()}}
    hist = PP.History(PP.history_rows(base, results))
    t = PP.target_frame(base)
    for kw in ({}, {"baba_turf": "良", "baba_dirt": "不"}, {"baba_turf": "稍・重"},
               {"baba_by_place": {"東京": {"turf": "良"}, "中山": {"turf": "稍・重", "dirt": "不"}}},
               {"baba_turf": "不", "baba_dirt": "良", "baba_by_place": {"東京": {"dirt": "稍・重"}, "中山": {"turf": "良"}}}):
        comp = PP.compute(t, hist, **kw)
        for name, (kind, n, how) in PP.INDICATORS.items():
            want = oracle(base, sp if kind == "SP" else st, kind, n, how, **kw)
            got = comp.values[name].tolist()
            assert got == want, (name, kw, [(i, g, w) for i, (g, w) in enumerate(zip(got, want)) if g != w][:5])
        assert sum(comp.stages["SP"].values()) == len(base) and 9 not in comp.stages["SP"]
        assert all(comp.stages["SP"].get(s, 0) > 0 for s in (0, 1, 2, 4, 5, 11, 12, 13, 14, 15)), comp.stages["SP"]
    st0 = PP.compute(t, hist).stages["SP"]
    assert st0.get(1, 0) > 50 and st0.get(11, 0) > 50 and st0.get(3, 0) > 0 and st0.get(5, 0) > 50, st0
    # 血統登録番号が無くても（馬名で）同じ
    base2, _sp, _st = make_base(with_ids=False)
    comp2 = PP.compute(PP.target_frame(base2), PP.History(PP.history_rows(base2, results)))
    comp1 = PP.compute(t, hist)
    assert all(comp2.values[n].tolist() == comp1.values[n].tolist() for n in PP.INDICATORS)


# ---------------------------------------------------------------- 履歴のキャッシュ・設定
def write_sources(root, base, sp, st):
    (root / "csv_files").mkdir(parents=True, exist_ok=True)
    (root / "result_indices").mkdir(exist_ok=True)
    base.to_csv(root / "csv_files" / "全場_タイムM.csv", index=False, encoding="cp932")
    items = sorted(sp.items())
    half = len(items) // 2
    (root / "result_indices" / "SP01240302.csv").write_text("".join(f"{k},{v}\n" for k, v in items[:half]), encoding="cp932")
    with zipfile.ZipFile(root / "result_indices" / "speed_rest.zip", "w") as z:
        z.writestr("SP_rest.csv", "".join(f"{k},{v}\n" for k, v in items[half:]))
    (root / "result_indices" / "st_se_all.csv").write_text("".join(f"{k},{v}\n" for k, v in sorted(st.items())), encoding="utf-8")


def test_history_cache_is_reused_until_the_sources_change(tmp_path):
    base, sp, st = make_base(days=12)
    write_sources(tmp_path, base, sp, st)
    csv_dir, res_dir, m = tmp_path / "csv_files", tmp_path / "result_indices", tmp_path / "master_csv"
    logs = []
    h1 = PP.get_history(csv_dir, res_dir, m, logs.append)
    assert h1 is not None and (m / PP.HISTORY_FILE).exists() and any("書きました" in x for x in logs)
    meta = json.loads((m / PP.HISTORY_META).read_text(encoding="utf-8"))
    assert meta["version"] == PP.HISTORY_VERSION and meta["rows"] == h1.rows and len(meta["signature"]) == 40
    frame, sig = PP.load_history_cache(m)
    assert list(frame.columns) == PP.HISTORY_COLUMNS and len(frame) == h1.rows and sig == meta["signature"]
    assert frame["馬ID"].str.fullmatch(r"\d{10}").all()                             # 文字列のまま（先頭の 0 を落とさない）
    stamp = (m / PP.HISTORY_FILE).stat().st_mtime_ns
    logs.clear()
    h2 = PP.get_history(csv_dir, res_dir, m, logs.append)
    assert h2.rows == h1.rows and any("を使います" in x for x in logs) and (m / PP.HISTORY_FILE).stat().st_mtime_ns == stamp
    # 結果指数のファイルが増えたら作り直す
    rid = base[RID].iloc[-1]
    (res_dir / "SP_new.csv").write_text(f"{rid},88\n202912310501010101,77\n", encoding="utf-8")
    logs.clear()
    h3 = PP.get_history(csv_dir, res_dir, m, logs.append)
    assert any("作り直します" in x for x in logs) and h3.rows >= h1.rows
    assert json.loads((m / PP.HISTORY_META).read_text(encoding="utf-8"))["signature"] != sig
    # 大きさが同じまま中身だけ変わったファイル（値の訂正・馬場状態の直し）でも作り直す
    sig3 = json.loads((m / PP.HISTORY_META).read_text(encoding="utf-8"))["signature"]
    p_st = res_dir / "st_se_all.csv"
    text = p_st.read_text(encoding="utf-8")
    first = text.split("\n", 1)[0]
    rid0, val0 = first.split(",")
    new_val = "7" * len(val0) if val0 != "7" * len(val0) else "8" * len(val0)
    p_st.write_text(text.replace(first, f"{rid0},{new_val}", 1), encoding="utf-8")
    assert p_st.stat().st_size == len(text.encode("utf-8"))
    logs.clear()
    h5 = PP.get_history(csv_dir, res_dir, m, logs.append)
    assert any("作り直します" in x for x in logs) and json.loads((m / PP.HISTORY_META).read_text(encoding="utf-8"))["signature"] != sig3
    assert PP.load_history_cache(m)[0].set_index(RID).loc[rid0, "ST"] == new_val and h5.rows == h3.rows
    base_path = csv_dir / "全場_タイムM.csv"
    raw = base_path.read_bytes()
    swapped = raw.replace("良".encode("cp932"), "不".encode("cp932"), 1)
    assert len(swapped) == len(raw) and swapped != raw
    base_path.write_bytes(swapped)
    logs.clear()
    PP.get_history(csv_dir, res_dir, m, logs.append)
    assert any("作り直します" in x for x in logs)
    base_path.write_bytes(raw)
    PP.get_history(csv_dir, res_dir, m, logs.append)
    # 行数が印と違う履歴（途中で切れた・入れ替わった）は、元と違うものとして作り直す
    frame = PP.load_history_cache(m)[0]
    import gzip
    (m / PP.HISTORY_FILE).write_bytes(gzip.compress(frame.head(5).to_csv(index=False).encode("utf-8")))
    assert PP.load_history_cache(m)[1] == ""
    logs.clear()
    assert PP.get_history(csv_dir, res_dir, m, logs.append).rows == len(frame) and any("作り直します" in x for x in logs)
    # save=False なら書かない・rebuild=True なら同じ元でも作り直す
    (m / PP.HISTORY_FILE).unlink()
    assert PP.get_history(csv_dir, res_dir, m, save=False) is not None and not (m / PP.HISTORY_FILE).exists()
    logs.clear()
    PP.get_history(csv_dir, res_dir, m, logs.append)
    logs.clear()
    PP.get_history(csv_dir, res_dir, m, logs.append, rebuild=True)
    assert any("書きました" in x for x in logs)
    # 元が無くても（master_csv だけ持ってきた）、履歴のファイルがあれば使う。どちらも無ければ None
    logs.clear()
    h4 = PP.get_history(tmp_path / "nope", tmp_path / "nope2", m, logs.append)
    assert h4.rows == h3.rows and any("前に作った" in x for x in logs)
    assert PP.get_history(tmp_path / "nope", tmp_path / "nope2", tmp_path / "empty") is None
    logs.clear()
    assert PP.get_history(tmp_path / "nope", res_dir, tmp_path / "empty", logs.append) is None      # 結果指数はあるが基本CSVが無い
    assert any("[WARN]" in x and "基本CSV" in x for x in logs)
    # 壊れた履歴・版の違う履歴は使わない
    (m / PP.HISTORY_META).write_text('{"version": 0, "signature": "x"}', encoding="utf-8")
    assert PP.load_history_cache(m) is None
    (m / PP.HISTORY_META).write_text("{", encoding="utf-8")
    assert PP.load_history_cache(m)[1] == ""                                         # 印が読めなければ「元と違う」として作り直す
    (m / PP.HISTORY_FILE).write_bytes(b"broken")
    assert PP.load_history_cache(m) is None
    # 読めない履歴しか無く、作り直す元も無いときは、理由を出す（黙って8指数を落とさない）
    logs.clear()
    assert PP.get_history(tmp_path / "nope", tmp_path / "nope2", m, logs.append) is None
    assert any("[WARN]" in x and PP.HISTORY_FILE in x and "読めません" in x for x in logs)


def test_history_cache_keeps_names_that_cp932_cannot_encode(tmp_path):
    """履歴のファイルは UTF-8（cp932 で書けない文字のある馬名を落とさない。番号の無い基本CSVは馬名で引くので）。"""
    rows = [base_row("20260101", 1, 1, "ホース🐴A"), base_row("20260101", 1, 2, "ホース🐎A"),
            base_row("20260201", 1, 1, "ホース🐴A"), base_row("20260201", 1, 2, "ホース🐎A")]
    raw = pd.DataFrame(rows)
    (tmp_path / "csv_files").mkdir()
    (tmp_path / "result_indices").mkdir()
    raw.to_csv(tmp_path / "csv_files" / "全場_タイムM.csv", index=False, encoding="utf-8-sig")
    (tmp_path / "result_indices" / "SP_a.csv").write_text(f"{rows[0][RID]},80\n{rows[1][RID]},40\n", encoding="utf-8")
    m = tmp_path / "master_csv"
    assert PP.get_history(tmp_path / "csv_files", tmp_path / "result_indices", m) is not None
    frame, _sig = PP.load_history_cache(m)
    assert sorted(frame["馬名"]) == ["ホース🐎A", "ホース🐎A", "ホース🐴A", "ホース🐴A"]        # 結果指数の無い走も履歴に入る
    assert sorted(frame.loc[frame["SP"] != "", "馬名"]) == ["ホース🐎A", "ホース🐴A"]
    comp = PP.compute(PP.target_frame(raw), PP.History(frame))
    assert comp.values["過去SP_3走平均"].tolist() == ["", "", "80", "40"]


def test_base_csv_choice_and_settings_file(tmp_path, monkeypatch):
    d = tmp_path / "csv_files"
    d.mkdir()
    for name in ("主５場（中山、東京、中京、京都、阪神）_タイムM.csv", "主５場（中山、東京、中京、京都、阪神）_対戦M.csv",
                 "ローカル５場（札幌、函館、福島、新潟、小倉）_対戦M.csv", "主５場（中山、東京、中京、京都、阪神）_SAV.csv"):
        (d / name).write_text("x\n", encoding="utf-8")
    assert [p.name for p in PP.base_csv_paths(d)] == ["ローカル５場（札幌、函館、福島、新潟、小倉）_対戦M.csv",
                                                      "主５場（中山、東京、中京、京都、阪神）_タイムM.csv"]
    (d / "全場_対戦M.csv").write_text("x\n", encoding="utf-8")
    assert [p.name for p in PP.base_csv_paths(d)] == ["全場_対戦M.csv"]
    (d / "全場_タイムM.csv").write_text("x\n", encoding="utf-8")
    assert [p.name for p in PP.base_csv_paths(d)] == ["全場_タイムM.csv"] and PP.base_csv_paths(tmp_path / "nope") == []
    # 想定の馬場状態の保存
    p = tmp_path / "s.json"
    assert PP.load_settings(p) == {"baba_turf": "auto", "baba_dirt": "auto", "by_place": {}}
    PP.save_settings("稍重", "不良", p)
    assert PP.load_settings(p) == {"baba_turf": "稍", "baba_dirt": "不", "by_place": {}} and not list(tmp_path.glob("*.part"))
    assert json.loads(p.read_text(encoding="utf-8")) == {"baba_turf": "稍", "baba_dirt": "不", "by_place": {}}      # 4区分で保存
    PP.save_settings("重", "稍・重", p)                                          # 重 は 重 のまま・前の形の 稍・重 もそのまま
    assert PP.load_settings(p) == {"baba_turf": "重", "baba_dirt": "稍・重", "by_place": {}}
    p.write_text('{"baba_turf": "稍・重", "baba_dirt": "稍重"}', encoding="utf-8")       # 前の形のファイル・手で書いた値
    assert PP.load_settings(p) == {"baba_turf": "稍・重", "baba_dirt": "稍", "by_place": {}}
    p.write_text('{"baba_turf": "晴", "baba_dirt": "良"}', encoding="utf-8")
    assert PP.load_settings(p) == {"baba_turf": "auto", "baba_dirt": "良", "by_place": {}}
    p.write_text("[1]", encoding="utf-8")
    assert PP.load_settings(p) == {"baba_turf": "auto", "baba_dirt": "auto", "by_place": {}}
    with pytest.raises(ValueError):
        PP.save_settings("晴", "良", p)
    PP.save_settings("良", "良", p)
    with monkeypatch.context() as m:                    # 書き込みは一時ファイルから置き換える: 置き換えに失敗したら前のまま
        m.setattr(PP.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("満杯")))
        with pytest.raises(OSError):
            PP.save_settings("不", "不", p)
    assert PP.load_settings(p) == {"baba_turf": "良", "baba_dirt": "良", "by_place": {}}
    monkeypatch.setenv("PAST_PERF_SETTINGS", str(tmp_path / "env.json"))
    monkeypatch.setenv("RESULT_INDICES_DIR", str(tmp_path / "res"))
    from shisu import config
    assert config.past_perf_settings_path() == tmp_path / "env.json" and config.result_indices_dir() == tmp_path / "res"
    assert PP.baba_text("auto", "良") == "芝 自動・ダ 良"


# ---------------------------------------------------------------- replace・calc・ingest への組み込み
def make_entries(base: pd.DataFrame, date="20260530", seed=9, baba=None) -> pd.DataFrame:
    """出馬表の形（列名が過去側と違う）。base の馬から2レース。baba を渡すと 馬場状態 の列を付ける。"""
    rng = random.Random(seed)
    rows = []
    for r, (sd, dist, age, cls) in enumerate([("芝", 1600, "3上", "1勝"), ("ダ", 1400, "3歳", "未勝利")], 1):
        for uma, (hid, name) in enumerate(rng.sample(HORSES, 12), 1):
            row = {RID: f"{date}050101{r:02d}{uma:02d}", "場 R": f"東{r}", "Ｒ": str(r), "場所": "東京", "芝ダ": sd,
                   "距離": str(dist), "外回り": "", "クラス": cls, "レース名": f"レース{r}", "年限定": age, "頭": "12",
                   "枠番": str(min(8, (uma + 1) // 2)), "馬番": str(uma), "馬名S": name, "騎手": f"騎手{uma}",
                   "マイニング値": str(rng.randint(40, 90)), "マイニング順位": str(uma)}
            if baba is not None:
                row["馬場状態"] = baba
            rows.append(row)
    return pd.DataFrame(rows)


def entries_oracle(base, results, ent, kind, n, how, baba_turf="auto", baba_dirt="auto", baba_by_place=None):
    """出馬表の行を過去側の列名に直して、oracle にかける（末尾に足して、その部分だけ返す）。"""
    add = pd.DataFrame({RID: ent[RID], "距離": ent["芝ダ"] + ent["距離"], "馬場状態": ent.get("馬場状態", ""), "馬名": ent["馬名S"],
                        "着順": "", "クラス名": ent["クラス"], "年齢限定": ent["年限定"], "場所": ent["場所"]})
    both = pd.concat([base[[RID, "距離", "馬場状態", "馬名", "着順", "クラス名", "年齢限定", "場所"]], add], ignore_index=True)
    return oracle(both, results, kind, n, how, baba_turf, baba_dirt, baba_by_place)[len(base):]


@pytest.fixture(scope="module")
def monkeypatch_module():
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


@pytest.fixture(scope="module")
def site(tmp_path_factory, monkeypatch_module):
    """基本CSV・結果指数・出馬表を置いて replace まで回した場所。"""
    root = tmp_path_factory.mktemp("pastperf")
    monkeypatch_module.setenv("SHISU_BASE_DIR", str(root))
    for k in ("RESULT_INDICES_DIR", "PAST_PERF_SETTINGS", "SHISU_EXT_DIR", "DB_PATH"):
        monkeypatch_module.delenv(k, raising=False)
    base, sp, st = make_base()
    write_sources(root, base, sp, st)
    (root / "entries_in").mkdir()
    make_entries(base).to_csv(root / "entries_in" / "shisu_20260530_1.csv", index=False, encoding="cp932")
    import replace_csv_ver3
    assert replace_csv_ver3.main(["--clean"]) == 0
    return root, base, sp, st


def read_master(root, indicator):
    return pd.read_csv(root / "master_csv" / f"master_全場_{indicator}.csv.gz", encoding="cp932", dtype=str, keep_default_na=False)


def test_replace_writes_eight_masters_from_earlier_runs_only(site):
    root, base, sp, st = site
    assert (root / "master_csv" / PP.HISTORY_FILE).exists() and (root / "master_csv" / PP.HISTORY_META).exists()
    time_m = read_master(root, "タイムM")
    for name, (kind, n, how) in PP.INDICATORS.items():
        m = read_master(root, name)
        assert len(m) == len(base) == len(time_m) and (m["指数名"] == name).all() and (m["地域"] == "全場").all()
        want = dict(zip(base[RID], oracle(base, sp if kind == "SP" else st, kind, n, how)))
        got = dict(zip(m[RID], m["指数"]))
        assert {k: (v if v != "" else "0") for k, v in want.items()} == got, name            # 対象の走が無い馬は 0
        # 0（欠損）の馬は順位なし。欠損が2頭以上のレースは、その指数では使わない（台帳の zero_missing の決まり）
        ran = ~m["着順"].isin(["取消", "除外"])
        zero = (m["指数"] == "0") & ran
        per_race = zero.groupby(m["レースID(新/馬番無)"]).transform("sum")
        assert ((m["指数有効"] == "1") == (ran & ~zero & (per_race < 2))).all(), name
        ok = m[m["指数有効"] == "1"]
        assert len(ok) > 300 and (ok["順位"] != "").all() and (m.loc[zero, "順位"] == "").all()
        # 順位は値から（大きいほど上。同じ値は同じ順位）。基本CSVの タイムM の順位は使わない
        for _rid, g in list(ok.groupby("レースID(新/馬番無)"))[:25]:
            v = g["指数"].astype(float)
            assert g["順位"].astype(int).tolist() == v.rank(ascending=False, method="min").astype(int).tolist()
        assert (m["指数順位_元"] == "").all()
        # その馬の最初の走には値が無い（そのレースの結果を使っていない）
        first = m.sort_values(RID).groupby("馬名").head(1)
        assert (first["指数"] == "0").all()
    # 22条件・キーの部品は タイムM の master と同じ（同じ基本CSVの行）
    m = read_master(root, "過去SP_3走平均")
    for c in ("場所", "芝・ダ", "距離", "クラス名", "騎手", "着順", "単勝オッズ", "間隔帯", "距離帯"):
        assert m[c].tolist() == time_m[c].tolist(), c
    from shisu import drill
    assert drill.find_master("全場", "過去ST_5走最高").name == "master_全場_過去ST_5走最高.csv.gz"


def test_replace_precedence_and_switches(site, tmp_path, monkeypatch, capsys):
    root, base, sp, st = site
    import replace_csv_ver3 as R
    out = tmp_path / "m"
    # --no-past-perf: 8指数を作らない（履歴は、近5走の条件のために書く）
    assert R.main(["--master-dir", str(out), "--no-past-perf"]) == 0
    assert sorted(p.name for p in out.glob("master_*")) == ["master_全場_タイムM.csv.gz"] and (out / PP.HISTORY_FILE).exists()
    assert "master は作りません" not in capsys.readouterr().out                      # ext のファイルが無ければ、何も言わない
    # 結果指数のフォルダが空・無い: 作らない
    out2 = tmp_path / "m2"
    assert R.main(["--master-dir", str(out2), "--result-dir", str(tmp_path / "nope")]) == 0
    assert sorted(p.name for p in out2.glob("master_*")) == ["master_全場_タイムM.csv.gz"]
    # ext_indices/past_sp_st（/ingest の出力）があっても、過去側は計算した値。csv_files に同じ名前のファイルがあれば、そちら
    ext = tmp_path / "ext" / "past_sp_st" / "past_sp_avg3"
    ext.mkdir(parents=True)
    (ext / "20240302_past_sp_avg3.csv").write_text("".join(f"{r},999\n" for r in base[RID]), encoding="utf-8")
    csv2 = tmp_path / "csv_files"
    csv2.mkdir()
    base.to_csv(csv2 / "全場_タイムM.csv", index=False, encoding="cp932")
    own = base.copy()
    own["指数"] = "77"
    own.loc[own["馬番"] == "1", "指数"] = "88"
    own.to_csv(csv2 / "全場_過去ST_5走最高.csv", index=False, encoding="cp932")
    out3 = tmp_path / "m3"
    capsys.readouterr()
    assert R.main(["--csv-dir", str(csv2), "--master-dir", str(out3), "--ext-dir", str(tmp_path / "ext"), "--no-raw-merge"]) == 0
    log = capsys.readouterr().out
    assert "過去SP_3走平均: 過去走の結果指数から計算した値を使います（ext_indices のファイルは使いません）" in log
    assert "全場_過去ST_5走最高: csv_files のファイルを使います（過去走の結果指数からは計算しません）" in log
    m = pd.read_csv(out3 / "master_全場_過去SP_3走平均.csv.gz", encoding="cp932", dtype=str, keep_default_na=False)
    assert "999" not in set(m["指数"]) and m["指数"].tolist() == read_master(root, "過去SP_3走平均")["指数"].tolist()
    own_m = pd.read_csv(out3 / "master_全場_過去ST_5走最高.csv.gz", encoding="cp932", dtype=str, keep_default_na=False)
    assert set(own_m["指数"]) == {"77", "88"}
    assert len(list(out3.glob("master_全場_過去*.csv.gz"))) == 8
    # ext_indices/past_sp_st のファイル（想定の馬場で出した出馬表用の値）は、過去側ではどの場合も使わない（2026-11-23〜）:
    # 結果指数が無い・--no-past-perf のときは、8指数の master を作らない（csv_files に置いた同じ名前のファイルは今までどおり）
    for n, extra, why in ((4, ["--result-dir", str(tmp_path / "nope")], "結果指数（result_indices/）が無い"),
                          (8, ["--no-past-perf"], "--no-past-perf が指定されている")):
        out4 = tmp_path / f"m{n}"
        capsys.readouterr()
        assert R.main(["--csv-dir", str(csv2), "--master-dir", str(out4), "--ext-dir", str(tmp_path / "ext"), "--no-raw-merge",
                       *extra]) == 0
        log = capsys.readouterr().out
        assert f"[WARN] 過去SP_3走平均: {why}ので、過去SP・ST の8指数の master は作りません" in log
        assert "過去側では使いません" in log
        assert sorted(p.name for p in out4.glob("master_全場_過去*")) == ["master_全場_過去ST_5走最高.csv.gz"]   # csv_files の分だけ
        assert (out4 / "master_全場_タイムM.csv.gz").exists()
    # 同じプロセスで、結果指数を足してもう一度回すと、新しい値の master になる（前の実行の計算を使い回さない）
    res2 = tmp_path / "res2"
    res2.mkdir()
    for p in (root / "result_indices").iterdir():
        (res2 / p.name).write_bytes(p.read_bytes())
    out6 = tmp_path / "m6"
    assert R.main(["--master-dir", str(out6), "--result-dir", str(res2)]) == 0
    before = pd.read_csv(out6 / "master_全場_過去SP_5走最高.csv.gz", encoding="cp932", dtype=str, keep_default_na=False)
    assert before["指数"].tolist() == read_master(root, "過去SP_5走最高")["指数"].tolist()
    (res2 / "spz_all.csv").write_text("".join(f"{r},101\n" for r in base[RID]), encoding="utf-8")     # 全部の走を 101 に
    assert R.main(["--master-dir", str(out6), "--result-dir", str(res2)]) == 0
    after = pd.read_csv(out6 / "master_全場_過去SP_5走最高.csv.gz", encoding="cp932", dtype=str, keep_default_na=False)
    assert set(after["指数"]) == {"0", "101"} and (after["指数"] == "101").sum() >= (before["指数"] != "0").sum()
    # 履歴を作る基本CSVが読めなくても、ほかの master は作る（8指数だけ作らず、終了コード1）
    csv3 = tmp_path / "csv3"
    csv3.mkdir()
    (csv3 / "全場_タイムM.csv").write_bytes(b"")
    base.to_csv(csv3 / "東京_対戦M.csv", index=False, encoding="cp932")
    out7 = tmp_path / "m7"
    capsys.readouterr()
    assert R.main(["--csv-dir", str(csv3), "--master-dir", str(out7), "--no-raw-merge", "--no-ext"]) == 1
    log = capsys.readouterr().out
    assert "[ERROR] 過去SP・ST の履歴: " in log and "過去SP・ST の8指数は作りません" in log
    assert [p.name for p in out7.glob("master_*")] == ["master_東京_対戦M.csv.gz"]
    # そのとき ext_indices/past_sp_st にファイルがあっても、想定の馬場の値で master を作らない（結果指数はある）
    out9 = tmp_path / "m9"
    assert R.main(["--csv-dir", str(csv3), "--master-dir", str(out9), "--no-raw-merge", "--ext-dir", str(tmp_path / "ext")]) == 1
    log = capsys.readouterr().out
    assert "[WARN] 過去SP_3走平均: 過去走の履歴を作れなかったので、過去SP・ST の8指数の master は作りません" in log
    assert [p.name for p in out9.glob("master_*")] == ["master_東京_対戦M.csv.gz"]
    # 並列でも同じ master
    out5 = tmp_path / "m5"
    assert R.main(["--master-dir", str(out5), "--workers", "2"]) == 0
    for name in PP.INDICATORS:
        assert (out5 / f"master_全場_{name}.csv.gz").read_bytes() == (root / "master_csv" / f"master_全場_{name}.csv.gz").read_bytes()


def read_merged(root):
    return pd.read_csv(root / "entries_out" / "entries_merged_hensachi.csv", encoding="cp932", dtype=str, keep_default_na=False)


def test_full_rebuild_recomputes_from_the_confirmed_going(tmp_path, monkeypatch, capsys):
    """フルリビルド（replace）は、週末に想定の馬場で出したもの（ext_indices/past_sp_st/ のファイル・past_perf_settings.json・
    entries_out/past_perf_baba.json）に左右されず、基本CSV（raw_csv/ を統合したあとの csv_files/）の確定した 馬場状態 と
    result_indices/ から、全レースの 過去SP・ST の8指数を計算し直す（週末の想定とのズレが、ここで解消される）。"""
    import calc_entry_hensachi as C
    import replace_csv_ver3 as R
    root = tmp_path / "site"
    monkeypatch.setenv("SHISU_BASE_DIR", str(root))
    for k in ("RESULT_INDICES_DIR", "PAST_PERF_SETTINGS", "SHISU_EXT_DIR", "DB_PATH"):
        monkeypatch.delenv(k, raising=False)
    base, sp, st = make_base(seed=8, days=40)
    last = base[RID].str[:8].max()
    week = base[RID].str[:8] == last                                  # 今週のレース（週末の時点では結果も確定の馬場も無い）
    old, new_rows = base[~week].reset_index(drop=True), base[week].reset_index(drop=True)
    new_rows = new_rows.assign(年齢限定="3上", クラス名="1勝")        # 古馬戦（馬場状態で段階①の走が変わる）
    full = pd.concat([old, new_rows], ignore_index=True)
    write_sources(root, old, {k: v for k, v in sp.items() if k[:8] != last}, {k: v for k, v in st.items() if k[:8] != last})

    # --- 週末: 出馬表（馬場状態の列なし）を、想定の馬場「不」で計算する。/ingest の出力のつもりで ext_indices にも置く
    ent = pd.DataFrame({RID: new_rows[RID], "場 R": "東" + new_rows[RID].str[14:16], "Ｒ": new_rows[RID].str[14:16].str.lstrip("0"),
                        "場所": new_rows["場所"], "芝ダ": new_rows["距離"].str[0], "距離": new_rows["距離"].str[1:], "外回り": "",
                        "クラス": "1勝", "レース名": "レース", "年限定": "3上", "頭": "12", "枠番": new_rows["枠番"],
                        "馬番": new_rows["馬番"], "馬名S": new_rows["馬名"], "騎手": new_rows["騎手"],
                        "マイニング値": new_rows["指数"], "マイニング順位": new_rows["指数順位"]})
    (root / "entries_in").mkdir()
    ent.to_csv(root / "entries_in" / f"shisu_{last}_1.csv", index=False, encoding="cp932")
    assert R.main(["--clean"]) == 0
    assert C.main(["--merge-only", "--clean", "--baba-turf", "不", "--baba-dirt", "不"]) == 0
    weekend = read_merged(root).set_index(RID)
    assert json.loads((root / "entries_out" / PP.USED_BABA_FILE).read_text(encoding="utf-8")) == {"baba_turf": "不", "baba_dirt": "不", "by_place": {}}
    # /ingest で選んだ想定（calc の既定）と calc の記録。場所別の想定も置く（replace はどれも読まない）
    by_place = {p: {"turf": "良", "dirt": "良"} for p in PP.JRA_PLACES}
    PP.save_settings("不", "不", by_place=by_place)
    PP.save_used_baba(root / "entries_out", "不", "不", by_place)
    for name, key in PP.KEYS.items():                                  # 想定の馬場の値と、過去のレースへのでたらめな値
        d = root / "ext_indices" / "past_sp_st" / key
        d.mkdir(parents=True)
        (d / f"{last}_{key}.csv").write_text("".join(f"{r},{v}\n" for r, v in weekend[name].items() if v != "0"), encoding="cp932")
        (d / f"20240302_{key}.csv").write_text("".join(f"{r},999\n" for r in old[RID]), encoding="cp932")
    settings_before = (root / "past_perf_settings.json").read_bytes()

    # --- 翌週: 確定した 馬場状態 の入った今週ぶんの基本CSV（raw_csv/）と結果指数を足して、フルリビルド
    (root / "raw_csv").mkdir()
    new_rows.to_csv(root / "raw_csv" / "追加_タイムM.csv", index=False, encoding="cp932")
    (root / "result_indices" / f"SP_{last}.csv").write_text("".join(f"{k},{v}\n" for k, v in sp.items() if k[:8] == last),
                                                            encoding="utf-8")
    capsys.readouterr()
    assert R.main(["--clean"]) == 0
    log = capsys.readouterr().out
    assert "過去走の結果指数から計算した値を使います（ext_indices のファイルは使いません）" in log
    assert all(n in log for n in PP.INDICATORS) and "古馬戦は3走以上そろう最初の段階" in log
    merged = pd.read_csv(root / "csv_files" / "全場_タイムM.csv", encoding="cp932", dtype=str, keep_default_na=False)
    assert len(merged) == len(full) and (root / "raw_csv" / "merged_done" / "追加_タイムM.csv").exists()
    results = {"SP": sp, "ST": {k: v for k, v in st.items() if k[:8] != last}}
    fixed = 0
    for name, (kind, n, how) in PP.INDICATORS.items():
        m = read_master(root, name)
        got = dict(zip(m[RID], m["指数"]))
        want = dict(zip(full[RID], oracle(full, results[kind], kind, n, how)))             # 確定の馬場状態（基本CSVの列）で
        assert got == {k: (v or "0") for k, v in want.items()}, name
        assert "999" not in set(m["指数"])                                                 # ext のファイルの値は1つも入らない
        assumed = dict(zip(full[RID], oracle(full, results[kind], kind, n, how, baba_turf="不", baba_dirt="不")))
        assert all(weekend.loc[r, name] == (assumed[r] or "0") for r in new_rows[RID])     # 週末の値は想定「不」での値だった
        fixed += sum(weekend.loc[r, name] != got[r] for r in new_rows[RID])
    assert fixed > 20                                                                      # 想定と確定で違っていた馬が、確定の値になった
    assert (root / "past_perf_settings.json").read_bytes() == settings_before              # replace は設定を読まない・書かない
    assert json.loads((root / "entries_out" / PP.USED_BABA_FILE).read_text(encoding="utf-8"))["baba_turf"] == "不"

    # --- 想定のファイルを全部消して作り直しても、8本の master は同じバイト列（影響を受けていない）
    snap = {n: (root / "master_csv" / f"master_全場_{n}.csv.gz").read_bytes() for n in PP.INDICATORS}
    import shutil
    shutil.rmtree(root / "ext_indices")
    (root / "past_perf_settings.json").unlink()
    (root / "entries_out" / PP.USED_BABA_FILE).unlink()
    assert R.main(["--clean"]) == 0
    assert {n: (root / "master_csv" / f"master_全場_{n}.csv.gz").read_bytes() for n in PP.INDICATORS} == snap
    # 設定ファイル・環境変数で別の想定を置いても同じ
    PP.save_settings("良", "稍・重", by_place={"東京": {"turf": "不", "dirt": "不"}, "中山": {"turf": "不", "dirt": "不"}})
    PP.save_used_baba(root / "entries_out", "良", "良", {"東京": {"turf": "不"}})
    monkeypatch.setenv("PAST_PERF_SETTINGS", str(root / "past_perf_settings.json"))
    assert R.main(["--clean"]) == 0
    assert {n: (root / "master_csv" / f"master_全場_{n}.csv.gz").read_bytes() for n in PP.INDICATORS} == snap


def test_calc_attaches_the_eight_indices_with_the_assumed_going(site, capsys, monkeypatch):
    root, base, sp, st = site
    import calc_entry_hensachi as C
    ent = make_entries(base)
    capsys.readouterr()
    assert C.main(["--merge-only", "--clean"]) == 0
    log = capsys.readouterr().out
    assert "過去SP・ST: 想定の馬場状態 芝 自動・ダ 自動・24 頭" in log and "想定の馬場状態は 既定 から" in log
    assert "外部指数 過去SP_3走平均 を 過去走の結果指数から計算して付けました（値のある馬" in log
    out = read_merged(root)
    for name, (kind, n, how) in PP.INDICATORS.items():
        want = entries_oracle(base, sp if kind == "SP" else st, ent, kind, n, how)
        assert out[name].tolist() == [v or "0" for v in want], name
        for sfx in ("_偏差値", "_偏差値帯", "_順位", "_順位帯_s1", "_順位帯_s2"):
            assert name + sfx in out.columns
    r1 = out[out["Ｒ"] == "1"]
    v = r1["過去SP_3走平均"].astype(float)
    if (v == 0).sum() < 2:                                                    # 欠損が2頭以上ならそのレースは使わない
        ok = r1[v != 0]
        assert ok["過去SP_3走平均_順位"].astype(int).tolist() == v[v != 0].rank(ascending=False, method="min").astype(int).tolist()
    # ext_indices/past_sp_st（/ingest の出力）に同じ馬の値があっても、計算した値を使う（全部の計算でも、--indicators の差し替えでも）
    ext = root / "ext_indices" / "past_sp_st" / "past_sp_avg3"
    ext.mkdir(parents=True)
    (ext / "20260530_past_sp_avg3.csv").write_text("".join(f"{r},999\n" for r in ent[RID]), encoding="utf-8")
    assert C.main(["--merge-only", "--clean"]) == 0
    assert read_merged(root)["過去SP_3走平均"].tolist() == out["過去SP_3走平均"].tolist()
    assert C.main(["--indicators", "過去SP_3走平均"]) == 0
    assert read_merged(root)["過去SP_3走平均"].tolist() == out["過去SP_3走平均"].tolist()
    assert C.main(["--merge-only", "--clean", "--no-past-perf"]) == 0             # 計算しないときは ext のファイルの値
    assert set(read_merged(root)["過去SP_3走平均"]) == {"999"}
    import shutil
    shutil.rmtree(root / "ext_indices")
    capsys.readouterr()
    # 想定の馬場状態を指定（芝・ダ 別）
    assert C.main(["--merge-only", "--clean", "--baba-turf", "良", "--baba-dirt", "不良"]) == 0
    log = capsys.readouterr().out
    assert "想定の馬場状態 芝 良・ダ 不・24 頭" in log and "想定の馬場状態は 引数 から" in log
    out2 = read_merged(root)
    want = entries_oracle(base, sp, ent, "SP", 3, "avg", "良", "不")
    assert out2["過去SP_3走平均"].tolist() == [v or "0" for v in want]
    assert out2["過去SP_3走平均"].tolist() != out["過去SP_3走平均"].tolist()          # 芝の古馬戦は ① の走に変わる
    # 3歳限定のレース（ダ）も、想定の馬場で段階①の走が変わる（2026-11-23〜。それまでは無条件で全走だった）
    assert out2[out2["Ｒ"] == "2"]["過去SP_3走平均"].tolist() != out[out["Ｒ"] == "2"]["過去SP_3走平均"].tolist()
    assert C.main(["--merge-only", "--clean", "--baba-turf", "良"]) == 0                # ダの想定なしなら、3歳限定のレースは既定と同じ
    assert read_merged(root)[out["Ｒ"] == "2"]["過去SP_3走平均"].tolist() == out[out["Ｒ"] == "2"]["過去SP_3走平均"].tolist()
    capsys.readouterr()
    # 省いたほうは設定ファイル（/ingest の画面で選んだ値）
    PP.save_settings("稍・重", "auto")
    assert C.main(["--merge-only", "--clean"]) == 0
    log = capsys.readouterr().out
    assert "想定の馬場状態 芝 稍・重・ダ 自動" in log and "想定の馬場状態は 設定ファイル・既定 から" in log
    want = entries_oracle(base, sp, ent, "SP", 3, "avg", "稍・重")
    assert read_merged(root)["過去SP_3走平均"].tolist() == [v or "0" for v in want]
    assert C.main(["--merge-only", "--clean", "--baba-turf", "auto"]) == 0             # 引数が設定ファイルより先
    assert read_merged(root)["過去SP_3走平均"].tolist() == out["過去SP_3走平均"].tolist()
    (root / "past_perf_settings.json").unlink()
    # 知らない値は終了コード2（何も書かない）
    assert C.main(["--merge-only", "--baba-turf", "晴"]) == 2
    # --no-past-perf: 付けない。--mining-only: 履歴を読まない（ほかの指数の列は前のまま）
    assert C.main(["--merge-only", "--clean", "--no-past-perf"]) == 0
    assert not any(c.startswith("過去") for c in read_merged(root).columns)
    assert C.main(["--merge-only", "--clean"]) == 0
    capsys.readouterr()
    monkeypatch.setattr(PP, "get_history", lambda *a, **k: (_ for _ in ()).throw(AssertionError("履歴を読んだ")))
    assert C.main(["--mining-only"]) == 0
    assert read_merged(root)["過去SP_3走平均"].tolist() == out["過去SP_3走平均"].tolist()
    monkeypatch.undo()
    # --indicators で 過去SP の1指数だけ差し替える（想定の馬場状態を変えて）
    monkeypatch.setenv("SHISU_BASE_DIR", str(root))
    assert C.main(["--indicators", "過去SP_3走平均", "--baba-turf", "良", "--baba-dirt", "不"]) == 0
    part = read_merged(root)
    assert part["過去SP_3走平均"].tolist() == out2["過去SP_3走平均"].tolist()
    assert part["過去SP_3走平均_順位"].tolist() == out2["過去SP_3走平均_順位"].tolist()
    assert part["過去SP_5走平均"].tolist() == out["過去SP_5走平均"].tolist()             # ほかの指数は前のまま
    assert C.main(["--merge-only", "--clean"]) == 0


def test_entries_side_agrees_with_the_past_side_for_the_same_race(site, tmp_path, monkeypatch):
    """過去の1開催日を出馬表の形にして計算すると、master（過去側）と値・順位・偏差値・帯が同じ（同じ馬場状態なら）。"""
    root, base, sp, st = site
    import calc_entry_hensachi as C
    date = sorted(base[RID].str[:8].unique())[-3]
    day = base[base[RID].str[:8] == date]
    ent = pd.DataFrame({RID: day[RID], "場 R": "東" + day[RID].str[14:16].astype(int).astype(str), "Ｒ": day[RID].str[14:16],
                        "場所": day["場所"], "芝ダ": day["距離"].str[0], "距離": day["距離"].str[1:], "外回り": "",
                        "クラス": day["クラス名"], "レース名": "", "年限定": day["年齢限定"], "頭": "12", "枠番": day["枠番"],
                        "馬番": day["馬番"], "馬名S": day["馬名"], "騎手": day["騎手"], "馬場状態": day["馬場状態"],
                        "血統登録番号": day["血統登録番号"], "マイニング値": day["指数"], "マイニング順位": day["指数順位"]})
    ent = ent[~day["着順"].isin(["取消", "除外"]).to_numpy()]                    # 過去側は取消・除外の馬を計算に入れない
    ein, eout = tmp_path / "in", tmp_path / "out"
    ein.mkdir()
    ent.to_csv(ein / "e.csv", index=False, encoding="cp932")
    assert C.main(["--in-dir", str(ein), "--out-dir", str(eout), "--merge-only"]) == 0
    got = pd.read_csv(eout / "entries_merged_hensachi.csv", encoding="cp932", dtype=str, keep_default_na=False).set_index(RID)
    n_checked = 0
    for name in PP.INDICATORS:
        m = read_master(root, name).set_index(RID).loc[got.index]
        assert got[name].tolist() == m["指数"].tolist(), name
        ok = m["指数有効"] == "1"
        n_checked += int(ok.sum())
        for a, b in ((f"{name}_順位", "順位"), (f"{name}_偏差値", "偏差値"), (f"{name}_偏差値帯", "偏差値帯"), (f"{name}_順位帯_s1", "順位帯_s1")):
            assert got.loc[ok.to_numpy(), a].tolist() == m.loc[ok, b].tolist(), (name, a)
        assert (got.loc[~ok.to_numpy(), f"{name}_順位帯_s1"] == "").all()             # 過去側で使わないレース・馬は、出馬表側でも帯なし
    assert n_checked > 100


def test_calc_rebuilds_a_stale_history_and_works_from_the_cache_alone(site, tmp_path, capsys):
    root, base, sp, st = site
    import calc_entry_hensachi as C
    ent = make_entries(base)
    ein = tmp_path / "in"
    ein.mkdir()
    ent.to_csv(ein / "e.csv", index=False, encoding="cp932")
    master = tmp_path / "master"
    master.mkdir()
    for f in (PP.HISTORY_FILE, PP.HISTORY_META):
        (master / f).write_bytes((root / "master_csv" / f).read_bytes())
    # 履歴のファイルだけ（基本CSV・結果指数の無い場所）でも計算できる
    args = ["--in-dir", str(ein), "--out-dir", str(tmp_path / "o1"), "--merge-only", "--master-dir", str(master)]
    assert C.main(args + ["--csv-dir", str(tmp_path / "nope"), "--result-dir", str(tmp_path / "nope")]) == 0
    a = pd.read_csv(tmp_path / "o1" / "entries_merged_hensachi.csv", encoding="cp932", dtype=str, keep_default_na=False)
    assert a["過去SP_3走平均"].tolist() == [v or "0" for v in entries_oracle(base, sp, ent, "SP", 3, "avg")]
    assert "前に作った" in capsys.readouterr().out
    # 結果指数が増えたら（先週の結果を足した）、履歴を作り直して新しい値で計算する
    res = tmp_path / "res"
    res.mkdir()
    for p in (root / "result_indices").iterdir():
        (res / p.name).write_bytes(p.read_bytes())
    target = ent["馬名S"].iloc[12]                                                   # 3歳限定のレースの馬
    last = base[base["馬名"] == target].sort_values(RID).iloc[-1][RID]
    (res / "spz_fix.csv").write_text(f"{last},100.5\n", encoding="utf-8")           # その馬の最後の走の値を上書き（名前の順で後のファイルが優先）
    sp2 = {**sp, last: 100.5}
    assert C.main(args[:3] + [str(tmp_path / "o2"), "--merge-only", "--master-dir", str(master), "--result-dir", str(res)]) == 0
    assert "作り直します" in capsys.readouterr().out
    b = pd.read_csv(tmp_path / "o2" / "entries_merged_hensachi.csv", encoding="cp932", dtype=str, keep_default_na=False)
    assert b["過去SP_5走最高"].tolist() == [v or "0" for v in entries_oracle(base, sp2, ent, "SP", 5, "max")]
    assert b["過去SP_5走最高"].iloc[12] == "100.5" and a["過去SP_5走最高"].iloc[12] != "100.5"
    # 結果指数も履歴も無ければ、8指数の列は付かない（ほかの処理はそのまま）
    assert C.main(args[:3] + [str(tmp_path / "o3"), "--merge-only", "--master-dir", str(tmp_path / "none"),
                              "--csv-dir", str(tmp_path / "nope"), "--result-dir", str(tmp_path / "nope")]) == 0
    c = pd.read_csv(tmp_path / "o3" / "entries_merged_hensachi.csv", encoding="cp932", dtype=str, keep_default_na=False)
    assert not any(col.startswith("過去") for col in c.columns) and "タイムM_順位" in c.columns


def test_ingest_source_writes_target_files_copies_to_ext_and_saves_the_going(site, tmp_path):
    root, base, sp, st = site
    from shisu.ingest import IngestRequest, SOURCES, common, run_ingest, validate
    assert "past" in SOURCES and not SOURCES["past"].scrape and SOURCES["past"].needs == "base"
    assert any("ベースCSV" in e for e in validate(IngestRequest(sources=["past"])))
    assert any("想定馬場状態（芝）" in e for e in validate(IngestRequest(sources=["past"], base_paths=[tmp_path], baba_turf="晴")))
    ent = make_entries(base)
    path = root / "entries_in" / "shisu_20260530_1.csv"
    logs = []
    ext = tmp_path / "ext"
    req = IngestRequest(sources=["past"], base_paths=[path], ext_dir=ext, baba_turf="良", baba_dirt="稍重")
    res = run_ingest(req, tmp_path / "out", logs.append)["past"]
    assert isinstance(res, common.Outputs), logs
    for name, key in PP.KEYS.items():
        kind, n, how = PP.INDICATORS[name]
        want = entries_oracle(base, sp if kind == "SP" else st, ent, kind, n, how, "良", "稍・重")
        f = tmp_path / "out" / "past_sp_st" / key / f"20260530_{key}.csv"
        got = pd.read_csv(f, encoding="cp932", dtype=str, keep_default_na=False)
        assert list(got.columns) == [RID, "ワーク1"] and got[RID].tolist() == ent[RID].tolist() and got["ワーク1"].tolist() == want
        assert (tmp_path / "out" / "past_sp_st" / key / f"shisu_20260530_1_{key}_merged.csv").exists()
        assert (ext / "past_sp_st" / key / f"20260530_{key}.csv").read_bytes() == f.read_bytes()      # ext_indices にも
    assert len(res.ext_files) == 8 and any("想定の馬場状態 芝 良・ダ 稍・24 頭" in m for m in logs)
    assert PP.load_settings() == {"baba_turf": "良", "baba_dirt": "稍", "by_place": {}} and any("past_perf_settings.json に保存" in n for n in res.notes)
    # 置いたファイルは ext_indices の形式A として、その指数に振り分けられる
    sources, skipped = ext_indices.discover(ext, log=lambda m: None)
    assert set(sources) == set(PP.INDICATORS) and not skipped
    look = ext_indices.load_source(sources["過去SP_3走平均"], log=lambda m: None)
    assert look.values[ent[RID].iloc[0]] == entries_oracle(base, sp, ent, "SP", 3, "avg", "良", "稍・重")[0]
    (root / "past_perf_settings.json").unlink()
    # 馬名の無いベースCSV・結果指数の無い場所は、この取得元だけ失敗（理由つき）
    thin = tmp_path / "thin.csv"
    ent[[RID, "枠番", "馬番"]].to_csv(thin, index=False, encoding="cp932")
    out = run_ingest(IngestRequest(sources=["past"], base_paths=[thin]), tmp_path / "out2", logs.append)["past"]
    assert isinstance(out, str) and "馬名" in out
    assert not (root / "past_perf_settings.json").exists()                          # 失敗した実行は想定の馬場状態を保存しない
    assert any("想定馬場状態（ダ）" in e for e in validate(IngestRequest(sources=["past"], base_paths=[path], baba_dirt="晴")))
    import ingest as cli
    assert cli.main(["--sources", "past", "--base", str(path), "--baba-turf", "不", "--out", str(tmp_path / "cli"),
                     "--run-id", "r1", "--no-ext-copy"]) == 0
    assert PP.load_settings() == {"baba_turf": "不", "baba_dirt": "auto", "by_place": {}}
    assert cli.main(["--sources", "past", "--base", str(path), "--out", str(tmp_path / "cli"), "--run-id", "r2",
                     "--no-ext-copy"]) == 0
    assert PP.load_settings() == {"baba_turf": "不", "baba_dirt": "auto", "by_place": {}}             # 省いたら前に保存した値
    a = (tmp_path / "cli" / "r1" / "past_sp_st" / "past_sp_avg3" / "20260530_past_sp_avg3.csv").read_bytes()
    assert a == (tmp_path / "cli" / "r2" / "past_sp_st" / "past_sp_avg3" / "20260530_past_sp_avg3.csv").read_bytes()
    assert cli.main(["--sources", "past", "--base", str(path), "--baba-turf", "晴", "--out", str(tmp_path / "cli")]) == 2
    (root / "past_perf_settings.json").unlink()


def read_target(path):
    return pd.read_csv(path, encoding="cp932", dtype=str, keep_default_na=False)


def test_ingest_source_with_mixed_bases_reruns_and_failures(site, tmp_path, monkeypatch):
    root, base, sp, st = site
    from shisu.ingest import IngestRequest, common, run_ingest
    settings = root / "past_perf_settings.json"
    assert not settings.exists()
    ent = make_entries(base)
    ent.loc[ent["Ｒ"] == "2", "クラス"] = "1勝"            # 3歳限定の1勝クラス（年限定 の列でしか見分けられない）

    def run_past(paths, out, **kw):
        logs = []
        res = run_ingest(IngestRequest(sources=["past"], base_paths=list(paths), **kw), tmp_path / out, logs.append)["past"]
        return res, logs

    def target(out, key="past_sp_avg3"):
        return read_target(tmp_path / out / "past_sp_st" / key / f"20260530_{key}.csv")

    def csv(df, name):
        df.to_csv(tmp_path / name, index=False, encoding="cp932")
        return tmp_path / name
    want = entries_oracle(base, sp, ent, "SP", 3, "avg")
    want_st = entries_oracle(base, st, ent, "ST", 5, "max")
    # (1) 列の名前が違う2本のベースCSV（馬名／馬名S・年齢限定／年限定・芝・ダ／芝ダ）: どちらの行も自分の列から読む
    a = csv(ent[ent["Ｒ"] == "1"].rename(columns={"馬名S": "馬名", "年限定": "年齢限定", "芝ダ": "芝・ダ"}), "a.csv")
    b = csv(ent[ent["Ｒ"] == "2"], "b.csv")
    res, logs = run_past([a, b], "o1")
    assert isinstance(res, common.Outputs), logs
    got = target("o1")
    assert got[RID].tolist() == ent[RID].tolist() and got["ワーク1"].tolist() == want
    assert target("o1", "past_st_max5")["ワーク1"].tolist() == want_st
    assert sum(v != "" for v in want[12:]) >= 6                                      # 2本目の行にも値が付いている
    assert not any("年齢限定（年限定）の列が無い" in m for m in logs)
    # (2) レース単位（16桁）の レースID(新): 馬番を付けた18桁で書く（1レース1頭に潰さない）
    e16 = ent.copy()
    e16[RID] = e16[RID].str[:16]
    res, logs = run_past([csv(e16, "e16.csv")], "o2")
    assert isinstance(res, common.Outputs), logs
    got = target("o2")
    assert got[RID].tolist() == ent[RID].tolist() and got["ワーク1"].tolist() == want
    settings.unlink()
    # (3) ext_indices へのコピー: 今回のファイルにある馬は空欄でも今回の値（前の値を残さない）。今回に無い馬は残す
    new_rid, other = "202605300501010113", "202605300501010399"
    plus = pd.concat([ent, pd.DataFrame([{**ent.iloc[0].to_dict(), RID: new_rid, "馬番": "13", "馬名S": "ハジメテノウマ"}])],
                     ignore_index=True)
    ext = tmp_path / "ext"
    old = ext / "past_sp_st" / "past_sp_avg3" / "20260530_past_sp_avg3.csv"
    old.parent.mkdir(parents=True)
    old.write_text(f"{RID},ワーク1\n" + "".join(f"{r},999\n" for r in [*ent[RID], new_rid, other]), encoding="cp932")
    res, logs = run_past([csv(plus, "plus.csv")], "o3", ext_dir=ext)
    assert isinstance(res, common.Outputs), logs
    got = read_target(old)
    vals = dict(zip(got[RID], got["ワーク1"]))
    assert [vals[r] for r in ent[RID]] == want and vals[new_rid] == "" and vals[other] == "999"
    cleared = 1 + sum(v == "" for v in want)
    assert any(f"今回は値の無い {cleared} 頭の前の値を消しました" in m for m in logs)
    assert not any("前の値を残しました" in m for m in logs)
    settings.unlink()
    # (4) 芝ダ・距離 の無いベースCSV: 警告して、どのレースも600日以内の全走（段階⑤）。列の注意書きはファイルの名前つき
    res, logs = run_past([csv(ent[[RID, "枠番", "馬番", "馬名S"]], "names.csv")], "o4")
    assert isinstance(res, common.Outputs), logs
    assert any("[WARN]" in m and "芝ダ・距離 の列が無い" in m for m in logs)
    assert any("ベースCSV names.csv: 年齢限定（年限定）の列が無い" in m for m in logs)
    everything = entries_oracle(base, sp, ent.assign(芝ダ="", 距離=""), "SP", 3, "avg")    # 芝ダ・距離が分からない = 窓の中の全走
    assert target("o4")["ワーク1"].tolist() == everything and everything != want
    settings.unlink()
    # (5) 設定を保存できなくても（読み取り専用の場所など）取得元は成功のまま・警告だけ
    with monkeypatch.context() as m:
        m.setattr(PP, "save_settings", lambda *a, **k: (_ for _ in ()).throw(PermissionError("読み取り専用")))
        res, logs = run_past([b], "o5")
    assert isinstance(res, common.Outputs) and len(res.files) == 16
    assert any("[WARN]" in x and "保存できませんでした" in x for x in logs) and not any("保存しました" in n for n in res.notes)
    assert not settings.exists()
    # (6) 結果指数も履歴も無い場所: この取得元は失敗（理由つき）・CLI は終了コード1・設定は保存しない
    empty = tmp_path / "empty"
    empty.mkdir()
    monkeypatch.setenv("SHISU_BASE_DIR", str(empty))
    res, logs = run_past([b], "o6")
    assert isinstance(res, str) and "結果指数" in res and not (tmp_path / "o6" / "past_sp_st" / "past_sp_avg3").exists()
    import ingest as cli
    assert cli.main(["--sources", "past", "--base", str(b), "--out", str(tmp_path / "cli6"), "--no-ext-copy"]) == 1
    assert not (empty / "past_perf_settings.json").exists()
    monkeypatch.setenv("SHISU_BASE_DIR", str(root))
    assert not settings.exists()


def test_ingest_form_has_the_going_selects_and_runs_the_source(site, monkeypatch):
    root, base, sp, st = site
    import re
    import app as am
    from shisu.ingest import web
    monkeypatch.setattr(web, "JOBS", {})
    monkeypatch.setattr(web, "_RESERVED", set())
    c = am.app.test_client()
    page = c.get("/ingest").get_data(as_text=True)
    assert "想定馬場状態（過去SP・ST指数用）" in page and "過去SP・ST指数（結果指数から過去3走/5走の平均・最高を計算）" in page
    for field, label in (("baba_turf", "芝"), ("baba_dirt", "ダ")):
        sel = re.search(r'<label>%s</label><select name="%s"[^>]*>(.*?)</select>' % (label, field), page, re.S).group(1)
        opts = re.findall(r'<option value="([^"]*)"\s*(selected)?\s*>([^<]*)</option>', sel)
        assert [(v, t) for v, _s, t in opts] == [("auto", "自動（出馬表の列／無ければ指定なし）"), ("良", "良"),
                                                 ("稍", "稍重"), ("重", "重"), ("不", "不良")]
        assert [v for v, s, _t in opts if s] == ["auto"]
    ent_bytes = (root / "entries_in" / "shisu_20260530_1.csv").read_bytes()

    def post(**kw):
        data = {"src": ["past"], "base_files": [(io.BytesIO(ent_bytes), "出馬表.csv")], **kw}
        return c.post("/ingest/run", data=data, content_type="multipart/form-data")
    r = post(baba_turf="晴")
    assert r.status_code == 400 and "想定馬場状態（芝）は 自動 / 良 / 稍重 / 重 / 不良 のどれか" in r.get_data(as_text=True)
    assert not (root / "past_perf_settings.json").exists()                          # 受け付けなかった POST は保存しない
    # 想定馬場状態は正しくても、ほかの理由で受け付けなかった POST（ベースCSVなし）・失敗したジョブ（馬名の無いベースCSV）は保存しない
    r = c.post("/ingest/run", data={"src": ["past"], "baba_turf": "良", "baba_dirt": "不"}, content_type="multipart/form-data")
    assert r.status_code == 400 and not (root / "past_perf_settings.json").exists()
    thin = make_entries(base)[[RID, "枠番", "馬番"]].to_csv(index=False).encode("cp932")
    r = c.post("/ingest/run", data={"src": ["past"], "baba_turf": "良", "baba_dirt": "不",
                                    "base_files": [(io.BytesIO(thin), "thin.csv")]}, content_type="multipart/form-data")
    assert r.status_code == 302
    job = web.JOBS[r.headers["Location"].rstrip("/").split("/")[-1]]
    job.thread.join(timeout=60)
    assert job.status == "error" and any("馬名" in line for line in job.lines), (job.status, list(job.lines))
    assert not (root / "past_perf_settings.json").exists()
    monkeypatch.setattr(web, "JOBS", {})
    r = post(baba_turf="稍・重", baba_dirt="不")
    assert r.status_code == 302
    run_id = r.headers["Location"].rstrip("/").split("/")[-1]
    job = web.JOBS[run_id]
    job.thread.join(timeout=60)
    assert job.status == "done", list(job.lines)
    assert any("想定馬場状態（過去SP・ST指数用）: 芝 稍・重・ダ 不" in line for line in job.lines)
    page = c.get(f"/ingest/job/{run_id}").get_data(as_text=True)
    assert "past_sp_st/past_sp_avg3/20260530_past_sp_avg3.csv" in page and "past_perf_settings.json に保存" in page
    ent = make_entries(base)
    f = root / "ext_indices" / "past_sp_st" / "past_st_max5" / "20260530_past_st_max5.csv"
    got = pd.read_csv(f, encoding="cp932", dtype=str, keep_default_na=False)
    assert got["ワーク1"].tolist() == entries_oracle(base, st, ent, "ST", 5, "max", "稍・重", "不")
    # 選んだ値は保存され、次に開いたフォームで選ばれている。calc_entry_hensachi の既定にもなる
    page = c.get("/ingest").get_data(as_text=True)
    assert re.search(r'<select name="baba_turf".*?<option value="稍・重" selected', page, re.S)
    assert re.search(r'<select name="baba_dirt".*?<option value="不" selected', page, re.S)
    import calc_entry_hensachi as C
    assert C.resolve_baba(None, None) == ("稍・重", "不", "設定ファイル") and C.resolve_baba("良", None) == ("良", "不", "引数・設定ファイル")
    # フォームを経ない POST（想定馬場状態なし）は、保存してある値
    monkeypatch.setattr(web, "JOBS", {})
    r = c.post("/ingest/run", data={"src": ["past"], "base_files": [(io.BytesIO(ent_bytes), "b.csv")]},
               content_type="multipart/form-data")
    job = web.JOBS[r.headers["Location"].rstrip("/").split("/")[-1]]
    job.thread.join(timeout=60)
    assert job.status == "done" and job.req.baba_turf == "稍・重" and job.req.baba_dirt == "不"
    for p in (root / "past_perf_settings.json",):
        p.unlink()
    import shutil
    shutil.rmtree(root / "ext_indices")
    shutil.rmtree(root / "ingest_out")
    shutil.rmtree(root / "ingest_in", ignore_errors=True)


# ---------------------------------------------------------------- 場所別の想定の馬場状態（2026-11-30〜）
def test_by_place_going_parsing_precedence_and_storage(tmp_path):
    from shisu import baselines
    assert PP.JRA_PLACES == ("札幌", "函館", "福島", "新潟", "東京", "中山", "中京", "京都", "阪神", "小倉")
    # --baba-place の解析（依頼の例・片方だけ・全角・空白・ダート・同じ場所を2回・自動は「全体に従う」という指定として残す）
    assert PP.parse_baba_place(["東京:芝=良,ダ=稍重", "京都:芝=重,ダ=不"]) == {
        "東京": {"turf": "良", "dirt": "稍"}, "京都": {"turf": "重", "dirt": "不"}}
    assert PP.parse_baba_place(["東京:芝=稍・重,ダ=不良"]) == {"東京": {"turf": "稍・重", "dirt": "不"}}      # 前の形の値も書ける
    assert PP.parse_baba_place(["東京:芝=良"]) == {"東京": {"turf": "良"}} and PP.parse_baba_place(None) == {} == PP.parse_baba_place([])
    got = PP.parse_baba_place(["阪神:turf=良,dirt=auto", "京都：芝＝不良、ダート＝稍", " 京都 : ダ = 自動 "])
    assert got == {"京都": {"turf": "不", "dirt": "auto"}, "阪神": {"turf": "良", "dirt": "auto"}} and list(got) == ["京都", "阪神"]
    assert PP.parse_baba_place(["京都:芝=重,ダ=稍重"], baselines.norm_baba_choice) == {"京都": {"turf": "重", "dirt": "稍"}}
    for bad in (["東京"], ["東亰:芝=良"], ["東京:芝=晴"], ["東京:坂=良"], ["東京:芝"], [":芝=良"], ["東京:"], ["東京:=良"],
                ["東京:芝=良", "大井:ダ=不"], ["東京:芝="], ["東京:芝=,ダ=不"],
                # 検証の指摘: 同じ芝・ダを2回書くと、前のほうの誤り（知らない値・書式）が後の値で隠れていた
                ["東京:芝=晴,芝=良"], ["東京:芝==良,芝=不"], ["東京:芝=良,芝=晴"]):
        with pytest.raises(ValueError):
            PP.parse_baba_place(bad)
    # 同じ芝・ダを別の書き方（ダ・ダート・dirt）で何回書いても、最後の値（検証の指摘: 間に書いた別の書き方の値が残った）
    assert PP.parse_baba_place(["東京:ダ=良,ダート=不,ダ=重"]) == {"東京": {"dirt": "重"}}
    assert PP.parse_baba_place(["東京:ダ=不,dirt=良,ダ=自動"]) == {"東京": {"dirt": "auto"}}
    assert PP.parse_baba_place(["東京:ダ=不", "東京:ダート=良,芝=不"]) == {"東京": {"turf": "不", "dirt": "良"}}
    assert PP.parse_baba_place(["東京:TURF=良,Dirt=不"]) == {"東京": {"turf": "良", "dirt": "不"}}        # 大文字でも
    # 正規化: auto は落とす（全体に従う）・JRA の場の順・知らない場所や値は ValueError
    norm = PP.norm_baba_by_place({"京都": {"dirt": "不良", "turf": "auto"}, "東京": {"芝": "稍"}, "中山": {}, "小倉": {"ダ": "自動"}})
    assert norm == {"東京": {"turf": "稍"}, "京都": {"dirt": "不"}} and list(norm) == ["東京", "京都"]
    assert PP.norm_baba_by_place(None) == {} == PP.norm_baba_by_place({})
    assert PP.norm_baba_by_place({"東 京": {"turf": "良"}}) == {"東京": {"turf": "良"}}
    # 同じ場所が2通りの書き方で入っていても（手で直した設定ファイルなど）、両方を合わせる。芝・ダのキーは大文字でも
    assert PP.norm_baba_by_place({"東京": {"turf": "良"}, "東 京": {"dirt": "不"}}) == {"東京": {"turf": "良", "dirt": "不"}}
    assert PP.lenient_baba_by_place({"東京": {"TURF": "良"}, "東 京": {"Dirt": "不"}}) == {"東京": {"turf": "良", "dirt": "不"}}
    for bad in ([1], "東京", {"火星": {"turf": "良"}}, {"東京": "良"}, {"東京": {"坂": "良"}}, {"東京": {"turf": "晴"}}):
        with pytest.raises(ValueError):
            PP.norm_baba_by_place(bad)
    # 重ね合わせ: 書いた (場所, 芝・ダ) だけ置き換える。自動 と書けば、保存してある値を外す
    saved = {"京都": {"turf": "不", "dirt": "良"}, "東京": {"dirt": "不"}}
    assert PP.merge_baba_place(saved, PP.parse_baba_place(["東京:ダ=自動", "阪神:芝=良", "京都:芝=良"])) == {
        "京都": {"turf": "良", "dirt": "良"}, "阪神": {"turf": "良"}}
    assert PP.merge_baba_place(saved, {}) == {"東京": {"dirt": "不"}, "京都": {"turf": "不", "dirt": "良"}}
    assert PP.merge_baba_place(None, None) == {} and PP.merge_baba_place(None, {"東京": {"turf": "重"}}) == {"東京": {"turf": "重"}}

    # 優先順位: 場所別 → 全体 → 列（無ければ ""）
    t = pd.DataFrame({"場所": ["東京", "東京", "京都", "京都", "福島", "福島", "東京"],
                      "芝・ダ": ["芝", "ダ", "芝", "ダ", "芝", "ダ", ""],
                      "馬場": ["", "不", "良", "", "稍・重", "", "良"]})
    by = {"東京": {"turf": "良"}, "京都": {"turf": "重", "dirt": "不"}}
    assert PP.resolve_baba(t, baba_by_place=by).tolist() == ["良", "不", "稍・重", "不", "稍・重", "", "良"]
    assert PP.resolve_baba(t, "不", "良", by).tolist() == ["良", "良", "稍・重", "不", "不", "良", "良"]
    assert PP.resolve_baba(t, "不", "良").tolist() == ["不", "良", "不", "良", "不", "良", "良"]
    assert PP.resolve_baba(t, "auto", "auto", {"東京": {"turf": "auto", "dirt": "自動"}}).tolist() == t["馬場"].tolist()
    assert PP.resolve_baba(t, baba_by_place={"小倉": {"turf": "不"}}).tolist() == t["馬場"].tolist()       # 出ていない場所は何もしない
    assert PP.resolve_baba(t.drop(columns="場所"), "良", "auto", by).tolist() == ["良", "不", "良", "", "良", "", "良"]
    with pytest.raises(ValueError):
        PP.resolve_baba(t, baba_by_place={"東京": {"turf": "晴"}})

    # 表示
    assert PP.baba_text("auto", "auto", {"京都": {"turf": "重", "dirt": "不"}, "東京": {"turf": "良", "dirt": "良"}}) == (
        "全体: 芝 自動・ダ 自動 ／ 場所別: 東京(芝 良・ダ 良), 京都(芝 重・ダ 不)")
    assert PP.baba_text("稍重", "稍・重", {"京都": {"turf": "稍・重"}}) == "全体: 芝 稍・ダ 稍・重 ／ 場所別: 京都(芝 稍・重)"
    assert PP.baba_text("良", "auto", {"阪神": {"dirt": "不良"}}) == "全体: 芝 良・ダ 自動 ／ 場所別: 阪神(ダ 不)"
    assert PP.baba_text("auto", "良") == "芝 自動・ダ 良" == PP.baba_text("auto", "良", {}) == PP.baba_text("auto", "良", {"東京": {"turf": "auto"}})
    assert PP.baba_text("auto", "重", {"京都": {"turf": "重"}}, baselines.norm_baba_choice) == "全体: 芝 自動・ダ 重 ／ 場所別: 京都(芝 重)"

    # 設定ファイル: 全体 ＋ 場所別。前の形（by_place なし）も読める。読めない場所・値は1つずつ捨てる
    p = tmp_path / "s.json"
    PP.save_settings("auto", "良", p, by_place={"京都": {"turf": "重", "dirt": "不良"}, "東京": {"turf": "良", "dirt": "自動"}})
    want = {"baba_turf": "auto", "baba_dirt": "良", "by_place": {"東京": {"turf": "良"}, "京都": {"turf": "重", "dirt": "不"}}}
    assert json.loads(p.read_text(encoding="utf-8")) == want and PP.load_settings(p) == want
    with pytest.raises(ValueError):
        PP.save_settings("良", "良", p, by_place={"火星": {"turf": "良"}})
    assert PP.load_settings(p) == want                                              # 知らない場所なら何も書かない
    p.write_text('{"baba_turf": "不", "baba_dirt": "良"}', encoding="utf-8")       # 前の形
    assert PP.load_settings(p) == {"baba_turf": "不", "baba_dirt": "良", "by_place": {}}
    p.write_text(json.dumps({"baba_turf": "良", "baba_dirt": "良", "by_place": {
        "東京": {"turf": "晴", "dirt": "不"}, "火星": {"turf": "良"}, "京都": "重", "阪神": {"turf": "良", "坂": "良"}}}), encoding="utf-8")
    assert PP.load_settings(p)["by_place"] == {"東京": {"dirt": "不"}, "阪神": {"turf": "良"}}
    for junk in ("[1, 2]", '"x"', "null", "3"):
        p.write_text('{"baba_turf": "良", "baba_dirt": "良", "by_place": %s}' % junk, encoding="utf-8")
        assert PP.load_settings(p) == {"baba_turf": "良", "baba_dirt": "良", "by_place": {}}
    PP.save_settings("良", "良", p)                                                # by_place を渡さなければ場所別なし
    assert json.loads(p.read_text(encoding="utf-8")) == {"baba_turf": "良", "baba_dirt": "良", "by_place": {}}

    # calc が使った想定の記録（entries_out/past_perf_baba.json）
    d = tmp_path / "out"
    PP.save_used_baba(d, "良", "auto", {"京都": {"turf": "重"}})
    rec = {"baba_turf": "良", "baba_dirt": "auto", "by_place": {"京都": {"turf": "重"}}}
    assert json.loads((d / PP.USED_BABA_FILE).read_text(encoding="utf-8")) == rec and PP.load_used_baba(d) == rec
    (d / PP.USED_BABA_FILE).write_text('{"baba_turf": "不", "baba_dirt": "良"}', encoding="utf-8")     # 前の形
    assert PP.load_used_baba(d) == {"baba_turf": "不", "baba_dirt": "良", "by_place": {}}
    for junk in ('{"火星": {"turf": "良"}}', '{"東京": {"turf": "晴"}}', "[1]", '"x"'):               # 読めない記録は無いものとして扱う
        (d / PP.USED_BABA_FILE).write_text('{"baba_turf": "不", "baba_dirt": "良", "by_place": %s}' % junk, encoding="utf-8")
        assert PP.load_used_baba(d) is None
    assert PP.load_used_baba(tmp_path / "none") is None


PLACE_RACES = [("東京", "05", "芝", 1600, "3上", "1勝"), ("京都", "08", "芝", 1600, "3上", "1勝"),
               ("京都", "08", "ダ", 1400, "3上", "1勝"), ("東京", "05", "ダ", 1400, "3歳", "未勝利")]


def make_entries_places(base: pd.DataFrame, date="20260530", seed=11) -> pd.DataFrame:
    """東京と京都のレースがある出馬表（馬場状態の列なし）。"""
    rng = random.Random(seed)
    rows = []
    for r, (place, code, sd, dist, age, cls) in enumerate(PLACE_RACES, 1):
        for uma, (_hid, name) in enumerate(rng.sample(HORSES, 12), 1):
            rows.append({RID: f"{date}{code}0101{r:02d}{uma:02d}", "場 R": f"{place[0]}{r}", "Ｒ": str(r), "場所": place, "芝ダ": sd,
                         "距離": str(dist), "外回り": "", "クラス": cls, "レース名": f"レース{r}", "年限定": age, "頭": "12",
                         "枠番": str(min(8, (uma + 1) // 2)), "馬番": str(uma), "馬名S": name, "騎手": f"騎手{uma}",
                         "マイニング値": str(rng.randint(40, 90)), "マイニング順位": str(uma)})
    return pd.DataFrame(rows)


@pytest.fixture
def places_site(tmp_path, monkeypatch):
    """基本CSV・結果指数と、東京・京都の出馬表を置いた場所（replace は回さない。履歴は calc が作る）。"""
    root = tmp_path / "site"
    monkeypatch.setenv("SHISU_BASE_DIR", str(root))
    for k in ("RESULT_INDICES_DIR", "PAST_PERF_SETTINGS", "SHISU_EXT_DIR", "DB_PATH"):
        monkeypatch.delenv(k, raising=False)
    base, sp, st = make_base(seed=4, days=44)
    write_sources(root, base, sp, st)
    ent = make_entries_places(base)
    (root / "entries_in").mkdir()
    ent.to_csv(root / "entries_in" / "shisu_20260530_1.csv", index=False, encoding="cp932")
    return root, base, sp, st, ent


def test_calc_computes_each_place_with_its_own_going(places_site, capsys):
    """東京＝良・京都＝重 を1回の計算で（--baba-place）。使った想定は entries_out/past_perf_baba.json に残る。"""
    root, base, sp, st, ent = places_site
    import calc_entry_hensachi as C
    record = root / "entries_out" / PP.USED_BABA_FILE

    def values(by_place=None, turf="auto", dirt="auto"):
        return {name: [v or "0" for v in entries_oracle(base, sp if kind == "SP" else st, ent, kind, n, how, turf, dirt, by_place)]
                for name, (kind, n, how) in PP.INDICATORS.items()}

    def got():
        m = read_merged(root)
        assert m[RID].tolist() == ent[RID].tolist()
        return {name: m[name].tolist() for name in PP.INDICATORS}
    assert C.main(["--merge-only", "--clean"]) == 0
    plain = got()
    assert plain == values() and json.loads(record.read_text(encoding="utf-8")) == {"baba_turf": "auto", "baba_dirt": "auto", "by_place": {}}
    capsys.readouterr()
    assert C.main(["--merge-only", "--clean", "--baba-place", "東京:芝=良,ダ=稍重", "--baba-place", "京都:芝=重,ダ=不"]) == 0
    log = capsys.readouterr().out
    assert "想定の馬場状態 全体: 芝 自動・ダ 自動 ／ 場所別: 東京(芝 良・ダ 稍), 京都(芝 重・ダ 不)・48 頭" in log
    assert "想定の馬場状態は 既定 から（場所別は 引数 から）" in log
    by = {"東京": {"turf": "良", "dirt": "稍"}, "京都": {"turf": "重", "dirt": "不"}}          # 記録は4区分（稍重 → 稍・重 → 重）
    both = got()
    assert both == values(by)
    assert json.loads(record.read_text(encoding="utf-8")) == {"baba_turf": "auto", "baba_dirt": "auto", "by_place": by}
    assert PP.load_used_baba(root / "entries_out")["by_place"] == by
    # 場所ごとに、その場所の想定を全体に指定したときと同じ値（東京の芝は「良」・京都の芝は「稍・重」…）。想定なしとは違う
    name = "過去SP_3走平均"
    rows = {(place, sd): [i for i, (a, b) in enumerate(zip(ent["場所"], ent["芝ダ"])) if (a, b) == (place, sd)]
            for place in ("東京", "京都") for sd in ("芝", "ダ")}
    for (place, sd), idx in rows.items():
        one = values(turf=by[place]["turf"], dirt=by[place]["dirt"])[name]
        assert [both[name][i] for i in idx] == [one[i] for i in idx], (place, sd)
    assert sum(both[n][i] != plain[n][i] for n in PP.INDICATORS for i in range(len(ent))) > 20
    tokyo_as_kyoto = values(turf="稍・重", dirt="不")[name]                       # 全体に「重・不」を入れただけでは、東京が違ってしまう
    assert [both[name][i] for i in rows[("東京", "芝")]] != [tokyo_as_kyoto[i] for i in rows[("東京", "芝")]]
    # 場所別は全体より先（全体 芝=不 でも、東京の芝は 良）。場所別の無い京都は全体
    assert C.main(["--merge-only", "--clean", "--baba-turf", "不", "--baba-place", "東京:芝=良"]) == 0
    assert got() == values({"東京": {"turf": "良"}}, turf="不")
    # 書かなかった場所は設定ファイル（/ingest で保存した値）。自動 と書けば、その場所は全体に従う
    PP.save_settings("auto", "auto", by_place={"京都": {"turf": "不", "dirt": "不"}})
    capsys.readouterr()
    assert C.main(["--merge-only", "--clean", "--baba-place", "東京:芝=良"]) == 0
    log = capsys.readouterr().out
    assert "場所別: 東京(芝 良), 京都(芝 不・ダ 不)" in log and "（場所別は 引数・設定ファイル から）" in log
    assert got() == values({"東京": {"turf": "良"}, "京都": {"turf": "不", "dirt": "不"}})
    assert C.main(["--merge-only", "--clean"]) == 0                                 # 引数なしなら設定ファイルのとおり
    assert got() == values({"京都": {"turf": "不", "dirt": "不"}})
    assert "（場所別は 設定ファイル から）" in capsys.readouterr().out
    assert C.main(["--merge-only", "--clean", "--baba-place", "京都:芝=自動,ダ=自動"]) == 0
    assert got() == plain and json.loads(record.read_text(encoding="utf-8"))["by_place"] == {}
    # 取り消しただけで場所別が1つも残らないときも、どこから決めたかは出す（検証の指摘: 出なくても通っていた）
    log = capsys.readouterr().out
    assert "想定の馬場状態 芝 自動・ダ 自動・48 頭" in log and "（場所別は 引数 から）" in log      # 設定ファイルの値は残っていない
    (root / "past_perf_settings.json").unlink()
    # 出馬表に無い場所の指定は使われない（知らせる）
    capsys.readouterr()
    assert C.main(["--merge-only", "--clean", "--baba-place", "小倉:芝=不", "--baba-place", "東京:芝=良"]) == 0
    assert "場所別の想定のうち 小倉 は、今回の出馬表に無い場所です" in capsys.readouterr().out
    assert got() == values({"東京": {"turf": "良"}})
    # 書式・場所・値が違えば終了コード2（何も書き換えない）
    before = (root / "entries_out" / "entries_merged_hensachi.csv").read_bytes(), record.read_bytes()
    for bad in ("東亰:芝=良", "東京:芝=晴", "東京", "東京:坂=良"):
        assert C.main(["--merge-only", "--clean", "--baba-place", bad]) == 2
    assert capsys.readouterr().err.count("[ERROR] --baba-turf / --baba-dirt / --baba-place:") == 4
    assert ((root / "entries_out" / "entries_merged_hensachi.csv").read_bytes(), record.read_bytes()) == before


def test_by_place_going_reads_the_course_from_the_race_id_when_the_place_is_empty(places_site, tmp_path, capsys):
    """場所 の列が無い（空の）ベースCSV・出馬表でも、レースID(新) の場所コードから場所別の想定を当てる（検証の指摘:
    画面は レースID から「今週の開催場」を出すのに、計算は 場所 の列だけを見て黙って想定を使わなかった）。"""
    root, base, sp, st, ent = places_site
    import calc_entry_hensachi as C
    from shisu.ingest import IngestRequest, common, run_ingest
    assert PP.PLACE_OF_CODE == common.CODE_TO_PLACE and list(PP.PLACE_OF_CODE.values()) == list(PP.JRA_PLACES)
    t = pd.DataFrame({RID: ["202605300501010101", "202605300801010102", "202605304401010103", "", "202605300901010104",
                            "202605300501010105"],
                      "場所": ["", " ", "", "", "阪 神", "大井"], "芝・ダ": ["芝"] * 6, "馬場": ["良"] * 6})
    assert PP.target_places(t).tolist() == ["東京", "京都", "", "", "阪神", "大井"]           # 列の値が先。空の行だけコードから
    assert PP.target_places(t.drop(columns=["場所"])).tolist() == ["東京", "京都", "", "", "阪神", "東京"]
    assert PP.target_places(t.drop(columns=[RID])).tolist() == ["", "", "", "", "阪神", "大井"]
    by = {"東京": {"turf": "不"}, "京都": {"turf": "稍・重"}, "阪神": {"turf": "不"}}
    assert PP.resolve_baba(t, "auto", "auto", by).tolist() == ["不", "稍・重", "良", "良", "不", "良"]
    assert PP.resolve_baba(t.drop(columns=["場所"]), "auto", "auto", by).tolist() == ["不", "稍・重", "良", "良", "不", "不"]
    # 取得元 past: 場所の列を落としたベースCSVでも、場所の列があるときと同じ値・「無い場所」とは言わない
    by = {"東京": {"turf": "不", "dirt": "不"}, "京都": {"turf": "良", "dirt": "稍・重"}}
    bare = tmp_path / "bare.csv"
    ent.drop(columns=["場所"]).to_csv(bare, index=False, encoding="cp932")
    logs = []
    res = run_ingest(IngestRequest(sources=["past"], base_paths=[bare], baba_by_place=by), tmp_path / "out", logs.append)["past"]
    assert isinstance(res, common.Outputs), logs
    name = "過去SP_3走平均"
    want = entries_oracle(base, sp, ent, "SP", 3, "avg", "auto", "auto", by)
    f = tmp_path / "out" / "past_sp_st" / "past_sp_avg3" / "20260530_past_sp_avg3.csv"
    assert read_target(f)["ワーク1"].tolist() == want != entries_oracle(base, sp, ent, "SP", 3, "avg")
    assert not any("無い場所" in m for m in logs)
    (root / "past_perf_settings.json").unlink()
    # calc_entry_hensachi も同じ（場所の列が空の出馬表）
    ent.assign(場所="").to_csv(root / "entries_in" / "shisu_20260530_1.csv", index=False, encoding="cp932")
    capsys.readouterr()
    assert C.main(["--merge-only", "--clean", "--baba-place", "東京:芝=不,ダ=不", "--baba-place", "京都:芝=良,ダ=稍重"]) == 0
    assert "無い場所" not in capsys.readouterr().out
    assert read_merged(root)[name].tolist() == [v or "0" for v in want]


def test_partial_recalc_keeps_and_checks_the_by_place_going(places_site, capsys):
    """--indicators で 過去SP・ST の一部だけ計算し直すとき: 省いた場所別の想定は前の計算の記録から。
    前と違う場所別の想定で一部だけ計算し直したら [WARN]（記録は前のまま）。8指数ともなら記録を書き換える。"""
    root, base, sp, st, ent = places_site
    import calc_entry_hensachi as C
    record = root / "entries_out" / PP.USED_BABA_FILE
    by = {"東京": {"turf": "良"}, "京都": {"turf": "重", "dirt": "不"}}

    def want(name, by_place, **kw):
        kind, n, how = PP.INDICATORS[name]
        return [v or "0" for v in entries_oracle(base, sp if kind == "SP" else st, ent, kind, n, how, baba_by_place=by_place, **kw)]
    assert C.main(["--merge-only", "--clean", "--baba-place", "東京:芝=良", "--baba-place", "京都:芝=重,ダ=不"]) == 0
    full = read_merged(root)
    rec = record.read_bytes()
    assert json.loads(rec.decode("utf-8"))["by_place"] == by
    PP.save_settings("不", "不", by_place={"東京": {"turf": "不"}, "阪神": {"turf": "不"}})       # 設定ファイルには戻さない
    capsys.readouterr()
    assert C.main(["--indicators", "過去SP_3走平均"]) == 0
    assert "[WARN]" not in capsys.readouterr().out
    assert read_merged(root).equals(full) and record.read_bytes() == rec
    # 一部だけを、前と違う場所別の想定で
    assert C.main(["--indicators", "過去SP_3走平均", "--baba-place", "京都:芝=良"]) == 0
    out = capsys.readouterr().out
    changed = {"東京": {"turf": "良"}, "京都": {"turf": "良", "dirt": "不"}}
    assert "[WARN] 過去SP・ST: 過去SP_3走平均 だけを、前と違う想定の馬場状態" in out
    assert "場所別: 東京(芝 良), 京都(芝 良・ダ 不)" in out and "場所別: 東京(芝 良), 京都(芝 重・ダ 不)" in out
    part = read_merged(root)
    assert part["過去SP_3走平均"].tolist() == want("過去SP_3走平均", changed) != full["過去SP_3走平均"].tolist()
    assert part["過去SP_5走平均"].tolist() == full["過去SP_5走平均"].tolist() and record.read_bytes() == rec
    # 8指数とも計算し直せば、記録も新しい想定になる
    assert C.main(["--indicators", ",".join(PP.INDICATORS), "--baba-place", "京都:芝=良"]) == 0
    assert "[WARN]" not in capsys.readouterr().out
    assert json.loads(record.read_text(encoding="utf-8")) == {"baba_turf": "auto", "baba_dirt": "auto", "by_place": changed}
    assert all(read_merged(root)[n].tolist() == want(n, changed) for n in PP.INDICATORS)
    # 前の形の記録（by_place なし）のあとでも動く（場所別なしとして読む）
    record.write_text('{"baba_turf": "良", "baba_dirt": "auto"}', encoding="utf-8")
    assert C.main(["--indicators", "過去ST_5走最高"]) == 0
    assert read_merged(root)["過去ST_5走最高"].tolist() == want("過去ST_5走最高", None, baba_turf="良")
    assert "[WARN]" not in capsys.readouterr().out and PP.load_used_baba(root / "entries_out")["by_place"] == {}


def test_ingest_source_uses_and_saves_the_by_place_going(site, tmp_path):
    root, base, sp, st = site
    from shisu.ingest import IngestRequest, common, run_ingest, validate
    ent = make_entries(base)                                                       # 東京だけ
    path = root / "entries_in" / "shisu_20260530_1.csv"
    for bad in ({"火星": {"turf": "良"}}, {"東京": {"turf": "晴"}}, {"東京": "良"}, "x"):
        errs = validate(IngestRequest(sources=["past"], base_paths=[path], baba_by_place=bad))
        assert any("場所別の想定馬場状態" in e for e in errs), bad
    logs = []
    by = {"東京": {"turf": "良", "dirt": "不良"}, "京都": {"turf": "重"}}
    req = IngestRequest(sources=["past"], base_paths=[path], baba_turf="不", baba_by_place=by)
    res = run_ingest(req, tmp_path / "out", logs.append)["past"]
    assert isinstance(res, common.Outputs), logs
    used = {"東京": {"turf": "良", "dirt": "不"}}
    for name, key in PP.KEYS.items():
        kind, n, how = PP.INDICATORS[name]
        f = tmp_path / "out" / "past_sp_st" / key / f"20260530_{key}.csv"
        assert read_target(f)["ワーク1"].tolist() == entries_oracle(base, sp if kind == "SP" else st, ent, kind, n, how, "不", "auto", used)
    plain = entries_oracle(base, sp, ent, "SP", 3, "avg", "不")                    # 全体の「不」だけのときとは違う（東京の芝が 良）
    assert read_target(tmp_path / "out" / "past_sp_st" / "past_sp_avg3" / "20260530_past_sp_avg3.csv")["ワーク1"].tolist() != plain
    assert any("想定の馬場状態 全体: 芝 不・ダ 自動 ／ 場所別: 東京(芝 良・ダ 不), 京都(芝 重)・24 頭" in m for m in logs)
    assert any("場所別の想定のうち 京都 は、今回のベースCSVに無い場所です" in m for m in logs)
    saved = {"baba_turf": "不", "baba_dirt": "auto", "by_place": {"東京": {"turf": "良", "dirt": "不"}, "京都": {"turf": "重"}}}
    assert PP.load_settings() == saved and any("場所別: 東京(芝 良・ダ 不), 京都(芝 重)" in n for n in res.notes)
    # CLI: --baba-place で書いたものだけ置き換える（ほかは保存してある値）
    import ingest as cli
    assert cli.main(["--sources", "past", "--base", str(path), "--baba-place", "東京:芝=稍重", "--baba-place", "京都:芝=自動",
                     "--out", str(tmp_path / "cli"), "--run-id", "r1", "--no-ext-copy"]) == 0
    assert PP.load_settings() == {"baba_turf": "不", "baba_dirt": "auto", "by_place": {"東京": {"turf": "稍", "dirt": "不"}}}
    got = read_target(tmp_path / "cli" / "r1" / "past_sp_st" / "past_st_max5" / "20260530_past_st_max5.csv")["ワーク1"].tolist()
    assert got == entries_oracle(base, st, ent, "ST", 5, "max", "不", "auto", {"東京": {"turf": "稍・重", "dirt": "不"}})
    assert cli.main(["--sources", "past", "--base", str(path), "--baba-place", "東亰:芝=良", "--out", str(tmp_path / "cli")]) == 2
    assert PP.load_settings()["by_place"] == {"東京": {"turf": "稍", "dirt": "不"}}
    (root / "past_perf_settings.json").unlink()


def test_ingest_form_has_by_place_selects_and_restores_them(site, monkeypatch):
    root, base, sp, st = site
    import re
    import shutil
    import app as am
    from shisu.ingest import web
    monkeypatch.setattr(web, "JOBS", {})
    monkeypatch.setattr(web, "_RESERVED", set())
    c = am.app.test_client()
    ent = make_entries(base)
    ent_bytes = (root / "entries_in" / "shisu_20260530_1.csv").read_bytes()
    others = [p for p in PP.JRA_PLACES if p != "東京"]

    def boxes(page):
        return [(cls.split(), place) for cls, place in re.findall(r'<span class="bp([^"]*)" data-place="([^"]+)">', page)]

    def selected(page, key, place):
        sel = re.search(r'<select name="baba_%s_%s">(.*?)</select>' % (key, place), page, re.S).group(1)
        opts = re.findall(r'<option value="([^"]*)"\s*(selected)?\s*>([^<]*)</option>', sel)
        assert [(v, t) for v, _s, t in opts] == [("auto", "全体設定に従う"), ("良", "良"), ("稍", "稍重"), ("重", "重"), ("不", "不良")]
        return [v for v, s, _t in opts if s]

    def post(**kw):
        data = {"src": ["past"], "base_files": [(io.BytesIO(ent_bytes), "出馬表.csv")], **kw}
        return c.post("/ingest/run", data=data, content_type="multipart/form-data")

    def finish(r):
        assert r.status_code == 302, r.get_data(as_text=True)[:300]
        job = web.JOBS[r.headers["Location"].rstrip("/").split("/")[-1]]
        job.thread.join(timeout=60)
        assert job.status == "done", list(job.lines)
        monkeypatch.setattr(web, "JOBS", {})
        return job
    # 今週の開催場（entries_in/ の出馬表 = 東京）が上、ほかの9場は折りたたみ（閉じている）。どの場も「全体設定に従う」
    assert web.week_places() == ["東京"]
    page = c.get("/ingest").get_data(as_text=True)
    assert boxes(page) == [(["bp-week"], "東京")] + [([], p) for p in others]
    assert "場所別の上書き" in page and "今週の開催場" in page and "ほかの場（9場）を開く" in page
    assert re.search(r'<details class="filters"\s*><summary>ほかの場', page) and 'name="baba_place_shown" value="1"' in page
    assert all(selected(page, key, place) == ["auto"] for place in PP.JRA_PLACES for key in ("turf", "dirt"))
    # 知らない値は 400（保存しない）
    r = post(baba_place_shown="1", **{"baba_turf_東京": "晴"})
    assert r.status_code == 400 and "場所別の想定馬場状態" in r.get_data(as_text=True)
    assert not (root / "past_perf_settings.json").exists()
    # 全体 芝=稍・重、東京 芝=良、京都 ダ=不
    job = finish(post(baba_turf="稍・重", baba_place_shown="1", **{"baba_turf_東京": "良", "baba_dirt_東京": "auto", "baba_dirt_京都": "不"}))
    assert any("想定馬場状態（過去SP・ST指数用）: 芝 稍・重・ダ auto（全体: 芝 稍・重・ダ 自動 ／ 場所別: 東京(芝 良), 京都(ダ 不)）" in line
               for line in job.lines), list(job.lines)
    f = root / "ext_indices" / "past_sp_st" / "past_st_max5" / "20260530_past_st_max5.csv"
    assert read_target(f)["ワーク1"].tolist() == entries_oracle(base, st, ent, "ST", 5, "max", "稍・重", "auto", {"東京": {"turf": "良"}})
    saved = {"baba_turf": "稍・重", "baba_dirt": "auto", "by_place": {"東京": {"turf": "良"}, "京都": {"dirt": "不"}}}
    assert PP.load_settings() == saved
    # 次に開いたフォームで復元される。今週の開催場でない京都に上書きがあるので、折りたたみは開いている
    page = c.get("/ingest").get_data(as_text=True)
    assert selected(page, "turf", "東京") == ["良"] and selected(page, "dirt", "東京") == ["auto"]
    assert selected(page, "dirt", "京都") == ["不"] and selected(page, "turf", "京都") == ["auto"]
    assert boxes(page)[0] == (["bp-week", "bp-set"], "東京") and (["bp-set"], "京都") in boxes(page)
    assert re.search(r'<details class="filters" open><summary>ほかの場（9場）を開く（上書きあり: 京都）', page)
    # フォームを経ない POST は、保存してある値（場所別も）
    r = c.post("/ingest/run", data={"src": ["past"], "base_files": [(io.BytesIO(ent_bytes), "b.csv")]}, content_type="multipart/form-data")
    job = finish(r)
    assert job.req.baba_by_place == saved["by_place"] and PP.load_settings() == saved
    # フォームで全部「全体設定に従う」に戻すと、場所別は消える
    finish(post(baba_turf="稍・重", baba_place_shown="1", **{"baba_turf_東京": "auto", "baba_dirt_京都": ""}))
    assert PP.load_settings() == {"baba_turf": "稍・重", "baba_dirt": "auto", "by_place": {}}
    # 開催場が分からなければ（出馬表が無い）、10場をそのまま並べる
    moved = root / "entries_in_"
    (root / "entries_in").rename(moved)
    try:
        assert web.week_places() == []
        page = c.get("/ingest").get_data(as_text=True)
        assert [p for _c, p in boxes(page)] == list(PP.JRA_PLACES) and "ほかの場（" not in page
    finally:
        moved.rename(root / "entries_in")
    (root / "past_perf_settings.json").unlink()
    shutil.rmtree(root / "ext_indices")
    shutil.rmtree(root / "ingest_out")
    shutil.rmtree(root / "ingest_in", ignore_errors=True)


def test_pending_raw_csv_is_merged_before_the_history_is_read(tmp_path, monkeypatch, capsys):
    """raw_csv/ に先週分の基本CSVを置くだけで、calc_entry_hensachi と /ingest の 過去SP・ST の計算に入る（自動で csv_files/ に統合）。"""
    import calc_entry_hensachi as C
    from shisu import raw_merge
    from shisu.ingest import IngestRequest, common, run_ingest
    root = tmp_path / "site"
    monkeypatch.setenv("SHISU_BASE_DIR", str(root))
    for k in ("RESULT_INDICES_DIR", "PAST_PERF_SETTINGS", "SHISU_EXT_DIR", "DB_PATH"):
        monkeypatch.delenv(k, raising=False)
    base, sp, st = make_base(seed=5, days=30)
    day = base[RID].str[:8]
    d1, d2, d3 = sorted(day.unique())[-3:]
    old, w1, w2, w3 = base[day < d1], base[day == d1], base[day == d2], base[day == d3]
    write_sources(root, old, sp, st)                                               # 結果指数は全部の日のぶんがある
    ent = make_entries(base)
    (root / "entries_in").mkdir()
    ent_path = root / "entries_in" / "shisu_20260530_1.csv"
    ent.to_csv(ent_path, index=False, encoding="cp932")
    raw, merged_csv = root / "raw_csv", root / "csv_files" / "全場_タイムM.csv"

    def want(rows, name="過去SP_3走平均"):
        kind, n, how = PP.INDICATORS[name]
        return [v or "0" for v in entries_oracle(pd.concat(rows, ignore_index=True), sp if kind == "SP" else st, ent, kind, n, how)]

    def calc(*args):
        capsys.readouterr()
        assert C.main(["--merge-only", "--clean", *args]) == 0
        return read_merged(root)["過去SP_3走平均"].tolist(), capsys.readouterr().out

    def rows_in_csv():
        return len(pd.read_csv(merged_csv, encoding="cp932", dtype=str, keep_default_na=False))
    got, log = calc()
    assert got == want([old]) and "raw_csv" not in log                             # raw_csv/ が無ければ何もしない
    # 先週分を raw_csv/ に置くだけ
    raw.mkdir()
    w1.to_csv(raw / "先週_タイムM.csv", index=False, encoding="cp932")
    got, log = calc()
    assert "[INFO] raw_csv/ に未統合のファイルが 1 本あります（先週_タイムM.csv）。csv_files/全場_*.csv に自動で統合します" in log
    assert "[INFO] raw_csv/ の自動統合: 1 本を統合して raw_csv/merged_done/ に移しました（先週_タイムM.csv）" in log
    assert (raw / "merged_done" / "先週_タイムM.csv").exists() and raw_merge.pending_files(raw) == []
    assert rows_in_csv() == len(old) + len(w1) and got == want([old, w1]) != want([old])
    assert all(read_merged(root)[n].tolist() == want([old, w1], n) for n in PP.INDICATORS)
    # 未統合のファイルが無ければ何もしない（統合の処理を呼ばない・何も出さない）
    with monkeypatch.context() as m:
        m.setattr(raw_merge, "merge_raw", lambda *a, **k: (_ for _ in ()).throw(AssertionError("統合した")))
        got, log = calc()
    assert got == want([old, w1]) and "raw_csv" not in log
    # --no-raw-merge・--mining-only・--no-past-perf（履歴を読まない）では統合しない
    w2.to_csv(raw / "今週_タイムM.csv", index=False, encoding="cp932")
    got, log = calc("--no-raw-merge")
    assert got == want([old, w1]) and "raw_csv" not in log and (raw / "今週_タイムM.csv").exists()
    assert C.main(["--mining-only"]) == 0 and (raw / "今週_タイムM.csv").exists()
    assert C.main(["--merge-only", "--clean", "--no-past-perf"]) == 0 and (raw / "今週_タイムM.csv").exists()
    assert rows_in_csv() == len(old) + len(w1)
    capsys.readouterr()
    # /ingest の取得元 past も、計算の直前に統合する
    logs = []
    res = run_ingest(IngestRequest(sources=["past"], base_paths=[ent_path]), tmp_path / "out", logs.append)["past"]
    assert isinstance(res, common.Outputs), logs
    assert any("raw_csv/ に未統合のファイルが 1 本あります（今週_タイムM.csv）" in m for m in logs)
    assert any("raw_csv/ の自動統合: 1 本を統合して raw_csv/merged_done/ に移しました" in m for m in logs)
    assert (raw / "merged_done" / "今週_タイムM.csv").exists() and rows_in_csv() == len(old) + len(w1) + len(w2)
    f = tmp_path / "out" / "past_sp_st" / "past_sp_avg3" / "20260530_past_sp_avg3.csv"
    assert [v or "0" for v in read_target(f)["ワーク1"]] == want([old, w1, w2])
    (root / "past_perf_settings.json").unlink()
    # 統合できないファイル（レースID(新) の無いCSV・名前で種類の分からない基本CSV）は [WARN] を出して残し、計算は続ける
    (raw / "壊れ_タイムM.csv").write_text("a,b\n1,2\n", encoding="cp932")
    (raw / "メモ.csv").write_text("指数,x\n1,2\n", encoding="cp932")
    got, log = calc()
    assert got == want([old, w1, w2]) and rows_in_csv() == len(old) + len(w1) + len(w2)
    assert "[WARN] raw_csv/壊れ_タイムM.csv に レースID(新) 列が無いので統合しません" in log and "[WARN] raw_csv/メモ.csv: 名前から" in log
    assert "自動統合: 0 本を統合して" in log and "統合できずに raw_csv/ に残したファイル 2 本" in log
    assert sorted(p.name for p in raw_merge.pending_files(raw)) == ["メモ.csv", "壊れ_タイムM.csv"]
    # 次からは読み直さない（残っていることだけ知らせる）
    with monkeypatch.context() as m:
        m.setattr(raw_merge, "merge_raw", lambda *a, **k: (_ for _ in ()).throw(AssertionError("読み直した")))
        got, log = calc()
    assert got == want([old, w1, w2]) and "[WARN] raw_csv/ に、前に統合できなかったファイルが 2 本残っています" in log
    # 新しいファイルが来れば、また統合する（残っていたファイルは残ったまま）
    w3.to_csv(raw / "追加_タイムM.csv", index=False, encoding="cp932")
    got, log = calc()
    assert "未統合のファイルが 3 本あります" in log and "自動統合: 1 本を統合して" in log and "残したファイル 2 本" in log
    assert got == want([old, w1, w2, w3]) and rows_in_csv() == len(base)
    # 統合そのものが失敗しても（書けない場所など）、[WARN] を出して今の csv_files/ のまま計算する
    for name in ("壊れ_タイムM.csv", "メモ.csv", raw_merge.AUTO_SKIP_FILE):
        (raw / name).unlink()
    w3.to_csv(raw / "もう一度_タイムM.csv", index=False, encoding="cp932")
    with monkeypatch.context() as m:
        m.setattr(raw_merge, "merge_raw", lambda *a, **k: (_ for _ in ()).throw(OSError("満杯")))
        got, log = calc()
    assert got == want([old, w1, w2, w3]) and "[WARN] raw_csv/ の自動統合に失敗しました（OSError: 満杯）" in log
    assert (raw / "もう一度_タイムM.csv").exists()
    # 取得元 past を別の csv_dir で試すときは、その隣の raw_csv だけを統合する（本物の raw_csv/ を取り込まない。検証の指摘）
    from shisu.ingest import past_perf as ingest_past
    trial = tmp_path / "trial"
    (trial / "csv_files").mkdir(parents=True)
    (trial / "raw_csv").mkdir()
    old.to_csv(trial / "csv_files" / "全場_タイムM.csv", index=False, encoding="cp932")
    w1.to_csv(trial / "raw_csv" / "試し_タイムM.csv", index=False, encoding="cp932")
    logs = []
    ingest_past.run(common.read_base([ent_path], logs.append), tmp_path / "trial_out", logs.append,
                    csv_dir=trial / "csv_files", result_dir=root / "result_indices",
                    master_dir=trial / "master_csv", settings_path=trial / "settings.json")
    assert (trial / "raw_csv" / "merged_done" / "試し_タイムM.csv").exists() and (raw / "もう一度_タイムM.csv").exists()
    assert any("未統合のファイルが 1 本あります（試し_タイムM.csv）" in m for m in logs)
    f = tmp_path / "trial_out" / "past_sp_avg3" / "20260530_past_sp_avg3.csv"
    assert [v or "0" for v in read_target(f)["ワーク1"]] == want([old, w1])
    # raw_dir= で見るフォルダを変えられる・auto_merge=False なら統合しない（検証の指摘: どちらも無視する変異が通っていた）
    other = tmp_path / "other_raw"
    other.mkdir()
    w2.to_csv(other / "別_タイムM.csv", index=False, encoding="cp932")
    w3.to_csv(trial / "raw_csv" / "残す_タイムM.csv", index=False, encoding="cp932")
    kw = dict(csv_dir=trial / "csv_files", result_dir=root / "result_indices", master_dir=trial / "master_csv",
              settings_path=trial / "settings.json")
    ingest_past.run(common.read_base([ent_path], logs.append), tmp_path / "trial_out2", logs.append, auto_merge=False, **kw)
    assert (other / "別_タイムM.csv").exists() and (trial / "raw_csv" / "残す_タイムM.csv").exists()
    f = tmp_path / "trial_out2" / "past_sp_avg3" / "20260530_past_sp_avg3.csv"
    assert [v or "0" for v in read_target(f)["ワーク1"]] == want([old, w1])
    ingest_past.run(common.read_base([ent_path], logs.append), tmp_path / "trial_out3", logs.append, raw_dir=other, **kw)
    assert (other / "merged_done" / "別_タイムM.csv").exists() and (trial / "raw_csv" / "残す_タイムM.csv").exists()
    f = tmp_path / "trial_out3" / "past_sp_avg3" / "20260530_past_sp_avg3.csv"
    assert [v or "0" for v in read_target(f)["ワーク1"]] == want([old, w1, w2])
    # calc_entry_hensachi も、--csv-dir を別の場所にしたらその隣の raw_csv だけ・--raw-dir でそのフォルダだけを統合する
    # （本物の raw_csv/・csv_files/ に触らない。検証の指摘: 既定のフォルダを見る変異・--csv-dir を無視する変異が通っていた）
    real_rows = rows_in_csv()
    t2 = tmp_path / "trial2"
    (t2 / "csv_files").mkdir(parents=True)
    (t2 / "raw_csv").mkdir()
    old.to_csv(t2 / "csv_files" / "全場_タイムM.csv", index=False, encoding="cp932")
    w1.to_csv(t2 / "raw_csv" / "試し2_タイムM.csv", index=False, encoding="cp932")
    t2_rows = lambda: len(pd.read_csv(t2 / "csv_files" / "全場_タイムM.csv", encoding="cp932", dtype=str, keep_default_na=False))
    cargs = ["--merge-only", "--clean", "--csv-dir", str(t2 / "csv_files"), "--master-dir", str(t2 / "master_csv"),
             "--out-dir", str(t2 / "entries_out")]
    assert C.main(cargs) == 0
    assert (t2 / "raw_csv" / "merged_done" / "試し2_タイムM.csv").exists() and t2_rows() == len(old) + len(w1)
    assert (raw / "もう一度_タイムM.csv").exists() and rows_in_csv() == real_rows
    got = pd.read_csv(t2 / "entries_out" / "entries_merged_hensachi.csv", encoding="cp932", dtype=str, keep_default_na=False)
    assert got["過去SP_3走平均"].tolist() == want([old, w1])
    other2 = tmp_path / "other_raw2"
    other2.mkdir()
    w2.to_csv(other2 / "別2_タイムM.csv", index=False, encoding="cp932")
    w3.to_csv(t2 / "raw_csv" / "残す2_タイムM.csv", index=False, encoding="cp932")
    assert C.main(cargs + ["--raw-dir", str(other2)]) == 0
    assert (other2 / "merged_done" / "別2_タイムM.csv").exists() and (t2 / "raw_csv" / "残す2_タイムM.csv").exists()
    assert t2_rows() == len(old) + len(w1) + len(w2) and rows_in_csv() == real_rows and (raw / "もう一度_タイムM.csv").exists()
    capsys.readouterr()


def test_partial_recalc_does_not_merge_pending_raw_csv(tmp_path, monkeypatch, capsys):
    """過去SP・ST の一部の指数だけの差し替え（--indicators 過去SP_5走最高）では raw_csv/ を統合しない（検証の指摘: 統合すると
    履歴が変わり、差し替えた指数だけが新しい履歴・ほかの7指数は前の履歴の値になって、1つのファイルの中で混ざった）。
    8指数とも書いた差し替え・全部の計算では統合する。"""
    import calc_entry_hensachi as C
    from shisu import raw_merge
    root = tmp_path / "site"
    monkeypatch.setenv("SHISU_BASE_DIR", str(root))
    for k in ("RESULT_INDICES_DIR", "PAST_PERF_SETTINGS", "SHISU_EXT_DIR", "DB_PATH"):
        monkeypatch.delenv(k, raising=False)
    base, sp, st = make_base(seed=5, days=30)
    day = base[RID].str[:8]
    d1, d2 = sorted(day.unique())[-2:]
    old, w1, w2 = base[day < d1], base[day == d1], base[day == d2]
    write_sources(root, old, sp, st)
    ent = make_entries(base)
    (root / "entries_in").mkdir()
    ent.to_csv(root / "entries_in" / "shisu_20260530_1.csv", index=False, encoding="cp932")
    raw = root / "raw_csv"
    raw.mkdir()

    def want(rows, name):
        kind, n, how = PP.INDICATORS[name]
        return [v or "0" for v in entries_oracle(pd.concat(rows, ignore_index=True), sp if kind == "SP" else st, ent, kind, n, how)]

    def values():
        m = read_merged(root)
        return {n: m[n].tolist() for n in PP.INDICATORS}
    assert C.main(["--merge-only", "--clean"]) == 0
    assert values() == {n: want([old], n) for n in PP.INDICATORS}
    w1.to_csv(raw / "先週_タイムM.csv", index=False, encoding="cp932")
    capsys.readouterr()
    assert C.main(["--indicators", "過去SP_5走最高"]) == 0                              # 一部だけ: 統合しない・知らせる
    log = capsys.readouterr().out
    assert "[INFO] raw_csv/ に未統合のファイルが 1 本ありますが、過去SP・ST の一部の指数だけの差し替えでは統合しません" in log
    assert (raw / "先週_タイムM.csv").exists() and "自動で統合します" not in log
    assert values() == {n: want([old], n) for n in PP.INDICATORS}                      # 8指数とも同じ履歴（前の履歴）のまま
    assert want([old, w1], "過去SP_5走最高") != want([old], "過去SP_5走最高")            # 統合していれば値が変わるデータ
    assert C.main(["--mining-only"]) == 0 and (raw / "先週_タイムM.csv").exists()        # 過去SP・ST を含まない差し替え: 何も言わない
    assert "raw_csv" not in capsys.readouterr().out
    assert C.main(["--indicators", ",".join(PP.INDICATORS)]) == 0                       # 8指数とも: 統合する
    assert "csv_files/全場_*.csv に自動で統合します" in capsys.readouterr().out
    assert raw_merge.pending_files(raw) == [] and values() == {n: want([old, w1], n) for n in PP.INDICATORS}
    w2.to_csv(raw / "今週_タイムM.csv", index=False, encoding="cp932")
    assert C.main(["--indicators", "過去ST_3走平均", "--no-raw-merge"]) == 0             # --no-raw-merge なら知らせもしない
    assert "raw_csv" not in capsys.readouterr().out and (raw / "今週_タイムM.csv").exists()
    assert C.main(["--merge-only", "--clean"]) == 0                                     # 全部の計算: 統合する
    assert raw_merge.pending_files(raw) == [] and values() == {n: want([old, w1, w2], n) for n in PP.INDICATORS}


def test_calc_keeps_the_history_when_there_is_no_merged_base_csv(tmp_path, monkeypatch, capsys):
    """csv_files/ に地域別の基本CSVしか無い場所で、先週分を raw_csv/ に置いて calc を回しても、履歴が先週分だけに縮まない
    （検証の指摘: 今回の分だけの 全場_タイムM.csv ができて、998 走の履歴が 35 走になり、値の付く馬が減った）。"""
    import calc_entry_hensachi as C
    root = tmp_path / "site"
    monkeypatch.setenv("SHISU_BASE_DIR", str(root))
    for k in ("RESULT_INDICES_DIR", "PAST_PERF_SETTINGS", "SHISU_EXT_DIR", "DB_PATH"):
        monkeypatch.delenv(k, raising=False)
    base, sp, st = make_base(seed=5, days=30)
    day = base[RID].str[:8]
    d1 = sorted(day.unique())[-1]
    old, w1 = base[day < d1], base[day == d1]
    write_sources(root, old, sp, st)
    (root / "csv_files" / "全場_タイムM.csv").rename(root / "csv_files" / "主５場_タイムM.csv")
    ent = make_entries(base)
    (root / "entries_in").mkdir()
    ent.to_csv(root / "entries_in" / "shisu_20260530_1.csv", index=False, encoding="cp932")
    name = "過去SP_3走平均"
    want = [v or "0" for v in entries_oracle(old, sp, ent, "SP", 3, "avg")]
    assert C.main(["--merge-only", "--clean"]) == 0 and read_merged(root)[name].tolist() == want
    (root / "raw_csv").mkdir()
    w1.to_csv(root / "raw_csv" / "先週_タイムM.csv", index=False, encoding="cp932")
    capsys.readouterr()
    assert C.main(["--merge-only", "--clean"]) == 0
    log = capsys.readouterr().out
    assert "自動では統合しません" in log and "全場_タイムM.csv が無く" in log and "主５場_タイムM.csv から" in log
    assert (root / "raw_csv" / "先週_タイムM.csv").exists() and not (root / "csv_files" / "全場_タイムM.csv").exists()
    assert read_merged(root)[name].tolist() == want and sum(v != "0" for v in want) > 0
    # 基本CSVも無く、履歴（master_csv/）だけが残っている場所でも同じ: 今回の分だけで履歴を作り直さない（検証の指摘）
    (root / "csv_files" / "主５場_タイムM.csv").unlink()
    runs = json.loads((root / "master_csv" / PP.HISTORY_META).read_text(encoding="utf-8"))["rows"]
    capsys.readouterr()
    assert C.main(["--merge-only", "--clean"]) == 0
    log = capsys.readouterr().out
    assert "自動では統合しません" in log and "csv_files/ に基本CSVが無く" in log and f"（{runs} 走）" in log
    assert (root / "raw_csv" / "先週_タイムM.csv").exists() and not (root / "csv_files" / "全場_タイムM.csv").exists()
    assert json.loads((root / "master_csv" / PP.HISTORY_META).read_text(encoding="utf-8"))["rows"] == runs
    assert read_merged(root)[name].tolist() == want
    from shisu.ingest import IngestRequest, common, run_ingest                       # 取得元 past も同じ
    logs = []
    res = run_ingest(IngestRequest(sources=["past"], base_paths=[root / "entries_in" / "shisu_20260530_1.csv"]),
                     tmp_path / "out", logs.append)["past"]
    assert isinstance(res, common.Outputs), logs
    assert any("自動では統合しません" in m and "csv_files/ に基本CSVが無く" in m for m in logs)
    assert (root / "raw_csv" / "先週_タイムM.csv").exists()
    assert json.loads((root / "master_csv" / PP.HISTORY_META).read_text(encoding="utf-8"))["rows"] == runs

