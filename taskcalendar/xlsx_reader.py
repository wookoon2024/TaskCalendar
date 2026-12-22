"""Expat(XML 해석 라이브러리) 없이 .xlsx 의 셀 값만 읽는 작은 읽기 도구.

Lite 판은 보안 점검에서 걸리는 Expat(pyexpat)을 exe 에 넣지 않는다. 그래서 openpyxl 의 읽기 기능을 쓸 수 없을 때
이 모듈로 엑셀 가져오기를 한다. 엑셀·openpyxl 이 저장한 일반적인 통합문서의 '값'만 읽으며, 수식은 저장된 결과값을 쓴다.

- 압축(zip) 안의 XML 은 정규식으로 필요한 부분(시트 목록, 공유 문자열, 셀)만 뽑는다. DTD·외부 엔티티는 해석하지 않는다.
- 압축 해제 크기를 제한해 압축 폭탄을 막는다.
"""
from __future__ import annotations

import posixpath
import re
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

MAX_PART_BYTES = 64 * 1024 * 1024  # XML 한 조각의 압축 해제 최대 크기
MAX_TOTAL_BYTES = 256 * 1024 * 1024

_ENTITY_RE = re.compile(r"&(#x[0-9A-Fa-f]+|#[0-9]+|amp|lt|gt|quot|apos);")
_NAMED = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'"}
_ATTR_RE = re.compile(r'([A-Za-z_:][\w:.-]*)\s*=\s*("([^"]*)"|\'([^\']*)\')')
_SHEET_RE = re.compile(r"<(?:\w+:)?sheet\b([^>]*)/?>")
_REL_RE = re.compile(r"<(?:\w+:)?Relationship\b([^>]*)/?>")
_SI_RE = re.compile(r"<(?:\w+:)?si\b[^>]*>(.*?)</(?:\w+:)?si>|<(?:\w+:)?si\b[^>]*/>", re.S)
_RPH_RE = re.compile(r"<(?:\w+:)?rPh\b.*?</(?:\w+:)?rPh>", re.S)
_T_RE = re.compile(r"<(?:\w+:)?t\b[^>]*>(.*?)</(?:\w+:)?t>|<(?:\w+:)?t\b[^>]*/>", re.S)
_ROW_RE = re.compile(r"<(?:\w+:)?row\b([^>]*)>(.*?)</(?:\w+:)?row>|<(?:\w+:)?row\b([^>]*)/>", re.S)
_CELL_RE = re.compile(r"<(?:\w+:)?c\b([^>]*?)(?:/>|>(.*?)</(?:\w+:)?c>)", re.S)
_V_RE = re.compile(r"<(?:\w+:)?v\b[^>]*>(.*?)</(?:\w+:)?v>", re.S)
_IS_RE = re.compile(r"<(?:\w+:)?is\b[^>]*>(.*?)</(?:\w+:)?is>", re.S)
_NUMFMT_RE = re.compile(r"<(?:\w+:)?numFmt\b([^>]*)/?>")
_CELLXFS_RE = re.compile(r"<(?:\w+:)?cellXfs\b[^>]*>(.*?)</(?:\w+:)?cellXfs>", re.S)
_XF_RE = re.compile(r"<(?:\w+:)?xf\b([^>]*)")
_COL_RE = re.compile(r"([A-Z]+)")
_DATE1904_RE = re.compile(r"<(?:\w+:)?workbookPr\b[^>]*date1904\s*=\s*[\"'](1|true)[\"']")

# 엑셀 기본 날짜·시간 서식 번호
_BUILTIN_DATE_FMTS = set(range(14, 23)) | {45, 46, 47}


def _unescape(text: str) -> str:
    def rep(m: re.Match) -> str:
        key = m.group(1)
        if key.startswith("#x"):
            return chr(int(key[2:], 16))
        if key.startswith("#"):
            return chr(int(key[1:]))
        return _NAMED[key]

    return _ENTITY_RE.sub(rep, text)


