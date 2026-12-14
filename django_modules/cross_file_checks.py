"""Fixed checks across the files of a generated project: do the files agree on names?

Each task writes its own file. A page can then read a field the backend never sends, a script can
look for an element the page does not have, and a test can import a function under another name.
Every file is fine on its own, and the project does not work. These checks find such mismatches
without a model, so the result is the same every time and can be checked again after a repair.

All check functions take {path: text} and return [(path, problem)], where path is the file that should
change. The rule for "which side is wrong": the backend and the pages are taken as given; the file
that reads from them (script, test) is the one reported.

  import_problems        a Python file imports a project module or a name that does not exist
  page_script_problems   a script uses an element id no page has; a page calls a function no script defines
  script_stop_problems   a script shared by several pages uses, unchecked, an element one of them lacks,
                         and so stops with an error on that page
  field_problems         a script or a test reads a JSON field the backend never sends

They are rules of thumb on purpose: they only report what they can see with certainty in simple,
common code, and stay silent otherwise. Used by final_check.py ("Check and fix").

Tests: django_modules/test_cross_file_checks.py
"""
import ast
import posixpath
import re

MAX_LISTED = 12   # names shown in a problem text, so the reader can pick the right one

ID_ATTR = re.compile(r'''\bid\s*=\s*\\?["']([A-Za-z][\w:-]*)\\?["']''')
JS_ID_USE = re.compile(r'''getElementById\(\s*["']([^"'\s]+)["']\s*\)|querySelector(?:All)?\(\s*["']#([A-Za-z][\w-]*)["']\s*\)''')
JS_ID_SET = re.compile(r'''\.id\s*=\s*["']([^"'\s]+)["']|setAttribute\(\s*["']id["']\s*,\s*["']([^"'\s]+)["']''')
SCRIPT_SRC = re.compile(r'''<script\b[^>]*?\bsrc\s*=\s*["']([^"']+)["']''', re.I)
INLINE_SCRIPT = re.compile(r'<script\b(?![^>]*\bsrc\s*=)[^>]*>(.*?)</script>', re.S | re.I)
HANDLER = re.compile(r'''\bon(?:click|submit|change|input|keyup|keydown|keypress|load)\s*=\s*["']\s*(?:return\s+)?'''
                     r'''([A-Za-z_$][\w$]*)\s*\(''', re.I)
JS_FUNCTION = re.compile(r'''\bfunction\s*\*?\s*([A-Za-z_$][\w$]*)\s*\('''
                         r'''|\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*(?:async\s*)?(?:function\b|\([^)]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)'''
                         r'''|\bwindow\.([A-Za-z_$][\w$]*)\s*=''')
JSON_VAR = re.compile(r'''\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*await\s+[^;\n]*?\.json\(\)''')
THEN_VAR = re.compile(r'''\.json\(\)\s*;?\s*\}?\s*\)?\s*\.then\(\s*(?:async\s*)?(?:function\s*\(\s*([A-Za-z_$][\w$]*)\s*\)'''
                      r'''|\(?\s*([A-Za-z_$][\w$]*)\s*\)?\s*=>)''')
CREATE_TABLE = re.compile(r'CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[`"\[]?\w+[`"\]]?\s*\((.*?)\)\s*(?:;|"""|\'\'\'|$)', re.S | re.I)
NOT_A_COLUMN = {'primary', 'unique', 'foreign', 'constraint', 'check', 'key', 'index'}
# Properties every JavaScript value, array, string or fetch response has: reading them says nothing about the JSON.
JS_BUILTINS = frozenset((
    'length map forEach filter find findIndex some every reduce slice splice sort reverse join includes indexOf push pop '
    'shift unshift concat flat flatMap at keys values entries toString hasOwnProperty then catch finally ok status '
    'statusText json text headers trim toLowerCase toUpperCase split replace startsWith endsWith padStart '
    'constructor prototype').split())


def listed(names):
    names = sorted(names)
    return ', '.join(names[:MAX_LISTED]) + (', ...' if len(names) > MAX_LISTED else '')


# --- Python imports ----------------------------------------------------------

