"""出馬表の各馬を unified_all と照合する（build_db の xjoin 事前構築と app の通常パスで共通）。

照合は 結合データ・family・indicator の完全一致のみ。
（旧版の通常パスは LIKE 'key%' や '場所×芝・ダ×距離%' に落ちて無関係な行を拾っていた）
"""
from __future__ import annotations

import hashlib
import inspect
import json
import sqlite3
from typing import Iterable, Iterator, Mapping

from . import families as _families
from .conditions import CONDITION_COLUMNS
from .csvio import norm_text
from .families import entry_key_candidates
from .indicators import CONDITION_ONLY
from .classify import FIELD_COLUMNS as CLASSIFY_COLUMNS
from . import classify as _classify_module
from .classify import classify, low_tail_axis_category, rule_settings
from .classify import record as classify_record
from .wedge import WEDGE_COLUMNS

UNIFIED = "unified_all"

# unified_all から取り出してヒット行に載せる列
STAT_COLUMNS = ("件数", "勝率_val", "勝率", "連対率_val", "連対率", "複勝率_val", "複勝率",
                "2着率_val", "2着率", "3着率_val", "3着率", "掲示板率_val", "掲示板率",
                "平均着順", "単勝回収値", "複勝回収値", "単勝適正回収値") + WEDGE_COLUMNS
META_COLUMNS = ("テーブル名", "family", "odds_mode", "rank_scheme", "indicator", "region")
# ヒット行（xjoin テーブルの列もこの順）
HORSE_COLUMNS = ("日付", "レースID(新)", "レースID(新/馬番無)", "場 R", "馬番", "枠番", "枠番グループ", "騎手", "馬名")
HIT_COLUMNS = ("source_table",) + HORSE_COLUMNS + ("base", "key") + META_COLUMNS + STAT_COLUMNS
# 照合結果のテーブル（entries_xjoin_*。build_db が書く）は、ヒット行の列のあとに、事前に計算した区分を持つ（2026-12-02〜）:
#   hit_cat      = classify の結果（abs / axis / keshi / opp。区分なしは ""）
#   low_tail_cat = low_tail_axis_category の結果（abs / axis。条件特化ヒットでなければ ""）
# 画面（/entries/hits）は、この2列で区分のある行だけを SQL で取り出す（1レースの全行を読まない）。区分は成績表の行
# （結合データ・指数・オッズ帯・成績）だけで決まり、馬には依らない
XJOIN_CAT_COLUMNS = ("hit_cat", "low_tail_cat")
XJOIN_COLUMNS = HIT_COLUMNS + XJOIN_CAT_COLUMNS

DEFAULT_LIMIT = 50
# 区分の判定（classify の SQL 版）が読む列（件数・勝率_val・連対率_val・複勝率_val・掲示板率_val・回収値・WEDGE）も要る:
# SQLite は、表に無い列名を二重引用符で書くと文字列として読む（"勝率_val" >= 40.0 が真になる）ので、列のそろっていない
# unified_all を「ok」にしない
REQUIRED_UNIFIED_COLUMNS = (("結合データ", "family", "indicator", "odds_mode", "rank_scheme", "テーブル名") + WEDGE_COLUMNS
                            + tuple(c for c in CLASSIFY_COLUMNS.values() if c not in WEDGE_COLUMNS))


def unified_status(conn: sqlite3.Connection) -> str:
    """unified_all の状態: 'ok' / 'missing'（無い）/ 'old'（古い build_db で作った列構成。WEDGE 列が無いものも含む）。"""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (UNIFIED,)).fetchone() is None:
        return "missing"
    cols = {r[1] for r in conn.execute(f'PRAGMA table_info("{UNIFIED}")')}
    return "ok" if set(REQUIRED_UNIFIED_COLUMNS) <= cols else "old"


def indicator_bases(columns: Iterable[str]) -> list[str]:
    """出馬表テーブルの列から指数名を拾う（X_偏差値 と X_順位 の両方がある X）。"""
    cols = set(columns)
    return sorted({c[: -len("_偏差値")] for c in cols
                   if c.endswith("_偏差値") and (c[: -len("_偏差値")] + "_順位") in cols})


def match_bases(columns: Iterable[str], families: Iterable[str] | None = None) -> list[str]:
    """照合する「指数」の名前: 出馬表の指数（indicator_bases）と、指数を使わない family（tail="NONE"）があれば
    CONDITION_ONLY（条件のみ。指数に依らないので、1頭につき1回だけ照合する）。"""
    bases = indicator_bases(columns)
    names = tuple(families) if families is not None else _families.active_names()
    if any(_families.is_no_index(n) for n in names):
        bases.append(CONDITION_ONLY)
    return bases


def rank_text(v) -> str:
    """順位を '13' の形に（旧形式の '13.0' も受ける）。数値でなければ ''。"""
    t = norm_text(v)
    try:
        f = float(t)
    except ValueError:
        return ""
    return str(int(f)) if f == f and f >= 1 else ""


