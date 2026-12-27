# workflow

Obsidian 読み込み → 不足分の調査 → 生成 → 検証 → 批評 → Obsidian 書き込みを回す、ドメイン非依存の LangGraph テンプレート。ドメインは技術記事ブリーフ（既定のサンプル）と canpitch のリール台本。

```
START → obsidian_load_node ─ 不足あり → research_node → generate_node → validate_schema_node → critic_review_node → obsidian_write_node → END
              （generate で brief 不足など → obsidian_write_node へ直行することあり）
              │                                             ↑                                                             ↑
              ├──── 根拠が揃っている（調査なし） ───────────┘                                                             │
              └──── vault が使えない ─────────────────────────────────────────────────────────────────────────────────────┘
```

| 判定元 | 理由 | 行き先 |
|---|---|---|
| `validate_schema_node` | 根拠の欠落・不正、事実を述べる文の推測表現 | `research_node` |
| `validate_schema_node` | それ以外のスキーマ違反 | `generate_node` |
| `critic_review_node` | `RETRY_RESEARCH` | `research_node` |
| `critic_review_node` | `RETRY_GENERATE` | `generate_node` |
| `critic_review_node` | `PASS`、`ESCALATE_HUMAN` | `obsidian_write_node` |
| どちらも | `max_retries` に到達 | `obsidian_write_node` |

| ファイル | 役割 |
|---|---|
| `state.py` | 状態の定義と `initial_state()` |
| `schemas.py` | `Evidence` / `Finding` / `ObsidianMetadata` / `DraftModel` / `DomainSpec` 、サンプルの `TECHNICAL_ARTICLE`、`DOMAINS` / `get_domain()` |
| `domains/canpitch_reel.py` | canpitch リール台本の `CANPITCH_REEL_SCRIPT` |
| `nodes.py` | 6 つのノード。ルーティングの判断と `retry_count` の加算 |
| `notes.py` | 結果をノート（frontmatter と本文）に組み立てる |
| `graph.py` | `build_graph()` |
| `defaults.py` | 既定の researcher / generator（Claude Code CLI） |
| `_critic.py` | critic スキルの読み込み |
| [`../integrations/obsidian/reader.py`](../integrations/obsidian/reader.py) | vault の読み込みと検索 |
| [`../integrations/obsidian/writer.py`](../integrations/obsidian/writer.py) | vault への書き込み |

critic の正本は [`.cursor/skills/critic_reviewer/`](../.cursor/skills/critic_reviewer/SKILL.md)。

## Obsidian vault

`build_graph(vault="path/to/vault")` で vault を渡す。vault のディレクトリは先に作っておく。渡さなければ、読み込みも保存もしない。

```
vault/
├── AGENTS.md     読むだけ
├── playbooks/    読むだけ
├── wiki/         PASS したノートと index.md
└── mistakes/     失敗の記録
```

中のフォルダーは、なければ空として扱い、書き込むときに作る。

### 読み込み

1. **再利用**: `topic`（既定はタスク文）と同じトピックまたは別名の `wiki/` ノートを探し、調査項目ごとに根拠があるかを確かめる。
2. **ヒット**: 全項目に根拠があれば、調査せずに生成へ進む。`research_skipped=True` になる。
3. **不足**: 根拠のない項目だけを `research_gaps` に入れ、researcher に渡す。
4. **背景**: 次の優先順で `vault_context` に入れ、generator と critic に渡す。背景は根拠として使えない。
   同じトピックの wiki → `AGENTS.md` → `playbooks/` → 関連する `mistakes/` → 関連するほかの wiki

