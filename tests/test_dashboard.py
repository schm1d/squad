"""Broker invariants and an optional, offline Paperclip integration test."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
import os
import socket
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from squad import dashboard, paperclip, store
from squad.messaging import conversation


class DashboardTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / 'workspace with spaces'
        self.root.mkdir()
        self.b = dashboard.prepare(self.root, False)
        self.company = self.b.roster()['companies'][0]['id']
        self.b.agent('builder', self.company, 'fixture', ['builder'])
        self.issue = {'id': str(uuid4()), 'companyId': str(uuid4())}

    def link(self):
        return paperclip.linked_task(self.b, 'builder', self.issue, 'Review source')

    def test_worker_skill_index_is_company_scoped_and_optional(self):
        from squad.skills import skill_hint
        from squad.worker import work_once
        company_id = self.issue['companyId']
        folder = self.root / '.squad' / 'floor-skills' / company_id
        skill = folder / 'pool-abc' / 'api-design' / 'SKILL.md'
        skill.parent.mkdir(parents=True)
        skill.write_text('Guide content')
        (folder / 'INDEX.tsv').write_text('pool-abc/api-design/SKILL.md\tAPI design\n'
                                          '../../secret/SKILL.md\tAPI design\n')
        self.assertEqual(skill_hint(self.b, 'builder', 'API design'), '')
        with self.b.db() as db:
            db.execute('INSERT INTO dashboard_companies VALUES (?,?,NULL,?)', (self.company, company_id, 'TEST'))
        self.b.create_task('Use $api-design', assignee='builder')
        result = {'engine': 'fixture', 'ok': True, 'stdout': '{"summary":"Done"}'}
        with patch('squad.worker.engines.run_engine', return_value=result) as run:
            work_once(self.root, 'builder')
        prompt = run.call_args.args[1]
        self.assertIn(str(skill.relative_to(self.root)), prompt)
        self.assertIn('INDEX.tsv', prompt)
        self.assertNotIn('secret', prompt)
        self.assertNotIn('Guide content', prompt)
        skill.unlink()
        skill.symlink_to(self.root / '.squad' / 'config.json')
        self.assertNotIn('api-design', skill_hint(self.b, 'builder', 'API design'))

    def test_heartbeat_replay_and_claim_isolation(self):
        other = self.b.create_task('Earlier task', assignee='builder')
        with ThreadPoolExecutor(max_workers=4) as pool:
            ids = list(pool.map(lambda _: self.link()['id'], range(8)))
        self.assertEqual(len(set(ids)), 1)
        self.assertEqual(len(self.b.budgets()), 2)
        task = self.b.claim('builder', task_id=ids[0])
        self.assertFalse(task['write_allowed'])
        self.assertEqual(task['id'], ids[0])
        self.assertIsNone(self.b.claim('builder', task_id=ids[0]))
        self.b.complete(task['id'], 'builder', task['claim_token'], 'Private raw stderr', ok=False)
        failed = self.link()
        self.assertEqual(failed['attempts'], 1)
        self.assertNotIn('Private raw stderr', paperclip.handoff(failed))
        self.assertEqual(self.b.claim('builder')['id'], other['id'])

    def test_ordinary_worker_skips_dashboard_assignments(self):
        task = self.link()
        self.assertIsNone(self.b.claim('builder'))
        with self.assertRaises(ValueError):
            paperclip.linked_task(self.b, 'different', self.issue, 'Changed assignment')
        with self.assertRaises(ValueError):
            paperclip.linked_task(self.b, 'builder', dict(self.issue, companyId='different'), 'Changed company')
        self.assertEqual(self.b.task(task['id'])['attempts'], 0)

    def test_chat_turns_use_separate_links_and_never_project(self):
        goal = json.dumps({'message': 'Hi', 'previous': []})
        def turn(comment):
            return paperclip.linked_task(self.b, 'builder', self.issue, goal, comment)
        first = turn('a')
        self.assertEqual(first['id'], turn('a')['id'])
        self.assertNotEqual(first['id'], turn('b')['id'])
        self.assertEqual(first['kind'], 'chat')
        self.assertIn('Hi', conversation(self.b, first, {})[0])
        dashboard.reconcile(lambda *_: self.fail('projected chat'), self.b,
                            {self.company: ('org', 'project', 'TAG')})

    def test_acceptance_requires_a_matching_user_transition(self):
        issue = {**self.issue, 'statusVersion': 3}
        change = {'status': {'from': 'in_review', 'to': 'done'}, 'statusVersion': {'to': 3}}
        event = {'action': 'issue.updated', 'actorType': 'user', 'details': {'changes': change}}
        def accepted(**overrides):
            return dashboard.board_accepted(lambda _: [{**event, **overrides}], issue)
        self.assertTrue(accepted())
        self.assertFalse(accepted(actorType='agent'))
        change['statusVersion']['to'] = 2
        self.assertFalse(accepted())
        self.assertFalse(accepted(details={}))

    def test_only_owner_created_routines_issue_missions(self):
        issue = dict(self.issue, originKind='routine_execution', originId=str(uuid4()))
        routine = {'companyId': self.issue['companyId'], 'createdByUserId': 'local-board'}
        self.assertEqual(paperclip.reviewer(lambda _: routine, issue), 'local-board')
        for changes in ({'createdByAgentId': 'agent'}, {'updatedByAgentId': 'agent'}, {'companyId': 'x'}):
            with self.assertRaises(ValueError):
                paperclip.reviewer(lambda _: {**routine, **changes}, issue)
        with self.assertRaises(ValueError):
            paperclip.reviewer(None, dict(issue, createdByAgentId='agent'))

    def test_scoped_environment_and_loopback(self):
        with patch.dict(os.environ, {'PAPERCLIP_API_URL': 'http://127.0.0.1:3100',
                'PAPERCLIP_API_KEY': 'private', 'PAPERCLIP_AGENT_PRIVATE_KEY': 'private',
                'PAPERCLIP_RUN_ID': str(uuid4()), 'PAPERCLIP_COMPANY_ID': str(uuid4()),
                'PAPERCLIP_AGENT_ID': str(uuid4())}):
            with patch('squad.paperclip.execute') as run:
                paperclip.adapter(self.root, 'builder')
                self.assertTrue(run.called)
                self.assertFalse(any(k.startswith('PAPERCLIP_') for k in os.environ))
            os.environ['PAPERCLIP_API_URL'] = 'https://outside.example:3100'
            with self.assertRaisesRegex(ValueError, 'local'):
                paperclip.adapter(self.root, 'builder')

    def test_no_discovery_on_existing_roster(self):
        roster = self.b.roster()
        self.assertEqual(dashboard.prepare(self.root, True).roster(), roster)
        self.assertFalse((self.root / 'TEAM.md').exists())
        self.assertEqual((self.root / '.squad/.gitignore').read_text(), '*\n')

    def test_spend_is_unpriced_unless_rates_are_supplied(self):
        usage = {'input_tokens': 1250, 'output_tokens': 40}
        self.assertEqual(paperclip.price({}, usage)['costStatus'], 'unpriced')
        cost = paperclip.price({'dashboard_cents_per_million': {'input': 100, 'output': 300}}, usage)
        self.assertEqual(cost['costCents'], '0.137000')
        self.assertEqual(cost['costStatus'], 'estimated')
        with self.assertRaises(ValueError):
            paperclip.price({'dashboard_cents_per_million': {'input': -1, 'output': 100}}, usage)

    def test_binding_is_per_company_and_agent(self):
        with self.b.db() as db:
            db.execute('INSERT INTO dashboard_companies VALUES (?,?,?,?)', (self.company, 'org', 'project', 'TAG'))
            db.execute('INSERT INTO dashboard_agents VALUES (?,?)', ('builder', 'remote'))
        self.assertEqual(paperclip.binding(self.b, 'builder', 'org', 'remote')['engine'], 'fixture')
        with self.assertRaises(ValueError):
            paperclip.binding(self.b, 'builder', 'org', 'foreign')
        with self.assertRaises(ValueError):
            paperclip.binding(self.b, 'builder', 'other', 'remote')

    def test_status_does_not_create_workspace(self):
        empty = self.root / 'empty'
        self.assertIsNone(dashboard.status(empty))
        self.assertFalse(empty.exists())

    def test_mirror_cli(self):
        task = self.b.create_task('Review', assignee='builder')
        self.check_cli_projection(task)

    def check_cli_projection(self, task, api=None, projects=None):
        linked = {}
        def fake(path, data=None, method=None):
            if data:
                self.assertNotIn('claim_token', json.dumps(data))
                self.assertNotIn('result', data)
                self.assertIsNone(data.get('assigneeAgentId'))
                linked.update(data, id='ticket', companyId='org')
            return linked
        projects = projects or {self.company: ('org', 'project', 'TAG')}
        sync = lambda: dashboard.reconcile(api or fake, self.b, projects)
        sync()
        with self.b.db() as db:
            issue = db.execute('SELECT issue FROM dashboard_links WHERE task=?', (task['id'],)).fetchone()[0]
        current = lambda: (api or fake)('issues/' + issue)
        self.assertEqual(current()['status'], 'backlog')
        claimed = self.b.claim('builder', task_id=task['id'])
        sync()
        self.assertEqual(current()['status'], 'in_progress')
        self.b.complete(task['id'], 'builder', claimed['claim_token'], 'Test results')
        sync()
        self.assertEqual(current()['status'], 'in_review')
        self.b.review(task['id'], 'human', True)
        sync()
        self.assertEqual(current()['status'], 'done')

    @unittest.skipUnless(os.getenv('SQUAD_TEST_PAPERCLIP') == '1', 'optional local Paperclip runtime')
    def test_real_dashboard(self):
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            api = paperclip.Client(sock.getsockname()[1])
        home = self.root.parent / 'paperclip'
        proc = dashboard.launch(api, *dashboard.runtime(False), home)
        def stop():
            proc.terminate()
            proc.wait(timeout=30)
        self.addCleanup(stop)
        dashboard.wait_ready(api, proc, home)
        config = store.load_config(self.root)
        config['engines']['fixture'] = {'transport': 'custom', 'allow_advisory_read_only': True,
            'dashboard_cents_per_million': {'input': 100, 'output': 300},
            'argv': [sys.executable, '-I', '-c',
                     'import os; assert not any(k.startswith("PAPERCLIP_") for k in os.environ); print("Fixture reply")']}
        store.save_config(self.root, config)
        projects = dashboard.provision(api, self.b)
        self.assertEqual(dashboard.provision(api, self.b), projects)
        org, project, _ = projects[self.company]
        base = 'companies/' + org
        agents = api(base + '/agents')
        self.assertEqual(len(agents), 1)
        agent = agents[0]['id']
        def wait_for(read):
            for _ in range(60):
                value = read()
                if value:
                    return value
                time.sleep(.5)
            self.fail('Timed out waiting for the local fixture')
        issue = api(base + '/issues', {'projectId': project, 'status': 'todo',
                    'title': 'Test worker', 'assigneeAgentId': agent})
        path = 'issues/' + issue['id']
        wait_for(lambda: api(path)['status'] == 'in_review')
        self.assertIn('Fixture reply', api(path + '/recent-comments')['comments'][0]['body'])
        api(path, {'status': 'done'}, 'PATCH')
        dashboard.reconcile(api, self.b, projects)
        self.assertEqual(self.b.tasks()[0]['state'], 'done')
        chat = api(base + '/chats/' + agent, {})
        path = 'issues/' + chat['id']
        api(path + '/comments', {'clientRequestId': str(uuid4()), 'body': 'Test chat'})
        wait_for(lambda: any(c['body'] == 'Fixture reply' for c in api(path + '/recent-comments')['comments']))
        task = self.b.create_task('CLI task', assignee='builder')
        self.check_cli_projection(task, api, projects)