PART_FIELDS = ("場所", "芝・ダ", "距離", "距離_raw", "芝(内・外)", "重量種別", "クラス名", "枠番グループ", "騎手") + CONDITION_COLUMNS


def is_jump_row(row: Mapping) -> bool:
    """障害レースの行か（build_db.normalize_entries_df が 芝・ダ を「障」にする）。"""
    return norm_text(row.get("芝・ダ")) == "障"


def entry_fields(row: Mapping, base: str) -> dict:
    """出馬表の1行（build_db で正規化済み。22条件の列も持つ）から、キーの部品を取り出す。"""
    out = {c: norm_text(row.get(c)) for c in PART_FIELDS}
    if base == CONDITION_ONLY:           # 条件のみの family は順位・偏差値帯を使わない
        out["順位"] = out["偏差値帯"] = ""
        return out
    out["順位"] = rank_text(row.get(f"{base}_順位"))
    out["偏差値帯"] = norm_text(row.get(f"{base}_偏差値帯"))
    return out


def entry_candidates(row: Mapping, bases: Iterable[str],
                     families: Iterable[str] | None = None) -> Iterator[tuple[str, str, str]]:
    """出馬表1頭の照合の候補 (指数 base, family, 結合データ) を、照合の順（指数 → family → キー）で返す（ジェネレータ）。
    その場照合（iter_hit_rows）と build_db の一括照合で共通。同じキーが2つのスキームから出れば2回返す（そのまま）。
    キーは部品と 順位・偏差値帯 だけで決まる（指数の名前は入らない）ので、同じ (順位, 偏差値帯) の指数どうしでは作り直さない。
    障害レースの行は何も返さない。"""
    families = tuple(families) if families is not None else _families.active_names()
    if is_jump_row(row):              # 障害レース: 過去側は集計していない（コースを含まない family でも照合しない）
        return
    # 指数を使う family は指数（base）ごとに、指数を使わない family（条件のみ）は base = CONDITION_ONLY で1回だけ照合する
    indexed, plain = _families.split_no_index(families)
    memo: dict[tuple, list[tuple[str, str]]] = {}
    for base in bases:
        fams = plain if base == CONDITION_ONLY else indexed
        if not fams:
            continue
        fields = entry_fields(row, base)
        mk = (base == CONDITION_ONLY, fields["順位"], fields["偏差値帯"])
        cands = memo.get(mk)
        if cands is None:
            cands = memo[mk] = [(fam, key) for fam, cs in entry_key_candidates(fields, fams).items() for key, _sc in cs]
        for fam, key in cands:
            yield base, fam, key


def hit_record(h: Mapping) -> dict:
    """ヒット行（照合結果・成績表の行）→ classify に渡す値（件数・勝率_val・連対率_val・複勝率_val・掲示板率_val・
    複勝回収値・単勝適正回収値・WEDGE と key・indicator）。条件のみの family の行は indicator で上限ゲートを見分ける。"""
    return classify_record(h, key=h.get("key"), indicator=h.get("indicator") or h.get("base"))


def hit_cats(h: Mapping) -> tuple[str, str]:
    """ヒット行の (hit_cat, low_tail_cat)。画面の hit_category・low_tail_category と同じ判定（区分なしは ""）。"""
    rec = hit_record(h)
    mode = h.get("odds_mode") or "normal"
    return classify(rec, mode) or "", low_tail_axis_category(rec, mode) or ""


def hit_cats_many(keys, rows, columns) -> list[tuple[str, str]]:
    """hit_cats のまとめ版: rows = 成績表の行（columns の順の値の並び）、keys = その行の結合データ。戻り値は行ごとの
    (hit_cat, low_tail_cat)。build_db が照合結果に書く区分の列はこれで作る。判定は画面と同じ1行版の関数（hit_cats）を
    そのまま通す（ベクトル版 classify_frame も試したが、結合データの文字列の処理が同じだけかかり速くならなかったので、
    画面の判定と定義上ずれないほうを使う）。"""
    cols = tuple(columns)
    out = []
    for key, r in zip(keys, rows):
        h = dict(zip(cols, r))
        h["key"] = key
        out.append(hit_cats(h))
    return out


def _rules_source() -> str:
    """区分の判定のコード（shisu/classify.py の全体と、hit_record・hit_cats）。定数を変えずに式だけを変えたときも見分けるため。
    ソースが読めない環境（.pyc だけ など）では ""（定数だけで見分ける）。"""
    try:
        return "\n".join(inspect.getsource(o) for o in (_classify_module, hit_record, hit_cats))
    except (OSError, TypeError):
        return ""


def rules_digest() -> str:
    """区分の判定規則のハッシュ: 閾値などの値（classify.rule_settings）と判定のコード（_rules_source）。照合結果に書いた
    hit_cat・low_tail_cat が、今のコードの規則で計算したものかを見分ける（build_db が照合結果の記録に残し、画面が比べる。
    違えば、画面は照合結果の全行を読み直して判定し、--mining-only は全部の照合に切り替わる）。"""
    body = json.dumps(rule_settings(), ensure_ascii=False, sort_keys=True) + "\n" + _rules_source()
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


