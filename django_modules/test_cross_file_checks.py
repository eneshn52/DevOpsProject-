"""Tests for the fixed cross-file checks (cross_file_checks.py)."""
from django.test import SimpleTestCase

from .cross_file_checks import (backend_fields, cross_file_problems, field_problems, functions_defined,
                                import_problems, module_names, page_script_problems, parse_python, reads_of_test,
                                resolve_module, script_reads)

BACKEND = '''import sqlite3
from flask import Flask, jsonify, request

app = Flask(__name__)
DB = 'books.db'

def init_db():
    with sqlite3.connect(DB) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS books (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL CHECK (length(title) <= 200),
            created_at TEXT NOT NULL,
            UNIQUE (title COLLATE NOCASE)
        )""")

@app.route('/api/books', methods=['GET'])
def search_books():
    rows = []
    return jsonify({'count': len(rows), 'books': [dict(row) for row in rows]})

@app.route('/api/books/recent')
def recent_books():
    return jsonify({'count': 0, 'books': []})

@app.route('/api/books', methods=['POST'])
def add_book():
    return jsonify(error='Book name cannot be empty.'), 400

if __name__ == '__main__':
    init_db()
    app.run()
'''
INDEX = '''<!doctype html><html><body>
<nav><a href="/" class="active">Add Book</a><a href="/search.html">Search Books</a></nav>
<h1>Add a Book</h1>
<form id="add-form"><label for="book-name">Book name</label><input id="book-name"><button id="save-button">Save</button></form>
<p id="message"></p><ul id="recent-list"></ul>
<script src="app.js"></script></body></html>
'''
SEARCH = '''<!doctype html><html><body>
<h1>Search Books</h1>
<input id="search-input"><button id="search-button" onclick="runSearch()">Search</button>
<p id="result-count"></p><ul id="results"></ul>
<script src="/app.js?v=2"></script></body></html>
'''
APP_JS = '''async function loadRecent() {
  const response = await fetch('/api/books/recent');
  const data = await response.json();
  const list = document.getElementById('recent-list');
  list.innerHTML = '';
  data.books.forEach((book) => { const li = document.createElement('li'); li.textContent = book.title; list.append(li); });
}
function runSearch() {
  const q = document.querySelector('#search-input').value.trim();
  fetch('/api/books?search=' + encodeURIComponent(q)).then((r) => r.json()).then((result) => {
    document.getElementById('result-count').textContent = result.count + ' books found';
    document.getElementById('results').textContent = result.books.map((b) => b.title).join(', ');
  });
}
'''
TEST_API = '''import pytest
from backend.app import app, init_db

def test_search():
    client = app.test_client()
    response = client.get('/api/books?search=clean')
    data = response.get_json()
    assert data['count'] == 0
    assert data['books'] == []
    assert client.post('/api/books', json={}).get_json()['error']
'''
GOOD = {'backend/app.py': BACKEND, 'frontend/index.html': INDEX, 'frontend/search.html': SEARCH,
        'frontend/app.js': APP_JS, 'tests/test_api.py': TEST_API}


def paths(problems):
    return [path for path, _ in problems]


class ConsistentProjectTests(SimpleTestCase):
    def test_a_project_whose_files_agree_has_no_problems(self):
        self.assertEqual(cross_file_problems(GOOD), [])

    def test_nothing_is_reported_without_the_other_side(self):
        self.assertEqual(cross_file_problems({'frontend/app.js': APP_JS}), [])       # no page loads it, no backend
        self.assertEqual(cross_file_problems({'tests/test_api.py': 'import os\nfrom flask import Flask\n'}), [])
        self.assertEqual(cross_file_problems({'backend/app.py': 'def broken(:\n'}), [])  # the syntax check reports that


