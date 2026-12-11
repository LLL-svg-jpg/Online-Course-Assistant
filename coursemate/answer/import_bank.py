"""把外部题库转换为待预览的行。解析和预览均不写题库。"""
from __future__ import annotations

import csv
from codecs import BOM_UTF16_BE, BOM_UTF16_LE
import io
import json
import posixpath
import re
import string
import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from .base import AnswerResult, JUDGEMENT_TEXT, Option, Question, normalize

FIELDS = {
    "题干": ("题干", "题目", "题目内容", "试题内容", "问题", "stem", "question", "title"),
    "题型": ("题型", "类型", "qtype", "type"),
    "选项": ("选项", "选项列表", "options", "choices"),
    "答案": ("答案", "正确答案", "参考答案", "answer", "answers", "correct_answer"),
}
TYPES = {kind: short for short, kinds in (
    ("single", ("单选", "单选题", "单项选择题", "single")), ("multiple", ("多选", "多选题", "多项选择题", "multiple")),
    ("judge", ("判断", "判断题", "judge", "judgement", "truefalse")),
    ("fill", ("填空", "简答", "填空题", "简答题", "fill", "completion")),
) for kind in kinds}


def _table(rows):
    rows = iter(rows)
    headers = [str(s).strip() for s in next(rows, [])]
    if len(set(h for h in headers if h)) != sum(bool(h) for h in headers):
        raise ValueError("表头有重名列，请给每列一个名称。")
    return [{h: v for h, v in zip(headers, row) if h} for row in rows if any(str(v).strip() for v in row)]


def _excel(path):
    result = {}
    with zipfile.ZipFile(path) as book:
        workbook = ET.fromstring(book.read("xl/workbook.xml"))
        rels = {r.get("Id"): r.get("Target") for r in ET.fromstring(book.read("xl/_rels/workbook.xml.rels"))}
        shared = []
        if "xl/sharedStrings.xml" in book.namelist():
            shared = ["".join(t.text or "" for t in si.findall(".//{*}t"))
                      for si in ET.fromstring(book.read("xl/sharedStrings.xml"))]
        for sheet in workbook.findall(".//{*}sheet"):
            rel = next(v for k, v in sheet.attrib.items() if k.endswith("}id"))
            target = posixpath.normpath(posixpath.join("xl", rels[rel])).lstrip("/")
            rows = []
            for row in ET.fromstring(book.read(target)).findall(".//{*}sheetData/{*}row"):
                cells = []
                for cell in row.findall("{*}c"):
                    letters = re.match("[A-Z]+", cell.get("r", ""))
                    column = 0
                    for ch in letters[0] if letters else "":
                        column = column * 26 + ord(ch) - 64
                    cells.extend([""] * max(0, column - len(cells) - 1))
                    value = cell.findtext("{*}v", "")
                    if cell.get("t") == "s":
                        value = shared[int(value)]
                    elif cell.get("t") == "inlineStr":
                        value = "".join(t.text or "" for t in cell.findall(".//{*}t"))
                    cells.append(value)
                if any(cells):
                    rows.append(cells)
            if rows:
                result[sheet.get("name")] = _table(rows)
    return result


def read_file(path):
    path = Path(path)
    if path.suffix.lower() == ".xlsx":
        return _excel(path)
    raw = path.read_bytes()
    if raw.startswith((BOM_UTF16_LE, BOM_UTF16_BE)):
        text = raw.decode("utf-16")
    else:
        try:
            text = raw.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = raw.decode("gb18030")
    if path.suffix.lower() == ".json":
        rows = json.loads(text)
        if isinstance(rows, dict):
            rows = rows.get("questions", rows.get("题目", [rows]))
        if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
            raise ValueError("JSON 需要题目对象数组，或包含 questions 数组。")
    elif path.suffix.lower() == ".txt" and "\t" not in text.partition("\n")[0]:
        rows = []
        for block in re.split(r"\n\s*\n", text.strip()):
            row = {}
            for line in block.splitlines():
                field = re.match(r"^\s*(题干|题目|题型|答案|正确答案|[A-Z])\s*[：:.、]\s*(.*)", line)
                if field:
                    if field[1] in ("题干","题目") and any(key in row for key in ("题干","题目")):
                        rows.append(row)
                        row = {}
                    row[field[1]] = field[2]
                elif row and ("答案" in row or "正确答案" in row):
                    rows.append(row)
                    row = {"题干":line.strip()}
                elif not row:
                    row["题干"] = line.strip()
                else:
                    row["题干"] = (row.get("题干", "") + "\n" + line).strip()
            rows.append(row)
    else:
        header = text.partition("\n")[0]
        delim = max(("\t", ",", ";"), key=header.count)
        rows = _table(csv.reader(io.StringIO(text), delimiter=delim))
    return {path.stem: rows}