# 照合結果のキャッシュの上限（件数と、持っている行数の両方）。family が数千・指数が数十だと1頭で数十万回の照合になるので、
# 上限は「照合1回ごと」に見る（1頭を回し終えてから見ると、その間は無制限に膨らむ）
CACHE_MAX_KEYS = 20_000
CACHE_MAX_ROWS = 50_000
_HIT_SELECT = ", ".join(f'"{c}"' for c in META_COLUMNS + STAT_COLUMNS)
_HIT_SQL = (f'SELECT {_HIT_SELECT} FROM "{UNIFIED}" WHERE "結合データ" = ? AND "family" = ? AND "indicator" = ? '
            f'ORDER BY "複勝率_val" DESC, "連対率_val" DESC LIMIT ?')


class HitCache(dict):
    """照合結果のキャッシュ: (結合データ, family, 指数) → ヒット行（META_COLUMNS + STAT_COLUMNS の値のタプルのリスト）。
    件数が max_keys、または持っている行数が max_rows を超えそうになったら空にしてから入れる（どんな family 数・指数数でも
    この大きさを超えない）。同じレースの馬どうしで同じキーを引き直すのを省くためのもので、空にしても結果は変わらない。"""

    def __init__(self, max_keys: int = CACHE_MAX_KEYS, max_rows: int = CACHE_MAX_ROWS):
        super().__init__()
        self.max_keys = max(1, int(max_keys))
        self.max_rows = max(1, int(max_rows))
        self.rows = 0

    def put(self, key: tuple, hits: list) -> None:
        if len(self) >= self.max_keys or self.rows + len(hits) > self.max_rows:
            self.clear()
        self[key] = hits
        self.rows += len(hits)

    def clear(self) -> None:
        super().clear()
        self.rows = 0


def _cache_put(cache: dict, key: tuple, hits: list) -> None:
    if isinstance(cache, HitCache):
        cache.put(key, hits)
        return
    if len(cache) >= CACHE_MAX_KEYS:        # ふつうの dict を渡された場合も、件数の上限は守る
        cache.clear()
    cache[key] = hits


def query_hit_rows(conn: sqlite3.Connection, key: str, family: str, indicator: str,
                   limit: int = DEFAULT_LIMIT) -> list[tuple]:
    """unified_all の完全一致の行（META_COLUMNS + STAT_COLUMNS の順の値のタプル）。"""
    return conn.execute(_HIT_SQL, (key, family, indicator, limit)).fetchall()


def query_unified(conn: sqlite3.Connection, key: str, family: str, indicator: str,
                  limit: int = DEFAULT_LIMIT) -> list[dict]:
    names = META_COLUMNS + STAT_COLUMNS
    return [dict(zip(names, tuple(r))) for r in query_hit_rows(conn, key, family, indicator, limit)]


def horse_values(row: Mapping, source_table: str) -> tuple:
    """ヒット行の先頭の値（source_table と HORSE_COLUMNS）。"""
    return (source_table,) + tuple(norm_text(row.get(c)) for c in HORSE_COLUMNS)


def iter_hit_rows(conn: sqlite3.Connection, row: Mapping, bases: Iterable[str], source_table: str,
                  families: Iterable[str] | None = None, cache: dict | None = None,
                  limit: int = DEFAULT_LIMIT):
    """出馬表1頭ぶんのヒット行を、HIT_COLUMNS の順の値のタプルで1行ずつ返す（ジェネレータ）。
    1頭ぶんをまとめて持たないので、family・指数が多くてもメモリは増えない（build_db の xjoin はこれをそのまま INSERT する）。
    bases は指数の名前（match_bases の結果）。CONDITION_ONLY が入っていれば、指数を使わない family をその名前で1回だけ照合する。
    cache は HitCache（上限つき）。省略するとこの1頭の中だけのキャッシュ。"""
    cache = HitCache() if cache is None else cache
    horse = horse_values(row, source_table)
    for base, fam, key in entry_candidates(row, bases, families):
        ck = (key, fam, base)
        hits = cache.get(ck)
        if hits is None:
            hits = query_hit_rows(conn, key, fam, base, limit)
            _cache_put(cache, ck, hits)
        if hits:
            head = horse + (base, key)
            for h in hits:
                yield head + tuple(h)


def match_entry_row(conn: sqlite3.Connection, row: Mapping, bases: Iterable[str], source_table: str,
                    families: Iterable[str] | None = None, cache: dict | None = None,
                    limit: int = DEFAULT_LIMIT) -> list[dict]:
    """出馬表1頭ぶんのヒット行（HIT_COLUMNS の dict）を返す（画面のその場照合用。中身は iter_hit_rows と同じ）。"""
    return [dict(zip(HIT_COLUMNS, t)) for t in iter_hit_rows(conn, row, bases, source_table, families, cache, limit)]
