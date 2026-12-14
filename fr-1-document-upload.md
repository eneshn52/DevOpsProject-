# FR-1: requirement document submission

**Requirement:** the user submits a requirements document by pasting text or by uploading a .txt, .md or .pdf file.

Pasting was already there. This change adds the upload.

## What the user sees

The "Create a project" dialog has a file field under the Requirements box: "Or upload the requirements document". After a file is chosen:

- its text appears in the Requirements box, where it can be read and corrected before the project is created;
- the project name is filled from the file name when it is still empty;
- a line under the field says what was read, for example: `SLMS.pdf: 8,742 characters from 4 pages read into the box above. 23 section headings were marked with # so the document can be split by section.`

When the file cannot be used, the same line says why (wrong type, empty, password-protected, a scan without text, too long).

From there an uploaded document and a pasted one are the same thing: the text is saved with the project (FR-2), split by section when it is long (FR-3) and given to the planner (FR-11) and to the workers.

## Rules

| | |
| --- | --- |
| File types | `.txt`, `.md`, `.pdf` (by the file name's ending; a PDF must also start like a PDF) |
| File size | up to 5 MB |
| Text length | up to 100,000 characters, the limit of a project's requirements. A longer document is refused with its length; it is not cut |
| PDF pages | up to 300 |
| Text files | UTF-8 (with or without a mark at the start), UTF-16 with a mark, otherwise Windows-1254 |
| Clean-up | one style of line ending, no spaces at line ends, at most one empty line in a row |

**Section headings in a PDF.** PDF text carries no heading marks, and FR-3 splits a document at Markdown `#` headings. So for a PDF, short lines that start with a section number and a capital letter and do not end like a sentence ("3.2 Page 1: Add Book") get `#` marks, one `#` per level. Numbered list items that are sentences ("1. Add Book page: enter book names and save them.") are left alone. Nothing is marked when fewer than two such lines are found or when the text already has Markdown headings. This is a rule of thumb, which is why the text is shown before it is saved.

Scanned PDFs have no text and are refused; there is no OCR. Tables come out as lines of text.

## API

`POST /api/documents/extract/`, form field `file`. Same access rules as the rest of the workspace API (staff or local). Nothing is stored.

```json
{"data": {"name": "SLMS.pdf", "kind": "pdf", "characters": 8742, "pages": 4, "encoding": null,
          "headingsMarked": 23, "text": "..."}}
```

Errors carry a `code`: `NO_FILE`, `UNSUPPORTED_TYPE`, `FILE_TOO_LARGE` (413), `EMPTY_DOCUMENT`, `NOT_TEXT`, `TOO_LONG`, `PDF_UNREADABLE`, `PDF_PROTECTED`, `PDF_SUPPORT_MISSING` (501).

## New dependency

`pypdf` (pure Python) is added to `requirements.txt`. **Run `pip install -r requirements.txt` on the master after pulling.** Without it, text and Markdown uploads still work and a PDF upload answers with `PDF_SUPPORT_MISSING` and the command to run.

No new table and no migration.

## Also in this change: the page no longer breaks after an admin login (defect D-17)

Django replaces the security token when someone signs in, also in another tab. The page used the token written into it at load time, so after such a login every button answered "The server returned an unreadable response (403)" until the page was reloaded. `apiRequest` now reads the token from the cookie at every request (`csrfToken()` in `workspace.js`); the value in the page is only a fallback.

## Files

- `django_modules/document_upload.py`: the endpoint, text and PDF reading, heading marks.
- `templates/index.html`, `django_modules/static/workspace/workspace.js`, `workspace.css`: the file field; `apiRequest` can send a form; `csrfToken()`.
- `django_settings/urls.py`, `requirements.txt`, `WORKSPACE_API.md`.

## Tests

`django_modules/test_document_upload.py` (13 tests). The PDFs are built inside the tests, so no sample files are stored. Covered: text, Markdown and three encodings; PDF text from every page; heading marks and the cases that must not be marked, checked against FR-3's own heading rule; saving the extracted text as a project's requirements; nine kinds of refused file; the size limits; access and the security token; a missing PDF library; the page.

Run: `python -m pytest django_modules/test_document_upload.py -q`
