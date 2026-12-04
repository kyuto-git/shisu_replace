"""照合（entries_xjoin_*）の一括照合と、/entries/hits・/entries/wedge・/entries/wedge.csv の SQLite 側の絞り込み・集計
（2026-12-02〜）が、従来の経路と1行も違わないことの回帰テスト。

従来の経路（突き合わせの基準）:
  ・その場照合 matching.match_entry_row（候補1つにつき ORDER BY 複勝率_val DESC, 連対率_val DESC LIMIT 50 の SELECT）
  ・画面の「全行を読んで Python で絞る・並べる」経路（app.XJOIN_SQL = False）
新しい経路:
  ・build_db.insert_hits（候補をまとまりごとに一時テーブルへ入れて一括 JOIN。成績表の写しを作る経路も）
  ・app の SQL の絞り込み（hit_cat・low_tail_cat）・GROUP BY の要約・ORDER BY … LIMIT・CSV のストリーミング
成績表（unified_all）は、同点（複勝率_val・連対率_val が同じ行）・値なし・低い WEDGE・51行以上当たるキー・同じ集計表の
重複行・4区分と条件特化ヒットの全部が出るように書き換えてから照合する。
"""
import itertools
import json
import re
import shutil
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))
import synth  # noqa: E402

TABLE = "entries_merged_hensachi"
XJOIN = "entries_xjoin_merged_hensachi"
INDICATORS = ("SAV", "ZI", "先行", "瞬発")        # 先行 ⇔ 瞬発 は負の相関の組（tradeoff_keshi）
YEAR = ["--wedge-min-year-count", "2"]


@pytest.fixture(scope="module")
def monkeypatch_module():
    mp = pytest.MonkeyPatch()
    yield mp
    mp.undo()


def _entries(b: Path) -> None:
    """出馬表2本（_1: SAV・ZI、_2: 先行力・瞬発力）。"""
    e1, e2 = synth.entries_frames()
    e2 = e2.drop(columns=["マイニング値", "マイニング順位"]).copy()
    vals = [30 + (i * 17) % 61 for i in range(len(e2))]
    e2["瞬発力"] = [str(v) for v in vals]
    key = e2["レースID(新)"].str.slice(0, 16)
    import pandas as pd
    e2["指数順位2"] = pd.Series(vals, index=e2.index).groupby(key).rank(method="min", ascending=False).astype(int).astype(str)
    synth.write_cp932(e1, b / "entries_in" / "shisu_20260531_1.csv")
    synth.write_cp932(e2, b / "entries_in" / "shisu_20260531_2.csv")


# 成績の型（件数, 勝率_val, 連対率_val, 複勝率_val, 掲示板率_val, 単勝回収値, 複勝回収値, 単勝適正回収値, WEDGE, adjusted_WEDGE）。
# 種類を少なくして同点を多くする。区分（絶対軸・軸候補・相手候補・消し候補・区分なし）と値なしの全部が出るように
PALETTE = [
    (25, 45.0, 85.0, 88.0, 95.0, 120.0, 130.0, 110.0, 1.21, 1.18),      # 絶対軸
    (25, 45.0, 85.0, 88.0, 95.0, 120.0, 130.0, 110.0, 1.21, None),      # 同じ成績で adjusted_WEDGE なし
    (22, 20.0, 62.0, 82.0, 92.0, 80.0, 85.0, 70.0, 0.93, 0.95),         # 軸候補（回収値 100 未満 ＝ 過剰人気カットの対象）
    (22, 20.0, 62.0, 82.0, 92.0, 80.0, 105.0, 70.0, 0.93, 0.91),        # 軸候補（回収値 100 以上）
    (40, 15.0, 52.0, 62.0, 72.0, 70.0, 90.0, 60.0, 0.71, 0.70),         # 相手候補
    (40, 15.0, 52.0, 62.0, 72.0, 70.0, 130.0, 60.0, 0.71, 0.70),        # 相手候補（回収値 100 以上）
    (30, 1.0, 2.0, 3.0, 8.0, 10.0, 20.0, 15.0, 0.12, 0.10),             # 消し候補（全モード共通）
    (30, 4.0, 9.0, 15.0, 30.0, 40.0, 50.0, 45.0, 0.30, 0.28),           # 2〜10倍未満だけの消し候補
    (30, 4.0, 9.0, 15.0, 30.0, 40.0, 50.0, 45.0, None, None),           # 同じで WEDGE なし
    (12, 8.0, 20.0, 30.0, 45.0, 60.0, 70.0, 65.0, 0.48, 0.47),          # 区分なし（低い WEDGE）
    (12, 8.0, 20.0, 30.0, 45.0, 60.0, 70.0, 65.0, 0.48, 0.52),
    (55, 10.0, 25.0, 38.0, 55.0, 95.0, 96.0, 90.0, 0.62, None),         # 区分なし
    (55, None, None, None, None, None, None, None, None, None),         # 率が全部なし
    (33, 12.0, 30.0, 55.0, 60.0, 210.0, 220.0, 205.0, 0.85, 0.80),      # 高回収率（2〜10倍未満・10〜50倍では軸候補）
]
STAT_SET = ("件数", "勝率_val", "連対率_val", "複勝率_val", "掲示板率_val", "単勝回収値", "複勝回収値", "単勝適正回収値",
            "WEDGE", "adjusted_WEDGE")


