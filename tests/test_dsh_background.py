"""Window-scoped worker integration tests with a deterministic native provider."""
from types import SimpleNamespace

import pytest

from rivulet.integrations.dsh_worker import DshWorker, WorkerContext
from rivulet.integrations.dsh_lease import DesktopLease
from rivulet.stream.screen import ScreenFrame
from rivulet.integrations.cua_schema import CuaError, validate_action_params
from rivulet.integrations.dsh_background import BackgroundSessions


def test_owned_background_provider_recycles_helper_on_close(monkeypatch):
    created = []

    class Provider:
        def __init__(self, **options):
            self.options = options
            self.closed = False
            created.append(self)

        def close(self):
            self.closed = True

    monkeypatch.setattr('rivulet.vision.background.BackgroundDesktop', Provider)
    context = SimpleNamespace(owner='test')
    sessions = BackgroundSessions(context)
    provider = sessions.provider()
    assert provider.options == {'persistent_helper': True}
    sessions.close()
    assert provider.closed
    external = Provider()
    BackgroundSessions(context, desktop=external).close()
    assert not external.closed


class FakeDesktop:
    def __init__(self):
        self.calls = []
        self.next_status = 'VERIFIED'
        self.elements = [
            {'id': 'edit', 'name': 'Name', 'automation_id': 'name', 'role': 'Edit', 'enabled': True},
            {'id': 'save', 'name': 'Save', 'automation_id': 'save', 'role': 'Button', 'enabled': True},
            {'id': 'secret', 'name': 'Password', 'sensitive': True, 'enabled': True},
        ]

    def list_windows(self):
        return [self.select_window(42)]

    def select_window(self, hwnd):
        return {'hwnd': hwnd, 'pid': 7, 'process_started': 1, 'exe': 'sample.exe', 'title': 'Sample',
                'bounds': {'left': 0, 'top': 0, 'right': 100, 'bottom': 50}, 'dpi': 96}

    def observe(self, window, **_kwargs):
        frame = ScreenFrame(b'jpeg', 100, 50, 100, 50)
        return SimpleNamespace(frame=frame, window=window, elements=self.elements)

    def dispatch(self, window, action, args, *, observation, expectation, cancelled, return_observation):
        assert return_observation and observation and not cancelled()
        self.calls.append((action, dict(args), expectation))
        return {'status': self.next_status, 'route': 'uia', 'dispatched': True,
                '_observation': self.observe(window)}

    def check_expectation(self, observation, expectation, **_kwargs):
        return bool(expectation and expectation.get('window_title') == 'Sample')


@pytest.fixture
def worker(tmp_path):
    desktop = FakeDesktop()
    lease = DesktopLease(tmp_path / 'lease.json', physical_input_probe=lambda: None,
                         emergency_paused=lambda: False)
    approvals = []
    context = WorkerContext(background=True, background_desktop=desktop, path=tmp_path,
                            lease=lease, consent=lambda window, purpose: approvals.append(purpose) or True)
    return DshWorker(context), desktop, approvals


def request(worker, method, session='a', **params):
    return worker[0].handle_request({'type': 'request', 'request_id': 'r', 'method': method,
                                     'params': {**params, '_session_id': session}})


def select(worker, session='a'):
    assert request(worker, 'window', session, op='select', hwnd=42)['selected']
    return request(worker, 'action', session, action='observe')['observation']['token']


def test_selection_scoping_and_compact_observation(worker):
    token = select(worker)
    assert worker[2] == ['control']
    other = request(worker, 'action', 'b', action='observe')
    assert other['code'] == 'NO_DESKTOP'
    obs = request(worker, 'action', action='observe')['observation']
    assert 'image' not in obs and [e['id'] for e in obs['ui_elements']] == ['edit', 'save']
    bad = request(worker, 'action', action='set_value', observation_token=token,
                  element_id='edit', value='private')
    assert bad['code'] == 'STALE_OBSERVATION'


