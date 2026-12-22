# 바로업무 (TaskCalendar) v2.3.27

공무원 업무용 **일정 · 메모 · 문서 · 업무**를 한 창에서 관리하는 Windows 프로그램입니다.
설치 없이 실행 파일 하나로 동작하고, 데이터는 내 PC에만 저장됩니다.

## ⬇️ 다운로드

| 받을 파일 | 설명 |
| --- | --- |
| **[calendar.zip](https://github.com/wookoon2024/TaskCalendar/releases/latest/download/calendar.zip)** (약 170MB) | 실행 파일. 압축을 풀고 `calendar.exe`를 실행합니다. 처음 실행은 수십 초 걸릴 수 있습니다. |
| **[calendar_lite.zip](https://github.com/wookoon2024/TaskCalendar/releases/latest/download/calendar_lite.zip)** (약 50MB) | Lite 판. 업무(인수인계) 탭과 내장 한글 편집기·웹 엔진을 뺀 가벼운 판(캘린더·메모·문서). 압축을 풀고 `calendar_lite.exe`를 실행합니다. 둘 중 하나만 받으면 됩니다. |
| **[chrome_extension.zip](https://github.com/wookoon2024/TaskCalendar/releases/latest/download/chrome_extension.zip)** | 크롬 확장프로그램. 압축을 풀고 `chrome://extensions` → 개발자 모드 → **압축해제된 확장 프로그램 로드**에서 푼 폴더를 고릅니다. |

지난 버전과 변경 내용은 [Releases](https://github.com/wookoon2024/TaskCalendar/releases)에 있습니다.

## ▶️ 시연영상 (48초)

[![바로업무 시연영상](https://cdn.jsdelivr.net/gh/wookoon2024/TaskCalendar@main/docs/media/demo_preview.gif)](https://cdn.jsdelivr.net/gh/wookoon2024/TaskCalendar@main/docs/media/demo.mp4)

고화질 영상(MP4): [demo.mp4](https://cdn.jsdelivr.net/gh/wookoon2024/TaskCalendar@main/docs/media/demo.mp4) · 소개 자료: [상세페이지](https://cdn.jsdelivr.net/gh/wookoon2024/TaskCalendar@main/docs/media/detail.png) · [v2.3 요약](https://cdn.jsdelivr.net/gh/wookoon2024/TaskCalendar@main/docs/media/detail_summary.png)

---

## 주요 기능

### 📅 캘린더
* 월간 일정, 음력·24절기·공휴일(대체공휴일 포함) 자동 표시
* 반복 일정(매일·매주·매월·매년, 음력 매년), 사전 알림, 스티커로 꾸미기
* 그날 접수한 문서를 `문서 N건`으로 표시 — 누르면 문서 탭에서 해당 문서가 바로 선택됨

![캘린더](https://cdn.jsdelivr.net/gh/wookoon2024/TaskCalendar@main/docs/media/calendar.png)

### 📄 문서
* 접수 문서를 분류·상태·기간별로 관리하고, 회신기한과 D-day 표시
* 회신기한은 캘린더에 회신 일정으로 자동 등록
* 웹 화면(온나라 등)의 문서는 크롬 확장프로그램으로 바로 등록 ([브라우저 연동](#-브라우저-연동-크롬-확장프로그램) 참고)

![문서](https://cdn.jsdelivr.net/gh/wookoon2024/TaskCalendar@main/docs/media/documents.png)

### 📝 메모
* 포스트잇처럼 바탕화면에 띄워 두는 메모, 그룹으로 묶기, 항상 위 고정·투명도
* 이미지 붙여넣기, 파일 첨부, 체크리스트

![메모](https://cdn.jsdelivr.net/gh/wookoon2024/TaskCalendar@main/docs/media/memo.png)

### 🗂️ 업무 (인수인계)
* 업무별 매뉴얼을 한글(HWPX) 문서로 작성 — 내장 한글 편집기 사용
* 업무 분류가 실제 폴더(`work/<탭>/<분류>/<업무명>.hwpx`)라서 탐색기에서도 그대로 열람
* 업무마다 관련 일정·문서·북마크·첨부파일을 한곳에 모으고, 폴더째 내보내기·불러오기로 인수인계

![업무](https://cdn.jsdelivr.net/gh/wookoon2024/TaskCalendar@main/docs/media/work.png)

### 🌐 브라우저 연동 (크롬 확장프로그램)
* **바로업무로 보내기:** 웹 페이지(온나라 전자결재, 게시판, 웹메일 등)에서 우클릭 → **일정·업무·메모로 등록…** 또는 `Ctrl + Shift + K`
  * 제목·기안자(작성자)·부서·날짜를 페이지에서 자동으로 뽑아 등록 창에 채워 줌 (전자결재·게시판 표 형식 자동 인식)
  * 문서로 등록할 때 회신기한을 `당일·7일 뒤·1달 뒤` 등 버튼 하나로 지정 — 캘린더에 회신 일정으로 자동 등록
  * 크롬에서 보내면 바로업무 창이 앞으로 나와 등록 창이 열림 (`taskcalendar://` 연동)
* **페이지 메모:** 우클릭 → **이 페이지에 메모 남기기**로 그 웹 페이지 위에 포스트잇을 붙여 두면, 다음에 같은 페이지를 열 때 다시 나타남
* **메모 관리:** 확장프로그램 아이콘을 누르면 페이지별 메모를 한눈에 보고, 내보내기·가져오기(JSON)나 바로업무 업무 폴더로 백업해 인수인계 가능
* 설치: 맨 위 [chrome_extension.zip](https://github.com/wookoon2024/TaskCalendar/releases/latest/download/chrome_extension.zip)을 풀어 크롬에 불러오거나, 바로업무 [설정] → [문서]의 「크롬 확장프로그램」 안내를 따라 하면 됩니다.

### 그 밖에
날짜 계산기(D-day·영업일·만 나이), 민원 처리기한 계산기, 전역 단축키(`Ctrl+Shift+C` 캘린더, `Ctrl+Shift+M` 빠른 메모), 스킨·글꼴 크기 설정, 자동 백업·엑셀 내보내기

---

## 🔒 보안·데이터
* 데이터는 실행 폴더의 `data`에 저장되며, DB는 Windows DPAPI로 암호화합니다.
* **인터넷 통신 기능이 없습니다.** 법령 검색·AI 기능은 v2.3.27에서 제거했고, 실행 파일에 OpenSSL·통신 라이브러리가 들어가지 않습니다.
* 한글 편집기는 PC 안(127.0.0.1)에서만 동작하며, 외부로 나가는 요청은 차단됩니다.
* 사용한 오픈소스 목록: [오픈소스 구성목록(SBOM)](docs/오픈소스_구성목록_SBOM.md)

## 🏆 사용 실적
* 온나라 지식 누적 조회 8,230회, 소속 기관 우수지식 선정
* 실사용자 의견(음력 반복 일정 오류, 라이브러리 취약점 등)을 받아 수정·재배포

> 2026 공공 AI 대전환 챌린지 세션2 지정과제 ① 「업무바통(인수인계)」 제출작 ·
> 공공 GitLab: [gitlab.aigov.go.kr/westock/TaskCalendar](https://gitlab.aigov.go.kr/westock/TaskCalendar)

---

## 🛠️ 소스로 실행·빌드

```powershell
pip install -r requirements.txt
python main.py          # 소스로 실행
python build_exe.py     # dist\calendar.exe 와 dist\chrome_extension.zip 생성
python build_exe.py --lite   # Lite 판: dist\calendar_lite.exe (업무 기능·한글 편집기·WebEngine 제외)
```

* Python 3.14, PySide6 기반입니다.
* 업무망(인터넷 차단 PC)에서 빌드하는 방법은 [README_INTRANET.txt](README_INTRANET.txt)를 참고하세요.
* 자세한 사용법: [업무 활용 가이드](docs/TaskCalendar_업무활용가이드.md)
