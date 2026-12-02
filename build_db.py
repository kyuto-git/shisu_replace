# -*- coding: utf-8 -*-
"""SQLite（racing.db）を構築する。

--mode foragg : agg_csv/agg_master_*.csv.gz（集計結果。master 1本につき1ファイル）→ unified_all（全成績表の縦結合）
                旧来の agg_csv/foragg_*.csv（1表1ファイル）も読める（同じ master の agg_master_*.csv.gz があれば使わない）
                1表ずつのテーブル foragg_* は作らない（2026-11-10〜。同じ行を2回持たない）。前の DB に残っていれば消す
--mode entries: entries_out/*.csv（偏差値付き出馬表）→ entries_*, entries_all, entries_xjoin_*（照合結果の事前計算）
--mode both   : 両方（既定）

テーブル
  __tables_meta__ : table_name, source_file, kind(foragg/entries/xjoin), family, odds_mode, rank_scheme,
                    indicator, region, n_rows。画面はテーブル名を解析せず、この表を見る
                    （kind=foragg の table_name は unified_all の「テーブル名」。その名前の実テーブルは無い）
  unified_all     : 全成績表の縦結合。family / odds_mode / rank_scheme / indicator / region / テーブル名 列付き
                    （作り直しは unified_all__build に作ってから置き換える。途中で止まっても前の unified_all が残る）
  __facets__      : 画面の選択肢（場所・芝・ダ・距離・芝(内・外)）
  entries_*       : 出馬表（キー部品を正規化済み。日付・レースID(新/馬番無) を付与）
  entries_xjoin_* : 出馬表の各馬 × 指数 × family × キー候補 と unified_all の完全一致照合の結果

*_val（勝率・連対率・複勝率・2着率・3着率）は、集計CSVの文字列 '頻度%（推定%）' の括弧内（推定値）で
作り直す。掲示板率_val は頻度のまま。率はすべて 0–100。
WIN / EDGE / WEDGE / adjusted_WEDGE（と adjusted_WEDGE_年数・件数・最終年）は集計CSVの値をそのまま入れる。

--indicators タイムM,対戦M（--mining-only はその短い書き方）: 出馬表（entries_*）を取り込み直したあと、照合結果
  entries_xjoin_* を全部作り直さず、base がその指数の行だけを消して、その指数だけを照合し直す（馬体重の発表後の
  マイニング確定値の差し替え用。ほかの指数の照合結果は前のまま。--mode entries として動く）。
--prune は今回作り直した出馬表の古いテーブル（entries_*・entries_xjoin_*）だけを消す。成績表（unified_all・
__tables_meta__ の kind=foragg・前の版の foragg_*）は触らない（前の版の foragg_* は --mode foragg の入れ替えで消える。
多すぎて残ったときは --fresh）。
"""
from __future__ import annotations

import argparse
import collections
import gc
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
import uuid
import zlib
from pathlib import Path

import pandas as pd

from shisu import config
from shisu import families as fam_registry
from shisu.conditions import CONDITION_COLUMNS, derive, load_inner_lookup, standardize_entries
from shisu.csvio import norm_series, norm_text, read_csv_any
from shisu.matching import (DEFAULT_LIMIT, HIT_COLUMNS, HORSE_COLUMNS, PART_FIELDS, STAT_COLUMNS, UNIFIED,  # noqa: F401
                            XJOIN_COLUMNS, entry_candidates, hit_cats_many, horse_values, indicator_bases, match_bases,
                            rank_text, rules_digest, unified_status)
from shisu.matching import META_COLUMNS as MATCH_META_COLUMNS
from shisu.aggstore import (FLOAT_COLUMNS, INT_COLUMNS, RATE_NAMES, ROW_META, agg_master_files,  # noqa: F401
                            IDENTITY_KEYS, STAMP_SUFFIX, estimate_percent, iter_agg_chunks, legacy_files,
                            master_identity, prepare_agg_frame, read_stamp)
from shisu.csvio import READ_ENCODINGS
from shisu.indicators import canonical_indicator, is_known_indicator
from shisu.naming import (ENTRIES_ALL, ENTRIES_PREFIX, file_stem, parse_agg_master_name,
                          parse_foragg_stem, table_name_for_entries, table_name_for_foragg, xjoin_table_for)
from shisu.odds import ODDS_BREAKS, ODDS_LABELS
from shisu.normalize import (apply_age_class_rule, apply_distance_rules, class_series, distance_series,
                             entry_inner_outer, frame_group_series, infer_entry_weight, race_date,
                             race_id_without_horse, split_surface_distance, weight_series)
from shisu.wedge import WEDGE_COLUMNS

META = "__tables_meta__"
FACETS = "__facets__"
FAMILIES_TABLE = fam_registry.DB_TABLE
UNIFIED_BUILD = UNIFIED + "__build"
MINING_INDICATORS = ("タイムM", "対戦M")
AGG_CHUNK_ROWS = 200_000
# 前の版の1表ずつのテーブル foragg_* を作り直しのときに消す上限。DROP TABLE は1本ごとにスキーマを書き直すので
# 本数の2乗で遅くなる（1.6万本で約13秒、数十万本だと何時間も）。超えたら消さずに残して --fresh を勧める
# （画面は unified_all から読むので、残っていても表示は変わらない）
DROP_TABLE_LIMIT = 5000
READ_ERRORS = (EOFError, OSError, zlib.error, pd.errors.ParserError, pd.errors.EmptyDataError)
META_COLUMNS = ("table_name", "source_file", "kind", "family", "odds_mode", "rank_scheme", "indicator",
                "region", "n_rows")
UNIFIED_TEXT = ("場所", "芝・ダ", "距離", "芝(内・外)", "結合データ")
UNIFIED_STATS = ("件数", "勝率", "連対率", "複勝率", "2着率", "3着率", "掲示板率",
                 "平均着順", "単勝回収値", "複勝回収値", "単勝適正回収値",
                 "提案勝率", "提案連対率", "提案複勝率", "提案2着率", "提案3着率",
                 "勝率_val", "連対率_val", "複勝率_val", "2着率_val", "3着率_val", "掲示板率_val") + WEDGE_COLUMNS
UNIFIED_META = ROW_META        # ("family", "odds_mode", "rank_scheme", "indicator", "region", "テーブル名")
FACET_COLUMNS = ("場所", "芝・ダ", "距離", "芝(内・外)")
XJOIN_BATCH = 5_000             # この行数ごとに INSERT する（1頭ぶんをまとめて持たない）
XJOIN_CHUNK = 100_000           # 1回の一括照合に入れる候補（結合データ, family, 指数）の数（重複なし。SHISU_XJOIN_CHUNK で変えられる）
XJOIN_EXTRACT_MIN_ROWS = 5_000_000   # 成績表がこの行数以上なら、照合の前に「要る行だけの写し」を作る（SHISU_XJOIN_EXTRACT=1/0 で決められる）
XJOIN_EXTRACT_ROW_BYTES = 800   # 写しの1行のおよその大きさ（索引込み。一時ファイルの置き場所の空きの見積もりに使う）
XJOIN_PROGRESS_EVERY = 50       # 何頭ごとに進み具合を出すか
XJ_WANT, XJ_CAND, XJ_UID, XJ_EXT = "xj_want", "xj_cand", "xj_uid", "xj_ext"   # 照合の一時テーブル（temp スキーマ）
XJ_TEMP_TABLES = (XJ_WANT, XJ_CAND, XJ_UID, XJ_EXT)
ENTRIES_ALL_COLUMNS = ("日付", "レースID(新)", "レースID(新/馬番無)", "場 R", "場所", "芝・ダ", "距離",
                       "芝(内・外)", "クラス名", "重量種別", "頭数", "枠番", "枠番グループ", "馬番", "馬名",
                       "騎手", "source_table")
# 出馬表で必ず持たせる列（無ければ空で作る。SQL が存在しない列を参照しないように）
ENTRIES_REQUIRED = ("日付", "レースID(新)", "レースID(新/馬番無)", "場 R", "レース名", "場所", "芝・ダ",
                    "距離", "距離_raw", "芝(内・外)", "クラス名", "クラス名_raw", "重量種別", "頭数",
                    "枠番", "枠番グループ", "馬番", "馬名", "騎手")
_SQL_TYPES = {**{c: "INTEGER" for c in INT_COLUMNS}, **{c: "REAL" for c in STAT_COLUMNS if c.endswith("_val")},
              **{c: "REAL" for c in FLOAT_COLUMNS}}
_SRC_COLS = MATCH_META_COLUMNS + STAT_COLUMNS          # 成績表から照合結果に写す列（matching.HIT_COLUMNS の後ろの部分）
_SRC_SELECT = ", ".join(f's."{c}"' for c in _SRC_COLS)
_SRC_TABLE = _SRC_COLS.index("テーブル名")


def q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


# ---------------------------------------------------------------------------
# メタ情報
# ---------------------------------------------------------------------------
def ensure_meta(con: sqlite3.Connection) -> None:
    con.execute(f"CREATE TABLE IF NOT EXISTS {META} (table_name TEXT PRIMARY KEY, source_file TEXT)")
    have = {r[1] for r in con.execute(f"PRAGMA table_info({META})")}
    for c in META_COLUMNS:
        if c not in have:
            con.execute(f"ALTER TABLE {META} ADD COLUMN {q(c)} {'INTEGER' if c == 'n_rows' else 'TEXT'}")
    con.execute(f"CREATE INDEX IF NOT EXISTS idx_meta_kind ON {META}(kind)")


def replace_meta(con: sqlite3.Connection, kinds: tuple[str, ...], rows: list[dict]) -> None:
    con.execute(f"DELETE FROM {META} WHERE kind IN ({','.join('?' * len(kinds))}) OR kind IS NULL", kinds)
    con.executemany(
        f"INSERT OR REPLACE INTO {META} ({','.join(q(c) for c in META_COLUMNS)}) VALUES ({','.join('?' * len(META_COLUMNS))})",
        [tuple(r.get(c) for c in META_COLUMNS) for r in rows])


