import json
import re
from pathlib import Path

import pytest

FIXTURES_DIR = Path(__file__).parent / "fixtures" / "kimi"
EXPECTED_SESSION_ID = "00000000-0000-4000-8000-000000000001"
JSONL_FILES = sorted(FIXTURES_DIR.rglob("*.jsonl"))
SESSION_JSON_FILES = sorted(FIXTURES_DIR.rglob("session-*.json"))
SESSION_ID_FILES = sorted({*JSONL_FILES, *SESSION_JSON_FILES})
TEXT_FILES = sorted(path for path in FIXTURES_DIR.rglob("*") if path.is_file())
SESSION_ID_FIELDS = {"session_id", "sessionId"}
SESSION_COMMAND_PATTERN = re.compile(
    r"(?:\bkimi\s+-r\b|(?<![\w-])--session\b|(?<![\w-])-S\b)\s*(?:=\s*)?([^\s\"']+)"
)
FORBIDDEN_PATTERNS = {
    "API key (sk-)": re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    "Bearer token": re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    "JWT": re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    "email": re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    "home directory": re.compile(r"/home/[^/<\s\"]+|/Users/[^/<\s\"]+|/root/"),
    "cookie": re.compile(r'cookie"?\s*[:=]\s*"?[^<\s"]', re.IGNORECASE),
    "API key setting": re.compile(r'api[_-]?key"?\s*[:=]\s*"?[^<\s"]', re.IGNORECASE),
}


def file_id(path):
    return path.relative_to(FIXTURES_DIR).as_posix()


def load_json(path, text, line_number=None):
    error = None
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        location = file_id(path)
        location += f":{exc.lineno if line_number is None else line_number}"
        error = f"{location}: JSON 解析失败（列 {exc.colno}）"
    if error is not None:
        pytest.fail(error, pytrace=False)
    return data


def iter_session_documents(path):
    if path.suffix == ".json":
        yield file_id(path), load_json(path, path.read_text(encoding="utf-8"))
        return

    for line_number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
        if not line.strip():
            continue
        yield f"{file_id(path)}:{line_number}", load_json(path, line, line_number)


def iter_session_references(value, location="$"):
    if isinstance(value, dict):
        for key, item in value.items():
            item_location = f"{location}.{key}"
            if key in SESSION_ID_FIELDS:
                yield item_location, item
            yield from iter_session_references(item, item_location)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            yield from iter_session_references(item, f"{location}[{index}]")
    elif isinstance(value, str):
        for match in SESSION_COMMAND_PATTERN.finditer(value):
            yield location, match.group(1)


@pytest.mark.plan("A-11-AC3")
def test_fixture_layout():
    assert FIXTURES_DIR.is_dir(), f"样本目录不存在：{FIXTURES_DIR}"
    assert (FIXTURES_DIR / "README.md").is_file(), "样本目录缺少 README.md"
    stream_files = [
        path for path in FIXTURES_DIR.glob("*/stream-json-*.jsonl") if path.is_file()
    ]
    assert stream_files, "样本目录缺少 */stream-json-*.jsonl"


@pytest.mark.plan("A-11-AC3")
@pytest.mark.parametrize("path", JSONL_FILES, ids=file_id)
def test_jsonl_lines_are_valid_json(path):
    for line_number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
        if not line.strip():
            continue
        load_json(path, line, line_number)


@pytest.mark.plan("A-11-AC3")
@pytest.mark.parametrize("path", TEXT_FILES, ids=file_id)
def test_text_files_do_not_contain_forbidden_patterns(path):
    violations = []
    for line_number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
        for category, pattern in FORBIDDEN_PATTERNS.items():
            if pattern.search(line):
                violations.append(f"{file_id(path)}:{line_number}: 禁止内容类别 {category}")

    if violations:
        pytest.fail("\n".join(violations), pytrace=False)


@pytest.mark.plan("A-11-AC3")
@pytest.mark.parametrize("path", SESSION_ID_FILES, ids=file_id)
def test_session_id_fields_use_the_fixed_placeholder(path):
    for document_location, data in iter_session_documents(path):
        for location, value in iter_session_references(data):
            if value != EXPECTED_SESSION_ID:
                pytest.fail(
                    f"{document_location}: {location} 不是约定的会话 ID 假值",
                    pytrace=False,
                )
