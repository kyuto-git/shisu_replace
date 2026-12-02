"""外部指数の取得をまとめて実行する（旧: 別々の Docker コンテナだったシステム＋安井Excel）。

  omega     ① Ω指数（競馬ラボ）            ベースCSV → omega/{YYYYMMDD}_omega.csv
  kichiuma  ② 吉馬6指数                    ベースCSV → kichiuma/kichiuma_{key}/{YYYYMMDD}_kichiuma_{key}.csv
  kayochin  ③ かよちん指数                 ベースCSV → kayochin/{YYYYMMDD}_kayochin.csv
  keibaai   ④ keibaAI指数（開始〜終了ID）  ベースCSV → keibaAI/{YYYYMMDD}_keibaAI.csv
  lap       ⑥ ラップ6指数（手元で計算）    ラップCSV → lap/{2F,1F,4F,33rap,rabbit_2F,rabbit_1F,pace}/...
  yasui     安井サロン Excel               Excel（＋ベースCSV）→ yasui/yasui_{key}/{YYYYMMDD}_yasui_{key}.csv
  past      過去SP・ST指数（手元で計算）   ベースCSV（出馬表の形）→ past_sp_st/past_{sp,st}_{avg,max}{3,5}/{YYYYMMDD}_….csv
（⑤ 一隊 ittai はサイト側の仕様変更で取得できなくなったため廃止。番号は旧来のまま ⑥ ラップを残す）

画面（app.py の /ingest）と CLI（ingest.py）はどちらも run_ingest() を呼ぶ。
1つの取得元で失敗しても、残りの取得元は続ける（中止ボタンのときだけ全体を止める）。

並列実行（2026-11-12〜）: 選んだ取得元は、取得元ごとに1スレッドで同時に動かす（ThreadPoolExecutor）。
  ①〜④ は別々のサイトなので、同時に動かしても1つのサイトへのアクセスは増えない。アクセス間隔は取得元ごとの
  Fetcher が今までどおり守る（1つの取得元の中は直列。同じサイトに同時に2本のアクセスはしない）。
  ログは1メッセージずつ排他で出し、どの取得元の行か分かるように取得元の名前を付ける（もとから名前のある行はそのまま）。
  IngestRequest(parallel=False)（CLI は --sequential）で、前と同じ1つずつの実行になる。
"""
from __future__ import annotations

import re
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

import pandas as pd

from .. import config
from ..csvio import write_csv
from .common import RID as RID_HEADER, WORK, Cancelled, Fetcher, Logger, Outputs, default_log, read_base

MIN_INTERVAL = 1.0      # スクレイピングのアクセス間隔の下限（秒）


@dataclass(frozen=True)
class SourceInfo:
    name: str           # 識別子（画面のチェックボックス・CLI の --sources）
    label: str
    folder: str         # 出力フォルダ名
    scrape: bool        # ネットワークに取りに行く
    default_interval: float = 0.0
    needs: str = "base"  # base / lap / yasui


SOURCES: dict[str, SourceInfo] = {s.name: s for s in (
    SourceInfo("omega", "① Ω指数（競馬ラボ）", "omega", True, 3.0),
    SourceInfo("kichiuma", "② 吉馬6指数", "kichiuma", True, 2.0),
    SourceInfo("kayochin", "③ かよちん指数", "kayochin", True, 3.0),
    SourceInfo("keibaai", "④ keibaAI指数（連番ID）", "keibaAI", True, 2.0),
    SourceInfo("lap", "⑥ ラップ6指数（計算のみ）", "lap", False, needs="lap"),
    SourceInfo("yasui", "安井サロン Excel", "yasui", False, needs="yasui"),
    SourceInfo("past", "過去SP・ST指数（結果指数から過去3走/5走の平均・最高を計算）", "past_sp_st", False),
)}
ORDER = tuple(SOURCES)
# 廃止した取得元（--sources に書かれたら理由を添えて断る）
DISCONTINUED = {"ittai": "⑤ 一隊（結果分析スピード指数）はサイト側の仕様変更で取得できなくなったため廃止しました"}


