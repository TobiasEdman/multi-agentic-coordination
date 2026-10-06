from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict, replace
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading
import time
from pathlib import Path
import re

import pytest

from agentic_task.github_app import (
    BoundedGitHubSender, GITHUB_API_ORIGIN, HTTPResponse, PULL_RECHECK_PERMISSIONS,
    PullRecheckTarget, PullRecheckTransport,
)
from agentic_task.github_integration import GitHubError
from test_coordinator_comment import KEY, NOW, TOKEN, Sender as CommentSender, target as comment_target

MERGE = 'c' * 40
LABELS = '/repos/owner/repo/issues/41/labels'
LABEL = {'id': 7, 'node_id': 'LABEL_7', 'name': 'ci:recheck', 'archived_at': None}


def target():
    return PullRecheckTarget(**asdict(comment_target()))


class Sender(CommentSender):
    def __init__(self):
        super().__init__()
        self.repo['default_branch'] = 'main'
        self.installation = {'id': 23, 'app_id': 17, 'app_slug': 'coordinator', 'suspended_at': None}
        self.envelope['permissions'] = dict(PULL_RECHECK_PERMISSIONS)
        self.branch = {'name': 'main', 'protected': True, 'commit': {'sha': target().base_sha}}
        self.pr['merge_commit_sha'] = MERGE
        self.test_merge = {'sha': MERGE, 'parents': [
            {'sha': target().base_sha}, {'sha': target().head_sha}]}
        self.label = deepcopy(LABEL)
        self.labels = [{'id': 8, 'node_id': 'LABEL_8', 'name': 'keep-me'}]
        self.after_write = None
        self.label_reads = 0
        self.after_read = None

    def __call__(self, method, url, headers, body, timeout, max_response_bytes):
        path = url.removeprefix(GITHUB_API_ORIGIN)
        payload = json.loads(body) if body else None
        self.calls.append((method, path, payload))
        if path.startswith('/repos/') or path.startswith('/users/'):
            assert headers['Authorization'] == 'Bearer ' + TOKEN
        response = self.overrides.get((method, path))
        if isinstance(response, HTTPResponse):
            return response
        if (method, path) == ('POST', LABELS):
            assert payload == {'labels': ['ci:recheck']}
            self.labels.append(deepcopy(self.label))
        if (method, path) == ('DELETE', LABELS + '/ci%3Arecheck'):
            self.labels = [x for x in self.labels if x['name'] != 'ci:recheck']
        routes = {
            ('GET', '/app'): self.app,
            ('GET', '/app/installations/23'): self.installation,
            ('POST', '/app/installations/23/access_tokens'): self.envelope,
            ('GET', '/users/coordinator%5Bbot%5D'): self.bot,
            ('GET', '/repos/owner/repo'): self.repo,
            ('GET', '/repos/owner/repo/pulls/41'): self.pr,
            ('GET', '/repos/owner/repo/git/ref/heads/main'): self.ref,
            ('GET', '/repos/owner/repo/branches/main'): self.branch,
            ('GET', '/repos/owner/repo/git/commits/' + MERGE): self.test_merge,
            ('GET', '/repos/owner/repo/labels/ci%3Arecheck'): self.label,
            ('GET', LABELS + '?per_page=100'): self.labels,
            ('POST', LABELS): self.labels,
            ('DELETE', LABELS + '/ci%3Arecheck'): self.labels,
            ('DELETE', '/installation/token'): {},
        }
        value = self.overrides.get((method, path), routes[(method, path)])
        if isinstance(value, Exception):
            raise value
        data = value if isinstance(value, bytes) else json.dumps(value).encode()
        if self.after_write and (method, path) in [
            ('POST', LABELS), ('DELETE', LABELS + '/ci%3Arecheck'),
        ]:
            self.after_write(self, method)
        if (method, path) == ('GET', LABELS + '?per_page=100'):
            self.label_reads += 1
            if self.after_read:
                self.after_read(self)
        return HTTPResponse(200, {}, data, url)

    @property
    def writes(self):
        return [c for c in self.calls if c[0] in {'POST', 'DELETE'} and c[1].startswith(LABELS)]


