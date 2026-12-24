"""Scorer edge cases (offline)."""
import pytest

from wowbench.schema import Instance, Prediction
from wowbench.scorers import InvalidAnswer, SCORERS, check_ground_truth, score_prediction
from wowbench.scorers.common import first_number, normalize_text, parse_list, parse_timestamp


def inst(scorer, gt, params=None, **kw):
    d = dict(instance_id="i1", family_id="f", track="recreated", variant_group="v", modality=["image"],
             inputs=[{"path": "media/x.png", "kind": "image", "sha256": "0"}], question="q", answer_format="a",
             ground_truth=gt if isinstance(gt, dict) else {"value": gt}, scorer={"type": scorer, "params": params or {}})
    d.update(kw)
    return Instance.model_validate(d)


def run(scorer, ans, gt, params=None, **kw):
    i = inst(scorer, gt, params, **kw)
    return SCORERS[scorer][0](ans, i.ground_truth["value"], i.scorer.params, i)


def pred(raw, status="ok"):
    return Prediction(run_id="r", instance_id="i1", model_key="m", model_id="m", pathway="native", status=status, raw_output=raw)


# ---- exact_string
@pytest.mark.parametrize("ans,gt,ok", [
    ("Hello,  World!", "hello world", True), ("  K7 ", "k7", True), ("K-7", "K7", False), ("“左边”", "左边", True),
    ("左 边", "左边", False), ("ＡＢＣ", "abc", True), ("don't", "dont", True), ("hello", "hallo", False),
])
def test_exact_string(ans, gt, ok):
    s, c, _ = run("exact_string", ans, gt)
    assert c is ok and s == float(ok)


def test_exact_string_aliases_and_normalize_off():
    assert run("exact_string", "NYC", "New York City", {"aliases": ["nyc", "new york"]})[1]
    assert not run("exact_string", "k7", "K7", {"normalize": False})[1]
    assert run("exact_string", "K7", "K7", {"normalize": False})[1]
    with pytest.raises(InvalidAnswer):
        run("exact_string", "...", "x")


def test_normalize_keeps_cjk_and_digits():
    assert normalize_text("  你好，世界！ 42 ") == "你好 世界 42"


# ---- exact_integer
@pytest.mark.parametrize("ans,gt,ok", [
    ("3", 3, True), ("3 beeps", 3, True), ("three", 3, True), ("Twenty", 20, True), ("1,234", 1234, True),
    ("-2", -2, True), ("3.0", 3, True), ("4", 3, False), ("三", 3, True), ("十二", 12, True), ("about 7 or 8", 7, True),
])
def test_exact_integer(ans, gt, ok):
    assert run("exact_integer", ans, gt)[1] is ok


@pytest.mark.parametrize("ans", ["3.5", "many", ""])
def test_exact_integer_invalid(ans):
    with pytest.raises(InvalidAnswer):
        run("exact_integer", ans, 3)


# ---- numeric_tolerance
def test_numeric_tolerance():
    s, c, d = run("numeric_tolerance", "10.4 cm", 10.0, {"abs_tol": 0.5, "unit": "cm"})
    assert c and abs(d["abs_error"] - 0.4) < 1e-9 and abs(d["rel_error"] - 0.04) < 1e-9
    assert not run("numeric_tolerance", "10.6", 10.0, {"abs_tol": 0.5})[1]
    assert run("numeric_tolerance", "10.6", 10.0, {"abs_tol": 0.5, "rel_tol": 0.1})[1]      # within either
    assert run("numeric_tolerance", "1.05e2", 100.0, {"rel_tol": 0.05})[1]
    assert not run("numeric_tolerance", "106", 100.0, {"rel_tol": 0.05})[1]
    assert run("numeric_tolerance", "5", 5)[1] and not run("numeric_tolerance", "5.01", 5)[1]   # no tolerance -> exact
    assert run("numeric_tolerance", "0", 0, {"rel_tol": 0.1})[1]
    assert run("numeric_tolerance", "-3.5 m/s", -3.4, {"abs_tol": 0.2, "unit": ["m/s", "meters per second"]})[1]
    with pytest.raises(InvalidAnswer):
        run("numeric_tolerance", "fast", 5)


# ---- timestamp_tolerance
@pytest.mark.parametrize("ans,sec", [("12.5", 12.5), ("12.5s", 12.5), ("0:12.5", 12.5), ("00:00:12", 12.0),
                                     ("1:02", 62.0), ("1m 5s", 65.0), ("at 12.5 seconds", 12.5), ("01:02:03", 3723.0)])
def test_parse_timestamp(ans, sec):
    assert parse_timestamp(ans) == pytest.approx(sec)


