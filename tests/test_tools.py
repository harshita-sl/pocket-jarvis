from pathlib import Path
import pytest

import tools


@pytest.mark.parametrize(
    "filename,expected",
    [
        (".env", True),
        (".env.local", True),
        ("id_rsa", True),
        ("my_id_ed25519.pub", True),
        ("server.pem", True),
        ("private.key", True),
        ("client_credentials.json", True),
        ("gmail_token.json", True),
        ("jarvis.py", False),
        ("README.md", False),
        ("data.json", False),
    ],
)
def test_is_secret_path(filename, expected):
    assert tools._is_secret_path(Path(filename)) is expected


@pytest.mark.parametrize(
    "url,expected",
    [
        ("https://www.youtube.com/watch?v=dQw4w9WgXcQ", True),
        ("https://music.youtube.com/playlist?list=PL123", True),
        ("https://youtu.be/dQw4w9WgXcQ", True),
        ("https://example.com/watch?v=123", False),
        ("not-a-url", False),
    ],
)
def test_is_youtube_playable_url(url, expected):
    assert tools._is_youtube_playable_url(url) is expected


def test_normalize_text_strips_accents_and_case():
    assert tools._normalize_text("  Luján de Cuyo, Mendoza  ") == "lujan de cuyo, mendoza"


def test_list_and_search_files_and_read_snippet(tmp_path):
    (tmp_path / "hello.py").write_text("line1\nline2\nline3\n", encoding="utf-8")
    (tmp_path / ".env").write_text("GEMINI_API_KEY=secret\n", encoding="utf-8")
    sub = tmp_path / "notes"
    sub.mkdir()
    (sub / "todo.txt").write_text("check tests\n", encoding="utf-8")

    listed = tools.list_files(str(tmp_path))
    assert listed["ok"] is True
    assert "hello.py" in listed["items"]

    found = tools.search_files("todo", directory=str(tmp_path))
    assert found["ok"] is True
    assert any("todo.txt" in p for p in found["matches"])

    snippet = tools.read_file_snippet(str(tmp_path / "hello.py"), max_lines=2)
    assert snippet["ok"] is True
    assert snippet["content"] == "line1\nline2"
    assert snippet["total_lines"] == 3

    blocked = tools.read_file_snippet(str(tmp_path / ".env"))
    assert blocked["ok"] is False

    missing = tools.read_file_snippet(str(tmp_path / "nope.py"))
    assert missing["ok"] is False


@pytest.mark.parametrize("cmd", ["rm -rf /", "shutdown /s /t 0", "format c:"])
def test_run_safe_command_blocks_dangerous_substrings(cmd, tmp_path):
    res = tools.run_safe_command(cmd, cwd=str(tmp_path))
    assert res["ok"] is False


def test_notify_antigravity_writes_inbox_entry(tmp_path, monkeypatch):
    inbox = tmp_path / "antigravity_inbox.md"
    monkeypatch.setattr(tools, "ANTIGRAVITY_INBOX_PATH", inbox)

    assert tools.notify_antigravity("   ")["ok"] is False

    res = tools.notify_antigravity("Revisar PRs pendientes", title="PR Review", copy_to_clipboard=False)
    assert res["ok"] is True
    content = inbox.read_text(encoding="utf-8")
    assert "Revisar PRs pendientes" in content
    assert "PR Review" in content


def test_load_user_apps_and_open_app_shortcuts(tmp_path, monkeypatch):
    apps_file = tmp_path / "apps.json"
    apps_file.write_text(
        '{"Figma": "https://figma.com", "evil": "rm -rf /", "editor": ["notepad"]}',
        encoding="utf-8",
    )
    monkeypatch.setattr(tools, "USER_APPS_PATH", apps_file)

    loaded = tools.load_user_apps()
    assert loaded == {"figma": "https://figma.com", "editor": ["notepad"]}
    assert "evil" not in loaded

    opened_urls: list[str] = []
    monkeypatch.setattr(tools.webbrowser, "open", lambda u: opened_urls.append(u) or True)
    res_url = tools.open_app("figma")
    assert res_url["ok"] is True
    assert opened_urls == ["https://figma.com"]

    launched: list[list[str]] = []
    monkeypatch.setattr(tools.subprocess, "Popen", lambda cmd, shell=False: launched.append(cmd))
    res_cmd = tools.open_app("editor", target="notes.txt")
    assert res_cmd["ok"] is True
    assert launched == [["notepad", "notes.txt"]]

    # Corrupt JSON returns empty dict safely
    apps_file.write_text("{broken", encoding="utf-8")
    assert tools.load_user_apps() == {}


def test_tool_declarations_and_unknown_execute_tool():
    decls = tools.get_tool_declarations()
    assert len(decls) == 1
    names = [fn.name for fn in decls[0].function_declarations]
    assert len(names) >= 20
    assert len(names) == len(set(names))

    res = tools.execute_tool("non_existent_tool_xyz", {})
    assert res["ok"] is False


