"""raw_csv/ の過去基本CSV（追加抽出したタイムM・対戦M）を csv_files/全場_*.csv に統合する（最大10年分）。"""
from __future__ import annotations

import io
import json
import os
import sys
import time
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).parent))
import synth  # noqa: E402

from shisu import raw_merge as rm  # noqa: E402


@pytest.fixture(autouse=True)
def _own_base_dir(tmp_path, monkeypatch):
    """既定の場所（master_csv/ など）を、このテストの一時フォルダの中に向ける（自動統合は master_csv/ の履歴の有無を見る。
    手元の本物の master_csv/ に左右されないように）。"""
    monkeypatch.setenv("SHISU_BASE_DIR", str(tmp_path / "base_default"))


def rows(year: int, races: int = 1, heads: int = 10, value: int = 50, day: str = "1025") -> pd.DataFrame:
    out = []
    for r in range(1, races + 1):
        for u in range(1, heads + 1):
            out.append({"日付S": f"{year}{day}", "場所": "東京", "Ｒ": str(r), "距離": "芝1600", "頭数": str(heads),
                        "枠番": str(min(8, (u + 1) // 2)), "馬番": str(u), "騎手": f"騎手{u}", "クラス名": "1勝",
                        "着順": str(u), "単勝オッズ": "5.0", "指数": str(value + u), "指数順位": str(heads - u + 1),
                        "レースID(新)": f"{year}{day}050401{r:02d}{u:02d}"})
    return pd.DataFrame(out)


def test_kind_of_names():
    assert rm.kind_of("追加_タイムM_2026.csv") == "タイムM" and rm.kind_of("mining_2026.CSV") == "タイムM"
    assert rm.kind_of("マイニング.csv") == "タイムM" and rm.kind_of("TimeM.csv") == "タイムM"
    assert rm.kind_of("対戦型マイニング_2026.csv") == "対戦M"          # マイニングも含むが対戦が先
    assert rm.kind_of("MatchM.csv") == "対戦M" and rm.kind_of("202610.csv") is None


def _write(df, path, mtime=None):
    synth.write_cp932(df, path)
    if mtime is not None:
        os.utime(path, (mtime, mtime))


def test_merge_dedupes_keeps_ten_years_and_moves_files(tmp_path):
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    existing = pd.concat([rows(y) for y in range(2014, 2026)], ignore_index=True)        # 2014〜2025
    _write(existing, csv_dir / "全場_タイムM.csv")
    now = time.time()
    upd = rows(2025, value=80)                                                            # 2025年を値ごと出し直し
    _write(pd.concat([upd, rows(2026, races=2)], ignore_index=True), raw / "追加_タイム_2026.csv", now - 100)
    _write(rows(2026, races=2, value=90), raw / "追加_タイム_2026_再.csv", now)          # 後のファイルが優先
    _write(rows(2026), raw / "対戦_2026.csv", now)
    _write(rows(2026), raw / "メモ.csv", now)                                            # 種類が分からない → 触らない
    logs = []
    res = {r.kind: r for r in rm.merge_raw(raw, csv_dir, log=logs.append)}
    t = res["タイムM"]
    assert t.before == 120 and len(t.files) == 2 and t.added_rows == 30 + 20
    assert t.years == (2017, 2026) and t.dropped_old == 3 * 10                           # 2014〜2016 を消す
    out = pd.read_csv(csv_dir / "全場_タイムM.csv", encoding="cp932", dtype=str, keep_default_na=False)
    assert len(out) == t.after == 9 * 10 + 20 and not out["レースID(新)"].duplicated().any()
    y = out["レースID(新)"].str[:4]
    assert set(y) == {str(v) for v in range(2017, 2027)}
    assert set(out.loc[y == "2025", "指数"].astype(int)) == set(range(81, 91))          # 出し直した値
    assert set(out.loc[y == "2026", "指数"].astype(int)) == set(range(91, 101))         # 後のファイル
    assert sorted(p.name for p in (raw / "merged_done").iterdir()) == ["対戦_2026.csv", "追加_タイム_2026.csv",
                                                                       "追加_タイム_2026_再.csv"]
    assert (raw / "メモ.csv").exists() and any("メモ.csv" in m for m in logs)
    assert res["対戦M"].before == 0 and (csv_dir / "全場_対戦M.csv").exists()
    assert rm.pending_files(raw) == [raw / "メモ.csv"]                                    # 次は統合し直さない
    # もう一度同じ名前で置いても merged_done では上書きしない
    _write(rows(2026), raw / "対戦_2026.csv")
    rm.merge_raw(raw, csv_dir, log=lambda m: None)
    assert (raw / "merged_done" / "対戦_2026_2.csv").exists()


def test_ref_year_and_unreadable_file(tmp_path):
    csv_dir, raw = tmp_path / "csv", tmp_path / "raw"
    _write(pd.concat([rows(y) for y in range(2016, 2025)], ignore_index=True), raw / "タイム.csv")
    (raw / "タイム_壊れ.csv").write_bytes(b"\x00\x01")
    logs = []
    r = rm.merge_raw(raw, csv_dir, ref_year=2026, log=logs.append)[0]
    assert r.years == (2017, 2024) and r.dropped_old == 10                                 # 基準 2026 → 2017〜
    assert any("タイム_壊れ.csv" in m for m in logs) and (raw / "タイム_壊れ.csv").exists()


def test_replace_merges_raw_csv_before_masters(tmp_path, capsys):
    import replace_csv_ver3
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    _write(pd.concat([rows(2025, races=2), rows(2026, races=2)], ignore_index=True), raw / "タイムM_追加.csv")
    assert replace_csv_ver3.main(["--csv-dir", str(csv_dir), "--raw-dir", str(raw), "--no-ext",
                                  "--master-dir", str(tmp_path / "m")]) == 0
    assert "統合します" in capsys.readouterr().out
    m = pd.read_csv(tmp_path / "m" / "master_全場_タイムM.csv.gz", encoding="cp932", dtype=str, keep_default_na=False)
    assert len(m) == 40 and not rm.pending_files(raw)
    _write(rows(2026, races=1, value=70, day="1101"), raw / "タイムM_追加2.csv")
    assert replace_csv_ver3.main(["--csv-dir", str(csv_dir), "--raw-dir", str(raw), "--no-ext", "--no-raw-merge",
                                  "--master-dir", str(tmp_path / "m2")]) == 0
    assert rm.pending_files(raw)                                                           # --no-raw-merge なら残る


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("SHISU_BASE_DIR", str(tmp_path))
    import app as am
    return am.app.test_client()


def test_web_upload_and_merge(client, tmp_path):
    page = client.get("/ingest").get_data(as_text=True)
    assert "過去基本CSV（タイムM・対戦M）の統合" in page
    _write(rows(2025), tmp_path / "raw_csv" / "タイム_置いた.csv")
    assert 'name="raw_pick" value="タイム_置いた.csv" checked' in client.get("/ingest").get_data(as_text=True)
    up = rows(2026).to_csv(index=False).encode("cp932")
    r = client.post("/ingest/raw_merge", data={
        "raw_pick": ["タイム_置いた.csv", "../../etc/passwd"],
        "raw_files": [(io.BytesIO(up), "../対戦型マイニング_2026.csv"), (io.BytesIO(up), "タイム_2026.csv")]},
        content_type="multipart/form-data")
    body = r.get_data(as_text=True)
    assert r.status_code == 200 and "完了" in body and "タイムM: 既存 0 行" in body and "対戦M: 既存 0 行" in body
    out = pd.read_csv(tmp_path / "csv_files" / "全場_タイムM.csv", encoding="cp932", dtype=str)
    assert set(out["レースID(新)"].str[:4]) == {"2025", "2026"}
    assert len(list((tmp_path / "raw_csv" / "merged_done").iterdir())) == 3
    assert not (tmp_path / "etc").exists()
    r = client.post("/ingest/raw_merge", data={"raw_files": [(io.BytesIO(up), "202610.csv")]},
                    content_type="multipart/form-data")
    assert r.status_code == 400 and "対戦" in r.get_data(as_text=True)
    assert client.post("/ingest/raw_merge", data={}).status_code == 400
    r = client.post("/ingest/raw_merge", data={}, headers={"Origin": "http://evil.example"})
    assert r.status_code == 403


def test_race_level_ids_are_deduped_per_horse(tmp_path):
    """レース単位（16桁）の レースID(新) でも、馬番を付けて馬ごとに比べる（1レースが1頭に潰れない）。"""
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    old = rows(2025, races=3)
    old["レースID(新)"] = old["レースID(新)"].str[:16]                                  # 既存も16桁
    _write(old, csv_dir / "全場_タイムM.csv")
    new = rows(2025, races=1, value=80)                                                 # R1 を18桁で出し直し
    add16 = rows(2026, races=1)
    add16["レースID(新)"] = add16["レースID(新)"].str[:16]
    _write(pd.concat([new, add16], ignore_index=True), raw / "タイム_追加.csv")
    r = rm.merge_raw(raw, csv_dir, log=lambda m: None)[0]
    out = pd.read_csv(csv_dir / "全場_タイムM.csv", encoding="cp932", dtype=str, keep_default_na=False)
    assert r.replaced == 10 and len(out) == 3 * 10 + 10 == r.after                     # R1 の10頭だけ置き換え
    r1 = out[(out["レースID(新)"].str[:16] == old["レースID(新)"].iloc[0]) | (out["レースID(新)"].str[:16] ==
                                                                              new["レースID(新)"].str[:16].iloc[0])]
    assert set(r1["指数"].astype(int)) == set(range(81, 91))
    assert (out["レースID(新)"].str.len() == 16).sum() == 20 + 10                         # 元の表記のまま書く


def test_failed_write_keeps_existing_history(tmp_path, monkeypatch):
    """書き込みが途中で失敗しても、既存の 全場_*.csv は元のまま（一時ファイルに書いてから置き換える）。"""
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    _write(pd.concat([rows(y) for y in range(2020, 2026)], ignore_index=True), csv_dir / "全場_タイムM.csv")
    before = (csv_dir / "全場_タイムM.csv").read_bytes()
    _write(rows(2026), raw / "タイム_追加.csv")

    def boom(df, path):
        Path(path).write_bytes(b"partial")
        raise OSError("No space left on device")
    monkeypatch.setattr(rm, "write_csv", boom)
    with pytest.raises(OSError):
        rm.merge_raw(raw, csv_dir, log=lambda m: None)
    assert (csv_dir / "全場_タイムM.csv").read_bytes() == before
    assert (raw / "タイム_追加.csv").exists()                                               # 移さない


def test_replace_default_raw_dir_follows_csv_dir(tmp_path, monkeypatch):
    """--csv-dir を別の場所にしたら、--raw-dir の既定はその隣の raw_csv（本物の raw_csv を取り込んで動かさない）。"""
    import replace_csv_ver3
    monkeypatch.setenv("SHISU_BASE_DIR", str(tmp_path / "base"))
    real = tmp_path / "base" / "raw_csv"
    _write(rows(2026), real / "タイムM_本番.csv")
    other = tmp_path / "work"
    _write(pd.concat([rows(2025, races=2), rows(2026, races=2)], ignore_index=True), other / "raw_csv" / "タイムM_試し.csv")
    assert replace_csv_ver3.main(["--csv-dir", str(other / "csv_files"), "--no-ext",
                                  "--master-dir", str(other / "m")]) == 0
    assert (real / "タイムM_本番.csv").exists() and not (real / "merged_done").exists()
    assert (other / "raw_csv" / "merged_done" / "タイムM_試し.csv").exists()
    assert (other / "csv_files" / "全場_タイムM.csv").exists()


# ---------------------------------------------------------------------------
# 列パッチ（レースID(新) と補う列だけのCSV）
# ---------------------------------------------------------------------------
PREV = ["間隔", "休み明け～戦目", "前走場所", "前芝・ダ", "前距離", "前走斤量", "前走人気", "前走着順", "前走脚質",
        "前走上り3F順", "前走レース印３", "前走レースID(新)"]


def patch_rows(base: pd.DataFrame, **cols) -> pd.DataFrame:
    out = pd.DataFrame({"レースID(新)": base["レースID(新)"].to_numpy()})
    for c, v in cols.items():
        out[c] = v if not callable(v) else [v(i) for i in range(len(out))]
    return out


def read(path):
    return pd.read_csv(path, encoding="cp932", dtype=str, keep_default_na=False)


def test_file_role_by_columns_then_name(tmp_path):
    _write(rows(2026), tmp_path / "202610.csv")                                     # 指数あり・名前で分からない
    _write(rows(2026), tmp_path / "タイムM_2026.csv")
    _write(patch_rows(rows(2026), 前走場所="東京"), tmp_path / "前走_2026.csv")
    _write(patch_rows(rows(2026), 前走場所="東京"), tmp_path / "対戦M_前走.csv")      # 名前に 対戦 があっても 指数 が無ければパッチ
    assert rm.file_role(tmp_path / "202610.csv") is None
    assert rm.file_role(tmp_path / "タイムM_2026.csv") == "タイムM"
    assert rm.file_role(tmp_path / "前走_2026.csv") == rm.PATCH_KIND == rm.file_role(tmp_path / "対戦M_前走.csv")


def test_patch_fills_both_merged_files(tmp_path):
    """複数のパッチを読み、レースID(新) ごとに空でない値で 全場_タイムM・全場_対戦M の両方を上書き・補完する。
    同じ馬・同じ列は後のファイルの値。パッチの空欄は上書きしない。無い列は足す。"""
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    base = pd.concat([rows(2025), rows(2026)], ignore_index=True)
    t = base.copy()
    for c in PREV:
        t[c] = ""
    t.loc[0, "前走場所"] = "中山"                                                     # もとからある値
    _write(t, csv_dir / "全場_タイムM.csv")
    m = t.drop(columns=["前走場所"])                                                  # 対戦M には 前走場所 の列が無い
    m["指数"] = "77"
    _write(m, csv_dir / "全場_対戦M.csv")
    now = time.time()
    p1 = patch_rows(base, 前走場所=lambda i: "東京" if i % 2 else "", 間隔="3", 前走着順="２")
    _write(p1, raw / "前走_前半.csv", now - 100)
    p2 = patch_rows(base.iloc[:5], 前走着順="１", **{"前走レースID(新)": lambda i: f"2025091005040101{i + 1:02d}"})
    _write(p2, raw / "前走_後半.csv", now)
    logs = []
    res = rm.merge_raw(raw, csv_dir, log=logs.append)
    assert len(res) == 1 and res[0].kind == rm.PATCH_KIND
    r = res[0]
    assert len(r.files) == 2 and r.rows == 25 and r.unmatched == 0
    assert r.updated == {"全場_タイムM.csv": 20, "全場_対戦M.csv": 20}
    assert r.columns["全場_タイムM.csv"] == {"前走場所": 10, "間隔": 20, "前走着順": 20, "前走レースID(新)": 5}
    assert r.columns["全場_対戦M.csv"]["前走場所"] == 10                            # 列を足した
    for name in ("全場_タイムM.csv", "全場_対戦M.csv"):
        out = read(csv_dir / name)
        assert len(out) == 20 and out["レースID(新)"].tolist() == base["レースID(新)"].tolist()
        assert out["前走着順"].tolist() == ["１"] * 5 + ["２"] * 15                  # 後のファイルの値
        assert out["間隔"].tolist() == ["3"] * 20
    out = read(csv_dir / "全場_タイムM.csv")
    assert out.loc[0, "前走場所"] == "中山" and out.loc[1, "前走場所"] == "東京"     # パッチの空欄は上書きしない
    assert read(csv_dir / "全場_対戦M.csv")["指数"].tolist() == ["77"] * 20          # パッチに無い列はそのまま
    assert sorted(p.name for p in (raw / "merged_done").iterdir()) == ["前走_前半.csv", "前走_後半.csv"]
    msg = next(m for m in logs if "前走・追加列パッチを反映しました" in m)
    assert "全場_タイムM.csv 更新 20 行" in msg and "対象列: 前走場所・間隔・前走着順・前走レースID(新)" in msg


def test_patch_with_race_level_ids_and_bad_ids(tmp_path):
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    base = rows(2026)
    _write(base, csv_dir / "全場_タイムM.csv")
    p = patch_rows(base, 前走場所="阪神")
    p["馬番"] = base["馬番"].to_numpy()
    p["レースID(新)"] = p["レースID(新)"].str[:16]                                     # レース単位の ID ＋ 馬番
    p.loc[0, "レースID(新)"] = "abc"
    _write(p, raw / "前走.csv")
    r = rm.merge_raw(raw, csv_dir, log=lambda m: None)[0]
    assert (r.rows, r.bad_ids, r.updated["全場_タイムM.csv"]) == (9, 1, 9)
    assert read(csv_dir / "全場_タイムM.csv")["前走場所"].tolist() == [""] + ["阪神"] * 9


def test_patch_without_targets_or_matches_stays_in_raw_csv(tmp_path):
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    _write(patch_rows(rows(2026), 前走場所="東京"), raw / "前走.csv")
    logs = []
    r = rm.merge_raw(raw, csv_dir, log=logs.append)[0]
    assert not r.moved and (raw / "前走.csv").exists() and any("当てられません" in m for m in logs)
    _write(rows(2025), csv_dir / "全場_タイムM.csv")                                   # 別の年だけ
    _write(rows(2025), csv_dir / "全場_対戦M.csv")
    logs.clear()
    r = rm.merge_raw(raw, csv_dir, log=logs.append)[0]
    assert not r.moved and (raw / "前走.csv").exists() and r.missing == {"全場_タイムM.csv": 10, "全場_対戦M.csv": 10}
    assert any("前走.csv: 10 行のうち 10 行" in m and "raw_csv に残します" in m for m in logs)
    assert not (raw / "merged_done").exists()


def test_base_and_patch_in_one_run_and_partial_match(tmp_path):
    """同じ回に置いた基本CSVを先に統合してからパッチを当てる。当たらない行があれば、当たった分は反映して raw_csv に残す
    （WARN）。あとでその基本CSVを統合すると、残ったパッチが当たって移る。"""
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    _write(rows(2026), raw / "タイムM_2026.csv")
    _write(rows(2026), raw / "対戦M_2026.csv")
    _write(patch_rows(pd.concat([rows(2026), rows(2027)], ignore_index=True), 前走場所="京都"), raw / "前走.csv")
    logs = []
    res = {r.kind: r for r in rm.merge_raw(raw, csv_dir, log=logs.append)}
    p = res[rm.PATCH_KIND]
    assert res["タイムM"].after == 10 and p.updated == {"全場_タイムM.csv": 10, "全場_対戦M.csv": 10}
    assert p.unmatched == 10 and not p.moved and (raw / "前走.csv").exists()
    assert any("前走.csv: 20 行のうち 10 行" in m for m in logs)
    assert set(read(csv_dir / "全場_タイムM.csv")["前走場所"]) == {"京都"}
    _write(rows(2027), raw / "タイムM_2027.csv")
    _write(rows(2027), raw / "対戦M_2027.csv")
    res = {r.kind: r for r in rm.merge_raw(raw, csv_dir, log=lambda m: None)}
    assert res[rm.PATCH_KIND].unmatched == 0 and (raw / "merged_done" / "前走.csv").exists()
    for name in ("全場_タイムM.csv", "全場_対戦M.csv"):
        assert read(csv_dir / name)["前走場所"].tolist() == ["京都"] * 20


def test_patch_waits_for_the_other_merged_file(tmp_path):
    """全場_対戦M.csv がまだ無い（タイムM の基本CSVとパッチを先に置いた）ときは、タイムM に当ててパッチを残す。
    対戦M の基本CSVを統合した回に対戦M にも当たり、そこで移す。"""
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    _write(rows(2026), raw / "タイムM_2026.csv")
    _write(patch_rows(rows(2026), 前走場所="新潟"), raw / "前走.csv")
    logs = []
    p = {r.kind: r for r in rm.merge_raw(raw, csv_dir, log=logs.append)}[rm.PATCH_KIND]
    assert p.updated == {"全場_タイムM.csv": 10} and p.missing["全場_対戦M.csv"] == 10 and not p.moved
    assert any("全場_対戦M.csv がありません" in m for m in logs) and (raw / "前走.csv").exists()
    _write(rows(2026), raw / "対戦M_2026.csv")
    p = {r.kind: r for r in rm.merge_raw(raw, csv_dir, log=lambda m: None)}[rm.PATCH_KIND]
    assert p.updated == {"全場_タイムM.csv": 0, "全場_対戦M.csv": 10} and p.moved
    assert set(read(csv_dir / "全場_対戦M.csv")["前走場所"]) == {"新潟"}


def test_only_fully_applied_patch_files_are_moved(tmp_path):
    """同じ回の複数のパッチで、当たらないパッチは（ほかのパッチが当たっても）raw_csv に残す。"""
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    for kind in ("タイムM", "対戦M"):
        _write(rows(2026), csv_dir / f"全場_{kind}.csv")
    _write(patch_rows(rows(2026), 前走場所="東京"), raw / "前走_2026.csv")
    _write(patch_rows(rows(2027), 前走場所="東京"), raw / "前走_2027.csv")      # 2027 の基本CSVはまだ
    logs = []
    p = rm.merge_raw(raw, csv_dir, log=logs.append)[0]
    assert [x.name for x in p.moved] == ["前走_2026.csv"] and (raw / "前走_2027.csv").exists()
    assert any("前走_2027.csv: 10 行のうち 10 行" in m for m in logs)


def test_patch_headers_follow_existing_columns_and_rank_is_protected(tmp_path):
    """パッチの見出しの空白・全角半角のゆれは 全場_*.csv の列に合わせる。指数順位（タイムM と対戦M で違う）は書き換えない。"""
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    base = rows(2026)
    base["前走レース印３"] = ""
    for kind in ("タイムM", "対戦M"):
        _write(base, csv_dir / f"全場_{kind}.csv")
    p = patch_rows(base, **{" 前走レース印3 ": " Ｈ ", "指数順位": "1"})
    _write(p, raw / "前走.csv")
    rm.merge_raw(raw, csv_dir, log=lambda m: None)
    out = read(csv_dir / "全場_タイムM.csv")
    assert set(out["前走レース印３"]) == {" Ｈ "} and "前走レース印3" not in out.columns
    assert out["指数順位"].tolist() == base["指数順位"].tolist()


def test_replace_uses_patched_previous_columns(tmp_path):
    """replace の自動統合でパッチが当たり、master の22条件（前走着順・間隔帯）に入る。"""
    import replace_csv_ver3
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    base = rows(2026)
    _write(base, csv_dir / "全場_タイムM.csv")
    _write(base, csv_dir / "全場_対戦M.csv")
    _write(patch_rows(base, 前走着順="２", 間隔="3", 前走場所="中山"), raw / "前走パッチ.csv")
    assert replace_csv_ver3.main(["--csv-dir", str(csv_dir), "--raw-dir", str(raw), "--no-ext",
                                  "--master-dir", str(tmp_path / "m")]) == 0
    m = read(tmp_path / "m" / "master_全場_タイムM.csv.gz")
    assert set(m["前走着順"]) == {"2"} and set(m["間隔帯"]) == {"中2-3"} and set(m["左右遷移"]) == {"右→左"}
    assert not rm.pending_files(raw)


def test_web_accepts_patch_upload(client, tmp_path):
    _write(rows(2026), tmp_path / "csv_files" / "全場_タイムM.csv")
    _write(rows(2026), tmp_path / "csv_files" / "全場_対戦M.csv")
    up = patch_rows(rows(2026), 前走場所="東京").to_csv(index=False).encode("cp932")
    r = client.post("/ingest/raw_merge", data={"raw_files": [(io.BytesIO(up), "前走だけ.csv")]},
                    content_type="multipart/form-data")
    body = r.get_data(as_text=True)
    assert r.status_code == 200 and "前走・追加列パッチを反映しました" in body and "更新 10 行" in body
    assert set(read(tmp_path / "csv_files" / "全場_タイムM.csv")["前走場所"]) == {"東京"}
    full = rows(2026).to_csv(index=False).encode("cp932")
    r = client.post("/ingest/raw_merge", data={"raw_files": [(io.BytesIO(full), "202611.csv")]},
                    content_type="multipart/form-data")
    assert r.status_code == 400 and "列パッチなら" in r.get_data(as_text=True)
    assert not (tmp_path / "raw_csv" / "202611.csv").exists()                          # 受け付けないファイルは消す


# ---------------------------------------------------------------- 自動統合（過去SP・ST の計算の前。2026-11-30〜）
def test_auto_merge_merges_pending_files_and_skips_when_there_are_none(tmp_path, monkeypatch):
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    logs = []
    assert rm.auto_merge(raw, csv_dir, logs.append) == [] and logs == [] and not csv_dir.exists()    # raw_csv/ が無い
    raw.mkdir()
    (raw / "merged_done").mkdir()
    _write(rows(2024), raw / "merged_done" / "タイム_済み.csv")
    (raw / "メモ.txt").write_text("x", encoding="utf-8")
    with monkeypatch.context() as m:                                    # 未統合の CSV が無ければ、統合の処理を呼ばない
        m.setattr(rm, "merge_raw", lambda *a, **k: (_ for _ in ()).throw(AssertionError("統合した")))
        assert rm.auto_merge(raw, csv_dir, logs.append) == [] and logs == []
    _write(rows(2025), raw / "先週_タイムM.csv", mtime=1000)
    _write(rows(2025, value=60), raw / "先週_対戦M.csv", mtime=2000)
    res = rm.auto_merge(raw, csv_dir, logs.append)
    assert [r.kind for r in res] == ["タイムM", "対戦M"] and all(len(r.moved) == 1 for r in res)
    assert logs[0] == ("[INFO] raw_csv/ に未統合のファイルが 2 本あります（先週_タイムM.csv・先週_対戦M.csv）。"
                       "csv_files/全場_*.csv に自動で統合します")
    assert logs[-1] == "[INFO] raw_csv/ の自動統合: 2 本を統合して raw_csv/merged_done/ に移しました（先週_タイムM.csv・先週_対戦M.csv）"
    assert len(read(csv_dir / "全場_タイムM.csv")) == 10 and len(read(csv_dir / "全場_対戦M.csv")) == 10
    assert rm.pending_files(raw) == [] and not (raw / rm.AUTO_SKIP_FILE).exists()
    logs.clear()
    assert rm.auto_merge(raw, csv_dir, logs.append) == [] and logs == []                             # 2回目は何もしない
    # ファイルが多いときは、名前は5本まで
    for i in range(7):
        _write(rows(2026, day=f"01{i + 10}"), raw / f"追加{i}_タイムM.csv", mtime=3000 + i)
    rm.auto_merge(raw, csv_dir, logs.append)
    assert "未統合のファイルが 7 本あります（追加0_タイムM.csv・追加1_タイムM.csv・追加2_タイムM.csv・追加3_タイムM.csv・追加4_タイムM.csv ほか2本）" in logs[0]
    assert len(read(csv_dir / "全場_タイムM.csv")) == 80


def test_auto_merge_remembers_leftovers_until_something_changes(tmp_path, monkeypatch):
    """統合できずに残ったファイル（当たらない列パッチ・種類の分からない基本CSV・読めないCSV）は、raw_csv/ と 全場_*.csv が
    そのままなら読み直さない（残っていることだけ知らせる）。どちらかが変われば、もう一度試す。"""
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    _write(rows(2025), csv_dir / "全場_タイムM.csv")
    _write(rows(2025), csv_dir / "全場_対戦M.csv")
    _write(patch_rows(rows(2026), 前走場所="東京"), raw / "前走.csv")                 # 2026年の行はまだ無い → 当たらない
    _write(rows(2026), raw / "202610.csv")                                           # 名前で種類が分からない基本CSV
    logs = []
    res = rm.auto_merge(raw, csv_dir, logs.append)
    assert len(res) == 1 and not res[0].moved and any("名前から タイムM か 対戦M か分からない" in m for m in logs)
    assert "自動統合: 0 本を統合して raw_csv/merged_done/ に移しました。統合できずに raw_csv/ に残したファイル 2 本: " in logs[-1]
    skip = raw / rm.AUTO_SKIP_FILE
    assert skip.exists() and sorted(p.name for p in rm.pending_files(raw)) == ["202610.csv", "前走.csv"]   # 覚えは統合の対象にならない
    logs.clear()
    with monkeypatch.context() as m:
        m.setattr(rm, "merge_raw", lambda *a, **k: (_ for _ in ()).throw(AssertionError("読み直した")))
        assert rm.auto_merge(raw, csv_dir, logs.append) == []
    assert len(logs) == 1 and logs[0].startswith("[WARN] raw_csv/ に、前に統合できなかったファイルが 2 本残っています（")
    # 名前を直した（＝ raw_csv/ が変わった）: もう一度統合する。パッチも今度は当たる
    (raw / "202610.csv").rename(raw / "202610_タイムM.csv")
    logs.clear()
    rm.auto_merge(raw, csv_dir, logs.append)
    assert len(read(csv_dir / "全場_タイムM.csv")) == 20 and any("未統合のファイルが 2 本" in m for m in logs)
    assert [p.name for p in rm.pending_files(raw)] == ["前走.csv"] and skip.exists()   # 対戦M にまだ無いので、パッチは残る
    logs.clear()
    assert rm.auto_merge(raw, csv_dir, logs.append) == [] and "前に統合できなかったファイルが 1 本残っています（前走.csv）" in logs[0]
    # 統合先が変わった（ほかの手段で 対戦M に行が入った）: もう一度試して、今度は全部当たる
    _write(pd.concat([rows(2025), rows(2026)], ignore_index=True), csv_dir / "全場_対戦M.csv")
    logs.clear()
    rm.auto_merge(raw, csv_dir, logs.append)
    assert rm.pending_files(raw) == [] and not skip.exists() and (raw / "merged_done" / "前走.csv").exists()
    assert set(read(csv_dir / "全場_対戦M.csv")["前走場所"]) == {"", "東京"}
    # 覚えが壊れていても、ふつうに統合を試す
    _write(rows(2026), raw / "202611.csv")
    skip.write_text("こわれた", encoding="utf-8")
    logs.clear()
    rm.auto_merge(raw, csv_dir, logs.append)
    assert any("未統合のファイルが 1 本" in m for m in logs) and json.loads(skip.read_text(encoding="utf-8"))["files"][0][0] == "202611.csv"
    # 覚えは 名前・大きさ・更新時刻 と、2本の統合先それぞれ（検証の指摘: どれか1つを見なくても通っていた）
    left = raw / "202611.csv"

    def retried():
        logs.clear()
        rm.auto_merge(raw, csv_dir, logs.append)
        return any("未統合のファイルが 1 本あります" in m for m in logs)
    assert not retried() and "前に統合できなかったファイルが 1 本残っています" in logs[0]
    st = left.stat()
    os.utime(left, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))               # 同じ大きさ・更新時刻だけ違う
    assert retried() and not retried()
    st = left.stat()
    left.write_bytes(left.read_bytes() + b"\r\n")                                     # 大きさだけ違う（更新時刻は戻す）
    os.utime(left, ns=(st.st_atime_ns, st.st_mtime_ns))
    assert retried() and not retried()
    for name in ("全場_タイムM.csv", "全場_対戦M.csv"):                                # 統合先のどちらが変わっても
        t = csv_dir / name
        st = t.stat()
        os.utime(t, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
        assert retried() and not retried(), name


def test_auto_merge_keeps_a_file_that_arrives_during_the_merge_for_the_next_run(tmp_path, monkeypatch):
    """統合の間に置かれたファイル（今回は試していない）を「統合できなかったファイル」として覚えない（検証の指摘:
    覚えに入って、ほかの何かが変わるまでずっと読まれなかった）。"""
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    _write(rows(2025), csv_dir / "全場_タイムM.csv")
    _write(rows(2025), csv_dir / "全場_対戦M.csv")
    _write(rows(2026), raw / "先週_対戦M.csv")
    real = rm.merge_raw

    def slow(*a, **k):
        out = real(*a, **k)
        _write(rows(2026), raw / "先週_タイムM.csv")                                   # 統合が終わるまでのあいだに置かれた
        return out
    logs = []
    with monkeypatch.context() as m:
        m.setattr(rm, "merge_raw", slow)
        rm.auto_merge(raw, csv_dir, logs.append)
    assert "1 本を統合して" in logs[-1] and "残したファイル" not in logs[-1] and not (raw / rm.AUTO_SKIP_FILE).exists()
    logs.clear()
    rm.auto_merge(raw, csv_dir, logs.append)                                           # 次の実行で統合する
    assert any("未統合のファイルが 1 本あります（先週_タイムM.csv）" in m for m in logs)
    assert len(read(csv_dir / "全場_タイムM.csv")) == 20 and rm.pending_files(raw) == []


def test_auto_merge_does_not_create_a_new_merged_file_that_would_replace_the_history(tmp_path):
    """csv_files/ に 全場_タイムM.csv が無い場所（地域別の基本CSV・全場_対戦M.csv だけ）で自動統合すると、今回の分だけの
    全場_タイムM.csv ができ、過去走の履歴（全場_タイムM → 全場_対戦M → 地域別 の順に読む）がその1本だけになる（検証の指摘）。
    そのときは統合せずに [WARN] を出す。"""
    from shisu import past_perf_indices as PP

    def site(name, existing):
        csv_dir, raw = tmp_path / name / "csv_files", tmp_path / name / "raw_csv"
        for f in existing:
            _write(rows(2025), csv_dir / f)
        csv_dir.mkdir(parents=True, exist_ok=True)
        return csv_dir, raw

    def run(csv_dir, raw):
        logs = []
        return rm.auto_merge(raw, csv_dir, logs.append), logs
    # 地域別の基本CSVだけ: タイムM も 対戦M も統合しない
    csv_dir, raw = site("regional", ["主５場_タイムM.csv", "ローカル５場_タイムM.csv"])
    before = [p.name for p in PP.base_csv_paths(csv_dir)]
    for pending in ("先週_タイムM.csv", "先週_対戦M.csv"):
        _write(rows(2026), raw / pending)
        res, logs = run(csv_dir, raw)
        assert res == [] and len(logs) == 1 and logs[0].startswith("[WARN] raw_csv/ に未統合のファイルが 1 本ありますが"), logs
        assert "自動では統合しません" in logs[0] and "過去の走が消えます" in logs[0] and "主５場_タイムM.csv" in logs[0]
        assert (raw / pending).exists() and not (raw / "merged_done").exists()
        assert [p.name for p in PP.base_csv_paths(csv_dir)] == before and not (raw / rm.AUTO_SKIP_FILE).exists()
        assert rm.auto_blocker([raw / pending], csv_dir)
        (raw / pending).unlink()
    # 全場_対戦M.csv だけ: タイムM のファイルは統合しない（履歴の元が替わる）。対戦M だけなら統合する
    csv_dir, raw = site("taisen", ["全場_対戦M.csv"])
    _write(rows(2026), raw / "先週_タイムM.csv")
    _write(rows(2026), raw / "先週_対戦M.csv")
    res, logs = run(csv_dir, raw)
    assert res == [] and "全場_タイムM.csv が無く" in logs[0] and "全場_対戦M.csv から" in logs[0]
    assert len(read(csv_dir / "全場_対戦M.csv")) == 10 and not (csv_dir / "全場_タイムM.csv").exists()
    (raw / "先週_タイムM.csv").unlink()
    res, logs = run(csv_dir, raw)
    assert len(read(csv_dir / "全場_対戦M.csv")) == 20 and rm.pending_files(raw) == []
    # 全場_タイムM.csv があれば、対戦M の 全場 ファイルが新しくできても履歴の元は替わらない → 統合する
    csv_dir, raw = site("time", ["全場_タイムM.csv"])
    _write(rows(2026), raw / "先週_タイムM.csv")
    _write(rows(2026), raw / "先週_対戦M.csv")
    assert rm.auto_blocker(rm.pending_files(raw), csv_dir) is None
    res, logs = run(csv_dir, raw)
    assert len(read(csv_dir / "全場_タイムM.csv")) == 20 and len(read(csv_dir / "全場_対戦M.csv")) == 10
    assert [p.name for p in PP.base_csv_paths(csv_dir)] == ["全場_タイムM.csv"] and rm.pending_files(raw) == []
    # 基本CSVがまだ1本も無い場所: 今回のファイルが最初の履歴になる → 統合する。列パッチだけ・名前の分からないファイルは止めない
    csv_dir, raw = site("empty", [])
    _write(rows(2026), raw / "最初_タイムM.csv")
    assert rm.auto_blocker(rm.pending_files(raw), csv_dir) is None
    res, logs = run(csv_dir, raw)
    assert len(read(csv_dir / "全場_タイムM.csv")) == 10
    csv_dir, raw = site("patch", ["主５場_タイムM.csv"])
    _write(patch_rows(rows(2025), 前走場所="東京"), raw / "前走.csv")
    _write(rows(2026), raw / "202610.csv")
    assert rm.auto_blocker(rm.pending_files(raw), csv_dir) is None
    # 基本CSVは無いが、master_csv/ に前に作った履歴が残っている場所（履歴だけを持ってきた場所）: 統合すると履歴が今回の分だけで
    # 作り直されるので、統合しない（検証の指摘: 998 走の履歴が 35 走で上書きされた）
    csv_dir, raw = site("history_only", [])
    master = tmp_path / "history_only" / "master_csv"
    master.mkdir()
    (master / PP.HISTORY_FILE).write_bytes(b"x")
    (master / PP.HISTORY_META).write_text(json.dumps({"version": 4, "rows": 998}), encoding="utf-8")
    _write(rows(2026), raw / "先週_タイムM.csv")
    logs = []
    assert rm.auto_merge(raw, csv_dir, logs.append, master_dir=master) == []
    assert len(logs) == 1 and "自動では統合しません" in logs[0] and "__horse_perf_history__.csv.gz（998 走）" in logs[0]
    assert (raw / "先週_タイムM.csv").exists() and not (csv_dir / "全場_タイムM.csv").exists()
    (master / PP.HISTORY_META).write_text("こわれた", encoding="utf-8")            # 記録が読めなくても、履歴のファイルがあれば止める
    assert rm.auto_blocker(rm.pending_files(raw), csv_dir, master)
    (master / PP.HISTORY_META).write_text(json.dumps({"version": 4, "rows": 0}), encoding="utf-8")    # 空の履歴は「無い」と同じ
    assert rm.auto_blocker(rm.pending_files(raw), csv_dir, master) is None
    (master / PP.HISTORY_META).write_text(json.dumps({"version": 4, "rows": 998}), encoding="utf-8")
    assert rm.auto_blocker([raw / "前走.csv", raw / "202610.csv"], csv_dir, master) is None    # 全場 を作らないファイルだけなら止めない
    assert rm.auto_blocker(rm.pending_files(raw), csv_dir, tmp_path / "history_only" / "ほかの場所") is None
    res = rm.auto_merge(raw, csv_dir, logs.append)                                # 既定の master_csv/（このテストの一時フォルダ）には履歴が無い
    assert len(res) == 1 and [p.name for p in res[0].moved] == ["先週_タイムM.csv"]
    assert len(read(csv_dir / "全場_タイムM.csv")) == 10


def test_auto_merge_skips_files_whose_name_cannot_be_logged(tmp_path, monkeypatch):
    """名前を UTF-8 で書けないファイル（Windows の zip を Linux で展開した cp932 の名前）が raw_csv/ にあっても、ほかのファイルは
    統合する（検証の指摘: 最初のログの print が例外になり、「統合に失敗」として毎回なにも統合しなかった）。
    覚えを書けなくても、統合の結果は返す。"""
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    _write(rows(2025), csv_dir / "全場_タイムM.csv")
    _write(rows(2026), raw / "先週_タイムM.csv")
    odd = os.fsdecode(os.fsencode(str(raw)) + b"/" + "メモ_タイム".encode("cp932") + b".csv")
    try:
        with open(odd, "wb") as f:
            f.write((raw / "先週_タイムM.csv").read_bytes())
    except OSError:
        pytest.skip("このファイルシステムには UTF-8 でない名前のファイルを作れない")
    logs = []

    def strict(msg):                                   # 端末・ログファイルと同じに、UTF-8 にできない文字で例外にする
        msg.encode("utf-8")
        logs.append(msg)
    res = rm.auto_merge(raw, csv_dir, strict)
    assert len(res) == 1 and [p.name for p in res[0].moved] == ["先週_タイムM.csv"]
    assert len(read(csv_dir / "全場_タイムM.csv")) == 20 and os.path.exists(odd)
    assert any(m.startswith("[WARN] raw_csv/ に、名前を UTF-8 で読めないファイルが 1 本あります（") and "自動統合の対象から外します" in m
               for m in logs)
    assert not any("自動統合に失敗しました" in m for m in logs)
    logs.clear()
    assert rm.auto_merge(raw, csv_dir, strict) == [] and len(logs) == 1 and "名前を UTF-8 で読めないファイル" in logs[0]
    os.remove(odd)
    # 覚えのファイルを書けない（同じ名前のフォルダがある）ときも、統合は済んでいるので結果を返す
    _write(rows(2027), raw / "来週_タイムM.csv")
    _write(rows(2027), raw / "202710.csv")             # 名前で種類が分からない → 残る → 覚えを書こうとする
    (raw / rm.AUTO_SKIP_FILE).mkdir()
    logs.clear()
    res = rm.auto_merge(raw, csv_dir, strict)
    assert len(res) == 1 and [p.name for p in res[0].moved] == ["来週_タイムM.csv"] and len(read(csv_dir / "全場_タイムM.csv")) == 30
    assert any(m.startswith(f"[WARN] raw_csv/{rm.AUTO_SKIP_FILE} を書けませんでした") for m in logs)
    assert not any("自動統合に失敗しました" in m for m in logs)


def test_auto_merge_never_raises(tmp_path, monkeypatch):
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    _write(rows(2025), csv_dir / "全場_タイムM.csv")
    kept = (csv_dir / "全場_タイムM.csv").read_bytes()
    _write(rows(2026), raw / "追加_タイムM.csv")
    logs = []
    with monkeypatch.context() as m:                                    # 書き込みの失敗（満杯など）
        m.setattr(rm.os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("満杯")))
        assert rm.auto_merge(raw, csv_dir, logs.append) == []
    assert logs[-1].startswith("[WARN] raw_csv/ の自動統合に失敗しました（OSError: 満杯）。今の csv_files/ で計算を続けます")
    assert "一部が更新済みのことがあります" in logs[-1] and "次の実行でもう一度統合します" in logs[-1]
    with monkeypatch.context() as m:                                    # Ctrl-C は握りつぶさない（ロックは外れる）
        m.setattr(rm, "merge_raw", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            rm.auto_merge(raw, csv_dir, logs.append)
    assert not rm.MERGE_LOCK.locked()
    assert (csv_dir / "全場_タイムM.csv").read_bytes() == kept and (raw / "追加_タイムM.csv").exists()
    with monkeypatch.context() as m:                                    # raw_csv/ そのものが読めない
        m.setattr(rm, "pending_files", lambda *a, **k: (_ for _ in ()).throw(PermissionError("読めない")))
        logs.clear()
        assert rm.auto_merge(raw, csv_dir, logs.append) == [] and "自動統合を飛ばします（PermissionError: 読めない）" in logs[0]
    with monkeypatch.context() as m:                                    # 統合先（全場_*.csv）が読めない
        real = rm.read_csv_any
        m.setattr(rm, "read_csv_any", lambda p, *a, **k: (_ for _ in ()).throw(ValueError("壊れている"))
                  if Path(p).parent == csv_dir else real(p, *a, **k))
        logs.clear()
        assert rm.auto_merge(raw, csv_dir, logs.append) == []
        assert logs[-1].startswith("[WARN] raw_csv/ の自動統合に失敗しました（ValueError: 壊れている）")
    assert (csv_dir / "全場_タイムM.csv").read_bytes() == kept and (raw / "追加_タイムM.csv").exists()
    # 統合のボタン（/ingest）と同じロック: ほかの統合が動いているあいだは待つ
    from shisu.ingest import web
    assert web.RAW_LOCK is rm.MERGE_LOCK
    import threading
    done = []
    with rm.MERGE_LOCK:
        t = threading.Thread(target=lambda: done.append(rm.auto_merge(raw, csv_dir, lambda _m: None)))
        t.start()
        t.join(timeout=0.5)
        assert t.is_alive() and (raw / "追加_タイムM.csv").exists()
    t.join(timeout=30)
    assert done and len(done[0]) == 1 and not (raw / "追加_タイムM.csv").exists()


def test_default_raw_dir_sits_next_to_the_csv_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("SHISU_BASE_DIR", str(tmp_path / "base"))
    assert rm.default_raw_dir() == tmp_path / "base" / "raw_csv"
    assert rm.default_raw_dir(tmp_path / "base" / "csv_files") == tmp_path / "base" / "raw_csv"
    assert rm.default_raw_dir(tmp_path / "trial" / "csv") == tmp_path / "trial" / "raw_csv"       # 試しの場所では、その隣


def test_auto_merge_looks_again_after_waiting_for_the_lock(tmp_path):
    """ほかの統合（ボタン）を待っているあいだにファイルが統合済みになったら、何もしない・何も出さない（待つ前の一覧で
    統合しようとしない。検証の指摘）。"""
    import threading
    csv_dir, raw = tmp_path / "csv_files", tmp_path / "raw_csv"
    _write(rows(2025), csv_dir / "全場_タイムM.csv")
    _write(rows(2026), raw / "先週_タイムM.csv")
    logs, out = [], []
    rm.MERGE_LOCK.acquire()
    try:
        t = threading.Thread(target=lambda: out.append(rm.auto_merge(raw, csv_dir, logs.append)))
        t.start()
        t.join(0.3)
        assert t.is_alive()                                                          # 待っている
        (raw / "merged_done").mkdir()
        (raw / "先週_タイムM.csv").rename(raw / "merged_done" / "先週_タイムM.csv")      # ボタンのほうが統合して移した
    finally:
        rm.MERGE_LOCK.release()
    t.join(10)
    assert not t.is_alive() and out == [[]] and logs == []


def test_web_merge_button_is_refused_while_another_merge_runs(client, tmp_path):
    _write(rows(2025), tmp_path / "raw_csv" / "タイム_置いた.csv")
    with rm.MERGE_LOCK:                                                 # 自動統合が動いているつもり
        r = client.post("/ingest/raw_merge", data={"raw_pick": ["タイム_置いた.csv"]}, content_type="multipart/form-data")
        assert r.status_code == 409 and "ほかの統合を実行中" in r.get_data(as_text=True)
    assert (tmp_path / "raw_csv" / "タイム_置いた.csv").exists()
    r = client.post("/ingest/raw_merge", data={"raw_pick": ["タイム_置いた.csv"]}, content_type="multipart/form-data")
    assert r.status_code == 200 and not (tmp_path / "raw_csv" / "タイム_置いた.csv").exists()
    assert "このボタンを押さなくても" in client.get("/ingest").get_data(as_text=True)

