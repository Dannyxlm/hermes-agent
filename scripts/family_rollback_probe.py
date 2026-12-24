"""Exercise a clean predecessor export against an additively migrated disposable store."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

#: Every stage opens the store as that release's own boot does.
PRELUDE = '''
import json, sqlite3, time
from pathlib import Path
from persistence.authority import runtime as rt
from persistence.conversation.sessions import NewSession, SessionQuery
from persistence_assembly import open_persistence, profile_scope

HOME = Path({home!r})
store = open_persistence(profile_scope(home=HOME))
sessions, admissions, runtime = store.sessions, store.admissions, store.runtime
epoch = runtime.begin_epoch(instance_id='probe')

def turn(request_id, principal_id='human', **payload):
    admissions.admit(epoch=epoch, principal_id=principal_id, session_id='thread', request_id=request_id,
                     payload={{'text': request_id, **payload}})
    return admissions.claim(epoch=epoch, session_id='thread')

def answer(claimed, text):
    admissions.settle(epoch=epoch, admission_id=claimed.admission_id, generation=claimed.generation, outcome='completed',
                      result={{'result': {{'final_response': text, 'messages': []}}, 'usage': {{}}}})
'''

PREDECESSOR_WRITES = '''
sessions.create(NewSession(session_id='predecessor', source='cli'))
assert len(sessions.list_sessions(SessionQuery())) == 1
'''

HEAD_WRITES = '''
sessions.record_launch(launch_id='probe', kind='lane', launcher_profile='default', launcher_session_id='predecessor',
                       child_profile='default')
sessions.create(NewSession(session_id='child', source='cli'))
sessions.bind_launch('probe', child_session_id='child')

# A thread that waits on a build, to be settled once it has reported.
sessions.create(NewSession(session_id='thread', source='cli'))
brief = turn('thread-send-1', finite=True)
assert sessions.arm_wait(dict(launch_id='process:p1', kind='process', launcher_profile='default',
                              launcher_session_id='thread', child_profile='default', title='just build',
                              backend_ref='p1'), root_admission_id=brief.admission_id, cap=8)
answer(brief, 'started')
runtime.mutate(epoch, principal_id='user', session_id='thread', request_id='settle', owner=None,
               expected_revision=sessions.get('thread').runtime_revision, command=rt.Sidebar(when_done=True))
assert sessions.get('thread').settle_after_run == 'wait:' + brief.admission_id
'''

PREDECESSOR_AFTER = '''
def thread():
    return sessions.get('thread')

assert {row.session.session_id for row in sessions.list_sessions(SessionQuery())} == {'predecessor', 'child', 'thread'}
assert thread().settle_after_run.startswith('wait:') and not thread().settled
assert store.maintenance.auto_settle_inactive_sessions(default_days=1, now=time.time() + 9 * 86400) != ()
assert not thread().settled
# The build's result runs as an ordinary turn, and settles nothing.
identity = json.dumps(['completion', 'p1', 1.0])
answer(turn(identity, 'automation:local:thread', local_automation_v1={'target': 'thread', 'identities': [identity]}), 'passed')
assert not thread().settled
# The next message brings the chat back to normal.
runtime.reopen_settled_on_submit('thread', principal_id='human', request_id='next')
assert thread().settle_after_run is None

sessions.create(NewSession(session_id='old-writer', source='cli'))
sessions.end('old-writer', 'agent_close')
assert sessions.get('old-writer').ended_at
sessions.delete('child', media_root=str(HOME / 'media'))
assert sessions.get('child') is None
'''

HEAD_AFTER = '''
assert sessions.get('child') is None and sessions.get('old-writer').ended_at
# The old release never closed the wait: it is still there for the reconciler, which ends it.
assert [wait.launch_id for wait in sessions.open_waits()] == ['process:p1']
assert sessions.release_wait('process:p1', 'lost') == 'thread'
sessions.finish_launch('probe', 'success')
with sqlite3.connect(HOME / 'state.db') as conn:
    assert dict(conn.execute('SELECT launch_id, terminal_cause FROM work_launches'))['probe'] == 'success'
'''


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-export', type=Path, required=True)
    parser.add_argument('--scratch', type=Path, required=True)
    args = parser.parse_args()
    scratch = args.scratch.resolve()
    home = scratch / 'home'
    if (home / 'state.db').exists():
        parser.error('probe requires a fresh disposable database')
    home.mkdir(parents=True, exist_ok=True)
    head = Path(__file__).resolve().parents[1]
    env = dict(os.environ, HERMES_HOME=str(home), HOME=str(scratch / 'user'), TMPDIR=str(scratch))
    env.pop('PYTHONPATH', None)
    snippets = [(args.base_export, PREDECESSOR_WRITES), (head, HEAD_WRITES),
                (args.base_export, PREDECESSOR_AFTER), (head, HEAD_AFTER)]
    for index, (tree, snippet) in enumerate(snippets, 1):
        code = PRELUDE.format(home=str(home)) + snippet + '\nstore.close()\n'
        subprocess.run([sys.executable, '-c', code], cwd=tree, env=env, check=True, timeout=60)
        print(json.dumps({'stage': index, 'binary': 'head' if tree == head else 'predecessor', 'ok': True}), flush=True)


if __name__ == '__main__':
    main()
