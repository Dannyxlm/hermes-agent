"""Files/Images coverage: cards, creation-cued paths and safe profile roots.

Real files on disk, the real index and the real HTTP routes. A path cut out of prose
or program output counts only for a regular, contained, no-follow file that exists.
"""
import json
import sqlite3

import pytest

from plugins.cloudseed_mobile import deliverables as d, deliverables_index as ix
from tests.plugins.test_cloudseed_mobile import client as _client, P
from tests.plugins.cloudseed_mobile.test_workspace_files import setup_root

client = _client


def seed(home, root, messages, **session):
    with sqlite3.connect(home / 'state.db') as db:
        db.execute('CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,title TEXT,cwd TEXT,parent_session_id TEXT,'
                   'end_reason TEXT,archived INTEGER,source TEXT,model_config TEXT)')
        db.execute('CREATE TABLE IF NOT EXISTS messages(id INTEGER PRIMARY KEY,session_id TEXT,role TEXT,content TEXT,'
                   'timestamp REAL,tool_calls TEXT,tool_call_id TEXT,tool_name TEXT,active INTEGER,message_uid TEXT)')
        sid = session.pop('id', 's')
        db.execute('INSERT INTO sessions(id,title,cwd,archived) VALUES(?,?,?,0)', (sid, 'Synthetic', str(root)))
        for key, value in session.items():
            db.execute(f'UPDATE sessions SET {key}=? WHERE id=?', (value, sid))
        start = db.execute('SELECT coalesce(max(id),0) FROM messages').fetchone()[0] + 1
        for i, message in enumerate(messages, start):
            calls = message.get('tool_calls')
            db.execute('INSERT INTO messages VALUES(?,?,?,?,?,?,?,?,1,?)',
                       (i, sid, message.get('role', 'tool'), message.get('content'), 100.0 + i,
                        json.dumps(calls) if calls else None, message.get('tool_call_id'),
                        message.get('tool_name'), f'{sid}-m{i}'))


def built(home, root, wid):
    index = ix.DeliverablesIndex(home, 'default', [{'id': wid, 'root_path': str(root), 'name': 'Fixture'}])
    for _ in range(10):
        index.refresh(max_sessions=100)
        if not index.snapshot()['refresh_pending']:
            break
    return index


def recent(index, **kwargs):
    return {(r['relative_path'], r['action']) for r in index.query(**kwargs)['items']}


def png(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b'\x89PNG\r\n\x1a\n' + path.name.encode())
    return path


def card_call(call_id, card):
    return {'role': 'assistant', 'content': '', 'tool_calls': [
        {'id': call_id, 'type': 'function', 'function': {'name': 'show_card', 'arguments': json.dumps(card)}}]}


def card_result(call_id, ok=True):
    body = {'ok': True, 'card_id': 'c-' + call_id, 'alt': 'card'} if ok else {'ok': False, 'error': 'card refused'}
    return {'role': 'tool', 'tool_name': 'show_card', 'tool_call_id': call_id, 'content': json.dumps(body)}


def test_show_card_gallery_document_and_compose_files_are_delivered(client):
    c, home = client
    root, wid = setup_root(c, home)
    tiles = [png(root / f'brand/assets/tile-{i}.png') for i in range(2)]
    hero = png(root / 'brand/hero.png')
    block = png(root / 'brand/block.png')
    doc = root / 'reports/q3.pdf'; doc.parent.mkdir(); doc.write_bytes(b'%PDF synthetic')
    refused = png(root / 'brand/refused.png')
    seed(home, root, [
        card_call('g', {'kind': 'gallery', 'title': 'Tiles', 'data': {'images': [{'file': str(p)} for p in tiles]}}),
        card_result('g'),
        card_call('d', {'kind': 'document', 'title': 'Q3', 'data': {'file': str(doc)}}),
        card_result('d'),
        card_call('h', {'kind': 'compose', 'title': 'Brand', 'data': {
            'hero': {'type': 'image', 'file': str(hero)},
            'blocks': [{'type': 'text', 'text': 'x'}, {'type': 'image', 'file': str(block)}]}}),
        card_result('h'),
        card_call('x', {'kind': 'gallery', 'title': 'Refused', 'data': {'images': [{'file': str(refused)}]}}),
        card_result('x', ok=False),
        card_call('p', {'kind': 'gallery', 'title': 'Unanswered', 'data': {'images': [{'file': str(root / 'brand/pending.png')}]}}),
    ])
    index = built(home, root, wid)
    expected = {(p, 'delivered') for p in ['brand/assets/tile-0.png', 'brand/assets/tile-1.png', 'brand/hero.png',
                                           'brand/block.png', 'reports/q3.pdf']}
    assert recent(index) == expected
    assert {r['relative_path'] for r in index.query(media_type='image')['items']} == {p for p, _ in expected} - {'reports/q3.pdf'}
    history = {r['relative_path']: r['action'] for r in index.query(session_id='s')['items']}
    assert history['brand/refused.png'] == 'write_failed' and history['brand/pending.png'] == 'pending'
    assert all(r['provenance'] == 'tool:show_card' for r in index.query()['items'])


