"""rotating_gzip_logger のテスト

実行方法:
    pytest test_rotating_gzip_logger.py -v

設計メモ:
- logging のロガーはプロセス内でグローバルに共有されるため、
  各テストは uuid 付きの一意なロガー名を使う (unique_name フィクスチャ)。
  名前を使い回すと「二重登録防止」により前のテストの設定が漏れてくる。
- ファイルは pytest 標準の tmp_path フィクスチャ配下に作り、
  テスト間の干渉とゴミの残留を防ぐ。
- make_logger フィクスチャがテスト終了時にハンドラを close/remove するため、
  開きっぱなしのファイルハンドルが残らない (Windows でも安全)。
"""

import gzip
import json
import logging
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path

import pytest

from rotating_gzip_logger import (
    GZipRotatingFileHandler,
    ISO8601Formatter,
    JSONLinesFormatter,
    _coerce_level,
    setup_logger,
)

# レコード先頭行の判定 (モジュールdocstringの「パース規則」と同じもの)
RECORD_HEAD = re.compile(r"^\d{4}-")


@pytest.fixture
def unique_name() -> str:
    """テストごとに一意なロガー名を返す (グローバルなロガー共有対策)"""
    return f"test_{uuid.uuid4().hex}"


@pytest.fixture
def make_logger():
    """setup_logger のラッパー。テスト終了時にハンドラを確実に閉じる"""
    created: list[logging.Logger] = []

    def _make(name: str, **kwargs) -> logging.Logger:
        lg = setup_logger(name, **kwargs)
        created.append(lg)
        return lg

    yield _make

    for lg in created:
        for h in list(lg.handlers):
            h.close()
            lg.removeHandler(h)


# ---------------------------------------------------------------------------
# ローテーション + gzip圧縮
# ---------------------------------------------------------------------------


class TestRotation:
    def _fill(self, logger: logging.Logger, n: int = 300) -> None:
        """ローテーションが複数回起きる量のログを書く"""
        for i in range(n):
            logger.info("padding message %04d %s", i, "x" * 80)

    def test_creates_exactly_backup_count_gz_generations(
        self, unique_name, make_logger, tmp_path
    ):
        log_file = tmp_path / "app.log"
        lg = make_logger(
            unique_name,
            log_file=log_file,
            max_bytes=1024,
            backup_count=3,
            console_enabled=False,
        )
        self._fill(lg)

        assert log_file.exists(), "現行ログファイルが存在する"
        for i in (1, 2, 3):
            assert (tmp_path / f"app.log.{i}.gz").exists(), f"第{i}世代の .gz がある"
        assert not (tmp_path / "app.log.4.gz").exists(), "backup_count を超えない"
        assert not (tmp_path / "app.log.1").exists(), "無圧縮の世代ファイルは残らない"

    def test_gz_content_is_valid_and_ordered(
        self, unique_name, make_logger, tmp_path
    ):
        """圧縮ログが正しく解凍でき、世代番号が大きいほど古い"""
        log_file = tmp_path / "app.log"
        lg = make_logger(
            unique_name,
            log_file=log_file,
            max_bytes=1024,
            backup_count=2,
            console_enabled=False,
        )
        self._fill(lg)

        def first_msg_no(path: Path) -> int:
            with gzip.open(path, "rt", encoding="utf-8") as f:
                line = f.readline()
            return int(re.search(r"padding message (\d{4})", line).group(1))

        newer = first_msg_no(tmp_path / "app.log.1.gz")
        older = first_msg_no(tmp_path / "app.log.2.gz")
        assert older < newer, ".2.gz (古い世代) の方が若い連番から始まる"

    def test_no_tmp_files_left_behind(self, unique_name, make_logger, tmp_path):
        """_rotator の一時ファイル (.tmp) がローテーション後に残らない"""
        lg = make_logger(
            unique_name,
            log_file=tmp_path / "app.log",
            max_bytes=1024,
            backup_count=2,
            console_enabled=False,
        )
        self._fill(lg)
        assert not list(tmp_path.glob("*.tmp"))

    def test_rotator_cleans_tmp_on_failure(self, tmp_path):
        """圧縮先に書けない場合、中途半端なファイルを残さず例外を送出する"""
        source = tmp_path / "src.log"
        source.write_text("some log content\n", encoding="utf-8")
        bad_dest = tmp_path / "no_such_dir" / "dest.gz"  # 親ディレクトリがない

        with pytest.raises(OSError):
            GZipRotatingFileHandler._rotator(source, bad_dest)

        assert source.exists(), "失敗時は元ファイルを消さない"
        assert not list(tmp_path.rglob("*.tmp")), "一時ファイルが残らない"


# ---------------------------------------------------------------------------
# setup_logger の設定まわり
# ---------------------------------------------------------------------------