class AnotherStyleTests(SimpleTestCase):
    """The same project written the way another model would write it must be just as quiet."""
    BACKEND = '''from flask import Flask, jsonify, request, send_from_directory
import sqlite3
app = Flask(__name__, static_folder='../frontend', static_url_path='')
COLUMNS = ['id', 'title', 'created_at']

def rows_to_books(rows):
    return [dict(zip(COLUMNS, row)) for row in rows]

@app.get('/api/books')
def list_books():
    books = rows_to_books([])
    return jsonify(books=books, count=len(books))

@app.post('/api/books')
def create_book():
    payload = request.get_json(silent=True) or {}
    if not payload.get('title', '').strip():
        return jsonify(error='Book name cannot be empty.'), 400
    return jsonify(id=1, title=payload['title'], created_at='now'), 201

def create_app():
    return app
'''
    PAGE = '''<html><body><input id="q"><button id="go" onclick="search()">Search</button><ul id="out"></ul>
<script>
function search() {
  fetch('/api/books?search=' + document.getElementById('q').value)
    .then(function (res) { return res.json(); })
    .then(function (payload) {
      var out = document.getElementById('out');
      out.innerHTML = '';
      payload.books.forEach(function (b) { var li = document.createElement('li'); li.textContent = b.title; out.appendChild(li); });
      if (payload.count === 0) { out.textContent = 'No books found.'; }
    });
}
</script></body></html>'''
    TEST = '''import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'backend'))
from app import create_app

def test_add_and_list():
    client = create_app().test_client()
    created = client.post('/api/books', json={'title': 'Dune'})
    assert created.status_code == 201 and created.json['title'] == 'Dune'
    listed = client.get('/api/books').get_json()
    assert listed['count'] >= 0 and isinstance(listed['books'], list)
    assert client.post('/api/books', json={'title': ' '}).json['error'] == 'Book name cannot be empty.'
'''

    def test_it_is_quiet(self):
        files = {'backend/app.py': self.BACKEND, 'frontend/search.html': self.PAGE, 'tests/test_api.py': self.TEST}
        self.assertEqual(cross_file_problems(files), [])
        self.assertTrue({'id', 'title', 'created_at', 'books', 'count', 'error'} <= backend_fields(files))

    def test_and_its_mismatches_are_still_found(self):
        files = {'backend/app.py': self.BACKEND, 'frontend/search.html': self.PAGE.replace('payload.books', 'payload.results'),
                 'tests/test_api.py': self.TEST.replace('from app import create_app', 'from app import make_app').replace("listed['count']", "listed['total']")}
        found = cross_file_problems(files)
        self.assertEqual(sorted(path for path, _ in found), ['frontend/search.html', 'tests/test_api.py', 'tests/test_api.py'])
        self.assertTrue(any('results' in text for _, text in found))
        self.assertTrue(any('make_app' in text and 'create_app' in text for _, text in found))
        self.assertTrue(any('total' in text for _, text in found))