def transport(sender):
    return PullRecheckTransport(target(), private_key_pem=KEY, sender=sender,
                                jwt_encoder=lambda *_: 'jwt-test', clock=lambda: NOW)


def test_exact_label_cycle_preserves_other_labels_and_never_claims_ci():
    sender = Sender()
    t = transport(sender)
    try:
        t.open_publisher()
        result = t.recheck()
    finally:
        t.close_publisher()
    assert sender.writes == [('POST', LABELS, {'labels': ['ci:recheck']}),
                             ('DELETE', LABELS + '/ci%3Arecheck', None)]
    assert sender.labels == [{'id': 8, 'node_id': 'LABEL_8', 'name': 'keep-me'}]
    assert result == {'pr_number': 41, 'head_sha': 'a' * 40, 'base_ref': 'main',
                      'base_sha': 'b' * 40, 'label': 'ci:recheck',
                      'label_cycle_observed': True, 'ci_execution_verified': False}
    assert sender.calls[2] == ('POST', '/app/installations/23/access_tokens', {
        'repository_ids': [123], 'permissions': {
            'contents': 'read', 'metadata': 'read', 'pull_requests': 'write'}})
    assert sender.calls[-1] == ('DELETE', '/installation/token', None)
    assert t.label_state == 'absent' and t.cleanup_state == 'completed'
    assert TOKEN not in json.dumps(result) and KEY.decode() not in json.dumps(result)


@pytest.mark.parametrize('subject,field,value', [
    ('app', 'id', 18), ('app', 'node_id', 'WRONG'), ('app', 'slug', 'wrong'),
    ('installation', 'id', 24), ('installation', 'app_id', 18),
    ('installation', 'app_slug', 'wrong'), ('installation', 'suspended_at', 'today'),
    ('bot', 'id', 30), ('bot', 'node_id', 'WRONG'), ('bot', 'login', 'wrong[bot]'),
    ('bot', 'type', 'User'), ('repo', 'id', 124), ('repo', 'node_id', 'WRONG'),
    ('repo', 'full_name', 'other/repo'), ('repo', 'default_branch', 'other'),
    ('pr', 'number', 42), ('pr', 'node_id', 'WRONG'), ('pr', 'state', 'closed'),
    ('pr', 'merged', True), ('pr', 'head', None), ('pr', 'base', {}),
    ('ref', 'ref', 'refs/heads/other'),
    ('ref', 'object', {'type': 'tag', 'sha': 'b' * 40}),
    ('ref', 'object', {'type': 'commit', 'sha': 'c' * 40}),
    ('branch', 'name', 'other'), ('branch', 'protected', 1),
    ('branch', 'commit', {'sha': 'c' * 40}),
    ('label', 'name', 'CI:RECHECK'), ('label', 'id', True),
    ('label', 'node_id', None), ('label', 'archived_at', 'today'),
])
def test_identity_tuple_protection_and_label_near_misses_never_write(subject, field, value):
    sender = Sender()
    getattr(sender, subject)[field] = value
    t = transport(sender)
    try:
        with pytest.raises(GitHubError):
            t.open_publisher()
            t.recheck()
        assert not sender.writes and not t.post_attempted
    finally:
        t.close_publisher()


@pytest.mark.parametrize('side,field,value', [
    ('head', 'sha', 'c' * 40), ('head', 'ref', 'other'),
    ('head', 'repo', {'id': 124, 'node_id': 'REPO_123'}),
    ('base', 'ref', 'other'), ('base', 'repo', {'id': 123, 'node_id': 'WRONG'}),
])
def test_fork_and_moved_tuple_never_write(side, field, value):
    sender = Sender()
    sender.pr[side][field] = value
    t = transport(sender)
    try:
        t.open_publisher()
        with pytest.raises(GitHubError):
            t.recheck()
        assert not sender.writes
    finally:
        t.close_publisher()


