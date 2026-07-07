# rotating-gzip-logger

サイズベースのログローテーション + gzip 圧縮を行う、単一ファイルの Python ロギングユーティリティです。標準ライブラリのみで動作し、依存パッケージはありません。

```python
from rotating_gzip_logger import setup_logger

logger = setup_logger("myapp", log_file="logs/app.log")
logger.info("アプリケーション開始")
```

```
2026-07-07T12:34:56.789+09:00 [INFO    ] myapp (main.py:4) - アプリケーション開始
```

ログが 10MB を超えると自動的にローテーションされ、古い世代は `app.log.1.gz`, `app.log.2.gz` ... として gzip 圧縮で保持されます(無圧縮の約 1/40 のサイズ)。

## 特徴

- **ローテーション + gzip 圧縮**: 指定サイズ超過で自動ローテーションし、古い世代を圧縮保存。世代数を超えた分は自動削除
- **ISO 8601 タイムスタンプ**: タイムゾーンオフセット付き(例 `2026-07-07T12:34:56.789+09:00`)。`datetime.fromisoformat()` や GNU `date -d` でそのままパース可能。`utc=True` で UTC 記録にも切替可
- **JSON Lines 対応**: `json_format=True` で 1行=1レコードの JSON 出力。例外のスタックトレースも改行エスケープされて必ず 1 行に収まるため、`jq` や pandas での機械処理が確実
- **ファイル / コンソールの個別レベル設定**: 「ファイルには DEBUG まで全部、コンソールには WARNING 以上だけ」のような出し分けが可能
- **環境変数によるレベル上書き**: `env_var` を指定しておけば、再デプロイなしで障害調査モード(コンソール DEBUG 表示など)に入れる
- **安全側の設計**: ログが無限成長する設定(`backup_count=0` + ローテーションあり)や不明なレベル文字列は、起動時に `ValueError` で即座に検出

## 動作要件

- Python 3.10 以上(型ヒントに `str | Path` 記法を使用)
- 依存パッケージなし(標準ライブラリのみ)
- Linux / macOS を想定(Windows の制約は後述)

## インストール

PyPI には登録していません。`rotating_gzip_logger.py` を自分のプロジェクトにコピーして使ってください。

```bash
curl -O https://raw.githubusercontent.com/pikata365/rotating-gzip-logger/main/rotating_gzip_logger.py
```

## 使い方

### 基本

```python
from rotating_gzip_logger import setup_logger

logger = setup_logger("myapp", log_file="logs/app.log")

logger.debug("詳細な変数の中身など (デフォルトではファイルのみ)")
logger.info("正常系の動作記録 (ファイルとコンソール両方)")
logger.warning("想定外だが継続可能な事象")
logger.error("処理が失敗した")
```

### レベルの出し分け(実運用で最も便利な形)

```python
logger = setup_logger(
    "myapp",
    log_file="logs/app.log",
    file_level="DEBUG",      # ファイルには調査用に全部残す
    console_level="WARNING", # コンソールには重要なものだけ
)
```

レベルは `logging.DEBUG` のような int と `"DEBUG"` のような文字列(大文字小文字不問)の両方を受け付けます。

### 環境変数で調査モードに入る

```python
logger = setup_logger(
    "myapp",
    log_file="logs/app.log",
    console_level="WARNING",
    env_var="MYAPP_LOG_LEVEL",  # この環境変数があればコンソールレベルを上書き
)
```

```bash
MYAPP_LOG_LEVEL=DEBUG python main.py   # コード変更なしで DEBUG 表示に
```

ファイル側のレベルは影響を受けません(常設の記録のため)。

### JSON Lines 形式(機械処理向け)

```python
logger = setup_logger("myapp", log_file="logs/app.log", json_format=True)
logger.info("処理開始 (ユーザーID=%s)", 42)
```

```json
{"timestamp": "2026-07-07T12:34:56.789+09:00", "level": "INFO", "logger": "myapp", "file": "main.py", "line": 3, "message": "処理開始 (ユーザーID=42)"}
```

```bash
# jq でのフィルタ
jq -r 'select(.level=="ERROR") | .message' logs/app.log
```

```python
# pandas での読み込み
import pandas as pd
df = pd.read_json("logs/app.log", lines=True)
```

### 複数モジュールでの共有

`setup_logger` は同名ロガーを二重設定しないため、各モジュールで同じ名前を指定すれば同じロガーが返ります。

```python
# main.py
logger = setup_logger("myapp", log_file="logs/app.log")

# sub_module.py
logger = setup_logger("myapp")  # 設定済みなので同じものが返る
```

**注意**: 2 回目以降の呼び出しでは初回の設定が維持され、引数はすべて無視されます。モジュールごとに出所を区別したい場合は `"myapp.db"` のような階層名を使う運用が一般的です。

