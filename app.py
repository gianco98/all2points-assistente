# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "claude-agent-sdk>=0.2.188",
#   "keyring",
#   "fastapi",
#   "uvicorn",
#   "websockets",
#   "python-multipart",
# ]
# ///
"""Assistente All2Points: chat nel browser basata su Claude (Agent SDK), pagata con i crediti API.

Gira solo sul computer di chi la usa (http://127.0.0.1:8765). Ognuno del team usa la sua chiave.
"""

import asyncio
import calendar
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
import warnings
import webbrowser
from datetime import date, datetime, timedelta
from pathlib import Path

import keyring
import uvicorn
from fastapi import FastAPI, File, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    ResultMessage,
    StreamEvent,
    TaskNotificationMessage,
    TaskStartedMessage,
    TaskUpdatedMessage,
    SystemMessage,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
    create_sdk_mcp_server,
    delete_session,
    get_session_info,
    get_session_messages,
    list_sessions,
    rename_session,
    tool,
)
from claude_agent_sdk.types import TERMINAL_TASK_STATUSES, PermissionResultAllow, PermissionResultDeny

PORTA = int(os.environ.get("A2P_PORTA", "8765"))  # un'altra porta serve per provare una versione nuova
ORIGINI = {f"http://127.0.0.1:{PORTA}", f"http://localhost:{PORTA}"}
HOST_OK = {f"127.0.0.1:{PORTA}", f"localhost:{PORTA}"}
WINDOWS = sys.platform == "win32"
CODICE = Path(__file__).resolve().parent
BASE = Path.home() / "All2Points Assistente"
PROGETTI = BASE / "progetti"
CONFIG = BASE / "config.json"
REGOLE = BASE / "Regole di Gianco - correzioni.md"
FILE_PROGRAMMATE = BASE / "attivita.json"
PLUGIN_DESKTOP = BASE / "plugin-desktop"
REPO = "gianco98/all2points-assistente"
SVILUPPO = BASE / "sviluppo"  # copia del repo in cui l'assistente migliora sé stesso
PROGETTO_SVILUPPO = "Assistente - sviluppo"
# Skill di Claude Desktop legate a strumenti che esistono solo lì (documenti, browser e computer di Desktop).
SKILL_SOLO_DESKTOP = {"docs", "google-workspace", "computer-use", "chrome-browser", "built-in-browser",
                      "setup-cowork", "morning", "schedule"}
MODELLI = {"opus": "claude-opus-5-5", "sonnet": "claude-sonnet-5-5", "haiku": "claude-haiku-5-5"}
# Permessi: "auto" valuta il rischio di ogni azione, fa da solo quelle sicure e blocca quelle pericolose;
# "chiedi" chiede conferma per comandi e modifiche ai file.
PERMESSI = {"auto": "auto", "chiedi": "default"}
PLAYWRIGHT_MCP = "@playwright/mcp@0.0.83"
# Strumenti che non chiedono conferma: lettura, skill, DaVinci, browser e avvisi.
# Comandi e modifiche ai file chiedono sempre, con l'opzione "consenti sempre in questa chat".
SENZA_CONFERMA = (
    "Read", "Glob", "Grep", "Skill", "TodoWrite", "WebSearch", "WebFetch", "Task", "Agent",
    "mcp__davinci__", "mcp__browser__", "mcp__avvisi__",
)
# Lista dei passi (todo list) e file che il riquadro «Anteprima» sa mostrare.
STRUMENTI_TODO = ("TodoWrite",)
STRUMENTI_FILE = ("Write", "Edit", "MultiEdit")
ESTENSIONI_ANTEPRIMA = {".html", ".htm", ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg"}
STRUMENTI_AGENTE = ("Task", "Agent")
STATI_PASSI = {"completed": "fatto", "in_progress": "in_corso"}
KEYRING = ("all2points-assistente", "anthropic")
KEYRING_ESTENSIONE = ("all2points-assistente", "playwright-extension")

warnings.filterwarnings("ignore", message="can_use_tool will not be invoked")

# Finestre aperte e lavori in corso: servono per spegnere il motore quando non serve
# e per aggiornare l'app senza interrompere un lavoro.
ATTIVITA = {"finestre": 0, "lavori": 0, "ultima": time.monotonic()}
SPEGNI_DOPO_MINUTI = 20


def versione() -> str:
    try:
        return (CODICE / "VERSIONE").read_text(encoding="utf-8").strip()[:7]
    except OSError:
        return "sviluppo"


# ---------- configurazione ----------

def leggi_config() -> dict:
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def salva_config(cfg: dict) -> None:
    BASE.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, indent=2, ensure_ascii=False), encoding="utf-8")


def prepara_cartelle() -> None:
    PROGETTI.mkdir(parents=True, exist_ok=True)
    cfg = leggi_config()
    if "avvisi_topic" not in cfg:
        cfg["avvisi_topic"] = "a2p-" + uuid.uuid4().hex[:16]
    cfg.setdefault("nome", "")
    cfg.setdefault("modello", "opus")
    cfg.setdefault("permessi", "auto")
    cfg.setdefault("cartelle_extra", [])
    cfg.setdefault("spesa_mese", {})
    salva_config(cfg)
    if not REGOLE.exists():
        modello_regole = CODICE / "Regole di Gianco - correzioni.md"
        if modello_regole.exists():
            shutil.copy(modello_regole, REGOLE)


def prepara_sviluppo() -> None:
    """Il progetto «Assistente - sviluppo»: una copia del repo dell'app dove Claude la migliora.
    Serve git; senza, il progetto non compare e l'app funziona come prima."""
    git = shutil.which("git")
    if not git:
        return
    if not (SVILUPPO / ".git").is_dir():
        if SVILUPPO.exists():
            return  # c'è già qualcosa con quel nome: non lo tocchiamo
        try:
            subprocess.run([git, "clone", "-q", f"https://github.com/{REPO}.git", str(SVILUPPO)],
                           timeout=180, check=True, capture_output=True)
        except (OSError, subprocess.SubprocessError):
            return
    progetto = PROGETTI / PROGETTO_SVILUPPO
    (progetto / "allegati").mkdir(parents=True, exist_ok=True)
    collegamento = progetto / "cartella.txt"
    if not collegamento.exists():
        collegamento.write_text(str(SVILUPPO), encoding="utf-8")


def chiave_valida(chiave: str) -> bool:
    richiesta = urllib.request.Request(
        "https://api.anthropic.com/v1/models",
        headers={"x-api-key": chiave, "anthropic-version": "2023-06-01"},
    )
    try:
        urllib.request.urlopen(richiesta, timeout=20)
    except urllib.error.HTTPError as errore:
        return errore.code != 401
    except OSError:
        pass
    return True


def _file_segreti() -> Path:
    return BASE / ".segreti.json"


def leggi_segreto(voce: tuple[str, str]) -> str | None:
    """Portachiavi di sistema (Mac/Windows); se non c'è, un file leggibile solo dall'utente."""
    try:
        return keyring.get_password(*voce)
    except Exception:
        try:
            return json.loads(_file_segreti().read_text(encoding="utf-8")).get(voce[1])
        except (OSError, ValueError):
            return None