def test_blocked_file_patterns_cover_secret_families() -> None:
    assert {
        ".env",
        ".env.*",
        "*id_rsa*",
        "*id_ed25519*",
        "*.pem",
        "*.key",
        "*credentials*.json",
        "*token*.json",
    } <= set(tools.BLOCKED_FILE_PATTERNS)


@pytest.mark.parametrize(
    "filename",
    [
        ".ENV",
        ".Env.Local",
        "id_rsa",
        "backup_id_ed25519",
        "cert.PEM",
        "private.KEY",
        "my_credentials_backup.json",
        "google_token_backup.json",
    ],
)
def test_read_file_snippet_blocks_secret_variants(tmp_path, filename: str) -> None:
    secret = tmp_path / "nested" / filename
    secret.parent.mkdir()
    secret.write_text("SECRET_SENTINEL", encoding="utf-8")

    result = tools.read_file_snippet(str(secret))

    assert result["ok"] is False
    assert "content" not in result
    assert "SECRET_SENTINEL" not in str(result)


@pytest.mark.parametrize(
    "filename",
    ["environment.txt", "token_notes.txt", "credentials.md", "keynote.txt", "monkey.txt"],
)
def test_read_file_snippet_allows_similar_non_secret_names(tmp_path, filename: str) -> None:
    path = tmp_path / filename
    path.write_text("visible", encoding="utf-8")

    result = tools.read_file_snippet(str(path))

    assert result["ok"] is True
    assert result["content"] == "visible"
    assert result["total_lines"] == 1


@pytest.mark.parametrize(
    ("max_lines", "expected"),
    [(-10, 1), (0, 1), (1, 1), (5, 5), (60, 60), (120, 120), (999, 120)],
)
def test_read_file_snippet_clamps_line_bounds(tmp_path, max_lines: int, expected: int) -> None:
    path = tmp_path / "notes.txt"
    lines = [f"line-{index}" for index in range(150)]
    path.write_text("\n".join(lines), encoding="utf-8")

    result = tools.read_file_snippet(str(path), max_lines=max_lines)

    assert result["ok"] is True
    assert result["total_lines"] == 150
    assert result["content"] == "\n".join(lines[:expected])
    assert len(result["content"].splitlines()) == expected


def test_read_file_snippet_default_bound_and_unicode(tmp_path) -> None:
    path = tmp_path / "unicode.txt"
    lines = ["xin chào"] + [f"line-{index}" for index in range(99)]
    path.write_text("\n".join(lines), encoding="utf-8")

    result = tools.read_file_snippet(str(path))

    assert result["ok"] is True
    assert result["content"].splitlines()[0] == "xin chào"
    assert len(result["content"].splitlines()) == 60


def test_read_file_snippet_empty_missing_and_directory(tmp_path) -> None:
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    directory = tmp_path / "folder.txt"
    directory.mkdir()

    assert tools.read_file_snippet(str(empty)) == {
        "ok": True,
        "path": str(empty),
        "total_lines": 0,
        "content": "",
    }
    for path in (tmp_path / "missing.txt", directory):
        result = tools.read_file_snippet(str(path))
        assert result["ok"] is False
        assert "content" not in result


def test_search_files_excludes_skip_dirs_and_blocked_files(tmp_path) -> None:
    visible = [tmp_path / "report.txt", tmp_path / "sub" / "Report.md"]
    hidden = [
        tmp_path / ".git" / "report.txt",
        tmp_path / ".venv" / "report.txt",
        tmp_path / "node_modules" / "report.txt",
        tmp_path / "__pycache__" / "report.txt",
        tmp_path / "report_token.json",
        tmp_path / "report.pem",
        tmp_path / ".env.report",
        tmp_path / "credentials_report.json",
        tmp_path / "report_dir" / "other.txt",
    ]
    for path in visible + hidden:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x", encoding="utf-8")

    result = tools.search_files("REPORT", directory=str(tmp_path))

    assert result["ok"] is True
    assert result["truncated"] is False
    assert set(result["matches"]) == {str(path) for path in visible}


def test_search_files_never_lists_secret_names(tmp_path) -> None:
    for name in (".env", ".env.local", "google_token.json", "id_rsa", "cert.pem"):
        (tmp_path / name).write_text("SECRET", encoding="utf-8")
    (tmp_path / "token_notes.txt").write_text("visible", encoding="utf-8")

    token_result = tools.search_files("token", directory=str(tmp_path))
    env_result = tools.search_files(".env", directory=str(tmp_path))

    assert token_result["matches"] == [str(tmp_path / "token_notes.txt")]
    assert env_result["matches"] == []


def test_search_files_truncation_and_missing_directory(tmp_path) -> None:
    for index in range(5):
        (tmp_path / f"match-{index}.txt").write_text("x", encoding="utf-8")

    limited = tools.search_files("match", directory=str(tmp_path), max_results=2)
    complete = tools.search_files("match", directory=str(tmp_path), max_results=10)
    missing = tools.search_files("match", directory=str(tmp_path / "missing"))

    assert limited["ok"] is True
    assert limited["truncated"] is True
    assert len(limited["matches"]) == 2
    assert complete["truncated"] is False
    assert len(complete["matches"]) == 5
    assert missing["ok"] is False
    assert "matches" not in missing
