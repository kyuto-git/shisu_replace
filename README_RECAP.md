# README_RECAP

開発再開時の「思い出し用」要約。詳細な仕様は **CLAUDE.md** を参照（コードが正、CLAUDE.md はコードに合わせて更新）。

更新日: 2026-12-05

## 流れ

```
raw_csv/（先週分・追加分の基本CSV。置くだけ）─ replace の最初／calc_entry_hensachi・/ingest の過去SP・ST の直前に自動で統合 ─> csv_files/全場_タイムM.csv・全場_対戦M.csv（重複は後優先・最大10年）
raw_csv/（列パッチ: レースID(新) と前走の列だけ・指数 列なし）─ 統合のあとに 全場_タイムM・全場_対戦M の両方へ横結合（空でない値で上書き）
csv_files/（★6タブの基本CSV {地域}_タイムM / {地域}_対戦M。従来の {地域}_{指数名} も可）＋ ext_indices/（外部指数CSV群）
           ─ replace_csv_ver3.py ─> master_csv/（1頭1行。キーの部品・22条件・偏差値・順位）
           ─ screen_families.py（推奨）─> screening_report.csv / selected_families.json（使う family）
           ─ aggregate_stats_ver2.py ─> agg_csv/agg_master_{地域}_{指数名}.csv.gz（master 1本につき1ファイル。
                                      family × s1/s2 × オッズ帯の成績表を縦に並べる。既定でコンパクト化）＋ families.json
           ─ build_db.py ─> racing.db（unified_all, __tables_meta__, __families__。1表ずつのテーブル foragg_* は作らない）
entries_in/（マイニング値だけの出馬表1本でよい）＋ ext_indices/ ─ calc_entry_hensachi.py ─> entries_out/
           ─ build_db.py --mode entries ─> racing.db（entries_*, entries_xjoin_*）
app.py（http://localhost:8000）: 横断検索 / 出馬表 / 条件ヒット馬 / レース別 WEDGE 一覧 / 指数の取得（/ingest）
ingest_in/ ─ ingest.py（または /ingest）─> ingest_out/実行日時/（Ω・吉馬6・かよちん・keibaAI・ラップ6・安井 → TARGET 取込用CSV ＝ ext_indices の形式A。一隊は廃止）
           ─> ext_indices/ にもコピー（既定。同じ名前は馬ごとに足し合わせ。--no-ext-copy で止める。ラップ6は台帳に未登録なのでコピーしない）
```

正規化・22条件・family・キー・偏差値・分類・照合は共通パッケージ `shisu/` にある。**キーに関わる変更は必ず `shisu/` で行う**（過去側と出馬表側で同じ関数を使うことで一致を保証している）。

## よく使うコマンド（プロジェクト直下）

```bash
docker build -t csv_processor_shisu .
docker run --rm -v "$(pwd)":/app csv_processor_shisu python replace_csv_ver3.py --clean
docker run --rm -v "$(pwd)":/app csv_processor_shisu python screen_families.py --indicators タイムM,対戦M --workers 4 --export-selected
docker run --rm -v "$(pwd)":/app csv_processor_shisu python screen_families.py --from-report --export-selected   # 採点し直さず選抜だけ
docker run --rm -v "$(pwd)":/app csv_processor_shisu python aggregate_stats_ver2.py --clean --workers 4
docker run --rm -v "$(pwd)":/app csv_processor_shisu python aggregate_stats_ver2.py --resume --workers 4   # 止まったら続きから
docker run --rm -v "$(pwd)":/app csv_processor_shisu python calc_entry_hensachi.py --merge-only --clean
docker run --rm -v "$(pwd)":/app csv_processor_shisu python calc_entry_hensachi.py --merge-only --clean --baba-place 東京:芝=良,ダ=稍重 --baba-place 京都:芝=重,ダ=不   # 場所別の想定馬場
docker run --rm -v "$(pwd)":/app csv_processor_shisu python build_db.py --fresh
docker run --rm -p 127.0.0.1:8000:8000 -v "$(pwd)":/app csv_processor_shisu python app.py
docker run --rm -v "$(pwd)":/app csv_processor_shisu python -m pytest
docker run --rm -v "$(pwd)":/app csv_processor_shisu python ingest.py --sources omega,kichiuma,kayochin
```

## 要点

