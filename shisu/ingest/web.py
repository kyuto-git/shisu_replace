"""/ingest 画面（app.py に登録する Blueprint）。

  GET  /ingest                     入力（アップロード or ingest_in/ のファイルを選ぶ）・取得元・keibaAI のID・アクセス間隔
  POST /ingest/run                 実行（裏のスレッドで run_ingest。同時に動かすのは1件だけ）
  GET  /ingest/job/<id>            進み具合とログ（実行中は2秒ごとに再読込）。終わったら出力ファイルの一覧
  POST /ingest/job/<id>/cancel     中止（次のアクセスの前に止まる）
  GET  /ingest/job/<id>/log.txt    ログ全文
  GET  /ingest/files/<id>/<path>   出力ファイル1本
  GET  /ingest/zip/<id>            出力をまとめて ZIP
出力は ingest_out/<id>/、アップロードは ingest_in/uploads/<id>/ に置く（<id> = 実行日時 YYYYMMDD_HHMMSS）。
"""
from __future__ import annotations

import collections
import datetime as _dt
import io
import ipaddress
import os
import re
import threading
import time
import unicodedata
import zipfile
from pathlib import Path

from flask import Blueprint, Response, abort, redirect, request, send_file, url_for

from .. import config
from . import MIN_INTERVAL, ORDER, SOURCES, IngestRequest, run_ingest, validate

RUN_ID = re.compile(r"^\d{8}_\d{6}(?:_\d{1,3})?$")
INPUT_KINDS = {"base": ("ベースCSV", (".csv",)), "lap": ("ラップCSV", (".csv",)),
               "yasui": ("安井 Excel", (".xlsx", ".xlsm"))}
LOG_TAIL = 400

# テストで差し替える（ネットワークに出ない偽のセッション・待たない sleep）
SESSION_FACTORY = None
SLEEP = time.sleep


class Job:
    def __init__(self, run_id: str, out_dir: Path, req: IngestRequest):
        self.id = run_id
        self.out_dir = out_dir
        self.req = req
        self.status = "running"
        self.started = _dt.datetime.now()
        self.finished: _dt.datetime | None = None
        self.running: list[str] = []          # いま動いている取得元（同時に動く）
        self.step = (0, len(req.sources))     # (済んだ数, 全体)
        self.results: dict = {}
        self.stop = threading.Event()
        self.lines: collections.deque[str] = collections.deque(maxlen=5000)
        self._lock = threading.Lock()
        self.thread: threading.Thread | None = None
        self._log_failed = False
        out_dir.mkdir(parents=True, exist_ok=True)
        self.log_path = out_dir / "ingest.log"

    def log(self, msg: str) -> None:
        """画面用のメモリとログファイルに書く。ファイルに書けなくても（フォルダが消えた・容量不足）止めない。"""
        line = f"{_dt.datetime.now():%H:%M:%S} {msg}"
        with self._lock:
            self.lines.append(line)
            try:
                with open(self.log_path, "a", encoding="utf-8") as f:
                    f.write(line + "\n")
            except OSError as e:
                if not self._log_failed:
                    self._log_failed = True
                    self.lines.append(f"[WARN] ログファイルに書けません: {e}")

    @property
    def current(self) -> str:
        with self._lock:
            return "・".join(self.running)

    def on_source(self, name: str, k: int, n: int) -> None:
        with self._lock:
            self.running.append(SOURCES[name].label)
            self.step = (self.step[0], n)

    def on_done(self, name: str, done: int, n: int) -> None:
        with self._lock:
            label = SOURCES[name].label
            if label in self.running:
                self.running.remove(label)
            self.step = (done, n)

    def run(self) -> None:
        """どんな終わり方でも status を running から外す（外さないと以後の実行がすべて 409 になる）。"""
        status = "error"
        try:
            session = SESSION_FACTORY() if SESSION_FACTORY else None
            self.results = run_ingest(self.req, self.out_dir, log=self.log, stop=self.stop, session=session,
                                      sleep=SLEEP, on_source=self.on_source, on_done=self.on_done)
            bad = [v for v in self.results.values() if isinstance(v, str)]
            status = ("cancelled" if self.stop.is_set() or "CANCELLED" in bad
                      else "error" if bad else "done")
        except BaseException as e:
            try:
                self.log(f"[ERROR] {type(e).__name__}: {e}")
            except BaseException:
                pass
        finally:
            self.finished = _dt.datetime.now()
            with self._lock:
                self.running.clear()
            self.status = status
            try:
                self.log(f"[INFO] 終了: {STATUS_LABELS.get(status, status)}")
            except BaseException:
                pass


STATUS_LABELS = {"running": "実行中", "done": "完了", "error": "完了（エラーあり）", "cancelled": "中止",
                 "interrupted": "中断（終了の記録なし。サーバの再起動などで止まった可能性）"}
JOBS: dict[str, Job] = {}
_JOBS_LOCK = threading.Lock()


_RESERVED: set[str] = set()     # 受付中（アップロードの保存・入力の確認中）で、まだ JOBS に入っていない実行


def running_job() -> Job | None:
    with _JOBS_LOCK:
        return next((j for j in JOBS.values() if j.status == "running"), None)


def busy() -> bool:
    with _JOBS_LOCK:
        return bool(_RESERVED) or any(j.status == "running" for j in JOBS.values())


