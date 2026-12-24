# sack-knowledge

個人活動のナレッジ基盤を置くプロジェクトです。副業と個人活動のメール、会議、予定、Discordの記録をローカルへ集約し、Agent Hubと将来のAI秘書が同じ窓口から検索します。本業のデータは取り込みません。

Discordの既存DBからSQLiteに発言を取り込み、CLIとMCPで検索、取得、集計できます。

## Discordの同期と検索を始める

リポジトリのルートで次のコマンドを実行します。設定をコピーしたら、`local/config.toml`に読み取り専用の接続情報、パスワードファイルのパス、取り込むGuildのIDを記入します。

同期を実行するには、ホストのDockerを操作でき、コンテナのアドレスのTCPポート5432に接続できる必要があります。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -e .
mkdir -p local
cp config.example.toml local/config.toml
.venv/bin/python -m sack_knowledge sync discord
.venv/bin/python -m sack_knowledge search --target body '<検索語>'
```

MCPクライアントには、作業ディレクトリをリポジトリのルートに設定し、起動コマンドとして`.venv/bin/python -m sack_knowledge mcp`を指定します。

`.venv/bin/python -m sack_knowledge refresh`で、設定済みの取得元を同期し、埋め込み待ちのまとまりを処理します。終了コードは、成功、削除保留、別の実行が進行中の場合は0、処理に失敗した場合は1です。失敗は同期の状態に記録し、次の実行でやり直します。

`python3 scripts/install_systemd.py`でユーザー用のタイマーを登録します。同期は15分ごと、バックアップは1日1回の予定時刻から、少しずらして実行します。登録を解除するコマンドは`python3 scripts/uninstall_systemd.py`です。

## Obsidian local search

In your trusted `local/config.toml`, add the `[obsidian]` settings from
`config.example.toml`. Set the absolute vault path and list only subfolders
approved for import. Sync recursively reads UTF-8 Markdown in those folders,
skipping hidden entries and symlinks. Keep the config, database, and backups
private.

```sh
.venv/bin/python -m sack_knowledge sync obsidian
.venv/bin/python -m sack_knowledge search --target body --source obsidian 'search term'
```

Sync runs on demand. After changing the folder list, run it again to withdraw
notes from removed folders, including when `folders = []`. Withdrawal takes
effect even if the remaining folders cannot be scanned. The database retains
withdrawn records, but queries cannot return them. A failed scan preserves
previously indexed notes in folders that remain allowed. If you delete an
allowlisted folder from disk, remove it from the list and run sync.

## Plaud transcript search

In `local/config.toml`, set `[plaud].recording_ids` to the exact recording IDs
approved for local import. The default is empty. Use an authorized Plaud CLI
on `PATH` and store the config, database and backups in owner-only directories.

```sh
.venv/bin/python -m sack_knowledge sync plaud
.venv/bin/python -m sack_knowledge search --target body --source plaud 'search term'
```

This manual sync fetches only transcripts for the listed IDs using the CLI
0.3.15 output format. Run from the repository root. The CLI writes into a
fresh private temporary directory under `local/`, removed after each fetch.
Missing or empty output leaves the previous transcript available locally.
Local search uses chunks of up to 2,400 characters
with a hashed recording reference and character offsets. Recording dates
are unknown, so date filters skip these transcripts. A search phrase spanning
two chunks may be missed. Each CLI call has a 60-second timeout and an 8 MiB
limit on imported output. The recording ID is visible to local process monitors
while the CLI runs. The sync skips discovery and audio. Transcripts stay out of
external profiles, embeddings and search evaluation.

Optionally map a recording to a Calendar record for the same meeting in
`[plaud.calendar_records]`. Use the account alias, concrete Calendar ID and
Calendar source event ID shown in the example config. The Calendar record
must already be imported and allowed by both the current config and stored
Calendar permissions. The link uses a shared event without copying Calendar
metadata into the transcript. Run Plaud sync after editing links or permissions.

Run sync after changing the recording list, including `recording_ids = []`.
Withdrawal hides the old chunks before any CLI call. Previous content for
still-allowed IDs survives a failed fetch. An overlapping Plaud sync or a
change to a mapped Calendar record or permission can cancel the pending import.
The database retains withdrawn data.

## 公開する範囲

このリポジトリは公開します。置くものは設計、コード、設定の見本です。次の3つは`local/`に置き、`.gitignore`でGitの管理から外します。

- 設定ファイル。対象のアカウント、接続先、NAS上の保存場所を書きます。
- 原本のファイルとDBのファイル。
- この環境の確認結果を書いた`local/environment.md`。

`local/`はGitに入らないため、バックアップの対象に含めます。

## 要件

ユーザーが2026-11-22に示した要件は次の4点です。

- 取り込んだ記録は基本的にすべて検索できる。
- 検索が速い。
- データ量が増え続けても使える。利用期間は10年を想定する。
- 検索時にAIが消費するトークンを最小にする。

## 保存の構成

1. 原本。取得元から受け取った内容を、取得元と年月で分けたファイルへそのまま保存します。取得元の名前、取得元でのID、アカウント、取得日時、内容のハッシュを付けます。添付ファイルと録音は実体を別の保存先へ置き、場所とハッシュだけを記録します。
2. 検索用の表。メール、発言、予定、録音の1件を1行にします。列は種別、日時、題名、参加者、スレッドや親子の関係、活動区分、削除済みかどうか、原本への参照です。本文は全文検索とベクトル検索の両方で引き、2つの順位を合成します。
3. つながりの表。人物、案件、出来事を別の表で管理し、各行から参照します。同一人物の複数の名前や、同じ会議の予定と録音は、対応を表に記録します。取得元にある送信者、宛先、参加者、スレッドから作り、AIによる抽出は使いません。
4. AI抽出情報。スレッド、会議、日ごとの要約と、人物や案件ごとの短い概要が該当します。根拠にした行のID、使ったモデル、生成日時を必ず持たせます。原本が更新または削除された場合は、対応する抽出情報を無効にして作り直します。

2から4は原本から作り直せる状態を保ちます。DBや検索方式を後から変える場合も、原本は変更しません。

## 表の定義

検索用の表、つながりの表、AI抽出情報を次の表に分けます。列の型と索引は、DBを決める段階で定めます。

| 表 | 1行の単位 | 主な列 |
|---|---|---|
| 記録 | メール1通、発言1件、予定1件、録音1件 | 取得元、アカウント、取得元でのID、種別、発生日時、取得日時、題名、本文、活動区分、削除済みかどうか、原本への参照 |
| まとまり | 検索と埋め込みの単位 | 含む記録のID、開始日時と終了日時、検索用の本文、埋め込み、埋め込みモデル |
| 人物 | 1人 | 表示名、メモ |
| 人物の別名 | 取得元での1つの名前 | 取得元、取得元でのIDまたはアドレス、人物 |
| 案件 | 1つの案件や活動 | 名前、活動区分 |
| 案件の割り当て規則 | 1つの規則 | 取得元、対象（チャンネル、ラベル、カレンダー、相手のドメイン）、案件 |
| 出来事 | 1回の会議や催し | 開始日時、終了日時、題名 |
| 記録と人物 | 記録と人物の1つの組 | 役割（送信者、宛先、参加者、メンション先） |
| 記録どうしの関係 | 記録2件の1つの組 | 関係の種類（返信、同じスレッド、同じ出来事） |
| AI抽出情報 | 要約または概要1件 | 対象の種類とID、本文、根拠にした記録のID、モデル、生成日時、状態（有効、無効、確認待ち） |
| 修正の記録 | 人が直した規則1件 | 日付、対象（要約、概要）、規則の本文 |
| 同期の状態 | 取得元とアカウントの1つの組 | 差分用のトークン、最後に成功した日時、最後のエラー |
| 許可リスト | 取り込む対象1件 | 取得元、対象、ローカル保存の可否、外部AIへの送信の可否 |

まとまりは取得元ごとに作り方を変えます。メールは引用と署名を除いた1通、Discordは同じチャンネルで時刻が近い発言の並び、録音は一定の長さで区切った文字起こしを1つのまとまりにします。Discordの発言は平均38文字で、1件ずつ埋め込むには短いため、発言の並びを単位にします。

日時は、出来事が起きた日時と、基盤が取得した日時を別の列に持ちます。保存はUTCにそろえ、予定は元のタイムゾーンも記録します。

人物の別名と案件の割り当て規則は人が管理します。AIは候補を出すだけにし、表への反映は人が決めます。

## グラフDBを最初に採用しない理由

2026-11-22の調査では、グラフ型の検索は複数の事実をたどる質問と全体を問う質問で有利でした。単純な事実の検索では、標準の検索を下回る報告がありました。多くの方式は取り込みのたびに本文をAIへ読ませます。この基盤への質問は、日時、人物、案件で絞る検索が中心になる見込みです。

履歴が長くなるとグラフ型が有利になるという2026年7月の報告が1件あります。著者1人の未再現の結果ですが、10年の利用では無視しません。つながりの表と出典を最初から持ち、グラフ層を後から重ねられる構成にします。

グラフ層を追加する条件は、複数年にまたがる傾向の質問や何段もたどる質問が繰り返し必要になることです。追加する方式の候補は2つあります。取り込み時にAIを使わない方式と、文書の削除結果が再構築と一致する方式です。

## 取り込みの規則

- 取り込む対象は許可リストで指定します。単位はアカウント、ラベル、カレンダー、Guild、フォルダです。リストにない対象は原本にも保存しません。
- 仕事と私用が混在するアカウントは、ラベル、相手のドメイン、カレンダー単位で選別します。判定できない項目は保留区画へ置き、検索対象から外します。
- 重複は、取得元、アカウント、取得元でのIDの組で判定します。
- 削除された項目は削除済みとして記録し、検索結果とAI抽出情報から外します。
- メールは返信に含まれる過去の引用と署名を検索対象から外します。

## 対象のGoogleアカウント

GmailとGoogleカレンダーの対象は4つのアカウントです。アドレスは`local/environment.md`に記録し、実装後は設定ファイルで指定します。

4つのアカウントに本業の内容は混ざっていません。ラベルとカレンダーはすべて取り込みます。どちらもユーザーが2026-11-23に答えた内容です。

## バックアップ

バックアップの保存先はNASです。対象は`local/`の全体で、原本のファイル、DBのファイル、設定ファイルを含みます。

検索用の表、埋め込み、AI抽出情報は原本から作り直せます。人物、人物の別名、案件、案件の割り当て規則、修正の記録、許可リストは人が管理する表で、原本から作り直せません。この6つの表を失わないために、DBのファイルも保存します。

Discordの発言の原本は既存の収集BotのPostgreSQLにあり、この基盤のバックアップには含めません。

NAS上の保存先は`local/config.toml`で指定します。保存するSQLiteは、オンラインバックアップで作ったコピーです。resticで暗号化し、稼働中のDBファイル、一時ファイル、モデルのキャッシュを除外します。バックアップは毎日実行し、日次7世代、週次4世代、月次12世代を保持します。

初回は`.venv/bin/python -m sack_knowledge backup --init`で保存先を初期化します。復元には、このとき作るパスワードファイルが必要です。バックアップ先とは別の場所に、そのファイルのコピーを保管してください。

手動で保存するには`.venv/bin/python -m sack_knowledge backup`を実行します。`backup --verify`は最新のバックアップを一時ディレクトリに復元し、SQLiteの整合性を確認してから、記録数とまとまり数を稼働中のDBと比較します。件数が異なる場合の終了コードは1です。

## 取得元ごとの差分同期

| 取得元 | 方法 | 状態 |
|---|---|---|
| Discord | 既存の収集BotのPostgreSQLを読み取り専用で参照する。DBは作り直さない。 | 稼働中。2026-11-23に確認。 |
| Gmail | `history.list`に保存済みの`historyId`を渡して差分を取る。404が返ったら全件同期へ戻す。 | アカウントは4つに確定。ラベルはすべて対象。 |
| Googleカレンダー | `syncToken`で差分を取る。410が返ったら保存分を消して全件同期する。`cancelled`の予定は削除として扱う。 | アカウントは4つに確定。カレンダーはすべて対象。 |
| Plaud | Plaud CLIで文字起こしを取得する。 | 対象範囲未確定。 |
| Obsidian | ファイルのハッシュと更新日時で差分を判定する。 | 対象フォルダ未確定。 |

[Local Gmail sync and storage](docs/gmail-sync.md)

[Optional Google desktop enrollment and manual Gmail and Calendar sync](docs/google-readers.md)

GmailとGoogleカレンダーの方法は、Googleの公式ガイド[Synchronize clients with Gmail](https://developers.google.com/workspace/gmail/api/guides/sync)と[Events: list](https://developers.google.com/workspace/calendar/api/v3/reference/events/list)に従います。

## Discordの既存DB

Discordの発言はすでに動いている収集BotのPostgreSQLから読み取ります。2026-11-23に、このDBを読み取りだけで確認しました。発言の本文は読んでいません。接続先、表の名前、件数の内訳は`local/environment.md`に記録しています。設計に使った結果は次の4点です。

- 発言は約5.5万件で、1件の平均は38文字です。
- 増え方は年に約2.2万件、約80万文字です。同じ増え方が続くと10年で約22万件になり、1つのファイルのDBで扱える量です。
- 削除された発言は発言の表から行ごと消えます。Botが持つ削除の記録は、最後の記録が2026-10-06です。
- Botが持つ検索用のデータは、最後の更新成功が2026-10-06です。

この結果から、次の方針にします。

- 削除は、基盤が持つ発言のIDとBotの表にあるIDを同期のたびに比べて検出します。Botの削除の記録は2026-10-06より後の削除を記録しているかを確認できていません。
- Botの検索用のデータは使いません。まとまりと埋め込みは発言の表から基盤の側で作ります。
- 読み取り専用のロールと接続の経路はBotの側の変更になるため、ユーザーの許可を得てから決めます。

## AIからの窓口

検索と取得は1つの読み取り専用の窓口にまとめます。トークンを抑えるため、窓口は次の規則を守ります。

- 道具は検索、取得、集計の3つまでにし、説明文を短くします。
- 検索は、ID、日時、人物、題名、100文字程度の抜粋を最大10件返します。本文はIDを指定した取得でだけ返します。
- 1回の応答の文字数に上限を設けます。上限を超えた分は、続きがあることだけを返します。
- 期間、人物、案件での絞り込みと、件数や一覧の集計はDBで処理し、結果だけを返します。
- 検索はまず要約と概要を対象にし、必要な場合だけ本文を対象にします。
- 順位の合成と並べ替えはローカルで処理し、AIを使いません。
- 返す項目には、取得元、ID、日時、原本への参照を必ず付けます。

外部AIへ送る内容は、質問ごとに窓口が取り出した分に限ります。原本や表をまとめて送ることはしません。この方針はユーザーが2026-11-23に決めました。ローカルへの保存許可と外部AIへの送信許可は別に設定します。DiscordではGuildごとに設定し、送信許可を省いたGuildの記録は外部AIに送りません。

### 道具の仕様

| 道具 | 受け取るもの | 返すもの |
|---|---|---|
| 検索 | 検索語、期間、人物、案件、取得元、対象（要約か本文）、続きの位置 | 該当件数、最大10件の項目、続きの有無 |
| 取得 | 記録またはまとまりのID（最大5件）、前後に付ける記録の数 | 本文、取得元、日時、原本への参照 |
| 集計 | 集計の軸（月、人物、案件、取得元）、期間などの絞り込み | 最大50行の件数の表 |

応答の上限の初期値は、検索が2,000文字、取得が6,000文字、集計が2,000文字です。窓口は呼び出しごとに道具の名前、返した文字数、応答時間、プロファイル名、外部AIを使うかどうかを記録します。本文と検索語は記録しません。上限はこの記録を見て調整します。

接続方法はMCPを第一候補にします。窓口は呼び出しを受けて結果を返すだけで、基盤の側から利用側へデータを送りません。利用側の仕組みはこの設計の対象外です。

MCPとCLIの検索・取得・集計は、起動時に`--profile`で外部AIを使うかどうかを指定できます。省略時の既定は、MCPが外部AI用、CLIがローカル用です。未定義の名前も外部AI用として扱います。この指定は、プロセスを起動する人による申告で、認証の機能はありません。

外部AI用のプロファイルでは、送信が許可された記録だけを検索・取得・集計の対象にします。まとまりを返すには、中の全記録に送信許可が必要です。同期が済むと、すでに起動している窓口も変更後の許可を参照します。検索方式の比較はローカル用です。

## AI抽出情報の検査と修正の記録

[Local summary and overview API](docs/summaries.md)

2026年9月の記事[300 AGENTS, ONE GRAPH, AND A LOOP THAT EDITS THE LOOP](https://x.com/Mr_Buzzoni/status/2096128417108287566)から、運用の規則を4つ取り入れます。記事は著者1人の経験談で、測定値を示していません。そのため、費用が小さく、後から外せる規則だけを選びました。

- 要約と概要は決まった形式で受け取ります。項目は対象のID、本文、根拠にした記録のIDです。形式に合わない出力は保存しません。
- 保存の前に、AIを使わないスクリプトで検査します。検査する点は3つあります。根拠にした記録のIDが実在すること、削除済みの記録を根拠にしていないこと、文字数が上限に収まることです。検査に通らない出力は1回だけ作り直し、2回目も通らない場合は人の確認待ちにします。
- AI抽出情報は状態を持ちます。状態は有効、無効、確認待ちの3つです。作り直す対象は無効のものと未作成のものに限ります。原本が変わっていない対象には、AIを呼びません。
- 人が直した内容は、日付を付けた1行の規則として修正の記録に残します。要約と概要を作るたびに、この記録をAIへ渡します。人物の別名と案件の割り当て規則の修正は、それぞれの表へ反映します。

週に1回、同期のエラー、検査に通らなかった出力、確認待ちの項目を見直します。AIは別名、割り当て規則、修正の記録への変更案を出すだけにし、反映は人が決めます。

記事の内容のうち、次の2つは取り入れません。記事はAIが抽出した関係を信頼度つきでグラフへ加えます。この基盤のつながりの表は、取得元にある項目だけから作ります。また、記事は多数のエージェントを並べて調査します。この基盤の取り込みは取得元との差分同期で足ります。

## 段階的な導入

1. 対象範囲を決める。Googleアカウント、ラベル、カレンダー、外部AIへの送信方針は決定済み。
2. Discordの既存DBを読み取り専用でつなぎ、検索窓口の最小版を作る。この段階で、DBの候補と日本語の検索方式を実データで比べる。
3. Googleカレンダーを許可リスト付きで追加し、予定とDiscordの会話を日時と参加者で関連づける。
4. Gmailを許可リスト付きで追加する。
5. PlaudとObsidianを追加する。
6. 要約と概要を追加する。保存前の検査と修正の記録も同じ段階で入れる。

DBの候補はSQLiteとDuckDBです。どちらも1つのファイルで全文検索とベクトル検索を併用できます。複数の機器から同時に書き込む必要が出た場合は、PostgreSQLへ移します。

第一候補はSQLiteです。同期のたびに少数の行を追加、更新する使い方で、Discordの実測から量も小さいためです。DuckDBは段階2の比較で差が出た場合に選びます。現在の量では、ベクトル検索は全件との比較で足りる見込みです。近似検索の索引は、応答時間が問題になった場合に追加します。

日本語の全文検索は方式を決めていません。SQLiteの3文字単位の方式は3文字未満の語を検索できません。単語で区切る方式と、実データで比べます。埋め込みモデルは日本語の評価セットJMTEBと実データで比べます。

## 検索方式の比べ方

段階2で、ユーザーが実際に尋ねたい質問を30問集め、答えになる記録のIDを付けます。この質問で次の3つを測ります。

- 上位10件に答えの記録が入った質問の割合
- 応答時間
- 1問あたりに返した文字数

比べる方式は3文字単位の全文検索、単語で区切る全文検索、ベクトル検索、全文検索とベクトル検索の合成です。

埋め込みの既定には、Apache 2.0のRuri v3 30mを使います。公開モデルカードのJMTEB検索スコアは、3,700万パラメータの30mが78.08、7,000万パラメータの70mが79.96です。入力の既定の上限はモデルと同じ8,192トークンです。上限を超える入力は分割し、全体から256次元のベクトルを作ります。[モデルカードと評価結果](https://huggingface.co/cl-nagoya/ruri-v3-30m)、[ONNX版](https://huggingface.co/kens24481/ruri-v3-30m-onnx)

`pip install -e '.[search]'`で検索用の依存関係を追加し、`python -m sack_knowledge embed`で埋め込みを作ります。本文検索の既定は3文字単位の全文検索です。`search --mode vector`でベクトル検索、`search --mode hybrid`で順位を合成した検索に切り替えます。比較するには、`local/config.toml`で`evaluation.word_index = true`を設定し、質問を`local/questions.jsonl`に置いて`python -m sack_knowledge eval`を実行します。

## 未決事項

- Discordの読み取り専用ロールの作成と、DBへの接続の経路。
- 検索方式を比べるための30問の質問。
- Discordの範囲と、取り込む期間。
- 常時動かす機器。
- DB、日本語の全文検索方式、埋め込みモデル。

## 禁止事項

本業のデータ、メッセージやメールの本文、秘密値を、このリポジトリの文書、Issue、通常ログへ書きません。

アドレス、アカウント名、接続先、ホスト名、コンテナ名、Guildとチャンネルの名前も、このリポジトリの文書とIssueへ書きません。書く場所は`local/`に限ります。

## 調査の出典

2026-11-22に確認した主な資料です。

- [LazyGraphRAG](https://www.microsoft.com/en-us/research/blog/lazygraphrag/)
- [HippoRAG 2](https://arxiv.org/abs/2502.14802)
- [WildGraphBench](https://arxiv.org/abs/2602.02053)
- [Ground Truth First](https://arxiv.org/abs/2607.21962)
- [Lightfoot](https://arxiv.org/abs/2611.11010)
- [Effective context engineering for AI agents](https://www.anthropic.com/engineering/effective-context-engineering-for-ai-agents)
- [SQLite FTS5](https://www.sqlite.org/fts5.html)
- [Test-driving Lance](https://duckdb.org/2026/05/21/test-driving-lance)
- [JMTEB and JMTEB-lite](https://aclanthology.org/2026.lrec-1.588/)