# ext_indices/ の置き場所（取得元 → ext_indices の下のフォルダ。shisu.ext_indices が指数を見分けられる名前）
EXT_FOLDERS = {"omega": "OMEGA", "kichiuma": "kichiuma", "kayochin": "kayochin", "keibaai": "keibaAI", "yasui": "yasui",
               "past": "past_sp_st"}
_TARGET_FILE = re.compile(r"^\d{8}_.+\.csv$", re.IGNORECASE)


def _read_target_csv(path: Path) -> pd.DataFrame | None:
    """ext_indices の形式A（18桁の レースID(新), 値。見出しは有っても無くても良い）→ 文字列の2列。形が違えば None。
    読み方は ext_indices と同じ（BOM → UTF-8 → cp932 の順に符号化を決める。BOM の無い UTF-8 も読める）。"""
    import csv
    from .. import ext_indices as X
    path = Path(path)
    try:
        if X._content_reason(path, "A") is not None:
            return None
        rids, vals = [], []
        for _line, row in X._rows(path):
            key = X._digits(row[0], 18)
            if key:
                rids.append(key)
                vals.append(str(row[1]).strip() if len(row) > 1 else "")
    except (OSError, csv.Error, UnicodeError):
        return None
    return pd.DataFrame({RID_HEADER: rids, WORK: vals}, dtype=object)


def copy_to_ext(files: list[Path], src_root: Path, ext_root: Path, log: Logger | None = None,
                keep_old: bool = True) -> list[Path]:
    """TARGET 取込用の日付別CSV（{YYYYMMDD}_{名前}.csv。レースID(新), ワーク1 の2列）を ext_indices/ に置く。
    マージ完全版（*_merged.csv）・照合できなかった馬（*_noid.csv）・ベースCSVの無い日の 日付・場所… の形は置かない。
    フォルダの形は取得元の出力と同じ（kichiuma/kichiuma_{key}/、yasui/yasui_{key}/）。

    同じ名前のファイルがすでにあれば、丸ごと上書きせず レースID(新) ごとに足し合わせる: 今回値の取れた馬だけ
    新しい値にし、取れなかった馬（空欄）は前の値を残す（取得できなかった日・別の場所や範囲で取り直したときに、
    前に取った値を消さない）。新しいファイルの値が全部空欄なら、新しく作らない。
    keep_old=False（手元で計算する取得元 past）: 今回のファイルにある馬は、空欄でも今回の値にする（空欄は「取れなかった」
    ではなく「対象の走が無い」なので、想定の馬場状態などを変えて計算し直したときに前の値を残さない）。"""
    log = log or (lambda m: None)
    out = []
    for f in files:
        f = Path(f)
        name = f.name.lower()
        if not _TARGET_FILE.match(f.name) or name.endswith("_merged.csv") or name.endswith("_noid.csv"):
            continue
        try:
            placed = _place_one(f, src_root, ext_root, log, keep_old)
        except OSError as e:             # 1本置けなくても残りは続ける
            log(f"[WARN] {f.name} を ext_indices に置けませんでした（{type(e).__name__}: {e}）")
            continue
        if placed is not None:
            out.append(placed)
    return out


