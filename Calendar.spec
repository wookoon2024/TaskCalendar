# -*- mode: python ; coding: utf-8 -*-
try:
    from restore import restore_app_icon, restore_rhwp_wasm, restore_chrome_extension_zip, restore_sticker_v2
    restore_app_icon()
    restore_rhwp_wasm()
    restore_chrome_extension_zip()
    restore_sticker_v2()
except Exception:
    pass

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[],
    datas=[('taskcalendar/assets', 'taskcalendar/assets'), ('taskcalendar/korean_report_hwpx', 'taskcalendar/korean_report_hwpx'), ('data/holidays_kr.json', 'data'), ('chrome_extension', 'chrome_extension')],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['tkinter', '_tkinter', 'tcl', 'numpy', 'scipy', 'matplotlib', 'PySide6.QtQuick', 'PySide6.QtQml', 'PySide6.QtVirtualKeyboard', 'PySide6.QtPdf', 'PySide6.QtOpenGL', 'lxml', 'bs4', 'soupsieve',
              # 법령 검색·AI 기능 제거로 인터넷 통신이 없으므로 OpenSSL 과 통신 라이브러리를 넣지 않는다
              'ssl', '_ssl', '_hashlib', 'requests', 'urllib3', 'certifi', 'truststore', 'h2', 'hpack', 'hyperframe',
              'brotli', 'idna', 'charset_normalizer', 'chardet', 'cryptography', 'cffi', '_cffi_backend', 'pycparser',
              # Pillow 는 취약점(CVE-2026-137940, 수정판 없음) 때문에 넣지 않는다. 그림은 Qt 로 그린다.
              'PIL',
              # 쓰지 않는 라이브러리는 넣지 않는다 (취약점 점검 대상을 줄임)
              #  - zstd(CVE-2026-124851)·bz2·lzma 압축: 우리 파일(xlsx·hwpx·zip)은 deflate 만 씀
              #  - pypdf 의 선택 기능(pycryptodome 암호 PDF, fontTools 글꼴 해석, python-bidi 아랍어 표시)
              #  - asyncio·multiprocessing: 쓰지 않음
              '_zstd', 'compression.zstd', 'bz2', '_bz2', 'lzma', '_lzma',
              'Crypto', 'fontTools', 'bidi', 'asyncio', 'multiprocessing'],
    noarchive=False,
    optimize=1,
)

# Filter out heavy unneeded Qt binaries (e.g. software OpenGL renderer ~20MB, virtual keyboard, etc.)
_unneeded_binaries = {
    'opengl32sw.dll',
    'qtvirtualkeyboardplugin.dll',
    'qpdf.dll',
    'qtga.dll',
    'qtiff.dll',
    'qwbmp.dll',
}
a.binaries = [x for x in a.binaries if not any(ub in x[0].lower() for ub in _unneeded_binaries)]
# Qt 의 OpenSSL 백엔드 플러그인과, 그것 때문에 PATH(예: Git for Windows)에서 딸려 들어오던
# 외부 OpenSSL DLL(libssl-3-x64.dll / libcrypto-3-x64.dll)은 뺀다. Qt 는 윈도우 기본 보안(Schannel)으로 동작한다.
# 파이썬 자체의 libssl-3.dll / libcrypto-3.dll 도 뺀다 (법령 검색·AI 기능 제거로 https 통신이 없음).
a.binaries = [
    x for x in a.binaries
    if not (
        x[0].replace(chr(92), '/').lower().endswith(('libssl-3-x64.dll', 'libcrypto-3-x64.dll', 'libssl-3.dll', 'libcrypto-3.dll', 'qopensslbackend.dll'))
        or 'mingw64' in str(x[1]).lower()
    )
]
# SQLite: build_deps/sqlite/sqlite3.dll 이 있으면 파이썬 기본(3.50.4, CVE 다수) 대신 그것을 넣는다.
# (sqlite.org 공식 DLL. 없으면 파이썬 것을 그대로 쓴다 — 업무망 빌드 등)
import os as _os
_sqlite_new = _os.path.join(_os.path.abspath('.'), 'build_deps', 'sqlite', 'sqlite3.dll')
if _os.path.isfile(_sqlite_new):
    a.binaries = [(x[0], _sqlite_new, x[2]) if x[0].lower() == 'sqlite3.dll' else x for x in a.binaries]
    print('[build] SQLite DLL 교체:', _sqlite_new)
# QtQuick/QML 은 사용하지 않는다. PySide6 버전에 따라 qml 폴더(수천 개 파일)가 딸려 들어와
# onefile 실행 시 압축 해제 실패(Failed to extract entry ... qml)의 원인이 되므로 명시적으로 뺀다.
a.datas = [x for x in a.datas if not x[0].replace(chr(92), '/').lower().startswith('pyside6/qml/')]
a.binaries = [x for x in a.binaries if not x[0].replace(chr(92), '/').lower().startswith('pyside6/qml/')]
# 크롬 개발자도구(devtools)·디버그용 WebEngine 리소스 (~97MB) 제외 — 문서 편집기는 이 파일 없이 정상 동작한다.
# onefile 은 실행할 때마다 전부 풀기 때문에, 빼면 시작이 빨라지고 압축 해제 실패 가능성도 준다.
a.datas = [x for x in a.datas if not (
    x[0].replace(chr(92), '/').lower().startswith('pyside6/resources/')
    and ('devtools' in x[0].lower() or '.debug.' in x[0].lower())
)]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [('O', None, 'OPTION')],
    # 브라우저 연동(taskcalendar:// 프로토콜)이 한글 파일명에서 동작하지 않아 영문 이름으로 빌드한다.
    name='calendar',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=r'%LOCALAPPDATA%\TaskCalendar\runtime',  # %TEMP% 대신 (부팅 직후 보안 프로그램의 TEMP 차단 회피)
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['taskcalendar\\assets\\app_icon.ico'],
)