def reserve_run(root: Path) -> str | None:
    """実行を1件だけ受け付ける。実行中・受付中があれば None。

    確認と予約を同じロックの中で行い、出力フォルダもその場で作る（同じ秒に2回押されても、2件目は弾かれ、
    ID も重ならない）。"""
    with _JOBS_LOCK:
        if _RESERVED or any(j.status == "running" for j in JOBS.values()):
            return None
        base = _dt.datetime.now().strftime("%Y%m%d_%H%M%S")
        rid, n = base, 0
        while (root / rid).exists() or rid in JOBS or rid in _RESERVED:
            n += 1
            rid = f"{base}_{n}"
        (root / rid).mkdir(parents=True, exist_ok=False)
        _RESERVED.add(rid)
        return rid


def release_run(run_id: str, root: Path, failed: bool) -> None:
    """予約を外す。受け付けなかった（入力エラー）ときは、空の出力フォルダと保存したアップロードを消す。"""
    with _JOBS_LOCK:
        _RESERVED.discard(run_id)
    if failed:
        import shutil
        shutil.rmtree(config.ingest_in_dir() / "uploads" / run_id, ignore_errors=True)
        d = root / run_id
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()


def unique_path(dest: Path, taken: set[Path]) -> Path:
    """同じ名前のファイルを2つアップロードしても上書きしない（a.csv, a_2.csv, …）。"""
    p, n = dest, 1
    while p in taken or p.exists():
        n += 1
        p = dest.with_name(f"{dest.stem}_{n}{dest.suffix}")
    taken.add(p)
    return p


def allowed_host() -> bool:
    """DNS リバインディング対策: Host が localhost・IP アドレス・SHISU_ALLOWED_HOSTS（カンマ区切り）のどれかのときだけ通す。

    リバインディングでは Host が攻撃側のドメイン名になる。IP アドレスで開いた場合（LAN の別の端末から）は通す。"""
    host = (request.host or "").strip().lower()
    if host.startswith("["):
        name = host[1:host.find("]")] if "]" in host else host[1:]
    else:
        name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    if name in ("localhost",) or name.endswith(".localhost"):
        return True
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        pass
    extra = {h.strip().lower() for h in os.environ.get("SHISU_ALLOWED_HOSTS", "").split(",") if h.strip()}
    return name in extra


def same_origin() -> bool:
    """別のサイトのページから送られた POST を断る（この画面はログインなしで動くため）。

    ブラウザは別サイトからのフォーム送信に Origin（と Sec-Fetch-Site）を付ける。どちらも無い POST（curl など）は通す。"""
    from urllib.parse import urlsplit
    site = request.headers.get("Sec-Fetch-Site", "")
    if site and site not in ("same-origin", "none"):
        return False
    origin = request.headers.get("Origin", "")
    if origin and origin != "null":
        return urlsplit(origin).netloc == request.host
    return origin != "null"


def safe_name(name: str) -> str:
    """アップロードのファイル名。日本語は残す（安井 Excel は名前の年・月を使う）。パスの部分・制御文字は除く。"""
    s = unicodedata.normalize("NFC", str(name or "")).replace("\\", "/").split("/")[-1]
    s = re.sub(r"[\x00-\x1f\x7f:*?\"<>|]", "_", s).strip().lstrip(".")
    return s or "upload"


def _utf8_ok(name: str) -> bool:
    try:
        name.encode("utf-8")
        return True
    except UnicodeEncodeError:      # Windows で作った zip を展開した cp932 の名前など
        return False


def listed_inputs(bad: list[str] | None = None) -> dict[str, list[str]]:
    """ingest_in/{base,lap,yasui}/ のファイル。名前が UTF-8 でないものは選べないので除き、bad に入れる。"""
    out = {}
    for kind, (_label, exts) in INPUT_KINDS.items():
        d = config.ingest_in_dir() / kind
        names = sorted(p.name for p in d.glob("*") if p.is_file() and p.suffix.lower() in exts) if d.exists() else []
        out[kind] = [n for n in names if _utf8_ok(n)]
        if bad is not None:
            bad += [f"ingest_in/{kind}/" + os.fsencode(n).decode("utf-8", "replace") for n in names if not _utf8_ok(n)]
    return out


def past_status(job_dir: Path) -> str:
    """このプロセスで動かしていない実行の状態を ingest.log の最後の「終了」行から読む。
    無ければ途中で止まった（サーバの再起動など）とみなす。"""
    label = ""
    try:
        for line in (job_dir / "ingest.log").read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.search(r"\[INFO\] 終了: (.+)$", line)
            if m:
                label = m.group(1).strip()
    except OSError:
        pass
    return label if label in STATUS_LABELS.values() else STATUS_LABELS["interrupted"]


def _out_files(job_dir: Path) -> list[str]:
    if not job_dir.exists():
        return []
    return sorted(str(p.relative_to(job_dir)) for p in job_dir.rglob("*") if p.is_file())


def _job_dir(run_id: str) -> Path:
    if not RUN_ID.match(run_id or ""):
        abort(404)
    d = config.ingest_out_dir() / run_id
    if not d.is_dir():
        abort(404)
    return d