def _place_one(f: Path, src_root: Path, ext_root: Path, log: Logger, keep_old: bool = True) -> Path | None:
    """1本を ext_indices に置く（足し合わせ）。置いたら置き先、置かなければ None。"""
    new = _read_target_csv(f)
    if new is None:                  # 日付, 場所, … の形（ベースCSVの無い日）は TARGET に取り込めない
        return None
    try:
        rel = f.relative_to(src_root)
    except ValueError:
        rel = Path(f.name)
    dst = Path(ext_root) / rel
    has = new[WORK] != ""
    if dst.exists():
        old = _read_target_csv(dst)
        if old is None:
            log(f"[WARN] {dst} は形式A（レースID(新), 値）として読めないので上書きしません（今回の {f.name} は置きません）")
            return None
        vals: dict[str, str] = {}
        for rid, v in zip(old[RID_HEADER], old[WORK]):     # 同じ馬が2行あれば値のある方
            if rid not in vals or (not vals[rid] and v):
                vals[rid] = v
        order = list(vals)
        cleared = 0
        for rid, v, h in zip(new[RID_HEADER], new[WORK], has):
            if rid not in vals:
                order.append(rid)
                vals[rid] = v
            elif h:
                vals[rid] = v
            elif not keep_old and vals[rid] != "":
                vals[rid] = ""
                cleared += 1
        if cleared:
            log(f"[INFO] {dst.name}: 今回は値の無い {cleared} 頭の前の値を消しました")
        merged = pd.DataFrame({RID_HEADER: order, WORK: [vals[r] for r in order]})
        got, again = set(new.loc[has, RID_HEADER]), set(new[RID_HEADER])
        kept = sum(1 for r in order if vals[r] != "" and r not in got and r in again)
        if kept:
            log(f"[INFO] {dst.name}: 今回値の取れなかった {kept} 頭は前の値を残しました")
    else:
        if not has.any():
            log(f"[INFO] {f.name}: 値が1頭も無いので ext_indices には置きません")
            return None
        merged = new
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.tmp")
    write_csv(merged, tmp)
    tmp.replace(dst)
    return dst


@dataclass
class IngestRequest:
    sources: list[str]
    base_paths: list[Path] = field(default_factory=list)
    lap_paths: list[Path] = field(default_factory=list)
    yasui_paths: list[Path] = field(default_factory=list)
    keibaai_start: int | None = None
    keibaai_end: int | None = None
    intervals: dict[str, float] = field(default_factory=dict)
    ext_dir: Path | None = None               # TARGET 取込用CSVを ext_indices/ にも置く（None なら置かない）
    parallel: bool = True                     # 選んだ取得元を同時に動かす（False なら1つずつ）
    baba_turf: str = "auto"                   # 過去SP・ST指数の想定の馬場状態（芝）: auto / 良 / 稍・重 / 不
    baba_dirt: str = "auto"                   # 同（ダ）
    # 場所別の想定（{場所: {"turf": 値, "dirt": 値}}。その場所のその芝・ダは、全体の想定より先に使う）
    baba_by_place: dict = field(default_factory=dict)

    def interval_for(self, name: str) -> float:
        v = self.intervals.get(name, SOURCES[name].default_interval)
        return max(MIN_INTERVAL, float(v))


def validate(req: IngestRequest) -> list[str]:
    errors = []
    for s in req.sources:
        if s in DISCONTINUED:
            errors.append(DISCONTINUED[s])
    unknown = [s for s in req.sources if s not in SOURCES and s not in DISCONTINUED]
    if unknown:
        errors.append(f"知らない取得元: {unknown}（使えるのは {list(ORDER)}）")
    if not req.sources:
        errors.append("取得元を1つ以上選んでください")
    if any(SOURCES[s].needs == "base" for s in req.sources if s in SOURCES) and not req.base_paths:
        errors.append("ベースCSV（レースID(新), 日付S, 枠番, 馬番, ワーク1）を指定してください")
    if "lap" in req.sources and not req.lap_paths:
        errors.append("ラップCSV（ワーク1 にレースのラップ）を指定してください")
    if "yasui" in req.sources and not req.yasui_paths:
        errors.append("安井サロンの Excel（ステータス新バージョンYYYY_M月.xlsx）を指定してください")
    if "keibaai" in req.sources:
        s, e = req.keibaai_start, req.keibaai_end
        if s is None or e is None:
            errors.append("keibaAI の開始ID・終了IDを入れてください")
        elif int(e) < int(s):
            errors.append(f"keibaAI の終了ID（{e}）が開始ID（{s}）より小さい")
        elif int(e) - int(s) + 1 > 20000:
            errors.append("keibaAI のIDの範囲が広すぎます（1回 20000 ページまで）")
    if "past" in req.sources:
        from ..past_perf_indices import norm_baba_choice
        for label, v in (("芝", req.baba_turf), ("ダ", req.baba_dirt)):
            try:
                norm_baba_choice(v)
            except ValueError:
                errors.append(f"想定馬場状態（{label}）は 自動 / 良 / 稍重 / 重 / 不良 のどれかです: {v}")
        try:
            from ..past_perf_indices import norm_baba_by_place
            norm_baba_by_place(req.baba_by_place)
        except (ValueError, TypeError) as e:
            errors.append(f"場所別の想定馬場状態: {e}")
    for name, v in req.intervals.items():
        try:
            float(v)
        except (TypeError, ValueError):
            errors.append(f"{name} のアクセス間隔が数ではありません: {v}")
    return errors