def parse_python(contents):
    """{path: ast} for the Python files that compile; the others are the syntax check's business."""
    trees = {}
    for path, text in contents.items():
        if path.endswith('.py'):
            try:
                trees[path] = ast.parse(text)
            except (SyntaxError, ValueError, RecursionError):
                pass
    return trees


def module_names(tree):
    """Names a module offers at its top level, or None when that cannot be known (star import)."""
    names = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                names.update(item.id for item in ast.walk(target) if isinstance(item, ast.Name))
        elif isinstance(node, ast.Import):
            names.update((alias.asname or alias.name).split('.')[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if any(alias.name == '*' for alias in node.names):
                return None
            names.update(alias.asname or alias.name for alias in node.names)
        elif isinstance(node, (ast.If, ast.Try, ast.With)):  # names set under "if __name__" or try/except count too
            for inner in ast.walk(node):
                if isinstance(inner, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    names.add(inner.name)
                elif isinstance(inner, ast.Name) and isinstance(inner.ctx, ast.Store):
                    names.add(inner.id)
    return names


def resolve_module(module, importer, contents):
    """The project file a dotted module name means, a folder name for a package without __init__, or None."""
    parts = module.split('.')
    relative = '/'.join(parts)
    bases = [''] + ([posixpath.dirname(importer) + '/'] if '/' in importer else [])
    for base in bases:
        for candidate in (f'{base}{relative}.py', f'{base}{relative}/__init__.py'):
            if candidate in contents:
                return candidate
    for base in bases:
        if any(path.startswith(f'{base}{relative}/') for path in contents):
            return f'{base}{relative}/'
    if len(parts) == 1:  # "from app import x" in a test that puts backend/ on the path
        same = [path for path in contents if path.endswith('.py') and posixpath.basename(path) == f'{module}.py']
        if len(same) == 1:
            return same[0]
    return None


def import_problems(contents):
    """Python files that import a project module, or a name from one, that does not exist."""
    trees = parse_python(contents)
    folders = {path.split('/', 1)[0] for path in contents if '/' in path}
    problems = []
    for path in sorted(trees):
        for node in ast.walk(trees[path]):
            if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                target = resolve_module(node.module, path, contents)
                if target is None:
                    if node.module.split('.')[0] in folders:
                        problems.append((path, f'Imports from {node.module}, but the project has no such module '
                                               f'(no file {node.module.replace(".", "/")}.py).'))
                    continue
                for alias in node.names:
                    if alias.name == '*':
                        continue
                    if target.endswith('/'):  # a folder: the name must be a module in it
                        if f'{target}{alias.name}.py' not in contents and not any(
                                other.startswith(f'{target}{alias.name}/') for other in contents):
                            problems.append((path, f'Imports {alias.name} from the folder {target}, which has no '
                                                   f'file {alias.name}.py.'))
                        continue
                    if target == path or target not in trees:
                        continue
                    names = module_names(trees[target])
                    package = target[:-len('__init__.py')] if target.endswith('/__init__.py') else None
                    if names is None or alias.name in names or (package and f'{package}{alias.name}.py' in contents):
                        continue
                    problems.append((path, f'Imports {alias.name} from {target}, which does not define it. '
                                           f'{target} defines: {listed(names) or "nothing"}. Use one of those names.'))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split('.')[0] in folders and resolve_module(alias.name, path, contents) is None:
                        problems.append((path, f'Imports {alias.name}, but the project has no such module '
                                               f'(no file {alias.name.replace(".", "/")}.py).'))
    return problems


# --- Pages and their scripts -------------------------------------------------

def script_path(source, page, contents):
    """The project file a <script src> means, or None for an outside address or an unknown file."""
    source = source.split('?', 1)[0].split('#', 1)[0].strip()
    if not source or re.match(r'^(?:[a-z][a-z0-9+.-]*:)?//', source, re.I) or source.startswith('data:'):
        return None
    folder = posixpath.dirname(page)
    for candidate in (posixpath.normpath(posixpath.join(folder, source.lstrip('/'))),
                      posixpath.normpath(source.lstrip('/'))):
        if candidate in contents:
            return candidate
    same = [path for path in contents if posixpath.basename(path) == posixpath.basename(source)]
    return same[0] if len(same) == 1 else None


def ids_used(script):
    return {first or second for first, second in JS_ID_USE.findall(script)}


def ids_made(text):
    """Element ids a text creates itself: id="..." in markup or template strings, .id = "...", setAttribute("id", ...)."""
    return set(ID_ATTR.findall(text)) | {first or second for first, second in JS_ID_SET.findall(text)}


def functions_defined(script):
    return {name for match in JS_FUNCTION.findall(script) for name in match if name}


def page_script_problems(contents):
    """Scripts that use an element id none of their pages has, and pages that call a function no script defines."""
    pages = {path: text for path, text in contents.items() if path.lower().endswith(('.html', '.htm'))}
    loaded_by, problems = {}, []
    for page in sorted(pages):
        text = pages[page]
        inline = '\n'.join(INLINE_SCRIPT.findall(text))
        scripts = [script for script in (script_path(source, page, contents) for source in SCRIPT_SRC.findall(text))
                   if script]
        for script in scripts:
            loaded_by.setdefault(script, []).append(page)
        available = ids_made(text)
        missing = sorted(ids_used(inline) - available)
        if missing:
            problems.append((page, f'Its script uses the element id(s) {", ".join(missing)}, but the page has no element '
                                   f'with that id. Ids in the page: {listed(available) or "none"}.'))
        unresolved = len(scripts) < len([source for source in SCRIPT_SRC.findall(text)
                                         if not re.match(r'^(?:[a-z][a-z0-9+.-]*:)?//', source.strip(), re.I)])
        called = set(HANDLER.findall(text))
        if called and not unresolved:
            defined = functions_defined(inline)
            for script in scripts:
                defined |= functions_defined(contents[script])
            for name in sorted(called - defined):
                problems.append((page, f'Calls {name}() from an on... attribute, but none of its scripts defines that '
                                       f'function. Functions defined: {listed(defined) or "none"}.'))
    for script in sorted(loaded_by):
        text = contents[script]
        available = ids_made(text)
        for page in loaded_by[script]:
            available |= ids_made(pages[page])
        missing = sorted(ids_used(text) - available)
        if missing:
            where = ', '.join(loaded_by[script])
            problems.append((script, f'Uses the element id(s) {", ".join(missing)}, but no page that loads this script '
                                     f'({where}) has an element with that id. Ids in those pages: '
                                     f'{listed(available) or "none"}. Use the ids the pages have.'))
    return problems


ELEMENT_VAR = re.compile(r'''\b(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*=\s*document\.(?:getElementById\(\s*["']([^"'\s]+)["']\s*\)'''
                         r'''|querySelector\(\s*["']#([A-Za-z][\w-]*)["']\s*\))\s*(?![.\w?(\[])''')
DIRECT_USE = re.compile(r'''document\.(?:getElementById\(\s*["']([^"'\s]+)["']\s*\)|querySelector\(\s*["']#([A-Za-z][\w-]*)["']\s*\))'''
                        r'''\.([A-Za-z_$][\w$]*)''')
FUNCTION_BEFORE_BRACE = re.compile(r'(?:=>|\bfunction\b[^{}]*\([^{}]*\))\s*$')
# A function that runs once on every page: a DOMContentLoaded or load handler, window.onload, $(...) or an
# immediately called function.
LOAD_WRAPPER = re.compile(r'''(?:addEventListener\(\s*["'](?:DOMContentLoaded|load)["']\s*,\s*|\bonload\s*=\s*|\$\(\s*|\.ready\(\s*'''
                          r'''|(?:^|[;{}\n])\s*[(!+]\s*)'''
                          r'''(?:async\s+)?(?:function\s*[\w$]*\s*\([^(){}]*\)|\([^(){}]*\)\s*=>|[A-Za-z_$][\w$]*\s*=>)\s*$''')


def load_level(script):
    """For every position of a script: True when the code there runs as soon as the page loads.

    Code inside a function runs only when that function is called, so it is not load level, except
    inside a function that itself runs on load (DOMContentLoaded handler, window.onload, an
    immediately called function). Positions inside strings and comments are False: they are not code.
    """
    size = len(script)
    mask, stack, index, blocked = [True] * size, [], 0, 0   # blocked: enclosing braces that are ordinary function bodies
    while index < size:
        char = script[index]
        mask[index] = blocked == 0
        end = None
        if char in '"\'`':
            end = index + 1
            while end < size and script[end] != char:
                end += 2 if script[end] == '\\' else 1
            end += 1
        elif script.startswith('//', index):
            close = script.find('\n', index)
            end = size if close < 0 else close
        elif script.startswith('/*', index):
            close = script.find('*/', index + 2)
            end = size if close < 0 else close + 2
        if end is not None:  # text in a string or a comment is not code at all
            for position in range(index, min(end, size)):
                mask[position] = False
            index = end
            continue
        if char == '{':
            before = script[max(0, index - 200):index]
            ordinary = bool(FUNCTION_BEFORE_BRACE.search(before)) and not LOAD_WRAPPER.search(before)
            stack.append(ordinary)
            blocked += ordinary
        elif char == '}' and stack:
            blocked -= stack.pop()
        index += 1
    return mask


def is_guarded(script, variable):
    """True when the script checks somewhere that the element exists before it is used."""
    name = re.escape(variable)
    return re.search(rf'(?<![\w$.])(?:if\s*\(\s*!?\s*{name}\s*[)&|]|!\s*{name}\b|{name}\s*(?:&&|\?\.|\?\s|[!=]==?\s*null))',
                     script) is not None


def unchecked_uses(script):
    """{element id: 'form.addEventListener'}: ids whose element the script uses at load level without a check."""
    mask, found = load_level(script), {}
    for match in DIRECT_USE.finditer(script):
        if mask[match.start()]:
            found.setdefault(match.group(1) or match.group(2), f'document.getElementById(...).{match.group(3)}')
    for match in ELEMENT_VAR.finditer(script):
        variable, element = match.group(1), match.group(2) or match.group(3)
        if element in found or is_guarded(script, variable):
            continue
        for use in re.finditer(rf'(?<![\w$.]){re.escape(variable)}\.([A-Za-z_$][\w$]*)', script):
            if use.start() > match.end() and mask[use.start()]:
                found[element] = f'{variable}.{use.group(1)}'
                break
    return found


def script_stop_problems(contents):
    """Scripts loaded by several pages that use, without a check, an element one of those pages does not have.

    document.getElementById gives null for an id the page lacks; calling anything on null stops the
    script with an error, and nothing after that line works on that page.
    """
    pages = {path: text for path, text in contents.items() if path.lower().endswith(('.html', '.htm'))}
    loaded_by = {}
    for page in sorted(pages):
        for source in SCRIPT_SRC.findall(pages[page]):
            script = script_path(source, page, contents)
            if script:
                loaded_by.setdefault(script, []).append(page)
    problems = []
    for script in sorted(loaded_by):
        text = contents[script]
        uses = unchecked_uses(text)
        if not uses:
            continue
        made, stops = ids_made(text), []
        for page in loaded_by[script]:
            lacking = sorted(element for element in uses if element not in ids_made(pages[page]) and element not in made)
            if lacking:
                stops.append(f'on {page} there is no element with the id {", ".join(lacking)} '
                             f'(used as {uses[lacking[0]]})')
        if stops:
            problems.append((script, 'This script is loaded by several pages and uses elements without checking that '
                                     f'they exist: {"; ".join(stops)}. There the script stops with an error and nothing '
                                     'after that line works on that page. Check every element before using it, for '
                                     'example if (form) { ... }, so that each page runs only its own part.'))
    return problems


# --- JSON field names --------------------------------------------------------

def backend_fields(contents):
    """Every JSON field name the backend can send: dictionary keys, jsonify(name=...), lists of column names,
    names rows are read by, and table columns. Generous on purpose: a name counted here is never reported."""
    fields = set()
    backend = {path: text for path, text in contents.items() if path.startswith('backend/')}
    for path, tree in parse_python(backend).items():
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict):
                fields.update(key.value for key in node.keys if isinstance(key, ast.Constant) and isinstance(key.value, str))
            elif isinstance(node, (ast.List, ast.Tuple)):  # column names zipped with a row: dict(zip(['id', 'title'], row))
                names = [item.value for item in node.elts if isinstance(item, ast.Constant) and isinstance(item.value, str)]
                if len(names) >= 2 and len(names) == len(node.elts) and all(name.isidentifier() for name in names):
                    fields.update(names)
            elif isinstance(node, ast.Subscript):          # row['title']: a name the rows are read by
                if isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str) and node.slice.value.isidentifier():
                    fields.add(node.slice.value)
            elif isinstance(node, ast.Call):
                name = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, 'id', '')
                if name in ('jsonify', 'dict'):
                    fields.update(keyword.arg for keyword in node.keywords if keyword.arg)
    for path, text in backend.items():
        if path.endswith(('.py', '.sql')):
            for body in CREATE_TABLE.findall(text):
                depth, start = 0, 0
                for index, char in enumerate(body + ','):
                    depth += (char == '(') - (char == ')')
                    if char == ',' and depth == 0:
                        words = re.findall(r'[A-Za-z_]\w*', body[start:index])
                        if words and words[0].lower() not in NOT_A_COLUMN:
                            fields.add(words[0])
                        start = index + 1
    return fields