@pytest.mark.parametrize('tool', ['execute_code', 'browser_exec', 'terminal', 'delegate_task', 'custom_qa_tool'])
def test_cued_tool_output_outside_outputs_is_created_and_recent(client, tool):
    c, home = client
    root, wid = setup_root(c, home)
    shot = png(root / 'accounts/acme/artifacts/screenshots/home page.png')
    report = root / 'ops/qa/report.html'; report.parent.mkdir(parents=True); report.write_text('<html></html>')
    payload = {'status': 'success', 'output': f'Screenshot saved to "{shot}"\nWrote {report}\n'
                                              f'Saved to {root}/ops/qa/missing.png\nread {root}/ops/qa/report.html'}
    seed(home, root, [{'tool_name': tool, 'content': json.dumps(payload)}])
    index = built(home, root, wid)
    assert recent(index) == {('accounts/acme/artifacts/screenshots/home page.png', 'created'), ('ops/qa/report.html', 'created')}
    rows = index.query(session_id='s')['items']
    assert {r['relative_path'] for r in rows} == {'accounts/acme/artifacts/screenshots/home page.png', 'ops/qa/report.html'}
    assert {r['provenance'] for r in rows} == {'tool_path:' + tool}


@pytest.mark.parametrize('tool', ['read_file', 'search_files', 'web_extract', 'session_search', 'skill_view', 'browser_snapshot', ''])
def test_content_readers_never_turn_cued_text_into_files(client, tool):
    c, home = client
    root, wid = setup_root(c, home)
    shot = png(root / 'qa/shot.png')
    seed(home, root, [{'tool_name': tool or None, 'content': f'Saved screenshot to {shot}\n'}])
    assert built(home, root, wid).query(session_id='s')['items'] == []


def test_strong_result_key_names_one_made_file(client):
    c, home = client
    root, wid = setup_root(c, home)
    shot = png(root / 'qa/strong.png')
    seed(home, root, [{'tool_name': 'browser_exec', 'content': json.dumps({'screenshot_path': str(shot), 'path': str(root / 'qa/other.png')})}])
    assert recent(built(home, root, wid)) == {('qa/strong.png', 'created')}


def test_assistant_prose_paths_cued_shown_and_ignored(client):
    c, home = client
    root, wid = setup_root(c, home)
    shown = png(root / 'accounts/acme/qa/after.png')
    deck = root / 'decks/pitch.pdf'; deck.parent.mkdir(); deck.write_bytes(b'%PDF')
    notes = root / 'notes/summary.md'; notes.parent.mkdir(); notes.write_text('# notes')
    page = root / 'site/index.html'; page.parent.mkdir(); page.write_text('<html></html>')
    fenced = png(root / 'examples/fenced.png')
    url_tail = png(root / 'cdn/x.png')
    text = (f'Here is the comparison: `{shown}`\nThe deck is at {deck}.\nI wrote the notes to {notes}\n'
            f'I looked at {page} for context.\n```\n{fenced}\n```\nhttps://example.com{root}/cdn/x.png\n'
            f'Saved to {root}/ghost.png and MEDIA: {root}/never-media.png')
    assert url_tail.exists()
    seed(home, root, [{'role': 'assistant', 'content': text}])
    index = built(home, root, wid)
    assert recent(index) == {('accounts/acme/qa/after.png', 'delivered'), ('decks/pitch.pdf', 'delivered'),
                             ('notes/summary.md', 'created')}
    assert {r['relative_path'] for r in index.query(session_id='s')['items']} >= {'accounts/acme/qa/after.png', 'decks/pitch.pdf', 'notes/summary.md'}
    history = {r['relative_path'] for r in index.query(session_id='s')['items']}
    assert not history & {'site/index.html', 'examples/fenced.png', 'cdn/x.png', 'ghost.png'}


