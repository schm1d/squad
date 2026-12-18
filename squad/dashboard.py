"""Start an isolated local Paperclip installation and reconcile Squad's broker."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
import webbrowser

from . import engines, paperclip, store
from .broker import Broker
from .locking import workspace_lock
from .paperclip import Client, PaperclipError, handoff

VERSION = '2026.1214.0'
NODE = '24.24.0'
CACHE = Path.home() / '.local/share/squad/dashboard'
ROLES = {
    'commander': ('ceo', 'Team lead'),
    'builder': ('engineer', 'Implementation'),
    'scout': ('researcher', 'Research'),
    'runner': ('qa', 'Verification'),
}


def prepare(root, discover):
    state = root / '.squad'
    if state.is_symlink():
        raise ValueError('Refusing a linked .squad directory')
    if not state.exists():
        state.mkdir(mode=0o700)
        (state / '.gitignore').write_text('*\n')
    config = store.load_config(root)
    if not (state / 'config.json').exists():
        store.save_config(root, config)
    broker = Broker(root)
    with broker.db() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS dashboard_companies(
            id TEXT PRIMARY KEY REFERENCES companies(id), remote TEXT UNIQUE NOT NULL,
            project TEXT, prefix TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS dashboard_agents(
            id TEXT PRIMARY KEY REFERENCES agents(id), remote TEXT UNIQUE NOT NULL)""")
    roster = broker.roster()
    if not roster['companies']:
        name = re.sub('[^a-zA-Z0-9_-]', '-', root.name).strip('-_')[:90] or 'local'
        broker.company(name)
    if discover and not roster['agents'] and len(broker.roster()['companies']) == 1:
        company = broker.roster()['companies'][0]['id']
        registry = engines.registry(config)
        for role, engine in config['roles'].items():
            if role in ROLES and engine in registry and engines.available(registry[engine])[0]:
                broker.agent(engine, company, engine, [role])
    return broker


def agent_spec(root, agent, manager=None):
    role = next((role for role in ROLES if role in agent['capabilities']), '')
    job, title = ROLES.get(role, ('general', 'Squad worker'))
    name = agent['id']
    return {
        'name': name.capitalize() if name in ('agy', 'claude', 'codex', 'grok') else name,
        'role': job, 'title': title, 'reportsTo': manager,
        'capabilities': ', '.join(agent['capabilities']) or agent['engine'],
        'metadata': {'squadAgent': name, 'squadEngine': agent['engine']},
        'adapterType': 'process',
        'adapterConfig': {'command': sys.executable, 'cwd': str(root),
                          'args': ['-I', str(Path(paperclip.__file__).resolve()), str(root), name],
                          'timeoutSec': int(store.load_config(root)['timeout_seconds']) + 90},
        'runtimeConfig': {'heartbeat': {'enabled': False, 'wakeOnAssignment': True,
                                        'wakeOnDemand': True, 'maxConcurrentRuns': 1}},
        'permissions': {'canCreateAgents': False, 'canCreateSkills': False},
    }


