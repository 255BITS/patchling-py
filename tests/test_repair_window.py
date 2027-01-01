from types import SimpleNamespace

import pytest

from patchling import core
from patchling.repair_window import removes_final_newline


HEADER = "--- a/settings.ini\n+++ b/settings.ini\n"
EOF = "\\ No newline at end of file"


@pytest.mark.parametrize(("terminal", "marker", "expected"), [
    ("\n", "", "\n"),
    ("\r\n", "", "\r\n"),
    ("", "", ""),
    ("\n", "\\ No newline at end of file\n", ""),
    # A marked old row contradicts the file, so the markers ask for no change.
    ("\n", " tail\n\\ No newline at end of file\n", "\n"),
])
def test_cli_respects_omitted_model_terminator(tmp_path, monkeypatch, terminal, marker, expected):
    target = tmp_path / "settings.ini"
    target.write_bytes(("old" + terminal).encode())
    patch = HEADER + "@@ -1 +1 @@\n-old\n+new\n" + marker
    monkeypatch.setattr(core, "call_llm_for_apply", lambda *args, **kwargs: "new")
    options = SimpleNamespace(max_tokens=128, beep=False, model_first=True)
    assert core.smart_apply_patch(tmp_path, patch, "", options).ok
    assert target.read_bytes() == ("new" + expected).encode()


def fuzzy(section):
    return f'@@ -3,2 +3,2 @@\n [{section}]\n-mode = "old"\n+mode = "new"'


def source_lines():
    return [f"    k{i} = 0" for i in range(420)]


def test_mixed_hunks_and_overlapping_neighborhoods(monkeypatch):
    lines = source_lines()
    lines[180:182] = ["[red]", "mode = 'old'"]
    lines[204:206] = ["[blue]", "mode = 'blue-old'"]
    source = "\r\n".join(lines)
    patch = HEADER + '@@ -21 +21,2 @@\n-    k20 = 0\n+added\n+extra\n' + fuzzy("red") + "\n" + fuzzy("blue").replace('"old"', '"blue-old"')
    calls = []

    def apply(_path, region, hunk, _model, **kwargs):
        index = 180 if "[red]" in hunk else 204
        assert region == "\r\n".join(lines[index-60:index+62]) + "\r\n"
        assert hunk.startswith("@@ -61,2 +61,2 @@")
        assert hunk.count("@@ -") == 1
        calls.append(index)
        target = lines[index] + "\r\n" + lines[index+1]
        return region.replace(target, target.replace("'old'", '"new"').replace("'blue-old'", '"new"')).replace("\r\n", "\n")

    monkeypatch.setattr(core, "call_llm_for_apply", apply)
    expected = source.replace("    k20 = 0", "added\r\nextra").replace("'old'", '"new"').replace("'blue-old'", '"new"')
    checked = []
    check = core.llm_output_respects_diff

    def validate(old, new, diff):
        checked.append((old, new, diff))
        return check(old, new, diff)

    monkeypatch.setattr(core, "llm_output_respects_diff", validate)
    result = core.smartapply(patch, {"settings.ini": source})
    assert result["settings.ini"] == expected
    assert calls == [180, 204]
    assert checked == [(source, expected, patch)]


@pytest.mark.parametrize("ambiguous", [True, False])
def test_unlocated_hunk_uses_original_file_and_patch_once(monkeypatch, ambiguous):
    lines = source_lines()
    lines[180:182] = ["[red]", "mode = 'old'"]
    if ambiguous:
        lines[300:302] = ["[red]", "mode = 'old'"]
    else:
        lines[181] = "unrelated = true"
    source = "\n".join(lines)
    patch = HEADER + fuzzy("red")
    seen = []

    def apply(_path, text, diff, _model, **kwargs):
        seen.append((text, diff))
        raise RuntimeError('provider error')

    monkeypatch.setattr(core, "call_llm_for_apply", apply)
    with pytest.raises(RuntimeError, match='provider error'):
        core.smartapply(patch, {"settings.ini": source})
    assert seen == [(source, patch)]


@pytest.mark.parametrize("response", [lambda _: "", lambda s: s[15:], lambda s: s.replace("k155", "oops"),
                                      lambda s: s.replace('mode = "new"', 'wrong value')])
def test_invalid_region_is_refused_without_wider_retry(monkeypatch, response):
    lines = source_lines()
    lines[180:182] = ["[red]", "mode = 'old'"]
    source = "\n".join(lines)
    calls = []

    def apply(_path, region, *args, **kwargs):
        calls.append(region)
        return response(region.replace("'old'", '"new"'))

    monkeypatch.setattr(core, "call_llm_for_apply", apply)
    with pytest.raises(core.SmartApplyError, match="neighborhood"):
        core.smartapply(HEADER + fuzzy("red"), {"settings.ini": source})
    assert len(calls) == 1 and len(calls[0]) < len(source)