class ImportTests(SimpleTestCase):
    def test_names_of_a_module_are_found(self):
        tree = parse_python({'m.py': BACKEND})['m.py']
        self.assertTrue({'app', 'DB', 'init_db', 'search_books', 'recent_books', 'add_book', 'sqlite3', 'Flask', 'jsonify'} <= module_names(tree))
        self.assertIsNone(module_names(parse_python({'m.py': 'from os.path import *\nx = 1\n'})['m.py']))

    def test_a_missing_name_is_reported_with_the_names_that_exist(self):
        files = dict(GOOD, **{'tests/test_api.py': 'from backend.app import create_app, app\n'})
        found = import_problems(files)
        self.assertEqual(paths(found), ['tests/test_api.py'])
        self.assertIn('Imports create_app from backend/app.py, which does not define it', found[0][1])
        self.assertIn('init_db', found[0][1])

    def test_a_missing_module_of_a_project_folder_is_reported(self):
        found = import_problems(dict(GOOD, **{'tests/test_api.py': 'from backend.api import app\nimport backend.models\n'}))
        self.assertEqual(len(found), 2)
        self.assertIn('no file backend/api.py', found[0][1])
        self.assertIn('no file backend/models.py', found[1][1])

    def test_other_ways_to_import_are_understood(self):
        ok = [
            'from app import app\n',                         # bare name, one app.py in the project
            'from backend import app\n',                     # module taken from a folder without __init__.py
            'import backend.app\n', 'import backend.app as server\n',
            'from flask import Flask\nimport pytest, json\n',  # installed packages are not our business
            'from .helpers import thing\n',                  # relative imports are left alone
            'from backend.app import *\n',
        ]
        for source in ok:
            with self.subTest(source=source):
                self.assertEqual(import_problems(dict(GOOD, **{'tests/test_api.py': source})), [])
        found = import_problems(dict(GOOD, **{'tests/test_api.py': 'from backend import server\n'}))
        self.assertIn('Imports server from the folder backend/, which has no file server.py', found[0][1])

    def test_module_resolution(self):
        files = {'backend/app.py': '', 'backend/database/__init__.py': 'x = 1\n', 'backend/database/db.py': '', 'tests/test_a.py': ''}
        self.assertEqual(resolve_module('backend.app', 'tests/test_a.py', files), 'backend/app.py')
        self.assertEqual(resolve_module('backend.database', 'tests/test_a.py', files), 'backend/database/__init__.py')
        self.assertEqual(resolve_module('database.db', 'backend/app.py', files), 'backend/database/db.py')
        self.assertEqual(resolve_module('backend', 'tests/test_a.py', files), 'backend/')
        self.assertEqual(resolve_module('db', 'tests/test_a.py', files), 'backend/database/db.py')
        self.assertIsNone(resolve_module('flask', 'backend/app.py', files))
        package = dict(files, **{'tests/test_a.py': 'from backend.database import db, x, y\n'})
        self.assertIn('Imports y from backend/database/__init__.py', import_problems(package)[0][1])
        self.assertEqual(len(import_problems(package)), 1)

    def test_names_set_under_a_condition_count(self):
        module = 'try:\n    import tomllib as toml\nexcept ImportError:\n    toml = None\nif True:\n    def late():\n        pass\n'
        files = {'backend/util.py': module, 'backend/app.py': 'from util import toml, late\n'}
        self.assertEqual(import_problems(files), [])


class PageScriptTests(SimpleTestCase):
    def test_script_using_an_id_no_page_has(self):
        script = APP_JS.replace("getElementById('recent-list')", "getElementById('recentBooks')")
        found = page_script_problems(dict(GOOD, **{'frontend/app.js': script}))
        self.assertEqual(paths(found), ['frontend/app.js'])
        self.assertIn('recentBooks', found[0][1])
        self.assertIn('recent-list', found[0][1])                   # the id that does exist is offered
        self.assertIn('frontend/index.html, frontend/search.html', found[0][1])

    def test_an_id_on_any_page_that_loads_the_script_is_enough(self):
        self.assertEqual(page_script_problems(GOOD), [])            # app.js serves two pages with different ids

    def test_ids_the_script_creates_itself_are_known(self):
        script = APP_JS + "\nconst box = document.createElement('div'); box.id = 'toast';\ndocument.getElementById('toast');\n" \
                          "list.innerHTML = '<li id=\"first-row\"></li>'; document.querySelector('#first-row');\n"
        self.assertEqual(page_script_problems(dict(GOOD, **{'frontend/app.js': script})), [])

    def test_inline_scripts_are_checked_against_their_own_page(self):
        page = '<p id="out"></p><script>document.getElementById("output").textContent = 1;</script>'
        found = page_script_problems({'frontend/index.html': page})
        self.assertEqual(paths(found), ['frontend/index.html'])
        self.assertIn('output', found[0][1])

    def test_handler_without_a_function(self):
        script = APP_JS.replace('function runSearch()', 'function searchBooks()')
        found = page_script_problems(dict(GOOD, **{'frontend/app.js': script}))
        self.assertEqual(paths(found), ['frontend/search.html'])
        self.assertIn('Calls runSearch()', found[0][1])
        self.assertIn('searchBooks', found[0][1])

    def test_ways_to_define_a_function(self):
        self.assertEqual(functions_defined('function a(){}\nconst b = () => 1;\nlet c = async (x) => x;\nvar d = function () {};\n'
                                           'window.e = function(){};\nconst f = x => x;\nconst notAFunction = 5;'),
                         {'a', 'b', 'c', 'd', 'e', 'f'})

    def test_outside_scripts_and_unknown_files_keep_the_check_quiet(self):
        page = '<button onclick="go()">x</button><script src="https://cdn.example.com/lib.js"></script><script src="missing.js"></script>'
        self.assertEqual(page_script_problems({'frontend/index.html': page}), [])


