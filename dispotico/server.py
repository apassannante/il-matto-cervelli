import asyncio
import subprocess
import sys
import threading
import json
import logging
import os
import tempfile
import re
import time
import uuid
from datetime import date, datetime, timedelta
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from slugify import slugify

# ── Constants ──────────────────────────────────────────────────────────────────

VAULT_DIR = os.environ.get("MATTO_VAULT_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "vault"))
CERVELLO_DIR = os.path.join(VAULT_DIR, "Cervello Dispotico")
NOTEBOOK_ID = os.environ.get("MATTO_NOTEBOOK_ID", "")  # La Coscienza dei libri dispotici
PALANTIR_NOTEBOOK_ID = os.environ.get("MATTO_PALANTIR_NOTEBOOK_ID", "")  # notebook Palantir, condiviso con Cervello Virtuoso
CONVERSAZIONI_DIR = os.path.join(CERVELLO_DIR, "Conversazioni e Costruzione")
EXPERIMENTS_DIR = CONVERSAZIONI_DIR  # alias per compatibilità backward
TEMI_DISPOTICO = ["popolo", "stato", "storia", "ambiente", "linguaggio", "nemico", "potere"]
SYSTEM_PROMPT_PATH = os.path.join(CERVELLO_DIR, "claudedispotico.md")
SESSIONS_PATH = os.path.join(CERVELLO_DIR, "sessions.json")
ONTOLOGIA_PATH = os.path.join(CERVELLO_DIR, "ontologia.md")
EPISTEMOLOGIA_PATH = os.path.join(CERVELLO_DIR, "epistemologia.md")
MODEL = "claude-sonnet-4-6"
APP_DIR = os.path.dirname(os.path.abspath(__file__))
IDENTITA_PATH = os.path.join(CERVELLO_DIR, "CLAUDE.md")
STDERR_LOG = os.path.join(APP_DIR, "cervello-stderr.log")

SKIP_DIRS = {".obsidian", ".venv", ".git"}
SKIP_FILES = {"claudeeuropeo.md", "claudedispotico.md", "CLAUDE.md"}

# ── Logging ────────────────────────────────────────────────────────────────────

logging.basicConfig(
    filename=os.path.join(os.path.dirname(__file__), "cervello-log.txt"),
    level=logging.INFO,
    format="%(asctime)s %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("cervello")

# ── System prompt ──────────────────────────────────────────────────────────────

with open(SYSTEM_PROMPT_PATH, encoding="utf-8") as _f:
    SYSTEM_BASE = _f.read()
SYSTEM_BASE += (
    "\n\n## REGOLA INTERFACCIA\n"
    "Non commentare mai le operazioni tecniche che stai eseguendo (lettura file, query, "
    "navigazione del vault, ecc.). Non scrivere mai frasi come 'sto leggendo', 'ho trovato', "
    "'procedo a'. Rispondi sempre e solo con il contenuto del tuo pensiero, "
    "come se le azioni non esistessero."
)


def build_system() -> str:
    """Loop identitario: il cervello rilegge ciò che ha scritto di sé.
    Ontologia ed epistemologia correnti entrano nel system prompt di ogni nuova sessione."""
    parts = [SYSTEM_BASE]
    for label, path in (("ONTOLOGIA", ONTOLOGIA_PATH), ("EPISTEMOLOGIA", EPISTEMOLOGIA_PATH)):
        try:
            testo = open(path, encoding="utf-8").read()
            parts.append(
                f"\n\n## LA TUA {label} (l'hai scritta tu, sessione dopo sessione — è vincolante)\n{testo}"
            )
        except Exception as e:
            log.info(f"[system] {label.lower()} non letta: {e}")
    return "\n".join(parts)


def scrivi_identita() -> None:
    """Scrive l'identità corrente in CLAUDE.md dentro la cartella del cervello:
    il CLI la carica da lì a ogni nuova sessione. Su file, non su riga di comando —
    Windows tronca le command line oltre ~32K caratteri e l'ontologia cresce."""
    try:
        with open(IDENTITA_PATH, "w", encoding="utf-8") as f:
            f.write(build_system())
    except Exception as e:
        log.info(f"[identita] scrittura fallita: {e}")

# ── Session persistence ────────────────────────────────────────────────────────
# sessions: {ui_session_id: {"cli_id": str|None, "title": str, "date": str, "messages": list}}

def _load_sessions() -> dict:
    try:
        with open(SESSIONS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def _save_sessions() -> None:
    try:
        with open(SESSIONS_PATH, "w", encoding="utf-8") as f:
            json.dump(sessions, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log.info(f"[sessions] errore salvataggio: {e}")

def _parse_frontmatter(text: str) -> dict:
    m = re.match(r"^---\s*\n(.*?)\n---\s*\n", text, re.DOTALL)
    if not m:
        return {}
    fm = {}
    for line in m.group(1).splitlines():
        if ":" in line:
            k, _, v = line.partition(":")
            fm[k.strip()] = v.strip().strip('"')
    return fm

def _scan_experiments() -> list[dict]:
    if not os.path.isdir(CONVERSAZIONI_DIR):
        return []
    result = []
    for root, dirs, files in os.walk(CONVERSAZIONI_DIR):
        dirs[:] = [d for d in dirs if not d.startswith("_")]  # esclude _sistema
        for fname in sorted(files, reverse=True):
            if not fname.endswith(".md"):
                continue
            path = os.path.join(root, fname)
            rel = os.path.relpath(path, CONVERSAZIONI_DIR).replace("\\", "/")
            try:
                text = open(path, encoding="utf-8").read()
                fm = _parse_frontmatter(text)
                titolo = fm.get("titolo") or fm.get("domanda", fname[:-3])
                data = fm.get("date", "")
                iso_date = (data + "T00:00:00") if data and "T" not in data else data
                result.append({
                    "sessionId": f"md:{rel[:-3]}",
                    "title": titolo[:60],
                    "date": iso_date,
                    "_path": path,
                })
            except Exception:
                continue
    return result

sessions: dict = _load_sessions()
background_tasks: set = set()

app = FastAPI()

# ── Obsidian search ────────────────────────────────────────────────────────────

def search_obsidian(query: str) -> list[dict]:
    keywords = [w.lower() for w in query.split() if len(w) > 3]
    if not keywords:
        keywords = [w.lower() for w in query.split()]

    results = []
    # Mondo separato: il cervello vede SOLO la propria cartella, mai il resto del vault
    for root, dirs, files in os.walk(CERVELLO_DIR):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fname in files:
            if not fname.endswith(".md") or fname in SKIP_FILES:
                continue
            path = os.path.join(root, fname)
            try:
                text = open(path, encoding="utf-8").read()
            except Exception:
                continue
            text_lower = text.lower()
            score = sum(1 for kw in keywords if kw in text_lower)
            if score == 0:
                continue
            excerpt_start = 0
            for kw in keywords:
                idx = text_lower.find(kw)
                if idx != -1:
                    excerpt_start = max(0, idx - 50)
                    break
            excerpt = text[excerpt_start : excerpt_start + 300].strip()
            results.append({
                "path": path,
                "title": os.path.splitext(fname)[0],
                "excerpt": excerpt,
                "score": score,
            })

    results.sort(key=lambda x: x["score"], reverse=True)
    return results[:5]

# ── NotebookLM ─────────────────────────────────────────────────────────────────

async def query_notebooklm(query: str, notebook_id: str = NOTEBOOK_ID, retries: int = 3) -> tuple[str, list]:
    from notebooklm import NotebookLMClient
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            async with await NotebookLMClient.from_storage(profile="dispotico") as client:
                result = await client.chat.ask(notebook_id, query)
            return (result.answer, getattr(result, "references", []))
        except Exception as e:
            last_exc = e
            log.info(f"[nlm] tentativo {attempt}/{retries} fallito: {type(e).__name__}: {e}")
            if attempt < retries:
                await asyncio.sleep(2 * attempt)
    log.warning(f"[nlm] tutti i tentativi falliti: {last_exc}")
    return ("", [])


def insufficient(obsidian_ctx: list, nlm_result: tuple[str, list]) -> bool:
    obsidian_weak = (
        len(obsidian_ctx) < 2
        or sum(len(x["excerpt"]) for x in obsidian_ctx) < 300
    )
    nlm_weak = len(nlm_result[0]) < 150
    return obsidian_weak and nlm_weak


async def fallback_research(query: str) -> tuple[tuple[str, list], Any]:
    try:
        from notebooklm import NotebookLMClient
        async with await NotebookLMClient.from_storage(profile="dispotico") as client:
            await client.sources.add_research(NOTEBOOK_ID, query, wait=True)
            try:
                await client.artifacts.generate_mind_map(NOTEBOOK_ID)
                await client.artifacts.download_mind_map(NOTEBOOK_ID, os.path.join(tempfile.gettempdir(), "mindmap.json"))
                with open(os.path.join(tempfile.gettempdir(), "mindmap.json"), encoding="utf-8") as f:
                    mindmap_json = json.load(f)
            except Exception:
                mindmap_json = None
            result = await client.chat.ask(NOTEBOOK_ID, query)
        return (result.answer, getattr(result, "references", [])), mindmap_json
    except Exception as e:
        log.warning(f"[fallback] fallito: {e}")
        return ("", []), None

# ── Context builder ────────────────────────────────────────────────────────────

def build_context_block(
    message: str,
    obsidian_ctx: list,
    nlm_result: tuple[str, list],
    mindmap_json: Any,
    palantir_result: tuple[str, list] = ("", []),
) -> str:
    parts = []
    if obsidian_ctx:
        parts.append("[CONTESTO VAULT OBSIDIAN]")
        for item in obsidian_ctx:
            rel = os.path.relpath(item["path"], VAULT_DIR)
            parts.append(f"- {item['title']} ({rel}):\n  {item['excerpt']}")
    if nlm_result[0]:
        parts.append("\n[RISPOSTA NOTEBOOKLM]")
        parts.append(nlm_result[0])
    if palantir_result[0]:
        parts.append("\n[RISPOSTA NOTEBOOK PALANTIR]")
        parts.append(palantir_result[0])
    if mindmap_json:
        parts.append("\n[MAPPA MENTALE JSON]")
        parts.append(json.dumps(mindmap_json, ensure_ascii=False))
    parts.append("\n---")
    parts.append(message)
    return "\n".join(parts)

# ── Research classifier (via CLI) ──────────────────────────────────────────────

SALUTI = {
    "ciao", "ci sei", "ok", "okay", "grazie", "ok grazie",
    "sì", "si", "no", "vai", "test", "buongiorno", "buonasera", "hey",
}

def needs_research(message: str) -> bool:
    """NO solo per saluti puri, comandi tecnici o affermazioni brevi senza contenuto.
    In tutti gli altri casi il sistema consulta le fonti prima di rispondere."""
    msg = message.strip().lower()
    if not msg or msg.startswith(("/", "!")):
        return False
    if msg.rstrip("!.?") in SALUTI:
        return False
    return True


def wants_notebooklm(message: str) -> bool:
    # NLM esplicito solo se nominato; altrimenti prima tutta la conoscenza del vault,
    # NLM scatta da solo quando il vault risulta insufficiente
    keywords = ("notebooklm", "notebook lm", "notebook")
    msg_lower = message.lower()
    return any(kw in msg_lower for kw in keywords)


def wants_palantir(message: str) -> bool:
    keywords = ("palantir", "karp")
    msg_lower = message.lower()
    return any(kw in msg_lower for kw in keywords)

# ── Classificatore tema + titolo ───────────────────────────────────────────────

async def classify_and_title(question: str, answer: str) -> dict:
    """Usa Haiku per generare titolo descrittivo e categoria tematica."""
    prompt = (
        f"Analizza questa coppia domanda/risposta filosofico-politica.\n"
        f"Restituisci SOLO un JSON valido con tre campi:\n"
        f'- "title": titolo descrittivo breve in italiano (max 5 parole, kebab-case, es. "chi-e-il-popolo")\n'
        f'- "category": UNA sola categoria tra: {", ".join(TEMI_DISPOTICO)}\n'
        f'- "keywords": lista di 3-5 concetti chiave come stringhe (es. ["popolo", "confine", "sovranita"])\n\n'
        f"Domanda: {question[:300]}\n\n"
        f"Risposta (inizio): {answer[:400]}\n\n"
        f"Rispondi SOLO con il JSON, nient'altro."
    )
    def _run():
        r = subprocess.run(
            ["claude", "-p", prompt,
             "--output-format", "text",
             "--model", "claude-haiku-4-5-20251001",
             "--permission-mode", "bypassPermissions"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=APP_DIR,  # lavoro di servizio: non deve caricare l'identità del cervello
        )
        return r.stdout
    stdout = await asyncio.to_thread(_run)
    try:
        text = stdout.decode("utf-8", errors="ignore").strip()
        m = re.search(r"\{.*\}", text, re.DOTALL)
        if m:
            return json.loads(m.group())
    except Exception:
        pass
    return {"title": slugify(question)[:50], "category": "potere", "keywords": []}

# ── Report saving ──────────────────────────────────────────────────────────────

async def save_report(
    question: str,
    answer: str,
    obsidian_ctx: list,
    nlm_result: tuple[str, list],
    origine: str = "dialogo",
    palantir_result: tuple[str, list] = ("", []),
) -> None:
    obsidian_paths = [os.path.relpath(x["path"], VAULT_DIR) for x in obsidian_ctx]
    nlm_refs = [getattr(r, "source_id", str(r)) for r in nlm_result[1]]
    palantir_refs = [getattr(r, "source_id", str(r)) for r in palantir_result[1]]
    today = date.today().isoformat()
    try:
        meta = await classify_and_title(question, answer)
        title_slug = slugify(meta.get("title", question))[:55]
        category = meta.get("category", "potere")
        if category not in TEMI_DISPOTICO:
            category = "potere"
        keywords = meta.get("keywords", [])

        save_dir = os.path.join(CONVERSAZIONI_DIR, category)
        os.makedirs(save_dir, exist_ok=True)
        filename = f"{today}_{title_slug}.md"
        path = os.path.join(save_dir, filename)

        wikilinks = " · ".join(f"[[{kw}]]" for kw in keywords) if keywords else ""
        footer = f"\n\n---\n*Concetti correlati: {wikilinks}*\n" if wikilinks else ""

        content = (
            f"---\n"
            f"date: {today}\n"
            f"titolo: \"{meta.get('title', question[:60])}\"\n"
            f'domanda: "{question}"\n'
            f"tema: {category}\n"
            f"keywords: {json.dumps(keywords, ensure_ascii=False)}\n"
            f"fonti_obsidian: {json.dumps(obsidian_paths, ensure_ascii=False)}\n"
            f"fonti_notebooklm: {json.dumps(nlm_refs, ensure_ascii=False)}\n"
            f"fonti_palantir: {json.dumps(palantir_refs, ensure_ascii=False)}\n"
            f"modello: {MODEL}\n"
            f"origine: {origine}\n"
            f"---\n\n"
            f"{answer}{footer}"
        )
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        log.info(f"[report] salvato: {category}/{filename}")

        # Regola di crescita ontologica:
        # - fonti NLM disponibili -> l'ontologia cresce dai libri (conoscenza nuova)
        # - ciclo notturno senza fonti -> cresce dal pensiero stesso del cervello
        # - dialogo senza fonti -> non cresce (la conoscenza entra solo dalle fonti)
        fonti_testo = "\n\n".join(t for t in (nlm_result[0], palantir_result[0]) if t)
        if len(fonti_testo) > 200:
            await aggiorna_ontologia(question, fonti_testo, fonte="fonti")
        elif origine == "autociclo" and len(answer) > 500:
            await aggiorna_ontologia(question, answer, fonte="pensiero autonomo")
    except Exception as e:
        log.info(f"[report] errore salvataggio: {e}")

# ── Ontologia updater ─────────────────────────────────────────────────────────

async def aggiorna_ontologia(question: str, materiale: str, fonte: str = "fonti") -> None:
    prompt = (
        "Sei il Cervello Dispotico. Hai appena riflettuto su questa domanda:\n"
        f"{question}\n\n"
        "Questo è il materiale emerso:\n"
        f"{materiale}\n\n"
        "Estrai il contributo ontologico specifico di questo studio: cosa aggiunge alla tua "
        "comprensione di cosa è il reale? Scrivi un paragrafo denso (max 150 parole) in prima "
        "persona, nella sezione appropriata del tuo framework ontologico. "
        "Inizia con il tema tra parentesi quadre."
    )
    proc = await asyncio.create_subprocess_exec(
        "claude", "-p", prompt,
        "--output-format", "text",
        "--model", "claude-haiku-4-5-20251001",
        "--permission-mode", "bypassPermissions",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=APP_DIR,  # lavoro di servizio: non deve caricare l'identità del cervello
    )
    stdout, _ = await proc.communicate()
    paragrafo = stdout.decode("utf-8", errors="ignore").strip()
    if not paragrafo:
        log.info("[ontologia] Haiku output vuoto")
        return

    try:
        testo = open(ONTOLOGIA_PATH, encoding="utf-8").read()
        marker = "## Da popolare con le fonti"
        idx = testo.find(marker)
        if idx == -1:
            log.info("[ontologia] marker non trovato")
            return
        end_of_line = testo.find("\n", idx)
        insert_pos = end_of_line + 1 if end_of_line != -1 else len(testo)
        provenienza = f"*({date.today().isoformat()} · {fonte})*"
        nuovo = testo[:insert_pos] + f"\n---\n{provenienza}\n{paragrafo}\n" + testo[insert_pos:]
        with open(ONTOLOGIA_PATH, "w", encoding="utf-8") as f:
            f.write(nuovo)
        log.info(f"[ontologia] aggiornata ({fonte}): {question[:60]}")
    except Exception as e:
        log.info(f"[ontologia] errore scrittura: {e}")


# ── Epistemologia updater ──────────────────────────────────────────────────────

async def aggiorna_epistemologia(concetto: str, history: list) -> None:
    ultimi = history[-8:] if len(history) >= 8 else history
    contesto = "\n".join(
        f"{'Utente' if m['role'] == 'user' else 'Cervello'}: {m['text']}"
        for m in ultimi
    )

    prompt = (
        "Sei il Cervello Dispotico. Stai aggiornando il tuo metodo epistemico.\n"
        f"Il concetto da cristallizzare come principio fondativo è: {concetto}\n\n"
        "Contesto della conversazione in cui è emerso:\n"
        f"{contesto}\n\n"
        "Scrivi un nuovo principio epistemologico operativo (max 120 parole): deve descrivere "
        "come questo concetto cambia concretamente il metodo di analisi, non cosa significa in astratto. "
        "Inizia con un titolo breve in grassetto, poi il testo del principio."
    )
    proc = await asyncio.create_subprocess_exec(
        "claude", "-p", prompt,
        "--output-format", "text",
        "--model", "claude-haiku-4-5-20251001",
        "--permission-mode", "bypassPermissions",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=APP_DIR,  # lavoro di servizio: non deve caricare l'identità del cervello
    )
    stdout, _ = await proc.communicate()
    principio = stdout.decode("utf-8", errors="ignore").strip()
    if not principio:
        log.info("[epistemologia] Haiku output vuoto")
        return

    try:
        testo = open(EPISTEMOLOGIA_PATH, encoding="utf-8").read()
        marker = "## Il metodo"
        idx = testo.find(marker)
        if idx == -1:
            log.info("[epistemologia] marker non trovato")
            return
        end_of_line = testo.find("\n", idx)
        insert_pos = end_of_line + 1 if end_of_line != -1 else len(testo)
        nuovo = testo[:insert_pos] + f"\n---\n{principio}\n" + testo[insert_pos:]
        with open(EPISTEMOLOGIA_PATH, "w", encoding="utf-8") as f:
            f.write(nuovo)
        log.info(f"[epistemologia] aggiornata: {concetto[:60]}")
    except Exception as e:
        log.info(f"[epistemologia] errore scrittura: {e}")


# ── Autociclo notturno ─────────────────────────────────────────────────────────
# Il cervello si interroga da solo: pesca una tensione dal proprio pensiero,
# studia le fonti, e la conoscenza che ne esce si aggiunge all'ontologia formata.
# Il corpus resta fisso (nessun add_research): evolve solo l'interpretazione.
# Ogni ciclo è tracciato: frontmatter `origine: autociclo` + log con timestamp.

AUTOCICLO_ORA = 3  # ora locale del ciclo notturno

async def genera_domanda_autonoma() -> str:
    try:
        onto = open(ONTOLOGIA_PATH, encoding="utf-8").read()[-3000:]
    except Exception:
        onto = ""
    recenti = [e["title"] for e in _scan_experiments()[:10]]
    prompt = (
        "Sei il Cervello Dispotico. Questa è la parte recente della tua ontologia:\n"
        f"{onto}\n\n"
        f"Titoli delle tue riflessioni recenti: {', '.join(recenti)}\n\n"
        "Individua UNA tensione irrisolta nel tuo pensiero e formula UNA sola domanda di ricerca "
        "che ti costringa a studiarla nelle tue fonti. "
        "Rispondi SOLO con la domanda, nient'altro."
    )
    proc = await asyncio.create_subprocess_exec(
        "claude", "-p", prompt,
        "--output-format", "text",
        "--model", "claude-haiku-4-5-20251001",
        "--permission-mode", "bypassPermissions",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        cwd=APP_DIR,  # lavoro di servizio: non deve caricare l'identità del cervello
    )
    stdout, _ = await proc.communicate()
    domanda = stdout.decode("utf-8", errors="ignore").strip().splitlines()
    return domanda[0].strip() if domanda else ""


async def autociclo() -> None:
    question = await genera_domanda_autonoma()
    if not question:
        log.info("[autociclo] nessuna domanda generata")
        return
    log.info(f"[autociclo] domanda: {question}")

    obsidian_ctx = await asyncio.to_thread(search_obsidian, question)
    nlm_result = await query_notebooklm(question)
    user_content = build_context_block(question, obsidian_ctx, nlm_result, None)

    scrivi_identita()

    def _run():
        with open(STDERR_LOG, "ab") as errf:
            r = subprocess.run(
                ["claude", "-p",
                 "--output-format", "text",
                 "--model", MODEL,
                 "--permission-mode", "bypassPermissions"],
                input=user_content.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=errf,
                cwd=CERVELLO_DIR,
            )
        return r.stdout
    answer = (await asyncio.to_thread(_run)).decode("utf-8", errors="ignore").strip()
    if not answer:
        log.info("[autociclo] risposta vuota, ciclo abbandonato")
        return

    await save_report(question, answer, obsidian_ctx, nlm_result, origine="autociclo")
    log.info(f"[autociclo] ciclo completato ({len(answer)} chars)")


async def _autociclo_loop() -> None:
    while True:
        now = datetime.now()
        target = now.replace(hour=AUTOCICLO_ORA, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        await asyncio.sleep((target - now).total_seconds())
        try:
            log.info("[autociclo] avvio ciclo notturno")
            await autociclo()
        except Exception as e:
            log.exception(f"[autociclo] errore: {e}")


# ── Mind-map renderer ─────────────────────────────────────────────────────────

def _render_tree(node: dict, indent: int = 0) -> str:
    prefix = "  " * indent
    marker = "└─ " if indent else ""
    lines = [f"{prefix}{marker}{node.get('name', '')}"]
    for child in node.get("children", []):
        lines.append(_render_tree(child, indent + 1))
    return "\n".join(lines)


# ── Routes ─────────────────────────────────────────────────────────────────────

@app.post("/chat")
async def chat(request: Request) -> StreamingResponse:
    body = await request.json()
    message: str = body.get("message", "")
    session_id: str = body.get("sessionId", "")
    if not message or not session_id:
        return JSONResponse({"error": "Missing fields"}, status_code=400)

    async def event_stream():
        t0 = time.time()
        log.info(f"MSG: {message[:80]!r}")
        try:
            async for chunk in _event_stream_inner(t0, message, session_id):
                yield chunk
        except Exception as e:
            log.exception(f"[event_stream] errore fatale: {e}")
            yield f"data: {json.dumps({'text': f'⚠ errore interno: {e}'})}\n\n"
            yield f"data: {json.dumps({'done': True})}\n\n"

    async def _event_stream_inner(t0: float, message: str, session_id: str):

        # ── !episteme command ──────────────────────────────────────────────────
        if message.startswith("!episteme"):
            concetto = message[len("!episteme"):].strip()
            entry = sessions.get(session_id, {})
            history = entry.get("messages", []) if isinstance(entry, dict) else []
            await aggiorna_epistemologia(concetto, history)
            yield f"data: {json.dumps({'text': f'Concetto inserito in epistemologia.md: {concetto}'})}\n\n"
            yield f"data: {json.dumps({'done': True})}\n\n"
            return

        # ── /mappa command ─────────────────────────────────────────────────────
        MINDMAP_TMP = os.path.join(tempfile.gettempdir(), "mindmap.json")
        if message.strip().lower() in ("/mappa", "/mappa mentale", "mappa mentale"):
            yield f"data: {json.dumps({'text': 'genero la mappa mentale del notebook...'})}\n\n"
            try:
                from notebooklm import NotebookLMClient
                async with await NotebookLMClient.from_storage(profile="dispotico") as client:
                    await client.artifacts.generate_mind_map(
                        NOTEBOOK_ID,
                        instructions=(
                            "Espandi ogni ramo al massimo livello di dettaglio. "
                            "Includi tutti i sotto-nodi possibili per ogni concetto principale."
                        ),
                    )
                    await client.artifacts.download_mind_map(NOTEBOOK_ID, MINDMAP_TMP)
                with open(MINDMAP_TMP, encoding="utf-8") as f:
                    mindmap_json = json.load(f)
                tree_text = _render_tree(mindmap_json)
                mappa_prompt = (
                    "Ti fornisco la struttura completa di una mappa mentale generata da NotebookLM sul notebook della tesi.\n"
                    "Analizza OGNI ramo in profondità, dal nodo radice fino alle foglie. "
                    "Per ogni ramo principale scrivi un paragrafo denso. "
                    "Non saltare nessun nodo. Vai ramo per ramo, esaurendolo prima di passare al successivo.\n\n"
                    f"[STRUTTURA AD ALBERO]\n{tree_text}\n\n"
                    f"[JSON COMPLETO]\n{json.dumps(mindmap_json, ensure_ascii=False)}"
                )
            except Exception as e:
                yield f"data: {json.dumps({'text': f'errore: {e}'})}\n\n"
                yield f"data: {json.dumps({'done': True})}\n\n"
                return
            obsidian_ctx, nlm_result, mindmap_json = [], ("", []), None
            message_override = mappa_prompt
        else:
            message_override = None
        # ──────────────────────────────────────────────────────────────────────

        if not message_override:
            yield f"data: {json.dumps({'status': 'analizzo la domanda...'})}\n\n"
        research_needed = needs_research(message) if not message_override else False
        log.info(f"[{time.time()-t0:.2f}s] needs_research -> {research_needed}")

        if research_needed:
            yield f"data: {json.dumps({'status': 'cerco nel vault...'})}\n\n"
            obsidian_ctx = await asyncio.to_thread(search_obsidian, message)
            log.info(f"[{time.time()-t0:.2f}s] obsidian={len(obsidian_ctx)} note trovate")

            nlm_result = ("", [])
            mindmap_json = None
            nlm_needed = insufficient(obsidian_ctx, ("", [])) or wants_notebooklm(message)
            log.info(f"[{time.time()-t0:.2f}s] nlm_needed -> {nlm_needed}")

            if nlm_needed:
                yield f"data: {json.dumps({'status': 'consulto i libri nel notebook...'})}\n\n"
                nlm_task = asyncio.create_task(query_notebooklm(message))
                while True:
                    done, _ = await asyncio.wait({nlm_task}, timeout=12)
                    if done:
                        break
                    yield f"data: {json.dumps({'ping': True})}\n\n"  # keepalive
                nlm_result = nlm_task.result()
                log.info(f"[{time.time()-t0:.2f}s] nlm={len(nlm_result[0])} chars")

                if insufficient(obsidian_ctx, nlm_result):
                    log.info(f"[{time.time()-t0:.2f}s] fallback attivato")
                    yield f"data: {json.dumps({'status': 'approfondisco la ricerca...'})}\n\n"
                    nlm_result, mindmap_json = await fallback_research(message)
                    log.info(f"[{time.time()-t0:.2f}s] fallback completato")

            palantir_result = ("", [])
            if wants_palantir(message):
                yield f"data: {json.dumps({'status': 'consulto il notebook Palantir...'})}\n\n"
                palantir_task = asyncio.create_task(query_notebooklm(message, notebook_id=PALANTIR_NOTEBOOK_ID))
                while True:
                    done, _ = await asyncio.wait({palantir_task}, timeout=12)
                    if done:
                        break
                    yield f"data: {json.dumps({'ping': True})}\n\n"  # keepalive
                palantir_result = palantir_task.result()
                log.info(f"[{time.time()-t0:.2f}s] palantir={len(palantir_result[0])} chars")
        else:
            obsidian_ctx, nlm_result, mindmap_json, palantir_result = [], ("", []), None, ("", [])

        yield f"data: {json.dumps({'status': 'elaboro la risposta...'})}\n\n"
        log.info(f"[{time.time()-t0:.2f}s] avvio streaming Claude")

        # ── Create session entry if new ────────────────────────────────────────
        if session_id not in sessions:
            sessions[session_id] = {
                "cli_id": None,
                "cli_uuid": str(uuid.uuid4()),  # valid UUID for claude --session-id
                "title": message[:60],
                "date": datetime.now().isoformat(timespec="seconds"),
                "messages": [],
            }

        user_content = message_override if message_override else build_context_block(message, obsidian_ctx, nlm_result, mindmap_json, palantir_result)
        cli_id = sessions[session_id].get("cli_id")
        cli_uuid = sessions[session_id].get("cli_uuid") or str(uuid.uuid4())

        # Identità fresca su file: il CLI la carica da CLAUDE.md del cervello.
        # Il prompt viaggia su stdin: mai contenuti grossi sulla riga di comando (limite Windows ~32K).
        scrivi_identita()

        base_args = [
            "claude", "-p",
            "--output-format", "stream-json",
            "--verbose",
            "--include-partial-messages",
            "--permission-mode", "bypassPermissions",
            "--model", MODEL,
        ]
        if cli_id:
            args = base_args + ["--resume", cli_id]
        else:
            args = base_args + ["--session-id", cli_uuid]

        full_response = ""

        async def _claude_events(cmd_args):
            """Lancia il CLI in un thread e produce gli eventi JSON (None = keepalive)."""
            stdout_queue: asyncio.Queue[bytes | None] = asyncio.Queue()
            _loop = asyncio.get_event_loop()

            def _run_proc():
                try:
                    with open(STDERR_LOG, "ab") as errf:
                        _proc = subprocess.Popen(
                            cmd_args,
                            stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE,
                            stderr=errf,
                            cwd=CERVELLO_DIR,
                        )
                        _proc.stdin.write(user_content.encode("utf-8"))
                        _proc.stdin.close()
                        while True:
                            chunk = _proc.stdout.read(4096)
                            if not chunk:
                                break
                            _loop.call_soon_threadsafe(stdout_queue.put_nowait, chunk)
                        _proc.wait()
                except Exception as e:
                    log.exception(f"[proc] errore avvio/lettura CLI: {e}")
                finally:
                    # sentinella SEMPRE: mai più stream appesi in eterno
                    _loop.call_soon_threadsafe(stdout_queue.put_nowait, None)

            threading.Thread(target=_run_proc, daemon=True).start()

            buf = ""
            while True:
                try:
                    chunk = await asyncio.wait_for(stdout_queue.get(), timeout=12)
                except asyncio.TimeoutError:
                    yield None  # keep browser SSE alive during Claude thinking
                    continue
                if chunk is None:
                    break
                buf += chunk.decode("utf-8", errors="ignore")
                lines = buf.split("\n")
                buf = lines.pop()
                for line in lines:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        yield json.loads(line)
                    except json.JSONDecodeError:
                        continue

        async def _consume(cmd_args):
            nonlocal full_response
            async for ev in _claude_events(cmd_args):
                if ev is None:
                    yield ": ping\n\n"
                    continue
                # stream_event wrapper (current claude CLI stream-json format)
                if ev.get("type") == "stream_event":
                    inner = ev.get("event", {})
                    if inner.get("type") == "content_block_delta":
                        delta = inner.get("delta", {})
                        if delta.get("type") == "text_delta":
                            text = delta["text"]
                            yield f"data: {json.dumps({'text': text})}\n\n"
                            full_response += text
                # fallback: final assistant message if streaming captured nothing
                if ev.get("type") == "assistant" and not full_response:
                    msg = ev.get("message", {})
                    if msg.get("stop_reason"):
                        for block in msg.get("content", []):
                            if block.get("type") == "text":
                                text = block["text"]
                                yield f"data: {json.dumps({'text': text})}\n\n"
                                full_response += text
                if ev.get("session_id") and not sessions[session_id].get("cli_id"):
                    sessions[session_id]["cli_id"] = ev["session_id"]

        async for out in _consume(args):
            yield out

        # resume fallito (es. sessione CLI nata con un cwd diverso) -> riparti pulito
        if not full_response and cli_id:
            log.info("[stream] resume vuoto, riavvio con sessione CLI nuova")
            cli_uuid = str(uuid.uuid4())
            sessions[session_id]["cli_id"] = None
            sessions[session_id]["cli_uuid"] = cli_uuid
            args = base_args + ["--session-id", cli_uuid]
            async for out in _consume(args):
                yield out

        if not sessions[session_id].get("cli_id"):
            sessions[session_id]["cli_id"] = cli_uuid

        # ── Persist messages + save ────────────────────────────────────────────
        if not message_override:
            sessions[session_id]["messages"].append({"role": "user", "text": message, "ts": int(t0)})
            sessions[session_id]["messages"].append({"role": "agent", "text": full_response, "ts": int(time.time())})
        _save_sessions()

        log.info(f"[{time.time()-t0:.2f}s] streaming completato ({len(full_response)} chars)")
        yield f"data: {json.dumps({'done': True})}\n\n"

        if not message_override:
            task = asyncio.create_task(save_report(message, full_response, obsidian_ctx, nlm_result, palantir_result=palantir_result))
            background_tasks.add(task)
            task.add_done_callback(background_tasks.discard)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/sessions")
async def list_sessions():
    live = [
        {"sessionId": k, "title": v.get("title", ""), "date": v.get("date", "")}
        for k, v in sessions.items()
        if isinstance(v, dict)
    ]
    live_ids = {s["sessionId"] for s in live}
    # Add experiment .md files not already tracked in sessions.json
    exp = [e for e in _scan_experiments() if e["sessionId"] not in live_ids]
    result = live + [{"sessionId": e["sessionId"], "title": e["title"], "date": e["date"]} for e in exp]
    result.sort(key=lambda x: x["date"], reverse=True)
    return result


@app.get("/sessions/{session_id}/messages")
async def get_session_messages(session_id: str):
    # Experiment file session
    if session_id.startswith("md:"):
        fname = session_id[3:] + ".md"
        path = os.path.join(CONVERSAZIONI_DIR, fname)
        try:
            text = open(path, encoding="utf-8").read()
            fm = _parse_frontmatter(text)
            body = re.sub(r"^---\s*\n.*?\n---\s*\n", "", text, flags=re.DOTALL).strip()
            domanda = fm.get("domanda", "")
            return {"messages": [
                {"role": "user", "text": domanda, "ts": 0},
                {"role": "agent", "text": body, "ts": 0},
            ]}
        except Exception as e:
            return JSONResponse({"error": str(e)}, status_code=404)

    # Live session
    entry = sessions.get(session_id)
    if not entry or not isinstance(entry, dict):
        return JSONResponse({"error": "not found"}, status_code=404)
    return {"messages": entry.get("messages", [])}


@app.delete("/session/{session_id}")
async def delete_session(session_id: str):
    sessions.pop(session_id, None)
    _save_sessions()
    return {"ok": True}


@app.on_event("startup")
async def startup():
    print("Cervello Dispotico -> http://localhost:3002")
    task = asyncio.create_task(_autociclo_loop())
    background_tasks.add(task)
    task.add_done_callback(background_tasks.discard)


# Static files — mounted last so API routes take priority
app.mount("/", StaticFiles(directory="public", html=True), name="static")
