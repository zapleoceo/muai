import json

from brain_triage.prompts import TRIAGE_BATCH_PROMPT_HEADER, TRIAGE_PROMPT_TEMPLATE
from vera_shared.llm.prompt_json import prompt_json


def test_compact_input_preserves_nested_values_and_order():
    data = {"text": 'два  пробела "{}", 😀', "thread": [{"empty": None, "ok": False}]}
    rendered = prompt_json(data)
    assert json.loads(rendered) == data
    assert rendered.startswith('{"text":"два  пробела')
    assert len(rendered) < len(json.dumps(data, ensure_ascii=False))


def test_static_rules_and_schema_precede_variable_data():
    single = TRIAGE_PROMPT_TEMPLATE.format(source="SOURCE", account="a", occurred_at="t", content="{body}")
    batch = TRIAGE_BATCH_PROMPT_HEADER.format(n=2, events_block="EVENTS")
    for prompt, marker in [(single, "SOURCE"), (batch, "EVENTS")]:
        prefix = prompt.split(marker)[0]
        assert "Ready to Prod/Test" in prefix
        assert '"needs_action"' in prefix
        assert '"people_mentioned"' in prefix
    assert "{body}" in single
    assert '"results":[{"event_id"' in batch
