"""FR-3: a long requirements document is split into sections that fit the smallest active agent.

Why: any section may be handed to any worker, so a section must fit the smallest context window
among the agents that can currently take work.

  section_limit()            how many tokens a section may have, and which agent sets that limit
  split_document(text, n)    pure: the document as sections of at most n tokens, nothing lost
  planning_requirements()    what the planner reads: the whole document when it is short, and
                             otherwise an equal share of every section instead of only the start
  GET /api/projects/{id}/sections/   the sections of a project's requirements, for the page

Nothing is stored: sections are worked out from the project's requirements text when asked for,
so they always match the current text and the current agents.

Tests: django_modules/test_document_splitting.py
"""
import re

from django.conf import settings

from .models import Agent
from .scheduler import CONTEXT_SAFETY, DEFAULT_MAX_TOKENS
from .workspace_api import endpoint, project_record

CHARS_PER_TOKEN = 3            # a careful estimate: code and Turkish text use more tokens than English prose
DEFAULT_CONTEXT_WINDOW = 8192  # used until an agent with a context window exists
MIN_SECTION_TOKENS = 200       # never split finer than this, even for a tiny context window

HEADING = re.compile(r'^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$')
SENTENCE_END = re.compile(r'(?<=[.!?])\s+')


# --- Pure functions ----------------------------------------------------------