class TestSetupLogger:
    def test_resetup_returns_same_instance_and_keeps_initial_config(
        self, unique_name, make_logger, tmp_path
    ):
        first = make_logger(
            unique_name, log_file=tmp_path / "a.log", console_enabled=False
        )
        handlers_before = list(first.handlers)

        second = make_logger(
            unique_name,
            log_file=tmp_path / "b.log",  # 異なる引数はすべて無視される
            console_enabled=True,
        )
        assert second is first
        assert second.handlers == handlers_before, "2回目の引数でハンドラが増えない"

    def test_logger_level_is_min_of_enabled_handlers(
        self, unique_name, make_logger, tmp_path
    ):
        lg = make_logger(
            unique_name,
            log_file=tmp_path / "a.log",
            file_level=logging.INFO,
            console_level=logging.WARNING,
        )
        assert lg.level == logging.INFO

    def test_file_disabled_creates_no_file(self, unique_name, make_logger, tmp_path):
        log_file = tmp_path / "never.log"
        lg = make_logger(
            unique_name, log_file=log_file, file_enabled=False, console_enabled=False
        )
        lg.warning("どこにも出ないが例外にもならない")
        assert not log_file.exists()

    def test_delay_defers_file_creation(self, unique_name, make_logger, tmp_path):
        log_file = tmp_path / "delayed.log"
        lg = make_logger(
            unique_name, log_file=log_file, delay=True, console_enabled=False
        )
        assert not log_file.exists(), "初回ログまでファイルは作られない"
        lg.info("初回ログ")
        assert log_file.exists()

    def test_propagate_is_disabled(self, unique_name, make_logger, tmp_path):
        lg = make_logger(unique_name, log_file=tmp_path / "a.log")
        assert lg.propagate is False


class TestValidation:
    def test_backup_count_zero_with_rotation_raises(self, unique_name, tmp_path):
        with pytest.raises(ValueError, match="backup_count"):
            setup_logger(unique_name, log_file=tmp_path / "a.log", backup_count=0)

    def test_backup_count_zero_without_rotation_is_ok(
        self, unique_name, make_logger, tmp_path
    ):
        """max_bytes=0 (ローテーションなし) なら backup_count=0 は正当"""
        lg = make_logger(
            unique_name,
            log_file=tmp_path / "a.log",
            max_bytes=0,
            backup_count=0,
            console_enabled=False,
        )
        lg.info("ローテーションなしで普通に書ける")
        assert (tmp_path / "a.log").exists()

    def test_unknown_level_string_raises(self, unique_name, tmp_path):
        with pytest.raises(ValueError, match="VERBOSE"):
            setup_logger(
                unique_name, log_file=tmp_path / "a.log", console_level="VERBOSE"
            )

    def test_coerce_level(self):
        assert _coerce_level(logging.DEBUG) == logging.DEBUG
        assert _coerce_level("DEBUG") == logging.DEBUG
        assert _coerce_level("warning") == logging.WARNING  # 小文字も可
        with pytest.raises(ValueError):
            _coerce_level("NOPE")