FORM_BODY = """
<div class="card"><h1>指数の取得（スクレイピング・ラップ計算・安井Excel）</h1>
<div class="muted">TARGET のベースCSV（レースID(新), 日付S, 枠番, 馬番, ワーク1）を1回渡せば、選んだ取得元をまとめて実行します。
出力は <code>ingest_out/実行日時/</code> に、取得元ごとの「TARGET 取込用（日付別 レースID(新), ワーク1 の2列・cp932）」と「マージ完全版」。</div>
{% if running %}<div class="warn" style="margin-top:8px">実行中のジョブがあります: <a href="{{ url_for('ingest.job', run_id=running.id) }}">{{ running.id }}</a>（終わるまで新しい実行はできません）</div>{% endif %}
{% for e in errors %}<div class="warn" style="margin-top:6px">{{ e }}</div>{% endfor %}
</div>
<form method="post" action="{{ url_for('ingest.run') }}" enctype="multipart/form-data">
<div class="card"><h1>1. 取得元</h1><div class="cbs">
{% for s in sources %}<label class="cb"><input type="checkbox" name="src" value="{{ s.name }}" {{ 'checked' if s.name in q_src else '' }}>{{ s.label }}</label>{% endfor %}
</div>
<div class="grid" style="margin-top:10px">
  <div><label>keibaAI 開始ID</label><input name="keibaai_start" value="{{ q.keibaai_start }}" inputmode="numeric" style="width:100%"></div>
  <div><label>keibaAI 終了ID</label><input name="keibaai_end" value="{{ q.keibaai_end }}" inputmode="numeric" style="width:100%"></div>
  {% for s in sources if s.scrape %}<div><label>{{ s.label }} の間隔（秒）</label>
    <input name="interval_{{ s.name }}" value="{{ q['interval_' ~ s.name] or s.default_interval }}" style="width:100%"></div>{% endfor %}
</div>
<div class="muted" style="margin-top:6px">アクセス間隔は {{ min_interval }} 秒未満にできません。keibaAI は muryou-keiba-ai.jp の連番ID（URL の最後の数字）を範囲で指定します。</div>
<h2 style="margin-top:12px">想定馬場状態（過去SP・ST指数用）</h2>
<div class="muted">全体の設定（どの場所にも使う）</div>
<div class="grid">
  {% for field, label in (('baba_turf', '芝'), ('baba_dirt', 'ダ')) %}<div><label>{{ label }}</label><select name="{{ field }}" style="width:100%">
    {% for v, text in baba_choices %}<option value="{{ v }}" {{ 'selected' if q.get(field, baba_saved[field]) == v else '' }}>{{ text }}</option>{% endfor %}</select></div>{% endfor %}
</div>
<input type="hidden" name="baba_place_shown" value="1">
{% macro place_box(place, hot) %}<span class="bp{{ ' bp-week' if hot else '' }}{{ ' bp-set' if bp.get(place) else '' }}" data-place="{{ place }}"><b>{{ place }}</b>{% for key, label in (('turf', '芝'), ('dirt', 'ダ')) %}
 <label>{{ label }}<select name="baba_{{ key }}_{{ place }}">{% for v, text in bp_choices %}<option value="{{ v }}" {{ 'selected' if bp.get(place, {}).get(key, 'auto') == v else '' }}>{{ text }}</option>{% endfor %}</select></label>{% endfor %}</span>{% endmacro %}
<div class="muted" style="margin-top:8px"><b>場所別の上書き</b>（東京は良・京都は重 のように、場所ごとに馬場が違うとき。選んだ場所のその芝・ダは、上の全体の設定より先に使います。
「全体設定に従う」のままなら全体の設定）</div>
<div class="bps">{% for place in (bp_week or bp_places) %}{{ place_box(place, bp_week) }}{% endfor %}</div>
{% if bp_week %}<div class="muted">↑ 今週の開催場（<code>entries_in/</code>・<code>ingest_in/base/</code> のCSVから）: {{ bp_week|join('・') }}</div>
<details class="filters" {{ 'open' if bp_other_set else '' }}><summary>ほかの場（{{ bp_others|length }}場）を開く{% if bp_other_set %}（上書きあり: {{ bp_other_set|join('・') }}）{% endif %}</summary>
<div class="bps">{% for place in bp_others %}{{ place_box(place, False) }}{% endfor %}</div></details>
{% else %}<div class="muted">（<code>entries_in/</code> か <code>ingest_in/base/</code> に今週の出馬表CSVがあれば、その開催場だけを上に出します）</div>{% endif %}
<style>.bps{display:flex;flex-wrap:wrap;gap:6px;margin:4px 0}.bp{display:inline-flex;align-items:center;gap:6px;padding:3px 8px;border:1px solid #e5e7eb;border-radius:6px;font-size:12px;background:#fff}
.bp label{display:inline-flex;align-items:center;gap:3px;margin:0}.bp select{font-size:12px;padding:1px 2px}.bp-week{border-color:#93c5fd;background:#eff6ff}.bp-set{border-color:#f59e0b;background:#fffbeb}
ul.need{margin:4px 0 4px 18px;padding:0}ul.need li{margin:1px 0}</style>
<div class="muted" style="margin-top:8px"><b>過去SP・ST指数に必要なファイルと置き場所</b>
<ul class="need">
<li><code>result_indices/</code>：SP・ST の結果指数（<code>SP*.csv</code>／<code>speed*.zip</code>／<code>st_se*.csv</code>／<code>st_se*.zip</code>。サブフォルダ・ZIP のままでよい）</li>
<li><code>raw_csv/</code>：先週分など直近の過去基本CSV（<b>TARGET ★6タブ</b>から出したタイムM・対戦MのCSV。名前に「タイム」か「対戦」を入れる）。
<b>ここに置くだけ</b>で、計算の前に <code>csv_files/</code> へ自動で統合され、済んだファイルは <code>raw_csv/merged_done/</code> に移ります（<code>csv_files/</code> に全期間ぶんの <code>全場_タイムM.csv</code> がある運用が前提。<code>全場_タイムM.csv</code> が無く、地域別の基本CSV（または <code>全場_対戦M.csv</code>）だけがある場所では、履歴が今回の分だけにならないように、自動では統合せず警告を出します。<code>csv_files/</code> が空で、前に作った履歴も無ければ、そのまま統合します。履歴だけが <code>master_csv/</code> に残っている場所でも統合しません）</li>
<li><code>csv_files/</code>：統合済みの全期間の過去基本CSV（<code>全場_タイムM.csv</code>・<code>全場_対戦M.csv</code>。自動で管理するので、手で動かす必要はありません）</li>
<li>ベースCSV（下の「2. 入力ファイル」）：馬名・芝ダ・距離・年限定 のある出馬表CSV（<code>entries_in/</code> に置く形）</li>
</ul>
<b>算出ロジック</b>：各馬の「今走より前・600日以内」の平地の確定走（取消・除外・障害は除く。その走の結果指数だけを使い、今走の結果は使いません）から、
段階①〜⑤の順に対象の走を決めます（① 同じ芝ダ・距離差400m以内・同じ馬場状態3区分（良／稍・重／不）→ ② 同じ芝ダ・距離差400m以内 → ③ 距離差400m以内（今走の馬場状態が分かれば、同じ馬場状態も）→ ④ 同じ芝ダ → ⑤ 600日以内の全走）。
<b>古馬戦は最低3走</b>そろう最初の段階まで条件を緩め（⑤は1〜2走でも使う）、<b>2歳戦・3歳限定戦は最低1走</b>ある最初の段階を使います。
その走の直近3走・5走の<b>平均</b>と<b>最高</b>（SP・ST それぞれ4つ ＝ 8指数）を出します（対象の走が無い馬は値なし）。<br>
<b>想定馬場状態</b>は段階①・③の「同じ馬場状態」の判定に使い、古馬戦にも2歳戦・3歳限定戦にも効きます。稍重 と 重 は、この判定では同じ区分（稍・重）ですが、
選んだ値はそのまま保存され、build_db.py が今走の3着内基準値を引くときに使います（芝は 良／良以外、ダートは 良・稍重／重・不良 で分かれるので、<b>ダートが重の日は「重」を選ぶ</b>と基準値も重・不良の側になります）。優先は 場所別の上書き → 全体の設定 → 出馬表の 馬場状態 の列（無ければ②から）。
取得元「過去SP・ST指数」にチェックして実行し、成功すると全体・場所別とも保存され、次にこの画面を開いたときに復元されます（ほかの取得元だけの実行・失敗した実行では保存しません）。calc_entry_hensachi.py・build_db.py の既定にもなります（過去レースの replace は想定を使わず、確定の馬場状態で計算し直します）。</div>
<input type="hidden" name="to_ext_shown" value="1">
<label class="cb" style="margin-top:8px"><input type="checkbox" name="to_ext" value="1" {{ 'checked' if q.get('to_ext', True) else '' }}>TARGET 取込用CSVを <code>ext_indices/</code> にも置く（過去レースの replace と出馬表の calc_entry_hensachi が自動で結び付けます。Ω・吉馬・かよちん・keibaAI・安井）</label>
</div>
<div class="card"><h1>2. 入力ファイル</h1>
{% for kind, (label, exts) in kinds.items() %}
<h2>{{ label }}{% if kind == 'base' %}（①〜④と安井の照合に使う。安井は未指定でも ingest_in/base/・entries_in/ に該当日のCSVがあれば自動で使う）{% elif kind == 'lap' %}（⑥ ワーク1 にレースのラップ）{% else %}（ステータス新バージョンYYYY_M月.xlsx）{% endif %}</h2>
<input type="file" name="{{ kind }}_files" multiple accept="{{ exts|join(',') }}">
{% if listed[kind] %}<div class="muted" style="margin-top:4px">または ingest_in/{{ kind }}/ から選ぶ:</div><div class="cbs">
{% for f in listed[kind] %}<label class="cb"><input type="checkbox" name="{{ kind }}_pick" value="{{ f }}" {{ 'checked' if f in q_pick[kind] else '' }}>{{ f }}</label>{% endfor %}</div>
{% else %}<div class="muted">（ingest_in/{{ kind }}/ にファイルを置くと、ここから選べます）</div>{% endif %}
{% endfor %}
<div style="margin-top:12px"><button type="submit" {{ 'disabled' if busy else '' }}>実行</button></div>
</div></form>
<div class="card" id="raw"><h1>過去基本CSV（タイムM・対戦M）の統合・列パッチ</h1>
<div class="muted">TARGET ★6タブで追加抽出した基本CSVを <code>csv_files/全場_タイムM.csv</code>・<code>全場_対戦M.csv</code> に統合します。
レースID(新) が重なる行は新しいファイルを優先し、最大10年分（データの最新年の9年前以降）を残します。
基本CSVはファイル名に「タイム」「マイニング」または「対戦」を入れてください。<br>
<b>列パッチ</b>: <code>レースID(新)</code> と補いたい列（前走の列など）だけのCSV（<code>指数</code> 列なし・名前は自由）は、
<code>全場_タイムM.csv</code>・<code>全場_対戦M.csv</code> の両方の同じ馬の行に、空でない値を上書き・補完します。<br>
済んだファイルは <code>raw_csv/merged_done/</code> に移ります。<br>
<b>このボタンを押さなくても</b>、<code>raw_csv/</code> に置いたファイルは「過去SP・ST指数」の実行・calc_entry_hensachi.py・replace_csv_ver3.py の最初に自動で統合されます
（ここは、すぐに統合したいとき・アップロードして統合したいとき用）。</div>
{% for e in raw_errors %}<div class="warn" style="margin-top:6px">{{ e }}</div>{% endfor %}
<form method="post" action="{{ url_for('ingest.raw_merge') }}" enctype="multipart/form-data" style="margin-top:8px">
<input type="file" name="raw_files" multiple accept=".csv">
{% if raw_listed %}<div class="muted" style="margin-top:4px">raw_csv/ にあるファイル（統合するものにチェック）:</div><div class="cbs">
{% for f in raw_listed %}<label class="cb"><input type="checkbox" name="raw_pick" value="{{ f }}" checked>{{ f }}</label>{% endfor %}</div>
{% else %}<div class="muted">（raw_csv/ にファイルを置くと、ここから選べます）</div>{% endif %}
<div style="margin-top:8px"><button type="submit">統合する</button></div></form></div>
{% if past %}<div class="card"><h1>これまでの実行</h1><table><thead><tr><th>実行</th><th>状態</th><th>ファイル数</th></tr></thead><tbody>
{% for p in past %}<tr><td><a href="{{ url_for('ingest.job', run_id=p.id) }}">{{ p.id }}</a></td><td>{{ p.status }}</td><td class="num">{{ p.n }}</td></tr>{% endfor %}
</tbody></table></div>{% endif %}
"""

