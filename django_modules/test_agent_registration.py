"""FR-4: a worker registers with the master by sending its name, model and hardware."""
import argparse
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.staticfiles import finders
from django.test import Client, LiveServerTestCase, SimpleTestCase, TestCase, override_settings

from .agent_registration import clean_hardware
from .models import APIConnection, Agent, Workspace as WorkspaceRow
from .workspace_api import APIError
from worker import task_runner
from worker import worker as worker_script
from worker.worker import DEFAULTS, WorkerError, detect_hardware, load_config

HARDWARE = {'os': 'Windows 11', 'cpu': 'AMD64', 'cpuCount': 16, 'ramGb': 15.8, 'gpu': 'NVIDIA GeForce RTX 4060', 'vramGb': 8.0}
BODY = {'name': 'demir', 'modelName': 'qwen2.5-coder:7b', 'hardware': HARDWARE, 'contextWindow': 16384}


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True, WORKER_REGISTRATION_TOKEN='', FR16_WORKER_TOKENS={})
class RegistrationApiTests(TestCase):
    def setUp(self):
        WorkspaceRow.objects.get_or_create(pk=1)
        self.client = Client(enforce_csrf_checks=True)  # workers send no CSRF token

    def register(self, client=None, **changes):
        body = {key: value for key, value in {**BODY, **changes}.items() if value is not ...}
        return (client or self.client).post('/api/agents/register/', json.dumps(body), content_type='application/json')

    def test_new_worker_is_created_with_name_model_and_hardware(self):
        response = self.register(role='BACKEND', machine='Demir laptop')
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()['data']
        self.assertEqual((data['name'], data['modelName'], data['contextWindow'], data['role'], data['machine']),
                         ('demir', 'qwen2.5-coder:7b', 16384, 'BACKEND', 'Demir laptop'))
        self.assertEqual((data['hardware'], data['created'], data['tokenConfigured'], data['online']), (HARDWARE, True, False, False))
        agent = Agent.objects.get()
        self.assertEqual((agent.hardware, agent.status, agent.api_connection), (HARDWARE, 'OFFLINE', None))
        listed = self.client.get('/api/agents/').json()['data']
        self.assertEqual([(item['name'], item['hardware']) for item in listed], [('demir', HARDWARE)])

    def test_registering_again_updates_the_same_specialist(self):
        first = self.register().json()['data']
        Agent.objects.update(role='TESTING', machine='kept')
        again = self.register(name='  DEMIR ', modelName='qwen2.5-coder:3b', hardware={'os': 'Linux 6.8'}, contextWindow=...)
        self.assertEqual(again.status_code, 200, again.content)
        data = again.json()['data']
        self.assertEqual((data['id'], data['created'], data['name']), (first['id'], False, 'demir'))
        self.assertEqual((data['modelName'], data['hardware'], data['contextWindow']), ('qwen2.5-coder:3b', {'os': 'Linux 6.8'}, 16384))
        self.assertEqual((data['role'], data['machine']), ('TESTING', 'kept'))  # not sent, so not changed
        self.assertEqual(Agent.objects.count(), 1)

    def test_fields_left_out_on_update_are_kept(self):
        self.register()
        again = self.register(hardware=..., modelName=..., contextWindow=32768).json()['data']
        self.assertEqual((again['modelName'], again['hardware'], again['contextWindow']), ('qwen2.5-coder:7b', HARDWARE, 32768))

    def test_new_worker_needs_a_name_a_model_and_a_context_window(self):
        for changes, word in (({'contextWindow': ...}, 'contextWindow'), ({'modelName': ...}, 'modelName'),
                              ({'name': '   '}, 'name'), ({'contextWindow': 0}, 'contextWindow'),
                              ({'contextWindow': '16384'}, 'contextWindow'), ({'role': 'MASTER'}, 'role')):
            with self.subTest(changes=changes):
                response = self.register(**changes)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn(word, response.json()['error'])
        self.assertEqual(Agent.objects.count(), 0)

    def test_limit_of_five_specialists_holds_but_known_workers_still_update(self):
        for index in range(5):
            self.assertEqual(self.register(name=f'worker {index}').status_code, 201)
        sixth = self.register(name='worker 5')
        self.assertEqual((sixth.status_code, sixth.json()['code']), (409, 'AGENT_LIMIT'))
        self.assertEqual(self.register(name='worker 2', contextWindow=8192).status_code, 200)
        self.assertEqual(Agent.objects.get(name='worker 2').context_window, 8192)

    def test_master_is_never_matched_or_changed(self):
        master = Agent.objects.create(name='demir', role='MASTER')
        response = self.register()
        self.assertEqual(response.status_code, 201)
        self.assertNotEqual(response.json()['data']['id'], str(master.pk))
        self.assertEqual(Agent.objects.get(pk=master.pk).hardware, {})

    def test_two_specialists_with_the_name_are_not_guessed_between(self):
        Agent.objects.create(name='demir'); Agent.objects.create(name='Demir')
        response = self.register()
        self.assertEqual((response.status_code, response.json()['code']), (409, 'AMBIGUOUS_NAME'))

    def test_hardware_is_checked(self):
        for bad in ({'os': 5}, {'cpuCount': 2.5}, {'cpuCount': True}, {'ramGb': -1}, {'vramGb': 'eight'},
                    {'serial': 'ABC'}, {'os': 'x' * 101}, [], 'fast'):
            with self.subTest(bad=bad):
                self.assertEqual(self.register(hardware=bad).status_code, 400)
        self.assertEqual(clean_hardware({'os': ' Linux ', 'cpu': '', 'gpu': None, 'ramGb': 15.84, 'cpuCount': 8}),
                         {'os': 'Linux', 'cpuCount': 8, 'ramGb': 15.8})
        with self.assertRaises(APIError):
            clean_hardware({'ramGb': 99999999})

    def test_token_configured_is_reported(self):
        agent_id = self.register().json()['data']['id']
        with override_settings(FR16_WORKER_TOKENS={agent_id: 'secret'}):
            self.assertIs(self.register().json()['data']['tokenConfigured'], True)

    def test_only_post_is_accepted(self):
        self.assertEqual(self.client.get('/api/agents/register/').status_code, 405)

    def test_remote_worker_needs_the_registration_token_or_a_staff_login(self):
        remote = Client(enforce_csrf_checks=True, REMOTE_ADDR='100.71.10.20')
        self.assertEqual(self.register(remote).status_code, 403)  # no token is configured on the master
        with override_settings(WORKER_REGISTRATION_TOKEN='join-me'):
            self.assertEqual(self.register(remote).status_code, 403)
            wrong = Client(enforce_csrf_checks=True, REMOTE_ADDR='100.71.10.20', HTTP_AUTHORIZATION='Bearer join-mee')
            self.assertEqual(self.register(wrong).status_code, 403)
            right = Client(enforce_csrf_checks=True, REMOTE_ADDR='100.71.10.20', HTTP_AUTHORIZATION='Bearer join-me')
            self.assertEqual(self.register(right).status_code, 201)
            # the token opens registration only
            self.assertEqual(right.get('/api/agents/').status_code, 403)
            agent_id = Agent.objects.get().pk
            self.assertEqual(right.patch(f'/api/agents/{agent_id}/', json.dumps({'name': 'x'}), content_type='application/json').status_code, 403)
        self.assertEqual(Agent.objects.count(), 1)

    def test_empty_bearer_never_matches_an_empty_token(self):
        remote = Client(enforce_csrf_checks=True, REMOTE_ADDR='100.71.10.20', HTTP_AUTHORIZATION='Bearer ')
        self.assertEqual(self.register(remote).status_code, 403)

    def test_site_form_can_edit_a_self_registered_specialist_without_a_connection(self):
        agent_id = self.register().json()['data']['id']
        local = Client()
        edited = local.patch(f'/api/agents/{agent_id}/', json.dumps({'name': 'demir', 'modelName': 'qwen2.5-coder:7b', 'apiId': '',
                             'role': 'FRONTEND', 'contextWindow': 32768}), content_type='application/json')
        self.assertEqual(edited.status_code, 200, edited.content)
        self.assertEqual((edited.json()['data']['role'], edited.json()['data']['contextWindow'], edited.json()['data']['hardware']),
                         ('FRONTEND', 32768, HARDWARE))
        # the rule for specialists made on the site is unchanged
        created = local.post('/api/agents/', json.dumps({'name': 'site', 'modelName': 'm', 'apiId': ''}), content_type='application/json')
        self.assertEqual(created.status_code, 400)
        api = APIConnection.objects.create(name='Worker', url='http://127.0.0.1:11434')
        with_api = local.post('/api/agents/', json.dumps({'name': 'site', 'modelName': 'm', 'apiId': str(api.pk), 'contextWindow': 16384}),
                              content_type='application/json')
        self.assertEqual((with_api.status_code, with_api.json()['data']['contextWindow']), (201, 16384))
        cleared = local.patch(f"/api/agents/{with_api.json()['data']['id']}/", json.dumps({'apiId': ''}), content_type='application/json')
        self.assertEqual(cleared.status_code, 400)

    def test_page_has_the_context_window_field_and_shows_hardware(self):
        source = open(finders.find('workspace/workspace.js'), encoding='utf-8').read()
        for text in ('Context window (tokens)', '"contextWindow"', 'Hardware reported by the worker', 'receives no tasks'):
            self.assertIn(text, source)