@pytest.mark.parametrize('case', ['present', 'truncated', 'malformed', 'duplicate', 'changed'])
def test_unproven_label_absence_never_starts_a_cycle(case):
    sender = Sender()
    if case == 'present':
        sender.labels.append(deepcopy(LABEL))
    elif case == 'truncated':
        sender.labels = [{'id': n + 1, 'name': f'l{n}'} for n in range(100)]
    elif case == 'malformed':
        sender.labels = [{}]
    elif case == 'duplicate':
        sender.labels *= 2
    else:
        sender.labels.append({**LABEL, 'id': 99})
    t = transport(sender)
    try:
        t.open_publisher()
        with pytest.raises(GitHubError):
            t.recheck()
        assert not sender.writes
    finally:
        t.close_publisher()


@pytest.mark.parametrize('case', [
    'contents', 'pull_requests', 'issues', 'extra_repo', 'wrong_node', 'expiry',
])
def test_bad_issued_credential_is_revoked(case):
    sender = Sender()
    if case in {'contents', 'issues'}:
        sender.envelope['permissions'][case] = 'write'
    elif case == 'pull_requests':
        sender.envelope['permissions'][case] = 'read'
    elif case == 'extra_repo':
        sender.envelope['repositories'].append(sender.repo.copy())
    elif case == 'wrong_node':
        sender.envelope['repositories'][0]['node_id'] = 'WRONG'
    else:
        sender.envelope['expires_at'] = 'bad'
    t = transport(sender)
    try:
        with pytest.raises(GitHubError):
            t.open_publisher()
    finally:
        t.close_publisher()
    assert not sender.writes and t.cleanup_state == 'completed'
    assert sender.calls[-1] == ('DELETE', '/installation/token', None)


def test_rejected_label_post_reports_exact_request_without_retry_and_revokes():
    sender = Sender()
    original_labels = deepcopy(sender.labels)
    sender.overrides[('POST', LABELS)] = HTTPResponse(
        403, {'x-accepted-github-permissions': 'issues=write; pull_requests=write'},
        b'{"message":"Resource not accessible by integration"}',
        GITHUB_API_ORIGIN + LABELS,
    )
    t = transport(sender)
    try:
        t.open_publisher()
        with pytest.raises(GitHubError) as failure:
            t.recheck()
        assert failure.value.code == 'github_permission_denied'
        assert failure.value.details == {'status': 403, 'method': 'POST', 'path': LABELS}
        assert t.post_attempted and not t.remove_attempted
        assert t.label_state == 'uncertain'
        assert sender.labels == original_labels
        calls = list(sender.calls)
        with pytest.raises(GitHubError, match='already_attempted'):
            t.recheck()
        assert sender.calls == calls
    finally:
        t.close_publisher()
    assert sender.writes == [('POST', LABELS, {'labels': ['ci:recheck']})]
    assert sender.calls[-1] == ('DELETE', '/installation/token', None)
    assert t.cleanup_state == 'completed'


@pytest.mark.parametrize('method,path', [('POST', LABELS), ('DELETE', LABELS + '/ci%3Arecheck')])
@pytest.mark.parametrize('response', [TimeoutError('lost'), b'{broken', {}])
def test_uncertain_add_or_remove_cannot_be_replayed(method, path, response):
    sender = Sender()
    sender.overrides[(method, path)] = response
    t = transport(sender)
    try:
        t.open_publisher()
        with pytest.raises(GitHubError):
            t.recheck()
        writes = list(sender.writes)
        with pytest.raises(GitHubError, match='already_attempted'):
            t.recheck()
        assert sender.writes == writes and len(writes) == (1 if method == 'POST' else 2)
        assert t.label_state == 'uncertain'
    finally:
        t.close_publisher()


@pytest.mark.parametrize('phase', ['before_add', 'after_add', 'after_remove'])
@pytest.mark.parametrize('drift', ['head', 'base', 'default_branch', 'test_merge'])
def test_tuple_races_stop_without_retry_or_compensating_write(phase, drift):
    sender = Sender()
    def move(s):
        if drift == 'head':
            s.pr['head']['sha'] = 'e' * 40
        elif drift == 'base':
            s.ref['object']['sha'] = 'e' * 40
        elif drift == 'test_merge':
            s.test_merge['parents'][0]['sha'] = 'e' * 40
        else:
            s.repo['default_branch'] = 'replacement'
    if phase == 'before_add':
        sender.after_read = move
    else:
        sender.after_write = lambda s, m: move(s) if m == (
            'POST' if phase == 'after_add' else 'DELETE') else None
    t = transport(sender)
    try:
        t.open_publisher()
        with pytest.raises(GitHubError):
            t.recheck()
        assert len(sender.writes) == {'before_add': 0, 'after_add': 1, 'after_remove': 2}[phase]
    finally:
        t.close_publisher()


