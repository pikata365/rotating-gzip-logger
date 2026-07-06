"""
サイズベースのログローテーション + gzip圧縮を行うロギングユーティリティ

特徴:
- 指定サイズ超過でローテーション (RotatingFileHandler)
- ローテーションされた古いログは自動的に gzip 圧縮して保持
- コンソールとファイルの両方に出力(レベルは個別設定可能)
- タイムスタンプは ISO 8601 形式 + タイムゾーンオフセット付き
  (例: 2026-07-07T12:34:56.789+09:00)。Python の
  datetime.fromisoformat() や GNU date -d でそのままパースできる。
- json_format=True で JSON Lines 形式 (1行=1レコードのJSON) にも切替可能。
  jq や pandas での機械処理はこちらが確実。
- ログレベルは int (logging.DEBUG) と文字列 ("DEBUG") の両方を受け付ける
- env_var 引数で「環境変数によるコンソールレベルの上書き」が可能
  (再デプロイなしで障害調査モードに入れる)

使い方:
    from rotating_gzip_logger import setup_logger

    logger = setup_logger("myapp", log_file="logs/app.log")
    logger.info("アプリケーション開始")

テキスト形式ログのパース規則:
- 1レコードは原則1行だが、logger.exception() のスタックトレース等は
  複数行にまたがる。その場合「行頭が数字4桁 (タイムスタンプ) で始まらない
  行は直前レコードの継続行」として扱うこと。
  shell例:  grep -E '^[0-9]{4}-' app.log   # レコード先頭行のみ抽出
- 複数行を避けたい場合は json_format=True を使う (改行はエスケープされ、
  スタックトレース込みで必ず1行=1レコードになる)。

動作要件・既知の制約:
- Python 3.10+ (型ヒントに `str | Path` 記法を使用しているため)
- 圧縮はローテーション時に同期的に実行される。圧縮中はこのロガーへの
  ログ出力(全スレッド)がブロックされるため、極端に高スループットな
  用途では max_bytes を小さくするなどの調整を検討すること。
- 標準の RotatingFileHandler と同様、複数プロセスから同一ファイルへ
  書き込むことは想定していない(マルチプロセスでは QueueHandler 等を併用)。
- Linux/macOS を想定。Windows では別プロセスがログファイルを開いていると
  ローテーション時のリネーム・削除が失敗することがある。
- コンソール出力は stderr に出る (StreamHandler のデフォルト)。
  プログラム本来の出力 (stdout) をパイプ処理する際にログが混ざらない、
  意図的な仕様。stdout に出したい場合は StreamHandler(sys.stdout) に変更。
- 素の RotatingFileHandler からの移行時、既存の無圧縮バックアップ
  (app.log.1 など) は世代管理の対象外として放置される。不要なら手動削除。
"""

import gzip
import json
import logging
import logging.handlers
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path


class ISO8601Formatter(logging.Formatter):
    """asctime を ISO 8601 (タイムゾーンオフセット付き) で出力するフォーマッタ

    出力例:
        ローカル時刻: 2026-07-07T12:34:56.789+09:00
        UTC:          2026-07-07T03:34:56.789+00:00 (utc=True の場合)

    パース方法:
        Python: datetime.fromisoformat("2026-07-07T12:34:56.789+09:00")
        shell : date -d "2026-07-07T12:34:56.789+09:00" +%s  (GNU date)
        jq等  : そのまま文字列比較でも時系列ソート可能
                (ただし混在タイムゾーンの場合はパースが必要)

    実装メモ:
        標準の Formatter はタイムゾーン情報を持たない time.localtime() を
        使うため、datefmt に %z を書いても環境依存の "+0900" (コロンなし)
        になる。コロンなし形式は Python 3.10 の fromisoformat() では
        パースできないため、datetime ベースで formatTime を差し替えている。
    """

    def __init__(self, *args, utc: bool = False, **kwargs):
        super().__init__(*args, **kwargs)
        self._utc = utc

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created).astimezone()
        if self._utc:
            dt = dt.astimezone(timezone.utc)
        if datefmt:
            return dt.strftime(datefmt)
        # ミリ秒精度で十分。マイクロ秒が必要なら timespec を変更する。
        return dt.isoformat(timespec="milliseconds")


