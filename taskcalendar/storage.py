from __future__ import annotations

import calendar
import ctypes
import json
import logging
import os
import shutil
import sqlite3
import sys
import threading
import time
import traceback
from ctypes import wintypes
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from taskcalendar.models import AlertType, CalendarEntry, DaySummary, EntryType, RecurrenceType, Alarm
from taskcalendar.lunar import get_lunar_date


CRYPTPROTECT_UI_FORBIDDEN = 0x1
CRYPTPROTECT_LOCAL_MACHINE = 0x4
logger = logging.getLogger(__name__)


class DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


crypt32 = ctypes.windll.crypt32
kernel32 = ctypes.windll.kernel32


def _bytes_to_blob(data: bytes) -> DATA_BLOB:
    buffer = ctypes.create_string_buffer(data)
    return DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))


def _blob_to_bytes(blob: DATA_BLOB) -> bytes:
    pointer = ctypes.cast(blob.pbData, ctypes.POINTER(ctypes.c_char))
    return pointer[: blob.cbData]


def protect_bytes(data: bytes) -> bytes:
    in_blob = _bytes_to_blob(data)
    out_blob = DATA_BLOB()
    # CRYPTPROTECT_LOCAL_MACHINE binds encryption to the computer rather than the user login credentials,
    # preventing decryption failure when the Windows user changes their password or account credentials.
    flags = CRYPTPROTECT_UI_FORBIDDEN | CRYPTPROTECT_LOCAL_MACHINE
    if not crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "TaskCalendar".encode("utf-16-le"),
        None,
        None,
        None,
        flags,
        ctypes.byref(out_blob),
    ):
        raise ctypes.WinError()
    try:
        return _blob_to_bytes(out_blob)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def unprotect_bytes(data: bytes) -> bytes:
    in_blob = _bytes_to_blob(data)
    out_blob = DATA_BLOB()
    # 1. Standard unprotect with UI_FORBIDDEN (handles both user-mode and machine-mode blobs seamlessly)
    if crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    ):
        try:
            return _blob_to_bytes(out_blob)
        finally:
            kernel32.LocalFree(out_blob.pbData)

    # 2. Fallback with UI_FORBIDDEN | LOCAL_MACHINE
    if crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN | CRYPTPROTECT_LOCAL_MACHINE,
        ctypes.byref(out_blob),
    ):
        try:
            return _blob_to_bytes(out_blob)
        finally:
            kernel32.LocalFree(out_blob.pbData)

    # 3. Fallback with flags=0
    if crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob),
    ):
        try:
            return _blob_to_bytes(out_blob)
        finally:
            kernel32.LocalFree(out_blob.pbData)

    raise ctypes.WinError()


def encrypt_secret(secret_text: str) -> str:
    """문자열 시크릿(API 키 등)을 Windows DPAPI로 암호화하여 hex 문자열로 반환"""
    if not secret_text:
        return ""
    try:
        raw = secret_text.encode("utf-8")
        enc = protect_bytes(raw)
        return enc.hex()
    except Exception as e:
        logger.error("Failed to encrypt secret: %s", e)
        return ""


def decrypt_secret(enc_hex: str) -> str:
    """DPAPI로 암호화된 hex 문자열을 복호화하여 원본 문자열 반환"""
    if not enc_hex or not isinstance(enc_hex, str):
        return ""
    try:
        raw = bytes.fromhex(enc_hex.strip())
        plain = unprotect_bytes(raw)
        return plain.decode("utf-8")
    except Exception as e:
        logger.warning("Failed to decrypt secret: %s", e)
        return ""


# ── 진단 로그 헬퍼 ──────────────────────────────────────────────────────
# 부팅 직후 DB 를 못 읽는 현상의 원인(보안 프로그램 개입 / 파일 손상 / 암호화 키 문제)을
# 구분하기 위해, 파일이 "실제로 어떤 바이트로 읽혔는지"와 실행 환경을 남긴다.

_DPAPI_HEADER = bytes.fromhex("01000000d08c9ddf0115d1118c7a00c04fc297eb")
_SQLITE_HEADER = b"SQLite format 3\x00"


def _classify_header(head: bytes) -> str:
    if not head:
        return "empty"
    if head.startswith(_DPAPI_HEADER[:8]):
        return "dpapi"
    if head.startswith(_SQLITE_HEADER):
        return "sqlite_plain"
    if not any(head):
        return "all_zero"
    return "unknown"


def _file_fingerprint(path: Path) -> str:
    """파일 크기/수정시각/속성/앞부분 바이트를 한 줄로 요약한다."""
    try:
        if not path.exists():
            return f"{path.name}: missing"
        st = path.stat()
        attrs = getattr(st, "st_file_attributes", 0)
        flags = []
        for bit, name in ((0x1, "readonly"), (0x4, "system"), (0x400, "reparse"), (0x800, "compressed"),
                          (0x1000, "offline"), (0x4000, "efs_encrypted"), (0x400000, "recall_on_access")):
            if attrs & bit:
                flags.append(name)
        with path.open("rb") as fh:
            head = fh.read(64)
            tail = b""
            if st.st_size > 64:
                fh.seek(-16, os.SEEK_END)
                tail = fh.read(16)
        zero_ratio = "n/a"
        if st.st_size <= 64 * 1024 * 1024:
            data = path.read_bytes()
            if data:
                zero_ratio = f"{data.count(0) / len(data):.3f}"
        ascii_head = "".join(chr(b) if 32 <= b < 127 else "." for b in head[:48])
        return (
            f"{path.name}: size={st.st_size} mtime={datetime.fromtimestamp(st.st_mtime).isoformat(timespec='seconds')} "
            f"attrs=0x{attrs:x}[{','.join(flags)}] kind={_classify_header(head)} zero_ratio={zero_ratio}\n"
            f"    head={head[:32].hex(' ')}\n    ascii={ascii_head}\n    tail={tail.hex(' ')}"
        )
    except Exception as exc:
        return f"{path.name}: fingerprint_failed {type(exc).__name__}: {exc}"


def _try_decrypt_report(path: Path) -> str:
    """현재 시점에 이 파일을 복호화+SQLite 로 열 수 있는지 시험한 결과."""
    try:
        if not path.exists():
            return "missing"
        raw = path.read_bytes()
        if not raw:
            return "empty"
        try:
            plain = unprotect_bytes(raw)
        except OSError as exc:
            return f"unprotect_failed winerror={getattr(exc, 'winerror', None)} {exc}"
        if not _can_deserialize_sqlite_blob(plain):
            return f"unprotect_ok_but_sqlite_invalid plain_head={plain[:16].hex(' ')}"
        temp_conn = sqlite3.connect(":memory:")
        try:
            temp_conn.deserialize(plain)
            count = temp_conn.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
            last = temp_conn.execute("SELECT MAX(updated_at) FROM entries").fetchone()[0]
        finally:
            temp_conn.close()
        return f"OK entries={count} last_updated={last}"
    except Exception as exc:
        return f"check_failed {type(exc).__name__}: {exc}"


def _system_uptime_seconds() -> float:
    try:
        kernel32.GetTickCount64.restype = ctypes.c_ulonglong
        return kernel32.GetTickCount64() / 1000.0
    except Exception:
        return -1.0