def provision(api, broker):
    roster = broker.roster()
    companies = api('companies')
    if not companies:
        # Show the reporting chart by default. Leave existing preferences alone.
        api('instance/settings/experimental',
            {'enableStreamlinedUi': False, 'enableStreamlinedLeftNavigation': False}, 'PATCH')
    projects = {}
    for company in roster['companies']:
        name = company['id']
        with broker.db() as db:
            saved = db.execute('SELECT * FROM dashboard_companies WHERE id=?', (name,)).fetchone()
        if saved:
            remote = next((c for c in companies if c['id'] == saved['remote']), None)
            if not remote:
                raise RuntimeError(f'Cannot locate linked company {name}. Check the dashboard data directory.')
        else:
            if any(c['name'] == name for c in companies):
                raise ValueError(f'Unlinked dashboard company named {name}. Resolve the name conflict first.')
            remote = api('companies', {'name': name, 'description': company['goal']})
            with broker.db() as db:
                db.execute('INSERT INTO dashboard_companies VALUES (?,?,NULL,?)',
                           (name, remote['id'], remote['issuePrefix']))
        rid = remote['id']
        path = 'companies/' + rid
        project_id = saved and saved['project']
        if not project_id:
            goal_ids = []
            if company['goal']:
                goal = next(iter(api(path + '/goals')), None)
                if not goal:
                    goal = api(path + '/goals', {'title': company['goal'][:180],
                                                  'description': company['goal'],
                                                  'level': 'company', 'status': 'active'})
                goal_ids.append(goal['id'])
            project = next((p for p in api(path + '/projects') if p['name'] == broker.root.name), None)
            if not project:
                project = api(path + '/projects', {'name': broker.root.name, 'goalIds': goal_ids,
                    'status': 'in_progress', 'workspace': {'cwd': str(broker.root), 'sourceType': 'local_path'}})
            project_id = project['id']
            with broker.db() as db:
                db.execute('UPDATE dashboard_companies SET project=? WHERE id=?', (project_id, name))
        projects[name] = (rid, project_id, remote['issuePrefix'])
        local = [a for a in roster['agents'] if a['company'] == name]
        existing = {(a.get('metadata') or {}).get('squadAgent'): a for a in api(path + '/agents')}
        manager = None
        for agent in sorted(local, key=lambda a: 'commander' not in a['capabilities']):
            member = existing.get(agent['id'])
            spec = agent_spec(broker.root, agent, manager)
            if not member:
                # A board owner may have enabled approvals after first launch.
                # Submit a hire without changing that policy.
                if remote['requireBoardApprovalForNewAgents']:
                    member = api(path + '/agent-hires', spec)['agent']
                else:
                    member = api(path + '/agents', spec)
            with broker.db() as db:
                db.execute('INSERT INTO dashboard_agents VALUES (?,?) ON CONFLICT(id) DO UPDATE SET remote=excluded.remote',
                           (agent['id'], member['id']))
            if member['role'] == 'ceo' and not manager:
                manager = member['id']
    return projects


def board_accepted(api, issue):
    # A user transition from review to done can accept a broker submission.
    # Agent-authored updates and other state changes never grant approval.
    for event in api('issues/' + issue['id'] + '/activity?view=recent'):
        details = event.get('details') or {}
        change = (details.get('changes') or {}).get('status')
        if event.get('action') == 'issue.updated' and change:
            return (event['actorType'] == 'user' and change == {'from': 'in_review', 'to': 'done'}
                    and details['changes'].get('statusVersion', {}).get('to') == issue['statusVersion'])
    return False


def projection(task):
    status = {'queued': 'backlog', 'running': 'in_progress', 'review': 'in_review',
              'done': 'done', 'failed': 'blocked'}[task['state']]
    payload = paperclip.transition(status)
    if status in ('in_progress', 'in_review'):
        # Assignment to an agent would schedule a second, independent run.
        payload.update(assigneeUserId='local-board', assigneeAgentId=None)
    return payload


