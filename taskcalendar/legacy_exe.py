"""예전 실행 파일(바로업무.exe) 정리.

v2.2.0 부터 실행 파일 이름이 calendar.exe 로 바뀌었다 (브라우저 taskcalendar:// 연동이 한글 파일명에서 동작하지 않아서).
새 exe 를 같은 폴더에 두면 예전 바로업무.exe 가 그대로 남는데, 자료를 data/ 로 옮긴 뒤 예전 exe 를 실행하면
빈 DB 로 시작해 자료가 두 곳으로 나뉜다. 그래서 calendar.exe 가 실행될 때:

1) 같은 폴더의 바로업무.exe 를 바로업무.exe.old 로 이름을 바꿔 실행되지 않게 한다 (지우지 않음 → 필요하면 되돌릴 수 있음)
2) 바탕화면·시작 메뉴·작업 표시줄에서 그 바로업무.exe 를 가리키는 바로가기를 calendar.exe 로 바꾼다
   (다른 폴더의 바로업무.exe 를 가리키는 바로가기는 그 폴더의 자료를 쓰는 것이므로 건드리지 않는다)
"""
from __future__ import annotations

import ctypes
import logging
import os
from datetime import datetime
from pathlib import Path

logger = logging.getLogger(__name__)

LEGACY_EXE_NAMES = ("바로업무.exe",)
_LEGACY_MARKERS = tuple(
    marker
    for name in LEGACY_EXE_NAMES
    for marker in (Path(name).stem.encode("utf-16-le"), Path(name).stem.encode("utf-8"), Path(name).stem.encode("cp949"))
)


def _known_desktop_dir() -> Path | None:
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        ) as key:
            raw, _ = winreg.QueryValueEx(key, "Desktop")
            return Path(os.path.expandvars(str(raw)))
    except Exception:
        return None


def default_shortcut_dirs() -> list[tuple[Path, bool]]:
    """(폴더, 하위 폴더까지 찾을지) 목록: 바탕화면, 시작 메뉴, 작업 표시줄 고정."""
    appdata = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming"))
    programdata = Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData"))
    public = Path(os.environ.get("PUBLIC", r"C:\Users\Public"))
    dirs: list[tuple[Path, bool]] = []
    desktop = _known_desktop_dir()
    if desktop is not None:
        dirs.append((desktop, False))
    dirs += [
        (Path.home() / "Desktop", False),
        (public / "Desktop", False),
        (appdata / "Microsoft" / "Windows" / "Start Menu" / "Programs", True),
        (programdata / "Microsoft" / "Windows" / "Start Menu" / "Programs", True),
        (appdata / "Microsoft" / "Internet Explorer" / "Quick Launch" / "User Pinned" / "TaskBar", False),
        (appdata / "Microsoft" / "Internet Explorer" / "Quick Launch", False),
    ]
    seen: set[str] = set()
    unique: list[tuple[Path, bool]] = []
    for d, recursive in dirs:
        key = str(d).lower()
        if key not in seen:
            seen.add(key)
            unique.append((d, recursive))
    return unique


def _candidate_shortcuts(dirs: list[tuple[Path, bool]]) -> list[Path]:
    """바로업무 이름이 들어 있는 .lnk 만 고른다 (모든 바로가기를 열어 보지 않도록)."""
    found: list[Path] = []
    for folder, recursive in dirs:
        try:
            if not folder.is_dir():
                continue
            files = folder.rglob("*.lnk") if recursive else folder.glob("*.lnk")
            for lnk in files:
                try:
                    data = lnk.read_bytes()
                except OSError:
                    continue
                if any(marker in data for marker in _LEGACY_MARKERS):
                    found.append(lnk)
        except OSError:
            continue
    return found


# ---- 바로가기(.lnk) 읽기·쓰기: 윈도우 기본 COM(IShellLink)을 ctypes 로 직접 호출 ----
# (예전에는 외부 스크립트 프로세스를 숨겨 실행했는데, 백신·EDR 에 의심 행위로 탐지될 수 있어
#  외부 프로세스 없이 처리하도록 바꿈)
class _GUID(ctypes.Structure):
    _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort), ("d3", ctypes.c_ushort), ("d4", ctypes.c_ubyte * 8)]

    def __init__(self, text: str) -> None:
        super().__init__()
        ctypes.oledll.ole32.CLSIDFromString(ctypes.c_wchar_p(text), ctypes.byref(self))


_CLSID_ShellLink = "{00021401-0000-0000-C000-000000000046}"
_IID_IShellLinkW = "{000214F9-0000-0000-C000-000000000046}"
_IID_IPersistFile = "{0000010B-0000-0000-C000-000000000046}"
_HR = ctypes.c_long


def _vcall(obj: ctypes.c_void_p, index: int, argtypes: tuple, *args) -> int:
    """COM 인터페이스 vtable 의 index 번째 메서드 호출."""
    vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
    fn = ctypes.WINFUNCTYPE(_HR, ctypes.c_void_p, *argtypes)(vtbl[index])
    return fn(obj, *args)


