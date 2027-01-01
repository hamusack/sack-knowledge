# meeting-signal-logger

meeting-signal-logger は、ふだんの通話で各アプリがいつマイクを使うかを調べる macOS 用コマンドです。
ログには、プロセスの入出力状態、既定の音声デバイスと接続方式、前面アプリ、対象アプリの起動と終了、スリープと復帰、30 秒ごとの稼働記録、手動の注釈を残します。
音声や画面、ブラウザーのタブは取得せず、権限の許可を求めたり、ログを外部に送信したりすることもありません。

## 導入方法

macOS 26 以降と Swift 6.2 以降を含む Xcode Command Line Tools を用意し、リポジトリのルートで次を実行します。

```sh
cd meeting-recorder/mac
swift build -c release
.build/release/meeting-signal-logger run
```

既定の保存先は `~/Library/Application Support/meeting-signal-logger/signals.jsonl` で、変更する場合は `run`、`mark`、`summary` のすべてに同じ `--log PATH` を指定します。
デバイス名は通常記録せず、名前が必要な計測では `run --device-names` を使います。

## 使用方法

```sh
cd meeting-recorder/mac
.build/release/meeting-signal-logger mark 'joined Meet in Chrome'
.build/release/meeting-signal-logger mark 'muted'
.build/release/meeting-signal-logger mark 'unmuted'
.build/release/meeting-signal-logger mark 'left'
.build/release/meeting-signal-logger summary
```

数日間、別のターミナルで通話の操作を `mark` に残し、Google Meet、Microsoft Teams、Discord のブラウザー版とデスクトップ版（提供されている場合）を、Bluetooth ヘッドセットの有無も変えて比べます。
`summary` はアプリごとのマイク使用区間を秒数で表示し、スリープやログ末尾で終了を確認できなかった区間には `(incomplete)` を付けます。
Chrome で参加した Meet のマイク使用は Chrome として集計されるため、ログの注釈とアプリの入出力状態を時刻で照合します。
起動と終了は Teams、Discord、主なブラウザーを記録し、マイク使用は取得できたすべての音声プロセスを記録します。