def _attrs(raw: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for m in _ATTR_RE.finditer(raw or ""):
        name = m.group(1).split(":")[-1] if not m.group(1).startswith("r:") else m.group(1)
        out[name] = _unescape(m.group(3) if m.group(3) is not None else m.group(4))
    return out


def _texts(fragment: str) -> str:
    fragment = _RPH_RE.sub("", fragment)  # 일본어 읽기(후리가나) 제외
    return "".join(_unescape(m.group(1) or "") for m in _T_RE.finditer(fragment))


def _col_index(ref: str) -> int:
    m = _COL_RE.match(ref or "")
    if not m:
        return -1
    n = 0
    for ch in m.group(1):
        n = n * 26 + (ord(ch) - 64)
    return n - 1


def _is_date_format(code: str) -> bool:
    code = re.sub(r'"[^"]*"|\[[^\]]*\]|\\.', "", code or "").lower()
    return bool(re.search(r"[ymdhs]", code)) and "general" not in code


class _Sheet:
    def __init__(self, book: "XlsxBook", path: str) -> None:
        self._book = book
        self._path = path

    def iter_rows(self, values_only: bool = True):
        xml = self._book._read(self._path)
        expected = 1
        for m in _ROW_RE.finditer(xml):
            attrs = _attrs(m.group(1) if m.group(1) is not None else m.group(3))
            try:
                row_no = int(attrs.get("r", expected))
            except ValueError:
                row_no = expected
            while expected < row_no:  # 빈 줄도 openpyxl 처럼 빈 튜플 자리로 돌려준다
                yield ()
                expected += 1
            expected = row_no + 1
            cells: dict[int, object] = {}
            next_col = 0
            for cm in _CELL_RE.finditer(m.group(2) or ""):
                ca = _attrs(cm.group(1))
                col = _col_index(ca.get("r", ""))
                if col < 0:
                    col = next_col
                next_col = col + 1
                cells[col] = self._book._cell_value(ca, cm.group(2) or "")
            width = max(cells) + 1 if cells else 0
            yield tuple(cells.get(i) for i in range(width))


class XlsxBook:
    """openpyxl 의 load_workbook(read_only=True, data_only=True) 대신 쓰는 최소 기능 통합문서."""

    def __init__(self, file_path: str | Path) -> None:
        self._zf = zipfile.ZipFile(file_path, "r")
        self._total = 0
        try:
            wb_xml = self._read("xl/workbook.xml")
            rels = {}
            if "xl/_rels/workbook.xml.rels" in self._zf.namelist():
                for m in _REL_RE.finditer(self._read("xl/_rels/workbook.xml.rels")):
                    a = _attrs(m.group(1))
                    target = a.get("Target", "")
                    if target.startswith("/"):
                        target = target.lstrip("/")
                    else:
                        target = posixpath.normpath(posixpath.join("xl", target))
                    rels[a.get("Id", "")] = target
            self._sheets: dict[str, str] = {}
            for m in _SHEET_RE.finditer(wb_xml):
                raw = m.group(1)
                a = _attrs(raw)
                rid = ""
                rm = re.search(r'\br:id\s*=\s*["\']([^"\']*)["\']', raw) or re.search(r'\bid\s*=\s*["\']([^"\']*)["\']', raw)
                if rm:
                    rid = rm.group(1)
                path = rels.get(rid) or f"xl/worksheets/sheet{len(self._sheets) + 1}.xml"
                self._sheets[a.get("name", f"Sheet{len(self._sheets) + 1}")] = path
            self._epoch = datetime(1904, 1, 1) if _DATE1904_RE.search(wb_xml) else datetime(1899, 12, 30)
            self._shared = self._load_shared()
            self._date_styles = self._load_date_styles()
        except Exception:
            self._zf.close()
            raise

    # --- 내부 ---
    def _read(self, name: str) -> str:
        info = self._zf.getinfo(name)
        if info.file_size > MAX_PART_BYTES:
            raise ValueError(f"엑셀 파일 안의 {name} 가 너무 큽니다.")
        self._total += info.file_size
        if self._total > MAX_TOTAL_BYTES:
            raise ValueError("엑셀 파일의 압축 해제 크기가 너무 큽니다.")
        with self._zf.open(info) as fp:
            data = fp.read(MAX_PART_BYTES + 1)
        if len(data) > MAX_PART_BYTES:
            raise ValueError(f"엑셀 파일 안의 {name} 가 너무 큽니다.")
        return data.decode("utf-8", errors="replace")

    def _load_shared(self) -> list[str]:
        if "xl/sharedStrings.xml" not in self._zf.namelist():
            return []
        xml = self._read("xl/sharedStrings.xml")
        return [_texts(m.group(1) or "") for m in _SI_RE.finditer(xml)]

    def _load_date_styles(self) -> set[int]:
        if "xl/styles.xml" not in self._zf.namelist():
            return set()
        xml = self._read("xl/styles.xml")
        custom_dates = set()
        for m in _NUMFMT_RE.finditer(xml):
            a = _attrs(m.group(1))
            try:
                if _is_date_format(a.get("formatCode", "")):
                    custom_dates.add(int(a.get("numFmtId", "-1")))
            except ValueError:
                pass
        result: set[int] = set()
        cm = _CELLXFS_RE.search(xml)
        if cm:
            for idx, xm in enumerate(_XF_RE.finditer(cm.group(1))):
                try:
                    fid = int(_attrs(xm.group(1)).get("numFmtId", "0"))
                except ValueError:
                    continue
                if fid in _BUILTIN_DATE_FMTS or fid in custom_dates:
                    result.add(idx)
        return result

    def _cell_value(self, attrs: dict[str, str], inner: str) -> object:
        kind = attrs.get("t", "n")
        if kind == "inlineStr":
            im = _IS_RE.search(inner)
            return _texts(im.group(1)) if im else ""
        vm = _V_RE.search(inner)
        if vm is None:
            return None
        raw = _unescape(vm.group(1))
        if raw == "" and kind != "str":
            return None  # 계산 결과가 저장되지 않은 수식 등
        if kind == "s":
            try:
                return self._shared[int(raw)]
            except (ValueError, IndexError):
                return ""
        if kind in ("str", "e"):
            return raw
        if kind == "b":
            return raw.strip() in ("1", "true")
        try:
            num = float(raw)
        except ValueError:
            return raw
        try:
            style = int(attrs.get("s", "0"))
        except ValueError:
            style = 0
        if style in self._date_styles:
            try:
                # 엑셀 날짜는 실수라 오차가 있으므로 밀리초 단위로 반올림 (09:30 → 09:30:00.000001 방지)
                return self._epoch + timedelta(milliseconds=round(num * 86_400_000))
            except OverflowError:
                return num
        return int(num) if num.is_integer() and "." not in raw and "E" not in raw.upper() else num

    # --- openpyxl 과 같은 모양의 공개 기능 ---
    @property
    def sheetnames(self) -> list[str]:
        return list(self._sheets)

    @property
    def active(self) -> _Sheet:
        return _Sheet(self, next(iter(self._sheets.values())))

    def __getitem__(self, name: str) -> _Sheet:
        return _Sheet(self, self._sheets[name])

    def close(self) -> None:
        self._zf.close()


def load_workbook_values(file_path: str | Path):
    """openpyxl 로 읽을 수 있으면 openpyxl 을, Expat 이 없으면(Lite 판) 이 모듈의 읽기 도구를 쓴다."""
    try:
        import pyexpat  # noqa: F401
        from openpyxl import load_workbook
    except ImportError:
        return XlsxBook(file_path)
    return load_workbook(filename=file_path, read_only=True, data_only=True)
