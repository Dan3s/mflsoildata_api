"""The assistant's guide to the platform must stay true to the platform.

It is hand-written text, so these tests tie the facts that come from code (the template's required
columns, the sample types, the qualifier syntax, the limit acronyms) to what the guide says.
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from services import chat_guide, etl, gemini_chat


def test_the_service_uses_the_guide():
    assert gemini_chat.SYSTEM_INSTRUCTION is chat_guide.SYSTEM_INSTRUCTION
    assert chat_guide.GUIDE in chat_guide.SYSTEM_INSTRUCTION


def test_every_required_template_column_is_named_in_the_guide():
    for column_id in etl.REQUIRED_STRUCTURAL_IDS:
        label = etl.STRUCTURAL_BY_ID[column_id].label
        assert label in chat_guide.GUIDE, f"the guide does not name the required column '{label}'"


def test_the_location_rule_is_described():
    guide = chat_guide.GUIDE
    for column_id, group in ((c.id, c.required_one_of) for c in etl.STRUCTURAL_COLUMNS if c.required_one_of):
        assert group == "location"
    assert "Site Latitude" in guide and "Site Longitude" in guide and "Admin 1" in guide and "Admin 2" in guide


def test_the_sample_types_and_matrices_are_the_real_ones():
    for matrix in etl.MATRIX_ORDER:
        assert matrix in chat_guide.GUIDE


def test_the_qualifier_examples_in_the_guide_are_accepted_by_the_upload():
    for example in ("<LOQ", "<LCM", "<0.5"):
        assert example in chat_guide.GUIDE
        _value, _qualifier, ok = etl.parse_numeric(example)
        assert ok, f"the upload would reject the guide's own example {example}"
    assert etl.parse_numeric("NA") == (None, None, True)


def test_the_date_example_is_a_valid_date():
    assert "2024-03-15" in chat_guide.GUIDE
    assert etl.parse_date("2024-03-15")[1] is True


def test_it_tells_the_model_how_to_split_data_questions_from_usage_questions():
    rules = chat_guide.RULES
    assert "tools" in rules and "TEST" in rules and "guide" in rules
    assert "language" in rules


def test_the_guide_does_not_mention_the_old_name_or_gas_data():
    text = chat_guide.SYSTEM_INSTRUCTION.lower()
    for stale in ("mfl", "greenhouse", "ghg"):
        assert stale not in text