RAW_BODY = """
<div class="card"><h1>過去基本CSVの統合・列パッチ：{{ '完了' if results else '統合・反映したファイルはありません' }}</h1>
{% for r in results %}<div style="margin-top:4px">{{ r.summary() }}</div>{% endfor %}
{% for r in results if r.moved %}<div class="muted" style="margin-top:4px">{{ r.kind }}: {{ r.moved|length }} 本を raw_csv/merged_done/ に移しました</div>{% endfor %}
<div style="margin-top:8px"><a href="{{ url_for('ingest.index') }}#raw">戻る</a></div></div>
<div class="card"><h1>ログ</h1><pre style="font-size:12px;white-space:pre-wrap">{{ lines|join('\n') }}</pre></div>
"""
from ..raw_merge import MERGE_LOCK as RAW_LOCK      # 統合ボタンと、過去SP・ST の計算の前の自動統合で同じロック（同時に2つ動かさない）


JOB_BODY = """
{% if job_running %}<meta http-equiv="refresh" content="2">{% endif %}
<div class="card"><h1>実行 {{ run_id }}：{{ status }}</h1>
{% if job_running %}<div>済み {{ step[0] }}/{{ step[1] }}{% if current %} ／ 実行中（同時に取得）: {{ current }}{% endif %}</div>
<form method="post" action="{{ url_for('ingest.cancel', run_id=run_id) }}" style="margin-top:8px"><button type="submit" style="background:#b91c1c">中止</button></form>{% endif %}
{% if results %}<table style="margin-top:8px"><thead><tr><th>取得元</th><th>結果</th><th>取得値あり / 行</th><th>ファイル</th></tr></thead><tbody>
{% for r in results %}<tr><td>{{ r.label }}</td><td>{{ r.state }}</td><td class="num">{{ r.ratio }}</td><td class="num">{{ r.files }}</td></tr>{% endfor %}
</tbody></table>{% endif %}
{% for n in notes %}<div class="warn" style="margin-top:6px">{{ n }}</div>{% endfor %}
<div style="margin-top:8px"><a href="{{ url_for('ingest.index') }}">入力に戻る</a> ／ <a href="{{ url_for('ingest.log_txt', run_id=run_id) }}">ログ全文</a>
{% if files %} ／ <a href="{{ url_for('ingest.zip_all', run_id=run_id) }}">出力をまとめて ZIP</a>{% endif %}</div></div>
<div class="card"><h1>ログ（最後の {{ tail|length }} 行）</h1><pre style="font-size:12px;white-space:pre-wrap">{{ tail|join('\n') }}</pre></div>
{% if files %}<div class="card"><h1>出力ファイル（{{ files|length }}）</h1><table><tbody>
{% for f in files %}<tr><td><a href="{{ url_for('ingest.download', run_id=run_id, rel=f) }}">{{ f }}</a></td></tr>{% endfor %}
</tbody></table></div>{% endif %}
"""