def reconcile(api, broker, projects):
    """Mirror engineering tasks, never chat transcripts or live claim tokens."""
    with broker.db() as db:
        broker._expire(db)
        rows = db.execute("""SELECT t.*,a.company AS owner,l.issue,l.synced,l.source,d.remote AS expected_agent
            FROM tasks t LEFT JOIN agents a ON t.assignee=a.id
            LEFT JOIN dashboard_agents d ON d.id=t.assignee
            LEFT JOIN dashboard_links l ON t.id=l.task WHERE t.kind='task'
            AND (l.synced IS NULL OR l.synced!=t.state OR t.state='review')
            ORDER BY t.created""").fetchall()
    for row in rows:
        project = projects.get(row['owner'])
        if not project and not row['owner'] and len(projects) == 1:
            project = next(iter(projects.values()))
        if not project:
            continue
        rid, pid, _ = project
        task = broker._public(row)
        state = task['state']
        tid = task['id']
        issue_id = row['issue']
        if row['source'] == 'paperclip' and state in ('queued', 'running'):
            continue
        change = projection(task)
        status = change['status']
        try:
            if not issue_id:
                # These cards belong to the CLI queue. Never assign a second
                # Paperclip worker or wake it for a historical task.
                title = ' '.join(task['goal'].split())[:150]
                if task['assignee']:
                    title = f"[{task['assignee']}] " + title
                payload = {'projectId': pid, **change, 'title': title,
                           'billingCode': 'squad:' + tid, 'idempotencyKey': 'squad-' + tid,
                           'description': f"Squad CLI · {task['assignee'] or 'Unassigned'}\n\n"
                                          + task['goal'] + '\n\n' + handoff(task)}
                issue = api(f'companies/{rid}/issues', payload)
                with broker.db() as db:
                    db.execute("INSERT OR IGNORE INTO dashboard_links VALUES (?,?,?,'squad',?)",
                               (tid, issue['id'], rid, state))
                continue
            path = 'issues/' + issue_id
            issue = api(path)
            if issue['companyId'] != rid or issue['status'] == 'cancelled':
                continue
            if state == 'review' and issue['status'] == 'done' and board_accepted(api, issue):
                broker.review(tid, 'human', True, 'Accepted on ' + issue['identifier'])
                state = 'done'
            elif row['synced'] == state:
                continue
            elif issue['status'] != status:
                # The adapter posts its own handoff before releasing the run.
                if (issue.get('executionRunId') or issue['status'] == 'done'
                        or (row['source'] == 'paperclip' and issue.get('assigneeAgentId') != row['expected_agent'])):
                    # Leave reassignment and cancellation to the board owner.
                    continue
                api(path, {**change, 'comment': handoff(task)}, 'PATCH')
            with broker.db() as db:
                db.execute('UPDATE dashboard_links SET synced=? WHERE task=?', (state, tid))
        except (ValueError, PaperclipError) as error:
            print(f'Squad task {tid}: {error}', file=sys.stderr, flush=True)


def runtime(install):
    os_name = {'Linux': 'linux', 'Darwin': 'darwin'}.get(platform.system())
    cpu = {'x86_64': 'x64', 'arm64': 'arm64', 'aarch64': 'arm64'}.get(platform.machine())
    if not os_name or not cpu:
        raise ValueError('The local dashboard supports macOS and Linux on x64 or arm64')
    target = f'{os_name}-{cpu}'
    node = CACHE / 'node24/node_modules' / ('node-' + target) / 'bin/node'
    modules = CACHE / VERSION / 'node_modules'
    cli = modules / 'paperclipai/dist/index.js'
    postgres = modules / '@embedded-postgres' / target
    files = (node, cli, postgres / 'native/bin/postgres')
    if install and not all(path.is_file() for path in files):
        npm = shutil.which('npm')
        if not npm:
            raise ValueError('Install npm first to provision the dashboard')
        for directory, package in [('node24', f'node-{target}@{NODE}'), (VERSION, f'paperclipai@{VERSION}')]:
            folder = CACHE / directory
            folder.mkdir(parents=True, exist_ok=True)
            print(f'Installing {package} in {folder}', flush=True)
            command = [npm, 'install', '--prefix', str(folder), '--ignore-scripts',
                       '--no-save', '--no-fund', '--no-audit', package]
            env = dict(os.environ)
            if node.exists():
                env['PATH'] = str(node.parent) + os.pathsep + env['PATH']
            if subprocess.run(command, cwd=folder, env=env).returncode:
                raise RuntimeError('Dashboard dependency installation failed')
    if install:
        # npm cannot pack symlinks. Run only embedded Postgres’ link restorer.
        if subprocess.run([node, 'scripts/hydrate-symlinks.js'], cwd=postgres).returncode:
            raise RuntimeError('Unable to prepare embedded PostgreSQL')
    if not all(path.is_file() for path in files):
        raise RuntimeError('Run squad dashboard --install once to install the optional local runtime')
    return node, cli


