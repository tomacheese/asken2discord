"""あすけんの食事記録と日次サマリーを取得し、Discord に投稿・編集する常駐プロセス。

食事はプレーンテキスト + 画像添付、日次サマリーは embed で投稿する。

スケジューリングは cron やタイマーではなくこのプロセス自身のループで行うため、
コンテナは起動し続けるだけでよい。
各サイクルでは、あすけんにログインして対象日・食事区分を取得し、
前回サイクルから出力内容が変わった食事・サマリーについて Discord メッセージを投稿または編集する。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import logging
import os
import signal
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from zoneinfo import ZoneInfo

import requests
import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration

from asken_client import (
    MEAL_TYPES,
    AskenClient,
    LoginError,
    MealRecord,
    VerificationRequired,
)
from browser import FetchError, PlaywrightBrowser
from discord_client import DiscordError, DiscordWebhookClient, MessageNotFound
from message_builder import build_meal_message, build_summary_embed
from record_store import build_record, save_record
import state as state_store

JST = ZoneInfo("Asia/Tokyo")

# SENTRY_DSN が未設定なら自動的に無効になる。そのため、変数の有無で分岐せず
# 無条件に呼んでも安全。
sentry_sdk.init(
    dsn=os.environ.get("SENTRY_DSN"),
    traces_sample_rate=0.0,
    # ローカル変数に Config (ログイン認証情報や Webhook URL) が含まれるため送信しない。
    data_collection={"stack_frame_variables": False},
    # SDK 3 は event_level の既定が None で logger.error がイベントにならない。
    # level=None は INFO 以上のログを Sentry Logs へ送らないための指定。
    integrations=[LoggingIntegration(level=None, event_level=logging.ERROR)],
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("asken2discord")

# message_builder の出力形式を変えたときに上げる。再計算したハッシュが保存済みの
# ものと一致しなくなり、投稿済みメッセージが再描画される。
MESSAGE_FORMAT_VERSION = 7

# 日次サマリーの状態スロットのキー。"advice" のまま変えてはいけない。
# 投稿済みサマリーメッセージが state.json に保存されているキーであり、変更すると
# それらが孤立して、その場で編集されず重複投稿されてしまう。
SUMMARY_SLOT_KEY = "advice"

_shutdown = threading.Event()


@dataclass(frozen=True)
class Config:
    """プロセスの環境変数から解決した実行時設定。"""

    asken_username: str
    asken_password: str
    discord_webhook: str
    track_days: int
    interval_seconds: int
    state_path: Path
    data_dir: Path
    run_once: bool
    cookie_path: Path
    verification_code_path: Path
    chromium_path: str
    verification_poll_interval_seconds: int
    verification_poll_timeout_seconds: int

    @classmethod
    def from_env(cls) -> Config:
        """環境変数から Config を組み立てる。

        必須変数が未設定なら、黙ってデフォルト値を使わず KeyError を送出する。
        秘匿情報でない変数の既定値は Dockerfile の ENV にあるため、コード側で
        二重に既定値を持たず、ここでは必須として読む。
        """
        config = cls(
            asken_username=os.environ["ASKEN_USERNAME"],
            asken_password=os.environ["ASKEN_PASSWORD"],
            discord_webhook=os.environ["DISCORD_WEBHOOK"],
            track_days=int(os.environ["ASKEN_TRACK_DAYS"]),
            interval_seconds=int(os.environ["INTERVAL_SECONDS"]),
            state_path=Path(os.environ["STATE_FILE"]),
            data_dir=Path(os.environ["DATA_DIR"]),
            run_once=os.environ.get("RUN_ONCE", "").lower()
            in ("1", "true", "yes"),
            cookie_path=Path(os.environ["COOKIE_FILE"]),
            verification_code_path=Path(os.environ["VERIFICATION_CODE_FILE"]),
            chromium_path=os.environ["CHROMIUM_PATH"],
            verification_poll_interval_seconds=int(
                os.environ["VERIFICATION_POLL_INTERVAL_SECONDS"]
            ),
            verification_poll_timeout_seconds=int(
                os.environ["VERIFICATION_POLL_TIMEOUT_SECONDS"]
            ),
        )
        if config.verification_poll_interval_seconds <= 0:
            raise ValueError(
                "VERIFICATION_POLL_INTERVAL_SECONDS must be positive, got "
                f"{config.verification_poll_interval_seconds}"
            )
        if config.verification_poll_timeout_seconds < 0:
            raise ValueError(
                "VERIFICATION_POLL_TIMEOUT_SECONDS must not be negative, got "
                f"{config.verification_poll_timeout_seconds}"
            )
        return config


def wait_for_verification_code(
    client: AskenClient, *, interval: float, timeout: float
) -> bool:
    """本人認証のコードが置かれるまで待つ。置かれたら True、上限超過・停止要求なら False。

    確認はコードファイルの有無だけで、あすけんへは何も送らない。待ちの間に資格情報の
    再送信や認証メールの再送を起こさないため。
    """
    deadline = time.monotonic() + timeout
    while not _shutdown.is_set():
        if client.has_verification_code():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        _shutdown.wait(min(interval, remaining))
    return False


def content_hash(meal: MealRecord) -> str:
    """食事メッセージの出力に影響するすべての要素を対象にしたハッシュを計算する。"""
    payload = {
        "format_version": MESSAGE_FORMAT_VERSION,
        "items": meal.items,
        "photo_urls": meal.photo_urls,
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def day_meals_hash(meals: list[MealRecord]) -> str:
    """1 日分の入力済みメニュー項目のハッシュを計算する。サマリー更新の要否判定に使う。

    あすけんは、何も入力が変わらなくても取得のたびにサマリーコメントをランダムに別の
    言い回しへ差し替える。コメント本文をハッシュすると、毎サイクルメッセージが
    「更新」されてしまう。そこで 1 日分のメニュー項目をハッシュし、実際の入力内容が
    変わったときだけサマリーを更新する。
    """
    payload = {
        "format_version": MESSAGE_FORMAT_VERSION,
        "items": [meal.items for meal in meals],
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def track_dates(today: dt.date, num_days: int) -> list[dt.date]:
    """追跡対象の日付を、古い順で今日が最後になるように返す。"""
    return [today - dt.timedelta(days=i) for i in range(num_days - 1, -1, -1)]


def _post_or_edit(
    discord: DiscordWebhookClient,
    slot: dict | None,
    content: str,
    files: list[tuple[str, bytes, str]],
    *,
    log_context: str,
    embeds: list[dict] | None = None,
) -> str | None:
    """新規メッセージを投稿するか、スロットの既存メッセージを編集し、メッセージ ID を返す。

    Discord への失敗時は送出せず None を返す。呼び出し側がこの項目だけを
    スキップし、サイクルの残りの処理を続けられるようにするため。
    """
    with sentry_sdk.isolation_scope() as scope:
        try:
            if slot:
                try:
                    discord.edit_message(
                        slot["message_id"], content, files, embeds
                    )
                    return slot["message_id"]
                except MessageNotFound:
                    return discord.post_message(content, files, embeds)
            return discord.post_message(content, files, embeds)
        except (DiscordError, requests.RequestException) as exc:
            scope.clear_breadcrumbs()
            logger.error(
                "Discord post/edit failed for %s (%s)",
                log_context,
                type(exc).__name__,
            )
            return None


def _download_photos(
    client: AskenClient,
    data_dir: Path,
    date_str: str,
    meal_type: str,
    meal: MealRecord,
) -> list[tuple[str, bytes]]:
    """食事の写真をダウンロードし、Discord 添付用の (ファイル名, バイト列) を返す。

    ダウンロードの失敗は `FetchError` として送出する。ローカル保存の
    失敗はログに残すだけで続行する。保存は Discord 投稿を止める理由にならないため。
    """
    photo_files = []
    for i, photo_url in enumerate(meal.photo_urls, start=1):
        photo_bytes = client.download_photo(photo_url)
        photo_files.append((f"{date_str}_{meal_type}_{i}.jpg", photo_bytes))
        try:
            photos_dir = data_dir / date_str / "photos"
            photos_dir.mkdir(parents=True, exist_ok=True)
            (photos_dir / f"{meal_type}_{i}.jpg").write_bytes(photo_bytes)
        except OSError:
            logger.exception(
                "Failed to save photo for %s %s", date_str, meal_type
            )
    return photo_files


def run_cycle(
    client: AskenClient,
    discord: DiscordWebhookClient,
    state: dict,
    *,
    num_days: int,
    data_dir: Path,
) -> dict:
    """取得と同期を 1 サイクル実行し、更新後の状態を返す。"""
    client.login()
    today = dt.datetime.now(JST).date()

    for date in track_dates(today, num_days):
        date_str = date.isoformat()
        try:
            meals = {
                meal_type: client.fetch_meal(meal_type, date_str)
                for meal_type in MEAL_TYPES
            }
            summary = client.fetch_summary(date_str)
        except ValueError:
            # 保存と投稿を飛ばし、直前の正常な record を保持する。
            logger.exception("Failed to fetch %s", date_str)
            continue

        # Discord 投稿のスキップ判定より前に保存し、投稿済みの日も毎サイクル更新する。
        try:
            save_record(
                data_dir,
                date_str,
                build_record(date_str, meals, summary, dt.datetime.now(JST)),
            )
        except OSError:
            logger.exception("Failed to save record for %s", date_str)

        for meal_type, meal in meals.items():
            slot = state_store.get_slot(state, date_str, meal_type)
            if not meal.has_content and not slot:
                continue

            new_hash = content_hash(meal)

            if slot and slot["hash"] == new_hash:
                continue

            try:
                photo_files = _download_photos(
                    client, data_dir, date_str, meal_type, meal
                )
            except FetchError:
                logger.exception(
                    "Failed to download photo for %s %s", date_str, meal_type
                )
                continue

            message_content, files = build_meal_message(
                date_str=date_str,
                meal=meal,
                photo_files=photo_files,
            )

            message_id = _post_or_edit(
                discord,
                slot,
                message_content,
                files,
                log_context=f"{date_str} {meal_type}",
            )
            if message_id is None:
                continue

            state_store.set_slot(
                state,
                date_str,
                meal_type,
                content_hash=new_hash,
                message_id=message_id,
            )
            logger.info(
                "%s %s -> %s (message_id=%s)",
                date_str,
                meal.meal_label,
                "edited" if slot else "posted",
                message_id,
            )

        if summary:
            new_day_hash = day_meals_hash(list(meals.values()))
            summary_slot = state_store.get_slot(
                state, date_str, SUMMARY_SLOT_KEY
            )
            if not summary_slot or summary_slot["hash"] != new_day_hash:
                embed = build_summary_embed(date_str=date_str, summary=summary)
                message_id = _post_or_edit(
                    discord,
                    summary_slot,
                    "",
                    [],
                    log_context=f"{date_str} summary",
                    embeds=[embed],
                )
                if message_id is not None:
                    state_store.set_slot(
                        state,
                        date_str,
                        SUMMARY_SLOT_KEY,
                        content_hash=new_day_hash,
                        message_id=message_id,
                    )
                    logger.info(
                        "%s summary -> %s (message_id=%s)",
                        date_str,
                        "edited" if summary_slot else "posted",
                        message_id,
                    )

    return state


def _request_shutdown(signum: int, frame: FrameType | None) -> None:
    """現在のサイクルの終了後にメインループを止めるよう要求するシグナルハンドラ。"""
    logger.info(
        "Received signal %s, shutting down after current cycle", signum
    )
    _shutdown.set()


def main() -> None:
    """設定を読み込み、中断されるまで取得サイクルを繰り返す。"""
    config = Config.from_env()

    signal.signal(signal.SIGTERM, _request_shutdown)
    signal.signal(signal.SIGINT, _request_shutdown)

    with (
        AskenClient(
            config.asken_username,
            config.asken_password,
            browser_factory=lambda state: PlaywrightBrowser(
                config.chromium_path, state
            ),
            cookie_path=config.cookie_path,
            verification_code_path=config.verification_code_path,
        ) as client,
        DiscordWebhookClient(config.discord_webhook) as discord,
    ):
        while not _shutdown.is_set():
            state = state_store.load_state(config.state_path)
            awaiting_code = False
            try:
                state = run_cycle(
                    client,
                    discord,
                    state,
                    num_days=config.track_days,
                    data_dir=config.data_dir,
                )
            except VerificationRequired:
                awaiting_code = True
                # 毎サイクルのスタックトレースと Sentry イベントを避けるため警告に留める。
                logger.warning(
                    "Waiting for asken.jp email verification code: "
                    "write it to %s",
                    config.verification_code_path,
                )
            except LoginError:
                logger.exception("Login to asken.jp failed")
            except Exception:
                # 1 サイクルの失敗で常駐プロセスを落としてはならない。
                logger.exception("Unexpected error during cycle")
            finally:
                state_store.save_state(config.state_path, state)

            if config.run_once:
                break
            if awaiting_code:
                # コードの有効期限が通常の取得間隔より短いと、次サイクルまで待つ間に
                # 期限切れ・再発行を繰り返す。置かれ次第、同じセッションで送信する。
                if wait_for_verification_code(
                    client,
                    interval=config.verification_poll_interval_seconds,
                    timeout=config.verification_poll_timeout_seconds,
                ):
                    continue
                if _shutdown.is_set():
                    break
                logger.warning(
                    "Gave up waiting for asken.jp email verification code "
                    "after %s seconds",
                    config.verification_poll_timeout_seconds,
                )
            logger.info(
                "Sleeping %s seconds until next cycle", config.interval_seconds
            )
            if _shutdown.wait(config.interval_seconds):
                break


if __name__ == "__main__":
    main()