class WorkerSideTests(SimpleTestCase):
    def args(self, **values):
        base = dict(config=None, server_url=None, agent_id=None, agent_name=None, ollama_url=None, model=None, interval=None, register=False)
        return argparse.Namespace(**{**base, **values})

    def test_detected_hardware_is_accepted_by_the_master(self):
        found = detect_hardware()
        self.assertTrue(found.get('os'))
        self.assertEqual(clean_hardware(found), found)

    def test_detection_survives_a_computer_that_tells_nothing(self):
        with patch.object(worker_script, '_ram_gb', side_effect=OSError), patch.object(worker_script, '_gpu', return_value=(None, None)), \
                patch.object(worker_script.os, 'cpu_count', return_value=None):
            found = detect_hardware()
        self.assertNotIn('ramGb', found); self.assertNotIn('gpu', found); self.assertNotIn('cpuCount', found)

    def test_nvidia_card_is_read(self):
        listed = type('Done', (), {'returncode': 0, 'stdout': 'NVIDIA GeForce RTX 4060 Laptop GPU, 8188\n'})()
        with patch.object(worker_script.subprocess, 'run', return_value=listed):
            self.assertEqual(worker_script._gpu(), ('NVIDIA GeForce RTX 4060 Laptop GPU', 8188 / 1024))
        with patch.object(worker_script.subprocess, 'run', side_effect=FileNotFoundError), \
                patch.object(worker_script.platform, 'system', return_value='Windows'):
            self.assertEqual(worker_script._gpu(), (None, None))

    def test_config_accepts_the_registration_keys(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'config.json'
            path.write_text(json.dumps({'agent_name': 'demir', 'model': 'qwen2.5-coder:7b', 'register': True, 'context_window': 16384,
                                        'role': 'BACKEND', 'machine': 'laptop', 'registration_token': 'join-me'}), encoding='utf-8')
            config = load_config(self.args(config=str(path)))
            self.assertEqual((config['register'], config['context_window'], config['registration_token']), (True, 16384, 'join-me'))
            path.write_text(json.dumps({'agent_name': 'demir', 'context_window': '16k'}), encoding='utf-8')
            with self.assertRaises(WorkerError):
                load_config(self.args(config=str(path)))
        self.assertIs(load_config(self.args(agent_name='demir', register=True))['register'], True)
        self.assertIs(load_config(self.args(agent_name='demir'))['register'], False)

    def test_registration_needs_a_name_a_model_and_a_working_local_model(self):
        config = dict(DEFAULTS, agent_name='demir', model='')
        with self.assertRaisesRegex(WorkerError, 'agent_name and model'):
            worker_script.register_worker(None, config)
        with patch.object(worker_script, 'ollama_problem', return_value='Ollama is not reachable'):
            with self.assertRaisesRegex(WorkerError, 'Cannot register'):
                worker_script.register_worker(None, dict(config, model='qwen2.5-coder:7b'))


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True, WORKER_REGISTRATION_TOKEN='', FR16_WORKER_TOKENS={})
class WorkerRegistersLiveTests(LiveServerTestCase):
    host = '127.0.0.1'

    def config(self, **values):
        return dict(DEFAULTS, server_url=self.live_server_url, agent_name='berke2', model='qwen2.5-coder:7b', register=True,
                    context_window=32768, role='FRONTEND', machine='desktop', interval=1, run_tests=False, **values)

    def test_worker_registers_itself_and_comes_online(self):
        WorkspaceRow.objects.get_or_create(pk=1)
        with patch.object(worker_script, 'ollama_problem', return_value=None):
            self.assertEqual(worker_script.run(self.config(), once=True), 0)
            agent = Agent.objects.get()
            self.assertEqual((agent.name, agent.ai_model.ollama_name, agent.context_window, agent.role, agent.machine),
                             ('berke2', 'qwen2.5-coder:7b', 32768, 'FRONTEND', 'desktop'))
            self.assertTrue(agent.hardware.get('os'))
            self.assertTrue(agent.is_online())
            self.assertEqual(worker_script.run(self.config(), once=True), 0)  # starting again does not add a second one
        self.assertEqual(Agent.objects.count(), 1)

    def test_remote_style_registration_with_the_token(self):
        WorkspaceRow.objects.get_or_create(pk=1)
        with override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=False, WORKER_REGISTRATION_TOKEN='join-me'):
            with patch.object(worker_script, 'ollama_problem', return_value=None):
                workspace = worker_script.Workspace(self.live_server_url, 5)
                with self.assertRaises(worker_script.urllib.error.HTTPError) as refused:
                    worker_script.register_worker(workspace, self.config())
                self.assertEqual(refused.exception.code, 403)
                agent = worker_script.register_worker(workspace, self.config(registration_token='join-me'))
        self.assertEqual((agent['created'], agent['name'], agent['tokenConfigured']), (True, 'berke2', False))

    def test_execute_mode_registers_first_and_then_asks_for_the_worker_token(self):
        WorkspaceRow.objects.get_or_create(pk=1)
        with TemporaryDirectory() as folder, patch.object(worker_script, 'ollama_problem', return_value=None), \
                patch.object(task_runner, 'register_worker', wraps=worker_script.register_worker) as registered:
            with self.assertRaisesRegex(WorkerError, 'shared_token'):
                task_runner.run(self.config(), Path(folder) / 'outbox.json', once=True)
        self.assertEqual(registered.call_count, 1)
        self.assertEqual(Agent.objects.get().name, 'berke2')
