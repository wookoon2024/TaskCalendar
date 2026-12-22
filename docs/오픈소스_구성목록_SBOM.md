```
바로업무 오픈소스 구성 목록 (SBOM)

- 작성일: 2026-12-22
- 기준: 빌드 환경 Python 3.14.11, PyInstaller 6.22.3 (SQLite 는 sqlite.org 공식 3.55.0 DLL 로 교체)
- 취약점 대조 (2026-12-22, OSV·각 프로젝트 보안공지): 파이썬 라이브러리·런타임(CPython·Expat·SQLite) 알려진 취약점 0건
  · 한글 편집기 엔진(rhwp WASM)에 든 Rust 라이브러리 zip 8.6.0·serde_json 1.0.151 에 보안권고 있음 (아래 [참고] 참조)
- Pillow 제외: 2026-12-22 공개된 Pillow 취약점(CVE-2026-137940 / GHSA-rr9w-vmjp-9cg9, 수정판 없음) 때문에 Pillow(및 딸려 들어오던 olefile)를 빼고 그림은 Qt 로 그림
- 쓰지 않는 라이브러리 제외: zstd(CVE-2026-124851)·bz2·lzma 압축, pycryptodome·fonttools·python-bidi(pypdf 선택 기능), asyncio·multiprocessing
- 인터넷 통신 기능(법령 검색·AI) 제거: 실행파일에 OpenSSL 및 통신 라이브러리(requests, urllib3, certifi, cryptography 등) 미포함

  구성요소                           버전                         라이선스
  --------------------------------------------------------------------------------
  PySide6                          6.12.0                       LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0
  PySide6_Addons                   6.12.0                       LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0
  PySide6_Essentials               6.12.0                       LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0
  PySide6_Pdf                      6.12.0.140                   LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0
  PySide6_WebEngine                6.12.0.140                   LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0
  defusedxml                       0.7.1                        PSFL
  et_xmlfile                       2.0.0                        MIT
  openpyxl                         3.1.5                        MIT
  pypdf                            7.2.0                        BSD-3-Clause
  pywin32                          311                          PSF
  shiboken6                        6.12.0                       LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0
  typing_extensions                4.16.0                       PSF-2.0
  Qt (PySide6)                     6.12.0                       LGPL-3.0
  Qt WebEngine (Chromium)          140.0.7339.225 / 보안패치 152.0.7977.83 LGPL-3.0 / BSD
  CPython 런타임                     3.14.11                      PSF-2.0
  Expat (pyexpat)                  2.11.0                       MIT
  SQLite (sqlite3.dll)             3.55.0                       Public Domain
  zlib-ng                          2.x (CPython 내장)            Zlib
  libffi                           CPython 내장                  MIT
  mpdecimal                        4.0.0                        BSD-2-Clause
  korean_lunar_calendar (내장)       0.4.0                        MIT
  rhwp-studio (내장 한글 편집기)          내장본                          MIT

[참고]
- 외부 네트워크 통신: 없음 (크롬 확장 연동은 같은 PC 안의 taskcalendar:// 호출만 사용)
- Qt 의 OpenSSL 플러그인·OpenSSL DLL 은 빌드에서 제외
- rhwp 엔진 내장 Rust 라이브러리: zip 8.6.0 의 권고(RUSTSEC-2026-0367~0369·0429·0545~0548)는 대부분 디스크에 압축을 풀 때(extract·심볼릭 링크·권한) 생기는 문제로,
  브라우저(WASM) 안에서 메모리로만 HWPX 를 여는 편집기에는 해당 경로가 없음. 상위 rhwp 최신판(v0.9.3)도 zip 8.6.0 을 사용 중이라 교체판이 없음.
  serde_json 권고(RUSTSEC-2026-0649·0650·0659)는 편집기 내부 JSON 처리용이며 rhwp 를 다시 빌드하면 해소됨.
- 업무망(폐쇄망) 빌드는 파이썬 3.14.0 을 쓰므로 위 런타임 버전과 다름 (내부용)
```
