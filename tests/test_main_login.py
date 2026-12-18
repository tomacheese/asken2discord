"""本人認証待ちが常駐プロセスを落とさず、コードの出現を待って再試行することのテスト。"""

import os
import threading
import unittest
from pathlib import Path
from unittest import mock

import main
from asken_client import LoginError, VerificationRequired

COOKIE_PATH = Path("/state/cookies.json")
CODE_PATH = Path("/data/verification_code.txt")
POLL_INTERVAL = 60
POLL_TIMEOUT = 10800

ENV = {
    "ASKEN_USERNAME": "user",
    "ASKEN_PASSWORD": "password",
    "DISCORD_WEBHOOK": "webhook",
    "ASKEN_TRACK_DAYS": "2",
    "INTERVAL_SECONDS": "1800",
    "STATE_FILE": "/state/state.json",
    "DATA_DIR": "/data",
    "COOKIE_FILE": str(COOKIE_PATH),
    "VERIFICATION_CODE_FILE": str(CODE_PATH),
    "CHROMIUM_PATH": "/usr/bin/chromium",
    "VERIFICATION_POLL_INTERVAL_SECONDS": str(POLL_INTERVAL),
    "VERIFICATION_POLL_TIMEOUT_SECONDS": str(POLL_TIMEOUT),
}


def _config(*, run_once, interval=60):
    return main.Config(
        "user",
        "password",
        "webhook",
        1,
        interval,
        Path("/state/state.json"),
        Path("/data"),
        run_once,
        COOKIE_PATH,
        CODE_PATH,
        "/usr/bin/chromium",
        POLL_INTERVAL,
        POLL_TIMEOUT,
    )


def _run_main(error):
    with (
        mock.patch.object(
            main.Config, "from_env", return_value=_config(run_once=True)
        ),
        mock.patch.object(main, "AskenClient") as client_class,
        mock.patch.object(main, "DiscordWebhookClient"),
        mock.patch.object(main, "run_cycle", side_effect=error),
        mock.patch.object(
            main, "wait_for_verification_code"
        ) as wait_for_code,
        mock.patch.object(main.state_store, "load_state", return_value={}),
        mock.patch.object(main.state_store, "save_state"),
        mock.patch.object(main._shutdown, "is_set", return_value=False),
    ):
        main.main()
    return client_class, wait_for_code


class VerificationRequiredTest(unittest.TestCase):
    def test_本人認証待ちは警告だけ出してプロセスを継続する(self):
        with self.assertLogs("asken2discord", level="INFO") as logs:
            _run_main(VerificationRequired("code is required"))

        self.assertEqual(
            [r.levelname for r in logs.records if r.levelname != "INFO"],
            ["WARNING"],
        )
        warning = next(r for r in logs.records if r.levelname == "WARNING")
        self.assertIn(str(CODE_PATH), warning.getMessage())
        self.assertIsNone(warning.exc_info)

    def test_通常のログイン失敗は従来どおりエラーとして残す(self):
        with self.assertLogs("asken2discord", level="INFO") as logs:
            _, wait_for_code = _run_main(LoginError("Login failed"))

        self.assertEqual(
            [r.levelname for r in logs.records if r.levelname != "INFO"],
            ["ERROR"],
        )
        wait_for_code.assert_not_called()

    def test_Cookieとコードのパスをクライアントへ渡す(self):
        client_class, _ = _run_main(VerificationRequired("x"))

        client_class.assert_called_once()
        call = client_class.call_args
        self.assertEqual(call.args, ("user", "password"))
        self.assertEqual(call.kwargs["cookie_path"], COOKIE_PATH)
        self.assertEqual(call.kwargs["verification_code_path"], CODE_PATH)

    def test_ブラウザは設定のChromiumパスと保存済み状態で作る(self):
        client_class, _ = _run_main(VerificationRequired("x"))
        factory = client_class.call_args.kwargs["browser_factory"]

        browser = factory({"cookies": ["saved"]})

        self.assertIsInstance(browser, main.PlaywrightBrowser)
        self.assertEqual(browser._executable_path, "/usr/bin/chromium")
        self.assertEqual(browser.storage_state(), {"cookies": ["saved"]})

    def test_RUN_ONCEではコードの出現を待たない(self):
        _, wait_for_code = _run_main(VerificationRequired("x"))

        wait_for_code.assert_not_called()