class TestLevels:
    def _handler_levels(self, lg: logging.Logger) -> dict[str, int]:
        levels = {}
        for h in lg.handlers:
            if isinstance(h, logging.FileHandler):
                levels["file"] = h.level
            elif isinstance(h, logging.StreamHandler):
                levels["console"] = h.level
        return levels

    def test_string_levels_accepted(self, unique_name, make_logger, tmp_path):
        lg = make_logger(
            unique_name,
            log_file=tmp_path / "a.log",
            file_level="warning",
            console_level="ERROR",
        )
        levels = self._handler_levels(lg)
        assert levels["file"] == logging.WARNING
        assert levels["console"] == logging.ERROR

    def test_env_var_overrides_console_level_only(
        self, unique_name, make_logger, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("TEST_LOG_LEVEL", "DEBUG")
        lg = make_logger(
            unique_name,
            log_file=tmp_path / "a.log",
            file_level=logging.INFO,
            console_level=logging.WARNING,
            env_var="TEST_LOG_LEVEL",
        )
        levels = self._handler_levels(lg)
        assert levels["console"] == logging.DEBUG, "コンソールは環境変数で上書き"
        assert levels["file"] == logging.INFO, "ファイルは影響を受けない"
        assert lg.level == logging.DEBUG, "ロガー本体も最小レベルに追従"

    def test_env_var_absent_uses_given_level(
        self, unique_name, make_logger, tmp_path, monkeypatch
    ):
        monkeypatch.delenv("TEST_LOG_LEVEL", raising=False)
        lg = make_logger(
            unique_name,
            log_file=tmp_path / "a.log",
            console_level=logging.WARNING,
            env_var="TEST_LOG_LEVEL",
        )
        assert self._handler_levels(lg)["console"] == logging.WARNING

    def test_env_var_with_invalid_value_raises(
        self, unique_name, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("TEST_LOG_LEVEL", "LOUD")
        with pytest.raises(ValueError, match="LOUD"):
            setup_logger(
                unique_name, log_file=tmp_path / "a.log", env_var="TEST_LOG_LEVEL"
            )


# ---------------------------------------------------------------------------
# タイムスタンプ (ISO 8601)
# ---------------------------------------------------------------------------


class TestTimestamps:
    def _first_token(self, log_file: Path) -> str:
        line = log_file.read_text(encoding="utf-8").splitlines()[0]
        return line.split(" ", 1)[0]

    def test_timestamp_is_iso8601_with_offset(
        self, unique_name, make_logger, tmp_path
    ):
        log_file = tmp_path / "a.log"
        lg = make_logger(unique_name, log_file=log_file, console_enabled=False)
        lg.info("timestamp check")

        token = self._first_token(log_file)
        parsed = datetime.fromisoformat(token)  # パースできることが本題
        assert parsed.tzinfo is not None, "タイムゾーン情報が必ず付く"
        # 記録時刻として妥当か (過去1分以内)
        age = datetime.now(timezone.utc) - parsed.astimezone(timezone.utc)
        assert 0 <= age.total_seconds() < 60

    def test_utc_option_records_in_utc(self, unique_name, make_logger, tmp_path):
        log_file = tmp_path / "a.log"
        lg = make_logger(
            unique_name, log_file=log_file, console_enabled=False, utc=True
        )
        lg.info("utc check")

        token = self._first_token(log_file)
        assert token.endswith("+00:00")
        assert datetime.fromisoformat(token).utcoffset().total_seconds() == 0

    def test_multiline_record_follows_documented_parse_rule(
        self, unique_name, make_logger, tmp_path
    ):
        """例外レコードは複数行になるが、レコード先頭行の判定規則
        (行頭がタイムスタンプ) で正しく1レコードと数えられる"""
        log_file = tmp_path / "a.log"
        lg = make_logger(unique_name, log_file=log_file, console_enabled=False)
        try:
            1 / 0
        except ZeroDivisionError:
            lg.exception("複数行になる例外")

        lines = log_file.read_text(encoding="utf-8").splitlines()
        assert len(lines) > 1, "スタックトレース込みで複数行になる"
        heads = [ln for ln in lines if RECORD_HEAD.match(ln)]
        assert len(heads) == 1, "レコード先頭行はちょうど1行"


# ---------------------------------------------------------------------------
# JSON Lines 形式
# ---------------------------------------------------------------------------


class TestJSONLines:
    def test_each_line_is_valid_json_with_expected_keys(
        self, unique_name, make_logger, tmp_path
    ):
        log_file = tmp_path / "a.log"
        lg = make_logger(
            unique_name, log_file=log_file, console_enabled=False, json_format=True
        )
        lg.info("日本語メッセージ %s", "OK")
        lg.warning("2件目")

        lines = log_file.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 2
        records = [json.loads(ln) for ln in lines]  # 全行がJSONとしてパース可能

        rec = records[0]
        assert set(rec) >= {"timestamp", "level", "logger", "file", "line", "message"}
        assert rec["level"] == "INFO"
        assert rec["logger"] == unique_name
        assert rec["message"] == "日本語メッセージ OK", "%s展開とensure_ascii=Falseの確認"
        datetime.fromisoformat(rec["timestamp"])  # ISO 8601としてパース可能

    def test_exception_stays_on_one_line(self, unique_name, make_logger, tmp_path):
        log_file = tmp_path / "a.log"
        lg = make_logger(
            unique_name, log_file=log_file, console_enabled=False, json_format=True
        )
        try:
            {}["missing"]
        except KeyError:
            lg.exception("例外つきレコード")

        lines = log_file.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1, "例外込みでも 1行=1レコード"
        rec = json.loads(lines[0])
        assert "KeyError" in rec["exc_info"]
        assert "Traceback" in rec["exc_info"]


# ---------------------------------------------------------------------------
# フォーマッタ単体
# ---------------------------------------------------------------------------


class TestFormatters:
    def _make_record(self) -> logging.LogRecord:
        return logging.LogRecord(
            name="fmt_test",
            level=logging.INFO,
            pathname="dummy.py",
            lineno=1,
            msg="msg %s",
            args=("arg",),
            exc_info=None,
        )

    def test_iso8601_formatter_default_output(self):
        out = ISO8601Formatter(fmt="%(asctime)s").format(self._make_record())
        parsed = datetime.fromisoformat(out)
        assert parsed.tzinfo is not None

    def test_iso8601_formatter_respects_custom_datefmt(self):
        out = ISO8601Formatter(fmt="%(asctime)s", utc=True).formatTime(
            self._make_record(), datefmt="%Y"
        )
        assert re.fullmatch(r"\d{4}", out)

    def test_jsonlines_formatter_lazy_args_expanded(self):
        rec = json.loads(JSONLinesFormatter().format(self._make_record()))
        assert rec["message"] == "msg arg"
