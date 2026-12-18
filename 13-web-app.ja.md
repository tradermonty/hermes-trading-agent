# ウェブアプリ: Monty Trading Research

**English:** [13-web-app.md](13-web-app.md)

自分の Mac や Linux で Hermes と一緒に動かす、スマホ向けのウェブアプリです。チャットで相談すると、AI が相場を確かめ、
claude-trading-skills のスキルを実行し、チャートや図解を描き、レポートを保存します。話した内容は毎日の日記と週のまとめになり、
AI は以後の相談でそれらと過去のレポートを踏まえます。

調べものの相棒であり、注文は出せません。証券会社のキーを AI に渡すこともありません。

[![1分のデモ動画を見る](media/web-app-demo-poster.png)](media/web-app-demo.mp4)

## できること

| タブ | 内容 |
|---|---|
| 相談 | 日本語でも英語でも、ふつうの言葉で相談できます。AI はツールで確かめた数字を日付つきで答え、チャートや図解も出します。「レポートにまとめて」と頼むとライブラリに保存します。「VCP スクリーナーを実行して」のようにスキルの実行も頼めます。時間のかかる実行は裏で続き、終わるとチャットに結果が届きます。 |
| 今日 | 相場環境（局面、FTD、ディストリビューション・デー、Breadth）、今日のマーケット、経済指標と決算の予定、ニュース。 |
| 振り返り | ニューヨーク時間の18時以降にその日のチャットから日記を、土曜のニューヨーク時間6時に週のまとめを自動で書きます。まとめの見出しは「考えたこと」「判断とその理由」「繰り返し出た癖や迷い」「来週への問い」です。入力は要りません。 |
| ライブラリ | チャットで作ったレポート、スキルの結果、図解、チャート。PDF と Markdown でダウンロードできます。 |

PCでは Enter で送信、Shift+Enter で改行します。タッチ操作が中心の端末では改行キーで改行し、矢印ボタンで送信します。Ctrl+Enter と ⌘+Enter でも送信できます。

AI は会話の始めに、直近の週のまとめと最近のレポートの索引を見ています。そのため「12/16 のレポートでは〜でした」と踏まえたり、
先週の問いの答えが出たかを尋ねたりできます。古い数字は日付を添えて扱い、今の値としては使いません。

## 必要なもの

- macOS か Linux、git、curl、openssl。PATH にある `python3` が 3.11 以降であること。`python3 --version` で確かめてください。
  macOS に最初から入っているものは古いことがあります。
