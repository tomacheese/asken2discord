"""本人認証待ちが常駐プロセスを落とさず、警告ログだけで次サイクルへ進むことのテスト。"""

import unittest
from pathlib import Path
from unittest import mock

import main
from asken_client import LoginError, VerificationRequired

COOKIE_PATH = Path("/state/cookies.json")
CODE_PATH = Path("/data/verification_code.txt")


def _run_main(error):
    config = main.Config(
        "user",
        "password",
        "webhook",
        1,
        60,
        Path("/state/state.json"),
        Path("/data"),
        True,
        COOKIE_PATH,
        CODE_PATH,
    )
    with (
        mock.patch.object(main.Config, "from_env", return_value=config),
        mock.patch.object(main, "AskenClient") as client_class,
        mock.patch.object(main, "DiscordWebhookClient"),
        mock.patch.object(main, "run_cycle", side_effect=error),
        mock.patch.object(main.state_store, "load_state", return_value={}),
        mock.patch.object(main.state_store, "save_state"),
        mock.patch.object(main._shutdown, "is_set", return_value=False),
    ):
        main.main()
    return client_class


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
            _run_main(LoginError("Login failed"))

        self.assertEqual(
            [r.levelname for r in logs.records if r.levelname != "INFO"],
            ["ERROR"],
        )

    def test_Cookieとコードのパスをクライアントへ渡す(self):
        client_class = _run_main(VerificationRequired("x"))

        client_class.assert_called_once_with(
            "user",
            "password",
            cookie_path=COOKIE_PATH,
            verification_code_path=CODE_PATH,
        )


if __name__ == "__main__":
    unittest.main()
