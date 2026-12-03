"""The action's multipart encoding and decoding, and how output files reach the disk."""

import hashlib
import json

import pytest
import sandbox_files


def test_a_request_boundary_never_appears_in_a_file(tmp_path, monkeypatch):
    draws = iter(["aa", "bb"])
    monkeypatch.setattr(sandbox_files.secrets, "token_hex", lambda n: next(draws))
    path = tmp_path / "f.txt"
    path.write_bytes(b"x--aa--y")
    kind, body = sandbox_files.encode_request({"task": "t"}, [str(path)])
    assert kind == "multipart/form-data; boundary=bb"
    assert body.count(b"--bb") == 3


def _reply(*parts, boundary=b"BB", closing=True):
    out = b"".join(b"--" + boundary + b"\r\n" + head + b"\r\n\r\n" + data + b"\r\n" for head, data in parts)
    return out + (b"--" + boundary + b"--\r\n" if closing else b"")


ENVELOPE = (b'Content-Disposition: form-data; name="envelope"', b'{"task_id": "x"}')
KIND = "multipart/form-data; boundary=BB"


def test_a_json_reply_is_just_json():
    assert sandbox_files.parse_response("application/json", b'{"a": 1}') == ({"a": 1}, [])


@pytest.mark.parametrize(
    ("kind", "raw", "match"),
    [
        ("multipart/form-data", b"", "without a boundary"),
        (KIND, b"garbage" + _reply(ENVELOPE), "does not start with its boundary"),
        (KIND, _reply(ENVELOPE, closing=False), "without its closing boundary"),
        (KIND, b"--BB\r\nno blank line here\r\n--BB--\r\n", "malformed part"),
        (KIND, _reply((b'Content-Disposition: form-data; name="file"; filename="a"', b"x")), "start with the envelope"),
        (KIND, _reply(ENVELOPE, (b'Content-Disposition: form-data; name="other"', b"x")), "is not a file"),
        (KIND, b"--BB--\r\n", "does not start with its boundary"),
    ],
)
def test_a_malformed_multipart_reply_is_refused(kind, raw, match):
    with pytest.raises(sandbox_files.FileError, match=match):
        sandbox_files.parse_response(kind, raw)


def test_a_reply_with_an_empty_part_is_refused():
    with pytest.raises(sandbox_files.FileError, match="malformed part"):
        sandbox_files.parse_response(KIND, b"--BB\r\n--BB--\r\n")


def test_files_keep_their_bytes_through_the_round_trip():
    data = b"\x00\r\n--B\r\n\xff"
    envelope, files = sandbox_files.parse_response(
        KIND, _reply(ENVELOPE, (b'Content-Disposition: form-data; name="file"; filename="a/b"', data))
    )
    assert envelope == {"task_id": "x"}
    assert files == [("a/b", data)]


def test_a_listing_that_is_not_a_list_matches_nothing(tmp_path):
    with pytest.raises(sandbox_files.FileError, match="size and digest"):
        sandbox_files.write_outputs(str(tmp_path), [("a", b"x")], "not a list")


def test_only_listed_files_with_matching_digests_are_written(tmp_path):
    listed = [{"name": "a", "bytes": 1, "sha256": hashlib.sha256(b"x").hexdigest()}, "junk"]
    assert sandbox_files.write_outputs(str(tmp_path), [("a", b"x")], listed) == [str(tmp_path / "a")]


def test_base_action_outputs_are_only_set_for_files_the_task_wrote(tmp_path):
    assert sandbox_files.base_action_outputs(str(tmp_path), True) == ({"conclusion": "success"}, "")
    (tmp_path / "structured_output.json").write_text(json.dumps({"v": 1}))
    assert sandbox_files.base_action_outputs(str(tmp_path), False) == (
        {"conclusion": "failure", "structured_output": '{"v": 1}'},
        "",
    )


@pytest.mark.parametrize(
    "bad",
    [b"not json", b"[" * 100000 + b"]" * 100000, b'{"verdict": "\xff"}', b'{"score": NaN}', b"-Infinity"],
    ids=["text", "too-deep", "not-utf8", "nan", "infinity"],
)
def test_a_bad_structured_output_fails_but_still_gives_the_transcript(tmp_path, bad):
    (tmp_path / "execution.json").write_text("[]")
    (tmp_path / "structured_output.json").write_bytes(bad)
    outputs, problem = sandbox_files.base_action_outputs(str(tmp_path), True)
    assert outputs == {"execution_file": str(tmp_path / "execution.json"), "conclusion": "failure"}
    assert problem == "structured_output.json is not JSON"


def test_a_size_that_does_not_match_is_refused_even_with_the_right_digest(tmp_path):
    listed = [{"name": "a", "bytes": 2, "sha256": hashlib.sha256(b"x").hexdigest()}]
    with pytest.raises(sandbox_files.FileError, match="size and digest"):
        sandbox_files.write_outputs(str(tmp_path), [("a", b"x")], listed)
    assert not (tmp_path / "a").exists()


def test_the_name_rules_match_the_dispatchers():
    """Checked here so a bad name fails before the request; the copies must agree."""
    from pathlib import Path

    here = Path(__file__).resolve().parent
    dispatcher = (here.parent / "dispatcher" / "http_api.py").read_text()
    assert f're.compile(r"{sandbox_files.INPUT_NAME_RE.pattern}")' in dispatcher
    outputs = (here.parent / "dispatcher" / "outputs.py").read_text()
    assert f'_COMPONENT = r"{sandbox_files._COMPONENT}"' in outputs


def test_an_input_file_that_grew_after_it_was_measured_is_refused(tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    a.write_bytes(b"1234")
    b.write_bytes(b"123456")
    sizes = {str(a): 5, str(b): 5}  # measured as 5 and 5; read as 4 and 6
    monkeypatch.setattr(sandbox_files.os.path, "getsize", lambda p: sizes[p])
    with pytest.raises(sandbox_files.FileError, match="b grew"):
        sandbox_files.encode_request({}, [str(a), str(b)])