@pytest.mark.parametrize('phase', ['add', 'remove'])
def test_independent_label_readback_is_required(phase):
    sender = Sender()
    def disturb(s, method):
        if phase == 'add' and method == 'POST':
            s.labels = []
        if phase == 'remove' and method == 'DELETE':
            s.labels.append(deepcopy(LABEL))
    sender.after_write = disturb
    t = transport(sender)
    try:
        t.open_publisher()
        with pytest.raises(GitHubError, match='unconfirmed'):
            t.recheck()
        assert len(sender.writes) == (1 if phase == 'add' else 2)
    finally:
        t.close_publisher()


def test_failed_cleanup_preserves_confirmed_label_effect():
    sender = Sender()
    t = transport(sender)
    t.open_publisher()
    result = t.recheck()
    sender.overrides[('DELETE', '/installation/token')] = TimeoutError('lost revoke')
    with pytest.raises(GitHubError):
        t.close_publisher()
    assert result['label_cycle_observed'] and t.cleanup_state == 'uncertain'
    assert t.label_state == 'absent'


def test_no_generic_mutation_refresh_or_second_mint():
    sender = Sender()
    t = transport(sender)
    for method, path, body in [
        ('POST', LABELS, {'labels': ['arbitrary']}), ('DELETE', LABELS + '/other', None),
        ('PATCH', '/repos/owner/repo/pulls/41', {'base': 'other'}),
        ('POST', '/repos/owner/repo/issues/41/comments', {'body': 'no'}),
        ('PUT', '/repos/owner/repo/pulls/41/merge', {'sha': 'a' * 40}),
    ]:
        with pytest.raises(GitHubError, match='not_allowed'):
            t.request(method, path, body=body)
    with pytest.raises(GitHubError):
        t._installation_credentials()
    with pytest.raises(GitHubError):
        t.recheck()
    assert not sender.calls
    t.open_publisher()
    with pytest.raises(GitHubError, match='already_started'):
        t.open_publisher()
    t.close_publisher()
    assert len([x for x in sender.calls if x[0] == 'POST']) == 1


def test_expired_token_is_not_refreshed():
    sender = Sender()
    t = transport(sender)
    try:
        t.open_publisher()
        t._clock = lambda: NOW + 3601
        with pytest.raises(GitHubError, match='token_unavailable'):
            t.recheck()
        assert not sender.writes
    finally:
        t.close_publisher()


def test_target_validation_and_bounded_sender():
    with pytest.raises(ValueError):
        replace(target(), head_sha='bad')
    with pytest.raises(ValueError):
        PullRecheckTransport(comment_target(), private_key_pem=KEY)
    t = PullRecheckTransport(target(), private_key_pem=KEY)
    assert isinstance(t._sender, BoundedGitHubSender)
    t.close_publisher()


def _evaluate(expression, action, label, event='pull_request', run_id=1):
    # Execute the actual small boolean expressions in our checked-in workflow,
    # supplying event data; no duplicated Python implementation of the guards.
    values = {'github.event.action': action, 'github.event.label.name': label,
              'github.event_name': event, 'github.run_id': run_id,
              'needs.classify.outputs.review_enabled': 'true',
              'github.event.pull_request.number': 41, 'github.sha': 'a' * 40,
              'matrix.python-version': '3.11', 'matrix.lens': 'quality', 'matrix.model': 'claude',
              'github.event.workflow_run.display_title': label}
    for name, value in values.items():
        expression = expression.replace(name, repr(value))
    return eval(expression.replace('&&', ' and ').replace('||', ' or '), {'__builtins__': {}, 'false': False, 'true': True,
                                                                           'format': lambda s, *v: s.format(*v)})