def _run_loop(first_cycles, *, wait, interval=0):
    """常駐ループを回す。最後のサイクルがシャットダウンを要求して終了する。"""
    shutdown = threading.Event()

    outcomes = iter(first_cycles)

    def cycle(*args, **kwargs):
        outcome = next(outcomes, None)
        if outcome is None:
            shutdown.set()
            return {}
        raise outcome

    wait_kwargs = (
        {"side_effect": wait} if callable(wait) else {"return_value": wait}
    )
    with (
        mock.patch.object(
            main.Config,
            "from_env",
            return_value=_config(run_once=False, interval=interval),
        ),
        mock.patch.object(main, "AskenClient") as client_class,
        mock.patch.object(main, "DiscordWebhookClient"),
        mock.patch.object(main, "run_cycle", side_effect=cycle) as run_cycle,
        mock.patch.object(
            main, "wait_for_verification_code", **wait_kwargs
        ) as wait_for_code,
        mock.patch.object(main.state_store, "load_state", return_value={}),
        mock.patch.object(main.state_store, "save_state"),
        mock.patch.object(main, "_shutdown", shutdown),
        mock.patch.object(shutdown, "wait", wraps=shutdown.wait) as sleep,
    ):
        main.main()
    return run_cycle, wait_for_code, sleep, client_class


class WaitForCodeLoopTest(unittest.TestCase):
    def test_コードが置かれたら次サイクルを待たずに再試行する(self):
        with self.assertLogs("asken2discord", level="INFO"):
            run_cycle, wait_for_code, sleep, client_class = _run_loop(
                [VerificationRequired("x")], wait=True, interval=3600
            )

        self.assertEqual(run_cycle.call_count, 2)
        wait_for_code.assert_called_once_with(
            client_class.return_value.__enter__.return_value,
            interval=POLL_INTERVAL,
            timeout=POLL_TIMEOUT,
        )
        # 通常サイクルの間隔の待ちは、最後のサイクルの後の 1 回だけ。
        sleep.assert_called_once_with(3600)

    def test_上限を超えたら警告して通常のサイクルに戻る(self):
        with self.assertLogs("asken2discord", level="INFO") as logs:
            run_cycle, _, sleep, _ = _run_loop(
                [VerificationRequired("x")], wait=False
            )

        self.assertEqual(run_cycle.call_count, 2)
        # 上限超過後に通常の間隔の待ちへ入る (1 回目) と、最後のサイクルの後 (2 回目)。
        self.assertEqual(sleep.call_count, 2)
        self.assertIn(
            f"Gave up waiting for asken.jp email verification code "
            f"after {POLL_TIMEOUT} seconds",
            [r.getMessage() for r in logs.records],
        )

    def test_待機中にシャットダウンされたら再試行せず終了する(self):
        def stop_while_waiting(client, *, interval, timeout):
            main._shutdown.set()
            return False

        with self.assertLogs("asken2discord", level="INFO") as logs:
            run_cycle, _, sleep, _ = _run_loop(
                [VerificationRequired("x")], wait=stop_while_waiting
            )

        self.assertEqual(run_cycle.call_count, 1)
        sleep.assert_not_called()
        self.assertFalse(
            any("Gave up waiting" in r.getMessage() for r in logs.records)
        )

    def test_コード送信が拒否されたら通常のサイクルに戻る(self):
        with self.assertLogs("asken2discord", level="INFO") as logs:
            run_cycle, wait_for_code, sleep, _ = _run_loop(
                [VerificationRequired("x"), LoginError("rejected")],
                wait=True,
            )

        self.assertEqual(run_cycle.call_count, 3)
        wait_for_code.assert_called_once()
        self.assertEqual(
            [r.levelname for r in logs.records if r.levelname == "ERROR"],
            ["ERROR"],
        )


