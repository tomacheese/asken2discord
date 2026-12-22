"""あすけんの本人認証 (メール認証コード) とセッション状態の永続化のテスト。"""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from asken_client import AskenClient, LoginError, VerificationRequired
from browser import FetchError
from fake_browser import FakeBrowser, factory_for, page

BASE = "https://www.asken.jp"
LOGIN_URL = f"{BASE}/login"
VERIFY_URL = f"{BASE}/login/verify"
PASSWORD = "pw-secret"
CODE = "123456"

LOGIN_FORM = (
    '<form><input type="hidden" name="_csrfToken" value="csrf-login"></form>'
)
VERIFY_FORM = (
    '<form action="/login/verify">'
    '<input type="hidden" name="_csrfToken" value="csrf-verify">'
    '<input name="LoginVerification[code]"></form>'
)
LOGGED_IN = '<a href="/logout">ログアウト</a>'

LOGIN_FIELDS = {
    "CustomerMember[email]": "user",
    "CustomerMember[passwd_plain]": PASSWORD,
}
VERIFY_FIELDS = {"LoginVerification[code]": CODE}


class _ClientTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cookie_path = Path(tmp.name) / "cookies.json"
        self.code_path = Path(tmp.name) / "verification_code.txt"

    def make_client(self, browser=None):
        self.browser = browser or FakeBrowser()
        self.factory = factory_for(self.browser)
        client = AskenClient(
            "user",
            PASSWORD,
            browser_factory=self.factory,
            cookie_path=self.cookie_path,
            verification_code_path=self.code_path,
        )
        self.addCleanup(client.close)
        return client

    def saved(self):
        return json.loads(self.cookie_path.read_text(encoding="utf-8"))


