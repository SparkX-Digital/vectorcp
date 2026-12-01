import copy
import json
import unittest
from unittest.mock import patch

from test_boundaries import BoundaryTests as Fixture
from test_databases import DatabaseBoundaries as DatabaseFixture
from test_distribution import DistributionTests as DistributionFixture
from vectorcp.core import Fault
from vectorcp.databases import STRUCTURE_LIMITS, literal


TABLE = {'kind': 'BASE TABLE', 'engine': 'InnoDB', 'collation': 'utf8mb4_general_ci'}
COLUMN = {'name': 'id', 'position': 1, 'type': 'int(11)', 'type_truncated': 0,
          'nullable': 0, 'default': None, 'default_truncated': 0, 'extra': 'auto_increment', 'collation': None}
INDEX = {'name': 'PRIMARY', 'position': 1, 'column': 'id', 'unique': 1, 'method': 'BTREE', 'prefix': None, 'order': 'A'}
FOREIGN = {'name': 'parent', 'position': 1, 'column': 'parent_id', 'table': 'parents',
           'referenced_column': 'id', 'update': 'RESTRICT', 'delete': 'CASCADE'}


def metadata(slot, credentials, sql):
    for source, rows in (('information_schema.TABLES', [TABLE]), ('information_schema.COLUMNS', [COLUMN]),
                         ('information_schema.STATISTICS', [INDEX]), ('information_schema.KEY_COLUMN_USAGE', [FOREIGN])):
        if source in sql:
            return copy.deepcopy(rows)
    raise AssertionError('Unexpected metadata query')


class DatabaseStructureTests(unittest.TestCase):
    setUp = Fixture.setUp
    tearDown = Fixture.tearDown
    call = Fixture.call
    refused = Fixture.refused
    enable = DatabaseFixture.enable

    def inspect(self, **extra):
        return self.call(self.alice, 'databases.structure', dict(site_id=self.a_site, table='records', **extra), csrf='')

    def test_reads_as_the_selected_application_user_without_root_sql_or_data_changes(self):
        self.enable()
        private = self.engine.state / ('hosting/database-%d.json' % self.a_site)
        before = private.read_bytes()
        with self.engine.db() as db:
            original = {t: [tuple(r) for r in db.execute('SELECT * FROM ' + t)] for t in ('sites', 'database_users', 'audit', 'jobs')}
        with patch.object(self.engine.hosting, 'start_db'), patch.object(self.engine.databases, 'rows', side_effect=metadata) as rows, patch.object(self.engine.hosting, 'sql') as root:
            result = self.inspect()
            self.assertTrue(result['read_only'])
            self.assertEqual(result['limits'], STRUCTURE_LIMITS)
            self.assertEqual(result['columns'], [COLUMN])
            self.assertEqual(result['indexes'], [INDEX])
            self.assertEqual(result['foreign_keys'], [FOREIGN])
            self.assertEqual(set(result), {'name', 'table', 'kind', 'engine', 'collation', 'columns', 'indexes', 'foreign_keys', 'limits', 'read_only'})
            self.assertNotIn(json.loads(before)['password'], json.dumps(result))
            for call in rows.call_args_list:
                self.assertEqual(call.args[0], '01')
                self.assertEqual(call.args[1]['username'], 'site_%d' % self.a_site)
                self.assertTrue(call.args[2].startswith('SELECT JSON_OBJECT('))
            root.assert_not_called()
        self.assertEqual(private.read_bytes(), before)
        with self.engine.db() as db:
            self.assertEqual(original, {t: [tuple(r) for r in db.execute('SELECT * FROM ' + t)] for t in original})

    def test_cross_customer_forged_owner_and_unauthenticated_access_fail_before_database_start(self):
        self.enable()
        with patch.object(self.engine.hosting, 'start_db') as start, patch.object(self.engine.databases, 'rows') as rows:
            self.refused(404, lambda: self.call(self.bob, 'databases.structure', {'site_id': self.a_site, 'table': 'records'}, role='admin', user_id=self.admin['user']['id']))
            self.refused(401, lambda: self.call(self.alice, 'databases.structure', {'site_id': self.a_site, 'table': 'records'}, token='invalid'))
            start.assert_not_called(); rows.assert_not_called()

    def test_invalid_or_extra_selectors_fail_before_database_start(self):
        self.enable()
        with patch.object(self.engine.hosting, 'start_db') as start:
            for table in (None, '', 'x' * 65, [], 1, '\0', '\ud800'):
                self.refused(400, lambda: self.call(self.alice, 'databases.structure', {'site_id': self.a_site, 'table': table}))
            for key in ('sql', 'schema', 'username', 'apply'):
                self.refused(400, lambda: self.inspect(**{key: 'untrusted'}))
            start.assert_not_called()

    def test_odd_table_names_remain_hex_literals_and_every_query_is_schema_scoped(self):
        self.enable()
        table = " x`'; DROP TABLE records; --"
        name = 'site_%d' % self.a_site
        with patch.object(self.engine.hosting, 'start_db'), patch.object(self.engine.databases, 'rows', side_effect=metadata) as rows:
            self.call(self.alice, 'databases.structure', {'site_id': self.a_site, 'table': table})
        for call in rows.call_args_list:
            sql = call.args[2]
            self.assertNotIn(table, sql)
            self.assertIn('TABLE_SCHEMA=' + literal(name), sql)
            self.assertIn('TABLE_NAME=' + literal(table), sql)
        foreign = rows.call_args_list[-1].args[2]
        self.assertIn('k.REFERENCED_TABLE_SCHEMA=' + literal(name), foreign)
        self.assertIn('r.UNIQUE_CONSTRAINT_SCHEMA=' + literal(name), foreign)
        self.assertIn('r.TABLE_NAME=k.TABLE_NAME', foreign)

    def test_absent_or_disappearing_tables_fail_without_returning_partial_metadata(self):
        self.enable()
        with patch.object(self.engine.hosting, 'start_db'), patch.object(self.engine.databases, 'rows', return_value=[]):
            self.refused(404, self.inspect)
        with patch.object(self.engine.hosting, 'start_db'), patch.object(self.engine.databases, 'rows', side_effect=[[TABLE], []]):
            self.refused(409, self.inspect)

    def test_oversized_sets_fail_before_showing_incomplete_composite_keys(self):
        self.enable()
        for column_count, index_count, foreign_count in ((201, 0, 0), (1, 257, 0), (1, 1, 129)):
            with self.subTest(columns=column_count, indexes=index_count, foreign=foreign_count), patch.object(self.engine.hosting, 'start_db'), patch.object(self.engine.databases, 'rows', side_effect=[[TABLE], [COLUMN] * column_count, [INDEX] * index_count, [FOREIGN] * foreign_count]):
                self.refused(409, self.inspect)
        with patch.object(self.engine.hosting, 'start_db'), patch.object(self.engine.databases, 'rows', side_effect=[[TABLE], [COLUMN] * 200, [INDEX] * 256, [FOREIGN] * 128]):
            self.assertEqual(len(self.inspect()['foreign_keys']), 128)

    def test_views_and_default_values_are_not_reinterpreted_as_sql_or_html(self):
        self.enable()
        values = [None, 'NULL', "'NULL'", "''", 'current_timestamp()', '<script>default</script>']
        columns = [dict(COLUMN, name='c%d' % i, default=v, nullable=1) for i, v in enumerate(values)]
        with patch.object(self.engine.hosting, 'start_db'), patch.object(self.engine.databases, 'rows', side_effect=[[dict(TABLE, kind='VIEW', engine=None)], columns, [], []]):
            result = self.inspect()
        self.assertEqual([c['default'] for c in result['columns']], values)
        self.assertEqual(result['kind'], 'VIEW'); self.assertEqual(result['indexes'], [])

    def test_metadata_client_retains_statement_timeout_output_bounds_and_generic_failure(self):
        self.enable()
        with patch.object(self.engine.hosting, 'start_db'), patch.object(self.engine.databases, 'client', side_effect=Fault('The database rejected this operation. Check the SQL format and database permissions.', 409)) as client:
            self.refused(409, self.inspect)
            self.assertTrue(client.call_args.args[2].startswith(b'SET STATEMENT max_statement_time=5 FOR SELECT'))