def _mutate_unified(db: Path) -> None:
    """成績表を、同点・値なし・全区分が出る形に書き換える。51行以上当たるキーと、同じ集計表の重複行も足す。"""
    con = sqlite3.connect(db)
    rows = con.execute('SELECT rowid, "結合データ", "family", "indicator", "odds_mode" FROM unified_all ORDER BY rowid').fetchall()
    sets = ", ".join(f'"{c}" = ?' for c in STAT_SET)
    con.executemany(f"UPDATE unified_all SET {sets} WHERE rowid = ?",
                    [PALETTE[(rid * 7 + len(key) + len(fam)) % len(PALETTE)] + (rid,) for rid, key, fam, _ind, _m in rows])
    cols = [r[1] for r in con.execute("PRAGMA table_info(unified_all)")]
    sel = ", ".join(f'"{c}"' for c in cols)
    # 出馬表の馬に当たるキー（今の照合結果から）を少し選んで、
    hot = con.execute(f'SELECT DISTINCT key, family, base FROM "{XJOIN}" ORDER BY key, family, base').fetchall()
    assert len(hot) > 200
    picked = hot[::max(1, len(hot) // 12)][:12]
    for n, (key, fam, base) in enumerate(picked):
        src = con.execute(f'SELECT {sel} FROM unified_all WHERE "結合データ" = ? AND "family" = ? AND "indicator" = ? '
                          "ORDER BY rowid LIMIT 1", (key, fam, base)).fetchone()
        one = dict(zip(cols, src))
        if n % 3 == 0:        # 51行以上（60行ぶん足す）。複勝率_val・連対率_val は3通りだけ ＝ 50行目の境目に同点がまたがる
            for k in range(60):
                p = PALETTE[(k % 3) * 2]
                row = {**one, **dict(zip(STAT_SET, p)), "テーブル名": f"{one['テーブル名']}__x{k:02d}", "region": f"追加{k % 4}"}
                con.execute(f"INSERT INTO unified_all ({sel}) VALUES ({', '.join('?' * len(cols))})", [row[c] for c in cols])
        elif n % 3 == 1:      # 同じ集計表（テーブル名）の行をもう1行（照合結果では1行だけにする）
            con.execute(f"INSERT INTO unified_all ({sel}) VALUES ({', '.join('?' * len(cols))})", [one[c] for c in cols])
        else:                 # 複勝率_val が値なしの行と同点の行
            for k in range(4):
                row = {**one, "複勝率_val": None, "連対率_val": None if k % 2 else 30.0,
                       "テーブル名": f"{one['テーブル名']}__n{k}", "region": "値なし"}
                con.execute(f"INSERT INTO unified_all ({sel}) VALUES ({', '.join('?' * len(cols))})", [row[c] for c in cols])
    con.commit()
    con.close()


@pytest.fixture(scope="module")
def xdb(tmp_path_factory, monkeypatch_module):
    """全段を通した DB（成績表を書き換えてから、照合結果を作り直してある）。戻り値: 作業フォルダ。"""
    import aggregate_stats_ver2 as agg
    import build_db
    import calc_entry_hensachi as calc
    import replace_csv_ver3
    from shisu import families as F
    b = tmp_path_factory.mktemp("xjoin_sql")
    monkeypatch_module.setenv("SHISU_BASE_DIR", str(b))
    monkeypatch_module.setenv("NOTES_PATH", str(b / "condition_notes.json"))
    for k in ("DB_PATH", "SHISU_EXT_DIR", "SHISU_XJOIN_EXTRACT", "SHISU_XJOIN_CHUNK", "SHISU_FAMILIES_FILE"):
        monkeypatch_module.delenv(k, raising=False)
    F.reset()
    synth.make_history(b, indicators=INDICATORS)
    _entries(b)
    assert replace_csv_ver3.main(["--clean", "--no-ext"]) == 0
    assert agg.main(["--clean", "--no-compact", *YEAR]) == 0
    assert calc.main(["--merge-one", "--no-ext", "--no-past-perf"]) == 0
    assert build_db.main(["--fresh"]) == 0
    _mutate_unified(b / "racing.db")
    assert build_db.main(["--entries-only"]) == 0
    yield b
    F.reset()


def _copy(xdb: Path, tmp: Path) -> Path:
    with sqlite3.connect(xdb / "racing.db") as con:
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    tmp.mkdir(parents=True, exist_ok=True)
    shutil.copy(xdb / "racing.db", tmp / "racing.db")
    return tmp / "racing.db"


def _entry_rows(con) -> tuple[list[str], list[dict]]:
    cur = con.execute(f'SELECT * FROM "{TABLE}"')
    names = [d[0] for d in cur.description]
    return names, [dict(zip(names, r)) for r in cur.fetchall()]


def _oracle(con, rows: list[dict], bases: list[str]) -> list[tuple]:
    """従来の照合: 1頭ずつ・候補1つにつき1回の SELECT（その場照合と同じ関数）。同じ馬・指数・family・キー・集計表の行は最初の1行。"""
    from shisu import matching as M
    out, seen = [], set()
    for row in rows:
        for h in M.match_entry_row(con, row, bases, TABLE):
            ident = (h["レースID(新/馬番無)"], h["馬番"], h["base"], h["family"], h["key"], h["テーブル名"])
            if ident in seen:
                continue
            seen.add(ident)
            out.append(tuple(h[c] for c in M.HIT_COLUMNS))
    return out


def _stored(con, where: str = "", params=()) -> list[tuple]:
    from shisu import matching as M
    sel = ", ".join(f'"{c}"' for c in M.HIT_COLUMNS)
    return con.execute(f'SELECT {sel} FROM "{XJOIN}" {where} ORDER BY rowid', params).fetchall()


def _sync(con) -> None:
    from shisu import families as F
    F.set_active(F.load_from_db(con), "db")


# ---------------------------------------------------------------- 照合（build_db）
def test_batch_xjoin_equals_per_key_matching_row_for_row(xdb):
    """一括照合で作った照合結果は、従来の「候補1つにつき1回の SELECT（LIMIT 50）」と同じ行・同じ順。
    区分の列は、画面の判定（hit_category・low_tail_category）と同じ。"""
    import app as am
    from shisu import matching as M
    con = sqlite3.connect(xdb / "racing.db")
    _sync(con)
    names, rows = _entry_rows(con)
    bases = M.match_bases(names)
    assert set(bases) == set(INDICATORS)
    want = _oracle(con, rows, bases)
    got = _stored(con)
    assert got == want and len(got) > 20000
    # 突き合わせに意味があること: 51行以上当たって切られた候補・同点・値なし・重複行（1行にした）が入っている
    per = {}
    for t in got:
        d = dict(zip(M.HIT_COLUMNS, t))
        per.setdefault((d["馬番"], d["レースID(新/馬番無)"], d["base"], d["family"], d["key"]), []).append(d)
    assert max(len(v) for v in per.values()) == M.DEFAULT_LIMIT
    full = [v for v in per.values() if len(v) == M.DEFAULT_LIMIT]
    assert full and all(len({(d["複勝率_val"], d["連対率_val"]) for d in v}) <= 3 for v in full)      # 境目は同点の中
    assert any(d["複勝率_val"] is None for v in per.values() for d in v)
    raw = sum(len(M.match_entry_row(con, r, bases, TABLE)) for r in rows)
    assert raw > len(got)                                                # 重複行があった（従来の照合は2行書いていた）
    ident = 'SELECT COUNT(*) FROM (SELECT 1 FROM "{x}" GROUP BY "レースID(新/馬番無)", "馬番", base, family, key, "テーブル名")'
    assert con.execute(ident.format(x=XJOIN)).fetchone()[0] == len(got)                               # 一意
    # 区分の列
    cur = con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid')
    cols = [d[0] for d in cur.description]
    assert cols == list(M.XJOIN_COLUMNS)
    cats, lows = set(), set()
    for r in cur:
        h = dict(zip(cols, r))
        assert h["hit_cat"] == (am.hit_category(h) or "") and h["low_tail_cat"] == (am.low_tail_category(h) or "")
        cats.add(h["hit_cat"])
        lows.add(h["low_tail_cat"])
    assert cats == {"", "abs", "axis", "opp", "keshi"} and lows == {"", "abs", "axis"}
    # 索引（区分の絞り込み用・馬 × 指数の集計用）
    idx = {r[0]: r[1] for r in con.execute("SELECT name, sql FROM sqlite_master WHERE type = 'index' AND tbl_name = ?", (XJOIN,))}
    assert '("レースID(新/馬番無)", "hit_cat", "low_tail_cat")' in idx["idx_" + XJOIN + "_cat"]
    assert '("レースID(新/馬番無)", "odds_mode", "base", "馬番"' in idx["idx_" + XJOIN + "_wedge"]
    con.close()


@pytest.mark.parametrize("mode", ["chunk1", "chunk50", "extract", "extract_chunk7"])
def test_batch_xjoin_is_the_same_for_any_chunk_size_and_with_the_extract(xdb, tmp_path, monkeypatch, mode, capsys):
    """まとまりの大きさ（1候補ずつ・50件ずつ）を変えても、成績表の写しを作ってから照合しても、行の順まで同じ。"""
    import build_db
    db = _copy(xdb, tmp_path)
    with sqlite3.connect(xdb / "racing.db") as con:
        want = con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall()
    monkeypatch.setattr(build_db, "XJOIN_BATCH", 13)
    if "extract" in mode:
        monkeypatch.setenv("SHISU_XJOIN_EXTRACT", "1")
    monkeypatch.setenv("SHISU_XJOIN_CHUNK", {"chunk1": "1", "chunk50": "50", "extract": "200000", "extract_chunk7": "7"}[mode])
    capsys.readouterr()
    assert build_db.main(["--entries-only", "--db-path", str(db)]) == 0
    log = capsys.readouterr().out
    assert ("成績表の行" in log) == ("extract" in mode)
    with sqlite3.connect(db) as con:
        assert con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall() == want
        assert not con.execute("SELECT name FROM sqlite_temp_master").fetchall()


def test_match_chunk_follows_the_per_key_query_on_ties_nulls_and_the_limit(tmp_path):
    """match_chunk（一括 JOIN）の1候補ぶんの行は、matching.query_hit_rows（ORDER BY 複勝率_val DESC, 連対率_val DESC LIMIT 50）と
    同じ行・同じ順: 同点は成績表の行の順・値なしは最後・51行目からは切る。成績表の写し（一時ファイルの xjx.xj_ext）に対しても同じ。"""
    import build_db
    from shisu import matching as M
    con = sqlite3.connect(tmp_path / "u.db")
    build_db._create_unified(con, M.UNIFIED)
    build_db._create_unified_indexes(con)
    cols = [r[1] for r in con.execute(f"PRAGMA table_info({M.UNIFIED})")]
    marks = ", ".join("?" * len(cols))
    n = 0

    def add(key, fam, ind, fv, rv, cnt=30):
        nonlocal n
        n += 1
        row = dict.fromkeys(cols)
        row.update({"結合データ": key, "family": fam, "indicator": ind, "odds_mode": ("normal", "odds10u")[n % 2],
                    "rank_scheme": "", "region": f"r{n}", "テーブル名": f"t{n:04d}", "件数": cnt, "複勝率_val": fv,
                    "連対率_val": rv, "勝率_val": 10.0, "掲示板率_val": 50.0, "WEDGE": 0.5, "複勝回収値": 80.0, "単勝適正回収値": 70.0})
        con.execute(f"INSERT INTO {M.UNIFIED} VALUES ({marks})", [row[c] for c in cols])

    for k in range(130):                        # 130行: 複勝率_val は 4通り＋値なし、連対率_val は 3通り＋値なし（順に入れない）
        add("A×1位", "normal", "SAV", (None, 40.0, 60.0, 60.0, 20.0)[(k * 7) % 5], (None, 30.0, 10.0, 30.0)[(k * 3) % 4])
    for k in range(50):
        add("B×1位", "normal", "SAV", 50.0, 20.0)               # ちょうど 50行・全部同点
    for k in range(51):
        add("C×1位", "normal", "SAV", 50.0, 20.0)               # 51行・全部同点 → 先に入れた50行
    for k in range(3):
        add("A×1位", "normal", "ZI", 10.0 * k, 5.0)             # 指数だけ違う
        add("A×1位", "rankB", "SAV", 10.0 * k, 5.0)             # family だけ違う
    add("A×1位×", "normal", "SAV", 99.0, 99.0)                  # 前方一致では当たらない
    con.commit()
    cands = sorted({("A×1位", "normal", "SAV"), ("B×1位", "normal", "SAV"), ("C×1位", "normal", "SAV"), ("A×1位", "normal", "ZI"),
                    ("A×1位", "rankB", "SAV"), ("無い×キー", "normal", "SAV"), ("A×1位", "normal", "無い指数")})
    want = {i: [tuple(r) for r in M.query_hit_rows(con, k, f, b)] for i, (k, f, b) in enumerate(cands)}
    want = {i: v for i, v in want.items() if v}
    assert sorted(len(v) for v in want.values()) == [3, 3, 50, 50, 50]
    con.execute(f"CREATE TEMP TABLE {build_db.XJ_WANT} (cid INTEGER PRIMARY KEY, k TEXT, f TEXT, i TEXT)")
    got = build_db.match_chunk(con, cands)
    src = len(M.META_COLUMNS) + len(M.STAT_COLUMNS)
    assert {i: [t[:src] for t in v] for i, v in got.items()} == want
    for i, v in got.items():                    # 区分の2列は、行の値から
        for t in v:
            h = dict(zip(M.META_COLUMNS + M.STAT_COLUMNS, t[:src]), key=cands[i][0])
            assert t[src:] == M.hit_cats(h)
    assert build_db.match_chunk(con, cands, limit=2) == {i: v[:2] for i, v in got.items()}
    # 成績表の写しに対しても同じ（行の番号をそのまま持つので、同点の並びも同じ）
    rows = [{"芝・ダ": "芝", "SAV_順位": "1", "SAV_偏差値": "60", "SAV_偏差値帯": "51~60"}]
    real = build_db.entry_candidates
    ext = build_db.XjoinTempDB(con)
    try:
        build_db.entry_candidates = lambda row, bases, fams: iter([(b, f, k) for k, f, b in cands])
        assert build_db.build_extract(con, rows, ["SAV"], ("normal",), log=lambda m: None, ext=ext) is True
    finally:
        build_db.entry_candidates = real
    path = ext.path
    assert Path(path).exists() and [r[1] for r in con.execute("PRAGMA database_list")][-1] == build_db.XJ_SCHEMA
    x = f"{build_db.XJ_SCHEMA}.{build_db.XJ_EXT}"
    assert con.execute(f"SELECT COUNT(*) FROM {x}").fetchone()[0] == 130 + 50 + 51 + 6
    assert build_db.match_chunk(con, cands, x, True) == got
    ext.close()
    assert not Path(path).exists() and build_db.XJ_SCHEMA not in [r[1] for r in con.execute("PRAGMA database_list")]
    # 索引だけで行の番号を集める（行の本体を読まない）: 候補の表を順に読み、成績表は照合の索引で引く
    plan = " ".join(r[3] for r in con.execute(
        f'EXPLAIN QUERY PLAN SELECT s.rowid FROM temp.{build_db.XJ_WANT} c CROSS JOIN {M.UNIFIED} s '
        'ON s."結合データ" = c.k AND s."family" = c.f AND s."indicator" = c.i'))
    assert "COVERING INDEX idx_unified_match" in plan
    con.close()


def test_build_extract_is_skipped_when_it_would_not_fit(xdb, tmp_path, monkeypatch, capsys):
    """成績表の写しは、一時ファイルの置き場所の空きが足りなそうなら作らない（直接引く。結果は同じ）。
    既定（auto）では、小さい成績表には作らない。SHISU_XJOIN_EXTRACT=0 でも作らない。"""
    import build_db
    db = _copy(xdb, tmp_path)
    with sqlite3.connect(xdb / "racing.db") as con:
        want = con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall()
        n_unified = con.execute("SELECT MAX(rowid) FROM unified_all").fetchone()[0]
        assert build_db.use_extract(con) is False and n_unified < build_db.XJOIN_EXTRACT_MIN_ROWS
        monkeypatch.setattr(build_db, "XJOIN_EXTRACT_MIN_ROWS", n_unified)
        assert build_db.use_extract(con) is True
        monkeypatch.setenv("SHISU_XJOIN_EXTRACT", "0")
        assert build_db.use_extract(con) is False
    monkeypatch.setenv("SHISU_XJOIN_EXTRACT", "1")
    monkeypatch.setattr(build_db, "_temp_free", lambda: 1000)
    capsys.readouterr()
    assert build_db.main(["--entries-only", "--db-path", str(db)]) == 0
    log = capsys.readouterr().out
    assert "[WARN]" in log and "写しを作らずに unified_all を直接引きます" in log and "写しました" not in log
    with sqlite3.connect(db) as con:
        assert con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall() == want


def test_duplicate_horse_rows_and_partial_refresh_stay_unique(xdb, tmp_path):
    """出馬表に同じ馬（レース・馬番）が2行あっても、照合結果の (レース, 馬番, 指数, family, キー, 集計表) は1行だけ
    （画面の dedupe_hits と同じ: 最初の1行）。一部の指数だけの作り直し（refresh_xjoin）も一括照合で、全部の照合と同じ。"""
    import build_db
    from shisu import matching as M
    db = _copy(xdb, tmp_path)
    con = sqlite3.connect(db)
    _sync(con)
    con.execute(f'INSERT INTO "{TABLE}" SELECT * FROM "{TABLE}" WHERE rowid IN (2, 7)')        # 同じ馬をもう1行ずつ
    con.commit()
    names, rows = _entry_rows(con)
    bases = M.match_bases(names)
    con.execute("BEGIN")
    build_db.build_xjoin(con, TABLE)
    con.commit()
    want = _oracle(con, rows, bases)
    got = _stored(con)
    assert got == want
    raw = sum(len(M.match_entry_row(con, r, bases, TABLE)) for r in rows)
    with sqlite3.connect(xdb / "racing.db") as c0:
        base_rows = c0.execute(f'SELECT COUNT(*) FROM "{XJOIN}"').fetchone()[0]
    assert len(got) == base_rows and raw > len(got) + 1000           # 足した2行ぶんは1行も増えない（従来の照合は増えた）
    # 一部の指数だけの作り直し: その指数の行を消して、一括照合で入れ直す → 行の集まりは全部の照合と同じ
    before_other = _stored(con, "WHERE base NOT IN ('SAV', '先行')")
    con.execute("BEGIN")
    meta = build_db.refresh_xjoin(con, TABLE, ["SAV", "先行"])
    con.commit()
    assert meta is not None and meta["n_rows"] == len(got)
    assert _stored(con, "WHERE base NOT IN ('SAV', '先行')") == before_other
    assert sorted(_stored(con), key=repr) == sorted(want, key=repr)
    assert _stored(con, "WHERE base IN ('SAV', '先行')") == [t for t in want if t[M.HIT_COLUMNS.index("base")] in ("SAV", "先行")]
    cur = con.execute(f'SELECT * FROM "{XJOIN}" WHERE base IN (\'SAV\', \'先行\')')
    cols = [d[0] for d in cur.description]
    for r in cur.fetchall():
        h = dict(zip(cols, r))
        assert (h["hit_cat"], h["low_tail_cat"]) == M.hit_cats(h)
    # 前の版の形（区分の列が無い照合結果）は、一部の作り直しをしない（全部作り直す）
    sel = ", ".join(f'"{c}"' for c in M.HIT_COLUMNS)
    con.execute(f'CREATE TABLE old_x AS SELECT {sel} FROM "{XJOIN}"')
    con.execute(f'DROP TABLE "{XJOIN}"')
    con.execute(f'ALTER TABLE old_x RENAME TO "{XJOIN}"')
    con.commit()
    assert build_db.refresh_xjoin(con, TABLE, ["SAV"]) is None
    con.close()


def test_partial_refresh_is_blocked_when_the_rules_changed(xdb, tmp_path, monkeypatch, capsys):
    """区分の判定規則（classify の定数）を変えたあとの --indicators は、一部の作り直しにしない（ほかの指数の行の区分も付け直す）。"""
    import build_db
    from shisu import classify
    db = _copy(xdb, tmp_path)
    capsys.readouterr()
    assert build_db.main(["--entries-only", "--indicators", "SAV", "--db-path", str(db)]) == 0
    assert "SAV の行だけ作り直しました" in capsys.readouterr().out
    monkeypatch.setattr(classify, "AX_CNT", classify.AX_CNT + 3)
    assert build_db.main(["--entries-only", "--indicators", "SAV", "--db-path", str(db)]) == 0
    log = capsys.readouterr().out
    assert "区分の判定規則" in log and "全部の指数を照合し直します" in log and "行だけ作り直しました" not in log
    import app as am
    with sqlite3.connect(db) as con:
        con.row_factory = sqlite3.Row
        for r in con.execute(f'SELECT * FROM "{XJOIN}" WHERE "件数" = 22 LIMIT 500'):      # 22件の軸候補は、基準を上げたので区分なし
            h = dict(r)
            assert h["hit_cat"] == (am.hit_category(h) or "") and h["hit_cat"] != "axis"


def test_rules_digest_follows_the_classify_code_not_only_its_constants(xdb, tmp_path, monkeypatch, capsys):
    """定数を変えずに判定の式（shisu/classify.py・hit_record・hit_cats）だけを変えたときも、照合結果の区分の列は「古い」と
    見なす: 画面は区分の列で絞らず全行を読み、--indicators は全部の照合に切り替わる（区分の付く行を読み落とさない）。"""
    import build_db
    from shisu import matching as M
    src = M._rules_source()
    assert "def classify(" in src and "def hit_cats(" in src and "def hit_record(" in src
    before = M.rules_digest()
    monkeypatch.setattr(M, "_rules_source", lambda: src + "\n# 式だけを変えた")
    assert M.rules_digest() != before
    monkeypatch.setattr(M, "_rules_source", lambda: "")          # ソースが読めない環境でも、定数のハッシュは使える
    assert M.rules_digest() != before and M.rules_digest() == M.rules_digest()
    monkeypatch.setattr(M, "_rules_source", lambda: src + "\n# 式だけを変えた")
    db = _copy(xdb, tmp_path)
    import app as am
    monkeypatch.setattr(am, "DB_PATH", str(db))
    with sqlite3.connect(db) as con:
        con.row_factory = sqlite3.Row
        st = am.xjoin_state(con, TABLE)
        assert st["fast"] and not st["cats_ok"]
    capsys.readouterr()
    assert build_db.main(["--entries-only", "--indicators", "SAV", "--db-path", str(db)]) == 0
    log = capsys.readouterr().out
    assert "区分の判定規則" in log and "全部の指数を照合し直します" in log
    with sqlite3.connect(db) as con:
        con.row_factory = sqlite3.Row
        assert am.xjoin_state(con, TABLE)["cats_ok"]


# ---------------------------------------------------------------- 画面（app）
def _client(monkeypatch, db: Path):
    import app as am
    monkeypatch.setattr(am, "DB_PATH", str(db))
    return am, am.app.test_client()


def _rids(db: Path) -> list[str]:
    with sqlite3.connect(db) as con:
        return [r[0] for r in con.execute(f'SELECT DISTINCT "レースID(新/馬番無)" FROM "{TABLE}" ORDER BY 1')]


def _get(c, url: str, **params):
    r = c.get(url, query_string=params)
    assert r.status_code == 200, (url, params, r.status_code)
    return r.data


def test_hits_page_reads_only_the_categorised_rows_and_shows_the_same_page(xdb, monkeypatch):
    """/entries/hits: 区分のある行だけを SQL で取り出す経路の HTML は、1レースの全行を読む経路と1バイトも違わない
    （過剰人気カット ON/OFF・指数クロスの絞り込み・負の相関の除外・条件特化ヒットを含む）。"""
    am, c = _client(monkeypatch, xdb / "racing.db")
    real = am.collect_hits
    seen: dict[bool, list[int]] = {True: [], False: []}

    def spy(con, table, rows, **k):
        hits, path = real(con, table, rows, **k)
        seen[am.XJOIN_SQL].append(len(hits))
        assert path == "xjoin"
        return hits, path
    monkeypatch.setattr(am, "collect_hits", spy)
    variants = [{}, {"cut_low_10u": "0"}, {"xmin": "1"}, {"xa": "SAV", "xb": "先行", "xonly": "1"}, {"xmin": "3", "cut_low_10u": "0"}]
    seen_text = ""
    for rid in _rids(xdb / "racing.db"):
        for v in variants:
            monkeypatch.setattr(am, "XJOIN_SQL", True)
            fast = _get(c, "/entries/hits", table=TABLE, rid=rid, **v)
            monkeypatch.setattr(am, "XJOIN_SQL", False)
            full = _get(c, "/entries/hits", table=TABLE, rid=rid, **v)
            assert fast == full, (rid, v)
            seen_text += fast.decode("utf-8")
    assert seen[True] and all(a < b for a, b in zip(seen[True], seen[False]))      # 読んだ行は少ない（区分のある行だけ）
    # 突き合わせに意味があること: 4区分・条件特化ヒット・過剰人気カット・負の相関の除外・冗長な通常の除外が出ている
    for word in ("絶対軸", "軸候補", "相手候補", "消し候補", "条件特化ヒット", "過剰人気カット", "負の相関にある指数の軸ヒットにより除外した消し候補"):
        assert word in seen_text, word
    assert re.search(r"冗長な「通常」|通常.{0,40}省", seen_text)


def test_fast_hits_rows_are_exactly_the_rows_the_page_functions_use(xdb, monkeypatch):
    """SQL で取り出した行（hit_cat・low_tail_cat が空でない行）は、全行のうち classify_hits・special_hits が使う行と同じ集まり・同じ順。
    その場照合（照合結果のテーブルが無いとき）の結果とも、区分ごとの行が同じ。"""
    am, _c = _client(monkeypatch, xdb / "racing.db")
    from shisu import matching as M

    def strip(h):
        return {k: v for k, v in h.items() if k in M.HIT_COLUMNS or k.startswith("_")}

    def members(rows):
        return [{**strip(r), "_members": [{**m, "h": strip(m["h"])} for m in r["_members"]]} for r in rows]
    trade = 0
    for rid in _rids(xdb / "racing.db"):
        with am.connect() as con:
            race = am._race_rows(con, TABLE, rid)
            monkeypatch.setattr(am, "XJOIN_SQL", True)
            fast, p1 = am.collect_hits(con, TABLE, race, cats_only=True)
            monkeypatch.setattr(am, "XJOIN_SQL", False)
            full, p2 = am.collect_hits(con, TABLE, race, cats_only=True)
            everything, _ = am.collect_hits(con, TABLE, race)
            bases = M.match_bases(race[0].keys())
            fly = [h for r in race for h in M.match_entry_row(con, r, bases, TABLE)]
        assert p1 == p2 == "xjoin" and full == everything
        used = [h for h in full if am.hit_category(h) or am.low_tail_category(h)]
        assert fast == used and 0 < len(fast) < len(full)
        for cut in (True, False):
            i1, i2, i3 = {}, {}, {}
            b1, b2, b3 = am.classify_hits(fast, i1, cut_low=cut), am.classify_hits(full, i2, cut_low=cut), am.classify_hits(fly, i3, cut_low=cut)
            assert b1 == b2 and i1 == i2 and i1 == i3
            assert {k: [strip(h) for h in v] for k, v in b1.items()} == {k: [strip(h) for h in v] for k, v in b3.items()}
            trade += i1["tradeoff"]
            s1, s2, s3 = (am.special_hits(x, cut, {}) for x in (fast, full, fly))
            assert s1 == s2 and members(s1) == members(s3) and s1
            assert am.axis_cross(race, b1) == am.axis_cross(race, b2) == am.axis_cross(race, b3)
    assert trade > 0                                   # 負の相関の除外（先行 ⇔ 瞬発）が実際に起きている


WEDGE_CASES = [{}] + [{"odds_mode": m} for m in ("all", "odds10u", "odds10_50", "odds50p")]


def test_wedge_page_and_csv_from_sql_equal_the_full_read(xdb, monkeypatch):
    """/entries/wedge・/entries/wedge.csv: SQLite 側の絞り込み・GROUP BY・ORDER BY … LIMIT の結果は、全行を Python に読んで
    絞る・並べる経路と1バイトも違わない（全部の並べ替え × 昇順降順 × オッズ帯・指数・パターン・馬番の絞り込み。
    画面の行数の上限を小さくして、同値の並びの途中で切る）。CSV は全行で、SQL の経路は少しずつ返す。"""
    am, c = _client(monkeypatch, xdb / "racing.db")
    monkeypatch.setattr(am, "WEDGE_VIEW_LIMIT", 137)
    monkeypatch.setattr(am, "WEDGE_CSV_CHUNK", 501)
    rids = _rids(xdb / "racing.db")
    with sqlite3.connect(xdb / "racing.db") as con:
        fams = [r[0] for r in con.execute(f'SELECT family FROM "{XJOIN}" GROUP BY family ORDER BY COUNT(*) DESC LIMIT 4')]
    cases = []
    for sort, sdir in itertools.product(am.WEDGE_SORTS, ("DESC", "ASC")):
        cases.append({"sort": sort, "dir": sdir})
        cases.append({"sort": sort, "dir": sdir, "odds_mode": "all"})
    cases += WEDGE_CASES
    cases += [{"ind": ["SAV"]}, {"ind": ["先行", "瞬発"], "odds_mode": "all", "sort": "件数"}, {"family": fams[:2]},
              {"family": fams, "ind": ["ZI"], "odds_mode": "odds10u", "sort": "WIN", "dir": "ASC"}, {"uma": "3"},
              {"uma": "11", "odds_mode": "all", "sort": "馬番"}, {"uma": "99"}, {"ind": ["無い指数"]}, {"family": ["no_such_family"]},
              {"uma": "3", "ind": ["SAV"], "family": fams[:1], "sort": "EDGE", "dir": "ASC", "odds_mode": "all"}]
    n_csv = 0
    for rid in rids[:2]:
        for case in cases:
            monkeypatch.setattr(am, "XJOIN_SQL", True)
            fast = _get(c, "/entries/wedge", table=TABLE, rid=rid, **case)
            monkeypatch.setattr(am, "XJOIN_SQL", False)
            full = _get(c, "/entries/wedge", table=TABLE, rid=rid, **case)
            assert fast == full, (rid, case)
            if case.get("sort", "adjusted_WEDGE") in ("adjusted_WEDGE", "件数", "馬番") or "family" in case or "uma" in case:
                monkeypatch.setattr(am, "XJOIN_SQL", True)
                r1 = c.get("/entries/wedge.csv", query_string={"table": TABLE, "rid": rid, **case}, buffered=False)
                parts = list(r1.response)                              # 少しずつ返ってくるかたまり
                data = b"".join(parts)
                monkeypatch.setattr(am, "XJOIN_SQL", False)
                r2 = c.get("/entries/wedge.csv", query_string={"table": TABLE, "rid": rid, **case})
                assert r1.status_code == r2.status_code == 200
                assert data == r2.data, (rid, case)
                assert r1.headers["Content-Disposition"] == r2.headers["Content-Disposition"]
                assert data.startswith(b"\xef\xbb\xbf\xe9\xa6\xac")                           # BOM ＋「馬番」
                lines = data.count(b"\r\n")
                assert len(parts) == 1 + (lines - 1) // 501 + 1        # BOM・501行ごと・残り（全行を1つにまとめていない）
                n_csv = max(n_csv, lines)
    assert n_csv > 3000                                                    # 全行（画面の上限より多い）
    # 画面には総件数と上限の行だけ
    monkeypatch.setattr(am, "XJOIN_SQL", True)
    page = _get(c, "/entries/wedge", table=TABLE, rid=rids[0], odds_mode="all").decode("utf-8")
    m = re.search(r"全該当キー（(\d+)行・画面は先頭 (\d+) 行", page)
    assert m and int(m.group(1)) > 3000 and int(m.group(2)) == 137


def test_wedge_matrix_sql_equals_the_python_summary_and_counts_low_wedge_rows(xdb, monkeypatch):
    """馬 × 指数の要約（該当数・adjusted_WEDGE 最大・WEDGE 最大・平均）は、低い WEDGE・値なしの行も含めた全行から。
    SQL の GROUP BY の値は、全行を読む wedge_matrix と同じ（平均は足す順に依らない合計なので、行の並びを変えても同じ）。"""
    am, _c = _client(monkeypatch, xdb / "racing.db")
    import random
    rid = _rids(xdb / "racing.db")[0]
    for odds, inds, uma in (("normal", [], ""), ("all", [], ""), ("odds10u", ["SAV", "瞬発"], ""), ("all", ["ZI"], "5")):
        p = {"table": TABLE, "rid": rid, "legacy": "", "date": "", "odds_mode": odds, "inds": inds, "fams": [], "uma": uma,
             "sort": "adjusted_WEDGE", "dir": "DESC"}
        monkeypatch.setattr(am, "XJOIN_SQL", True)
        race, rows, path, bases, total, matrix = am._wedge_data(dict(p), 50)
        monkeypatch.setattr(am, "XJOIN_SQL", False)
        race2, rows2, path2, bases2, total2, matrix2 = am._wedge_data(dict(p), 50)
        assert (race, rows, bases, total, matrix) == (race2, rows2, bases2, total2, matrix2) and path == path2 == "xjoin"
        with am.connect() as con:
            hits, _ = am.collect_hits(con, TABLE, race)
        mine = am.filter_wedge_hits(hits, odds, inds, [], uma)
        assert total == len(mine) and len(rows) == min(50, total)
        mb = [b for b in bases if not inds or b in inds]
        mr = [r for r in race if not uma or str(r["馬番"]) == uma]
        shuffled = list(mine)
        random.Random(7).shuffle(shuffled)
        assert matrix == am.wedge_matrix(mr, mine, mb) == am.wedge_matrix(mr, shuffled, mb)
        # 別に数える: 該当数は WEDGE に関係なく全行、最大は値のある行から
        for m in matrix:
            for b in mb:
                hs = [h for h in mine if str(h["馬番"]) == m["uma"] and h["base"] == b]
                adj = [h["adjusted_WEDGE"] for h in hs if h["adjusted_WEDGE"] is not None]
                assert m["cells"][b] == {"n": len(hs), "adj": max(adj) if adj else None,
                                         "wedge": max((h["WEDGE"] for h in hs if h["WEDGE"] is not None), default=None)}
        if not uma:
            assert sum(m["n"] for m in matrix) == total and any(h["WEDGE"] is None for h in mine)
            assert any(h["WEDGE"] is not None and h["WEDGE"] < 0.5 for h in mine)


def test_sql_paths_fall_back_for_old_tables_stale_rules_and_too_many_parameters(xdb, tmp_path, monkeypatch):
    """前の版の照合結果（区分の列が無い）・区分の規則が変わったあとの照合結果・照合結果が無い DB でも、画面は同じ中身を出す。
    区分の規則が違えば、hits は区分の列で絞らない（全行を読んで今の規則で判定する）。"""
    from shisu import matching as M
    am, c = _client(monkeypatch, xdb / "racing.db")
    rid = _rids(xdb / "racing.db")[0]
    want_hits = _get(c, "/entries/hits", table=TABLE, rid=rid)
    want_wedge = _get(c, "/entries/wedge", table=TABLE, rid=rid, odds_mode="all", sort="件数")
    want_csv = _get(c, "/entries/wedge.csv", table=TABLE, rid=rid)
    # 1) 区分の規則の記録が今と違う: wedge は SQL のまま（区分は CSV で計算し直す）、hits は全行を読む
    db = _copy(xdb, tmp_path / "stale")
    with sqlite3.connect(db) as con:
        key = "xjoin_of:" + XJOIN
        rec = json.loads(con.execute("SELECT value FROM __build_info__ WHERE key = ?", (key,)).fetchone()[0])
        assert rec["rules"] == M.rules_digest()
        rec["rules"] = "old"
        con.execute("UPDATE __build_info__ SET value = ? WHERE key = ?", (json.dumps(rec), key))
        con.execute(f'UPDATE "{XJOIN}" SET hit_cat = \'\', low_tail_cat = \'\'')          # 前の規則の区分（ここでは全部空）
        con.commit()
    am, c = _client(monkeypatch, db)
    with am.connect() as con:
        st = am.xjoin_state(con, TABLE)
        assert st["fast"] and not st["cats_ok"] and st["idx"] == {"idx_" + XJOIN + s for s in ("_cat", "_wedge")}
    assert _get(c, "/entries/hits", table=TABLE, rid=rid) == want_hits
    assert _get(c, "/entries/wedge", table=TABLE, rid=rid, odds_mode="all", sort="件数") == want_wedge
    assert _get(c, "/entries/wedge.csv", table=TABLE, rid=rid) == want_csv
    # 2) 前の版の形の照合結果（区分の列・新しい索引が無い）
    db = _copy(xdb, tmp_path / "old")
    with sqlite3.connect(db) as con:
        sel = ", ".join(f'"{x}"' for x in M.HIT_COLUMNS)
        con.execute(f'CREATE TABLE old_x AS SELECT {sel} FROM "{XJOIN}" ORDER BY rowid')
        con.execute(f'DROP TABLE "{XJOIN}"')
        con.execute(f'ALTER TABLE old_x RENAME TO "{XJOIN}"')
        con.execute(f'CREATE INDEX "idx_{XJOIN}_race" ON "{XJOIN}"("レースID(新/馬番無)")')
        con.commit()
    am, c = _client(monkeypatch, db)
    with am.connect() as con:
        assert not am.xjoin_state(con, TABLE)["fast"]
    assert _get(c, "/entries/hits", table=TABLE, rid=rid) == want_hits
    assert _get(c, "/entries/wedge", table=TABLE, rid=rid, odds_mode="all", sort="件数") == want_wedge
    assert _get(c, "/entries/wedge.csv", table=TABLE, rid=rid) == want_csv
    # 3) 照合結果が無い（その場照合）: 経路の表示だけが違う
    with sqlite3.connect(db) as con:
        con.execute(f'DROP TABLE "{XJOIN}"')
        con.commit()
    fly = _get(c, "/entries/hits", table=TABLE, rid=rid).decode("utf-8")
    assert "on-the-fly" in fly and fly.replace("on-the-fly", "xjoin") == want_hits.decode("utf-8")
    assert _get(c, "/entries/wedge.csv", table=TABLE, rid=rid) == want_csv
    # 4) SQL に渡す値が多すぎる絞り込みは、全行を読む経路（結果は同じ）
    am, c = _client(monkeypatch, xdb / "racing.db")
    monkeypatch.setattr(am, "XJOIN_SQL_MAX_PARAMS", 3)
    with am.connect() as con:
        race = am._race_rows(con, TABLE, rid)
        p = {"table": TABLE, "inds": ["SAV"], "fams": [], "uma": "", "odds_mode": "normal"}
        assert am._wedge_sql_ok(con, p, race) is None
    assert _get(c, "/entries/wedge", table=TABLE, rid=rid, odds_mode="all", sort="件数") == want_wedge
    # 5) レースが無い・出馬表が無い
    assert "該当レースがありません" in _get(c, "/entries/wedge", table=TABLE, rid="2099010105010101").decode("utf-8")
    assert c.get("/entries/wedge.csv", query_string={"table": "no_such", "rid": rid}).status_code == 302
    assert c.get("/entries/wedge.csv", query_string={"table": TABLE, "rid": "2099010105010101"}).data.count(b"\r\n") == 1


def test_sql_queries_use_the_new_indexes(xdb, monkeypatch):
    """区分の絞り込みは区分の索引で（行の本体を読まずに選ぶ）、馬 × 指数の集計は集計用の索引だけで（行の本体を読まない）。"""
    am, _c = _client(monkeypatch, xdb / "racing.db")
    rid = _rids(xdb / "racing.db")[0]
    with am.connect() as con:
        st = am.xjoin_state(con, TABLE)
        assert st["fast"] and st["cats_ok"]
        plan = " ".join(r[3] for r in con.execute(
            f'EXPLAIN QUERY PLAN SELECT * FROM {am._indexed(st, "_cat")} WHERE "レースID(新/馬番無)" = ? '
            "AND (hit_cat != '' OR low_tail_cat != '') ORDER BY rowid", (rid,)))
        assert f"idx_{XJOIN}_cat" in plan
        am._wedge_functions(con)
        where, params = am._wedge_where(rid, {"odds_mode": "odds10u", "inds": ["SAV"], "fams": [], "uma": "3"})
        adj = am._numexpr("adjusted_WEDGE")
        plan = " ".join(r[3] for r in con.execute(
            f'EXPLAIN QUERY PLAN SELECT {am._UMA_SQL}, "base", COUNT(*), MAX({adj}) FROM {am._indexed(st, "_wedge")} '
            f"WHERE {where} GROUP BY 1, 2", params))
        assert f"COVERING INDEX idx_{XJOIN}_wedge" in plan
        assert con.execute("SELECT shisu_to_int('12a'), shisu_to_int('x'), shisu_to_int(NULL), shisu_to_int(' 5')").fetchone()[:] \
            == (12, 1_000_000, 1_000_000, 1_000_000)
        assert con.execute("SELECT shisu_fsum(v) FROM (SELECT 0.1 AS v UNION ALL SELECT 0.2 UNION ALL SELECT 0.3 "
                           "UNION ALL SELECT NULL UNION ALL SELECT 'x')").fetchone()[0] == 0.6


# ---------------------------------------------------------------- バレル率（2026-12-05〜）
# 1頭（SAV・通常）の adjusted_WEDGE を、境目・値なし・文字・整数を混ぜた値に書き換える（行の数より多い分は値なし）
BARREL_VALUES = [0.80, 0.7999, None, "x", "", 1, 0.95, 0.60, 0.5999, 1.0, 0.9999, 0.65, " 0.85"]
# 決めた馬の、閾値ごとの (分母, 閾値以上)。数の値は 0.80・0.7999・1・0.95・0.60・0.5999・1.0・0.9999・0.65・0.85 の10個
BARREL_WANT = {0.60: (10, 9), 0.65: (10, 8), 0.70: (10, 7), 0.75: (10, 7), 0.80: (10, 6), 0.90: (10, 4), 1.00: (10, 2)}
# SQLite は数と見なさない（REAL の列でも文字・blob のまま残る）が、Python の float() は読める値（手で直した DB でだけ起きる）
ODD_TEXT = ["inf", "Infinity", "1_0", "１.０", "0.9　", b"0.95", "-inf", "nan"]


def _strict_num(v):
    """SQL の _numexpr と同じ見方（数の型だけ。文字・blob は値なし）を、app の関数を使わずに書いたもの。"""
    return v if type(v) in (int, float) and v == v else None


def _barrel_db(xdb: Path, tmp: Path, odd: bool = False) -> tuple[Path, str, str, str, str, list]:
    """照合結果の adjusted_WEDGE に、境目（0.80 ちょうど・0.7999 など）・値なし・文字・整数を混ぜた DB。
    odd=True なら、ほかの行の adjusted_WEDGE・WEDGE に、SQLite は数と見なさないが Python は読める文字・blob も混ぜる。
    戻り値: (DB, レース, 値を決めた馬, 値が全部なしの馬, 値が全部 0.5 の馬, 決めた馬の値（SQLite に入った形）)。"""
    db = _copy(xdb, tmp)
    rid = _rids(db)[0]
    normal = '("odds_mode" = \'normal\' OR "odds_mode" = \'\' OR "odds_mode" IS NULL)'
    sav = f'"レースID(新/馬番無)" = ? AND CAST("馬番" AS TEXT) = ? AND base = \'SAV\' AND {normal}'
    with sqlite3.connect(db) as con:
        counts = con.execute(
            f'SELECT CAST("馬番" AS TEXT), COUNT(*) FROM "{XJOIN}" WHERE "レースID(新/馬番無)" = ? AND base = \'SAV\' AND {normal} '
            'GROUP BY 1 ORDER BY COUNT(*) DESC, 1', (rid,)).fetchall()
        assert len(counts) >= 3 and counts[0][1] >= len(BARREL_VALUES)
        uma, empty, low = counts[0][0], counts[1][0], counts[2][0]
        ids = [r[0] for r in con.execute(f'SELECT rowid FROM "{XJOIN}" WHERE {sav} ORDER BY rowid', (rid, uma))]
        vals = BARREL_VALUES + [None] * (len(ids) - len(BARREL_VALUES))
        con.executemany(f'UPDATE "{XJOIN}" SET adjusted_WEDGE = ? WHERE rowid = ?', list(zip(vals, ids)))
        con.execute(f'UPDATE "{XJOIN}" SET adjusted_WEDGE = CASE WHEN rowid % 2 THEN NULL ELSE \'—\' END WHERE {sav}', (rid, empty))
        con.execute(f'UPDATE "{XJOIN}" SET adjusted_WEDGE = 0.5 WHERE {sav}', (rid, low))
        # 書き換えていない行にも、文字・境目の値を少し混ぜる（ほかの馬・指数・オッズ帯でも同じ数え方になること）
        others = 'NOT (CAST("馬番" AS TEXT) IN (?, ?, ?) AND base = \'SAV\')'
        con.execute(f'UPDATE "{XJOIN}" SET adjusted_WEDGE = CASE rowid % 5 WHEN 0 THEN \'abc\' WHEN 1 THEN 0.8 '
                    f'WHEN 2 THEN 0.7999999 ELSE adjusted_WEDGE END WHERE rowid % 11 = 0 AND {others}', (uma, empty, low))
        if odd:
            rows = [r[0] for r in con.execute(f'SELECT rowid FROM "{XJOIN}" WHERE rowid % 7 = 3 AND {others} ORDER BY rowid',
                                              (uma, empty, low))]
            con.executemany(f'UPDATE "{XJOIN}" SET adjusted_WEDGE = ? WHERE rowid = ?',
                            [(ODD_TEXT[i % len(ODD_TEXT)], r) for i, r in enumerate(rows)])
            con.executemany(f'UPDATE "{XJOIN}" SET WEDGE = ? WHERE rowid = ?',
                            [(ODD_TEXT[(i + 3) % len(ODD_TEXT)], r) for i, r in enumerate(rows) if i % 3 == 0])
            kinds = {r[0] for r in con.execute(f'SELECT typeof(adjusted_WEDGE) FROM "{XJOIN}"')}
            assert {"text", "blob", "real", "null"} <= kinds
        con.commit()
        stored = [r[0] for r in con.execute(f'SELECT adjusted_WEDGE FROM "{XJOIN}" WHERE rowid IN ({",".join("?" * len(ids))}) '
                                            'ORDER BY rowid', ids)]
    assert stored[:len(BARREL_VALUES)] == [0.80, 0.7999, None, "x", "", 1, 0.95, 0.60, 0.5999, 1.0, 0.9999, 0.65, 0.85]
    nums = [v for v in stored if _strict_num(v) is not None]
    assert {th: (len(nums), sum(1 for v in nums if v >= th)) for th in BARREL_WANT} == BARREL_WANT
    return db, rid, uma, empty, low, stored


def _barrel_p(rid, odds="normal", inds=(), fams=(), uma="", th=None) -> dict:
    p = {"table": TABLE, "rid": rid, "legacy": "", "date": "", "odds_mode": odds, "inds": list(inds), "fams": list(fams),
         "uma": uma, "sort": "adjusted_WEDGE", "dir": "DESC"}
    if th is not None:
        p["barrel_th"] = th
    return p


def _check_barrel(am, monkeypatch, p: dict, th: float, fams_all: list) -> list[dict]:
    """1つの条件で: 2つの経路の要約が同じこと・別に数えた値（app の関数を使わない）と同じこと。戻り値: 要約。"""
    monkeypatch.setattr(am, "XJOIN_SQL", True)
    race, rows, path, bases, total, matrix = am._wedge_data(dict(p), 20)
    monkeypatch.setattr(am, "XJOIN_SQL", False)
    race2, rows2, path2, _b, total2, matrix2 = am._wedge_data(dict(p), 20)
    assert path == path2 == "xjoin" and (matrix, rows, total) == (matrix2, rows2, total2), (th, p)
    with am.connect() as con:
        hits, _ = am.collect_hits(con, TABLE, race)
    mine = am.filter_wedge_hits(hits, p["odds_mode"], p["inds"], [f for f in p["fams"] if f in fams_all], p["uma"])
    mb = [b for b in bases if not p["inds"] or b in p["inds"]]
    for m in matrix:
        vs = [_strict_num(h["adjusted_WEDGE"]) for h in mine if str(h["馬番"]) == m["uma"] and h["base"] in mb]
        vs = [v for v in vs if v is not None]
        nb = sum(1 for v in vs if v >= th)
        assert (m["adj_n"], m["barrel_n"]) == (len(vs), nb), (th, p, m["uma"])
        assert m["barrel_rate"] == (nb / len(vs) if vs else None)
        assert (m["adj_mean"] is None) == (m["adj_n"] == 0)               # adj 平均と同じ行
    return matrix


def test_barrel_rate_is_the_same_on_both_paths_and_counts_the_boundary(xdb, tmp_path, monkeypatch):
    """バレル率: SQL の経路と全行を読む経路で、barrel_rate・barrel_n・adj_n が一致（オッズ帯 5 × 指数・パターン・馬番の絞り込み
    × 閾値 0.60・0.80・1.00、通常・すべてでは7つの閾値の全部）。分母は adj 平均と同じ行（表に出す指数の、adjusted_WEDGE が数の
    行）。0.60・0.65・0.80・1 ちょうどは入り、0.5999・0.7999・0.9999 は入らない。値なし・文字（'x'・''・'—'）は分母にも入らない。"""
    db, rid, uma, empty, low, _stored = _barrel_db(xdb, tmp_path / "barrel")
    am, _c = _client(monkeypatch, db)
    with sqlite3.connect(db) as con:
        fams = [r[0] for r in con.execute(f'SELECT family FROM "{XJOIN}" GROUP BY family ORDER BY COUNT(*) DESC LIMIT 3')]
    seen = set()
    filters = (([], [], ""), (["SAV"], [], ""), (["SAV", "瞬発"], fams[:2], ""), ([], fams, uma), (["ZI"], [], ""),
               (["無い指数"], [], ""))
    for odds in ("normal", "all", "odds10u", "odds10_50", "odds50p"):
        ths = am.BARREL_THRESHOLDS if odds in ("normal", "all") else (0.60, 0.80, 1.00)
        for th in ths:
            for inds, fms, u in filters:
                matrix = _check_barrel(am, monkeypatch, _barrel_p(rid, odds, inds, fms, u, th), th, fams)
                for m in matrix:
                    seen.add(("none" if m["adj_n"] == 0 else "zero" if m["barrel_n"] == 0 else
                              "all" if m["barrel_n"] == m["adj_n"] else "part"))
                    if odds == "normal" and inds == ["SAV"]:
                        if m["uma"] == uma:
                            assert (m["adj_n"], m["barrel_n"]) == BARREL_WANT[th], th
                        elif m["uma"] == empty:
                            assert (m["adj_n"], m["barrel_n"], m["barrel_rate"]) == (0, 0, None)
                        elif m["uma"] == low:
                            assert m["adj_n"] > 0 and m["barrel_n"] == 0 and m["barrel_rate"] == 0.0
    assert seen == {"none", "zero", "all", "part"}                       # 分母なし・0件・全部・一部のどれも出ている
    # barrel_th を渡さなければ既定の 0.80（前の呼び方のまま使える。_wedge_data・wedge_matrix・wedge_matrix_sql のどれも）
    for flag in (True, False):
        monkeypatch.setattr(am, "XJOIN_SQL", flag)
        *_, matrix = am._wedge_data(_barrel_p(rid, inds=["SAV"]), 5)
        assert [(m["adj_n"], m["barrel_n"]) for m in matrix if m["uma"] == uma] == [BARREL_WANT[0.80]]
    with am.connect() as con:
        race = am._race_rows(con, TABLE, rid)
        st = am.xjoin_state(con, TABLE)
        am._wedge_functions(con)
        where, params = am._wedge_where(rid, {"odds_mode": "all", "inds": [], "fams": [], "uma": ""})
        bases = am.order_bases(am.match_bases(race[0].keys()))
        plain, total = am.wedge_matrix_sql(con, st, where, params, race, bases)
        assert (plain, total) == am.wedge_matrix_sql(con, st, where, params, race, bases, 0.80)
        assert plain != am.wedge_matrix_sql(con, st, where, params, race, bases, 0.60)[0]
        assert plain != am.wedge_matrix_sql(con, st, where, params, race, bases, 1.00)[0]
        hits, _ = am.collect_hits(con, TABLE, race)
    rows = am.filter_wedge_hits(hits, "all")
    assert am.wedge_matrix(race, rows, bases) == plain == am.wedge_matrix(race, rows, bases, 0.80)


def test_barrel_rate_and_the_wedge_order_ignore_text_that_sqlite_does_not_read_as_a_number(xdb, tmp_path, monkeypatch):
    """SQLite は数と見なさないが Python の float() は読める値（'inf'・'1_0'・全角の数字・blob。手で直した DB）は、
    どちらの経路でも値なし（バレル率の分母・adj 最大・平均・並べ替え）。ページと CSV は2つの経路で同じバイト列。"""
    db, rid, uma, _empty, _low, _stored = _barrel_db(xdb, tmp_path / "odd", odd=True)
    am, c = _client(monkeypatch, db)
    with sqlite3.connect(db) as con:
        fams = [r[0] for r in con.execute(f'SELECT family FROM "{XJOIN}" GROUP BY family ORDER BY COUNT(*) DESC LIMIT 3')]
        odd_rows = con.execute(f'SELECT COUNT(*) FROM "{XJOIN}" WHERE typeof(adjusted_WEDGE) IN (\'text\', \'blob\') '
                               'AND "レースID(新/馬番無)" = ?', (rid,)).fetchone()[0]
    assert odd_rows > 50
    for th in (0.60, 0.80, 1.00):
        for odds in ("normal", "all"):
            for inds, fms in (([], []), (["SAV", "先行"], []), ([], fams[:2])):
                _check_barrel(am, monkeypatch, _barrel_p(rid, odds, inds, fms, "", th), th, fams)
    for q in ({"odds_mode": "all"}, {"odds_mode": "all", "sort": "WEDGE"}, {"odds_mode": "all", "sort": "adjusted_WEDGE", "dir": "ASC"},
              {"odds_mode": "all", "sort": "馬番"}, {"barrel_th": "0.60"}):
        monkeypatch.setattr(am, "XJOIN_SQL", True)
        fast = _get(c, "/entries/wedge", table=TABLE, rid=rid, **q)
        fcsv = _get(c, "/entries/wedge.csv", table=TABLE, rid=rid, **q)
        monkeypatch.setattr(am, "XJOIN_SQL", False)
        assert fast == _get(c, "/entries/wedge", table=TABLE, rid=rid, **q), q
        assert fcsv == _get(c, "/entries/wedge.csv", table=TABLE, rid=rid, **q), q
    assert am._dbnum("inf") is None and am._dbnum(b"0.95") is None and am._dbnum("0.9") is None
    assert am._dbnum(float("inf")) == float("inf") and am._dbnum(1) == 1.0 and am._dbnum(float("nan")) is None
    assert am._num("inf") == float("inf")                             # 出馬表の文字の値を読む _num はそのまま


def test_barrel_rate_reuses_the_covering_index_query_and_the_parameter_limit_counts_it(xdb, tmp_path, monkeypatch):
    """バレル率は、馬ごとの平均の集計に1列足して数える（問い合わせは2本のまま）。その集計は集計用の索引だけで（行の本体を読まない。
    パターンで絞ったときは family が索引に無いので行の本体も読む: 列を足す前と同じ計画）。
    SQL に渡す値の上限の確かめには、バレル閾値の1つが入る。"""
    db, rid, uma, _empty, _low, _stored = _barrel_db(xdb, tmp_path / "plan")
    am, _c = _client(monkeypatch, db)

    class Spy:
        def __init__(self, con):
            self.con, self.seen = con, []

        def execute(self, sql, params=()):
            self.seen.append((sql, list(params)))
            return self.con.execute(sql, params)

    with am.connect() as con:
        st = am.xjoin_state(con, TABLE)
        race = am._race_rows(con, TABLE, rid)
        am._wedge_functions(con)
        bases = am.order_bases(am.match_bases(race[0].keys()))
        adj = am._numexpr("adjusted_WEDGE")
        for p in ({"odds_mode": "normal", "inds": [], "fams": [], "uma": ""},
                  {"odds_mode": "all", "inds": [], "fams": [], "uma": ""},
                  {"odds_mode": "odds10u", "inds": ["SAV", "瞬発"], "fams": [], "uma": uma},
                  {"odds_mode": "odds10u", "inds": ["SAV"], "fams": ["normal"], "uma": uma}):
            where, params = am._wedge_where(rid, p)
            for th in am.BARREL_THRESHOLDS:
                spy = Spy(con)
                matrix, _total = am.wedge_matrix_sql(spy, st, where, params, race, bases, th)
                assert len(spy.seen) == 2                                  # GROUP BY 馬・指数 と、馬ごとの集計の2本だけ
                sql, args = [x for x in spy.seen if "SUM(CASE WHEN" in x[0]][0]
                assert args[0] == th and args[1:] == list(params) + list(bases)
                plan = " ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + sql, args))
                # バレル率の列を足す前の集計（同じ SQL から1列と値を1つ除いたもの）と同じ計画
                col = f", SUM(CASE WHEN ({adj}) >= ? THEN 1 ELSE 0 END)"
                assert sql.count(col) == 1
                before = " ".join(r[3] for r in con.execute("EXPLAIN QUERY PLAN " + sql.replace(col, ""), args[1:]))
                assert plan == before, (plan, before)
                if not p["fams"]:          # パターン（family）は索引に無い列なので、絞ると前から行の本体も読む
                    assert f"USING COVERING INDEX idx_{XJOIN}_wedge" in plan, plan
                else:
                    assert f"USING INDEX idx_{XJOIN}_wedge" in plan, plan
        # 値の数 = レース 1 ＋ 指数 ＋ パターン ＋ そのレースの全部の指数（指数で絞る前。表に出す指数より多めに数える）＋ バレル閾値 1。ちょうどなら SQL の経路、1つ足りなければ全行を読む経路
        p = {"table": TABLE, "inds": ["SAV"], "fams": ["normal"], "uma": "", "odds_mode": "normal"}
        n = 1 + 1 + 1 + len(bases) + 1
        monkeypatch.setattr(am, "XJOIN_SQL_MAX_PARAMS", n)
        assert am._wedge_sql_ok(con, p, race) is not None
        monkeypatch.setattr(am, "XJOIN_SQL_MAX_PARAMS", n - 1)
        assert am._wedge_sql_ok(con, p, race) is None


def test_barrel_class_and_rate_format():
    """色: 20%以上 w-top・10%以上 w-good・5%以上 w-avg・1%未満 w-low・その間（1〜5%）と値なしは色なし。表示は % で小数1桁。
    閾値の引数は一覧の値と数として等しいときだけ（0.8 も 0.80 も）。近い値・一覧に無い値・読めない値は 0.80。"""
    import app as am
    cases = [(1.0, "w-top"), (0.20, "w-top"), (0.1999, "w-good"), (0.10, "w-good"), (0.0999, "w-avg"), (0.05, "w-avg"),
             (0.0499, ""), (0.03, ""), (0.01, ""), (0.0099, "w-low"), (0.0, "w-low"), (None, ""), ("x", "")]
    for rate, cls in cases:
        assert am.barrel_class(rate) == cls, rate
    assert [am.fmt_rate(v) for v in (0.399, 1 / 3, 0.0, 1.0, None, 0.05)] == ["39.9%", "33.3%", "0.0%", "100.0%", "—", "5.0%"]
    ok = {"0.8": 0.80, "0.80": 0.80, "0.800": 0.80, " 0.80 ": 0.80, "0.6": 0.60, "0.60": 0.60, "0.65": 0.65, "0.7": 0.70,
          "0.75": 0.75, "0.9": 0.90, "1": 1.00, "1.0": 1.00, "1.00": 1.00}
    for raw, th in ok.items():
        assert am.parse_barrel_threshold(raw) == th, raw
    for raw in ("abc", "99", "", None, "0.85", "nan", "inf", "-0.8", "0.61", "0.604", "0.596", "0.62", "0.801", "0.7999",
                "0.6000001", "0.649", "0.651", "1.01", "0.99", "0", "-1", "0,8", "0.8.0", "０.８０x"):
        assert am.parse_barrel_threshold(raw) == 0.80, raw
    assert all(am.parse_barrel_threshold(f"{t:.2f}") == t for t in am.BARREL_THRESHOLDS)
    assert am.BARREL_THRESHOLDS == (0.60, 0.65, 0.70, 0.75, 0.80, 0.90, 1.00) and am.DEFAULT_BARREL_THRESHOLD == 0.80
    assert "barrel_th" in am.WEDGE_QUERY_KEYS


def _matrix_rows(page: str) -> tuple[list[str], list[tuple[str, list[str]]]]:
    """馬 × 指数の表の見出し（th の文字）と、各行の (馬番, td の並び)。"""
    m0, k0 = page.index("馬 × 指数（該当キーの"), page.index("全該当キー（")
    part = page[m0:k0]
    head = re.findall(r"<th>(.*?)</th>", part[part.index("<thead>"):part.index("</thead>")], re.S)
    body = part[part.index("<tbody>"):part.index("</tbody>")]
    rows = []
    for tr in re.findall(r"<tr>(.*?)</tr>", body, re.S):
        tds = re.findall(r"<td[^>]*>.*?</td>", tr, re.S)
        rows.append((re.sub(r"<[^>]+>", "", tds[1]), tds))
    return head, rows


def _barrel_cell(page: str, uma: str) -> str:
    """馬 × 指数の表で、その馬の行のバレル率のセル（見出しの「バレル率」と同じ位置の td）。"""
    head, rows = _matrix_rows(page)
    i = [k for k, h in enumerate(head) if h.startswith("バレル率")][0]
    return [tds for u, tds in rows if u == uma][0][i]


def test_barrel_rate_on_the_wedge_page(xdb, tmp_path, monkeypatch):
    """画面: 既定 0.80 の見出し・%・n/m件・色、0.70 への切り替え、読めない値・一覧に無い値は 0.80、選択を外すリンクが閾値を保つ。
    バレル率のセルは見出しと同じ位置（adj 平均 の右隣）で、どの行も td の数が th の数と同じ。
    どの場合も SQL の経路と全行を読む経路で同じページ。"""
    import html
    db, rid, uma, empty, low, _stored = _barrel_db(xdb, tmp_path / "page")
    am, c = _client(monkeypatch, db)

    def both(**q):
        monkeypatch.setattr(am, "XJOIN_SQL", True)
        fast = _get(c, "/entries/wedge", table=TABLE, rid=rid, **q)
        monkeypatch.setattr(am, "XJOIN_SQL", False)
        full = _get(c, "/entries/wedge", table=TABLE, rid=rid, **q)
        assert fast == full, q
        return fast.decode("utf-8")

    page = both(ind="SAV")
    assert "<th>adj 平均</th><th>バレル率 (≧0.80)</th><th>WEDGE 最大</th>" in page
    assert '<option value="0.80" selected>0.80（既定）</option>' in page
    assert [o for o in re.findall(r'<option value="([0-9.]+)"', page) if "." in o][-7:] == \
        ["0.60", "0.65", "0.70", "0.75", "0.80", "0.90", "1.00"]
    assert page.count(" selected>0.") + page.count(" selected>1.") == 1
    assert _barrel_cell(page, uma) == '<td class="cell barrel w-top">60.0%<div class="sub">6/10件</div></td>'
    assert _barrel_cell(page, empty) == '<td class="cell barrel ">—</td>'           # 分母 0: 件数を出さない
    cell_low = _barrel_cell(page, low)
    m_low = re.fullmatch(r'<td class="cell barrel w-low">0\.0%<div class="sub">0/(\d+)件</div></td>', cell_low)
    assert m_low and int(m_low.group(1)) > 0, cell_low                              # 0件でも「0/m件」を出す
    assert "バレル率 = adjusted_WEDGE が閾値以上の行の割合（既定 0.80。分母は adjusted_WEDGE が空でない該当行数。" \
           "10〜50倍・50倍以上では閾値を 0.60〜0.70 に下げて比較可能）" in page
    g0 = page.index('<details class="filters"><summary>照合:')
    assert g0 < page.index("バレル率 = adjusted_WEDGE") < page.index("</details>", g0)
    grid = page[page.index('<div class="grid">'):page.index("指数・パターンの絞り込みを開く")]
    assert "<label>バレル閾値</label>" in grid and 'name="barrel_th"' in grid
    # 0.70・1.00 に切り替える
    p70 = both(ind="SAV", barrel_th="0.70")
    assert "<th>バレル率 (≧0.70)</th>" in p70 and '<option value="0.70" selected>0.70</option>' in p70
    assert _barrel_cell(p70, uma) == '<td class="cell barrel w-top">70.0%<div class="sub">7/10件</div></td>'   # 0.7999 も入る
    p100 = both(ind="SAV", barrel_th="1.00")
    assert _barrel_cell(p100, uma) == '<td class="cell barrel w-top">20.0%<div class="sub">2/10件</div></td>'  # 20% ちょうどは w-top
    # 0.8 と 0.80 は同じ。読めない値・一覧に無い値・空は 0.80（リンクに残る引数のほかは、引数なしのページと同じ）
    def strip(t):
        return re.sub(r'&amp;barrel_th=[^&"]*', "", t)
    for raw in ("0.8", "0.80", "abc", "99", "", "0.85", "-1", "0.61"):
        alt = both(ind="SAV", barrel_th=raw)
        assert strip(alt) == page, raw
        assert "<th>バレル率 (≧0.80)</th>" in alt and '<option value="0.80" selected>' in alt
    # どの馬のセルも、要約の値（SQL の経路）から作った文字と同じ（色は barrel_class）。列の位置は adj 平均 の右隣で、td の数 = th の数
    for th in ("0.60", "0.80", "1.00"):
        for extra in ({"odds_mode": "all"}, {"odds_mode": "odds10u"}, {"ind": ["SAV", "瞬発"]}):
            whole = both(barrel_th=th, **extra)
            head, rows = _matrix_rows(whole)
            i = head.index(f"バレル率 (≧{th})")
            assert head[i - 1] == "adj 平均" and head[i + 1] == "WEDGE 最大"
            p = _barrel_p(rid, extra.get("odds_mode", "normal"), extra.get("ind", []), th=float(th))
            monkeypatch.setattr(am, "XJOIN_SQL", True)
            *_, matrix = am._wedge_data(p, 5)
            assert [u for u, _tds in rows] == [m["uma"] for m in matrix]
            for (u, tds), m in zip(rows, matrix):
                assert len(tds) == len(head), (th, extra, u)
                sub = f'<div class="sub">{m["barrel_n"]}/{m["adj_n"]}件</div>' if m["adj_n"] else ""
                text = "—" if m["barrel_rate"] is None else f'{m["barrel_rate"] * 100:.1f}%'
                assert tds[i] == f'<td class="cell barrel {am.barrel_class(m["barrel_rate"])}">{text}{sub}</td>', (th, extra, u)
                assert tds[i - 1] == f'<td class="cell">{am.fmt(m["adj_mean"], 3)}</td>'           # 左隣は adj 平均
                assert re.fullmatch(r'<td class="cell[^"]*">' + re.escape(am.fmt(m["wedge_max"], 3)) + "</td>", tds[i + 1])
    # 指数・パターンの選択を外すリンクは、閾値を残す（ind・family だけ外す）
    sel = both(ind="SAV", family="normal", barrel_th="0.70")
    href = html.unescape(re.search(r'<a href="([^"]+)" style="margin-left:10px">指数・パターンの選択を外す</a>', sel).group(1))
    assert "barrel_th=0.70" in href and "ind=" not in href and "family=" not in href
    opened = []
    for flag in (True, False):                                                     # リンク先も2つの経路で同じページ
        monkeypatch.setattr(am, "XJOIN_SQL", flag)
        r = c.get(href)
        assert r.status_code == 200 and "<th>バレル率 (≧0.70)</th>" in r.get_data(as_text=True)
        assert "指数・パターンの選択を外す" not in r.get_data(as_text=True)
        opened.append(r.data)
    assert opened[0] == opened[1]
    # CSV の中身は閾値に依らない（2つの経路とも同じ CSV）
    csvs = []
    for flag in (True, False):
        monkeypatch.setattr(am, "XJOIN_SQL", flag)
        r1 = c.get("/entries/wedge.csv", query_string={"table": TABLE, "rid": rid, "barrel_th": "0.60"})
        r2 = c.get("/entries/wedge.csv", query_string={"table": TABLE, "rid": rid})
        assert r1.status_code == r2.status_code == 200 and r1.data == r2.data
        csvs.append(r1.data)
    assert csvs[0] == csvs[1] and csvs[0].count(b"\n") > 1


# ---------------------------------------------------------------- 照合の低ディスク化（2026-12-04〜）
def _temp_files(d: Path) -> list[str]:
    import build_db
    return sorted(p.name for p in d.iterdir() if p.name.startswith(build_db.XJOIN_TEMP_PREFIX))


def _names(con) -> set[str]:
    return {r[0] for r in con.execute("SELECT name FROM sqlite_master")}


def test_extract_lives_in_a_separate_temp_file_that_is_removed_before_the_indexes(xdb, tmp_path, monkeypatch, capsys):
    """成績表の写しは、接続の temp スキーマではなく SQLITE_TMPDIR の一時 SQLite ファイル（ATTACH … AS xjx）に作り、
    照合が終わったら索引を作る前に切り離して消す。照合結果は写しを作らないときと行の順まで同じ。"""
    import build_db
    db = _copy(xdb, tmp_path / "db")
    tmpd = tmp_path / "sqlite_tmp"
    tmpd.mkdir()
    with sqlite3.connect(xdb / "racing.db") as con:
        want = con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall()
    monkeypatch.setenv("SQLITE_TMPDIR", str(tmpd))
    monkeypatch.setenv("SHISU_XJOIN_EXTRACT", "1")
    monkeypatch.setenv("SHISU_XJOIN_CHUNK", "300")
    assert build_db._temp_dir() == str(tmpd)
    seen = {"match": [], "index": []}
    real_match, real_index = build_db.match_chunk, build_db._create_xjoin_indexes

    def match(con, cands, source=build_db.UNIFIED, has_cats=False, limit=build_db.DEFAULT_LIMIT):
        dbs = {r[1]: r[2] for r in con.execute("PRAGMA database_list")}
        seen["match"].append((source, has_cats, dbs.get(build_db.XJ_SCHEMA), _temp_files(tmpd)))
        return real_match(con, cands, source, has_cats, limit)

    def index(con, xname, table=None, step=None):
        dbs = {r[1] for r in con.execute("PRAGMA database_list")}
        seen["index"].append((build_db.XJ_SCHEMA in dbs, _temp_files(tmpd), table))
        return real_index(con, xname, table, step)

    monkeypatch.setattr(build_db, "match_chunk", match)
    monkeypatch.setattr(build_db, "_create_xjoin_indexes", index)
    capsys.readouterr()
    assert build_db.main(["--entries-only", "--db-path", str(db)]) == 0
    assert "成績表の行" in capsys.readouterr().out
    assert len(seen["match"]) > 3
    for source, has_cats, path, files in seen["match"]:          # 照合の間: 一時ファイルは SQLITE_TMPDIR にあり、写しを引く
        assert source == f"{build_db.XJ_SCHEMA}.{build_db.XJ_EXT}" and has_cats
        assert path and Path(path).parent == tmpd and files == [Path(path).name]
        assert Path(path).name.startswith(f"{build_db.XJOIN_TEMP_PREFIX}{__import__('os').getpid()}_")
    # 索引の前に切り離して消してある（出馬表は3本: 個別の2本と統合の1本）
    assert len(seen["index"]) == 3 and all(a is False and f == [] for a, f, _t in seen["index"])
    assert XJOIN + build_db.XJOIN_BUILD_SUFFIX in [t for _a, _f, t in seen["index"]]
    assert _temp_files(tmpd) == [] and list(tmpd.iterdir()) == []
    with sqlite3.connect(db) as con:
        assert con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall() == want
        assert not con.execute("SELECT name FROM sqlite_temp_master").fetchall()
        assert XJOIN + build_db.XJOIN_BUILD_SUFFIX not in _names(con)
    # 写しを作らないとき（空きが足りない）も、作りかけた一時ファイルは残さない
    monkeypatch.setattr(build_db, "_temp_free", lambda: 1000)
    seen["match"].clear()
    capsys.readouterr()
    assert build_db.main(["--entries-only", "--db-path", str(db)]) == 0
    assert "写しを作らずに unified_all を直接引きます" in capsys.readouterr().out
    assert seen["match"] and all(s == build_db.UNIFIED and p is None and f == [] for s, _c, p, f in seen["match"])
    assert list(tmpd.iterdir()) == []
    with sqlite3.connect(db) as con:
        assert con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall() == want


def test_full_xjoin_drops_the_old_table_first_commits_in_steps_and_publishes_by_rename(xdb, tmp_path, monkeypatch):
    """全部の照合の手順: ①前の照合結果・作りかけ・記録を消して commit → WAL を切り詰め ②{xname}__build に入れながら
    何頭かごと・何行かごとに commit → 切り詰め ③索引を1本作るごとに commit → 切り詰め ④名前を変えて記録を書いて commit。
    どの commit のあとも WAL は 0 バイトに切り詰められている。照合結果は前と行の順まで同じ。"""
    import build_db
    db = _copy(xdb, tmp_path)
    build = XJOIN + build_db.XJOIN_BUILD_SUFFIX
    with sqlite3.connect(xdb / "racing.db") as con:
        want = con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall()
        n_horses = con.execute(f'SELECT COUNT(*) FROM "{TABLE}"').fetchone()[0]
    monkeypatch.setattr(build_db, "XJOIN_PROGRESS_EVERY", 5)
    monkeypatch.setattr(build_db, "XJOIN_COMMIT_ROWS", 1000)
    monkeypatch.setattr(build_db, "XJOIN_BATCH", 100)
    monkeypatch.setenv("SHISU_XJOIN_CHUNK", "200")           # まとまりを小さく（照合した行を、何頭かごとに書く）
    states, now = [], {"table": None}
    real, real_build = build_db._commit_checkpoint, build_db.build_xjoin

    def building(con, entries_table, families=None, record=None, log=print):
        now["table"] = entries_table
        try:
            return real_build(con, entries_table, families, record, log)
        finally:
            now["table"] = None

    def spy(con):
        real(con)
        if now["table"] != TABLE:                                         # 統合の出馬表の照合結果だけを見る
            return
        wal = Path(str(db) + "-wal")
        ro = sqlite3.connect(f"file:{db}?mode=ro", uri=True)            # commit 済みの中身（ほかの接続から見える）
        try:
            names = _names(ro)
            rows = ro.execute(f'SELECT COUNT(*) FROM "{build}"').fetchone()[0] if build in names else None
            rec = ro.execute("SELECT value FROM __build_info__ WHERE key = ?", ("xjoin_of:" + XJOIN,)).fetchone()
        finally:
            ro.close()
        states.append({"x": XJOIN in names, "b": build in names, "rows": rows, "rec": rec is not None,
                       "cat": f"idx_{XJOIN}_cat" in names, "wedge": f"idx_{XJOIN}_wedge" in names,
                       "wal": wal.stat().st_size if wal.exists() else 0})

    monkeypatch.setattr(build_db, "_commit_checkpoint", spy)
    monkeypatch.setattr(build_db, "build_xjoin", building)
    assert build_db.main(["--entries-only", "--db-path", str(db)]) == 0
    assert all(s["wal"] == 0 for s in states)                            # 毎回切り詰められている
    first = states[0]
    assert not first["x"] and not first["b"] and not first["rec"]        # ① 前の照合結果と記録を先に消した
    during = [s for s in states if s["b"] and not s["cat"]]
    counts = [s["rows"] for s in during]
    assert len(during) >= n_horses // 5 and counts == sorted(counts) and 0 < counts[0] < counts[-1] == len(want)   # ② 途中で何度も
    assert not any(s["x"] or s["rec"] for s in during)                   # 作っている間は公開していない
    idx = [(s["cat"], s["wedge"]) for s in states if s["b"] and s["cat"]]
    assert idx == [(True, False), (True, True)]                           # ③ 索引1本ごと
    last = states[-1]
    assert last["x"] and not last["b"] and last["rec"] and last["cat"] and last["wedge"]   # ④ 名前を変えて公開
    with sqlite3.connect(db) as con:
        assert con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall() == want
        idx = {r[0]: r[1] for r in con.execute("SELECT name, tbl_name FROM sqlite_master WHERE type = 'index' AND tbl_name = ?",
                                               (XJOIN,))}
        assert idx == {f"idx_{XJOIN}_cat": XJOIN, f"idx_{XJOIN}_wedge": XJOIN}             # 名前を変えても索引の名前はそのまま
        assert build_db.load_xjoin_record(con, XJOIN) == build_db.xjoin_record(con, TABLE)


def test_crash_while_building_leaves_nothing_published_and_the_rerun_cleans_up(xdb, tmp_path, monkeypatch, capsys):
    """全部の照合が途中で止まっても（索引の途中で disk I/O error など）、{xname} は無い（前の照合結果は先に消してある）ので
    画面は作りかけの {xname}__build を読まずにその場照合で同じ中身を出す。一時ファイルは消えている。
    次の実行は作りかけを消して作り直す。強制終了で残った一時ファイル（そのプロセスがもう無いもの）も消す。"""
    import os
    import subprocess

    import build_db
    db = _copy(xdb, tmp_path / "db")
    tmpd = tmp_path / "sqlite_tmp"
    tmpd.mkdir()
    build = XJOIN + build_db.XJOIN_BUILD_SUFFIX
    rid = _rids(db)[0]
    am, c = _client(monkeypatch, xdb / "racing.db")
    want_hits = _get(c, "/entries/hits", table=TABLE, rid=rid).decode("utf-8")
    want_csv = _get(c, "/entries/wedge.csv", table=TABLE, rid=rid)
    with sqlite3.connect(xdb / "racing.db") as con:
        want = con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall()
    monkeypatch.setenv("SQLITE_TMPDIR", str(tmpd))
    monkeypatch.setenv("SHISU_XJOIN_EXTRACT", "1")
    real_index = build_db._create_xjoin_indexes

    def broken(con, xname, table=None, step=None):
        con.execute(f'CREATE INDEX "idx_{xname}_cat" ON "{table}"("レースID(新/馬番無)", "hit_cat", "low_tail_cat")')
        step()
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(build_db, "_create_xjoin_indexes", broken)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O error"):
        build_db.main(["--entries-only", "--db-path", str(db)])
    import gc
    gc.collect()
    assert list(tmpd.iterdir()) == []                                     # 一時ファイルは消えている
    with sqlite3.connect(db) as con:
        names = _names(con)
        assert XJOIN not in names and build in names                       # 作りかけは残るが公開していない
        assert con.execute(f'SELECT COUNT(*) FROM "{build}"').fetchone()[0] == len(want)
        assert build_db.load_xjoin_record(con, XJOIN) is None
        assert build_db.XJ_SCHEMA not in [r[1] for r in con.execute("PRAGMA database_list")]
    am, c = _client(monkeypatch, db)
    fly = _get(c, "/entries/hits", table=TABLE, rid=rid).decode("utf-8")
    assert "on-the-fly" in fly and fly.replace("on-the-fly", "xjoin") == want_hits
    assert _get(c, "/entries/wedge.csv", table=TABLE, rid=rid) == want_csv
    with am.connect() as con:
        assert not am.xjoin_state(con, TABLE)["fast"]
    # 強制終了で残った一時ファイル（もう無いプロセスの番号）と、動いているプロセスの一時ファイル
    p = subprocess.Popen(["true"])
    p.wait()
    dead = tmpd / f"{build_db.XJOIN_TEMP_PREFIX}{p.pid}_abc.db"
    live = tmpd / f"{build_db.XJOIN_TEMP_PREFIX}{os.getppid()}_abc.db"
    other = tmpd / "keep_me.db"
    for f in (dead, live, other, Path(str(dead) + "-journal")):
        f.write_bytes(b"x" * 10)
    monkeypatch.setattr(build_db, "_create_xjoin_indexes", real_index)
    capsys.readouterr()
    assert build_db.main(["--entries-only", "--db-path", str(db)]) == 0
    log = capsys.readouterr().out
    assert "前に止まった照合の作りかけのテーブル 1 本を消しました" in log
    assert "前に止まった照合の一時ファイル 2 本" in log
    assert sorted(f.name for f in tmpd.iterdir()) == sorted([live.name, other.name])
    with sqlite3.connect(db) as con:
        assert con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall() == want
        assert build not in _names(con)
        assert build_db.load_xjoin_record(con, XJOIN) == build_db.xjoin_record(con, TABLE)
    am, c = _client(monkeypatch, db)
    assert _get(c, "/entries/hits", table=TABLE, rid=rid).decode("utf-8") == want_hits


def test_crash_during_a_partial_refresh_keeps_the_previous_rows_and_removes_the_temp_file(xdb, tmp_path, monkeypatch):
    """一部の作り直し（--indicators）は、行の入れ替えと記録が1つのトランザクションのまま: 照合の途中で止まっても前の照合結果と
    記録に戻る。成績表の写しの一時ファイルは消えている。"""
    import build_db
    db = _copy(xdb, tmp_path / "db")
    tmpd = tmp_path / "sqlite_tmp"
    tmpd.mkdir()
    with sqlite3.connect(db) as con:
        want = con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall()
        rec = build_db.get_info(con, "xjoin_of:" + XJOIN)
    monkeypatch.setenv("SQLITE_TMPDIR", str(tmpd))
    monkeypatch.setenv("SHISU_XJOIN_EXTRACT", "1")
    monkeypatch.setenv("SHISU_XJOIN_CHUNK", "50")
    real, calls = build_db.match_chunk, []

    def dies(con, cands, source=build_db.UNIFIED, has_cats=False, limit=build_db.DEFAULT_LIMIT):
        calls.append(source)
        if len(calls) == 3:
            raise KeyboardInterrupt
        return real(con, cands, source, has_cats, limit)

    monkeypatch.setattr(build_db, "match_chunk", dies)
    with pytest.raises(KeyboardInterrupt):
        build_db.main(["--entries-only", "--indicators", "SAV", "--db-path", str(db)])
    import gc
    gc.collect()
    assert calls[0] == f"{build_db.XJ_SCHEMA}.{build_db.XJ_EXT}"
    assert list(tmpd.iterdir()) == []
    with sqlite3.connect(db) as con:
        assert con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall() == want
        assert build_db.get_info(con, "xjoin_of:" + XJOIN) == rec
    monkeypatch.setattr(build_db, "match_chunk", real)
    assert build_db.main(["--entries-only", "--indicators", "SAV", "--db-path", str(db)]) == 0
    assert list(tmpd.iterdir()) == []
    with sqlite3.connect(db) as con:
        assert sorted(con.execute(f'SELECT * FROM "{XJOIN}"').fetchall(), key=repr) == sorted(want, key=repr)


def test_the_two_indexes_serve_every_race_query_and_the_old_race_index_goes_away(xdb, tmp_path, monkeypatch):
    """レースID(新/馬番無) だけの索引（idx_{xname}_race）は作らない。1レースの全行を読む SELECT（区分の列の無い経路）も、
    2本（_cat・_wedge）のどちらかの索引で引く（全件を読まない）。前の版の DB に残っている _race の索引は、作り直しで消える。"""
    import build_db
    with sqlite3.connect(xdb / "racing.db") as con:
        idx = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ?", (XJOIN,))}
        assert idx == {f"idx_{XJOIN}_cat", f"idx_{XJOIN}_wedge"}
        plan = " ".join(r[3] for r in con.execute(
            f'EXPLAIN QUERY PLAN SELECT * FROM "{XJOIN}" WHERE "レースID(新/馬番無)" = ? ORDER BY rowid', ("x",)))
        assert "USING INDEX" in plan and f"idx_{XJOIN}_" in plan and "SCAN" not in plan.replace("USE TEMP B-TREE", "")
    db = _copy(xdb, tmp_path)
    with sqlite3.connect(db) as con:
        con.execute(f'CREATE INDEX "idx_{XJOIN}_race" ON "{XJOIN}"("レースID(新/馬番無)")')
        con.commit()
    assert build_db.main(["--entries-only", "--db-path", str(db)]) == 0
    with sqlite3.connect(db) as con:
        idx = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ?", (XJOIN,))}
        assert idx == {f"idx_{XJOIN}_cat", f"idx_{XJOIN}_wedge"}
    # 一部の作り直し（--indicators）でも、前の版の _race の索引は消す（行の入れ替えと同じトランザクション）
    with sqlite3.connect(db) as con:
        con.execute(f'CREATE INDEX "idx_{XJOIN}_race" ON "{XJOIN}"("レースID(新/馬番無)")')
        con.commit()
    assert build_db.main(["--entries-only", "--indicators", "SAV", "--db-path", str(db)]) == 0
    with sqlite3.connect(db) as con:
        idx = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ?", (XJOIN,))}
        assert idx == {f"idx_{XJOIN}_cat", f"idx_{XJOIN}_wedge"}
    rid = _rids(db)[0]
    am, c = _client(monkeypatch, db)
    page = _get(c, "/entries/hits", table=TABLE, rid=rid)
    am, c2 = _client(monkeypatch, xdb / "racing.db")
    assert _get(c2, "/entries/hits", table=TABLE, rid=rid) == page


def test_prune_drops_old_entries_tables_before_the_xjoin_is_built(xdb, tmp_path, monkeypatch, capsys):
    """--prune は、今回使わない古い出馬表・照合結果を照合の前に消す（照合結果の INSERT が空いたページを使い直す）。
    今回の出馬表の照合結果は、build_xjoin が自分で先に消す。"""
    import build_db
    db = _copy(xdb, tmp_path)
    with sqlite3.connect(db) as con:
        want = con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall()
        con.execute(f'CREATE TABLE "entries_old_1" AS SELECT * FROM "{TABLE}"')
        con.execute(f'CREATE TABLE "entries_xjoin_old_1" AS SELECT * FROM "{XJOIN}"')
        con.commit()
    seen = []
    real = build_db.build_xjoin

    def spy(con, entries_table, families=None, record=None, log=print):
        seen.append(_names(con))
        return real(con, entries_table, families, record, log)

    monkeypatch.setattr(build_db, "build_xjoin", spy)
    capsys.readouterr()
    assert build_db.main(["--entries-only", "--prune", "--db-path", str(db)]) == 0
    log = capsys.readouterr().out
    assert log.count("[prune] dropped 2 tables") == 1 and "[prune] dropped 0" not in log
    assert len(seen) == 3                                                            # 出馬表3本（個別の2本と統合の1本）
    assert all("entries_old_1" not in n and "entries_xjoin_old_1" not in n for n in seen)   # 照合の前に消えている
    assert XJOIN in seen[0] and TABLE in seen[0]                                     # 今回の表は残してある（build_xjoin が消す）
    with sqlite3.connect(db) as con:
        assert con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall() == want
        meta = {r[0] for r in con.execute("SELECT table_name FROM __tables_meta__ WHERE kind != 'foragg'")}
        assert {TABLE, XJOIN} <= meta and not {"entries_old_1", "entries_xjoin_old_1"} & meta
        assert not {"entries_old_1", "entries_xjoin_old_1"} & _names(con)


def test_rerun_drops_an_orphan_build_table_of_another_entries_table(xdb, tmp_path, capsys):
    """前に止まった全部の照合の作りかけが、今回は作り直さない出馬表（先週のファイルなど）のものでも、次の --entries-only が消す
    （--prune なしでも。作りかけは何十GB にもなりうる）。今回の出馬表の照合結果はそのまま作り直す。"""
    import build_db
    db = _copy(xdb, tmp_path)
    orphan = "entries_xjoin_shisu_old_week" + build_db.XJOIN_BUILD_SUFFIX
    with sqlite3.connect(xdb / "racing.db") as con:
        want = con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall()
    with sqlite3.connect(db) as con:
        con.execute(f'CREATE TABLE "{orphan}" AS SELECT * FROM "{XJOIN}" LIMIT 100')
        con.commit()
    capsys.readouterr()
    assert build_db.main(["--entries-only", "--db-path", str(db)]) == 0
    log = capsys.readouterr().out
    assert f"[INFO] 前に止まった照合の作りかけのテーブル 1 本を消しました（例: {orphan}）" in log
    with sqlite3.connect(db) as con:
        names = _names(con)
        assert orphan not in names and not [n for n in names if n.endswith(build_db.XJOIN_BUILD_SUFFIX)]
        assert con.execute(f'SELECT * FROM "{XJOIN}" ORDER BY rowid').fetchall() == want
    # 照合しない実行（--no-xjoin）でも作りかけは消す
    with sqlite3.connect(db) as con:
        con.execute(f'CREATE TABLE "{orphan}" (x)')
        con.commit()
    assert build_db.main(["--entries-only", "--no-xjoin", "--db-path", str(db)]) == 0
    with sqlite3.connect(db) as con:
        assert orphan not in _names(con)


@pytest.mark.parametrize("where", ["match", "rename"])
def test_crash_inside_the_full_xjoin_removes_the_temp_file_and_never_publishes_without_the_record(xdb, tmp_path, monkeypatch,
                                                                                                  where):
    """全部の照合が、写しの一時ファイルを開いたまま照合の途中で止まっても（match）、一時ファイルは消える（finally）。
    名前の付け替えの直後・記録を書く前に止まっても（rename）、名前の付け替えは記録と同じトランザクションなので取り消され、
    記録の無い照合結果は公開されない（{xname} は無く、作りかけの {xname}__build が残る）。"""
    import build_db
    db = _copy(xdb, tmp_path / "db")
    tmpd = tmp_path / "sqlite_tmp"
    tmpd.mkdir()
    monkeypatch.setenv("SQLITE_TMPDIR", str(tmpd))
    monkeypatch.setenv("SHISU_XJOIN_EXTRACT", "1")
    monkeypatch.setenv("SHISU_XJOIN_CHUNK", "50")
    build = XJOIN + build_db.XJOIN_BUILD_SUFFIX
    seen, now = [], {"table": None}
    real_build = build_db.build_xjoin

    def building(con, entries_table, families=None, record=None, log=print):
        now["table"] = entries_table
        return real_build(con, entries_table, families, record, log)

    monkeypatch.setattr(build_db, "build_xjoin", building)
    if where == "match":
        real = build_db.match_chunk

        def dies(con, cands, source=build_db.UNIFIED, has_cats=False, limit=build_db.DEFAULT_LIMIT):
            if now["table"] == TABLE:                                  # 統合の出馬表の照合の途中で止める
                seen.append(_temp_files(tmpd))
                if len(seen) == 3:
                    raise KeyboardInterrupt
            return real(con, cands, source, has_cats, limit)

        monkeypatch.setattr(build_db, "match_chunk", dies)
    else:
        real = build_db.set_info

        def dies(con, key, value):
            if key == "xjoin_of:" + XJOIN:
                raise sqlite3.OperationalError("disk I/O error")
            return real(con, key, value)

        monkeypatch.setattr(build_db, "set_info", dies)
    with pytest.raises((KeyboardInterrupt, sqlite3.OperationalError)):
        build_db.main(["--entries-only", "--db-path", str(db)])
    import gc
    gc.collect()
    if where == "match":
        assert seen[2] and seen[2][0].startswith(build_db.XJOIN_TEMP_PREFIX)        # 照合の途中では一時ファイルがあった
    assert list(tmpd.iterdir()) == []                                             # 一時ファイルは消えている
    with sqlite3.connect(db) as con:
        names = _names(con)
        assert XJOIN not in names and build in names
        assert build_db.load_xjoin_record(con, XJOIN) is None
        if where == "rename":                                                      # 索引は作りかけの表についたまま
            assert {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND tbl_name = ?", (build,))} \
                == {f"idx_{XJOIN}_cat", f"idx_{XJOIN}_wedge"}


def test_clean_stale_temp_files_removes_files_of_this_process_number(tmp_path, monkeypatch):
    """Docker では build_db.py が毎回 プロセス番号 1 で動くので、強制終了で残った一時ファイルは次の実行と同じ番号になる。
    自分と同じ番号のファイル（今は照合していない）も、止まった実行の残りとして消す。ほかの名前のファイルには触らない。"""
    import os
    import subprocess

    import build_db
    monkeypatch.setenv("SQLITE_TMPDIR", str(tmp_path))
    p = subprocess.Popen(["true"])
    p.wait()
    own = tmp_path / f"{build_db.XJOIN_TEMP_PREFIX}{os.getpid()}_stale.db"
    dead = tmp_path / f"{build_db.XJOIN_TEMP_PREFIX}{p.pid}_x.db-journal"
    live = tmp_path / f"{build_db.XJOIN_TEMP_PREFIX}{os.getppid()}_y.db"
    other = tmp_path / f"{build_db.XJOIN_TEMP_PREFIX}abc.db"
    for f in (own, dead, live, other):
        f.write_bytes(b"x")
    logs = []
    assert build_db.clean_stale_temp_files(log=logs.append) == 2
    assert sorted(f.name for f in tmp_path.iterdir()) == sorted([live.name, other.name])
    assert logs and "前に止まった照合の一時ファイル 2 本" in logs[0]
    assert build_db.clean_stale_temp_files(log=logs.append) == 0 and len(logs) == 1
