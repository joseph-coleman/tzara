---
type: editor
label: Study Q&A
description: Generate question-and-answer pairs from the selected passage
# selection | document | cursor | section
scope: selection
# replace | prepend | append | insert | note
operation: append
# Optional - uncomment to enable; the note below says what each one does.
# capabilities: search_wiki, find_related
# vaults: main
# max_iterations: 4
# choices: 3
# output: Notes.md
# memory: true
# log: true
Title: Study Q&A
Created: 2026-09-15T00:01:34-05:00
Tags: editor
GenerateMetadata: false
---

# Prompt
Write study questions with answers based on the selected passage. Cover its key facts, definitions, and ideas, mixing simple recall with questions that require understanding. Every answer must be supported by the passage; add no outside facts. Write 4 to 8 pairs, fewer for a short passage.

Format each pair as a collapsed callout, with a blank line between pairs:

> [!question]- The question goes here
> The answer goes here.

Output ONLY the callouts. No preamble, no heading, no code fences.