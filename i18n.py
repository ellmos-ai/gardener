import json
import os
from pathlib import Path
from typing import Dict, List

SUPPORTED_LANGUAGES = ['de', 'en', 'es', 'zh', 'ja', 'ru']
DEFAULT_LANGUAGE = 'de'
FALLBACK_CHAIN = ['en', 'de']

_current_lang: str = os.environ.get("GARDENER_LANG", DEFAULT_LANGUAGE).lower()
if _current_lang not in SUPPORTED_LANGUAGES:
    _current_lang = DEFAULT_LANGUAGE
_translations: Dict[str, Dict[str, str]] = {}
# A wheel installs the catalog in a Gardener-specific data package.
_translations_file = Path(__file__).with_name("gardener_locales") / "translations.json"
if not _translations_file.is_file():
    _translations_file = Path(__file__).with_name("locales") / "translations.json"
_BUILTIN_TRANSLATIONS: Dict[str, Dict[str, str]] = {
    "help.title": {
        "de": "Gardener -- LLM-natives Betriebssystem",
        "en": "Gardener -- LLM-native operating system",
    },
    "help.commands": {"de": "Befehle:", "en": "Commands:"},
    "help.home": {"de": "Home", "en": "Home"},
    "help.data": {"de": "Daten", "en": "Data"},
    "help.system_db": {"de": "System-DB", "en": "System DB"},
    "help.user_db": {"de": "User-DB", "en": "User DB"},
    "help.entries": {"de": "Einträge", "en": "entries"},
    "help.heap": {"de": "Halde", "en": "Heap"},
    "help.files": {"de": "Dateien", "en": "files"},
    "cmd.find": {"de": "Suche", "en": "Search"},
    "help.find_filters": {
        "de": "find-Filter (wirken VOR dem Ranking):",
        "en": "find filters (applied before ranking):",
    },
    "help.find_pinned": {
        "de": "nur gepinnte Einträge durchsuchen",
        "en": "restrict search to pinned entries only",
    },
    "help.find_source": {
        "de": "nur diese observe-Quelle(n), Namensraum observed/<id>/...",
        "en": "restrict to these observe-source(s), namespace observed/<id>/...",
    },
    "help.find_refresh_source": {
        "de": "diese Quelle(n) vor der Suche inkrementell aktualisieren",
        "en": "incrementally refresh these source(s) before searching",
    },
    "help.find_type": {
        "de": "nur diesen Typ (observed, knowledge, memory, ...)",
        "en": "restrict to this type (observed, knowledge, memory, ...)",
    },
    "help.find_limit": {
        "de": "max. Treffer (Standard 20)",
        "en": "max. results (default 20)",
    },
    "help.find_listing": {
        "de": "Ohne Suchbegriff listet --source die Quelle auf (neueste zuerst).",
        "en": "Without a query, --source lists the source (newest first).",
    },
    "help.find_legacy": {
        "de": ("Ältere Versionen ohne --source: Quell-ID als Suchwort mitgeben "
               "('gardener find usmc-working store') -- der Name steht im "
               "Volltextindex, rankt aber schwächer als der echte Filter."),
        "en": ("Older versions without --source: pass the source id as a search "
               "word ('gardener find usmc-working store') -- entry names are in "
               "the full-text index, but this ranks weaker than a real filter."),
    },
    "cmd.gui": {
        "de": "Such-GUI im Browser (lokal, read-only)",
        "en": "Search GUI in the browser (local, read-only)",
    },
    "cmd.get": {"de": "Eintrag lesen", "en": "Read entry"},
    "cmd.put": {"de": "Eintrag schreiben", "en": "Write entry"},
    "cmd.run": {"de": "Tool ausführen", "en": "Run tool"},
    "cmd.absorb": {
        "de": "Datei absorbieren (Transporter IN)",
        "en": "Absorb file (transporter in)",
    },
    "cmd.materialize": {
        "de": "Eintrag als Datei (Transporter OUT)",
        "en": "Materialize entry as file (transporter out)",
    },
    "cmd.sync": {
        "de": "Absorber leeren + Ordner beobachten",
        "en": "Empty absorber + observe folders",
    },
    "cmd.observe": {
        "de": "Ordner scannen (nur beobachten)",
        "en": "Scan folders (observe only)",
    },
    "cmd.observe_source_add": {
        "de": "Cross-Source-Quelle registrieren",
        "en": "Register a cross-source knowledge source",
    },
    "cmd.observe_source_list": {
        "de": "Cross-Source-Quellen auflisten",
        "en": "List cross-source knowledge sources",
    },
    "cmd.observe_source_remove": {
        "de": "Cross-Source-Quelle entfernen",
        "en": "Remove a cross-source knowledge source",
    },
    "cmd.observe_source_refresh": {
        "de": "Cross-Source-Quellen neu indexieren",
        "en": "Re-index cross-source knowledge sources",
    },
    "cmd.memo": {
        "de": "Notiz ins Arbeitsgedächtnis",
        "en": "Store note in working memory",
    },
    "cmd.lesson": {
        "de": "Lektion speichern (Best Practice)",
        "en": "Store lesson (best practice)",
    },
    "cmd.recall": {
        "de": "Erinnern (sucht in Memory/Lessons/Sessions)",
        "en": "Recall (searches memory, lessons, sessions)",
    },
    "cmd.consolidate": {
        "de": "Gedächtnis konsolidieren (Decay/Forget)",
        "en": "Consolidate memory (decay/forget)",
    },
    "cmd.sleep": {"de": "Union-Gedächtnis sanft schlafen legen", "en": "Soft sleep for Union memory"},
    "sleep.db": {"de": "Pfad zur Union-Datenbank", "en": "Path to Union database"},
    "sleep.agent": {"de": "Nur diesen Agenten bearbeiten", "en": "Process only this agent"},
    "sleep.if_due": {"de": "Nur bei Fälligkeit ausführen", "en": "Run only when due"},
    "sleep.dry_run": {"de": "Nur Änderungen berechnen", "en": "Preview changes only"},
    "sleep.no_decay": {"de": "Konfidenz-Decay auslassen", "en": "Skip confidence decay"},
    "sleep.report": {"de": "JSONL-Bericht anhängen", "en": "Append JSONL report"},
    "sleep.error": {"de": "Schlaf-Fehler", "en": "Sleep error"},
    "sleep.skipped": {"de": "übersprungen", "en": "skipped"},
    "sleep.deactivated": {"de": "deaktiviert", "en": "deactivated"},
    "sleep.decayed": {"de": "Decay Fakten/Lektionen", "en": "decayed facts/lessons"},
    "cmd.session_end": {
        "de": "Session-Bericht speichern",
        "en": "Store session report",
    },
    "cmd.tasks": {
        "de": "Tasks auflisten (open/doing/done)",
        "en": "List tasks (open/doing/done)",
    },
    "cmd.task": {"de": "Task erstellen", "en": "Create task"},
    "cmd.done": {
        "de": "Task als erledigt markieren",
        "en": "Mark task done",
    },
    "cmd.list": {"de": "Alle Einträge auflisten", "en": "List all entries"},
    "cmd.pin": {
        "de": "Eintrag anpinnen (dauerhafter Schutz)",
        "en": "Pin entry (permanent protection)",
    },
    "cmd.unpin": {
        "de": "Pinnadel von Eintrag entfernen",
        "en": "Unpin entry",
    },
    "cmd.delete": {"de": "Eintrag löschen", "en": "Delete entry"},
    "cmd.status": {"de": "System-Status", "en": "System status"},
    "cmd.clean_workspace": {
        "de": "Workspace aufräumen (temporäre Tool-Dateien)",
        "en": "Clean workspace (temporary tool files)",
    },
    "help.workspace": {"de": "Workspace", "en": "Workspace"},
    "help.pinned": {"de": "Gepinnt", "en": "Pinned"},
}


