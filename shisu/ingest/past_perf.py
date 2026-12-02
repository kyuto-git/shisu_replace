"""過去SP・ST指数（結果指数 SP指数・ST指数 から計算する「過去3走／5走の平均・最高」の8指数）。ネットワークには出ない。

入力: ベースCSV（レースID(新) と、馬名（または 血統登録番号）・芝ダ・距離・年限定・クラス・レース名 のある形。
      TARGET の出馬表CSV（entries_in/ に置く形）をそのまま選べる）
      結果指数は result_indices/、過去走の履歴は master_csv/__horse_perf_history__.csv.gz（無ければ csv_files の基本CSVから作る）
      raw_csv/ に未統合の基本CSV（先週分など）があれば、計算の前に csv_files/全場_*.csv に自動で統合する（raw_merge.auto_merge）
想定の馬場状態（芝・ダ それぞれ 自動 / 良 / 稍 / 重 / 不。計算では 稍 と 重 を同じ区分 稍・重 として扱う）: 自動 ならベースCSVの 馬場状態 の列（無ければ指定なし）
  場所別の指定（baba_by_place。JRA 10場 × 芝・ダ）があれば、その場所のその芝・ダは全体の指定より先に使う
出力: past_sp_st/past_{sp,st}_{avg,max}{3,5}/{YYYYMMDD}_past_….csv（TARGET 取込用）と {元名}_{key}_merged.csv
計算の規則は shisu/past_perf_indices.py（replace・calc_entry_hensachi と同じ関数）。
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd

from .. import past_perf_indices as PP
from .common import RID, SOURCE_FILE, Logger, Outputs, default_log, write_outputs

NAME = "past"
LABEL = "過去SP・ST指数"


def run(base: pd.DataFrame, out_dir: Path, log: Logger = default_log, baba_turf: str = PP.BABA_AUTO,
        baba_dirt: str = PP.BABA_AUTO, csv_dir=None, result_dir=None, master_dir=None, settings_path=None,
        baba_by_place=None, raw_dir=None, auto_merge: bool = True) -> Outputs:
    """baba_by_place: 場所別の想定（{場所: {"turf": 値, "dirt": 値}}）。raw_dir: 未統合の基本CSVのフォルダ
    （既定は raw_csv/。csv_dir を渡したときはその隣の raw_csv）。auto_merge=False なら自動で統合しない。"""
    turf, dirt = PP.norm_baba_choice(baba_turf), PP.norm_baba_choice(baba_dirt)
    by_place = PP.norm_baba_by_place(baba_by_place)
    if auto_merge:                      # 先週分の基本CSVを raw_csv/ に置いただけでも、履歴に入るように
        from .. import config, raw_merge
        raw_merge.auto_merge(raw_dir if raw_dir is not None else raw_merge.default_raw_dir(csv_dir),
                             csv_dir if csv_dir is not None else config.csv_dir(), log, master_dir=master_dir)
    history = PP.get_history(csv_dir, result_dir, master_dir, log)
    if history is None or not history.has_results:
        raise RuntimeError("結果指数がありません。result_indices/ に SP指数（SP*.csv・speed*.zip）・ST指数（st_se*.csv・st_se*.zip）を"
                           "置き、過去の基本CSV（TARGET ★6タブ のタイムM・対戦M）を raw_csv/ に置くか、csv_files/ に"
                           "全場_タイムM.csv などがある状態で実行してください")
    t = PP.target_frame(base)
    if not ((t["馬ID"] != "") | (t["馬名"] != "")).any():
        raise RuntimeError("ベースCSVに 馬名（または 血統登録番号）の列がありません。馬名・芝ダ・距離・年限定 のある出馬表CSV"
                           "（entries_in/ に置く形）をベースCSVに選んでください")
    if not (t["芝・ダ"] != "").any() or not t["距離"].notna().any():
        log(f"[WARN] {LABEL}: ベースCSVに 芝ダ・距離 の列が無い（空）ので、条件での絞り込みができません"
            "（その条件を使う段階を飛ばします。芝ダ・距離の両方が無ければ、どのレースも600日以内の全部の走を使います）")
    # 列の注意書きはファイルごと（縦につないだ表の列は全部のファイルの和なので、1本だけ列が無くても分かるように）
    groups = base.groupby(SOURCE_FILE, sort=False) if SOURCE_FILE in base.columns else [("ベースCSV", base)]
    for src, g in groups:
        for note in PP.column_notes(g.dropna(axis=1, how="all").columns, f"ベースCSV {src}"):
            if "馬場状態" not in note or (turf == PP.BABA_AUTO and dirt == PP.BABA_AUTO):
                log(note)
    # レース単位（16桁）の レースID(新) は 馬番 を付けた18桁で書く（16桁のままだと TARGET 取込用CSVが1レース1頭に潰れる）
    base = base.copy()
    base[RID] = t[RID].where(t[RID] != "", base[RID])
    log(f"[INFO] {LABEL}: 想定の馬場状態 {PP.baba_text(turf, dirt, by_place)}・{len(t)} 頭")
    absent = [place for place in by_place if place not in set(PP.target_places(t))]
    if absent:                          # 先週の設定が残っているときなどに気づけるように
        log(f"[INFO] {LABEL}: 場所別の想定のうち {'・'.join(absent)} は、今回のベースCSVに無い場所です（使われません）")
    comp = PP.compute(t, history, turf, dirt, baba_by_place=by_place)
    for kind in PP.KINDS:
        log(f"[INFO] {LABEL}（{kind}指数）: {PP.stage_text(comp.stages[kind])}")
    res = Outputs()
    for name, key in PP.KEYS.items():
        res.extend(write_outputs(base, comp.values[name], Path(out_dir) / key, key, log, merged_suffix=key))
    try:
        p = PP.save_settings(turf, dirt, settings_path, by_place=by_place)
        res.notes.append(f"想定の馬場状態（{PP.baba_text(turf, dirt, by_place)}）を {p.name} に保存しました"
                         "（calc_entry_hensachi.py の --baba-turf / --baba-dirt / --baba-place を省いたときの既定になります）")
    except OSError as e:
        log(f"[WARN] {LABEL}: 想定の馬場状態を保存できませんでした（{type(e).__name__}: {e}）")
    return res