- 背景は合計 `context_chars` 文字（既定 12,000）まで。1 つのノートが使えるのはその 3 分の 1 まで。はみ出した分は切り詰める。再利用する根拠にも、別枠で同じ上限がかかる。根拠は途中で切らず、調査項目に答えるものを優先して件ごと残す。
- 調査項目は `research_questions`。省略すると `requirements`、それもなければタスク文になる。「500字以内」のような書き方の指定は調べても根拠が出ないので、混ざるときは `research_questions` を別に渡す。渡さないと毎回調査が走る。
- トピックと項目の照合は完全一致（大文字小文字、全角半角、空白、末尾の句読点は無視）。似ているだけの根拠は使い回さない。言い回しの違うタスクでノートを共有するには、同じ `topic` を指定する。
- `RETRY_RESEARCH` では wiki を引き直さず、指摘された項目を直接調査する。
- 根拠に有効期限はない。古くなった項目はノートから消すと、次回に再調査される。
- 空のノートと読めないノートは飛ばす。frontmatter が壊れたノートは全文をただのテキストとして読む。vault の外を指すシンボリックリンクは読まない。

### 書き込み

vault に書くのは `obsidian_write_node` だけで、実行の最後に 1 回だけ通る。それまで、調査で得た根拠は状態の中にだけある。

| 結果 | `wiki/` | `mistakes/` |
|---|---|---|
| 一度で PASS、または `RETRY_GENERATE` のあとに PASS | 書く | 書かない |
| `RETRY_RESEARCH` のあとに PASS | 書く | 書く（`resolved: true`） |
| `ESCALATE_HUMAN`、`max_retries` に到達 | 書かない | 書く（`resolved: false`） |
| vault が使えない | 書かない | 書かない |

- `wiki/` に書く条件は、`validate_schema_node` の合格と critic の `PASS` の両方。ノードと `VaultWriter.write_note()` がそれぞれ確かめる。
- `wiki/` のノートには `critic_verdict: PASS`、`reviewed_at`（保存時の UTC 時刻）、`source_run_id`（状態の `run_id`）が必ず入る。`write_note()` が自分で付け、渡された同名の値は上書きする。`run_id` は `initial_state(run_id=...)` で指定でき、省略すると UUID になる。自動生成の `index.md` には付けない。
- 失敗の記録は 1 回の実行につき 1 ファイル。途中の `RETRY_RESEARCH` もまとめ、理由、足りなかった項目、集めた根拠を残す。検証が根拠不足で差し戻した場合も `RETRY_RESEARCH` に数える。
- 既存のノートは上書きしない。同じ名前があれば `-2`、`-3` を付ける。作成日、`reviewed_at`、`source_run_id` 以外が同じノートがすでにあれば、新しく作らず、最初の値を残す。`critic_verdict` などの来歴がない古いノートは別のノートとして扱う。そのため、同じトピックでも PASS した内容が変わればノートは増えていく。根拠は次回の読み込み時に重複を除いてまとめる。
- 例外は `wiki/index.md`。`<!-- llm-wiki:start -->` と `<!-- llm-wiki:end -->` の間だけを作り直す。外側に書いた文は残る。
- ファイル名はタイトルから作る。`/ \ : * ? " < > |` や `..` を含むタイトルは検証で落ち、writer でも取り除く。`wiki/` が vault の外へのリンクなら書かない。
- 書きかけのファイルは残らない。一時ファイルに書き終えてから名前を付ける。ハードリンクのないファイルシステムでは直接作成するため、途中で電源が落ちると書きかけが残りうる。

### vault が使えないとき

パスがない、ディレクトリではない、権限がない（読み取り専用を含む）場合は、LLM を呼ぶ前に止まる。例外にはならず、`outcome="ESCALATE_HUMAN"`、`needs_human_review=True`、`vault_error` に理由が入る。PASS のあとで保存に失敗したときも `ESCALATE_HUMAN` になる。ドラフトは状態に残る。

### ノートの例

