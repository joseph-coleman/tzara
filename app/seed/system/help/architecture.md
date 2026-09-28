---
title: Architecture
GenerateMetadata: false
---

* [help](../help.md)
    * [configurations](configurations.md) - How (and where) to configure things.
    * [basics](basics.md) - The basics of using Tzara.
    * [markdown-syntax](markdown-syntax.md) - The markdown you'll use every day, shown by example.
    * [frontmatter](frontmatter.md) - The metadata block at the top of a page, and what Tzara does with it.
    * [jupyter](jupyter.md) - Jupyter integration details and examples.
    * [agents](agents.md) - Creating agents and how they work
    * [editors](editors.md) - Custom "/" menu commands that transform text as you edit
    * [ocr](ocr.md) - Converting PDFs, images and office documents into pages.
    * **architecture** - What runs where, and why it matters to you.
    * [demonstrations](demo.md) - Example pages demonstrating different features.

# Architecture

Tzara is a handful of Docker containers that talk to each other. You don't need to know most of this to use the wiki, but a few of the lines in this diagram decide things you *do* care about: what to back up, what code can touch your notes, and why search sometimes trails an edit by a few seconds. This page covers only those.

![[architecture.canvas|500]]

| Box | What it does |
|-----|--------------|
| Tzara (web server) | Everything you click. Renders pages, saves edits, runs chat and search. |
| Worker | Everything slow, in the background: indexing, tags and summaries, OCR, agents, and watching your vault folders for edits made outside Tzara. |
| Redis | The to-do list between the two. The web server drops a job in, the worker picks it up. |
| PostgreSQL + pgvector | The search index - chunks, embeddings, links, tags. |
| LLM server | Chat, embeddings, and OCR. Ollama by default; any OpenAI-compatible server works. I use [Lemonade](https://lemonade-server.ai/) for development. |
| Vault files + git history | Your notes, and every saved version of them. |
| Jupyter (page cells) | Runs the code blocks on your pages. |
| Jupyter (agent tools) | Runs the Python tools inside agent files, walled off from everything else. |

## Your files are the source of truth

Everything that matters lives in two folders: your vaults (`VAULTS_LOCATION`) and their git history (`HISTORY_LOCATION`). Back up **both**. The history folder sits outside the vaults, so syncing a vault with Dropbox or similar does not carry its history along. *I tried, and Dropbox does crazy stuff with files.* 

The database is not something you need to back up. It is an index built *from* your files, and the Tasks page can rebuild it one vault at a time. Rebuilding takes a while on a big vault, since every chunk goes back through the embedding model. Generated tags and summaries are written into each page's frontmatter, so they survive a rebuild too. Redis only holds work in flight.

> [!note] The one exception
> Pending agent proposals. Their shadow copies sit in the history folder, but the list of what is waiting for review lives in the database. Accept or reject anything on the [Agent Activity](/agents) page before resetting the database.

## Edits made outside Tzara

Edit a page in Obsidian, or let Dropbox sync one in, and the worker notices within a few seconds. It commits the change to git, then reindexes the page. Until it gets there, search, chat, and the graph still see the old version. If the worker is busy with a reindex or an agent run, the edit waits its turn.  The [Tasks](basics.md#tasks) page shows the queue.

## Code on your pages can reach your notes

Jupyter code blocks on your pages has the whole vault tree and its git history mounted with read and write access. A page's kernel starts in that page's folder. That is what lets a cell read a CSV sitting next to the page or save a plot back beside it. It also means a cell can change or delete any note, in any vault, and reach the internet.  These are **your** files and **your** code, however, only run code you trust. Code pasted from somewhere else has the same reach as something you wrote.

The chat `run_python` tool uses this same kernel, which is why it ships switched off (see [configurations](configurations.md#agents-events-and-python)).  

## Agent tools can't

Python tools written inside agent files run in the *other* Jupyter, which has no vault mounted and sits on its own network with only the worker for company. A tool reaches your notes only through the `wiki` object, one narrow call at a time. The details are in [agent security](agent-security.md) and [jupyter technical details](jupyter/jupyter-technical-details.md).  So, agent tools can't read your files directly with `open()`, you must use the `wiki` interface. 

## Your shared LLM server

The web server and the worker both call the same LLM server - chat and search queries come from the former, while indexing, tags, summaries, OCR, and agents come from the other. While a big reindex or an agent run is going, chat replies slow down because they are sharing it.

The server can live anywhere `LLM_URL` points: the bundled Ollama container, Ollama elsewhere on your network, or any other OpenAI-compatible server. Changing the chat model is free; changing the embedding model forces a full reindex (see [configurations](configurations.md#env)).

## Related

* [configurations](configurations.md) - `.env`, vault locations, LLM settings
* [basics](basics.md) - the Tasks, Kernels, and Agent Activity pages
* [agent security](agent-security.md) - the guardrails around agents
* [jupyter technical details](jupyter/jupyter-technical-details.md) - the two Jupyter containers and the `wiki` object