# 想定馬場状態のプルダウン（値, 表示）
# 値は保存する形（4区分: 良 / 稍 / 重 / 不）。過去SP・ST の計算は 稍・重 を1つに丸め、基準値はダの 稍（良稍）と 重（重不良）を分ける
BABA_VALUE_OPTIONS = (("良", "良"), ("稍", "稍重"), ("重", "重"), ("不", "不良"))
BABA_LEGACY_OPTION = ("稍・重", "稍・重（前の設定）")     # 前の形（3区分）で保存した値が選ばれているときだけ出す
BABA_OPTIONS = (("auto", "自動（出馬表の列／無ければ指定なし）"),) + BABA_VALUE_OPTIONS


# 場所別の上書きのプルダウン（値, 表示）
BABA_PLACE_OPTIONS = (("auto", "全体設定に従う"),) + BABA_VALUE_OPTIONS


def _with_legacy(options: tuple, values) -> tuple:
    """前の形の値（稍・重）が今の選択に入っていれば、その選択肢を足す（開いただけで別の値に変わらないように）。"""
    return options + (BABA_LEGACY_OPTION,) if BABA_LEGACY_OPTION[0] in set(values) else options
WEEK_SPAN_DAYS = 3            # 「今週の開催場」= いちばん新しい開催日から、この日数以内の開催日の場所（土・日・月の3日開催まで）
WEEK_FILE_MAX_BYTES = 20_000_000   # これより大きいファイル（出馬表・ベースCSVではない）は、開催場の検出では読まない
_PLACES_CACHE: dict[tuple, frozenset] = {}
_PLACES_LOCK = threading.Lock()    # 画面を同時に開いたときに、覚えの掃除と書き込みが重ならないように


