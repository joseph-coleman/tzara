---
type: editor
label: Key Points
description: Append a bulleted summary of the whole document at the end.
scope: document
operation: append
Summary: This tool looks at the entire document and appends output at the bottom.  The task is to provide a summarization. 
GenerateMetadata: false
---

# Prompt
Read the whole document and write a short bulleted summary of its key points, under a `## Key points` heading. Summarize what the document actually claims or records - not its structure, and not the fact that it is a document. Aim for three to six bullets. Match the document's own terminology.

Output ONLY the heading and the bullets. No preamble, no commentary, no code fences.