_LEVEL = re.compile(r"^(\[[A-Z]+\] )?")


def source_logger(log: Logger, info: SourceInfo, short: str) -> Logger:
    """取得元の名前を付けて出すログ（同時に動く取得元の行が混ざっても、どの取得元か分かるように）。
    もとから取得元の名前（short）のある行はそのまま。無い行は「[INFO] {名前}: …」の形にする。"""
    def tagged(msg: str) -> None:
        msg = str(msg)
        first = msg.split("\n", 1)[0]
        if short in first or info.label in first:
            log(msg)
        else:
            log(_LEVEL.sub(lambda m: f"{m.group(1) or ''}{short}: ", msg, count=1))
    return tagged


def run_ingest(req: IngestRequest, out_dir: Path, log: Logger = default_log, stop=None, session=None,
               sleep: Callable[[float], None] = time.sleep,
               on_source: Callable[[str, int, int], None] | None = None,
               on_done: Callable[[str, int, int], None] | None = None) -> dict[str, Outputs | str]:
    """選んだ取得元を実行する（既定は同時に。req.parallel=False なら1つずつ）。
    戻り値: 取得元 → Outputs（失敗は 'ERROR: …'、中止は 'CANCELLED'）。並びは ORDER の順。
    on_source(name, k, n) は取得元を始めたとき（k = 始めた順）、on_done(name, 済んだ数, n) は終わったときに呼ぶ。"""
    from . import kayochin, keibaai, kichiuma, lap, omega, past_perf
    from .. import yasui_extractor

    errors = validate(req)
    if errors:
        raise ValueError(" / ".join(errors))
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    selected = [s for s in ORDER if s in req.sources]
    n = len(selected)
    if stop is None:                         # 外からの中止の合図が無くても（CLI）、Ctrl-C で動いている取得元を止められるように
        stop = threading.Event()
    emit_lock = threading.Lock()

    def emit(msg: str) -> None:              # 1メッセージずつ（別のスレッドの行が途中に入らない）
        with emit_lock:
            log(msg)

    base = None
    if req.base_paths and any(SOURCES[s].needs == "base" or s == "yasui" for s in selected):
        base = read_base(req.base_paths, emit)
    shorts = {"omega": omega.LABEL, "kichiuma": kichiuma.LABEL, "kayochin": kayochin.LABEL, "keibaai": keibaai.LABEL,
              "lap": lap.LABEL, "yasui": yasui_extractor.LABEL, "past": past_perf.LABEL}
    count_lock = threading.Lock()
    counts = {"started": 0, "done": 0}

    def run_one(name: str) -> Outputs | str:
        info = SOURCES[name]
        slog = source_logger(emit, info, shorts[name])
        if stop is not None and stop.is_set():
            return "CANCELLED"
        with count_lock:
            counts["started"] += 1
            k = counts["started"]
        if on_source:
            on_source(name, k, n)
        emit(f"[INFO] ===== {k}/{n} {info.label} =====")
        dest = out_dir / info.folder
        t0 = time.monotonic()
        try:
            fetcher = None
            if info.scrape:
                interval = req.interval_for(name)
                slog(f"[INFO] アクセス間隔 {interval:g} 秒")
                fetcher = Fetcher(interval=interval, session=session, log=slog, stop=stop, sleep=sleep)
            if name == "omega":
                res = omega.run(base, fetcher, dest, slog)
            elif name == "kichiuma":
                res = kichiuma.run(base, fetcher, dest, slog)
            elif name == "kayochin":
                res = kayochin.run(base, fetcher, dest, slog)
            elif name == "keibaai":
                res = keibaai.run(base, fetcher, dest, req.keibaai_start, req.keibaai_end, slog)
            elif name == "lap":
                res = lap.run(req.lap_paths, dest, slog)
            elif name == "past":
                res = past_perf.run(base, dest, slog, req.baba_turf, req.baba_dirt, baba_by_place=req.baba_by_place)
            else:
                # ベースCSVの指定が無い開催日は ingest_in/base/ と entries_in/ の CSV から探す
                res = yasui_extractor.run(req.yasui_paths, base, dest, slog,
                                          search_dirs=(config.ingest_in_dir() / "base", config.entries_in_dir()),
                                          exclude_paths=req.base_paths)
            emit(f"[DONE] {info.label}: {len(res.files)} ファイル（{time.monotonic() - t0:.1f} 秒）")
            if req.ext_dir is not None and name in EXT_FOLDERS:
                ext_to = Path(req.ext_dir) / EXT_FOLDERS[name]
                try:
                    copied = copy_to_ext(res.files, dest, ext_to, slog, keep_old=(name != "past"))
                except OSError as e:     # 置けなくても取得の結果（ingest_out）は残っているので、失敗扱いにしない
                    emit(f"[WARN] {info.label}: ext_indices に置けませんでした（{type(e).__name__}: {e}）。"
                         f"ingest_out の TARGET 取込用CSVを手で {ext_to} に置いてください")
                    copied = []
                res.ext_files = copied
                if copied:
                    emit(f"[INFO] {info.label}: TARGET 取込用CSV {len(copied)} 本を {ext_to} に置きました"
                         "（replace・calc_entry_hensachi が自動で結び付けます）")
            return res
        except Cancelled:
            emit(f"[INFO] {info.label}: 中止しました")
            return "CANCELLED"
        except Exception as e:  # 1つの取得元の失敗で全体を止めない
            # 1つのメッセージで出す（別のスレッドの行が間に入らず、トレースバックがどの取得元のものか分かる）
            emit(f"[ERROR] {info.label}: {type(e).__name__}: {e}\n{traceback.format_exc(limit=3).rstrip()}")
            return f"ERROR: {type(e).__name__}: {e}"
        finally:
            with count_lock:
                counts["done"] += 1
                d = counts["done"]
            if on_done:
                on_done(name, d, n)

    results: dict[str, Outputs | str] = {}
    t_all = time.monotonic()
    if req.parallel and n > 1:
        emit(f"[INFO] {n} 個の取得元を同時に実行します（アクセス間隔は取得元ごとに守ります。"
             "ログの各行に取得元の名前が付きます）")
        with ThreadPoolExecutor(max_workers=n, thread_name_prefix="ingest") as ex:
            try:                                # スレッドを起こしている最中の Ctrl-C も同じに扱う
                futures = {name: ex.submit(run_one, name) for name in selected}
                for name in selected:
                    try:
                        results[name] = futures[name].result()
                    except Exception as e:      # run_one は例外を外に出さないはず。念のため、ほかの取得元の結果は残す
                        results[name] = f"ERROR: {type(e).__name__}: {e}"
            except BaseException:
                # Ctrl-C（KeyboardInterrupt）など。待っているのはこのスレッドだけなので、動いている取得元に中止を伝えてから
                # そのまま上に伝える（伝えないと、裏のスレッドが最後までサイトにアクセスし続ける）。with の終わりで止まるのを待つ
                stop.set()
                emit("[INFO] 中断されました。動いている取得元を止めています（次のアクセスの前に止まります）")
                raise
        emit(f"[INFO] 全体 {time.monotonic() - t_all:.1f} 秒")
    else:
        for name in selected:
            results[name] = run_one(name)
            if results[name] == "CANCELLED":
                break
    return results
