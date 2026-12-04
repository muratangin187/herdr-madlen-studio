"""Regression coverage for the ACP wire contract and process-scoped controls."""
import io
import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

import agy_session
import antigravity
import bridge


SCHEMA = {
    'type': 'object',
    'required': ['q1'],
    'properties': {
        'q1': {'type': 'array', 'title': 'Colors?',
               'items': {'anyOf': [{'const': '1', 'title': 'Red'}, {'const': '2', 'title': 'Blue'}]}},
        'q1_other': {'type': 'string', 'title': 'Other'},
    },
}


class AntigravityTests(unittest.TestCase):
    def setUp(self):
        self.process = SimpleNamespace(stdin=io.BytesIO())
        self.session = agy_session.Session(self.process)
        self.session.sid = 'session-a'
        self.session.loading = False

    def wire(self):
        return [json.loads(line) for line in self.process.stdin.getvalue().splitlines()]

    def dispatch(self, action, **kwargs):
        return self.session.dispatch(dict(pid=os.getpid(), session='session-a', action=action, **kwargs))

    def provider_request(self, method, id='rpc-1', **params):
        self.session.incoming(dict(method=method, id=id, params=dict(sessionId='session-a', **params)))
        return self.dispatch('snapshot')['requests'][-1]

    def test_negotiates_form_capability_and_loads_only_explicit_session(self):
        self.session.sid = None
        self.session.loading = True
        self.session.resume = str(uuid4())
        self.session.initialize()
        self.session.incoming(dict(id=1, result={'protocolVersion': 1}))
        initialize, load = self.wire()
        self.assertEqual(initialize['params']['clientCapabilities']['elicitation'], {'form': {}})
        self.assertEqual(load['method'], 'session/load')
        self.assertEqual(load['params']['sessionId'], self.session.resume)

    def test_question_preserves_multiple_selections_and_custom_text(self):
        prompt = self.provider_request('elicitation/create', mode='form', requestedSchema=SCHEMA)
        self.assertEqual(self.session.status, 'blocked')
        key = prompt['fingerprint']
        with self.assertRaises(ValueError):
            self.dispatch('answer', fingerprint=key, choice='accept', value={'q1': ['3']})
        self.assertEqual(self.wire(), [])
        self.dispatch('answer', fingerprint=key, choice='accept', value={'q1': ['2', '1'], 'q1_other': '  Lilac  '})
        self.assertEqual(self.wire()[-1], {'jsonrpc': '2.0', 'id': 'rpc-1', 'result': {
            'action': 'accept', 'content': {'q1': ['2', '1'], 'q1_other': '  Lilac  '}}})
        self.assertIn('Blue, Red', self.dispatch('snapshot')['messages'][-1]['text'])
        with self.assertRaises(ValueError):
            self.dispatch('answer', fingerprint=key, choice='accept', value={'q1': ['1']})

    def test_native_review_uses_provider_option_ids_and_displays_the_diff(self):
        p = self.provider_request('session/request_permission',
            toolCall={'kind': 'edit', 'title': 'Update sample.txt', 'content': [
                {'type': 'diff', 'path': 'sample.txt', 'oldText': 'old', 'newText': 'new'}]},
            options=[{'optionId': 'ok-1', 'kind': 'allow_once', 'name': 'Allow once'},
                     {'optionId': 'no-1', 'kind': 'reject_once', 'name': 'Reject'}])
        self.assertEqual(p['kind'], 'review')
        self.assertIn('-old\n+new', p['detail'])
        with self.assertRaises(ValueError):
            self.dispatch('answer', fingerprint=p['fingerprint'], choice='select', value='1')
        self.dispatch('answer', fingerprint=p['fingerprint'], choice='select', value='no-1')
        self.assertEqual(self.wire()[-1]['result'], {'outcome': {'outcome': 'selected', 'optionId': 'no-1'}})

    def test_cancel_answers_every_pending_request_and_invalidates_old_cards(self):
        p = self.provider_request('session/request_permission', id=10,
            toolCall={'kind': 'execute', 'title': 'Harmless command'},
            options=[{'optionId': 'ok', 'kind': 'allow_once', 'name': 'Allow once'}])
        self.provider_request('elicitation/create', id=11, mode='form', requestedSchema=SCHEMA)
        self.dispatch('cancel')
        self.assertEqual(self.wire()[0]['method'], 'session/cancel')
        self.assertEqual(self.wire()[1]['result'], {'outcome': {'outcome': 'cancelled'}})
        self.assertEqual(self.wire()[2]['result'], {'action': 'cancel'})
        self.assertEqual(self.dispatch('snapshot')['requests'], [])
        with self.assertRaises(ValueError):
            self.dispatch('answer', fingerprint=p['fingerprint'], choice='select', value='ok')

    def test_artifact_waits_for_completion_and_sends_feedback_to_the_right_turn(self):
        event = dict(sessionUpdate='tool_call', toolCallId='plan', name='write_file', status='in_progress',
                     rawInput={'Path': '/tmp/plan.md', 'Content': '# Plan',
                               'ArtifactMetadata': {'RequestFeedback': True, 'Summary': 'Draft plan'}})
        self.session.update(event)
        self.assertEqual(len(self.dispatch('snapshot')['messages']), 1)
        self.session.update(dict(sessionUpdate='tool_call_update', toolCallId='plan', status='completed'))
        artifact = self.dispatch('snapshot')['messages'][-1]
        self.assertEqual(artifact['role'], 'artifact')
        self.assertEqual(artifact['path'], '/tmp/plan.md')
        with self.assertRaises(ValueError):
            self.dispatch('review', artifact=artifact['id'], choice='revise', note='')
        self.dispatch('review', artifact=artifact['id'], choice='revise', note='Remove step 2')
        self.assertEqual(self.wire()[-1]['method'], 'session/prompt')
        self.assertIn('Artifact: /tmp/plan.md\nFeedback: Remove step 2', self.wire()[-1]['params']['prompt'][0]['text'])
        self.assertEqual(artifact['decision'], 'Düzeltme istendi')

    def test_send_queue_steering_and_cancel_preserve_delivery_identity(self):
        self.assertTrue(self.dispatch('send', text='hello', delivery_id='one')['ok'])
        self.assertTrue(self.dispatch('send', text='queued', delivery_id='two')['deferred'])
        self.assertTrue(self.dispatch('send', text='steer', delivery_id='three', mode='steer')['ok'])
        self.assertTrue(self.dispatch('send', text='steer', delivery_id='three', mode='steer')['ok'])
        self.assertEqual(len(self.wire()), 2)
        self.assertEqual([m['delivery_id'] for m in self.dispatch('snapshot')['messages']], ['one', 'three'])
        for id in (1, 2):
            self.session.incoming(dict(id=id, result={'stopReason': 'end_turn'}))
        self.assertEqual(self.session.status, 'done')

    def test_bridge_routes_only_the_verified_machine_and_process(self):
        token = uuid4().hex
        metadata = {'foreground': {'pid': 123, 'argv': ['python3', '/tmp/agy_session.py', '--madlen-agy', token]}}
        with patch.object(antigravity, 'remote', return_value={'ok': True}) as remote:
            self.assertTrue(antigravity.request('xps/t7', metadata, 'answer', session='session-a')['ok'])
            machine, _, payload = remote.call_args.args
            self.assertEqual((machine, payload['token'], payload['pid']), ('xps', token, 123))
        with patch.object(antigravity, 'request') as request:
            with self.assertRaisesRegex(ValueError, 'işlemi değişti'):
                bridge.send_antigravity('t7', metadata, 'session-a', 'test', [], 'normal', 'outbox-1', 'old')
            request.assert_not_called()
        with self.assertRaises(ValueError):
            self.session.dispatch(dict(pid=os.getpid()+1, session='session-a', action='snapshot'))
