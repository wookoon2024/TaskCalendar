```
바로업무 오픈소스 구성 목록 (SBOM)

- 작성일: 2026-11-27
- 기준: 빌드 환경 Python 3.14.10, PyInstaller 6.22.3
- 취약점 대조: OSV(PyPI·GitHub 보안권고) 기준 알려진 취약점 0건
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
  fonttools                        4.66.1                       MIT
  olefile                          0.47                         BSD
  openpyxl                         3.1.5                        MIT
  pillow                           13.0.0                       MIT-CMU
  pycryptodome                     3.23.0                       BSD, Public Domain
  pypdf                            7.2.0                        BSD-3-Clause
  python-bidi                      0.6.7                        
  pywin32                          311                          PSF
  shiboken6                        6.12.0                       LGPL-3.0-only OR GPL-2.0-only OR GPL-3.0
  typing_extensions                4.16.0                       PSF-2.0
  Qt (PySide6)                     6.12.0                       LGPL-3.0
  Qt WebEngine (Chromium)          140.0.7339.225 / 보안패치 152.0.7977.83 LGPL-3.0 / BSD
  korean_lunar_calendar (내장)       0.4.0                        MIT
  rhwp-studio (내장 한글 편집기)          내장본                          MIT

[참고]
- 외부 네트워크 통신: 없음 (크롬 확장 연동은 같은 PC 안의 taskcalendar:// 호출만 사용)
- Qt 의 OpenSSL 플러그인·OpenSSL DLL 은 빌드에서 제외
```