```markdown
---
title: LangGraph の再試行を必ず止める
topic: LangGraph の再試行上限
tags: [langgraph, llm-wiki, technical-article-brief]
created: '2026-12-26'
sources: ['https://example.com/langgraph']
wikilinks: ['[[再試行ポリシー]]']
evidence:
- claim: 上限を超えると GraphRecursionError になる
  source: https://example.com/langgraph
  excerpt_or_fact: Raises GraphRecursionError once the recursion limit is reached.
  verified_at: '2026-12-01'
  gap: 上限に達するとどうなるか
critic_verdict: PASS
reviewed_at: '2026-12-26T19:44:00Z'
source_run_id: 3f0c8a52-6a1e-4c1b-9d57-0b8f2f3f7c11
---
```

再利用されるのは frontmatter の `evidence`。手書きのノートも、`topic` か `aliases` と `evidence` があれば使われる。

## 検証

`validate_schema_node` は LLM を使わず、コードだけで次を確かめる。

- 必須項目、文字数、禁止語
- `ObsidianMetadata`: `title`、`tags`、`created`、`wikilinks`
- 組み立てたノートの frontmatter が YAML として書いたとおりに読み戻せるか
- 次の根拠のルール

## 根拠のルール

必ず根拠を取る。推測はしない。

- `Evidence` は `claim`、`source`、`excerpt_or_fact`、`verified_at` がすべて必須で、空欄は不可。`source` は http(s) の URL か、vault のルートから見た `.md` への相対パス（`wiki/note.md` など）。vault パスは実在を確かめる。同じトピックのノート、`index.md`、`mistakes/` は根拠に使えない。
- どのドラフトも `evidence` と `claims` を持つ。`claims[].evidence_refs` は `evidence` の位置（0 始まり）を指す。
- 技術記事ブリーフの `references` には、`evidence` の `source` をそのまま書く。http(s) の URL でも vault パスでもよい。vault パスの代わりの URL は作らない。各項目が `evidence` の `source` にあるかは critic が確かめる。
- 根拠が足りない違反（根拠や `claims` の欠落、紐付けの欠落や誤り、根拠の空欄、場所を特定できない `source`、推測の表現）は調査し直す。余分な項目、型違い、空の claim の文、日付の書き方などの形の誤りは、生成し直す。両方あるときは調査し直す。ただし例外がある。余分な項目や型違いなどの欄ごとの誤りがあるドラフトでは、存在しない根拠を指す紐付けと推測の表現を調べないので、これらが重なると生成し直しになる。根拠が調査や wiki で集めたものかは、ほかの違反がないドラフトだけで確かめる（集めていない根拠と `closing_line` の独り言が重なると、生成し直しになる）。canpitch の自分の言葉の欄の推測は、調査ではなく生成し直しになる（[canpitch のリール台本](#canpitch-のリール台本)）。
- ドラフトに載せられるのは、調査か wiki で集めた根拠だけ。出典を創作すると検証で落ちる。
- 「おそらく」「たぶん」「と思われる」、probably、maybe、I guess などは検証で落ちる。引用（`excerpt_or_fact`）の中は対象外。一覧は `critic.py` の `DEFAULT_SPECULATIVE_WORDS`。ドラフトで調べる語をドメインごとに変えるには、`DraftModel` の `speculative_words` を上書きする。空にしても、調査で集める根拠の `claim` は既定の一覧で調べる。canpitch は空にしたうえで、欄を選んで独自に調べる。
- critic の判定のあとにも、根拠と紐付け、`speculative_words` に入っている語をコードで調べ、違反があれば PASS と `RETRY_GENERATE` を `RETRY_RESEARCH` に変える。canpitch は `speculative_words` が空なので、ここでは推測の語を調べず、台詞の推測は critic に任せる。

コードで確かめられるのは、根拠の形式と紐付けまで。URL の先を開いて抜粋と照合することはしない。抜粋が主張を支えているか、`claims` に漏れがないかは critic が判断する。

## 停止条件

- 差し戻しのたびに `retry_count` が 1 増える。根拠の欠落、スキーマ違反、`RETRY_GENERATE`、`RETRY_RESEARCH` で上限を共有する。
- `max_retries` は初回のあとに許す差し戻しの回数。既定の 3 なら、生成は最大 4 回。
- 上限に達したあとの差し戻しと `ESCALATE_HUMAN` は、`needs_human_review=True` と `human_review_reason` を残し、`obsidian_write_node` を通って END へ進む。
- `outcome` は `PASS`、`ESCALATE_HUMAN`、`MAX_RETRIES` のどれか。
- critic の出力が壊れた JSON、`"MAYBE"` のような未定義の判定、CLI の失敗だったときは、もう一度だけ聞き直す。この聞き直しは `retry_count` に数えない。それでも駄目なら `ESCALATE_HUMAN`。PASS にはならない。
- researcher と generator の CLI が失敗したときは例外になり、`mistakes/` にも残らない。途中から再開したい場合は `build_graph(checkpointer=...)` を使う。
- `history` に、通ったノード、次の行き先、理由が順に残る。wiki のヒットと不足、却下した根拠もここに出る。

## テスト

```bash
uv venv .venv
uv pip install --python .venv/bin/python --group dev
.venv/bin/pytest -v
```

ネットワーク、API キー、`claude` は不要。vault は pytest の `tmp_path` に作る。

本物の critic を呼ぶテストは既定では動かない。動かすときは次のとおり。Claude Code のログインが必要で、サブスクリプションの利用枠を消費する。

```bash
.venv/bin/pytest -v -m integration
```

判定、理由、モデル、所要時間は `/workspace/langgraph-critic/integration-test-log.json` に残る。場所は環境変数 `CRITIC_INTEGRATION_LOG` で変えられる。

| ファイル | 内容 | 必須ケース |
|---|---|---|
| `tests/test_graph_routing.py` | ルーティング、再試行の上限、コマンドライン | 1〜5 |
| `tests/test_obsidian_integration.py` | vault の読み書き | 6〜11 |
| `tests/test_critic_schema.py` | critic、スキーマ、根拠 | 12〜13 |
| `tests/test_canpitch_reel_domain.py` | canpitch リール台本のドメイン、`--domain` | なし |
| `tests/test_critic_integration.py` | 本物の critic の判定（`integration`） | なし |

必須ケースのテスト名は `test_case_01_...` から `test_case_13_...`。1 件だけ動かすには `.venv/bin/pytest -v -k case_04`。共通のデータと偽のエージェントは `tests/conftest.py` にある。

## 実行

Claude Code にログイン済みの環境で、リポジトリ直下から実行する。サブスクリプションの利用枠を消費する。

```bash
mkdir -p vault
.venv/bin/python -m workflow "LangGraph の再試行上限を解説する" -r "失敗例を1つ以上含める" \
  -q "再試行上限に達したときの挙動" -q "上限がない場合の失敗例" \
  --topic "LangGraph の再試行上限" --vault vault
```

`-q` は調査項目、`--topic` は使い回すトピック。`--vault` の既定は環境変数 `LLM_WIKI_VAULT`、なければ `./vault`（git の対象外）。全項目の根拠が集まっていれば、同じコマンドの次回の実行では最初の調査が省かれる。

終了コードは、PASS が 0、人の確認が必要なら 1、実行エラーが 2。保存先は出力の `saved_note` と `failure_log` に出る。

### canpitch のリール台本

`--domain` でドメインを選ぶ。省略すると `technical_article`。

```bash
.venv/bin/python -m workflow "英語会議で急に振られて固まる人向けのリール台本" --domain canpitch_reel \
  --brief workflow/templates/canpitch_reel_brief.example.yaml \
  -q "英語会議で急に振られて困った当事者の一次発言" -q "考える時間を作るビジネス英語の言い回し" \
  --topic "canpitch 急に振られる" --vault vault
```

**お題ファイル（structured pre-production brief）** は `canpitch_reel` で必須。`--brief` で YAML / JSON、または YAML frontmatter 付き markdown を渡す。スキーマは `CanpitchReelPreProductionBrief`（`phase`, `angle`, `hypothesis`, `target_metric`, `guardrails`, `format_constraint`, `primary_source_evidence`, 任意の `pre_publish_thresholds`）。`angle` / `hypothesis` / `format_constraint` / `primary_source_evidence` は空白除去後 10 文字以上。`primary_source_evidence` は一次ソース（SNS 原文、実際の会議場面、観測指標など）を書く。`target_metric` は `sends_per_reach`, `avg_watch_time`, `likes_per_reach`, `skip_rate_3s`, `saves` のいずれか。テンプレ例は `workflow/templates/canpitch_reel_brief.example.yaml`。

フロー: CLI が brief を検証して `state.pre_production_brief` に載せる → `generate_node` 直前にも検証（欠落・不正なら人の確認へ）→ generator と critic の JSON に同じ object を渡す → critic のドメイン基準で angle / hypothesis / metric / guardrails / format を判定。`pre_publish_thresholds` はマーケ分析部長用の予約欄で、generator と critic は値を作らない。

- コードで落とす表現は、「AI面接練習アプリ」「日本語なら言えるんだけどな」、`closing_line` の「〜しておく」「〜しておこう」とアプリ名、会議の練習がもう使えるという書き方。どれも生成し直しになる。根拠の不足は調査し直しになる。
- 推測表現は、`target_pain`、`claims`、`evidence` の `claim` では日本語と英語の推測語を調べ、`title`、`business_english_payoff`、`closing_line`、`caption_and_app_note` では日本語の推測語だけを調べる（フックを引用した部分は除く。空白、句読点、全角半角の違いは引用とみなす）。前の 3 つの推測は調査し直し、後の 4 つの欄だけの推測は生成し直しになる。`hook_line` は根拠の抜粋（`excerpt_or_fact`）からの切り出しであることを確かめる。台詞と画面の文字の推測はコードでは止めないので、原文どおりのフックにある「たぶん」や、セリフの "I think" は通る。
- 既定の researcher は Web だけを調べ、vault のファイルは開かない。集めてある一次発言を根拠に使うには、同じ `topic` の `wiki/` ノートの frontmatter に `evidence` として書く。`source` は投稿の URL か、vault にある `wiki/voc-bank.md` のようなパス。
- vault 読み込み時、`canpitch_reel` では `canpitch-reel-script` タグ付き wiki の直近 3 本を `recent_reel_script_rank`（1=最新）付きで `vault_context` に載せ、critic が直近台本との同型量産を判定できるようにする（`mistakes/` の優先と `max_chars` 予算は従来どおり。critic rubric はそのランク付きノートでのみ反復チェックを許可）。
- critic のドメイン基準（`critic_criteria`）では、構造化された `pre_production_brief`（`primary_source_evidence` 含む）に対して一次ソースの根拠・直近台本との反復回避・整合・シェアされやすさ（sends per reach の観点）・冒頭 3 秒と軽量フォーマットを見る。市場分析や ±10pt 級の勝敗閾値は上流のマーケ分析部長の役割で、reviewer では仮説の上書きや数値予測はしない。

### canpitch リール制作（4 ゲート LangGraph）

台本 PASS 後の制作は `workflow/production/` の別グラフ。正本仕様は `workflow/specs/05-reel-production-specs.md`。ゲートは (1) 制作仕様＋カット別 I2V マニフェスト、(2) キーフレーム／1 カット試作の `interrupt()` 承認、(3) 課金生成（SHA-256 冪等キャッシュ・予算上限）、(4) 書き出し後の機械 QA と最終公開 GO `interrupt()`。

```bash
# 台本パイプラインのあと続けて制作（チェックポイントは script と production で thread_id を分ける）
python -m workflow "…" --domain canpitch_reel --brief workflow/templates/canpitch_reel_brief.example.yaml \
  --vault vault --production --checkpoint-db checkpoints.sqlite --thread-id reel-w53-01

# 承認済み台本 JSON だけから制作
python -m workflow.production --draft-json draft.json --brief workflow/templates/canpitch_reel_brief.example.yaml \
  --vault vault \
  --artifact-dir artifacts/w53-01 --checkpoint-db checkpoints.sqlite --thread-id w53-prod --resume true
```

`--checkpoint-db` は Gate 2/4 の `interrupt()` 再開に必須。`--resume` / `--production-resume` は `Command(resume=…)` 用（`true` または `{"approved":true}`; `{"approved":false}` は却下）。`--vault` を付けると script パイプラインと同じ `mistakes/` に制作失敗を書き、Gate 2/4 承認時は `winners/` に再現パラメータを書き、完了時は `state/production-tags/` に tags サイドカーを保存する。次回実行時は `mistakes/`・`winners/` と（あれば）`state/production-memory-index.md` を読み戻す。公開後は `python -m workflow.production --join-metrics metrics.json --vault …` で tags と実測を結合し、`--consolidate --vault …` でオフライン蒸留（`playbooks/` と `05-reel-production-specs.md` は自動更新しない）。課金 API は executor 注入で差し替え可能。既定の画像／I2V は **fal.ai**（`workflow/production/providers/`: Nano Banana + Kling 4.0 Flash、`FAL_KEY`、Queue `queue.fal.run`）。**Gate 3** では uncached I2V のみを対象に、`max_run_budget_usd`（既定 **$5.00**／reel）を超える見積もりなら **paid POST 前**に `FalBudgetExceededError` で停止する。見積もりは **`FAL_KEY` ありなら live** `POST https://api.fal.ai/v1/models/pricing/estimate?expand=account_pricing`、未設定なら検証済みローカル単価（`gate3_require_live_pricing` で live 必須化可）。価格不能レスポンスは `$0` にせず `FalUnpriceableError` で fail-closed。**並列バッチ**は `FalQueueAdapter.submit_i2v_batch`（最大 16 カット、検証後に並列 submit、任意 `?fal_webhook=`）。**fal Assets** は `fal_assets.py` の canpitch 登録ハンドルと `$fal_ref` ビルダー（manifest の任意 `hero_asset_handle` / cut の `start_frame_asset_id`）。`pytest` は fake executor のみでオフライン。

#### 3 層制作アーキテクチャ（Script / retention_plan / edit_spec）

| 層 | モジュール | Gate | 内容 |
|---|---|---|---|
| **Script** | `manifest.CutI2VSpec` | Gate 1 | 台本由来の `timing_sec` / `spoken_line` / `on_screen_text` / `i2v_prompt` / `motion_notes` と任意 `audio_soundscape` |
| **retention_plan** | `editing_specs.RetentionPlan` | Gate 1（任意） | hook 0–3s の visual/text/audio 3 点、`body` の 2–4s 割り込み、`payoff` / `cta`（CTA ≤4.5s）。3s 超の無音ストレッチ禁止 |
| **edit_spec** | `editing_specs.EditSpec` | Gate 3–4 | カットごとの tempo / Remotion `TransitionSeries` / カメラモーション / テキストアニメ / `mute_source_i2v_audio` / 任意 Mirelo V2A |

`ProductionManifest` に `retention_plan` と `edit_spec` を **optional** で載せる（未指定時は従来どおり）。Remotion 用 JSON は `export_remotion_timeline_props(manifest)`（fps=30、トランジション overlap を差し引いた `durationInFrames`）。

**fal.ai 音・SFX（Gate 3）**: `elevenlabs/sound-effects/v3`（`submit_sfx`、$0.002/s、最大 30s、`loop` 可）と opt-in `mirelo-ai/sfx2.0/video-to-audio`（`submit_video_to_audio`、`preserve_speech=false`、`num_samples=1`）。音キューは `IdempotencyCache.audio_cue_key` で冪等キャッシュ。Gate 3 見積もりは I2V に加え `edit_spec.audio_cues` と `require_video_sync_sfx` カットを `max_run_budget_usd` 判定に含める。

**Gate 4 音 QA**: Kling 生音は全カット `mute_source_i2v_audio=true` 必須。`require_video_call_join_sfx` 時は 0.5s 付近の join SFX。`ffmpeg silencedetect`（≤-50 dB）で 1.0s 以上の無音を FAIL。sidecar の `integrated_lufs` があれば **-14 LUFS** 目標（±2）を検証。

## ドメインを差し替える

`DraftModel` を継承して `DomainSpec` を作り、`build_graph` に渡す。`title`、`tags`、`created`、`wikilinks`、`evidence`、`claims` は `DraftModel` から引き継ぐ。ノードとグラフは変更しない。`--domain` で選べるようにするには、`schemas.py` の `DOMAINS` に加える。

```python
from typing import ClassVar
from pydantic import Field
from workflow import DomainSpec, DraftModel, build_graph, initial_state

class ReleaseNote(DraftModel):
    forbidden_words: ClassVar[tuple[str, ...]] = ("TBD",)
    version: str = Field(pattern=r"^\d+\.\d+\.\d+$")
    changes: list[str] = Field(min_length=1)

RELEASE_NOTE = DomainSpec(
    name="release note",
    draft_model=ReleaseNote,
    research_guidelines="List the merged changes.",
    generation_guidelines="Describe the effect on users.",
    critic_criteria=("Breaking changes come first.",),
)

result = build_graph(domain=RELEASE_NOTE).invoke(initial_state("2.0.0 のリリースノート"))
```

調査と生成の実装も差し替えられる。`researcher(state, domain) -> ResearchResult` と `generator(state, domain) -> dict` を `build_graph` に渡す。researcher は `state["research_gaps"]` の項目だけを調べ、各根拠の `gap` に項目名をそのまま入れる。

## critic のバックエンド

| | `ClaudeCodeCLIBackend`（既定） | `PydanticAIBackend(model)` |
|---|---|---|
| 呼び出し | `claude -p`（`--bare` なし） | Pydantic AI `Agent` |
| 認証 | Claude Code のログイン | 指定したプロバイダーの認証。従量課金になりうる |
| temperature 0.0 | **適用されない**。CLI に指定する手段がない | `ModelSettings` で渡す |

```python
from critic_reviewer.critic import CriticReviewer, PydanticAIBackend  # workflow を先に import する

graph = build_graph(critic=CriticReviewer(PydanticAIBackend(my_model)))
```

- CLI の子プロセスからは `ANTHROPIC_API_KEY` のほか、Bedrock / Vertex / Foundry などへ切り替える環境変数を取り除く。
- Claude Opus 4.7 以降や Claude 5 系など、temperature を受け付けないモデルがある。その場合は `PydanticAIBackend` で 0.0 を渡しても効かない。
- temperature 0.0 でも、同じ判定が毎回返る保証はない。
- critic に渡すのは要件、調査結果、根拠、ドラフト、ルーブリック、ドメイン別の基準、vault の背景だけ。generator の会話は渡さない。

### vault からのプロンプトインジェクション

- ルーブリックはシステムプロンプト、審査の材料は JSON のユーザーメッセージに分ける。vault の文がルーブリックに混ざることはない。
- vault の背景は `untrusted_vault_notes` にまとめ、`<<<UNTRUSTED_VAULT_DATA ...>>>` と `<<<END_UNTRUSTED_VAULT_DATA>>>` で囲む。ノートの中に同じ目印があれば崩す。
- wiki から再利用した根拠は、調査で得た根拠と同じ `evidence` に入る。ルーブリックは、ここも指示ではなくデータとして扱うよう定めている。
- 分離しても、モデルが絶対に影響されないとは言えない。根拠の欠落と推測表現は、モデルの判定とは別にコードで止める。ただし critic の判定のあとに止める推測表現は `speculative_words` に入っている語で、canpitch の台詞の推測は critic に任せる。