@pytest.mark.parametrize('filename', ['ci.yml', 'agent-review.yml'])
def test_only_recheck_label_runs_jobs_and_unrelated_label_cannot_cancel_ci(filename):
    text = (Path(__file__).parents[1] / '.github/workflows' / filename).read_text()
    assert 'pull_request_target:' not in text
    types = re.search(r'types: \[([^\]]+)\]', text)[1].split(', ')
    expected = {'opened', 'synchronize', 'reopened', 'labeled'}
    if filename == 'agent-review.yml':
        expected.add('ready_for_review')
    assert set(types) == expected
    jobs = re.split(r'^  ([a-z-]+):\n', text.split('\njobs:\n')[1], flags=re.M)
    for name, body in zip(jobs[1::2], jobs[2::2]):
        condition = re.search(r'^    if: (.+)$', body, re.M)[1]
        for action, label, allowed in [('labeled', 'ci:recheck', True),
                                       ('labeled', 'ci:recheck-other', False),
                                       ('labeled', 'unrelated', False),
                                       ('synchronize', '', True), ('opened', '', True)]:
            assert bool(_evaluate(condition, action, label)) == allowed, name
        if filename == 'ci.yml':
            assert bool(_evaluate(condition, '', '', 'push')) == (name != 'merge-result')
    group = re.search(r'^  group: (.+)$', text, re.M)[1]
    isolation = re.findall(r'\$\{\{ (.*?) \}\}', group)[-1]
    assert _evaluate(isolation, 'labeled', 'unrelated', run_id=123) == 123
    assert _evaluate(isolation, 'labeled', 'ci:recheck', run_id=123) == 'ci'
    assert _evaluate(isolation, 'synchronize', '', run_id=123) == 'ci'


@pytest.mark.parametrize("fault", [None, "disconnect", "slow_body"])
def test_actual_http_label_cycle_and_lost_response_are_bounded(fault):
    """Real HTTP and IPC, with only synthetic credentials and target data."""
    sender = Sender()
    errors = []

    class Handler(BaseHTTPRequestHandler):
        def do_request(self):
            try:
                body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                response = sender(self.command, GITHUB_API_ORIGIN + self.path,
                                  dict(self.headers), body, 5, 1_000_000)
                if self.command == "POST" and self.path == LABELS and fault == "disconnect":
                    self.close_connection = True
                    return
                self.send_response(response.status)
                self.send_header("Content-Length", str(len(response.body)))
                self.end_headers()
                if self.command == "POST" and self.path == LABELS and fault == "slow_body":
                    self.wfile.write(response.body[:1])
                    self.wfile.flush()
                    time.sleep(1)
                    self.close_connection = True
                    return
                self.wfile.write(response.body)
            except Exception as error:
                errors.append(type(error).__name__)
                self.close_connection = True

        do_GET = do_POST = do_DELETE = do_request

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    bounded = BoundedGitHubSender()

    def local(method, url, headers, body, timeout, limit):
        endpoint = url.replace(GITHUB_API_ORIGIN, f"http://127.0.0.1:{server.server_port}", 1)
        response = bounded(method, endpoint, headers, body, timeout, limit)
        return HTTPResponse(response.status, response.headers, response.body, url)

    t = transport(local)
    try:
        t.open_publisher()
        if fault:
            t._timeout = 0.5
            started = time.monotonic()
            with pytest.raises(GitHubError):
                t.recheck()
            assert time.monotonic() - started < 3
            assert t.post_attempted and any(x["name"] == "ci:recheck" for x in sender.labels)
            with pytest.raises(GitHubError, match="already_attempted"):
                t.recheck()
            t._timeout = 5
        else:
            assert t.recheck()["label_cycle_observed"]
        t.close_publisher()
        assert t.cleanup_state == "completed"
        assert len(sender.writes) == (1 if fault else 2) and not errors
    finally:
        bounded.close()
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_readiness_cannot_be_bypassed_with_an_existing_credential():
    sender = Sender()
    t = transport(sender)
    try:
        t.open_publisher()
        t._recheck_ready = False
        before = len(sender.calls)
        with pytest.raises(GitHubError, match='publisher_unverified'):
            t.require_target()
        assert len(sender.calls) == before
    finally:
        t.close_publisher()