def _release(obj: ctypes.c_void_p) -> None:
    if obj:
        vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(vtbl[2])(obj)


def _retarget_one(lnk: Path, old_targets: set[str], new_target: Path) -> bool:
    """바로가기 하나: 대상이 old_targets 중 하나면 new_target 으로 바꾸고 True."""
    ole32 = ctypes.oledll.ole32
    link = ctypes.c_void_p()
    pf = ctypes.c_void_p()
    try:
        ole32.CoCreateInstance(ctypes.byref(_GUID(_CLSID_ShellLink)), None, 1, ctypes.byref(_GUID(_IID_IShellLinkW)), ctypes.byref(link))
        _vcall(link, 0, (ctypes.c_void_p, ctypes.c_void_p), ctypes.byref(_GUID(_IID_IPersistFile)), ctypes.byref(pf))  # QueryInterface
        if _vcall(pf, 5, (ctypes.c_wchar_p, ctypes.c_ulong), str(lnk), 0) != 0:  # IPersistFile::Load
            return False
        buf = ctypes.create_unicode_buffer(1024)
        _vcall(link, 3, (ctypes.c_wchar_p, ctypes.c_int, ctypes.c_void_p, ctypes.c_ulong), buf, 1024, None, 0x4)  # GetPath(SLGP_RAWPATH)
        current = os.path.normcase(os.path.expandvars(buf.value))
        if current not in old_targets:
            return False
        _vcall(link, 20, (ctypes.c_wchar_p,), str(new_target))  # SetPath
        _vcall(link, 9, (ctypes.c_wchar_p,), str(new_target.parent))  # SetWorkingDirectory
        _vcall(link, 17, (ctypes.c_wchar_p, ctypes.c_int), str(new_target), 0)  # SetIconLocation
        return _vcall(pf, 6, (ctypes.c_wchar_p, ctypes.c_int), None, 1) == 0  # IPersistFile::Save
    except OSError as exc:
        logger.warning("shortcut retarget failed %s: %s", lnk, exc)
        return False
    finally:
        _release(pf)
        _release(link)


def _retarget_shortcuts(shortcuts: list[Path], old_targets: list[Path], new_target: Path) -> list[str]:
    """바로가기 대상이 old_targets 중 하나면 new_target 으로 바꾼다. 바꾼 바로가기 경로 목록을 돌려준다."""
    if not shortcuts or not old_targets:
        return []
    olds = {os.path.normcase(str(p)) for p in old_targets}
    ole32 = ctypes.oledll.ole32
    initialized = False
    try:
        ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED (이 스레드 전용)
        initialized = True
    except OSError:
        pass  # 이미 초기화된 스레드
    try:
        return [str(p) for p in shortcuts if _retarget_one(p, olds, new_target)]
    finally:
        if initialized:
            ole32.CoUninitialize()


def retire_legacy_exe(current_exe: Path, shortcut_dirs: list[tuple[Path, bool]] | None = None) -> dict:
    """예전 실행 파일 이름 바꾸기 + 바로가기 대상 바꾸기. 결과를 dict 로 돌려준다 (로그용)."""
    current_exe = Path(current_exe)
    folder = current_exe.parent
    renamed: list[str] = []
    old_targets: list[Path] = []
    for name in LEGACY_EXE_NAMES:
        old = folder / name
        old_targets.append(old)
        try:
            if not old.exists() or old.resolve() == current_exe.resolve():
                continue
            target = old.with_name(name + ".old")
            if target.exists():
                target = old.with_name(f"{name}.{datetime.now():%Y%m%d%H%M%S}.old")
            old.rename(target)
            renamed.append(str(target))
            logger.info("Retired legacy exe: %s -> %s", old, target)
        except OSError as exc:
            logger.warning("Could not retire legacy exe %s: %s", old, exc)

    shortcuts = _candidate_shortcuts(shortcut_dirs if shortcut_dirs is not None else default_shortcut_dirs())
    updated = _retarget_shortcuts(shortcuts, old_targets, current_exe)
    for path in updated:
        logger.info("Retargeted shortcut to %s: %s", current_exe.name, path)
    return {"renamed": renamed, "shortcuts": updated}


def retire_legacy_exe_in_background() -> None:
    """빌드된 exe 로 실행 중일 때만, 시작을 늦추지 않도록 별도 스레드에서 정리한다."""
    import sys
    import threading

    if not getattr(sys, "frozen", False):
        return
    exe = Path(sys.executable)
    if exe.name in LEGACY_EXE_NAMES:
        return  # 예전 이름 그대로 빌드된 경우에는 아무것도 하지 않는다

    def _run() -> None:
        try:
            retire_legacy_exe(exe)
        except Exception:
            logger.exception("legacy exe cleanup failed")

    threading.Thread(target=_run, name="legacy-exe-cleanup", daemon=True).start()
