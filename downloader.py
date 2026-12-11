
#!/usr/bin/env python3
"""Google Drive Sequential Downloader.

Features:
- Sequential downloads with retries.
- Google browser authentication using Chrome cookies.
- Resume support through gdown.
- SHA-256 integrity verification.
- Persistent JSON state keyed by Google Drive file ID.
- Recovery after interrupted publication.
- Atomic JSON writes and file publication.
- Safe filename collision handling.
- Quota error detection.
- Linux single-instance lock.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

try:
    import gdown
except ImportError:
    gdown = None


# ============================= CONFIGURATION ==============================

SCRIPT_DIR = Path(__file__).resolve().parent

LINKS_FILE = Path(
    os.environ.get("LINKS_FILE", str(SCRIPT_DIR / "links.txt"))
).expanduser()

DOWNLOAD_DIR = Path(
    os.environ.get("DOWNLOAD_DIR", str(SCRIPT_DIR / "downloads"))
).expanduser()

LOG_DIR = Path(
    os.environ.get("LOG_DIR", str(SCRIPT_DIR / "logs"))
).expanduser()

MAX_RETRIES = int(os.environ.get("MAX_RETRIES", "5"))
RETRY_DELAY = float(os.environ.get("RETRY_DELAY", "5"))

GDOWN_BROWSER = os.environ.get(
    "GDOWN_BROWSER", "chrome"
).strip().lower()

STATE_DIR = DOWNLOAD_DIR / ".downloader" / "state"
PARTIAL_DIR = DOWNLOAD_DIR / ".downloader" / "partial"

SUCCESS_LOG = LOG_DIR / "success.log"
FAILED_LOG = LOG_DIR / "failed.log"
LOCK_FILE = LOG_DIR / ".download.lock"

STATE_VERSION = 2

QUOTA_ERROR = (
    "too many users have viewed or downloaded this file recently"
)


# ============================= UTILITIES ==================================

def log(message: str) -> None:
    print(
        f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}",
        flush=True,
    )


def append_line(path: Path, value: str) -> None:
    with path.open("a", encoding="utf-8") as stream:
        stream.write(value + "\n")
        stream.flush()


def write_lines(path: Path, values: list[str]) -> None:
    """Replace a text file atomically."""

    temp = path.with_name(
        path.name + "." + uuid.uuid4().hex + ".tmp"
    )

    try:
        with temp.open("w", encoding="utf-8") as stream:
            for value in values:
                stream.write(value + "\n")

            stream.flush()
            os.fsync(stream.fileno())

        os.replace(temp, path)

    finally:
        temp.unlink(missing_ok=True)


def safe_filename(name: str) -> str:
    name = name.replace("\\", "/").split("/")[-1].strip()

    name = re.sub(r"[\x00-\x1f\x7f]", "_", name)
    name = re.sub(r'[<>:"|?*]', "_", name).strip(" .")

    if name in ("", ".", ".."):
        name = "google_drive_file"

    return name[:240]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()

    with path.open("rb") as stream:
        for chunk in iter(
            lambda: stream.read(1024 * 1024), b""
        ):
            digest.update(chunk)

    return digest.hexdigest()


def fsync_directory(path: Path) -> None:
    """Best-effort directory sync after atomic rename."""

    try:
        fd = os.open(str(path), os.O_RDONLY)

        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    except OSError:
        pass


def atomic_json(path: Path, data: dict) -> None:
    temp = path.with_name(
        path.name + "." + uuid.uuid4().hex + ".tmp"
    )

    try:
        with temp.open("w", encoding="utf-8") as stream:
            json.dump(
                data,
                stream,
                indent=2,
                ensure_ascii=False,
            )

            stream.flush()
            os.fsync(stream.fileno())

        os.replace(temp, path)
        fsync_directory(path.parent)

    finally:
        temp.unlink(missing_ok=True)


def load_state(path: Path) -> dict:
    try:
        data = json.loads(
            path.read_text(encoding="utf-8")
        )

        return data if isinstance(data, dict) else {}

    except (OSError, json.JSONDecodeError):
        return {}


def is_quota_error(error: str) -> bool:
    return QUOTA_ERROR in error.lower()


# ============================= GOOGLE AUTHENTICATION =====================

def initialize_browser_cookies(url: str) -> None:
    """
    Import Google cookies from the signed-in browser.

    gdown saves cookies to:
        ~/.cache/gdown/cookies.txt

    The Python API reuses this file with use_cookies=True.
    """

    command = [
        sys.executable,
        "-m",
        "gdown",
        "--quiet",
        "--cookies-from-browser",
        GDOWN_BROWSER,
        "--json",
        url,
    ]

    log(
        f"[AUTH] Importing Google cookies "
        f"from {GDOWN_BROWSER}..."
    )

    try:
        result = subprocess.run(
            command,
            cwd=PARTIAL_DIR,
            capture_output=True,
            text=True,
            timeout=120,
        )

    except subprocess.TimeoutExpired:
        raise RuntimeError(
            "Browser cookie extraction timed out."
        )

    if result.returncode != 0:
        error = (
            result.stderr.strip()
            or result.stdout.strip()
            or "Unknown browser authentication error."
        )

        raise RuntimeError(
            "Could not import Google browser cookies.\n"
            f"{error}\n"
            "Check that you are signed in to Google "
            "and that the browser is supported."
        )

    try:
        data = json.loads(result.stdout)

        if not isinstance(data, list) or not data:
            raise ValueError("No file information returned.")

    except (json.JSONDecodeError, ValueError):
        raise RuntimeError(
            "gdown could not validate the browser session "
            "or resolve the Google Drive URL."
        )

    log("[AUTH] Google browser cookies imported successfully.")


# ============================= GOOGLE DRIVE URLS =========================

def drive_file_id(url: str) -> str:
    """Extract a Drive file ID from common URL formats."""

    url = url.strip()

    patterns = (
        r"/file/d/([A-Za-z0-9_-]+)",
        r"/d/([A-Za-z0-9_-]+)",
        r"[?&]id=([A-Za-z0-9_-]+)",
    )

    for pattern in patterns:
        match = re.search(pattern, url)

        if match:
            return match.group(1)

    raise ValueError(
        "Unsupported Google Drive URL. Expected a shared file link "
        "such as https://drive.google.com/file/d/FILE_ID/view "
        "or https://drive.google.com/open?id=FILE_ID"
    )


def normalize_drive_url(url: str) -> str:
    file_id = drive_file_id(url)

    return f"https://drive.google.com/uc?id={file_id}"


def state_path_for(file_id: str) -> Path:
    return STATE_DIR / f"{file_id}.json"


# ============================= DESTINATION HANDLING =======================

def destination_from_state(state: dict) -> Path | None:
    filename = state.get("filename")

    if not isinstance(filename, str) or not filename:
        return None

    return DOWNLOAD_DIR / safe_filename(filename)


def choose_destination(
    filename: str,
    file_id: str,
) -> Path:
    """Avoid overwriting unrelated existing files."""

    clean_name = safe_filename(filename)
    destination = DOWNLOAD_DIR / clean_name

    if not destination.exists():
        return destination

    stem = destination.stem
    suffix = destination.suffix

    candidate = DOWNLOAD_DIR / (
        f"{stem}-{file_id[:10]}{suffix}"
    )

    counter = 1

    while candidate.exists():
        candidate = DOWNLOAD_DIR / (
            f"{stem}-{file_id[:10]}-{counter}{suffix}"
        )

        counter += 1

    return candidate


def atomic_publish(
    source: Path,
    destination: Path,
) -> None:
    """Publish a completed file atomically."""

    import errno

    destination.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    try:
        os.replace(source, destination)
        fsync_directory(destination.parent)
        return

    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise

    temp = destination.with_name(
        destination.name
        + "."
        + uuid.uuid4().hex
        + ".publishing"
    )

    try:
        shutil.copy2(source, temp)

        with temp.open("rb") as stream:
            os.fsync(stream.fileno())

        os.replace(temp, destination)
        fsync_directory(destination.parent)

        source.unlink(missing_ok=True)

    finally:
        temp.unlink(missing_ok=True)


# ============================= EXISTING DOWNLOAD DETECTION ================

def already_downloaded(
    file_id: str,
    state_file: Path,
) -> bool:
    """Verify previous download and recover prepared state."""

    state = load_state(state_file)

    if state.get("file_id") != file_id:
        return False

    destination = destination_from_state(state)
    expected_hash = state.get("sha256")

    if destination is None:
        return False

    if not isinstance(expected_hash, str):
        return False

    if not destination.is_file():
        return False

    try:
        actual_hash = sha256_file(destination)

    except OSError as exc:
        log(
            f"[WARNING] Cannot verify "
            f"{destination.name}: {exc}"
        )

        return False

    if actual_hash == expected_hash:
        state["status"] = "complete"
        state["verified_at"] = time.strftime(
            "%Y-%m-%d %H:%M:%S"
        )

        atomic_json(state_file, state)

        log(
            "[SKIPPED] Already downloaded and SHA-256 "
            f"verified: {destination.name}"
        )

        return True

    log(
        "[WARNING] Managed file has a different SHA-256 "
        f"and will be re-downloaded: {destination.name}"
    )

    return False


# ============================= LOCKING ====================================

def acquire_lock():
    try:
        import fcntl

    except ImportError:
        log(
            "[WARNING] fcntl unavailable; "
            "single-instance protection disabled."
        )

        return None

    handle = LOCK_FILE.open("a+")

    try:
        fcntl.flock(
            handle.fileno(),
            fcntl.LOCK_EX | fcntl.LOCK_NB,
        )

    except BlockingIOError:
        handle.close()

        raise RuntimeError(
            "Another downloader instance is already running."
        )

    return handle


# ============================= DOWNLOAD VALIDATION ========================

def validate_download(path: Path) -> None:
    if not path.is_file():
        raise RuntimeError(
            f"Downloaded file was not found: {path}"
        )

    if path.stat().st_size == 0:
        raise RuntimeError("Downloaded file is empty.")

    # Refuse common HTML error pages masquerading as downloads.
    with path.open("rb") as stream:
        sample = stream.read(4096).lstrip().lower()

    if sample.startswith(
        (
            b"<!doctype html",
            b"<html",
            b"<head",
            b"<body",
        )
    ):
        raise RuntimeError(
            "Google Drive returned an HTML page instead "
            "of a file. Check sharing permissions, quota, "
            "or authentication."
        )


# ============================= DOWNLOAD OPERATION ========================

def download_to_staging(
    normalized_url: str,
) -> Path:
    """
    Run gdown from PARTIAL_DIR.

    IMPORTANT:
    fuzzy=True has deliberately been removed because it is
    not supported by the gdown 6.2.0 Python API.
    """

    previous_cwd = Path.cwd()

    try:
        os.chdir(PARTIAL_DIR)

        result = gdown.download(
            url=normalized_url,
            output=None,
            quiet=False,
            resume=True,
            use_cookies=True,
        )

        if not result:
            raise RuntimeError(
                "gdown did not return a downloaded file. "
                "The link may be private, invalid, blocked "
                "by a quota, or require access."
            )

        source = Path(result).expanduser().resolve()

    finally:
        os.chdir(previous_cwd)

    validate_download(source)

    return source


# ============================= SINGLE-FILE DOWNLOAD =======================

def download_one(original_url: str) -> str:
    file_id = drive_file_id(original_url)

    normalized_url = normalize_drive_url(original_url)

    state_file = state_path_for(file_id)

    previous_state = load_state(state_file)

    if already_downloaded(file_id, state_file):
        append_line(SUCCESS_LOG, original_url)
        return "skipped"

    # Preserve the destination name for previously managed files.
    managed_destination = destination_from_state(
        previous_state
    )

    if managed_destination is not None:
        destination = managed_destination
    else:
        destination = None

    last_error = "Unknown error"

    for attempt in range(1, MAX_RETRIES + 1):
        source = None

        try:
            log(f"[GOOGLE DRIVE] File ID: {file_id}")

            log(
                f"[DOWNLOAD] Attempt "
                f"{attempt}/{MAX_RETRIES}"
            )

            log(
                "[INFO] Using authenticated Google browser "
                "cookies when available."
            )

            source = download_to_staging(
                normalized_url
            )

            log("[VERIFY] Calculating SHA-256...")

            digest = sha256_file(source)

            filename = safe_filename(source.name)

            if destination is None:
                destination = choose_destination(
                    filename,
                    file_id,
                )

            # Save publication intent before moving the file.
            prepared_state = {
                "version": STATE_VERSION,
                "file_id": file_id,
                "url": original_url,
                "filename": destination.name,
                "sha256": digest,
                "size": source.stat().st_size,
                "status": "prepared",
                "prepared_at": time.strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
            }

            atomic_json(
                state_file,
                prepared_state,
            )

            atomic_publish(
                source,
                destination,
            )

            source = None

            # Verify the published file.
            published_hash = sha256_file(
                destination
            )

            if published_hash != digest:
                raise RuntimeError(
                    "SHA-256 mismatch after publishing "
                    "the downloaded file."
                )

            completed_state = {
                **prepared_state,
                "status": "complete",
                "downloaded_at": time.strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
                "size": destination.stat().st_size,
            }

            atomic_json(
                state_file,
                completed_state,
            )

            log(f"[SUCCESS] {destination.name}")

            log(
                f"[SIZE] {destination.stat().st_size:,} bytes"
            )

            log(f"[SHA-256] {digest}")

            append_line(
                SUCCESS_LOG,
                original_url,
            )

            return "success"

        except KeyboardInterrupt:
            raise

        except Exception as exc:
            last_error = str(exc)

            # Avoid useless retries for Google's quota error.
            if is_quota_error(last_error):
                log(
                    "[QUOTA LIMIT] Google Drive has "
                    "temporarily restricted this file."
                )

                log(
                    "[ACTION] Wait for the quota to reset "
                    "or ask the owner for an authorized copy."
                )

                break

            log(f"[RETRY] {last_error}")

            if attempt < MAX_RETRIES:
                log(
                    f"[WAIT] Retrying in "
                    f"{RETRY_DELAY} seconds..."
                )

                time.sleep(RETRY_DELAY)

    log(
        f"[FAILED] {original_url}: {last_error}"
    )

    return "failed"


# ============================= URL LOADING ================================

def load_urls(path: Path) -> list[str]:
    urls: list[str] = []

    for raw_line in path.read_text(
        encoding="utf-8-sig"
    ).splitlines():

        line = raw_line.strip()

        if not line or line.startswith("#"):
            continue

        urls.append(line)

    return urls


# ============================= MAIN =======================================

def main() -> int:

    if gdown is None:
        print(
            "Missing dependency: gdown\n"
            "Install it with: "
            "python3 -m pip install -r requirements.txt",
            file=sys.stderr,
        )

        return 2

    if MAX_RETRIES < 1:
        print(
            "MAX_RETRIES must be at least 1",
            file=sys.stderr,
        )

        return 2

    if RETRY_DELAY < 0:
        print(
            "RETRY_DELAY must be >= 0",
            file=sys.stderr,
        )

        return 2

    if not LINKS_FILE.is_file():
        print(
            f"URL list not found: {LINKS_FILE}",
            file=sys.stderr,
        )

        return 2

    DOWNLOAD_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    LOG_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    STATE_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    PARTIAL_DIR.mkdir(
        parents=True,
        exist_ok=True,
    )

    lock_handle = None

    try:
        lock_handle = acquire_lock()

    except Exception as exc:
        print(
            f"Initialization error: {exc}",
            file=sys.stderr,
        )

        return 2

    try:
        try:
            urls = load_urls(LINKS_FILE)

        except OSError as exc:
            print(
                f"Cannot read URL list: {exc}",
                file=sys.stderr,
            )

            return 2

        # -------------------------------------------------
        # Initialize browser authentication once per run.
        # -------------------------------------------------

        first_valid_url = None

        for candidate in urls:
            try:
                first_valid_url = normalize_drive_url(
                    candidate
                )

                break

            except ValueError:
                continue

        if first_valid_url:
            try:
                initialize_browser_cookies(
                    first_valid_url
                )

            except Exception as exc:
                print(
                    f"\n[AUTH ERROR] {exc}",
                    file=sys.stderr,
                )

                print(
                    "\nCheck your browser configuration "
                    "and Google login.",
                    file=sys.stderr,
                )

                return 2

        # -------------------------------------------------
        # Display configuration.
        # -------------------------------------------------

        print("=" * 52)
        print("             GOOGLE DRIVE DOWNLOADER")
        print("=" * 52)

        print(f"URL list:        {LINKS_FILE}")
        print(f"Download folder: {DOWNLOAD_DIR}")
        print(f"Maximum retries: {MAX_RETRIES}")
        print(f"Retry delay:     {RETRY_DELAY}s")
        print(f"URLs:            {len(urls)}")
        print("Mode:            Sequential")
        print("Resume:          Enabled (gdown)")
        print("Authentication:  Browser cookies")
        print(f"Browser:         {GDOWN_BROWSER}")
        print("Integrity:       SHA-256")

        print("=" * 52)

        # -------------------------------------------------
        # Download queue.
        # -------------------------------------------------

        successes = 0
        skipped = 0
        failures = 0

        current_failures: list[str] = []

        for index, url in enumerate(urls, 1):

            print(
                f"\n{'=' * 52}\n"
                f" Download {index}/{len(urls)}\n"
                f"{'=' * 52}"
            )

            try:
                drive_file_id(url)

                result = download_one(url)

                if result == "success":
                    successes += 1

                elif result == "skipped":
                    skipped += 1

                else:
                    failures += 1
                    current_failures.append(url)

            except KeyboardInterrupt:
                print(
                    "\nInterrupted by user. "
                    "Resume may be possible on next run."
                )

                write_lines(
                    FAILED_LOG,
                    current_failures,
                )

                return 130

            except Exception as exc:
                log(
                    "[FAILED] Invalid URL or processing "
                    f"error: {exc}"
                )

                failures += 1
                current_failures.append(url)

        # failed.log represents failures from the latest run.
        # success.log remains an append-only success history.

        write_lines(
            FAILED_LOG,
            current_failures,
        )

        # -------------------------------------------------
        # Final summary.
        # -------------------------------------------------

        print("\n" + "=" * 52)
        print("                    SUMMARY")
        print("=" * 52)

        print(f"Total:       {len(urls)}")
        print(f"Successful:  {successes}")
        print(f"Skipped:     {skipped}")
        print(f"Failed:      {failures}")

        print(f"Success log: {SUCCESS_LOG}")
        print(f"Failure log: {FAILED_LOG}")

        print("=" * 52)

        return 1 if failures else 0

    finally:
        if lock_handle is not None:
            lock_handle.close()


if __name__ == "__main__":

    try:
        raise SystemExit(main())

    except KeyboardInterrupt:
        print(
            "\nInterrupted.",
            file=sys.stderr,
        )

        raise SystemExit(130)

