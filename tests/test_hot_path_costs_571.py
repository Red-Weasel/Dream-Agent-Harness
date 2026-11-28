"""Work done over and over on hot paths (DREAM-571, second Codex audit)."""
from types import SimpleNamespace

from dream import config
from dream.core import raw_trace
from dream.gui.conversation import Conversation
from dream.gui.files_routes import MAX_READ, read
from dream.tools.native import _read_lines


# --- read_file by lines reads what it shows ---

def test_a_line_range_is_read_without_loading_every_line(tmp_path):
    f = tmp_path / "log.txt"
    f.write_text("".join(f"line {i}\n" for i in range(1, 6)))
    assert _read_lines(f, 1, 2) == "line 1\nline 2\n[lines 1-2 of 5; next: start_line=3]"
    assert _read_lines(f, 4, 10) == "line 4\nline 5\n[lines 4-5 of 5; end of file]"
    assert _read_lines(f, 9, 1) == "[lines 9-9 of 5: past the end of file]"
    assert _read_lines(f, 0, 1) == "line 1\n[lines 1-1 of 5; next: start_line=2]"


def test_the_line_count_is_exact_without_a_final_newline(tmp_path):
    f = tmp_path / "no-newline.txt"
    f.write_text("a\nb\nc")
    assert _read_lines(f, 1, 1) == "a\n[lines 1-1 of 3; next: start_line=2]"
    assert _read_lines(f, 1, 5) == "a\nb\nc\n[lines 1-3 of 3; end of file]"
    assert _read_lines(f, 3, 1) == "c\n[lines 3-3 of 3; end of file]"


def test_a_big_file_is_counted_in_chunks_and_odd_bytes_are_replaced(tmp_path):
    f = tmp_path / "big.txt"
    with f.open("wb") as fh:
        for i in range(300_000):
            fh.write(b"row %d \xff\n" % i)          # 3.5 MB: more than one counting chunk
        fh.write(b"tail")
    out = _read_lines(f, 150_001, 2)
    assert out.startswith("row 150000 \ufffd\nrow 150001 \ufffd\n")
    assert out.endswith("[lines 150001-150002 of 300001; next: start_line=150003]")


def test_line_ends_are_read_as_they_always_were(tmp_path):
    """DREAM-582: CRLF and a bare CR end a line and come back as LF; the Unicode separators end one too."""
    dos = tmp_path / "dos.txt"
    dos.write_bytes(b"one\r\ntwo\r\nthree\r\n")
    assert _read_lines(dos, 2, 1) == "two\n[lines 2-2 of 3; next: start_line=3]"
    old_mac = tmp_path / "cr.txt"
    old_mac.write_bytes(b"one\rtwo\rthree")
    assert _read_lines(old_mac, 2, 1) == "two\n[lines 2-2 of 3; next: start_line=3]"
    separated = tmp_path / "sep.txt"
    separated.write_text("one\u2028two\x0cthree\nfour\n", encoding="utf-8")
    assert _read_lines(separated, 3, 2) == "three\nfour\n[lines 3-4 of 4; end of file]"
    whole = separated.read_text(encoding="utf-8").splitlines(keepends=True)        # the reader it replaced
    assert len(whole) == 4


# --- the Files preview reads what it shows ---

def test_the_preview_reads_only_the_shown_part(tmp_path):
    (tmp_path / "huge.txt").write_bytes(b"x" * (MAX_READ + 50_000))
    result = read({"workspace": tmp_path}, "workspace", "huge.txt")
    assert result["truncated"] and len(result["text"]) == MAX_READ and result["size"] == MAX_READ + 50_000
    (tmp_path / "small.txt").write_text("hello")
    assert read({"workspace": tmp_path}, "workspace", "small.txt") == {
        "root": "workspace", "path": "small.txt", "binary": False, "size": 5, "truncated": False, "text": "hello"}


# --- the window transcript joins pieces when read ---

def test_streamed_pieces_are_joined_when_read_and_counted_as_before():
    conversation = Conversation()
    conversation.append(SimpleNamespace(kind="user", data="hi"))
    for i in range(5_000):
        conversation.append(SimpleNamespace(kind="text_delta", data=f"p{i} "))
    conversation.append(SimpleNamespace(kind="thinking_delta", data="t1 "))
    conversation.append(SimpleNamespace(kind="thinking_delta", data="t2"))
    conversation.append(SimpleNamespace(kind="text_delta", data="after"))
    rows = conversation.snapshot()["events"]
    assert [row["kind"] for row in rows] == ["user", "text_delta", "thinking_delta", "text_delta"]
    assert rows[1]["data"] == "".join(f"p{i} " for i in range(5_000)) and rows[2]["data"] == "t1 t2"
    assert rows[3]["data"] == "after"
    assert conversation.chars == sum(len(str(row["data"])) for row in rows)
    assert conversation.snapshot(with_ids=True)["events"][1]["data"] == rows[1]["data"]     # a second read is the same