def test_timestamp_tolerance():
    assert run("timestamp_tolerance", "0:12.5", 12.0, {"tol_s": 0.5})[1]
    s, c, d = run("timestamp_tolerance", "13", 12.0, {"tol_s": 0.5})
    assert not c and d["abs_error_s"] == pytest.approx(1.0)
    assert run("timestamp_tolerance", "12.9", 12.0)[1]            # default tol 1.0
    with pytest.raises(InvalidAnswer):
        run("timestamp_tolerance", "the end", 12.0)


# ---- interval_iou
@pytest.mark.parametrize("ans", ["2-4", "2 to 4", "[2, 4]", "2.0s - 4.0s", "0:02 – 0:04", "from 2 to 4 seconds", "4-2"])
def test_interval_formats(ans):
    s, c, d = run("interval_iou", ans, [2.0, 4.0])
    assert s == pytest.approx(1.0) and c and d["parsed"] == [2.0, 4.0]


def test_interval_iou_values():
    s, c, _ = run("interval_iou", "3-5", [2.0, 4.0])
    assert s == pytest.approx(1 / 3) and not c
    s, c, _ = run("interval_iou", "2-5", [2.0, 4.0])
    assert s == pytest.approx(2 / 3) and c
    assert run("interval_iou", "2-5", [2.0, 4.0], {"iou_threshold": 0.7})[1] is False
    assert run("interval_iou", "10-12", [2.0, 4.0])[0] == 0.0
    with pytest.raises(InvalidAnswer):
        run("interval_iou", "5", [2.0, 4.0])


# ---- set_match
def test_set_match():
    s, c, d = run("set_match", "Red; blue, GREEN", ["red", "green", "blue"])
    assert c and s == 1.0
    s, c, d = run("set_match", '["red", "blue"]', ["red", "green", "blue"])
    assert not c and d["precision"] == 1.0 and d["recall"] == pytest.approx(2 / 3) and s == pytest.approx(0.8)
    s, c, d = run("set_match", "red\nyellow", ["red", "green"])
    assert s == pytest.approx(0.5) and d["missing"] == ["green"] and d["extra"] == ["yellow"]
    assert run("set_match", "red, red, green", ["red", "green"])[1]            # duplicates collapse
    assert run("set_match", "purple", ["red"])[0] == 0.0
    assert run("set_match", "none", [])[1] and run("set_match", "[]", [])[1]
    assert run("set_match", "crimson, green", ["red", "green"], {"aliases": {"red": ["crimson"]}})[1]


def test_set_match_ordered():
    s, c, d = run("set_match", "a, b, c", ["a", "b", "c"], {"ordered": True})
    assert c and s == 1.0
    s, c, d = run("set_match", "a, c, b", ["a", "b", "c"], {"ordered": True})
    assert not c and s == pytest.approx(1 - 2 / 3)
    s, c, d = run("set_match", "a, b", ["a", "b", "c"], {"ordered": True})
    assert s == pytest.approx(2 / 3)


def test_parse_list():
    assert parse_list("a, b; c\nd") == ["a", "b", "c", "d"]
    assert parse_list('["x", 2]') == ["x", "2"]
    assert parse_list("甲、乙，丙") == ["甲", "乙", "丙"]


# ---- multiple_choice
CH = ["a red cat", "a blue dog", "A green bird", "none of these"]


@pytest.mark.parametrize("ans,letter", [("B", "B"), ("(B)", "B"), ("b", "B"), ("B. a blue dog", "B"), ("B) a blue dog", "B"),
                                        ("a blue dog", "B"), ("Option C", "C"), ("A green bird", "C"), ("D: none of these", "D"),
                                        ("[A]", "A"), ("B - a blue dog", "B")])
def test_multiple_choice_parse(ans, letter):
    s, c, d = run("multiple_choice", ans, letter, choices=CH)
    assert d["parsed"] == letter and c


@pytest.mark.parametrize("ans", ["E", "a purple fish", "A cat", "both A and B", ""])
def test_multiple_choice_invalid(ans):
    with pytest.raises(InvalidAnswer):
        run("multiple_choice", ans, "A", choices=CH)


def test_multiple_choice_wrong():
    assert run("multiple_choice", "C", "B", choices=CH)[1] is False


# ---- text_similarity
def test_text_similarity():
    s, c, _ = run("text_similarity", "The quick brown fox", "the quick brown fox!")
    assert s == 1.0 and c
    s, c, _ = run("text_similarity", "the quick brown fax", "the quick brown fox")
    assert 0.9 < s < 1.0 and c
    s, c, _ = run("text_similarity", "something else entirely", "the quick brown fox")
    assert s < 0.5 and not c
    assert run("text_similarity", "abcd", "abcf", {"threshold": 0.7})[1]
    assert not run("text_similarity", "abcd", "abcf", {"threshold": 0.8})[1]