def salva_segreto(voce: tuple[str, str], valore: str) -> None:
    try:
        keyring.set_password(*voce, valore)
        return
    except Exception:
        pass
    try:
        dati = json.loads(_file_segreti().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        dati = {}
    dati[voce[1]] = valore
    BASE.mkdir(parents=True, exist_ok=True)
    _file_segreti().write_text(json.dumps(dati), encoding="utf-8")
    os.chmod(_file_segreti(), 0o600)


def chiave() -> str | None:
    return os.environ.get("ANTHROPIC_API_KEY") or leggi_segreto(KEYRING)


def nome_sicuro(nome: str) -> str:
    nome = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", nome).strip().strip(".")
    return nome[:80]


def cartella_progetto(nome: str) -> Path:
    pulito = nome_sicuro(nome)
    if not pulito:
        raise HTTPException(400, "Nome progetto non valido")
    cartella = PROGETTI / pulito
    if not cartella.is_dir():
        raise HTTPException(404, "Progetto non trovato")
    return cartella


def cartella_lavoro(nome: str) -> Path:
    """Dove Claude lavora: la cartella vera collegata al progetto (es. Desktop\\claude code, con il suo
    CLAUDE.md e la sua memoria) oppure, se non ce n'è una, la cartella del progetto nell'app.
    Il collegamento sta in «cartella.txt» dentro il progetto: ognuno ha i suoi percorsi sul suo computer."""
    dati = cartella_progetto(nome)
    try:
        collegata = Path((dati / "cartella.txt").read_text(encoding="utf-8").strip())
    except OSError:
        return dati
    return collegata if collegata.is_dir() else dati


def registra_spesa(dollari: float) -> None:
    if dollari <= 0:
        return
    cfg = leggi_config()
    mese = time.strftime("%Y-%m")
    cfg.setdefault("spesa_mese", {})[mese] = round(cfg["spesa_mese"].get(mese, 0) + dollari, 4)
    salva_config(cfg)


def avvisa_telefono(testo: str, titolo: str = "Assistente All2Points") -> bool:
    topic = leggi_config().get("avvisi_topic")
    if not topic:
        return False
    richiesta = urllib.request.Request(
        f"https://ntfy.sh/{topic}",
        data=testo.encode("utf-8"),
        headers={"Title": titolo.encode("utf-8").decode("latin-1", "ignore")},
        method="POST",
    )
    try:
        urllib.request.urlopen(richiesta, timeout=15)
        return True
    except OSError:
        return False


# ---------- server MCP ----------

def cartelle_claude_desktop() -> list[Path]:
    """Dove il Claude Desktop di chi usa l'app tiene estensioni e plugin. Cambia da computer a computer:
    Mac, Windows con l'installatore (APPDATA) e Windows del Microsoft Store (LOCALAPPDATA/Claude-Data)."""
    if not WINDOWS:
        candidati = [Path.home() / "Library" / "Application Support" / "Claude"]
    else:
        locale = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        candidati = [Path(os.environ.get("APPDATA", "")) / "Claude",
                     *sorted(locale.glob("Claude-Data/*")),
                     *sorted(locale.glob("Packages/Claude_*/LocalCache/Roaming/Claude"))]
    return [c for c in candidati if (c / "Claude Extensions").is_dir() or (c / "rpm").is_dir()]


def trova_comando(nome: str) -> str | None:
    """Un programma nel PATH, in ~/.local/bin o, per uv, quello che Claude Desktop si porta dietro."""
    trovato = shutil.which(nome) or shutil.which(nome, path=str(Path.home() / ".local" / "bin"))
    if trovato or nome != "uv":
        return trovato
    for base in cartelle_claude_desktop():
        for uv in base.glob("uv-runtime/**/uv.exe" if WINDOWS else "uv-runtime/**/uv"):
            return str(uv)
    return None


def _nome_estensione(manifest: dict, cartella: Path) -> str:
    nomi = f"{manifest.get('name', '')} {manifest.get('display_name', '')}".lower()
    if "davinci" in nomi or "resolve" in nomi:
        return "davinci"
    if "blender" in nomi:
        return "blender"
    return re.sub(r"[^a-z0-9]+", "-", (manifest.get("name") or cartella.name).lower()).strip("-")[:30]


def trova_estensioni() -> dict[str, dict]:
    """Le estensioni attive nel Claude Desktop di chi usa l'app (DaVinci, Blender…), come server MCP."""
    server = {}
    for base in cartelle_claude_desktop():
        for manifest_path in sorted((base / "Claude Extensions").glob("*/manifest.json")):
            trovata = _estensione(base, manifest_path)
            if trovata:
                server.setdefault(*trovata)
    return server


def _estensione(base: Path, manifest_path: Path) -> tuple[str, dict] | None:
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        cfg = dict(manifest["server"]["mcp_config"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    cartella_ext = manifest_path.parent
    cfg.update(cfg.pop("platform_overrides", {}).get(sys.platform, {}))

    valori = {k: v.get("default") for k, v in manifest.get("user_config", {}).items()}
    for impostazioni in (base / "Claude Extensions Settings").glob("*.json"):
        if cartella_ext.name in impostazioni.stem or impostazioni.stem in cartella_ext.name:
            try:
                dati = json.loads(impostazioni.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if dati.get("isEnabled") is False:  # spenta in Claude Desktop: spenta anche qui
                return None
            valori.update(dati.get("userConfig") or dati.get("user_config") or {})

    variabili = {
        "__dirname": str(cartella_ext),
        "HOME": str(Path.home()),
        "DESKTOP": str(Path.home() / "Desktop"),
        "DOCUMENTS": str(Path.home() / "Documents"),
        "DOWNLOADS": str(Path.home() / "Downloads"),
        "pathSeparator": os.sep,
        "/": os.sep,
    }

    def sostituisci(testo: str) -> str:
        def valore(m: re.Match) -> str:
            k = m.group(1)
            if k.startswith("user_config."):
                v = valori.get(k.split(".", 1)[1])
                return "" if v is None else (" ".join(map(str, v)) if isinstance(v, list) else str(v))
            return variabili.get(k, m.group(0))
        return re.sub(r"\$\{([^}]+)\}", valore, testo)

    comando = sostituisci(cfg["command"])
    argomenti = [sostituisci(a) for a in cfg.get("args", [])]
    if manifest["server"].get("type") == "uv" and comando == "uv" and argomenti[:1] == ["run"]:
        # Le estensioni «uv» (es. Blender) Desktop le avvia dentro la loro cartella.
        argomenti = ["run", "--directory", str(cartella_ext), *argomenti[1:]]
    trovato = trova_comando(comando) or (comando if Path(comando).exists() else None)
    if not trovato:
        return None
    return _nome_estensione(manifest, cartella_ext), {
        "type": "stdio",
        "command": trovato,
        "args": argomenti,
        "env": {k: sostituisci(str(v)) for k, v in cfg.get("env", {}).items()},
    }


def _piu_recente(file: list[Path]) -> Path | None:
    return max(file, key=lambda f: f.stat().st_mtime, default=None)


def plugin_desktop() -> list[dict]:
    """I plugin e le skill che il Claude Desktop di chi usa l'app scarica dal suo account
    (es. montaggio-davinci, meta-ads, pdf, docx): ognuno ha i suoi, sul suo computer."""
    plugin = []
    for base in cartelle_claude_desktop():
        elenco = _piu_recente(list(base.glob("rpm/*/*/manifest.json")))
        if elenco:
            try:
                voci = json.loads(elenco.read_text(encoding="utf-8")).get("plugins", [])
            except (OSError, ValueError):
                voci = []
            for voce in voci:
                cartella = elenco.parent / str(voce.get("id", ""))
                if voce.get("id") and (cartella / ".claude-plugin" / "plugin.json").exists():
                    plugin.append({"type": "local", "path": str(cartella)})
        skill = _piu_recente(list(base.glob("local-agent-mode-sessions/skills-plugin/*/*/manifest.json")))
        copia = _copia_skill_anthropic(skill.parent) if skill else None
        if copia:
            plugin.append({"type": "local", "path": str(copia)})
        if plugin:
            break  # un solo Claude Desktop per computer
    return plugin


def _copia_skill_anthropic(origine: Path) -> Path | None:
    """Le skill «anthropic-skills» (pdf, docx, xlsx…) senza quelle che usano strumenti solo di Desktop.
    Si copiano in una cartella dell'app perché un plugin si carica intero."""
    def lungo(p: Path) -> str:
        # Su Windows docx, pptx e xlsx superano i 260 caratteri di percorso: serve il prefisso \\?\
        return "\\\\?\\" + str(p.resolve()) if WINDOWS else str(p)

    destinazione = PLUGIN_DESKTOP / "anthropic-skills"
    firma = destinazione / "origine.txt"  # da dove e di quando è la copia: si rifà solo se Desktop le aggiorna
    try:
        attuale = f"{origine}\n{(origine / 'manifest.json').stat().st_mtime}"
        if firma.exists() and firma.read_text(encoding="utf-8") == attuale:
            return destinazione
        attive = {s["name"] for s in json.loads((origine / "manifest.json").read_text(encoding="utf-8"))["skills"]
                  if s.get("enabled", True)}
        shutil.rmtree(lungo(destinazione), ignore_errors=True)
        shutil.copytree(origine / ".claude-plugin", destinazione / ".claude-plugin")
    except (OSError, ValueError, KeyError, TypeError):
        return None
    for cartella in (origine / "skills").iterdir():
        if cartella.is_dir() and cartella.name in attive - SKILL_SOLO_DESKTOP:
            try:
                shutil.copytree(lungo(cartella), lungo(destinazione / "skills" / cartella.name))
            except OSError:
                continue  # una skill che non si copia non deve togliere le altre
    try:
        firma.write_text(attuale, encoding="utf-8")
    except OSError:
        pass
    return destinazione


def connettori_claude_code() -> list[str]:
    """I server MCP che il Claude Code di chi usa l'app ha registrato per l'utente (es. Roblox Studio):
    il motore li carica da solo, qui servono solo per mostrarli."""
    try:
        return sorted(json.loads((Path.home() / ".claude.json").read_text(encoding="utf-8")).get("mcpServers", {}))
    except (OSError, ValueError, AttributeError):
        return []


def server_browser() -> dict | None:
    npx = shutil.which("npx")
    if not npx:
        return None
    scaricati = BASE / "browser" / "scaricati"
    scaricati.mkdir(parents=True, exist_ok=True)
    if leggi_config().get("browser_modo") == "mio":
        # Il Chrome di tutti i giorni, con i login già fatti, tramite la Playwright Extension.
        server = {"type": "stdio", "command": npx,
                  "args": ["-y", PLAYWRIGHT_MCP, "--extension", "--output-dir", str(scaricati)]}
        token = leggi_segreto(KEYRING_ESTENSIONE)
        if token:
            server["env"] = {"PLAYWRIGHT_MCP_EXTENSION_TOKEN": token}
        return server
    profilo = BASE / "browser" / "profilo"
    profilo.mkdir(parents=True, exist_ok=True)
    return {
        "type": "stdio",
        "command": npx,
        "args": ["-y", PLAYWRIGHT_MCP, "--browser", "chrome",
                 "--user-data-dir", str(profilo), "--output-dir", str(scaricati)],
    }


@tool("avvisa_telefono", "Manda un avviso sul telefono di chi usa l'assistente (es. lavoro lungo finito, serve una decisione).",
      {"messaggio": str})
async def strumento_avviso(args):
    ok = await asyncio.to_thread(avvisa_telefono, args["messaggio"])
    return {"content": [{"type": "text", "text": "Avviso inviato." if ok else "Avviso non inviato (rete o avvisi non configurati)."}]}


NOMI_CONNETTORI = {"davinci": "DaVinci", "blender": "Blender", "browser": "Browser", "avvisi": "Avviso",
                   "Roblox_Studio": "Roblox Studio", "agent-desktop": "Desktop"}


def stato_strumenti() -> list[dict]:
    """Cosa trova l'app su questo computer: lo mostra in alto, uguale per chi la usa ma con i suoi strumenti."""
    estensioni = trova_estensioni()
    voci = [{"nome": "DaVinci", "ok": "davinci" in estensioni},
            {"nome": "Browser", "ok": shutil.which("npx") is not None},
            {"nome": "Skill", "ok": (Path.home() / ".claude" / "skills").is_dir()}]
    voci += [{"nome": NOMI_CONNETTORI.get(n, n), "ok": True} for n in estensioni if n != "davinci"]
    voci += [{"nome": NOMI_CONNETTORI.get(n, n), "ok": True} for n in connettori_claude_code()]
    return voci


# ---------- connettori con login (Notion, Figma, Canva… dai plugin di Claude Desktop) ----------

# Nomi scritti come li scrivono i servizi; gli altri si ricavano dal nome del server.
NOMI_SERVIZI = {"hubspot": "HubSpot", "amplitude-eu": "Amplitude EU", "similarweb": "Similarweb",
                "google calendar": "Google Calendar", "gmail": "Gmail"}
# Passano dal login di claude.ai: con una chiave API non si collegano.
SOLO_CLAUDE_AI = re.compile(r"gmail|google calendar", re.I)
ORDINE_STATI = {"ok": 0, "collego": 1, "login": 2, "attesa": 3, "no": 4, "chiave": 5}


def connettori_remoti(stato_mcp: dict) -> list[dict]:
    """I server MCP remoti (HTTP/SSE) caricati dal motore, uno per servizio, con il loro stato:
    ok = collegato, login = da collegare, attesa = si sta collegando, no = non disponibile,
    chiave = non disponibile con la chiave API."""
    voci: dict[str, dict] = {}
    for s in stato_mcp.get("mcpServers", []):
        cfg = s.get("config") or {}
        if cfg.get("type") not in ("http", "sse"):
            continue
        servizio = s["name"].rsplit(":", 1)[-1]
        if SOLO_CLAUDE_AI.search(servizio):
            stato = "chiave"
        else:
            stato = {"connected": "ok", "needs-auth": "login", "pending": "attesa"}.get(s.get("status"), "no")
        voce = {"nome": NOMI_SERVIZI.get(servizio, servizio.replace("-", " ").title()),
                "server": s["name"], "url": cfg.get("url") or "", "stato": stato, "motivo": s.get("error") or ""}
        # Lo stesso servizio può stare in più plugin: il login vale per indirizzo, si mostra una volta.
        chiave_voce = voce["url"] or voce["nome"]
        prima = voci.get(chiave_voce)
        if not prima or ORDINE_STATI[stato] < ORDINE_STATI[prima["stato"]]:
            voci[chiave_voce] = voce
    return sorted(voci.values(), key=lambda v: v["nome"].lower())


def cli_claude() -> str | None:
    """La CLI di Claude Code che l'Agent SDK porta con sé; se manca, quella installata."""
    import claude_agent_sdk
    inclusa = Path(claude_agent_sdk.__file__).parent / "_bundled" / ("claude.exe" if WINDOWS else "claude")
    return str(inclusa) if inclusa.exists() else trova_comando("claude")


def cartella_plugin(nome_plugin: str) -> str | None:
    for p in plugin_desktop():
        try:
            dati = json.loads((Path(p["path"]) / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if dati.get("name") == nome_plugin:
            return p["path"]
    return None


def login_connettore(server: str) -> bool:
    """Il login OAuth di un server MCP con `claude mcp login`, che apre il browser e salva i token
    sul computer di chi usa l'app. Vuole un terminale vero: su Windows una console nascosta, su Mac uno pty."""
    cli = cli_claude()
    if not cli:
        return False
    parti = server.split(":")
    cartella = cartella_plugin(parti[1]) if parti[0] == "plugin" and len(parti) == 3 else None
    comando = [cli, *(["--plugin-dir", cartella] if cartella else []), "mcp", "login", server]
    padre = None
    if WINDOWS:
        info = subprocess.STARTUPINFO()
        info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        info.wShowWindow = 0  # nascosta
        processo = subprocess.Popen(comando, creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=info)
    else:
        import pty
        padre, figlio = pty.openpty()
        processo = subprocess.Popen(comando, stdin=figlio, stdout=figlio, stderr=figlio, start_new_session=True)
        os.close(figlio)
    try:
        return processo.wait(timeout=300) == 0  # 5 minuti per fare il login nel browser
    except subprocess.TimeoutExpired:
        processo.kill()
        return False
    finally:
        if padre is not None:
            os.close(padre)


def istruzioni(progetto: Path, lavoro: Path) -> str:
    cfg = leggi_config()
    collegata = (
        f"\n- Lavori nella cartella collegata {lavoro}: valgono il suo CLAUDE.md, la sua memoria e le sue regole, "
        "come in Claude Code. Riassunti e allegati restano nella cartella del progetto qui sopra."
        if lavoro != progetto else ""
    )
    if cfg.get("browser_modo") == "mio":
        descrizione_browser = (
            "È il Chrome di tutti i giorni dell'utente, con i suoi login: lavori solo nelle schede del gruppo "
            "che l'estensione ti assegna e non chiudi le schede che non hai aperto tu. I file scaricati vanno "
            "nella cartella Download di Chrome: spostali tu dove servono. Se Chrome chiede dove salvare ogni "
            "file, chiedi all'utente di disattivare «Chiedi dove salvare ciascun file» nelle impostazioni di Chrome."
        )
    else:
        descrizione_browser = (
            f"È un Chrome separato con il suo profilo; i login fatti lì restano. I file scaricati finiscono in "
            f"{BASE / 'browser' / 'scaricati'}: spostali tu dove servono."
        )
    return f"""
Sei l'Assistente All2Points, basato su Claude, per lo studio All2Points (video, social, siti web).
Rispondi sempre in italiano, in modo chiaro e pratico. Chi ti scrive: {cfg.get('nome') or 'un membro del team'}.

Cartella del progetto «{progetto.name}»: {progetto}{collegata}
- Prima di lavorare leggi i file .md della cartella del progetto (riassunti, note) e, per i video, il file regole: {REGOLE}. Le correzioni di Gianco valgono più delle skill.
- Gli allegati dell'utente sono in {progetto / 'allegati'}: leggili con Read quando te li indico.
- A fine lavoro, o quando te lo chiedo, aggiorna «riassunto.md» nella cartella del progetto: cosa è fatto, cosa manca, dove siamo rimasti, percorsi utili.
- Quando una correzione di Gianco vale in generale, aggiungila al file regole nella sezione giusta (skill regole-da-correzioni).

Strumenti:
- DaVinci Resolve: server MCP «davinci» (se collegato).
- Altri connettori: quelli che chi ti usa ha messo in Claude Code e in Claude Desktop sul suo computer (es. Roblox Studio, Blender). Usali come in Claude Code. Per Roblox, prima di ogni lavoro chiama list_roblox_studios e list_roblox_skills e apri la skill Roblox che serve.
- Skill: hai le skill di chi ti usa (~/.claude/skills e i plugin del suo Claude Desktop). Apri quella giusta prima di lavorare, come in Claude Code.
- Browser: server MCP «browser». {descrizione_browser}
  Le password non le inserisci mai: se serve un login, chiedi all'utente di farlo nella finestra del browser.
- Avvisi: lo strumento avvisa_telefono manda una notifica sul telefono. Usalo quando finisci un lavoro lungo o ti serve una decisione mentre l'utente non è al computer.
- Comandi lunghi: render, esportazioni, download, installazioni e tutto ciò che può durare più di un minuto o due lancialo in background (run_in_background) e scrivi l'avanzamento in un file di log. Così resti libero di rispondere: i messaggi dell'utente li leggi solo tra un passo e l'altro, e un comando in primo piano ti blocca finché non finisce. Se l'utente chiede a che punto sei, guarda il log e rispondi; quando il comando finisce riprendi il lavoro.
{istruzioni_sviluppo() if lavoro == SVILUPPO else ""}
""".strip()


def istruzioni_sviluppo() -> str:
    """Come l'assistente migliora sé stesso: nella copia del repo, mai nell'app in uso."""
    return f"""
Questo è il progetto per migliorare l'app stessa. Stai lavorando in {SVILUPPO}, una copia del repo GitHub {REPO}.
L'app in uso sta in {CODICE}: non toccarla mai, la sostituisce l'aggiornamento automatico.
Regole, in quest'ordine:
1. Prima `git pull`, poi ripeti con parole tue cosa cambi e aspetta l'ok dell'utente.
2. Una modifica alla volta. L'app la usano più persone del team, ognuna sul suo computer (Windows o Mac): niente percorsi, nomi o chiavi di una persona nel codice. Tutto si cerca sul computer di chi la usa. Il repo è pubblico: mai segreti nei file.
3. Prova la versione nuova prima di proporla: avviala in background da {SVILUPPO} con le variabili A2P_PORTA=8790 e A2P_NO_BROWSER=1 (`uv run --script app.py`), controlla http://127.0.0.1:8790/api/stato e la funzione cambiata, poi spegnila con una POST a /api/spegni (header Origin: http://127.0.0.1:8790).
4. Mostra all'utente cosa cambia (`git diff --stat` e due righe per modifica) e chiedi l'ok per pubblicare.
5. Solo dopo l'ok: `git commit` con un messaggio in italiano che dice cosa cambia per chi usa l'app, poi `git push`. Di' all'utente di chiudere e riaprire l'app: si aggiorna da sola, anche sui computer degli altri.
6. Se una versione pubblicata si rompe: «torna alla versione prima» = `git revert` dell'ultimo commit, prova come al punto 3, push dopo l'ok.
7. Se il push fallisce per i permessi, chi usa l'app non ha accesso in scrittura al repo: dillo e lascia il commit in locale.
""".strip()


# ---------- app web ----------

@contextlib.asynccontextmanager
async def ciclo_vita(_app):
    compiti = [asyncio.create_task(chiudi_chat_inattive()), asyncio.create_task(pianificatore())]
    yield
    for compito in compiti:
        compito.cancel()


app = FastAPI(lifespan=ciclo_vita)
app.mount("/static", StaticFiles(directory=CODICE / "static"), name="static")


@app.middleware("http")
async def solo_locale(request: Request, call_next):
    # Blocca richieste da altri siti (DNS rebinding e richieste cross-origin).
    if request.headers.get("host") not in HOST_OK:
        return JSONResponse({"errore": "host non valido"}, status_code=403)
    origine = request.headers.get("origin")
    if origine and origine not in ORIGINI:
        return JSONResponse({"errore": "origine non valida"}, status_code=403)
    return await call_next(request)


@app.get("/")
async def pagina():
    # La versione negli indirizzi: dopo un aggiornamento il browser non usa il vecchio app.js dalla cache.
    v = versione()
    html = (CODICE / "static" / "index.html").read_text(encoding="utf-8")
    html = html.replace("/static/app.js", f"/static/app.js?v={v}").replace("/static/style.css", f"/static/style.css?v={v}")
    return HTMLResponse(html, headers={"Cache-Control": "no-cache"})


@app.get("/api/stato")
async def stato():
    cfg = leggi_config()
    return {
        "chiave": bool(chiave()),
        "chiave_fine": (chiave() or "")[-4:],  # solo le ultime 4 cifre, per capire quale chiave è collegata
        "nome": cfg.get("nome", ""),
        "modello": cfg.get("modello", "opus"),
        "permessi": cfg.get("permessi", "auto"),
        "avvisi_topic": cfg.get("avvisi_topic"),
        "cartelle_extra": cfg.get("cartelle_extra", []),
        "browser_modo": cfg.get("browser_modo", "separato"),
        "estensione_token": bool(leggi_segreto(KEYRING_ESTENSIONE)),
        "spesa_mese": cfg.get("spesa_mese", {}).get(time.strftime("%Y-%m"), 0),
        "versione": versione(),
        "strumenti": await asyncio.to_thread(stato_strumenti),
        "base": str(BASE),
    }


@app.post("/api/impostazioni")
async def impostazioni(request: Request):
    dati = await request.json()
    cfg = leggi_config()
    if dati.get("chiave"):
        k = dati["chiave"].strip().strip("\"'")
        if not k.startswith("sk-ant-") or not await asyncio.to_thread(chiave_valida, k):
            raise HTTPException(400, "Chiave non valida: copiala di nuovo dalla Console.")
        salva_segreto(KEYRING, k)
    if dati.get("estensione_token"):
        salva_segreto(KEYRING_ESTENSIONE, dati["estensione_token"].strip())
    if dati.get("permessi") in PERMESSI:
        cfg["permessi"] = dati["permessi"]
    if dati.get("browser_modo") in ("separato", "mio"):
        cfg["browser_modo"] = dati["browser_modo"]
    for campo in ("nome", "modello"):
        if campo in dati:
            cfg[campo] = dati[campo]
    if "cartelle_extra" in dati:
        cfg["cartelle_extra"] = [c.strip() for c in dati["cartelle_extra"] if c.strip()]
    salva_config(cfg)
    return {"ok": True}


@app.post("/api/spegni")
async def spegni():
    if ATTIVITA["lavori"]:
        raise HTTPException(409, "Claude sta lavorando")
    threading.Timer(0.3, os._exit, args=[0]).start()
    return {"ok": True}


@app.post("/api/avviso-prova")
async def avviso_prova():
    ok = await asyncio.to_thread(avvisa_telefono, "Gli avvisi dell'Assistente All2Points funzionano.")
    return {"ok": ok}


@app.get("/api/progetti")
async def progetti():
    elenco = []
    for cartella in PROGETTI.iterdir():
        # Le cartelle nascoste (es. .claude, creata dagli hook di Claude Code) non sono progetti.
        if cartella.is_dir() and nome_sicuro(cartella.name) == cartella.name:
            lavoro = cartella_lavoro(cartella.name)
            elenco.append({"nome": cartella.name, "modificato": cartella.stat().st_mtime,
                           "cartella": str(lavoro) if lavoro != cartella else None})
    elenco.sort(key=lambda p: -p["modificato"])
    return elenco


@app.post("/api/progetti")
async def nuovo_progetto(request: Request):
    dati = await request.json()
    nome = nome_sicuro(dati.get("nome", ""))
    if not nome:
        raise HTTPException(400, "Scrivi un nome per il progetto")
    collegata = str(dati.get("cartella") or "").strip().strip("\"'")
    if collegata and not Path(collegata).is_dir():
        raise HTTPException(400, "Questa cartella non esiste su questo computer")
    (PROGETTI / nome / "allegati").mkdir(parents=True, exist_ok=True)
    if collegata:
        (PROGETTI / nome / "cartella.txt").write_text(str(Path(collegata).resolve()), encoding="utf-8")
    return {"nome": nome}


def chat_dell_app(progetto: str) -> set[str] | None:
    """Per un progetto collegato a una cartella vera, le chat nate nell'app: le altre chat di Claude Code
    in quella cartella non si mostrano e non si possono eliminare da qui. None = progetto normale."""
    dati = cartella_progetto(progetto)
    if cartella_lavoro(progetto) == dati:
        return None
    try:
        return set((dati / "chat-app.txt").read_text(encoding="utf-8").split())
    except OSError:
        return set()


def ricorda_chat(progetto: Path, sid: str) -> None:
    file = progetto / "chat-app.txt"
    try:
        gia = set(file.read_text(encoding="utf-8").split())
    except OSError:
        gia = set()
    if sid and sid not in gia:
        with file.open("a", encoding="utf-8") as f:
            f.write(sid + "\n")


def costi_chat(progetto: Path) -> dict:
    """L'ultimo costo totale visto per ogni chat del progetto. Serve perché il motore, quando riprende
    una chat, riparte dal suo totale: senza, la spesa del mese conterebbe di nuovo i turni passati."""
    try:
        return json.loads((progetto / "costi-chat.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def ricorda_costo(progetto: Path, sid: str, totale: float) -> None:
    costi = costi_chat(progetto)
    costi[sid] = totale
    try:
        (progetto / "costi-chat.json").write_text(json.dumps(costi), encoding="utf-8")
    except OSError:
        pass


def chat_permessa(sid: str, progetto: str) -> None:
    ammesse = chat_dell_app(progetto)
    if ammesse is not None and sid not in ammesse:
        raise HTTPException(404, "Chat non trovata in questo progetto")


@app.get("/api/chat")
async def chat(progetto: str):
    ammesse = chat_dell_app(progetto)
    sessioni = await asyncio.to_thread(list_sessions, str(cartella_lavoro(progetto)), 100 if ammesse is None else 2000)
    if ammesse is not None:
        sessioni = [s for s in sessioni if s.session_id in ammesse]
    return [
        {
            "id": s.session_id,
            "titolo": (s.custom_title or s.first_prompt or s.summary or "Chat")[:70],
            "modificata": s.last_modified,
        }
        for s in sessioni[:100]
    ]


@app.get("/api/chat/{sid}")
async def messaggi(sid: str, progetto: str):
    chat_permessa(sid, progetto)
    cartella = cartella_lavoro(progetto)
    righe = []
    for m in await asyncio.to_thread(get_session_messages, sid, str(cartella)):
        if m.parent_tool_use_id:
            continue
        contenuto = (m.message or {}).get("content")
        if isinstance(contenuto, str):
            righe.append(riga_testo(m.type, contenuto))
            continue
        for blocco in contenuto or []:
            if blocco.get("type") == "text" and blocco.get("text", "").strip():
                righe.append(riga_testo(m.type, blocco["text"]))
            elif blocco.get("type") == "tool_use":
                nome, dati = blocco.get("name", ""), blocco.get("input") or {}
                if nome in STRUMENTI_TODO:
                    righe.append({"ruolo": "passi", "passi": passi_da_todo(dati)})
                    continue
                righe.append({"ruolo": "strumento", "testo": riassumi_strumento(nome, dati)})
                rel = percorso_anteprima(nome, dati, cartella)
                if rel:
                    righe.append({"ruolo": "file", "percorso": rel})
    return righe


@app.get("/anteprima/{progetto}/{percorso:path}")
async def anteprima(progetto: str, percorso: str):
    """Un file della cartella di lavoro per il riquadro «Anteprima». La pagina gira in un sandbox senza
    origine (niente allow-same-origin): non può chiamare le API dell'app né leggere altri file."""
    base = cartella_lavoro(progetto).resolve()
    if "\\" in percorso or "\x00" in percorso:
        raise HTTPException(404, "File non trovato")
    try:
        file = (base / percorso).resolve()
        dentro = file.is_relative_to(base) and file.is_file()
    except (OSError, ValueError):
        dentro = False
    if not dentro:
        raise HTTPException(404, "File non trovato")
    return FileResponse(file, headers={
        "Content-Security-Policy": "sandbox allow-scripts allow-forms allow-popups",
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "no-store",
    })


@app.post("/api/chat/{sid}/rinomina")
async def rinomina(sid: str, progetto: str, request: Request):
    titolo = (await request.json()).get("titolo", "").strip()[:100]
    chat_permessa(sid, progetto)
    await asyncio.to_thread(rename_session, sid, titolo, str(cartella_lavoro(progetto)))
    return {"ok": True}


@app.delete("/api/chat/{sid}")
async def elimina(sid: str, progetto: str):
    chat_permessa(sid, progetto)
    aperta = CHAT.get(sid)
    if aperta:
        await aperta.chiudi()
    await asyncio.to_thread(delete_session, sid, str(cartella_lavoro(progetto)))
    return {"ok": True}


@app.post("/api/allegati")
async def allegati(progetto: str, file: UploadFile = File(...)):
    cartella = cartella_progetto(progetto) / "allegati"
    cartella.mkdir(exist_ok=True)
    nome = nome_sicuro(file.filename or "allegato") or "allegato"
    destinazione = cartella / f"{time.strftime('%Y%m%d-%H%M%S')}-{nome}"
    with destinazione.open("wb") as uscita:
        shutil.copyfileobj(file.file, uscita)
    return {"percorso": str(destinazione), "nome": nome}


CHIAVE_NON_VALIDA = ("La chiave API non è valida o è stata revocata. Creane una nuova su platform.claude.com › "
                     "API Keys › Create Key e incollala in Impostazioni › Chiave API della Console.")


def spiega_errore(testo: str) -> str:
    basso = str(testo).lower()
    if "invalid api key" in basso or "authentication_error" in basso or "invalid x-api-key" in basso:
        return CHIAVE_NON_VALIDA
    if "credit balance" in basso:
        return "Crediti API finiti: ricaricali su platform.claude.com › Billing."
    return str(testo)


def riga_testo(ruolo: str, testo: str) -> dict:
    """Le notifiche degli agenti in background il motore le salva come messaggi dell'utente: si mostrano come riga di servizio."""
    if ruolo == "user" and testo.lstrip().startswith("<task-notification>"):
        riassunto = re.search(r"<summary>(.*?)</summary>", testo, re.S)
        return {"ruolo": "strumento", "testo": "Agente in background: " + (riassunto.group(1).strip() if riassunto else "aggiornamento")}
    return {"ruolo": ruolo, "testo": testo}


def testo_risultato(contenuto) -> str:
    """Il testo di un risultato di strumento (stringa o lista di blocchi)."""
    if isinstance(contenuto, str):
        return contenuto.strip()
    if isinstance(contenuto, list):
        return "\n".join(str(b.get("text", "")) for b in contenuto if isinstance(b, dict) and b.get("type") == "text").strip()
    return ""


def testo_agente(dati, contenuto) -> str:
    """Il riassunto di un agente: la sua relazione finale se il motore la dà, altrimenti il testo del risultato."""
    relazione = None
    if isinstance(dati, dict):
        grezza = dati.get("handbackReport") or dati.get("handback_report")
        relazione = grezza.get("text") if isinstance(grezza, dict) else None
        if not relazione and isinstance(dati.get("data"), dict):
            grezza = dati["data"].get("handback_report")
            relazione = grezza.get("text") if isinstance(grezza, dict) else None
    testo = relazione or (contenuto if isinstance(contenuto, str) else testo_risultato(contenuto))
    if not relazione:
        if "was delivered to you as a message" in testo or "has not reported yet" in testo:
            return ""
        testo = re.split(r"\n\s*agentId:|<usage>", testo)[0]
    return str(testo).strip()


def passi_da_todo(dati: dict) -> list[dict]:
    """La lista completa di TodoWrite come la mostra l'interfaccia: testo e stato (fatto, in_corso, da_fare)."""
    passi = []
    for voce in dati.get("todos") or []:
        if not isinstance(voce, dict):
            continue
        stato_passo = STATI_PASSI.get(voce.get("status"), "da_fare")
        testo = (voce.get("activeForm") if stato_passo == "in_corso" else None) or voce.get("content")
        if testo:
            passi.append({"testo": str(testo), "stato": stato_passo})
    return passi


def percorso_anteprima(nome: str, dati: dict, lavoro: Path) -> str | None:
    """Se lo strumento scrive una pagina o un'immagine dentro la cartella di lavoro, il suo percorso relativo."""
    grezzo = dati.get("file_path")
    if nome not in STRUMENTI_FILE or not isinstance(grezzo, str) or Path(grezzo).suffix.lower() not in ESTENSIONI_ANTEPRIMA:
        return None
    try:
        base = lavoro.resolve()
        return (base / grezzo).resolve().relative_to(base).as_posix()
    except (OSError, ValueError):
        return None


def riassumi_strumento(nome: str, dati: dict) -> str:
    etichette = {
        "Read": "Legge", "Write": "Scrive", "Edit": "Modifica", "Bash": "Comando",
        "Glob": "Cerca file", "Grep": "Cerca nel testo", "Skill": "Skill",
        "WebSearch": "Cerca sul web", "WebFetch": "Legge una pagina", "TodoWrite": "Aggiorna la lista",
        "Task": "Sotto-agente", "Agent": "Sotto-agente",
    }
    if nome.startswith("mcp__"):
        _, server, azione = (nome.split("__", 2) + ["", ""])[:3]
        etichetta = NOMI_CONNETTORI.get(server, server)
        dettaglio = dati.get("url") or dati.get("element") or ""
        return f"{etichetta}: {azione.replace('_', ' ')} {dettaglio}".strip()
    dettaglio = (dati.get("command") or dati.get("file_path") or dati.get("pattern")
                 or dati.get("skill") or dati.get("query") or dati.get("url") or dati.get("description") or "")
    return f"{etichette.get(nome, nome)}: {str(dettaglio)[:160]}".strip(": ")


# ---------- chat in background ----------

# Una chat = un client = un processo del motore. Vive anche quando nessuna finestra la guarda:
# così il lavoro continua cambiando chat o progetto. Le chat nuove stanno sotto la chiave temporanea
# data dal browser; appena hanno il session_id si registrano anche sotto quello.
CHAT: dict[str, "Chat"] = {}
FINESTRE: set["Finestra"] = set()
CHIUDI_CHAT_DOPO_MINUTI = 15
CHIUDI_LASCIATA_DOPO_SECONDI = 30  # una chat ferma che nessuno guarda si chiude presto: ogni chat è un processo
AVVISO_TELEFONO_DOPO_SECONDI = 120
ATTESA_STOP_SECONDI = 20
ATTESA_PERMESSO_PROGRAMMATA_SECONDI = 600  # un'attività non ha nessuno che risponda: dopo 10 minuti il permesso si nega


class Finestra:
    """Una websocket aperta. Guarda una chat alla volta."""

    def __init__(self, ws: WebSocket):
        self.ws = ws
        self.chat: "Chat | None" = None
        self.apertura: asyncio.Task | None = None  # l'«apri» in corso: non blocca il ciclo della websocket
        self._invio = asyncio.Lock()

    async def invia(self, **dati) -> None:
        async with self._invio:
            try:
                await self.ws.send_json(dati)
            except Exception:
                pass

    def stacca(self) -> None:
        if self.chat:
            self.chat.spettatori.discard(self)
            self.chat.ultima = time.monotonic()
            self.chat.forse_chiudi()
        self.chat = None


async def a_tutte(**dati) -> None:
    await asyncio.gather(*(f.invia(**dati) for f in list(FINESTRE)))


def ora_ms() -> int:
    return int(time.time() * 1000)


def chat_aperte() -> list["Chat"]:
    return list(dict.fromkeys(CHAT.values()))  # una chat può stare sotto due chiavi


def elenco_in_corso() -> list[dict]:
    return [{"progetto": c.nome_progetto, "sessione": c.sid, "chiavi": sorted(c.chiavi), "inizio": c.inizio_ms, "ora": ora_ms()}
            for c in chat_aperte() if c.lavora]


async def aggiorna_in_corso() -> None:
    # Anche gli agenti in background tengono acceso il motore.
    ATTIVITA["lavori"] = sum(1 for c in chat_aperte() if c.lavora or c.task_attivi)
    ATTIVITA["ultima"] = time.monotonic()
    await a_tutte(tipo="in_corso", chat=elenco_in_corso())


async def domanda(testo: str, uid: str):
    # Il uuid permette di sapere quando il motore ha letto il messaggio (user_message_uuids del risultato).
    yield {"type": "user", "message": {"role": "user", "content": testo}, "parent_tool_use_id": None, "uuid": uid}


class Chat:
    def __init__(self, progetto: str, sid: str | None, chiave_chat: str, modello: str, permessi: str):
        self.nome_progetto = progetto
        self.cartella = cartella_progetto(progetto)
        self.lavoro = cartella_lavoro(progetto)
        self.sid = sid
        self.chiavi = {sid or chiave_chat}
        self.modello, self.permessi = modello, permessi
        self.client: ClaudeSDKClient | None = None
        self.spettatori: set[Finestra] = set()
        self.pronta = asyncio.Event()
        self.errore_avvio: Exception | None = None
        self.chiusa = False
        self.ultima = time.monotonic()
        self.lavora = False
        self.inizio = 0.0
        self.inizio_ms = 0  # quando è iniziato il lavoro in corso (ora del server, ms): il conteggio lo fa l'interfaccia
        self.agenti: dict[str, dict] = {}  # gli agenti lanciati da Claude (tool_use_id -> riquadro); quelli finiti restano fino al lavoro dopo
        self.inviati: set[str] = set()  # uuid mandati al motore e non ancora letti
        self.coda: list[dict] = []  # messaggi scritti mentre Claude lavora: {id, testo, completo}
        self.dopo_stop: str | None = None  # "stop" o "riparti" (ferma e manda): cosa fare del risultato dell'interruzione
        self.fine_turno = asyncio.Event()
        self.costo: float | None = 0.0
        self.primo_testo = ""
        self.consentiti: set[str] = set()
        self.richieste: dict[str, dict] = {}  # id -> {"futuro", "evento"}
        self.anteprime: dict[str, str] = {}  # tool_use_id -> file da mostrare quando la scrittura riesce
        self.connettori: list[dict] = []
        self.mcp: dict = {}
        self.collego: set[str] = set()
        self.contesto: dict | None = None
        self.davinci = False
        self.browser = False
        self.compiti: set[asyncio.Task] = set()
        self.lettore: asyncio.Task | None = None
        self.avvio: asyncio.Task | None = None  # l'avvio del motore: vive anche se la finestra cambia idea a metà
        self.task_attivi: set[str] = set()  # agenti e comandi in background ancora al lavoro
        self.programmata = False  # chat di un'attività programmata: nessuno a rispondere
        self.esito: asyncio.Future | None = None  # chat programmata: il ResultMessage che chiude il lavoro (None = chat chiusa)

    # ----- avvio e chiusura -----

    def _compito(self, coro) -> asyncio.Task:
        compito = asyncio.create_task(coro)  # un compito senza riferimenti può sparire a metà
        self.compiti.add(compito)
        compito.add_done_callback(self.compiti.discard)
        return compito

    async def avvia(self) -> None:
        try:
            k = chiave()
            if not k:
                raise HTTPException(400, "Manca la chiave API: aprila nelle Impostazioni.")
            cfg = leggi_config()
            server = {"avvisi": create_sdk_mcp_server("avvisi", tools=[strumento_avviso])}
            estensioni = await asyncio.to_thread(trova_estensioni)
            server.update(estensioni)
            plugin = await asyncio.to_thread(plugin_desktop)
            browser = server_browser()
            if browser:
                server["browser"] = browser
            extra = [c for c in cfg.get("cartelle_extra", []) if Path(c).exists()]
            opzioni = ClaudeAgentOptions(
                model=MODELLI.get(self.modello, MODELLI["opus"]),
                cwd=str(self.lavoro),
                system_prompt={"type": "preset", "preset": "claude_code", "append": istruzioni(self.cartella, self.lavoro)},
                setting_sources=["user", "project"],
                skills="all",
                mcp_servers=server,
                plugins=plugin,
                can_use_tool=self._chiedi_permesso,
                permission_mode=PERMESSI.get(self.permessi, "auto"),
                include_partial_messages=True,
                # Il limite predefinito (1 MB) spezza la chat quando Claude legge un'immagine grande (screenshot, fotogrammi).
                max_buffer_size=64 * 1024 * 1024,
                resume=self.sid,
                add_dirs=[str(BASE), *([str(self.cartella)] if self.lavoro != self.cartella else []), *extra],
                # Il motore in modalità SDK non offre la lista dei passi se non glielo si chiede: TodoWrite, non Task*.
                env={"ANTHROPIC_API_KEY": k, "CLAUDE_CODE_ENABLE_TODO_TOOLS": "1", "CLAUDE_CODE_ENABLE_TASKS": "0"},
            )
            self.client = ClaudeSDKClient(options=opzioni)
            await self.client.connect()
            # Chat ripresa: si parte dal totale già visto. None = chat nata prima di questo conteggio,
            # il suo primo turno qui non si somma alla spesa del mese (conterebbe anche il passato).
            self.costo = costi_chat(self.cartella).get(self.sid) if self.sid else 0.0
            self.davinci, self.browser = bool(estensioni.get("davinci")), bool(browser)
            self.lettore = asyncio.create_task(self._leggi())
            self._compito(self._controlla_connettori())
        except Exception as errore:
            self.errore_avvio = errore
            await self.chiudi()
            raise
        finally:
            self.pronta.set()

    async def chiudi(self) -> None:
        self.chiusa = True
        for k in self.chiavi:
            if CHAT.get(k) is self:
                del CHAT[k]
        self._nega_permessi()
        if self.esito and not self.esito.done():
            self.esito.set_result(None)
        for compito in [self.lettore, *self.compiti]:
            if compito and not compito.done() and compito is not asyncio.current_task():
                compito.cancel()
        if self.client:
            try:
                await self.client.disconnect()
            except Exception:
                pass
            self.client = None
        for f in list(self.spettatori):
            f.chat = None
        self.spettatori.clear()
        if self.lavora:
            self.lavora = False
            await aggiorna_in_corso()

    def libera(self) -> bool:
        return not (self.lavora or self.task_attivi or self.coda or self.richieste or self.collego)

    def forse_chiudi(self) -> None:
        if not self.spettatori and not self.chiusa:
            self._compito(self._chiudi_se_lasciata())

    async def _chiudi_se_lasciata(self) -> None:
        await asyncio.sleep(CHIUDI_LASCIATA_DOPO_SECONDI)
        if not self.spettatori and self.libera() and not self.chiusa:
            await self.chiudi()

    def _registra_sid(self, sid: str | None) -> None:
        if sid and sid != self.sid:
            self.sid = sid
            self.chiavi.add(sid)
            CHAT[sid] = self
        if sid:
            ricorda_chat(self.cartella, sid)

    # ----- chi guarda -----

    async def invia(self, **dati) -> None:
        await asyncio.gather(*(f.invia(**dati) for f in list(self.spettatori)))

    async def aggancia(self, finestra: Finestra, modello: str, permessi: str, apertura=None) -> None:
        # La finestra risulta sulla chat prima di «pronto»: i messaggi che manda subito dopo trovano la chat.
        # «pronto» porta il numero dell'apertura, così la finestra scarta quello di un'apertura superata.
        finestra.chat = self
        await finestra.invia(tipo="pronto", davinci=self.davinci, browser=self.browser, apertura=apertura)
        self.spettatori.add(finestra)
        self.ultima = time.monotonic()
        if self.client and modello != self.modello:
            self.modello = modello
            await self.client.set_model(MODELLI.get(modello, MODELLI["opus"]))
        if self.client and permessi != self.permessi:
            self.permessi = permessi
            await self.client.set_permission_mode(PERMESSI.get(permessi, "auto"))
        if self.costo:
            await finestra.invia(tipo="costo", costo=self.costo)
        if self.contesto:
            await finestra.invia(**self.contesto)
        elif self.sid and not self.lavora:
            self._compito(self._invia_contesto())
        if self.connettori:
            await finestra.invia(tipo="connettori", voci=self.connettori)
        await finestra.invia(tipo="lavora", si=self.lavora, inizio=self.inizio_ms, ora=ora_ms())
        for a in self.agenti.values():
            if a["stato"] == "lavora":  # quelli finiti restano nello storico come riga «Sotto-agente»
                await finestra.invia(tipo="agente", **self._agente_pubblico(a))
        await finestra.invia(tipo="coda", coda=self._coda_visibile())
        for r in list(self.richieste.values()):
            await finestra.invia(**r["evento"])

    # ----- permessi -----

    async def _chiedi_permesso(self, nome, dati, _contesto):
        if nome.startswith(SENZA_CONFERMA) or nome in self.consentiti:
            return PermissionResultAllow()
        rid = uuid.uuid4().hex
        futuro = asyncio.get_running_loop().create_future()
        evento = {"tipo": "permesso", "id": rid, "strumento": nome, "dettaglio": riassumi_strumento(nome, dati),
                  "completo": json.dumps(dati, ensure_ascii=False, indent=2)[:4000]}
        self.richieste[rid] = {"futuro": futuro, "evento": evento}  # senza spettatori resta in attesa
        await self.invia(**evento)
        if self.programmata:
            try:
                risposta = await asyncio.wait_for(futuro, ATTESA_PERMESSO_PROGRAMMATA_SECONDI)
            except asyncio.TimeoutError:
                self.richieste.pop(rid, None)
                risposta = "no"
        else:
            risposta = await futuro
        if risposta == "sempre":
            self.consentiti.add(nome)
        if risposta in ("si", "sempre"):
            return PermissionResultAllow()
        return PermissionResultDeny(message="L'utente ha negato il permesso.")

    def rispondi_permesso(self, rid: str, risposta: str) -> None:
        richiesta = self.richieste.pop(rid, None)
        if richiesta and not richiesta["futuro"].done():
            richiesta["futuro"].set_result(risposta)

    def _nega_permessi(self) -> None:
        for r in self.richieste.values():
            if not r["futuro"].done():
                r["futuro"].set_result("no")
        self.richieste.clear()

    # ----- messaggi dell'utente e coda -----

    def _coda_visibile(self) -> list[dict]:
        return [{"id": v["id"], "testo": v["testo"]} for v in self.coda]

    async def _invia_coda(self) -> None:
        await self.invia(tipo="coda", coda=self._coda_visibile())

    async def messaggio(self, testo: str, allegati: list[str], locale: bool) -> None:
        """Con Claude al lavoro il messaggio va in coda; altrimenti parte subito."""
        mostrato = testo + (" 📎" if allegati else "")
        completo = testo + ("\n\nAllegati (leggili con Read):\n" + "\n".join(f"- {p}" for p in allegati) if allegati else "")
        self.primo_testo = self.primo_testo or testo[:60]
        if self.lavora:
            self.coda.append({"id": uuid.uuid4().hex[:8], "testo": mostrato, "completo": completo})
            await self._invia_coda()
            return
        if not locale:
            await self.invia(tipo="utente", testo=mostrato)
        await self._manda(completo)

    def _inizia_lavoro(self) -> None:
        self.lavora = True
        self.inizio = time.monotonic()
        self.inizio_ms = ora_ms()
        # I riquadri degli agenti del lavoro di prima spariscono; quelli ancora al lavoro restano.
        self.agenti = {k: a for k, a in self.agenti.items() if a["stato"] == "lavora"}

    # ----- agenti -----

    @staticmethod
    def _agente_pubblico(a: dict) -> dict:
        return {k: v for k, v in a.items() if k not in ("task_id", "progresso")}

    async def _agente_aggiorna(self, a: dict) -> None:
        await self.invia(tipo="agente", **self._agente_pubblico(a))

    def _trova_agente(self, tool_use_id: str | None = None, task_id: str | None = None) -> dict | None:
        if tool_use_id and tool_use_id in self.agenti:
            return self.agenti[tool_use_id]
        if task_id:
            return next((a for a in self.agenti.values() if a.get("task_id") == task_id), None)
        return None

    def _nuovo_agente(self, chiave: str, nome: str, sfondo: bool, task_id: str | None = None) -> dict:
        a = {"id": chiave, "nome": nome[:120] or "Agente", "sfondo": sfondo, "inizio": ora_ms(), "stato": "lavora",
             "azioni": 0, "fine": None, "riassunto": "", "task_id": task_id}
        self.agenti[chiave] = a
        return a

    async def _chiudi_agente(self, a: dict, stato_finale: str, riassunto: str | None = None) -> None:
        # Il testo può arrivare dopo la fine (la notifica segue l'aggiornamento di stato): si aggiunge senza cambiare l'esito.
        nuovo_testo = bool(riassunto) and riassunto[:6000] != a["riassunto"]
        if a["stato"] == "lavora":
            a["stato"], a["fine"] = stato_finale, ora_ms()
        elif not nuovo_testo:
            return
        if riassunto:
            a["riassunto"] = riassunto[:6000]
        await self._agente_aggiorna(a)

    async def _manda(self, completo: str) -> None:
        uid = uuid.uuid4().hex
        self.inviati.add(uid)
        if not self.lavora:
            self._inizia_lavoro()
            self.dopo_stop = None
            await aggiorna_in_corso()
            await self.invia(tipo="lavora", si=True, inizio=self.inizio_ms, ora=ora_ms())
        try:
            await self.client.query(domanda(completo, uid))
        except Exception:
            self.inviati.discard(uid)
            if not self.inviati and self.lavora:
                self.lavora = False
                await aggiorna_in_corso()
            raise

    def _prendi(self, vid: str) -> dict | None:
        voce = next((v for v in self.coda if v["id"] == vid), None)
        if voce:
            self.coda.remove(voce)
        return voce

    async def togli(self, vid: str) -> None:
        self._prendi(vid)
        await self._invia_coda()

    async def manda_ora(self, vid: str) -> None:
        """Lo manda subito: se Claude sta lavorando lo legge al passo successivo dello stesso lavoro."""
        voce = self._prendi(vid)
        await self._invia_coda()
        if voce:
            await self.invia(tipo="utente", testo=voce["testo"])
            await self._manda(voce["completo"])

    async def ferma(self) -> None:
        self._nega_permessi()
        if self.lavora and self.client:
            self.dopo_stop = "stop"
            await self.client.interrupt()

    async def ferma_e_manda(self, vid: str) -> None:
        voce = self._prendi(vid)
        await self._invia_coda()
        if not voce:
            return
        if self.lavora and self.client:
            self._nega_permessi()
            self.dopo_stop = "riparti"
            self.fine_turno.clear()
            await self.client.interrupt()
            try:
                await asyncio.wait_for(self.fine_turno.wait(), ATTESA_STOP_SECONDI)
            except asyncio.TimeoutError:
                pass
        await self.invia(tipo="utente", testo=voce["testo"])
        await self._manda(voce["completo"])

    # ----- lettura continua dal motore -----

    async def _leggi(self) -> None:
        try:
            async for m in self.client.receive_messages():
                self.ultima = time.monotonic()
                await self._gestisci(m)
        except asyncio.CancelledError:
            raise
        except Exception as errore:
            if not self.chiusa:
                await self.invia(tipo="errore", testo=f"{type(errore).__name__}: {errore}")
        if not self.chiusa:
            await self.invia(tipo="lavora", si=False)
            await self.invia(tipo="errore", testo="La chat si è interrotta: riaprila dall'elenco.")
            await self.chiudi()

    async def _gestisci(self, m) -> None:
        figlio = getattr(m, "parent_tool_use_id", None)
        if isinstance(m, TaskStartedMessage):
            self.task_attivi.add(m.task_id)
            a = self._trova_agente(getattr(m, "tool_use_id", None))
            if a is None and getattr(m, "task_type", None) in ("local_agent", "local_workflow"):
                a = self._nuovo_agente(m.task_id, m.description or "Agente", True)
            if a is not None:
                a["task_id"] = m.task_id
                if (getattr(m, "data", None) or {}).get("is_backgrounded"):
                    a["sfondo"] = True
                await self._agente_aggiorna(a)
            await aggiorna_in_corso()
        elif getattr(m, "subtype", None) == "task_progress":
            a = self._trova_agente(getattr(m, "tool_use_id", None), getattr(m, "task_id", None))
            usi = (getattr(m, "usage", None) or (getattr(m, "data", None) or {}).get("usage") or {}).get("tool_uses")
            if a is not None and isinstance(usi, int):
                a["progresso"] = True
                a["azioni"] = usi
                await self._agente_aggiorna(a)
        elif isinstance(m, (TaskNotificationMessage, TaskUpdatedMessage)):
            stato_task = m.status or (m.patch.get("status") if isinstance(m, TaskUpdatedMessage) else None)
            if stato_task in TERMINAL_TASK_STATUSES:
                a = self._trova_agente(getattr(m, "tool_use_id", None), m.task_id)
                if a is not None:
                    esito = {"completed": "fatto", "failed": "errore"}.get(stato_task, "fermato")
                    await self._chiudi_agente(a, esito, testo_agente(getattr(m, "data", None), getattr(m, "summary", None)))
                if m.task_id in self.task_attivi:
                    self.task_attivi.discard(m.task_id)
                    await aggiorna_in_corso()
                    self.forse_chiudi()
        if not self.lavora and not figlio and isinstance(m, (StreamEvent, AssistantMessage)):
            # Un turno partito da solo (es. un agente in background che ha finito).
            self._inizia_lavoro()
            await aggiorna_in_corso()
            await self.invia(tipo="lavora", si=True, inizio=self.inizio_ms, ora=ora_ms())
        if isinstance(m, StreamEvent):
            if figlio:
                return
            ev = m.event
            if ev.get("type") == "content_block_delta" and ev.get("delta", {}).get("type") == "text_delta":
                await self.invia(tipo="testo", testo=ev["delta"]["text"])
        elif isinstance(m, AssistantMessage):
            agente_padre = self._trova_agente(figlio) if figlio else None
            for b in m.content:
                if not isinstance(b, ToolUseBlock):
                    continue
                if agente_padre is not None:
                    if not agente_padre.get("progresso"):  # se il motore manda il conteggio, vale quello
                        agente_padre["azioni"] += 1
                        await self._agente_aggiorna(agente_padre)
                    continue
                if not figlio and b.name in STRUMENTI_AGENTE:
                    dati = b.input if isinstance(b.input, dict) else {}
                    nome = dati.get("description") or dati.get("subagent_type") or "Agente"
                    await self._agente_aggiorna(self._nuovo_agente(b.id, str(nome), bool(dati.get("run_in_background"))))
                    continue
                if not figlio and b.name in STRUMENTI_TODO:
                    await self.invia(tipo="passi", passi=passi_da_todo(b.input))
                    continue
                await self.invia(tipo="strumento", testo=riassumi_strumento(b.name, b.input), nome=b.name, sotto=bool(figlio))
                rel = None if figlio else percorso_anteprima(b.name, b.input, self.lavoro)
                if rel:
                    self.anteprime[b.id] = rel
        elif isinstance(m, UserMessage) and not figlio and isinstance(m.content, list):
            for b in m.content:
                if not isinstance(b, ToolResultBlock):
                    continue
                a = self._trova_agente(b.tool_use_id)
                if a is not None and (b.is_error or not a["sfondo"]):
                    await self._chiudi_agente(a, "errore" if b.is_error else "fatto", testo_agente(getattr(m, "tool_use_result", None), b.content))
                if not b.is_error and b.tool_use_id in self.anteprime:
                    await self.invia(tipo="file_anteprima", percorso=self.anteprime.pop(b.tool_use_id))
        elif isinstance(m, SystemMessage) and m.subtype == "init":
            self._registra_sid(m.data.get("session_id"))
            await self.invia(tipo="sessione", id=m.data.get("session_id"))
            if self.lavora:
                await aggiorna_in_corso()
        elif isinstance(m, ResultMessage):
            await self._risultato(m)

    async def _risultato(self, m: ResultMessage) -> None:
        # total_cost_usd è il totale della chat (anche dei turni di prima): si somma solo la differenza.
        if m.total_cost_usd is not None:
            if self.costo is not None:
                registra_spesa(m.total_cost_usd - self.costo)
            self.costo = m.total_cost_usd
            ricorda_costo(self.cartella, m.session_id, m.total_cost_usd)
        self._registra_sid(m.session_id)
        # Campi delle versioni recenti dell'SDK: se mancano, la chat non si deve interrompere.
        letti = getattr(m, "user_message_uuids", None)
        interrotto = m.is_error or (getattr(m, "terminal_reason", None) or "").startswith("aborted")
        if interrotto or letti is None:
            self.inviati.clear()
        else:
            self.inviati -= set(letti)
        dopo, self.dopo_stop = self.dopo_stop, None
        for a in list(self.agenti.values()):
            # Un agente che non ha più nessuno a cui rispondere (lavoro interrotto): non resta «al lavoro».
            if a["stato"] == "lavora" and a["task_id"] not in self.task_attivi and not (a["sfondo"] and a["task_id"] is None):
                await self._chiudi_agente(a, "fermato")
        prossimo = None
        if not self.inviati and dopo is None and not interrotto and self.coda:
            prossimo = self.coda.pop(0)
        resta = bool(self.inviati) or prossimo is not None or dopo == "riparti"
        await self.invia(tipo="fine", costo=self.costo or 0.0, sessione=m.session_id, lavora=resta,
                         durata=round(time.monotonic() - self.inizio),
                         errore=spiega_errore(m.result or m.subtype) if m.is_error and dopo is None else None,
                         spesa_mese=leggi_config().get("spesa_mese", {}).get(time.strftime("%Y-%m"), 0))
        self.fine_turno.set()
        self._compito(self._invia_contesto())
        if prossimo:
            await self._invia_coda()
            await self.invia(tipo="utente", testo=prossimo["testo"])
            await self._manda(prossimo["completo"])
        if resta:
            return
        durata = time.monotonic() - self.inizio
        self.lavora = False
        await aggiorna_in_corso()
        if self.esito and not self.esito.done():
            self.esito.set_result(m)
        if dopo is None:
            self._compito(self._finito(durata))
        self.forse_chiudi()

    async def _finito(self, durata: float) -> None:
        titolo = None
        try:
            info = await asyncio.to_thread(get_session_info, self.sid, str(self.lavoro))
            titolo = info and (info.custom_title or info.first_prompt or info.summary)
        except Exception:
            pass
        titolo = (titolo or self.primo_testo or "Chat")[:60]
        await a_tutte(tipo="chat_finita", progetto=self.nome_progetto, sessione=self.sid, titolo=titolo, chiavi=sorted(self.chiavi))
        if durata > AVVISO_TELEFONO_DOPO_SECONDI and not self.programmata:  # le attività avvisano da sole
            await asyncio.to_thread(avvisa_telefono, f"Ho finito il lavoro su «{self.nome_progetto}».")

    # ----- contesto e connettori -----

    async def _invia_contesto(self) -> None:
        """Quanto contesto usa la chat e a che punto si compatta da sola (come /context in Claude Code)."""
        try:
            uso = await self.client.get_context_usage()
        except Exception:
            return
        self.contesto = {"tipo": "contesto", "usati": uso.get("totalTokens", 0),
                         "massimo": uso.get("autoCompactThreshold") or uso.get("maxTokens", 0),
                         "auto": uso.get("isAutoCompactEnabled", True)}
        await self.invia(**self.contesto)

    async def _leggi_connettori(self) -> None:
        self.mcp = await self.client.get_mcp_status()
        voci = connettori_remoti(self.mcp)
        for v in voci:
            if v["server"] in self.collego and v["stato"] != "ok":
                v["stato"] = "collego"
        self.connettori = voci
        await self.invia(tipo="connettori", voci=voci)

    async def _controlla_connettori(self) -> None:
        """Appena aperta la chat i server remoti si stanno ancora collegando: si guarda per un po'."""
        for _ in range(8):
            try:
                await self._leggi_connettori()
            except Exception:
                return
            if not any(v["stato"] == "attesa" for v in self.connettori):
                return
            await asyncio.sleep(4)

    async def collega(self, server: str) -> None:
        voce = next((v for v in self.connettori if v["server"] == server and v["stato"] == "login"), None)
        client = self.client
        if not voce or not client:
            return
        self.collego.add(server)
        await self._leggi_connettori()
        try:
            ok = await asyncio.to_thread(login_connettore, server)
        finally:
            self.collego.discard(server)
        if ok and self.client is client:
            # Il login vale per indirizzo: si ricollegano tutti i server con lo stesso servizio.
            for s in self.mcp.get("mcpServers", []):
                if (s.get("config") or {}).get("url") == voce["url"] and s.get("status") != "connected":
                    try:
                        await client.reconnect_mcp_server(s["name"])
                    except Exception:
                        pass
        if self.client is client:
            await self._leggi_connettori()
            if not ok:
                await self.invia(tipo="errore", testo=f"Collegamento a {voce['nome']} non riuscito o annullato.")


def _avvio_finito(chat: "Chat", compito: asyncio.Task) -> None:
    if not compito.cancelled():
        compito.exception()  # l'errore lo racconta chi aspettava l'avvio; qui si evita solo l'avviso «mai letto»
    chat.forse_chiudi()  # se nel frattempo la finestra è andata altrove, la chat non resta aperta per sempre


async def apri_chat(finestra: Finestra, dati: dict) -> None:
    """La finestra guarda una chat: quella già aperta se c'è (mai due client per la stessa chat), altrimenti una nuova.
    La chat che guardava prima resta aperta e continua a lavorare."""
    progetto, sid = dati["progetto"], dati.get("sessione")
    cartella = cartella_progetto(progetto)
    if sid and cartella_lavoro(progetto) != cartella:
        chat_permessa(sid, progetto)
    (cartella / "allegati").mkdir(exist_ok=True)
    modello = dati.get("modello", "opus")
    permessi = dati.get("permessi", leggi_config().get("permessi", "auto"))
    k = sid or str(dati.get("chiave") or uuid.uuid4().hex)
    chat = CHAT.get(k)
    if chat is None:
        chat = CHAT[k] = Chat(progetto, sid, k, modello, permessi)
        chat.avvio = asyncio.create_task(chat.avvia())
        chat.avvio.add_done_callback(lambda t, c=chat: _avvio_finito(c, t))
    # shield: se questa apertura viene superata da un'altra, l'avvio del motore prosegue e la chat resta pronta per dopo.
    if chat.avvio and not chat.avvio.done():
        await asyncio.shield(chat.avvio)
    else:
        await chat.pronta.wait()
    if chat.errore_avvio:
        raise chat.errore_avvio
    await chat.aggancia(finestra, modello, permessi, dati.get("apertura"))


async def apri_in_compito(finestra: Finestra, dati: dict) -> None:
    try:
        await apri_chat(finestra, dati)
    except asyncio.CancelledError:
        raise
    except Exception as errore:
        testo = errore.detail if isinstance(errore, HTTPException) else f"{type(errore).__name__}: {errore}"
        await finestra.invia(tipo="errore", testo=testo)
        await finestra.invia(tipo="lavora", si=bool(finestra.chat and finestra.chat.lavora))


async def chiudi_chat_inattive() -> None:
    """Una chat che nessuno guarda e che non lavora si chiude dopo un po': ogni chat aperta è un processo."""
    while True:
        await asyncio.sleep(60)
        for chat in chat_aperte():
            if not chat.spettatori and chat.libera() and time.monotonic() - chat.ultima > CHIUDI_CHAT_DOPO_MINUTI * 60:
                await chat.chiudi()


# ---------- attività programmate ----------

# Ogni attività è una chat nuova che parte da sola all'ora giusta, con i permessi automatici e nessuno davanti.
# Gli orari sono ora locale del computer (datetime senza fuso). Partono solo a motore acceso: se il computer
# o il motore erano spenti all'ora giusta, partono una volta sola al primo avvio successivo.
GIORNI = ["lunedì", "martedì", "mercoledì", "giovedì", "venerdì", "sabato", "domenica"]
TIPI_RIPETI = ("giorno", "settimana", "mese", "una")
MODELLO_PROGRAMMATE = "sonnet"
CONTROLLO_PROGRAMMATE_SECONDI = 30
TOLLERANZA_RITARDO_SECONDI = 120  # oltre questo ritardo l'attività è «recuperata» e la chat lo dice
DURATA_MASSIMA_PROGRAMMATA_ORE = 3
ESITI_TENUTI = 5
BLOCCO_PROGRAMMATE = asyncio.Lock()
IN_ESECUZIONE: set[str] = set()
COMPITI_PROGRAMMATE: set[asyncio.Task] = set()


def prossima_esecuzione(ripeti: dict, dopo: datetime) -> datetime | None:
    """La prima occorrenza di «ripeti» strettamente dopo «dopo», in ora locale. None se non ce ne sono più."""
    try:
        ora = datetime.strptime(ripeti["ora"], "%H:%M").time()
        tipo = ripeti["tipo"]
        if tipo == "una":
            quando = datetime.combine(date.fromisoformat(ripeti["data"]), ora)
            return quando if quando > dopo else None
        if tipo == "mese":
            for scarto in range(14):
                indice = dopo.month - 1 + scarto
                anno, mese = dopo.year + indice // 12, indice % 12 + 1
                giorno = min(int(ripeti["giorno"]), calendar.monthrange(anno, mese)[1])  # mese corto: l'ultimo giorno
                quando = datetime.combine(date(anno, mese, giorno), ora)
                if quando > dopo:
                    return quando
            return None
        if tipo not in ("giorno", "settimana"):
            return None
        giorni = ripeti["giorni"] if tipo == "settimana" else range(7)
        for scarto in range(8):
            giorno = dopo.date() + timedelta(days=scarto)
            quando = datetime.combine(giorno, ora)
            if giorno.weekday() in giorni and quando > dopo:
                return quando
    except (KeyError, TypeError, ValueError):
        pass
    return None


def pulisci_ripeti(ripeti) -> dict:
    """Controlla e normalizza «ripeti» come arriva dal browser; ValueError con il motivo in italiano."""
    if not isinstance(ripeti, dict) or ripeti.get("tipo") not in TIPI_RIPETI:
        raise ValueError("Scegli ogni quanto ripetere l'attività")
    try:
        ora = datetime.strptime(str(ripeti.get("ora", "")).strip(), "%H:%M")
    except ValueError:
        raise ValueError("L'ora va scritta come HH:MM, per esempio 09:30") from None
    pulito = {"tipo": ripeti["tipo"], "ora": f"{ora:%H:%M}"}
    if pulito["tipo"] == "settimana":
        giorni = ripeti.get("giorni")
        if not isinstance(giorni, list) or not giorni or not all(isinstance(g, int) and 0 <= g <= 6 for g in giorni):
            raise ValueError("Scegli almeno un giorno della settimana")
        pulito["giorni"] = sorted(set(giorni))
    elif pulito["tipo"] == "mese":
        giorno = ripeti.get("giorno")
        if not isinstance(giorno, int) or isinstance(giorno, bool) or not 1 <= giorno <= 31:
            raise ValueError("Il giorno del mese va da 1 a 31")
        pulito["giorno"] = giorno
    elif pulito["tipo"] == "una":
        try:
            pulito["data"] = date.fromisoformat(str(ripeti.get("data", ""))).isoformat()
        except ValueError:
            raise ValueError("Scegli la data") from None
    return pulito


def iso(quando: datetime | None) -> str | None:
    return quando.isoformat(timespec="seconds") if quando else None


def giorno_in_parole(quando: datetime) -> str:
    return f"{GIORNI[quando.weekday()]} {quando:%d/%m/%Y} {quando:%H:%M}"


def leggi_programmate() -> list[dict]:
    try:
        dati = json.loads(FILE_PROGRAMMATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [a for a in dati if isinstance(a, dict) and a.get("id")] if isinstance(dati, list) else []


def scrivi_programmate(elenco: list[dict]) -> None:
    """Scrittura atomica: un file temporaneo e poi replace, così un arresto a metà non lascia un file rotto."""
    BASE.mkdir(parents=True, exist_ok=True)
    temporaneo = FILE_PROGRAMMATE.with_suffix(".json.tmp")
    temporaneo.write_text(json.dumps(elenco, indent=2, ensure_ascii=False), encoding="utf-8")
    os.replace(temporaneo, FILE_PROGRAMMATE)


def trova_programmata(elenco: list[dict], pid: str) -> dict:
    voce = next((a for a in elenco if a["id"] == pid), None)
    if not voce:
        raise HTTPException(404, "Attività non trovata")
    return voce


def vista_programmata(a: dict) -> dict:
    return {**a, "in_esecuzione": a["id"] in IN_ESECUZIONE}


@app.get("/api/attivita")
async def elenco_attivita():
    return [vista_programmata(a) for a in await asyncio.to_thread(leggi_programmate)]


@app.post("/api/attivita")
async def salva_attivita(request: Request):
    dati = await request.json()
    nome, testo = str(dati.get("nome") or "").strip()[:80], str(dati.get("testo") or "").strip()
    if not nome:
        raise HTTPException(400, "Scrivi un nome per l'attività")
    if not testo:
        raise HTTPException(400, "Scrivi cosa deve fare Claude")
    progetto = cartella_progetto(str(dati.get("progetto") or "")).name
    modello = dati.get("modello") or MODELLO_PROGRAMMATE
    if modello not in MODELLI:
        raise HTTPException(400, "Modello non valido")
    try:
        ripeti = pulisci_ripeti(dati.get("ripeti"))
    except ValueError as errore:
        raise HTTPException(400, str(errore)) from None
    prossima = prossima_esecuzione(ripeti, datetime.now())
    if prossima is None:
        raise HTTPException(400, "Questa data e quest'ora sono già passate")
    async with BLOCCO_PROGRAMMATE:
        elenco = leggi_programmate()
        if dati.get("id"):
            voce = trova_programmata(elenco, str(dati["id"]))
        else:
            voce = {"id": uuid.uuid4().hex[:8], "attiva": True, "ultima": None, "esiti": []}
            elenco.append(voce)
        voce.update(nome=nome, progetto=progetto, testo=testo, modello=modello, ripeti=ripeti)
        if ripeti["tipo"] == "una" and voce.get("ultima") and not voce["attiva"]:
            voce["attiva"] = True  # una volta sola già fatta: con una nuova data si può riprogrammare
        voce["prossima"] = iso(prossima) if voce["attiva"] else None
        scrivi_programmate(elenco)
    return vista_programmata(voce)


@app.post("/api/attivita/{pid}/pausa")
async def pausa_attivita(pid: str):
    async with BLOCCO_PROGRAMMATE:
        elenco = leggi_programmate()
        voce = trova_programmata(elenco, pid)
        voce.update(attiva=False, prossima=None)
        scrivi_programmate(elenco)
    return vista_programmata(voce)


@app.post("/api/attivita/{pid}/riprendi")
async def riprendi_attivita(pid: str):
    async with BLOCCO_PROGRAMMATE:
        elenco = leggi_programmate()
        voce = trova_programmata(elenco, pid)
        prossima = prossima_esecuzione(voce["ripeti"], datetime.now())
        if prossima is None:
            raise HTTPException(400, "La data è già passata: modifica l'attività")
        voce.update(attiva=True, prossima=iso(prossima))
        scrivi_programmate(elenco)
    return vista_programmata(voce)


@app.post("/api/attivita/{pid}/esegui")
async def esegui_attivita(pid: str):
    trova_programmata(await asyncio.to_thread(leggi_programmate), pid)
    if not avvia_programmata(pid):
        raise HTTPException(409, "L'attività è già in esecuzione")
    return {"ok": True}


@app.delete("/api/attivita/{pid}")
async def elimina_attivita(pid: str):
    async with BLOCCO_PROGRAMMATE:
        elenco = leggi_programmate()
        trova_programmata(elenco, pid)
        scrivi_programmate([a for a in elenco if a["id"] != pid])
    return {"ok": True}


def avvia_programmata(pid: str, nota: str = "") -> bool:
    """Fa partire l'attività in background. False se sta già lavorando: la stessa non parte due volte insieme."""
    if pid in IN_ESECUZIONE:
        return False
    IN_ESECUZIONE.add(pid)
    compito = asyncio.create_task(esegui_programmata(pid, nota))
    COMPITI_PROGRAMMATE.add(compito)
    compito.add_done_callback(COMPITI_PROGRAMMATE.discard)
    return True


async def rinomina_programmata(chat: Chat, titolo: str, tentativi: int) -> bool:
    """Il session_id arriva dopo l'avvio e il file della chat poco più tardi: si riprova per un po'."""
    for _ in range(tentativi):
        if chat.sid:
            try:
                await asyncio.to_thread(rename_session, chat.sid, titolo, str(chat.lavoro))
                return True
            except Exception:
                pass
        await asyncio.sleep(2)
    return False


async def lavora_programmata(a: dict, quando: datetime, nota: str) -> tuple[str | None, bool, float, str]:
    """Una chat nuova nel progetto, senza spettatori. Ritorna (sessione, ok, costo, nota)."""
    intestazione = f"Attività programmata «{a['nome']}» ({giorno_in_parole(quando)})" + (f". {nota}" if nota else "") + "."
    messaggio = (f"{intestazione}\n\n{a['testo']}\n\nLavori senza nessuno al computer: non fare domande, "
                 "decidi in modo prudente e alla fine scrivi un riassunto breve di cosa hai fatto.")
    titolo = f"⏰ {a['nome']} – {quando:%d/%m %H:%M}"
    chiave_chat = uuid.uuid4().hex
    chat = rinomina = None
    try:
        chat = Chat(a["progetto"], None, chiave_chat, a.get("modello") or MODELLO_PROGRAMMATE, "auto")
        chat.programmata = True
        chat.esito = asyncio.get_running_loop().create_future()
        CHAT[chiave_chat] = chat
        await chat.avvia()
        await chat.messaggio(messaggio, [], True)
        rinomina = asyncio.create_task(rinomina_programmata(chat, titolo, 60))
        try:
            risultato = await asyncio.wait_for(chat.esito, DURATA_MASSIMA_PROGRAMMATA_ORE * 3600)
        except asyncio.TimeoutError:
            await chat.chiudi()
            return chat.sid, False, chat.costo or 0.0, "Ci ha messo troppo: l'ho fermata"
        rinomina.cancel()
        await rinomina_programmata(chat, titolo, 1)
        if risultato is None:
            return chat.sid, False, chat.costo or 0.0, "La chat si è interrotta"
        if risultato.is_error:
            return chat.sid, False, chat.costo or 0.0, spiega_errore(risultato.result or risultato.subtype)
        return chat.sid, True, chat.costo or 0.0, nota
    except Exception as errore:
        if chat and not chat.chiusa:
            await chat.chiudi()
        motivo = errore.detail if isinstance(errore, HTTPException) else f"{type(errore).__name__}: {errore}"
        return (chat.sid if chat else None), False, (chat.costo or 0.0) if chat else 0.0, motivo
    finally:
        if rinomina:
            rinomina.cancel()


async def esegui_programmata(pid: str, nota: str = "") -> None:
    try:
        a = next((x for x in await asyncio.to_thread(leggi_programmate) if x["id"] == pid), None)
        if not a:
            return
        ATTIVITA["ultima"] = time.monotonic()
        quando = datetime.now()
        sessione, ok, costo, nota_esito = await lavora_programmata(a, quando, nota)
        esito = {"quando": iso(quando), "sessione": sessione, "ok": ok, "costo": round(costo, 4), "nota": nota_esito}
        async with BLOCCO_PROGRAMMATE:
            elenco = leggi_programmate()
            voce = next((x for x in elenco if x["id"] == pid), None)
            if voce:
                voce["ultima"] = iso(quando)
                voce["esiti"] = [*(voce.get("esiti") or []), esito][-ESITI_TENUTI:]
                scrivi_programmate(elenco)
        if ok:
            avviso = f"⏰ {a['nome']}: fatto"
        else:
            avviso = f"⏰ {a['nome']}: errore — {' '.join((nota_esito or 'motivo sconosciuto').split()[:12])}"
        await asyncio.to_thread(avvisa_telefono, avviso)
    finally:
        IN_ESECUZIONE.discard(pid)
        ATTIVITA["ultima"] = time.monotonic()


async def avvia_scadute() -> None:
    """Le attività attive con la prossima esecuzione passata partono: una volta sola, anche se ne hanno
    saltate più d'una. La prossima si ricalcola da adesso."""
    adesso = datetime.now()
    da_avviare = []
    async with BLOCCO_PROGRAMMATE:
        elenco = leggi_programmate()
        for a in elenco:
            if not a.get("attiva") or not a.get("prossima") or a["id"] in IN_ESECUZIONE:
                continue
            try:
                prevista = datetime.fromisoformat(a["prossima"])
            except ValueError:
                continue
            if prevista > adesso:
                continue
            nota = ""
            if (adesso - prevista).total_seconds() > TOLLERANZA_RITARDO_SECONDI:
                nota = f"Era prevista per {giorno_in_parole(prevista)}, eseguita adesso"
            prossima = prossima_esecuzione(a["ripeti"], adesso)
            a["prossima"] = iso(prossima)
            if prossima is None:  # una volta sola: fatta
                a["attiva"] = False
            da_avviare.append((a["id"], nota))
        if da_avviare:
            scrivi_programmate(elenco)
    for pid, nota in da_avviare:
        avvia_programmata(pid, nota)


async def pianificatore() -> None:
    while True:
        try:
            await avvia_scadute()
        except Exception:
            pass  # un file illeggibile non deve fermare il controllo successivo
        await asyncio.sleep(CONTROLLO_PROGRAMMATE_SECONDI)


@app.websocket("/ws")
async def sessione(ws: WebSocket):
    if ws.headers.get("origin") not in ORIGINI or ws.headers.get("host") not in HOST_OK:
        await ws.close(code=1008)
        return
    await ws.accept()
    finestra = Finestra(ws)
    FINESTRE.add(finestra)
    ATTIVITA["finestre"] = len(FINESTRE)
    await finestra.invia(tipo="in_corso", chat=elenco_in_corso())
    try:
        while True:
            dati = await ws.receive_json()
            tipo = dati.get("tipo")
            chat = finestra.chat
            try:
                if tipo == "apri":
                    # Non si aspetta l'avvio del motore (10-25 s): un secondo «apri» o un messaggio non restano in coda.
                    # La finestra si aggancia solo all'ultima chat richiesta: quella precedente viene lasciata.
                    if finestra.apertura and not finestra.apertura.done():
                        finestra.apertura.cancel()
                        await asyncio.gather(finestra.apertura, return_exceptions=True)
                    finestra.stacca()
                    finestra.apertura = asyncio.create_task(apri_in_compito(finestra, dati))
                elif tipo == "permesso" and chat:
                    chat.rispondi_permesso(dati.get("id"), dati.get("risposta", "no"))
                elif tipo == "messaggio":
                    if not chat or chat.chiusa:
                        await finestra.invia(tipo="errore", testo="La chat non è aperta: riaprila dall'elenco.")
                        continue
                    await chat.messaggio(dati.get("testo", "").strip(), dati.get("allegati") or [], bool(dati.get("locale")))
                elif tipo == "stop" and chat:
                    await chat.ferma()
                elif tipo == "togli" and chat:
                    await chat.togli(str(dati.get("id")))
                elif tipo == "manda_ora" and chat:
                    await chat.manda_ora(str(dati.get("id")))
                elif tipo == "ferma_e_manda" and chat:
                    chat._compito(chat.ferma_e_manda(str(dati.get("id"))))  # aspetta la fine dell'interruzione: non blocca la finestra
                elif tipo == "permessi" and chat and chat.client:
                    chat.permessi = dati.get("modo", "auto")
                    await chat.client.set_permission_mode(PERMESSI.get(chat.permessi, "auto"))
                elif tipo == "modello" and chat and chat.client:
                    chat.modello = dati.get("modello", "opus")
                    await chat.client.set_model(MODELLI.get(chat.modello, MODELLI["opus"]))
                elif tipo == "collega" and chat and chat.client:
                    chat._compito(chat.collega(str(dati.get("server", ""))))
            except Exception as errore:
                testo = errore.detail if isinstance(errore, HTTPException) else f"{type(errore).__name__}: {errore}"
                await finestra.invia(tipo="errore", testo=testo)
                if tipo in ("apri", "messaggio"):  # la finestra non deve restare ferma su «sta lavorando»
                    await finestra.invia(tipo="lavora", si=bool(finestra.chat and finestra.chat.lavora))
    except WebSocketDisconnect:
        pass
    finally:
        if finestra.apertura and not finestra.apertura.done():
            finestra.apertura.cancel()
        finestra.stacca()
        FINESTRE.discard(finestra)
        ATTIVITA["finestre"] = len(FINESTRE)
        ATTIVITA["ultima"] = time.monotonic()


def spegni_se_inattivo() -> None:
    """Con nessuna finestra aperta e nessun lavoro per 20 minuti, il motore si spegne da solo."""
    while True:
        time.sleep(60)
        fermo = time.monotonic() - ATTIVITA["ultima"] > SPEGNI_DOPO_MINUTI * 60
        if not ATTIVITA["finestre"] and not ATTIVITA["lavori"] and fermo:
            os._exit(0)


def avvia(apri_finestra=None) -> None:
    if sys.stdout is None or sys.stderr is None:
        # Avviato dall'icona, senza finestra del terminale: i messaggi vanno in un file.
        BASE.mkdir(parents=True, exist_ok=True)
        sys.stdout = sys.stderr = open(BASE / "motore.log", "a", encoding="utf-8", buffering=1)
    elif hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    # Se l'app viene avviata da dentro Claude Code, non deve ereditarne sessione e impostazioni.
    for variabile in [v for v in os.environ if v.startswith(("CLAUDE_CODE_", "CLAUDECODE", "CLAUDE_SESSION"))]:
        del os.environ[variabile]
    # Gli hook di avvio di Claude Code (es. graphify su una cartella grande) possono metterci minuti.
    os.environ.setdefault("CLAUDE_CODE_STREAM_CLOSE_TIMEOUT", "600000")
    prepara_cartelle()
    threading.Thread(target=prepara_sviluppo, daemon=True).start()
    print(f"Assistente All2Points {versione()}: http://127.0.0.1:{PORTA}")
    if not os.environ.get("A2P_NO_BROWSER"):
        threading.Timer(1.5, apri_finestra or (lambda: webbrowser.open(f"http://127.0.0.1:{PORTA}"))).start()
    threading.Thread(target=spegni_se_inattivo, daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=PORTA, log_level="warning")


if __name__ == "__main__":
    avvia()
