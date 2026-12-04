"""想定外ページ (ログイン画面など) の検出と、サマリー取得のテスト。"""

import unittest
from unittest import mock

from asken_client import AskenClient, SessionExpired, UnexpectedPage

BASE = "https://www.asken.jp"
DATE = "2026-11-15"
LOGIN_FORM = '<input name="CustomerMember[passwd_plain]">'
VERIFY_FORM = '<input name="LoginVerification[code]">'
EMPTY_MEAL = "V2WspMeal.eatDatas = {};"

LOGIN_PAGES = {
    "ログイン URL": (f"{BASE}/login", "<html></html>"),
    "本人認証 URL": (f"{BASE}/login/verify", "<html></html>"),
    "本人認証フォーム": (f"{BASE}/wsp/advice/{DATE}", VERIFY_FORM),
    "ログインフォーム": (f"{BASE}/wsp/advice/{DATE}", LOGIN_FORM),
}


def _fetch(client, method, url, text, *args):
    response = mock.Mock(url=url, text=text)
    with mock.patch.object(client.session, "get", return_value=response):
        return getattr(client, method)(*args)


class SessionExpiredTest(unittest.TestCase):
    def test_ログイン画面を取得したら_SessionExpired_を送出する(self):
        with AskenClient("user", "password") as client:
            for name, (url, text) in LOGIN_PAGES.items():
                body = text + EMPTY_MEAL
                for method, args in (
                    ("fetch_meal", ("lunch", DATE)),
                    ("fetch_summary", (DATE,)),
                ):
                    with self.subTest(page=name, method=method):
                        with self.assertRaises(SessionExpired):
                            _fetch(client, method, url, body, *args)


class UnexpectedPageTest(unittest.TestCase):
    def test_食事マーカーが無い認証済みページは_UnexpectedPage(self):
        with AskenClient("user", "password") as client:
            with self.assertRaisesRegex(
                UnexpectedPage,
                "Meal data not found in response for lunch 2026-11-15",
            ):
                _fetch(
                    client,
                    "fetch_meal",
                    f"{BASE}/wsp/meal/lunch/{DATE}",
                    "<html>error</html>",
                    "lunch",
                    DATE,
                )

    def test_空の食事は空の_MealRecord_を返す(self):
        with AskenClient("user", "password") as client:
            meal = _fetch(
                client,
                "fetch_meal",
                f"{BASE}/wsp/meal/lunch/{DATE}",
                EMPTY_MEAL,
                "lunch",
                DATE,
            )
        self.assertFalse(meal.has_content)

    def test_サマリーが無い認証済みページは_None(self):
        with AskenClient("user", "password") as client:
            summary = _fetch(
                client,
                "fetch_summary",
                f"{BASE}/wsp/advice/{DATE}",
                "<html>no advice</html>",
                DATE,
            )
        self.assertIsNone(summary)