class FieldTests(SimpleTestCase):
    def test_fields_the_backend_sends(self):
        self.assertEqual(backend_fields(GOOD), {'count', 'books', 'error', 'id', 'title', 'created_at'})
        self.assertEqual(backend_fields({'backend/app.py': "x = row['name']\ny = ['a b', 'c']\n"}), {'name'})
        schema = {'backend/database/schema.sql': 'CREATE TABLE books (id INTEGER PRIMARY KEY, name TEXT, PRIMARY KEY (id));'}
        self.assertEqual(backend_fields(schema), {'id', 'name'})

    def test_what_a_script_reads(self):
        self.assertEqual(script_reads(APP_JS), {'books', 'count'})
        self.assertEqual(script_reads('const data = new FormData(form); data.append("a", 1); data.title;'), set())

    def test_script_reading_a_field_the_backend_never_sends(self):
        script = APP_JS.replace('data.books.forEach', 'data.items.forEach').replace('result.count', 'result.total')
        found = field_problems(dict(GOOD, **{'frontend/app.js': script}))
        self.assertEqual(paths(found), ['frontend/app.js'])
        self.assertIn('items, total', found[0][1])
        self.assertIn('books, count', found[0][1])

    def test_test_reading_a_field_the_backend_never_sends(self):
        test = TEST_API.replace("data['books']", "data['results']").replace(".get_json()['error']", ".get_json()['message']")
        found = field_problems(dict(GOOD, **{'tests/test_api.py': test}))
        self.assertEqual(paths(found), ['tests/test_api.py'])
        self.assertIn('message, results', found[0][1])

    def test_what_a_test_reads(self):
        source = ("import json\ndef test_x(client):\n    r = client.get('/x')\n    a = r.get_json()\n    b = r.json\n"
                  "    c = json.loads(r.data)\n    other = {'k': 1}\n    assert a['one'] and b['two'] and c['three'] and other['k']\n"
                  "    assert r.json['four'] and a['list'][0]['deep']\n")
        self.assertEqual(reads_of_test(parse_python({'t.py': source})['t.py']), {'one', 'two', 'three', 'four', 'list'})

    def test_quiet_without_backend_fields(self):
        self.assertEqual(field_problems({'frontend/app.js': APP_JS, 'backend/app.py': 'x = 1\n'}), [])


# The shape of a script one of our own runs produced (12 December 2026): one app.js for both pages.
SHARED_JS = '''document.addEventListener('DOMContentLoaded', () => {
  const form = document.getElementById('addBookForm');
  const messageArea = document.getElementById('messageArea');
  const searchInput = document.getElementById('searchInput');
  const searchButton = document.getElementById('searchButton');
  const resultsDiv = document.getElementById('results');

  form.addEventListener('submit', async (event) => {
    event.preventDefault();
    const bookNameInput = document.getElementById('bookName');
    showMessage(bookNameInput.value);
  });

  searchButton.addEventListener('click', () => { searchBooks(searchInput.value.trim()); });

  function searchBooks(query) {
    resultsDiv.innerHTML = '';   // { a brace in a comment
    fetch(`/api/books?search=${encodeURIComponent(query)}`).then(response => response.json()).then(data => {
      resultsDiv.textContent = data.count + ' books found {';
    });
  }

  function showMessage(message) { messageArea.textContent = message; }
});
'''
ADD_PAGE = '<form id="addBookForm"><input id="bookName"></form><div id="messageArea"></div><script src="app.js"></script>'
SEARCH_PAGE = '<input id="searchInput"><button id="searchButton">Search</button><div id="results"></div><script src="app.js"></script>'
GUARDED_JS = SHARED_JS.replace("  form.addEventListener('submit', async (event) => {", "  if (form) form.addEventListener('submit', async (event) => {") \
                      .replace("  searchButton.addEventListener('click'", "  if (searchButton) searchButton.addEventListener('click'")


