# FR-3: long requirement documents are split to fit the smallest active agent

- [x] A requirements document is split into sections, each within a token limit.
- [x] The limit comes from the smallest context window among the agents that can take work now.
- [x] Nothing is lost: every word of the document is in exactly one section.
- [x] The planner reads every section of a long document, not only its beginning.
- [x] No new tables and no migration: sections are worked out from the project's text when asked for.

Code: `django_modules/document_splitting.py`. Tests: `django_modules/test_document_splitting.py`.

## Why

Any section of the requirements may be handed to any worker, so a section has to fit the smallest context window
in the team. Before this, the document was never split, and the planner was given only its first 6000 characters;
anything after that was dropped without a message.

## The limit

| Step | Rule |
|---|---|
| Which agents | Online specialists that have a context window. If none is online, all specialists that have one. If there is none, 8192 is assumed. The master is not counted. |
| Which window | The smallest of those. |
| Tokens per section | `0.8 x window - 2048`, the same budget the scheduler uses (80% of the window, minus room for the answer), and never below 200. |
| Tokens from text | Estimated as characters / 3, rounded up. This is deliberately careful: code and Turkish text use more tokens than English prose. |

Example: an agent with a 4096-token window gives sections of at most 1228 tokens (about 3700 characters).

## How the text is split

1. A Markdown heading (`# Title`, `## Title`) starts a new section and names it. Text before the first heading is
   "Introduction". A document without headings gets "Section 1", "Section 2", and so on.
2. A section that is still too long is divided at paragraph breaks into "Title (part 1)", "Title (part 2)", each
   starting with the heading again.
3. A paragraph that is too long is divided at sentence ends, a sentence that is too long between words, and a
   single word that is too long is cut.

## API

`GET /api/projects/{id}/sections/`

```json
{"projectId": "3",
 "limit": {"tokens": 1228, "contextWindow": 4096, "agent": "enes", "basis": "online"},
 "characters": 19654, "tokens": 6552,
 "sections": [{"index": 1, "title": "Goals", "text": "# Goals\n\n...", "tokens": 1092}]}
```

`basis` is `online`, `registered` (nobody online) or `default` (no agent has a context window).

## Where it is used

- **Task plans dialog.** Under the request box: "Requirements document: 6 sections, each within 1,228 tokens
  (smallest online agent: enes, 4,096-token context)". Hover it for the section list.
- **Planner.** `planning_requirements(project)` replaces the old `requirements_text[:6000]`. A document of up to
  12,000 characters (`PLANNER_REQUIREMENTS_CHARS`) is passed whole. A longer one is passed as the start of every
  section, with an equal share each (short sections give their unused share to longer ones), still within the limit.
- **Planner context window.** The planning request now asks Ollama for a 16,384-token context (`PLANNER_NUM_CTX`;
  0 leaves it to the model). Before, the request did not say, so Ollama used the model's default and silently
  dropped the start of a prompt that did not fit. Both values can be set as environment variables on the master.

## Not covered

- Sections are not stored, and a task does not yet name the section it came from; workers still get their context
  from the plan (FR-17).
- The planner still reads at most 6000 characters; a very long document is summarised by its section starts, not
  planned section by section.
- Only Markdown `#` headings are recognised as section titles.
