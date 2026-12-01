# Il Matto: the two AI "brains" of my thesis

Code of the two servers behind my experimental thesis **"Il Matto nell'epoca di Palantir"** ("The Fool in the Age of Palantir"), Bachelor's degree in Communication Sciences, University of Insubria, 110/110 cum laude with distinction (supervisor Prof. Luca Daris).

With AI agents I built two complete worlds with opposite political rules, one authoritarian (*Dispotico*) and one liberal (*Virtuoso*): values, founding myths, ontology, epistemology, architecture, urban planning, a supply chain, in about a thousand files. These two servers are the "brains" that speak for each world, remember, and keep writing their own documents.

## How it works

Each brain is a small FastAPI server (`server.py`, started by `run.py`; Dispotico on port 3002, Virtuoso on port 3000) with a simple chat page (`public/index.html`).

For every message the server:
1. searches the world's own notes (an Obsidian vault of Markdown files with front matter);
2. asks the world's NotebookLM notebook for sourced answers, and opens a research round when the context is not enough;
3. builds one context block and answers through the Claude CLI, streaming the reply;
4. classifies the exchange, saves it as a report in the vault, and, when new material is substantial, appends it to the world's `ontologia.md` and `epistemologia.md`;
5. once a night (`autociclo`) asks itself a question and grows from its own reasoning, with every automatic write tagged `origine: autociclo` and logged.

Endpoints: `POST /chat` (streaming), `GET /sessions`, `GET /sessions/{id}/messages`, `DELETE /session/{id}`.

## Run it

```bash
pip install -r dispotico/requirements.txt
export MATTO_VAULT_DIR=/path/to/your/vault      # folder with "Cervello Dispotico/" and "Cervello Virtuoso/"
export MATTO_NOTEBOOK_ID=<notebooklm-notebook-id>
export MATTO_PALANTIR_NOTEBOOK_ID=<shared-notebook-id>
cd dispotico && python run.py
```

Requirements: Python 3.11+, the [Claude Code CLI](https://docs.claude.com/claude-code) logged in, and [`notebooklm-py`](https://pypi.org/project/notebooklm-py/), an unofficial third-party client for NotebookLM. The vault and the dialogue corpus are not in this repository.

## Limits, stated plainly

- It is a case study, not statistical proof: one run, and I intervened during the experiment.
- **Known bug.** In the Dispotico server the automatic ontology update looks for the heading `## Da popolare con le fonti`; in that world's file the heading was missing. The logs show 16 failed automatic writes out of 17, so none of the Dispotico's ten nightly cycles wrote to its ontology. Part of the difference between the two worlds described in the thesis is therefore technical, not a trait of that world. The code is published as it ran, bug included.
- Prompts and notes are in Italian.

## The rule I kept

A system that cannot tell you when it is unsure is a dangerous system.

---
Alessio Passannante · [LinkedIn](https://www.linkedin.com/in/alessiopassannante)
