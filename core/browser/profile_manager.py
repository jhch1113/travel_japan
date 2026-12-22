"""Persistent Chrome profile manager for manual Google SSO / Passkey / 2FA login sessions.

Security invariants:
- Uses dedicated per-provider profile folders (`./.browser_profile/<provider>`) with `0700` permissions.
- Never reads, extracts, serializes, or logs cookies, tokens, passwords, or session secrets.
- Strictly blocks browser execution when `ExecutionMode.PUBLIC_API` is active.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from core.models.query import ExecutionMode


MACOS_CHROME_CANDIDATES: tuple[Path, ...] = (
    Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
)


def find_chrome_executable() -> Path | None:
    """Locate the native Google Chrome binary (macOS, Linux, Windows) for manual user login."""
    for candidate in MACOS_CHROME_CANDIDATES:
        if candidate.is_file():
            return candidate
    for env_var in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env_var)
        if base:
            win_chrome = Path(base) / "Google" / "Chrome" / "Application" / "chrome.exe"
            if win_chrome.is_file():
                return win_chrome
    for bin_name in ("google-chrome", "google-chrome-stable", "chromium", "chrome"):
        found = shutil.which(bin_name)
        if found:
            return Path(found)
    return None


def build_native_login_command(
    chrome_executable: Path,
    profile_dir: Path,
    login_url: str,
) -> list[str]:
    """Build a plain native Chrome CLI command with an isolated user-data-dir (no WebDriver flags)."""
    return [
        str(chrome_executable),
        f"--user-data-dir={profile_dir.resolve()}",
        "--no-first-run",
        "--no-default-browser-check",
        login_url,
    ]


PROVIDER_LOGIN_URLS: dict[str, str] = {
    "airbnb": "https://www.airbnb.com/login",
    "booking": "https://account.booking.com/sign-in",
    "agoda": "https://www.agoda.com/account/signin.html",
    "hotels": "https://jp.hotels.com/login",
    "rakuten": "https://travel.rakuten.com/kor/ko-kr/",
}

META_FILENAME = ".stayfinder_meta.json"


def assert_personal_mode_allowed(mode: ExecutionMode) -> None:
    """Guardrail preventing any browser profile access in `public_api` mode."""
    if mode != ExecutionMode.LOCAL_PERSONAL:
        raise PermissionError(
            f"로컬 브라우저 세션 기능은 'local_personal' 모드에서만 허용됩니다 (현재 모드: '{mode.value}')."
        )


class BrowserProfileManager:
    """Manages local macOS Chrome persistent user-data directories per travel platform."""

    def __init__(self, base_dir: str | Path = Path(".browser_profile")) -> None:
        self.base_dir = Path(base_dir)

    def normalize_provider(self, provider: str) -> str:
        key = provider.strip().lower()
        if key not in PROVIDER_LOGIN_URLS:
            allowed = ", ".join(sorted(PROVIDER_LOGIN_URLS))
            raise ValueError(
                f"지원하지 않는 로그인 플랫폼입니다: '{provider}' (지원 목록: {allowed})"
            )
        return key

    def profile_dir_for(self, provider: str) -> Path:
        key = self.normalize_provider(provider)
        return self.base_dir / key

    def ensure_secure_profile_dir(self, provider: str) -> Path:
        """Create base and provider profile directories with owner-only (0700) permissions."""
        self.base_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.base_dir, 0o700)
        except OSError:
            pass

        p_dir = self.profile_dir_for(provider)
        p_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(p_dir, 0o700)
        except OSError:
            pass
        return p_dir

    def is_profile_initialized(self, provider: str) -> bool:
        p_dir = self.profile_dir_for(provider)
        return (p_dir / META_FILENAME).exists() or (p_dir / "Default").exists()

    def list_profile_statuses(self) -> list[dict[str, Any]]:
        """Return non-sensitive metadata for each supported platform profile."""
        statuses: list[dict[str, Any]] = []
        for prov in ("airbnb", "booking", "agoda", "hotels", "rakuten"):
            p_dir = self.profile_dir_for(prov)
            meta_file = p_dir / META_FILENAME
            last_login = None
            if meta_file.exists():
                try:
                    meta = json.loads(meta_file.read_text(encoding="utf-8"))
                    last_login = meta.get("last_login_at")
                except (OSError, ValueError):
                    last_login = None
            statuses.append(
                {
                    "provider": prov,
                    "initialized": self.is_profile_initialized(prov),
                    "last_login_at": last_login,
                    "profile_dir": str(p_dir),
                }
            )
        return statuses

    def clear_profile(self, provider: str) -> bool:
        p_dir = self.profile_dir_for(provider)
        if not p_dir.exists():
            return False
        shutil.rmtree(p_dir)
        return True

    async def interactive_login(self, provider: str) -> None:
        """Open native Google Chrome directly (without Playwright/WebDriver) for manual user login."""
        key = self.normalize_provider(provider)
        p_dir = self.ensure_secure_profile_dir(key)
        login_url = PROVIDER_LOGIN_URLS[key]
        chrome_bin = find_chrome_executable()
        if chrome_bin is None:
            raise FileNotFoundError(
                "정식 Google Chrome 실행 파일을 찾을 수 없습니다. "
                "/Applications/Google Chrome.app이 설치되어 있는지 확인해 주세요."
            )

        cmd = build_native_login_command(chrome_bin, p_dir, login_url)
        print(
            f"\n🔐 [{key.upper()}] 전용 정식 Chrome 프로필을 실행합니다: {p_dir.resolve()}\n"
            "   Playwright 자동화 플래그 없이 일반 Chrome으로 열리므로 Google 로그인·패스키·2단계 인증을 정상 사용할 수 있습니다.\n"
            "   (비밀번호·쿠키·토큰은 코드나 로그로 수집되지 않으며 로컬 Chrome 프로필에만 저장됩니다.)"
        )

        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            input(
                f"\n👉 [{key.upper()}] 열린 Chrome 창에서 직접 로그인을 완료한 뒤 [Enter]를 누르면 해당 전용 프로필 창을 안전하게 종료하고 세션을 저장합니다..."
            )
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)

        meta = {
            "provider": key,
            "last_login_at": datetime.now(timezone.utc).isoformat(),
            "channel": "chrome_native",
        }
        meta_path = p_dir / META_FILENAME
        meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
        try:
            os.chmod(meta_path, 0o600)
        except OSError:
            pass
        print(f"✓ [{key.upper()}] 로컬 브라우저 로그인 프로필이 저장되었습니다.")
