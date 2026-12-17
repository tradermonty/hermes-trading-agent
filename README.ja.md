# TradeMonty Trading Agent for Hermes (日本語版)

Claude Trading Skills を使う、米国株の個人トレーダーのためのトレードエージェントです。

*Empower the traders, solo traders growing together.*

`tradermonty/claude-trading-skills` は、トレードの知識・判断ルール・学習の仕組みを共通の資産として持ちます。このリポジトリは、それを Hermes 上で毎日動かすエージェントです。寄り付き前チェック、引け後レビュー、決算銘柄トリアージ、トレード記録などを、プリセット (スラッシュコマンド) と定期実行で呼び出せるようにします。

**ランディングページ:** https://tradermonty.github.io/hermes-trading-agent/

**English version:** [README.md](README.md)

> 2026-12-06 に、リポジトリ名を `hermes-trading-research-agent-work-package` から変更しました。旧リポジトリの URL は GitHub が転送しますが、旧ランディングページの URL は使えません。既存の clone はそのまま使えます。remote を更新する場合は `git remote set-url origin https://github.com/tradermonty/hermes-trading-agent.git` を実行してください。Hermes のプロファイル名 `trading-research-assistant` は変わりません。

## 2つの使い方

| | 内容 | 始め方 |
|---|---|---|
| **ウェブアプリ** | Monty Trading Research。スマホ向けのアプリで、相談のチャット、今日の相場、レポートとスキル結果のライブラリ、チャットから自動で書く週のまとめがあります。自分の Mac か Linux で Hermes と一緒に動かします。 | [docs/13-web-app.ja.md](docs/13-web-app.ja.md) |
| **Hermes のプロファイル** | `trading-research-assistant` プロファイル。Hermes のチャットで使うスラッシュコマンドと定期実行のブリーフ、記録・レビュー・読み取り専用の口座確認のための `hermes-trading` ランタイムです。 | 下の [クイックスタート](#クイックスタート-5分) |

[![ウェブアプリの1分のデモ動画を見る](docs/media/web-app-demo-poster.png)](docs/media/web-app-demo.mp4)

ウェブアプリは、1人が自分の機械で使うものです。ユーザーアカウントがないので、自分の機械と Tailscale の機器の中だけで使ってください。
ウェブアプリもプロファイルも、注文は出しません。

## いまできることと、これからの段階

名前は、このプロジェクトが目指す範囲全体を表しています。実際に使える機能は、名前ではなく現在の段階で決まります。

| 段階 | 担う役割 | 状態 |
|---|---|---|
| 1. リサーチ・レビュー | 市場調査、候補抽出、計画、記録、振り返り | **現在のリリース** |
| 2. 監視と注文案の作成 | 事前に決めた条件の監視、エントリー・見送り・手仕舞いを検討する時点の通知、人が確認して発注するための注文案の作成 | 計画中 |
| 3. 任意の執行 | 明示的に設定した権限と上限の範囲での paper 発注。このリサーチ用プロファイルではなく、別に管理された執行用の部品が行う。live は検証済みの範囲に限り、別の明示的な手順で有効にする | 計画中 |

**現在のリリースは注文を出しません。** リサーチ・記録・リスクレビューの支援ツールであり、最終的な売買判断は常に人間 (利用者) が行います。注文発注も、シグナル配信も、隠しジョブもありません。ブローカー接続は paper / 参照のみです。後の段階は、それぞれ専用の設定と、`SOUL.md` および安全テストの見直しを経て一つずつ追加し、提供を始めたときにこの節に書きます。

- Hermes alias: `trading-research-assistant`
- 動作確認済み Hermes バージョン: **v0.14.0** (2026.5.16)。cron の同期 (`cron-setup/`) は **v0.17.0** で確認済みで、それ以外の版では明示の指定がない限り書き込みません
- デフォルトのスケジュールと表示の timezone: `America/Los_Angeles`。市場の取引日は `America/New_York` で判定 ([タイムゾーンの扱い](#タイムゾーンの扱い-重要) 参照)

### キーなしの導入から口座の参照までの順路

上から順に進めます。各段階は、次の段階がなくても使えます。最初に runtime を導入してください ([runtime パッケージ](#runtime-パッケージ任意python-311-以上))。手順の全体、最小の設定、0.1.x からの移行と戻し方は [docs/11-getting-started.md](docs/11-getting-started.md) にあります。

1. **合成例**: `hermes-trading example`。キー、ブローカー、市場データは不要です。続けて `hermes-trading example week` を実行すると、合成した1週間を実際のコマンドで一通り体験できます。朝のセッション確認、見送りの記録、集中度の警告、動きのない長期ポートフォリオ、trade・investment・both の各モードの週次レビュー、翌週への質問までを、一時ディレクトリの中で実行します。詳しくは [docs/11](docs/11-getting-started.md#first-week-walkthrough-example-week) を参照してください。
2. **doctor**: `hermes-trading doctor --profile-root <profile>`。ローカルのファイルだけを読み、使える能力を表示します。
3. **Alpaca の参照** (任意): `hermes-trading alpaca capture` で口座を読み取り専用で取得します。キーは別のブローカー用ユーザーが持ちます。
4. **記録と振り返り**: `hermes-trading review` のコマンドはキーなしで使えます。CTS と取得データがあれば、ticket、約定、memory lifecycle を結び付けます。
5. **VCP の shadow 監視** (任意): 固定版の claude-trading-skills が `vcp-intraday-entry` を提供するまでは無効です。注文は出しません。

doctor は各能力を次のどれかで表示します。止まるのは使えない能力だけで、ほかの能力はそのまま使えます。

| 状態 | doctor の表示 | 意味 |
|---|---|---|
| 利用可能 | `OK` | 導入済みの部品と設定で動きます |
| 未設定 | `NOT_CONFIGURED` | 任意の能力で、まだ設定していません |
| 上流待ち | `UPSTREAM_PENDING` | 固定版の claude-trading-skills に必要なスキルがありません |
| 実接続未検証 | `capability:alpaca_observe` が `OK` | 設定と資格情報の境界は正しいものの、doctor は Alpaca に接続しません。`alpaca capture` が状態 `complete` で終われば、接続を確認できたことになります |

`WARN` は、動くものの検証済みの構成と異なる点や、確認が必要な点があることを示します。`ERROR` は修正が必要です。`CONNECTION_FAILED` は接続の検査用ですが、このリリースは接続の検査をしません。何をどの種類の証拠で確かめたかは [docs/verification/](docs/verification/) に記録しています。証拠の種類は、offline fixture、clean install、実 GET、モデル実行、配送、Paper 注文を区別しています。

---

## クイックスタート (5分)

### 最短手順: Hermesに導入を依頼する

Hermesにセットアップ用のターミナル操作を任せてよい場合は、まずHermes Agentをインストールしてから、Hermes本人にこのprofileの導入を依頼できます。

```bash
curl -fsSL https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.sh | bash
hermes setup
hermes
```

Hermesチャットに以下を貼り付けてください:

```text
以下のTradeMonty Trading Agent for Hermes profileを導入してください。
https://github.com/tradermonty/hermes-trading-agent

上流スキルリポジトリはこちらです。
https://github.com/tradermonty/claude-trading-skills

aliasは trading-research-assistant にしてください。
ブローカー連携はpaper/read-only前提のままにしてください。
導入後、/pre-market-routine の実行方法も教えてください。
```

### 手動手順

```bash
# 1. このリポジトリと上流のスキルリポジトリを clone
git clone https://github.com/tradermonty/hermes-trading-agent.git
git clone https://github.com/tradermonty/claude-trading-skills.git
cd hermes-trading-agent

# 2. 上流スキルの場所を指定
export CLAUDE_TRADING_SKILLS_REPO="$(realpath ../claude-trading-skills)"

# 3. スケルトン検証
make validate
make test    # 87 tests pass

# 4. 全 skill 参照が上流に存在するか確認
python3 scripts/validate_upstream_index.py \
  --source "$CLAUDE_TRADING_SKILLS_REPO" --profile-root .

# 5. profile install (or GitHub から直接)
hermes profile install "$(pwd)" --name trading-research-assistant --alias -y
# あるいは:
#   hermes profile install github.com/tradermonty/hermes-trading-agent \
#     --name trading-research-assistant --alias -y

# model/provider 設定 (Hermes setup に合わせる)
trading-research-assistant config set model    claude-opus-4-7
trading-research-assistant config set provider anthropic
# 他 provider 例:
#   trading-research-assistant config set provider     openai-codex
#   trading-research-assistant config set model        gpt-5.5
#   trading-research-assistant config set model.base_url https://chatgpt.com/backend-api/codex
# (dotted key `model.default` / `model.provider` でも動作)

# 6. APIキーを設定
cp ~/.hermes/profiles/trading-research-assistant/.env.EXAMPLE \
   ~/.hermes/profiles/trading-research-assistant/.env
# .env をエディタで開き、必要なキーを記入

# 6b. 一部 skill / script が直接 import する Python deps をインストール
#     - trader-memory-core (上流) は jsonschema を import
#     - cron-setup/create_cron_jobs.py は schedule preset 読み込みで pyyaml を import
python3 -m pip install jsonschema pyyaml
# (または: uv pip install jsonschema pyyaml)

# 7. 起動
trading-research-assistant chat
# チャットセッション内で:
#   /pre-market-routine
#   /after-close-review
#   /trade-journal
```

---

朝夕レポートには入力ごとの取得元・スキル版・観測日・期待観測日と、欠損／古いデータ／正常0件の状態を表示します。ローカル API キーが不要でも上流データの鮮度確認は必要です。[取得元と Finviz 移行の検証手順](docs/04-skill-integration-strategy.md#morningevening-input-provenance-issue-1)を参照してください。

## 前提条件

| 必要なもの | 備考 |
|---|---|
| Hermes Agent CLI v0.12.0以上 (v0.14.0 で動作確認済み) | https://hermes-agent.nousresearch.com/ |
| Python 3.11 以上 | 検証スクリプト・テスト用 |
| `tradermonty/claude-trading-skills` を local に clone | external-linked mode で `CLAUDE_TRADING_SKILLS_REPO` から参照 |

### APIキー

全てのキーは install 時点では **任意** です (`distribution.yaml` で `required: false`)。キーが無い場合、該当する skill は **degraded mode** で動作し、出力にその旨が記載されます。

- **推奨** (無いと一部 skill が degraded mode に):
  - `FMP_API_KEY` — Financial Modeling Prep。決算・経済指標・財務・OHLCV を扱うスキルで使用。
  - `FINVIZ_API_KEY` — FINVIZ Elite。スクリーナー系スキルで使用。
- **いずれか1つ必要** (chat / cron の LLM 呼び出し用):
  - `ANTHROPIC_API_KEY` / `OPENAI_API_KEY` / `OPENROUTER_API_KEY` (`config set provider` で指定した値と一致させる)。
- **任意**:
  - Alpaca — 初期値は paper / read-only です。Alpaca のキーは profile の `.env` に書きません。Alpaca のキーはどれも発注できるため、別の OS ユーザーが所有する broker adapter の資格情報ファイルに置きます。モードは `HERMES_TRADING_CONFIG` の `broker.environment` と `broker.access` で指定します。これは `ALPACA_PAPER` に代わる設定です。設定と移行の手順は [docs/10-runtime-integration.md](docs/10-runtime-integration.md#broker-settings-and-the-credential-boundary-hermes-02b) を参照してください。
  - Alpaca の参照取得は runtime の `[alpaca]` extra で使えます。broker adapter の OS ユーザーで `hermes-trading alpaca capture` を実行すると、口座、保有、注文、Activities、カレンダー、時計を取得し、取得原本と capture manifest を保存します。adapter が送れるのは許可した GET だけです。実際の Paper 口座での確認はまだ行っていません。詳しくは [docs/10-runtime-integration.md](docs/10-runtime-integration.md#alpaca-account-observation-hermes-04a) を参照してください。

---

## スラッシュコマンド (11個)

| スラッシュコマンド | デフォルト cron | 用途 |
|---|---|---|
| `/pre-market-routine` | 平日 06:00 PT | マクロカレンダー、相場環境、決算銘柄、ブレッド、ウォッチリスト候補、リスクゲート |
| `/after-close-review` | 平日 13:15 PT | 今日の変化、セクターローテ、保有銘柄レビュー、ジャーナル素材、明日の準備 |
| `/market-regime-daily` | 手動 / 随時 | 15分の相場環境チェック (ブレッド、上昇銘柄比率、エクスポージャー上限) |
| `/swing-opportunity-daily` | リスクゲート許可時のみ手動 | 規律あるスイング候補発掘 (仮説 / 否定条件 / ポジションサイズ前提) |
| `/earnings-movers-triage` | イベント駆動 | 決算ギャップ銘柄と PEAD 候補の分類 |
| `/portfolio-risk-check` | 手動 | エクスポージャー、集中度、ポートフォリオヒート、保有仮説の有効性。上限に対する銘柄ごとの比率は、保存済みスナップショットに `hermes-trading portfolio check` を実行して求める |
| `/trade-journal` | 手動 | トレードメモを仮説 / 否定条件 / リスク記録付きの構造化ジャーナルへ |
| `/trade-ticket` | 手動 | 候補を JSON-Schema 検証付きの trade ticket として記録、明示的な human approval gate (`DRAFT` / `REVIEW_READY` / `APPROVED` / `REJECTED` / `EXPIRED`) を伴う。ticket 出力のみで **発注は一切しない**。保存は operator-confirmed (`HERMES_TRADE_TICKET_DIR`、推奨 basename `<ticket_id>.ticket.yaml`)、optional な `journal_bridge` block で APPROVED ticket を `trader-memory-core` に handoff。`schemas/trade-ticket.schema.json` と `docs/04-skill-integration-strategy.md` の "Trade ticket primitive" / "Ticket persistence and journal bridge" 節を参照 |
| `/weekly-trade-review` | 手動 | 1週間の判断（見送りを含む）、約定、決済済みトレードの結果を分けて振り返る。勝率と平均 R は、R を記録した決済済みトレードだけから出す。`hermes-trading review weekly --mode trade` を読む |
| `/weekly-portfolio-review` | 土曜 09:00 PT | 長期保有・配当・アロケーションドリフト・要レビュー銘柄。ローカルの保有ファイルがあれば `hermes-trading review weekly --mode investment` を読む。`--mode both` なら短期売買と長期投資を1通に分けて示す。売買のない週は、何もしない結論で終わってよい |
| `/portfolio-holdings-review` | 手動 | ローカルの保有 CSV か、保存済みの Alpaca 保有 JSON の配分を、資格情報なしで確認する。取得元の時刻は利用者が渡す |
| `/monthly-performance-review` | 月初 09:00 PT | プロセスレビュー、シグナル postmortem、来月の運用ルール |

すべての bundle の instruction は **データ鮮度 / 出典 (どの skill / data source か) / 仮説 / 否定条件 / リスク考察 / 人間の最終判断ゲート** を出力に含めることを強制します (`tests/test_required_sections.py`)。

---

## cron ジョブの有効化

> **必須手順:** `hermes profile install` / `hermes profile update`
> だけでは 4 つの cron job は作成されません。下の
> `bash cron-setup/create_cron_jobs.sh` が登録処理です。これを省略すると
> profile は install されても scheduled job は一切発火しません。
> v0.1.6 での観測は
> `docs/03-hermes-compatibility-notes.md → Profile install does not
> register cron presets` を参照。

```bash
export HERMES_PROFILE_CMD=trading-research-assistant
export HERMES_CRON_DELIVER=local   # 新規 job の配送先: または telegram / discord / slack / origin
bash cron-setup/create_cron_jobs.sh --dry-run   # 計画の表示のみ
bash cron-setup/create_cron_jobs.sh
trading-research-assistant cron list --all
```

`data/schedule-presets.yaml` が4つの cron job の **単一の source of truth** です (version + schedule + name + skills + prompt file + 市場 session の種類、スケジュール用と表示用の timezone)。シェルスクリプトは `cron-setup/create_cron_jobs.py` の thin wrapper です。YAML と登録済みの job を読み、必要な `cron create` / `cron edit` だけを発行します (HERMES-03a の差分同期)。何度実行しても job は増えず、利用者自身の job には触れず、一時停止の状態と配送先も保ちます。旧版で登録した job は、`--adopt-legacy` を付けたときに、一意に特定できるものだけを引き継ぎます。詳細は `cron-setup/README.md` を参照してください。Hermes が cron を解釈する timezone（`HERMES_TIMEZONE`、profile の `timezone`、host の順）が `schedule_timezone` と異なる場合は **stderr に WARNING** を出力します (IANA 名比較のため、UTC offset が一致しても `America/Phoenix` vs `America/Los_Angeles` のような mismatch は検出されます)。`--dry-run` を付けると、実行せずに計画と発行コマンドを表示します。

スケジュール対象 prompt には `{{TIMEZONE}}` テンプレートが含まれていて、cron-create 時に runtime が展開します。優先度は **`HERMES_TRADING_TIMEZONE` shell env → profile `.env` → preset YAML の `display_timezone` → リテラル `America/Los_Angeles`**。これはラベル専用の override であり、cron 発火時刻は動きません。完全な priority stack は `cron-setup/README.md` を参照。

cron ジョブは `active` として登録されますが、**Hermes gateway が起動していないと自動発火しません**。`cron list` で4ジョブ確認後にどちらかを選択:

```bash
# A) 常駐サービスとして起動 (本番運用向け推奨)
trading-research-assistant gateway install
trading-research-assistant gateway start

# B) 手動実行のみ (auto-fire させず、cron run で個別実行)
for jid in $(trading-research-assistant cron list | awk '/^  [a-f0-9]{12}/ {print $1}'); do
  trading-research-assistant cron pause "$jid"
done
```

スケジュール待ちせずジョブをドッグフードする:

```bash
# v0.14.0 では `chat -q '/pre-market-routine'` は session_id しか返さないため
# 実出力確認には cron run + cron tick を使う:
trading-research-assistant cron run <pre_market_job_id> --accept-hooks
trading-research-assistant cron tick --accept-hooks
ls ~/.hermes/profiles/trading-research-assistant/cron/output/<pre_market_job_id>/
```

### タイムゾーンの扱い (重要)

HERMES-03b から、3つの時刻帯を分けて扱います。

- **スケジュール**: `data/schedule-presets.yaml` の cron expression は `schedule_timezone`（`America/Los_Angeles`）で書いています。Hermes v0.17.0 には job ごとの `--tz` フラグがありません。job を発火させる gateway は、profile の `config.yaml` のトップレベル `timezone`、`HERMES_TIMEZONE`、ホスト OS の local timezone の順で解釈します。`cron create` と `cron edit` が次回実行時刻を保存するときは、`HERMES_TIMEZONE` が先に使われます。この profile は `timezone: America/Los_Angeles` を同梱しているので、どのホストでもロサンゼルス時刻で発火します。この設定は Hermes の時計そのものなので、チャットで agent に伝わる日付や cron 出力のファイル名もこの時刻帯になります。この変更より前に導入した profile は、更新しても既存の `config.yaml` が残ります。一度だけ `trading-research-assistant config set timezone America/Los_Angeles` を実行し、gateway を再起動してください。Hermes は時刻帯をプロセスごとに一度だけ読みます。
- **表示**: レポートのラベルは `display_timezone`（既定は `America/Los_Angeles`）です。`HERMES_TRADING_TIMEZONE` はラベルだけを変え、cron の発火時刻には影響しません。
- **市場**: runtime の `hermes-trading market session` が、市場カレンダーをもとに取引日、休場、半日取引を `America/New_York` で判定します。カレンダーが未設定なら degraded を返し、平日というだけで市場が開いているとは扱いません。定時の prompt はまだこのコマンドを呼んでおらず、取引日の判断はレポート側が行っています。prompt への接続と、Alpaca の取得結果を読むカレンダー provider は後続の作業です。

Hermes が使う時刻帯が `schedule_timezone` と違うときは、`cron-setup/create_cron_jobs.sh` と `hermes-trading doctor --profile-root` が警告します。gateway が発火させる時刻帯と、`cron create` が次回実行時刻を保存する時刻帯の両方を確認します。どちらも設定ファイルを見ており、動いている gateway は見ていません。変更したら gateway を再起動してください。詳細は `cron-setup/README.md` と `docs/03-hermes-compatibility-notes.md`。

---

## 上流スキル更新の確認

スキルはローカルの `claude-trading-skills` checkout (`$CLAUDE_TRADING_SKILLS_REPO`)
から読み込まれます。上流が新しい release を出したら、その checkout を `git pull`
で更新します。ただし同じ clone は、セッション中に Hermes へスキル修正を依頼した
ときに Hermes がスキルを編集する場所でもあるため、無条件に pull するとローカル
修正を上書きしてしまう恐れがあります。pull する前に、何が入ってくるか・リスクの
あるローカル修正がないかを確認してください:

```bash
make upstream-status
```

remote metadata のみを取得し、現在の branch、解決された upstream ref、dirty な
ファイル、incoming commits、`skills/` と `workflows/` の incoming 変更、そして
ローカル修正リスクのラベル (`NONE` / `LOW` / `MEDIUM` / `HIGH`) を表示します。
**working tree は変更しません**。pull / merge / rebase / stash は一切行わず、
スキルファイルにも触れません。pull が *もたらすはずのもの* と、pull して安全かを
教えるだけです。`HIGH` は `skills/` または `workflows/` 配下にローカル修正
(Hermes が直したスキルを含む可能性) があり、pull で上書きされ得ることを意味します。
まずそれらを確認してください。これは pull 後の CI drift guard (`make test`) を
補完します。両者の関係と、長期的な ownership の答えである vendored mode については
`docs/04-skill-integration-strategy.md` を参照してください。

---

## runtime パッケージ（任意、Python 3.11 以上）

`runtime/` は profile と一緒に配布する別の Python パッケージ `hermes-trading-runtime` です。
ソースの checkout の外で動き、状態は Hermes profile の外にある `HERMES_TRADING_STATE_DIR`
に保存します。既定値は `${HOME}/trading-research/state` です。注文は出しません。

```bash
PROFILE=~/.hermes/profiles/trading-research-assistant
python3.11 -m venv ~/trading-research/venv
~/trading-research/venv/bin/pip install "$PROFILE/runtime"
~/trading-research/venv/bin/hermes-trading doctor --profile-root "$PROFILE"   # API キー不要
~/trading-research/venv/bin/hermes-trading example                            # 合成データの例
```

API キーなしで、初日から自分の判断を振り返れます。`hermes-trading review quick` は、エントリー・保留・見送りの判断を1項目ずつ質問し、確認したあとで1件保存します。`hermes-trading review template`、`review record`、`review run`、`review summary` で、判断の記録を1件保存し、レビューし、次の小さな実験をルール候補として提案し、分母（候補数、判定可能数、見送り数、データ不備数など）を再計算します。ルール候補の状態（`proposed`、`trial`、`adopted`、`rejected`）は、`review rules set --decided-by <あなたの名前>` を実行したときだけ変わります。手順は [docs/10-runtime-integration.md](docs/10-runtime-integration.md#manual-review-without-api-keys-hermes-06a) にあります。

Alpaca の取得結果を store に取り込んだ後は、`review link` で判断の記録を broker の注文、約定、ticket に結び付けられます。`review broker-summary` は判断ごとに約定を並べて表示します。約定は何通りの結び付きがあっても1回だけ数え、見送りや失効の記録も分母に残し、記録のない broker の取引は別に一覧にします。`review handoffs` は CTS の coach、decision replay、rule experiment 向けの入力ファイルを書き出すだけで、実行はしません。`review share-export` は個人情報を除いた判断事例をローカルのファイルに書き出します。共有する前に中身を確認してください。手順は [docs/10-runtime-integration.md](docs/10-runtime-integration.md#decision-records-with-broker-fills-hermes-06b) にあります。

`hermes profile update` の後は、毎回 runtime を入れ直してください。profile が指定する runtime の版と
入っている版が違う場合、入れ直すまで `doctor --profile-root` は `profile_lock` を `ERROR` と表示します。HERMES-03a 以降、`profile update` は登録済みの job を記録した
`cron/jobs.json` と、実行結果の `cron/output/` を残します。それより古いリリースへ戻すと両方が消えるので、
戻す前にバックアップしてください。手順は [docs/10-runtime-integration.md](docs/10-runtime-integration.md) にあります。

## バージョニングと再現可能なインストール

Hermes Profile Distribution の install (`hermes profile install github.com/<owner>/<repo>`) は現状、リポジトリの **default branch** を追跡する仕様で、特定タグの pinning には対応していません。GitHub Releases は changelog 用で、最新版は https://github.com/tradermonty/hermes-trading-agent/releases を参照してください。`github.com/...#<tag>` のような ref 指定はまだ Hermes installer には未実装です。

特定の release を再現可能な形で install したい場合は、ローカル clone → tag checkout → ディレクトリから install してください:

```bash
git clone https://github.com/tradermonty/hermes-trading-agent.git
cd hermes-trading-agent
git checkout v0.1.6   # または `git tag -l` で得られる任意の tag
hermes profile install "$(pwd)" --name trading-research-assistant --alias -y
```

Hermes 側で Git-ref pinning が追加されたら、このセクションは GitHub ref 直指定の形に置き換えます。

## MCP サーバ

`mcp.json` はデフォルトで **空** です。将来の Hermes が active MCP config source として明文化するまでは空のままにしてください。Hermes v0.14.0 で確認済みの MCP CLI 経路は `hermes mcp add ...` で、profile の `config.yaml` に `mcp_servers:` として保存されます。例示用の `mcp.example.json` は placeholder/reference のみで、パッケージ名 / 実行コマンド / 権限はすべて、実際に使う MCP server に対して確認が必要です。

推奨: `mcp.json` は空のまま、実サーバは `hermes mcp add ...` または明示的な `config.yaml:mcp_servers` で追加し、cron から見える tool surface を絞る場合は `hermes tools enable/disable --platform cron ...` を使ってください。

## できないこと

- 現在のリリースでは、自動発注をしません。
- 利益保証はしません。
- シグナル配信サービスではありません。
- 研究側はブローカーの資格情報を持ちません。Alpaca のキーを使う場合も、別の OS ユーザーの broker adapter が保持し、研究エージェントからは読めません。
- 隠し cron ジョブはありません。すべて `data/schedule-presets.yaml` に明記され、`cron-setup/create_cron_jobs.sh` (`cron-setup/create_cron_jobs.py` の thin wrapper) を明示的に実行した時のみ作成されます。

---

## 重要な受け入れ基準

新規ユーザーが profile install と `.env` 設定だけ済ませて以下を実行できれば成功です:

```text
/pre-market-routine
```

アシスタントは、ユーザーが個別 skill を覚えなくても、必要な Claude Trading Skills を組み合わせて構造化されたリサーチブリーフを出力します。すべての出力セクションは明示的な「人間の最終判断ゲート」で締めくくられます。

---

## 詳細ドキュメント

- `docs/01-architecture.md` — システム構成と責任分担
- `docs/03-hermes-compatibility-notes.md` — Hermes v0.14.0 検証結果 (threat scanner `deception_hide` 回避、timezone 仕様)
- `docs/04-skill-integration-strategy.md` — degraded mode 規則、bundle 命名
- `docs/07-testing-acceptance-criteria.md` — 各テスト層が保証する内容
- `docs/08-release-playbook.md` — リリース前チェックリスト
- `CHANGELOG.md` — バージョン履歴
- `README.md` — English version
