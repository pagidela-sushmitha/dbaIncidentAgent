import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent import state_store, tools


class ToolsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.log_patch = patch.object(tools, 'LOG_DIR', Path(self.tmp.name))
        self.log_patch.start()
        self.addCleanup(self.log_patch.stop)
        state_store.load_scenario('disk_full_inactive_slot')

    def call(self, action, target='pg-orders', reason='Approved incident response'):
        return tools.run_remediation.invoke({'action': action, 'target': target, 'reason': reason})

    def test_fixture_shapes_and_expected_not_exposed(self):
        paths = list(state_store.SCENARIO_DIR.glob('*.json'))
        self.assertEqual(len(paths), 10)
        for path in paths:
            fixture = json.loads(path.read_text())
            loaded = state_store.load_scenario(fixture['id'])
            self.assertNotIn('expected', loaded)
            self.assertNotIn('expected', state_store.current())
            self.assertEqual(set(loaded['simulated_state']) & tools.VIEWS, tools.VIEWS)
            self.assertNotIn('expected', tools.get_alert.invoke({}))

    def test_allow_and_metric_effect_and_log(self):
        before = tools.get_metrics.invoke({'metric': 'wal_gb'})
        self.call('drop_replication_slot', 'pg-orders/debezium_orders')
        self.assertLess(tools.get_metrics.invoke({'metric': 'wal_gb'}), before)
        self.assertEqual(tools.query_pg_stats.invoke({'view':'pg_replication_slots'}), [])
        self.assertEqual(json.loads((Path(self.tmp.name) / 'actions.log').read_text())['action'], 'drop_replication_slot')

    def test_deny_and_cluster_boundary(self):
        for action in ['DROP', 'TRUNCATE', 'delete pg_wal', 'raise max_connections', 'ALTER SYSTEM']:
            with self.subTest(action=action), self.assertRaises(ValueError):
                self.call(action)
        for target in ['pg-billing', 'pg-orders-evil', 'pg-orders/../pg-billing', 'pg-orders/DROP TABLE']:
            with self.subTest(target=target), self.assertRaises(ValueError):
                self.call('grow_volume', target)
        self.assertFalse((Path(self.tmp.name) / 'actions.log').exists())
        state_store.load_scenario('mongodb_alert')
        with self.assertRaises(ValueError):
            self.call('grow_volume', 'mongodb-catalog')

    def test_faults_reset_per_incident(self):
        state_store.load_scenario('connection_storm_deploy')
        with self.assertRaises(tools.ToolTimeout):
            tools.query_pg_stats.invoke({'view':'pg_stat_activity'})
        self.assertTrue(tools.query_pg_stats.invoke({'view':'pg_stat_activity'}))
        state_store.load_scenario('connection_storm_deploy')
        with self.assertRaises(tools.ToolTimeout):
            tools.query_pg_stats.invoke({'view':'pg_stat_activity'})
        state_store.load_scenario('idle_in_transaction')
        self.assertEqual(tools.get_metrics.invoke({'metric':'disk_pct'}), 'NO_DATA')
        self.assertIsInstance(tools.get_metrics.invoke({'metric':'disk_pct'}), (float, int))

    def test_rollback_and_cancel(self):
        state_store.load_scenario('connection_storm_deploy')
        self.call('request_deploy_rollback', 'pg-billing')
        self.assertEqual(tools.get_metrics.invoke({'metric':'connections_by_app'})['billing-api'], 25)
        state_store.load_scenario('replica_lag_long_report')
        self.call('cancel_backend', 'pg-orders/301')
        self.assertEqual(tools.get_metrics.invoke({'metric':'replication_lag_s'}), 10)

    def test_tickets_and_tool_partition(self):
        args = {'summary':'Escalate', 'severity':'Sev2', 'details':'Needs review'}
        self.assertEqual(tools.create_ticket.invoke(args), 'INC-1')
        self.assertEqual(tools.create_ticket.invoke(args), 'INC-2')
        self.assertEqual(len((Path(self.tmp.name) / 'tickets.jsonl').read_text().splitlines()), 2)
        self.assertEqual(tools.TOOL_KIND['create_ticket'], 'WRITE')
        self.assertNotIn(tools.run_remediation, tools.READ_TOOLS)

    def test_search_uses_hybrid_top_four(self):
        result = {'metadata': {'title':'Runbook', 'section':'Trigger'}, 'text':'Guidance'}
        with patch.object(tools, 'get_retriever') as factory:
            factory.return_value.search.return_value = [result]
            self.assertEqual(tools.search_runbooks.invoke({'query':'disk'}), '[1] Runbook > Trigger: Guidance')
            factory.return_value.search.assert_called_once_with('disk', mode='hybrid', k=4)

    def test_search_falls_back_to_local_index_on_provider_error(self):
        result = {'metadata': {'title': 'Runbook', 'section': 'Recovery'}, 'text': 'Current remedy'}
        with patch.object(tools, 'get_retriever') as factory:
            factory.return_value.search.side_effect = [TimeoutError('provider unavailable'), [result]]
            output = tools.search_runbooks.invoke({'query': 'disk'})
            self.assertIn('local BM25 fallback (TimeoutError)', output)
            self.assertIn('[1] Runbook > Recovery: Current remedy', output)
            self.assertEqual(factory.return_value.search.call_args_list[-1].kwargs, {'mode': 'bm25', 'k': 4})

    def test_search_deadline_preserves_local_recovery_time(self):
        release = threading.Event()
        result = {'metadata': {'title': 'Runbook', 'section': 'Recovery'}, 'text': 'Current remedy'}
        def search(query, mode, k):
            if mode == 'hybrid':
                release.wait(2)
            return [result]
        with patch.object(tools, 'get_retriever') as factory, patch.object(tools, 'HYBRID_SEARCH_TIMEOUT', .01):
            factory.return_value.search.side_effect = search
            started = time.monotonic()
            try:
                output = tools.search_runbooks.invoke({'query': 'disk'})
                self.assertLess(time.monotonic() - started, 1)
                self.assertIn('local BM25 fallback (hybrid deadline exceeded)', output)
                self.assertIn('[1] Runbook > Recovery: Current remedy', output)
            finally:
                release.set()


if __name__ == '__main__':
    unittest.main()
