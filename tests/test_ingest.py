"""指数取得（shisu/ingest・shisu/yasui_extractor・/ingest 画面）のテスト。ネットワークには出ない。

各サイトの HTML は、旧スクレイパーの解析コードが前提にしている構造（keibaAI は旧 Readme に残っていた
実ページの断片）をまねた合成のもの。
"""
from __future__ import annotations

import io
import shutil
import threading
import zipfile
from pathlib import Path

import pandas as pd
import pytest

from shisu.csvio import read_csv_any
from shisu.ingest import IngestRequest, common, kayochin, keibaai, kichiuma, lap, omega, run_ingest, validate

# ---------------------------------------------------------------- ベースCSV
# 2025-11-01 東京(05) 1R・2R（各3頭）、2025-11-02 中山(06) 11R（2頭）、2025-11-08 小倉(10) 1R（2頭）
BASE_ROWS = [
    ("202511010504010101", "20251101", "1", "1"), ("202511010504010102", "20251101", "2", "2"),
    ("202511010504010103", "20251101", "3", "3"),
    ("202511010504010201", "20251101", "1", "1"), ("202511010504010202", "20251101", "2", "2"),
    ("202511010504010203", "20251101", "3", "3"),
    ("202511020605021101", "20251102", "1", "1"), ("202511020605021102", "20251102", "2", "2"),
    ("202511081003010101", "20251108", "1", "1"), ("202511081003010102", "20251108", "1", "2"),
]


def base_frame() -> pd.DataFrame:
    return pd.DataFrame([{"レースID(新)": r, "日付S": d, "枠番": w, "馬番": u, "ワーク1": ""} for r, d, w, u in BASE_ROWS])