def test_batch_uses_post_observation_and_stops_on_uncertainty(worker):
    token = select(worker)
    steps = [
        {'action': 'set_value', 'semantic_target': {'automation_id': 'name'},
         'value': '私密', 'expectation': {'value_matches': '私密'}},
        {'action': 'invoke', 'semantic_target': {'automation_id': 'save'},
         'expectation': {'window_title': 'Sample'}},
    ]
    result = request(worker, 'action', action='batch', observation_token=token, steps=steps)
    assert result['status'] == 'VERIFIED'
    assert len(worker[1].calls) == 2
    assert worker[1].calls[0][2]['element_id'] == 'edit'
    journal = worker[0].context.state.load('a')
    assert '私密' not in str(journal)
    assert len(journal['verified_steps']) == 2
    token = result['observation']['token']
    worker[1].next_status = 'UNKNOWN'
    result = request(worker, 'action', action='batch', observation_token=token, steps=steps)
    assert result['status'] == 'UNKNOWN' and len(worker[1].calls) == 3


def test_uncertain_action_blocks_other_input_until_verified(worker):
    token = select(worker)
    worker[1].next_status = 'UNKNOWN'
    first = request(worker, 'action', action='invoke', action_id='first', observation_token=token,
                    element_id='save')
    assert first['status'] == 'UNKNOWN'
    second = request(worker, 'action', action='invoke', action_id='second',
                     observation_token=first['observation']['token'], element_id='save')
    assert second['code'] == 'BLOCKED_POLICY'
    request(worker, 'lease', op='release')
    other_token = select(worker, 'b')
    other = request(worker, 'action', 'b', action='invoke', observation_token=other_token, element_id='save')
    assert other['code'] == 'BLOCKED_POLICY'
    checked = request(worker, 'action', action='verify', previous_action_id='first',
                      expectation={'window_title': 'Sample'})
    assert checked['status'] == 'VERIFIED'
    worker[1].next_status = 'VERIFIED'
    result = request(worker, 'action', action='invoke', action_id='third',
                     observation_token=checked['observation']['token'], element_id='save')
    assert result['status'] == 'VERIFIED'
    duplicate = request(worker, 'action', action='invoke', action_id='first',
                        observation_token=result['observation']['token'], element_id='save')
    assert duplicate['code'] == 'BLOCKED_POLICY'


def test_host_owned_options_and_recording_event_injection_are_rejected(worker):
    assert request(worker, 'state', op='update', pending_actions=[])['code'] == 'BLOCKED_POLICY'
    assert request(worker, 'skill', op='list', base_dir='C:/other')['code'] == 'BLOCKED_POLICY'
    assert request(worker, 'ring', op='start')['code'] == 'BLOCKED_POLICY'
    assert request(worker, 'teach', op='record_event', event={})['code'] == 'BLOCKED_POLICY'
    assert request(worker, 'lease', op='acquire', ttl_s=1000)['code'] == 'INVALID_PARAMETERS'


def test_invalid_batch_never_dispatches(worker):
    token = select(worker)
    result = request(worker, 'action', action='batch', observation_token=token, steps=[
        {'action': 'invoke', 'semantic_target': {'name': 'Save'}, 'expectation': {'window_title': 'Sample'}},
        {'action': 'key', 'semantic_target': {'name': 'Save'}, 'expectation': {'window_title': 'Sample'}},
    ])
    assert result['code'] == 'INVALID_PARAMETERS' and not worker[1].calls


def test_resolve_by_oracle_clears_unknown_pending_without_replay(worker):
    token = select(worker)
    worker[1].next_status = 'UNKNOWN'
    first = request(worker, 'action', action='invoke', action_id='oracle-1',
                    observation_token=token, element_id='save')
    assert first['status'] == 'UNKNOWN'
    sessions = worker[0].context.background_sessions
    assert sessions.resolve_by_oracle('a', 'oracle-1', source='independent_oracle') is True
    assert sessions.resolve_by_oracle('a', 'oracle-1') is False
    worker[1].next_status = 'VERIFIED'
    checked = request(worker, 'action', action='verify',
                      expectation={'window_title': 'Sample'})
    second = request(worker, 'action', action='invoke', action_id='oracle-2',
                     observation_token=checked['observation']['token'], element_id='save')
    assert second['status'] == 'VERIFIED'
    assert [c[0] for c in worker[1].calls] == ['invoke', 'invoke']


def test_normalized_window_coordinates():
    frame = {'width': 101, 'height': 51, 'phys_width': 202, 'phys_height': 102}
    result = validate_action_params('click', {'x': 500, 'y': 1000, 'coord_space': 'norm1000'}, frame)
    assert result['args'] == {'x': 50, 'y': 50}
    with pytest.raises(CuaError):
        validate_action_params('click', {'x': 1001, 'y': 0, 'coord_space': 'norm1000'}, frame)