class JSONLinesFormatter(ISO8601Formatter):
    """1行=1レコードの JSON (JSON Lines) で出力するフォーマッタ

    出力例 (実際は1行):
        {"timestamp": "2026-07-07T12:34:56.789+09:00", "level": "INFO",
         "logger": "myapp", "file": "main.py", "line": 42,
         "message": "処理開始"}

    スタックトレースは "exc_info" キーに文字列として格納される。
    改行は JSON エスケープ (\\n) されるため、テキスト形式と違い
    「1行=1レコード」が例外発生時も必ず保たれる。

    パース方法:
        jq    : jq -r 'select(.level=="ERROR") | .message' app.log
        Python: [json.loads(line) for line in open("app.log")]
        pandas: pd.read_json("app.log", lines=True)
    """

    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "timestamp": self.formatTime(record),
            "level": record.levelname,
            "logger": record.name,
            "file": record.filename,
            "line": record.lineno,
            "message": record.getMessage(),
        }
        if record.exc_info:
            entry["exc_info"] = self.formatException(record.exc_info)
        if record.stack_info:
            entry["stack_info"] = self.formatStack(record.stack_info)
        # ensure_ascii=False: 日本語をエスケープせずそのまま出力 (grep しやすい)
        return json.dumps(entry, ensure_ascii=False)


def _coerce_level(level: int | str) -> int:
    """ログレベルを int に正規化する ("DEBUG" -> logging.DEBUG = 10)

    不正な文字列 ("VERBOSE" 等) は黙って通すと全ログが欠落する事故に
    つながるため、ValueError で即座に落とす。
    """
    if isinstance(level, int):
        return level
    value = logging.getLevelName(level.upper())
    if not isinstance(value, int):
        raise ValueError(
            f"不明なログレベル: {level!r} "
            "(有効: DEBUG / INFO / WARNING / ERROR / CRITICAL)"
        )
    return value


