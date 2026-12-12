"""Tests for FR-3: requirement documents are split to fit the smallest active agent (document_splitting.py)."""
import re
from datetime import timedelta

from django.conf import settings
from django.test import Client, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from .document_splitting import (CHARS_PER_TOKEN, DEFAULT_CONTEXT_WINDOW, MIN_SECTION_TOKENS, digest,
                                 estimate_tokens, planning_requirements, project_sections, section_limit,
                                 split_document, tokens_for_context)
from .models import Agent, Project


def words(text):
    """The document's words in order, ignoring heading marks and spacing (a word longer than a section is cut)."""
    return re.findall(r'[^\s#]+', text)


class SplitDocumentTests(SimpleTestCase):
    """The pure splitting rules, no database."""

    def assert_fits_and_keeps_everything(self, document, limit):
        sections = split_document(document, limit)
        for section in sections:
            self.assertLessEqual(section['tokens'], limit, section['title'])
            self.assertEqual(section['tokens'], estimate_tokens(section['text']))
        # A heading is repeated at the top of each later part of its section; leave those repeats out.
        bodies = [section['text'].split('\n\n', 1)[1] if re.search(r'\(part ([2-9]|\d\d+)\)$', section['title'])
                  and section['text'].startswith('#') else section['text'] for section in sections]
        self.assertEqual(''.join(words(' '.join(bodies))), ''.join(words(document)))  # same characters, same order
        self.assertEqual([section['index'] for section in sections], list(range(1, len(sections) + 1)))
        return sections

    def test_token_estimate_rounds_up(self):
        self.assertEqual([estimate_tokens(''), estimate_tokens('ab'), estimate_tokens('abc'), estimate_tokens('abcd')],
                         [0, 1, 1, 2])

    def test_budget_is_the_schedulers_share_of_the_context_window(self):
        self.assertEqual(tokens_for_context(8192), int(0.8 * 8192) - 2048)  # 4505
        self.assertEqual(tokens_for_context(32768), int(0.8 * 32768) - 2048)
        self.assertEqual(tokens_for_context(1024), MIN_SECTION_TOKENS)  # too small to leave room: use the floor

    def test_empty_document_has_no_sections(self):
        self.assertEqual(split_document('', 100), [])
        self.assertEqual(split_document('  \n\n \t ', 100), [])

    def test_short_document_without_headings_is_one_section(self):
        sections = self.assert_fits_and_keeps_everything('A to-do list app.\n\nUsers add and complete tasks.', 100)
        self.assertEqual([(s['title'], s['text']) for s in sections],
                         [('Section 1', 'A to-do list app.\n\nUsers add and complete tasks.')])

    def test_headings_start_sections_and_name_them(self):
        document = 'Intro line.\n\n# Goals\nFast.\n\n## Users\nStudents and teachers.\n\n# Limits\nNo payments.'
        sections = self.assert_fits_and_keeps_everything(document, 100)
        self.assertEqual([s['title'] for s in sections], ['Introduction', 'Goals', 'Users', 'Limits'])
        self.assertEqual(sections[1]['text'], '# Goals\n\nFast.')

    def test_long_section_is_divided_at_paragraphs_into_parts(self):
        paragraph = 'word ' * 20  # 100 characters
        document = '# Backend\n' + '\n\n'.join([paragraph.strip()] * 6)
        sections = self.assert_fits_and_keeps_everything(document, 80)  # 240 characters per section
        self.assertGreater(len(sections), 1)
        self.assertEqual([s['title'] for s in sections], [f'Backend (part {n})' for n in range(1, len(sections) + 1)])
        self.assertTrue(all(s['text'].startswith('# Backend\n\n') for s in sections))

    def test_long_paragraph_is_divided_at_sentence_ends(self):
        document = ' '.join(f'Sentence number {n} ends here.' for n in range(1, 31))
        sections = self.assert_fits_and_keeps_everything(document, 40)  # 120 characters
        self.assertGreater(len(sections), 3)
        self.assertTrue(all(s['text'].endswith('.') for s in sections))
        self.assertEqual([s['title'] for s in sections[:2]], ['Section 1', 'Section 2'])

    def test_text_without_any_break_is_still_cut_to_fit(self):
        sections = split_document('x' * 1000, 50)  # 150 characters per section
        self.assertEqual(''.join(s['text'] for s in sections), 'x' * 1000)
        self.assertTrue(all(s['tokens'] <= 50 for s in sections))

    def test_long_sentence_is_cut_between_words(self):
        sections = self.assert_fits_and_keeps_everything('alpha beta gamma delta ' * 40, 30)
        self.assertTrue(all(not s['text'].startswith(' ') and not s['text'].endswith(' ') for s in sections))

    def test_turkish_text_and_windows_line_endings(self):
        document = '# Öğrenci Kaydı\r\nÖğrenciler şifreyle giriş yapar.\r\n\r\n# Ödeme\r\nİşlem ücretsizdir.'
        sections = self.assert_fits_and_keeps_everything(document, 100)
        self.assertEqual([s['title'] for s in sections], ['Öğrenci Kaydı', 'Ödeme'])
        self.assertNotIn('\r', ''.join(s['text'] for s in sections))

    def test_heading_without_text_is_kept(self):
        sections = split_document('# Open questions\n\n# Scope\nOnly the web app.', 100)
        self.assertEqual([s['text'] for s in sections], ['# Open questions', '# Scope\n\nOnly the web app.'])

    def test_every_size_fits_and_keeps_everything(self):
        document = ('# One\n' + 'First part of the text. ' * 30 + '\n\nSecond paragraph here. ' * 10 +
                    '\n## Two\n' + 'verylongwordwithoutspaces' * 20 + '\n\nEnd.')
        for limit in (20, 37, 64, 150, 1000, 100000):
            with self.subTest(limit=limit):
                self.assert_fits_and_keeps_everything(document, limit)

    # --- digest for the planner ---

    def test_digest_of_one_section_is_its_start(self):
        self.assertEqual(digest(split_document('x' * 500, 1000), 100), 'x' * 100)

    def test_digest_gives_every_section_a_share(self):
        document = '# A\n' + 'a' * 3000 + '\n# B\n' + 'b' * 3000 + '\n# C\nshort'
        text = digest(split_document(document, 5000), 600)
        self.assertLessEqual(len(text), 600)
        for marker in ('# A', '# B', '# C', 'short'):
            self.assertIn(marker, text)
        self.assertGreater(text.count('a'), 200)
        self.assertGreater(text.count('b'), 200)

    def test_digest_never_exceeds_its_limit(self):
        sections = split_document('\n'.join(f'# Part {n}\n' + 'text ' * 200 for n in range(40)), 5000)
        for limit in (0, 5, 50, 333, 6000):
            with self.subTest(limit=limit):
                self.assertLessEqual(len(digest(sections, limit)), limit)
        self.assertEqual(digest([], 100), '')


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True, AGENT_HEARTBEAT_TIMEOUT=30)
class SectionLimitTests(TestCase):
    """Which agent sets the limit, and the API."""

    def agent(self, name, context_window, online=True, role='GENERAL'):
        seen = timezone.now() if online else timezone.now() - timedelta(seconds=300)
        return Agent.objects.create(name=name, context_window=context_window, last_heartbeat=seen, role=role)

    def test_without_agents_the_default_window_is_used(self):
        self.assertEqual(section_limit(), {'tokens': tokens_for_context(DEFAULT_CONTEXT_WINDOW),
                                           'contextWindow': DEFAULT_CONTEXT_WINDOW, 'agent': None, 'basis': 'default'})

    def test_smallest_online_agent_sets_the_limit(self):
        self.agent('big', 32768)
        self.agent('small', 4096)
        self.agent('tiny but offline', 2048, online=False)
        self.agent('Master', 1024, role='MASTER')  # the master does not run worker tasks
        Agent.objects.create(name='no window yet', last_heartbeat=timezone.now())
        self.assertEqual(section_limit(), {'tokens': tokens_for_context(4096), 'contextWindow': 4096,
                                           'agent': 'small', 'basis': 'online'})

    def test_when_nobody_is_online_all_registered_agents_count(self):
        self.agent('big', 32768, online=False)
        self.agent('small', 4096, online=False)
        self.assertEqual((section_limit()['agent'], section_limit()['basis']), ('small', 'registered'))

    def test_a_smaller_agent_coming_online_makes_more_sections(self):
        project = Project.objects.create(name='Shop', requirements_text='Requirement sentence here. ' * 400)  # 10800 chars
        self.agent('big', 32768)
        self.assertEqual(len(project_sections(project)[1]), 1)
        self.agent('small', 3072)  # 0.8 * 3072 - 2048 = 409 tokens
        limit, sections = project_sections(project)
        self.assertEqual(limit['tokens'], 409)
        self.assertGreater(len(sections), 5)
        self.assertTrue(all(section['tokens'] <= 409 for section in sections))

    def test_api_returns_the_sections_and_the_limit(self):
        self.agent('small', 4096)
        project = Project.objects.create(name='Shop', requirements_text='# Goals\nSell books.\n\n# Users\nReaders.')
        data = self.client.get(f'/api/projects/{project.pk}/sections/').json()['data']
        self.assertEqual(data['limit'], {'tokens': tokens_for_context(4096), 'contextWindow': 4096,
                                         'agent': 'small', 'basis': 'online'})
        self.assertEqual([(s['index'], s['title'], s['text']) for s in data['sections']],
                         [(1, 'Goals', '# Goals\n\nSell books.'), (2, 'Users', '# Users\n\nReaders.')])
        self.assertEqual(data['characters'], len(project.requirements_text))
        self.assertEqual(data['tokens'], sum(s['tokens'] for s in data['sections']))

    def test_api_for_a_project_without_requirements(self):
        project = Project.objects.create(name='Empty')
        data = self.client.get(f'/api/projects/{project.pk}/sections/').json()['data']
        self.assertEqual((data['sections'], data['characters'], data['tokens']), ([], 0, 0))

    def test_api_access_rules(self):
        project = Project.objects.create(name='Shop', requirements_text='Text.')
        self.assertEqual(self.client.get('/api/projects/999999/sections/').status_code, 404)
        self.assertEqual(self.client.post(f'/api/projects/{project.pk}/sections/', '{}',
                                          content_type='application/json').status_code, 405)
        remote = Client(REMOTE_ADDR='10.0.0.7').get(f'/api/projects/{project.pk}/sections/')
        self.assertEqual((remote.status_code, remote.json()['code']), (403, 'ACCESS_DENIED'))

    # --- what the planner reads ---

    def test_short_requirements_reach_the_planner_unchanged(self):
        project = Project.objects.create(name='Shop', requirements_text='# Goals\nSell books.')
        self.assertEqual(planning_requirements(project), '# Goals\nSell books.')

    def test_long_requirements_reach_the_planner_as_every_section_not_only_the_start(self):
        chapters = [f'# Chapter {n}\n' + f'chapter{n} detail. ' * 150 for n in range(1, 9)]  # about 21000 characters
        project = Project.objects.create(name='Shop', requirements_text='\n\n'.join(chapters))
        # What the planner used to get: the first part only.
        self.assertNotIn('# Chapter 8', project.requirements_text[:settings.PLANNER_REQUIREMENTS_CHARS])
        text = planning_requirements(project)
        self.assertLessEqual(len(text), settings.PLANNER_REQUIREMENTS_CHARS)
        for n in range(1, 9):
            self.assertIn(f'# Chapter {n}', text)
            self.assertIn(f'chapter{n} detail.', text)

    def test_a_document_within_the_limit_reaches_the_planner_whole(self):
        """A specification of about 9000 characters (the size of the course's test document) is not shortened."""
        document = '\n\n'.join(f'# Section {n}\n' + f'requirement {n} detail. ' * 50 for n in range(1, 9))
        self.assertTrue(8500 < len(document) < settings.PLANNER_REQUIREMENTS_CHARS, len(document))
        project = Project.objects.create(name='Library', requirements_text=document)
        self.assertEqual(planning_requirements(project), document)

    @override_settings(PLANNER_REQUIREMENTS_CHARS=6000)
    def test_the_planner_limit_can_be_changed_in_settings(self):
        document = '\n\n'.join(f'# Section {n}\n' + f'requirement {n} detail. ' * 50 for n in range(1, 9))
        text = planning_requirements(Project.objects.create(name='Library', requirements_text=document))
        self.assertLessEqual(len(text), 6000)
        self.assertIn('# Section 8', text)

    def test_long_requirements_in_one_block_are_cut_as_before(self):
        project = Project.objects.create(name='Shop', requirements_text='x' * (settings.PLANNER_REQUIREMENTS_CHARS + 500))
        self.assertEqual(planning_requirements(project), 'x' * settings.PLANNER_REQUIREMENTS_CHARS)
        self.assertEqual(CHARS_PER_TOKEN, 3)
