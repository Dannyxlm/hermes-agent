"""files.index admits cards and creation-cued artifacts through the public RPC."""
import json

from hermes_state import SessionDB
from tests.tui_gateway import test_files_index as file_tests

indexed = file_tests.indexed
mobile_home = file_tests.mobile_home
peer = file_tests.peer
result = file_tests.result


def test_cards_cued_tool_paths_and_private_floor_through_files_index(indexed):
    home, root, index, _wid = indexed
    shot = root / 'accounts/acme/screenshots/after.png'
    shot.parent.mkdir(parents=True)
    shot.write_bytes(b'\x89PNG\r\n\x1a\nshot')
    tile = root / 'brand/tile.png'
    tile.parent.mkdir()
    tile.write_bytes(b'\x89PNG\r\n\x1a\ntile')
    hidden = root / 'outputs/private/proof.png'
    hidden.write_bytes(b'\x89PNG\r\n\x1a\nprivate')
    card = {'kind': 'gallery', 'title': 'Brand', 'data': {'images': [{'file': str(tile)}]}}
    with SessionDB(db_path=home / 'state.db') as db:
        db.append_message('tip', 'assistant', '', tool_calls=[
            {'id': 'card-1', 'type': 'function', 'function': {'name': 'show_card', 'arguments': json.dumps(card)}}])
        db.append_message('tip', 'tool', json.dumps({'ok': True, 'card_id': 'c', 'alt': 'Brand'}),
                          tool_call_id='card-1', tool_name='show_card')
        db.append_message('tip', 'tool', json.dumps({'output': f'Screenshot saved to {shot}\nSaved {hidden}'}),
                          tool_name='execute_code')
    index.refresh(max_sessions=100)
    media = result(category='media')
    names = {r['display_name']: r for r in media['items']}
    assert {'after.png', 'tile.png'} <= set(names)
    assert 'proof.png' not in names and not any(r.get('private') for r in media['items'])
    assert names['tile.png']['occurrences'][0]['provenance'] == 'tool:show_card'
    assert names['after.png']['author_kind'] == 'agent'
    assert media['totals']['media'] == len(media['items'])
    # The delegate session's links still never leak into the owner's lists.
    assert 'https://example.com/delegate' not in {r['url'] for r in result('links.index')['items']}
