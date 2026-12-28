import pytest

from rivulet.stream.actions import LineActionParser
from rivulet.stream.dsml import parse_dsml


def call(name, **params):
    fields = ''.join(f'<｜｜DSML｜｜ parameter name="{key}" string="false">{value}</｜｜DSML｜｜ parameter>'
                     for key, value in params.items())
    return f'<｜｜DSML｜｜ invoke name="{name}">{fields}</｜｜DSML｜｜ invoke>'


def block(*calls):
    return '<｜｜DSML｜｜ calls>\n' + '\n'.join(calls) + '\n</｜｜DSML｜｜ calls>'


def test_realistic_dsml_stream_is_buffered_until_complete():
    parser = LineActionParser()
    payload = block(call('move', x=185, y=220), call('click', x=185, y=220))
    actions = []
    for character in payload:
        actions.extend(parser.feed(character))
    actions.extend(parser.flush())
    assert [a.name for a in actions] == ['move', 'click']
    assert actions[1].args == {'x': 185, 'y': 220, 'button': 'left', 'clicks': 1}
    assert not parser.drain_errors()


@pytest.mark.parametrize('payload', [
    block(call('click', x=1, y=2), call('unknown', x=3)),
    block(call('click', x='nan', y=2)),
    block(call('click', x=-1, y=2)),
    '<｜｜DSML｜｜ calls>\n' + call('click', x=1, y=2),
    '<｜｜DSML｜｜ calls><!DOCTYPE x></｜｜DSML｜｜ calls>',
])
def test_invalid_or_incomplete_calls_never_execute(payload):
    parser = LineActionParser()
    assert parser.feed(payload) + parser.flush() == []
    assert parser.drain_errors()


def test_plain_dsl_still_works_after_dsml():
    parser = LineActionParser()
    actions = parser.feed(block(call('key', keys='ctrl+l')) + '\nkey enter\n')
    assert [(a.name, a.args['keys']) for a in actions] == [('key', 'ctrl+l'), ('key', 'enter')]
    assert not parser.drain_errors()


def test_text_is_not_interpreted_as_commands():
    actions = parse_dsml(block(call('type_text', text='hello &amp; goodbye')))
    assert actions[0].args == {'text': 'hello & goodbye'}
