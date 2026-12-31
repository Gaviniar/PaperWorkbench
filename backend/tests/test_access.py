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


def test_project_listing_reproduction_and_guardrails(tmp_path):
    from app.services.agents.acp_adapter import _normalize_acp_permission_request
    from app.services.agents.codex_adapter import _normalize_codex_permission_request
    root = tmp_path / '论文 paper'
    cwd = root / '.paper-workbench/staging/turn_current'
    cwd.mkdir(parents=True)
    wb = str(root) + ('\\\\' if root.drive else '//') + '.paper-workbench'
    cmd = (f'Get-ChildItem -Force "{wb}"; Write-Output "--- STAGING ---"; '
           f'Get-ChildItem -Force "{cwd}"; Write-Output "--- PARENT ---"; Get-ChildItem -Force "{root}"')

    def check(command, provider='agy', mode='full-access', **options):
        args = dict(cwd=cwd, read_only=False, permission_mode=mode)
        if provider == 'agy':
            tool = {'kind': 'execute', 'title': command, 'rawInput': {'CommandLine': command, 'Cwd': str(cwd)}}
            req, _ = _normalize_acp_permission_request(
                {'toolCall': tool, 'options': [{'kind': 'allow_once', 'optionId': 'once'}]}, **args)
        else:
            req = _normalize_codex_permission_request('item/commandExecution/requestApproval',
                                                      {'command': command, 'cwd': str(cwd)}, **args)
        return evaluate_permission(replace(req, **options), orig_root_dir=root)

    for provider in ['agy', 'codex']:
        assert check(cmd, provider).disposition == 'allow'
        assert check(cmd, provider, 'workspace-auto').disposition == 'ask'
        assert check(cmd, provider, 'strict-auto').disposition == 'hard_deny'
        assert check(cmd, provider, read_only=True).disposition == 'hard_deny'
        assert check(cmd, provider, only_permanent_allow=True).disposition == 'hard_deny'
        assert check(f"Get-ChildItem -LiteralPath '{root}' -Force", provider).disposition == 'allow'
        for unsafe in [
            cmd + '; Remove-Item main.tex', cmd + ' | Out-File other', cmd + ' > log',
            cmd + '; Write-Output "$(Get-Date)"', cmd + '; Write-Output “$(Get-Date)”',
            cmd.replace('-Force', '-Recurse'), cmd.replace('Get-ChildItem', 'Set-Content'),
            cmd.replace('Get-ChildItem', 'Remove-Item'), cmd + '; Get-Content .env',
            f'Get-ChildItem "{root / "main.tex"}"', f'Get-ChildItem "{root / "*"}"',
            f'Get-ChildItem "{cwd.parent / "turn_other"}"', f'Get-ChildItem "{root / ".env"}"',
        ]:
            assert check(unsafe, provider).disposition == 'hard_deny', unsafe
        failure = check(f'Set-Content "{root / "main.tex"}" bad', provider)
        assert failure.code == 'hard_redline_orig_root'
        assert '原稿' in failure.reason and 'hard_redline' not in failure.reason
        assert check(cmd, provider, raw_paths=(str(root / 'unexpected'),)).disposition == 'hard_deny'


def test_correction_is_bounded_and_respects_rejections():
    from app.services.permissions import PermissionRecovery
    recovery = PermissionRecovery()
    assert not recovery.follow_up([])
    recovery.declined('hard_redline_orig_root')
    assert '相对路径' in recovery.follow_up([' '])
    recovery.declined('hard_redline_orig_root')
    assert not recovery.follow_up([])
    for code in ['command_approval', 'project_listing', 'sensitive_secret_path', 'permanent_only_denied']:
        recovery = PermissionRecovery()
        recovery.declined(code)
        recovery.declined('hard_redline_orig_root')
        assert not recovery.follow_up([])
    recovery = PermissionRecovery()
    recovery.declined('stale_staging_path')
    assert not recovery.follow_up(['already answered'])
