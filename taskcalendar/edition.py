"""바로업무 판(에디션) 구분: 전체판 / Lite.

Lite 는 `python build_exe.py --lite` 로 빌드하며, 업무(인수인계) 기능 소스와 내장 한글 편집기(rhwp),
Qt WebEngine(Chromium)을 실행 파일에 넣지 않는다. 그래서 실행 중에 업무 화면 모듈이 없으면 Lite 로 본다.
소스로 Lite 화면을 시험할 때는 환경변수 TASKCALENDAR_LITE=1 을 준다.
"""
from __future__ import annotations

import importlib.util
import os


def _detect_lite() -> bool:
    if os.environ.get("TASKCALENDAR_LITE", "").strip() == "1":
        return True
    try:
        return importlib.util.find_spec("taskcalendar.qt_work_manager") is None
    except (ImportError, ValueError):
        return True


IS_LITE: bool = _detect_lite()
EDITION_SUFFIX: str = " Lite" if IS_LITE else ""
