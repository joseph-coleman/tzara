---
type: editor
label: Tidy Paragraph
description: Rewrite the paragraph the caret is sitting in, without selecting it first.
scope: cursor
operation: replace
Tags: editor
Summary: This editor tool replaces a single paragraph as determined by the cursor location.  Compare to the editor tool `tighten_section` which operates on an entire section instead of a paragraph.
GenerateMetadata: false
---

# Prompt
Rewrite the block containing the caret so it reads more clearly: fix awkward phrasing, tighten wordiness, and correct grammar or spelling mistakes.

Preserve every fact, the author's voice, and all markdown formatting - links, emphasis, list markers, headings, and code spans stay intact. Do not change the meaning, do not add or remove points, and do not merge or split the block.

Output ONLY the rewritten block. No preamble, no commentary, no code fences.
