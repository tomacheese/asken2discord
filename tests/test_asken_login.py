"""あすけんの本人認証 (メール認証コード) と Cookie 永続化のテスト。"""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from asken_client import AskenClient, LoginError, VerificationRequired

BASE = "https://www.asken.jp"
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


def _resp(url, text, redirected=False):
    history = [object()] if redirected else []
    return mock.Mock(url=url, text=text, history=history)


class _ClientTestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cookie_path = Path(tmp.name) / "cookies.json"
        self.code_path = Path(tmp.name) / "verification_code.txt"

    def make_client(self):
        client = AskenClient(
            "user",
            PASSWORD,
            cookie_path=self.cookie_path,
            verification_code_path=self.code_path,
        )
        self.addCleanup(client.close)
        return client


class CookiePersistenceTest(_ClientTestCase):
    def test_保存したCookieを新しいクライアントで復元する(self):
        client = self.make_client()
        client.session.cookies.set(
            "sid", "v1", domain="www.asken.jp", path="/"
        )
        client._save_cookies()

        restored = self.make_client()

        self.assertEqual(
            restored.session.cookies.get(
                "sid", domain="www.asken.jp", path="/"
            ),
            "v1",
        )

    def test_Cookieファイルのパーミッションは0600(self):
        client = self.make_client()
        client._save_cookies()

        mode = stat.S_IMODE(os.stat(self.cookie_path).st_mode)
        self.assertEqual(mode, 0o600)

    def test_認証待ちフラグを保存して復元する(self):
        client = self.make_client()
        client._awaiting_verification = True
        client._save_cookies()

        self.assertTrue(self.make_client()._awaiting_verification)

    def test_壊れたCookieファイルは警告して無視する(self):
        self.cookie_path.write_text("{broken", encoding="utf-8")

        with self.assertLogs("asken_client", level="WARNING"):
            client = self.make_client()

        self.assertEqual(len(client.session.cookies), 0)
        self.assertFalse(client._awaiting_verification)

    def test_形式が違うCookieファイルは警告して無視する(self):
        self.cookie_path.write_text(
            json.dumps({"awaiting_verification": True, "cookies": [{}]}),
            encoding="utf-8",
        )

        with self.assertLogs("asken_client", level="WARNING"):
            client = self.make_client()

        self.assertEqual(len(client.session.cookies), 0)
        self.assertFalse(client._awaiting_verification)


class LoginTest(_ClientTestCase):
    def test_認証済みセッションはPOSTせずに終了する(self):
        client = self.make_client()
        home = _resp(f"{BASE}/", LOGGED_IN, redirected=True)
        with mock.patch.object(
            client.session, "get", return_value=home
        ), mock.patch.object(client.session, "post") as post:
            client.login()

        post.assert_not_called()

    def test_通常のログインに成功する(self):
        client = self.make_client()
        with mock.patch.object(
            client.session,
            "get",
            return_value=_resp(f"{BASE}/login", LOGIN_FORM),
        ), mock.patch.object(
            client.session,
            "post",
            return_value=_resp(f"{BASE}/", LOGGED_IN, redirected=True),
        ):
            client.login()

    def test_ログイン失敗は従来のLoginError(self):
        client = self.make_client()
        with mock.patch.object(
            client.session,
            "get",
            return_value=_resp(f"{BASE}/login", LOGIN_FORM),
        ), mock.patch.object(
            client.session,
            "post",
            return_value=_resp(f"{BASE}/login", LOGIN_FORM),
        ):
            with self.assertRaises(LoginError) as ctx:
                client.login()

        self.assertNotIsInstance(ctx.exception, VerificationRequired)
        self.assertEqual(
            str(ctx.exception),
            "Login failed (no logout link found in response)",
        )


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
        with AskenClient("user", PASSWORD) as client:
            self.assertFalse(client.has_verification_code())