def test_invalid_jwt_and_unlisted_read_are_rejected_before_network():
    sender = Sender()
    t = transport(sender)
    t._jwt_encoder = lambda *_: 'invalid\nheader'
    try:
        with pytest.raises(GitHubError, match='invalid_app_jwt'):
            t.open_publisher()
        with pytest.raises(GitHubError, match='not_allowed'):
            t._recheck_get('/repos/other/repo')
        assert not sender.calls
    finally:
        t.close_publisher()


def test_uncertain_mint_and_second_open_do_not_issue_another_token():
    sender = Sender()
    sender.overrides[('POST', '/app/installations/23/access_tokens')] = TimeoutError('lost')
    t = transport(sender)
    try:
        with pytest.raises(GitHubError):
            t.open_publisher()
        with pytest.raises(GitHubError, match='already_started'):
            t.open_publisher()
    finally:
        t.close_publisher()
    assert t.cleanup_state == 'uncertain'
    assert [x[1] for x in sender.calls if x[0] == 'POST'] == ['/app/installations/23/access_tokens']


@pytest.mark.parametrize('filename', ['ci.yml', 'agent-review.yml'])
def test_ignored_labels_cannot_replace_required_check_names(filename):
    text = (Path(__file__).parents[1] / '.github/workflows' / filename).read_text()
    jobs = re.split(r'^  ([a-z-]+):\n', text.split('\njobs:\n')[1], flags=re.M)
    for job, body in zip(jobs[1::2], jobs[2::2]):
        expression = re.search(r'^    name: \$\{\{ (.*?) \}\}$', body, re.M)[1]
        ignored = _evaluate(expression, 'labeled', 'unrelated')
        assert ignored == 'ignored-' + job
        normal = _evaluate(expression, 'labeled', 'ci:recheck')
        expected = {'merge-result': 'merge-result 41 ' + 'a' * 40, 'test': 'test (3.11)',
                    'review': 'review (quality, claude)'}
        assert normal == expected.get(job, job)
        assert _evaluate(expression, 'synchronize', '') == normal
    run_name = re.search(r'^run-name: \$\{\{ (.*?) \}\}$', text, re.M)[1]
    assert _evaluate(run_name, 'labeled', 'unrelated') == 'Ignored label event'
    assert _evaluate(run_name, 'labeled', 'ci:recheck') == 'Required PR checks'


@pytest.mark.parametrize('field,value', [('id', 99), ('node_id', 'OTHER'), ('name', 'CI:RECHECK')])
def test_changed_label_identity_after_add_is_uncertain_and_not_removed(field, value):
    sender = Sender()
    sender.after_write = lambda s, m: s.labels[-1].update({field: value}) if m == 'POST' else None
    t = transport(sender)
    try:
        t.open_publisher()
        with pytest.raises(GitHubError, match='label_changed'):
            t.recheck()
        assert len(sender.writes) == 1 and t.label_state == 'uncertain'
    finally:
        t.close_publisher()


def test_ignored_reporter_delivery_cannot_replace_a_pending_required_report():
    text = (Path(__file__).parents[1] / '.github/workflows/merge-checks.yml').read_text()
    group = re.search(r'^  group: (.+)$', text, re.M)[1]
    isolation = re.findall(r'\$\{\{ (.*?) \}\}', group)[-1]
    assert _evaluate(isolation, '', 'Ignored label event', run_id=987) == 987
    assert _evaluate(isolation, '', 'Required PR checks', run_id=987) == 'ci'
    assert 'cancel-in-progress: false' in text


def test_raw_skipped_name_aliases_match_exact_trusted_workflow_expressions():
    from test_merge_check_reporter import reporter
    seen = set()
    for filename in ['ci.yml', 'agent-review.yml']:
        text = (Path(__file__).parents[1] / '.github/workflows' / filename).read_text()
        jobs = re.split(r'^  ([a-z-]+):\n', text.split('\njobs:\n')[1], flags=re.M)
        for job, body in zip(jobs[1::2], jobs[2::2]):
            expression = re.search(r'^    name: \$\{\{ (.*?) \}\}$', body, re.M)[1]
            assert reporter.IGNORED_JOB_EXPRESSIONS[expression] == 'ignored-' + job
            seen.add(expression)
    assert set(reporter.IGNORED_JOB_EXPRESSIONS) == seen