def table_exists(con: sqlite3.Connection, name: str) -> bool:
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


BUILD_INFO = "__build_info__"          # DB の作り直しの印（key, value）
UNIFIED_STAMP = "unified_stamp"        # unified_all を入れ替えるたびに変わる値
ODDS_LABELS_OLD = "10倍未満"            # 2026-11-13 までの odds10u（下限なし）
ODDS_INFO = "odds_breaks"              # unified_all の成績表を集計したときのオッズ帯の境目（JSON のリスト。分からなければ "null"）
ODDS_INFO_BUILD = "odds_breaks:build"  # 作り直し中（unified_all__build）の分。swap_unified で ODDS_INFO に移す
XJOIN_INFO = "xjoin_of:"               # + xjoin のテーブル名 → その照合結果が何から作られたか（JSON。xjoin_record）


def set_info(con: sqlite3.Connection, key: str, value: str | None) -> None:
    con.execute(f"CREATE TABLE IF NOT EXISTS {BUILD_INFO} (key TEXT PRIMARY KEY, value TEXT)")
    con.execute(f"INSERT OR REPLACE INTO {BUILD_INFO} (key, value) VALUES (?, ?)", (key, value))


def get_info(con: sqlite3.Connection, key: str) -> str | None:
    if not table_exists(con, BUILD_INFO):
        return None
    r = con.execute(f"SELECT value FROM {BUILD_INFO} WHERE key = ?", (key,)).fetchone()
    return r[0] if r else None


# ---------------------------------------------------------------------------
# 集計結果 → foragg_* / unified_all
# ---------------------------------------------------------------------------
UNIFIED_COLUMNS = UNIFIED_TEXT + UNIFIED_STATS + UNIFIED_META


def _create_unified(con: sqlite3.Connection, name: str) -> None:
    con.execute(f"DROP TABLE IF EXISTS {q(name)}")
    coldefs = ([f"{q(c)} TEXT" for c in UNIFIED_TEXT]
               + [f"{q(c)} {_SQL_TYPES.get(c, 'TEXT')}" for c in UNIFIED_STATS]
               + [f"{q(c)} TEXT" for c in UNIFIED_META])
    con.execute(f"CREATE TABLE {q(name)} ({', '.join(coldefs)})")


def _create_unified_indexes(con: sqlite3.Connection) -> None:
    con.execute(f'CREATE INDEX idx_unified_match ON {UNIFIED}("結合データ", "family", "indicator")')
    con.execute(f'CREATE INDEX idx_unified_table ON {UNIFIED}("テーブル名")')
    # 横断ランキング（/ の「まとめて表示」）を WEDGE 系で並べ替えるときに使う
    con.execute(f'CREATE INDEX idx_unified_wedge ON {UNIFIED}("WEDGE")')
    con.execute(f'CREATE INDEX idx_unified_adj_wedge ON {UNIFIED}("adjusted_WEDGE")')


class _AggLoad:
    """成績表を unified_all__build に流し込みながら、__tables_meta__・__facets__ の材料を数える。"""

    def __init__(self, con: sqlite3.Connection, active: dict[str, set[str]]):
        self.con = con
        self.active_keys = {f"{n}\t{sc}" for n, schemes in active.items() for sc in schemes}
        self.meta: dict[str, dict] = {}
        self.facets: dict[str, set] = {c: set() for c in FACET_COLUMNS}
        self.rows = 0
        self.inactive_rows = 0
        self.inactive_files: list[str] = []
        self.failed: list[str] = []
        self._ins = (f"INSERT INTO {q(UNIFIED_BUILD)} ({', '.join(q(c) for c in UNIFIED_COLUMNS)}) "
                     f"VALUES ({', '.join('?' * len(UNIFIED_COLUMNS))})")

    def insert(self, df: pd.DataFrame, source_file: str, meta: dict, facets: dict) -> int:
        """df（成績表の行。ROW_META の列つき・文字列）を入れる。今の family に無い行は入れない。"""
        key = df["family"].astype(str) + "\t" + df["rank_scheme"].astype(str)
        act = key.isin(self.active_keys)
        self.inactive_rows += int((~act).sum())
        df = df[act]
        if df.empty:
            return 0
        df = prepare_agg_frame(df)
        for c in UNIFIED_COLUMNS:
            if c not in df.columns:
                df[c] = None
        sub = df[list(UNIFIED_COLUMNS)].astype(object)
        sub = sub.where(sub.notna(), None)
        self.con.executemany(self._ins, sub.itertuples(index=False, name=None))
        for c in FACET_COLUMNS:
            v = df[c]
            facets[c].update(v[v.notna() & (v != "")].astype(str).unique().tolist())
        grp = df.groupby(["テーブル名", "family", "odds_mode", "rank_scheme", "indicator", "region"], sort=False).size()
        for (t, fam, mode, sc, ind, reg), n in grp.items():
            m = meta.setdefault(t, {"table_name": t, "source_file": source_file, "kind": "foragg", "family": fam,
                                    "odds_mode": mode, "rank_scheme": sc, "indicator": ind, "region": reg,
                                    "n_rows": 0})
            m["n_rows"] += int(n)
        return len(df)

    def load_file(self, read, source_file: str) -> int:
        """read(encoding) が返す DataFrame の列（chunk の並び）を1ファイル分として入れる。読めない符号化なら
        そのファイルの分を戻して次の符号化で読み直す。戻り値は入れた行数（読めなければ -1）。"""
        last = None
        for enc in READ_ENCODINGS:
            meta, facets, n = {}, {c: set() for c in FACET_COLUMNS}, 0
            inactive0 = self.inactive_rows
            self.con.commit()
            self.con.execute("SAVEPOINT agg_file")
            try:
                for df in read(enc):
                    n += self.insert(df, source_file, meta, facets)
            except UnicodeDecodeError as e:
                last = e
                self.con.execute("ROLLBACK TO agg_file")
                self.con.execute("RELEASE agg_file")
                self.inactive_rows = inactive0
                continue
            except READ_ERRORS as e:            # 途中で切れた gzip・壊れた CSV: そのファイルだけ戻して飛ばす
                self.con.execute("ROLLBACK TO agg_file")
                self.con.execute("RELEASE agg_file")
                self.inactive_rows = inactive0
                print(f"[ERROR] {source_file}: 読めません（{type(e).__name__}: {e}）。このファイルは取り込みません"
                      "（途中で切れている可能性。aggregate_stats_ver2.py --resume で作り直せます）", file=sys.stderr)
                self.failed.append(source_file)
                return -1
            except BaseException:
                self.con.execute("ROLLBACK TO agg_file")
                self.con.execute("RELEASE agg_file")
                raise
            self.con.execute("RELEASE agg_file")
            self.con.commit()
            for t, m in meta.items():
                if t in self.meta:                       # 同じテーブル名が2つのファイルにある（ふつうは無い）
                    self.meta[t]["n_rows"] += m["n_rows"]
                else:
                    self.meta[t] = m
            for c in FACET_COLUMNS:
                self.facets[c] |= facets[c]
            self.rows += n
            return n
        print(f"[foragg] SKIP（{READ_ENCODINGS} で読めません）: {source_file} ({last})", file=sys.stderr)
        self.failed.append(source_file)
        return -1


def _header(read) -> list[str] | None:
    """見出しの列（符号化を順に試す）。読めない（壊れた・空・途中で切れた）ときは READ_ERRORS を投げる。"""
    for enc in READ_ENCODINGS:
        try:
            for df in read(enc, nrows=0):
                return list(df.columns)
            return []
        except UnicodeDecodeError:
            continue
    return None


