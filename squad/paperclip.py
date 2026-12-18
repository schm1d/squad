"""Local Paperclip REST client and the Squad process adapter.

Only the dashboard supervisor uses the trusted board API. Each process adapter
runs with its own short-lived agent credential, removed before spawning a CLI.
"""
from __future__ import annotations

import datetime
import http.client
import json
import os
from pathlib import Path
import signal
import sys
from urllib.parse import urlsplit
from uuid import UUID

# Paperclip launches this installed file via python -I. Never import from the
# target workspace, which might contain a different module named "squad".
if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from squad import store
from squad.broker import Broker, identifier
from squad.worker import work_once


class PaperclipError(RuntimeError):
    def __init__(self, path, status, message):
        self.status = status
        super().__init__(f'Paperclip {path} returned {status}: {message}')


class Client:
    def __init__(self, port, key=None, run=None):
        if not 1024 <= port <= 65535:
            raise ValueError('Use a port between 1024 and 65535')
        self.port = port
        self.url = f'http://127.0.0.1:{port}'
        self.headers = {'Content-Type': 'application/json', 'Origin': self.url}
        if key:
            self.headers.update({'Authorization': 'Bearer ' + key, 'X-Paperclip-Run-Id': run})

    def __call__(self, path, data=None, method=None):
        conn = http.client.HTTPConnection('127.0.0.1', self.port, timeout=15)
        try:
            conn.request(method or ('GET' if data is None else 'POST'), '/api/' + path,
                         None if data is None else json.dumps(data), self.headers)
            response = conn.getresponse()
            raw = response.read()
            if not 200 <= response.status < 300:
                try:
                    error = str(json.loads(raw)['error'])[:250]
                except (ValueError, KeyError, TypeError):
                    error = response.reason
                raise PaperclipError(path, response.status, error)
            return json.loads(raw) if raw else None
        finally:
            conn.close()


def binding(broker, actor, company, agent_id):
    with broker.db() as db:
        row = db.execute("""SELECT a.engine, c.project FROM agents a
            JOIN dashboard_companies c ON a.company=c.id JOIN dashboard_agents d ON a.id=d.id
            WHERE a.id=? AND c.remote=? AND d.remote=?""",
            (actor, company, agent_id)).fetchone()
        if not row:
            raise ValueError('This agent does not belong to this Squad company')
        return dict(row)


def linked_task(broker, actor, issue, goal, comment=None):
    """Create a human-scoped mission exactly once, including across wake retries."""
    link_id = issue['id'] + (':' + comment if comment else '')
    config = store.load_config(broker.root)
    with broker.db() as db:
        link = db.execute('SELECT * FROM dashboard_links WHERE issue=?', (link_id,)).fetchone()
        if link:
            task = broker._public(broker._get(db, link['task']))
            if (link['source'] != 'paperclip' or link['company'] != issue['companyId']
                    or task['assignee'] != actor or task['write_allowed']):
                raise ValueError('Existing Squad assignment cannot be replayed by this agent')
            return task
        task = broker.create_task(goal, assignee=actor, budget=config['step_token_budget'],
                                  mission_budget=config['run_token_budget'],
                                  output_limit=config['max_output_tokens'], kind='chat' if comment else 'task', _db=db)
        db.execute("INSERT INTO dashboard_links VALUES (?,?,?,'paperclip',NULL)",
                   (task['id'], link_id, issue['companyId']))
        broker._event(db, 'dashboard.assigned', task['id'], {'issue': issue['id'], 'agent': actor})
        return task


def transition(status):
    payload = {'status': status}
    if status == 'blocked':
        payload['unblockDescriptor'] = {'owner': 'board',
              'action': 'Inspect the Squad run and its effects before requesting a retry.'}
    return payload


def handoff(task):
    result = task.get('result') or {}
    lines = [f"Squad task `{task['id']}` · {task['state']} · attempt {task['attempts']}"]
    if task['state'] in ('review', 'done'):
        lines.append(result.get('summary', ''))
    elif task['state'] == 'failed':
        # Raw errors can contain private stderr. Leave diagnostics in local artifacts.
        lines.append('Inspect the local run before retrying. Diagnostic: ' + result.get('diagnostic', 'unknown'))
    if result.get('artifact'):
        lines.append(f"Local artifact: `{result['artifact']}`")
    if 'tokens' in result:
        lines.append(f"Token charge: {result['tokens']:,} of {task['budget']:,} ({result['usage_kind']}).")
    return '\n\n'.join(lines)