def script_reads(text):
    """Field names a script reads directly from a parsed JSON answer (data.books -> 'books')."""
    variables = set(JSON_VAR.findall(text)) | {first or second for first, second in THEN_VAR.findall(text)}
    reads = set()
    for variable in variables:
        reads.update(re.findall(rf'(?<![\w$.]){re.escape(variable)}\.([A-Za-z_$][\w$]*)\b(?!\s*\()', text))
    return reads - JS_BUILTINS


def is_json_source(node):
    """True for response.get_json(), response.json, response.json() and json.loads(...)."""
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Attribute) and node.func.attr in ('get_json', 'json'):
            return True
        return (isinstance(node.func, ast.Attribute) and node.func.attr == 'loads'
                and isinstance(node.func.value, ast.Name) and node.func.value.id == 'json')
    return isinstance(node, ast.Attribute) and node.attr == 'json'


def reads_of_test(tree):
    """Field names a Python test reads from a JSON answer with a text key: data['books'] -> 'books'."""
    variables = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and is_json_source(node.value):
            variables.update(target.id for target in node.targets if isinstance(target, ast.Name))
    reads = set()
    for node in ast.walk(tree):
        if (isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Constant) and isinstance(node.slice.value, str)
                and (is_json_source(node.value) or (isinstance(node.value, ast.Name) and node.value.id in variables))):
            reads.add(node.slice.value)
    return reads


def field_problems(contents):
    """Scripts and tests that read a JSON field the backend never sends."""
    fields = backend_fields(contents)
    if not fields:
        return []
    problems = []
    for path in sorted(contents):
        if path.startswith('frontend/') and path.lower().endswith(('.js', '.html', '.htm')):
            text = contents[path]
            if path.lower().endswith(('.html', '.htm')):
                text = '\n'.join(INLINE_SCRIPT.findall(text))
            unknown = sorted(script_reads(text) - fields)
            kind = 'answer of the server'
        elif path.startswith('tests/') and path.endswith('.py'):
            tree = parse_python({path: contents[path]}).get(path)
            unknown = sorted(reads_of_test(tree) - fields) if tree else []
            kind = 'JSON answer'
        else:
            continue
        if unknown:
            problems.append((path, f'Reads the field(s) {", ".join(unknown)} from the {kind}, but the backend never '
                                   f'sends a field with that name. Fields the backend sends: {listed(fields)}. '
                                   'Use the backend\'s field names.'))
    return problems


def cross_file_problems(contents):
    """All four checks, in a fixed order."""
    return (import_problems(contents) + page_script_problems(contents) + script_stop_problems(contents)
            + field_problems(contents))