def test_raw_source_writes_stay_out_of_recent_but_made_images_join(client):
    c, home = client
    root, wid = setup_root(c, home)
    (root / 'src').mkdir(); (root / 'src/index.html').write_text('<html></html>')
    (root / 'docs').mkdir(); (root / 'docs/README.md').write_text('# readme')
    (root / 'src/icon.svg').write_text('<svg/>')
    (root / 'src/app.py').write_text('x = 1\n')
    png(root / 'src/logo.png')
    calls = [
        {'id': 'w0', 'function': {'name': 'write_file', 'arguments': json.dumps({'path': 'src/index.html'})}},
        {'id': 'w1', 'function': {'name': 'write_file', 'arguments': json.dumps({'path': 'src/logo.png'})}},
        {'id': 'p0', 'function': {'name': 'patch', 'arguments': json.dumps({'path': str(root / 'docs/README.md')})}},
        {'id': 'p1', 'function': {'name': 'patch', 'arguments': json.dumps({'path': str(root / 'src/index.html')})}},
        {'id': 'p2', 'function': {'name': 'patch', 'arguments': json.dumps({'path': str(root / 'src/icon.svg')})}},
        {'id': 'p3', 'function': {'name': 'patch', 'arguments': json.dumps({'path': str(root / 'src/app.py')})}},
    ]
    # Real patch/write_file tool results carry files_modified; none of those source edits
    # may flip edited->created or leak HTML/Markdown/SVG into default Recent.
    seed(home, root, [
        {'role': 'assistant', 'content': '', 'tool_calls': calls},
        {'role': 'tool', 'tool_name': 'write_file', 'tool_call_id': 'w0',
         'content': json.dumps({'verified': True, 'files_modified': [str(root / 'src/index.html')]})},
        {'role': 'tool', 'tool_name': 'write_file', 'tool_call_id': 'w1',
         'content': json.dumps({'verified': True, 'files_modified': [str(root / 'src/logo.png')]})},
        {'role': 'tool', 'tool_name': 'patch', 'tool_call_id': 'p0',
         'content': json.dumps({'success': True, 'files_modified': [str(root / 'docs/README.md')]})},
        {'role': 'tool', 'tool_name': 'patch', 'tool_call_id': 'p1',
         'content': json.dumps({'success': True, 'files_modified': [str(root / 'src/index.html')]})},
        {'role': 'tool', 'tool_name': 'patch', 'tool_call_id': 'p2',
         'content': json.dumps({'success': True, 'files_modified': [str(root / 'src/icon.svg')]})},
        {'role': 'tool', 'tool_name': 'patch', 'tool_call_id': 'p3',
         'content': json.dumps({'success': True, 'files_modified': [str(root / 'src/app.py')]})},
        # External content readers must not plant created rows from quoted text.
        {'role': 'tool', 'tool_name': 'dbrain_search', 'content': f'Saved to {root}/docs/README.md'},
        {'role': 'tool', 'tool_name': 'mcp__agentmail__get_thread', 'content': f'Saved to {root}/src/index.html'},
    ])
    idx = built(home, root, wid)
    assert recent(idx) == {('src/logo.png', 'created')}
    by_path = {r['relative_path']: r['action'] for r in idx.query(session_id='s')['items']}
    assert by_path['docs/README.md'] == 'edited'
    assert by_path['src/icon.svg'] == 'edited'
    assert by_path['src/app.py'] == 'edited'


