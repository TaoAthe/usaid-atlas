# USAID Atlas

A local, map-first explorer for the **USAID Files** — the 459 documents usaid.gov posted in late 2026 — built on top of
Kevin Bass's structured dataset, [kevinnbass/usaid-files-data](https://github.com/kevinnbass/usaid-files-data).

It turns a flat pile of PDFs into something you can move through:

- **Map** of places and connections, with lines from USAID headquarters out to where the work happened
- **Time slider** with jump-to-date marks, and a day view of what happened on a given day
- **People and organizations** master list — select one (or several) and everything associated with them lights up
- **Email and chat threads** followed message to message
- **Search** three ways at once: extracted rows, exact words in the page text, and similar meaning (local embeddings)
- **Related documents** for every document, by meaning
- **Ask** a question and get an answer drawn only from the documents, with the passages it used
- **Entity merge** review (first-run popups and a merge table) so "J. Smith" and "John Smith" become one person
- Document thumbnails, hover summaries, and the original PDF one click away

Everything runs on your own computer. Search embeddings are always local (Ollama). The chat model for summaries and
the Ask box is your choice: a local Ollama model, an Ollama cloud model, LM Studio, OpenRouter, or — with your own key —
**ChatGPT (OpenAI)** or **Claude (Anthropic)**.

## What you need

- Windows (the scripts are PowerShell; the Python itself is cross-platform)
- [Python 3.12](https://www.python.org/downloads/)
- [Ollama](https://ollama.com/) with the embedding model and at least one chat model:
  ```powershell
  ollama pull nomic-embed-text
  ollama pull qwen3.5        # or any chat model you like
  ```
- [Git](https://git-scm.com/)
- About 1.5 GB of disk space; an internet connection for the map tiles

## Set up

The app expects the dataset to sit **next to it**, in the same parent folder:

```
USAID FILES\
  usaid-atlas\          <- this repository
  usaid-files-data\     <- Kevin Bass's dataset
```

```powershell
mkdir "USAID FILES"; cd "USAID FILES"
git clone https://github.com/kevinnbass/usaid-files-data
git clone https://github.com/TaoAthe/usaid-atlas
cd usaid-atlas

python -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt

# 1. build the map / people / threads layer (a few minutes, no AI needed)
.\.venv\Scripts\python.exe build\build_layer.py

# 2. embeddings, related documents and summaries (needs Ollama running; resumable - stop and restart any time)
.\.venv\Scripts\python.exe build\enrich.py
#    embeddings only, skip summaries:   build\enrich.py --embed-only
#    summaries with a chosen model:     build\enrich.py --summaries-only --model anthropic/claude-sonnet-4-5
```

## Run

```powershell
.\start-atlas.ps1
```

It opens http://localhost:8765 in your browser. Close the window to stop it. The server listens on this computer only.

## Choosing models, and bringing your own key (BYOK)

Click **⚙ Models** in the app.

- **Ask box** and **Summaries** each get their own model.
- **Your own API keys (BYOK):** tick **ChatGPT (OpenAI)** or **Claude (Anthropic)**, paste your key, press **Test**,
  then **Save**. Their models then appear in both lists.
  - Get a key: OpenAI at https://platform.openai.com/api-keys, Anthropic at https://console.anthropic.com/settings/keys
  - Keys are saved only in `config.json` on your computer (which is git-ignored) and are sent only to that provider.
  - You can instead set `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` as environment variables; the app picks them up.
  - Using a cloud provider sends the document passages behind your question to that provider, and is billed to your account.
- Other OpenAI-compatible services (LM Studio, OpenRouter, …) can be turned on in `config.json`;
  see `config.example.json`. Model references look like `ollama/qwen3.5:latest`, `openai/gpt-5`,
  `anthropic/claude-sonnet-4-5`, `openrouter/<model>`.

There is also a console picker: `.\.venv\Scripts\python.exe pick_model.py`.

## How it fits together

| File | What it does |
|---|---|
| `build/build_layer.py` | Reads `usaid-files-data` (never changes it) and writes `data/atlas.db`: people, organizations, places with coordinates, dates, threads, merge suggestions, thumbnails |
| `build/enrich.py` | Writes `data/enrich.db`: text chunks with local embeddings, related documents, summaries |
| `server.py` | Local web server and API (standard library + numpy) |
| `llm.py` | The one place that talks to language models: Ollama, OpenAI-compatible services, OpenAI, Anthropic |
| `app/` | The browser app (MapLibre + deck.gl) |
| `data/decisions.db` | Your merge decisions; kept across rebuilds |
| `ingest/ingest.py` | Older stage-1 ingest straight from a folder of PDFs (needs spaCy and Tesseract); not used by the current pipeline |

## A note on the summaries and answers

Summaries and Ask answers are written by a language model and can be wrong. The app labels each one with the model
that wrote it and always links back to the page and the exact words. Check the source before you rely on it.

## Credits and licence

- Documents: U.S. government works as posted on usaid.gov.
- Structured data, page text and rows: **Kevin Bass**, [usaid-files-data](https://github.com/kevinnbass/usaid-files-data),
  CC BY 4.0. This app reads that dataset; it is not part of this repository.
- USAID Atlas code: Ricky Hicks (Dr. Tripper), MIT licence — see `LICENSE`.
