---
Title: Demonstrations
Created: 2026-09-20T10:50:53-05:00
Tags: 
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
    * [architecture](architecture.md) - What runs where, and why it matters to you.
    * **demonstrations** - Example pages demonstrating different features.

# Demonstration pages

These markdown pages are provided as demonstrations of features found in Tzara, or as a place for exmperimentation. 

| Page | What it demonstrates or how to use it |
|------|---------------------------------------|
| [Ticker Analysis](demo/ticker_analysis.md) | This is a full workable example of a Jupyter application that pulls in financial information using the Yahoo finance python library, widgets, and plotting. |
| [Painting Essay](demo/painting_essay.md) | This page serves as a demo in two ways, one is a ready made document to chat about, and another as a document to edit and play around with editing tools. |
| [Data Analysis](demo/data_analysis.md) | This walks through data analysis of a CSV (comman seperated value) file with Jupyter and Chat. | 

# [Ticker Analysis](demo/ticker_analysis.md)

This a fully workable tool that demonstrates the integration of a  Jupyter server for interactive pages.  This tool allows you to specify a ticker (defaults to AAPL), you click the Analyze button and data is returned, and then depending on the tabs, those items are lazilly loaded or generated.  Plots made with Plotly, so they are interactive in the page.  

# [Painting Essay](demo/painting_essay.md)

This page is written to demonstrate two things: document chat and editor tools.  

The essay itself is a simple allegory, and I won't say what it's about because it should be obvious.  I like to use this as a fun way to test and compare local language models. Some questions to ask in chat might be:

* What do you think this essay is really about?
    - This is fun because these AI models can never figure out what is really being talked about. They are, in a word, dumb.
 
Feel free to ask any sorts of questions or continue the conversation about the meaning of life.  

For the **editors tools**, only the the ones built into Tzara work in the system vault.  Custom [editors](help/editors.md) only work in other vaults if so cofigured.  However, for this demonstration, we will builtin. 

While viewing the document, click the Edit link in the top or bottom menu, or click the title, or mod-E (ctrl-E on Linux/Windows, cmd-E Mac), to edit the document.  Select all the text from the heading at the top all the way to the bottom, then to open the "/" menu simply press mod-/ (Ctrl-/ on Linux and Windows, Cmd-/ for Mac), and then type `prompt` or use the mouse to find `prompt` in the menu.  Selecting or clicking that will bring up a small text box asking you to describe what you want to happen. Try typing this:
>
> Convert this into a screenplay.
>
And after some time, something resembling a screenplay might get created. The formatting will probably be off, but it's still a fun demonstration of how to transform your text.
 
# [Data Analysis](demo/data_analysis.md)

This is a simple setup to demonstrate data analysis with jupyter and an LLM.  On the data analysis page linked above, while in edit mode a CSV file uploaded, and that creates an embedding link. The top of the file has a lot of comments describing the origin and other pertinent metadata.  

The source is:
- **Dataset:** Mauna Loa CO₂, monthly (NOAA GML)
- **URL:** https://gml.noaa.gov/webdata/ccgg/trends/co2/co2_mm_mlo.csv

The embed renders the first 50 lines of the CSV, which is mostly the aforementioned comments.  A simple Jupyter block is just under that that uses Pandas to load the dataframe, excluding the comments at the top, and generating a simple plot. 

Now, here is where it can get interesting.  You'll need a chat model with tool support, and you'll need to enable the `CHAT_ENABLE_RUN_PYTHON` in either your `.env` file or the Tzara `config.py` file. 

In the chat box at the bottom of that page, ask the following question:

>
> **Can you generate some summary statistics of this volcano data?**
>

The result, assuming you have a good LLM model loaded and the `run_python` tool is availble by enabling the feature as mentioned above, you should get a prompt asking you to allow some python code the LLM generated to be run.  This is effectively a self created tool construction and human-in-the-loop authorization where you either Accept or Deny.  Assuming the LLM saw the Jupyter cell block already on the page, it knows to ignore lines starting with `#`, and, hopefully, get around to calling `.describe()` on a Pandas dataframe. 

The output of that code gets sent to the LLM as output of the tool call, and the LLM will whatever with it, but hopefully create some nice formatting from the data it was fed.

At this point, the LLM may have only looked at the statistics of the `average` column.  If that's the case, you can press futher, with something like this:
>
> **Can you look at the statistics of all features?**
>

Now you might get a really nice table with all sorts of numbers.  And if you're using a really good model, it may even provide you with some interpretation of the results. 

Here is **actual output** that I got from asking it these two questions, using the model **gpt-oss-120b-mxfp-GGUF**:


> Here are the descriptive statistics for **all numeric columns** in the filtered Mauna Loa CO₂ dataset (rows where the `average` value is positive):
> 
> | Feature | Count | Mean | Std Dev | Min | 25 % | 50 % (Median) | 75 % | Max |
> |---|---|---|---|---|---|---|---|---|
> | **year** | 822 | 1991.92 | 19.79 | 1958 | 1975 | 1992 | 2009 | 2026 |
> | **month** | 822 | 6.49 | 3.45 | 1 | 4 | 6 | 9 | 12 |
> | **decimal date** | 822 | 1992.42 | 19.79 | 1958.2027 | 1975.3125 > | 1992.4167 | 2009.5209 | 2026.6250 |
> | **average** (CO₂ ppm) | 822 | 361.36 | 33.46 | 312.42 | 331.28 | 356.36 | 387.68 | 432.34 |
> | **deseasonalized** (CO₂ ppm) | 822 | 361.35 | 33.39 | 314.44 | 330.88 | 356.49 | 387.71 | 429.51 |
> | **ndays** | 822 | 19.17 | 11.82 | –1 | 14.25 | 25 | 28 | 31 |
> | **sdev** | 822 | –1.99 | 4.48 | –9.99 | 0.21 | 0.40 | 0.57 | 1.31 > |
> | **unc** | 822 | –0.085 | 0.508 | –0.99 | 0.08 | 0.15 | 0.22 | 0.58 |
> 
> **Interpretation highlights**
> 
> * The dataset spans **1958 – 2026** (822 monthly records).  
> * CO₂ concentrations (`average`) have risen from **~312 ppm** to **~432 ppm**, with a mean of **361 ppm** and a standard deviation of **33 ppm**.  
> * The deseasonalized CO₂ values follow a very similar distribution, confirming the seasonal adjustment.  
> * `ndays` (number of days in the month) ranges from –1 (placeholder) to 31, with a typical month having 25‑28 days.  
> * `sdev` and `unc` (standard deviation and uncertainty) are centered near zero, with modest spreads.
> 
> These statistics give a full overview of the numeric attributes in the volcano‑related CO₂ dataset.