def _builtin_translations() -> Dict[str, Dict[str, str]]:
    return {key: value.copy() for key, value in _BUILTIN_TRANSLATIONS.items()}


def _load():
    global _translations
    if _translations_file.exists():
        try:
            with open(_translations_file, 'r', encoding='utf-8') as f:
                data = json.load(f)
                _translations = {k: v for k, v in data.items() if not k.startswith('_')}
                if _translations:
                    return
        except Exception:
            pass
    _translations = _builtin_translations()


def t(key: str, **kwargs) -> str:
    """Translate a key with fallback: current language -> en -> de -> key."""
    if not _translations:
        _load()

    entry = _translations.get(key)
    if entry:
        value = entry.get(_current_lang)
        if value:
                return _format(value, kwargs)
        for fb in FALLBACK_CHAIN:
            value = entry.get(fb)
            if value:
                return _format(value, kwargs)
    return key


def _format(value: str, kwargs: Dict[str, str]) -> str:
    if not kwargs:
        return value
    try:
        return value.format(**kwargs)
    except (KeyError, IndexError, ValueError):
        return value


def set_language(lang: str) -> None:
    global _current_lang
    lang = lang.lower()
    if lang in SUPPORTED_LANGUAGES:
        _current_lang = lang


def get_language() -> str:
    return _current_lang


def get_supported_languages() -> List[str]:
    return list(SUPPORTED_LANGUAGES)
