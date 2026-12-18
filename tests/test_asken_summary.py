"""想定外ページ (ログイン画面など) の検出と、サマリー取得のテスト。"""

import unittest

from asken_client import AskenClient, SessionExpired, UnexpectedPage
from fake_browser import FakeBrowser, factory_for, page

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


def _client(url, text):
    """`url` のどの取得にも同じページを返すクライアント。"""
    pages = {
        f"{BASE}/wsp/meal/lunch/{DATE}": page(url, text),
        f"{BASE}/wsp/advice/{DATE}": page(url, text),
    }
    browser = FakeBrowser(pages=pages)
    return AskenClient(
        "user", "password", browser_factory=factory_for(browser)
    )


def _fetch(client, method, *args):
    return getattr(client, method)(*args)


class SessionExpiredTest(unittest.TestCase):
    def test_ログイン画面を取得したら_SessionExpired_を送出する(self):
        for name, (url, text) in LOGIN_PAGES.items():
            body = text + EMPTY_MEAL
            for method, args in (
                ("fetch_meal", ("lunch", DATE)),
                ("fetch_summary", (DATE,)),
            ):
                with self.subTest(page=name, method=method):
                    with _client(url, body) as client:
                        with self.assertRaises(SessionExpired):
                            _fetch(client, method, *args)


class UnexpectedPageTest(unittest.TestCase):
    def test_食事マーカーが無い認証済みページは_UnexpectedPage(self):
        with _client(
            f"{BASE}/wsp/meal/lunch/{DATE}", "<html>error</html>"
        ) as client:
            with self.assertRaisesRegex(
                UnexpectedPage,
                "Meal data not found in response for lunch 2026-11-15",
            ):
                _fetch(client, "fetch_meal", "lunch", DATE)

    def test_空の食事は空の_MealRecord_を返す(self):
        with _client(f"{BASE}/wsp/meal/lunch/{DATE}", EMPTY_MEAL) as client:
            meal = _fetch(client, "fetch_meal", "lunch", DATE)
        self.assertFalse(meal.has_content)

    def test_サマリーが無い認証済みページは_None(self):
        with _client(
            f"{BASE}/wsp/advice/{DATE}", "<html>no advice</html>"
        ) as client:
            summary = _fetch(client, "fetch_summary", DATE)
        self.assertIsNone(summary)