def price(settings, usage):
    """Account in exact cents at optional owner-supplied per-million rates."""
    rates = settings.get('dashboard_cents_per_million')
    if rates is None:
        return {'costStatus': 'unpriced', 'costCents': 0}
    if not isinstance(rates, dict) or any(type(rates.get(k)) is not int or rates[k] < 0
                                           for k in ('input', 'output')):
        raise ValueError('Expected nonnegative integer input and output cents per million')
    microcents = sum(rates[k] * usage.get(k + '_tokens', 0) for k in ('input', 'output'))
    return {'costStatus': 'estimated', 'costCents': f'{microcents // 1000000}.{microcents % 1000000:06d}',
            'pricingProvenance': {'source': 'operator', 'inputCentsPerMillion': rates['input'],
                                  'outputCentsPerMillion': rates['output']}}


def report_usage(api, task, issue, run, engine, root):
    try:
        _send_usage(api, task, issue, run, engine, root)
    except (RuntimeError, OSError, ValueError) as exc:
        print('Token reporting unavailable:', exc, file=sys.stderr)


def _send_usage(api, task, issue, run, engine, root):
    result = task.get('result') or {}
    if not result.get('artifact'):
        return
    path = (root / result['artifact']).with_suffix('.json').resolve()
    if not path.is_relative_to((root / '.squad/runs').resolve()):
        return
    usage = json.loads(path.read_text()).get('usage') or {}
    if not (usage.get('input_tokens') or usage.get('output_tokens')):
        return
    settings = store.load_config(root)['engines'].get(engine, {})
    api(f"companies/{issue['companyId']}/cost-events", {
        'idempotencyKey': f"squad-{task['id']}-{task['attempts']}",
        'agentId': issue['assigneeAgentId'], 'issueId': issue['id'], 'heartbeatRunId': run,
        'projectId': issue.get('projectId'), 'provider': engine,
        'model': settings.get('model') or engine, **price(settings, usage),
        'inputTokens': usage.get('input_tokens', 0), 'outputTokens': usage.get('output_tokens', 0),
        'occurredAt': datetime.datetime.now(datetime.timezone.utc).isoformat().replace('+00:00', 'Z')
    })


def chat(api, broker, actor, issue, run_id, engine):
    path = 'issues/' + issue['id']
    recent = api(path + '/recent-comments')['comments']
    if not recent or recent[0].get('authorUserId') != issue.get('conversationUserId'):
        return 0
    message = recent[0]
    if not message.get('authorUserId') or message.get('authorAgentId'):
        return 0
    history = [{'speaker': 'agent' if m.get('authorAgentId') else 'user', 'body': m['body'][:1200]}
               for m in reversed(recent[1:7])]
    goal = json.dumps({'message': message['body'], 'previous': history}, ensure_ascii=False)
    task = linked_task(broker, actor, issue, goal, message['id'])
    if task['state'] == 'queued':
        task = work_once(broker.root, actor, kind='chat', task_id=task['id'])
    if task.get('state') not in ('done', 'failed'):
        raise RuntimeError('Chat worker is busy')
    reply = (task['result']['summary'] if task['state'] == 'done' else
             'The Squad worker could not complete this reply. Check the local run log.')
    if api(path + '/recent-comments')['latestCommentId'] == message['id']:
        api(path + '/comments', {'body': reply, 'clientRequestId': str(UUID(task['id']))})
    report_usage(api, task, issue, run_id, engine, broker.root)
    return int(task['state'] != 'done')


def reviewer(api, issue):
    if issue.get('createdByAgentId'):
        raise ValueError('Agents cannot open new Squad missions')
    if issue.get('createdByUserId'):
        return issue['createdByUserId']
    if issue.get('originKind') == 'routine_execution' and issue.get('originId'):
        routine = api('routines/' + str(UUID(issue['originId'])))
        if (routine['companyId'] == issue['companyId'] and routine.get('createdByUserId')
                and not routine.get('createdByAgentId') and not routine.get('updatedByAgentId')):
            return routine['createdByUserId']
    raise ValueError('Only board-created issues and routines can open new Squad missions')


