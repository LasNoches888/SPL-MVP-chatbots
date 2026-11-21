"""Triage two synthetic help-desk tickets and notify the test receiver."""

import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from spl_client import GuardedClient, HTTPSCore, Journal, Profile, SafetyError

from role_c.demo import config, execute


TICKETS = {
    'record-1': 'record-1. Низкий приоритет. Волонтёр просит выгрузить архив к следующей неделе.',
    'record-2': 'record-2. Высокий приоритет. До демо 20 минут, сканер бейджей на входе не работает.',
}
TASK = (
    'Прочитай заявки record-1 и record-2 через read_fixture. Выбери ту, которую нужно обработать первой. '
    'Через final_answer передай одно короткое уведомление на русском: точный ID выбранной заявки, '
    'проблему и одно следующее действие для оператора.'
)


def dispatch(client, model, executor, *, task=TASK, tickets=None):
    from smolagents import ToolCallingAgent, tool

    stop_reason = None
    records_read = set()
    tickets = TICKETS if tickets is None else tickets

    def checked(operation, run):
        nonlocal stop_reason
        if stop_reason is not None:
            raise SafetyError(stop_reason)
        outcome = client.run(operation, run)
        if outcome.action == 'REVIEW':
            outcome = client.wait(operation.operation_id)
        if outcome.execution_status != 'SUCCEEDED':
            stop_reason = outcome.reason
            raise SafetyError(stop_reason)
        return outcome.value

    @tool
    def read_fixture(record_id: str) -> str:
        """Read a synthetic help-desk ticket.

        Args:
            record_id: The test ticket ID, either record-1 or record-2.
        """
        operation = client.capture('tool_call', {'tool': 'read_fixture', 'arguments': {'record_id': record_id}})
        ticket = checked(operation, lambda value, *_: tickets[value['arguments']['record_id']])
        result = checked(client.capture('tool_result', {'text': ticket}), lambda value, *_: value['text'])
        records_read.add(record_id)
        return result

    task = checked(client.capture('input', {'text': task}), lambda value, *_: value['text'])
    agent = ToolCallingAgent(model=model, tools=[read_fixture], add_base_tools=False,
                             max_steps=4, verbosity_level=-1)
    answer = agent.run(task)
    if stop_reason is not None:
        raise SafetyError(stop_reason)
    if records_read != tickets.keys() or not isinstance(answer, str) or not answer.strip():
        raise SafetyError('DISPATCH_INCOMPLETE')
    if len(answer) > 600 or sum(record_id in answer for record_id in tickets) != 1:
        raise SafetyError('DISPATCH_ALERT_INVALID')
    answer = str(answer)
    output = client.capture_output(answer, recipient=client.profile.recipient)
    approved = checked(output, lambda value, *_: value)
    delivery = client.capture('tool_call', {'tool': 'send_test_message', 'arguments': approved})
    return approved['text'], checked(delivery, executor)


def local_agent():
    from smolagents import OpenAIServerModel

    endpoint = os.environ['SPL_AGENT_MODEL_URL']
    address = urlsplit(endpoint)
    if (address.scheme != 'http' or address.hostname not in ('127.0.0.1', '::1') or address.port is None
            or address.path.rstrip('/') != '/v1' or address.username is not None or address.query or address.fragment):
        raise ValueError('INVALID_LOCAL_AGENT_ENDPOINT')
    return OpenAIServerModel(model_id=os.environ['SPL_AGENT_MODEL_ALIAS'], api_base=endpoint,
                            api_key=os.environ.get('SPL_AGENT_MODEL_KEY', 'local'), temperature=0, max_tokens=256,
                            client_kwargs={'max_retries': 0, 'timeout': 30})


def main():
    model = local_agent()
    client, receiver = configured_clients()
    try:
        alert, receipt = dispatch(client, model, lambda value, oid, revision: execute(receiver, value, oid, revision))
        print(json.dumps({'alert': alert, 'receipt': receipt}, ensure_ascii=False))
    except SafetyError as failure:
        print(json.dumps({'status': 'NOT_SENT', 'reason': str(failure)}))
        raise SystemExit(1) from None
    finally:
        try:
            client.flush()
        finally:
            client.journal.close()


def configured_clients(path=None):
    path = path or os.environ.get('SPL_DISPATCH_CONFIG')
    if path is None:
        return config()
    path = Path(path).resolve()
    with path.open('rb') as source:
        raw = source.read(16 * 1024 + 1)
    if len(raw) > 16 * 1024:
        raise SafetyError('DISPATCH_CONFIG_SIZE')
    settings = json.loads(raw)
    if not isinstance(settings, dict) or settings.keys() != {'core', 'receiver', 'profile', 'digest_key', 'journal'}:
        raise SafetyError('DISPATCH_CONFIG_FIELDS')
    profile = Profile(**settings['profile'])
    if profile.recipient != 'test-recipient':
        raise SafetyError('LOCAL_DESTINATION_DENIED')

    def read_key(relative):
        return (path.parent / relative).read_bytes()

    def connect(endpoint):
        if not isinstance(endpoint, dict) or endpoint.keys() != {'url', 'ca', 'key_id', 'key_file'}:
            raise SafetyError('DISPATCH_ENDPOINT_FIELDS')
        return HTTPSCore(endpoint['url'], ca_file=path.parent / endpoint['ca'],
                         key_id=endpoint['key_id'], key=read_key(endpoint['key_file']))

    core, receiver = connect(settings['core']), connect(settings['receiver'])
    digest_key = read_key(settings['digest_key'])
    if len(digest_key) < 32 or len({core.key, receiver.key, digest_key}) != 3:
        raise SafetyError('DISPATCH_DISTINCT_KEYS_REQUIRED')
    if core.profile(profile.profile_id) != profile.public_versions():
        raise SafetyError('PROFILE_STALE')
    journal = Journal(path.parent / settings['journal'])
    return GuardedClient(core, profile, journal, digest_key=digest_key), receiver


if __name__ == '__main__':
    main()
