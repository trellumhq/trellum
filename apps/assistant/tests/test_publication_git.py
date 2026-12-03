"""Exact Git serialization without executing source or contacting GitHub."""
import copy
import subprocess

import pytest

from apps.assistant import publication_git as git
from apps.assistant.remote_verify_http import Refused

FILES = [{'path': 'reports/fresh/generator.py', 'content': '# café\r\n'},
         {'path': 'reports/fresh/report.yaml', 'content': 'slug: fresh\n'}]


def listing(entries):
    return {'sha': git.tree_oid(entries), 'truncated': False,
            'tree': [{'path': n, 'type': v[0], 'mode': v[1], 'sha': v[2]} for n, v in entries.items()]}


def base():
    reports = listing({'other': ('tree', '040000', 'd'*40)})
    root = listing({'reports': ('tree', '040000', reports['sha']),
        'README.md': ('blob', '100644', 'e'*40), 'script': ('blob', '100755', 'f'*40),
        'link': ('blob', '120000', '1'*40), 'module': ('commit', '160000', '2'*40)})
    return root, reports


def test_exact_bytes_preserve_unrelated_entries():
    root, reports = base()
    before = copy.deepcopy((root, reports, FILES))
    result, added = git.resulting_tree(root, reports, FILES, 'fresh')
    assert (root, reports, FILES) == before
    assert len(result) == 40 and result != root['sha']
    assert added == git.additions(FILES, 'fresh')
    assert git.object_oid('blob', b'') == 'e69de29bb2d1d6434b8b29ae775ad8c2e48c5391'
    assert git.tree_oid({}) == '4b825dc642cb6eb9a060e54bf8d69288fbee4904'
    changed = copy.deepcopy(FILES)
    changed[0]['content'] = '# café\n'
    assert git.resulting_tree(root, reports, changed, 'fresh')[0] != result


@pytest.mark.parametrize('change', ['truncated', 'omitted', 'oid', 'case', 'mode', 'collision', 'unicode', 'path', 'prefix'])
def test_unsafe_or_incomplete_layout_refuses(change):
    root, reports = base()
    files = copy.deepcopy(FILES)
    if change == 'truncated': root['truncated'] = True
    elif change == 'omitted': root['tree'].pop()
    elif change == 'oid': root['sha'] = '0'*40
    elif change == 'case': root['tree'].append(dict(root['tree'][0], path='Reports'))
    elif change == 'mode': root['tree'][0]['mode'] = '100644'
    elif change == 'collision':
        reports = listing({'fresh': ('tree', '040000', 'd'*40)})
        root = listing({'reports': ('tree', '040000', reports['sha'])})
    elif change == 'unicode': files[0]['content'] = '\ud800'
    elif change == 'path': files[0]['path'] = 'reports/fresh/../generator.py'
    else: files.append({'path': 'reports/fresh/generator.py/x.py', 'content': ''})
    with pytest.raises(Refused): git.resulting_tree(root, reports, files, 'fresh')


@pytest.mark.heavy
def test_real_git_hash_object_tree_serialization(tmp_path):
    # Fixed local Git only, no hooks, repository credentials, network or source IO.
    entries = {'foo.bar': ('blob', '100644', 'a'*40), 'foo': ('tree', '040000', 'b'*40),
               'foo0': ('blob', '100755', 'c'*40), 'submodule': ('commit', '160000', 'd'*40)}
    ordered = sorted(entries, key=lambda n: n.encode() + (b'/' if entries[n][0] == 'tree' else b''))
    raw = b''.join(entries[n][1].lstrip('0').encode() + b' ' + n.encode() + b'\0'
                   + bytes.fromhex(entries[n][2]) for n in ordered)
    completed = subprocess.run(['git', 'hash-object', '-t', 'tree', '--stdin'], input=raw,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=5,
        cwd=tmp_path, env={'PATH': '/usr/bin:/bin', 'GIT_CONFIG_NOSYSTEM': '1'})
    assert completed.stdout.decode().strip() == git.tree_oid(entries)


def test_new_reports_tree_and_nested_source_layout():
    root = listing({'README': ('blob','100644','a'*40)})
    files = FILES + [{'path':'reports/fresh/helpers/nested.py','content':'# source only\n'}]
    result, approved = git.resulting_tree(root, None, files, 'fresh')
    assert len(result)==40 and len(approved)==3
    files.append({'path':'reports/fresh/Helpers/other.py','content':''})
    with pytest.raises(Refused): git.resulting_tree(root, None, files, 'fresh')