@pytest.mark.parametrize("ending", ["", "\r\n"])
def test_cli_preserves_eof_and_fences_with_crlf_source(tmp_path, monkeypatch, ending):
    lines = source_lines()
    lines[380:383] = ["```ini", "literal example", "```"]
    lines[-2:] = ["[red]", "mode = 'old'"]
    source = "\r\n".join(lines) + ending
    target = tmp_path / "settings.ini"
    target.write_bytes(source.encode())

    def apply(_path, region, *args, **kwargs):
        assert region == "\r\n".join(lines[-62:]) + ending
        return region.replace("'old'", '"new"')

    monkeypatch.setattr(core, "call_llm_for_apply", apply)
    options = SimpleNamespace(applymodel="unit-model", max_tokens=1000, beep=False, local_first=True)
    result = core.smart_apply_patch(tmp_path, HEADER + fuzzy("red"), "", options)
    assert result.ok
    assert target.read_bytes() == source.replace("'old'", '"new"').encode()


@pytest.mark.parametrize("context, old, new, removed", [
    ("", "", "\n" + EOF, True), ("", "\n" + EOF, "\n" + EOF, False), ("", "\n" + EOF, "", False),
    # Git never marks an earlier row, so that one says nothing about the file.
    ("\n" + EOF, "", "\n" + EOF, True),
])
def test_repair_removes_the_final_newline_only_if_the_patch_asks_for_it(monkeypatch, context, old, new, removed):
    lines = source_lines()
    lines[-2:] = ["[red]", "mode = 'old'"]
    source = "\n".join(lines) + "\n"
    monkeypatch.setattr(core, "call_llm_for_apply", lambda _path, region, *_a, **_kw: region.replace("'old'", '"new"'))
    patch = HEADER + fuzzy("red").replace("[red]", "[red]" + context).replace('"old"', '"old"' + old) + new
    expected = source.replace("'old'", '"new"')
    assert core.smartapply(patch, {"settings.ini": source}) == {"settings.ini": expected[:-1] if removed else expected}


@pytest.mark.parametrize("rows, removed", [
    (["-a", "+b", EOF], True), (["-a", EOF, "+b", EOF], False), (["-a", EOF, "+a", EOF], True),
    ([" k", EOF, "-a", "+b", EOF], True), (["-a", EOF], False), ([" a", EOF], False), (["+b", EOF, "-a", EOF], False),
    (["-a", "+b"], False), (["-a", EOF, "+b"], False),
])
def test_rows_that_remove_the_final_newline(rows, removed):
    patch = "\n".join(["@@ -1 +1 @@", *rows])
    assert removes_final_newline(patch) is removes_final_newline(HEADER + patch + "\n") is removed


def test_stray_diff_marker_is_refused(monkeypatch):
    lines = source_lines()
    lines[180:182] = ["[red]", "mode = 'old'"]
    source = "\n".join(lines)
    monkeypatch.setattr(core, "call_llm_for_apply", lambda _p, region, *_a, **_kw:
                        region.replace("mode = 'old'", '-mode = "new"'))
    result = core.smartapply_detailed(HEADER + fuzzy("red"), {"settings.ini": source})
    assert result.results[0].status == "failed"
    assert result.files["settings.ini"] == source


def test_cli_verifies_spliced_file_before_writing(tmp_path, monkeypatch):
    lines = source_lines()
    lines[180:182] = ["[red]", "mode = 'old'"]
    source = "\n".join(lines) + "\n"
    patch = HEADER + fuzzy("red")
    target = tmp_path / "settings.ini"
    target.write_text(source)

    def apply(_path, region, *args, **kwargs):
        assert len(region.splitlines()) == 122
        return region.replace("'old'", '"new"')

    def refuse(old, new, diff):
        assert (old, new, diff) == (source, source.replace("'old'", '"new"'), patch)
        return False

    monkeypatch.setattr(core, "call_llm_for_apply", apply)
    monkeypatch.setattr(core, "llm_output_respects_diff", refuse)
    options = SimpleNamespace(applymodel="unit-model", max_tokens=1000, beep=False, local_first=True)
    result = core.smart_apply_patch(tmp_path, patch, "", options)
    assert not result.ok and "additions and deletions" in result.failures["settings.ini"]
    assert target.read_text() == source