### その他のデモ

`python rotating_gzip_logger.py` を実行すると、ローテーションの実演やタイムスタンプのパース例を含む全 14 パターンのデモが動きます。詳細はファイル末尾の `if __name__ == "__main__":` ブロックを参照してください。

## `setup_logger()` の引数

| 引数 | デフォルト | 説明 |
|---|---|---|
| `name` | (必須) | ロガー名。通常は `__name__` |
| `log_file` | `"logs/app.log"` | ログファイルのパス(ディレクトリは自動作成) |
| `max_bytes` | `10 * 1024 * 1024` | このサイズ超過でローテーション。`0` でローテーション無効 |
| `backup_count` | `5` | 保持する圧縮ログの世代数。ローテーション有効時は 1 以上必須 |
| `file_enabled` | `True` | ファイル出力の有効化 |
| `console_enabled` | `True` | コンソール出力の有効化(出力先は stderr) |
| `file_level` | `logging.DEBUG` | ファイル出力のレベル(int または文字列) |
| `console_level` | `logging.INFO` | コンソール出力のレベル(int または文字列) |
| `utc` | `False` | `True` でタイムスタンプを UTC 記録(複数サーバーの突き合わせに推奨) |
| `json_format` | `False` | `True` で JSON Lines 形式 |
| `delay` | `False` | `True` で初回ログまでファイルを作成しない |
| `env_var` | `None` | 環境変数名を指定すると、その値でコンソールレベルを上書き |

## ログのパース

### テキスト形式

タイムスタンプは行頭の 1 トークン目(空白区切り)です。

```python
from datetime import datetime
token = line.split(" ", 1)[0]
dt = datetime.fromisoformat(token)  # タイムゾーン付き datetime
```

```bash
awk '{print $1}' logs/app.log            # タイムスタンプ列の抽出
date -d "2026-07-07T12:34:56.789+09:00" +%s   # エポック秒に変換 (GNU date)
```

**複数行レコードについて**: `logger.exception()` のスタックトレースは複数行にまたがります。「行頭がタイムスタンプ(数字 4 桁)で始まらない行は直前レコードの継続行」として扱ってください。

```bash
grep -cE '^[0-9]{4}-' logs/app.log   # 正確なレコード数のカウント
```

複数行を避けたい場合は `json_format=True` を使ってください(例外込みで必ず 1 行 = 1 レコード)。

### 圧縮された過去ログ

```bash
zcat logs/app.log.1.gz | less
```

```python
import gzip
with gzip.open("logs/app.log.1.gz", "rt", encoding="utf-8") as f:
    for line in f:
        ...
```

## 既知の制約

- **圧縮は同期処理**: ローテーション時の gzip 圧縮はハンドラのロックを保持したまま実行されるため、圧縮中はそのロガーへのログ出力(全スレッド)がブロックされます。極端に高スループットな用途では `max_bytes` を小さくするなどの調整を検討してください
- **マルチプロセス非対応**: 標準の `RotatingFileHandler` と同様、複数プロセスから同一ファイルへの書き込みは想定していません(`QueueHandler` 等を併用してください)
- **Windows**: 別プロセスがログファイルを開いていると、ローテーション時のリネーム・削除が失敗することがあります
- **コンソール出力は stderr**: プログラム本来の出力(stdout)をパイプ処理する際にログが混ざらないための意図的な仕様です
- **無圧縮バックアップとの非互換**: 素の `RotatingFileHandler` から移行した場合、既存の `app.log.1`(無圧縮)は世代管理の対象外として放置されます。不要なら手動で削除してください

## テスト

```bash
pip install pytest
pytest test_rotating_gzip_logger.py -v
```

ローテーション世代管理、圧縮失敗時のクリーンアップ、タイムスタンプのパース可能性、JSON Lines の 1行=1レコード保証、設定バリデーションなど 25 件のテストを含みます。タイムゾーン非依存です。

## 実装メモ(なぜこの作りなのか)

- **`doRollover` をオーバーライドしない**: `RotatingFileHandler` が公式に用意している拡張ポイント `namer` / `rotator` のみで圧縮を実現しています。親クラスのロジックを再実装すると Python 側の将来の修正に追従できなくなるためです
- **フォーマッタを自作している理由**: 標準の `Formatter` は `time.localtime()` ベースのため、`datefmt` に `%z` を書いてもコロンなしの `+0900` になり、Python 3.10 の `fromisoformat()` でパースできません。そのため `formatTime` を datetime ベースで差し替えています
- **圧縮のアトミック性**: 一時ファイル(`.tmp`)に圧縮してからリネームするため、圧縮途中の例外で壊れた `.gz` が残りません

詳細は各クラス・関数の docstring を参照してください。

## ライセンス

[MIT License](LICENSE)
