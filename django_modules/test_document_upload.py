"""FR-1: a requirements document can be pasted or uploaded as .txt, .md or .pdf."""
import json

from django.contrib.staticfiles import finders
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings

from . import document_upload
from .document_splitting import HEADING
from .document_upload import extract_document, mark_headings, tidy
from .models import Project, Workspace
from .workspace_api import APIError


def make_pdf(pages, encrypt=False):
    """Build a small real PDF: one list of text lines per page, Helvetica 12 pt."""
    objects = ['<< /Type /Catalog /Pages 2 0 R >>', None, '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    kids = []
    for lines in pages:
        text = ['BT /F1 12 Tf 72 760 Td 14 TL']
        for line in lines:
            safe = line.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
            text.append(f'({safe}) Tj T*')
        stream = '\n'.join(text + ['ET'])
        objects.append(f'<< /Length {len(stream.encode("latin-1"))} >>\nstream\n{stream}\nendstream')
        objects.append(f'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {len(objects)} 0 R '
                       f'/Resources << /Font << /F1 3 0 R >> >> >>')
        kids.append(f'{len(objects)} 0 R')
    objects[1] = f'<< /Type /Pages /Kids [{" ".join(kids)}] /Count {len(kids)} >>'
    out, offsets = b'%PDF-1.4\n', []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f'{number} 0 obj\n{body}\nendobj\n'.encode('latin-1')
    start = len(out)
    out += f'xref\n0 {len(objects) + 1}\n0000000000 65535 f \n'.encode()
    out += b''.join(f'{offset:010d} 00000 n \n'.encode() for offset in offsets)
    out += f'trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n'.encode()
    if encrypt:
        import io
        from pypdf import PdfReader, PdfWriter
        writer = PdfWriter(clone_from=PdfReader(io.BytesIO(out)))
        writer.encrypt('secret')
        buffer = io.BytesIO(); writer.write(buffer)
        out = buffer.getvalue()
    return out


SPEC_PAGES = [['Software Requirements Specification', '1. Introduction', '1.1 Purpose',
               'This document gives the requirements for a small library system.',
               '1.2 Scope', 'The system has exactly two pages:', '1. Add Book page: enter book names and save them.',
               '2. Search Book page: search the saved book names.'],
              ['2. Overall Description', '2.1 Product Perspective', 'A stand-alone web application with three layers.',
               '7. Acceptance Criteria (Test Cases)', 'AC-1 On Add Book, enter "Clean Code" and click Save.']]


@override_settings(WORKSPACE_ALLOW_LOCAL_ACCESS=True)
class DocumentUploadTests(TestCase):
    def setUp(self):
        Workspace.objects.get_or_create(pk=1)

    def upload(self, name, content, client=None, content_type='application/octet-stream'):
        return (client or self.client).post('/api/documents/extract/', {'file': SimpleUploadedFile(name, content, content_type)})

    def test_text_file_is_returned_as_text(self):
        response = self.upload('requirements.txt', 'The system has two pages.\r\n\r\n\r\n\r\nNo login.   \r\n'.encode())
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()['data']
        self.assertEqual(data['text'], 'The system has two pages.\n\nNo login.')
        self.assertEqual((data['name'], data['kind'], data['characters'], data['pages'], data['encoding'], data['headingsMarked']),
                         ('requirements.txt', 'txt', 36, None, 'utf-8', 0))

    def test_markdown_file_keeps_its_headings(self):
        data = self.upload('SLMS.MD', '# 1. Introduction\n\n## 1.1 Purpose\nText.\n'.encode()).json()['data']
        self.assertEqual((data['kind'], data['text'], data['headingsMarked']), ('md', '# 1. Introduction\n\n## 1.1 Purpose\nText.', 0))

    def test_other_encodings_are_read(self):
        self.assertEqual(self.upload('a.txt', '\ufeffKütüphane sistemi'.encode('utf-8')).json()['data']['text'], 'Kütüphane sistemi')
        self.assertEqual(self.upload('a.txt', 'Kütüphane öğrenci'.encode('utf-16')).json()['data']['encoding'], 'utf-16')
        turkish = self.upload('a.txt', 'Kütüphane öğrenci şifre'.encode('cp1254')).json()['data']
        self.assertEqual((turkish['text'], turkish['encoding']), ('Kütüphane öğrenci şifre', 'windows-1254'))

    def test_pdf_text_is_extracted_from_every_page(self):
        response = self.upload('SLMS.pdf', make_pdf(SPEC_PAGES), content_type='application/pdf')
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()['data']
        self.assertEqual((data['kind'], data['pages'], data['encoding']), ('pdf', 2, None))
        for words in ('This document gives the requirements for a small library system.', 'A stand-alone web application',
                      'enter "Clean Code" and click Save.'):
            self.assertIn(words, data['text'])

    def test_numbered_headings_of_a_pdf_are_marked_for_fr3(self):
        data = self.upload('SLMS.pdf', make_pdf(SPEC_PAGES)).json()['data']
        lines = data['text'].split('\n')
        for heading in ('# 1. Introduction', '## 1.1 Purpose', '## 1.2 Scope', '# 2. Overall Description',
                        '## 2.1 Product Perspective', '# 7. Acceptance Criteria (Test Cases)'):
            self.assertIn(heading, lines)
        self.assertEqual(data['headingsMarked'], 6)
        # numbered list items that are sentences stay as they are
        self.assertIn('1. Add Book page: enter book names and save them.', lines)
        self.assertIn('2. Search Book page: search the saved book names.', lines)
        self.assertEqual(sum(1 for line in lines if HEADING.match(line)), 6)  # FR-3 sees exactly these as headings

    def test_heading_marking_is_careful(self):
        self.assertEqual(mark_headings('# Title\n1. Introduction\n2. Scope'), ('# Title\n1. Introduction\n2. Scope', 0))  # already Markdown
        self.assertEqual(mark_headings('Intro\n1. Introduction\nText'), ('Intro\n1. Introduction\nText', 0))  # one match is not a pattern
        text, count = mark_headings('1. first step is to open the page\n2. Then press Save.\n3 apples')
        self.assertEqual(count, 0)

    def test_extracted_text_can_be_saved_as_the_project_requirements(self):
        text = self.upload('SLMS.pdf', make_pdf(SPEC_PAGES)).json()['data']['text']
        created = self.client.post('/api/projects/', json.dumps({'name': 'SLMS', 'requirements': text}), content_type='application/json')
        self.assertEqual(created.status_code, 201, created.content)
        self.assertEqual(Project.objects.get().requirements_text, text)

    def test_unsupported_and_broken_files_are_refused_with_a_reason(self):
        cases = [('spec.docx', b'PK\x03\x04', 400, 'UNSUPPORTED_TYPE'), ('spec', b'text', 400, 'UNSUPPORTED_TYPE'),
                 ('spec.txt', b'', 400, 'EMPTY_DOCUMENT'), ('spec.txt', b'   \n\n ', 400, 'EMPTY_DOCUMENT'),
                 ('spec.txt', b'abc\x00\x01\x02', 400, 'NOT_TEXT'), ('spec.pdf', b'this is not a pdf', 400, 'PDF_UNREADABLE'),
                 ('spec.pdf', b'%PDF-1.4\n1 0 obj\ngarbage', 400, 'PDF_UNREADABLE'),
                 ('scan.pdf', make_pdf([[]]), 400, 'EMPTY_DOCUMENT'), ('locked.pdf', make_pdf(SPEC_PAGES, encrypt=True), 400, 'PDF_PROTECTED')]
        for name, content, status, code in cases:
            with self.subTest(name=name, code=code):
                response = self.upload(name, content)
                self.assertEqual((response.status_code, response.json()['code']), (status, code), response.content)
                self.assertTrue(response.json()['error'])

    def test_size_limits(self):
        with self.settings():
            long_text = self.upload('long.txt', b'a' * 100001)
            self.assertEqual((long_text.status_code, long_text.json()['code']), (400, 'TOO_LONG'))
            self.assertIn('100,001', long_text.json()['error'])
            self.assertEqual(self.upload('edge.txt', b'a' * 100000).status_code, 200)
        original = document_upload.MAX_FILE_BYTES
        document_upload.MAX_FILE_BYTES = 1000
        try:
            big = self.upload('big.txt', b'a' * 1001)
            self.assertEqual((big.status_code, big.json()['code']), (413, 'FILE_TOO_LARGE'))
        finally:
            document_upload.MAX_FILE_BYTES = original
        with self.assertRaises(APIError):
            extract_document('many.pdf', make_pdf([['x']] * (document_upload.MAX_PDF_PAGES + 1)))

    def test_missing_file_wrong_method_and_strangers(self):
        self.assertEqual(self.client.post('/api/documents/extract/', {}).json()['code'], 'NO_FILE')
        self.assertEqual(self.client.get('/api/documents/extract/').status_code, 405)
        remote = Client(REMOTE_ADDR='100.71.10.20')
        self.assertEqual(self.upload('a.txt', b'text', remote).status_code, 403)
        self.assertEqual(self.upload('a.txt', b'text', Client(enforce_csrf_checks=True)).status_code, 403)  # no security token

    def test_missing_pdf_library_is_explained(self):
        import builtins
        real_import = builtins.__import__

        def without_pypdf(name, *args, **kwargs):
            if name == 'pypdf':
                raise ImportError(name)
            return real_import(name, *args, **kwargs)
        builtins.__import__ = without_pypdf
        try:
            response = self.upload('a.pdf', make_pdf(SPEC_PAGES))
        finally:
            builtins.__import__ = real_import
        self.assertEqual((response.status_code, response.json()['code']), (501, 'PDF_SUPPORT_MISSING'))
        self.assertIn('pip install', response.json()['error'])

    def test_file_name_with_a_folder_is_reduced_to_the_name(self):
        self.assertEqual(extract_document('C:\\Users\\HP\\Desktop\\SLMS spec.txt', b'text')['name'], 'SLMS spec.txt')
        self.assertEqual(tidy('a  \r\n\r\n\r\nb\r'), 'a\n\nb')

    def test_page_offers_the_upload(self):
        page = self.client.get('/').content.decode()
        self.assertIn('id="projectFile"', page)
        self.assertIn('accept=".txt,.md,.pdf', page)
        source = open(finders.find('workspace/workspace.js'), encoding='utf-8').read()
        for text in ('/api/documents/extract/', 'body instanceof FormData', 'function csrfToken()', 'csrftoken='):
            self.assertIn(text, source)
