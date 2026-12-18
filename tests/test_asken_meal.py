import unittest

from asken_client import AskenClient, UnexpectedPage
from fake_browser import FakeBrowser, factory_for, page

MEAL_URL = "https://www.asken.jp/wsp/meal/lunch/2026-11-15"


def _client(body):
    browser = FakeBrowser(pages={MEAL_URL: page(MEAL_URL, body)})
    return AskenClient(
        "user", "password", browser_factory=factory_for(browser)
    )


class FetchMealTest(unittest.TestCase):
    def test_空の食事データを正しく取得する(self):
        with _client("V2WspMeal.eatDatas = {};") as client:
            meal = client.fetch_meal("lunch", "2026-11-15")
        self.assertFalse(meal.has_content)

    def test_予期しない応答を空の食事として扱わない(self):
        for body in (
            "<html>login</html>",
            "V2WspMeal.eatDatas = {invalid};",
        ):
            with self.subTest(body=body):
                with _client(body) as client:
                    with self.assertRaises(ValueError):
                        client.fetch_meal("lunch", "2026-11-15")

    def test_写真のURLをfit_380x380へ正規化する(self):
        body = (
            "V2WspMeal.eatDatas = {};"
            '<img src="/meal_photo/my_photo/abc123/original">'
        )
        with _client(body) as client:
            meal = client.fetch_meal("lunch", "2026-11-15")
        self.assertEqual(
            meal.photo_urls, ["/meal_photo/my_photo/abc123/fit_380x380"]
        )

    def test_UnexpectedPageはValueErrorの一種(self):
        self.assertTrue(issubclass(UnexpectedPage, ValueError))