class GZipRotatingFileHandler(logging.handlers.RotatingFileHandler):
    """ローテーション時に古いログを gzip 圧縮する RotatingFileHandler

    通常の RotatingFileHandler は app.log.1, app.log.2 ... と
    無圧縮で保持するが、このクラスは app.log.1.gz, app.log.2.gz ...
    として圧縮保存するため、ディスク使用量を大幅に削減できる。

    実装メモ:
        RotatingFileHandler が公式に用意している拡張ポイント
        `namer` / `rotator` のみを使って実現している。

        - namer:   ローテーション後のファイル名を変換する
                   (親クラスの doRollover は世代シフト時のファイル名決定にも
                    rotation_filename() 経由で namer を使うため、これを設定
                    するだけで .gz 付きの名前での世代管理が正しく行われる)
        - rotator: 「移動」の代わりに実行される処理。ここで圧縮を行う。

        doRollover 自体はオーバーライドしない。親クラスのロジックを
        再実装すると、Python 側の将来の修正に追従できなくなるため。
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.namer = self._namer
        self.rotator = self._rotator

    @staticmethod
    def _namer(default_name: str) -> str:
        """ローテーション後のファイル名を決める (app.log.1 -> app.log.1.gz)"""
        return default_name + ".gz"

    @staticmethod
    def _rotator(source: str | Path, dest: str | Path) -> None:
        """source を gzip 圧縮して dest に書き出し、元ファイルを削除する

        圧縮途中で例外が起きても中途半端な .gz が残らないよう、
        一時ファイルに書き出してから rename する(同一ディレクトリ内の
        rename は POSIX ではアトミック)。
        """
        source = Path(source)
        dest = Path(dest)
        tmp = dest.with_name(dest.name + ".tmp")
        try:
            with source.open("rb") as f_in, gzip.open(tmp, "wb") as f_out:
                shutil.copyfileobj(f_in, f_out)
            tmp.replace(dest)  # 完成してから本来の名前に(アトミック)
        except BaseException:
            tmp.unlink(missing_ok=True)  # 失敗時は一時ファイルを掃除
            raise
        source.unlink()


def setup_logger(
    name: str,
    log_file: str | Path = "logs/app.log",
    max_bytes: int = 10 * 1024 * 1024,  # 10MB
    backup_count: int = 5,
    file_enabled: bool = True,
    console_enabled: bool = True,
    file_level: int | str = logging.DEBUG,
    console_level: int | str = logging.INFO,
    utc: bool = False,
    json_format: bool = False,
    delay: bool = False,
    env_var: str | None = None,
) -> logging.Logger:
    """ローテーション+圧縮付きのロガーをセットアップして返す

    Args:
        name: ロガー名(通常はモジュール名や __name__)
        log_file: ログファイルのパス(ディレクトリは自動作成)
        max_bytes: このサイズを超えるとローテーション
        backup_count: 保持する圧縮ログの世代数(超過分は削除)。
            max_bytes > 0 の場合は 1 以上が必須 (0 だと親クラスの仕様上
            ローテーションが空振りしてログが無限に成長するため ValueError)
        file_enabled: ファイル出力を有効にするか
        console_enabled: コンソール出力を有効にするか
        file_level: ファイル出力のログレベル。int (logging.DEBUG) と
            文字列 ("DEBUG"、大文字小文字不問) の両方を受け付ける
        console_level: コンソール出力のログレベル (形式は file_level と同様)
        utc: True の場合、タイムスタンプを UTC で記録する。
            複数拠点・複数サーバーのログを突き合わせる場合は UTC 推奨。
            False (デフォルト) はローカル時刻+オフセット表記で、
            どちらの場合もタイムゾーン情報は必ず含まれる。
        json_format: True の場合、JSON Lines 形式で出力する
            (JSONLinesFormatter 参照)。jq / pandas で処理するならこちら。
        delay: True の場合、最初のログが出るまでファイルを作成しない。
            「エラー時しか書かない」CLIツール等で空ログファイルの
            量産を防げる。
        env_var: 環境変数名を指定すると、その環境変数が設定されている場合に
            **コンソールレベルだけ** をその値で上書きする。
            例: env_var="MYAPP_LOG_LEVEL" として
                MYAPP_LOG_LEVEL=DEBUG python main.py
            と起動すれば、コード変更なしで障害調査モードに入れる。
            ファイルレベルは影響を受けない (常設の記録なので)。
            None (デフォルト) なら環境変数は一切読まない。

    Returns:
        設定済みの logging.Logger

    Raises:
        ValueError: backup_count が不正な場合、またはログレベルの
            文字列が不明な場合 (env_var 経由の値も含む)

    Note:
        同じ名前で2回目以降に呼んだ場合、**初回の設定がそのまま維持され、
        2回目以降の引数はすべて無視される**(二重登録防止のため)。
        設定を変えたい場合は、先に logger.handlers.clear() を呼ぶか、
        別のロガー名を使うこと。
    """
    # --- 引数の正規化とバリデーション ---------------------------------
    file_level = _coerce_level(file_level)
    console_level = _coerce_level(console_level)

    # 環境変数によるコンソールレベルの上書き (障害調査用)
    if env_var:
        env_value = os.environ.get(env_var)
        if env_value:
            console_level = _coerce_level(env_value)

    # backup_count=0 + max_bytes>0 は「ローテーション条件は満たすが世代処理が
    # 何も行われない」状態になり、ログが無限に成長する (親クラスの仕様)。
    # 事故防止のため設定時点で弾く。ローテーション不要なら max_bytes=0 にする。
    if file_enabled and max_bytes > 0 and backup_count < 1:
        raise ValueError(
            "max_bytes > 0 のとき backup_count は 1 以上が必要です。"
            "ローテーション自体が不要な場合は max_bytes=0 を指定してください。"
        )

    logger = logging.getLogger(name)

    # 二重登録防止(同名ロガーを複数回 setup した場合は初回設定を維持)
    if logger.handlers:
        return logger

    # ロガー本体のレベルは「有効なハンドラの最小レベル」に合わせる。
    # DEBUG固定でも動作するが、こうすると不要なレコード生成を
    # isEnabledFor() の段階で打ち切れる。
    active_levels = []
    if file_enabled:
        active_levels.append(file_level)
    if console_enabled:
        active_levels.append(console_level)
    logger.setLevel(min(active_levels) if active_levels else logging.WARNING)

    if json_format:
        formatter: logging.Formatter = JSONLinesFormatter(utc=utc)
    else:
        # datefmt は指定しない (ISO8601Formatter のデフォルト = ISO 8601 を使う)
        formatter = ISO8601Formatter(
            fmt="%(asctime)s [%(levelname)-8s] %(name)s (%(filename)s:%(lineno)d) - %(message)s",
            utc=utc,
        )

    # ファイルハンドラ(ローテーション+gzip圧縮)
    if file_enabled:
        log_path = Path(log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)  # ディレクトリ自動作成

        file_handler = GZipRotatingFileHandler(
            filename=log_path,  # Path をそのまま渡せる (内部で文字列化される)
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
            delay=delay,
        )
        file_handler.setLevel(file_level)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    # コンソールハンドラ
    # 出力先はデフォルトの stderr のまま (意図的)。プログラム本来の出力
    # (stdout) をパイプで後段に渡す場合でもログが混入しない。
    if console_enabled:
        console_handler = logging.StreamHandler()
        console_handler.setLevel(console_level)
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)

    # どちらも無効の場合に "No handlers" 警告が出ないようにする
    if not logger.handlers:
        logger.addHandler(logging.NullHandler())

    # ルートロガーへの伝播を止める(二重出力防止)
    logger.propagate = False

    return logger


# ---------------------------------------------------------------------------
# 動作確認用デモ
# ---------------------------------------------------------------------------
if __name__ == "__main__":

    def separator(title: str) -> None:
        print(f"\n{'=' * 60}\n{title}\n{'=' * 60}")

    # ------------------------------------------------------------------
    # 【使い方1】基本形: ファイル + コンソールの両方に出力
    # ------------------------------------------------------------------
    # 最小限はこれだけ。ロガー名には通常 __name__ を渡す。
    # デフォルト: 10MBでローテーション / 圧縮ログを5世代保持 /
    #             ファイルはDEBUG以上 / コンソールはINFO以上
    separator("使い方1: 基本形")

    basic = setup_logger("basic", log_file="logs/basic.log")

    basic.debug("DEBUG:   詳細な変数の中身など (ファイルのみに記録される)")
    basic.info("INFO:    正常系の動作記録 (ファイルとコンソール両方)")
    basic.warning("WARNING: 想定外だが継続可能な事象")
    basic.error("ERROR:   処理が失敗した")
    basic.critical("CRITICAL: システム停止級の障害")

    # ------------------------------------------------------------------
    # 【使い方2】コンソールのみ (ファイル出力なし)
    # ------------------------------------------------------------------
    # 開発中の一時スクリプトや、ファイルを残したくない場合。
    separator("使い方2: コンソールのみ")

    console_only = setup_logger("console_only", file_enabled=False)
    console_only.info("このメッセージはコンソールにのみ出ます")

    # ------------------------------------------------------------------
    # 【使い方3】ファイルのみ (コンソール出力なし)
    # ------------------------------------------------------------------
    # cron・デーモン・バッチ処理など、標準出力を汚したくない場合。
    separator("使い方3: ファイルのみ")

    file_only = setup_logger(
        "file_only",
        log_file="logs/file_only.log",
        console_enabled=False,
    )
    file_only.info("このメッセージは logs/file_only.log にのみ記録されます")
    print("(コンソールには何も出ないのが正しい動作)")

    # ------------------------------------------------------------------
    # 【使い方4】レベルの出し分け
    # ------------------------------------------------------------------
    # ファイルには調査用にDEBUGまで全部残しつつ、
    # コンソールには重要なもの(WARNING以上)だけ表示する。実運用で最も便利。
    separator("使い方4: レベルの出し分け (ファイル=DEBUG / コンソール=WARNING)")

    mixed = setup_logger(
        "mixed",
        log_file="logs/mixed.log",
        file_level=logging.DEBUG,
        console_level=logging.WARNING,
    )
    mixed.debug("ファイルのみ: デバッグ情報")
    mixed.info("ファイルのみ: 正常動作の記録")
    mixed.warning("両方に出る: 警告!")

    # ------------------------------------------------------------------
    # 【使い方5】実行中にログレベルを動的に変更する
    # ------------------------------------------------------------------
    # 「障害調査のときだけコンソールにもDEBUGを出したい」ような場合。
    # ハンドラの型で判別して setLevel() を呼ぶ。
    # 注意: FileHandler は StreamHandler のサブクラスなので除外が必要。
    # 注意: ロガー本体のレベルは「有効ハンドラの最小レベル」に設定されて
    #       いるため、ハンドラより下のレベルへ引き下げる場合はロガー側の
    #       setLevel() も忘れずに呼ぶこと(以下の1行目)。
    separator("使い方5: 実行中のレベル変更")

    mixed.debug("(変更前: このDEBUGはコンソールに出ない)")

    mixed.setLevel(logging.DEBUG)  # ロガー本体も引き下げる
    for h in mixed.handlers:
        if isinstance(h, logging.StreamHandler) and not isinstance(
            h, logging.FileHandler
        ):
            h.setLevel(logging.DEBUG)  # コンソールをDEBUGに引き下げ

    mixed.debug("(変更後: このDEBUGはコンソールにも出る)")

    # ------------------------------------------------------------------
    # 【使い方6】例外をスタックトレース付きで記録する
    # ------------------------------------------------------------------
    # except節の中では logger.exception() を使うと、
    # ERRORレベル + スタックトレースが自動で付く。
    separator("使い方6: 例外の記録")

    try:
        1 / 0
    except ZeroDivisionError:
        basic.exception("計算中にエラーが発生しました")

    # ------------------------------------------------------------------
    # 【使い方7】遅延フォーマット (%s を使う理由)
    # ------------------------------------------------------------------
    # f文字列ではなく %s + 引数で渡すと、そのレベルが出力対象のときだけ
    # 文字列が組み立てられるため無駄がない。loggingの慣習でもある。
    separator("使い方7: 遅延フォーマット")

    user_id, item_count = 42, 1000
    basic.info("ユーザー %s が %d 件のアイテムを処理", user_id, item_count)
    # 非推奨: basic.info(f"ユーザー {user_id} が...")  ← 動くが常に文字列生成される

    # ------------------------------------------------------------------
    # 【使い方8】複数モジュールでの共有
    # ------------------------------------------------------------------
    # setup_logger は同名ロガーを二重設定しないため、
    # 各モジュールで同じ名前を指定すれば同じロガー(同じ出力先)が返る。
    # ※2回目以降の呼び出しでは引数はすべて無視される点に注意(docstring参照)。
    #
    #   # main.py
    #   logger = setup_logger("myapp", log_file="logs/app.log")
    #   # sub_module.py
    #   logger = setup_logger("myapp")  # 設定済みなので同じものが返る
    #
    # モジュールごとに出所を区別したい場合は "myapp.db" のような
    # 階層名を使う運用が一般的 (フォーマットの %(name)s に表示される)。
    separator("使い方8: 複数モジュールでの共有")

    same_logger = setup_logger("basic")  # 使い方1と同名 → 同一インスタンス
    print(f"同一インスタンスか?: {same_logger is basic}")

    # ------------------------------------------------------------------
    # 【使い方9】ローテーション + gzip圧縮の動作確認
    # ------------------------------------------------------------------
    # デモ用に小さいサイズ(50KB)でローテーションさせる。
    # 実運用では max_bytes=10MB 程度、backup_count は
    # 「必要な保持期間 ÷ 1ファイルが埋まる日数」から逆算する。
    separator("使い方9: ローテーション + 圧縮のデモ")

    rot = setup_logger(
        "rotation_demo",
        log_file="logs/rotation_demo.log",
        max_bytes=50 * 1024,  # 50KB (デモ用に極端に小さく)
        backup_count=3,       # 圧縮ログを3世代保持、それ以前は削除
        console_enabled=False,
    )

    for i in range(2000):
        rot.debug("デバッグメッセージ %04d: 処理中のデータを記録しています", i)

    print("logs/ ディレクトリの中身:")
    for f in sorted(Path("logs").iterdir()):
        print(f"  {f.name}  ({f.stat().st_size:,} bytes)")
    print("→ .gz が古い世代。無圧縮の約1/40のサイズで保持されている")

    # ------------------------------------------------------------------
    # 【使い方10】圧縮された過去ログの読み方
    # ------------------------------------------------------------------
    # コマンドラインなら:  zcat logs/app.log.1.gz | less
    # Pythonから読むなら以下のように gzip.open を使う。
    separator("使い方10: 圧縮ログの読み方")

    newest_gz = Path("logs/rotation_demo.log.1.gz")
    if newest_gz.exists():
        with gzip.open(newest_gz, "rt", encoding="utf-8") as f:
            first_line = f.readline().rstrip()
        print(f"{newest_gz.name} の先頭行:\n  {first_line}")

    # ------------------------------------------------------------------
    # 【使い方11】タイムスタンプのパース (ISO 8601 + タイムゾーン)
    # ------------------------------------------------------------------
    # タイムスタンプは行頭の1トークン目 (空白区切り) で、
    # ISO 8601 + オフセット付きなのでそのままパースできる。
    #
    # Python:  datetime.fromisoformat(token)
    # shell :  date -d "$token" +%s          (GNU date / エポック秒に変換)
    #          awk '{print $1}' app.log      (タイムスタンプ列の抽出)
    #
    # UTCで揃えたい場合は setup_logger(..., utc=True) を使う。
    # 複数サーバーのログを突き合わせるときに便利。
    separator("使い方11: タイムスタンプのパース")

    log_line = Path("logs/basic.log").read_text(encoding="utf-8").splitlines()[0]
    timestamp_token = log_line.split(" ", 1)[0]  # 行頭の1トークン目
    parsed = datetime.fromisoformat(timestamp_token)

    print(f"ログ行     : {log_line}")
    print(f"抽出トークン: {timestamp_token}")
    print(f"パース結果 : {parsed!r}")
    print(f"タイムゾーン: {parsed.tzinfo} / エポック秒: {parsed.timestamp():.3f}")
    print(f"UTC変換    : {parsed.astimezone(timezone.utc).isoformat()}")

    # ------------------------------------------------------------------
    # 【使い方12】JSON Lines 形式 (機械処理向け)
    # ------------------------------------------------------------------
    # json_format=True にすると1行=1JSONで出力される。
    # テキスト形式と違い、例外のスタックトレースも改行エスケープされて
    # 必ず1行に収まるため、jq / pandas での処理が確実になる。
    #
    #   jq    : jq -r 'select(.level=="ERROR") | .message' logs/json_demo.log
    #   pandas: pd.read_json("logs/json_demo.log", lines=True)
    separator("使い方12: JSON Lines 形式")

    jlog = setup_logger(
        "json_demo",
        log_file="logs/json_demo.log",
        json_format=True,
        console_enabled=False,
    )
    jlog.info("JSON形式のログ (ユーザーID=%s)", 42)
    try:
        {}["missing_key"]
    except KeyError:
        jlog.exception("例外もスタックトレース込みで1行に収まる")

    for line in Path("logs/json_demo.log").read_text(encoding="utf-8").splitlines():
        record = json.loads(line)  # 1行ずつ確実にパースできる
        print(f"  level={record['level']:<8} message={record['message']}")
    print("(2レコード目は exc_info キーにスタックトレースを含む)")

    # ------------------------------------------------------------------
    # 【使い方13】文字列でのレベル指定 + 環境変数による上書き
    # ------------------------------------------------------------------
    # レベルは "DEBUG" のような文字列でも指定できるため、設定ファイルや
    # 環境変数の値をそのまま渡せる。
    # さらに env_var を指定しておくと、その環境変数が設定されているとき
    # コンソールレベルだけが上書きされる。つまり:
    #
    #   DEMO_LOG_LEVEL=DEBUG python main.py
    #
    # のように起動するだけで、コード変更なしで調査モードに入れる。
    separator("使い方13: 文字列レベル + 環境変数上書き")

    os.environ["DEMO_LOG_LEVEL"] = "DEBUG"  # デモ用に環境変数をセット

    env_logger = setup_logger(
        "env_demo",
        file_enabled=False,
        console_level="WARNING",   # 文字列で指定 (通常時はWARNING以上のみ)
        env_var="DEMO_LOG_LEVEL",  # ← 環境変数があればそちらを優先
    )
    env_logger.debug("環境変数 DEMO_LOG_LEVEL=DEBUG により、このDEBUGが出る")

    # ------------------------------------------------------------------
    # 【使い方14】不正な設定は即座にエラーになる
    # ------------------------------------------------------------------
    # backup_count=0 + max_bytes>0 は「ローテーションが空振りしてログが
    # 無限に成長する」危険な組み合わせなので、設定時点で ValueError になる。
    # 不明なレベル文字列も同様 (黙って全ログ欠落、を防ぐ)。
    separator("使い方14: 不正設定のバリデーション")

    for bad_call in (
        lambda: setup_logger("bad1", backup_count=0),
        lambda: setup_logger("bad2", console_level="VERBOSE"),
    ):
        try:
            bad_call()
        except ValueError as e:
            print(f"  ValueError: {e}")
