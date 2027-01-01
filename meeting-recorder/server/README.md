# 録音の受け取り

Python 3.11 以降の Linux で動きます。サーバーは、受信した各ファイルのサイズと SHA-256 を照合し、そろった録音を録音 ID ごとに一度だけ保存します。受け取りが済むと受領記録を書きます。

`config.example.toml` を `config.toml` にコピーし、運用環境のパスを指定します。4 つのディレクトリはリポジトリと共有フォルダーの外に用意し、録音の保存先には実行ユーザーだけがアクセスできるようにします。受信先と保存先は同じファイルシステムに置きます。

| 設定 | 内容 |
| --- | --- |
| `intake` | 受信先。録音 ID ごとのディレクトリへファイルを送り、最後に `manifest.json` を配置します。 |
| `store` | 保存先。録音 ID ごとのディレクトリに原本と `state.json` を置きます。 |
| `receipts` | 録音 ID ごとの受領記録と、空き容量を示す `status.json` を置きます。 |
| `tombstones` | 削除した録音の ID と削除日時を残します。 |

`meeting-recorder/server/` から実行します。

```sh
python3 -m meeting_intake --config config.toml scan
python3 -m meeting_intake --config config.toml status
python3 -m meeting_intake --config config.toml delete <録音ID>
```

`scan` は受信先を一度確認し、失敗した録音と理由を標準エラーに出します。`status` は保存先の現在の空き容量を表示します。既定では 50 GiB 未満で警告、20 GiB 未満で新規受け取りを停止します。`delete` は保存済みの録音と状態、受領記録を削除します。

音声のデコード、文字起こし、話者分離、要約、転送設定、定期実行は今後の範囲です。送信順と受領記録の形式は [受け取りの契約](../contract/README.md) を参照してください。
