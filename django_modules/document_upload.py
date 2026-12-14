"""FR-1: a requirements document can be uploaded as a .txt, .md or .pdf file.

POST /api/documents/extract/ takes one file and answers with its text. The page puts that text
into the project's Requirements box, where the user can check it before the project is saved, so
an uploaded document and a pasted one follow exactly the same path afterwards (storage in FR-2,
splitting in FR-3, planning in FR-11). Nothing is stored by this endpoint.
"""
import io
import re
from pathlib import PurePosixPath

from .workspace_api import APIError, endpoint

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_CHARACTERS = 100000   # the limit of a project's requirements text
MAX_PDF_PAGES = 300
EXTENSIONS = ('.txt', '.md', '.pdf')
MARKDOWN_HEADING = re.compile(r'^\s{0,3}#{1,6}\s+\S', re.MULTILINE)
# "3.2 Page 1: Add Book" or "4. Data Requirements": a section number, then a short title that is not a sentence.
NUMBERED_HEADING = re.compile(r'^(\d{1,2}(?:\.\d{1,2}){0,3})\.?\s+([A-Z][^\n]{1,78})$')


def tidy(text):
    """One newline style, no trailing spaces, at most one empty line in a row."""
    lines = [line.rstrip() for line in text.replace('\r\n', '\n').replace('\r', '\n').split('\n')]
    tidy_lines, blank = [], False
    for line in lines:
        if line or not blank:
            tidy_lines.append(line)
        blank = not line
    return '\n'.join(tidy_lines).strip()


def read_text(raw):
    """Decode a text file. Returns (text, encoding name)."""
    if raw.startswith((b'\xff\xfe', b'\xfe\xff')):
        try:
            return raw.decode('utf-16'), 'utf-16'
        except UnicodeDecodeError:
            raise APIError('This file could not be read as text.', 400, 'NOT_TEXT') from None
    if b'\x00' in raw:
        raise APIError('This does not look like a text file.', 400, 'NOT_TEXT')
    try:
        return raw.decode('utf-8-sig'), 'utf-8'
    except UnicodeDecodeError:
        return raw.decode('cp1254', errors='replace'), 'windows-1254'  # older Windows editors in Turkey


def read_pdf(raw):
    """Extract the text of a PDF. Returns (text, number of pages)."""
    try:
        from pypdf import PdfReader
    except ImportError:
        raise APIError('PDF upload needs the pypdf package on the master: pip install -r requirements.txt',
                       501, 'PDF_SUPPORT_MISSING') from None
    if b'%PDF-' not in raw[:1024]:
        raise APIError('This file is not a PDF.', 400, 'PDF_UNREADABLE')
    try:
        reader = PdfReader(io.BytesIO(raw))
        if reader.is_encrypted and not reader.decrypt(''):
            raise APIError('This PDF is protected by a password.', 400, 'PDF_PROTECTED')
        count = len(reader.pages)
        if count > MAX_PDF_PAGES:
            raise APIError(f'This PDF has {count} pages; the limit is {MAX_PDF_PAGES}.', 400, 'TOO_LONG')
        pages = [page.extract_text() or '' for page in reader.pages]
    except APIError:
        raise
    except Exception:  # pypdf raises many kinds of error on damaged files
        raise APIError('This PDF could not be read; it may be damaged.', 400, 'PDF_UNREADABLE') from None
    return '\n\n'.join(pages), count


def mark_headings(text):
    """Put Markdown '#' in front of numbered section headings, so FR-3 can split the document by section.

    PDF text has no heading marks. Only short lines that start with a section number and a capital
    letter and do not end like a sentence are treated as headings; a document that already has
    Markdown headings is left alone. Returns (text, number of headings marked).
    """
    if MARKDOWN_HEADING.search(text):
        return text, 0
    lines, marked = [], 0
    for line in text.split('\n'):
        match = NUMBERED_HEADING.match(line.strip())
        if match and not match.group(2).rstrip().endswith(('.', ',', ';', '?', '!')) and len(match.group(2).split()) <= 14:
            level = min(6, match.group(1).count('.') + 1)
            lines.append(f"{'#' * level} {line.strip()}")
            marked += 1
        else:
            lines.append(line)
    return ('\n'.join(lines), marked) if marked >= 2 else (text, 0)


def extract_document(name, raw):
    """Turn an uploaded file into requirements text. Returns the answer of the endpoint."""
    suffix = PurePosixPath(name.replace('\\', '/')).suffix.lower()
    if suffix not in EXTENSIONS:
        raise APIError('Upload a .txt, .md or .pdf file.', 400, 'UNSUPPORTED_TYPE')
    pages, encoding, headings = None, None, 0
    if suffix == '.pdf':
        text, pages = read_pdf(raw)
        text = tidy(text)
        text, headings = mark_headings(text)
    else:
        text, encoding = read_text(raw)
        text = tidy(text)
    if not text:
        raise APIError('No text could be read from this PDF; it may be a scan.' if suffix == '.pdf'
                       else 'This file is empty.', 400, 'EMPTY_DOCUMENT')
    if len(text) > MAX_CHARACTERS:
        raise APIError(f'This document has {len(text):,} characters; a project holds at most {MAX_CHARACTERS:,}.',
                       400, 'TOO_LONG')
    return {'name': PurePosixPath(name.replace('\\', '/')).name[:200], 'kind': suffix[1:], 'characters': len(text),
            'pages': pages, 'encoding': encoding, 'headingsMarked': headings, 'text': text}


@endpoint('POST')
def extract(request):
    """Read one uploaded requirements document and answer with its text."""
    upload = request.FILES.get('file')
    if upload is None:
        raise APIError('Choose a file to upload.', 400, 'NO_FILE')
    if upload.size > MAX_FILE_BYTES:
        raise APIError(f'The file is larger than {MAX_FILE_BYTES // (1024 * 1024)} MB.', 413, 'FILE_TOO_LARGE')
    return extract_document(upload.name or '', upload.read())