class SessionPersistenceTest(_ClientTestCase):
    def test_保存したstorage_stateを新しいクライアントのブラウザへ渡す(self):
        client = self.make_client()
        client._browser.state = {"cookies": [{"name": "sid", "value": "v1"}]}
        client._save_session()

        self.make_client()

        self.assertEqual(
            self.factory.passed,
            [{"cookies": [{"name": "sid", "value": "v1"}]}],
        )

    def test_保存ファイルのパーミッションは0600(self):
        self.make_client()._save_session()

        mode = stat.S_IMODE(os.stat(self.cookie_path).st_mode)
        self.assertEqual(mode, 0o600)

    def test_保存ファイルの形式(self):
        client = self.make_client()
        client._awaiting_verification = True
        client._save_session()

        self.assertEqual(
            self.saved(),
            {"awaiting_verification": True, "storage_state": {"cookies": []}},
        )

    def test_認証待ちフラグを保存して復元する(self):
        client = self.make_client()
        client._awaiting_verification = True
        client._save_session()

        self.assertTrue(self.make_client()._awaiting_verification)

    def test_ファイルがなければ状態なしでブラウザを作る(self):
        self.make_client()

        self.assertEqual(self.factory.passed, [None])

    def test_壊れた保存ファイルは警告して無視する(self):
        self.cookie_path.write_text("{broken", encoding="utf-8")

        with self.assertLogs("asken_client", level="WARNING"):
            client = self.make_client()

        self.assertEqual(self.factory.passed, [None])
        self.assertFalse(client._awaiting_verification)

    def test_旧形式の保存ファイルは警告して無視する(self):
        self.cookie_path.write_text(
            json.dumps(
                {
                    "awaiting_verification": True,
                    "cookies": [
                        {
                            "name": "sid",
                            "value": "v1",
                            "domain": "www.asken.jp",
                            "path": "/",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        with self.assertLogs("asken_client", level="WARNING"):
            client = self.make_client()

        self.assertEqual(self.factory.passed, [None])
        self.assertFalse(client._awaiting_verification)

    def test_storage_stateがオブジェクトでなければ警告して無視する(self):
        self.cookie_path.write_text(
            json.dumps(
                {"awaiting_verification": True, "storage_state": ["x"]}
            ),
            encoding="utf-8",
        )

        with self.assertLogs("asken_client", level="WARNING"):
            client = self.make_client()

        self.assertEqual(self.factory.passed, [None])
        self.assertFalse(client._awaiting_verification)

    def test_loginは失敗しても状態を保存する(self):
        client = self.make_client(
            FakeBrowser(pages={LOGIN_URL: FetchError("down")})
        )

        with self.assertRaises(FetchError):
            client.login()

        self.assertEqual(
            self.saved(),
            {"awaiting_verification": False, "storage_state": {"cookies": []}},
        )

    def test_closeでブラウザを閉じる(self):
        client = self.make_client()

        client.close()

        self.assertTrue(self.browser.closed)


class LoginTest(_ClientTestCase):
    def test_認証済みセッションは送信せずに終了する(self):
        client = self.make_client(
            FakeBrowser(pages={LOGIN_URL: page(f"{BASE}/", LOGGED_IN)})
        )

        client.login()

        self.assertEqual(self.browser.submitted, [])

    def test_ログインページのまま本文にログアウトがあっても認証済みとしない(self):
        client = self.make_client(
            FakeBrowser(
                pages={LOGIN_URL: page(LOGIN_URL, LOGIN_FORM + LOGGED_IN)},
                submits=[page(f"{BASE}/", LOGGED_IN)],
            )
        )

        client.login()

        self.assertEqual(self.browser.submitted, [LOGIN_FIELDS])

    def test_通常のログインは資格情報だけを送る(self):
        client = self.make_client(
            FakeBrowser(
                pages={LOGIN_URL: page(LOGIN_URL, LOGIN_FORM)},
                submits=[page(f"{BASE}/", LOGGED_IN)],
            )
        )

        client.login()

        self.assertEqual(self.browser.submitted, [LOGIN_FIELDS])

    def test_ログイン失敗は従来のLoginError(self):
        client = self.make_client(
            FakeBrowser(
                pages={LOGIN_URL: page(LOGIN_URL, LOGIN_FORM)},
                submits=[page(LOGIN_URL, LOGIN_FORM)],
            )
        )

        with self.assertRaises(LoginError) as ctx:
            client.login()

        self.assertNotIsInstance(ctx.exception, VerificationRequired)
        self.assertEqual(
            str(ctx.exception),
            "Login failed (no logout link found in response)",
        )

    def test_ログインページにCSRFトークンが無ければLoginErrorで送信しない(self):
        client = self.make_client(
            FakeBrowser(pages={LOGIN_URL: page(LOGIN_URL, "<html></html>")})
        )

        with self.assertRaises(LoginError) as ctx:
            client.login()

        self.assertEqual(
            str(ctx.exception), "CSRF token not found on login page"
        )
        self.assertEqual(self.browser.submitted, [])

    def test_CSRFトークンが無いページの概要を本文を出さずに記録する(self):
        body = "<title>\n お知らせ </title><p>secret-body</p>"
        client = self.make_client(
            FakeBrowser(pages={LOGIN_URL: page(LOGIN_URL, body)})
        )

        with self.assertLogs("asken_client", level="WARNING") as logs:
            with self.assertRaises(LoginError):
                client.login()

        output = "\n".join(logs.output)
        self.assertIn("path=/login title='お知らせ'", output)
        self.assertIn("logout_link=False", output)
        self.assertNotIn("secret-body", output)

    def test_ブラウザの失敗はFetchErrorのまま伝える(self):
        client = self.make_client(
            FakeBrowser(pages={LOGIN_URL: FetchError("HTTP 403 at /login")})
        )

        with self.assertRaises(FetchError) as ctx:
            client.login()

        self.assertEqual(str(ctx.exception), "HTTP 403 at /login")


class HasVerificationCodeTest(_ClientTestCase):
    def test_コードファイルがなければFalse(self):
        self.assertFalse(self.make_client().has_verification_code())

    def test_空のコードファイルはFalse(self):
        self.code_path.write_text(" \n", encoding="utf-8")

        self.assertFalse(self.make_client().has_verification_code())

    def test_コードがあればTrueでファイルは消さない(self):
        self.code_path.write_text(CODE, encoding="utf-8")

        self.assertTrue(self.make_client().has_verification_code())
        self.assertTrue(self.code_path.exists())

    def test_読めないコードファイルは警告してFalse(self):
        self.code_path.write_bytes(b"\xff\xfe123456")
        client = self.make_client()

        with self.assertLogs("asken_client", level="WARNING") as logs:
            result = client.has_verification_code()

        self.assertFalse(result)
        self.assertEqual(
            [r.getMessage() for r in logs.records],
            ["Failed to read verification code file"],
        )

    def test_権限がなくて読めないコードファイルは警告してFalse(self):
        self.code_path.write_text(CODE, encoding="utf-8")
        client = self.make_client()

        with mock.patch.object(
            Path, "read_text", side_effect=PermissionError("denied")
        ), self.assertLogs("asken_client", level="WARNING"):
            self.assertFalse(client.has_verification_code())

    def test_パス未指定ならFalse(self):
        browser = FakeBrowser()
        with AskenClient(
            "user", PASSWORD, browser_factory=factory_for(browser)
        ) as client:
            self.assertFalse(client.has_verification_code())


class VerificationTest(_ClientTestCase):
    def _client_redirected_to_verify(self, verify_result=None):
        """資格情報の送信が本人認証ページへ遷移し、コード送信が応じる状況。"""
        submits = [page(VERIFY_URL, VERIFY_FORM)]
        if verify_result is not None:
            submits.append(verify_result)
        return self.make_client(
            FakeBrowser(
                pages={LOGIN_URL: page(LOGIN_URL, LOGIN_FORM)},
                submits=submits,
            )
        )

    def test_ログイン後に本人認証ページへ遷移したらコードなしでVerificationRequired(
        self,
    ):
        client = self._client_redirected_to_verify()

        with self.assertRaises(VerificationRequired):
            client.login()

        self.assertEqual(self.browser.submitted, [LOGIN_FIELDS])
        self.assertTrue(client._awaiting_verification)

    def test_URLが本人認証ページなら本文が空でも検出する(self):
        client = self.make_client(
            FakeBrowser(
                pages={LOGIN_URL: page(LOGIN_URL, LOGIN_FORM)},
                submits=[page(VERIFY_URL, "<html></html>")],
            )
        )

        with self.assertRaises(VerificationRequired):
            client.login()

    def test_コード入力欄があれば別URLでも検出する(self):
        client = self.make_client(
            FakeBrowser(pages={LOGIN_URL: page(LOGIN_URL, VERIFY_FORM)})
        )

        with self.assertRaises(VerificationRequired):
            client.login()

        self.assertEqual(self.browser.submitted, [])

    def test_コードがあれば本人認証を完了してファイルを削除する(self):
        self.code_path.write_text(f"  {CODE}\n", encoding="utf-8")
        client = self._client_redirected_to_verify(
            page(f"{BASE}/", LOGGED_IN)
        )

        with self.assertLogs("asken_client", level="INFO") as logs:
            client.login()

        self.assertEqual(self.browser.submitted, [LOGIN_FIELDS, VERIFY_FIELDS])
        self.assertFalse(self.code_path.exists())
        self.assertFalse(client._awaiting_verification)
        output = "\n".join(logs.output)
        self.assertNotIn(CODE, output)
        self.assertNotIn(PASSWORD, output)

    def test_コードが拒否されたらLoginErrorでファイルを削除する(self):
        self.code_path.write_text(CODE, encoding="utf-8")
        client = self._client_redirected_to_verify(
            page(VERIFY_URL, VERIFY_FORM)
        )

        with self.assertRaises(LoginError) as ctx:
            client.login()

        self.assertNotIsInstance(ctx.exception, VerificationRequired)
        self.assertEqual(
            str(ctx.exception), "Verification code was rejected"
        )
        self.assertFalse(self.code_path.exists())
        self.assertFalse(client._awaiting_verification)

    def test_空のコードファイルは未提供として扱う(self):
        self.code_path.write_text(" \n", encoding="utf-8")
        client = self._client_redirected_to_verify()

        with self.assertRaises(VerificationRequired):
            client.login()

        self.assertEqual(self.browser.submitted, [LOGIN_FIELDS])

    def test_本人認証ページにCSRFトークンが無ければLoginError(self):
        self.code_path.write_text(CODE, encoding="utf-8")
        client = self.make_client(
            FakeBrowser(
                pages={LOGIN_URL: page(LOGIN_URL, LOGIN_FORM)},
                submits=[page(VERIFY_URL, "<html></html>")],
            )
        )

        with self.assertRaises(LoginError) as ctx:
            client.login()

        self.assertEqual(
            str(ctx.exception), "CSRF token not found on verification page"
        )
        self.assertTrue(self.code_path.exists())

    def test_コード送信がFetchErrorならコードと認証待ちを残す(self):
        self.code_path.write_text(CODE, encoding="utf-8")
        client = self._client_redirected_to_verify(FetchError("browser down"))

        with self.assertRaises(FetchError):
            client.login()

        self.assertTrue(self.code_path.exists())
        self.assertTrue(client._awaiting_verification)
        self.assertEqual(self.saved()["awaiting_verification"], True)

    def test_例外メッセージにコードとパスワードを含めない(self):
        self.code_path.write_text(CODE, encoding="utf-8")
        client = self._client_redirected_to_verify(
            page(VERIFY_URL, VERIFY_FORM)
        )

        with self.assertRaises(LoginError) as ctx:
            client.login()

        self.assertNotIn(CODE, str(ctx.exception))
        self.assertNotIn(PASSWORD, str(ctx.exception))


class AwaitingVerificationTest(_ClientTestCase):
    def test_認証待ちの間は資格情報を送らず本人認証ページだけを取得する(self):
        client = self.make_client(
            FakeBrowser(
                pages={
                    VERIFY_URL: page(VERIFY_URL, VERIFY_FORM),
                    LOGIN_URL: page(LOGIN_URL, LOGIN_FORM),
                }
            )
        )
        client._awaiting_verification = True

        with self.assertRaises(VerificationRequired):
            client.login()

        self.assertEqual(self.browser.submitted, [])
        self.assertEqual(self.browser.get_urls, [VERIFY_URL])

    def test_セッション切れならフラグを下ろして通常のログインに戻る(self):
        client = self.make_client(
            FakeBrowser(
                pages={
                    VERIFY_URL: page(LOGIN_URL, LOGIN_FORM),
                    LOGIN_URL: page(LOGIN_URL, LOGIN_FORM),
                },
                submits=[page(f"{BASE}/", LOGGED_IN)],
            )
        )
        client._awaiting_verification = True

        client.login()

        self.assertFalse(client._awaiting_verification)
        self.assertEqual(self.browser.submitted, [LOGIN_FIELDS])

    def test_再起動後も認証待ちフラグで資格情報を送り直さない(self):
        first = self.make_client(
            FakeBrowser(
                pages={LOGIN_URL: page(LOGIN_URL, LOGIN_FORM)},
                submits=[page(VERIFY_URL, VERIFY_FORM)],
            )
        )
        with self.assertRaises(VerificationRequired):
            first.login()

        restarted = self.make_client(
            FakeBrowser(pages={VERIFY_URL: page(VERIFY_URL, VERIFY_FORM)})
        )
        with self.assertRaises(VerificationRequired):
            restarted.login()

        self.assertEqual(self.browser.submitted, [])
        self.assertEqual(self.browser.get_urls, [VERIFY_URL])


class PhotoDownloadTest(_ClientTestCase):
    def test_写真はブラウザのバイト列取得で返す(self):
        client = self.make_client(
            FakeBrowser(photos={f"{BASE}/p/1": b"\xff\xd8jpeg"})
        )

        self.assertEqual(client.download_photo("/p/1"), b"\xff\xd8jpeg")

    def test_写真取得の失敗はFetchErrorのまま伝える(self):
        client = self.make_client(
            FakeBrowser(photos={f"{BASE}/p/1": FetchError("HTTP 404 at /p/1")})
        )

        with self.assertRaises(FetchError):
            client.download_photo("/p/1")


if __name__ == "__main__":
    unittest.main()
