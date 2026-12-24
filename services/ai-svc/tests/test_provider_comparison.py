import json

import pytest

from copilot.eval.e2e import EvalStateError, require_matched


def write(root, name, ids, **changes):
    path = root / f"{name}.jsonl"
    path.write_text("".join(json.dumps({"id": i}) + "\n" for i in ids))
    meta = dict(dataset="d", code="c", corpus="k", signatures="s", strategy="hybrid")
    path.with_suffix(".meta.json").write_text(json.dumps(meta | changes))
    return path


def test_matched_compares_cases_not_model(tmp_path):
    a = write(tmp_path, "a", ["one", "two"], model="qwen")
    b = write(tmp_path, "b", ["two", "one"], model="claude")
    require_matched([a, b])


def test_mismatching_cases_rejected(tmp_path):
    a = write(tmp_path, "a", ["one", "two"])
    b = write(tmp_path, "b", ["one", "three"])
    with pytest.raises(EvalStateError, match="do not match"):
        require_matched([a, b])


def test_mismatching_corpus_rejected(tmp_path):
    a = write(tmp_path, "a", ["one"])
    b = write(tmp_path, "b", ["one"], corpus="different")
    with pytest.raises(EvalStateError, match="do not match"):
        require_matched([a, b])
