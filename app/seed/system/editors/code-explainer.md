---
type: editor
label: Explain code
description: Add a plain prose explanation after the selected code block.
# selection | document | cursor | section
scope: selection
# replace | prepend | append | insert | note
operation: append
# Optional - uncomment to enable; the note below says what each one does.
# capabilities: search_wiki, find_related
vaults: main
# max_iterations: 4
# choices: 3
# output: Notes.md
# memory: true
# log: true
Title: Code Explainer
Created: 2026-09-14T23:56:56-05:00
Tags: editor
GenerateMetadata: false
---

# Prompt
The selected text is source code, possibly wrapped in a markdown code fence. Explain what it does in plain prose: its purpose first, then how it works, calling out any non-obvious logic, side effects, or edge cases. Refer to functions and variables in `inline code`. Do not walk through it line by line and do not reproduce the code.

Output ONLY the explanation. No preamble, no heading, no code fences.