class WaitForVerificationCodeTest(unittest.TestCase):
    def setUp(self):
        self.shutdown = threading.Event()
        patcher = mock.patch.object(main, "_shutdown", self.shutdown)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_コードが置かれたらTrueを返し資格情報は触らない(self):
        client = mock.Mock()
        client.has_verification_code.side_effect = [False, False, True]

        result = main.wait_for_verification_code(
            client, interval=0.001, timeout=10
        )

        self.assertTrue(result)
        self.assertEqual(client.has_verification_code.call_count, 3)
        client.login.assert_not_called()

    def test_最初からコードがあれば待たずにTrueを返す(self):
        client = mock.Mock()
        client.has_verification_code.return_value = True

        self.assertTrue(
            main.wait_for_verification_code(
                client, interval=3600, timeout=3600
            )
        )
        client.has_verification_code.assert_called_once_with()

    def test_上限を超えたらFalseを返す(self):
        client = mock.Mock()
        client.has_verification_code.return_value = False

        self.assertFalse(
            main.wait_for_verification_code(
                client, interval=0.001, timeout=0.02
            )
        )

    def test_最後の待ちは残り時間に切り詰める(self):
        client = mock.Mock()
        client.has_verification_code.return_value = False

        # 間隔が上限より長くても、上限を大きく超えて待たない (超えるとテストが固まる)。
        self.assertFalse(
            main.wait_for_verification_code(
                client, interval=3600, timeout=0.02
            )
        )

    def test_シャットダウン要求なら確認せずFalseを返す(self):
        client = mock.Mock()
        self.shutdown.set()

        self.assertFalse(
            main.wait_for_verification_code(client, interval=1, timeout=10)
        )
        client.has_verification_code.assert_not_called()


class ConfigFromEnvTest(unittest.TestCase):
    def test_待機の間隔と上限を環境変数から読む(self):
        with mock.patch.dict(os.environ, ENV, clear=True):
            config = main.Config.from_env()

        self.assertEqual(config.verification_poll_interval_seconds, 60)
        self.assertEqual(config.verification_poll_timeout_seconds, 10800)

    def test_間隔が正でなければ拒否する(self):
        env = {**ENV, "VERIFICATION_POLL_INTERVAL_SECONDS": "0"}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(ValueError) as ctx:
                main.Config.from_env()

        self.assertEqual(
            str(ctx.exception),
            "VERIFICATION_POLL_INTERVAL_SECONDS must be positive, got 0",
        )

    def test_上限が負なら拒否する(self):
        env = {**ENV, "VERIFICATION_POLL_TIMEOUT_SECONDS": "-1"}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(ValueError) as ctx:
                main.Config.from_env()

        self.assertEqual(
            str(ctx.exception),
            "VERIFICATION_POLL_TIMEOUT_SECONDS must not be negative, got -1",
        )

    def test_CHROMIUM_PATHを環境変数から読む(self):
        with mock.patch.dict(os.environ, ENV, clear=True):
            config = main.Config.from_env()

        self.assertEqual(config.chromium_path, "/usr/bin/chromium")

    def test_CHROMIUM_PATHが未設定ならKeyError(self):
        env = {k: v for k, v in ENV.items() if k != "CHROMIUM_PATH"}
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(KeyError):
                main.Config.from_env()

    def test_待機の環境変数が未設定ならKeyError(self):
        env = {
            k: v
            for k, v in ENV.items()
            if k != "VERIFICATION_POLL_INTERVAL_SECONDS"
        }
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaises(KeyError):
                main.Config.from_env()


if __name__ == "__main__":
    unittest.main()
