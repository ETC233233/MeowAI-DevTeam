"""Separate stdio clients finish parallel repo scans without swapping evidence."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Barrier
import unittest

from loopback_hub import isolated_hub
from test_v1_stdio import register, stdio


class ParallelReceiptTests(unittest.TestCase):
    def test_independent_workers_settle_with_their_own_evidence(self):
        with isolated_hub() as (app, client, owner), ExitStack() as sessions:
            # Only enrollment and capacity come from the fixture. Every task action
            # travels over the public MCP stdio process and actual HTTP loopback.
            app.state.v1_engine.set_pool_state(pool_id='gemini', availability='AVAILABLE', max_slots=2)
            def join(name, role, **opts):
                binding = register(client, owner, name, role, **opts)
                return sessions.enter_context(stdio(client.base_url.port, binding, name))

            lead = join('parallel-leader', 'leader')
            names = ('inspector-doc', 'inspector-code')
            workers = {name: join(name, 'implementer', model='gemini-hydrogen',
                                  permissions=['mcp:readonly']) for name in names}
            for worker in workers.values():
                worker.call('cockpit_heartbeat', live_status='IDLE')
            lead.call('v1_get_subscriptions')
            targets = {t['member_id']: t for t in lead.call('v1_list_readonly_members')['members']}
            jobs = {}
            for name, path, sha in zip(names, ('README.md', 'meowteam/v1/mcp_v1.py'), ('a'*40, 'b'*40)):
                self.assertTrue(targets[name]['ready'])
                task = lead.call('v1_create_task', objective='Inspect '+path, task_kind='repo_scan',
                                 lane='L0_READONLY', in_scope_paths=[path], base_sha=sha)
                sent = lead.call('v1_assign_readonly', task_id=task['task_id'], revision=task['updated_at'],
                                 member_id=name, binding_id=targets[name]['binding_id'],
                                 model=targets[name]['model'], idempotency_key='assign-'+name)
                self.assertEqual(sent['outcome'], 'ACCEPTED')
                ids = {k: sent['attempt'][k] for k in ('task_id', 'attempt_id', 'dispatch_id')}
                jobs[name] = (ids, path, sha)

            ids_by_name = {n: jobs[n][0]['task_id'] for n in names}
            task_ids = list(ids_by_name.values())
            pending = lead.call('v1_await_pipeline', task_ids=task_ids, wait_all=True, timeout_s=0.5)
            self.assertTrue(pending['timed_out'])
            self.assertFalse(pending['settled_task_ids'])
            worker_barrier = Barrier(2, timeout=10)
            def run(name):
                ids, path, sha = jobs[name]
                worker = workers[name]
                job, = worker.call('v1_my_assignments')['assignments']
                self.assertEqual(job['task']['task_id'], ids['task_id'])
                self.assertEqual(job['task']['in_scope_paths'], [path])
                claimed = worker.call('v1_submit_report', **ids, report_id='claim-'+name, event_type='ACCEPTED')
                self.assertEqual(claimed['outcome'], 'RECORDED')
                worker_barrier.wait()
                report = dict(**ids, report_id='done-'+name, event_type='COMPLETED_READONLY',
                              payload={'summary': 'Inspected '+path, 'checked_sha': sha}, evidence_ref=path+':1')
                self.assertEqual(worker.call('v1_submit_report', **report)['outcome'], 'RECORDED')
                self.assertEqual(worker.call('v1_submit_report', **report)['outcome'], 'DUPLICATE')
                self.assertFalse(worker.call('v1_my_assignments')['assignments'])

            with ThreadPoolExecutor(max_workers=3) as pool:
                receipt = pool.submit(lead.call, 'v1_await_pipeline', task_ids=task_ids, wait_all=True, timeout_s=10)
                list(pool.map(run, names))
                result = receipt.result(timeout=15)
            self.assertFalse(result['timed_out'])
            self.assertCountEqual(result['settled_task_ids'], ids_by_name.values())
            for name, task_id in ids_by_name.items():
                self.assertEqual(result['tasks'][task_id]['settled_reason'], 'COMPLETED_READONLY')
                detail = lead.call('v1_get_task', task_id=task_id)
                self.assertIsNone(detail['task']['verified_commit_sha'])
                _, path, _ = jobs[name]
                receipts = [event for event in detail['events'] if event.get('evidence_ref') == path+':1']
                self.assertEqual(len(receipts), 1)
                self.assertEqual(receipts[0]['payload_summary']['summary'], 'Inspected '+path)
