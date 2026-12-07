---
type: editor
label: Tighten Section
description: Tighten the prose of the section the caret is in, keeping its meaning, facts and links; its heading stays as it is.
scope: section
operation: replace
capabilities: read_document
Summary: This demonstrates operating on a section of a markdown document, replacing the section with LLM generated content. Compare with  the `tidy` editor tool which operates on a single paragraph.
GenerateMetadata: false
---

# Prompt

Tighten the prose of this section: cut filler and repetition, prefer plain words, and keep every fact, wikilink, list item and code block. Keep any subheadings, in order. If you need the rest of the page to stay consistent with it (terms, names, tone), call read_document on this page - it returns the text as it is on screen right now.
