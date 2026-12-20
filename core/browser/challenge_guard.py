"""Passive anti-bot / CAPTCHA / human-verification detector and immediate pause guard.

Compliance policy:
- NEVER clicks, solves, computes, loops/waits-out, or attempts to bypass any CAPTCHA,
  Turnstile, reCAPTCHA, hCaptcha, PerimeterX, DataDome, or 2FA verification challenge.
- Passively inspects URL, page title, and HTML signals; when detected, immediately halts
  automation and raises `ChallengeDetectedError` (or optionally pauses in interactive CLI
  mode so the human user can decide in their visible Chrome window or skip the source).
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass


class ChallengeDetectedError(RuntimeError):
    """Raised immediately when an anti-bot, CAPTCHA, or human-verification screen is detected."""

    def __init__(self, provider: str, signal: str, url: str = "") -> None:
        self.provider = provider
        self.signal = signal
        self.url = url
        super().__init__(
            f"[{provider}] 본인 인증 또는 보안 확인(CAPTCHA/봇 차단) 화면이 감지되어 자동 작업을 즉시 중단했습니다 "
            f"(감지 신호: {signal}). 열려 있는 브라우저에서 직접 확인하거나 해당 소스를 건너뛰어 주세요."
        )


@dataclass(frozen=True)
class ChallengeInspection:
    challenged: bool
    signal: str | None = None


_CHALLENGE_URL_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("url:captcha_challenge", re.compile(r"(/captcha|/challenge|captcha-delivery\.com|perfdrive\.com)", re.IGNORECASE)),
    ("url:cloudflare_challenge", re.compile(r"challenges\.cloudflare\.com", re.IGNORECASE)),
]

_CHALLENGE_TITLE_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("title:just_a_moment", re.compile(r"^\s*(just a moment|attention required|access denied|security check|pardon our interruption)", re.IGNORECASE)),
    ("title:robot_check", re.compile(r"(robot check|are you a human|verify you are human|사람인지 확인|보안 확인|ロボット)", re.IGNORECASE)),
]

_CHALLENGE_HTML_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("dom:cloudflare_turnstile", re.compile(r'(challenges\.cloudflare\.com/turnstile|id=["\']cf-turnstile["\']|cf-chl-widget)', re.IGNORECASE)),
    ("dom:px_perimeterx", re.compile(r'(id=["\']px-captcha["\']|press\s*(?:&|&amp;|and)\s*hold\s+to\s+confirm)', re.IGNORECASE)),
    ("dom:datadome", re.compile(r"geo\.captcha-delivery\.com", re.IGNORECASE)),
    ("dom:visible_captcha_iframe", re.compile(r'<iframe[^>]+src=["\'][^"\']*(?:hcaptcha\.com|google\.com/recaptcha/api2/anchor|arkoselabs\.com)[^"\']*["\']', re.IGNORECASE)),
    ("text:verify_human_prompt", re.compile(r"(verify you are human|please verify you are a human|pardon our interruption|사람인지 확인해 주세요|로봇이 아님을 확인|あなたが人間であることを確認)", re.IGNORECASE)),
]


def inspect_snapshot_for_challenge(
    *,
    url: str,
    title: str,
    html: str,
) -> ChallengeInspection:
    """Passively inspect static page metadata/HTML snapshot for anti-bot or CAPTCHA gates."""
    for label, pat in _CHALLENGE_URL_PATTERNS:
        if pat.search(url):
            return ChallengeInspection(challenged=True, signal=label)

    for label, pat in _CHALLENGE_TITLE_PATTERNS:
        if pat.search(title):
            return ChallengeInspection(challenged=True, signal=label)

    for label, pat in _CHALLENGE_HTML_PATTERNS:
        if pat.search(html):
            return ChallengeInspection(challenged=True, signal=label)

    return ChallengeInspection(challenged=False, signal=None)


async def guard_page_against_challenge(
    page: object,
    *,
    provider: str,
    allow_interactive_cli_prompt: bool = False,
) -> None:
    """Inspect a live Playwright Page and immediately pause/abort if a challenge is present.

    Never interacts with any challenge widget on the page.
    """
    url = str(getattr(page, "url", "") or "")
    title = await page.title()  # type: ignore[attr-defined]
    html = await page.content()  # type: ignore[attr-defined]

    result = inspect_snapshot_for_challenge(url=url, title=title, html=html)
    if not result.challenged:
        return

    signal = result.signal or "unknown_challenge"

    if allow_interactive_cli_prompt and sys.stdin.isatty():
        print(
            f"\n⚠️  [{provider}] 보안 확인 / 본인 인증 화면({signal})이 감지되어 자동 조회를 즉시 일시 정지했습니다.\n"
            "   우회나 자동 클릭을 절대 수행하지 않습니다.\n"
            "   • 열려 있는 Chrome 창에서 직접 확인을 완료하셨다면 [Enter]를 눌러 재검사하거나,\n"
            "   • 이 플랫폼 조회를 건너뛰려면 's' 입력 후 [Enter]를 눌러 주세요: ",
            end="",
            flush=True,
        )
        choice = input().strip().lower()
        if choice == "s":
            raise ChallengeDetectedError(provider=provider, signal=signal, url=url)

        # Re-inspect once passively after human confirmation; if still gated, abort cleanly
        new_url = str(getattr(page, "url", "") or "")
        new_title = await page.title()  # type: ignore[attr-defined]
        new_html = await page.content()  # type: ignore[attr-defined]
        recheck = inspect_snapshot_for_challenge(
            url=new_url, title=new_title, html=new_html
        )
        if not recheck.challenged:
            return

    raise ChallengeDetectedError(provider=provider, signal=signal, url=url)