# ---- dispatcher: statuses, abstention, manual, bounds
def test_score_prediction_statuses():
    i = inst("exact_integer", 3)
    assert score_prediction(i, pred("blah\nFINAL ANSWER: 3")).correct is True
    s = score_prediction(i, pred("FINAL ANSWER: 4"))
    assert s.status == "ok" and s.score == 0.0 and s.correct is False
    s = score_prediction(i, pred("I think three"))
    assert s.status == "invalid_format" and s.score == 0.0
    s = score_prediction(i, pred("FINAL ANSWER: lots"))
    assert s.status == "invalid_format" and s.score == 0.0          # unparsable for the scorer type
    for st in ("unsupported_modality", "media_unavailable", "model_error", "timeout"):
        s = score_prediction(i, pred(None, st))
        assert s.status == st and s.score is None and s.correct is None
    s = score_prediction(i, pred("I can't help with that.", "refusal"))
    assert s.status == "refusal" and s.score == 0.0


def test_abstention():
    i = inst("exact_integer", 3, allow_abstain=True)
    s = score_prediction(i, pred("FINAL ANSWER: ABSTAIN"))
    assert s.status == "abstain" and s.score == 0.0 and s.correct is False
    j = inst("exact_integer", {"abstain_expected": True}, allow_abstain=True)
    s = score_prediction(j, pred("FINAL ANSWER: ABSTAIN"))
    assert s.status == "abstain" and s.score == 1.0 and s.correct is True
    s = score_prediction(j, pred("FINAL ANSWER: 3"))
    assert s.status == "ok" and s.score == 0.0 and s.correct is False


def test_manual_never_scored():
    i = inst("manual", {"value": "rubric text"})
    s = score_prediction(i, pred("FINAL ANSWER: a long essay"))
    assert s.score is None and s.correct is None and s.details["manual"] is True


def test_scores_bounded():
    for scorer, ans, gt, params in [("interval_iou", "0-100", [2.0, 4.0], {}), ("set_match", "a,b,c,d", ["a"], {}),
                                    ("text_similarity", "zzzzzzzzzzzz", "a", {}), ("set_match", "x,y", ["a", "b"], {"ordered": True})]:
        s = run(scorer, ans, gt, params)[0]
        assert 0.0 <= s <= 1.0


def test_check_ground_truth():
    assert check_ground_truth(inst("exact_integer", 3)) is None
    assert check_ground_truth(inst("exact_integer", "three")) is not None
    assert check_ground_truth(inst("numeric_tolerance", "x")) is not None
    assert check_ground_truth(inst("interval_iou", [4.0, 2.0])) is None        # order-tolerant
    assert check_ground_truth(inst("interval_iou", [2.0])) is not None
    assert check_ground_truth(inst("interval_iou", [2.0, 2.0])) is not None
    assert check_ground_truth(inst("set_match", "a,b")) is not None
    assert check_ground_truth(inst("multiple_choice", "E", choices=["x", "y"])) is not None
    assert check_ground_truth(inst("multiple_choice", "B", choices=["x", "y"])) is None
    assert check_ground_truth(inst("multiple_choice", "B")) is not None        # no choices
    assert check_ground_truth(inst("exact_string", {"abstain_expected": True})) is not None   # allow_abstain False
    assert check_ground_truth(inst("exact_string", {"abstain_expected": True}, allow_abstain=True)) is None
    assert check_ground_truth(inst("exact_string", {"answer": "x"})) is not None              # no "value"
    assert check_ground_truth(inst("timestamp_tolerance", "0:12")) is None
    assert check_ground_truth(inst("manual", {})) is None


def test_first_number():
    assert first_number("−5") == -5 and first_number("12 apples and 3 pears") == 12


# ---- harness audit 2026-12-20: `#` is part of a token (note names), accidentals are normalised
def test_sharp_sign_is_not_stripped_as_punctuation():
    assert normalize_text("C#") == "c#" and normalize_text("C") == "c"
    assert not run("exact_string", "C", "C#")[1]                         # used to match: "#" became a space
    assert run("exact_string", "C#", "C#")[1] and run("exact_string", "D♯", "D#")[1]
    assert run("exact_string", "Bb", "B♭")[1]
    assert run("exact_string", "D", "D sharp", {"aliases": ["D#", "D♯"]})[1] is False
    assert run("exact_string", "D#", "D sharp", {"aliases": ["D#", "D♯"]})[1]
    assert normalize_text("Yp#4839") == "yp#4839" and normalize_text("#7") == "7" and normalize_text("item #3") == "item 3"
