"""Offline write/independent-review/Owner approval via real loopback and MCP stdio.

Only provider wake metadata and capacity are fixture data. Both network ingress
layers, Git worktree preparation, verifier, MCP processes and approval are real.
"""
from contextlib import contextmanager, ExitStack
from dataclasses import replace
import json
import os
from pathlib import Path
import secrets
import socket
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import httpx
import uvicorn

from meowteam.protocol import Config
from meowteam.server import build_app
from meowteam.unified import MOUNTS, build_hub
from meowteam.v1.engine import V1ControlEngine
from test_v1_e2e_wiring import _FakeAgentApi, _run_git
from test_v1_stdio import register, stdio


@contextmanager
def running_app(listener, app):
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, host='127.0.0.1', port=port, log_level='error', access_log=False))
    thread = threading.Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 20
        while not server.started:
            if not thread.is_alive() or time.monotonic() >= deadline:
                raise AssertionError('The isolated service did not start')
            time.sleep(0.02)
        origin = f'http://127.0.0.1:{port}'
        with httpx.Client(base_url=origin, headers={'Origin': origin}, trust_env=False, timeout=20) as client:
            yield client
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        if thread.is_alive():
            raise AssertionError('The isolated service failed to stop')


def reserve_listener(stack):
    listener = stack.enter_context(socket.socket())
    listener.bind(('127.0.0.1', 0))
    return listener