def test_trimming_measures_a_row_with_pending_pieces_correctly():
    conversation = Conversation(max_chars=100, max_events=50)
    for i in range(40):
        conversation.append(SimpleNamespace(kind="text_delta", data="x" * 10))
    conversation.append(SimpleNamespace(kind="user", data="next"))
    rows = conversation.snapshot()["events"]
    assert conversation.trimmed and conversation.chars == sum(len(str(row["data"])) for row in rows)
    assert conversation.chars <= 100 and rows[-1]["data"] == "next"
    conversation.clear()
    assert conversation.snapshot() == {"events": [], "trimmed": False} and conversation.chars == 0


# --- the raw-trace preference is read once until its file changes ---

def test_the_preference_file_is_read_again_only_when_it_changed(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.delenv("DREAM_RAW_TRACE", raising=False)
    monkeypatch.setattr(raw_trace, "_PREFERENCE", None)
    reads = []

    def read_preference():
        reads.append(1)
        return (tmp_path / "raw-trace.json").exists() and "true" in (tmp_path / "raw-trace.json").read_text()

    monkeypatch.setattr(raw_trace, "_read_preference", read_preference)
    assert not any(raw_trace._enabled() for _ in range(1_000))
    assert len(reads) == 1                                                   # no file: asked once
    (tmp_path / "raw-trace.json").write_text('{"enabled": true}')
    assert raw_trace._enabled() and all(raw_trace._enabled() for _ in range(1_000))
    assert len(reads) == 2                                                   # the change was seen at once, then kept
    (tmp_path / "raw-trace.json").write_text('{"enabled": false}')
    assert not raw_trace._enabled() and len(reads) == 3
    (tmp_path / "raw-trace.json").unlink()
    assert not raw_trace._enabled() and len(reads) == 4
    monkeypatch.setenv("DREAM_RAW_TRACE", "1")
    assert raw_trace._enabled() and len(reads) == 4                          # the environment switch needs no read


def test_a_preference_file_that_gains_a_second_name_is_read_again(tmp_path, monkeypatch):
    """DREAM-582: the full reader refuses such a file; the remembered answer must not outlive that."""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.delenv("DREAM_RAW_TRACE", raising=False)
    monkeypatch.setattr(raw_trace, "_PREFERENCE", None)
    reads = []
    monkeypatch.setattr(raw_trace, "_read_preference", lambda: reads.append(1) or True)
    (tmp_path / "raw-trace.json").write_text('{"enabled": true}')
    assert raw_trace._enabled() and raw_trace._enabled() and len(reads) == 1
    import os
    os.link(tmp_path / "raw-trace.json", tmp_path / "second-name.json")
    raw_trace._enabled()
    assert len(reads) == 2                                                   # looked at afresh


def test_a_huge_line_outside_the_range_is_counted_not_loaded(tmp_path):
    """DREAM-585: correctness of the chunked count, with a 5 MB line after the requested lines and lines that
    straddle the megabyte chunks on both sides of it."""
    f = tmp_path / "mixed.log"
    with f.open("w", encoding="utf-8") as fh:
        fh.write("first\nsecond\n")
        fh.write("x" * (5 * 1024 * 1024) + "\n")                # line 3: five megabytes
        fh.write("after\r\nlast without an end")
    assert _read_lines(f, 1, 2) == "first\nsecond\n[lines 1-2 of 5; next: start_line=3]"
    assert _read_lines(f, 4, 5) == "after\nlast without an end\n[lines 4-5 of 5; end of file]"
    assert _read_lines(f, 3, 1).startswith("x" * 1000) and _read_lines(f, 3, 1).endswith("[lines 3-3 of 5; next: start_line=4]")
    reference = f.read_text(encoding="utf-8").splitlines(keepends=True)        # the reader it replaced
    assert len(reference) == 5 and reference[3] == "after\n"


def test_the_remembered_preference_is_read_in_full_again_after_two_seconds(tmp_path, monkeypatch):
    """DREAM-585: what the quick look cannot see (a folder above the file becoming a link) is noticed by then."""
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.delenv("DREAM_RAW_TRACE", raising=False)
    monkeypatch.setattr(raw_trace, "_PREFERENCE", None)
    clock, reads = [100.0], []
    monkeypatch.setattr(raw_trace.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(raw_trace, "_read_preference", lambda: reads.append(1) or True)
    (tmp_path / "raw-trace.json").write_text('{"enabled": true}')
    assert raw_trace._enabled() and raw_trace._enabled() and len(reads) == 1
    clock[0] += 1.9
    raw_trace._enabled()
    assert len(reads) == 1
    clock[0] += 0.2
    raw_trace._enabled()
    assert len(reads) == 2