@pytest.mark.platforms('posix')
def test_heuristic_paths_keep_symlink_secret_and_private_floors(client):
    c, home = client
    root, wid = setup_root(c, home)
    outside = home / 'outside'; outside.mkdir(); png(outside / 'leak.png')
    (root / 'link.png').symlink_to(outside / 'leak.png')
    (root / 'escape').symlink_to(outside, target_is_directory=True)
    png(root / '.ssh/id.png')
    private = png(root / 'outputs/private/secret.png')
    text = (f'Saved {root}/link.png\nSaved {root}/escape/leak.png\nSaved {root}/.ssh/id.png\n'
            f'Saved {private}\nSaved {home}/state.db.png\n')
    seed(home, root, [{'tool_name': 'execute_code', 'content': text}])
    index = built(home, root, wid)
    assert index.query()['items'] == []
    revealed = index.query(reveal=True)['items']
    assert [(r['relative_path'], r['private']) for r in revealed] == [('outputs/private/secret.png', True)]
    with pytest.raises(Exception) as exc:
        index.file_target(revealed[0]['id'])
    assert getattr(exc.value, 'status_code', None) == 403


def test_subagent_output_reaches_recent_through_the_parent_report_only(client):
    c, home = client
    root, wid = setup_root(c, home)
    shot = png(root / 'ops/qa/child.png')
    seed(home, root, [{'role': 'assistant', 'content': f'Saved screenshot to {shot}'}],
         id='child', parent_session_id='s', source='subagent')
    assert recent(built(home, root, wid)) == set()
    seed(home, root, [{'tool_name': 'delegate_task', 'content': json.dumps(
        {'results': [{'status': 'completed', 'summary': f'Captured the page. Screenshot saved to {shot}'}]})}])
    index = built(home, root, wid)
    rows = index.query()['items']
    assert [(r['relative_path'], r['stored_session_id']) for r in rows] == [('ops/qa/child.png', 's')]
    assert not rows[0].get('subagent')


def test_scan_version_bump_rebuilds_cards_with_unchanged_source(client, monkeypatch):
    c, home = client
    root, wid = setup_root(c, home)
    tile = png(root / 'brand/tile.png')
    seed(home, root, [card_call('g', {'kind': 'gallery', 'title': 'T', 'data': {'images': [{'file': str(tile)}]}}),
                      card_result('g')])
    with monkeypatch.context() as m:
        m.setattr(ix, 'project', lambda *args, **kwargs: [])
        index = built(home, root, wid)
    with sqlite3.connect(index.path) as db:
        db.execute("UPDATE meta SET value='7' WHERE key='scan_version'")
    before = (home / 'state.db').read_bytes()
    assert index.query()['items'] == [] and index.query()['coverage']['refresh_pending']
    index.refresh()
    assert recent(index) == {('brand/tile.png', 'delivered')}
    assert (home / 'state.db').read_bytes() == before


def test_extractor_grammar_is_bounded_and_anchored():
    text = '\n'.join(f'Saved /w/{i}.png' for i in range(d.MAX_PATH_CANDIDATES + 10))
    assert len(list(d.artifact_paths(text))) == d.MAX_PATH_CANDIDATES
    found = list(d.artifact_paths('see https://x.com/a.png, outputs/b.png, ~/c.png, /d/e.png.bak, MEDIA:/f.png, '
                                  'MEDIA: /g.png and created "/h/my file.pdf"; wrote /i/j.png.'))
    assert found == [('/h/my file.pdf', True), ('/i/j.png', True)]
    assert list(d.assistant_artifacts('```\nSaved /a/b.png\n```\n/c/d.png and /e/f.html')) == [('/c/d.png', 'delivered')]


# Profile-owned synthetic roots.

def grants(c, profile='default'):
    response = c.get(P + '/workspaces', params={'profile': profile})
    assert response.status_code == 200, response.text
    return {w['name']: w for w in response.json()['items']}