def _baba_saved() -> dict:
    """前に選んだ想定馬場状態（past_perf_settings.json。無ければ 自動・場所別の指定なし）。"""
    from ..past_perf_indices import load_settings
    return load_settings()


def _file_days(path: Path) -> frozenset:
    """CSV（出馬表・ベースCSV）にある (開催日 YYYYMMDD, 場所) の組。読めない・列が無ければ空。"""
    from ..past_perf_indices import JRA_PLACES, norm_place
    from .common import CODE_TO_PLACE, RID, read_table
    key = None
    try:
        st = path.stat()
        key = (str(path), st.st_size, st.st_mtime_ns)
        hit = _PLACES_CACHE.get(key)
        if hit is not None:
            return hit
        if st.st_size > WEEK_FILE_MAX_BYTES:        # 出馬表・ベースCSVではない大きなファイルは読まない
            raise ValueError("too large")
        df = read_table(path, RID, log=lambda _m: None)      # 取得元と同じ読み方（BOM なし UTF-8 も）
        rid = df[RID].astype(str).str.replace(r"\D", "", regex=True) if RID in df.columns else None
        if rid is None:
            raise ValueError("no race id")
        ok = rid.str.len() >= 16
        days = rid.str[:8]
        places = df["場所"].map(norm_place) if "場所" in df.columns else rid.str[8:10].map(CODE_TO_PLACE)
        places = places.where(places.isin(JRA_PLACES), rid.str[8:10].map(CODE_TO_PLACE))
        out = frozenset((d, pl) for d, pl, good in zip(days, places, ok) if good and isinstance(pl, str) and pl in JRA_PLACES)
    except Exception:
        out = frozenset()
    if key is not None:
        with _PLACES_LOCK:
            _PLACES_CACHE[key] = out
    return out


def week_places() -> list[str]:
    """今週の開催場（JRA_PLACES の順）: entries_in/ と ingest_in/base/ の CSV のうち、いちばん新しい開催日から
    WEEK_SPAN_DAYS 日以内の開催日の場所。CSV が無い・読めなければ []。"""
    from ..past_perf_indices import JRA_PLACES
    pairs: set = set()
    seen: set = set()
    for d in (config.entries_in_dir(), config.ingest_in_dir() / "base"):
        try:
            files = sorted(p for p in d.iterdir() if p.suffix.lower() == ".csv" and p.is_file())
        except OSError:
            continue
        seen.update(str(p) for p in files)
        for p in files:
            pairs |= _file_days(p)
    with _PLACES_LOCK:                                              # 無くなったファイル・前の中身の覚えを捨てる
        by_path: dict = {}
        for key in list(_PLACES_CACHE):
            if key[0] not in seen:
                _PLACES_CACHE.pop(key, None)
            else:
                by_path.setdefault(key[0], []).append(key)
        for keys in by_path.values():
            for key in sorted(keys, key=lambda k: k[2])[:-1]:
                _PLACES_CACHE.pop(key, None)
    days = {}
    for day, place in pairs:
        try:
            days.setdefault(_dt.date(int(day[:4]), int(day[4:6]), int(day[6:8])).toordinal(), set()).add(place)
        except ValueError:
            continue
    if not days:
        return []
    last = max(days)
    found = set().union(*(pl for o, pl in days.items() if last - o <= WEEK_SPAN_DAYS))
    return [p for p in JRA_PLACES if p in found]


def form_baba_place(f) -> dict | None:
    """フォームの場所別の上書き（baba_turf_東京・baba_dirt_京都 …）→ {場所: {"turf": 値, "dirt": 値}}（値はそのまま。
    検査は validate）。フォームを経ない POST（baba_place_shown が無い）は None（保存してある値を使う）。"""
    from ..past_perf_indices import JRA_PLACES
    if not f.get("baba_place_shown"):
        return None
    out: dict[str, dict[str, str]] = {}
    for place in JRA_PLACES:
        for key in ("turf", "dirt"):
            v = (f.get(f"baba_{key}_{place}") or "").strip()
            if v and v != "auto":
                out.setdefault(place, {})[key] = v
    return out


def _int_or_none(v: str):
    v = unicodedata.normalize("NFKC", v or "").strip().replace(",", "")
    return int(v) if re.fullmatch(r"\d+", v) else None


