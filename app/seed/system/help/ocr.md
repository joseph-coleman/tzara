---
title: Converting Documents (OCR)
Summary: Turn PDFs, scans, photos of handwritten notes and office documents into searchable, editable markdown pages.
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
    * **ocr** - Converting PDFs, images and office documents into pages.
    * [architecture](architecture.md) - What runs where, and why it matters to you.
    * [demonstrations](demo.md) - Example pages demonstrating different features.

# Converting documents into pages

Tzara operates on markdown files, which are ust plain text documents.  Other types of documents, such as PDFs, are invisible to any searching, can not edit or modify with links to other documents, nor can we transparently chat with or about the document. 

To solve that, Tzara can convert it into an ordinary markdown page beside the original, and from then on it's a page like any other.  That is, it becomes searchable, linkable, editable, and versioned.

## How to convert

1. Put the file in your vault, wherever you want the page to live.
2. Open your vault's **Index** and select the file (or several).
3. Click **Convert to page**.

Conversion runs in the background and can take several minutes for a long document, or longer depending the speed of your computer.  The [Tasks](/manage/tasks) page shows how far along it is (`running - page 12/40`), and the **Recent Results** table there shows how it finished, including the reason for any failure.

The page appears beside the original, named after it:

```text
notes/scan.pdf        <- your original, left untouched
notes/scan.md         <- the new page
notes/scan/           <- images from the document, if any
    figure-01.png
    figures.json
```

> [!attention]
> Converting never overwrites.  If `scan.md` already exists the file is skipped, because a page you've reviewed and corrected is worth more than a fresh transcript.  To convert again, rename or delete the page first.

## What can be converted

| File | How it's converted | Needs the OCR model |
|------|--------------------|:---:|
| PDF | Each page is read by a vision model | yes |
| arXiv PDF | Built from the author's LaTeX source, not read off the page (see [arXiv papers](#arxiv-papers)) | only as the fallback |
| PNG, JPG, WEBP, BMP, GIF | Read by the vision model as a single page | yes |
| DOCX, ODT, EPUB, RTF | Converted directly from the file's own structure | no |
| PPTX, XLSX | Converted directly; charts become tables of their actual data | no |

Office formats convert exactly, because the text is already in the file.  PDFs and images are *transcribed*: a vision model looks at each page and writes what it reads, which is why they need a model and why the result deserves a review.

## Handwritten notes vs. typeset documents

Tzara treats these two differently.

**Handwritten notes, scans and photos** (a PDF with no text layer, or just an image): the model transcribes your writing, and describes each sketch or diagram in a blockquote where it appears.  Nothing is cut out as a separate image, since a model can't reliably tell a sketch from messy handwriting.  The blockquote *is* the record of the drawing, so edit it like any other text.

**Typeset documents** (a PDF with a text layer, office documents): figures are saved as images in the page's folder and shown in the page with their original captions.  Each figure also gets a description written by the vision model, which is stored in `figures.json` and **never shown on the page**.  It exists only so that search and chat can find a chart by what it shows, not just by its caption.

Figure descriptions need the OCR model even for office documents.  Without one, the images are still saved and shown, just not described.

If a figure description is wrong, edit it in `figures.json`, then use the vault's **reindex** link on [Tasks](/manage/tasks).  Editing only `figures.json` doesn't change the page, so a normal save won't pick it up.

## arXiv papers

A PDF recognized as an arXiv paper, by its file name (`2401.12345v2.pdf`) or the `arXiv:` stamp on its first page, is converted from the author's LaTeX source instead of being read off the page.  This gives exact math, real citations and references, and every figure.  If the source can't be fetched or converted, Tzara falls back to reading the PDF as usual.

This is the **only** part of conversion that uses the internet.  Set `INGEST_ARXIV_FETCH=false` to keep conversion fully local.  Tzara will download the source file archive that contains the `.tex` file as part of the conversion process. 

## What to check after converting

Transcription is good but not perfect.  A faint **p. 3 ▸** line marks where each page of the original begins; click it to see that page right there, and click again to close it.  In the editor it's the `<!-- page 3 -->` line: leave it in place, since deleting it removes that page's view.  On an arXiv paper the lines are placed by matching the text against the PDF, so they fall at the paragraph where each page begins, and figures and tables stay where the paper's source puts them.  Office documents have no page lines.

Skim the page against the original, especially:

- **Numbers.** A table cell or equation is exactly where a misread matters most.
- **Two-column layouts.** Paragraphs can come out in the wrong order where the columns meet.
- **Headers and footers.** A running title or page number occasionally slips into the text.
- **Failed pages.** A page the model couldn't read stays in place as `> **Page 7 was not transcribed:** ...` so you can't miss it.  Transcribe it by hand, or delete the page and convert again, possibly with a different vision model.

Math is written as `\( ... \)` inline and `\[ ... \]` for display, never with `$`, so prices in the text stay prices.

The page's frontmatter records where it came from:

```yaml
Source: scan.pdf
ConvertedWith: Qwen3.6-35B-A3B-MTP-GGUF
ArxivId: 2401.12345
```

`ConvertedWith` names the vision model, or `pandoc`, `docling` or `arxiv-source` for the direct conversions.  `ArxivId` appears on arXiv papers only.

## Setting it up

PDFs and images need a vision model, one that can read images, served by the same LLM server as your chat model.  Tzara does not ship with a suggested vision model. You will need to download one yourself and specifiy it accordingly.  See settings in `.env`:

| Setting=Default | Description |
|-----------------|-------------|
| `LLM_OCR_MODEL=` *(empty)* | The vision model that reads pages.  Empty turns off conversion of PDFs and images; office documents still convert.  May be the same model as `LLM_MODEL` if that one can read images. |
| `LLM_OCR_PAPER_THINK=false` | Let the model reason before transcribing typeset pages.  Off measured just as accurate and nearly twice as fast.  Handwritten pages always reason, where turning it off cost real mistakes. |
| `INGEST_ARXIV_FETCH=true` | Fetch the LaTeX source for arXiv papers.  `false` keeps conversion fully offline. |
| `OCR_RENDER_PX=2560` | Size each page is rendered at, longest side.  Handwritten math gets better up to this size; smaller is faster but misses fine detail. |
| `LLM_OCR_NUM_CTX=16384` | Context window the OCR model is loaded with.  A full-size page fills much of a small window. |
| `LLM_OCR_MAX_TOKENS=8192` | Longest answer allowed for one page. |
| `LLM_OCR_RETRIES=2` | Retries for a page that comes back empty.  Raise this, rather than `LLM_OCR_MAX_TOKENS`, if pages are failing. |

To try a different model without editing `.env`, pick one under **Switch OCR Model** on the [Models](/manage/models) page.  That list shows only models that report being able to read images.  The switch applies to conversions started afterward and lasts until the server restarts; each page's `ConvertedWith` records which model actually wrote it.

## Pasted Images While Editing

Images you paste while editing are described by the same OCR model.  See [Pasting](basics.md#pasting).  Without one the image is still saved, just with no description.

## Experimentation

A lot of the design choices, such as using a vision model, were from testing the document to markdown conversion process with the types of documents readily available.  The source documents were math heavy, so special attention was paid to faithfully converting math papers and handwritten math notes.  And while on the topic of handwritten notes, your success will vary depending on your writing legibility.  So, please experiment with different models.
