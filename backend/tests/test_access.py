import hashlib
import json
from dataclasses import replace

from app.services.permissions import NormalizedPermissionRequest, access_file, evaluate_permission, has_full_access


def test_grant_is_local_to_the_project_and_chat(tmp_path):
    home = tmp_path / 'profile'
    root = tmp_path / '论文'
    token = '9' * 64
    grant = access_file(home, root, 's1')
    grant.parent.mkdir(parents=True)
    assert not has_full_access(home, root, 's1', token)
    grant.write_text(json.dumps({'digest': hashlib.sha256(token.encode()).hexdigest()}))
    assert has_full_access(home, root, 's1', token)
    assert not has_full_access(home, root, 's1', None)
    assert not has_full_access(home, root, 's1', '0' * 64)
    assert not has_full_access(home, root, 's2', token)
    assert not has_full_access(home, tmp_path / 'other', 's1', token)
    grant.write_text('broken')
    assert not has_full_access(home, root, 's1', token)
    grant.unlink()
    assert not has_full_access(home, root, 's1', token)


def test_full_access_only_elevates_interactive_edit_operations(tmp_path):
    root = tmp_path / 'paper'
    cwd = root / '.paper-workbench/staging/turn_one'
    cwd.mkdir(parents=True)
    req = NormalizedPermissionRequest(
        workspace_id='w', session_id='s1', turn_id='turn_one', provider='agy',
        permission_mode='full-access', read_only=False, capability='execute',
        tool_name='run_command', cwd=cwd, command='Get-ChildItem -Name',
    )

    def check(**options):
        return evaluate_permission(replace(req, **options), orig_root_dir=root).disposition

    assert check() == 'allow'
    assert check(provider='codex', command='python build.py') == 'allow'
    assert check(capability='network') == 'allow'
    assert check(permission_mode='workspace-auto') == 'ask'
    assert check(permission_mode='strict-auto') == 'hard_deny'
    assert check(read_only=True, capability='edit') == 'hard_deny'
    assert check(read_only=True, command='python build.py') == 'hard_deny'
    assert check(only_permanent_allow=True) == 'hard_deny'
    assert check(capability='edit', raw_paths=(str(root / 'main.tex'),)) == 'hard_deny'
    assert check(capability='read', raw_paths=(str(cwd / '.env'),)) == 'hard_deny'