def make_blueprint(render) -> Blueprint:
    bp = Blueprint("ingest", __name__, url_prefix="/ingest")

    @bp.before_request
    def _check_host():
        if not allowed_host():
            abort(403)

    def raw_listed() -> list[str]:
        from ..raw_merge import pending_files
        return [p.name for p in pending_files(config.raw_dir()) if _utf8_ok(p.name)]

    def place_view(q: dict, saved: dict) -> dict:
        """場所別の上書きの欄: 今週の開催場を上に、ほかの場は折りたたみ（上書きのある場があれば開いておく）。"""
        from ..past_perf_indices import JRA_PLACES
        bp = q["baba_by_place"] if isinstance(q.get("baba_by_place"), dict) else saved["by_place"]
        week = week_places()
        others = [p for p in JRA_PLACES if p not in week]
        picked = [v for d in bp.values() if isinstance(d, dict) for v in d.values()]
        return {"bp": bp, "bp_choices": _with_legacy(BABA_PLACE_OPTIONS, picked), "bp_places": JRA_PLACES, "bp_week": week,
                "bp_others": others if week else [], "bp_other_set": [p for p in others if bp.get(p)] if week else []}

    def form(errors=(), q=None, status=200, raw_errors=()):
        q = q or {}
        root = config.ingest_out_dir()
        past = []
        if root.exists():
            for d in sorted((p for p in root.iterdir() if p.is_dir() and RUN_ID.match(p.name)), reverse=True)[:20]:
                j = JOBS.get(d.name)
                past.append({"id": d.name, "status": STATUS_LABELS[j.status] if j else past_status(d),
                             "n": sum(1 for f in _out_files(d) if f != "ingest.log")})
        picks = {k: set(q.get(f"{k}_pick", [])) for k in INPUT_KINDS}
        saved = _baba_saved()
        bad_names: list[str] = []
        listed = listed_inputs(bad_names)
        if bad_names:
            errors = list(errors) + [f"ファイル名を UTF-8 で読めないので選べません（名前を付け直してください）: {n}"
                                     for n in bad_names]
        return render("指数の取得", FORM_BODY, sources=[SOURCES[n] for n in ORDER], kinds=INPUT_KINDS,
                      listed=listed, errors=list(errors), running=running_job(), busy=busy(), past=past,
                      q=q, q_src=set(q.get("src", [])), q_pick=picks, min_interval=MIN_INTERVAL,
                      baba_choices=_with_legacy(BABA_OPTIONS, [q.get(k, saved[k]) for k in ("baba_turf", "baba_dirt")]),
                      baba_saved=saved, **place_view(q, saved),
                      raw_listed=raw_listed(), raw_errors=list(raw_errors)), status

    @bp.route("/raw_merge", methods=["POST"])
    def raw_merge():
        """追加の過去基本CSV・列パッチをアップロード（または raw_csv/ から選び）、csv_files/全場_*.csv に統合する・当てる。"""
        from .. import raw_merge as rm
        if not same_origin():
            abort(403)
        if not RAW_LOCK.acquire(blocking=False):
            return form(raw_errors=["ほかの統合を実行中です。終わってからやり直してください"], status=409)
        try:
            raw = config.raw_dir()
            listed = set(raw_listed())
            picked = [raw / n for n in request.form.getlist("raw_pick") if n in listed]   # 一覧にある名前だけ
            uploads = [f for f in request.files.getlist("raw_files") if f and f.filename]
            bad = [f.filename for f in uploads if not f.filename.lower().endswith(".csv")]
            if bad:
                return form(raw_errors=[f"CSV ファイルにしてください: {n}" for n in bad], status=400)
            raw.mkdir(parents=True, exist_ok=True)
            taken: set[Path] = set()
            saved: list[Path] = []
            for f in uploads:
                dest = unique_path(raw / rm.safe_upload_name(f.filename), taken)
                f.save(dest)
                saved.append(dest)
            # 中身で決める: 指数 列の無いCSVは列パッチ、それ以外は名前で タイムM / 対戦M。どちらでもなければ受け付けない
            unknown = [p for p in saved if rm.file_role(p) is None]
            if unknown:
                for p in saved:
                    p.unlink(missing_ok=True)
                return form(raw_errors=[f"基本CSVなら名前に「タイム」「マイニング」または「対戦」を入れてください。"
                                        f"列パッチなら レースID(新) と補う列だけにしてください（指数 列を入れない）: {p.name}"
                                        for p in unknown], status=400)
            picked += saved
            if not picked:
                return form(raw_errors=["統合するファイルを選ぶかアップロードしてください"], status=400)
            lines: list[str] = []
            results = rm.merge_raw(raw, config.csv_dir(), files=picked, log=lines.append)
            return render("過去基本CSVの統合", RAW_BODY, results=[r for r in results if r.files], lines=lines)
        finally:
            RAW_LOCK.release()

    @bp.route("", methods=["GET"])
    def index():
        return form()

    @bp.route("/run", methods=["POST"])
    def run():
        f = request.form
        q = {"src": f.getlist("src"), "keibaai_start": f.get("keibaai_start", ""),
             "keibaai_end": f.get("keibaai_end", ""),
             # チェックを外して送ったときだけ置かない（フォームを経ない POST は既定どおり置く）
             "to_ext": bool(f.get("to_ext")) or not f.get("to_ext_shown")}
        for n in ORDER:
            q[f"interval_{n}"] = f.get(f"interval_{n}", "")
        for k in INPUT_KINDS:
            q[f"{k}_pick"] = f.getlist(f"{k}_pick")
        saved = _baba_saved()
        for k in ("baba_turf", "baba_dirt"):                       # フォームを経ない POST は保存してある値（無ければ 自動）
            q[k] = (f.get(k) or saved[k]).strip()
        picked = form_baba_place(f)                                # 場所別の上書きも同じ（フォームからなら、選んだとおり）
        q["baba_by_place"] = saved["by_place"] if picked is None else picked
        if not same_origin():
            abort(403)
        root = config.ingest_out_dir()
        run_id = reserve_run(root)
        if run_id is None:
            return form(["実行中のジョブがあります。終わってから実行してください"], q, 409)
        ok = False
        errors: list[str] = []
        try:
            errors, req, paths = _accept(run_id, q)
            if not errors:
                job = Job(run_id, root / run_id, req)
                job.log(f"[INFO] 取得元: {', '.join(SOURCES[s].label for s in req.sources)}")
                if "past" in req.sources:
                    from ..past_perf_indices import baba_text, norm_baba_by_place
                    by_place = norm_baba_by_place(req.baba_by_place)
                    job.log(f"[INFO] 想定馬場状態（過去SP・ST指数用）: 芝 {req.baba_turf}・ダ {req.baba_dirt}"
                            + (f"（{baba_text(req.baba_turf, req.baba_dirt, by_place)}）" if by_place else ""))
                for kind in INPUT_KINDS:
                    for p in paths[kind]:
                        job.log(f"[INFO] 入力（{INPUT_KINDS[kind][0]}）: {p.name}")
                with _JOBS_LOCK:
                    JOBS[run_id] = job
                job.thread = threading.Thread(target=job.run, name=f"ingest-{run_id}", daemon=True)
                job.thread.start()
                ok = True
        finally:
            release_run(run_id, root, failed=not ok)
        if errors:      # 予約を外してから描く（実行ボタンが押せる・受け付けなかった実行を一覧に出さない）
            return form(errors, q, 400)
        return redirect(url_for("ingest.job", run_id=run_id))

    def _accept(run_id: str, q: dict):
        """アップロードを保存し、選んだファイルと合わせて IngestRequest を作る。戻り値: (エラー, 要求, 入力パス)。"""
        paths: dict[str, list[Path]] = {k: [] for k in INPUT_KINDS}
        listed = listed_inputs()
        taken: set[Path] = set()
        for kind, (_label, exts) in INPUT_KINDS.items():
            for name in dict.fromkeys(q[f"{kind}_pick"]):          # 同じファイルを2回選んでも1回
                if name in listed[kind]:
                    paths[kind].append(config.ingest_in_dir() / kind / name)
            for up in request.files.getlist(f"{kind}_files"):
                if not up or not up.filename:
                    continue
                name = safe_name(up.filename)
                if Path(name).suffix.lower() not in exts:
                    return [f"{INPUT_KINDS[kind][0]} に使えないファイル: {name}"], None, paths
                dest = unique_path(config.ingest_in_dir() / "uploads" / run_id / kind / name, taken)
                dest.parent.mkdir(parents=True, exist_ok=True)
                up.save(dest)
                paths[kind].append(dest)
        intervals = {}
        bad = []
        for n in ORDER:
            raw = unicodedata.normalize("NFKC", q[f"interval_{n}"] or "").strip()
            if SOURCES[n].scrape and raw:
                try:
                    intervals[n] = float(raw)
                except ValueError:
                    bad.append(f"{SOURCES[n].label} のアクセス間隔が数ではありません: {raw}")
        ks, ke = _int_or_none(q["keibaai_start"]), _int_or_none(q["keibaai_end"])
        if "keibaai" in q["src"] and ((q["keibaai_start"] and ks is None) or (q["keibaai_end"] and ke is None)):
            bad.append("keibaAI の開始ID・終了IDは数で入れてください")
        req = IngestRequest(sources=[s for s in q["src"] if s in SOURCES], base_paths=paths["base"],
                            lap_paths=paths["lap"], yasui_paths=paths["yasui"], keibaai_start=ks, keibaai_end=ke,
                            intervals=intervals, ext_dir=config.ext_dir() if q["to_ext"] else None,
                            baba_turf=q["baba_turf"], baba_dirt=q["baba_dirt"], baba_by_place=q["baba_by_place"])
        return bad + validate(req), req, paths

    @bp.route("/job/<run_id>", methods=["GET"])
    def job(run_id):
        d = _job_dir(run_id)
        j = JOBS.get(run_id)
        log_path = d / "ingest.log"
        if j is not None:
            tail = list(j.lines)[-LOG_TAIL:]
        else:
            tail = log_path.read_text(encoding="utf-8").splitlines()[-LOG_TAIL:] if log_path.exists() else []
        results, notes = [], []
        if j is not None:
            for name, r in j.results.items():
                if isinstance(r, str):
                    results.append({"label": SOURCES[name].label, "state": r, "ratio": "", "files": ""})
                else:
                    results.append({"label": SOURCES[name].label, "state": "OK",
                                    "ratio": f"{r.matched}/{r.total}", "files": len(r.files)})
                    notes += [f"{SOURCES[name].label}: {n}" for n in r.notes]
        running = j is not None and j.status == "running"
        files = [] if running else [f for f in _out_files(d) if f != "ingest.log"]
        return render("指数の取得", JOB_BODY, run_id=run_id, status=STATUS_LABELS[j.status] if j else past_status(d),
                      job_running=running, step=j.step if j else (0, 0), current=j.current if j else "",
                      results=results, notes=notes, tail=tail, files=files)

    @bp.route("/job/<run_id>/cancel", methods=["POST"])
    def cancel(run_id):
        if not same_origin():
            abort(403)
        _job_dir(run_id)
        j = JOBS.get(run_id)
        if j is not None and j.status == "running":
            j.stop.set()
            j.log("[INFO] 中止を受け付けました（次のアクセスの前に止まります）")
        return redirect(url_for("ingest.job", run_id=run_id))

    @bp.route("/job/<run_id>/log.txt", methods=["GET"])
    def log_txt(run_id):
        p = _job_dir(run_id) / "ingest.log"
        text = p.read_text(encoding="utf-8") if p.exists() else ""
        return Response(text, mimetype="text/plain; charset=utf-8")

    @bp.route("/files/<run_id>/<path:rel>", methods=["GET"])
    def download(run_id, rel):
        d = _job_dir(run_id).resolve()
        p = (d / rel).resolve()
        if d not in p.parents or not p.is_file():
            abort(404)
        return send_file(p, as_attachment=True, download_name=p.name)

    @bp.route("/zip/<run_id>", methods=["GET"])
    def zip_all(run_id):
        d = _job_dir(run_id)
        j = JOBS.get(run_id)
        if j is not None and j.status == "running":
            abort(409)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for rel in _out_files(d):
                z.write(d / rel, f"{run_id}/{rel}")
        buf.seek(0)
        return send_file(buf, mimetype="application/zip", as_attachment=True, download_name=f"ingest_{run_id}.zip")

    return bp