def load_agg_tables(con: sqlite3.Connection, agg_dir: Path) -> tuple[list[dict], int, dict[str, set]]:
    """成績表（agg_master_*.csv.gz と旧来の foragg_*.csv）を unified_all__build に入れる。
    戻り値は (__tables_meta__ の行, WEDGE 列が無い旧形式の本数＋読めなかった本数, __facets__ の値)。
    unified_all はまだ置き換えない（swap_unified で置き換える）。"""
    masters = agg_master_files(agg_dir)
    legacy = legacy_files(agg_dir)
    if not masters and not legacy:
        print(f"[foragg] 集計CSVがありません: {agg_dir}（aggregate_stats_ver2.py を先に実行）")
        set_info(con, ODDS_INFO_BUILD, json.dumps(list(ODDS_BREAKS)))
        con.commit()
        return [], 0, {c: set() for c in FACET_COLUMNS}
    _create_unified(con, UNIFIED_BUILD)
    con.commit()
    active = {f.name: set(f.schemes) for f in fam_registry.active()}
    load = _AggLoad(con, active)
    skipped, old_format, shadowed = 0, [], 0
    stamps: dict[str, str] = {}
    breaks_seen: set[str] = set()         # 成績表ごとの、集計したときのオッズ帯の境目（印に無ければ "null" = 前の版）
    rebuilt: list[str] = []
    master_dir = config.master_dir()
    # 旧来の foragg_*.csv を使わない master = agg_master のファイルがある master（読めなかったものも。
    # 壊れた agg_master の代わりに前の版の古い成績表を黙って使わないように）
    sources = {parse_agg_master_name(p.name) for p in masters}
    # 今の版で集計して0行だった master（印だけがあり成績表のファイルは無い）も、旧来のファイルを使わない
    sources |= {parse_agg_master_name(p.name[:-len(STAMP_SUFFIX)])
                for p in Path(agg_dir).glob(f"agg_master_*{STAMP_SUFFIX}")} - {None}
    loaded_sources = set()
    legacy_sources: set[str] = set()
    for p in masters:
        source = parse_agg_master_name(p.name)
        read = lambda enc, nrows=None, _p=p: (                         # noqa: E731
            iter_agg_chunks(_p, AGG_CHUNK_ROWS, enc) if nrows is None else
            iter([pd.read_csv(_p, compression="gzip", encoding=enc, dtype=str, keep_default_na=False, nrows=nrows)]))
        try:
            cols = _header(read)
        except READ_ERRORS as e:
            print(f"[ERROR] {p.name}: 読めません（{type(e).__name__}: {e}）。このファイルは取り込みません"
                  "（壊れている・途中で切れている可能性。aggregate_stats_ver2.py --resume で作り直せます）", file=sys.stderr)
            load.failed.append(p.name)
            continue
        if cols is None:
            print(f"[foragg] SKIP（{READ_ENCODINGS} で読めません）: {p.name}", file=sys.stderr)
            load.failed.append(p.name)
            continue
        if not {"結合データ", "件数", *ROW_META} <= set(cols):
            print(f"[foragg] SKIP（master ごとの成績表の形ではありません）: {p.name}", file=sys.stderr)
            skipped += 1
            continue
        if [c for c in WEDGE_COLUMNS if c not in cols]:
            old_format.append(p.name)
            continue
        n = load.load_file(read, p.name)
        if n < 0:
            continue
        loaded_sources.add(source)
        st = read_stamp(p) or {}
        stamps[p.name] = st.get("settings", "")
        breaks_seen.add(json.dumps(st.get("odds_breaks")))
        # 成績表を作ったあとに replace が master を作り直したか（読んだ場所に無ければ master_csv の同じ名前で。
        # 比べるのは大きさと中身の指紋。更新時刻はコピー・Docker のマウントで変わるので使わない）
        m = Path(st.get("master_path") or "")
        if not (st.get("master_path") and m.exists()):
            m = master_dir / str(st.get("master", ""))
        if st.get("master") and st.get("master_fingerprint") and m.is_file():
            cur = master_identity(m)
            if any(cur[k] != st.get(k) for k in IDENTITY_KEYS):
                rebuilt.append(p.name)
        print(f"[foragg] {p.name}: {n} rows", flush=True)
    for p in legacy:
        info = parse_foragg_stem(file_stem(p.name))
        if info is None:
            print(f"[foragg] SKIP（ファイル名が規約外・旧仕様）: {p.name}", file=sys.stderr)
            skipped += 1
            continue
        if info["source"] in sources:
            shadowed += 1                 # 同じ master の agg_master_*.csv.gz を使う
            continue
        if info["scheme"] not in active.get(info["family"], set()):
            load.inactive_files.append(p.name)   # 前の実行の別の family・スキームの成績表（families.json に無い）
            continue
        df = read_csv_any(p)
        if "結合データ" not in df.columns or "件数" not in df.columns:
            print(f"[foragg] SKIP（集計結果ではありません）: {p.name}", file=sys.stderr)
            skipped += 1
            continue
        if [c for c in WEDGE_COLUMNS if c not in df.columns]:   # Phase 3 より前の aggregate の出力
            old_format.append(p.name)
            continue
        if df.empty:
            continue
        df = df.assign(family=info["family"], odds_mode=info["mode"], rank_scheme=info["scheme"],
                       indicator=info["indicator"], region=info["region"], テーブル名=table_name_for_foragg(p.name))
        if load.load_file(lambda enc, _df=df: iter([_df]), p.name) >= 0:
            legacy_sources.add(info["source"])
    rows = sorted(load.meta.values(), key=lambda m: m["table_name"])
    print(f"[foragg] loaded {len(rows)} tables / {load.rows} rows（master ごとの成績表 {len(loaded_sources)} 本・"
          f"旧来の成績表 {len(legacy) - shadowed} 本 / skip {skipped}）")
    if shadowed:
        print(f"[INFO] 旧来の成績表 foragg_*.csv {shadowed} 本は、同じ master の agg_master_*.csv.gz があるので使いませんでした"
              "（aggregate_stats_ver2.py --clean で消せます）")
    if load.inactive_rows or load.inactive_files:
        ex = f"（例: {load.inactive_files[0]}）" if load.inactive_files else ""
        print(f"[WARN] 今の family（agg_csv/families.json）に無い成績表は取り込みませんでした: 行 {load.inactive_rows}・"
              f"旧来のファイル {len(load.inactive_files)} 本{ex}。前の実行の残りなので aggregate_stats_ver2.py --clean で消せます",
              file=sys.stderr)
    if old_format:
        print(f"[ERROR] WEDGE 列の無い旧形式の成績表が {len(old_format)} 本あり、取り込みませんでした"
              f"（例: {old_format[0]}）。aggregate_stats_ver2.py --clean を実行し直してください", file=sys.stderr)
    ids = set(stamps.values()) - {""}
    no_stamp = [n for n, v in stamps.items() if not v]
    if len(ids) > 1 or no_stamp:
        print(f"[WARN] master ごとの成績表に、違う設定（family・コンパクト化・WEDGE など）で作られたもの、または書き終わりの印"
              f"（.done）が無いものがあります（設定 {len(ids)} 通り・印が無いもの {len(no_stamp)} 本"
              + (f"。例: {no_stamp[0]}" if no_stamp else "") + "）。印が無いのは、集計の間に master が作り直された・前の版の"
              "aggregate で作ったものです。aggregate_stats_ver2.py --resume で今の設定にそろえてから作り直してください",
              file=sys.stderr)
    if legacy_sources:
        msg = (f"旧来の成績表 foragg_*.csv を使いました（{len(legacy_sources)} master。例: {sorted(legacy_sources)[0]}）。"
               "作ったときの設定が分からないので、aggregate_stats_ver2.py --clean で作り直すのがおすすめです")
        print(("[WARN] " if loaded_sources else "[INFO] ") + msg, file=sys.stderr if loaded_sources else sys.stdout)
    if rebuilt:
        print(f"[WARN] 成績表を作ったあとに master が作り直されています（{len(rebuilt)} 本。例: {rebuilt[0]}）。"
              "aggregate_stats_ver2.py --resume で作り直してください", file=sys.stderr)
    # オッズ帯の境目: 全部の成績表が同じ境目で集計されていればその値、混ざっている・印に無い（前の版）・旧来のファイルなら "null"
    if legacy_sources:
        breaks_seen.add("null")
    breaks = breaks_seen.pop() if len(breaks_seen) == 1 else ("null" if breaks_seen else json.dumps(list(ODDS_BREAKS)))
    set_info(con, ODDS_INFO_BUILD, breaks)
    if breaks != json.dumps(list(ODDS_BREAKS)):
        print(f"[INFO] この成績表は、オッズ帯の前の区切り（{ODDS_LABELS_OLD}。単勝{ODDS_BREAKS[0]:g}倍未満の馬も入る）で集計したものを"
              f"含みます。「{ODDS_LABELS['odds10u']}」にするには aggregate_stats_ver2.py（--resume でも全部作り直します）→ "
              "build_db.py --fresh を実行してください（それまで画面に注意書きが出ます）")
    con.commit()
    return rows, len(old_format) + len(load.failed), load.facets