def estimate_tokens(text):
    """Roughly how many model tokens the text uses (rounded up)."""
    return -(-len(text) // CHARS_PER_TOKEN)


def tokens_for_context(context_window):
    """Tokens of requirements text one section may use for an agent with this context window.

    The same budget FR-14 uses: 80% of the window, minus room for the answer.
    """
    return max(MIN_SECTION_TOKENS, int(CONTEXT_SAFETY * context_window) - DEFAULT_MAX_TOKENS)


def _pieces(text, limit_chars):
    """Cut text that is too long into pieces of at most limit_chars: by sentence, then by word, then hard."""
    pieces, current = [], ''
    for sentence in SENTENCE_END.split(text):
        while len(sentence) > limit_chars:  # one sentence longer than a whole section
            cut = sentence.rfind(' ', 0, limit_chars + 1)
            cut = cut if cut > 0 else limit_chars
            if current:
                pieces.append(current)
                current = ''
            pieces.append(sentence[:cut].rstrip())
            sentence = sentence[cut:].lstrip()
        if current and len(current) + 1 + len(sentence) > limit_chars:
            pieces.append(current)
            current = sentence
        else:
            current = f'{current} {sentence}' if current else sentence
    if current:
        pieces.append(current)
    return pieces


def _pack(paragraphs, limit_chars):
    """Join paragraphs into as few texts as possible, each at most limit_chars, keeping their order."""
    texts, current = [], ''
    for paragraph in paragraphs:
        for piece in ([paragraph] if len(paragraph) <= limit_chars else _pieces(paragraph, limit_chars)):
            if current and len(current) + 2 + len(piece) > limit_chars:
                texts.append(current)
                current = piece
            else:
                current = f'{current}\n\n{piece}' if current else piece
    if current:
        texts.append(current)
    return texts


def split_document(text, max_tokens):
    """Split a requirements document into sections of at most max_tokens tokens each.

    Returns [{'index': 1, 'title': ..., 'text': ..., 'tokens': ...}, ...] in document order.

    Rules:
      - A Markdown heading ("# Title", "## Title") starts a new section and gives it its title.
        Text before the first heading is "Introduction"; a document without headings gets
        "Section 1", "Section 2", ...
      - A section that is too long is divided at paragraph breaks, then at sentence ends, then
        between words, into "Title (part 1)", "Title (part 2)", ...
      - Nothing is dropped: every word of the document is in exactly one section.
      - Empty text gives no sections.
    """
    limit_chars = max(1, max_tokens) * CHARS_PER_TOKEN
    blocks, title, lines = [], None, []  # blocks: [(title or None, [paragraph, ...])]

    def close():
        paragraphs = [p.strip() for p in re.split(r'\n\s*\n', '\n'.join(lines)) if p.strip()]
        if paragraphs or title:
            blocks.append((title, paragraphs))

    for line in text.replace('\r\n', '\n').replace('\r', '\n').split('\n'):
        heading = HEADING.match(line)
        if heading:
            close()
            title, lines = heading.group(1).strip(), []
        else:
            lines.append(line)
    close()

    has_headings = any(block_title for block_title, _ in blocks)
    sections = []
    for block_title, paragraphs in blocks:
        name = block_title or ('Introduction' if has_headings else None)
        heading_line = f'# {block_title}' if block_title else ''
        room = max(1, limit_chars - (len(heading_line) + 2 if heading_line else 0))
        texts = _pack(paragraphs, room) or ['']
        for part, body in enumerate(texts, start=1):
            label = name and (f'{name} (part {part})' if len(texts) > 1 else name)
            content = '\n\n'.join(piece for piece in (heading_line, body) if piece)
            if content:
                sections.append({'title': label, 'text': content})
    for index, section in enumerate(sections, start=1):
        section['index'] = index
        section['title'] = section['title'] or f'Section {index}'
        section['tokens'] = estimate_tokens(section['text'])
    return sections


def digest(sections, max_chars):
    """One text of at most max_chars that carries the start of every section, in order.

    One section: simply its start. Several: each gets an equal share, and what a short section
    leaves unused goes to the longer ones, so the planner sees the whole document's shape.
    """
    if not sections or max_chars <= 0:
        return ''
    if len(sections) == 1:
        return sections[0]['text'][:max_chars]
    separators = 2 * (len(sections) - 1)
    shares, remaining = {}, max(0, max_chars - separators)
    for position, section in enumerate(sorted(sections, key=lambda s: len(s['text']))):
        share = min(len(section['text']), remaining // (len(sections) - position))
        shares[section['index']] = share
        remaining -= share
    parts = []
    for section in sections:
        share, body = shares[section['index']], section['text']
        parts.append(body if len(body) <= share else body[:max(0, share - 4)].rstrip() + ' ...' if share >= 8 else body[:share])
    return '\n\n'.join(part for part in parts if part)[:max_chars]


# --- Using the database ------------------------------------------------------

def section_limit(now=None):
    """The token limit for one section and the agent that sets it.

    The smallest context window among online specialists; if none is online, among all
    specialists that have one; if there is none at all, DEFAULT_CONTEXT_WINDOW.
    Returns {'tokens': ..., 'contextWindow': ..., 'agent': name or None, 'basis': 'online'|'registered'|'default'}.
    """
    agents = list(Agent.objects.exclude(role='MASTER').filter(context_window__gt=0))
    online = [agent for agent in agents if agent.is_online(now)]
    pool, basis = (online, 'online') if online else (agents, 'registered') if agents else ([], 'default')
    smallest = min(pool, key=lambda agent: (agent.context_window, agent.pk)) if pool else None
    window = smallest.context_window if smallest else DEFAULT_CONTEXT_WINDOW
    return {'tokens': tokens_for_context(window), 'contextWindow': window,
            'agent': smallest.name if smallest else None, 'basis': basis}


def project_sections(project, now=None):
    """(limit, sections) for a project's requirements document."""
    limit = section_limit(now)
    return limit, split_document(project.requirements_text, limit['tokens'])


def planning_requirements(project):
    """The requirements text for the planner's prompt, at most settings.PLANNER_REQUIREMENTS_CHARS characters.

    A document within the limit is passed whole. A longer one used to be cut at the limit, so the
    planner never saw its later parts; now every section contributes its start.
    """
    text, limit = project.requirements_text, settings.PLANNER_REQUIREMENTS_CHARS
    if len(text) <= limit:
        return text
    return digest(project_sections(project)[1], limit)


MIN_TASK_REQUIREMENTS_BYTES = 600  # less room than this is not worth a cut-off fragment


def task_requirements(project, max_bytes):
    """The requirements document for one worker's prompt, at most max_bytes bytes.

    Whole when it fits; otherwise the start of every section (digest). '' when the project has no
    document or there is too little room.
    """
    text = (project.requirements_text or '').strip()
    if not text or max_bytes < MIN_TASK_REQUIREMENTS_BYTES:
        return ''
    if len(text.encode()) <= max_bytes:
        return text
    sections, chars = project_sections(project)[1], max_bytes
    while chars >= MIN_TASK_REQUIREMENTS_BYTES // 3:
        part = digest(sections, chars)
        if len(part.encode()) <= max_bytes:  # letters outside ASCII take more than one byte
            return part
        chars = int(chars * .8)
    return ''


# --- View --------------------------------------------------------------------

@endpoint('GET')
def project_sections_view(request, project_id):
    """GET /api/projects/{id}/sections/ -> the requirements document split to fit the smallest active agent."""
    project = project_record(project_id, active=False)
    limit, sections = project_sections(project)
    return {'projectId': str(project.pk), 'limit': limit, 'characters': len(project.requirements_text),
            'tokens': sum(section['tokens'] for section in sections), 'sections': sections}
