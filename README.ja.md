[English](README.md) | **日本語**

# agent-skills

Claude Code / Cursor / Grok Bot が同じ手順を読むための正本。

手順の本文はここだけを直す。`~/.claude/skills/` と `~/.claude/agents/` は symlink。

## 何が入っているか

| パス | 役割 |
|---|---|
| `.cursor/skills/new-project/` | 新規プロジェクトをスクリプトで作り、GitHub・Linear・Obsidian を一括接続 |
| `.cursor/skills/ad-copy/` | 台本・広告文。vidIQ 調査込み |
| `.cursor/skills/buzzy-video-prompt/` | 静止画 / 動画プロンプトの制作ゲート |
| `.cursor/skills/ugc-assets/` | UGC 素材の棚卸しと検品 |
| `.cursor/skills/copy-review/` | 4つのコピー用スキルを一度に通す入口 |
| `.cursor/skills/direct-response-copy/` | セールスコピー（Palmer）。copy-review が読む |
| `.cursor/skills/landing-page-copy/` | 橋渡し lander。copy-review が読む |
| `.cursor/skills/copychief/` | コピーチーフのレビュー型。copy-review が読む |
| `.cursor/skills/compliance-checker/` | 広告ポリシー。copy-review が読む |
| `.cursor/skills/grill-with-docs/` | 企画の聞き取り。daily-report / weekly-report が読む |
| `.cursor/skills/grilling/` | grill-with-docs が読む |
| `.cursor/skills/domain-modeling/` | grill-with-docs が読む |
| `.cursor/skills/natural-japanese/` | 日本語。daily-report / weekly-report が読む |
| `.cursor/skills/html-anything/` | HTML テンプレ（81）。daily-report / weekly-report が読む |
| `.cursor/skills/daily-report/` | 日次のチーム HTML レポート（`exec-briefing-memo` / `doc-kami-parchment`） |
| `.cursor/skills/weekly-report/` | 週次のチーム HTML レポート（`weekly-update` / `exec-briefing-memo` / `doc-kami-parchment`） |
| `.cursor/agents/ad-copy-auditor.md` | 台本の採点役。書き直さない |
| `.cursor/agents/buzzy-prompt-auditor.md` | プロンプト / 生成物の採点役。書き直さない |
| `.cursor/agents/copy-auditor.md` | LP / セールスコピーを4レンズで採点。書き直さない |
| `workflow/` | Obsidian の読み込み・不足分の調査・生成・検証・批評を回し、PASS したものだけ保存する LangGraph テンプレート（`critic_reviewer` スキルを使う）。[workflow/README.md](workflow/README.md) |
| `integrations/obsidian/` | `workflow/` が使う vault の読み書き |
| `knowledge/` | 事実・決定。手順は置かない |

Kivori 固有のリリース手順はここには置かない。それは Kivori リポジトリの `.claude/skills/kivori-release/`。

## /new-project を使う

公開スキル: [`.cursor/skills/new-project`](https://github.com/kazuki-0418/agent-skills/tree/main/.cursor/skills/new-project)

前提: `gh auth login`、Linear MCP、Obsidian MCP。未接続の連携はスキップされる。

```
# Cursor: このリポジトリを Plugin / marketplace に足すか、スキルを clone
# Claude Code
/plugin marketplace add kazuki-0418/agent-skills
```

チャットで `/new-project`。名前・置き場・Web か Flutter を聞く。`scripts/setup-project.sh` がフォルダ・git・GitHub を作り、Linear と Obsidian は MCP で紐付ける。

## ローカル（この Mac）

初回セットアップ後、次が同じディレクトリを指している。

```
~/.claude/skills/new-project            →  .cursor/skills/new-project
~/.claude/skills/ad-copy                →  .cursor/skills/ad-copy
~/.claude/skills/buzzy-video-prompt     →  .cursor/skills/buzzy-video-prompt
~/.claude/skills/ugc-assets             →  .cursor/skills/ugc-assets
~/.claude/skills/copy-review            →  .cursor/skills/copy-review
~/.claude/skills/direct-response-copy
~/.claude/skills/landing-page-copy
~/.claude/skills/copychief
~/.claude/skills/compliance-checker
~/.claude/agents/ad-copy-auditor.md     →  .cursor/agents/ad-copy-auditor.md
~/.claude/agents/buzzy-prompt-auditor.md
~/.claude/agents/copy-auditor.md
~/.cursor/skills/daily-report           →  .cursor/skills/daily-report
~/.cursor/skills/weekly-report          →  .cursor/skills/weekly-report
~/.cursor/agents/*.md                   →  同じ auditor
```

`grill-with-docs` / `grilling` / `domain-modeling` / `natural-japanese` / `html-anything` は `.cursor/skills/` に実ファイルとして置いてある。`~/.claude/skills/` からの symlink は作らない。

直すときはこのリポジトリを編集して commit する。symlink 側を直接直しても同じファイルになる。

## プラグイン（growth-squad 向け）

honcho と同じく Team plugins に載せられる。manifest は `.cursor-plugin/plugin.json` と `.claude-plugin/plugin.json`。プラグインの発見はリポジトリ直下の `skills/` と `agents/`（`.cursor/skills` と `.cursor/agents` への symlink）。手順は [docs/plugin.md](docs/plugin.md)。

## Grok Bot

Team plugins に出したあと、Settings → Plugins で Add する。まだ出ていない間はクラウド PC に clone して Read する。詳細は [docs/grok-bot.md](docs/grok-bot.md)。