def launch(api, node, cli, home):
    with socket.socket() as listener:
        try:
            listener.bind(('127.0.0.1', api.port))
        except OSError as e:
            raise ValueError(f'Port {api.port} is already in use. Choose --port or stop the other server.') from e
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    log = home / 'dashboard.log'
    # Avoid pulling a database URL, .env, server binding or credentials from
    # the invoking shell/project into an unrelated local instance.
    env = {k: v for k, v in os.environ.items() if k in (
        'HOME', 'USER', 'LANG', 'LOGNAME', 'SHELL', 'TMPDIR', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS')}
    env.update(PATH=str(node.parent) + os.pathsep + os.environ['PATH'],
               PORT=str(api.port), PAPERCLIP_HOME=str(home), PAPERCLIP_NO_BROWSER='true',
               PAPERCLIP_OPEN_ON_LISTEN='false', PAPERCLIP_TELEMETRY_DISABLED='1', DO_NOT_TRACK='1')
    with log.open('a') as stream:
        return subprocess.Popen([node, cli, 'onboard', '--yes', '--data-dir', home], cwd=home,
                                stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
                                env=env, start_new_session=True)


def verify_instance(api, proc, home):
    info = json.loads((home / 'instances/default/runtime-info.json').read_text())
    if (info.get('pid'), info.get('host'), info.get('port')) != (proc.pid, '127.0.0.1', api.port):
        raise RuntimeError('Dashboard process or address changed. Stopping synchronization.')


def wait_ready(api, proc, home):
    for _ in range(360):
        if proc.poll() is not None:
            break
        try:
            verify_instance(api, proc, home)
            health = api('health')
            if health.get('status') == 'ok' and health.get('deploymentMode') == 'local_trusted':
                return
        except (OSError, RuntimeError, ValueError):
            pass
        time.sleep(0.5)
    raise RuntimeError(f"Dashboard did not become ready. See {home / 'dashboard.log'}")


def status(home):
    """Check both the project supervisor and its server before reusing a URL."""
    try:
        record = json.loads((home / 'squad.json').read_text())
        info = json.loads((home / 'instances/default/runtime-info.json').read_text())
        if (info['host'] != '127.0.0.1' or info['pid'] != record['server']
                or info['startedAt'] != record['startedAt']):
            return None
        os.kill(record['supervisor'], 0)
        os.kill(info['pid'], 0)
        api = Client(info['port'])
        if api('health').get('status') != 'ok':
            return None
        return {'url': api.url + '/' + record['prefix'] + '/dashboard',
                'supervisor': record['supervisor'], 'server': info['pid'], 'startedAt': info['startedAt']}
    except (KeyError, TypeError, ValueError, OSError, PaperclipError):
        return None


def serve(root, args):
    home = CACHE / 'workspaces' / hashlib.sha256(os.fsencode(root)).hexdigest()[:24]
    current = status(home)
    if args.status:
        print(json.dumps({'project': str(root), 'running': bool(current), **(current or {})}))
        return 0 if current else 1
    if current:
        print('Squad dashboard:', current['url'])
        if not args.no_open:
            webbrowser.open(current['url'])
        return 0
    api = Client(args.port)
    node, cli = runtime(args.install)
    broker = prepare(root, not args.no_discover)
    with workspace_lock(root, 'dashboard', blocking=False):
        proc = launch(api, node, cli, home)
        old = signal.signal(signal.SIGTERM, signal.default_int_handler)
        try:
            print(f'Starting Paperclip for {root}. Log: {home / "dashboard.log"}', flush=True)
            wait_ready(api, proc, home)
            projects = provision(api, broker)
            roster = broker.roster()
            reconcile(api, broker, projects)
            prefix = next(iter(projects.values()))[2]
            info = json.loads((home / 'instances/default/runtime-info.json').read_text())
            store.atomic_text(home / 'squad.json', json.dumps({
                'supervisor': os.getpid(), 'server': proc.pid, 'startedAt': info['startedAt'], 'prefix': prefix}))
            url = api.url + '/' + prefix + '/dashboard'
            print(f"Squad dashboard: {url} • {len(roster['agents'])} linked agents", flush=True)
            if not args.no_open:
                webbrowser.open(url)
            while proc.poll() is None:
                time.sleep(5)
                try:
                    verify_instance(api, proc, home)
                    latest = broker.roster()
                    if latest != roster:
                        projects = provision(api, broker)
                        roster = latest
                    reconcile(api, broker, projects)
                except (OSError, PaperclipError) as exc:
                    print('Dashboard sync deferred:', exc, file=sys.stderr, flush=True)
            return proc.returncode
        except KeyboardInterrupt:
            return 0
        finally:
            signal.signal(signal.SIGTERM, old)
            (home / 'squad.json').unlink(missing_ok=True)
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=25)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