class DatabaseStructureHierarchyTests(unittest.TestCase):
    distribution_setup = DistributionFixture.setUp
    tearDown = DistributionFixture.tearDown
    call = DistributionFixture.call
    plan = DistributionFixture.plan
    customer = DistributionFixture.customer
    denied = DistributionFixture.denied

    def setUp(self):
        self.distribution_setup()
        self.e.hosting.enabled = True
        with self.e.db() as db:
            db.execute('UPDATE users SET hosting_slot=1 WHERE id=?', (self.cid,))
            db.execute('UPDATE sites SET database_name=? WHERE id=?', ('site_%d' % self.sid, self.sid))
        folder = self.e.state / 'hosting'; folder.mkdir(exist_ok=True)
        import secrets
        (folder / ('database-%d.json' % self.sid)).write_text(json.dumps({'name': 'site_%d' % self.sid, 'username': 'site_%d' % self.sid, 'password': secrets.token_urlsafe(32)}))

    def test_owner_delegated_reseller_and_customer_work_but_unrelated_reseller_scope_fails(self):
        data = {'site_id': self.sid, 'table': 'records'}
        with patch.object(self.e.hosting, 'start_db'), patch.object(self.e.databases, 'rows', side_effect=metadata):
            for actor in (self.admin, self.reseller, self.client):
                self.assertTrue(self.call(actor, 'databases.structure', data)['read_only'])
            self.denied(404, lambda: self.call(self.other, 'databases.structure', data))
            self.denied(404, lambda: self.call(self.reseller, 'databases.structure', dict(data, site_id=self.other_site)))

    def test_busy_account_and_inherited_plan_restrictions_stop_reads_before_database_start(self):
        data = {'site_id': self.sid, 'table': 'records'}
        with self.e.db() as db:
            db.execute("INSERT INTO jobs VALUES('structurebusy',?,?,?,'running','Test',1,1)", (self.cid, self.sid, 'hosting.php'))
        with patch.object(self.e.hosting, 'start_db') as start:
            self.denied(409, lambda: self.call(self.reseller, 'databases.structure', data))
            with self.e.db() as db:
                db.execute("DELETE FROM jobs WHERE id='structurebusy'")
                db.execute('UPDATE plans SET allow_databases=0 WHERE id=?', (self.rplan,))
            self.denied(403, lambda: self.call(self.client, 'databases.structure', data))
            start.assert_not_called()


del Fixture, DatabaseFixture, DistributionFixture