def drop_table_level_foragg(con: sqlite3.Connection, limit: int | None = None) -> tuple[int, int]:
    """前の版の build_db が作った1表ずつのテーブル foragg_*（今は作らない。unified_all と同じ行）を消す。
    limit（既定 DROP_TABLE_LIMIT）本を超えるときは消さない（遅いので）。戻り値は (消した本数, 残した本数)。"""
    names = [r[0] for r in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'foragg\\_%' ESCAPE '\\'")]
    if len(names) > (DROP_TABLE_LIMIT if limit is None else limit):
        return 0, len(names)
    for t in names:
        con.execute(f"DROP TABLE IF EXISTS {q(t)}")
    return len(names), 0


def swap_unified(con: sqlite3.Connection, facets: dict[str, set] | None = None) -> None:
    """unified_all__build を unified_all にする（索引・__facets__ も作る）。前の unified_all・1表ずつの foragg_* は消す。"""
    con.commit()
    con.execute("BEGIN")
    n_old, n_left = drop_table_level_foragg(con)
    con.execute(f"DROP TABLE IF EXISTS {UNIFIED}")
    con.execute(f"ALTER TABLE {q(UNIFIED_BUILD)} RENAME TO {UNIFIED}")
    _create_unified_indexes(con)
    rebuild_facets(con, facets)
    set_info(con, UNIFIED_STAMP, uuid.uuid4().hex)    # これより前に作った照合結果（xjoin）は古い成績表のもの
    set_info(con, ODDS_INFO, get_info(con, ODDS_INFO_BUILD) or "null")
    con.execute(f"DELETE FROM {BUILD_INFO} WHERE key = ?", (ODDS_INFO_BUILD,))
    n = con.execute(f"SELECT COUNT(*) FROM {UNIFIED}").fetchone()[0]
    print(f"[foragg] unified_all: {n} rows" + (f"（前の版の1表ずつのテーブル foragg_* {n_old} 個を消しました）" if n_old else ""))
    if n_left:
        print(f"[WARN] 前の版の1表ずつのテーブル foragg_* が {n_left} 個残っています（多すぎて消すと時間がかかるので残しました。"
              "画面は unified_all から読むので表示には使いません）。DB を小さくするには build_db.py --fresh で作り直してください",
              file=sys.stderr)


def rebuild_facets(con: sqlite3.Connection, facets: dict[str, set] | None = None) -> None:
    """__facets__（画面の選択肢）。facets を渡せばその値、無ければ unified_all から数える。"""
    con.execute(f"DROP TABLE IF EXISTS {FACETS}")
    con.execute(f"CREATE TABLE {FACETS} (col TEXT, val TEXT)")
    for c in FACET_COLUMNS:
        if facets is not None:
            con.executemany(f"INSERT INTO {FACETS} VALUES (?, ?)", [(c, v) for v in sorted(facets.get(c, ()))])
        else:
            con.execute(f"INSERT INTO {FACETS} SELECT ?, v FROM (SELECT DISTINCT {q(c)} AS v FROM {UNIFIED} "
                        f"WHERE {q(c)} IS NOT NULL AND {q(c)} <> '')", (c,))


# ---------------------------------------------------------------------------
# 出馬表
# ---------------------------------------------------------------------------
def _first_nonempty(df: pd.DataFrame, names: tuple[str, ...]) -> pd.Series:
    out = pd.Series("", index=df.index, dtype=object)
    for n in names:
        if n in df.columns:
            v = norm_series(df[n])
            out = out.where(out != "", v)
    return out


def entry_perf_values(raw: pd.DataFrame) -> tuple[dict, dict]:
    """出馬表（calc_entry_hensachi の出力）の 過去SP・ST の列 → (指数名 → 値, 種類 → 過去{種類}_3走平均 の順位)。
    列が無い指数は入れない（calc が 過去SP・ST を計算していない出馬表では、今走の基準比・3走順は空になる）。"""
    from shisu import baselines
    values = {name: raw[name] for names in baselines.NOW_INDICATORS.values() for name in names if name in raw.columns}
    ranks = {kind: raw[f"{name}_順位"] for kind, name in baselines.RANK_INDICATOR.items() if f"{name}_順位" in raw.columns}
    return values, ranks


def normalize_entries_df(raw: pd.DataFrame, inner_lookup: dict | None = None, marks=None, history=None,
                         tables=None, baba_turf: str = "auto", baba_dirt: str = "auto",
                         use_perf: bool = True, baba_by_place=None) -> pd.DataFrame:
    """出馬表（calc_entry_hensachi の出力）を、キーの部品が過去側と同じ表記になるよう正規化する。
    条件（shisu/conditions.py）の列も足す。inner_lookup は前走の内外を引く表（replace が master_csv/ に書く）。
    marks は外部レース印（race_marks.RaceMarks。前走メンバーLv など）、history は馬ごとの過去走の履歴
    （past_perf_indices.History。近5走同条件・近5走同場・前走の基準比）。どちらも過去側（replace）と同じ関数を通す。
    tables は3着内基準値（baselines.Baseline の {SP, ST}）。baba_turf・baba_dirt は今走の馬場の想定（基準値を引くときに使う。
    auto なら出馬表の 馬場状態 の列、無ければ 良）。無ければその列は空。use_perf=False なら、出馬表の 過去SP・ST の列を
    使わない（今走基準比・3走順が空。replace --no-past-perf の master と同じ）。
    baba_by_place は場所別の想定（{場所: {"turf": 値, "dirt": 値}}。その場所のその芝・ダは、全体の想定より先に使う）。"""
    df = raw.copy()
    if df.columns.duplicated().any():
        df = df.loc[:, ~df.columns.duplicated()]
    raw = df
    targets = None
    parts = None
    if tables or history is not None:
        # 基準値を引く部品（芝ダ・距離・クラス・馬場・場所）も、下で書き換える前の元の列から取る
        from shisu import baselines
        parts = baselines.today_parts(df)
        perf_values, perf_ranks = entry_perf_values(df) if use_perf else ({}, {})
    if history is not None:
        # 近5走の要約条件に使う列（馬・日付・場所・芝ダ・距離）は、元の列から先に取る
        # （下で 距離 をレンジ統合後の値（16-18 など）に、芝・ダ を障害の印に書き換えるため）
        from shisu import past_perf_indices as PP
        targets = PP.target_frame(df)
    rid = norm_series(df["レースID(新)"]) if "レースID(新)" in df.columns else pd.Series("", index=df.index)
    given = df["レースID(新/馬番無)"] if "レースID(新/馬番無)" in df.columns else None
    df["レースID(新)"] = rid
    df["日付"] = _first_nonempty(df, ("日付",)).where(lambda s: s != "", race_date(rid))
    df["場 R"] = _first_nonempty(df, ("場 R", "場R"))
    rid_nh = race_id_without_horse(rid, given)
    # レースIDが無い出馬表は「日付_場 R」でレースを識別する（全馬が1レースにまとまらないように）
    fallback = (df["日付"].astype(str) + "_" + df["場 R"].astype(str)).where(df["場 R"] != "", "")
    df["レースID(新/馬番無)"] = rid_nh.where(rid_nh != "", fallback)
    df["レース名"] = _first_nonempty(df, ("レース名",))
    df["場所"] = _first_nonempty(df, ("場所",))
    surface, dist_raw = split_surface_distance(_first_nonempty(df, ("芝・ダ", "芝ダ")), _first_nonempty(df, ("距離",)))
    # 障害レース: TARGET の出馬表は 芝ダ に「ダ」「芝」と入り、今芝ダ・レース名（障害…）・トラックコードで分かる。
    # 過去側は障害を集計していないので「障」にして、どの family のキーも作らない（matching.is_jump_row）
    track = pd.to_numeric(_first_nonempty(df, ("トラックコード(JV)", "トラックコード")), errors="coerce")
    jump = ((_first_nonempty(df, ("今芝ダ", "今芝・ダ")) == "障") | (surface == "障")
            | df["レース名"].astype(str).str.startswith("障害") | (track >= 51).fillna(False))
    surface = surface.where(~jump, "障")
    df["芝・ダ"] = surface
    dnum = distance_series(dist_raw)
    df["距離_raw"] = dnum.astype(object).where(dnum.notna(), "").map(lambda v: "" if v == "" else str(int(v)))
    if "外回り" in raw.columns:
        inner = pd.Series([entry_inner_outer(p, s, g) for p, s, g in zip(df["場所"], df["芝・ダ"], raw["外回り"])],
                          index=df.index, dtype=object)
    elif "芝(内・外)" in raw.columns:
        inner = norm_series(raw["芝(内・外)"])
    else:
        inner = pd.Series([entry_inner_outer(p, s, "") for p, s in zip(df["場所"], df["芝・ダ"])],
                          index=df.index, dtype=object)
    dist, inner = apply_distance_rules(df["場所"], df["芝・ダ"], distance_series(df["距離_raw"]), inner)
    df["距離"] = dist
    df["芝(内・外)"] = inner
    cls_raw = _first_nonempty(df, ("クラス名", "クラス"))
    df["クラス名_raw"] = cls_raw
    cls = class_series(cls_raw)
    if "重量種別" in raw.columns and (norm_series(raw["重量種別"]) != "").any():
        weight = weight_series(raw["重量種別"])
    else:
        age = _first_nonempty(df, ("年限定",))
        weight = pd.Series([infer_entry_weight(rn, a, c) for rn, a, c in zip(df["レース名"], age, cls)],
                           index=df.index, dtype=object)
    df["重量種別"] = weight
    df["クラス名"] = apply_age_class_rule(cls, weight)
    df["頭数"] = _first_nonempty(df, ("頭数", "頭"))
    df["枠番"] = _first_nonempty(df, ("枠番", "枠"))
    df["枠番グループ"] = frame_group_series(df["枠番"], df["頭数"])
    df["馬番"] = _first_nonempty(df, ("馬番",))
    df["馬名"] = _first_nonempty(df, ("馬名", "馬名S", "馬名1", "出走馬名"))
    df["騎手"] = _first_nonempty(df, ("騎手", "騎手名"))
    for c in ENTRIES_REQUIRED:
        if c not in df.columns:
            df[c] = ""
    recent = PP.recent_form(targets, history) if targets is not None else None
    std = standardize_entries(raw, df)
    perf = None
    if parts is not None:
        perf = baselines.conditions(parts, std["前走RID16"], history, tables, perf_values, perf_ranks, baba_turf, baba_dirt,
                                    baba_by_place=baba_by_place)
    cond = derive(std, inner_lookup, marks, recent, perf)
    for c in CONDITION_COLUMNS:
        df[c] = cond[c]
    return df


def entries_side_sources(log=print, marks_dir=None, no_marks: bool = False):
    """出馬表の条件に使う (外部レース印, 馬ごとの過去走の履歴)。
    レース印は race_marks/ にファイルがあればそれ、無ければ master_csv/__race_marks__.csv.gz。
    marks_dir・no_marks を指定しなければ、replace の読み方（master_csv/__race_marks__.json）に合わせる
    （replace が --no-race-marks なら読まない・--marks-dir ならそのフォルダ）。
    履歴は master_csv/__horse_perf_history__.csv.gz（基本CSV・結果指数が変わっていれば作り直す。calc_entry_hensachi と同じ）。
    読めなければ、その条件を空にして続ける（WARN）。"""
    from shisu import past_perf_indices as PP
    from shisu import race_marks
    try:
        if no_marks:
            marks = None
        elif marks_dir is not None:
            marks = race_marks.load(marks_dir, log=log, enabled=True)
        else:
            marks = race_marks.load(log=log)
    except Exception as e:
        log(f"[WARN] 外部レース印を読めません（{type(e).__name__}: {e}）。前走メンバーLv などは空にします")
        marks = None
    try:
        history = PP.get_history(log=log)
    except Exception as e:
        log(f"[WARN] 過去走の履歴を用意できません（{type(e).__name__}: {e}）。近5走の条件は空にします")
        history = None
    return marks, history


def entries_baselines(baba_turf=None, baba_dirt=None, log=print, entries_dir=None,
                      baba_place=None) -> tuple[dict, str, str, bool, dict]:
    """出馬表の基準比の条件に使う (3着内基準値の表, 芝の想定馬場, ダの想定馬場, 過去SP・ST の値を使うか, 場所別の想定)。
    基準値は master と同じもの（replace が master_csv/ に写したもの。記録が無ければ基準値マスタ shisu/data/）。
    想定の馬場は、引数（auto / 良 / 稍 / 重 / 不 / 稍・重）→ 省いたほうは calc_entry_hensachi が 過去SP・ST の計算に
    使った想定（entries_out/past_perf_baba.json）→ 設定ファイル past_perf_settings.json（/ingest の画面で選んだ値）→ auto。
    場所別の想定（baba_place = --baba-place の指定のリスト）も同じ順: 書いた (場所, 芝・ダ) はその値、書かなかったものは
    calc_entry_hensachi が使った想定の by_place → 設定ファイルの by_place。その場所のその芝・ダは、全体の想定より先に使う。
    replace を --no-past-perf で回した master（記録の past_perf が false）なら、今走基準比・3走順は付けない（master と同じ）。"""
    from shisu import baselines
    from shisu import past_perf_indices as PP
    try:
        tables = baselines.load_for_master(log=log)
    except Exception as e:
        log(f"[WARN] 3着内基準値を読めません（{type(e).__name__}: {e}）。基準比の条件は空にします")
        tables = {}
    meta = baselines.load_meta()
    use_perf = bool(meta.get("past_perf", True)) if meta else True
    used = PP.load_used_baba(entries_dir) if entries_dir is not None else None
    saved = used or PP.load_settings()
    turf = baselines.norm_baba_choice(saved["baba_turf"] if baba_turf is None else baba_turf)
    dirt = baselines.norm_baba_choice(saved["baba_dirt"] if baba_dirt is None else baba_dirt)
    cli_place = PP.parse_baba_place(baba_place, baselines.norm_baba_choice)
    by_place = PP.merge_baba_place(saved.get("by_place"), cli_place, baselines.norm_baba_choice)
    if tables:
        show = lambda v: "自動（出馬表の 馬場状態 の列。無ければ 良）" if v == baselines.BABA_AUTO else v
        src = "" if (baba_turf is not None and baba_dirt is not None) else (
            "（指定の無いほうは calc_entry_hensachi が使った想定）" if used else "")
        each = ""
        if by_place:
            names = dict(PP.PLACE_SURFACES)
            each = "／場所別: " + ", ".join(
                f"{place}({'・'.join(f'{names[k]} {v}' for k, v in d.items())})" for place, d in by_place.items())
            if used and used.get("by_place") and any(k not in cli_place.get(place, {}) for place, d in by_place.items() for k in d):
                each += "（calc_entry_hensachi が使った想定）"
        log(f"[INFO] 3着内基準値: {'・'.join(f'{k} {len(t)} セル' for k, t in tables.items())}"
            f"／今走の馬場の想定 芝 {show(turf)}・ダ {show(dirt)}{src}{each}")
    if not use_perf:
        log("[INFO] 3着内基準値: master は 過去SP・ST の8指数なし（replace --no-past-perf）で作られているので、"
            "出馬表にも 今走基準比・過去SP/ST 3走順 は付けません")
    return tables, turf, dirt, use_perf, by_place


def load_entries_tables(con: sqlite3.Connection, entries_dir: Path, marks_dir=None, no_marks: bool = False,
                        baba_turf=None, baba_dirt=None, baba_place=None) -> list[dict]:
    files = sorted(Path(entries_dir).glob("*.csv"))
    if not files:
        print(f"[entries] 出馬表CSVがありません: {entries_dir}")
        return []
    loaded = []
    inner = load_inner_lookup()
    marks, history = entries_side_sources(marks_dir=marks_dir, no_marks=no_marks)
    tables, turf, dirt, use_perf, by_place = entries_baselines(baba_turf, baba_dirt, entries_dir=entries_dir,
                                                               baba_place=baba_place)
    for p in files:
        df = normalize_entries_df(read_csv_any(p), inner, marks, history, tables, turf, dirt, use_perf, by_place)
        tname = table_name_for_entries(p.name)
        df.to_sql(tname, con, if_exists="replace", index=False)
        con.execute(f'CREATE INDEX IF NOT EXISTS {q("idx_" + tname + "_race")} ON {q(tname)}("レースID(新/馬番無)")')
        con.execute(f'CREATE INDEX IF NOT EXISTS {q("idx_" + tname + "_date")} ON {q(tname)}("日付", "場所")')
        bases = indicator_bases(df.columns)
        old_format = [b for b in bases if f"{b}_順位帯_s1" not in df.columns]
        if old_format:
            print(f"[WARN] {p.name}: 旧形式の出馬表です（{', '.join(old_format)} に 順位帯_s1/s2 が無い）。"
                  "calc_entry_hensachi.py で作り直してください", file=sys.stderr)
        loaded.append({"table_name": tname, "source_file": p.name, "kind": "entries", "n_rows": int(len(df)),
                       "indicator": ",".join(bases)})
        print(f"[entries] loaded: {p.name} -> {tname} ({len(df)} rows, 指数 {len(bases)})")
    return loaded


def build_entries_all(con: sqlite3.Connection, loaded: list[dict]) -> None:
    con.execute(f"DROP TABLE IF EXISTS {ENTRIES_ALL}")
    con.execute(f"CREATE TABLE {ENTRIES_ALL} ({', '.join(q(c) + ' TEXT' for c in ENTRIES_ALL_COLUMNS)})")
    for t in loaded:
        cols = [q(c) for c in ENTRIES_ALL_COLUMNS[:-1]]
        con.execute(f"INSERT INTO {ENTRIES_ALL} SELECT {', '.join(cols)}, ? FROM {q(t['table_name'])}",
                    (t["table_name"],))


def _env_int(name: str, default: int) -> int:
    try:
        v = int(os.environ.get(name, ""))
    except ValueError:
        return default
    return v if v > 0 else default


def _drop_temp(con) -> None:
    for t in XJ_TEMP_TABLES:
        try:
            con.execute(f"DROP TABLE IF EXISTS temp.{t}")
        except sqlite3.Error:
            pass


XJOIN_CATS_BATCH = 20_000        # 区分（hit_cat・low_tail_cat）をまとめて判定する行数


def match_chunk(con, cands: list[tuple[str, str, str]], source: str = UNIFIED, has_cats: bool = False,
                limit: int = DEFAULT_LIMIT) -> dict[int, list[tuple]]:
    """候補のまとまりの一括照合。cands = 重複の無い (結合データ, family, 指数) の並び（並べ替えておくと索引を順に引ける）。
    一時テーブルに入れて source（unified_all か、その写し temp.xj_ext）と1回の JOIN で引く。
    戻り値: cands の中の位置 → ヒット行（_SRC_COLS の値 + (hit_cat, low_tail_cat) のタプル）のリスト。ヒットの無い候補は入らない。
    1つの候補のヒット行は 複勝率_val・連対率_val の大きい順（同じなら成績表の行の順）で limit 行まで ＝ その場照合
    （matching.query_hit_rows: ORDER BY 複勝率_val DESC, 連対率_val DESC LIMIT 50）と同じ行・同じ順。"""
    con.execute(f"DELETE FROM temp.{XJ_WANT}")
    con.executemany(f"INSERT INTO temp.{XJ_WANT}(cid, k, f, i) VALUES (?, ?, ?, ?)",
                    ((n, k, f, i) for n, (k, f, i) in enumerate(cands)))
    cur = con.execute(
        f'SELECT c.cid, {_SRC_SELECT}{", s.hit_cat, s.low_tail_cat" if has_cats else ""} '
        f'FROM temp.{XJ_WANT} c CROSS JOIN {source} s '
        'ON s."結合データ" = c.k AND s."family" = c.f AND s."indicator" = c.i '
        'ORDER BY c.cid, s."複勝率_val" DESC, s."連対率_val" DESC, s.rowid')
    out: dict[int, list[tuple]] = {}
    now, bucket = None, []
    for r in cur:
        if r[0] != now:
            now = r[0]
            bucket = out[now] = []
        if len(bucket) < limit:
            bucket.append(tuple(r[1:]))
    if not has_cats:                       # 区分は、まとまりの行をまとめて判定して付ける
        flat = [(cid, n) for cid, rows in out.items() for n in range(len(rows))]
        for i in range(0, len(flat), XJOIN_CATS_BATCH):
            part = flat[i:i + XJOIN_CATS_BATCH]
            cats = hit_cats_many([cands[cid][0] for cid, _n in part], [out[cid][n] for cid, n in part], _SRC_COLS)
            for (cid, n), c in zip(part, cats):
                out[cid][n] = out[cid][n] + c
    return out


def _temp_free() -> int | None:
    """SQLite が一時ファイルを置くフォルダの空き（バイト）。分からなければ None。"""
    for d in [os.environ.get("SQLITE_TMPDIR"), os.environ.get("TMPDIR"), "/var/tmp", "/usr/tmp", "/tmp", "."]:
        if d and os.path.isdir(d) and os.access(d, os.W_OK):
            try:
                return shutil.disk_usage(d).free
            except OSError:
                return None
    return None


def use_extract(con) -> bool:
    """照合の前に「要る行だけの写し」を作るか。SHISU_XJOIN_EXTRACT=1 / 0 で決められる。既定（auto）は、成績表
    （unified_all）が XJOIN_EXTRACT_MIN_ROWS 行以上のとき。"""
    mode = os.environ.get("SHISU_XJOIN_EXTRACT", "auto").strip().lower()
    if mode in ("0", "off", "no", "false"):
        return False
    if mode in ("1", "on", "yes", "true"):
        return True
    n = con.execute(f"SELECT MAX(rowid) FROM {UNIFIED}").fetchone()[0] or 0
    return n >= XJOIN_EXTRACT_MIN_ROWS


def build_extract(con, rows: list[dict], bases: list[str], families: tuple, log=print, label: str = "") -> bool:
    """照合に要る成績表の行だけの写し temp.xj_ext を作る（作れたら True。作らなかったら False ＝ unified_all を直接引く）。

    成績表が大きい（100GB 級）と、候補を1つずつ・馬の順に引く照合は、索引と行をばらばらの場所から読むことになり、
    読み込みの待ちが時間のほとんどを占める。そこで照合の前に、
      1. 全部の馬の候補 (結合データ, family, 指数) を重複なしで一時テーブルに集める（索引の順 ＝ 主キーの順に並ぶ）
      2. 索引（idx_unified_match）だけを、その順に1回たどって、当たる行の番号（rowid）を集める（行の本体は読まない）
      3. 行の本体を、番号の順に1回だけ読んで写す（同じ行を何頭ぶんも読み直さない・前から後ろへ読む）。区分（hit_cat・
         low_tail_cat）も、このときに1行につき1回だけ計算する
    としておき、照合は小さな写しに対して行う。写しは SQLite の一時ファイル（SQLITE_TMPDIR・TMPDIR・/var/tmp・/tmp）に
    置くので、メモリは使わない。空きが足りなそうなら作らない。結果は unified_all を直接引いたときと同じ
    （行の番号をそのまま持つので、同点の並びも同じ）。"""
    if (con.execute("PRAGMA temp_store").fetchone() or [0])[0] == 2:      # 一時テーブルがメモリに載る設定では作らない
        return False
    t0 = time.monotonic()
    chunk = max(1, _env_int("SHISU_XJOIN_CHUNK", XJOIN_CHUNK))
    con.execute(f"CREATE TEMP TABLE {XJ_CAND} (k TEXT NOT NULL, f TEXT NOT NULL, i TEXT NOT NULL, "
                "PRIMARY KEY (k, f, i)) WITHOUT ROWID")
    pending: set[tuple] = set()
    n_all = 0

    def flush() -> None:
        if pending:
            con.executemany(f"INSERT OR IGNORE INTO temp.{XJ_CAND}(i, f, k) VALUES (?, ?, ?)",
                            sorted(pending, key=lambda c: (c[2], c[1], c[0])))
            pending.clear()

    for row in rows:
        for cand in entry_candidates(row, bases, families):      # (指数, family, キー)
            pending.add(cand)
            n_all += 1
            if len(pending) >= chunk:
                flush()
    flush()
    n_cand = con.execute(f"SELECT COUNT(*) FROM temp.{XJ_CAND}").fetchone()[0]
    con.execute(f"CREATE TEMP TABLE {XJ_UID} (uid INTEGER PRIMARY KEY)")
    con.execute(f'INSERT OR IGNORE INTO temp.{XJ_UID}(uid) SELECT s.rowid FROM temp.{XJ_CAND} c CROSS JOIN {UNIFIED} s '
                'ON s."結合データ" = c.k AND s."family" = c.f AND s."indicator" = c.i')
    n_uid = con.execute(f"SELECT COUNT(*) FROM temp.{XJ_UID}").fetchone()[0]
    free = _temp_free()
    if free is not None and free < n_uid * XJOIN_EXTRACT_ROW_BYTES * 1.2:
        log(f"[WARN] {label}一時ファイルの置き場所の空き（{free / 1e9:.1f}GB）が、成績表の写し（{n_uid} 行・およそ "
            f"{n_uid * XJOIN_EXTRACT_ROW_BYTES / 1e9:.1f}GB）に足りないので、写しを作らずに unified_all を直接引きます"
            "（結果は同じ。時間はかかります。SQLITE_TMPDIR で空きのあるフォルダを指定できます）")
        con.execute(f"DROP TABLE temp.{XJ_CAND}")
        con.execute(f"DROP TABLE temp.{XJ_UID}")
        return False
    coldefs = (["uid INTEGER PRIMARY KEY", f"{q('結合データ')} TEXT"]
               + [f"{q(c)} {_SQL_TYPES.get(c, 'TEXT')}" for c in _SRC_COLS] + ["hit_cat TEXT", "low_tail_cat TEXT"])
    con.execute(f"CREATE TEMP TABLE {XJ_EXT} ({', '.join(coldefs)})")
    ins = f"INSERT INTO temp.{XJ_EXT} VALUES ({', '.join('?' * (len(_SRC_COLS) + 4))})"
    cur = con.execute(f'SELECT s.rowid, s."結合データ", {_SRC_SELECT} FROM temp.{XJ_UID} h CROSS JOIN {UNIFIED} s '
                      'ON s.rowid = h.uid')
    while True:
        got = cur.fetchmany(XJOIN_CATS_BATCH)
        if not got:
            break
        cats = hit_cats_many([r[1] for r in got], [r[2:] for r in got], _SRC_COLS)
        con.executemany(ins, [tuple(r) + c for r, c in zip(got, cats)])
    con.execute(f'CREATE INDEX temp.{XJ_EXT}_match ON {XJ_EXT}("結合データ", "family", "indicator")')
    con.execute(f"DROP TABLE temp.{XJ_CAND}")
    con.execute(f"DROP TABLE temp.{XJ_UID}")
    log(f"[xjoin] {label}候補 {n_all} 件（重複なし {n_cand} 件）に当たる成績表の行 {n_uid} 行を写しました"
        f"（{time.monotonic() - t0:.1f} 秒）")
    return True


def insert_hits(con: sqlite3.Connection, xname: str, rows: list[dict], bases: list[str], entries_table: str,
                families: tuple, progress: bool = False) -> int:
    """rows（出馬表の馬）× bases（指数）を unified_all と照合して xname に INSERT する。戻り値: 入れた行数。

    一括照合（2026-12-02〜。それまでは候補1つにつき1回の SELECT を、馬 × 指数 × family の数だけ発行していた）:
    ・馬をまとまり（重複の無い候補が XJOIN_CHUNK 件になるまで）に分け、まとまりの候補 (結合データ, family, 指数) を
      重複なしで一時テーブルに入れて、成績表と1回の JOIN で引く（match_chunk）。同じ候補を何頭ぶんも引かない
    ・成績表が大きいときは、先に「要る行だけの写し」を作ってから、それに対して照合する（build_extract）
    ・書く行は、その場照合（matching.iter_hit_rows）と同じ行・同じ順（馬 → 指数 → family → キー → 複勝率_val・
      連対率_val の大きい順で DEFAULT_LIMIT 行まで）。ただし、同じ馬（レース・馬番）・指数・family・キー・集計表の行は
      1行だけにする（画面の dedupe_hits と同じ同一性。最初の1行を残す）
    ・各行に hit_cat・low_tail_cat（区分。matching.hit_cats）を付ける
    メモリに持つのは、まとまり1つぶんの候補とヒット行・INSERT 待ちの XJOIN_BATCH 行だけ。"""
    families = tuple(families)
    if not bases or not rows:
        return 0
    chunk = max(1, _env_int("SHISU_XJOIN_CHUNK", XJOIN_CHUNK))
    ins = (f"INSERT INTO {q(xname)} ({', '.join(q(c) for c in XJOIN_COLUMNS)}) "
           f"VALUES ({', '.join('?' * len(XJOIN_COLUMNS))})")

    def horse_id(row) -> tuple:
        return norm_text(row.get("レースID(新/馬番無)")), norm_text(row.get("馬番"))

    # 同じ馬（レース・馬番）が出馬表に2行以上あるときだけ、行をまたいで同じ行を見分ける（ふつうは1行。馬ごとの集合で足りる）
    twice = collections.Counter(horse_id(r) for r in rows)
    shared: dict[tuple, set] = {k: set() for k, n in twice.items() if n > 1}
    label = f"{xname}: "
    _drop_temp(con)
    total, batch = 0, []
    group: list[tuple] = []           # (馬の値, その馬の「もう書いた行」の集合, 候補 [(指数, family, キー)…])。1頭が2つに分かれることもある
    uniq: set[tuple] = set()          # まとまりの候補（重複なし。group の候補と同じタプル）
    try:
        source, has_cats = UNIFIED, False
        if use_extract(con) and build_extract(con, rows, bases, families, label=label):
            source, has_cats = f"temp.{XJ_EXT}", True
        con.execute(f"CREATE TEMP TABLE {XJ_WANT} (cid INTEGER PRIMARY KEY, k TEXT, f TEXT, i TEXT)")

        def flush() -> None:
            nonlocal total
            if not group:
                return
            order = sorted(uniq, key=lambda c: (c[2], c[1], c[0]))          # (結合データ, family, 指数) の順 ＝ 照合の索引の順
            ids = {c: n for n, c in enumerate(order)}
            hits = match_chunk(con, [(key, fam, base) for base, fam, key in order], source, has_cats)
            for horse, seen, mine in group:
                for cand in mine:
                    found = hits.get(ids[cand])
                    if not found:
                        continue
                    base, fam, key = cand
                    head = horse + (base, key)
                    for h in found:
                        ident = (base, fam, key, h[_SRC_TABLE])
                        if ident in seen:
                            continue
                        seen.add(ident)
                        batch.append(head + h)
                        if len(batch) >= XJOIN_BATCH:
                            con.executemany(ins, batch)
                            total += len(batch)
                            batch.clear()
            group.clear()
            uniq.clear()

        for i, row in enumerate(rows, 1):
            horse = horse_values(row, entries_table)
            seen = shared.get(horse_id(row))
            if seen is None:
                seen = set()
            mine: list[tuple] = []
            for cand in entry_candidates(row, bases, families):
                mine.append(cand)
                uniq.add(cand)
                if len(uniq) >= chunk:          # 1頭の途中でも照合する（family が多いと1頭で数十万件の候補になる）
                    group.append((horse, seen, mine))
                    flush()
                    mine = []
            if mine:
                group.append((horse, seen, mine))
            if i == len(rows):
                flush()
            if progress and (i % XJOIN_PROGRESS_EVERY == 0 or i == len(rows)):
                print(f"[xjoin] {xname}: {i}/{len(rows)} 頭, hits {total + len(batch)}", flush=True)
        if batch:
            con.executemany(ins, batch)
            total += len(batch)
            batch.clear()
    finally:
        _drop_temp(con)
    return total


def _create_xjoin_indexes(con: sqlite3.Connection, xname: str) -> None:
    rid = q("レースID(新/馬番無)")
    con.execute(f'CREATE INDEX {q("idx_" + xname + "_race")} ON {q(xname)}({rid})')
    # /entries/hits: 区分のある行（hit_cat・low_tail_cat が空でない行）だけを、行の本体を読まずに選ぶ
    con.execute(f'CREATE INDEX {q("idx_" + xname + "_cat")} ON {q(xname)}({rid}, "hit_cat", "low_tail_cat")')
    # /entries/wedge: 馬 × 指数の集計（件数・最大）と絞り込み。adjusted_WEDGE・WEDGE も持たせて、集計では行の本体を読まない
    con.execute(f'CREATE INDEX {q("idx_" + xname + "_wedge")} ON {q(xname)}'
                f'({rid}, "odds_mode", "base", "馬番", "adjusted_WEDGE", "WEDGE")')


def build_xjoin(con: sqlite3.Connection, entries_table: str, families=None) -> dict:
    """entries_table の全馬を unified_all と照合して entries_xjoin_* に保存する。"""
    families = tuple(families or fam_registry.active_names())
    xname = xjoin_table_for(entries_table)
    con.execute(f"DROP TABLE IF EXISTS {q(xname)}")
    coldefs = [f"{q(c)} {_SQL_TYPES.get(c, 'TEXT')}" for c in XJOIN_COLUMNS]
    con.execute(f"CREATE TABLE {q(xname)} ({', '.join(coldefs)})")
    cur = con.execute(f"SELECT * FROM {q(entries_table)}")
    names = [d[0] for d in cur.description]
    rows = [dict(zip(names, r)) for r in cur.fetchall()]
    bases = match_bases(names, families)       # 条件のみの family があれば、指数の名前「条件のみ」でも1回照合する
    total = insert_hits(con, xname, rows, bases, entries_table, families, progress=True)
    _create_xjoin_indexes(con, xname)
    return {"table_name": xname, "source_file": entries_table, "kind": "xjoin", "n_rows": total,
            "indicator": ",".join(bases)}


def _digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def match_signatures(con: sqlite3.Connection, entries_table: str) -> dict:
    """出馬表のテーブルの、照合結果を決める値のハッシュ。
    plain = 馬の列・キーの部品・22条件（どの指数の照合にも効く）、bases[指数] = その指数の順位・偏差値帯（馬ごと）。
    馬体重など照合に使わない列は入らない。"""
    cur = con.execute(f"SELECT * FROM {q(entries_table)}")
    names = [d[0] for d in cur.description]
    rows = cur.fetchall()
    pos = {c: i for i, c in enumerate(names)}
    plain = [c for c in dict.fromkeys(HORSE_COLUMNS + PART_FIELDS) if c in pos]
    ident = [c for c in ("レースID(新)", "レースID(新/馬番無)", "場 R", "馬番") if c in pos]
    out = {"plain": _digest([plain, sorted([norm_text(r[pos[c]]) for c in plain] for r in rows)]), "bases": {}}
    for b in indicator_bases(names):
        rk, bd = pos[f"{b}_順位"], pos.get(f"{b}_偏差値帯")
        out["bases"][b] = _digest(sorted([norm_text(r[pos[c]]) for c in ident]
                                         + [rank_text(r[rk]), norm_text(r[bd]) if bd is not None else ""] for r in rows))
    return out


def xjoin_record(con: sqlite3.Connection, entries_table: str) -> dict:
    """照合結果（xjoin）が何から作られたか: 成績表の印（unified_stamp）と、出馬表の照合を決める値のハッシュ。
    照合結果と同じトランザクションで __build_info__ に残す（途中で止まった実行の照合結果には、古い記録が残るか記録が無い）。"""
    return {"unified": get_info(con, UNIFIED_STAMP), "rules": rules_digest(), **match_signatures(con, entries_table)}


def load_xjoin_record(con: sqlite3.Connection, xname: str) -> dict | None:
    try:
        rec = json.loads(get_info(con, XJOIN_INFO + xname) or "null")
    except ValueError:
        return None
    return rec if isinstance(rec, dict) and isinstance(rec.get("bases"), dict) else None


def partial_blocker(rec: dict | None, now: dict, targets) -> str | None:
    """targets の指数の行だけの作り直しで済ませてよいか。よければ None、だめなら理由（全部の指数を照合し直す）。
    rec = 今の照合結果を作ったときの記録、now = 今の成績表と出馬表から作った記録。"""
    if rec is None:
        return "この照合結果を作ったときの記録がありません（前の版で作った・前の実行が途中で止まった）"
    if rec.get("unified") != now["unified"]:
        return "今の成績表（unified_all）より前に作った照合結果です"
    if rec.get("rules") != now.get("rules"):
        return "区分の判定規則（shisu/classify.py）が、照合結果を作ったときから変わっています（区分の列を付け直します）"
    if rec.get("plain") != now["plain"]:
        return "馬・騎手・枠・コースや前走の条件が、照合結果を作ったときの出馬表から変わっています"
    skip = set(targets)
    was = {b: h for b, h in rec["bases"].items() if b not in skip}
    cur = {b: h for b, h in now["bases"].items() if b not in skip}
    if was != cur:
        diff = sorted(b for b in set(was) | set(cur) if was.get(b) != cur.get(b))
        return f"ほかの指数（{'・'.join(diff[:5])}{' など' if len(diff) > 5 else ''}）の順位・偏差値帯が変わっています"
    return None


def refresh_xjoin(con: sqlite3.Connection, entries_table: str, targets: list[str], families=None) -> dict | None:
    """entries_xjoin_* のうち、base が targets の指数の行だけを作り直す（ほかの指数の行はそのまま）。
    照合は build_xjoin と同じ insert_hits。xjoin が無い・列の形が今と違うときは None（呼び出し側で全部作り直す）。"""
    families = tuple(families or fam_registry.active_names())
    xname = xjoin_table_for(entries_table)
    if not table_exists(con, xname):
        return None
    if [r[1] for r in con.execute(f"PRAGMA table_info({q(xname)})")] != list(XJOIN_COLUMNS):
        return None                             # 前の版の形（hit_cat・low_tail_cat の無い照合結果）も、全部作り直す
    cur = con.execute(f"SELECT * FROM {q(entries_table)}")
    names = [d[0] for d in cur.description]
    rows = [dict(zip(names, r)) for r in cur.fetchall()]
    all_bases = indicator_bases(names)
    bases = [b for b in all_bases if b in set(targets)]
    con.execute(f"DELETE FROM {q(xname)} WHERE base IN ({','.join('?' * len(targets))})", list(targets))
    total = insert_hits(con, xname, rows, bases, entries_table, families, progress=True)
    n = con.execute(f"SELECT COUNT(*) FROM {q(xname)}").fetchone()[0]
    missing = [t for t in targets if t not in all_bases]
    print(f"[xjoin] {xname}: {'・'.join(targets)} の行だけ作り直しました（{len(rows)} 頭, その指数の hits {total}, 全体 {n} 行）"
          + (f" ／ 出馬表に無い指数: {'・'.join(missing)}" if missing else ""), flush=True)
    return {"table_name": xname, "source_file": entries_table, "kind": "xjoin", "n_rows": int(n),
            "indicator": ",".join(match_bases(names, families))}


# ---------------------------------------------------------------------------
# 掃除
# ---------------------------------------------------------------------------
def prune(con: sqlite3.Connection, kinds: set[str], keep: set[str]) -> None:
    """今回作り直した種類の古いテーブルを消す（出馬表 entries_*・entries_xjoin_*）。
    成績表は対象にしない: 前の版の1表ずつのテーブル foragg_* は swap_unified が（DROP_TABLE_LIMIT つきで）消し、
    __tables_meta__ の kind=foragg の行は replace_meta が入れ替える（ここで消すと unified_all の集計表の一覧まで消える）。"""
    existing = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    prefixes = []
    if "entries" in kinds:
        prefixes.append(ENTRIES_PREFIX)   # entries_xjoin_* も含む
    stale = sorted(t for t in existing if any(t.startswith(p) for p in prefixes) and t not in keep)
    for t in stale:
        con.execute(f"DROP TABLE IF EXISTS {q(t)}")
        con.execute(f"DELETE FROM {META} WHERE table_name = ? AND kind IS NOT 'foragg'", (t,))
    print(f"[prune] dropped {len(stale)} tables" + (f" (例: {stale[0]})" if stale else ""))


def load_families_for_agg(agg_dir: Path) -> list:
    """agg_csv/families.json（aggregate が書く）の family を台帳に入れて、使う family にする。無ければ今の設定のまま。"""
    p = Path(agg_dir) / "families.json"
    if not p.exists():
        return fam_registry.configure()
    fams = fam_registry.load_families(p)
    fam_registry.set_active(fams, f"agg_csv/families.json（{len(fams)} family）")
    return fams


def save_families_table(con: sqlite3.Connection, fams) -> None:
    fam_registry.save_to_db(con, fams)


def families_from_db(con: sqlite3.Connection) -> list:
    return fam_registry.load_from_db(con)


def parse_cli(argv=None):
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--mode", choices=["both", "foragg", "entries"], default="both")
    p.add_argument("--entries-only", action="store_true",
                   help="--mode entries と同じ（出馬表だけ取り込み直す。馬体重発表後のマイニング確定値の更新など）")
    p.add_argument("--fresh", action="store_true", help="DBファイルを削除して作り直す")
    p.add_argument("--prune", action="store_true",
                   help="今回作り直した出馬表の古いテーブル（entries_*・entries_xjoin_*）を削除する（成績表は触らない）")
    p.add_argument("--no-xjoin", action="store_true", help="entries_xjoin_* を作らない（画面はその場で照合する）")
    p.add_argument("--indicators", default=None,
                   help="この指数の照合結果だけ作り直す（カンマ区切り。例 タイムM,対戦M）。出馬表は取り込み直し、entries_xjoin_* は "
                        "base がその指数の行だけを消して照合し直す（--mode entries として動く）")
    p.add_argument("--mining-only", action="store_true",
                   help=f"--indicators {','.join(MINING_INDICATORS)} と同じ（馬体重の発表後のマイニング確定値の差し替え用）")
    p.add_argument("--agg-dir", dest="agg_dir", default=str(config.agg_dir()),
                   help="成績表（aggregate_stats_ver2.py の出力）のディレクトリ（既定 agg_csv/）")
    p.add_argument("--allow-empty", action="store_true", help="成績表が0本でも unified_all を空で作り直す")
    p.add_argument("--entries-dir", default=str(config.entries_out_dir()))
    p.add_argument("--baba-turf", default=None,
                   help="今走の馬場の想定（芝）: auto / 良 / 稍 / 重 / 不 / 稍・重。3着内基準値を引くときに使う"
                        "（省くと /ingest で選んだ値。無ければ auto = 出馬表の 馬場状態 の列、無ければ 良）")
    p.add_argument("--baba-dirt", default=None, help="今走の馬場の想定（ダ）。--baba-turf と同じ")
    p.add_argument("--baba-place", action="append", default=None, metavar="場所:芝=値,ダ=値",
                   help="場所別の今走の馬場の想定（何回でも書ける。例 --baba-place 東京:芝=良,ダ=稍重 --baba-place 京都:芝=重,ダ=不）。"
                        "その場所のその芝・ダは --baba-turf / --baba-dirt より先に使う。値は auto / 良 / 稍 / 重 / 不 / 稍・重"
                        "（自動 = 全体の想定に従う）。省くと calc_entry_hensachi が使った想定（entries_out/past_perf_baba.json）→ "
                        "/ingest で保存した値")
    p.add_argument("--marks-dir", default=None,
                   help="出馬表の前走条件に使う外部レース印のフォルダ。省くと replace と同じ読み方（既定は race_marks。"
                        "ファイルが無ければ master_csv/__race_marks__.csv.gz）")
    p.add_argument("--no-race-marks", action="store_true",
                   help="出馬表に外部レース印の前走条件（前走メンバーLv など）を付けない")
    p.add_argument("--db-path", default=str(config.db_path()), help="既定は環境変数 DB_PATH か racing.db")
    args = p.parse_args(argv)
    from shisu import baselines as _baselines
    for name in ("baba_turf", "baba_dirt"):
        try:
            if getattr(args, name) is not None:
                _baselines.norm_baba_choice(getattr(args, name))
        except ValueError as e:
            print(f"[ERROR] --{name.replace('_', '-')}: {e}", file=sys.stderr)
            return 2
    try:
        from shisu import past_perf_indices as _pp
        _pp.parse_baba_place(args.baba_place, _baselines.norm_baba_choice)
    except ValueError as e:
        print(f"[ERROR] --baba-place: {e}", file=sys.stderr)
        return 2
    targets: list[str] = []
    for raw in re.split(r"[,、，]", args.indicators or ""):
        raw = raw.strip()
        if not raw:
            continue
        if not is_known_indicator(raw):
            p.error(f"--indicators: 台帳に無い指数です: {raw}")
        if canonical_indicator(raw) not in targets:
            targets.append(canonical_indicator(raw))
    if args.indicators is not None and not targets:      # 空の指定（空のシェル変数など）で全部の作り直しにしない
        p.error("--indicators: 指数名がありません（例 --indicators タイムM,対戦M）")
    if args.mining_only:
        targets += [t for t in MINING_INDICATORS if t not in targets]
    args.targets = targets
    if targets:
        if args.no_xjoin:
            p.error("--indicators / --mining-only と --no-xjoin は一緒に使えません")
        args.entries_only = True               # 照合結果の一部だけの作り直しは、出馬表だけの取り込み
    if args.entries_only:
        what = "--indicators / --mining-only" if targets else "--entries-only"
        if args.mode not in ("both", "entries"):
            p.error(f"{what} と --mode foragg は一緒に使えません")
        if args.fresh:
            p.error(f"{what} と --fresh は一緒に使えません（--fresh は成績表も含めて DB を消します）")
        args.mode = "entries"
    return args


def main(argv=None) -> int:
    args = parse_cli(argv)
    if isinstance(args, int):                # 引数の誤り（想定の馬場状態など）。DB には触らない
        return args
    db = Path(args.db_path)
    if args.mode in ("both", "foragg"):      # DB を消す前に family の定義を確かめる（指定したファイルが無いなど）
        try:
            fams = load_families_for_agg(Path(args.agg_dir))
        except (FileNotFoundError, ValueError) as e:
            print(f"[ERROR] family の定義: {e}", file=sys.stderr)
            return 2
    if args.fresh:
        for suffix in ("", "-wal", "-shm"):
            f = Path(str(db) + suffix)
            if f.exists():
                f.unlink()
    db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db))
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    ensure_meta(con)
    keep: set[str] = set()
    kinds: set[str] = set()
    rc = 0

    if args.mode in ("both", "foragg"):
        kinds.add("foragg")
        con.execute(f"DROP TABLE IF EXISTS {q(UNIFIED_BUILD)}")      # 前に止まった作り直しの残り
        loaded, n_old, facets = load_agg_tables(con, Path(args.agg_dir))
        if n_old:
            rc = 1
        if not loaded and not args.allow_empty:
            con.execute(f"DROP TABLE IF EXISTS {q(UNIFIED_BUILD)}")
            con.commit()
            print(f"[ERROR] 読み込める成績表がありません（{args.agg_dir}）。unified_all は変更しません。"
                  "aggregate_stats_ver2.py の実行と --agg-dir を確認してください（空にしたいときは --allow-empty）",
                  file=sys.stderr)
            con.close()
            return 2
        if not table_exists(con, UNIFIED_BUILD):
            _create_unified(con, UNIFIED_BUILD)
        swap_unified(con, facets)
        save_families_table(con, fams)
        replace_meta(con, ("foragg",), loaded)
        con.commit()
        if args.mode == "foragg" and con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name LIKE 'entries\\_xjoin\\_%' ESCAPE '\\' LIMIT 1").fetchone():
            print("[WARN] unified_all を作り直しました。entries_xjoin_* は古い照合結果のままなので "
                  "--mode entries も実行してください", file=sys.stderr)

    if args.mode in ("both", "entries"):
        kinds.add("entries")
        if args.mode == "entries":           # 照合に使う family は、DB を作ったときの family
            db_fams = families_from_db(con)
            if db_fams:
                fam_registry.set_active(db_fams, f"DB の {FAMILIES_TABLE}（{len(db_fams)} family）")
        entries = load_entries_tables(con, Path(args.entries_dir), marks_dir=args.marks_dir, no_marks=args.no_race_marks,
                                      baba_turf=args.baba_turf, baba_dirt=args.baba_dirt, baba_place=args.baba_place)
        build_entries_all(con, entries)
        con.commit()                         # 出馬表はここまでで確定（照合結果は下で、テーブルごとに1つのトランザクション）
        gc.collect()                         # 正規化に使った DataFrame を手放してから照合に入る（照合がいちばんメモリを使う）
        keep |= {t["table_name"] for t in entries} | {ENTRIES_ALL}
        meta_rows = list(entries)
        status = unified_status(con)
        for t in entries:
            xname = xjoin_table_for(t["table_name"])
            if args.no_xjoin or status != "ok":
                con.execute(f"DROP TABLE IF EXISTS {q(xname)}")   # 古い照合結果を残さない
                if table_exists(con, BUILD_INFO):
                    con.execute(f"DELETE FROM {BUILD_INFO} WHERE key = ?", (XJOIN_INFO + xname,))
                continue
            # 照合結果と、それが何から作られたかの記録を1つのトランザクションで書く（途中で止まれば前の照合結果と記録に戻る）
            if not con.in_transaction:
                con.execute("BEGIN")
            now = xjoin_record(con, t["table_name"])
            meta = None
            if args.targets:
                # 一部の作り直しで済ませるのは、ほかの指数の照合結果が変わらないと分かるときだけ
                why = partial_blocker(load_xjoin_record(con, xname), now, args.targets)
                if why is None:
                    meta = refresh_xjoin(con, t["table_name"], args.targets)
                    why = None if meta is not None else "照合結果のテーブルが無い・列の形が今の版と違います"
                if why is not None:
                    print(f"[INFO] {xname}: {why}。全部の指数を照合し直します")
            if meta is None:
                meta = build_xjoin(con, t["table_name"])
            set_info(con, XJOIN_INFO + xname, json.dumps(now, ensure_ascii=False))
            meta_rows.append(meta)
            keep.add(xname)
            con.commit()
        replace_meta(con, ("entries", "xjoin"), meta_rows)
        if status == "missing":
            print("[WARN] unified_all がありません。--mode foragg（または both）を先に実行してください（xjoin は作りません）",
                  file=sys.stderr)
            rc = 1
        elif status == "old":
            print("[ERROR] unified_all が旧形式です（family/indicator/WEDGE などの列が無い）。"
                  "replace → aggregate → build_db.py --fresh で作り直してください（xjoin は作りません）", file=sys.stderr)
            rc = 1

    if args.prune:
        prune(con, kinds, keep)
    if table_exists(con, BUILD_INFO):         # 消えた照合結果の記録は残さない
        con.execute(f"DELETE FROM {BUILD_INFO} WHERE key LIKE ? AND substr(key, ?) NOT IN "
                    "(SELECT name FROM sqlite_master WHERE type='table')", (XJOIN_INFO + "%", len(XJOIN_INFO) + 1))
    con.commit()
    try:                                     # 作り直しで大きくなった WAL を切り詰める（ディスクを返す）
        con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    except sqlite3.DatabaseError:
        pass
    con.close()
    print(f"{'OK' if rc == 0 else 'DONE(警告あり)'}: {db} (mode={args.mode}, prune={args.prune}, xjoin={not args.no_xjoin})")
    return rc


if __name__ == "__main__":
    sys.exit(main())