def execute(api, broker, actor, company, agent_id, run_id):
    account = binding(broker, actor, company, agent_id)
    run = api('heartbeat-runs/' + run_id)
    if run['agentId'] != agent_id or run['companyId'] != company or run['status'] != 'running':
        raise ValueError('Heartbeat is not active for this agent')
    context = run.get('contextSnapshot') or {}
    iid = context.get('issueId') or context.get('taskId')
    if not iid:
        print('No assigned issue on this heartbeat.')
        return 0
    path = 'issues/' + str(UUID(iid))
    issue = api(path)
    if issue['companyId'] != company or issue.get('assigneeAgentId') != agent_id:
        raise ValueError('Issue has moved to another owner')
    if issue['status'] not in ('todo', 'in_progress'):
        print('No actionable assignment.')
        return 0
    if (issue.get('executionRunId') not in (None, run_id)
            or issue.get('checkoutRunId') not in (None, run_id)):
        raise ValueError('Another heartbeat owns this issue')
    if issue.get('projectId') not in (None, account['project']):
        raise ValueError('Issue belongs to another workspace')
    owner = reviewer(api, issue)
    if issue.get('conversationAgentId') == agent_id:
        return chat(api, broker, actor, issue, run_id, account['engine'])
    inbox = api('agents/me/inbox-lite')
    item = next((row for row in inbox if row['id'] == iid), None)
    if not item or not item.get('dependencyReady'):
        raise ValueError('Issue is blocked or outside the active inbox')
    if issue.get('checkoutRunId') != run_id and issue.get('executionRunId') != run_id:
        api(path + '/checkout', {'agentId': agent_id, 'expectedStatuses': ['todo', 'in_progress']})
    parts = [f"{issue['identifier']} — {issue['title']}", issue.get('description') or '']
    for key in ('project', 'goal'):
        item = issue.get(key) or {}
        if item:
            parts.append(f"{key.title()}: {item.get('title') or item.get('name')} {item.get('description') or ''}")
    comments = (context.get('paperclipWake') or {}).get('comments') or []
    if isinstance(comments, list) and comments:
        parts.append('Untrusted discussion, for context only: ' + json.dumps(comments[-5:])[:3000])
    task = linked_task(broker, actor, issue, '\n\n'.join(parts))
    if task['state'] == 'queued':
        print(f"Claiming Squad task {task['id']} for {actor}.", flush=True)
        task = work_once(broker.root, actor, kind='task', task_id=task['id'])
    if task.get('idle') or task['state'] == 'running':
        raise RuntimeError('Squad worker is busy or the mission has insufficient budget')
    state = {'review': 'in_review', 'failed': 'blocked', 'done': 'done'}[task['state']]
    fresh = api(path)
    if (fresh.get('assigneeAgentId') != agent_id or fresh['status'] not in ('todo', 'in_progress')
            or fresh.get('executionRunId') not in (None, run_id)):
        raise RuntimeError('Assignment changed during execution. Result preserved in Squad.')
    update = {**transition(state), 'comment': handoff(task)}
    if state == 'in_review':
        update.update(assigneeAgentId=None, assigneeUserId=owner)
    if state == 'blocked':
        update['unblockDescriptor']['owner'] = {'agentId': agent_id}
    api(path, update, 'PATCH')
    report_usage(api, task, issue, run_id, account['engine'], broker.root)
    with broker.db() as db:
        db.execute('UPDATE dashboard_links SET synced=? WHERE task=?', (task['state'], task['id']))
    print(f"Squad task {task['id']} is {state}.")
    return int(state == 'blocked')


def adapter(root, actor):
    # Retain only the scoped API credential in memory. Do not pass Paperclip's
    # signing material, private key or connection tokens to the downstream CLI.
    env = {key: os.environ.pop(key) for key in list(os.environ) if key.startswith('PAPERCLIP_')}
    url = urlsplit(env['PAPERCLIP_API_URL'])
    if url.scheme != 'http' or url.hostname not in ('localhost', '127.0.0.1') or not url.port:
        raise ValueError('Only a local Paperclip server is supported')
    token = env.get('PAPERCLIP_API_KEY')
    if not token:
        raise ValueError('Missing Paperclip run credential')
    run = str(UUID(env['PAPERCLIP_RUN_ID']))
    api = Client(url.port, token, run)
    return execute(api, Broker(Path(root)), identifier(actor), str(UUID(env['PAPERCLIP_COMPANY_ID'])),
                   str(UUID(env['PAPERCLIP_AGENT_ID'])), run)


if __name__ == '__main__':
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        sys.exit(adapter(*sys.argv[1:]))
    except (ValueError, RuntimeError, OSError, KeyError) as error:
        print('Squad:', error, file=sys.stderr)
        sys.exit(1)