def write_base(path: Path, df: pd.DataFrame | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes((base_frame() if df is None else df).to_csv(index=False).encode("cp932"))
    return path


class Resp:
    def __init__(self, status=200, content=b"", encoding="utf-8"):
        self.status_code = status
        self.content = content
        self.encoding = encoding
        self.apparent_encoding = encoding
        self.text = content.decode(encoding, errors="replace")


class FakeSession:
    """URL → Resp（または例外）。呼ばれた URL を記録する。"""

    def __init__(self, pages: dict):
        self.pages = pages
        self.calls: list[str] = []

    def get(self, url, headers=None, timeout=None):
        self.calls.append(url)
        v = self.pages.get(url)
        if v is None:
            return Resp(404)
        if isinstance(v, Exception):
            raise v
        if isinstance(v, Resp):
            return v
        return Resp(200, v.encode("utf-8"))


def fast_fetcher(pages, **kw):
    s = FakeSession(pages)
    return common.Fetcher(interval=kw.pop("interval", 2.0), session=s, sleep=lambda _: None, log=lambda m: None,
                          **kw), s


def out_csv(path: Path) -> pd.DataFrame:
    return read_csv_any(path)


# ---------------------------------------------------------------- common
def test_rid_helpers():
    assert common.clean_rid("202511010504010101.0") == "202511010504010101"
    assert common.clean_rid("２０２５１１０１０５０４０１０１０１") == "202511010504010101"
    rid = "202511010504010203"
    assert common.rid12(rid) == "202511010502"
    assert common.key14(rid) == "20251101050203"
    assert common.bid16(rid) == "2025110105040102"
    assert common.key14("2025") == "" and common.int_text("01") == "1" and common.int_text("x") == ""
    assert common.ymd_text("2025/11/1") == "20251101" and common.ymd_text("20251101.0") == "20251101"


def test_read_base_and_write_outputs(tmp_path):
    df = base_frame()
    df.loc[0, "日付S"] = ""                                    # 日付S が空 → レースIDの先頭8桁
    df.loc[1, "レースID(新)"] = "123"                          # 18桁でない → 照合されない
    a = write_base(tmp_path / "in" / "a.csv", df)
    b = write_base(tmp_path / "in" / "b.csv", base_frame().iloc[:3])   # a と重なる行
    logs = []
    base = common.read_base([a, b], logs.append)
    assert len(base) == len(BASE_ROWS) + 3 and base.loc[0, "日付S"] == "20251101"
    assert any("18桁でない行が 1 行" in m for m in logs)
    vals = base["レースID(新)"].map(lambda r: "55.5" if r.endswith("01") else "")
    res = common.write_outputs(base, vals, tmp_path / "out", "x", logs.append)
    merged = out_csv(tmp_path / "out" / "a_merged.csv")
    assert len(merged) == len(BASE_ROWS) and "_source_file" not in merged.columns     # 行は増えない
    day = out_csv(tmp_path / "out" / "20251101_x.csv")
    assert list(day.columns) == ["レースID(新)", "ワーク1"]
    assert not day["レースID(新)"].duplicated().any()               # 2本のベースが重なっても1行
    assert day.set_index("レースID(新)").loc["202511010504010101", "ワーク1"] == "55.5"
    assert {p.name for p in res.files} >= {"a_merged.csv", "b_merged.csv", "20251101_x.csv", "20251102_x.csv"}
    assert (tmp_path / "out" / "20251101_x.csv").read_bytes().decode("cp932")


def test_decode_prefers_declared_charset():
    text = "<th>指数</th>髙"
    sj = text.encode("cp932")
    assert common._decode(Resp(200, sj, "Shift_JIS"), "utf-8") == text            # 宣言（Shift_JIS 系 → cp932）
    assert common._decode(Resp(200, text.encode("utf-8"), "UTF-8"), "cp932") == text   # サイトが UTF-8 に変わっても読める
    r = Resp(200, sj, "cp932")
    r.encoding = "ISO-8859-1"                                                        # charset なし → fallback
    assert common._decode(r, "cp932") == text


def test_read_base_same_name_files_stay_separate(tmp_path):
    a = write_base(tmp_path / "dayA" / "base.csv", base_frame().iloc[:2])
    b = write_base(tmp_path / "dayB" / "base.csv", base_frame().iloc[6:8])
    base = common.read_base([a, b], lambda m: None)
    assert base["_source_file"].tolist() == ["base.csv"] * 2 + ["base_2.csv"] * 2
    common.write_outputs(base, pd.Series("", index=base.index), tmp_path / "o", "x", lambda m: None)
    assert len(out_csv(tmp_path / "o" / "base_merged.csv")) == 2 and len(out_csv(tmp_path / "o" / "base_2_merged.csv")) == 2


def test_lap_duplicate_rows_across_files(tmp_path):
    a, b = tmp_path / "a.csv", tmp_path / "b.csv"
    a.write_bytes(lap_rows().iloc[:2].to_csv(index=False).encode("cp932"))
    b.write_bytes(lap_rows().iloc[1:2].to_csv(index=False).encode("cp932"))
    logs = []
    lap.run([a, b], tmp_path / "o", logs.append, today="20261105")
    assert len(out_csv(tmp_path / "o" / "2F" / "20261012_2F.csv")) == 2 and any("同じ レースID(新)" in m for m in logs)


def test_fetcher_interval_retry_404_and_cancel():
    now = [0.0]
    slept = []

    def sleep(s):
        slept.append(s)
        now[0] += s

    s = FakeSession({"u1": "a", "u2": "b", "boom": RuntimeError("x"), "five": Resp(500)})
    f = common.Fetcher(interval=2.0, session=s, sleep=sleep, clock=lambda: now[0], log=lambda m: None, retries=2)
    assert f.get("u1") == "a" and slept == []                  # 1回目は待たない
    assert f.get("u2") == "b" and sum(slept) == pytest.approx(2.0)
    slept.clear()
    assert f.get("missing") is None and s.calls.count("missing") == 1      # 404 はやり直さない
    assert f.get("five") is None and s.calls.count("five") == 3            # 5xx は2回やり直す
    assert f.get("boom") is None and s.calls.count("boom") == 3
    assert sum(slept) >= 2.0 * 3                                         # やり直しは待ちを伸ばす
    stop = threading.Event()
    stop.set()
    f2 = common.Fetcher(interval=0, session=s, sleep=sleep, log=lambda m: None, stop=stop)
    with pytest.raises(common.Cancelled):
        f2.get("u1")


# ---------------------------------------------------------------- ① Ω指数
def omega_html(rows):
    body = "".join(f"<tr><td>{w}</td><td>{u}</td><td>{n}</td><td>牡3</td><td>{v}</td></tr>" for w, u, n, v in rows)
    return ("<html><body><table><tr><th>x</th></tr><tr><td>1</td></tr></table>"
            "<table><thead><tr><th>枠</th><th>馬番</th><th>馬名</th><th>性齢</th><th>Ω指数</th></tr></thead>"
            f"<tbody>{body}</tbody></table></body></html>")


def test_omega_parse_and_run(tmp_path):
    html = omega_html([(1, 1, "アア", "98.5"), (2, 2, "イイ", "-"), (3, 3, "ウウ", "101")])
    assert omega.parse(html) == [{"枠": "1", "馬番": "1", "馬名": "アア", "値": "98.5"},
                                 {"枠": "3", "馬番": "3", "馬名": "ウウ", "値": "101"}]
    base = common.read_base([write_base(tmp_path / "base.csv")], lambda m: None)
    pages = {omega.race_url("202511010501"): omega_html([(1, 1, "a", "90"), (2, 2, "b", "80"), (3, 3, "c", "70"),
                                                         (3, 3, "c", "70")]),       # 同じ馬が2回 → 行は増えない
             omega.race_url("202511010502"): omega_html([(1, 1, "a", "60"), (9, 2, "b", "50")]),   # 枠違い → 照合しない
             omega.race_url("202511020611"): omega_html([(1, 1, "a", "40")])}
    f, s = fast_fetcher(pages)
    res = omega.run(base, f, tmp_path / "omega", lambda m: None)
    assert s.calls == [omega.race_url(r) for r in ("202511010501", "202511010502", "202511020611", "202511081001")]
    day = out_csv(tmp_path / "omega" / "20251101_omega.csv").set_index("レースID(新)")["ワーク1"]
    assert day.to_dict() == {"202511010504010101": "90", "202511010504010102": "80", "202511010504010103": "70",
                             "202511010504010201": "60", "202511010504010202": "", "202511010504010203": ""}
    assert res.matched == 5 and len(out_csv(tmp_path / "omega" / "base_merged.csv")) == len(BASE_ROWS)


# ---------------------------------------------------------------- ② 吉馬
def kichiuma_html(rows, wrap=True):
    head = ('<tr><th>枠</th><th>馬</th><th>競　走　馬　名</th><th>SP能力値</th><th>先行力</th>'
            '<th colspan="2">SP信頼</th><th colspan="2">SP調整</th><th colspan="2">SP最大</th><th colspan="2">末脚力</th></tr>')
    body = ""
    for u, name, vals in rows:
        a, b, c, d, e, f = vals
        body += (f"<tr><td>1</td><td>{u}</td><td>{name}</td><td>{a}</td><td>{b}</td>"
                 f"<td>A</td><td>{c}</td><td>B</td><td>{d}</td><td>C</td><td>{e}</td><td>D</td><td>{f}</td></tr>")
    table = f"<table>{head}{body}</table>"
    return f"<html><body><table><tr><td>dummy</td></tr></table>{'<div id=fp_form>' + table + '</div>' if wrap else table}</body></html>"


def test_kichiuma_url_and_parse():
    assert kichiuma.race_url("202601050601010110") == \
        "https://kichiuma.net/php/search.php?race_id=202601050176&date=2026%2F1%2F5&no=1&id=76&p=fp"
    assert "id=80" in kichiuma.race_url("202601171001020905") and "no=9" in kichiuma.race_url("202601171001020905")
    rows = kichiuma.parse(kichiuma_html([(1, "アア", ("55", "48", "60", "-3", "71", "35.1")),
                                         (2, "イイ", ("50", "", "58", "2", "66", "34.0"))]))
    assert rows[0] == {"馬番": "1", "馬名": "アア", "sp_ability": "55", "senkou": "48", "sp_trust": "60",
                       "sp_control": "-3", "sp_max": "71", "sueashi": "35.1"}
    assert rows[1]["senkou"] == ""
    assert kichiuma.parse(kichiuma_html([(1, "ア", ("1",) * 6)], wrap=False))[0]["sp_max"] == "1"   # fp_form 無し
    assert kichiuma.parse("<table><tr><th>馬</th></tr><tr><td>1</td></tr></table>") == []


def test_kichiuma_run(tmp_path):
    base = common.read_base([write_base(tmp_path / "base.csv")], lambda m: None)
    pages = {kichiuma.race_url("202511010504010101"): kichiuma_html([(1, "a", ("1", "2", "3", "4", "5", "6")),
                                                                     (3, "c", ("7", "8", "9", "10", "11", "12"))])}
    f, s = fast_fetcher(pages)
    kichiuma.run(base, f, tmp_path / "k", lambda m: None)
    assert len(s.calls) == 4 and s.calls[0] == kichiuma.race_url("202511010504010101")   # 1レース1回
    for key, want in (("sp_ability", ("1", "", "7")), ("sueashi", ("6", "", "12"))):
        df = out_csv(tmp_path / "k" / f"kichiuma_{key}" / f"20251101_kichiuma_{key}.csv")
        assert tuple(df["ワーク1"].iloc[:3]) == want
    assert (tmp_path / "k" / "kichiuma_senkou" / "base_senkou_merged.csv").exists()     # {元名}_{key}_merged.csv
    assert not (tmp_path / "k" / "kichiuma_senkou" / "base_merged.csv").exists()


# ---------------------------------------------------------------- ③ かよちん
def kayochin_html(races):
    rows = ""
    for r, pairs in races.items():
        circ = "".join(f"<td>{chr(0x2460 + h - 1) if h else ''}</td>" for h, _ in pairs)
        vals = "".join(f"<td>{v}</td>" for _, v in pairs)
        rows += f"<tr><td>{r}R</td>{circ}</tr><tr><td>指</td>{vals}</tr><tr><td>印</td><td>◎</td></tr>"
    return f"<html><body><table>{rows}</table></body></html>"


def test_kayochin_key_parse_and_run(tmp_path):
    assert kayochin.page_key("202511020605021101") == "251102nakayama"
    assert kayochin.page_key("202511020705021101") == "251102cyuukyo"
    assert kayochin.page_key("202511020805021101") == "251102kyouto"
    data = kayochin.parse(kayochin_html({1: [(1, "52"), (2, ""), (3, "47")], 12: [(10, "-3")]}))
    assert data == {1: [(1, 52), (3, 47)], 12: [(10, -3)]}               # 空欄の位置で対がずれない
    html = kayochin_html({11: [(1, "50")]}).replace("<td>11R</td>", "<td>11R 15:25 芝1600m</td>")
    assert kayochin.parse(html) == {11: [(1, 50)]}                        # 旧版と同じ前方一致
    base = common.read_base([write_base(tmp_path / "base.csv")], lambda m: None)
    pages = {kayochin.page_url("251101tokyo"): kayochin_html({1: [(1, "52"), (2, "48"), (3, "47")], 2: [(3, "60")]})}
    f, s = fast_fetcher(pages)
    kayochin.run(base, f, tmp_path / "ka", lambda m: None)
    assert s.calls == [kayochin.page_url(k) for k in ("251101tokyo", "251102nakayama", "251108kokura")]
    day = out_csv(tmp_path / "ka" / "20251101_kayochin.csv")["ワーク1"].tolist()
    assert day == ["52", "48", "47", "", "", "60"]


# ---------------------------------------------------------------- ④ keibaAI
KEIBAAI_B = ('<html><head><meta name="description" content="【高回収率】過去10年統計データで分析！2025年11月1日東京競馬場 2R2歳未勝利">'
             '<title>x</title></head><body><table class="race_table"><thead><tr><th>馬番</th><th>馬名</th><th>人気</th>'
             '<th class="predict_head"><strong>AI予想</strong></th></tr></thead><tbody>'
             '<tr><td><p class="umaban_wrap waku_1">3</p></td><td>a</td><td>1</td><td><p class="predict_wrap predict_1">'
             '<span class="mark">◎</span><span class="predict">74.9</span></p></td></tr>'
             '<tr><td><p class="umaban_wrap waku_1">1</p></td><td>b</td><td>2</td><td><p class="predict_wrap predict_2">'
             '<span class="mark">○</span><span class="predict">73.5</span></p></td></tr></tbody></table></body></html>')
KEIBAAI_A = ('<html><head><title>「2歳未勝利」の無料AI競馬予想 2025年11月2日 中山競馬場 11R</title></head><body>'
             '<table><tr><th>馬番</th><th>馬名</th><th>AI 予想</th></tr>'
             '<tr><td>1</td><td>a</td><td><div class="mark">◎</div><div class="predict">61.0</div></td></tr>'
             '<tr><td>2</td><td>b</td><td><div class="predict">58.2</div></td></tr></table></body></html>')


def test_keibaai_parse_patterns():
    b = keibaai.parse(KEIBAAI_B)
    assert b == {"date": "20251101", "place": "05", "race": "02", "rows": [("03", "74.9"), ("01", "73.5")]}
    a = keibaai.parse(KEIBAAI_A)
    assert a == {"date": "20251102", "place": "06", "race": "11", "rows": [("01", "61.0"), ("02", "58.2")]}
    assert keibaai.parse("<html><title>no info</title></html>") is None


def test_keibaai_run(tmp_path):
    base = common.read_base([write_base(tmp_path / "base.csv")], lambda m: None)
    pages = {keibaai.page_url(100): KEIBAAI_B, keibaai.page_url(101): KEIBAAI_A, keibaai.page_url(103): KEIBAAI_B}
    f, s = fast_fetcher(pages)
    keibaai.run(base, f, tmp_path / "ai", 100, 103, lambda m: None)
    assert s.calls == [keibaai.page_url(i) for i in range(100, 104)]
    d1 = out_csv(tmp_path / "ai" / "20251101_keibaAI.csv").set_index("レースID(新)")["ワーク1"]
    assert d1["202511010504010203"] == "74.9" and d1["202511010504010201"] == "73.5" and d1["202511010504010101"] == ""
    assert not d1.index.duplicated().any()
    d2 = out_csv(tmp_path / "ai" / "20251102_keibaAI.csv")["ワーク1"].tolist()
    assert d2 == ["61.0", "58.2"]
    with pytest.raises(ValueError):
        keibaai.run(base, f, tmp_path / "ai", 5, 4)


# ---------------------------------------------------------------- ⑤ 一隊（廃止）
def test_ittai_is_discontinued(tmp_path, monkeypatch):
    """一隊はサイト側の仕様変更で取得できなくなったので廃止。--sources ittai は理由つきで断る。"""
    import importlib.util
    import ingest as cli
    from shisu.ingest import DISCONTINUED, ORDER, SOURCES
    assert "ittai" not in SOURCES and "ittai" not in ORDER and importlib.util.find_spec("shisu.ingest.ittai") is None
    errs = validate(IngestRequest(sources=["ittai"], base_paths=[write_base(tmp_path / "b.csv")]))
    assert errs == [DISCONTINUED["ittai"]] and "廃止" in errs[0]
    monkeypatch.setenv("SHISU_BASE_DIR", str(tmp_path))
    assert cli.main(["--sources", "omega,ittai", "--base", str(tmp_path / "b.csv")]) == 2


# ---------------------------------------------------------------- ⑥ ラップ
LAP_COLUMNS = ["レースID(新)", "日付S", "場所", "芝・ダ", "距離", "コース区分", "馬場状態", "クラス名", "年齢限定", "着順",
               "着差", "補正", "レース印２", "1角", "2角", "3角", "4角", "人気", "単勝オッズ", "ワーク1"]


def lap_rows():
    laps7 = " 7.1-11.0-11.7-12.0-12.2-12.3-12.4"
    rows = [
        # rid, 日付, 芝ダ, 距離, クラス, 年齢, 着順, 着差, 補正, 印2, ラップ
        ("202610120504051211", "20261012", "ダ", "1300", "1勝", "３上", "１", "-0.0", " 92", "-0.7", laps7),
        ("202610120504051209", "20261012", "ダ", "1300", "1勝", "３上", "２", "0.3", " 92", "不能", laps7),
        ("202610120504051213", "20261012", "ダ", "1300", "1勝", "３上", "消", "0.3", " 89", "-0.7", laps7),
        ("202610120504051214", "20261012", "ダ", "1300", "1勝", "３上", "止", "0.3", " 89", "-0.7", laps7),
        ("202610120504051215", "20261012", "ダ", "1300", "1勝", "３上", "外", "", " 89", "-0.7", laps7),
        ("202610120504051216", "20261012", "ダ", "1300", "1勝", "３上", "3", "abc", " 89", "-0.7", laps7),
        ("202610130504051101", "20261013", "芝", "1000", "Ｇ３", "２歳", "1", "0.0", "90", "±0.0", "11.9-10.3-10.8-11.0-11.5"),
        ("202610130504051102", "20261013", "ダ", "1150", "ｵｰﾌﾟﾝ", "３歳", "3", "0.5", "85", "", "12.0-10.8-11.2-11.9-12.1-12.3"),
    ]
    out = []
    for rid, d, sd, dist, cls, age, fin, diff, hosei, mark, laps in rows:
        out.append(dict(zip(LAP_COLUMNS, [rid, d, "東京", sd, dist, "", "良", cls, age, fin, diff, hosei, mark,
                                          "", "", "", "", "1", "3.5", laps])))
    return pd.DataFrame(out, columns=LAP_COLUMNS)


def test_lap_formulas(tmp_path):
    p = tmp_path / "lap.csv"
    p.write_bytes(lap_rows().to_csv(index=False).encode("cp932"))
    res = lap.run([p], tmp_path / "lap", lambda m: None, today="20261105")
    assert res.total == 8 and res.matched == 4           # 消・止・外・着差が数でない行を除く
    get = lambda folder, day: out_csv(tmp_path / "lap" / folder / f"{day}_{folder}.csv")
    f2 = get("2F", "20261012")
    assert list(f2.columns) == ["レースID(新)", "計算結果"]
    assert f2["計算結果"].tolist() == ["24.7", "25.0"]                    # 12.3+12.4 / +0.3
    assert get("1F", "20261012")["計算結果"].tolist() == ["12.5", "12.5"]  # 12.4 + 1勝0.1、3上は補正なし
    # 4F: 末尾4F=48.9。1着: 48.9 - (-0.7/2) = 49.25→round=49.2（Python の round）。ダ1300 の基準 49.3
    #     → 48 - round(49.3-49.2, 1) = 47.9 / 2着: 48.9+0.3=49.2, 不能 +3.5 = 52.7 → 48-(49.3-52.7)=51.4
    assert get("4F", "20261012")["計算結果"].tolist() == ["47.9", "51.4"]
    # 33rap: 末尾6本の前3本（11.0+11.7+12.0=34.7）− 末尾3本（12.2+12.3+12.4=36.9）= -2.2
    assert get("33rap", "20261012")["計算結果"].tolist() == ["-2.2", "-2.2"]
    # テン2F: 7.1+11.0=18.1、1300m は ×4/3 = 24.1333→24.1、1F は 12.0666→12.1
    r2 = get("rabbit_2F", "20261012")
    assert list(r2.columns) == ["レースID(新)", "逃げ馬2F指数"] and r2["逃げ馬2F指数"].tolist() == ["24.1", "24.1"]
    assert get("rabbit_1F", "20261012")["逃げ馬1F指数"].tolist() == ["12.1", "12.1"]
    # 1000m（ラップ5本）: 33rap = (10.3+10.8) - (11.0+11.5) = -1.4。1F: 11.5 + G3 0.5 - 2歳 0.2 = 11.8
    #   4F: 10.3+10.8+11.0+11.5=43.6、±0.0 → 43.6、芝1000 基準43.8 → 48-(43.8-43.6)=47.8
    # 1150m（ラップ6本）: 33rap = round((12.0+10.8+11.2)*6/5,1)=40.8 - (11.9+12.1+12.3=36.3) = 4.5
    #   1F: 3着・補正85 → 12.3 + オープン0.4 - 3歳0.1 = 12.6。4F: 印2 が空欄 → 空欄（旧版と同じ）
    #   テン2F: (12.0+10.8)*8/7 = 26.057→26.1、1F 13.0285→13.0
    assert get("33rap", "20261013")["計算結果"].tolist() == ["-1.4", "4.5"]
    assert get("1F", "20261013")["計算結果"].tolist() == ["11.8", "12.6"]
    assert get("4F", "20261013")["計算結果"].tolist() == ["47.8", ""]
    assert get("rabbit_2F", "20261013")["逃げ馬2F指数"].tolist() == ["22.2", "26.1"]
    pace = out_csv(tmp_path / "lap" / "pace" / "20261105_pace_of_racecoment.csv")
    assert pace["計算結果"].iloc[0] == "逃げ馬2F：24.1、逃げ馬1F：12.1" and len(pace) == 4


def test_lap_star6_distance_format_gives_same_output(tmp_path):
    """★6タブの形（芝・ダ 列が無く 距離 が「ダ1300」）でも、芝・ダ と距離が分かれた形と同じ結果（4F・33rap など）。"""
    split = lap_rows()
    star6 = split.drop(columns=["芝・ダ"]).assign(距離=split["芝・ダ"] + split["距離"])
    blank = split.assign(**{"芝・ダ": ""}).assign(距離=split["芝・ダ"] + split["距離"] + "m")
    outs = []
    for name, df in (("split", split), ("star6", star6), ("blank", blank)):
        p = tmp_path / f"{name}.csv"
        p.write_bytes(df.to_csv(index=False).encode("cp932"))
        lap.run([p], tmp_path / name, lambda m: None, today="20261105")
        outs.append({f.relative_to(tmp_path / name).as_posix(): f.read_bytes() for f in (tmp_path / name).rglob("*.csv")})
    assert outs[0] == outs[1] == outs[2] and len(outs[0]) > 10
    assert out_csv(tmp_path / "star6" / "4F" / "20261012_4F.csv")["計算結果"].tolist() == ["47.9", "51.4"]


def test_lap_bad_laps_are_blank_not_crash(tmp_path):
    df = lap_rows().iloc[:2].copy()
    df.loc[0, "ワーク1"] = "7.1-abc-11.7"
    p = tmp_path / "lap.csv"
    p.write_bytes(df.to_csv(index=False).encode("cp932"))
    logs = []
    lap.run([p], tmp_path / "o", logs.append, today="20261105")
    assert out_csv(tmp_path / "o" / "2F" / "20261012_2F.csv")["計算結果"].tolist() == ["", "25.0"]
    assert any("読めない行: 1" in m for m in logs)


# ---------------------------------------------------------------- 安井 Excel
def make_yasui_xlsx(path: Path, sheets: dict[str, list[list]]) -> Path:
    import openpyxl
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    header2 = [None, "レース情報", None, None, "基本情報", None, None, None, None, None, None, None, "ステータス"]
    header3 = [None, "場", "レース", "条件", "枠番", "馬番", "状態", "展開", "能力", "ランク", None, "馬名",
               "スピード", None, "スタミナ", None, "パワー", None, "根性", None, "賢さ", None, "体力", "やる気",
               "芝", "ダート"]
    for name, rows in sheets.items():
        ws = wb.create_sheet(name)
        ws.append([None])
        ws.append(header2)
        ws.append(header3)
        for r in rows:
            ws.append(r)
    path.parent.mkdir(parents=True, exist_ok=True)
    wb.save(path)
    return path


def yrow(place, race, waku, uma, rank, name, sp, st, pw, ko, ka, tai, yaru):
    return [None, place, race, "３歳未勝利　ダート1200ｍ", str(waku), f"{uma:02d}", "◎", "", "", rank, "F+", name,
            sp, "E", st, "G", pw, "D", ko, "E", ka, "E", tai, yaru, "A", "G"]


def test_split_status_and_dates():
    from shisu.yasui_extractor import file_year_month, sheet_date, split_status
    assert split_status("48⑥") == ("48", 6)
    assert split_status("-17⑫") == ("-17", 12)
    assert split_status("⑯") == ("", 16)
    assert split_status("１０３⑱") == ("103", 18)
    assert split_status(34) == ("34", None) and split_status(None) == ("", None) and split_status("") == ("", None)
    assert split_status("  5⑳ ") == ("5", 20)
    nfd = "ステータス新バージョン2025_11月.xlsx".replace("バ", "バ")
    assert file_year_month(nfd) == (2025, 11)
    assert file_year_month("f99e1aad-_____________2026_1_.xlsx") == (2026, 1)
    assert sheet_date("1101", 2025, 11) == ("20251101", "")
    assert sheet_date("0104", 2025, 12) == ("20260104", "")          # 年をまたぐ
    assert sheet_date("1228", 2026, 1) == ("20251228", "")
    assert sheet_date("0301", 2026, 2) == ("20260301", "")           # 翌月の日曜はそのまま
    d, note = sheet_date("1029", 2025, 11)                            # 水曜 → 11/29（土）と読み替え
    assert d == "20251129" and "読み替え" in note
    assert sheet_date("1124", 2025, 11) == ("20251124", "")          # 月曜の祝日開催
    assert sheet_date("abc", 2025, 11)[0] == "" and sheet_date("1101", None, None)[0] == ""


def test_yasui_extract_and_target_outputs(tmp_path):
    from shisu import yasui_extractor as y
    xlsx = make_yasui_xlsx(tmp_path / "x" / "ステータス新バージョン2025_11月.xlsx", {
        "1101": [yrow("東京", 1, 1, 1, 34, "アア", "48⑥", "-17⑫", "57⑧", "50⑥", "40⑨", 4, 0),
                 yrow("東京", 1, 2, 2, None, "イイ", "⑯", "3⑭", "42⑨", "41⑫", "⑬", 5, 2),
                 yrow("東京", 2, 1, 1, 39, "ウウ", "54④", "79①", "68③", "52④", "78①", 4, 5),
                 [None, None, None, None, None, None]],                       # 空行は飛ばす
        "1102": [yrow("中山", 11, 1, 1, 40, "エエ", "60①", "1⑨", "60⑦", "54③", "50③", 5, 1)],
        "1029": [yrow("京都", 1, 1, 1, 41, "オオ", "70①", "2①", "3①", "4①", "5①", 3, 3)],   # 11/29 と読み替え
    })
    base = base_frame()
    base.loc[len(base)] = ["202511290801010101", "20251129", "1", "1", ""]
    base["馬名S"] = ""
    base.loc[0, "馬名S"] = "アア"
    b = common.read_base([write_base(tmp_path / "base.csv", base)], lambda m: None)
    logs = []
    res = y.run([xlsx], b, tmp_path / "yasui", logs.append)
    ex = out_csv(tmp_path / "yasui" / "yasui_extract.csv")
    assert len(ex) == 5 and res.matched == 5
    r0 = ex.iloc[0]
    assert (r0["安井_スピード"], r0["安井_スピード_Excel順位"], r0["安井_スタミナ"], r0["安井_スタミナ_Excel順位"]) == \
        ("48", "6", "-17", "12")
    assert ex.iloc[1]["安井_ランク"] == "" and ex.iloc[1]["安井_スピード"] == "" and ex.iloc[1]["安井_スピード_Excel順位"] == "16"
    assert ex.iloc[4]["日付"] == "20251129" and ex.iloc[4]["レースID(新)"] == "202511290801010101"
    assert any("読み替え" in m for m in logs)
    sp = out_csv(tmp_path / "yasui" / "yasui_speed" / "20251101_yasui_speed.csv").set_index("レースID(新)")["ワーク1"]
    assert sp["202511010504010101"] == "48" and sp["202511010504010102"] == "" and sp["202511010504010201"] == "54"
    assert out_csv(tmp_path / "yasui" / "yasui_yaruki" / "20251102_yasui_yaruki.csv")["ワーク1"].tolist() == ["1", ""]
    assert (tmp_path / "yasui" / "yasui_rank" / "base_rank_merged.csv").exists()          # 吉馬と同じ名前の付け方
    assert len(out_csv(tmp_path / "yasui" / "yasui_konjo" / "base_konjo_merged.csv")) == len(base)
    # Excel に無い開催日（ベースの 20251108）の TARGET 用CSVは作らない
    assert not (tmp_path / "yasui" / "yasui_speed" / "20251108_yasui_speed.csv").exists()
    assert not res.notes
    # 出馬表用の yasui_{YYYYMMDD}.csv は廃止（ext_indices/yasui/ 経由で出馬表にも結び付く）
    assert not (tmp_path / "yasui" / "entries_in").exists() and not any("entries_in" in str(p) for p in res.files)


YASUI_KEYS = ("rank", "speed", "stamina", "power", "konjo", "kashikosa", "tairyoku", "yaruki")


def test_yasui_without_base_writes_per_indicator_files(tmp_path):
    """ベースCSVがどこにも無くても、8指数ごとのフォルダに日付別CSVを出す（レースID(新) の代わりに 日付・場所・R・馬番）。"""
    from shisu import yasui_extractor as y
    xlsx = make_yasui_xlsx(tmp_path / "ステータス新バージョン2025_12月.xlsx", {
        "1206": [yrow("中山", 2, 1, 2, 34, "イイ", "48⑥", "1①", "1①", "1①", "1①", 4, 0),
                 yrow("中山", 1, 1, 1, 30, "アア", "-17⑫", "1①", "1①", "1①", "1①", 3, 2),
                 yrow("阪神", 1, 1, 1, 31, "ウウ", "⑯", "1①", "1①", "1①", "1①", 5, 1)],
        "0104": [yrow("中山", 11, 1, 1, 40, "エエ", "60①", "1⑨", "60⑦", "54③", "50③", 5, 1)]})   # 年をまたぐ
    logs = []
    res = y.run([xlsx], None, tmp_path / "o", logs.append, search_dirs=[tmp_path / "nothing"])
    names = sorted(str(p.relative_to(tmp_path / "o")) for p in res.files)
    want = sorted(["yasui_extract.csv"] + [f"yasui_{k}/{d}_yasui_{k}.csv" for k in YASUI_KEYS
                                           for d in ("20251206", "20260104")])
    assert names == want
    sp = out_csv(tmp_path / "o" / "yasui_speed" / "20251206_yasui_speed.csv")
    assert list(sp.columns) == ["日付", "場所", "場所コード", "R", "馬番", "馬名", "ワーク1"]
    assert sp[["場所", "R", "馬番", "ワーク1"]].values.tolist() == [["中山", "1", "1", "-17"], ["中山", "2", "2", "48"],
                                                                 ["阪神", "1", "1", ""]]
    assert out_csv(tmp_path / "o" / "yasui_yaruki" / "20260104_yasui_yaruki.csv")["ワーク1"].tolist() == ["1"]
    note = res.notes[0]
    assert "ベースCSVに存在しない開催日 2日" in note and "12/06(土) 3頭" in note and "01/04(日) 1頭" in note
    assert "非開催日・シート名の日付の打ち間違い" in note and "ベースCSV（または出馬表CSV）を一緒に指定" in note
    assert any("ベースCSVに存在しない開催日" in m for m in logs)
    assert not (tmp_path / "o" / "entries_in").exists()


def test_yasui_finds_base_in_search_dirs(tmp_path):
    """ベースCSVを指定しなくても、ingest_in/base/ や entries_in/ に該当日のCSVがあれば そこから レースID(新) を引く。
    指定したベースに無い日だけを補う。どこにも無い日は指数別CSV（レースIDなし）と案内。"""
    from shisu import yasui_extractor as y
    xlsx = make_yasui_xlsx(tmp_path / "ステータス新バージョン2025_11月.xlsx", {
        "1101": [yrow("東京", 1, 1, 1, 34, "アア", "48⑥", "1①", "1①", "1①", "1①", 4, 0)],
        "1102": [yrow("中山", 11, 1, 1, 40, "エエ", "60①", "1⑨", "60⑦", "54③", "50③", 5, 1)],
        "1108": [yrow("小倉", 1, 1, 1, 41, "オオ", "70①", "2①", "3①", "4①", "5①", 3, 3)],
        "1115": [yrow("東京", 3, 1, 1, 41, "カカ", "71①", "2①", "3①", "4①", "5①", 3, 3)]})
    given = common.read_base([write_base(tmp_path / "given" / "base.csv", base_frame().iloc[:6])], lambda m: None)
    ingest_base = tmp_path / "ingest_in" / "base"
    write_base(ingest_base / "base.csv", base_frame().iloc[6:8])                        # 11/02 中山（名前が重なる）
    entries = tmp_path / "entries_in"
    write_base(entries / "shisu_20251108_1.csv", base_frame().iloc[8:10])               # 11/08 小倉
    write_base(entries / "shisu_20251108_2.csv", base_frame().iloc[8:10])               # 同じ日の別ファイルは読まない
    write_base(entries / "yasui_20251115.csv", pd.DataFrame([{"レースID(新)": "202511150504030101", "日付S": "20251115",
                                                             "枠番": "1", "馬番": "1", "ワーク1": ""}]))  # 自分の出力は使わない
    logs = []
    res = y.run([xlsx], given, tmp_path / "o", logs.append, search_dirs=[ingest_base, entries],
                exclude_paths=[tmp_path / "given" / "base.csv"])
    assert res.matched == 3
    used = next(m for m in logs if "補いました" in m)
    assert "base/base.csv" in used and "entries_in/shisu_20251108_1.csv" in used and "shisu_20251108_2" not in used
    assert "yasui_20251115" not in used
    o = tmp_path / "o" / "yasui_speed"
    assert out_csv(o / "20251102_yasui_speed.csv")["ワーク1"].tolist() == ["60", ""]
    assert out_csv(o / "20251108_yasui_speed.csv")["レースID(新)"].tolist() == ["202511081003010101", "202511081003010102"]
    assert list(out_csv(o / "20251115_yasui_speed.csv").columns)[0] == "日付"          # どこにも無い日
    merged = sorted(p.name for p in o.glob("*_merged.csv"))
    assert merged == ["base_2_speed_merged.csv", "base_speed_merged.csv", "shisu_20251108_1_speed_merged.csv"]
    assert len(res.notes) == 1 and "11/15(土)" in res.notes[0]


def test_run_ingest_yasui_uses_ingest_in_base(tmp_path, monkeypatch):
    """画面・CLI で安井 Excel だけを選んでベースCSVを忘れても、ingest_in/base/ の該当日のCSVを自動で使う。"""
    monkeypatch.setenv("SHISU_BASE_DIR", str(tmp_path))
    write_base(tmp_path / "ingest_in" / "base" / "今週.csv")
    xlsx = make_yasui_xlsx(tmp_path / "x" / "ステータス新バージョン2025_11月.xlsx",
                           {"1101": [yrow("東京", 2, 1, 1, 34, "アア", "48⑥", "1①", "1①", "1①", "1①", 4, 0)]})
    res = run_ingest(IngestRequest(sources=["yasui"], yasui_paths=[xlsx]), tmp_path / "out", lambda m: None)["yasui"]
    assert res.matched == 1 and not res.notes
    d = out_csv(tmp_path / "out" / "yasui" / "yasui_speed" / "20251101_yasui_speed.csv").set_index("レースID(新)")
    assert d.loc["202511010504010201", "ワーク1"] == "48"
    assert (tmp_path / "out" / "yasui" / "yasui_speed" / "今週_speed_merged.csv").exists()


def test_yasui_ext_copy_feeds_calc_entry_hensachi(tmp_path):
    """安井の TARGET 取込用CSVを ext_indices/yasui/ に置けば、calc_entry_hensachi が出馬表に結び付けて 安井_* の偏差値・順位が付く。
    順位は値から計算する（過去側は TARGET に取り込んだ値から順位を出すので、Excel の丸数字は使わない）。"""
    import calc_entry_hensachi as c
    from shisu import yasui_extractor as y
    rows = [yrow("東京", 1, (u + 1) // 2, u, 30 + u, f"ウマ{u}", f"{100 - u * 5}{chr(0x2460 + u - 1)}", "1①", "1①",
                 "1①", "1①", 4, 0) for u in range(1, 11)]
    rows[2][12] = "99③"                     # 値は1番大きいが丸数字は3位 → 値から計算した 1位 を使う
    rows[4][12] = "70⑤"
    rows[5][12] = "70⑥"                     # 同値は同順位（丸数字は分けている）
    xlsx = make_yasui_xlsx(tmp_path / "ステータス新バージョン2025_11月.xlsx", {"1101": rows})
    base = pd.DataFrame([{"レースID(新)": f"2025110105040101{u:02d}", "日付S": "20251101", "枠番": str((u + 1) // 2),
                          "馬番": str(u), "ワーク1": ""} for u in range(1, 11)])
    b = common.read_base([write_base(tmp_path / "base.csv", base)], lambda m: None)
    res = y.run([xlsx], b, tmp_path / "o", lambda m: None)
    from shisu.ingest import copy_to_ext
    copy_to_ext(res.files, tmp_path / "o", tmp_path / "ext" / "yasui")      # /ingest が ext_indices/yasui/ に置く
    main = pd.DataFrame([{"レースID(新)": f"2025110105040101{u:02d}", "場 R": "東1", "場所": "東京", "馬番": str(u),
                          "馬名S": f"ウマ{u}", "SAV": str(50 + u)} for u in range(1, 11)])
    lookups = c.load_ext(tmp_path / "ext", log=lambda m: None)
    assert set(lookups) == {"安井_ランク", "安井_スピード", "安井_スタミナ", "安井_パワー", "安井_根性", "安井_賢さ",
                            "安井_体力", "安井_やる気"}
    yas, masks, added = c.attach_ext(main, lookups, "main", log=lambda m: None)
    assert not [col for col in yas.columns if col.startswith("安井") and col.endswith("順位")]   # 順位は値から
    out = c.process_df(yas, "main", verbose=False, last_masks=masks, ext_cols=added)
    assert {"安井_スピード_偏差値", "安井_スピード_順位", "安井_ランク_順位帯_s1", "SAV_順位"} <= set(out.columns)
    sp_rank = out.set_index("馬番")["安井_スピード_順位"].astype(str)
    assert sp_rank["3"] == "1" and sp_rank["1"] == "2"
    assert sp_rank["5"] == sp_rank["6"]
    # 過去側（replace）と同じ関数・同じ値なら同じ順位になる
    from shisu.hensachi import compute_indicator
    from shisu.indicators import spec_for
    hist = compute_indicator(yas["安井_スピード"], pd.Series("r", index=yas.index), spec_for("安井_スピード"),
                             pd.Series(False, index=yas.index), None)
    assert [str(int(v)) for v in hist["順位"]] == [sp_rank[str(u)] for u in range(1, 11)]
    assert out.set_index("馬番")["安井_ランク_順位"].astype(str)["10"] == "1"


def test_yasui_indicators_in_registry():
    from shisu.indicators import canonical_indicator, is_known_indicator, parse_source_name, spec_for
    for n in ("安井_ランク", "安井_スピード", "安井_スタミナ", "安井_パワー", "安井_根性", "安井_賢さ", "安井_体力", "安井_やる気"):
        assert is_known_indicator(n) and canonical_indicator(n) == n and not spec_for(n).reverse
    assert parse_source_name("主５場（中山、東京、中京、京都、阪神）_安井_スピード")[1] == "安井_スピード"
    assert not is_known_indicator("安井_スピード順位")


# ---------------------------------------------------------------- まとめて実行・画面
def test_validate_messages():
    assert validate(IngestRequest(sources=[]))
    errs = validate(IngestRequest(sources=["omega", "keibaai", "lap", "nope"], keibaai_start=5, keibaai_end=3))
    text = " ".join(errs)
    assert "ベースCSV" in text and "終了ID" in text and "ラップCSV" in text and "知らない取得元" in text
    assert IngestRequest(sources=["omega"], intervals={"omega": 0.1}).interval_for("omega") == 1.0
    assert IngestRequest(sources=["omega"]).interval_for("omega") == 3.0


def test_run_ingest_continues_after_one_source_fails(tmp_path):
    base = write_base(tmp_path / "base.csv")
    pages = {omega.race_url("202511010501"): omega_html([(1, 1, "a", "90")]),
             kayochin.page_url("251101tokyo"): RuntimeError("down")}
    session = FakeSession(pages)
    logs = []
    req = IngestRequest(sources=["kayochin", "omega", "lap"], base_paths=[base], lap_paths=[tmp_path / "nope.csv"])
    res = run_ingest(req, tmp_path / "out", logs.append, session=session, sleep=lambda _: None)
    assert isinstance(res["kayochin"], common.Outputs)                    # 取れなくても出力は作る（空欄）
    assert isinstance(res["omega"], common.Outputs) and res["omega"].matched == 1
    assert isinstance(res["lap"], str) and res["lap"].startswith("ERROR")  # ラップCSVが無い → この取得元だけ失敗
    assert (tmp_path / "out" / "omega" / "20251101_omega.csv").exists()


def test_ingest_web_flow(tmp_path, monkeypatch):
    monkeypatch.setenv("SHISU_BASE_DIR", str(tmp_path))
    import app as am
    from shisu.ingest import web
    pages = {omega.race_url("202511010501"): omega_html([(1, 1, "a", "90"), (2, 2, "b", "80")])}
    monkeypatch.setattr(web, "SESSION_FACTORY", lambda: FakeSession(pages))
    monkeypatch.setattr(web, "SLEEP", lambda _: None)
    monkeypatch.setattr(web, "JOBS", {})
    c = am.app.test_client()
    page = c.get("/ingest").get_data(as_text=True)
    assert "Ω指数" in page and "keibaAI 開始ID" in page
    # 入力エラー（ベースCSVなし）
    r = c.post("/ingest/run", data={"src": ["omega"]})
    assert r.status_code == 400 and "ベースCSV" in r.get_data(as_text=True)
    # ingest_in/lap/ に置いたファイルを選ぶ + ベースCSVと安井Excelをアップロード
    lap_dir = tmp_path / "ingest_in" / "lap"
    lap_dir.mkdir(parents=True)
    (lap_dir / "lap.csv").write_bytes(lap_rows().to_csv(index=False).encode("cp932"))
    xlsx = make_yasui_xlsx(tmp_path / "tmp" / "ステータス新バージョン2025_11月.xlsx",
                           {"1101": [yrow("東京", 1, 1, 1, 34, "アア", "48⑥", "1①", "1①", "1①", "1①", 4, 0)]})
    data = {"src": ["omega", "lap", "yasui"], "lap_pick": ["lap.csv"], "interval_omega": "0",
            "base_files": [(io.BytesIO(base_frame().to_csv(index=False).encode("cp932")), "../ベース.csv")],
            "yasui_files": [(io.BytesIO(xlsx.read_bytes()), "ステータス新バージョン2025_11月.xlsx")]}
    r = c.post("/ingest/run", data=data, content_type="multipart/form-data")
    assert r.status_code == 302
    run_id = r.headers["Location"].rstrip("/").split("/")[-1]
    job = web.JOBS[run_id]
    job.thread.join(timeout=30)
    assert job.status == "done", list(job.lines)
    up = tmp_path / "ingest_in" / "uploads" / run_id
    assert (up / "base" / "ベース.csv").exists() and (up / "yasui" / "ステータス新バージョン2025_11月.xlsx").exists()
    page = c.get(f"/ingest/job/{run_id}").get_data(as_text=True)
    assert "完了" in page and "omega/20251101_omega.csv" in page and "lap/2F/20261012_2F.csv" in page
    assert "yasui/yasui_speed/20251101_yasui_speed.csv" in page
    r = c.get(f"/ingest/files/{run_id}/omega/20251101_omega.csv")
    assert r.status_code == 200 and r.data.decode("cp932").startswith("レースID(新),ワーク1")
    z = zipfile.ZipFile(io.BytesIO(c.get(f"/ingest/zip/{run_id}").data))
    assert f"{run_id}/omega/20251101_omega.csv" in z.namelist()
    assert "Ω指数" in c.get(f"/ingest/job/{run_id}/log.txt").get_data(as_text=True)
    # 不正なパス・ID
    assert c.get(f"/ingest/files/{run_id}/../../etc/passwd").status_code == 404
    assert c.get("/ingest/job/..%2F..").status_code == 404
    assert c.get("/ingest/job/20990101_000000").status_code == 404
    # 一覧に出る
    assert run_id in c.get("/ingest").get_data(as_text=True)
    assert "一隊" not in c.get("/ingest").get_data(as_text=True)
    # 安井 Excel だけ（ベースCSVはどこにも無い日）→ 指数別CSVと案内が画面に出る
    xlsx2 = make_yasui_xlsx(tmp_path / "tmp" / "ステータス新バージョン2025_12月.xlsx",
                            {"1206": [yrow("中山", 1, 1, 1, 34, "アア", "48⑥", "1①", "1①", "1①", "1①", 4, 0)]})
    r = c.post("/ingest/run", data={"src": ["yasui"], "yasui_files": [(io.BytesIO(xlsx2.read_bytes()),
                                                                       "ステータス新バージョン2025_12月.xlsx")]},
               content_type="multipart/form-data")
    run2 = r.headers["Location"].rstrip("/").split("/")[-1]
    web.JOBS[run2].thread.join(timeout=30)
    page = c.get(f"/ingest/job/{run2}").get_data(as_text=True)
    assert "yasui/yasui_speed/20251206_yasui_speed.csv" in page
    assert '<div class="warn" style="margin-top:6px">安井サロン Excel: ベースCSVに存在しない開催日 1日（12/06(土) 1頭）' in page
    # TARGET 取込用CSVは ext_indices/ にも置く（既定）。レースID(新) の無い形（ベースCSVの無い日）は置かない
    ext = tmp_path / "ext_indices"
    assert (ext / "OMEGA" / "20251101_omega.csv").exists()
    assert (ext / "yasui" / "yasui_speed" / "20251101_yasui_speed.csv").exists()
    assert not (ext / "yasui" / "yasui_speed" / "20251206_yasui_speed.csv").exists()
    assert not list(ext.rglob("*_merged.csv")) and not (ext / "lap").exists()
    # チェックを外すと置かない
    shutil.rmtree(ext)
    r = c.post("/ingest/run", data={"src": ["yasui"], "to_ext_shown": "1", "yasui_files": [
        (io.BytesIO(xlsx.read_bytes()), "ステータス新バージョン2025_11月.xlsx")],
        "base_files": [(io.BytesIO(base_frame().to_csv(index=False).encode("cp932")), "b.csv")]},
        content_type="multipart/form-data")
    run3 = r.headers["Location"].rstrip("/").split("/")[-1]
    web.JOBS[run3].thread.join(timeout=30)
    assert web.JOBS[run3].status == "done" and not ext.exists()
    assert 'name="to_ext" value="1" checked' in c.get("/ingest").get_data(as_text=True)      # 画面の既定は ON


def test_ingest_web_cancel(tmp_path, monkeypatch):
    monkeypatch.setenv("SHISU_BASE_DIR", str(tmp_path))
    import app as am
    from shisu.ingest import web
    gate = threading.Event()

    class SlowSession(FakeSession):
        def get(self, url, headers=None, timeout=None):
            gate.wait(5)
            return super().get(url, headers, timeout)

    monkeypatch.setattr(web, "SESSION_FACTORY", lambda: SlowSession({}))
    monkeypatch.setattr(web, "SLEEP", lambda _: None)
    monkeypatch.setattr(web, "JOBS", {})
    c = am.app.test_client()
    data = lambda: {"src": ["omega"],
                    "base_files": [(io.BytesIO(base_frame().to_csv(index=False).encode("cp932")), "b.csv")]}
    r = c.post("/ingest/run", data=data(), content_type="multipart/form-data")
    run_id = r.headers["Location"].rstrip("/").split("/")[-1]
    assert c.post("/ingest/run", data=data(), content_type="multipart/form-data").status_code == 409   # 同時に1件
    assert "中止" in c.get(f"/ingest/job/{run_id}").get_data(as_text=True)
    c.post(f"/ingest/job/{run_id}/cancel")
    gate.set()
    job = web.JOBS[run_id]
    job.thread.join(timeout=30)
    assert job.status == "cancelled"


def _post(c, data, **kw):
    return c.post("/ingest/run", data=data, content_type="multipart/form-data", **kw)


def _base_upload(name="b.csv"):
    return [(io.BytesIO(base_frame().to_csv(index=False).encode("cp932")), name)]


@pytest.fixture
def web_app(tmp_path, monkeypatch):
    monkeypatch.setenv("SHISU_BASE_DIR", str(tmp_path))
    import app as am
    from shisu.ingest import web
    monkeypatch.setattr(web, "SESSION_FACTORY", lambda: FakeSession({}))
    monkeypatch.setattr(web, "SLEEP", lambda _: None)
    monkeypatch.setattr(web, "JOBS", {})
    monkeypatch.setattr(web, "_RESERVED", set())
    return am.app.test_client(), web


def test_ingest_web_rejects_cross_site_posts(web_app):
    c, web = web_app
    data = lambda: {"src": ["omega"], "base_files": _base_upload()}
    assert _post(c, data(), headers={"Origin": "http://evil.example"}).status_code == 403
    assert _post(c, data(), headers={"Sec-Fetch-Site": "cross-site"}).status_code == 403
    assert _post(c, data(), headers={"Origin": "null"}).status_code == 403
    assert not web.JOBS
    r = _post(c, data(), headers={"Origin": "http://localhost", "Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 302


def test_ingest_web_validation_error_removes_uploads(web_app, tmp_path):
    c, web = web_app
    r = _post(c, {"src": ["lap"], "base_files": _base_upload()})        # ラップCSV が無い → 400
    assert r.status_code == 400
    up = tmp_path / "ingest_in" / "uploads"
    assert not up.exists() or not any(up.iterdir())
    out = tmp_path / "ingest_out"
    assert not out.exists() or not any(out.iterdir())
    assert not web._RESERVED and _post(c, {"src": ["omega"], "base_files": _base_upload()}).status_code == 302


def test_ingest_web_same_name_uploads_are_kept_apart(web_app, tmp_path):
    c, web = web_app
    a = lap_rows().iloc[:1].to_csv(index=False).encode("cp932")
    b = lap_rows().iloc[6:7].to_csv(index=False).encode("cp932")
    r = _post(c, {"src": ["lap"], "lap_files": [(io.BytesIO(a), "dayA/lap.csv"), (io.BytesIO(b), "dayB/lap.csv")]})
    run_id = r.headers["Location"].rstrip("/").split("/")[-1]
    web.JOBS[run_id].thread.join(timeout=30)
    up = tmp_path / "ingest_in" / "uploads" / run_id / "lap"
    assert sorted(p.name for p in up.iterdir()) == ["lap.csv", "lap_2.csv"]
    out = tmp_path / "ingest_out" / run_id / "lap" / "2F"
    assert sorted(p.name for p in out.iterdir()) == ["20261012_2F.csv", "20261013_2F.csv"]
    assert len(out_csv(out / "20261012_2F.csv")) == 1


def test_ingest_web_double_submit_runs_one_job(web_app, monkeypatch):
    """受付の確認と予約が同じロックの中なので、同時に2回押しても2件目は 409（ID も重ならない）。"""
    c, web = web_app
    import datetime as _dt
    fixed = _dt.datetime(2026, 11, 5, 3, 49, 7)

    class FixedDT(_dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed
    monkeypatch.setattr(web._dt, "datetime", FixedDT)
    gate = threading.Event()
    real_accept_save = web.unique_path

    def slow_unique_path(dest, taken):
        gate.wait(5)                                    # 1件目がアップロードを保存している間に2件目を送る
        return real_accept_save(dest, taken)
    monkeypatch.setattr(web, "unique_path", slow_unique_path)
    results = []

    def submit():
        cl = web_app[0].application.test_client()
        results.append(_post(cl, {"src": ["omega"], "base_files": _base_upload()}).status_code)
    t1 = threading.Thread(target=submit)
    t1.start()
    for _ in range(100):
        if web._RESERVED:
            break
        threading.Event().wait(0.01)
    assert web._RESERVED
    results.append(_post(c, {"src": ["omega"], "base_files": _base_upload()}).status_code)
    gate.set()
    t1.join(10)
    assert sorted(results) == [302, 409]
    assert len(web.JOBS) == 1


def test_job_finishes_even_if_log_file_fails(tmp_path, monkeypatch):
    from shisu.ingest import web
    monkeypatch.setattr(web, "SESSION_FACTORY", lambda: FakeSession({}))
    monkeypatch.setattr(web, "SLEEP", lambda _: None)
    req = IngestRequest(sources=["omega"], base_paths=[write_base(tmp_path / "b.csv")])
    job = web.Job("20261105_000000", tmp_path / "out", req)
    import shutil
    shutil.rmtree(tmp_path / "out")                       # 実行中に出力フォルダが消えた
    (tmp_path / "out").write_text("not a dir")            # しかも同じ名前のファイルがある → ログも出力も書けない
    job.run()
    assert job.status == "error" and job.finished is not None
    assert any("ログファイルに書けません" in line for line in job.lines)


# ---------------------------------------------------------------- 0=欠損（安井）・過去側と出馬表側の一致
def test_zero_missing_parity_between_target_history_and_entries(tmp_path):
    """過去側: TARGET に値だけを取り込み、取り込んでいない馬は TARGET が 0 で出す（同梱サンプルの ZI と同じ）。
    TARGET の 指数順位 は 0 の馬も数えている。出馬表側: ext_indices から結び付ける（値の無い馬は 0）。
    ランク・5ステータスは 0=欠損 なので、両側の順位・偏差値・帯が一致する。"""
    from shisu.hensachi import compute_indicator
    from shisu.indicators import spec_for
    from shisu import yasui_extractor as y
    vals = ["48⑥", "-17⑫", "⑯", "57⑧", "50⑥", "-40⑨", "70①", "62②", "-99⑩", "5③"]
    rows = [yrow("東京", 1, (u + 1) // 2, u, 30 + u, f"ウマ{u}", vals[u - 1], "1①", "1①", "1①", "1①", 4, u % 3)
            for u in range(1, 11)]
    xlsx = make_yasui_xlsx(tmp_path / "ステータス新バージョン2025_11月.xlsx", {"1101": rows})
    base = pd.DataFrame([{"レースID(新)": f"2025110105040101{u:02d}", "日付S": "20251101", "枠番": str((u + 1) // 2),
                          "馬番": str(u), "ワーク1": ""} for u in range(1, 12)])        # 11番は Excel に無い
    b = common.read_base([write_base(tmp_path / "base.csv", base)], lambda m: None)
    res = y.run([xlsx], b, tmp_path / "o", lambda m: None)
    target = read_csv_any(tmp_path / "o" / "yasui_speed" / "20251101_yasui_speed.csv")
    # 出馬表側: /ingest が ext_indices/yasui/ に置いた TARGET 取込用CSVを calc_entry_hensachi が結び付ける（無い馬は 0）
    import calc_entry_hensachi as calc
    from shisu.ingest import copy_to_ext
    copy_to_ext(res.files, tmp_path / "o", tmp_path / "ext" / "yasui")
    main = base.drop(columns=["ワーク1"])
    lookups = calc.load_ext(tmp_path / "ext", set(), log=lambda m: None)
    ent, masks, _added = calc.attach_ext(main, {"安井_スピード": lookups["安井_スピード"]}, log=lambda m: None)
    hist_vals = target["ワーク1"].where(target["ワーク1"] != "", "0")            # TARGET の出力（無い馬は 0）
    hv = pd.to_numeric(hist_vals)
    target_rank = hv.rank(ascending=False, method="min").astype(int).astype(str)   # TARGET の順位は 0 も数える
    key = pd.Series("r", index=target.index)
    spec = spec_for("安井_スピード")
    assert spec.zero_missing and not spec_for("安井_やる気").zero_missing
    hist = compute_indicator(hist_vals, key, spec, None, target_rank)
    day = compute_indicator(ent["安井_スピード"], key, spec, None, None, masks["安井_スピード"])
    for c in ("順位", "偏差値", "偏差値帯", "順位帯_s1", "順位帯_s2", "race_excluded"):
        assert hist[c].astype(str).tolist() == day[c].astype(str).tolist(), c
    assert day["race_excluded"].all()                      # 欠損2頭（丸数字だけの3番・Excel に無い11番）→ 使わない
    one = ent["安井_スピード"].copy()
    one.iloc[2] = "33"                                       # 欠損を1頭にすると使える。0 の馬だけ順位なし
    d1 = compute_indicator(one, key, spec, None, None)
    assert not d1["race_excluded"].any() and pd.isna(d1["順位"].iloc[10]) and d1["順位"].iloc[6] == 1


def test_read_base_case_only_name_collision_and_encodings(tmp_path):
    a = write_base(tmp_path / "a" / "base.csv", base_frame().iloc[:2])
    b = write_base(tmp_path / "b" / "base.CSV", base_frame().iloc[2:5])
    u = tmp_path / "c" / "utf8.csv"
    u.parent.mkdir()
    u.write_bytes(base_frame().iloc[6:8].to_csv(index=False).encode("utf-8"))          # BOM なし UTF-8
    e = tmp_path / "c" / "empty.csv"
    e.write_bytes(b"")
    logs = []
    base = common.read_base([a, b, u, e], logs.append)
    assert len(base) == 7 and set(base["_source_file"]) == {"base.csv", "base_2.CSV", "utf8.csv"}
    assert any("空のファイル" in m for m in logs) and any("UTF-8" in m for m in logs)
    common.write_outputs(base, pd.Series("", index=base.index), tmp_path / "o", "x", lambda m: None)
    assert len(out_csv(tmp_path / "o" / "base_merged.csv")) == 2 and len(out_csv(tmp_path / "o" / "base_2_merged.csv")) == 3


def test_ingest_web_error_page_keeps_button_enabled(web_app, tmp_path):
    c, web = web_app
    r = _post(c, {"src": ["omega"], "interval_omega": "abc"})
    page = r.get_data(as_text=True)
    assert r.status_code == 400 and "アクセス間隔が数ではありません" in page
    assert '<button type="submit" >実行</button>' in page                  # 押せる
    assert "これまでの実行" not in page                                     # 受け付けなかった実行は出さない
    out = tmp_path / "ingest_out"
    assert not out.exists() or not any(out.iterdir())


def test_ingest_web_past_run_status_from_log(web_app, tmp_path):
    c, web = web_app
    root = tmp_path / "ingest_out"
    (root / "20261101_000000").mkdir(parents=True)
    (root / "20261101_000000" / "ingest.log").write_text("00:00:00 [INFO] 終了: 完了\n", encoding="utf-8")
    (root / "20261102_000000").mkdir()
    (root / "20261102_000000" / "ingest.log").write_text("00:00:00 [INFO] ===== 1/1 x =====\n", encoding="utf-8")
    page = c.get("/ingest").get_data(as_text=True)
    assert "<td>完了</td>" in page and "中断（終了の記録なし" in page
    assert "中断（終了の記録なし" in c.get("/ingest/job/20261102_000000").get_data(as_text=True)


def test_ingest_web_rejects_unknown_host(web_app, monkeypatch):
    c, web = web_app
    assert c.get("/ingest", headers={"Host": "evil.example:8000"}).status_code == 403
    r = _post(c, {"src": ["omega"], "base_files": _base_upload()},
              headers={"Host": "evil.example:8000", "Origin": "http://evil.example:8000", "Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 403 and not web.JOBS                            # DNS リバインディング
    for host in ("localhost:8000", "127.0.0.1:8000", "192.168.1.20:8000", "[::1]:8000", "app.localhost"):
        assert c.get("/ingest", headers={"Host": host}).status_code == 200, host
    monkeypatch.setenv("SHISU_ALLOWED_HOSTS", "mymac.local, other")
    assert c.get("/ingest", headers={"Host": "mymac.local:8000"}).status_code == 200


def test_ingest_web_non_utf8_input_name(web_app, tmp_path):
    import os
    c, web = web_app
    d = tmp_path / "ingest_in" / "base"
    d.mkdir(parents=True)
    try:
        with open(os.path.join(os.fsencode(str(d)), "ベース.csv".encode("cp932")), "wb") as f:
            f.write(base_frame().to_csv(index=False).encode("cp932"))
    except OSError:
        pytest.skip("このファイルシステムは UTF-8 以外のファイル名を作れない")
    (d / "ok.csv").write_bytes(base_frame().to_csv(index=False).encode("cp932"))
    r = c.get("/ingest")
    page = r.get_data(as_text=True)
    assert r.status_code == 200 and "UTF-8 で読めないので選べません" in page and 'value="ok.csv"' in page


# ---------------------------------------------------------------- 安井: ベースCSVの自動の探し方（追加の確認）
def test_yasui_skips_unreadable_candidates(tmp_path):
    """ingest_in/base/・entries_in/ に読めない CSV（列数のそろわない手書きのメモ・名前だけ .csv の Excel）があっても
    安井の取り出しは止まらない。そのファイルは警告して候補から外す。"""
    from shisu import yasui_extractor as y
    xlsx = make_yasui_xlsx(tmp_path / "ステータス新バージョン2025_11月.xlsx", {
        "1101": [yrow("東京", 1, 1, 1, 34, "アア", "48⑥", "1①", "1①", "1①", "1①", 4, 0)],
        "1102": [yrow("中山", 11, 1, 1, 40, "エエ", "60①", "1⑨", "60⑦", "54③", "50③", 5, 1)]})
    entries = tmp_path / "entries_in"
    entries.mkdir()
    (entries / "a_memo.csv").write_text("日付,メモ\n20251101,外差し\n20251102,内有利, 逃げ残り\n", encoding="cp932")
    (entries / "b_book.csv").write_bytes(xlsx.read_bytes())              # 名前だけ .csv の Excel
    write_base(entries / "c_shisu.csv", base_frame().iloc[6:8])         # 11/02 中山
    given = common.read_base([write_base(tmp_path / "base.csv", base_frame().iloc[:3])], lambda m: None)
    logs = []
    res = y.run([xlsx], given, tmp_path / "o", logs.append, search_dirs=[entries])
    assert res.matched == 2 and not res.notes
    assert any("a_memo.csv を読めない" in m for m in logs) and any("b_book.csv を読めない" in m for m in logs)
    assert out_csv(tmp_path / "o" / "yasui_speed" / "20251102_yasui_speed.csv")["ワーク1"].tolist() == ["60", ""]
    # 指定したベースCSVが読めないときも、その1本を飛ばすだけ
    bad = tmp_path / "bad.csv"
    bad.write_text("レースID(新),日付S\n202511010504010101,20251101\n1,2,3\n", encoding="cp932")
    logs = []
    assert common.read_base([bad], logs.append).empty and any("CSV として読めません" in m for m in logs)


def test_yasui_base_lookup_is_per_date_and_venue(tmp_path):
    """指定したベースCSVに、ある開催日の一部の場所しか無いときは、残りの場所を探す。
    どこにも無い場所の馬は {日付}_yasui_{key}_noid.csv（レースIDなし）に出して案内する。
    自動で補ったファイルのマージ完全版はベースCSVの列だけ、指定したベースのマージ完全版は元の列のまま。"""
    from shisu import yasui_extractor as y
    xlsx = make_yasui_xlsx(tmp_path / "ステータス新バージョン2025_11月.xlsx", {
        "1101": [yrow("東京", 1, 1, 1, 34, "アア", "48⑥", "1①", "1①", "1①", "1①", 4, 0),
                 yrow("京都", 1, 1, 1, 35, "キキ", "50①", "1①", "1①", "1①", "1①", 4, 0),
                 yrow("福島", 1, 1, 1, 36, "フフ", "52①", "1①", "1①", "1①", "1①", 4, 0)]})
    given_df = base_frame().iloc[:3].assign(メモ="x")                    # 11/01 東京だけ（列 メモ は元の列）
    given = common.read_base([write_base(tmp_path / "base.csv", given_df)], lambda m: None)
    entries = tmp_path / "entries_in"
    kyoto = pd.DataFrame([{"レースID(新)": "202511010803010101", "日付S": "20251101", "枠番": "1", "馬番": "1",
                           "ワーク1": "", "馬名S": "キキ", "GoldAirplane": "88", "騎手": "武豊"}])
    write_base(entries / "shisu_20251101_1.csv", kyoto)
    logs = []
    res = y.run([xlsx], given, tmp_path / "o", logs.append, search_dirs=[entries])
    assert res.matched == 2
    d = out_csv(tmp_path / "o" / "yasui_speed" / "20251101_yasui_speed.csv").set_index("レースID(新)")["ワーク1"]
    assert d["202511010504010101"] == "48" and d["202511010803010101"] == "50"
    noid = out_csv(tmp_path / "o" / "yasui_speed" / "20251101_yasui_speed_noid.csv")
    assert noid[["場所", "R", "馬番", "ワーク1"]].values.tolist() == [["福島", "1", "1", "52"]]
    assert len(res.notes) == 1 and "福島" in res.notes[0] and "noid" in res.notes[0]
    m1 = out_csv(tmp_path / "o" / "yasui_speed" / "base_speed_merged.csv")
    assert list(m1.columns) == ["レースID(新)", "日付S", "枠番", "馬番", "ワーク1", "メモ"]          # 元の列のまま
    m2 = out_csv(tmp_path / "o" / "yasui_speed" / "shisu_20251101_1_speed_merged.csv")
    assert sorted(m2.columns) == sorted(["レースID(新)", "日付S", "枠番", "馬番", "馬名S", "ワーク1"])  # ベースCSVの列だけ
    assert m2["ワーク1"].tolist() == ["50"]


def test_run_ingest_yasui_uses_entries_in(tmp_path, monkeypatch):
    """画面で安井 Excel だけを選び、ベースCSVが ingest_in/base/ にも無いとき、entries_in/ の TARGET 出馬表CSVを使う。"""
    monkeypatch.setenv("SHISU_BASE_DIR", str(tmp_path))
    write_base(tmp_path / "entries_in" / "shisu_20251101_1.csv", base_frame().iloc[:3])
    xlsx = make_yasui_xlsx(tmp_path / "x" / "ステータス新バージョン2025_11月.xlsx",
                           {"1101": [yrow("東京", 1, 1, 2, 34, "イイ", "45⑥", "1①", "1①", "1①", "1①", 4, 0)]})
    logs = []
    res = run_ingest(IngestRequest(sources=["yasui"], yasui_paths=[xlsx]), tmp_path / "out", logs.append)["yasui"]
    assert res.matched == 1 and not res.notes
    assert any("entries_in/shisu_20251101_1.csv" in m for m in logs)
    d = out_csv(tmp_path / "out" / "yasui" / "yasui_speed" / "20251101_yasui_speed.csv")
    assert d["ワーク1"].tolist() == ["", "45", ""]


# ---------------------------------------------------------------- ext_indices への配置
def test_cli_copies_to_ext_by_default(tmp_path, monkeypatch):
    import ingest as cli_mod
    monkeypatch.setenv("SHISU_BASE_DIR", str(tmp_path))
    seen = {}
    monkeypatch.setattr(cli_mod, "run_ingest", lambda req, out, *a, **k: seen.setdefault("req", req) and {})
    base = write_base(tmp_path / "b.csv")
    assert cli_mod.main(["--sources", "omega", "--base", str(base)]) == 0
    assert seen.pop("req").ext_dir == tmp_path / "ext_indices"
    assert cli_mod.main(["--sources", "omega", "--base", str(base), "--no-ext-copy"]) == 0
    assert seen.pop("req").ext_dir is None
    with pytest.raises(SystemExit):                          # 安井の出馬表用CSVは廃止
        cli_mod.main(["--sources", "yasui", "--yasui-to-entries"])


def test_copy_to_ext_layout_is_found_by_ext_indices(tmp_path):
    """吉馬（kichiuma/kichiuma_{key}/）・かよちん・keibaAI の TARGET 取込用CSVを置いた形を、ext_indices が指数として見分ける。"""
    from shisu import ext_indices
    from shisu.ingest import EXT_FOLDERS, copy_to_ext
    src = tmp_path / "run"
    files = []
    for rel in ("kichiuma/kichiuma_sp_ability/20251101_kichiuma_sp_ability.csv",
                "kichiuma/kichiuma_sueashi/20251101_kichiuma_sueashi.csv",
                "kichiuma/kichiuma_sueashi/base_sueashi_merged.csv",
                "kayochin/20251101_kayochin.csv", "keibaAI/20251101_keibaAI.csv"):
        p = src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes("レースID(新),ワーク1\r\n202511010504010101,55\r\n".encode("cp932"))
        files.append(p)
    ext = tmp_path / "ext"
    for name in ("kichiuma", "kayochin", "keibaai"):
        folder = {"keibaai": "keibaAI"}.get(name, name)
        copy_to_ext([f for f in files if f.relative_to(src).parts[0] == folder], src / folder, ext / EXT_FOLDERS[name])
    sources, _ = ext_indices.discover(ext, log=lambda m: None)
    assert {"吉馬_SP能力値", "吉馬_末脚力", "かよちん指数", "keibaAI指数"} <= set(sources)
    assert not list(ext.rglob("*_merged.csv"))


def test_copy_to_ext_merges_by_horse_instead_of_overwriting(tmp_path):
    """取り直しで値の取れなかった馬（空欄）は、ext_indices にある前の値を残す。値が1頭も無いファイルは新しく置かない。
    レースID(新), ワーク1 の形でないファイルは上書きしない。"""
    from shisu.ingest import copy_to_ext
    src, ext = tmp_path / "out" / "omega", tmp_path / "ext" / "OMEGA"
    rid = [f"2025110105040101{u:02d}" for u in range(1, 5)]

    def put(path, vals):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(("レースID(新),ワーク1\r\n" + "".join(f"{r},{v}\r\n" for r, v in zip(rid, vals))).encode("cp932"))
    put(src / "20251101_omega.csv", ["50", "60", "70", "80"])
    assert copy_to_ext([src / "20251101_omega.csv"], src, ext) == [ext / "20251101_omega.csv"]
    put(src / "20251101_omega.csv", ["55", "", "", ""])                     # 2回目は1頭だけ取れた
    logs = []
    copy_to_ext([src / "20251101_omega.csv"], src, ext, logs.append)
    d = out_csv(ext / "20251101_omega.csv").set_index("レースID(新)")["ワーク1"]
    assert d.tolist() == ["55", "60", "70", "80"] and any("前の値を残しました" in m for m in logs)
    put(src / "20251102_omega.csv", ["", "", "", ""])                       # サイトが落ちていた日
    assert copy_to_ext([src / "20251102_omega.csv"], src, ext) == [] and not (ext / "20251102_omega.csv").exists()
    (ext / "20251103_omega.csv").write_bytes("0520380101,54\r\n".encode("cp932"))   # 手で置いた別の形
    put(src / "20251103_omega.csv", ["1", "2", "3", "4"])
    assert copy_to_ext([src / "20251103_omega.csv"], src, ext, logs.append) == []
    assert (ext / "20251103_omega.csv").read_bytes() == "0520380101,54\r\n".encode("cp932")


def test_ext_copy_failure_does_not_fail_the_source(tmp_path, monkeypatch):
    """ext_indices に置けなくても（フォルダの場所にファイルがある等）、取得は成功のまま・警告だけ出す。"""
    import shisu.ingest as ing
    monkeypatch.setenv("SHISU_BASE_DIR", str(tmp_path))
    base = write_base(tmp_path / "b.csv")
    ext = tmp_path / "ext"
    ext.mkdir()
    (ext / "OMEGA").write_text("not a folder")

    def fake_run(base_df, fetcher, out_dir, log):
        from shisu.ingest.common import write_outputs
        return write_outputs(base_df, pd.Series("50", index=base_df.index), out_dir, "omega", log)
    monkeypatch.setattr("shisu.ingest.omega.run", fake_run)
    logs = []
    req = ing.IngestRequest(["omega"], base_paths=[base], ext_dir=ext)
    res = ing.run_ingest(req, tmp_path / "o", log=logs.append)
    assert not isinstance(res["omega"], str) and any("ext_indices に置けませんでした" in m for m in logs)


def test_copy_to_ext_reads_existing_files_like_ext_indices(tmp_path, monkeypatch):
    """ext_indices にある同じ名前のファイルが BOM の無い UTF-8・見出しなし・同じ馬の2行（後が空欄）でも、
    ext_indices と同じ読み方で読んで足し合わせる。1本置けなくても残りは置く。"""
    from shisu.ingest import copy_to_ext
    src, ext = tmp_path / "out" / "omega", tmp_path / "ext" / "OMEGA"
    rid = [f"2025110105040101{u:02d}" for u in range(1, 4)]
    src.mkdir(parents=True)
    ext.mkdir(parents=True)
    for day in ("20251101", "20251102", "20251103"):
        (src / f"{day}_omega.csv").write_bytes(
            ("レースID(新),ワーク1\r\n" + f"{rid[0]},55\r\n{rid[1]},\r\n{rid[2]},\r\n").encode("cp932"))
    (ext / "20251101_omega.csv").write_bytes(f"レースID(新),ワーク1\n{rid[0]},50\n{rid[1]},60\n".encode("utf-8"))
    (ext / "20251102_omega.csv").write_bytes(f"{rid[0]},50\n{rid[1]},60\n{rid[1]},\n".encode("cp932"))
    import shisu.ingest as ing
    real_write = ing.write_csv

    def flaky(df, path):                                                  # 2本目だけ書けない（容量不足など）
        if "20251102" in Path(path).name:
            raise OSError("No space left on device")
        real_write(df, path)
    monkeypatch.setattr(ing, "write_csv", flaky)
    files = [src / f"{d}_omega.csv" for d in ("20251102", "20251101", "20251103")]
    logs = []
    placed = copy_to_ext(files, src, ext, logs.append)
    assert placed == [ext / "20251101_omega.csv", ext / "20251103_omega.csv"]
    assert any("20251102_omega.csv を ext_indices に置けませんでした" in m for m in logs)
    monkeypatch.setattr(ing, "write_csv", real_write)
    assert copy_to_ext([src / "20251102_omega.csv"], src, ext) == [ext / "20251102_omega.csv"]
    for day in ("20251101", "20251102"):
        d = out_csv(ext / f"{day}_omega.csv").set_index("レースID(新)")["ワーク1"]
        assert d.to_dict() == {rid[0]: "55", rid[1]: "60", rid[2]: ""}, day


# ---------------------------------------------------------------- 取得元の並列実行（2026-11-12）
def _three_site_pages():
    return {omega.race_url("202511010501"): omega_html([(1, 1, "a", "90"), (2, 2, "b", "80")]),
            omega.race_url("202511010502"): omega_html([(3, 3, "c", "70")]),
            kichiuma.race_url("202511010504010101"): kichiuma_html([(1, "a", ("1", "2", "3", "4", "5", "6"))]),
            kayochin.page_url("251101tokyo"): kayochin_html({1: [(1, "52"), (2, "48"), (3, "47")]})}


def _site(url: str) -> str:
    return url.split("/")[2]


def _tree(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*.csv"))}


def test_sources_run_in_parallel_and_match_sequential(tmp_path):
    """①〜③を選ぶと同時に動く（3つのサイトへの最初のアクセスが、ほかの取得元の終わりを待たずに出る）。
    結果のファイルは1つずつ実行したときと同じ。ログの各行にどの取得元かが付く。"""
    base = write_base(tmp_path / "base.csv")
    sites = {"www.keibalab.jp", "kichiuma.net", "kayochinkeiba.com"}
    barrier = threading.Barrier(len(sites))
    first: set[str] = set()
    lock = threading.Lock()

    class GateSession(FakeSession):
        def get(self, url, headers=None, timeout=None):
            site = _site(url)
            with lock:
                wait = site not in first
                first.add(site)
            if wait:                              # 3つのサイトの最初のアクセスがそろうまで待つ（直列なら時間切れで例外）
                barrier.wait(timeout=10)
            return super().get(url, headers, timeout)

    session = GateSession(_three_site_pages())
    logs: list[str] = []
    started, done = [], []
    req = IngestRequest(sources=["omega", "kichiuma", "kayochin"], base_paths=[base])
    res = run_ingest(req, tmp_path / "par", logs.append, session=session, sleep=lambda _: None,
                     on_source=lambda n, k, t: started.append((n, k, t)), on_done=lambda n, d, t: done.append((n, d, t)))
    assert {_site(u) for u in session.calls} == sites and first == sites and not barrier.broken
    assert list(res) == ["omega", "kichiuma", "kayochin"] and all(isinstance(v, common.Outputs) for v in res.values())
    assert res["omega"].matched == 3 and res["kayochin"].matched == 3
    assert sorted(k for _n, k, _t in started) == [1, 2, 3] and sorted(d for _n, d, _t in done) == [1, 2, 3]
    assert {n for n, _k, _t in started} == {n for n, _d, _t in done} == set(req.sources)
    # 1つずつの実行と同じ出力
    seq = run_ingest(IngestRequest(sources=req.sources, base_paths=[base], parallel=False), tmp_path / "seq",
                     lambda m: None, session=FakeSession(_three_site_pages()), sleep=lambda _: None)
    assert _tree(tmp_path / "par") == _tree(tmp_path / "seq") and _tree(tmp_path / "par")
    assert {k: (v.matched, v.total) for k, v in res.items()} == {k: (v.matched, v.total) for k, v in seq.items()}
    # ログ: 同時に実行する案内・全体の時間・各行にどの取得元か（ベースCSVの読み込みの行は取得元より前）
    assert any("同時に実行" in m for m in logs) and any(m.startswith("[INFO] 全体 ") for m in logs)
    names = ("Ω指数", "吉馬6指数", "かよちん指数")
    body = [m for m in logs if "ベースCSV" not in m and "同時に実行" not in m and "全体 " not in m]
    assert body and all(any(n in m.split("\n", 1)[0] for n in names) for m in body), [m for m in body if not any(n in m for n in names)]
    assert any(m.startswith("[INFO] Ω指数（競馬ラボ）: アクセス間隔 3 秒") for m in logs)
    assert any(m.startswith("[INFO] 吉馬6指数: アクセス間隔 2 秒") for m in logs)
    assert any(m.startswith("[WARN] かよちん指数: HTTP 404") for m in logs)          # Fetcher の行にも名前が付く
    assert sum(m.startswith("[DONE] ") for m in logs) == 3


def test_parallel_keeps_per_site_interval(tmp_path):
    """同時に動かしても、1つのサイトへのアクセスは取得元ごとの間隔（Ω 3秒・吉馬 2秒）をあける。"""
    base = write_base(tmp_path / "base.csv")
    pending: dict[str, float] = {}                 # スレッド → 次のアクセスの前に待つはずだった秒数
    by_site: dict[str, tuple[int, float]] = {}     # サイト → (アクセスの数, アクセスの前に待った秒数の合計)
    lock = threading.Lock()

    class Recorder(FakeSession):
        def get(self, url, headers=None, timeout=None):
            with lock:
                n, sec = by_site.get(_site(url), (0, 0.0))
                by_site[_site(url)] = (n + 1, sec + pending.pop(threading.current_thread().name, 0.0))
            return super().get(url, headers, timeout)

    def sleep(sec):                                # 実際には待たず、そのスレッドの次のアクセスの前の待ちとして足す
        with lock:                                 # （速く終わった取得元のスレッドが次の取得元に使い回されても、サイトごとに数えられる）
            name = threading.current_thread().name
            pending[name] = pending.get(name, 0.0) + sec

    session = Recorder(_three_site_pages())
    req = IngestRequest(sources=["omega", "kichiuma"], base_paths=[base])
    run_ingest(req, tmp_path / "o", lambda m: None, session=session, sleep=sleep)
    assert set(by_site) == {"www.keibalab.jp", "kichiuma.net"}
    n_omega, s_omega = by_site["www.keibalab.jp"]
    n_kichi, s_kichi = by_site["kichiuma.net"]
    assert n_omega == 4 and n_kichi == 4                                          # ベースCSVの4レース
    assert s_omega == pytest.approx(3.0 * (n_omega - 1), abs=0.5)                 # アクセスの間に 3秒ずつ
    assert s_kichi == pytest.approx(2.0 * (n_kichi - 1), abs=0.5)                 # 2秒ずつ


def test_parallel_cancel_and_failure_isolated(tmp_path):
    """同時に動いている取得元の1つが失敗しても、ほかは続く。始める前に中止されていれば、どの取得元も動かない
    （動いている最中の中止は test_cancel_reaches_sources_that_are_already_running）。"""
    base = write_base(tmp_path / "base.csv")
    logs: list[str] = []
    req = IngestRequest(sources=["omega", "kayochin", "lap"], base_paths=[base], lap_paths=[tmp_path / "nope.csv"])
    res = run_ingest(req, tmp_path / "a", logs.append, session=FakeSession(_three_site_pages()), sleep=lambda _: None)
    assert isinstance(res["lap"], str) and res["lap"].startswith("ERROR")
    assert isinstance(res["omega"], common.Outputs) and res["omega"].matched == 3
    assert isinstance(res["kayochin"], common.Outputs) and res["kayochin"].matched == 3
    assert any(m.startswith("[ERROR] ⑥ ラップ6指数") for m in logs)
    stop = threading.Event()
    stop.set()
    res = run_ingest(IngestRequest(sources=["omega", "kichiuma", "kayochin"], base_paths=[base]), tmp_path / "b",
                     lambda m: None, stop=stop, session=FakeSession({}), sleep=lambda _: None)
    assert res == {"omega": "CANCELLED", "kichiuma": "CANCELLED", "kayochin": "CANCELLED"}


def _gate_session(n_sites: int, then):
    """各サイトの最初のアクセスが n_sites 個そろうまで待ち、そろったら then() を1回だけ呼んでから返すセッション。"""
    barrier = threading.Barrier(n_sites)
    first: set[str] = set()
    lock = threading.Lock()
    fired = []

    class Gate(FakeSession):
        def get(self, url, headers=None, timeout=None):
            site = _site(url)
            with lock:
                wait = site not in first
                first.add(site)
            if wait:
                barrier.wait(timeout=10)
                with lock:
                    go = not fired
                    fired.append(1)
                if go:
                    then()
            return super().get(url, headers, timeout)
    return Gate(_three_site_pages())


def test_cancel_reaches_sources_that_are_already_running(tmp_path):
    """3つの取得元がそれぞれ最初のアクセスの中にいるときに中止すると、どの取得元も次のアクセスをしない
    （Fetcher が中止の合図を見ている。まだ2件目のアクセスが残っている Ω・吉馬 は CANCELLED）。"""
    base = write_base(tmp_path / "base.csv")
    stop = threading.Event()
    session = _gate_session(3, stop.set)
    res = run_ingest(IngestRequest(sources=["omega", "kichiuma", "kayochin"], base_paths=[base]), tmp_path / "o",
                     lambda m: None, stop=stop, session=session, sleep=lambda _: None)
    assert len(session.calls) == 3 and {_site(u) for u in session.calls} == {"www.keibalab.jp", "kichiuma.net", "kayochinkeiba.com"}
    assert res["omega"] == "CANCELLED" and res["kichiuma"] == "CANCELLED"
    assert not list((tmp_path / "o").rglob("*omega*.csv"))
    # 中止しなければ Ω は2ページ目も取りに行く（上の「3回だけ」が中止の効き目であること）
    full = FakeSession(_three_site_pages())
    run_ingest(IngestRequest(sources=["omega", "kichiuma", "kayochin"], base_paths=[base]), tmp_path / "f",
               lambda m: None, session=full, sleep=lambda _: None)
    assert len(full.calls) > 3 and omega.race_url("202511010502") in full.calls


def test_keyboard_interrupt_stops_parallel_sources_and_propagates(tmp_path):
    """同時に実行している間の Ctrl-C（KeyboardInterrupt。CLI には中止の合図 stop が無い）は、動いている取得元を止めてから
    そのまま上に伝わる（握りつぶして最後までサイトにアクセスし続けない・「失敗した取得元」として報告しない）。"""
    import signal
    if not hasattr(signal, "pthread_kill"):
        pytest.skip("pthread_kill が無い環境")
    base = write_base(tmp_path / "base.csv")
    interrupted = threading.Event()
    logs: list[str] = []

    def log(m):
        logs.append(m)
        if "中断されました" in m:
            interrupted.set()

    session = _gate_session(3, lambda: signal.pthread_kill(threading.main_thread().ident, signal.SIGINT))
    # アクセスの間隔の待ち（次のアクセスの前）は、メインのスレッドが Ctrl-C を受け取って中止を伝えるまで待つ
    with pytest.raises(KeyboardInterrupt):
        run_ingest(IngestRequest(sources=["omega", "kichiuma", "kayochin"], base_paths=[base]), tmp_path / "o", log,
                   session=session, sleep=lambda _: interrupted.wait(10))
    assert interrupted.is_set() and len(session.calls) == 3
    assert omega.race_url("202511010502") not in session.calls           # Ω の2ページ目は取りに行かない
    assert not list((tmp_path / "o").rglob("*omega*.csv"))
    assert not any("ERROR" in m and "KeyboardInterrupt" in m for m in logs)
    assert any("Ω指数（競馬ラボ）: 中止しました" in m for m in logs)
    # 1つずつの実行でも Ctrl-C はそのまま伝わる
    def boom(url, headers=None, timeout=None):
        raise KeyboardInterrupt
    s2 = FakeSession({})
    s2.get = boom
    with pytest.raises(KeyboardInterrupt):
        run_ingest(IngestRequest(sources=["omega", "kichiuma"], base_paths=[base], parallel=False), tmp_path / "s",
                   lambda m: None, session=s2, sleep=lambda _: None)


def test_failed_source_logs_error_and_traceback_as_one_named_message(tmp_path):
    base = write_base(tmp_path / "base.csv")
    logs: list[str] = []
    run_ingest(IngestRequest(sources=["omega", "kayochin", "lap"], base_paths=[base], lap_paths=[tmp_path / "nope.csv"]),
               tmp_path / "a", logs.append, session=FakeSession(_three_site_pages()), sleep=lambda _: None)
    err = [m for m in logs if "Traceback" in m]
    assert len(err) == 1 and err[0].startswith("[ERROR] ⑥ ラップ6指数") and "FileNotFoundError" in err[0].split("\n", 1)[0]
    assert not any(m.lstrip().startswith("Traceback") for m in logs)      # 名前の無いトレースバックだけの行は出さない


def test_web_job_page_shows_running_sources_while_they_run(tmp_path, monkeypatch):
    """ジョブ画面は、動いている間に「済み k/n ／ 実行中（同時に取得）: …」を出す（run_ingest の on_source・on_done がジョブに
    つながっている）。終わったら 済み n/n・実行中なし。"""
    monkeypatch.setenv("SHISU_BASE_DIR", str(tmp_path))
    import app as am
    from shisu.ingest import web
    gate, both = threading.Event(), threading.Event()
    seen: set[str] = set()
    lock = threading.Lock()

    class SlowSession(FakeSession):
        def get(self, url, headers=None, timeout=None):
            with lock:
                seen.add(_site(url))
                if len(seen) == 2:
                    both.set()
            gate.wait(10)
            return super().get(url, headers, timeout)

    monkeypatch.setattr(web, "SESSION_FACTORY", lambda: SlowSession(_three_site_pages()))
    monkeypatch.setattr(web, "SLEEP", lambda _: None)
    monkeypatch.setattr(web, "JOBS", {})
    c = am.app.test_client()
    data = {"src": ["omega", "kichiuma"],
            "base_files": [(io.BytesIO(base_frame().to_csv(index=False).encode("cp932")), "b.csv")]}
    r = c.post("/ingest/run", data=data, content_type="multipart/form-data")
    run_id = r.headers["Location"].rstrip("/").split("/")[-1]
    job = web.JOBS[run_id]
    try:
        assert both.wait(10)
        page = c.get(f"/ingest/job/{run_id}").get_data(as_text=True)
        assert "済み 0/2" in page and "実行中（同時に取得）" in page and "Ω指数" in page and "吉馬6指数" in page
        assert job.step == (0, 2) and len(job.running) == 2
    finally:
        gate.set()
        job.thread.join(timeout=30)
    assert job.status == "done" and job.step == (2, 2) and job.current == "" and job.running == []
    assert "実行中（同時に取得）" not in c.get(f"/ingest/job/{run_id}").get_data(as_text=True)


def test_job_progress_shows_running_sources_and_done_count(tmp_path, monkeypatch):
    from shisu.ingest import web
    job = web.Job("r", tmp_path / "r", IngestRequest(sources=["omega", "kichiuma"]))
    job.on_source("omega", 1, 2)
    job.on_source("kichiuma", 2, 2)
    assert job.step == (0, 2) and "Ω指数" in job.current and "吉馬6指数" in job.current
    job.on_done("omega", 1, 2)
    assert job.step == (1, 2) and "Ω指数" not in job.current and "吉馬6指数" in job.current
    job.on_done("kichiuma", 2, 2)
    assert job.step == (2, 2) and job.current == ""


def test_cli_sequential_flag(tmp_path, monkeypatch):
    monkeypatch.setenv("SHISU_BASE_DIR", str(tmp_path))
    import ingest as cli_mod
    base = write_base(tmp_path / "b.csv")
    seen = {}
    monkeypatch.setattr(cli_mod, "run_ingest", lambda req, out, *a, **k: seen.setdefault("req", req) and {})
    assert cli_mod.main(["--sources", "omega", "--base", str(base)]) == 0 and seen.pop("req").parallel is True
    assert cli_mod.main(["--sources", "omega", "--base", str(base), "--sequential"]) == 0
    assert seen["req"].parallel is False


# ---------------------------------------------------------------- 過去SP・ST指数の欄（説明・場所別の想定馬場。2026-11-30〜）
def test_ingest_page_explains_the_past_index_inputs_and_logic(web_app):
    """画面だけを見て運用できるように: 必要なファイルと置き場所・算出ロジック・想定馬場の優先順位が書いてある。"""
    c, _web = web_app
    page = c.get("/ingest").get_data(as_text=True)
    for text in ("過去SP・ST指数に必要なファイルと置き場所",
                 "<code>result_indices/</code>", "<code>SP*.csv</code>", "<code>speed*.zip</code>", "<code>st_se*.csv</code>",
                 "<code>st_se*.zip</code>",
                 "<code>raw_csv/</code>", "TARGET ★6タブ", "ここに置くだけ", "<code>csv_files/</code> へ自動で統合",
                 "<code>raw_csv/merged_done/</code> に移ります", "<code>全場_タイムM.csv</code>", "手で動かす必要はありません",
                 "算出ロジック", "600日以内", "取消・除外・障害は除く", "同じ芝ダ・距離差400m以内・同じ馬場状態3区分",
                 "古馬戦は最低3走", "2歳戦・3歳限定戦は最低1走", "直近3走・5走", "8指数",
                 "場所別の上書き → 全体の設定 → 出馬表の 馬場状態 の列", "確定の馬場状態で計算し直します",
                 "このボタンを押さなくても",
                 "地域別の基本CSV（または <code>全場_対戦M.csv</code>）だけがある場所では", "自動では統合せず警告を出します",
                 "<code>csv_files/</code> が空で、前に作った履歴も無ければ、そのまま統合します",
                 "履歴だけが <code>master_csv/</code> に残っている場所でも統合しません",
                 # 検証の指摘: 想定の馬場は段階③にも効く・保存されるのは 過去SP・ST の取得元が成功したときだけ
                 "③ 距離差400m以内（今走の馬場状態が分かれば、同じ馬場状態も）", "段階①・③の「同じ馬場状態」の判定",
                 "取得元「過去SP・ST指数」にチェックして実行し、成功すると全体・場所別とも保存され",
                 "ほかの取得元だけの実行・失敗した実行では保存しません"):
        assert text in page, text
    assert all(mark in page for mark in "①②③④⑤")
    assert "段階①の「同じ馬場状態」" not in page and "\n実行すると全体・場所別とも保存され" not in page


def test_week_places_come_from_entries_in_and_ingest_base(web_app, tmp_path):
    """場所別の上書きの欄の上段に出す「今週の開催場」: entries_in/ と ingest_in/base/ の CSV の、いちばん新しい開催週の場所。"""
    import re
    c, web = web_app
    from shisu import past_perf_indices as PP

    def boxes():
        page = c.get("/ingest").get_data(as_text=True)
        return [(cls.split(), place) for cls, place in re.findall(r'<span class="bp([^"]*)" data-place="([^"]+)">', page)], page
    assert web.week_places() == []
    got, page = boxes()
    assert got == [([], p) for p in PP.JRA_PLACES] and "ほかの場（" not in page and "今週の出馬表CSVがあれば" in page
    # ingest_in/base/ のベースCSV（場所の列なし）: レースID(新) の場所コードから。いちばん新しい開催日（11/8 小倉）の週だけ
    write_base(tmp_path / "ingest_in" / "base" / "b.csv")
    assert web.week_places() == ["小倉"]
    # entries_in/ の出馬表（場所の列あり）: 土・日・月の開催（3日以内）をまとめる。JRA の場でない行・古い週は入れない
    rows = [("202511150501010101", "東京"), ("202511150801010101", "京都"), ("202511170301010101", "福島"),
            ("202511154401010101", "大井"), ("2025111505010102", "東 京"), ("20251115", "阪神"), ("202511130901010101", "阪神")]
    ent = pd.DataFrame([{"レースID(新)": r, "場所": pl, "馬番": "1"} for r, pl in rows])
    f = tmp_path / "entries_in" / "shisu_20251115_1.csv"
    f.parent.mkdir()
    f.write_bytes(ent.to_csv(index=False).encode("cp932"))
    (tmp_path / "entries_in" / "こわれた.csv").write_bytes(b"\x00\xff\x00,\"")          # 読めないファイル・列の無いファイルは見ない
    (tmp_path / "entries_in" / "メモ.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    assert web.week_places() == ["福島", "東京", "京都"]
    got, page = boxes()
    assert got[:3] == [(["bp-week"], "福島"), (["bp-week"], "東京"), (["bp-week"], "京都")]
    assert [p for _c, p in got[3:]] == [p for p in PP.JRA_PLACES if p not in ("福島", "東京", "京都")] and all(c == [] for c, _p in got[3:])
    assert "今週の開催場" in page and "福島・東京・京都" in page and "ほかの場（7場）を開く" in page
    # ファイルを書き換えれば読み直す（同じファイルは読み直さない）
    ent2 = pd.DataFrame([{"レースID(新)": "202511220901010101", "場所": "阪神", "馬番": "1"}])
    f.write_bytes(ent2.to_csv(index=False).encode("cp932"))
    assert web.week_places() == ["阪神"]
    # フォームの値 → 場所別の指定。フォームを経ない POST（印が無い）は None（保存してある値を使う）
    assert web.form_baba_place({}) is None and web.form_baba_place({"baba_turf_東京": "良"}) is None
    form = {"baba_place_shown": "1", "baba_turf_東京": "良", "baba_dirt_東京": "auto", "baba_dirt_京都": " 不 ", "baba_turf_小倉": "",
            "baba_turf_大井": "良"}
    assert web.form_baba_place(form) == {"東京": {"turf": "良"}, "京都": {"dirt": "不"}}
    assert web.form_baba_place({"baba_place_shown": "1"}) == {}


def test_week_places_boundaries_encodings_and_cache(web_app, tmp_path, monkeypatch):
    """今週の開催場の境目（検証の指摘）: ちょうど3日・16桁だけの ID・場所の列が空や JRA の名前でないときは場所コードから。
    取得元が読めるファイル（BOM なし UTF-8・大文字の .CSV）はここでも読む。ファイルが多くても毎回は読み直さない。"""
    c, web = web_app
    monkeypatch.setattr(web, "_PLACES_CACHE", {})
    f = tmp_path / "entries_in" / "e.csv"

    def w(path, rows, cols=("レースID(新)", "場所", "馬番"), encoding="cp932"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pd.DataFrame(rows, columns=list(cols)).to_csv(index=False).encode(encoding))
    w(f, [("202511141001010101", "小倉", "1"), ("202511170301010101", "福島", "1")])      # 金 + 月 = ちょうど3日
    assert web.week_places() == ["福島", "小倉"]
    w(f, [("202511131001010101", "小倉", "1"), ("202511170301010101", "福島", "1")])      # 4日あけば前の週
    assert web.week_places() == ["福島"]
    w(f, [("2025111505010101", "1")], cols=("レースID(新)", "馬番"))                        # 16桁だけ・場所の列なし
    assert web.week_places() == ["東京"]
    w(f, [("202511150801010101", "", "1"), ("202511150901010101", "阪神(外)", "1")])        # 場所が空・JRA の名前でない → コードから
    assert web.week_places() == ["京都", "阪神"]
    f.unlink()
    # BOM なしの UTF-8（Mac の Numbers の書き出し）・大文字の拡張子: 取得元は読めるので、開催場の検出でも読む
    w(tmp_path / "ingest_in" / "base" / "numbers.csv", [("202511220401010101", "新潟", "1")], encoding="utf-8")
    assert web.week_places() == ["新潟"]
    w(tmp_path / "ingest_in" / "base" / "BASE.CSV", [("202511220201010101", "函館", "1")])
    assert web.week_places() == ["函館", "新潟"]
    # ★5タブのベースCSVの見出し（レースID(新),日付S,枠番,馬番,ワーク1）の BOM なし UTF-8 は、cp932 として「読めてしまう」
    # （見出しが化ける）ので、取得元と同じ読み方（read_table）でないと レースID(新) の列が見つからない（検証の指摘: 上の
    # 見出しは cp932 では読めないバイトなので、読み方を戻しても通っていた）。ID の前後の空白・引用符も数字だけにして読む
    star5 = tmp_path / "ingest_in" / "base" / "star5.csv"
    star5.write_bytes("レースID(新),日付S,枠番,馬番,ワーク1\n202511230701010101,20251123,1,1,\n".encode("utf-8"))
    from shisu.csvio import read_csv_any
    assert "レースID(新)" not in read_csv_any(star5).columns                            # cp932 では見出しが化ける
    assert web.week_places() == ["函館", "新潟", "中京"]
    star5.write_bytes('レースID(新),日付S,枠番,馬番,ワーク1\n" 202511230901010101 ",20251123,1,1,\n'.encode("utf-8"))
    assert web.week_places() == ["函館", "新潟", "阪神"]
    monkeypatch.setattr(web, "WEEK_FILE_MAX_BYTES", star5.stat().st_size - 1)           # 大きすぎるファイルは読まない
    star5.write_bytes('レースID(新),日付S,枠番,馬番,ワーク1\n" 202511230101010101 ",20251123,1,1,\n'.encode("utf-8"))
    assert web.week_places() == ["函館", "新潟"]
    monkeypatch.setattr(web, "WEEK_FILE_MAX_BYTES", 20_000_000)
    star5.unlink()
    assert web.week_places() == ["函館", "新潟"]
    # ファイルが200本を超えても、2回目からは読み直さない（覚えは今あるファイルの今の中身だけ）
    for i in range(230):
        w(tmp_path / "ingest_in" / "base" / f"b{i:03d}.csv", [("202511220601010101", "中山", "1")])
    assert web.week_places() == ["函館", "新潟", "中山"] and len(web._PLACES_CACHE) == 232
    from shisu.ingest import common
    with monkeypatch.context() as m:
        m.setattr(common, "read_table", lambda *a, **k: (_ for _ in ()).throw(AssertionError("読み直した")))
        assert web.week_places() == ["函館", "新潟", "中山"]
    for i in range(230):
        (tmp_path / "ingest_in" / "base" / f"b{i:03d}.csv").unlink()
    w(tmp_path / "ingest_in" / "base" / "numbers.csv", [("202511290401010101", "新潟", "1"), ("202511290701010101", "中京", "1")],
      encoding="utf-8")
    assert web.week_places() == ["新潟", "中京"] and len(web._PLACES_CACHE) == 2      # 消えたファイル・前の中身の覚えは捨てる


def test_validation_error_page_keeps_the_picked_by_place_values(web_app, tmp_path):
    """受け付けなかった POST のあとの画面は、保存してある値ではなく、いま選んだ値を出す（検証の指摘）。"""
    import json
    import re
    c, _web = web_app
    saved = {"baba_turf": "良", "baba_dirt": "auto", "by_place": {"小倉": {"turf": "不"}}}
    (tmp_path / "past_perf_settings.json").write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")
    r = c.post("/ingest/run", data={"baba_turf": "不", "baba_place_shown": "1", "baba_turf_東京": "稍・重", "baba_turf_小倉": "auto"},
               content_type="multipart/form-data")
    assert r.status_code == 400
    page = r.get_data(as_text=True)

    def selected(name):
        body = re.search(r'<select name="%s"[^>]*>(.*?)</select>' % name, page, re.S).group(1)
        return re.findall(r'<option value="([^"]*)" selected', body)
    assert selected("baba_turf") == ["不"] and selected("baba_turf_東京") == ["稍・重"] and selected("baba_turf_小倉") == ["auto"]
    assert json.loads((tmp_path / "past_perf_settings.json").read_text(encoding="utf-8")) == saved      # 保存はしない