def shared(script=SHARED_JS, **pages):
    files = {'frontend/index.html': ADD_PAGE, 'frontend/search.html': SEARCH_PAGE, 'frontend/app.js': script}
    files.update({f'frontend/{name}.html': text for name, text in pages.items()})
    return files


class ScriptStopTests(SimpleTestCase):
    def test_shared_script_that_stops_on_each_page_is_reported_once_with_both_pages(self):
        from .cross_file_checks import script_stop_problems, unchecked_uses
        self.assertEqual(unchecked_uses(SHARED_JS), {'addBookForm': 'form.addEventListener', 'searchButton': 'searchButton.addEventListener'})
        found = script_stop_problems(shared())
        self.assertEqual(paths(found), ['frontend/app.js'])
        text = found[0][1]
        self.assertIn('on frontend/index.html there is no element with the id searchButton', text)
        self.assertIn('on frontend/search.html there is no element with the id addBookForm (used as form.addEventListener)', text)
        self.assertIn('if (form)', text)
        self.assertEqual(page_script_problems(shared()), [])       # every id exists on some page: the older check is quiet

    def test_checked_elements_are_fine(self):
        from .cross_file_checks import script_stop_problems
        self.assertEqual(script_stop_problems(shared(GUARDED_JS)), [])
        for guard in ("  if (!form) return;\n  form.addEventListener('submit', async (event) => {",
                      "  form && form.addEventListener('submit', async (event) => {",
                      "  form?.addEventListener('submit', async (event) => {",
                      "  if (form !== null) form.addEventListener('submit', async (event) => {"):
            script = SHARED_JS.replace("  form.addEventListener('submit', async (event) => {", guard) \
                              .replace("  searchButton.addEventListener('click'", "  if (searchButton) searchButton.addEventListener('click'")
            with self.subTest(guard=guard):
                self.assertEqual(script_stop_problems(shared(script)), [])

    def test_use_inside_a_function_is_not_reported(self):
        from .cross_file_checks import unchecked_uses
        self.assertNotIn('messageArea', unchecked_uses(SHARED_JS))  # only inside showMessage()
        self.assertNotIn('results', unchecked_uses(SHARED_JS))      # only inside searchBooks()
        self.assertNotIn('bookName', unchecked_uses(SHARED_JS))     # only inside the submit handler
        self.assertEqual(unchecked_uses("function later() { document.getElementById('x').focus(); }"), {})

    def test_ways_code_runs_at_load(self):
        from .cross_file_checks import unchecked_uses
        body = "const box = document.getElementById('box');\nbox.focus();\n"
        for script in (body, f"window.onload = function () {{\n{body}}};", f"(function () {{\n{body}}})();",
                       f"(() => {{\n{body}}})();", f"document.addEventListener('DOMContentLoaded', function () {{\n{body}}});",
                       f"window.addEventListener('load', async () => {{\n{body}}});",
                       f"if (true) {{\n{body}}}", "document.getElementById('box').focus();",
                       "document.querySelector('#box').addEventListener('click', go);"):
            with self.subTest(script=script):
                self.assertIn('box', unchecked_uses(script))
        for script in (f"function setup() {{\n{body}}}", f"const setup = () => {{\n{body}}};",
                       f"button.addEventListener('click', () => {{\n{body}}});", "// document.getElementById('box').focus();",
                       "const text = \"document.getElementById('box').focus()\";"):
            with self.subTest(script=script):
                self.assertEqual(unchecked_uses(script), {})

    def test_a_script_for_one_page_whose_ids_all_exist_is_fine(self):
        from .cross_file_checks import script_stop_problems
        files = {'frontend/index.html': ADD_PAGE, 'frontend/app.js': "const form = document.getElementById('addBookForm');\nform.reset();\n"}
        self.assertEqual(script_stop_problems(files), [])
        self.assertEqual(script_stop_problems({'frontend/app.js': SHARED_JS}), [])  # no page loads it

    def test_it_is_part_of_the_combined_checks(self):
        self.assertEqual(paths(cross_file_problems(shared())), ['frontend/app.js'])