def mapping_for(headers):
    fields = {k: next((h for h in headers if h.strip().lower() in names), "") for k, names in FIELDS.items()}
    for h in headers:
        if h in fields.values():
            continue
        match = re.fullmatch(r"(?:选项\s*|option\s*)?([a-z])", h.strip(), re.I)
        if match:
            fields[match[1].upper()] = h
    return fields


def _parts(value):
    if isinstance(value, list):
        return [str(v).strip() for v in value]
    return [s.strip() for s in re.split(r"[|\n]", str(value)) if s.strip()]


def parse_row(row, mapping):
    def read(field):
        return row.get(mapping.get(field), "") if mapping.get(field) else ""
    stem = str(read("题干")).strip() if read("题干") is not None else ""
    if not stem:
        raise ValueError("缺题干")
    options = {k: str(read(k)).strip() for k in string.ascii_uppercase
               if read(k) is not None and str(read(k)).strip()}
    packed = read("选项")
    if not options and packed:
        if isinstance(packed, list) and packed and isinstance(packed[0], dict):
            if not all(isinstance(o, dict) and "key" in o and "text" in o for o in packed):
                raise ValueError("选项对象需要 key 和 text")
            options = {str(o["key"]).upper(): str(o["text"]).strip() for o in packed}
            if len(options) != len(packed):
                raise ValueError("选项字母重复")
        elif isinstance(packed, dict):
            options = {str(k).upper(): str(v).strip() for k,v in packed.items()}
        else:
            for i, v in enumerate(_parts(packed)):
                m = re.match(r"^([A-Z])[.、：:]\s*(.+)", v)
                k = m[1] if m else chr(65+i)
                if k in options:
                    raise ValueError("选项字母重复")
                options[k] = m[2] if m else v
    raw = read("答案")
    if raw is None or raw == "" or raw == []:
        raise ValueError("缺答案")
    kind = str(read("题型") or "").strip().lower()
    qtype = TYPES.get(kind)
    if kind and not qtype:
        raise ValueError("题型未识别")
    if qtype == "judge" and not options:
        options = {"A":"正确", "B":"错误"}
    if not options and qtype != "fill":
        raise ValueError("缺选项；文字作答请指定填空或简答")
    if any(not re.fullmatch("[A-Z]", k) or not v for k,v in options.items()):
        raise ValueError("选项格式不完整")
    opts = [Option(k,v) for k,v in options.items()]
    result = AnswerResult(reasoning="用户导入", source="imported")
    if qtype == "fill":
        result.text = json.dumps(raw, ensure_ascii=False) if isinstance(raw,list) else str(raw).strip()
        if not result.text or options:
            raise ValueError("请核对文字答案和题型")
    else:
        if len(opts)<2 or len({normalize(o.text, case_sensitive=True) for o in opts}) != len(opts):
            raise ValueError("选项不足或重复")
        keys = []
        aliases = JUDGEMENT_TEXT
        for piece in _parts(raw):
            exact = [k for k,v in options.items()
                     if normalize(piece, case_sensitive=True)==normalize(v, case_sensitive=True)]
            if not exact and qtype=="judge" and normalize(piece) in aliases:
                exact = [k for k,v in options.items() if aliases.get(normalize(v))==aliases[normalize(piece)]]
            if not exact:
                letters = re.sub(r"[\s,，、;；#]+", "", piece.upper())
                if not letters or any(k not in options for k in letters):
                    raise ValueError("答案与选项无法对应")
                exact = list(letters)
            keys.extend(exact)
        keys = list(dict.fromkeys(keys))
        if not qtype and len(options)==2 and {aliases.get(normalize(v)) for v in options.values()}=={"对","错"}:
            qtype = "judge"
        qtype = qtype or ("multiple" if len(keys)>1 else "single")
        if not keys or (qtype=="multiple" and len(keys)<2) or (qtype!="multiple" and len(keys)!=1):
            raise ValueError("答案数量与题型不符")
        result.option_keys = keys
        result.option_texts = [options[k] for k in keys]
    return Question(stem,opts,qtype=qtype), result


def preview(rows, mapping, cache):
    entries, states, seen = [], [], {}
    for index, row in enumerate(rows):
        try:
            question, answer = parse_row(row, mapping)
        except ValueError as exc:
            entries.append(None)
            states.append(str(exc))
            continue
        entries.append((question, answer))
        key = question.cache_key
        value = (tuple(sorted(question.option_identity(t) for t in answer.option_texts)), answer.text)
        if cache.find_key(question):
            states.append("题库已有，跳过")
        elif key in seen:
            first, original = seen[key]
            if original != value or states[first] == "同题答案冲突":
                states[first] = "同题答案冲突"
                states.append("同题答案冲突")
            else:
                states.append("文件内重复，跳过")
        else:
            seen[key] = (index, value)
            states.append("可导入")
    return entries, states
