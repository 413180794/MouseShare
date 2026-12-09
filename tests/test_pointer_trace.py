import json

from mouseshare.context_menu import diagnostics_request, parse_request
from mouseshare.pointer_trace import PointerTrace


def test_trace_is_opt_in_bounded_and_reports_loss(tmp_path):
    trace = PointerTrace(capacity=2, file_limit=1)
    trace.record('unused')
    trace.flush()
    assert not list(tmp_path.iterdir())
    trace.enable(tmp_path)
    trace.record('local_key', down=True, state='receiving')
    trace.record('post_mouse', x=100, y=200, drag=False)
    trace.flush()
    rows = [json.loads(line) for line in trace.path.read_text().splitlines()]
    assert rows[0] == {'event': 'trace_loss', 'count': 1}
    assert set(rows[1]) == {'event', 'wall_ms', 'mono_ns', 'down', 'state'}
    assert rows[2]['mono_ns'] >= rows[1]['mono_ns']
    trace.record('ring_visible', visible=False)
    trace.flush()
    assert trace.path.with_suffix('.previous.jsonl').exists()
    assert json.loads(trace.path.read_text())['event'] == 'ring_visible'


def test_counts_only_request_does_not_enable_pointer_trace():
    assert parse_request(diagnostics_request(True)) == dict(diagnostics=True)
    assert parse_request(diagnostics_request(True, pointer=True)) == dict(diagnostics=True, pointer=True)