class VerificationTest(_ClientTestCase):
    def _login_with_verify_redirect(self, client, verify_response=None):
        """POST /login が本人認証ページへ遷移し、POST /login/verify が応じる状況。"""
        posts = [
            _resp(f"{BASE}/login/verify", VERIFY_FORM, redirected=True),
        ]
        if verify_response is not None:
            posts.append(verify_response)
        with mock.patch.object(
            client.session,
            "get",
            return_value=_resp(f"{BASE}/login", LOGIN_FORM),
        ), mock.patch.object(
            client.session, "post", side_effect=posts
        ) as post:
            try:
                client.login()
            finally:
                self.post = post

    def test_ログイン後に本人認証ページへ遷移したらコードなしでVerificationRequired(self):
        client = self.make_client()

        with self.assertRaises(VerificationRequired):
            self._login_with_verify_redirect(client)

        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(self.post.call_args.args[0], f"{BASE}/login")

    def test_URLが本人認証ページなら本文が空でも検出する(self):
        client = self.make_client()
        with mock.patch.object(
            client.session,
            "get",
            return_value=_resp(f"{BASE}/login", LOGIN_FORM),
        ), mock.patch.object(
            client.session,
            "post",
            return_value=_resp(f"{BASE}/login/verify", "<html></html>"),
        ):
            with self.assertRaises(VerificationRequired):
                client.login()

    def test_コード入力欄があれば別URLでも検出する(self):
        client = self.make_client()
        with mock.patch.object(
            client.session,
            "get",
            return_value=_resp(f"{BASE}/login", VERIFY_FORM),
        ), mock.patch.object(client.session, "post") as post:
            with self.assertRaises(VerificationRequired):
                client.login()

        post.assert_not_called()

    def test_コードがあれば本人認証を完了してファイルを削除する(self):
        self.code_path.write_text(f"  {CODE}\n", encoding="utf-8")
        client = self.make_client()

        with self.assertLogs("asken_client", level="INFO") as logs:
            self._login_with_verify_redirect(
                client, _resp(f"{BASE}/", LOGGED_IN, redirected=True)
            )

        self.assertEqual(self.post.call_count, 2)
        verify_call = self.post.call_args_list[1]
        self.assertEqual(verify_call.args[0], f"{BASE}/login/verify")
        self.assertEqual(
            verify_call.kwargs["data"],
            {"_csrfToken": "csrf-verify", "LoginVerification[code]": CODE},
        )
        self.assertFalse(self.code_path.exists())
        self.assertFalse(client._awaiting_verification)
        output = "\n".join(logs.output)
        self.assertNotIn(CODE, output)
        self.assertNotIn(PASSWORD, output)

    def test_コードが拒否されたらLoginErrorでファイルを削除する(self):
        self.code_path.write_text(CODE, encoding="utf-8")
        client = self.make_client()

        with self.assertRaises(LoginError) as ctx:
            self._login_with_verify_redirect(
                client, _resp(f"{BASE}/login/verify", VERIFY_FORM)
            )

        self.assertNotIsInstance(ctx.exception, VerificationRequired)
        self.assertEqual(
            str(ctx.exception), "Verification code was rejected"
        )
        self.assertFalse(self.code_path.exists())
        self.assertFalse(client._awaiting_verification)

    def test_空のコードファイルは未提供として扱う(self):
        self.code_path.write_text(" \n", encoding="utf-8")
        client = self.make_client()

        with self.assertRaises(VerificationRequired):
            self._login_with_verify_redirect(client)

        self.assertEqual(self.post.call_count, 1)

    def test_例外メッセージにコードとパスワードを含めない(self):
        self.code_path.write_text(CODE, encoding="utf-8")
        client = self.make_client()

        with self.assertRaises(LoginError) as ctx:
            self._login_with_verify_redirect(
                client, _resp(f"{BASE}/login/verify", VERIFY_FORM)
            )

        self.assertNotIn(CODE, str(ctx.exception))
        self.assertNotIn(PASSWORD, str(ctx.exception))


class AwaitingVerificationTest(_ClientTestCase):
    def _get_by_url(self, mapping):
        return lambda url, **kwargs: mapping[url]

    def test_認証待ちの間は資格情報をPOSTせず本人認証ページだけを取得する(self):
        client = self.make_client()
        client._awaiting_verification = True
        get = mock.Mock(
            side_effect=self._get_by_url(
                {
                    f"{BASE}/login/verify": _resp(
                        f"{BASE}/login/verify", VERIFY_FORM
                    ),
                    f"{BASE}/login": _resp(f"{BASE}/login", LOGIN_FORM),
                }
            )
        )
        with mock.patch.object(client.session, "get", get), mock.patch.object(
            client.session, "post"
        ) as post:
            with self.assertRaises(VerificationRequired):
                client.login()

        post.assert_not_called()
        self.assertEqual(
            [c.args[0] for c in get.call_args_list], [f"{BASE}/login/verify"]
        )

    def test_セッション切れならフラグを下ろして通常のログインに戻る(self):
        client = self.make_client()
        client._awaiting_verification = True
        get = mock.Mock(
            side_effect=self._get_by_url(
                {
                    f"{BASE}/login/verify": _resp(
                        f"{BASE}/login", LOGIN_FORM, redirected=True
                    ),
                    f"{BASE}/login": _resp(f"{BASE}/login", LOGIN_FORM),
                }
            )
        )
        with mock.patch.object(client.session, "get", get), mock.patch.object(
            client.session,
            "post",
            return_value=_resp(f"{BASE}/", LOGGED_IN, redirected=True),
        ) as post:
            client.login()

        self.assertFalse(client._awaiting_verification)
        self.assertEqual(post.call_args.args[0], f"{BASE}/login")

    def test_再起動後も認証待ちフラグでPOSTを繰り返さない(self):
        first = self.make_client()
        with mock.patch.object(
            first.session,
            "get",
            return_value=_resp(f"{BASE}/login", LOGIN_FORM),
        ), mock.patch.object(
            first.session,
            "post",
            return_value=_resp(f"{BASE}/login/verify", VERIFY_FORM),
        ):
            with self.assertRaises(VerificationRequired):
                first.login()

        restarted = self.make_client()
        get = mock.Mock(
            return_value=_resp(f"{BASE}/login/verify", VERIFY_FORM)
        )
        with mock.patch.object(
            restarted.session, "get", get
        ), mock.patch.object(restarted.session, "post") as post:
            with self.assertRaises(VerificationRequired):
                restarted.login()

        post.assert_not_called()
        get.assert_called_once()
        self.assertEqual(get.call_args.args[0], f"{BASE}/login/verify")


if __name__ == "__main__":
    unittest.main()
