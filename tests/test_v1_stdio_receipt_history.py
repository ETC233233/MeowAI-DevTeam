"""A finished inspection's evidence must remain retrievable by its MCP Leader."""
import unittest

from loopback_hub import isolated_hub
from test_v1_stdio import register, stdio


class LongHistoryTests(unittest.TestCase):
    def test_completed_receipt_remains_visible_after_100_progress_events(self):
        with isolated_hub() as (app, client, owner):
            app.state.v1_engine.set_pool_state(pool_id='gemini', availability='AVAILABLE')
            leader = register(client, owner, 'history-leader', 'leader')
            worker = register(client, owner, 'history-inspector', 'implementer',
                              permissions=['mcp:readonly'], model='gemini-hydrogen')
            port = client.base_url.port
            with stdio(port, leader, 'history-leader') as lead, stdio(port, worker, 'history-inspector') as dev:
                dev.call('cockpit_heartbeat', live_status='IDLE')
                lead.call('v1_get_subscriptions')
                task = lead.call('v1_create_task', objective='Review source batches', task_kind='repo_scan',
                                 lane='L0_READONLY', in_scope_paths=['meowteam'], base_sha='a'*40)
                sent = lead.call('v1_assign_readonly', task_id=task['task_id'], revision=task['updated_at'],
                                 member_id='history-inspector', binding_id=worker['binding_id'],
                                 model=worker['model_id'], idempotency_key='history-001')
                ids = {k: sent['attempt'][k] for k in ('task_id', 'attempt_id', 'dispatch_id')}
                dev.call('v1_submit_report', **ids, report_id='claim', event_type='ACCEPTED')
                for batch in range(100):
                    dev.call('v1_submit_report', **ids, report_id=f'batch-{batch}', event_type='PROGRESS',
                             payload={'note': f'Checked source batch {batch}'})
                receipt = 'meowteam/v1/mcp_v1.py:1'
                done = dev.call('v1_submit_report', **ids, report_id='final-receipt', event_type='COMPLETED_READONLY',
                                payload={'summary':'Completed source review','checked_sha':'a'*40}, evidence_ref=receipt)
                self.assertEqual(done['outcome'], 'RECORDED')
                task_id = ids['task_id']
                settle = lead.call('v1_await_pipeline', task_ids=[task_id], timeout_s=2)
                self.assertEqual(settle['tasks'][task_id]['settled_reason'], 'COMPLETED_READONLY')
                # Even after settlement, Leader must be able to read the supporting result.
                events = lead.call('v1_get_task', task_id=task_id)['events']
                self.assertEqual(len(events), 100)
                self.assertEqual(events[-1]['evidence_ref'], receipt)
                self.assertEqual(events[-1]['payload_summary']['summary'], 'Completed source review')
                self.assertEqual(events[-1]['payload_summary']['checked_sha'], 'a'*40)
                # The ordinary HTTP response remains the chronological first page,
                # matching Workbench's existing after_seq pagination contract.
                uri = f'/api/v1/engine/tasks/{task_id}'
                initial = client.get(uri, headers={'Authorization':f'Bearer {owner}'})
                initial.raise_for_status()
                initial = initial.json()['events']
                first = lead.call('v1_get_task', task_id=task_id, after_seq=0)['events']
                self.assertEqual(first, initial)
                self.assertLess(first[0]['seq'], events[0]['seq'])
                tail = lead.call('v1_get_task', task_id=task_id, after_seq=first[-1]['seq'])['events']
                complete = [e['seq'] for e in first + tail]
                self.assertEqual(complete, sorted(set(complete)))
                self.assertEqual(tail[-1], events[-1])