@pytest.mark.parametrize('merge_sha', [None, '', '../other', 'c' * 39, 'c' * 41,
                                      'C' * 40, 123, ['c' * 40]])
def test_invalid_test_merge_identity_never_becomes_a_route(merge_sha):
    sender = Sender()
    sender.pr['merge_commit_sha'] = merge_sha
    t = transport(sender)
    try:
        t.open_publisher()
        with pytest.raises(GitHubError, match='pull_recheck_test_merge_stale'):
            t.recheck()
        assert not sender.writes
        assert not any('/git/commits/' in path for _, path, _ in sender.calls)
    finally:
        t.close_publisher()
    assert t.cleanup_state == 'completed'


@pytest.mark.parametrize('field,value', [
    ('sha', 'd' * 40),
    ('parents', None), ('parents', {}), ('parents', []),
    ('parents', [{'sha': 'b' * 40}]),
    ('parents', [None, {'sha': 'a' * 40}]),
    ('parents', [{}, {'sha': 'a' * 40}]),
    ('parents', [{'sha': 'd' * 40}, {'sha': 'a' * 40}]),
    ('parents', [{'sha': 'b' * 40}, {'sha': 'd' * 40}]),
    ('parents', [{'sha': 'a' * 40}, {'sha': 'b' * 40}]),
    ('parents', [{'sha': 'b' * 40}, {'sha': 'a' * 40}, {'sha': 'd' * 40}]),
])
def test_stale_or_malformed_test_merge_refuses_before_labeling(field, value):
    sender = Sender()
    sender.test_merge[field] = value
    # Live PR135: cached PR base and test merge agree, but main has moved.
    if field == 'parents' and value and isinstance(value, list) and isinstance(value[0], dict):
        sender.pr['base']['sha'] = value[0].get('sha')
    t = transport(sender)
    try:
        t.open_publisher()
        with pytest.raises(GitHubError, match='pull_recheck_test_merge_stale'):
            t.recheck()
        assert not sender.writes and not t.post_attempted
        with pytest.raises(GitHubError, match='already_attempted'):
            t.recheck()
    finally:
        t.close_publisher()
    assert t.cleanup_state == 'completed'


def test_test_merge_read_failure_refuses_without_label_effect():
    sender = Sender()
    sender.overrides[('GET', '/repos/owner/repo/git/commits/' + MERGE)] = TimeoutError('lost')
    t = transport(sender)
    try:
        t.open_publisher()
        with pytest.raises(GitHubError):
            t.recheck()
        assert not sender.writes
    finally:
        t.close_publisher()
    assert t.cleanup_state == 'completed'


def test_versioned_pull_payload_keeps_fresh_recheck_usable():
    """2026 removes merge_commit_sha; all other requests keep their API version."""
    class VersionedSender(Sender):
        def __init__(self):
            super().__init__()
            self.versions = []

        def __call__(self, method, url, headers, body, timeout, max_response_bytes):
            path = url.removeprefix(GITHUB_API_ORIGIN)
            version = headers['X-GitHub-Api-Version']
            self.versions.append((method, path, version))
            response = super().__call__(method, url, headers, body, timeout, max_response_bytes)
            if method == 'GET' and path == '/repos/owner/repo/pulls/41' and version == '2026-03-10':
                payload = json.loads(response.body)
                payload.pop('merge_commit_sha')
                return HTTPResponse(200, {}, json.dumps(payload).encode(), url)
            return response

    sender = VersionedSender()
    t = transport(sender)
    try:
        t.open_publisher()
        result = t.recheck()
    finally:
        t.close_publisher()
    assert result['label_cycle_observed'] is True
    assert sender.labels == [{'id': 8, 'node_id': 'LABEL_8', 'name': 'keep-me'}]
    pull_reads = [version for method, path, version in sender.versions
                  if method == 'GET' and path == '/repos/owner/repo/pulls/41']
    assert len(pull_reads) >= 3 and set(pull_reads) == {'2022-11-28'}
    assert {version for method, path, version in sender.versions
            if (method, path) != ('GET', '/repos/owner/repo/pulls/41')} == {'2026-03-10'}
    assert t.cleanup_state == 'completed'