def _foreign_loaded_modules() -> list[str]:
    """프로세스에 로드된 DLL 중 Windows/파이썬 번들 외의 것(보안·DRM 후킹 DLL 추정)."""
    try:
        psapi = ctypes.WinDLL("psapi")
        psapi.EnumProcessModules.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
        psapi.GetModuleFileNameExW.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.LPWSTR, wintypes.DWORD]
        process = wintypes.HANDLE(-1)  # GetCurrentProcess() 의사 핸들
        modules = (ctypes.c_void_p * 1024)()
        needed = wintypes.DWORD()
        if not psapi.EnumProcessModules(process, modules, ctypes.sizeof(modules), ctypes.byref(needed)):
            return ["enum_failed"]
        count = min(needed.value // ctypes.sizeof(ctypes.c_void_p), 1024)
        windir = os.environ.get("WINDIR", r"C:\Windows").lower()
        own_roots = [str(Path(sys.executable).parent).lower()]
        meipass = getattr(sys, "_MEIPASS", "")
        if meipass:
            own_roots.append(str(meipass).lower())
        result: list[str] = []
        buf = ctypes.create_unicode_buffer(1024)
        for i in range(count):
            if not modules[i]:
                continue
            if not psapi.GetModuleFileNameExW(process, ctypes.c_void_p(modules[i]), buf, 1024):
                continue
            name = buf.value
            lowered = name.lower()
            if lowered.startswith(windir) or any(lowered.startswith(r) for r in own_roots):
                continue
            result.append(name)
        return result
    except Exception as exc:
        return [f"enum_error {exc}"]


def _environment_report(include_modules: bool) -> str:
    lines = [
        f"pid={os.getpid()} user={os.environ.get('USERNAME', '')} domain={os.environ.get('USERDOMAIN', '')} "
        f"computer={os.environ.get('COMPUTERNAME', '')}",
        f"exe={sys.executable} frozen={getattr(sys, 'frozen', False)} meipass={getattr(sys, '_MEIPASS', '')}",
        f"argv={sys.argv[1:]} uptime_since_boot={_system_uptime_seconds():.0f}s",
    ]
    temp_dir = Path(os.environ.get("TEMP", ""))
    try:
        mei_dirs = sorted(temp_dir.glob("_MEI*"), key=lambda p: p.stat().st_mtime)
        lines.append(f"temp={temp_dir} leftover_MEI_dirs={len(mei_dirs)}")
        for p in mei_dirs[-5:]:
            lines.append(f"    {p.name} mtime={datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec='seconds')}")
    except Exception as exc:
        lines.append(f"temp_scan_failed {exc}")
    if include_modules:
        mods = _foreign_loaded_modules()
        lines.append(f"foreign_modules({len(mods)}):")
        lines.extend(f"    {m}" for m in mods[:60])
    return "\n".join(lines)


# ── 진단 코드 ────────────────────────────────────────────────────────────
# 업무망 로그 파일을 밖으로 가져올 수 없으므로, 각 로그 종류에 번호를 붙이고
# 날짜별로 "코드×횟수" 를 한 줄로 요약한 파일을 남긴다. 사용자는 이 번호만 전달하면 된다.

DIAG_STAGE_CODES: dict[str, int] = {
    "startup_snapshot": 10,
    "load_encrypted_sqlite_ok": 11,
    "quit_save_done": 12,
    "windows_session_ending": 13,
    "load_skip_empty": 20,
    "load_unprotect_failed": 21,
    "load_plain_sqlite_fallback_ok": 22,
    "load_plain_sqlite_fallback_failed": 23,
    "load_encrypted_sqlite_invalid": 24,
    "load_recovered_from_auto_backup": 25,
    "load_backup_candidate_failed": 26,
    "load_failed_preventing_overwrite": 27,
    "load_no_usable_candidate": 28,
    "database_error_during_init": 29,
    "database_recovery": 29,
    "database_recovery_move_failed": 30,
    "save_blocked_due_to_load_failure": 31,
    "save_write_failed": 32,
    "quit_save_verify_failed": 33,
    "quit_save_exception": 34,
    "vacuum_failed": 35,
    "auto_vacuum_failed": 35,
}

DIAG_CODE_DESCRIPTIONS: dict[int, str] = {
    10: "프로그램 시작",
    11: "DB 정상 로드",
    12: "종료 시 저장 정상 (다시 읽어 확인 OK)",
    13: "윈도우 종료/로그오프 신호 받음",
    20: "DB 파일이 비어 있음",
    21: "DB 해독 실패",
    22: "해독 실패 → 평문 DB 로 읽음",
    23: "해독 실패 → 평문 DB 로도 못 읽음",
    24: "해독은 됐지만 DB 내용 이상",
    25: "자동 백업에서 복구함 (최근 저장분 유실 가능!)",
    26: "백업 후보 파일 읽기 실패",
    27: "복구할 백업 없음 → 덮어쓰기 차단",
    28: "읽을 수 있는 DB 없음",
    29: "DB 손상 오류 → 초기화 복구",
    30: "손상 파일 이동 실패",
    31: "로드 실패 상태라 저장 차단 (비상 파일로 저장)",
    32: "DB 파일 쓰기 실패",
    33: "종료 저장 후 다시 읽기 실패",
    34: "종료 저장 중 예외",
    35: "DB 정리(vacuum) 실패",
    50: "[원인] 실패 파일 = 정상 암호화 형식 (키/권한 문제 의심)",
    51: "[원인] 실패 파일 = 알 수 없는 머리말 (보안·DRM 개입 의심)",
    52: "[원인] 실패 파일 = 전부 0 (디스크 기록 손상)",
    53: "[원인] 실패 파일 = 평문 SQLite",
    54: "[원인] 실패 시 외부(보안·DRM 추정) DLL 감지",
    55: "[환경] 부팅 후 3분 이내 실행 (자동 실행)",
    56: "[환경] TEMP 에 남은 _MEI 폴더 10개 이상 (exe 압축 풀기 실패 흔적)",
    60: "[재확인] 실패 파일이 15초 뒤 정상으로 열림",
    61: "[재확인] 실패 파일이 1분 뒤 정상으로 열림",
    62: "[재확인] 실패 파일이 5분 뒤 정상으로 열림",
    63: "[재확인] 실패 파일이 30분 뒤 정상으로 열림",
    69: "[재확인] 실패 파일이 30분 뒤에도 안 열림",
}

_HEADER_KIND_CODES = {"dpapi": 50, "unknown": 51, "all_zero": 52, "sqlite_plain": 53, "empty": 20}
_RECHECK_OK_CODES = {15: 60, 60: 61, 300: 62, 1800: 63}
_DIAG_SUMMARY_LOCK = threading.Lock()
_DIAG_SUMMARY_KEEP_DAYS = 90
_STARTUP_LOGGED = False


def _update_daily_code_summary(summary_path: Path, codes: list[int]) -> None:
    """'진단코드_요약.txt' 의 오늘 줄에 코드 횟수를 누적한다."""
    if not codes:
        return
    with _DIAG_SUMMARY_LOCK:
        days: dict[str, dict[int, int]] = {}
        if summary_path.exists():
            for line in summary_path.read_text(encoding="utf-8", errors="ignore").splitlines():
                if len(line) < 12 or line[4] != "-" or "|" not in line:
                    continue
                day, _, rest = line.partition("|")
                counts: dict[int, int] = {}
                for token in rest.split():
                    code, _, n = token.partition("×")
                    if code.isdigit():
                        counts[int(code)] = int(n) if n.isdigit() else 1
                days[day.strip()] = counts
        today = date.today().isoformat()
        counts = days.setdefault(today, {})
        for code in codes:
            counts[code] = counts.get(code, 0) + 1
        lines = [
            "# 바로업무 진단 코드 요약 — 날짜 | 코드×횟수 (코드 뜻은 맨 아래 표)",
            "# 문제가 생긴 날짜 줄의 숫자만 알려주면 원인을 판별할 수 있습니다.",
            "",
        ]
        for day in sorted(days)[-_DIAG_SUMMARY_KEEP_DAYS:]:
            tokens = " ".join(
                f"{code}×{n}" if n > 1 else f"{code}" for code, n in sorted(days[day].items())
            )
            lines.append(f"{day} | {tokens}")
        lines.append("")
        lines.append("=== 코드 표 ===")
        lines.extend(f"{code:>3}  {desc}" for code, desc in DIAG_CODE_DESCRIPTIONS.items())
        summary_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_durable(path: Path, data: bytes) -> None:
    """파일을 쓰고 디스크까지 기록(fsync)한다.
    write_bytes() 만으로는 윈도우 캐시에 머물러, 비정상 종료 시 크기만 남고 내용이 0인 파일이 될 수 있다."""
    with open(path, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())


EXIT_BACKUP_PREFIX = "exit_"
_EXIT_BACKUP_KEEP = 10


def _leftover_mei_count() -> int:
    try:
        return sum(1 for _ in Path(os.environ.get("TEMP", "")).glob("_MEI*"))
    except Exception:
        return -1


def _can_deserialize_sqlite_blob(data: bytes) -> bool:
    try:
        temp_conn = sqlite3.connect(":memory:")
        try:
            temp_conn.deserialize(data)
            temp_conn.row_factory = sqlite3.Row
            # Deserialize can succeed with invalid bytes; force a real SQLite read path.
            temp_conn.execute("PRAGMA schema_version").fetchone()
            tables = {
                row[0]
                for row in temp_conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "entries" not in tables or "settings" not in tables:
                return False
            return True
        finally:
            temp_conn.close()
    except (sqlite3.Error, Exception):
        return False


class EncryptedRepository:
    _global_instance: EncryptedRepository | None = None

    @classmethod
    def get_global_instance(cls) -> EncryptedRepository | None:
        return cls._global_instance

    @classmethod
    def set_global_instance(cls, repo: EncryptedRepository | None) -> None:
        cls._global_instance = repo

    def __init__(self, db_path: Path) -> None:
        from taskcalendar.paths import (
            calendar_attachments_root,
            document_attachments_root,
            memo_attachments_root,
            work_attachments_root,
        )

        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.attachments_root = calendar_attachments_root()
        self.memo_attachments_root = memo_attachments_root()
        self.document_attachments_root = document_attachments_root()
        self.work_attachments_root = work_attachments_root()
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self._load_failed = False
        self._initialize()
        global _STARTUP_LOGGED
        if not _STARTUP_LOGGED:
            # 한 프로세스에서 저장소가 여러 번 생성될 수 있으므로 시작 로그는 1회만 남긴다.
            _STARTUP_LOGGED = True
            env_codes = []
            if 0 <= _system_uptime_seconds() < 180:
                env_codes.append(55)
            if _leftover_mei_count() >= 10:
                env_codes.append(56)
            self._log_diagnostic(
                "startup_snapshot",
                f"{_environment_report(include_modules=False)}\n{self._files_snapshot()}",
                tuple(env_codes),
            )
        try:
            if self.db_path.exists():
                self._load()
            self._ensure_columns()
            if not self.db_path.exists():
                self._seed()
                self.save()
        except sqlite3.DatabaseError as exc:
            self._log_diagnostic("database_error_during_init", f"{exc}\n{traceback.format_exc()}")
            self._recover_from_corrupt_database()
        EncryptedRepository._global_instance = self

    def _log_diagnostic(self, stage: str, detail: str, extra_codes: tuple[int, ...] = ()) -> None:
        codes = [c for c in (DIAG_STAGE_CODES.get(stage), *extra_codes) if c]
        try:
            _update_daily_code_summary(self.db_path.parent / "진단코드_요약.txt", codes)
        except Exception:
            pass
        try:
            log_path = self.db_path.parent / "taskcalendar_storage_diagnostic.log"
            if log_path.exists() and log_path.stat().st_size > 2 * 1024 * 1024:
                try:
                    content = log_path.read_text(encoding="utf-8", errors="ignore")
                    log_path.write_text("[LOG ROTATED]\n" + content[-262144:], encoding="utf-8")
                except Exception:
                    pass
            now = datetime.now().isoformat(timespec="seconds")
            db_info = "missing"
            if self.db_path.exists():
                db_info = f"exists,size={self.db_path.stat().st_size}"
            bak_path = self.db_path.with_suffix(self.db_path.suffix + ".bak")
            bak_info = "missing"
            if bak_path.exists():
                bak_info = f"exists,size={bak_path.stat().st_size}"
            with log_path.open("a", encoding="utf-8") as fh:
                code_text = ",".join(str(c) for c in codes) or "-"
                fh.write(
                    f"[{now}] [코드 {code_text}] stage={stage}\n"
                    f"db={self.db_path} ({db_info})\n"
                    f"bak={bak_path} ({bak_info})\n"
                    f"{detail.strip()}\n\n"
                )
        except Exception:
            pass

    def _files_snapshot(self) -> str:
        bak_path = self.db_path.with_suffix(self.db_path.suffix + ".bak")
        return f"{_file_fingerprint(self.db_path)}\n{_file_fingerprint(bak_path)}"

    def diag_snapshot(self, stage: str, verify: bool = False) -> None:
        """현재 DB 파일 상태를 진단 로그에 남긴다. verify=True 면 디스크에서 다시 읽어 복호화까지 시험."""
        detail = self._files_snapshot()
        if verify:
            report = _try_decrypt_report(self.db_path)
            detail += f"\nverify_read_back={report}"
            if stage == "quit_save_done" and not report.startswith("OK"):
                stage = "quit_save_verify_failed"
        self._log_diagnostic(stage, detail)

    def _schedule_delayed_recheck(self, paths: list[Path]) -> None:
        """로드 실패 직후 같은 파일을 시간차를 두고 다시 열어 본다.
        나중에 열리면 '부팅 직후 일시적으로 못 읽은 것'(보안 프로그램 준비 전 등),
        계속 안 열리면 파일 자체 손상/키 문제로 구분할 수 있다."""
        targets = [p for p in paths if p is not None]
        state = {"opened": False}

        def _recheck(delay: int) -> None:
            if state["opened"]:
                return
            lines = [f"delay={delay}s uptime_since_boot={_system_uptime_seconds():.0f}s"]
            any_ok = False
            for p in targets:
                report = _try_decrypt_report(p)
                any_ok = any_ok or report.startswith("OK")
                lines.append(_file_fingerprint(p))
                lines.append(f"    decrypt_now={report}")
            codes: tuple[int, ...] = ()
            if any_ok:
                state["opened"] = True
                codes = (_RECHECK_OK_CODES[delay],)
            elif delay == 1800:
                codes = (69,)
            self._log_diagnostic("load_failure_delayed_recheck", "\n".join(lines), codes)

        for delay in (15, 60, 300, 1800):
            timer = threading.Timer(delay, _recheck, args=(delay,))
            timer.daemon = True
            timer.start()

    def _recover_from_corrupt_database(self) -> None:
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        corrupt_path = self.db_path.with_suffix(self.db_path.suffix + f".corrupt.{stamp}")
        bak_path = self.db_path.with_suffix(self.db_path.suffix + ".bak")
        corrupt_bak_path = bak_path.with_suffix(bak_path.suffix + f".corrupt.{stamp}")
        try:
            if self.db_path.exists():
                shutil.move(str(self.db_path), str(corrupt_path))
            if bak_path.exists():
                shutil.move(str(bak_path), str(corrupt_bak_path))
            self._log_diagnostic(
                "database_recovery",
                f"moved_corrupt_db={corrupt_path}\nmoved_corrupt_bak={corrupt_bak_path}",
            )
        except Exception:
            self._log_diagnostic("database_recovery_move_failed", traceback.format_exc())
        self.connection.close()
        self.connection = sqlite3.connect(":memory:")
        self.connection.row_factory = sqlite3.Row
        self._initialize()
        self._ensure_columns()
        self._seed()
        self.save()

    def _initialize(self) -> None:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                entry_type TEXT NOT NULL,
                title TEXT NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                day TEXT,
                start_date TEXT,
                end_date TEXT,
                start_time TEXT NOT NULL DEFAULT '',
                end_time TEXT NOT NULL DEFAULT '',
                all_day INTEGER NOT NULL DEFAULT 0,
                assignee TEXT NOT NULL DEFAULT '',
                department TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT '',
                attachments_json TEXT NOT NULL DEFAULT '[]',
                recurrence_enabled INTEGER NOT NULL DEFAULT 0,
                recurrence_type TEXT NOT NULL DEFAULT 'none',
                recurrence_interval INTEGER NOT NULL DEFAULT 1,
                recurrence_weekdays_json TEXT NOT NULL DEFAULT '[]',
                recurrence_month_day INTEGER NOT NULL DEFAULT 1,
                recurrence_month_week INTEGER NOT NULL DEFAULT 1,
                recurrence_month_end INTEGER NOT NULL DEFAULT 0,
                completed_dates_json TEXT NOT NULL DEFAULT '[]',
                icon_type TEXT NOT NULL DEFAULT '',
                bg_color TEXT NOT NULL DEFAULT '',
                alert_type TEXT NOT NULL DEFAULT 'none',
                alert_offset TEXT NOT NULL DEFAULT 'at_start',
                memo_group TEXT NOT NULL DEFAULT '',
                linked_work_id INTEGER DEFAULT NULL,
                linked_work_type TEXT NOT NULL DEFAULT '',
                reply_due TEXT DEFAULT NULL,
                reply_time TEXT NOT NULL DEFAULT '',
                linked_doc_id INTEGER DEFAULT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        self.connection.commit()

    def _ensure_columns(self) -> None:
        self.connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS alarms (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL,
                start_date TEXT,
                end_date TEXT,
                alarm_time TEXT NOT NULL,
                repeat_days_json TEXT NOT NULL DEFAULT '[]',
                alert_offset TEXT NOT NULL DEFAULT 'at_start',
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                hourly_repeat INTEGER NOT NULL DEFAULT 0,
                hourly_interval INTEGER NOT NULL DEFAULT 1,
                hourly_end_time TEXT NOT NULL DEFAULT '',
                interval_minutes INTEGER NOT NULL DEFAULT 0,
                exclude_holidays INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS work_categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                parent_id INTEGER DEFAULT NULL,
                tab_id INTEGER NOT NULL DEFAULT 1,
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS work_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                category_id INTEGER,
                title TEXT NOT NULL,
                cycle TEXT NOT NULL DEFAULT '수시',
                assignee TEXT NOT NULL DEFAULT '',
                deadline TEXT NOT NULL DEFAULT '',
                content_text TEXT NOT NULL DEFAULT '',
                content_html TEXT NOT NULL DEFAULT '',
                hwpx_blob BLOB,
                sort_order INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (category_id) REFERENCES work_categories(id) ON DELETE SET NULL
            );
            CREATE TABLE IF NOT EXISTS work_attachments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                work_id INTEGER NOT NULL,
                file_name TEXT NOT NULL,
                file_path TEXT NOT NULL,
                file_size TEXT NOT NULL DEFAULT '',
                file_type TEXT NOT NULL DEFAULT '',
                extracted_text TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY (work_id) REFERENCES work_items(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS work_rag_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                work_id INTEGER NOT NULL,
                attachment_id INTEGER,
                chunk_index INTEGER NOT NULL DEFAULT 0,
                chunk_text TEXT NOT NULL,
                embedding BLOB,
                created_at TEXT NOT NULL,
                FOREIGN KEY (work_id) REFERENCES work_items(id) ON DELETE CASCADE,
                FOREIGN KEY (attachment_id) REFERENCES work_attachments(id) ON DELETE CASCADE
            );
            CREATE TABLE IF NOT EXISTS work_entry_links (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                work_id INTEGER NOT NULL,
                entry_id INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                UNIQUE(work_id, entry_id)
            );
            """
        )
        try:
            self.connection.execute(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS work_rag_fts USING fts5(
                    work_id UNINDEXED,
                    title,
                    category,
                    chunk_text
                );
                """
            )
        except Exception as fts_err:
            logger.warning("FTS5 initialization notice: %s", fts_err)
        existing_alarms_cols = {row["name"] for row in self.connection.execute("PRAGMA table_info(alarms)").fetchall()}
        if "hourly_repeat" not in existing_alarms_cols:
            self.connection.execute("ALTER TABLE alarms ADD COLUMN hourly_repeat INTEGER NOT NULL DEFAULT 0")
        if "hourly_interval" not in existing_alarms_cols:
            self.connection.execute("ALTER TABLE alarms ADD COLUMN hourly_interval INTEGER NOT NULL DEFAULT 1")
        if "hourly_end_time" not in existing_alarms_cols:
            self.connection.execute("ALTER TABLE alarms ADD COLUMN hourly_end_time TEXT NOT NULL DEFAULT ''")
        if "interval_minutes" not in existing_alarms_cols:
            self.connection.execute("ALTER TABLE alarms ADD COLUMN interval_minutes INTEGER NOT NULL DEFAULT 0")
        if "exclude_holidays" not in existing_alarms_cols:
            self.connection.execute("ALTER TABLE alarms ADD COLUMN exclude_holidays INTEGER NOT NULL DEFAULT 0")
        self.connection.execute(
            "UPDATE alarms SET interval_minutes = hourly_interval * 60 WHERE hourly_repeat = 1 AND (interval_minutes IS NULL OR interval_minutes = 0)"
        )
        existing = {row["name"] for row in self.connection.execute("PRAGMA table_info(entries)").fetchall()}
        additions = {
            "all_day": "ALTER TABLE entries ADD COLUMN all_day INTEGER NOT NULL DEFAULT 0",
            "department": "ALTER TABLE entries ADD COLUMN department TEXT NOT NULL DEFAULT ''",
            "recurrence_enabled": "ALTER TABLE entries ADD COLUMN recurrence_enabled INTEGER NOT NULL DEFAULT 0",
            "recurrence_type": "ALTER TABLE entries ADD COLUMN recurrence_type TEXT NOT NULL DEFAULT 'none'",
            "recurrence_interval": "ALTER TABLE entries ADD COLUMN recurrence_interval INTEGER NOT NULL DEFAULT 1",
            "recurrence_weekdays_json": "ALTER TABLE entries ADD COLUMN recurrence_weekdays_json TEXT NOT NULL DEFAULT '[]'",
            "recurrence_month_day": "ALTER TABLE entries ADD COLUMN recurrence_month_day INTEGER NOT NULL DEFAULT 1",
            "recurrence_month_week": "ALTER TABLE entries ADD COLUMN recurrence_month_week INTEGER NOT NULL DEFAULT 1",
            "recurrence_month_end": "ALTER TABLE entries ADD COLUMN recurrence_month_end INTEGER NOT NULL DEFAULT 0",
            "completed_dates_json": "ALTER TABLE entries ADD COLUMN completed_dates_json TEXT NOT NULL DEFAULT '[]'",
            "icon_type": "ALTER TABLE entries ADD COLUMN icon_type TEXT NOT NULL DEFAULT ''",
            "bg_color": "ALTER TABLE entries ADD COLUMN bg_color TEXT NOT NULL DEFAULT ''",
            "alert_type": "ALTER TABLE entries ADD COLUMN alert_type TEXT NOT NULL DEFAULT 'none'",
            "alert_offset": "ALTER TABLE entries ADD COLUMN alert_offset TEXT NOT NULL DEFAULT 'at_start'",
            "memo_group": "ALTER TABLE entries ADD COLUMN memo_group TEXT NOT NULL DEFAULT ''",
            "linked_work_id": "ALTER TABLE entries ADD COLUMN linked_work_id INTEGER DEFAULT NULL",
            "linked_work_type": "ALTER TABLE entries ADD COLUMN linked_work_type TEXT NOT NULL DEFAULT ''",
            "reply_due": "ALTER TABLE entries ADD COLUMN reply_due TEXT DEFAULT NULL",
            "reply_time": "ALTER TABLE entries ADD COLUMN reply_time TEXT NOT NULL DEFAULT ''",
            "linked_doc_id": "ALTER TABLE entries ADD COLUMN linked_doc_id INTEGER DEFAULT NULL",
        }
        for name, sql in additions.items():
            if name not in existing:
                self.connection.execute(sql)

        # 예전 회신 일정에 자동으로 채워지던 설명("접수 문서 '…' 의 회신기한입니다.")을 비운다 (직접 쓴 설명은 그대로)
        try:
            self.connection.execute(
                "UPDATE entries SET description = '' WHERE linked_doc_id IS NOT NULL "
                "AND description LIKE '접수 문서 ''%'' 의 회신기한입니다.'"
            )
        except Exception as desc_err:
            logger.warning("Could not clear old reply descriptions: %s", desc_err)
        # 크롬 확장에서 넘어온 일정의 내용에 제목만 '1. 제목: …' 으로 들어간 경우 비운다 (제목 칸에 이미 있음)
        try:
            self.connection.execute(
                "UPDATE entries SET description = '' WHERE entry_type = 'schedule' "
                "AND description = '1. 제목: ' || title"
            )
        except Exception as desc_err:
            logger.warning("Could not clear title-only descriptions: %s", desc_err)

        existing_work_cat_cols = {row["name"] for row in self.connection.execute("PRAGMA table_info(work_categories)").fetchall()}
        if "parent_id" not in existing_work_cat_cols:
            try:
                self.connection.execute("ALTER TABLE work_categories ADD COLUMN parent_id INTEGER DEFAULT NULL")
            except Exception as cat_err:
                logger.warning("Could not add parent_id column to work_categories: %s", cat_err)
        if "tab_id" not in existing_work_cat_cols:
            try:
                self.connection.execute("ALTER TABLE work_categories ADD COLUMN tab_id INTEGER NOT NULL DEFAULT 1")
            except Exception as cat_err:
                logger.warning("Could not add tab_id column to work_categories: %s", cat_err)

        # Remove UNIQUE constraint from work_categories.name if present
        try:
            indexes = self.connection.execute("PRAGMA index_list(work_categories)").fetchall()
            has_unique_name = False
            for idx in indexes:
                if idx["unique"]:
                    idx_info = self.connection.execute(f"PRAGMA index_info({idx['name']})").fetchall()
                    cols = [col["name"] for col in idx_info]
                    if cols == ["name"]:
                        has_unique_name = True
                        break
            if has_unique_name:
                self.connection.execute("""
                    CREATE TABLE work_categories_new (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        parent_id INTEGER DEFAULT NULL,
                        tab_id INTEGER NOT NULL DEFAULT 1,
                        sort_order INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                """)
                self.connection.execute("""
                    INSERT INTO work_categories_new (id, name, parent_id, tab_id, sort_order, created_at, updated_at)
                    SELECT id, name, parent_id, tab_id, sort_order, created_at, updated_at FROM work_categories
                """)
                self.connection.execute("DROP TABLE work_categories")
                self.connection.execute("ALTER TABLE work_categories_new RENAME TO work_categories")
        except Exception as e:
            logger.warning("Could not migrate work_categories unique constraint: %s", e)

        existing_work_att_cols = {row["name"] for row in self.connection.execute("PRAGMA table_info(work_attachments)").fetchall()}
        if "folder_path" not in existing_work_att_cols:
            try:
                self.connection.execute("ALTER TABLE work_attachments ADD COLUMN folder_path TEXT NOT NULL DEFAULT ''")
            except Exception as att_err:
                logger.warning("Could not add folder_path column to work_attachments: %s", att_err)

        # Performance indices
        self.connection.execute("CREATE INDEX IF NOT EXISTS idx_entries_type_dates ON entries(entry_type, start_date, end_date)")
        self.connection.execute("CREATE INDEX IF NOT EXISTS idx_entries_type_day ON entries(entry_type, day)")
        self.connection.execute("CREATE INDEX IF NOT EXISTS idx_entries_memos ON entries(entry_type, updated_at DESC)")
        self.connection.execute("CREATE INDEX IF NOT EXISTS idx_alarms_lookup ON alarms(enabled, alarm_time)")
        self.connection.commit()

    def _load(self) -> None:
        candidates = [self.db_path, self.db_path.with_suffix(self.db_path.suffix + ".bak")]
        last_error: OSError | None = None

        for candidate in candidates:
            if not candidate.exists():
                continue
            raw = candidate.read_bytes()
            if not raw:
                self._log_diagnostic("load_skip_empty", f"candidate={candidate}")
                continue
            try:
                plain = unprotect_bytes(raw)
            except OSError as exc:
                last_error = exc
                self._log_diagnostic(
                    "load_unprotect_failed",
                    f"candidate={candidate}\nerror={exc}\nwinerror={getattr(exc, 'winerror', None)}\n"
                    f"read_len={len(raw)} read_head={raw[:32].hex(' ')} kind={_classify_header(raw[:64])}\n"
                    f"{_file_fingerprint(candidate)}",
                    (_HEADER_KIND_CODES.get(_classify_header(raw[:64]), 0),),
                )
                # Compatibility/recovery: older or broken files may contain plain SQLite bytes.
                if _can_deserialize_sqlite_blob(raw):
                    self.connection.close()
                    self.connection = sqlite3.connect(":memory:")
                    self.connection.row_factory = sqlite3.Row
                    self.connection.deserialize(raw)
                    self._log_diagnostic("load_plain_sqlite_fallback_ok", f"candidate={candidate}")
                    self._load_failed = False
                    return
                self._log_diagnostic("load_plain_sqlite_fallback_failed", f"candidate={candidate}")
                continue
            if _can_deserialize_sqlite_blob(plain):
                self.connection.close()
                self.connection = sqlite3.connect(":memory:")
                self.connection.row_factory = sqlite3.Row
                self.connection.deserialize(plain)
                self._log_diagnostic("load_encrypted_sqlite_ok", f"candidate={candidate}")
                self._load_failed = False
                return
            self._log_diagnostic("load_encrypted_sqlite_invalid", f"candidate={candidate}")

        # If primary and .bak candidates failed and db_path had non-empty content on disk:
        has_existing_data = self.db_path.exists() and self.db_path.stat().st_size > 0
        if has_existing_data:
            # 원인 추적용: 실패 시점의 환경(로드된 보안/DRM DLL 포함)과 .bak 사본을 보존하고,
            # 시간차 재시도로 '일시적 읽기 실패'인지 '파일 손상'인지 판별한다.
            fail_stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            bak_path = self.db_path.with_suffix(self.db_path.suffix + ".bak")
            bak_copy = self.db_path.with_name(f"{self.db_path.name}.bak.unreadable.{fail_stamp}")
            try:
                if bak_path.exists():
                    shutil.copy2(bak_path, bak_copy)
                else:
                    bak_copy = None
            except Exception:
                bak_copy = None
            self._log_diagnostic(
                "load_failure_environment",
                f"{_environment_report(include_modules=True)}\n{self._files_snapshot()}",
                (54,) if any(not m.startswith("enum_") for m in _foreign_loaded_modules()) else (),
            )
            self._schedule_delayed_recheck([self.db_path.with_name(f"{self.db_path.name}.unreadable.{fail_stamp}"), bak_copy])
            # 1. Search backups folder for newest valid auto backup (.sqlite.bak or .db.enc)
            backup_dir = self.db_path.parent / "backups"
            if backup_dir.is_dir():
                backup_files = sorted(
                    list(backup_dir.glob("*.sqlite.bak"))
                    + list(backup_dir.glob("taskcalendar_backup_*.db.enc"))
                    + list(backup_dir.glob(f"{EXIT_BACKUP_PREFIX}*.db.enc")),
                    key=lambda p: p.stat().st_mtime,
                    reverse=True,
                )
                for b_file in backup_files:
                    try:
                        b_raw = b_file.read_bytes()
                        if not b_raw:
                            continue
                        b_plain = None
                        if _can_deserialize_sqlite_blob(b_raw):
                            b_plain = b_raw
                        else:
                            try:
                                b_plain = unprotect_bytes(b_raw)
                            except OSError:
                                continue
                        if b_plain and _can_deserialize_sqlite_blob(b_plain):
                            stamp = fail_stamp
                            unreadable_copy = self.db_path.with_name(f"{self.db_path.name}.unreadable.{stamp}")
                            try:
                                shutil.copy2(self.db_path, unreadable_copy)
                            except Exception:
                                pass
                            self.connection.close()
                            self.connection = sqlite3.connect(":memory:")
                            self.connection.row_factory = sqlite3.Row
                            self.connection.deserialize(b_plain)

                            # Restore companion settings if available
                            companion_json = b_file.with_name(
                                b_file.name.replace(".db.enc", ".settings.json").replace(".sqlite.bak", ".settings.json")
                            )
                            # 종료 시 백업은 DB 안에 최신 설정이 들어 있으므로 예전 settings_latest.json 으로 덮지 않는다.
                            if not companion_json.exists() and not b_file.name.startswith(EXIT_BACKUP_PREFIX):
                                companion_json = backup_dir / "settings_latest.json"
                            if companion_json.exists():
                                try:
                                    s_data = json.loads(companion_json.read_text(encoding="utf-8"))
                                    if isinstance(s_data, dict):
                                        for k, v in s_data.items():
                                            self.set_setting(k, str(v))
                                except Exception:
                                    pass

                            self._log_diagnostic(
                                "load_recovered_from_auto_backup",
                                f"recovered_from={b_file}\npreserved_unreadable={unreadable_copy}",
                            )
                            self._load_failed = False
                            # Save immediately with machine-level encryption
                            self.save()
                            return
                    except Exception as b_exc:
                        self._log_diagnostic("load_backup_candidate_failed", f"candidate={b_file}\nerror={b_exc}")

            # 2. No backup could be recovered: preserve unreadable file and PREVENT empty overwrite
            stamp = fail_stamp
            unreadable_copy = self.db_path.with_name(f"{self.db_path.name}.unreadable.{stamp}")
            try:
                shutil.copy2(self.db_path, unreadable_copy)
            except Exception:
                pass
            self._load_failed = True
            self._log_diagnostic(
                "load_failed_preventing_overwrite",
                f"preserved_unreadable={unreadable_copy}\nlast_error={last_error}",
            )
        else:
            self._load_failed = False
            if last_error is not None:
                self._log_diagnostic("load_no_usable_candidate", f"last_error={last_error}")
            else:
                self._log_diagnostic("load_no_usable_candidate", "no_candidate_error")

    def _ensure_save_worker(self) -> None:
        if getattr(self, "_save_worker_started", False):
            return
        self._save_lock = threading.Lock()
        self._save_event = threading.Event()
        self._save_idle_event = threading.Event()
        self._save_idle_event.set()
        self._pending_save_payload: tuple[bytes, int] | None = None
        self._save_worker_started = True
        t = threading.Thread(target=self._save_worker_loop, name="TaskCalendarDBSaver", daemon=True)
        t.start()
        self._save_worker_thread = t
        import atexit
        atexit.register(self.flush_pending_save)

    def _save_worker_loop(self) -> None:
        while True:
            self._save_event.wait()
            while True:
                with self._save_lock:
                    payload = self._pending_save_payload
                    self._pending_save_payload = None
                    if payload is None:
                        self._save_event.clear()
                        self._save_idle_event.set()
                        break
                raw_bytes, entry_count = payload
                try:
                    self._write_serialized_snapshot(raw_bytes, entry_count)
                except Exception:
                    logger.exception("Background repository.save failed for %s", self.db_path)

    def flush_pending_save(self, timeout: float = 10.0) -> None:
        """백그라운드 DB 저장이 진행 중이면 완료될 때까지 대기한다."""
        idle = getattr(self, "_save_idle_event", None)
        if idle is not None:
            idle.wait(timeout=timeout)

    def _write_serialized_snapshot(self, raw_bytes: bytes, entry_count: int) -> None:
        encrypted = protect_bytes(raw_bytes)
        if getattr(self, "_load_failed", False):
            # Guard against data destruction: if an existing database failed decryption,
            # do NOT overwrite it with empty memory state!
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            emergency_path = self.db_path.with_name(f"{self.db_path.name}.emergency_{stamp}.db.enc")
            try:
                _write_durable(emergency_path, encrypted)
            except Exception:
                pass
            self._log_diagnostic(
                "save_blocked_due_to_load_failure",
                f"Refused to overwrite {self.db_path}. Saved new session to {emergency_path}",
            )
            return

        tmp_path = self.db_path.with_suffix(self.db_path.suffix + ".tmp")
        bak_path = self.db_path.with_suffix(self.db_path.suffix + ".bak")

        # 1. .bak 백업은 빈번한 저장 시 백신/인덱서 파일 락 경합을 방지하기 위해 60초 주기로만 갱신
        now_ts = time.time()
        last_bak_time = getattr(self, "_last_bak_time", 0.0)
        if self.db_path.exists() and (now_ts - last_bak_time >= 60.0):
            try:
                _write_durable(bak_path, self.db_path.read_bytes())
                self._last_bak_time = now_ts
            except Exception:
                pass

        # 2. 임시 파일 쓰기는 루프 밖에서 1회만 수행.
        # 디스크까지 기록(fsync)한 뒤 교체해야, 교체 직후 전원이 꺼져도 0으로 채워진 파일이 남지 않는다.
        _write_durable(tmp_path, encrypted)

        # 3. 원자적 파일 교체(atomic replace) 시도 (백신/인덱서 일시 락 시 빠른 재시도)
        last_exc: Exception | None = None
        for attempt in range(5):
            try:
                tmp_path.replace(self.db_path)
                last_exc = None
                break
            except OSError as exc:
                last_exc = exc
                time.sleep(0.04 * (attempt + 1))
        if last_exc is not None:
            self._log_diagnostic(
                "save_write_failed",
                f"db={self.db_path}\nbytes={len(encrypted)}\n{last_exc}\n{traceback.format_exc()}",
            )
            logger.error("repository.save failed for %s: %s", self.db_path, last_exc)
            raise last_exc
        # Log only when the entry count changes: that is exactly when new data
        # (or a deletion) must reach the file, so a missing entry is visible here.
        if entry_count != getattr(self, "_last_logged_entry_count", None):
            self._last_logged_entry_count = entry_count
            logger.info(
                "repository.save entries=%s bytes=%s -> %s",
                entry_count,
                len(encrypted),
                self.db_path,
            )

    def save(self, *, sync: bool = False) -> None:
        # deferred() 블록 안에서는 실제 저장을 미루고, 블록 종료 시 한 번만 쓴다.
        if getattr(self, "_save_deferred", False):
            return
        self.connection.commit()
        raw_bytes = self.connection.serialize()
        try:
            entry_count = self.connection.execute("SELECT COUNT(*) FROM entries").fetchone()[0]
        except Exception:
            entry_count = -1
        if sync:
            self.flush_pending_save()
            self._write_serialized_snapshot(raw_bytes, entry_count)
            return
        self._ensure_save_worker()
        with self._save_lock:
            self._pending_save_payload = (raw_bytes, entry_count)
            self._save_idle_event.clear()
            self._save_event.set()

    def write_exit_backup(self, reason: str) -> None:
        """프로그램 종료·윈도우 종료 시 현재 DB 를 backups/exit_YYYYmmdd_HHMMSS.db.enc 로 남긴다 (최근 10개 유지).
        다음 실행 때 DB 와 .bak 이 모두 손상돼 있으면 이 파일로 복구된다."""
        self.flush_pending_save()
        if getattr(self, "_load_failed", False):
            return
        try:
            self.connection.commit()
            encrypted = protect_bytes(self.connection.serialize())
            backup_dir = self.db_path.parent / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            target = backup_dir / f"{EXIT_BACKUP_PREFIX}{datetime.now().strftime('%Y%m%d_%H%M%S')}.db.enc"
            tmp = target.with_suffix(target.suffix + ".tmp")
            _write_durable(tmp, encrypted)
            tmp.replace(target)
            for old in sorted(backup_dir.glob(f"{EXIT_BACKUP_PREFIX}*.db.enc"))[:-_EXIT_BACKUP_KEEP]:
                old.unlink(missing_ok=True)
        except Exception as exc:
            self._log_diagnostic("exit_backup_failed", f"reason={reason}\n{type(exc).__name__}: {exc}")

    # ── 배치 저장 ────────────────────────────────────────────────────────
    # save() 는 매번 DB 전체를 직렬화·재암호화하고 .bak 을 복사해 파일에 쓴다.
    # 업무 분류 트리 드래그처럼 항목 수만큼 upsert/update 를 호출하는 경로에서는
    # 이 비용이 그대로 N배가 되어 응답이 멈춘 것처럼 느려진다.
    # deferred() 안에서는 save() 가 무시되고, 블록이 끝날 때 한 번만 수행된다.

    @contextmanager
    def deferred(self):
        """여러 변경을 모아 마지막에 save() 를 한 번만 수행한다."""
        previous = getattr(self, "_save_deferred", False)
        self._save_deferred = True
        try:
            yield self
        finally:
            self._save_deferred = previous
            if not previous:
                self.save()

    def reload_database(self) -> None:
        if self.db_path.exists():
            self._load()
            self._ensure_columns()

    def vacuum(self) -> int:
        """Run VACUUM to defragment and reclaim free pages, then save to disk. Returns size reduction in bytes."""
        old_size = self.db_path.stat().st_size if self.db_path.exists() else 0
        try:
            self.connection.execute("VACUUM")
            self.connection.commit()
            self.save()
            new_size = self.db_path.stat().st_size if self.db_path.exists() else 0
            return max(0, old_size - new_size)
        except Exception as exc:
            self._log_diagnostic("vacuum_failed", str(exc))
            return 0

    def cleanup_orphan_attachments(self) -> tuple[int, int]:
        """Scan attachments folder and delete unreferenced files. Returns (deleted_count, freed_bytes)."""
        if not self.attachments_root.exists():
            return (0, 0)

        rows = self.connection.execute("SELECT attachments_json FROM entries").fetchall()
        referenced = set()
        for row in rows:
            for item in json.loads(row["attachments_json"] or "[]"):
                referenced.add(item)

        deleted_count = 0
        freed_bytes = 0

        for file_path in self.attachments_root.rglob("*"):
            if not file_path.is_file():
                continue
            try:
                rel_posix = str(file_path.relative_to(self.attachments_root).as_posix())
            except ValueError:
                continue
            # 업무(Work Manager) 전용 첨부파일 디렉토리는 work_attachments 테이블에서 관리하므로 제외
            if rel_posix.startswith("work/"):
                continue
            if rel_posix not in referenced:
                try:
                    fsize = file_path.stat().st_size
                    file_path.unlink()
                    deleted_count += 1
                    freed_bytes += fsize
                except OSError:
                    pass

        # Clean empty directories (work/ 디렉토리 보존)
        for dir_path in sorted(self.attachments_root.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            try:
                rel_dir = str(dir_path.relative_to(self.attachments_root).as_posix())
                if rel_dir == "work" or rel_dir.startswith("work/"):
                    continue
            except ValueError:
                pass
            if dir_path.is_dir() and not any(dir_path.iterdir()):
                try:
                    dir_path.rmdir()
                except OSError:
                    pass

        return (deleted_count, freed_bytes)

    def maybe_auto_vacuum(self) -> bool:
        """Check if DB fragmentation warrants an automatic vacuum (freelist >= 30 pages and 7 days elapsed).
        Executes silently in the background without blocking the user."""
        try:
            last_ts_str = self.get_setting("last_auto_vacuum_ts") or "0"
            try:
                last_ts = float(last_ts_str)
            except ValueError:
                last_ts = 0.0
            now = time.time()
            if now - last_ts < 7 * 86400:
                return False

            row_free = self.connection.execute("PRAGMA freelist_count").fetchone()
            free_pages = row_free[0] if row_free else 0

            row_total = self.connection.execute("PRAGMA page_count").fetchone()
            total_pages = row_total[0] if row_total else 1

            if free_pages < 30 and (free_pages / max(1, total_pages)) < 0.15:
                return False

            self.vacuum()
            self.cleanup_orphan_attachments()
            self.set_setting("last_auto_vacuum_ts", str(now))
            self.save()
            return True
        except Exception as exc:
            self._log_diagnostic("auto_vacuum_failed", str(exc))
            return False

    def get_day_order(self, day: date) -> list[int]:
        key = f"day_order_{day.isoformat()}"
        val = self.get_setting(key)
        if not val:
            return []
        try:
            return [int(x) for x in json.loads(val) if int(x) > 0]
        except Exception:
            return []

    def get_day_orders_bulk(self, days: set[date]) -> dict[date, list[int]]:
        valid_days = {d for d in days if d != date.min}
        if not valid_days:
            return {}
        key_map = {f"day_order_{d.isoformat()}": d for d in valid_days}
        placeholders = ",".join("?" for _ in key_map)
        rows = self.connection.execute(
            f"SELECT key, value FROM settings WHERE key IN ({placeholders})",
            list(key_map.keys()),
        ).fetchall()
        result: dict[date, list[int]] = {}
        for row in rows:
            day = key_map.get(row["key"])
            if day and row["value"]:
                try:
                    result[day] = [int(x) for x in json.loads(row["value"]) if int(x) > 0]
                except Exception:
                    pass
        return result

    def set_day_order(self, day: date, ids: list[int]) -> None:
        key = f"day_order_{day.isoformat()}"
        clean: list[int] = []
        seen: set[int] = set()
        for x in ids:
            ix = int(x)
            if ix > 0 and ix not in seen:
                seen.add(ix)
                clean.append(ix)
        self.set_setting(key, json.dumps(clean, ensure_ascii=False))

    def _seed(self) -> None:
        # Keep initial DB empty; only default settings are seeded.
        self.set_setting("theme", "warm")  # 새로 설치하면 웜 스킨

    def set_setting(self, key: str, value: str) -> None:
        self.connection.execute(
            "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, value),
        )
        self.connection.commit()

    def get_setting(self, key: str, default: str = "") -> str:
        row = self.connection.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        if not row:
            return default
        val = row["value"]
        if val is None or (isinstance(val, str) and not val.strip() and default):
            return default
        return val

    def get_all_settings(self) -> dict[str, str]:
        rows = self.connection.execute("SELECT key, value FROM settings").fetchall()
        return {row["key"]: row["value"] for row in rows}

    def set_all_settings(self, settings: dict[str, str]) -> None:
        for key, value in settings.items():
            self.connection.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
        self.connection.commit()

    def get_ai_config(self) -> dict[str, Any]:
        """DB의 settings 테이블에서 암호화된 AI API 연동 설정을 복호화하여 로드"""
        provider = self.get_setting("ai_provider", "clova_gov")
        endpoint = self.get_setting("ai_endpoint", "https://api.clovastudio.go.kr/api/v1/chat/completions")
        enc_key = self.get_setting("ai_api_key_enc", "")
        api_key = decrypt_secret(enc_key)
        model = self.get_setting("ai_model", "")  # 모델명은 사용자가 직접 입력
        external_ack = self.get_setting("ai_external_ack", "")
        ssl_verify_str = self.get_setting("ai_ssl_verify", "1")
        timeout_str = self.get_setting("ai_timeout_sec", "35")
        stream_str = self.get_setting("ai_stream", "1")

        try:
            timeout_sec = int(timeout_str)
        except ValueError:
            timeout_sec = 35

        return {
            "provider": provider,
            "endpoint": endpoint,
            "api_key": api_key,
            "model": model,
            "ssl_verify": ssl_verify_str == "1",
            "timeout_sec": timeout_sec,
            "stream": stream_str == "1",
            "external_ack": external_ack,  # 사용자가 주의사항에 동의한 외부 API 주소
        }

    def save_ai_config(self, cfg: dict[str, Any]) -> None:
        """AI API 연동 설정을 Windows DPAPI로 암호화하여 DB settings 테이블에 안전하게 영구 저장"""
        if "provider" in cfg:
            self.set_setting("ai_provider", str(cfg["provider"]))
        if "endpoint" in cfg:
            self.set_setting("ai_endpoint", str(cfg["endpoint"]).strip())
        if "api_key" in cfg:
            raw_key = str(cfg["api_key"]).strip()
            enc_hex = encrypt_secret(raw_key) if raw_key else ""
            self.set_setting("ai_api_key_enc", enc_hex)
        if "model" in cfg:
            self.set_setting("ai_model", str(cfg["model"]).strip())
        if "ssl_verify" in cfg:
            self.set_setting("ai_ssl_verify", "1" if cfg["ssl_verify"] else "0")
        if "timeout_sec" in cfg:
            self.set_setting("ai_timeout_sec", str(cfg["timeout_sec"]))
        if "stream" in cfg:
            self.set_setting("ai_stream", "1" if cfg["stream"] else "0")
        if "external_ack" in cfg:
            self.set_setting("ai_external_ack", str(cfg["external_ack"] or ""))
        self.save()

    def upsert_entry(self, entry: CalendarEntry) -> CalendarEntry:
        now = datetime.now().isoformat(timespec="seconds")
        if entry.entry_type != EntryType.MEMO and entry.day is None:
            entry.day = entry.start_date or date.today()
        previous_attachments: list[str] = []
        if entry.entry_id is not None:
            previous_row = self.connection.execute("SELECT attachments_json FROM entries WHERE id = ?", (entry.entry_id,)).fetchone()
            if previous_row:
                previous_attachments = json.loads(previous_row["attachments_json"] or "[]")
        entry.attachments = self._materialize_attachments(entry, previous_attachments)
        values = (
            entry.entry_type.value,
            entry.title,
            entry.description,
            entry.day.isoformat() if entry.day else None,
            entry.start_date.isoformat() if entry.start_date else None,
            entry.end_date.isoformat() if entry.end_date else None,
            entry.start_time,
            entry.end_time,
            int(entry.all_day),
            entry.assignee,
            getattr(entry, "department", "") or "",
            entry.status,
            json.dumps(entry.attachments, ensure_ascii=False),
            int(entry.recurrence_enabled),
            entry.recurrence_type.value,
            max(1, int(entry.recurrence_interval or 1)),
            json.dumps(entry.recurrence_weekdays, ensure_ascii=False),
            max(1, int(entry.recurrence_month_day or 1)),
            int(entry.recurrence_month_week or 1),
            int(entry.recurrence_month_end),
            json.dumps(entry.completed_dates, ensure_ascii=False),
            entry.icon_type,
            entry.bg_color,
            entry.alert_type.value,
            entry.alert_offset,
            getattr(entry, "memo_group", "") or "",
            getattr(entry, "linked_work_id", None),
            getattr(entry, "linked_work_type", "") or "",
            entry.reply_due.isoformat() if getattr(entry, "reply_due", None) else None,
            getattr(entry, "reply_time", "") or "",
            getattr(entry, "linked_doc_id", None),
        )
        if entry.entry_id is None:
            cursor = self.connection.execute(
                """
                INSERT INTO entries(
                    entry_type, title, description, day, start_date, end_date,
                    start_time, end_time, all_day, assignee, department, status, attachments_json,
                    recurrence_enabled, recurrence_type, recurrence_interval,
                    recurrence_weekdays_json, recurrence_month_day, recurrence_month_week, recurrence_month_end, completed_dates_json, icon_type, bg_color, alert_type, alert_offset, memo_group, linked_work_id, linked_work_type, reply_due, reply_time, linked_doc_id, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                values + (now, now),
            )
            entry.entry_id = int(cursor.lastrowid)
            entry.created_at = datetime.fromisoformat(now)
            entry.updated_at = datetime.fromisoformat(now)
        else:
            if entry.created_at:
                self.connection.execute(
                    """
                    UPDATE entries
                    SET entry_type=?, title=?, description=?, day=?, start_date=?, end_date=?,
                        start_time=?, end_time=?, all_day=?, assignee=?, department=?, status=?, attachments_json=?,
                        recurrence_enabled=?, recurrence_type=?, recurrence_interval=?,
                        recurrence_weekdays_json=?, recurrence_month_day=?, recurrence_month_week=?, recurrence_month_end=?, completed_dates_json=?, icon_type=?, bg_color=?, alert_type=?, alert_offset=?, memo_group=?, linked_work_id=?, linked_work_type=?, reply_due=?, reply_time=?, linked_doc_id=?, created_at=?, updated_at=?
                    WHERE id = ?
                    """,
                    values + (entry.created_at.isoformat(timespec="seconds"), now, entry.entry_id),
                )
            else:
                self.connection.execute(
                    """
                    UPDATE entries
                    SET entry_type=?, title=?, description=?, day=?, start_date=?, end_date=?,
                        start_time=?, end_time=?, all_day=?, assignee=?, department=?, status=?, attachments_json=?,
                        recurrence_enabled=?, recurrence_type=?, recurrence_interval=?,
                        recurrence_weekdays_json=?, recurrence_month_day=?, recurrence_month_week=?, recurrence_month_end=?, completed_dates_json=?, icon_type=?, bg_color=?, alert_type=?, alert_offset=?, memo_group=?, linked_work_id=?, linked_work_type=?, reply_due=?, reply_time=?, linked_doc_id=?, updated_at=?
                    WHERE id = ?
                    """,
                    values + (now, entry.entry_id),
                )
        self._cleanup_unused_attachments(previous_attachments, entry.entry_id, entry.attachments)
        self._sync_reply_schedule_for_doc(entry)
        self._sync_doc_from_reply_schedule(entry)
        self.connection.commit()
        return entry

    # ── 문서 회신기한 ↔ 캘린더 회신 일정 연동 ──────────────────────────────
    # 문서(TASK)의 reply_due 가 기준이고, 회신 일정(SCHEDULE)은 linked_doc_id 로 문서를 가리킨다.

    def get_reply_schedule(self, doc_id: int | None) -> CalendarEntry | None:
        if not doc_id:
            return None
        row = self.connection.execute(
            "SELECT * FROM entries WHERE linked_doc_id = ? AND entry_type = ? ORDER BY id LIMIT 1",
            (int(doc_id), EntryType.SCHEDULE.value),
        ).fetchone()
        return self._row_to_entry(row) if row else None

    def reply_schedule_title(self, doc_title: str) -> str:
        fmt = self.get_setting("doc_reply_title_format", "") or "{제목} 회신"
        if fmt.strip() == "[문서] {제목} 회신":  # 예전 기본값: 문서 연결은 이제 달력에서 그림으로 표시
            fmt = "{제목} 회신"
        return fmt.replace("{제목}", doc_title).replace("{title}", doc_title)

    def set_reply_schedule(self, doc: CalendarEntry, enabled: bool) -> CalendarEntry | None:
        """문서의 회신 일정을 만들거나(enabled) 지운다. 이미 있으면 새로 만들지 않고 내용만 맞춘다."""
        if not doc.entry_id:
            return None
        existing = self.get_reply_schedule(doc.entry_id)
        if not enabled or not doc.reply_due:
            if existing and existing.entry_id:
                self.connection.execute("DELETE FROM entries WHERE linked_doc_id = ?", (int(doc.entry_id),))
                self.connection.commit()
            return None
        if existing is None:
            sched = CalendarEntry(
                entry_type=EntryType.SCHEDULE,
                title=self.reply_schedule_title(doc.title),
                description="",  # 문서 연결은 달력에서 그림으로 보이므로 설명을 따로 채우지 않음
                day=doc.reply_due,
                start_date=doc.reply_due,
                start_time=doc.reply_time or "",
                all_day=not doc.reply_time,
                status="완료" if self.is_doc_status_completed(doc.status) else "",
                linked_doc_id=int(doc.entry_id),
            )
            return self.upsert_entry(sched)
        self._sync_reply_schedule_for_doc(doc)
        return self.get_reply_schedule(doc.entry_id)

    def is_doc_status_completed(self, status: str | None) -> bool:
        """문서 처리 상태가 '완료 처리'(완료·취소 및 사용자 지정 완료 단계)인지 판별한다."""
        st = (status or "").strip()
        if not st:
            return False
        saved = self.get_setting("task_completed_statuses")
        if saved:
            try:
                loaded = json.loads(saved)
                if isinstance(loaded, list):
                    return st in ({str(s).strip() for s in loaded if str(s).strip()} | {"완료"})
            except Exception:
                pass
        return st in ("완료", "취소")

    def _sync_reply_schedule_for_doc(self, doc: CalendarEntry) -> None:
        """문서가 바뀌면 이미 있는 회신 일정의 날짜·제목·완료 상태를 따라가게 한다 (일정을 새로 만들지는 않는다)."""
        if not doc.entry_id or doc.entry_type != EntryType.TASK:
            return
        existing = self.get_reply_schedule(doc.entry_id)
        if existing is None:
            return
        if not doc.reply_due:
            self.connection.execute("DELETE FROM entries WHERE linked_doc_id = ?", (int(doc.entry_id),))
            return
        due = doc.reply_due.isoformat()
        self.connection.execute(
            """
            UPDATE entries
            SET title = ?, day = ?, start_date = ?, start_time = ?, all_day = ?, status = ?, updated_at = ?
            WHERE linked_doc_id = ? AND entry_type = ?
            """,
            (
                self.reply_schedule_title(doc.title),
                due,
                due,
                doc.reply_time or "",
                int(not doc.reply_time),
                "완료" if self.is_doc_status_completed(doc.status) else "",
                datetime.now().isoformat(timespec="seconds"),
                int(doc.entry_id),
                EntryType.SCHEDULE.value,
            ),
        )

    def _sync_doc_from_reply_schedule(self, sched: CalendarEntry) -> None:
        """캘린더에서 회신 일정을 다른 날로 옮기면 문서의 회신기한도 따라가게 한다 (설정으로 끌 수 있음)."""
        if not sched.linked_doc_id or sched.entry_type != EntryType.SCHEDULE or not sched.day:
            return
        if self.get_setting("doc_reply_move_sync", "1") == "0":
            return
        self.connection.execute(
            "UPDATE entries SET reply_due = ?, reply_time = ? WHERE id = ? AND entry_type = ?",
            (sched.day.isoformat(), "" if sched.all_day else (sched.start_time or ""), int(sched.linked_doc_id), EntryType.TASK.value),
        )

    def list_docs_with_reply_due(self) -> list[CalendarEntry]:
        rows = self.connection.execute(
            "SELECT * FROM entries WHERE entry_type = ? AND reply_due IS NOT NULL AND reply_due != '' ORDER BY reply_due",
            (EntryType.TASK.value,),
        ).fetchall()
        return [self._row_to_entry(row) for row in rows]

    save_entry = upsert_entry

    def add_entry(
        self,
        *,
        start_date: object = "",
        end_date: object = "",
        title: str = "",
        content_text: str = "",
        is_lunar: bool = False,
        is_event: bool = False,
        is_task: bool = False,
        repeat_rule: str = "none",
        category: str = "",
        color: str = "",
        reminder_minutes: int = 0,
        cycle: str = "수시",
        source_type: str = "schedule",
        work_id: int | None = None,
        work_title: str = "",
        assignee: str = "",
        department: str = "",
    ) -> int:
        """업무 폴더 불러오기(work.json)에서 쓰는 간단 등록 API.

        기존 내보내기 포맷의 필드명을 CalendarEntry 로 매핑한다.
        """
        def _to_date(value: object) -> date | None:
            if isinstance(value, datetime):
                return value.date()
            if isinstance(value, date):
                return value
            text = str(value or "").strip().replace(".", "-").replace("/", "-")
            if not text:
                return None
            try:
                return date.fromisoformat(text)
            except ValueError:
                for fmt in ("%Y-%m-%d", "%Y%m%d"):
                    try:
                        return datetime.strptime(text, fmt).date()
                    except ValueError:
                        continue
            return None

        start = _to_date(start_date)
        end = _to_date(end_date) or start

        repeat_key = str(repeat_rule or "none").strip().lower()
        repeat_map = {
            "none": RecurrenceType.NONE,
            "daily": RecurrenceType.DAILY,
            "weekly": RecurrenceType.WEEKLY,
            "monthly": RecurrenceType.MONTHLY,
            "monthly_nth": RecurrenceType.MONTHLY_NTH,
            "yearly": RecurrenceType.YEARLY,
            "lunar_yearly": RecurrenceType.LUNAR_YEARLY,
        }
        recurrence_type = repeat_map.get(repeat_key, RecurrenceType.NONE)

        try:
            minutes = max(0, int(reminder_minutes or 0))
        except (TypeError, ValueError):
            minutes = 0
        if minutes <= 0:
            alert_offset = "at_start"
        elif minutes <= 5:
            alert_offset = "5m"
        elif minutes <= 10:
            alert_offset = "10m"
        elif minutes <= 30:
            alert_offset = "30m"
        elif minutes <= 60:
            alert_offset = "1h"
        else:
            alert_offset = "1d"

        description = content_text or ""

        entry = CalendarEntry(
            EntryType.TASK if is_task else EntryType.SCHEDULE,
            title=(title or "제목 없음").strip(),
            description=description,
            start_date=start,
            end_date=end,
            all_day=True,
            assignee=assignee.strip(),
            department=department.strip(),
            status="진행중" if is_task else "",
            icon_type="⭐" if is_event else "",
            bg_color=color or "",
            alert_type=AlertType.POPUP if minutes > 0 else AlertType.NONE,
            alert_offset=alert_offset,
            recurrence_enabled=recurrence_type != RecurrenceType.NONE,
            recurrence_type=recurrence_type,
            linked_work_id=work_id,
            linked_work_type="work" if work_id else "",
        )
        saved = self.upsert_entry(entry)
        if work_id and saved.entry_id:
            self.connection.execute(
                "INSERT OR IGNORE INTO work_entry_links (work_id, entry_id, created_at) VALUES (?, ?, ?)",
                (int(work_id), int(saved.entry_id), datetime.now().isoformat()),
            )
            self.connection.commit()
        self.save()
        return int(saved.entry_id or 0)

    def link_entry_to_work(self, work_id: int, entry_id: int, entry_type: str = "task") -> None:
        """일정/문서 entry 하나를 업무(work)에 연결한다."""
        if not work_id or not entry_id:
            return
        now = datetime.now().isoformat()
        self.connection.execute(
            "INSERT OR IGNORE INTO work_entry_links (work_id, entry_id, created_at) VALUES (?, ?, ?)",
            (int(work_id), int(entry_id), now),
        )
        row = self.connection.execute("SELECT linked_work_id FROM entries WHERE id = ?", (int(entry_id),)).fetchone()
        if row and not row["linked_work_id"]:
            self.connection.execute(
                "UPDATE entries SET linked_work_id = ?, linked_work_type = 'work' WHERE id = ?",
                (int(work_id), int(entry_id)),
            )
        self.save()

    def delete_entry(self, entry_id: int) -> None:
        row = self.connection.execute("SELECT attachments_json FROM entries WHERE id = ?", (entry_id,)).fetchone()
        attachments = json.loads(row["attachments_json"] or "[]") if row else []
        self.connection.execute("DELETE FROM entries WHERE id = ?", (entry_id,))
        # 문서를 지우면 그 문서를 가리키던 회신 일정도 함께 지운다 (가리킬 대상이 없어지므로).
        self.connection.execute(
            "DELETE FROM entries WHERE linked_doc_id = ? AND entry_type = ?", (entry_id, EntryType.SCHEDULE.value)
        )
        self._cleanup_unused_attachments(attachments, entry_id)
        self.connection.commit()

    def list_entries_for_month(self, year: int, month: int) -> list[CalendarEntry]:
        rows = self.connection.execute("SELECT * FROM entries WHERE entry_type IN (?, ?)", (EntryType.SCHEDULE.value, EntryType.TASK.value)).fetchall()
        items: list[CalendarEntry] = []
        for row in rows:
            items.extend(self._expand_entry_for_month(self._row_to_entry(row), year, month))
        needed_days = {item.day for item in items if item.day and item.day != date.min}
        bulk_orders = self.get_day_orders_bulk(needed_days)
        day_orders: dict[date, dict[int, int]] = {
            d: {eid: idx for idx, eid in enumerate(bulk_orders.get(d, []))}
            for d in needed_days
        }
        items.sort(
            key=lambda item: (
                (item.day or date.min),
                day_orders.get(item.day or date.min, {}).get(item.entry_id or 0, 999999),
                0 if item.entry_type == EntryType.TASK else 1,
                item.start_time,
                item.entry_id or 0,
            )
        )
        return items

    def list_entries_for_day(self, target_day: date) -> list[CalendarEntry]:
        rows = self.connection.execute("SELECT * FROM entries WHERE entry_type IN (?, ?)", (EntryType.SCHEDULE.value, EntryType.TASK.value)).fetchall()
        items: list[CalendarEntry] = []
        for row in rows:
            entry = self._row_to_entry(row)
            if self._occurs_on(entry, target_day):
                items.append(replace(entry, day=target_day, source_entry_id=entry.entry_id))
        order_map = {eid: idx for idx, eid in enumerate(self.get_day_order(target_day))}
        if order_map:
            items.sort(
                key=lambda item: (
                    order_map.get(item.entry_id, 999999),
                    0 if item.entry_type == EntryType.TASK else 1,
                    item.start_time,
                    item.entry_id or 0,
                )
            )
        else:
            items.sort(key=lambda item: (0 if item.entry_type == EntryType.TASK else 1, item.start_time, item.entry_id or 0))
        return items

    def list_memos(self) -> list[CalendarEntry]:
        rows = self.connection.execute("SELECT * FROM entries WHERE entry_type = ? ORDER BY updated_at DESC, id DESC", (EntryType.MEMO.value,)).fetchall()
        return [self._row_to_entry(row) for row in rows]

    def get_entry(self, entry_id: int) -> CalendarEntry | None:
        row = self.connection.execute("SELECT * FROM entries WHERE id = ?", (entry_id,)).fetchone()
        return self._row_to_entry(row) if row else None

    def search_entries(self, keyword: str, limit: int = 200) -> list[CalendarEntry]:
        term = (keyword or "").strip()
        if not term:
            return []
        like = f"%{term}%"
        rows = self.connection.execute(
            """
            SELECT *
            FROM entries
            WHERE title LIKE ? COLLATE NOCASE OR description LIKE ? COLLATE NOCASE
            ORDER BY updated_at DESC, id DESC
            LIMIT ?
            """,
            (like, like, max(1, int(limit))),
        ).fetchall()
        return [self._row_to_entry(row) for row in rows]

    def list_all_entries(self) -> list[CalendarEntry]:
        rows = self.connection.execute("SELECT * FROM entries ORDER BY created_at ASC, id ASC").fetchall()
        return [self._row_to_entry(row) for row in rows]

    def list_entries_for_work(self, work_id: int | None = None, work_title: str = "") -> list[CalendarEntry]:
        """특정 업무(ID 또는 제목)와 연결된 캘린더 일정 목록 반환"""
        clauses: list[str] = []
        params: list[object] = []
        if work_id is not None and int(work_id) > 0:
            w_id = int(work_id)
            clauses.append("(linked_work_id = ? AND linked_work_type = 'work')")
            params.append(w_id)
            clauses.append("id IN (SELECT entry_id FROM work_entry_links WHERE work_id = ?)")
            params.append(w_id)
        if work_title:
            cleaned = work_title.strip()
            if cleaned:
                # [업무] 또는 [문서] 접두어가 붙어있는 경우와 순수 제목 매칭
                clean_core = cleaned.replace("[문서]", "").replace("[업무]", "").strip()
                clauses.append("(title = ? OR title = ? OR title = ? OR title = ?)")
                params.extend([cleaned, clean_core, f"[문서] {clean_core}", f"[업무] {clean_core}"])
        if not clauses:
            return []
        sql = f"""
            SELECT * FROM entries
            WHERE entry_type = 'schedule' AND ({' OR '.join(clauses)})
            ORDER BY COALESCE(start_date, day) ASC, id ASC
        """
        rows = self.connection.execute(sql, tuple(params)).fetchall()
        # 중복 entry_id 제거
        seen_ids = set()
        result: list[CalendarEntry] = []
        for row in rows:
            entry = self._row_to_entry(row)
            if entry.entry_id not in seen_ids:
                seen_ids.add(entry.entry_id)
                result.append(entry)
        return result

    def link_entries_to_works(self, work_ids: list[int], entry_ids: list[int]) -> None:
        """선택한 업무(work_id)들과 문서/일정(entry_id)들을 다대다 연결"""
        now = datetime.now().isoformat()
        clean_work_ids = [int(w) for w in work_ids if w and int(w) > 0]
        clean_entry_ids = [int(e) for e in entry_ids if e and int(e) > 0]
        if not clean_work_ids or not clean_entry_ids:
            return

        for w_id in clean_work_ids:
            for e_id in clean_entry_ids:
                self.connection.execute(
                    """
                    INSERT OR IGNORE INTO work_entry_links (work_id, entry_id, created_at)
                    VALUES (?, ?, ?)
                    """,
                    (w_id, e_id, now),
                )

        # 기존 단일 컬럼 호환성을 위해 첫 번째 work_id를 linked_work_id로 동기화
        for e_id in clean_entry_ids:
            row = self.connection.execute("SELECT linked_work_id FROM entries WHERE id = ?", (e_id,)).fetchone()
            if row and not row["linked_work_id"]:
                self.connection.execute(
                    "UPDATE entries SET linked_work_id = ?, linked_work_type = 'work' WHERE id = ?",
                    (clean_work_ids[0], e_id),
                )
        self.save()

    def unlink_entry_from_work(self, work_id: int, entry_id: int) -> None:
        """특정 업무와 문서/일정의 연결 해제"""
        self.connection.execute(
            "DELETE FROM work_entry_links WHERE work_id = ? AND entry_id = ?",
            (int(work_id), int(entry_id)),
        )
        # 만약 entries.linked_work_id가 이 work_id였으면 다른 연결된 work_id로 변경하거나 NULL로 초기화
        other = self.connection.execute(
            "SELECT work_id FROM work_entry_links WHERE entry_id = ? LIMIT 1",
            (int(entry_id),),
        ).fetchone()
        new_wid = other["work_id"] if other else None
        new_type = "work" if new_wid else ""
        self.connection.execute(
            "UPDATE entries SET linked_work_id = ?, linked_work_type = ? WHERE id = ? AND linked_work_id = ?",
            (new_wid, new_type, int(entry_id), int(work_id)),
        )
        self.save()

    def set_entry_work_links(self, entry_id: int, work_ids: list[int]) -> None:
        """단일 항목의 연결 업무 목록을 전달받은 목록으로 일괄 갱신"""
        now = datetime.now().isoformat()
        e_id = int(entry_id)
        clean_work_ids = [int(w) for w in work_ids if w and int(w) > 0]

        self.connection.execute("DELETE FROM work_entry_links WHERE entry_id = ?", (e_id,))
        for w_id in clean_work_ids:
            self.connection.execute(
                """
                INSERT OR IGNORE INTO work_entry_links (work_id, entry_id, created_at)
                VALUES (?, ?, ?)
                """,
                (w_id, e_id, now),
            )
        primary_wid = clean_work_ids[0] if clean_work_ids else None
        primary_type = "work" if primary_wid else ""
        self.connection.execute(
            "UPDATE entries SET linked_work_id = ?, linked_work_type = ? WHERE id = ?",
            (primary_wid, primary_type, e_id),
        )
        self.save()

    def list_linked_works_for_entry(self, entry_id: int) -> list[int]:
        """특정 항목에 연결된 모든 work_id 목록 반환"""
        rows = self.connection.execute(
            "SELECT work_id FROM work_entry_links WHERE entry_id = ?",
            (int(entry_id),),
        ).fetchall()
        w_ids = [r["work_id"] for r in rows]
        if not w_ids:
            # fallback to legacy column
            row = self.connection.execute("SELECT linked_work_id FROM entries WHERE id = ?", (int(entry_id),)).fetchone()
            if row and row["linked_work_id"]:
                w_ids = [int(row["linked_work_id"])]
        return w_ids

    def linked_work_titles_for_entries(self, entry_ids: list[int]) -> dict[int, list[str]]:
        """여러 문서(항목)에 연결된 업무 제목을 한 번에 돌려준다 (목록 표시용)."""
        ids = sorted({int(i) for i in entry_ids if i})
        if not ids:
            return {}
        result: dict[int, list[str]] = {}
        for start in range(0, len(ids), 500):
            chunk = ids[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            rows = self.connection.execute(
                f"""
                SELECT e.id AS entry_id, w.id AS work_id, w.title AS title
                FROM entries e
                JOIN work_items w
                  ON w.id IN (SELECT l.work_id FROM work_entry_links l WHERE l.entry_id = e.id)
                  OR (w.id = e.linked_work_id AND e.linked_work_type = 'work')
                WHERE e.id IN ({marks})
                ORDER BY e.id, w.id
                """,
                chunk,
            ).fetchall()
            for row in rows:
                titles = result.setdefault(int(row["entry_id"]), [])
                title = row["title"] or ""
                if title not in titles:
                    titles.append(title)
        return result

    def list_linked_entries_for_work(self, work_id: int | None = None, entry_type: str = "task") -> list[CalendarEntry]:
        """특정 업무(work_id)에 연결된 문서(task) 또는 일정(schedule) 목록 반환"""
        if not work_id or int(work_id) <= 0:
            return []
        w_id = int(work_id)
        sql = """
            SELECT DISTINCT e.* FROM entries e
            LEFT JOIN work_entry_links wel ON e.id = wel.entry_id
            WHERE e.entry_type = ? AND (wel.work_id = ? OR (e.linked_work_id = ? AND e.linked_work_type = 'work'))
            ORDER BY COALESCE(e.start_date, e.day, e.created_at) DESC, e.id DESC
        """
        rows = self.connection.execute(sql, (entry_type, w_id, w_id)).fetchall()
        seen = set()
        results = []
        for r in rows:
            entry = self._row_to_entry(r)
            if entry.entry_id not in seen:
                seen.add(entry.entry_id)
                results.append(entry)
        return results

    def replace_all_entries(self, entries: list[CalendarEntry]) -> int:
        rows = self.connection.execute("SELECT attachments_json FROM entries").fetchall()
        old_attachments: list[str] = []
        for row in rows:
            old_attachments.extend(json.loads(row["attachments_json"] or "[]"))

        self.connection.execute("DELETE FROM entries")
        self.connection.commit()
        for entry in entries:
            cloned = replace(entry, entry_id=None, source_entry_id=None, created_at=None, updated_at=None)
            self.upsert_entry(cloned)
        self.connection.commit()
        self._cleanup_unused_attachments(old_attachments, None)
        self.connection.commit()
        return len(entries)

    def day_summary_for_today(self) -> DaySummary:
        today = date.today()
        today_entries = [entry for entry in self.list_entries_for_day(today) if not self._is_completed_on_day(entry, today)]
        return DaySummary(
            schedules=sum(1 for entry in today_entries if entry.entry_type == EntryType.SCHEDULE),
            tasks=sum(1 for entry in today_entries if entry.entry_type == EntryType.TASK),
        )

    def resolve_attachment_path(self, stored_path: str) -> Path:
        path = Path(stored_path)
        if path.is_absolute():
            return path
        candidates = [
            self.attachments_root / path,
            getattr(self, "memo_attachments_root", self.attachments_root) / path,
            getattr(self, "document_attachments_root", self.attachments_root) / path,
            self.db_path.parent / "attachments" / path,
        ]
        for cand in candidates:
            if cand.exists():
                return cand
        return self.attachments_root / path

    def _expand_entry_for_month(self, entry: CalendarEntry, year: int, month: int) -> list[CalendarEntry]:
        items: list[CalendarEntry] = []
        for target_day in calendar_days(year, month):
            if self._occurs_on(entry, target_day):
                items.append(replace(entry, day=target_day, source_entry_id=entry.entry_id))
        return items

    def _occurs_on(self, entry: CalendarEntry, target_day: date) -> bool:
        if entry.entry_type == EntryType.MEMO:
            return False
        anchor = entry.start_date or entry.day
        if anchor is None or target_day < anchor:
            return False
        if entry.end_date and entry.end_date != anchor and target_day > entry.end_date:
            return False
        if not entry.recurrence_enabled or entry.recurrence_type == RecurrenceType.NONE:
            span_end = entry.end_date or entry.day or anchor
            return anchor <= target_day <= span_end

        interval = max(1, entry.recurrence_interval)
        if entry.recurrence_type == RecurrenceType.DAILY:
            return (target_day - anchor).days % interval == 0
        if entry.recurrence_type == RecurrenceType.WEEKLY:
            weekday = (target_day.weekday() + 1) % 7
            weekdays = entry.recurrence_weekdays or [(anchor.weekday() + 1) % 7]
            week_delta = (target_day - anchor).days // 7
            return weekday in weekdays and week_delta % interval == 0
        if entry.recurrence_type == RecurrenceType.MONTHLY:
            month_delta = (target_day.year - anchor.year) * 12 + (target_day.month - anchor.month)
            if month_delta < 0 or month_delta % interval != 0:
                return False
            if entry.recurrence_month_end:
                last_day = calendar.monthrange(target_day.year, target_day.month)[1]
                return target_day.day == last_day
            return target_day.day == entry.recurrence_month_day
        if entry.recurrence_type == RecurrenceType.MONTHLY_NTH:
            month_delta = (target_day.year - anchor.year) * 12 + (target_day.month - anchor.month)
            if month_delta < 0 or month_delta % interval != 0:
                return False
            weekday = entry.recurrence_weekdays[0] if entry.recurrence_weekdays else ((anchor.weekday() + 1) % 7)
            target_weekday = (target_day.weekday() + 1) % 7
            if target_weekday != weekday:
                return False
            week_no = int(entry.recurrence_month_week or 1)
            if week_no == -1:
                return (target_day + timedelta(days=7)).month != target_day.month
            occurrence = ((target_day.day - 1) // 7) + 1
            return occurrence == week_no
        if entry.recurrence_type == RecurrenceType.YEARLY:
            return target_day.month == anchor.month and target_day.day == anchor.day and target_day.year >= anchor.year
        if entry.recurrence_type == RecurrenceType.LUNAR_YEARLY:
            if target_day.year < anchor.year:
                return False
            lunar_info = get_lunar_date(target_day)
            if lunar_info is None:
                return False
            anchor_lunar = get_lunar_date(anchor)
            req_lunar_month = entry.recurrence_month_day if (entry.recurrence_month_day and entry.recurrence_month_day > 0) else (anchor_lunar.month if anchor_lunar else anchor.month)
            req_lunar_day = entry.recurrence_month_week if (entry.recurrence_month_week and entry.recurrence_month_week > 0) else (anchor_lunar.day if anchor_lunar else anchor.day)
            req_is_leap = bool(entry.recurrence_month_end)
            if lunar_info.month != req_lunar_month or lunar_info.day != req_lunar_day:
                return False
            if req_is_leap:
                return lunar_info.is_leap
            return not lunar_info.is_leap
        return False

    @staticmethod
    def _row_to_entry(row: sqlite3.Row) -> CalendarEntry:
        return CalendarEntry(
            entry_id=row["id"],
            entry_type=EntryType(row["entry_type"]),
            title=row["title"],
            description=row["description"],
            day=date.fromisoformat(row["day"]) if row["day"] else None,
            start_date=date.fromisoformat(row["start_date"]) if row["start_date"] else None,
            end_date=date.fromisoformat(row["end_date"]) if row["end_date"] else None,
            start_time=row["start_time"] or "",
            end_time=row["end_time"] or "",
            all_day=bool(row["all_day"]),
            assignee=row["assignee"] or "",
            department=row["department"] if "department" in row.keys() and row["department"] else "",
            status=row["status"] or "",
            attachments=json.loads(row["attachments_json"] or "[]"),
            recurrence_enabled=bool(row["recurrence_enabled"]),
            recurrence_type=RecurrenceType(row["recurrence_type"] or "none"),
            recurrence_interval=int(row["recurrence_interval"] or 1),
            recurrence_weekdays=json.loads(row["recurrence_weekdays_json"] or "[]"),
            recurrence_month_day=int(row["recurrence_month_day"] or 1),
            recurrence_month_week=int(row["recurrence_month_week"] or 1),
            recurrence_month_end=bool(row["recurrence_month_end"]) if "recurrence_month_end" in row.keys() else False,
            completed_dates=json.loads(row["completed_dates_json"] or "[]"),
            icon_type=row["icon_type"] or "",
            bg_color=row["bg_color"] or "",
            alert_type=AlertType(row["alert_type"] or "none"),
            alert_offset=row["alert_offset"] or "at_start",
            memo_group=row["memo_group"] if "memo_group" in row.keys() and row["memo_group"] else "",
            linked_work_id=row["linked_work_id"] if "linked_work_id" in row.keys() else None,
            linked_work_type=row["linked_work_type"] if "linked_work_type" in row.keys() and row["linked_work_type"] else "",
            reply_due=date.fromisoformat(row["reply_due"]) if "reply_due" in row.keys() and row["reply_due"] else None,
            reply_time=row["reply_time"] if "reply_time" in row.keys() and row["reply_time"] else "",
            linked_doc_id=row["linked_doc_id"] if "linked_doc_id" in row.keys() else None,
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
        )

    @staticmethod
    def _is_completed_on_day(entry: CalendarEntry, target_day: date) -> bool:
        if entry.recurrence_enabled:
            return target_day.isoformat() in entry.completed_dates
        return entry.status == "?꾨즺"

    def _materialize_attachments(self, entry: CalendarEntry, previous_attachments: list[str]) -> list[str]:
        resolved: list[str] = []
        anchor = entry.start_date or entry.day or date.today()

        for raw_path in entry.attachments:
            path = Path(raw_path)
            if self._is_managed_attachment(path):
                rel = str(path.as_posix())
                if rel not in resolved:
                    resolved.append(rel)
                continue

            if path.is_absolute() and path.exists() and path.is_file():
                copied = self._copy_attachment_to_store(path, anchor, entry.entry_type)
                if copied not in resolved:
                    resolved.append(copied)
                continue

            # Legacy/unknown path: keep as-is so existing references do not get dropped unexpectedly.
            normalized = str(path)
            if normalized not in resolved:
                resolved.append(normalized)

        return resolved

    def _copy_attachment_to_store(self, source: Path, anchor_day: date, entry_type: EntryType = EntryType.SCHEDULE) -> str:
        if entry_type == EntryType.MEMO and hasattr(self, "memo_attachments_root"):
            target_root = self.memo_attachments_root
        elif entry_type == EntryType.TASK and hasattr(self, "document_attachments_root"):
            target_root = self.document_attachments_root
        else:
            target_root = self.attachments_root

        day_dir = target_root / f"{anchor_day.year:04d}" / f"{anchor_day.month:02d}" / f"{anchor_day.day:02d}"
        day_dir.mkdir(parents=True, exist_ok=True)
        safe_name = source.name.replace(" ", "_")
        target_name = f"{datetime.now().strftime('%H%M%S')}_{uuid4().hex[:8]}_{safe_name}"
        target = day_dir / target_name
        shutil.copy2(source, target)
        return str(target.relative_to(target_root).as_posix())

    def _cleanup_unused_attachments(self, candidates: list[str], current_entry_id: int | None, current_attachments: list[str] | None = None) -> None:
        current_set = set(current_attachments or [])
        for candidate in candidates:
            if candidate in current_set:
                continue
            path = Path(candidate)
            if not self._is_managed_attachment(path):
                continue
            rel = str(path.as_posix())
            if self._is_attachment_referenced(rel, current_entry_id):
                continue
            target = self.attachments_root / path
            try:
                if target.exists() and target.is_file():
                    target.unlink()
            except OSError:
                continue

    def _is_attachment_referenced(self, rel_path: str, exclude_entry_id: int | None) -> bool:
        rows = self.connection.execute("SELECT id, attachments_json FROM entries").fetchall()
        for row in rows:
            if exclude_entry_id is not None and row["id"] == exclude_entry_id:
                continue
            attachments = json.loads(row["attachments_json"] or "[]")
            if rel_path in attachments:
                return True
        return False

    @staticmethod
    def _is_managed_attachment(path: Path) -> bool:
        return not path.is_absolute() and len(path.parts) >= 4 and path.parts[0].isdigit()

    @staticmethod
    def _row_to_alarm(row: sqlite3.Row) -> Alarm:
        col_names = row.keys()
        int_min = int(row["interval_minutes"]) if ("interval_minutes" in col_names and row["interval_minutes"]) else 0
        if not int_min and row["hourly_repeat"]:
            int_min = max(1, int(row["hourly_interval"])) * 60
        if not int_min:
            int_min = 60

        exclude_holidays = bool(row["exclude_holidays"]) if "exclude_holidays" in col_names else False

        return Alarm(
            alarm_id=row["id"],
            title=row["title"],
            start_date=date.fromisoformat(row["start_date"]) if row["start_date"] else None,
            end_date=date.fromisoformat(row["end_date"]) if row["end_date"] else None,
            alarm_time=row["alarm_time"] or "",
            repeat_days=json.loads(row["repeat_days_json"] or "[]"),
            alert_offset=row["alert_offset"] or "at_start",
            enabled=bool(row["enabled"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            hourly_repeat=bool(row["hourly_repeat"]),
            hourly_interval=int(row["hourly_interval"]),
            hourly_end_time=row["hourly_end_time"] or "",
            interval_minutes=int_min,
            exclude_holidays=exclude_holidays,
        )

    def upsert_alarm(self, alarm: Alarm) -> Alarm:
        now = datetime.now().isoformat(timespec="seconds")
        interval_min = alarm.interval_minutes if alarm.interval_minutes > 0 else max(1, alarm.hourly_interval) * 60
        values = (
            alarm.title,
            alarm.start_date.isoformat() if alarm.start_date else None,
            alarm.end_date.isoformat() if alarm.end_date else None,
            alarm.alarm_time,
            json.dumps(alarm.repeat_days, ensure_ascii=False),
            alarm.alert_offset,
            int(alarm.enabled),
            int(alarm.hourly_repeat),
            alarm.hourly_interval,
            alarm.hourly_end_time,
            interval_min,
            int(getattr(alarm, "exclude_holidays", False)),
        )
        if alarm.alarm_id is None:
            cursor = self.connection.execute(
                """
                INSERT INTO alarms (
                    title, start_date, end_date, alarm_time, repeat_days_json,
                    alert_offset, enabled, hourly_repeat, hourly_interval, hourly_end_time,
                    interval_minutes, exclude_holidays, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                values + (now, now),
            )
            alarm.alarm_id = int(cursor.lastrowid)
            alarm.created_at = datetime.fromisoformat(now)
            alarm.updated_at = datetime.fromisoformat(now)
        else:
            self.connection.execute(
                """
                UPDATE alarms
                SET title=?, start_date=?, end_date=?, alarm_time=?, repeat_days_json=?,
                    alert_offset=?, enabled=?, hourly_repeat=?, hourly_interval=?, hourly_end_time=?,
                    interval_minutes=?, exclude_holidays=?, updated_at=?
                WHERE id = ?
                """,
                values + (now, alarm.alarm_id),
            )
            alarm.updated_at = datetime.fromisoformat(now)
        self.connection.commit()
        return alarm

    def delete_alarm(self, alarm_id: int) -> None:
        self.connection.execute("DELETE FROM alarms WHERE id = ?", (alarm_id,))
        self.connection.commit()

    def list_alarms(self) -> list[Alarm]:
        rows = self.connection.execute("SELECT * FROM alarms ORDER BY alarm_time ASC, id ASC").fetchall()
        return [self._row_to_alarm(row) for row in rows]

    def get_alarm(self, alarm_id: int) -> Alarm | None:
        row = self.connection.execute("SELECT * FROM alarms WHERE id = ?", (alarm_id,)).fetchone()
        return self._row_to_alarm(row) if row else None

    def list_memo_groups(self) -> list[dict]:
        raw = self.get_setting("memo_groups_v1", "[]")
        try:
            groups = json.loads(raw)
            return groups if isinstance(groups, list) else []
        except Exception:
            return []

    def get_memo_group(self, group_id: str) -> dict | None:
        for g in self.list_memo_groups():
            if g.get("id") == group_id:
                return g
        return None

    def upsert_memo_group(self, group_dict: dict, persist: bool = True) -> dict:
        groups = self.list_memo_groups()
        gid = group_dict.get("id")
        if not gid:
            import uuid
            gid = f"grp_{uuid.uuid4().hex[:8]}"
            group_dict["id"] = gid
        found = False
        for i, g in enumerate(groups):
            if g.get("id") == gid:
                groups[i] = {**g, **group_dict}
                found = True
                break
        if not found:
            groups.append(group_dict)
        self.set_setting("memo_groups_v1", json.dumps(groups, ensure_ascii=False))
        if persist:
            self.save()
        return group_dict

    def delete_memo_group(self, group_id: str, delete_memos: bool = False) -> None:
        groups = [g for g in self.list_memo_groups() if g.get("id") != group_id]
        self.set_setting("memo_groups_v1", json.dumps(groups, ensure_ascii=False))
        if delete_memos:
            for entry in self.list_memos():
                if entry.memo_group == group_id and entry.entry_id:
                    self.delete_entry(entry.entry_id)
        else:
            for entry in self.list_memos():
                if entry.memo_group == group_id:
                    entry.memo_group = ""
                    self.upsert_entry(entry)
        self.save()

    # =========================================================================
    # 업무 및 인수인계 매뉴얼 (Work Management & Knowledge Hub / RAG)
    # =========================================================================

    def list_work_categories(self, tab_id: int | None = None) -> list[dict]:
        """업무 분류 목록 조회 (parent_id 및 tab_id 포함)"""
        self._ensure_default_work_data_if_empty()
        cols = {row["name"] for row in self.connection.execute("PRAGMA table_info(work_categories)").fetchall()}
        has_tab = "tab_id" in cols
        if has_tab:
            if tab_id is not None:
                rows = self.connection.execute(
                    "SELECT id, name, parent_id, sort_order, tab_id, created_at, updated_at FROM work_categories WHERE tab_id = ? ORDER BY sort_order ASC, id ASC",
                    (int(tab_id),),
                ).fetchall()
            else:
                rows = self.connection.execute(
                    "SELECT id, name, parent_id, sort_order, tab_id, created_at, updated_at FROM work_categories ORDER BY sort_order ASC, id ASC"
                ).fetchall()
        else:
            rows = self.connection.execute(
                "SELECT id, name, parent_id, sort_order, created_at, updated_at FROM work_categories ORDER BY sort_order ASC, id ASC"
            ).fetchall()
        results = []
        for row in rows:
            d = dict(row)
            if "tab_id" not in d:
                d["tab_id"] = 1
            results.append(d)
        return results

    def add_work_category(self, name: str, sort_order: int = 0, parent_id: int | None = None, tab_id: int = 1) -> int:
        now = datetime.now().isoformat()
        cols = {row["name"] for row in self.connection.execute("PRAGMA table_info(work_categories)").fetchall()}
        if "tab_id" in cols:
            cursor = self.connection.execute(
                "INSERT INTO work_categories (name, sort_order, parent_id, tab_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
                (name.strip(), sort_order, parent_id, int(tab_id), now, now),
            )
        else:
            cursor = self.connection.execute(
                "INSERT INTO work_categories (name, sort_order, parent_id, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (name.strip(), sort_order, parent_id, now, now),
            )
        self.save()
        return cursor.lastrowid

    def update_work_category(self, cat_id: int, name: str) -> None:
        now = datetime.now().isoformat()
        self.connection.execute(
            "UPDATE work_categories SET name = ?, updated_at = ? WHERE id = ?",
            (name.strip(), now, cat_id),
        )
        self.save()

    def update_work_category_parent(self, cat_id: int, parent_id: int | None, sort_order: int) -> None:
        now = datetime.now().isoformat()
        self.connection.execute(
            "UPDATE work_categories SET parent_id = ?, sort_order = ?, updated_at = ? WHERE id = ?",
            (parent_id, sort_order, now, cat_id),
        )
        self.save()

    def update_work_category_tab(self, cat_id: int, tab_id: int) -> None:
        """카테고리 및 그 하위 카테고리들의 소속 탭(tab_id) 일괄 변경"""
        now = datetime.now().isoformat()
        cols = {row["name"] for row in self.connection.execute("PRAGMA table_info(work_categories)").fetchall()}
        if "tab_id" in cols:
            cat_ids = [cat_id]
            idx = 0
            while idx < len(cat_ids):
                curr = cat_ids[idx]
                idx += 1
                sub_rows = self.connection.execute("SELECT id FROM work_categories WHERE parent_id = ?", (curr,)).fetchall()
                for r in sub_rows:
                    if r["id"] not in cat_ids:
                        cat_ids.append(r["id"])
            placeholders = ",".join("?" for _ in cat_ids)
            self.connection.execute(
                f"UPDATE work_categories SET tab_id = ?, updated_at = ? WHERE id IN ({placeholders})",
                [int(tab_id), now, *cat_ids],
            )
            self.connection.execute(
                "UPDATE work_categories SET parent_id = NULL, updated_at = ? WHERE id = ?",
                (now, cat_id),
            )
            self.save()

    def delete_work_category(self, cat_id: int) -> None:
        from taskcalendar import work_files

        # 카테고리 정보 조회 (물리 디렉토리 삭제용)
        row = self.connection.execute(
            "SELECT name, tab_id, parent_id FROM work_categories WHERE id = ?", (int(cat_id),)
        ).fetchone()

        # 1. 하위 카테고리도 재귀 삭제
        sub_rows = self.connection.execute("SELECT id FROM work_categories WHERE parent_id = ?", (cat_id,)).fetchall()
        for r in sub_rows:
            self.delete_work_category(r["id"])

        # 2. 해당 카테고리에 속한 모든 업무 항목도 완전 삭제 (첨부파일 및 본문 파일 포함)
        work_rows = self.connection.execute(
            "SELECT id FROM work_items WHERE category_id = ?", (int(cat_id),)
        ).fetchall()
        for wr in work_rows:
            self.delete_work_item(wr["id"])

        # 3. 물리 디렉토리 삭제 (work/ 및 work/attach/)
        if row and row["name"]:
            try:
                catpath = self._category_chain_name(row["name"], row["parent_id"])
                grp = str(row["tab_id"] or 1)
                work_files.delete_category_dir(grp, catpath)
                for g in ("1", "2", "3", "4", "5"):
                    work_files.delete_category_dir(g, catpath)
            except Exception:
                pass

        self.connection.execute("DELETE FROM work_categories WHERE id = ?", (cat_id,))
        self.save()

    def cleanup_duplicate_work_categories(self) -> int:
        """
        동기화 시 번호 접두사가 포함되어 중복 생성된 카테고리(예: '1.내부감사')를
        원래 정상 카테고리('내부감사')로 정리 및 통합하고 중복 항목을 정리한다.
        """
        from taskcalendar.work_files import strip_category_prefix
        import re

        cats = self.list_work_categories()
        clean_cats: dict[tuple[int, str], int] = {}
        for c in cats:
            name = str(c.get("name") or "").strip()
            if not re.match(r"^\d+[\.\-_ ]", name):
                tab = int(c.get("tab_id") or 1)
                clean_cats[(tab, name)] = c["id"]
                clean_cats[(0, name)] = c["id"]

        dotted_cats = [c for c in cats if re.match(r"^\d+[\.\-_ ]", str(c.get("name") or "").strip())]
        merged_count = 0
        for dc in dotted_cats:
            raw_name = str(dc.get("name") or "").strip()
            clean_name = strip_category_prefix(raw_name)
            tab_id = int(dc.get("tab_id") or 1)
            target_cid = clean_cats.get((tab_id, clean_name)) or clean_cats.get((0, clean_name))

            items = self.connection.execute(
                "SELECT id, title FROM work_items WHERE category_id = ?", (dc["id"],)
            ).fetchall()
            for it in items:
                title = str(it["title"] or "").strip()
                if title.isdigit() and len(title) <= 2:
                    self.connection.execute("DELETE FROM work_items WHERE id = ?", (it["id"],))
                    continue
                if target_cid:
                    existing = self.connection.execute(
                        "SELECT id FROM work_items WHERE category_id = ? AND title = ?",
                        (target_cid, title),
                    ).fetchone()
                    if existing:
                        self.connection.execute("DELETE FROM work_items WHERE id = ?", (it["id"],))
                    else:
                        self.connection.execute(
                            "UPDATE work_items SET category_id = ? WHERE id = ?",
                            (target_cid, it["id"]),
                        )
                else:
                    self.connection.execute(
                        "UPDATE work_categories SET name = ? WHERE id = ?",
                        (clean_name, dc["id"]),
                    )
                    clean_cats[(tab_id, clean_name)] = dc["id"]
                    clean_cats[(0, clean_name)] = dc["id"]
                    target_cid = dc["id"]

            if target_cid != dc["id"]:
                self.connection.execute("DELETE FROM work_categories WHERE id = ?", (dc["id"],))
            merged_count += 1

        # 일반 행정 루트에 직접 귀속된 기본 업무 문서들을 세부 하위 분류(문서 관리, 회의 운영, 차량·자산 관리)로 자동 정상화
        subcat_map = {
            "공문 발송 및 결재 관리": "문서 관리",
            "공문서 원본 보관 및 이관": "문서 관리",
            "부서 비상연락망 서식": "문서 관리",
            "[제출서류]서비스 개발 부문 (2)": "문서 관리",
            "부서 주간업무 회의 준비": "회의 운영",
            "회의록 작성 및 결재": "회의 운영",
            "공무차량 운행일지 관리": "차량·자산 관리",
        }
        for title, sub_name in subcat_map.items():
            tgt_cid = clean_cats.get((1, sub_name)) or clean_cats.get((0, sub_name))
            if tgt_cid:
                existing_in_tgt = self.connection.execute(
                    "SELECT id FROM work_items WHERE category_id = ? AND title = ?",
                    (tgt_cid, title),
                ).fetchone()
                if existing_in_tgt:
                    # 대상 분류에 이미 해당 업무가 있으면 루트에 남은 중복은 삭제
                    self.connection.execute(
                        "DELETE FROM work_items WHERE title = ? AND category_id = (SELECT id FROM work_categories WHERE name = '일반 행정' AND parent_id IS NULL LIMIT 1) AND id != ?",
                        (title, existing_in_tgt["id"]),
                    )
                else:
                    self.connection.execute(
                        "UPDATE work_items SET category_id = ? WHERE title = ? AND category_id = (SELECT id FROM work_categories WHERE name = '일반 행정' AND parent_id IS NULL LIMIT 1)",
                        (tgt_cid, title),
                    )

        # 동일 카테고리 내 중복 업무 항목 자동 정리
        dups_removed = self.cleanup_duplicate_work_items()
        self.save()
        return merged_count + dups_removed

    def cleanup_duplicate_work_items(self) -> int:
        """
        동일한 카테고리(폴더) 내에 동일한 제목을 가진 중복 업무 항목을 정리한다.
        - 내용(hwpx_blob 등)이 보존된 것을 우선 유지
        - 중복 항목의 첨부파일, RAG 인덱스 및 레코드를 안전하게 정리
        - 디스크 상의 중복 사본 파일 (예: '제목 (1).hwpx')도 함께 정리
        """
        rows = self.connection.execute(
            """
            SELECT id, category_id, title, hwpx_blob, updated_at, created_at
            FROM work_items
            ORDER BY category_id, title, id
            """
        ).fetchall()

        from collections import defaultdict
        grouped = defaultdict(list)
        for r in rows:
            cid = r["category_id"]
            title = (r["title"] or "").strip()
            grouped[(cid, title)].append(r)

        deleted_count = 0
        from taskcalendar import work_files

        for (cid, title), items in grouped.items():
            if len(items) <= 1:
                continue

            def _sort_key(it):
                blob_len = len(it["hwpx_blob"]) if it["hwpx_blob"] else 0
                has_blob = 1 if blob_len > 0 else 0
                return (has_blob, blob_len, it["updated_at"] or "", -it["id"])

            sorted_items = sorted(items, key=_sort_key, reverse=True)
            keep_item = sorted_items[0]
            dups_to_delete = sorted_items[1:]

            for dup in dups_to_delete:
                dup_id = dup["id"]
                try:
                    self.delete_all_work_attachment_files(dup_id)
                except Exception:
                    pass
                self.connection.execute("DELETE FROM work_items WHERE id = ?", (dup_id,))
                self.connection.execute("DELETE FROM work_attachments WHERE work_id = ?", (dup_id,))
                self.connection.execute("DELETE FROM work_rag_chunks WHERE work_id = ?", (dup_id,))
                try:
                    self.connection.execute("DELETE FROM work_rag_fts WHERE work_id = ?", (dup_id,))
                except Exception:
                    pass
                deleted_count += 1

            # 디스크 상의 중복 파일 정리 (예: [제출서류]서비스 개발 부문 (2) (1).hwpx)
            try:
                c_row = self.connection.execute(
                    "SELECT name, parent_id, tab_id, sort_order FROM work_categories WHERE id = ?",
                    (cid,)
                ).fetchone()
                if c_row:
                    grp = str(c_row["tab_id"] or "1")
                    cat_path = self._category_chain_name(c_row["name"] or "", c_row["parent_id"], c_row["sort_order"])
                    c_dir = work_files.category_dir(grp, cat_path)
                    if c_dir.exists():
                        stem = work_files.sheet_file_stem(title)
                        stem_lower = stem.lower()
                        for f in list(c_dir.iterdir()):
                            if f.is_file() and f.suffix.lower() in (".hwpx", ".hwp"):
                                f_stem_lower = f.stem.lower()
                                if f_stem_lower != stem_lower and f_stem_lower.startswith(stem_lower) and ("(" in f_stem_lower):
                                    try:
                                        f.unlink()
                                    except Exception:
                                        pass
            except Exception:
                pass

        if deleted_count > 0:
            self.save()
        return deleted_count

    def update_work_item_category(self, work_id: int, category_id: int) -> None:
        """업무 항목의 소속 카테고리(분류) 변경 (중복 시 기존 항목에 병합/정리)"""
        row = self.connection.execute("SELECT title, hwpx_blob FROM work_items WHERE id = ?", (work_id,)).fetchone()
        if row:
            title = (row["title"] or "").strip()
            existing = self.connection.execute(
                "SELECT id, hwpx_blob FROM work_items WHERE category_id = ? AND title = ? AND id != ?",
                (category_id, title, work_id),
            ).fetchone()
            if existing:
                # 대상 카테고리에 이미 동일한 제목의 업무가 있다면, 내용(blob)을 보존하며 중복 행 제거
                if not existing["hwpx_blob"] and row["hwpx_blob"]:
                    self.connection.execute("UPDATE work_items SET hwpx_blob = ? WHERE id = ?", (row["hwpx_blob"], existing["id"]))
                self.delete_work_item(work_id)
                return

        now = datetime.now().isoformat()
        self.connection.execute(
            "UPDATE work_items SET category_id = ?, updated_at = ? WHERE id = ?",
            (category_id, now, work_id),
        )
        self.save()

    def list_work_items(self, category_id: int | None = None) -> list[dict]:
        """업무 항목 목록 조회 (첨부파일 목록 포함)"""
        self._ensure_default_work_data_if_empty()
        query = """
            SELECT w.id, w.category_id, c.name AS category_name, w.title, w.cycle, w.assignee,
                   w.deadline, w.content_text, w.content_html, w.hwpx_blob, w.sort_order,
                   w.created_at, w.updated_at
            FROM work_items w
            LEFT JOIN work_categories c ON w.category_id = c.id
        """
        params = []
        if category_id is not None:
            query += " WHERE w.category_id = ?"
            params.append(category_id)
        query += " ORDER BY w.sort_order ASC, w.id ASC"

        rows = self.connection.execute(query, params).fetchall()
        items = []
        for r in rows:
            d = dict(r)
            d["attachments"] = self.list_work_attachments(d["id"])
            items.append(d)
        return items

    def get_work_item(self, work_id: int) -> dict | None:
        row = self.connection.execute(
            """
            SELECT w.id, w.category_id, c.name AS category_name, w.title, w.cycle, w.assignee,
                   w.deadline, w.content_text, w.content_html, w.hwpx_blob, w.sort_order,
                   w.created_at, w.updated_at
            FROM work_items w
            LEFT JOIN work_categories c ON w.category_id = c.id
            WHERE w.id = ?
            """,
            (work_id,),
        ).fetchone()
        if not row:
            return None
        d = dict(row)
        d["attachments"] = self.list_work_attachments(work_id)
        return d

    def upsert_work_item(
        self,
        work_id: int | None,
        title: str,
        category_name: str = "일반 업무",
        category_id: int | None = None,
        cycle: str = "수시",
        assignee: str = "",
        deadline: str = "",
        content_text: str = "",
        content_html: str = "",
        hwpx_blob: bytes | None = None,
        sort_order: int = 0,
    ) -> int:
        """업무 항목 생성 또는 수정 및 RAG 인덱싱 연동 (동일 분류 내 동일 업무명 중복 생성 방지)"""
        now = datetime.now().isoformat()
        cat_id = category_id
        if cat_id is None:
            cat_row = self.connection.execute(
                "SELECT id FROM work_categories WHERE name = ?", (category_name.strip(),)
            ).fetchone()
            if cat_row:
                cat_id = cat_row["id"]
            else:
                cat_id = self.add_work_category(category_name.strip())

        clean_title = title.strip()

        # 중복 방지: 동일 카테고리 내 동일 제목의 업무가 이미 존재하면 해당 ID를 재사용하여 갱신(UPDATE) 처리
        if work_id is None or work_id <= 0:
            existing = self.connection.execute(
                "SELECT id, hwpx_blob FROM work_items WHERE category_id = ? AND title = ?",
                (cat_id, clean_title),
            ).fetchone()
            if existing:
                work_id = existing["id"]
                if hwpx_blob is None and existing["hwpx_blob"]:
                    hwpx_blob = existing["hwpx_blob"]

        if work_id is None or work_id <= 0:
            cursor = self.connection.execute(
                """
                INSERT INTO work_items (
                    category_id, title, cycle, assignee, deadline,
                    content_text, content_html, hwpx_blob, sort_order, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (cat_id, clean_title, cycle, assignee.strip(), deadline.strip(),
                 content_text, content_html, hwpx_blob, sort_order, now, now),
            )
            work_id = cursor.lastrowid
        else:
            if hwpx_blob is not None:
                self.connection.execute(
                    """
                    UPDATE work_items SET
                        category_id = ?, title = ?, cycle = ?, assignee = ?, deadline = ?,
                        content_text = ?, content_html = ?, hwpx_blob = ?, sort_order = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (cat_id, clean_title, cycle, assignee.strip(), deadline.strip(),
                     content_text, content_html, hwpx_blob, sort_order, now, work_id),
                )
            else:
                self.connection.execute(
                    """
                    UPDATE work_items SET
                        category_id = ?, title = ?, cycle = ?, assignee = ?, deadline = ?,
                        content_text = ?, content_html = ?, sort_order = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (cat_id, clean_title, cycle, assignee.strip(), deadline.strip(),
                     content_text, content_html, sort_order, now, work_id),
                )

        self._update_work_rag_index(work_id, clean_title, category_name, content_text)
        self.save()
        return work_id

    def update_work_item_title(self, work_id: int, title: str) -> None:
        """업무문서 제목만 변경 (동일 분류 내 중복 방지)"""
        clean_title = (title or "").strip()
        if not clean_title:
            return
        row = self.connection.execute("SELECT category_id FROM work_items WHERE id = ?", (work_id,)).fetchone()
        if row:
            cid = row["category_id"]
            existing = self.connection.execute(
                "SELECT id FROM work_items WHERE category_id = ? AND title = ? AND id != ?",
                (cid, clean_title, work_id),
            ).fetchone()
            if existing:
                # 같은 분류에 이미 동일 제목의 업무가 있다면 중복 방지를 위해 변경 건너뜀
                return
        self.connection.execute(
            "UPDATE work_items SET title = ?, updated_at = ? WHERE id = ?",
            (clean_title, datetime.now().isoformat(), work_id),
        )
        self.save()

    def delete_work_item(self, work_id: int) -> None:
        self.delete_all_work_attachment_files(work_id)
        self.connection.execute("DELETE FROM work_items WHERE id = ?", (work_id,))
        self.connection.execute("DELETE FROM work_attachments WHERE work_id = ?", (work_id,))
        self.connection.execute("DELETE FROM work_rag_chunks WHERE work_id = ?", (work_id,))
        try:
            self.connection.execute("DELETE FROM work_rag_fts WHERE work_id = ?", (work_id,))
        except Exception:
            pass
        self.save()

    def _category_chain_name(self, name: str, parent_id, sort_order: int | None = None) -> str:
        """분류명 + parent_id → '1.상위/1.분류' 계층 경로 문자열 (번호 자동 부여)"""
        from taskcalendar import work_files

        chain, seen = [], set()
        cur_name, cur_pid = name, parent_id
        cur_order = sort_order
        while cur_name and (cur_pid is None or cur_pid not in seen):
            if cur_pid is not None:
                seen.add(cur_pid)
            chain.append(work_files.format_numbered_category(cur_name, cur_order))
            if not cur_pid:
                break
            row = self.connection.execute(
                "SELECT name, parent_id, sort_order FROM work_categories WHERE id = ?", (cur_pid,)
            ).fetchone()
            cur_name = row["name"] if row else None
            cur_pid = row["parent_id"] if row else None
            cur_order = row["sort_order"] if row else 1
        chain.reverse()
        return "/".join(chain) if chain else work_files.format_numbered_category(name or "미분류", 1)

    def get_work_attachments_dir(self, work_id: int, subfolder: str = "") -> Path:
        """업무 첨부 디렉토리: data/work/attachments/<그룹>/<분류경로>/<업무명>/<subfolder>"""
        from taskcalendar import work_files

        row = self.connection.execute(
            "SELECT w.title AS title, c.name AS cat, c.tab_id AS tab, c.parent_id AS pid, c.sort_order AS sort_order "
            "FROM work_items w LEFT JOIN work_categories c ON w.category_id = c.id WHERE w.id = ?",
            (int(work_id),),
        ).fetchone()
        title = ((row["title"] if row else "") or "무제 업무")
        catpath = self._category_chain_name(row["cat"], row["pid"], row["sort_order"]) if row and row["cat"] else "1.미분류"
        grp = str((row["tab"] if row else None) or 1)
        d = work_files.attach_dir(grp, catpath, title)
        if subfolder:
            clean_sub = Path(subfolder.strip().replace("\\", "/")).as_posix().strip("/")
            if clean_sub and ".." not in clean_sub:
                d = d / clean_sub
        d.mkdir(parents=True, exist_ok=True)
        return d

    def update_attachment_paths_under(self, old_dir: str, new_dir: str) -> int:
        """지정 폴더 하위 첨부의 file_path를 새 폴더 기준으로 갱신(업무 이름 변경 시)."""
        rows = self.connection.execute("SELECT id, file_path FROM work_attachments").fetchall()
        n = 0
        for r in rows:
            p = str(r["file_path"] or "")
            if p and p.startswith(old_dir):
                self.connection.execute(
                    "UPDATE work_attachments SET file_path = ? WHERE id = ?",
                    (new_dir + p[len(old_dir):], r["id"]),
                )
                n += 1
        if n:
            self.save()
        return n

    def migrate_work_attachments_into_work_tree(self) -> int:
        """기존 첨부(db/attachments/work/work_{id}/…)를 work/ 트리로 1회 이관(파일 이동 + DB 경로 갱신)."""
        import shutil
        from taskcalendar import work_files

        attach_root_str = str(work_files.work_root() / work_files.ATTACH_ROOT)
        rows = self.connection.execute(
            "SELECT id, work_id, file_path, folder_path FROM work_attachments"
        ).fetchall()
        moved = 0
        for r in rows:
            try:
                old = Path(r["file_path"] or "")
                if not old.exists() or not old.is_file():
                    continue
                if attach_root_str in str(old):  # 이미 work/attach/ 안에 있음
                    continue
                target_dir = self.get_work_attachments_dir(int(r["work_id"]), (r["folder_path"] or "").strip())
                dest = target_dir / old.name
                if dest.exists() and dest.resolve() != old.resolve():
                    dest = work_files.unique_path(dest)
                if dest.resolve() != old.resolve():
                    shutil.move(str(old), str(dest))
                self.connection.execute(
                    "UPDATE work_attachments SET file_path = ? WHERE id = ?", (str(dest), r["id"])
                )
                moved += 1
            except Exception as e:
                logger.warning("attach migration failed (id=%s): %s", r.get("id"), e)
        if moved:
            self.save()
        return moved

    def copy_work_attachment_file(self, work_id: int, source_path: Path | str, subfolder: str = "") -> tuple[str, str, str]:
        """
        외부 파일을 프로그램 내부 업무 첨부파일 보관 디렉토리에 복사
        반환값: (저장된_절대경로문자열, 파일크기문자열, 저장된파일명)
        """
        src = Path(source_path)
        if not src.exists():
            raise FileNotFoundError(f"Source file not found: {source_path}")

        target_dir = self.get_work_attachments_dir(work_id, subfolder)
        file_name = src.name
        dest = target_dir / file_name

        # 이름 중복 시 (1), (2) 번호 부여
        counter = 1
        base_stem = src.stem
        suffix = src.suffix
        while dest.exists() and dest.resolve() != src.resolve():
            dest = target_dir / f"{base_stem} ({counter}){suffix}"
            counter += 1

        if dest.resolve() != src.resolve():
            import shutil
            shutil.copy2(src, dest)

        size_bytes = dest.stat().st_size
        size_str = self._format_file_size(size_bytes)
        return str(dest), size_str, dest.name

    @staticmethod
    def _format_file_size(size_bytes: int) -> str:
        if size_bytes < 1024:
            return f"{size_bytes} B"
        elif size_bytes < 1024 * 1024:
            return f"{size_bytes / 1024:.1f} KB"
        elif size_bytes < 1024 * 1024 * 1024:
            return f"{size_bytes / (1024 * 1024):.1f} MB"
        else:
            return f"{size_bytes / (1024 * 1024 * 1024):.1f} GB"

    def list_work_attachments(self, work_id: int) -> list[dict]:
        rows = self.connection.execute(
            "SELECT id, work_id, file_name, file_path, file_size, file_type, folder_path, extracted_text, created_at "
            "FROM work_attachments WHERE work_id = ? ORDER BY id ASC",
            (work_id,),
        ).fetchall()
        return [dict(r) for r in rows]

    def add_work_attachment(
        self,
        work_id: int,
        file_name: str,
        file_path: str,
        file_size: str,
        file_type: str = "",
        folder_path: str = "",
        extracted_text: str = "",
    ) -> int:
        now = datetime.now().isoformat()
        cursor = self.connection.execute(
            """
            INSERT INTO work_attachments (work_id, file_name, file_path, file_size, file_type, folder_path, extracted_text, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (work_id, file_name, file_path, file_size, file_type, folder_path, extracted_text, now),
        )
        att_id = cursor.lastrowid
        self.save()
        return att_id

    def rename_work_attachment(self, att_id: int, new_name: str) -> str:
        """첨부 파일의 실제 이름을 바꾸고 DB(file_name/file_path)를 갱신. 새 경로 반환(실패 시 "")."""
        from taskcalendar import work_files

        row = self.connection.execute(
            "SELECT file_path, file_name FROM work_attachments WHERE id = ?", (int(att_id),)
        ).fetchone()
        if not row:
            return ""
        old = Path(row["file_path"] or "")
        if not old.exists() or not old.is_file():
            return ""
        safe = work_files.sanitize_component((new_name or "").strip(), old.stem)
        if not Path(safe).suffix:
            safe = safe + old.suffix
        dest = old.parent / safe
        if dest.exists() and dest.resolve() != old.resolve():
            dest = work_files.unique_path(dest)
        if dest.resolve() != old.resolve():
            try:
                old.rename(dest)
            except Exception as e:
                logger.warning("attachment rename failed: %s", e)
                return ""
        self.connection.execute(
            "UPDATE work_attachments SET file_name = ?, file_path = ? WHERE id = ?",
            (dest.name, str(dest), int(att_id)),
        )
        self.save()
        return str(dest)

    def delete_work_attachment(self, att_id: int, delete_file: bool = True) -> None:
        """첨부파일 DB 삭제 및 (선택 시) 디스크 상의 실제 보관 파일 영구 삭제"""
        row = self.connection.execute(
            "SELECT file_path FROM work_attachments WHERE id = ?", (att_id,)
        ).fetchone()
        if row and delete_file:
            path_str = row["file_path"]
            if path_str:
                try:
                    f = Path(path_str)
                    if f.exists() and f.is_file():
                        f.unlink()
                except Exception as e:
                    logger.warning(f"Could not delete physical attachment file: {path_str}: {e}")

        self.connection.execute("DELETE FROM work_attachments WHERE id = ?", (att_id,))
        self.connection.execute("DELETE FROM work_rag_chunks WHERE attachment_id = ?", (att_id,))
        self.save()
        if row and delete_file and path_str:
            try:
                from taskcalendar import work_files
                f = Path(path_str)
                att_root = work_files.work_root() / work_files.ATTACH_ROOT
                work_files.prune_empty_parent_dirs(f.parent, att_root)
            except Exception:
                pass

    def delete_work_attachment_folder(self, work_id: int, folder_path: str) -> None:
        """폴더 및 하위 모든 첨부파일 물리 파일 및 DB 삭제"""
        clean_sub = Path(folder_path.strip().replace("\\", "/")).as_posix().strip("/")
        folder_dir = self.get_work_attachments_dir(work_id, clean_sub)
        if folder_dir.exists():
            import shutil
            shutil.rmtree(folder_dir, ignore_errors=True)
            try:
                from taskcalendar import work_files
                att_root = work_files.work_root() / work_files.ATTACH_ROOT
                work_files.prune_empty_parent_dirs(folder_dir.parent, att_root)
            except Exception:
                pass

        self.connection.execute(
            "DELETE FROM work_attachments WHERE work_id = ? AND (folder_path = ? OR folder_path LIKE ? OR (file_type = 'folder' AND file_name = ?))",
            (work_id, clean_sub, f"{clean_sub}/%", clean_sub),
        )
        self.save()

    def rename_work_attachment_folder(self, work_id: int, old_folder_path: str, new_folder_path: str) -> None:
        """첨부파일 폴더 이름 변경 및 하위 파일 경로 일괄 갱신"""
        old_clean = Path(old_folder_path.strip().replace("\\", "/")).as_posix().strip("/")
        new_clean = Path(new_folder_path.strip().replace("\\", "/")).as_posix().strip("/")

        old_dir = self.get_work_attachments_dir(work_id, old_clean)
        new_dir = self.get_work_attachments_dir(work_id, new_clean)
        if old_dir.exists() and not new_dir.exists():
            import shutil
            shutil.move(str(old_dir), str(new_dir))

        rows = self.connection.execute(
            "SELECT id, file_path, folder_path, file_name, file_type FROM work_attachments WHERE work_id = ?",
            (work_id,),
        ).fetchall()

        for r in rows:
            f_path = r["folder_path"]
            f_type = r["file_type"]
            f_name = r["file_name"]
            updated_folder = None
            if f_path == old_clean:
                updated_folder = new_clean
            elif f_path.startswith(old_clean + "/"):
                updated_folder = new_clean + f_path[len(old_clean):]

            new_file_name = f_name
            if f_type == "folder" and f_name == Path(old_clean).name:
                new_file_name = Path(new_clean).name

            if updated_folder is not None or new_file_name != f_name:
                curr_folder = updated_folder if updated_folder is not None else f_path
                new_phys_path = r["file_path"]
                if new_phys_path and str(old_dir) in new_phys_path:
                    new_phys_path = new_phys_path.replace(str(old_dir), str(new_dir))
                self.connection.execute(
                    "UPDATE work_attachments SET folder_path = ?, file_name = ?, file_path = ? WHERE id = ?",
                    (curr_folder, new_file_name, new_phys_path, r["id"]),
                )
        self.save()

    def delete_all_work_attachment_files(self, work_id: int) -> None:
        """업무 삭제 시 본문 파일 및 첨부 디렉토리 물리 삭제 (work/ 파일 + 첨부 폴더)"""
        import shutil
        from taskcalendar import work_files

        # 1. work_attachments 테이블에 기록된 실제 파일들 물리 삭제
        try:
            att_rows = self.connection.execute(
                "SELECT file_path FROM work_attachments WHERE work_id = ?", (int(work_id),)
            ).fetchall()
            for ar in att_rows:
                fp_str = ar["file_path"]
                if fp_str:
                    fp = Path(fp_str)
                    try:
                        if fp.is_file():
                            fp.unlink(missing_ok=True)
                        elif fp.is_dir():
                            shutil.rmtree(fp, ignore_errors=True)
                        if fp.parent.exists() and not any(fp.parent.iterdir()):
                            fp.parent.rmdir()
                    except Exception:
                        pass
        except Exception:
            pass

        targets = [self.attachments_root / "work" / f"work_{work_id}"]
        try:
            row = self.connection.execute(
                "SELECT w.title AS title, c.name AS cat, c.tab_id AS tab, c.parent_id AS pid, c.sort_order AS sort_order "
                "FROM work_items w LEFT JOIN work_categories c ON w.category_id = c.id WHERE w.id = ?",
                (int(work_id),),
            ).fetchone()
            if row and row["title"]:
                catpath = self._category_chain_name(row["cat"], row["pid"], row["sort_order"]) if row["cat"] else "1.미분류"
                grp = str(row["tab"] or 1)
                # 2. work/ 본문 파일 물리 삭제 (1~5 모든 탭 폴더에서 정리)
                try:
                    work_files.delete_sheet_file(grp, catpath, row["title"])
                    for g in ("1", "2", "3", "4", "5"):
                        work_files.delete_sheet_file(g, catpath, row["title"])
                except Exception:
                    pass
                # 3. 첨부 디렉토리 (1~5 모든 탭 폴더에서 정리)
                targets.append(work_files.attach_dir(grp, catpath, row["title"]))
                for g in ("1", "2", "3", "4", "5"):
                    cand = work_files.attach_dir(g, catpath, row["title"])
                    if cand.exists():
                        targets.append(cand)
        except Exception:
            pass
        for d in targets:
            try:
                if d.exists():
                    shutil.rmtree(d, ignore_errors=True)
                    att_root = work_files.work_root() / work_files.ATTACH_ROOT
                    work_files.prune_empty_parent_dirs(d.parent, att_root)
            except Exception as e:
                logger.warning(f"Could not delete work attachment directory {d}: {e}")

    def _update_work_rag_index(self, work_id: int, title: str, category: str, content_text: str) -> None:
        """업무 문서의 본문을 청킹하여 RAG 및 FTS 색인 테이블에 등록"""
        self.connection.execute("DELETE FROM work_rag_chunks WHERE work_id = ? AND attachment_id IS NULL", (work_id,))
        try:
            self.connection.execute("DELETE FROM work_rag_fts WHERE work_id = ?", (work_id,))
        except Exception:
            pass

        if not content_text or not content_text.strip():
            content_text = title

        chunks = []
        curr = []
        curr_len = 0
        for line in content_text.splitlines():
            line_str = line.strip()
            if not line_str:
                continue
            if curr_len + len(line_str) > 500:
                chunks.append("\n".join(curr))
                curr = [line_str]
                curr_len = len(line_str)
            else:
                curr.append(line_str)
                curr_len += len(line_str)
        if curr:
            chunks.append("\n".join(curr))

        if not chunks:
            chunks = [title]
        elif len(chunks) > 60:
            # 대용량 문서 색인 시 FTS 폭증 및 DB 팽창 방지
            chunks = chunks[:60]

        now = datetime.now().isoformat()
        for i, chunk in enumerate(chunks):
            self.connection.execute(
                """
                INSERT INTO work_rag_chunks (work_id, chunk_index, chunk_text, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (work_id, i, chunk, now),
            )
            try:
                self.connection.execute(
                    "INSERT INTO work_rag_fts (work_id, title, category, chunk_text) VALUES (?, ?, ?, ?)",
                    (work_id, title, category, chunk),
                )
            except Exception:
                pass

    def search_work_rag(self, query: str, limit: int = 15) -> list[dict]:
        """FTS5 기반 고속 RAG/키워드 지식 검색"""
        if not query or not query.strip():
            return []
        q = query.strip()
        try:
            fts_query = " OR ".join(f'"{token}"' for token in q.split() if token)
            rows = self.connection.execute(
                """
                SELECT w.id, w.title, c.name AS category_name, w.cycle, w.assignee, snippet(work_rag_fts, 3, '<b>', '</b>', '...', 15) AS snippet
                FROM work_rag_fts f
                JOIN work_items w ON f.work_id = w.id
                LEFT JOIN work_categories c ON w.category_id = c.id
                WHERE work_rag_fts MATCH ?
                LIMIT ?
                """,
                (fts_query, limit),
            ).fetchall()
            return [dict(r) for r in rows]
        except Exception:
            like = f"%{q}%"
            rows = self.connection.execute(
                """
                SELECT w.id, w.title, c.name AS category_name, w.cycle, w.assignee, w.content_text AS snippet
                FROM work_items w
                LEFT JOIN work_categories c ON w.category_id = c.id
                WHERE w.title LIKE ? OR w.content_text LIKE ? OR c.name LIKE ?
                LIMIT ?
                """,
                (like, like, like, limit),
            ).fetchall()
            return [dict(r) for r in rows]

    def _ensure_default_work_data_if_empty(self) -> None:
        """초기 실행 시 빈 상태 유지 (샘플 데이터 자동 생성 안 함)"""
        return


def calendar_days(year: int, month: int) -> list[date]:
    cal = calendar.Calendar(firstweekday=6)
    days = [item for week in cal.monthdatescalendar(year, month)[:6] for item in week]
    while len(days) < 42:
        last = days[-1]
        days.append(last.fromordinal(last.toordinal() + 1))
    return days