def test_attachment_artifact_and_generated_job_roots_are_profile_owned(client):
    c, home = client
    png(home / 'attachments/upload.png')
    (home / 'attachments/brief.pages').write_bytes(b'owner upload')
    png(home / 'artifacts/qa/shot.png')
    (home / 'artifacts/kajabi-oauth-rotation-proof.json').write_text('{"token":"x"}')
    (home / 'artifacts/build.py').write_text('print(1)')
    png(home / 'cache/generated/images/gen.png')
    png(home / 'cache/generated/poster-job/poster.png')
    (home / 'cache/generated/poster-job/prompt.json').write_text('{}')
    (home / 'cache/generated/linked').symlink_to(home / 'artifacts', target_is_directory=True)
    roots = grants(c)
    assert {name: w['root_path'] for name, w in roots.items()} == {
        'Generated': str(home / 'cache/generated/images'), 'Attachments': str(home / 'attachments'),
        'Artifacts': str(home / 'artifacts'), 'Generated · poster-job': str(home / 'cache/generated/poster-job')}
    assert all(w['generated'] for w in roots.values())

    def download(name, path):
        return c.get(P + '/workspace-files/download', params={'profile': 'default', 'workspace_id': roots[name]['id'], 'path': path})
    assert download('Attachments', 'brief.pages').content == b'owner upload'
    assert download('Artifacts', 'qa/shot.png').status_code == 200
    assert download('Generated · poster-job', 'poster.png').status_code == 200
    for name, path in [('Artifacts', 'kajabi-oauth-rotation-proof.json'), ('Artifacts', 'build.py'),
                       ('Generated · poster-job', 'prompt.json'), ('Artifacts', '../config.yaml'),
                       ('Attachments', '../state.db')]:
        for route in ('read', 'download', 'stream'):
            assert c.get(P + '/workspace-files/' + route, params={'profile': 'default', 'workspace_id': roots[name]['id'],
                                                                 'path': path}).status_code in (400, 403, 404)
    listing = c.get(P + '/workspace-files', params={'profile': 'default', 'workspace_id': roots['Artifacts']['id'], 'path': ''}).json()
    assert {r['name'] for r in listing['items']} == {'qa'}
    other = home / 'profiles/b'; other.mkdir(parents=True); (other / 'config.yaml').write_text('{}')
    png(other / 'attachments/b.png')
    b_roots = grants(c, 'b')
    assert set(b_roots) == {'Attachments'} and b_roots['Attachments']['id'] != roots['Attachments']['id']
    assert c.get(P + '/workspace-files/download', params={'profile': 'b', 'workspace_id': roots['Attachments']['id'],
                                                          'path': 'upload.png'}).status_code == 404


@pytest.mark.platforms('posix')
def test_symlinked_synthetic_roots_grant_nothing(client):
    c, home = client
    outside = home.parent / ('outside-' + home.name); outside.mkdir()
    png(outside / 'x.png')
    (home / 'attachments').symlink_to(outside, target_is_directory=True)
    (home / 'artifacts').symlink_to(outside, target_is_directory=True)
    (home / 'cache').mkdir()
    (home / 'cache/generated').symlink_to(outside, target_is_directory=True)
    assert grants(c) == {}


def test_user_attachment_and_generated_job_outputs_reach_the_index(client):
    c, home = client
    root, _wid = setup_root(c, home)
    upload = png(home / 'attachments/photo.png')
    poster = png(home / 'cache/generated/poster-job/poster.png')
    receipt = home / 'artifacts/receipt.json'; receipt.parent.mkdir(); receipt.write_text('{}')
    seed(home, root, [{'role': 'user', 'content': json.dumps([{'type': 'file', 'file': {'path': str(upload)}}])},
                      {'role': 'assistant', 'content': f'Rendered the poster: {poster}\nWrote {receipt}'}])
    from plugins.cloudseed_mobile.dashboard.plugin_api import deliverable_store
    index = deliverable_store('default', files_index=True)
    for _ in range(10):
        index.refresh(max_sessions=100)
        if not index.snapshot()['refresh_pending']:
            break
    names = {r['relative_path']: r for r in index.query(session_id='s')['items']}
    assert set(names) == {'photo.png', 'poster.png'}
    assert names['photo.png']['action'] == 'referenced' and names['poster.png']['action'] == 'created'
    assert {r['relative_path'] for r in index.query(media_type='image')['items']} == {'poster.png'}
