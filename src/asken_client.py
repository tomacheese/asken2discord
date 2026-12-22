"""asken.jp にログインし、食事記録と日次サマリーを取得するクライアント。

asken.jp の bot 対策を通過するため、通信はヘッドレス Chromium (`browser.Browser`) 経由で行う。
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from urllib.parse import urlparse

from browser import Browser, Page

logger = logging.getLogger(__name__)

BASE_URL = "https://www.asken.jp"
MEAL_TYPES = ["breakfast", "lunch", "dinner", "sweets"]
MEAL_LABEL = {
    "breakfast": "朝食",
    "lunch": "昼食",
    "dinner": "夕食",
    "sweets": "間食",
}

EAT_DATAS_RE = re.compile(r"V2WspMeal\.eatDatas\s*=\s*(\{.*?\});", re.DOTALL)
CSRF_RE = re.compile(r'name="_csrfToken"\s+value="([^"]+)"')
VERIFICATION_CODE_FIELD = "LoginVerification[code]"
LOGIN_EMAIL_FIELD = "CustomerMember[email]"
LOGIN_PASSWORD_FIELD = "CustomerMember[passwd_plain]"
VERIFICATION_PATH = "/login/verify"
PHOTO_PATH_RE = re.compile(r"/meal_photo/my_photo/[^\"'\s]+")
SUMMARY_COMMENT_RE = re.compile(
    r'<div id="fuki">\s*<h4>.*?</h4>(.*?)</div>', re.DOTALL
)
# 健康度の横にある「(?)」ヘルプアイコンのリンクだけを囲む。内容は持たない。
SUMMARY_HELP_ICON_RE = re.compile(r'<span class="small">.*?</span>', re.DOTALL)
# あすけんは順位付きメニューを 2 個以上連続する全角スペースで区切っている。
# つなげたままにせず、それぞれ別の行に分ける。
SUMMARY_LIST_ITEM_RE = re.compile("　{2,}")
# 1 日の栄養テーブル ("pgraph_eiyo1" ブロック) の行。栄養素ごとに 1 行で、
# 名前・過不足の状態 (over/fit/short)・摂取量・目安範囲を持つ。
NUTRITION_ROW_RE = re.compile(
    r'<li class="title">([^<]+)</li>\s*'
    r'<li class="status ([a-z]+)">[^<]*</li>\s*'
    r'<li class="val fn10">([^<]+)</li>\s*'
    r'<li class="center fn10">([^<]+)</li>'
)

_BR_MARKER = "\x00"
_LIST_BREAK_MARKER = "\x01"


def _clean_summary_comment(body_html: str) -> str:
    """サマリーコメントの内側の HTML を、読みやすいプレーンテキストに変換する。

    `<br>` と順位付き項目の区切りは、空白を畳む前にセンチネル文字へ置き換える。
    これにより、元マークアップのインデント由来の改行は捨て、意図した改行だけを残せる。
    """
    text = re.sub(r"<!--.*?-->", "", body_html, flags=re.DOTALL)
    text = SUMMARY_HELP_ICON_RE.sub("", text)
    text = re.sub(r"<br\s*/?>", _BR_MARKER, text)
    text = SUMMARY_LIST_ITEM_RE.sub(_LIST_BREAK_MARKER, text)
    text = re.sub(r"\s+", " ", text)
    text = text.replace(_BR_MARKER, "\n").replace(_LIST_BREAK_MARKER, "\n")
    text = re.sub(r"<[^>]+>", "", text)
    text = html.unescape(text)
    # 健康度の span のインデントが畳まれ、「は」の前に余分な空白が残る。
    text = re.sub(r"健康度\s+は", "健康度は", text)

    lines = [line.strip() for line in text.splitlines()]
    cleaned: list[str] = []
    prev_blank = True
    for line in lines:
        if line:
            cleaned.append(line)
            prev_blank = False
        elif not prev_blank:
            cleaned.append("")
            prev_blank = True
    while cleaned and cleaned[-1] == "":
        cleaned.pop()
    return "\n".join(cleaned)


@dataclass
class MealRecord:
    """1 つの日付・食事区分における、メニュー項目と写真 URL。"""

    meal_type: str
    meal_label: str
    items: list[dict] = field(default_factory=list)
    photo_urls: list[str] = field(default_factory=list)

    @property
    def has_content(self) -> bool:
        """メニュー項目か写真が 1 つでも記録されているか。"""
        return bool(self.items) or bool(self.photo_urls)

    @property
    def total_energy_kcal(self) -> int:
        """メニュー項目のエネルギー (kcal) の合計。数値として解釈できない値は無視する。"""
        total = 0
        for item in self.items:
            try:
                total += int(item.get("energy_kcal") or 0)
            except (ValueError, TypeError):
                pass
        return total


@dataclass(frozen=True)
class NutritionRow:
    """あすけんが算出した、1 栄養素の 1 日の摂取状況。"""

    name: str
    status: str  # "over" | "fit" | "short"
    value: str
    target_range: str


@dataclass(frozen=True)
class DailySummary:
    """あすけんから解析した 1 日分の栄養サマリー。

    コメントの見出しはユーザー名入りの定型挨拶 ("<name>さんのアドバイスをお伝えしますね。")
    で情報を持たないため、本文だけを `comment` として保持する。
    """

    comment: str
    nutrition: list[NutritionRow]


class LoginError(RuntimeError):
    """asken.jp への認証に失敗したときに送出する。"""


class VerificationRequired(LoginError):
    """ログイン後の本人認証 (メール認証コード) が必要で、コードが未提供のときに送出する。"""


class SessionExpired(LoginError):
    """データ取得中に、ログイン画面または本人認証画面を受け取ったときに送出する。"""


class UnexpectedPage(ValueError):
    """認証済みの応答に、期待する解析マーカーが無いときに送出する。"""


def _is_verification_page(response: Page) -> bool:
    """応答が本人認証ページか。URL かコード入力欄のどちらかで判定する。"""
    return (
        urlparse(response.url).path.rstrip("/") == VERIFICATION_PATH
        or VERIFICATION_CODE_FIELD in response.text
    )


def _is_login_page(response: Page) -> bool:
    """応答がログイン画面または本人認証ページか。"""
    return (
        urlparse(response.url).path.rstrip("/") == "/login"
        or LOGIN_PASSWORD_FIELD in response.text
        or _is_verification_page(response)
    )


def _ensure_not_login_page(response: Page, date: str) -> None:
    """ログイン画面を受け取っていたら SessionExpired を送出する。"""
    if _is_login_page(response):
        raise SessionExpired(
            f"Received login page while fetching {date} "
            f"(path={urlparse(response.url).path})"
        )


def _describe_page(response: Page) -> str:
    """原因調査用のページ概要。本文は出さず、パス・タイトル・長さ・ログアウト表記の有無だけを返す。"""
    m = re.search(r"<title[^>]*>(.*?)</title>", response.text, re.S | re.I)
    title = " ".join(m.group(1).split())[:80] if m else ""
    return (
        f"path={urlparse(response.url).path} title={title!r} "
        f"length={len(response.text)} "
        f"logout_link={_has_logout_link(response)}"
    )


def _has_logout_link(response: Page) -> bool:
    return "ログアウト" in response.text or "logout" in response.text.lower()


class AskenClient:
    """asken.jp 向けの、ブラウザ付きクライアント。

    サイクルをまたいで使い回す前提。ブラウザのセッションを維持し、
    認証を更新するため `login` を毎サイクル呼び直す。

    `browser_factory` は、保存済みのセッション状態 (なければ None) を受け取って
    `Browser` を返す。`cookie_path` を渡すと、そのセッション状態と本人認証の待機状態を
    ファイルへ保存・復元する。`verification_code_path` は、運用者が本人認証のコードを置くファイル。
    """

    def __init__(
        self,
        email: str,
        password: str,
        *,
        browser_factory: Callable[[dict | None], Browser],
        cookie_path: Path | None = None,
        verification_code_path: Path | None = None,
    ):
        self.email = email
        self.password = password
        self.cookie_path = cookie_path
        self.verification_code_path = verification_code_path
        # 認証待ちの間に資格情報の送信を繰り返すと、認証メールが毎サイクル送られる。
        self._awaiting_verification = False
        storage_state = self._load_session()
        self._browser = browser_factory(storage_state)

    def __enter__(self) -> AskenClient:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.close()

    def close(self) -> None:
        """ブラウザを閉じる。"""
        self._browser.close()

    def _load_session(self) -> dict | None:
        """`cookie_path` からセッション状態と認証待ちの状態を復元する。

        読めない、または旧形式 (`cookies` のみ) のファイルは無視して None を返す。
        """
        if self.cookie_path is None or not self.cookie_path.exists():
            return None
        try:
            saved = json.loads(self.cookie_path.read_text(encoding="utf-8"))
            awaiting = bool(saved["awaiting_verification"])
            storage_state = saved["storage_state"]
            if storage_state is not None and not isinstance(
                storage_state, dict
            ):
                raise TypeError("storage_state must be an object")
        except (OSError, ValueError, KeyError, TypeError):
            logger.warning("Ignoring unreadable cookie file")
            return None
        self._awaiting_verification = awaiting
        return storage_state

    def _save_session(self) -> None:
        """セッション状態と認証待ちの状態を 0600 で原子的に保存する。失敗してもログインは止めない。"""
        if self.cookie_path is None:
            return
        payload = {
            "awaiting_verification": self._awaiting_verification,
            "storage_state": self._browser.storage_state(),
        }
        tmp = self.cookie_path.with_suffix(".tmp")
        try:
            self.cookie_path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                os.fchmod(f.fileno(), 0o600)
                json.dump(payload, f)
            tmp.replace(self.cookie_path)
        except OSError:
            logger.warning("Failed to save cookie file")

    def _read_verification_code(self) -> str | None:
        """運用者が置いた本人認証のコードを返す。未提供 (ファイルなし・空) なら None。"""
        path = self.verification_code_path
        if path is None or not path.exists():
            return None
        return path.read_text(encoding="utf-8").strip() or None

    def has_verification_code(self) -> bool:
        """本人認証のコードが提供されているか。ファイルは読むだけで消さない。

        読めないファイルは未提供として扱う。待機ループは `run_cycle` の例外処理の外で
        呼ばれるため、ここで例外を送出すると常駐プロセスが落ちる。
        """
        try:
            return self._read_verification_code() is not None
        except (OSError, ValueError):
            logger.warning("Failed to read verification code file")
            return False

    def _discard_verification_code(self) -> None:
        """ワンタイムコードのファイルを削除する。拒否されたコードを送り直さないため。"""
        try:
            self.verification_code_path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Failed to delete verification code file")

    def _verify(self, page: Page) -> None:
        """本人認証ページ `page` に対し、提供されたコードを送って認証を完了する。

        送信が `FetchError` で失敗しても、コードファイルと認証待ちの状態は残す。
        次サイクルで本人認証ページへ戻り、資格情報を送り直さずに済むようにするため。
        """
        code = self._read_verification_code()
        if code is None:
            self._awaiting_verification = True
            raise VerificationRequired("Email verification code is required")
        if not CSRF_RE.search(page.text):
            raise LoginError("CSRF token not found on verification page")

        self._awaiting_verification = True
        r = self._browser.submit_form({VERIFICATION_CODE_FIELD: code})
        self._discard_verification_code()
        self._awaiting_verification = False
        if not _has_logout_link(r):
            raise LoginError("Verification code was rejected")
        logger.info("Email verification succeeded")

    def login(self) -> None:
        """asken.jp に認証し、失敗したら LoginError を送出する。

        本人認証 (メール認証コード) が必要で、コードが未提供なら VerificationRequired を
        送出する。終了時は成否にかかわらずセッション状態を保存する。
        """
        try:
            self._login()
        finally:
            self._save_session()

    def _login(self) -> None:
        """`login` の本体。

        ブラウザのセッションがすでに認証済みなら何もしない。その場合 asken.jp は
        `/login` に対してログインフォームを返さず、トップページへリダイレクトする。
        ただし、どちらか一方のシグナルだけ (`/login` からの無関係なリダイレクト、
        またはページ内の偶然の "logout" 一致) では本当の失敗を誤判定しうるため、
        最終 URL が `/login` でないことと、遷移先ページの「ログアウト」リンクの目印の
        両方が揃って初めて認証済みとみなす。
        """
        if self._awaiting_verification:
            r = self._browser.get(f"{BASE_URL}{VERIFICATION_PATH}")
            if _is_verification_page(r):
                self._verify(r)
                return
            self._awaiting_verification = False

        r = self._browser.get(f"{BASE_URL}/login")
        if _is_verification_page(r):
            self._verify(r)
            return
        redirected_away_from_login = (
            urlparse(r.url).path.rstrip("/") != "/login"
        )
        if redirected_away_from_login and _has_logout_link(r):
            return
        if not CSRF_RE.search(r.text):
            # logger.exception の breadcrumb として GlitchTip にも残る
            logger.warning("Unexpected login page: %s", _describe_page(r))
            raise LoginError("CSRF token not found on login page")

        logger.info("Submitting login form")
        r2 = self._browser.submit_form(
            {
                LOGIN_EMAIL_FIELD: self.email,
                LOGIN_PASSWORD_FIELD: self.password,
            }
        )
        if _is_verification_page(r2):
            self._verify(r2)
        elif not _has_logout_link(r2):
            raise LoginError("Login failed (no logout link found in response)")

    def fetch_meal(self, meal_type: str, date: str) -> MealRecord:
        """1 つの日付・食事区分のメニュー項目と写真を取得する。"""
        r = self._browser.get(f"{BASE_URL}/wsp/meal/{meal_type}/{date}")
        _ensure_not_login_page(r, date)

        m = EAT_DATAS_RE.search(r.text)
        if not m:
            raise UnexpectedPage(
                f"Meal data not found in response for {meal_type} {date}"
            )
        eat_datas = json.loads(m.group(1))
        items = []
        for item_hash, item in eat_datas.items():
            items.append(
                {
                    "item_hash": item_hash,
                    "menu_id": item.get("menu_id"),
                    "menu_name": item.get("menu_name"),
                    "quantity": item.get("menu_quantity"),
                    "energy_kcal": item.get("energy"),
                }
            )

        photo_paths = sorted(set(PHOTO_PATH_RE.findall(r.text)))
        photo_hashes: dict[str, str] = {}
        for p in photo_paths:
            parts = p.rstrip("/").split("/")
            if len(parts) >= 5:
                photo_hash = parts[-2]
                photo_hashes[photo_hash] = (
                    "/".join(parts[:-1]) + "/fit_380x380"
                )

        return MealRecord(
            meal_type=meal_type,
            meal_label=MEAL_LABEL[meal_type],
            items=items,
            photo_urls=list(photo_hashes.values()),
        )

    def fetch_summary(self, date: str) -> DailySummary | None:
        """日付の栄養サマリーを取得する。なければ None を返す。

        日付はパスセグメント (`/wsp/advice/{date}`) で渡す必要がある。このエンドポイントは
        クエリパラメータ `diary_date` を黙って無視し、常に当日のデータを返すため。
        """
        r = self._browser.get(f"{BASE_URL}/wsp/advice/{date}")
        _ensure_not_login_page(r, date)
        m = SUMMARY_COMMENT_RE.search(r.text)
        if not m:
            return None
        nutrition = [
            NutritionRow(
                name=name,
                status=status,
                value=value,
                target_range=target_range,
            )
            for name, status, value, target_range in NUTRITION_ROW_RE.findall(
                r.text
            )
        ]
        return DailySummary(
            comment=_clean_summary_comment(m.group(1)), nutrition=nutrition
        )

    def download_photo(self, url_path: str) -> bytes:
        """食事の写真をダウンロードし、生のバイト列を返す。"""
        return self._browser.get_bytes(f"{BASE_URL}{url_path}")