- 外部指数の結び付け（`shisu/ext_indices.py`）: 形式A（18桁ID,値: Ω・かよちん・keibaAI・吉馬6・安井8）/ B（旧10桁ID,値,順位: StridePlus 12。ファイル名の接頭辞）/ C（12桁レースID と (値,順位) の組: Gold）/ D（旧8桁レースID と値: BC・ZI）。廃止: カツラキ・HPRTV5C・成績ST指数・一隊・33rap・上がり1F/2F
- 順位帯（指数順位・前走着順・前走人気・前走上がり3F順で共通）: s1 = 1 / 2~3 / 4~5 / 6~9 / 10~、s2 = 1~3 / 1~5 / 6~（重なりあり。両方のキーを作る）
- 22条件（`shisu/conditions.py`、マスタは `shisu/data/`）: 時期・輸送距離・間隔帯・叩き・R値帯・直線帯・初角帯・CFS帯・F係数帯・今走/前走クワドラント・左右/左右遷移・距離帯・坂・斤量帯・斤量増減・牝馬限定・距離増減・前走着順/人気/上り3F順/脚質/R印3
- family（`shisu/families.py`）: 部品は COURSE・重量種別・クラス名・枠番グループ・騎手・芝・ダ・場所・距離・芝(内・外)・22条件。初期セット49の型（A 15・B 9・C 10・D 15 → 83 family・129通り）。`selected_families.json` があれば置き換え（集計・DB・照合・画面）。初期セットのままだと成績表・DB は旧版の約8〜9倍
- オッズ帯: 通常 / 2〜10倍未満（odds10u。単勝 2.0倍以上 10.0倍未満。2026-11-14〜。1.9倍以下の馬は通常だけ。成績表に効くのは次の aggregate から。前の区切りで集計した DB では画面に注意書き）/ 10〜50倍（odds10_50）/ 50倍以上（odds50p）
- 推定値: Jeffreys 事前の事後分布の下側10%点（複勝率は頻度20%以下なら上側90%点）。DB の 勝率_val〜3着率_val は推定値、掲示板率_val は頻度。率はすべて 0–100
- 条件ヒット馬: 消し → 絶対軸 → 軸候補 → 相手 の順で最初に当てはまった区分（閾値は `shisu/classify.py`）。screen_families の基準B はこの判定のキー数（既定: 絶対軸＋軸候補 25 以上、または絶対軸が1つでも）。基準A は groups_ge10・coverage・wedge_spread・fuku_spread（既定20%ポイント）を満たす wedge_spread 上位100 か adj_wedge_spread 上位100。`--from-report` で採点し直さずに選抜だけやり直せる。候補は 骨格（コース不問〜COURSE）× 条件28種 × 因果トリオ（default 2,098通り・all 7,557通り。master 1本30万行で 1.4時間・5時間）
- WEDGE = WIN（決定力）+ EDGE（オッズから見た期待着順を上回った割合）。adjusted_WEDGE は年10件以上の年すべて（最大10年）を新しい年ほど重い指数減衰（0.65）で加重
- 外部指数の取得は `shisu/ingest/` と `shisu/yasui_extractor.py`（安井 8指数。指数ごとのフォルダ。ベースCSV未指定でも ingest_in/base/・entries_in/ から該当日を探す。出馬表用の entries_in/yasui_*.csv は廃止）
- 出馬表の外部指数: 出馬表に値のある指数は出馬表の値（ファイル・レースごとに判定）、無い・0 だけのレースは ext_indices から過去側と同じ関数（`ext_indices.attach_filled`）で付ける → 同じ馬なら master と順位・偏差値が一致
- レース単位（16桁）の レースID(新) は replace が馬番を付けて18桁にする（旧版の band 系の件数膨張の再発防止。tests/test_band_regression.py）
- family・集計条件だけ変えたときは aggregate → build_db だけでよい（master はそのまま）
- 馬体重発表後のマイニング確定値: entries_in の出馬表を上書きして calc_entry_hensachi.py --mining-only → build_db.py --entries-only --mining-only（タイムM・対戦M の列と xjoin のその2指数の行だけの差分更新。ext_indices は読み直さない。`--indicators 指数,…` で指数を指定。乗り替わり・馬の増減などマイニング以外の照合に関わる値も変わっていたら、自動で全部の計算・全部の照合に切り替わる）
- 区分の追加（2026-11-12）: 高回収率の軸候補（odds10u・odds10_50 だけ: 件数≧30 かつ [複勝35・掲示板50・回収200 / 複勝50・回収150]）、希少条件（結合データの部品に G1・重賞・準OP・OP・芝長・ダ長）は最低件数を緩和（軸候補 6・相手 15・消し 12・高回収率 15。絶対軸の緩和 10 → 6 は 2026-11-23 に廃止）。1行版・ベクトル版・SQL 版とも結合データを見る
- 画面（2026-11-12）: 条件ヒット馬は オッズ帯別と同じ区分・件数差3以内の「通常」の行を省く・並びは 2〜10倍未満 → 10〜50倍 → 50倍以上 → 通常・10〜50倍/50倍以上の軸は赤字の行・表は独立スクロールで見出し固定・指数クロス好走馬（軸が複数の指数）。出馬表に指数クロス（順位3位以内・偏差値61以上が複数の指数）。WEDGE 一覧は指数・パターンの絞り込みを折りたたみ
- 人気馬の見分け（2026-11-13。条件ヒット馬の画面だけ・DB は変えない）: 過剰人気カット（既定 ON。`cut_low_10u=0` で切る）= odds10u の軸候補・相手候補で複勝回収値も単勝適正回収値も100未満の行を、冗長な通常を省いたあとに除いてから数える。消し(2〜10倍未満) の行数・指数数の列、同じ指数で軸と消しが出ているタグ `指数 abs / axis (消n)`、判定（2026-11-14 から: 消優勢 = 絶対軸なし・消し(2〜10倍未満) 3行以上・2指数以上・軸の行数より多い、要注意 = 軸あり・消し2行以上・軸の行数以上）
- 指数の上限ゲート（2026-11-16）: 結合データの末尾（指数の順位・順位帯・偏差値帯）が下位（6~9位・10位~・6位~・41~50・40以下・指数順位6以上）の条件は、絶対軸・軸候補・相手候補にしない（消し候補はそのまま）。1行版・ベクトル版・SQL 版・説明文が同じ規則。画面で判定するので DB を作り直さなくても効く
- 負の相関の消し（2026-11-16。条件ヒット馬の画面だけ）: StridePlus 先行・想定前半・ST指数 ⇔ 瞬発・想定後半・追走・持久・持続／吉馬_先行力 ⇔ 吉馬_末脚力／安井_スピード ⇔ 安井_スタミナ・パワー・根性。片方に絶対軸・軸候補がある馬の、もう片方の「2〜10倍未満だけの消し候補」を表・該当数・消優勢の判定から除き、行数を上に出す
- 条件特化ヒット（2026-11-17。条件ヒット馬の4区分の表の下）: 指数の上限ゲートで区分から外れたが、数の基準は絶対軸・軸候補を満たす行（`classify.low_tail_axis_category`）。同じ馬・パターン・スキーム・オッズ帯・地域・条件（末尾を除いた結合データ）は代表の1行（複勝率_val 最大 → 件数 最大）にまとめ、元区分・指数数・指数名を出す。4区分の判定は変えていない
- 過去SP・ST の8指数（2026-11-17。`shisu/past_perf_indices.py`）: `result_indices/` の結果指数（SP*.csv・speed*.zip／st_se*.csv・st_se*.zip。レースID(新)18桁, 値）と基本CSVから、各レース・各馬の「その日より前・600日以内」の直近3走/5走の平均・最高（過去SP_3走平均 など。0 = 欠損）。対象の走は 芝ダ・距離差400m・馬場状態3区分 の段階①〜⑤の緩和（2026-11-23〜: 古馬戦は3走以上そろう最初の段階・⑤は1〜2走でも計算／2歳・3歳限定戦は1走以上ある最初の段階。それまでは 古馬戦 = 1走でもあればその段階・限定戦 = 無条件で全走）。過去側（replace）の今走の馬場は基本CSVの確定した `馬場状態` だけで、フルリビルドのたびに全レースを計算し直す（週末の想定馬場・`ext_indices/past_sp_st/`・`past_perf_settings.json` は使わない。結果指数が無い・`--no-past-perf` のときも ext からは作らず、8指数の master を作らない）。replace が master と履歴 `master_csv/__horse_perf_history__.csv.gz` を作り、calc_entry_hensachi（`--baba-turf`／`--baba-dirt`）と /ingest（想定馬場状態のプルダウン・取得元 past）が同じ関数で出馬表側を計算する
- 外部レース印の前走条件（2026-11-17。`shisu/race_marks.py`）: `race_marks/` の TARGET 外部レース印CSV 5種（member*・time*・pace*・cushion*・moistureG*。`"開催名", RX+旧8桁, "カラーコード+値"`）を前走のレース（前走RID16 → RX）で引いて、`前走メンバーLv`・`前走タイムLv`・`前走クッション帯`・`前走含水率帯` にし、`前走R印3` の空欄をペース判定で補う。replace が `master_csv/__race_marks__.csv.gz` に書き、build_db（出馬表側）は race_marks/ → その表の順に読む
- 近5走の要約条件（2026-11-17。`past_perf_indices.recent_form`）: 馬ごとの過去走の履歴（基本CSVから。結果指数が無くても作る）の、600日以内の直近5走のうち「同じ芝ダ・距離差200以内」「同じ場所・同じ芝ダ」の走の最高着順 → `近5走同条件`・`近5走同場`（連対あり / 3着あり / 4着以下）。replace と build_db が同じ関数で付ける
- 指数を使わない family（条件のみ。2026-11-17。`tail="NONE"`）: キーは部品の値だけ。地域ごとの基準の master 1本（タイムM → 対戦M → 先頭）・全部の行で集計して `agg_csv/agg_master_{地域}_条件のみ.csv.gz` に書き、指数の名前は「条件のみ」。照合・逆引きも1回だけ。指数の上限ゲートは掛けない。`screen_families.py --tails RBAND,HBAND,NONE` で候補に入る
- SP・ST の3着内基準値と基準比の条件（2026-11-18。`shisu/baselines.py`）: 基準値マスタ `shisu/data/index_baseline_SP.csv`・`index_baseline_ST.csv`（芝ダ × クラス13区分 × 馬場区分 × 場所区分 × 距離帯。3着馬の指数の上位1/3カット平均・年度減衰 0.65・K=30 の縮約。L1 → L2 → L3 で引く）。replace が結果指数から作り直し（標本 2,000 件未満なら据え置き）、`master_csv/__index_baseline_*__.csv` に写す。条件は `前走SP基準比`・`前走ST基準比`・`過去SP今走基準比`・`過去ST今走基準比`・`過去SP3走順`・`過去ST3走順`（キーでは帯 `SP3走1~5位` など）。過去側は replace、出馬表側は build_db（`--baba-turf`／`--baba-dirt`）が同じ関数で付ける。その指数自身の順位を部品にした family は、その指数の master では作らない
- 想定馬場の4区分保存（2026-12-02）: `past_perf_settings.json`・`entries_out/past_perf_baba.json` は 良 / 稍 / 重 / 不（と auto・前の形の 稍・重）。過去SP・ST は計算の直前に3区分（`PP.choice3`）へ丸め、基準値（build_db）は4区分のまま ダ = 良稍（良・稍）/ 重不良（重・不）。calc に `--baba-dirt 重` と書けば、引数なしの build_db が 重不良 で引く。/ingest のプルダウンは 自動 / 良 / 稍重 / 重 / 不良
- 照合（xjoin）の一括照合（2026-12-02。`build_db.insert_hits`・`match_chunk`・`build_extract`）: 候補 (結合データ, family, 指数) を10万件ずつ一時テーブルに入れて成績表と1回の JOIN で引く（成績表が500万行以上なら、先に「当たる行だけの写し」を一時ファイルに作る。`SQLITE_TMPDIR`）。結果は前の1キーずつの SELECT と行の順まで同じ。(馬, 指数, family, キー, 集計表) で一意・区分の列 `hit_cat`・`low_tail_cat` と索引（2026-12-04 から `_cat`・`_wedge` の2本）。行は1行も削らない。実データでの時間は未確認（CLAUDE.md §9 の83）
- WEDGE 一覧のバレル率（2026-12-05。app.py だけ・DB の作り直しなし）: 「馬 × 指数」の adj 平均の右に `バレル率 (≧0.80)` = その馬の該当キー（表に出す指数の行）のうち adjusted_WEDGE が閾値以上の行の割合（分母は adj 平均と同じ行。% 小数1桁と `n/m件`。色は 20%・10%・5% 以上が緑・1%未満が灰色）。閾値は `barrel_th`（0.60〜1.00 の7段・既定 0.80・一覧以外は 0.80）とプルダウン。SQL の経路は馬ごとの集計に1列 `SUM(CASE WHEN … >= ?)` を足すだけ（問い合わせの数・索引の使い方は前の集計と同じ: 集計用の索引だけを読む。パターンで絞ったときだけ、前から行の本体も読む）
- 画面の SQL 化（2026-12-02）: /entries/hits は区分のある行だけを読む（`collect_hits(cats_only=True)`。結果は全行を読んだときと同じ）。/entries/wedge は「馬 × 指数」を GROUP BY、表を ORDER BY … LIMIT、CSV を逐次に返す。区分の列の無い前の形の照合結果・その場照合は今までの経路
- 照合（xjoin）の低ディスク化（2026-12-04。`build_db.build_xjoin`・`XjoinTempDB`）: 実データ（136GB・照合結果 4,532万行）で最後の索引の作成が disk I/O error で止まった件の対策。①前の照合結果・作りかけ `{表}__build`・記録を先に消して commit → `wal_checkpoint(TRUNCATE)`（ページを使い直す・二重に持たない）②当たる行の写しは別の一時 SQLite ファイル（`SQLITE_TMPDIR`→`TMPDIR`→`/var/tmp`→`/tmp`）に ATTACH して作り、照合のあと索引の前に DETACH して消す（例外でも）③`{表}__build` に50頭ごと・200万行ごと・索引1本ごとに commit → 切り詰め、最後に BEGIN → RENAME → 記録 → commit（名前の付け替えと記録は1つのトランザクション）④レースIDだけの索引 `idx_{表}_race` を廃止（一部の作り直しでも消す）。`--prune` は照合の前に古い表を消す。途中で止まると照合結果は無い（画面はその場照合）。次の実行が作りかけと一時ファイル（死んだプロセスの番号のもの）を消して作り直す。一部の作り直しは1つのトランザクションのまま
- 馬場バイアス調査 /bias（2026-12-02。`shisu/bias.py`・`shisu/bias_web.py`）: 基本CSV・race_marks/（5種＋気象3種 avg_wind_speed・temperature・precipitation）・ext_indices（StridePlus・安井）・騎手マトリクスから1頭1行の表（`master_csv/__bias_cache__.csv.gz`）を作り、似た開催日を探して O/E（脚質・枠・指数上位・騎手・血統・掛け合わせ）を出す。Markdown のコピーと /bias.md。DB は使わない
- /bias の好走の定義と普段の好走率（2026-12-03。`shisu/bias.py`）: 表に 着順 `fin`・人気 `pop`（キャッシュ VERSION 2（2026-12-04 に 3）→ 前の表は自動で作り直し）。好走の定義 `hit`（URL・再集計・Markdown に引き継ぐ）= `bias`（既定。人気の分かる馬だけ。1人気2着内・2人気3着内・3人気以下は5着内かつ着順≦人気。3人気以下で4角10番手以下から3〜5着の馬は、同じレースで4角10番手以下から5着内がその1頭だけなら除外 `EXTREME_REAR_C4`。2026-12-04 から、頭数別の1/3の「後」と差しバイアス成立で決める）／`top3`（従来）。期待値は「過去全期間の普段の好走率」（O = Σw·好走・E = Σw·b・最低母数は Σb）。軸ごとのセル（芝ダ・頭数帯 〜10/11〜14/15〜・場所）、100頭（`BASELINE_MIN_N`）未満は広いセルへ、掛け合わせは組の実績か独立近似 min(1, p_all·Π(p_k/p_all))。`Prepared` が両定義ぶんを1回だけ計算（40万頭で約1.6秒・検索と集計 0.5秒）。表の列は 対象頭数 / 好走数（3着以内なら 3着内）/ 期待値 / 普段の率 / 今回率 / O/E / 判定。「数値の見方・使い方の目安」の折りたたみ。気象3種の地方競馬の行（RX01〜10 以外）は WARN に数えない
- /bias のダートの距離帯（2026-12-05 の3件目。`shisu/bias.py`）: `BAND_EDGES` の ダ を (1300, 1600, 2000) → (1400, 1600, 2000)。ダート = 短距離 〜1400m／マイル 1401〜1600m／中距離 1601〜2000m／長距離 2001m〜（芝 〜1400／〜1800／〜2400／2401〜 はそのまま）。3着内基準値の `shisu.baselines.dist_band`（ダ短距離 〜1300m）とは意図して違う区切りで、baselines・基準値マスタ・DB・成績表は変えていない。距離帯 `band` の列がキャッシュに入っているので VERSION 3 → 4（前の表は次に /bias を開いたとき自動で作り直し）
- /bias の主要5指数の相対O/E と対立軸バランス（2026-12-05 の2件目。`shisu/bias.py`・`shisu/bias_web.py`。この時点ではキャッシュ VERSION 3 のまま（3件目で 4）・DB の作り直しなし）: StridePlus・安井式の主要5指数（1〜3位の馬）をグループごとに相対化。全体倍率 `group_oe` = 最低母数を満たす主要指数の O/E の単純平均（`IND_GROUP_MIN` 3個以上のとき）、`rel_oe = oe / group_oe`、重みつき z = (Σw·好走 − Σw·p) / √(Σw²·p(1−p))（p = clip(普段の率 × 全体倍率, 0, 1)）。有利 = rel_oe ≥ 1.15 かつ z ≥ `IND_Z_MIN`（1.2）・不利 = rel_oe ≤ 0.85 かつ z ≤ −1.2・ほかは平常。有効な指数が2個以下・全体倍率 0・参考指数は素の O/E。対立軸（`STRIDE_PAIRS` 先行/瞬発・持久/瞬発・先行/追走、`YASUI_PAIRS` スピード/スタミナ・スタミナ/根性・スピード/パワー）は、両方の順位がある馬を A優位（A が1〜3位 かつ A の順位 < B の順位）と B優位に分け（同順位はどちらにも入れない。`pair_masks`）、各側の普段の率 `pair:{A}>{B}`（(芝ダ, 頭数帯) → 芝ダ → 芝ダの全馬）で O/E を出して、比 ≥ 1.15「A寄り」・≤ 1/1.15「B寄り」・拮抗・母数不足（`pair_verdict`）。`result["stride_meta"]`・`["yasui_meta"]` = {group_oe, n_valid, relative, comment, pairs}、行に `rel_oe`・`z`。画面と Markdown に全体倍率の行・`相対O/E` の列（z を併記）・「対立軸バランス（重複なし：1〜3位かつ相手より上位）」の表・ガイド
- /bias の前中後・逃げ残り・差しバイアス（2026-12-04。`shisu/bias.py`）: 4角の 前・中・後 を頭数別の1/3に統一（18頭 k6・15〜17頭 k5・11〜14頭 k4・6〜10頭 k3。前 = 1〜k・後 = 後ろから k 頭・5頭以下は対象外。`POS_K`・`pos3_codes`）。掛け合わせの脚質も前/中/後（pos2 廃止）・7割ルールの「前」も同じ。バイアス好走の後方の除外は、固定の10番手以下・単独（`EXTREME_REAR_C4`）をやめ、4角「後」・3人気以下・3〜5着の馬をそのレースが差しバイアス成立（「後」から5着内2頭以上 かつ 2着内1頭以上。`sashi_flags`）のときだけ残す。「差しバイアス発生レース：成立 N R / 対象 M R（%）」。逃げ残りチェック（`nige_check`）: 表に 脚質 `style`・ペース `pace`（レース印３ を S系/M/H系。空は race_marks の pace*.csv。キャッシュ VERSION 3）、逃げ と 先行（逃げ除く前）の O/E を全体・クラス層別・ペース別に（普段の率はそれぞれのセルでフォールバック）、逃げ 有利 かつ 先行 平常以下で「逃げ残り馬場傾向（逃げだけ残る）」・先行 不利で強シグナル。画面の「1. 脚質・枠」と Markdown
- 場所別の想定馬場（2026-11-30）: 出馬表側の想定の馬場状態は、全体（芝・ダ）＋ JRA 10場ごとの上書き（`baba_by_place`）。優先は 場所別 → 全体 → 出馬表の 馬場状態 の列。`--baba-place 東京:芝=良,ダ=稍重`（calc_entry_hensachi・build_db・ingest.py。何回でも）か /ingest の「場所別の上書き」（今週の開催場が上・ほかは折りたたみ）。`past_perf_settings.json`・`entries_out/past_perf_baba.json` に `by_place`（前の形も読める）。calc が使った想定を build_db が引き継いで今走の3着内基準値を引く。replace は全体も場所別も使わない（確定の馬場状態だけ）
- raw_csv/ の自動統合（2026-11-30。`raw_merge.auto_merge`）: 先週分の基本CSV（TARGET ★6タブ・名前に「タイム」「対戦」）を raw_csv/ に置くだけ。calc_entry_hensachi と /ingest の過去SP・ST が履歴を読む直前に csv_files/全場_*.csv へ統合する（無ければ何もしない・統合できないファイルは WARN で残して続ける・残ったファイルは変化があるまで読み直さない）。master・成績表は作り直さない（過去側は次のフルリビルドから）。止めるなら calc の `--no-raw-merge`
- 逆引き `/entries/drill`（2026-11-16）: 条件（地域・指数・family・スキーム・オッズ帯・結合データ）に当たった過去の馬を master_csv から集計と同じ規則で取り出す。TARGET 貼付用のレースID（18桁・16桁。全件／好走／凡走）・コア分布サマリー・明細・CSV
- 危険条件メモ（2026-11-16）: 逆引きページで書く → `condition_notes.json`（DB の外。`NOTES_PATH`）→ 条件ヒット馬・WEDGE 一覧の「危険条件メモ / 調査」の列に赤の太字。地域ごと・全地域共通
- 絶対軸・消し候補の見直し（2026-11-23。`shisu/classify.py`）: 絶対軸 = ①（件数≧10・連対率_val≧80）または ②（件数≧20・勝率_val≧40・複勝率_val≧80）で、どちらも 複勝回収値≧100 か 単勝適正回収値≧100。希少条件でも絶対軸の件数は下げない（`RARE_ABS_CNT` 廃止）。odds10u 専用の消しは「件数≧20（希少 12）・複勝率_val<20 かつ（掲示板率_val<35 または WEDGE<0.350）」（WEDGE 欠損は満たさない）。判定の入力に `wv`（勝率_val）・`wedge`（WEDGE）を追加（`classify.record` が行から rec を作る）。1行版・ベクトル版・SQL 版・条件特化ヒット・`keshi_rule`・説明文が同じ規則。`rule_settings()` が変わるので、コンパクト化した成績表は次の `aggregate --resume` で全部作り直し
- 軸候補の最低件数（2026-11-14）: 10件 → 20件（`AX_CNT`。消し候補と同じ）。絶対軸 10・希少条件（軸候補 6）・高回収率 30・相手 30 はそのまま。画面を開くたびに判定するので、DB を作り直さなくても効く
- 照合（xjoin）のメモリ（2026-11-14。build_db は 2026-12-02 に一括照合へ置き換え。画面のその場照合はこのまま）: build_db はヒット行を1行ずつ受けて 5,000行ごとに INSERT し、照合のキャッシュは照合1回ごとに上限（2万件・5万行）を見る。family・指数の数に依らずメモリは一定（合成のストレス DB で最大 RSS 1,555MB → 126MB・時間 92秒 → 71秒・結果は行の順まで同じ）。トランザクションは1つのまま（途中で止まれば前の照合結果に戻る。2026-12-04 から全部の照合は分けて確定し、止まると照合結果は無い。一部の作り直しは1つのトランザクションのまま）
- /ingest の取得元は同時に実行（取得元ごとのスレッド。サイトごとの間隔はそのまま。CLI は --sequential で順に）。StridePlus の *_border* は読まない
- 成績表のコンパクト化（aggregate の既定）: 4区分（絶対軸・軸候補・相手候補・消し候補）・WEDGE か adjusted_WEDGE ≧0.70・layer A・件数≧30 のどれかの行だけを書く（区分と高 WEDGE は1行も落とさない）。全部の行は `--no-compact`
- aggregate の --workers は master を1本ずつ渡し、workers × 2 本ごとに子プロセスを作り直す。--resume は書き終わりの印（.done: 設定のハッシュ・master の大きさと更新時刻・ファイルの大きさ）が今と合う master だけを飛ばす（違えば作り直す）。コンパクト化の下限を外すのは none
- 画面の「集計表ごと」は常に unified_all のテーブル名が同じ行（前の版の DB に foragg_* テーブルが残っていても使わない。表示は前の版と同じ）
- replace の --workers は子プロセスを4件ほどで作り直す（workers × 4 件のまとまりごとに新しいプール。OOM・BrokenProcessPool 対策。止められたファイルは [ERROR] にして残りを続ける）
