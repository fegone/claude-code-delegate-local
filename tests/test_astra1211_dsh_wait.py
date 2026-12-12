import fcntl
import json
import shlex

import pytest

import delegate_state
import delegate_wait


@pytest.fixture
def watcher(tmp_path, monkeypatch):
    clock = [0]
    now = 10_000
    jid = 'dsh-stuck'
    file = tmp_path / 'jobs.test.json'
    monkeypatch.setenv('DELEGATE_DSH_STATE_DIR', str(tmp_path))
    monkeypatch.setenv('DELEGATE_WAIT_INTERVAL', '20000')
    monkeypatch.setattr(delegate_wait.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(delegate_wait.time, 'time', lambda: now + clock[0])
    monkeypatch.setattr(delegate_wait.time, 'sleep', lambda delay: clock.__setitem__(0, clock[0] + delay))

    def write(status, *, legacy=False):
        job = {'status': status, 'submitted_at': now, 'timeout_s': 1800}
        if status != 'queued':
            job['started_at'] = now
        file.write_text(json.dumps({
            'v': 1,
            'server': {} if legacy else {'saved_at': now + clock[0]},
            'jobs': {jid: job},
        }))

    with (tmp_path / 'owner.test.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield jid, clock, now, file, write


@pytest.mark.parametrize('legacy', [False, True])
def test_running_snapshot_expires_while_owner_is_alive(watcher, capsys, legacy):
    jid, clock, now, file, write = watcher
    write('running', legacy=legacy)
    original = file.read_bytes()

    assert delegate_wait.main(['--json', jid]) == 3
    assert clock[0] == 1800 + delegate_state.WATCH_GRACE_S
    report = json.loads(capsys.readouterr().out)
    assert report['status'] == 'stale'
    assert report['snapshot_status'] == 'running'
    assert report['owner']['alive'] is True
    assert report.get('snapshot_saved_at') == (None if legacy else now)
    assert file.read_bytes() == original


def test_terminal_snapshot_wins_at_deadline(watcher, monkeypatch, capsys):
    jid, clock, now, _, write = watcher
    write('running')

    def finish_during_sleep(delay):
        clock[0] += delay
        write('done')

    monkeypatch.setattr(delegate_wait.time, 'sleep', finish_during_sleep)
    assert delegate_wait.main(['--json', jid]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report['status'] == 'done'
    assert report['snapshot_saved_at'] == now + clock[0]


def test_generated_timeout_bounds_queued_snapshot(watcher, capsys):
    jid, clock, _, _, write = watcher
    write('queued')
    command = shlex.split(delegate_state.watch_fields([jid])['watch'])

    assert command == ['delegate-wait', '--timeout', str(delegate_state.WATCH_TIMEOUT_S), jid]
    assert delegate_wait.main(command[1:]) == 3
    assert clock[0] == delegate_state.WATCH_TIMEOUT_S
    captured = capsys.readouterr()
    assert captured.out == ''
    assert 'deadline reached' in captured.err