- Hermes。中の `venv/` に仮想環境があるソースのチェックアウトが要ります。既定の場所は、Hermes のインストーラーが作る
  `~/.hermes/hermes-agent` です。インストールは [クイックスタート](../README.ja.md#クイックスタート-5分) を見てください。
  別の場所なら `HERMES_SRC` で指定します。動作を確かめている Hermes は 0.17.0 です。アプリは専用のフォルダ `~/.trading-app/hermes` で
  自分の Hermes を動かし、`~/.hermes` は変更しません。読むのは、環境変数にないときの `~/.hermes/.env` の `TAVILY_API_KEY` だけです。
- チャットのモデルのキー。初期設定は OpenCode 経由の `glm-5.3` です。`OPENCODE_API_KEY` を設定するか、その機械で一度
  OpenCode にサインインしてください。ほかの OpenAI 互換のサービスを使うときは、`app/hermes/config.yaml` の `model` と
  `custom_providers` を書き換えます。
- 任意のキー

| キー | 使い道 | ないとき |
|---|---|---|
| `FMP_API_KEY` | 株価、企業情報、決算、FMP を使うスキル | 数字が減り、そのスキルはキーがないと報告します |
| `TAVILY_API_KEY` | ニュース検索、貼ったリンクの読み込み | ニュース検索とリンクの読み込みができません |
| `FINVIZ_API_KEY` | FinViz Elite を使うスキル | そのスキルは、できる範囲でキーなしで動きます |

Alpaca などの証券会社のキーは使いません。キーが要るスキルは、口座を読む代わりに、足りないものを報告します。

## 起動する

```bash
git clone https://github.com/tradermonty/hermes-trading-agent.git
cd hermes-trading-agent
export OPENCODE_API_KEY=...      # または一度 OpenCode にサインイン
export FMP_API_KEY=...           # 任意
export TAVILY_API_KEY=...        # 任意
app/run.sh                  # http://127.0.0.1:8766
```

あとは `run.sh` がすべて行います。

- `~/.trading-app/venv` に Python の環境を作り、アプリと `hermes-trading` ランタイムをこのチェックアウトから入れます。
  起動のたびに入れ直すので、いつも手元のコードで動きます。
- 初回は、[claude-trading-skills](https://github.com/tradermonty/claude-trading-skills) の全スキルを
  `~/.trading-app/claude-trading-skills` に、必要なライブラリを `~/.trading-app/skills-venv` に入れます。数分かかるのは
  この初回だけです。スキルは週に一度更新されます。
- Hermes の API サーバーを `127.0.0.1:8653` で、ウェブアプリを `127.0.0.1:8766` で起動します。Ctrl-C で両方止まります。

チャット、日記とまとめ、レポート、添付、スキルの実行結果は、すべて `~/.trading-app` に置かれます。別のフォルダにするときは
`TRADING_APP_HOME` を設定します。

## スマホで開く

アプリが応答するのは、動かしている機械と、`--tailscale` をつけたときの自分の [Tailscale](https://tailscale.com/) の機器だけです。
ユーザーアカウントがないので、インターネットには公開しないでください。

```bash
app/run.sh --tailscale      # http://<この機械の Tailscale の IP>:8766 でも開けます
```

iPhone で通知を受けるには、HTTPS とホーム画面への追加が要ります。Tailscale で、tailnet の中だけの HTTPS のアドレスを作れます。

```bash
tailscale serve --bg --https=8443 http://127.0.0.1:8766
export PUBLIC_ORIGIN=https://<機械名>.<tailnet>.ts.net:8443
app/run.sh --tailscale
```

tailnet で MagicDNS と HTTPS 証明書を有効にしておく必要があります。Tailscale の管理画面の DNS で設定します。
アドレスは `tailscale serve status` で確かめられます。`PUBLIC_ORIGIN` はそのアドレスと完全に同じにしてください。違うと、
そのアドレスからの操作をアプリが受け付けません。
Safari でそのアドレスを開き、共有からホーム画面に追加します。ホーム画面から開き、アプリの中のボタンで通知をオンにしてください。合言葉も足すときは `APP_PASS` を設定します。

## 常に動かしておく（macOS）

先に一度 `app/run.sh` を手で起動し、`~/.trading-app` と最初のスキルのダウンロードを済ませておきます。そのうえで、キーと設定を
起動スクリプトにまとめ、launchd でログイン時に起動し、止まったら立ち上げ直すようにします。

キーは権限 600 の `~/.trading-app/secrets.env` に、1行に1つ `KEY=value` の形で書きます。

```bash
OPENCODE_API_KEY=...
FMP_API_KEY=...
TAVILY_API_KEY=...
```

`~/.trading-app/start.sh` を権限 700 で作ります。パスは、このリポジトリを clone した場所に合わせてください。

```bash
#!/bin/bash
set -euo pipefail
set -a; . "$HOME/.trading-app/secrets.env"; set +a
export PUBLIC_ORIGIN=https://<機械名>.<tailnet>.ts.net:8443
exec "$HOME/hermes-trading-agent/app/run.sh" --tailscale
```

`~/Library/LaunchAgents/com.example.trading-app.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.example.trading-app</string>
  <key>ProgramArguments</key><array><string>/bin/bash</string><string>/Users/YOU/.trading-app/start.sh</string></array>
  <key>EnvironmentVariables</key><dict>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>LANG</key><string>en_US.UTF-8</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
  <key>StandardOutPath</key><string>/Users/YOU/.trading-app/server.log</string>
  <key>StandardErrorPath</key><string>/Users/YOU/.trading-app/server.log</string>
</dict></plist>
```

```bash
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.example.trading-app.plist
launchctl kickstart -k gui/$(id -u)/com.example.trading-app     # 更新した後の再起動
```

launchd はシェルの設定を読まないので、`PATH` に `tailscale` のあるフォルダを入れてください。Linux では、同じ起動スクリプトを
systemd のユーザーサービスで動かせば同じことができます。こちらはまだ試していません。

## 設定

| 変数 | 既定 | 意味 |
|---|---|---|
| `TRADING_APP_HOME` | `~/.trading-app` | データを置く場所 |
| `HERMES_SRC` | `~/.hermes/hermes-agent` | 動かす Hermes のチェックアウト |
| `PORT`, `HERMES_PORT` | `8766`, `8653` | ウェブアプリと、その Hermes のポート。2つ目を並べて動かすときは、両方を変え、`TRADING_APP_HOME` も別にします |
| `PUBLIC_ORIGIN` | なし | スマホが使う HTTPS のアドレス。通知に要ります |
| `APP_PASS` | なし | アプリの前に置く合言葉 |
| `APP_SCHEDULER` | オフ | `1` にすると、平日に寄り付き前メモと引け後メモを AI がチャットに送ります。ニューヨーク時間9時と18時から始まる3時間の枠で、相場メモが最初に書かれたときに送ります |
| `APP_VISION_MODEL` | `glm-5.3-flash` | 添付の画像を読む OpenCode のモデル |
| `CHAT` | `1` | `0` にするとチャットなしで起動します。Hermes もモデルも呼びません |
| `APP_CHECKS` | オフ | `1` にすると「振り返り > チェック」（集中度と Lab の結果）を表示します。中身は架空の SYN- 銘柄による例の1週間で、自分の口座ではありません。まだ試している途中の機能です |

## チャットでのスキルの実行

AI がスキルを探し、SKILL.md を読んで、スクリプトを実行します。スキルが動かせるのは自分のスクリプトだけで、
`~/.trading-app/skill-runs` の下の新しいフォルダの中で、FMP と FinViz のキーだけを持って動きます。別の AI を起動するスキルは
対象外です。15秒ほどで終わらない実行は裏で続き、終わるとチャットに結果が届きます。30分で止まります。すぐにスキルを更新するときは `app/update_skills.sh` を
実行します。

## Failed Rally の10案を一括検証する

1. 「相談」で **Failed Rally でバックテストしてみて** と送るか、**Failed Rally** を押します。
   対象銘柄数、期間、価格の取得元、費用を確認し、**10案を一括検証** を押すと取得が始まります。
   適用されるのは条件表の設定だけです。スクリーナー単独の依頼では従来どおり候補一覧を返します。
2. 実行中も会話を続けられます。チャットのカードか直近50件の検証履歴から結果を開けます。
   途中で停止しても、計算済みの案は残ります。
3. 「比較表」で最大4案を選ぶと、同じ日付の資産額とドローダウンを上下のチャートで確認できます。
   凡例で主表示を切り替えると、各案の取引履歴、最大下落の期間、保存できるHTMLレポートを確認できます。
   横長の画面では境界をドラッグして幅を変え、スマホでは結果と相談を切り替えます。
4. 入力欄に「参照中」と表示されている間は、選んだ案の条件と実測値の要約を質問と一緒にモデルへ送ります。
   **×** で参照を外せます。日次推移、取引履歴、入力データはサーバーの `TRADING_APP_HOME` 配下の
   `market.db` と `rally-runs/` に保存します。

どちらの取得元でも外部スキル `failed-rally-screener` と専用の Python 環境が必要です。
`app/update_skills.sh` で更新できます。FMP には `FMP_API_KEY` が必要で、利用料が発生する場合があります。
10案でデータ取得を共有しますが、銘柄ごとに複数回の通信が発生することがあります。
オフラインでの検証には、サーバーの `~/.trading-app/failed-rally-prices.csv` を使います。
`TRADING_APP_HOME` を変更した場合はその直下に置きます。チャットの添付ファイルは使いません。
UTF-8 の `symbol,date,open,high,low,close` 形式で、日付は YYYY-MM-DD、四本値は分割・配当調整済みに揃えます。
SPY は開始前140営業日以上から最終取引日まで欠損なく含めてください。除外銘柄はレポートで確認できます。

仮説は「反発失敗後にも下落が続く」です。過熱条件を満たす確定シグナルのうち、FR-01〜05 は日足、
FR-06〜10 は週足を使い、それぞれ順に3、5、10、15、20営業日保有します。確定後の次の寄りで売建し、
保有日数後の寄りで決済します。期末の残りは終値で清算します。初期資金は各案10万ドル、1銘柄に前日純資産の
10%を配分し、同時8銘柄まで、同日の候補はティッカー順です。初期設定は売買費用が片道5bp、
貸株料が売建額の年3%（実日数÷365）です。資産額には日々の含み損益も反映します。
費用控除後の平均損益率が正でなければ仮説を見直します。

スキルに付属する固定の銘柄一覧と、期末までのデータ有無による除外で結果に偏りが生じます。
貸株の可否や追証は考慮していません。採用の判断前には未使用期間で検証してください。発注機能はありません。

## 更新する

```bash
git pull
app/run.sh            # または: launchctl kickstart -k gui/$(id -u)/com.example.trading-app
```

`~/.trading-app` のデータはそのまま残ります。

## うまく動かないとき

- ウェブアプリのログは、ターミナルか、launchd なら `~/.trading-app/server.log` です。Hermes のログは
  `~/.trading-app/hermes.log` です。
- スキルのダウンロードに失敗すると、`run.sh` はその旨を表示して、スキルなしか前の版のまま起動します。
  `app/update_skills.sh` でやり直せます。

## 制限

- 1つのインストールを使うのは1人です。ユーザーアカウントはなく、ページを開ける人は全員、同じチャットと履歴を共有します。
  何人もが使う公開版には、まずアカウントとユーザーごとのデータの分離が要ります。
- AI は間違えることがあります。数字はツールから日付つきで出しますが、判断に使う前に大事な点は確かめてください。
- モデル、FMP、Tavily の利用料は、それぞれのキーの持ち主にかかります。