class WriteReviewCycleTests(unittest.TestCase):
    def test_stdio_leader_tracks_worker_and_independent_reviewer_to_owner_approval(self):
        with ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {k: v for k, v in os.environ.items() if not k.startswith('MEOW')}, clear=True))
            os.environ['MEOW_ENABLE_TOAST'] = '0'
            root = Path(stack.enter_context(tempfile.TemporaryDirectory(ignore_cleanup_errors=True)))
            repo = root / 'source'
            repo.mkdir()
            _run_git(repo, 'init')
            (repo / 'tools').mkdir()
            (repo / 'tools' / 'test_resource_filters.py').write_text('assert 1 + 1 == 2\n', encoding='utf8')
            _run_git(repo, 'add', '.')
            _run_git(repo, 'commit', '-m', 'baseline')
            base = _run_git(repo, 'rev-parse', 'HEAD')
            (repo / 'untouched.txt').write_text('user note\n', encoding='utf8')
            brain = root / 'brain'
            shared_db = root / 'v1.sqlite3'
            engine = V1ControlEngine(shared_db, agy_brain_dir=brain)
            stack.callback(engine.close)
            model_provider = _FakeAgentApi()
            shared = dict(repo_paths={'offline-fixture': repo}, worktrees_root=root / 'worktrees', evidence_root=root / 'evidence')
            bridge_socket = reserve_listener(stack)
            bridge_port = bridge_socket.getsockname()[1]
            bridge_app = build_app(root / 'bridge', Config(mode='bridge'), port=bridge_port,
                                   v1_engine=engine, brain_dir=brain, agentapi_client=model_provider, **shared)
            bridge = stack.enter_context(running_app(bridge_socket, bridge_app))
            hub_socket = reserve_listener(stack)
            port = hub_socket.getsockname()[1]
            owner = secrets.token_urlsafe(36)
            hub_app = build_hub((replace(MOUNTS[0], port=bridge_port),), port=port,
                                bridge_tokens={'neon': bridge_app.state.tokens['leader']},
                                state_dir=root / 'hub', require_default_leader=False, owner_token=owner,
                                v1_db_path=shared_db, cockpit_brain_dir=brain, cockpit_codex_dir=root / 'codex',
                                cockpit_deepseek_dir=root / 'deepseek', enable_deepseek_dispatch=False,
                                enable_codex_dispatch=False, **shared)
            hub = stack.enter_context(running_app(hub_socket, hub_app))
            hub_app.state.v1_engine.set_pool_state(pool_id='gemini', availability='AVAILABLE', max_slots=1, ttl_seconds=600)
            lead_model, worker_model, reviewer_model = 'gpt-6.3-astra', 'gemini-neon', 'gemini-hydrogen'
            def join(session, role, model):
                binding = register(hub, owner, session, role, model=model,
                                   client_app='chatgpt' if model == lead_model else 'antigravity')
                return stack.enter_context(stdio(port, binding, session))
            lead = join('fixture-leader', 'leader', lead_model)
            worker = join('conv-offline-dev', 'implementer', worker_model)
            reviewer = join('conv-offline-qa', 'reviewer', reviewer_model)
            lead.call('v1_get_subscriptions')
            worker.call('cockpit_heartbeat', live_status='IDLE')
            reviewer.call('cockpit_heartbeat', live_status='IDLE')
            task = lead.call('v1_create_task', objective='Produce the independently checked result',
                             repo_ref='offline-fixture', base_sha=base, verify_cmd_id='test_resource_filters',
                             task_kind='regression_test', in_scope_paths=['result.txt'])
            task_id = task['task_id']
            def write_candidate(key, text):
                dispatched = lead.call('v1_dispatch_task', task_id=task_id, model=worker_model, effort='high',
                                       conversation_id='conv-offline-dev', idempotency_key=key)
                self.assertEqual(dispatched['bridge_dispatch']['dispatch']['status'], 'ACCEPTED')
                attempt = dispatched['attempt']
                work = Path(attempt['workspace_path'])
                self.assertNotEqual(repo, work)
                self.assertEqual(worker.call('v1_get_task', task_id=task_id)['task']['active_attempt_id'], attempt['attempt_id'])
                (work / 'result.txt').write_text(text+'\n', encoding='utf8')
                _run_git(work, 'add', 'result.txt')
                _run_git(work, 'commit', '-m', 'candidate: '+text)
                sha = _run_git(work, 'rev-parse', 'HEAD')
                return dispatched, sha

            def report(dispatch, event, sha, **extra):
                attempt = dispatch['attempt']
                body = dict(task_id=task_id, attempt_id=attempt['attempt_id'], dispatch_id=attempt['dispatch_id'],
                            session_id=dispatch['bridge_dispatch']['session']['session_id'], report_id='report-'+attempt['dispatch_id'],
                            event_type=event, commit_sha=sha, payload={'summary': event, **extra})
                headers = {'X-Session-Token': model_provider.grants[attempt['attempt_id']]}
                req = bridge.post('/api/v1/bridge/report', headers=headers, json=body)
                self.assertEqual(req.status_code, 200, req.text)
                self.assertEqual(req.json()['status'], 'RECORDED')
                self.assertEqual(bridge.post('/api/v1/bridge/report', headers=headers, json=body).json()['status'], 'DUPLICATE')
                return req.json()

            owner_headers = {'Authorization': f'Bearer {owner}'}
            approve_uri = f'/api/v1/engine/tasks/{task_id}/approve-merge'
            def observe_planner(dispatch, conversation, model):
                # A fixture for native execution evidence, not a claimed model in
                # the MCP report. Bind it to this dispatch and append in order so
                # the next attempt cannot reuse a previous turn's observation.
                log = brain / conversation / '.system_generated' / 'logs' / 'transcript.jsonl'
                log.parent.mkdir(parents=True, exist_ok=True)
                with log.open('a', encoding='utf8') as stream:
                    for record in (dict(type='SYSTEM_MESSAGE', content='dispatch_id='+dispatch['attempt']['dispatch_id']),
                                   dict(type='PLANNER_RESPONSE', model=model)):
                        stream.write(json.dumps(record)+'\n')

            def verify_candidate(dispatch, candidate):
                observe_planner(dispatch, 'conv-offline-dev', 'gemini-4-neon-high')
                verified = report(dispatch, 'SUBMITTED', candidate)
                self.assertEqual(verified['verification']['task_status'], 'VERIFIED')
                self.assertTrue(Path(verified['verification']['evidence_ref']).is_file())
                observed = lead.call('v1_get_task', task_id=task_id)['task']
                self.assertEqual(observed['verified_commit_sha'], candidate)
                approval = dict(attempt_id=dispatch['attempt']['attempt_id'], commit_sha=candidate,
                                evidence_ref=observed['verified_evidence_ref'], merged_sha=candidate,
                                reason='offline Owner acceptance')
                blocked = hub.post(approve_uri, headers=owner_headers, json=approval)
                self.assertEqual(blocked.status_code, 409, blocked.text)
                return approval

            def review(dispatch, candidate, key):
                qa = lead.call('v1_qa_dispatch', task_id=task_id, model=reviewer_model, effort='medium',
                               target_commit_sha=candidate, conversation_id='conv-offline-qa', idempotency_key=key)
                qa_attempt = qa['attempt']
                qa_work = Path(qa_attempt['workspace_path'])
                self.assertNotEqual(qa_work, Path(dispatch['attempt']['workspace_path']))
                self.assertEqual(_run_git(qa_work, 'rev-parse', 'HEAD'), candidate)
                self.assertEqual(_run_git(qa_work, 'status', '--porcelain'), '')
                qa_view = reviewer.call('v1_get_task', task_id=task_id)['task']
                self.assertEqual(qa_view['active_attempt_id'], qa_attempt['attempt_id'])
                result = (qa_work / 'result.txt').read_text(encoding='utf8').strip()
                observe_planner(qa, 'conv-offline-qa', 'gemini-4-hydrogen-medium')
                if result == 'green':
                    report(qa, 'QA_PASSED', candidate, checked_sha=candidate, verdict='PASSED')
                else:
                    report(qa, 'QA_FAILED', candidate, checked_sha=candidate, verdict='FAILED',
                           failure_kind='candidate', findings=['result.txt must contain green'])

            dispatch, red = write_candidate('cycle-write-01', 'red')
            self.assertEqual(_run_git(Path(dispatch['attempt']['workspace_path']), 'rev-parse', 'HEAD^'), base)
            stale_approval = verify_candidate(dispatch, red)
            review(dispatch, red, 'cycle-review-01')
            reopened = lead.call('v1_get_task', task_id=task_id)
            self.assertEqual(reopened['task']['status'], 'OPEN')
            self.assertIsNone(reopened['task']['verified_commit_sha'])
            self.assertIsNone(reopened['task']['active_attempt_id'])
            self.assertIn('task.reopened', {e['event_type'] for e in reopened['events']})
            self.assertEqual(hub.post(approve_uri, headers=owner_headers, json=stale_approval).status_code, 409)

            # Antigravity is interactive; the coordinator dispatches the rework,
            # rather than pretending the vendor has done an unattended run.
            rework, green = write_candidate('cycle-write-02', 'green')
            self.assertNotEqual(red, green)
            self.assertNotEqual(rework['attempt']['attempt_id'], dispatch['attempt']['attempt_id'])
            self.assertNotEqual(rework['attempt']['workspace_path'], dispatch['attempt']['workspace_path'])
            self.assertEqual(model_provider.sent[0]['conversation_id'], model_provider.sent[2]['conversation_id'])
            self.assertIn(red, model_provider.sent[2]['content'])
            self.assertIn('result.txt must contain green', model_provider.sent[2]['content'])
            approve_body = verify_candidate(rework, green)
            review(rework, green, 'cycle-review-02')
            settled = lead.call('v1_await_pipeline', task_ids=[task_id], timeout_s=3)
            self.assertFalse(settled['timed_out'])
            self.assertEqual(settled['tasks'][task_id]['settled_reason'], 'QA_PASSED')
            detail = lead.call('v1_get_task', task_id=task_id)
            self.assertEqual(detail['task']['status'], 'VERIFIED')
            self.assertEqual(detail['task']['verified_commit_sha'], green)
            self.assertTrue(detail['review']['passed'])
            self.assertFalse(detail['approvals'])
            self.assertEqual(hub.post(approve_uri, headers=owner_headers, json=stale_approval).status_code, 409)
            approved = hub.post(approve_uri, headers=owner_headers, json=approve_body)
            self.assertEqual(approved.status_code, 200, approved.text)
            self.assertEqual(approved.json()['status'], 'MERGED')
            final = lead.call('v1_get_task', task_id=task_id)
            self.assertEqual(final['task']['status'], 'MERGED')
            self.assertEqual(len(final['approvals']), 1)
            self.assertEqual(len(model_provider.sent), 4)
            self.assertEqual(len(final['attempts']), 4)
            self.assertEqual(_run_git(repo, 'rev-parse', 'HEAD'), base)
            self.assertEqual(_run_git(repo, 'status', '--porcelain'), '?? untouched.txt')
