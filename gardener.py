# -*- coding: utf-8 -*-
"""
Gardener -- LLM-natives Betriebssystem
======================================

Vier Funktionen. Eine Suche. Zwei Datenbanken.

    from gardener import Gardener
    af = Gardener()
    af.find("steuer")
    af.get("beleg-scanner")
    af.put("notiz", content="Wichtig!", type="memory")
    af.run("beleg-scanner", input={"pfad": "rechnung.pdf"})

Konzept: KONZEPT.md
"""
import fnmatch
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager, suppress
from datetime import date, datetime
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Tuple, Union

# ---------------------------------------------------------------------------
# Konfiguration
# ---------------------------------------------------------------------------

# DB lebt lokal (nicht in Cloud-Sync)
LOCAL_DATA_DIR = Path(os.environ.get(
    "GARDENER_DATA",
    os.path.expanduser("~/.gardener")
))

# Der Ordner den der User sieht (darf in einem Cloud-Sync-Ordner liegen)
DEFAULT_HOME = Path(os.environ.get(
    "GARDENER_HOME",
    os.path.expanduser("~/gardener")
))

# Schwellenwerte für Blob-Halde
BLOB_THRESHOLD_DIRECT = 1_000_000      # < 1MB: direkt in DB
BLOB_THRESHOLD_WARN   = 50_000_000     # < 50MB: BLOB in DB mit Warnung
# > 50MB: nur Index + Halde
DEFAULT_MAX_FILE_SIZE = 10_000_000     # 10MB: Textdateien > 10MB bei observe()/sync() nicht einlesen

# Path segments that observe()/sync() must never index. Derived from the
# never-index list in sources.py so there is exactly one list to maintain:
# what a federated source adapter refuses to read, the home-folder walk
# refuses too (credentials, .ssh, node_modules, .git, .gardener, ...).
try:
    from sources import EXCLUDED_PATH_SEGMENTS as _EXCLUDED_SEGMENTS
    from sources import is_excluded as _is_excluded_path
except ImportError:  # pragma: no cover - sources.py is a sibling module
    _EXCLUDED_SEGMENTS = frozenset({
        ".absorber", ".output", ".gardener", "__pycache__",
        "credentials", ".ssh", "node_modules", ".git",
    })
    _is_excluded_path = None
INTERNAL_SKIP_PREFIXES = tuple(sorted(_EXCLUDED_SEGMENTS))
# Internal top-level files that observe()/sync() must never index or absorb
INTERNAL_SKIP_FILES = ("config.json",)

# A credential signature found inside a CLOUD-SYNCED document is a security
# finding in its own right: the value has left the machine. The same
# signature inside a local agent transcript (~/.codex, ~/.claude) is not --
# it never left. So the alert fires on source path, not on the finding.
CLOUD_ALERT_ROOT = Path(os.environ.get(
    "GARDENER_CLOUD_ROOT", os.path.expanduser("~/OneDrive")))
CLOUD_ALERT_FILE = Path(os.environ.get(
    "GARDENER_CLOUD_ALERT_FILE",
    os.path.expanduser(
        "~/OneDrive/.SYNC/laptop/SECURITY-ALERT_TOKEN-IN-ONEDRIVE.md")))


# ---------------------------------------------------------------------------
# Schema
# ---------------------------------------------------------------------------

SCHEMA_SYSTEM = """
CREATE TABLE IF NOT EXISTS everything (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    type TEXT NOT NULL DEFAULT 'knowledge',
    name TEXT NOT NULL UNIQUE,
    content TEXT DEFAULT '',
    tags TEXT DEFAULT '',
    meta TEXT DEFAULT '{}',
    pinned INTEGER DEFAULT 0,
    created TEXT NOT NULL,
    updated TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS everything_fts
    USING fts5(name, content, tags, content=everything, content_rowid=id);

-- Trigger für FTS-Sync
CREATE TRIGGER IF NOT EXISTS everything_ai AFTER INSERT ON everything BEGIN
    INSERT INTO everything_fts(rowid, name, content, tags)
    VALUES (new.id, new.name, new.content, new.tags);
END;

CREATE TRIGGER IF NOT EXISTS everything_ad AFTER DELETE ON everything BEGIN
    INSERT INTO everything_fts(everything_fts, rowid, name, content, tags)
    VALUES ('delete', old.id, old.name, old.content, old.tags);
END;

CREATE TRIGGER IF NOT EXISTS everything_au AFTER UPDATE ON everything BEGIN
    INSERT INTO everything_fts(everything_fts, rowid, name, content, tags)
    VALUES ('delete', old.id, old.name, old.content, old.tags);
    INSERT INTO everything_fts(rowid, name, content, tags)
    VALUES (new.id, new.name, new.content, new.tags);
END;

-- Optionale Fachtabellen: Regal-Registry
CREATE TABLE IF NOT EXISTS shelves (
    name TEXT PRIMARY KEY,
    description TEXT DEFAULT '',
    schema_json TEXT DEFAULT '{}',
    created TEXT NOT NULL
);

-- Hinweis: Blob-Metadaten (blob_path, blob_hash, size, mimetype,
-- original_name) liegen bewusst im meta-JSON des everything-Eintrags.
-- Eine frühere separate blobs-Tabelle wurde nie befüllt und entfernt
-- (siehe CHANGELOG 2026-06-12).
"""


# ---------------------------------------------------------------------------
# Gardener Core
# ---------------------------------------------------------------------------

class Gardener:
    """Das LLM-native Betriebssystem. Vier Funktionen, eine Suche."""

    FTS_COLUMNS = frozenset({"name", "content", "tags"})
    COLUMN_ALIASES = {
        "tag": "tags",
        "tags": "tags",
        "schlagwort": "tags",
        "schlagworte": "tags",
        "title": "name",
        "name": "name",
        "titel": "name",
        "body": "content",
        "content": "content",
        "inhalt": "content",
        "text": "content",
    }
    OPERATOR_MAP = {
        "AND": "AND",
        "UND": "AND",
        "OR": "OR",
        "ODER": "OR",
        "NOT": "NOT",
        "NICHT": "NOT",
    }
    _TOKEN_PATTERN = re.compile(
        r'(?P<neg>-(?!-))?(?P<pos>\+(?!\+))?(?:(?P<col>name|title|titel|content|body|inhalt|text|tags|tag|schlagwort|schlagworte):\s*)?(?:\"(?P<qphrase>[^\"]*)\"(?P<qstar>\*)?|(?P<bare>\S+))',
        re.IGNORECASE,
    )
    _FILTER_TOKEN_RE = re.compile(
        r'(?P<neg>-(?!-))?(?P<pos>\+(?!\+))?(?:(?P<filter>[a-zA-Z0-9_\-]+):\s*)?(?:\"(?P<qphrase>[^\"]*)\"(?P<qstar>\*)?|(?P<bare>\S+))',
        re.IGNORECASE,
    )

    def __init__(self, home: Optional[Path] = None, data_dir: Optional[Path] = None,
                 *, supersessions: Optional[Path] = None):
        register = supersessions if supersessions is not None else os.environ.get("GARDENER_SUPERSESSIONS")
        self.supersessions = self._load_supersessions(register) if register else []
        self.home = Path(home) if home else DEFAULT_HOME
        self.data_dir = Path(data_dir) if data_dir else LOCAL_DATA_DIR
        self.blob_dir = self.data_dir / "blobs"
        self.workspace_dir = self.data_dir / "workspace"
        self.absorber_dir = self.home / ".absorber"
        self.output_dir = self.home / ".output"

        # Verzeichnisse anlegen
        for d in (self.home, self.data_dir, self.blob_dir,
                  self.workspace_dir, self.absorber_dir, self.output_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Config laden
        self.config = self._load_config()
        self.db_timeout = float(self.config.get("db_timeout", self.config.get("sqlite_timeout", 30.0)))

        # Datenbanken initialisieren
        self.system_db_path = self.data_dir / "gardener.db"
        self.user_db_path = self.data_dir / "user.db"

        self._init_db(self.system_db_path)
        self._init_db(self.user_db_path)

    @staticmethod
    def _load_supersessions(path) -> List[Tuple]:
        with open(path, encoding="utf-8") as f:
            register = json.load(f)
        if not isinstance(register, dict) or register.get("schema") != "gardener.supersessions.v1":
            raise ValueError("Invalid supersession register schema")
        entries = register.get("entries")
        if not isinstance(entries, list):
            raise ValueError("Invalid supersession register entries: expected a list")
        result = []
        for index, entry in enumerate(entries):
            label = entry.get("id", index) if isinstance(entry, dict) else index
            if (not isinstance(entry, dict)
                    or any(not isinstance(entry.get(k), str) or not entry[k].strip()
                           for k in ("id", "replaced_by", "since", "source"))
                    or not isinstance(entry.get("match"), list)
                    or not entry["match"]
                    or any(not isinstance(term, str) or not term.strip() for term in entry["match"])):
                raise ValueError(f"Invalid supersession entry {label!r}")
            try:
                since = date.fromisoformat(entry["since"])
                if since.isoformat() != entry["since"]:
                    raise ValueError
            except ValueError as exc:
                raise ValueError(f"Invalid since date in supersession entry {label!r}") from exc
            patterns = [re.compile(r"(?<!\w)" + re.escape(term) + r"(?!\w)", re.IGNORECASE)
                        for term in entry["match"]]
            result.append((entry, since, patterns))
        return result

    def _annotate_hits(self, results: List[Dict]) -> None:
        for hit in results:
            hit["updated"] = hit.get("updated") or hit.get("created") or None
            try:
                hit_date = date.fromisoformat(hit["updated"][:10])
            except (TypeError, ValueError):
                continue
            for entry, since, patterns in self.supersessions:
                if hit_date < since and any(
                    pattern.search(hit.get(field) or "")
                    for pattern in patterns for field in ("name", "content")
                ):
                    hit["superseded"] = {k: entry[k] for k in ("id", "replaced_by", "since", "source")}
                    break

    # ------------------------------------------------------------------
    # DB Setup & Lifecycle
    # ------------------------------------------------------------------

    def _init_db(self, db_path: Path):
        """Initialisiert eine Datenbank mit dem Schema."""
        conn = sqlite3.connect(str(db_path), timeout=self.db_timeout)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(f"PRAGMA busy_timeout = {int(self.db_timeout * 1000)}")
            conn.executescript(SCHEMA_SYSTEM)
            conn.commit()
        finally:
            conn.close()

    def _conn(self, target: str = "user") -> sqlite3.Connection:
        """Gibt eine Connection zurück. 'user' oder 'system'."""
        path = self.user_db_path if target == "user" else self.system_db_path
        conn = sqlite3.connect(str(path), timeout=self.db_timeout)
        try:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute(f"PRAGMA busy_timeout = {int(self.db_timeout * 1000)}")

            # Andere DB attachen für übergreifende Suche
            other = self.system_db_path if target == "user" else self.user_db_path
            conn.execute("ATTACH DATABASE ? AS other", (str(other),))
            return conn
        except Exception:
            conn.close()
            raise

    @contextmanager
    def connection(self, target: str = "user"):
        """Context Manager fuer DB-Connections mit garantierter Schliessung."""
        conn = self._conn(target)
        try:
            yield conn
        finally:
            conn.close()

    def close(self):
        """Schließt etwaige Ressourcen und Bereinigungen ab."""
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def _now(self) -> str:
        return datetime.now().isoformat(timespec="seconds")

    # ------------------------------------------------------------------
    # API: find()
    # ------------------------------------------------------------------

    @classmethod
    def _split_col(cls, token_text: str) -> Tuple[Optional[str], str]:
        """Trennt ein Token in kanonischen FTS-Spaltennamen (name, content, tags) und Wert.

        Unterstützt Spalten-Aliase: tag/tags/schlagwort/schlagworte -> tags,
        title/titel/name -> name, body/content/inhalt/text -> content.
        """
        if ":" in token_text:
            prefix, val = token_text.split(":", 1)
            pref_lower = prefix.lower()
            if pref_lower in cls.COLUMN_ALIASES:
                return cls.COLUMN_ALIASES[pref_lower], val.strip()
        return None, token_text

    @classmethod
    def _format_fts_token(cls, text: str, is_phrase: bool, is_prefix: bool) -> str:
        """Formatiert ein Token FTS5-sicher unter Erhalt von Spaltenpräfixen."""
        if text in ("(", ")"):
            return text
        col, val = cls._split_col(text)
        val_clean = val.replace('"', '""')
        star = '*' if is_prefix else ''
        if col:
            return f'{col}:"{val_clean}"{star}'
        return f'"{val_clean}"{star}'

    @classmethod
    def _pad_parens_outside_quotes(cls, query: str) -> str:
        """Fügt um runde Klammern außerhalb von Anführungszeichen Leerzeichen ein."""
        if "(" not in query and ")" not in query:
            return query
        parts = query.split('"')
        for i in range(0, len(parts), 2):
            parts[i] = parts[i].replace("(", " ( ").replace(")", " ) ")
        return '"'.join(parts)

    @classmethod
    def _tokenize_query(cls, query: str) -> List[Tuple[str, bool, bool]]:
        """Tokenisiert eine Query in (text, is_phrase, is_prefix).

        Erkennt:
        - Phrasen in Anführungszeichen: "hallo welt" -> ("hallo welt", True, False)
        - Spaltenpräfixe: tags:python -> ("tags:python", False, False)
        - Spaltenpräfixe mit Phrase: tags:"machine learning" -> ("tags:machine learning", True, False)
        - Präfix-Tokens: scan* -> ("scan", False, True)
        - Quotierte Präfixe: "beleg-scan"* -> ("beleg-scan", True, True)
        - Gruppierungsklammern: (python OR rust) -> [("(", False, False), ("python", False, False), ...]
        - Unvollständige Anführungszeichen: "hallo welt -> ("hallo welt", True, False)
        - Einzelwörter/Sonderzeichen: beleg-scanner -> ("beleg-scanner", False, False)
        """
        query = query.strip()
        if not query:
            return []

        # Runde Klammern außerhalb von Anführungszeichen separieren
        query = cls._pad_parens_outside_quotes(query)

        # Unbalancierte Anführungszeichen am Ende schließen
        if query.count('"') % 2 != 0:
            query += '"'

        tokens: List[Tuple[str, bool, bool]] = []

        for match in cls._TOKEN_PATTERN.finditer(query):
            neg, _pos, col, quoted_text, quoted_star, bare_text = (
                match.group("neg"),
                match.group("pos"),
                match.group("col"),
                match.group("qphrase"),
                match.group("qstar"),
                match.group("bare"),
            )

            canonical_col = cls.COLUMN_ALIASES.get(col.lower()) if col else None
            col_prefix = f"{canonical_col}:" if canonical_col else ""

            if quoted_text is not None:
                q_clean = quoted_text.strip()
                if q_clean:
                    if neg == "-":
                        tokens.append(("NOT", False, False))
                    text = f"{col_prefix}{q_clean}" if col_prefix else q_clean
                    tokens.append((text, True, bool(quoted_star)))
            elif bare_text:
                if bare_text in ("(", ")"):
                    tokens.append((bare_text, False, False))
                    continue
                is_prefix = bare_text.endswith('*') and len(bare_text) > 1
                text = bare_text[:-1] if is_prefix else bare_text
                if not text.strip('*-+'):
                    continue
                if neg == "-":
                    tokens.append(("NOT", False, False))
                if col_prefix:
                    text = f"{col_prefix}{text}"
                tokens.append((text, False, is_prefix))

        return tokens

    @classmethod
    def _build_fts_safe_operator_query(cls, query: str) -> Optional[str]:
        """Baut aus einer Query mit FTS-Operatoren (AND, OR, NOT, UND, ODER, NICHT)
        oder Gruppierungsklammern eine abgesicherte FTS5-Query.

        Maskiert/quotiert Operanden, damit Bindestriche, Doppelpunkte, Pfade oder
        Sonderzeichen (z. B. 'beleg-scanner AND rechnung', 'c++ OR c#', 'rechnung NOT beleg-scanner',
        'tags:python-script AND name:beleg-1') keine FTS5-Syntaxfehler auslösen, während die
        booleschen Operatoren, Gruppierungsklammern und Spaltenfilter erhalten bleiben.
        Normalisiert Operatoren (inkl. Klein- und deutscher Schreibweisen: und, oder, nicht),
        konsolidiert Kombinationen wie 'AND NOT' oder 'OR NOT' zu 'NOT',
        balanciert Klammern und verwirft ungültige Mehrfach- oder Rand-Operatoren.
        Gibt None zurück, wenn weder Operatoren noch Klammern vorliegen, NEAR(...) verwendet wird,
        oder die Query leer ist.
        """
        q_upper = query.upper()
        if "NEAR(" in q_upper:
            return None
        words = [w.strip("()") for w in q_upper.split()]
        operators = set(cls.OPERATOR_MAP.keys())
        has_operator = any(w in operators for w in words)
        has_parens = "(" in query or ")" in query
        has_negation = bool(re.search(r'(?:^|\s)-(?!-)(?:[a-zA-Z0-9_\":])', query))
        if not (has_operator or has_parens or has_negation):
            return None

        tokens = cls._tokenize_query(query)
        if not tokens:
            return None

        out: List[str] = []
        pending_ops: List[str] = []
        leading_neg_terms: List[str] = []
        open_parens = 0

        for text, is_phrase, is_prefix in tokens:
            upper = text.upper()
            if not is_phrase and text == "(":
                if out and out[-1] not in ("(", "AND", "OR", "NOT"):
                    if pending_ops:
                        op = "NOT" if ("NOT" in pending_ops or pending_ops[-1] == "NOT") else (pending_ops[-1] if pending_ops[-1] in ("AND", "OR") else "AND")
                        out.append(op)
                    else:
                        out.append("AND")
                pending_ops = []
                out.append("(")
                open_parens += 1
            elif not is_phrase and text == ")":
                if open_parens > 0:
                    pending_ops = []
                    if out and out[-1] == "(":
                        out.pop()
                        open_parens -= 1
                    else:
                        out.append(")")
                        open_parens -= 1
            elif not is_phrase and upper in operators:
                pending_ops.append(cls.OPERATOR_MAP[upper])
            else:
                term_str = cls._format_fts_token(text, is_phrase, is_prefix)
                if not out and open_parens == 0 and ("NOT" in pending_ops or (pending_ops and pending_ops[-1] == "NOT")):
                    leading_neg_terms.append(term_str)
                    pending_ops = []
                    continue
                if out and out[-1] not in ("(", "AND", "OR", "NOT"):
                    if pending_ops:
                        op = "NOT" if ("NOT" in pending_ops or pending_ops[-1] == "NOT") else (pending_ops[-1] if pending_ops[-1] in ("AND", "OR") else "AND")
                        out.append(op)
                    else:
                        out.append("AND")
                pending_ops = []
                out.append(term_str)

        while open_parens > 0:
            if out and out[-1] == "(":
                out.pop()
            else:
                out.append(")")
            open_parens -= 1

        for neg_term in leading_neg_terms:
            if out:
                if out[-1] not in ("AND", "OR", "NOT"):
                    out.append("NOT")
                out.append(neg_term)
            elif not has_negation:
                out.append(neg_term)

        # Bereinige etwaige nachlaufende Operatoren
        while out and out[-1] in ("AND", "OR", "NOT"):
            out.pop()

        operands = [x for x in out if x not in ("(", ")", "AND", "OR", "NOT")]
        if not operands:
            return None

        # Wenn die Query nur aus einem einzelnen Operand ohne echte Operatoren und ohne Klammern bestand,
        # soll sie nicht als Operator-Query behandelt werden
        if len(out) == 1 and not has_operator and not has_parens and not has_negation:
            return None

        res = " ".join(out)
        res = res.replace("( ", "(").replace(" )", ")")
        return res

    @classmethod
    def _build_fts_and_query(cls, query: str) -> Optional[str]:
        """Baut aus einer Query eine abgesicherte FTS5-AND-Query.

        Maskiert/quotiert Tokens unter Erhalt von FTS-Spaltenfiltern (name, content, tags),
        um FTS5-Syntaxfehler (z. B. '-' als Spaltensubtraktion, unescapte Sonderzeichen wie '/',
        '\\', '()') abzusichern.
        Gibt None zurück, wenn explizite FTS-Operatoren (AND, OR, NOT, NEAR, UND, ODER, NICHT)
        oder Gruppierungsklammern vorliegen oder die Query leer ist.
        """
        q_upper = query.upper()
        if "NEAR(" in q_upper or "(" in query or ")" in query:
            return None
        if bool(re.search(r'(?:^|\s)-(?!-)(?:[a-zA-Z0-9_\":])', query)):
            return None
        words = [w.strip("()") for w in q_upper.split()]
        operators = set(cls.OPERATOR_MAP.keys()) | {"NEAR"}
        if any(w in operators for w in words):
            return None

        tokens = cls._tokenize_query(query)
        if not tokens:
            return None

        fts_tokens = [cls._format_fts_token(text, _is_phrase, is_prefix) for text, _is_phrase, is_prefix in tokens]

        if not fts_tokens:
            return None

        return " ".join(fts_tokens)

    @classmethod
    def _build_fts_or_query(cls, query: str) -> Optional[str]:
        """Baut aus einer Mehrwort-Query eine FTS5-OR-Query mit Anführungszeichen.

        Nutzt _tokenize_query zur robusten Zerlegung in atomare Tokens und Phrasen
        unter Beachtung von Spaltenfiltern.
        Gibt None zurück, wenn die Query bereits explizite FTS-Operatoren
        (AND, OR, NOT, NEAR, UND, ODER, NICHT) oder Gruppierungsklammern enthält
        oder aus nur einem Begriff/einer einzelnen Phrase besteht.
        """
        q_upper = query.upper()
        if "NEAR(" in q_upper or "(" in query or ")" in query:
            return None
        if bool(re.search(r'(?:^|\s)-(?!-)(?:[a-zA-Z0-9_\":])', query)):
            return None
        words = [w.strip("()") for w in q_upper.split()]
        operators = set(cls.OPERATOR_MAP.keys()) | {"NEAR"}
        if any(w in operators for w in words):
            return None

        tokens = cls._tokenize_query(query)
        if len(tokens) <= 1:
            return None

        fts_tokens = [cls._format_fts_token(text, _is_phrase, is_prefix) for text, _is_phrase, is_prefix in tokens]

        if len(fts_tokens) <= 1:
            return None

        return " OR ".join(fts_tokens)

    @staticmethod
    def _like_escape(value: str) -> str:
        """Maskiert LIKE-Platzhalter, damit ein Präfix wörtlich gilt.

        Quell-IDs enthalten regelmäßig Bindestriche, aber `_` wäre in LIKE
        ein Platzhalter für ein beliebiges Zeichen. Passend dazu setzen alle
        Abfragen, die diesen Helfer nutzen, ``ESCAPE '\\'``.
        """
        return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    @classmethod
    def _normalize_sources(cls, source) -> List[str]:
        """Normalisiert eine --source-Angabe zu einer Liste von Quell-IDs.

        Akzeptiert 'usmc-working', 'observed/usmc-working', 'a,b' oder
        ['a', 'b']; ein vorangestelltes 'observed/' und Schrägstriche am Rand
        werden abgeschnitten, damit beide Schreibweisen dasselbe treffen.
        """
        if source is None:
            return []
        raw = source.split(",") if isinstance(source, str) else list(source)
        ids = []
        for item in raw:
            sid = str(item).strip().strip("/")
            if sid.lower().startswith("observed/"):
                sid = sid[len("observed/"):]
            sid = sid.strip("/")
            if sid:
                ids.append(sid)
        return ids

    @classmethod
    def _source_filter(cls, source, column: str = "e.name"):
        """Baut eine WHERE-Bedingung auf den Namensraum einer Quelle.

        Beobachtete Einträge heißen ``observed/<quell-id>/<rest>``; gefiltert
        wird deshalb auf genau dieses Präfix (plus den Eintrag der Quelle
        selbst, falls es keinen Rest gibt). Mehrere Quellen werden ODER-verknüpft.

        Returns:
            (sql_fragment, params) oder (None, []) wenn nichts zu filtern ist
        """
        ids = cls._normalize_sources(source)
        if not ids:
            return None, []
        parts, params = [], []
        for sid in ids:
            parts.append(f"({column} LIKE ? ESCAPE '\\' OR {column} = ?)")
            params.extend([cls._like_escape(f"observed/{sid}/") + "%", f"observed/{sid}"])
        return "(" + " OR ".join(parts) + ")", params

    @classmethod
    def _normalize_types(cls, type_val) -> List[str]:
        """Normalisiert eine Typ-Angabe zu einer Liste von bereinigten Typen.

        Akzeptiert 'task', 'task,knowledge', ['task', 'knowledge'] oder Kommata mit Leerzeichen.
        """
        if type_val is None:
            return []
        raw = type_val.split(",") if isinstance(type_val, str) else list(type_val)
        types = []
        for t in raw:
            clean = str(t).strip().lower()
            if clean and clean not in types:
                types.append(clean)
        return types

    @classmethod
    def _type_filter(cls, type_val, column: str = "e.type") -> Tuple[Optional[str], List[str]]:
        """Baut eine WHERE-Bedingung auf den Typ (einzeln oder mehrere).

        Returns:
            (sql_fragment, params) oder (None, []) wenn nichts zu filtern ist
        """
        types = cls._normalize_types(type_val)
        if not types:
            return None, []
        if len(types) == 1:
            return f"{column} = ?", [types[0]]
        placeholders = ", ".join(["?"] * len(types))
        return f"{column} IN ({placeholders})", types

    def _fts_query(self, conn: sqlite3.Connection, match_query: str,
                   type: Optional[str] = None, limit: int = 20,
                   with_snippets: bool = False,
                   source=None, pinned: Optional[bool] = None) -> List[Dict]:
        """Führt FTS5-Suche über beide Datenbanken aus."""
        results = []
        # snippet()/rank und die MATCH-Spalte brauchen den unqualifizierten
        # FTS-Tabellennamen (SQLite löst Auxiliary-Functions sonst nicht
        # auf); pro Schleifendurchlauf ist genau eine everything_fts im
        # Query, daher ist der Name eindeutig.
        snippet_sel = (
            ", snippet(everything_fts, 1, '>>>', '<<<', ' … ', 16) AS snippet"
            if with_snippets else ""
        )
        for db_prefix, db_label in [("main", "user"), ("other", "system")]:
            sql = f"""
                SELECT e.*, fts.rank AS rank, '{db_label}' as source{snippet_sel}
                FROM {db_prefix}.everything e
                JOIN {db_prefix}.everything_fts fts ON e.id = fts.rowid
                WHERE everything_fts MATCH ?
            """
            params = [match_query]

            type_sql, type_params = self._type_filter(type)
            if type_sql:
                sql += f" AND {type_sql}"
                params.extend(type_params)

            if pinned is not None:
                sql += " AND e.pinned = ?"
                params.append(1 if pinned else 0)

            src_sql, src_params = self._source_filter(source)
            if src_sql:
                sql += f" AND {src_sql}"
                params.extend(src_params)

            sql += " ORDER BY e.pinned DESC, rank LIMIT ?"
            params.append(limit)

            rows = conn.execute(sql, params).fetchall()
            for row in rows:
                results.append(self._row_to_dict(row))
        return results

    def _like_query(self, conn: sqlite3.Connection, query: str,
                    type: Optional[str] = None, limit: int = 20,
                    source=None, pinned: Optional[bool] = None) -> List[Dict]:
        """Fallback-LIKE-Suche über beide Datenbanken unter Beachtung von Spaltenfiltern und Negationen."""
        results = []
        pos_tokens = []
        neg_tokens = []
        is_neg = False
        for text, is_phrase, _is_prefix in self._tokenize_query(query):
            if not is_phrase and text.upper() in self.OPERATOR_MAP:
                if self.OPERATOR_MAP[text.upper()] == "NOT":
                    is_neg = True
                continue
            if text in ("(", ")"):
                continue
            if is_neg:
                neg_tokens.append(text)
                is_neg = False
            else:
                pos_tokens.append(text)

        q_col, q_val = self._split_col(query.strip())
        if "(" in query or ")" in query or neg_tokens:
            q_col = None
        q_val_clean = q_val.strip('"')

        type_sql, type_params = self._type_filter(type)
        src_sql, src_params = self._source_filter(source)

        for db_prefix, db_label in [("main", "user"), ("other", "system")]:
            where_parts = []
            params = []

            if q_col and not neg_tokens:
                where_parts.append(f"e.{q_col} LIKE ?")
                params.append(f"%{q_val_clean}%")
            elif not query.strip() and not neg_tokens:
                where_parts.append("1=1")
            elif pos_tokens:
                for t in pos_tokens:
                    c, v = self._split_col(t)
                    v_clean = v.strip('"')
                    like_param = f"%{v_clean}%"
                    if c:
                        where_parts.append(f"e.{c} LIKE ?")
                        params.append(like_param)
                    else:
                        where_parts.append("(e.name LIKE ? OR e.content LIKE ? OR e.tags LIKE ?)")
                        params.extend([like_param, like_param, like_param])
            elif not pos_tokens and neg_tokens:
                where_parts.append("1=1")
            else:
                where_parts.append("(e.name LIKE ? OR e.content LIKE ? OR e.tags LIKE ?)")
                like = f"%{query}%"
                params.extend([like, like, like])

            for nt in neg_tokens:
                nc, nv = self._split_col(nt)
                nv_clean = nv.strip('"')
                not_like_param = f"%{nv_clean}%"
                if nc:
                    where_parts.append(f"e.{nc} NOT LIKE ?")
                    params.append(not_like_param)
                else:
                    where_parts.append("(e.name NOT LIKE ? AND e.content NOT LIKE ? AND e.tags NOT LIKE ?)")
                    params.extend([not_like_param, not_like_param, not_like_param])

            where_sql = " AND ".join(where_parts) if where_parts else "1=1"

            sql = f"""
                SELECT e.*, '{db_label}' as source
                FROM {db_prefix}.everything e
                WHERE {where_sql}
            """

            if type_sql:
                sql += f" AND {type_sql}"
                params.extend(type_params)

            if pinned is not None:
                sql += " AND e.pinned = ?"
                params.append(1 if pinned else 0)

            if src_sql:
                sql += f" AND {src_sql}"
                params.extend(src_params)

            sql += " ORDER BY e.pinned DESC, e.updated DESC LIMIT ?"
            params.append(limit)

            rows = conn.execute(sql, params).fetchall()
            for row in rows:
                results.append(self._row_to_dict(row))

        if not results and len(pos_tokens) > 1:
            for db_prefix, db_label in [("main", "user"), ("other", "system")]:
                or_conditions = []
                params = []
                for t in pos_tokens:
                    c, v = self._split_col(t)
                    v_clean = v.strip('"')
                    like_param = f"%{v_clean}%"
                    if c:
                        or_conditions.append(f"e.{c} LIKE ?")
                        params.append(like_param)
                    else:
                        or_conditions.append("(e.name LIKE ? OR e.content LIKE ? OR e.tags LIKE ?)")
                        params.extend([like_param, like_param, like_param])

                neg_conditions = []
                for nt in neg_tokens:
                    nc, nv = self._split_col(nt)
                    nv_clean = nv.strip('"')
                    not_like_param = f"%{nv_clean}%"
                    if nc:
                        neg_conditions.append(f"e.{nc} NOT LIKE ?")
                        params.append(not_like_param)
                    else:
                        neg_conditions.append("(e.name NOT LIKE ? AND e.content NOT LIKE ? AND e.tags NOT LIKE ?)")
                        params.extend([not_like_param, not_like_param, not_like_param])

                where_sql = f"({' OR '.join(or_conditions)})"
                if neg_conditions:
                    where_sql += f" AND {' AND '.join(neg_conditions)}"

                sql = f"""
                    SELECT e.*, '{db_label}' as source
                    FROM {db_prefix}.everything e
                    WHERE {where_sql}
                """
                if type_sql:
                    sql += f" AND {type_sql}"
                    params.extend(type_params)

                if pinned is not None:
                    sql += " AND e.pinned = ?"
                    params.append(1 if pinned else 0)

                if src_sql:
                    sql += f" AND {src_sql}"
                    params.extend(src_params)

                sql += " ORDER BY e.pinned DESC, e.updated DESC LIMIT ?"
                params.append(limit)

                rows = conn.execute(sql, params).fetchall()
                for row in rows:
                    results.append(self._row_to_dict(row))

        return results

    # ------------------------------------------------------------------
    # API: find()
    # ------------------------------------------------------------------

    def _source_listing(self, conn: sqlite3.Connection, source,
                        type: Optional[str] = None, limit: int = 20,
                        pinned: Optional[bool] = None) -> List[Dict]:
        """Listet eine Quelle ohne Volltextsuche (neueste zuerst).

        Für den Fall `find(query="", source="usmc-working")`: FTS5 braucht
        einen Suchbegriff, "zeig mir alles aus dieser Quelle" hat aber keinen.
        """
        src_sql, src_params = self._source_filter(source)
        if not src_sql:
            return []
        type_sql, type_params = self._type_filter(type)
        results = []
        for db_prefix, db_label in [("main", "user"), ("other", "system")]:
            sql = f"""
                SELECT e.*, '{db_label}' as source
                FROM {db_prefix}.everything e
                WHERE {src_sql}
            """
            params = list(src_params)
            if type_sql:
                sql += f" AND {type_sql}"
                params.extend(type_params)
            if pinned is not None:
                sql += " AND e.pinned = ?"
                params.append(1 if pinned else 0)
            sql += " ORDER BY e.pinned DESC, e.updated DESC LIMIT ?"
            params.append(limit)

            for row in conn.execute(sql, params).fetchall():
                results.append(self._row_to_dict(row))
        return results

    @classmethod
    def _extract_inline_filters(cls, query: str) -> Tuple[Optional[str], Optional[str], Optional[bool], Optional[int], str]:
        """Extrahiert Inline-Filter (type:, typ:, source:, quelle:, pinned:, gepinnt:, is:pinned, ist:gepinnt, not:pinned, nicht:gepinnt, limit:, max:)
        außerhalb von reinen Phrasen und liefert (type, source, pinned, limit, cleaned_query) zurück.
        """
        if not query or not query.strip():
            return None, None, None, None, query

        extracted_type = None
        extracted_source = None
        extracted_pinned = None
        extracted_limit = None

        remaining_tokens = []

        for m in cls._FILTER_TOKEN_RE.finditer(query):
            neg = m.group("neg")
            pos = m.group("pos")
            filt, qphrase, qstar, bare = (
                m.group("filter"),
                m.group("qphrase"),
                m.group("qstar"),
                m.group("bare")
            )

            filt_lower = filt.lower() if filt else None

            if filt_lower in ("type", "typ"):
                val = qphrase if qphrase is not None else bare
                extracted_type = val if extracted_type is None else f"{extracted_type},{val}"
                continue
            elif filt_lower in ("source", "quelle"):
                val = qphrase if qphrase is not None else bare
                extracted_source = val if extracted_source is None else f"{extracted_source},{val}"
                continue
            elif filt_lower in ("pinned", "gepinnt") and extracted_pinned is None:
                val = (qphrase if qphrase is not None else bare).lower()
                if val in ("true", "1", "ja", "yes"):
                    extracted_pinned = True
                    continue
                elif val in ("false", "0", "nein", "no"):
                    extracted_pinned = False
                    continue
            elif filt_lower in ("is", "ist") and extracted_pinned is None:
                val = (qphrase if qphrase is not None else bare).lower()
                if val in ("pinned", "gepinnt"):
                    extracted_pinned = True
                    continue
            elif filt_lower in ("not", "nicht") and extracted_pinned is None:
                val = (qphrase if qphrase is not None else bare).lower()
                if val in ("pinned", "gepinnt"):
                    extracted_pinned = False
                    continue
            elif filt_lower in ("limit", "max") and extracted_limit is None:
                val = qphrase if qphrase is not None else bare
                if val.isdigit():
                    extracted_limit = max(1, int(val))
                    continue

            neg_prefix = "-" if neg else ("+" if pos else "")
            col_prefix = f"{filt}:" if filt else ""
            if qphrase is not None:
                star = "*" if qstar else ""
                remaining_tokens.append(f'{neg_prefix}{col_prefix}"{qphrase}"{star}')
            elif bare:
                remaining_tokens.append(f'{neg_prefix}{col_prefix}{bare}')

        cleaned = " ".join(remaining_tokens)
        cleaned = re.sub(r'^\s*(?:AND|OR|UND|ODER)\s+', '', cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(r'\s+(?:AND|OR|NOT|UND|ODER|NICHT)\s*$', '', cleaned, flags=re.IGNORECASE)
        cleaned = cleaned.strip()
        return extracted_type, extracted_source, extracted_pinned, extracted_limit, cleaned

    def find(self, query: str, type: Optional[Union[str, List[str]]] = None,
             limit: int = 20, with_snippets: bool = False,
             source=None, pinned: Optional[bool] = None) -> List[Dict]:
        """Durchsucht beide Datenbanken. Der primäre Zugang zu allem.

        Bei Mehrwort-Suchanfragen (z. B. 'Registry Mitgliedschaft') wird zunächst
        eine exakte/AND-Suche ausgeführt. Führt diese zu 0 Treffern, erfolgt
        automatisch ein Fallback auf eine OR-Verknüpfung der Einzelbegriffe mit
        FTS5-BM25-Ranking (Treffer mit allen/mehreren Begriffen stehen höher).

        Unterstützt Inline-Filter direkt in der Suchanfrage (z. B. 'type:task rechnung',
        'type:task,knowledge', 'typ:task limit:5', 'source:usmc-working memory',
        'ist:gepinnt zebra', 'rechnung -entwurf', '+rechnung', 'tag:python -tag:deprecated',
        'titel:scanner', 'title:scanner', 'inhalt:vertrag', 'text:bericht',
        'schlagwort:python', 'body:vertrag').

        Args:
            query: Suchbegriff (Volltextsuche). Leer erlaubt, wenn `source`
                oder `type` gesetzt ist -- dann wird die Quelle bzw. der Typ
                aufgelistet.
            type: Optional filtern nach Typ (z. B. 'knowledge', 'task,memo' oder
                Liste ['task', 'knowledge'])
            limit: Max. Ergebnisse
            with_snippets: Bei True enthalten FTS-Treffer ein 'snippet'-Feld
                mit Treffer-Kontext aus dem Inhalt (Marker '>>>'/'<<<',
                BACH-unified_search-Muster). LIKE-Fallback-Treffer haben
                kein Snippet.
            source: Auf eine oder mehrere observe-Quellen einschränken
                ('usmc-working' oder 'a,b'). Wirkt als WHERE-Bedingung auf den
                Namensraum `observed/<quell-id>/...`, also VOR dem Ranking:
                ohne das verdrängen die grossen Transkript-Quellen per BM25
                jede Fachsuche. NICHT zu verwechseln mit dem Feld 'source' im
                Ergebnis -- das benennt die Datenbank ('user'/'system').
            pinned: Optional filtern nach Gepinnt-Status (True: nur gepinnte,
                False: nur ungepinnte, None: alle).

        Returns:
            Liste von Einträgen als Dicts
        """
        # 0. Inline-Filter extrahieren (type:, typ:, source:, quelle:, pinned:, gepinnt:, is:pinned, ist:gepinnt, not:pinned, nicht:gepinnt, limit:, max:)
        in_type, in_src, in_pinned, in_limit, cleaned_query = self._extract_inline_filters(query)
        if type is None and in_type is not None:
            type = in_type
        if source is None and in_src is not None:
            source = in_src
        if pinned is None and in_pinned is not None:
            pinned = in_pinned
        if in_limit is not None and (limit is None or limit == 20):
            limit = in_limit
        query = cleaned_query
        query_limit = -1 if self.supersessions else limit

        results = []
        # Nur-Quelle-Auflistung: leere Query UND gesetzte Quelle. Ohne Quelle
        # bleibt die leere Query wie bisher der LIKE-Stufe überlassen (dort
        # matcht '%%' alles) -- das ist bestehendes Verhalten und ändert sich hier nicht.
        source_only = (not query or not query.strip()) and bool(self._normalize_sources(source))
        with self.connection("user") as conn:
            if source_only:
                results = self._source_listing(conn, source, type=type, limit=query_limit,
                                               pinned=pinned)
            elif not query or not query.strip():
                # Reiner Filter-Lauf ohne Suchbegriff (z. B. find("type:task")): Direkt über LIKE
                try:
                    results = self._like_query(conn, "", type=type, limit=query_limit,
                                               source=source, pinned=pinned)
                except Exception:
                    results = []
            else:
                has_neg = bool(re.search(r'(?:^|\s)-(?!-)(?:[a-zA-Z0-9_\":])', query))
                # 1. Abgesicherte Operator-Query: Falls boolesche Operatoren (AND, OR, NOT, UND, ODER, NICHT)
                #    oder Gruppierungsklammern vorliegen, erzeuge eine FTS5-abgesicherte Query mit
                #    gequoteten Operanden, normalisierten Operatoren und intakter Klammerung.
                safe_op_query = self._build_fts_safe_operator_query(query)
                if safe_op_query:
                    try:
                        results = self._fts_query(conn, safe_op_query, type=type, limit=query_limit,
                                                  with_snippets=with_snippets,
                                                  source=source, pinned=pinned)
                    except Exception:
                        results = []

                if has_neg and not safe_op_query:
                    # Reine Negationssuche (kein positiver Begriff vorhanden, z. B. '-draft' oder '-draft -temp'):
                    # SQLite FTS5 unterstützt keine unären NOT-Abfragen ohne positiven Term.
                    # Direkt über LIKE-Suche ausführen, die NOT LIKE sauber anwendet.
                    try:
                        results = self._like_query(conn, query, type=type, limit=query_limit,
                                                   source=source, pinned=pinned)
                    except Exception:
                        results = []
                else:
                    # 1b. Exakte / Standard-FTS5-Suche (falls keine Operator-Query oder diese fehlschlug / 0 Treffer):
                    #     Erlaubt FTS-Spezialsyntax wie NEAR(...) oder unberührte Standard-FTS-Matches.
                    if not results:
                        try:
                            results = self._fts_query(conn, query, type=type, limit=query_limit,
                                                      with_snippets=with_snippets,
                                                      source=source, pinned=pinned)
                        except Exception:
                            results = []

                    # 1c. Abgesicherte AND-Query: Falls Roh-Query fehlschlug oder keine Treffer ergab
                    #     (z. B. wegen Bindestrichen wie 'beleg-scanner', Pfaden, Doppelpunkten
                    #     oder Sonderzeichen, die FTS5 als Spaltensubtraktion/Syntaxfehler abweist).
                    if not results:
                        and_query = self._build_fts_and_query(query)
                        if and_query and and_query != query:
                            try:
                                results = self._fts_query(conn, and_query, type=type, limit=query_limit,
                                                          with_snippets=with_snippets,
                                                          source=source, pinned=pinned)
                            except Exception:
                                results = []

                    # 2. Mehrwort-Fallback: Wenn 0 Treffer und Mehrwort-Query, OR-Verknüpfung in FTS5 versuchen
                    if not results:
                        or_query = self._build_fts_or_query(query)
                        if or_query:
                            try:
                                results = self._fts_query(conn, or_query, type=type, limit=query_limit,
                                                          with_snippets=with_snippets,
                                                          source=source, pinned=pinned)
                            except Exception:
                                results = []

                    # 3. Fallback auf LIKE-Suche, falls FTS (auch AND/OR) fehlschlug oder 0 Treffer ergab
                    if not results:
                        try:
                            results = self._like_query(conn, query, type=type, limit=query_limit,
                                                       source=source, pinned=pinned)
                        except Exception:
                            results = []

        # Deduplizieren nach (id, source)
        seen = set()
        unique_results = []
        for r in results:
            key = (r.get("id"), r.get("source"))
            if key not in seen:
                seen.add(key)
                unique_results.append(r)
        results = unique_results

        # Nach Relevanz sortieren: pinned zuerst, dann FTS-Rank (bm25,
        # kleiner = relevanter); LIKE-Fallback-Treffer (ohne Rank) werden
        # untereinander neueste zuerst sortiert.
        self._annotate_hits(results)
        results.sort(key=lambda x: x.get("updated") or "", reverse=True)
        results.sort(key=lambda x: (
            -x.get("pinned", 0),
            bool(x.get("superseded")),
            x.get("rank", 0.0)
        ))
        for r in results:
            r.pop("rank", None)

        return results[:limit]

    # ------------------------------------------------------------------
    # API: get()
    # ------------------------------------------------------------------

    def get(self, name: str) -> Optional[Dict]:
        """Holt einen einzelnen Eintrag nach Name.

        Sucht zuerst in user.db, dann in gardener.db.
        """
        with self.connection("user") as conn:
            for db_prefix, db_label in [("main", "user"), ("other", "system")]:
                row = conn.execute(
                    f"SELECT *, '{db_label}' as source FROM {db_prefix}.everything WHERE name = ?",
                    (name,)
                ).fetchone()
                if row:
                    return self._row_to_dict(row)
            return None

    # ------------------------------------------------------------------
    # API: put()
    # ------------------------------------------------------------------

    def put(self, name: str, content: str = "", type: str = "memory",
            tags: str = "", meta: Optional[Dict] = None,
            pinned: bool = False, target: str = "auto") -> Dict:
        """Schreibt oder aktualisiert einen Eintrag.

        Args:
            name: Eindeutiger Name
            content: Inhalt (Markdown, Text, Code)
            type: Typ (knowledge, tool, task, memory, config, document, export)
            tags: Komma-separierte Tags
            meta: Zusätzliche strukturierte Daten (JSON)
            pinned: Fest gespeichert (überlebt Sync)
            target: 'user', 'system', oder 'auto' (auto = user für die meisten)

        Returns:
            Der geschriebene Eintrag als Dict
        """
        now = self._now()
        meta_json = json.dumps(meta or {}, ensure_ascii=False)

        # Auto-Target: system nur für knowledge und tool
        if target == "auto":
            target = "system" if type in ("knowledge", "tool") else "user"

        with self.connection(target) as conn:
            db = "main"  # Immer in die primäre DB schreiben

            # Atomarer Upsert gegen TOCTOU-Race-Conditions
            conn.execute(f"""
                INSERT INTO {db}.everything
                    (name, content, type, tags, meta, pinned, created, updated)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(name) DO UPDATE SET
                    content = excluded.content,
                    type = excluded.type,
                    tags = excluded.tags,
                    meta = excluded.meta,
                    pinned = excluded.pinned,
                    updated = excluded.updated
            """, (name, content, type, tags, meta_json, int(pinned), now, now))

            conn.commit()

        return self.get(name)

    # ------------------------------------------------------------------
    # API: run()
    # ------------------------------------------------------------------

    def run(self, name: str, input_data: Optional[Dict] = None,
            timeout: Optional[int] = None, **kwargs) -> Tuple[bool, str]:
        """Führt den Code-Block eines Eintrags aus.

        Materialisiert den Code in einen Workspace, führt ihn aus,
        gibt das Ergebnis zurück.

        Args:
            name: Name des Eintrags (muss type='tool' sein)
            input_data: Parameter für die Ausführung (alias: input)
            timeout: Maximale Laufzeit in Sekunden (Default: aus config oder 60s)

        Returns:
            (success, output) Tuple
        """
        # Alias-Kompatibilität: wenn input=... als Keyword-Argument übergeben wird
        if input_data is None and "input" in kwargs:
            input_data = kwargs["input"]

        entry = self.get(name)
        if not entry:
            return False, f"Eintrag '{name}' nicht gefunden."

        # Code-Block aus Content extrahieren
        code = self._extract_code(entry["content"])
        if not code:
            return False, f"Kein ausführbarer Code-Block in '{name}' gefunden."

        # Timeout ermitteln: Parameter > config (run_timeout / runner_timeout) > 60
        cfg_timeout = self.config.get("run_timeout", self.config.get("runner_timeout", 60))
        actual_timeout = timeout if timeout is not None else cfg_timeout

        # Workspace materialisieren
        ws_dir = self.workspace_dir / name.replace("/", "_")
        ws_dir.mkdir(parents=True, exist_ok=True)
        script_path = ws_dir / "run.py"

        # Runner-Script erstellen
        runner = self._build_runner(code, input_data or {})
        script_path.write_text(runner, encoding="utf-8")

        # Ausführen
        try:
            result = subprocess.run(
                [sys.executable, str(script_path)],
                capture_output=True,
                text=True,
                timeout=actual_timeout,
                cwd=str(ws_dir),
                env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )

            output = result.stdout
            if result.returncode != 0:
                output += f"\n[STDERR] {result.stderr}" if result.stderr else ""
                return False, output.strip()

            return True, output.strip()

        except subprocess.TimeoutExpired:
            return False, f"Timeout: '{name}' hat länger als {actual_timeout}s gedauert."
        except Exception as e:
            return False, f"Fehler bei Ausführung von '{name}': {e}"

    def clean_workspace(self, name: Optional[str] = None,
                        max_age_seconds: Optional[int] = None) -> Dict[str, int]:
        """Räumt temporäre Workspace-Verzeichnisse auf.

        Entfernt erzeugte Runner-Skripte und temporäre Ausführungsverzeichnisse.

        Args:
            name: Optionaler Tool-Name zur selektiven Bereinigung.
                Wird name angegeben, wird nur das zugehörige Unterverzeichnis
                unter workspace/ aufgeräumt. Bei None wird der gesamte
                Workspace-Ordner aufgeräumt.
            max_age_seconds: Optionales Mindestalter in Sekunden. Nur Dateien,
                deren Modifikationszeitpunkt mindestens max_age_seconds zurückliegt,
                werden gelöscht. Anschließend werden leere Verzeichnisse entfernt.

        Returns:
            Dict mit Anzahl gelöschter Dateien, Ordner und freigegebener Bytes:
            {'files': int, 'dirs': int, 'freed_bytes': int}
        """
        result = {"files": 0, "dirs": 0, "freed_bytes": 0}
        if not self.workspace_dir.exists():
            return result

        target_dir = self.workspace_dir / name.replace("/", "_") if name else self.workspace_dir
        if not target_dir.exists():
            return result

        now = time.time()

        for item in sorted(target_dir.rglob("*"), reverse=True):
            try:
                if item.is_file() or item.is_symlink():
                    mtime = item.stat().st_mtime
                    if max_age_seconds is None or (now - mtime) >= max_age_seconds:
                        size = item.stat().st_size
                        item.unlink()
                        result["files"] += 1
                        result["freed_bytes"] += size
                elif item.is_dir() and item != self.workspace_dir:
                    try:
                        item.rmdir()
                        result["dirs"] += 1
                    except OSError:
                        pass
            except OSError:
                pass

        if name and target_dir.exists() and target_dir != self.workspace_dir:
            try:
                target_dir.rmdir()
                result["dirs"] += 1
            except OSError:
                pass

        return result

    # ------------------------------------------------------------------
    # Erweiterte Operationen
    # ------------------------------------------------------------------

    def absorb(self, file_path: Union[str, Path]) -> Dict:
        """Absorbiert eine Datei in die DB (Transporter: Materialisiert → DB).

        Kleine Dateien: Inhalt direkt in DB.
        Große Dateien: Index in DB + Datei auf Halde.
        """
        file_path = Path(file_path)
        if not file_path.is_file():
            raise FileNotFoundError(
                f"Keine reguläre Datei (fehlt oder ist ein Ordner): {file_path}")

        size = file_path.stat().st_size
        name = file_path.name
        content = ""
        meta = {
            "original_path": str(file_path),
            "original_name": name,
            "size": size,
            "absorbed": True,
            "absorbed_at": self._now(),
        }

        # Text extrahieren (wenn moeglich)
        try:
            if file_path.suffix.lower() in ('.txt', '.md', '.py', '.json', '.csv',
                                             '.yaml', '.yml', '.xml', '.html', '.css',
                                             '.js', '.ts', '.sh', '.bat', '.sql', '.log'):
                content = file_path.read_text(encoding="utf-8", errors="replace")
                meta["mimetype"] = "text/plain"
            else:
                meta["mimetype"] = self._guess_mimetype(file_path.suffix)
        except Exception:
            meta["mimetype"] = "application/octet-stream"

        # Größe entscheidet über Speicherort
        if size > BLOB_THRESHOLD_WARN:
            # Halde: nur Index + Datei kopieren
            blob_hash = self._hash_file(file_path)
            blob_dest = self.blob_dir / f"{blob_hash}{file_path.suffix}"
            shutil.copy2(str(file_path), str(blob_dest))
            meta["blob_path"] = str(blob_dest)
            meta["blob_hash"] = blob_hash
            meta["storage"] = "halde"
        elif size > BLOB_THRESHOLD_DIRECT:
            # In DB als BLOB (über blobs-Tabelle)
            meta["storage"] = "blob"
            blob_hash = self._hash_file(file_path)
            blob_dest = self.blob_dir / f"{blob_hash}{file_path.suffix}"
            shutil.copy2(str(file_path), str(blob_dest))
            meta["blob_path"] = str(blob_dest)
            meta["blob_hash"] = blob_hash
        else:
            # Klein genug: direkt in content (wenn Text) oder blob
            meta["storage"] = "inline"
            if not content:
                blob_hash = self._hash_file(file_path)
                blob_dest = self.blob_dir / f"{blob_hash}{file_path.suffix}"
                shutil.copy2(str(file_path), str(blob_dest))
                meta["blob_path"] = str(blob_dest)
                meta["blob_hash"] = blob_hash

        # Tags aus Dateiendung
        tags = f"datei,{file_path.suffix.lstrip('.')}"

        return self.put(name, content=content, type="document",
                        tags=tags, meta=meta, target="user", pinned=True)

    def materialize(self, name: str, dest: Optional[Path] = None) -> Optional[Path]:
        """Materialisiert einen DB-Eintrag als Datei (Transporter: DB → Datei).

        Args:
            name: Name des Eintrags
            dest: Zielordner (Default: ~/gardener/export/)

        Returns:
            Pfad zur materialisierten Datei oder None
        """
        entry = self.get(name)
        if not entry:
            return None

        dest = dest or self.output_dir
        dest.mkdir(parents=True, exist_ok=True)

        meta = entry.get("meta", {})
        if isinstance(meta, str):
            meta = json.loads(meta)

        # Blob von Halde?
        blob_path = meta.get("blob_path")
        if blob_path and Path(blob_path).exists():
            original_name = self._safe_filename(
                meta.get("original_name") or name, "blob.bin")
            out_path = dest / original_name
            shutil.copy2(blob_path, str(out_path))
            return out_path

        # Text-Content als Datei schreiben
        suffix = meta.get("format", "md")
        filename = self._safe_filename(
            meta.get("filename") or f"{name}.{suffix}", f"export.{suffix}")
        out_path = dest / filename
        out_path.write_text(entry["content"], encoding="utf-8")
        return out_path

    def _iter_files_to_observe(self, directory: Optional[Path] = None) -> Iterator[Tuple[Path, Path]]:
        """Yields (file_path, rel_path) for non-internal, non-excluded files.

        Prunes internal and excluded directory subtrees in-place during traversal
        so that expensive subtrees (e.g. node_modules, .git, or custom excludes)
        are never walked.
        """
        base_dir = Path(directory or self.home)
        if not base_dir.exists():
            return
        for root, dirs, files in os.walk(base_dir):
            rel_root = Path(root).relative_to(base_dir)
            pruned_dirs = []
            for d in sorted(dirs):
                rel_dir = rel_root / d if str(rel_root) != "." else Path(d)
                if not self._is_internal(rel_dir):
                    pruned_dirs.append(d)
            dirs[:] = pruned_dirs

            for f in sorted(files):
                rel_file = rel_root / f if str(rel_root) != "." else Path(f)
                if not self._is_internal(rel_file):
                    file_path = base_dir / rel_file
                    if file_path.is_file():
                        yield file_path, rel_file

    def observe(self, directory: Optional[Path] = None) -> List[Dict]:
        """Beobachtet den Ordner und aktualisiert die DB (Blick aus dem Fenster).

        Scannt den Home-Ordner und erstellt/aktualisiert observed-Einträge.

        Returns:
            Liste der beobachteten Dateien
        """
        observed = []
        max_size = self.config.get("max_file_size", DEFAULT_MAX_FILE_SIZE)

        for file_path, rel in self._iter_files_to_observe(directory):
            # as_posix(): plattformstabile Entry-Namen (Windows-Backslashes
            # würden bei Cross-System-Sync Duplikate statt Updates erzeugen)
            name = f"observed/{rel.as_posix()}"
            content = ""
            size = file_path.stat().st_size

            # Text extrahieren wenn moeglich
            if max_size and size > max_size:
                content = f"[Datei überschreitet Größenlimit: {size} Bytes > {max_size} Bytes]"
            elif file_path.suffix.lower() in ('.txt', '.md', '.py', '.json', '.csv',
                                             '.yaml', '.yml', '.xml', '.html'):
                try:
                    content = file_path.read_text(encoding="utf-8", errors="replace")
                except Exception:
                    content = f"[Datei nicht lesbar: {file_path.suffix}]"
            else:
                content = f"[Binärdatei: {file_path.name}, {size} Bytes]"

            meta = {
                "path": str(file_path),
                "size": size,
                "modified": datetime.fromtimestamp(
                    file_path.stat().st_mtime
                ).isoformat(timespec="seconds"),
                "observed": True,
            }

            entry = self.put(name, content=content, type="observed",
                             tags=f"datei,{file_path.suffix.lstrip('.')}",
                             meta=meta, target="user")
            observed.append(entry)

        return observed

    def sync(self) -> Dict:
        """Führt einen Sync-Zyklus durch: Absorber leeren + Ordner beobachten.

        1. .absorber/ → Dateien absorbieren und aus Ordner entfernen
        2. Rest des Home-Ordners → beobachten (nur Text lesen)
        3. Falls mode='always_absorb' → alles absorbieren

        Returns:
            {"absorbed": int, "observed": int, "mode": str}
        """
        mode = self.config.get("mode", "selective")
        absorbed_count = 0
        observed_count = 0

        # --- 1. Absorber leeren ---
        if self.absorber_dir.exists():
            for file_path in list(self.absorber_dir.rglob("*")):
                if not file_path.is_file():
                    continue
                try:
                    self.absorb(file_path)
                    file_path.unlink()  # Datei verschwindet nach Absorption
                    absorbed_count += 1
                except Exception as e:
                    # Fehler loggen aber weitermachen
                    self.put(f"sync-error/{file_path.name}",
                             content=f"Absorb fehlgeschlagen: {e}",
                             type="memory", tags="error,sync")

        # --- 2. Ordner beobachten oder absorbieren ---
        max_size = self.config.get("max_file_size", DEFAULT_MAX_FILE_SIZE)
        for file_path, rel in self._iter_files_to_observe(self.home):
            if mode == "always_absorb":
                try:
                    self.absorb(file_path)
                    file_path.unlink()
                    absorbed_count += 1
                except Exception:
                    pass
            else:
                # Beobachten (nur Text extrahieren, Datei nicht anfassen)
                name = f"observed/{rel.as_posix()}"
                content = ""
                size = file_path.stat().st_size

                if max_size and size > max_size:
                    content = f"[Datei überschreitet Größenlimit: {size} Bytes > {max_size} Bytes]"
                elif file_path.suffix.lower() in ('.txt', '.md', '.py', '.json', '.csv',
                                                 '.yaml', '.yml', '.xml', '.html'):
                    try:
                        content = file_path.read_text(encoding="utf-8", errors="replace")
                    except Exception:
                        content = f"[Nicht lesbar: {file_path.suffix}]"
                else:
                    content = f"[Binärdatei: {file_path.name}, {size} Bytes]"

                meta = {
                    "path": str(file_path),
                    "size": size,
                    "modified": datetime.fromtimestamp(
                        file_path.stat().st_mtime
                    ).isoformat(timespec="seconds"),
                    "observed": True,
                }

                self.put(name, content=content, type="observed",
                         tags=f"datei,{file_path.suffix.lstrip('.')}",
                         meta=meta, target="user")
                observed_count += 1

        return {"absorbed": absorbed_count, "observed": observed_count, "mode": mode}

    # ------------------------------------------------------------------
    # Task-Komfort (Tasks = Einträge vom Typ 'task' in user.db)
    # ------------------------------------------------------------------

    def tasks(self, status: Optional[str] = None) -> List[Dict]:
        """Listet alle Tasks. Optional nach Status filtern.

        Status-Werte: open, doing, done, blocked, waiting
        """
        sql = "SELECT *, 'user' as source FROM main.everything WHERE type = 'task'"
        params = []

        if status:
            sql += " AND json_extract(meta, '$.status') = ?"
            params.append(status)

        # Semantic priority order (critical > high > normal > low),
        # not alphabetical string order
        sql += """
            ORDER BY CASE json_extract(meta, '$.priority')
                WHEN 'critical' THEN 4
                WHEN 'high' THEN 3
                WHEN 'normal' THEN 2
                WHEN 'low' THEN 1
                ELSE 2
            END DESC, updated DESC
        """
        with self.connection("user") as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_dict(row) for row in rows]

    def task(self, name: str, content: str = "", priority: str = "normal",
             due: Optional[str] = None, tags: str = "") -> Dict:
        """Erstellt oder aktualisiert einen Task.

        Args:
            name: Task-Name (wird zum Key)
            content: Beschreibung
            priority: low, normal, high, critical
            due: Faelligkeitsdatum (ISO)
            tags: Komma-separierte Tags
        """
        meta = {"status": "open", "priority": priority}
        if due:
            meta["due"] = due

        return self.put(name, content=content, type="task",
                        tags=f"task,{tags}" if tags else "task",
                        meta=meta, target="user")

    def task_done(self, name: str) -> Optional[Dict]:
        """Markiert einen Task als erledigt."""
        entry = self.get(name)
        if not entry or entry.get("type") != "task":
            return None
        meta = entry.get("meta", {})
        if isinstance(meta, str):
            meta = json.loads(meta)
        meta["status"] = "done"
        meta["done_at"] = self._now()
        return self.put(name, content=entry["content"], type="task",
                        tags=entry.get("tags", ""), meta=meta, target="user")

    def task_status(self, name: str, status: str) -> Optional[Dict]:
        """Setzt den Status eines Tasks (open, doing, done, blocked, waiting)."""
        entry = self.get(name)
        if not entry or entry.get("type") != "task":
            return None
        meta = entry.get("meta", {})
        if isinstance(meta, str):
            meta = json.loads(meta)
        meta["status"] = status
        return self.put(name, content=entry["content"], type="task",
                        tags=entry.get("tags", ""), meta=meta, target="user")

    # ------------------------------------------------------------------
    # Memory & Lernen (alles in everything, keine Extra-Tabellen)
    # ------------------------------------------------------------------

    def memo(self, text: str, tags: str = "") -> Dict:
        """Schreibt ins Arbeitsgedächtnis (Working Memory).

        Kurzlebige Notizen für die aktuelle Session.
        Werden bei Konsolidierung verdichtet oder vergessen.
        """
        name = f"memo/{self._now().replace(':', '-')}"
        return self.put(name, content=text, type="memory",
                        tags=f"working,{tags}" if tags else "working",
                        meta={"weight": 0.5, "accessed": 0,
                              "session": self._now()[:10]},
                        target="user")

    def lesson(self, title: str, content: str = "",
               severity: str = "medium", tags: str = "") -> Dict:
        """Speichert eine Lektion (Best Practice / Lesson Learned).

        Lessons haben hohes Gewicht und verfallen langsamer.
        severity: low, medium, high, critical
        """
        weight_map = {"low": 0.5, "medium": 0.7, "high": 0.9, "critical": 1.0}
        name = f"lesson/{title.lower().replace(' ', '-')[:50]}"
        return self.put(name, content=content or title, type="lesson",
                        tags=f"lesson,{severity},{tags}" if tags else f"lesson,{severity}",
                        meta={"weight": weight_map.get(severity, 0.7),
                              "severity": severity, "accessed": 0,
                              "decay_rate": 0.99},  # Lessons verfallen langsam
                        target="user")

    def session_end(self, summary: str) -> Dict:
        """Speichert einen Session-Bericht (Episodisches Gedächtnis).

        Format empfohlen: "THEMA: Was. ERLEDIGT: Was. NAECHSTE: Was."
        """
        name = f"session/{self._now()[:10]}"
        return self.put(name, content=summary, type="session",
                        tags="session,episodisch",
                        meta={"weight": 0.8, "accessed": 0,
                              "decay_rate": 0.97},
                        target="user")

    def recall(self, query: str, limit: int = 5,
               include_observed: bool = False) -> List[Dict]:
        """Erinnert sich -- sucht in Memory, Lessons und Sessions (und optional Observed).

        Wie find(), aber auf Gedächtnis-Typen beschränkt und
        erhöht das Gewicht abgerufener Einträge (Boost).

        Bei Mehrwort-Suchanfragen (z. B. 'Registry Mitgliedschaft') wird zunächst
        eine exakte FTS5-Suche ausgeführt. Führt diese zu 0 Treffern, erfolgt
        automatisch ein Fallback auf eine OR-Verknüpfung der Einzelbegriffe mit
        FTS5-BM25-Ranking (Treffer mit allen/mehreren Begriffen stehen höher),
        gefolgt von einem LIKE-Fallback.
        """
        if not query or not query.strip():
            return []

        results = []
        query_limit = -1 if self.supersessions else limit
        target_types = (
            ("memory", "lesson", "session", "observed")
            if include_observed
            else ("memory", "lesson", "session")
        )
        placeholders = ",".join("?" for _ in target_types)

        with self.connection("user") as conn:
            sql_fts = f"""
                SELECT e.*, fts.rank AS rank, 'user' as source
                FROM main.everything e
                JOIN main.everything_fts fts ON e.id = fts.rowid
                WHERE everything_fts MATCH ? AND e.type IN ({placeholders})
                ORDER BY rank LIMIT ?
            """

            # 1. Exakte / Standard-FTS5-Suche
            try:
                rows = conn.execute(sql_fts, [query, *target_types, query_limit]).fetchall()
                for row in rows:
                    results.append(self._row_to_dict(row))
            except Exception:
                results = []

            # 1b. Abgesicherte Operator-Query: Falls Operatoren (AND, OR, NOT) enthalten sind
            if not results:
                safe_op_query = self._build_fts_safe_operator_query(query)
                if safe_op_query and safe_op_query != query:
                    try:
                        rows = conn.execute(sql_fts, [safe_op_query, *target_types, query_limit]).fetchall()
                        for row in rows:
                            results.append(self._row_to_dict(row))
                    except Exception:
                        results = []

            # 1c. Abgesicherte AND-Query: Falls Roh-Query fehlschlug oder keine Treffer ergab
            if not results:
                and_query = self._build_fts_and_query(query)
                if and_query and and_query != query:
                    try:
                        rows = conn.execute(sql_fts, [and_query, *target_types, query_limit]).fetchall()
                        for row in rows:
                            results.append(self._row_to_dict(row))
                    except Exception:
                        results = []

            # 2. Mehrwort-Fallback: Wenn 0 Treffer und Mehrwort-Query, OR-Verknüpfung in FTS5
            if not results:
                or_query = self._build_fts_or_query(query)
                if or_query:
                    try:
                        rows = conn.execute(sql_fts, [or_query, *target_types, query_limit]).fetchall()
                        for row in rows:
                            results.append(self._row_to_dict(row))
                    except Exception:
                        results = []

            # 3. Fallback auf LIKE-Suche, falls FTS (auch OR) fehlschlug oder 0 Treffer ergab
            if not results:
                try:
                    sql_like = f"""
                        SELECT e.*, 'user' as source
                        FROM main.everything e
                        WHERE (e.name LIKE ? OR e.content LIKE ? OR e.tags LIKE ?)
                          AND e.type IN ({placeholders})
                        LIMIT ?
                    """
                    like = f"%{query}%"
                    rows = conn.execute(sql_like, [like, like, like, *target_types, query_limit]).fetchall()
                    for row in rows:
                        results.append(self._row_to_dict(row))
                except Exception:
                    results = []

                tokens = [t.strip() for t in query.split() if t.strip()]
                if not results and len(tokens) > 1:
                    conditions = []
                    params = []
                    for t in tokens:
                        like_p = f"%{t}%"
                        conditions.append("(e.name LIKE ? OR e.content LIKE ? OR e.tags LIKE ?)")
                        params.extend([like_p, like_p, like_p])
                    sql_tokens = f"""
                        SELECT e.*, 'user' as source
                        FROM main.everything e
                        WHERE ({' OR '.join(conditions)}) AND e.type IN ({placeholders})
                        LIMIT ?
                    """
                    params.extend(target_types)
                    params.append(query_limit)
                    try:
                        rows = conn.execute(sql_tokens, params).fetchall()
                        for row in rows:
                            results.append(self._row_to_dict(row))
                    except Exception:
                        pass

            # Deduplizieren nach id
            seen = set()
            unique_results = []
            for r in results:
                rid = r.get("id")
                if rid not in seen:
                    seen.add(rid)
                    unique_results.append(r)
            results = unique_results

            # Nach Gewicht sortieren (höchstes Gewicht zuerst)
            results.sort(key=lambda x: x.get("meta", {}).get("weight", 0.5), reverse=True)
            self._annotate_hits(results)
            if self.supersessions:
                results.sort(key=lambda x: (-x.get("pinned", 0), bool(x.get("superseded"))))
            final_results = results[:limit]

            # Boost: Gewicht erhöhen bei tatsächlichem Abruf (nur für Gedächtnis-Typen)
            for item in final_results:
                if item.get("type") in ("memory", "lesson", "session"):
                    self._boost(conn, item["id"])
            conn.commit()

        return final_results

    def consolidate(self) -> Dict:
        """Konsolidiert das Gedächtnis (= Schlaf).

        1. Decay: Gewicht aller Einträge reduzieren
        2. Forget: Einträge unter Schwellenwert deaktivieren
        3. Stats zurückgeben

        Einfacher als BACHs 6-Stufen-Pipeline, aber gleicher Effekt:
        Wichtiges bleibt, Unwichtiges verblasst.
        """
        now = self._now()
        stats = {"decayed": 0, "forgotten": 0, "kept": 0}

        with self.connection("user") as conn:
            # Alle Memory-artigen Einträge mit Gewicht.
            # Gepinnte Einträge sind von Decay und Forget ausgenommen.
            rows = conn.execute("""
                SELECT id, name, type, meta FROM main.everything
                WHERE type IN ('memory', 'lesson', 'session')
                  AND pinned = 0
            """).fetchall()

            for row in rows:
                meta = row["meta"]
                if isinstance(meta, str):
                    try:
                        meta = json.loads(meta)
                    except (json.JSONDecodeError, TypeError):
                        meta = {}

                weight = meta.get("weight", 0.5)
                decay_rate = meta.get("decay_rate", 0.95)

                # Decay anwenden
                new_weight = weight * decay_rate
                meta["weight"] = round(new_weight, 4)
                meta["last_decay"] = now

                if new_weight < 0.05:
                    # Vergessen: Eintrag löschen (unter Schwelle)
                    conn.execute("DELETE FROM main.everything WHERE id = ?", (row["id"],))
                    stats["forgotten"] += 1
                else:
                    # Gewicht aktualisieren
                    conn.execute(
                        "UPDATE main.everything SET meta = ? WHERE id = ?",
                        (json.dumps(meta, ensure_ascii=False), row["id"])
                    )
                    if new_weight < weight:
                        stats["decayed"] += 1
                    else:
                        stats["kept"] += 1

            conn.commit()
        return stats

    def _boost(self, conn: sqlite3.Connection, entry_id: int, amount: float = 0.1):
        """Erhoeht das Gewicht eines Eintrags (Boost bei Abruf)."""
        row = conn.execute(
            "SELECT meta FROM main.everything WHERE id = ?", (entry_id,)
        ).fetchone()
        if not row:
            return

        meta = row["meta"]
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except (json.JSONDecodeError, TypeError):
                meta = {}

        weight = min(1.0, meta.get("weight", 0.5) + amount)
        accessed = meta.get("accessed", 0) + 1
        meta["weight"] = round(weight, 4)
        meta["accessed"] = accessed
        meta["last_accessed"] = self._now()

        conn.execute(
            "UPDATE main.everything SET meta = ? WHERE id = ?",
            (json.dumps(meta, ensure_ascii=False), entry_id)
        )

    # ------------------------------------------------------------------
    # Status
    # ------------------------------------------------------------------

    def delete(self, name: str) -> bool:
        """Löscht einen Eintrag aus der DB.

        Sucht in user.db, dann in system.db.
        Returns: True wenn gelöscht, False wenn nicht gefunden.
        """
        for target in ("user", "system"):
            with self.connection(target) as conn:
                row = conn.execute(
                    "SELECT id FROM main.everything WHERE name = ?", (name,)
                ).fetchone()
                if row:
                    conn.execute("DELETE FROM main.everything WHERE id = ?", (row["id"],))
                    conn.commit()
                    return True
        return False

    def pin(self, name: str) -> bool:
        """Pinnt einen Eintrag an (schützt vor Decay/Vergessen in consolidate() und sortiert in find() nach oben).

        Sucht in user.db, dann in system.db.
        Returns: True wenn erfolgreich gepinnt, False wenn nicht gefunden.
        """
        return self._set_pinned(name, True)

    def unpin(self, name: str) -> bool:
        """Entfernt die Pinnadel eines Eintrags.

        Sucht in user.db, dann in system.db.
        Returns: True wenn erfolgreich entpinnt, False wenn nicht gefunden.
        """
        return self._set_pinned(name, False)

    def _set_pinned(self, name: str, pinned: bool) -> bool:
        """Setzt den Pinned-Status eines Eintrags in user.db oder system.db."""
        now = self._now()
        for target in ("user", "system"):
            with self.connection(target) as conn:
                row = conn.execute(
                    "SELECT id FROM main.everything WHERE name = ?", (name,)
                ).fetchone()
                if row:
                    conn.execute(
                        "UPDATE main.everything SET pinned = ?, updated = ? WHERE id = ?",
                        (1 if pinned else 0, now, row["id"]),
                    )
                    conn.commit()
                    return True
        return False

    def list(self, type: Optional[Union[str, List[str]]] = None, limit: int = 50,
             pinned: Optional[bool] = None) -> List[Dict]:
        """Listet alle Einträge. Optional nach Typ (einzeln, 'a,b' oder Liste) oder Pinned-Status filtern.

        Ohne Suchbegriff -- einfach alles zeigen.
        """
        results = []

        with self.connection("user") as conn:
            for db_prefix, db_label in [("main", "user"), ("other", "system")]:
                sql = f"SELECT *, '{db_label}' as source FROM {db_prefix}.everything"
                conditions = []
                params = []

                type_sql, type_params = self._type_filter(type, column="type")
                if type_sql:
                    conditions.append(type_sql)
                    params.extend(type_params)
                if pinned is not None:
                    conditions.append("pinned = ?")
                    params.append(1 if pinned else 0)

                if conditions:
                    sql += " WHERE " + " AND ".join(conditions)

                sql += " ORDER BY updated DESC LIMIT ?"
                params.append(limit)

                rows = conn.execute(sql, params).fetchall()
                for row in rows:
                    results.append(self._row_to_dict(row))

        return results[:limit]

    def status(self) -> Dict:
        """Gibt den Status des Systems zurück."""
        info = {
            "home": str(self.home),
            "data_dir": str(self.data_dir),
            "system_db": str(self.system_db_path),
            "user_db": str(self.user_db_path),
        }

        # Counts
        with self.connection("user") as conn:
            pinned_count = 0
            for db_prefix, db_label in [("main", "user"), ("other", "system")]:
                count = conn.execute(
                    f"SELECT COUNT(*) FROM {db_prefix}.everything"
                ).fetchone()[0]
                info[f"{db_label}_entries"] = count

                p_count = conn.execute(
                    f"SELECT COUNT(*) FROM {db_prefix}.everything WHERE pinned = 1"
                ).fetchone()[0]
                pinned_count += p_count

                # Nach Typ
                rows = conn.execute(
                    f"SELECT type, COUNT(*) as cnt FROM {db_prefix}.everything GROUP BY type"
                ).fetchall()
                info[f"{db_label}_types"] = {row["type"]: row["cnt"] for row in rows}
            info["pinned_entries"] = pinned_count

        # Blob-Halde
        blob_count = len(list(self.blob_dir.glob("*")))
        blob_size = sum(f.stat().st_size for f in self.blob_dir.glob("*") if f.is_file())
        info["blobs"] = {"count": blob_count, "size_mb": round(blob_size / 1_000_000, 1)}

        # Workspace
        ws_files = [f for f in self.workspace_dir.rglob("*") if f.is_file()] if self.workspace_dir.exists() else []
        ws_size = sum(f.stat().st_size for f in ws_files)
        info["workspace"] = {"files": len(ws_files), "size_mb": round(ws_size / 1_000_000, 1)}

        return info

    # ------------------------------------------------------------------
    # Config
    # ------------------------------------------------------------------

    def _load_config(self) -> Dict:
        """Laedt config.json aus dem Home-Ordner."""
        config_path = self.home / "config.json"
        if config_path.exists():
            try:
                return json.loads(config_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                pass

        # Default-Config erstellen
        default = {
            "mode": "selective",
            "_modes": {
                "selective": "Nur .absorber/ wird absorbiert (Default)",
                "always_absorb": "Alles im Home-Ordner wird absorbiert",
                "observe_only": "Nichts absorbieren, nur beobachten"
            },
            "run_timeout": 60,
            "exclude_patterns": [],
            "max_file_size": 10_000_000
        }
        config_path.write_text(
            json.dumps(default, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return default

    def _save_config(self) -> None:
        """Schreibt self.config zurueck nach config.json im Home-Ordner."""
        config_path = self.home / "config.json"
        config_path.write_text(
            json.dumps(self.config, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

    # ------------------------------------------------------------------
    # Cross-Source federated index (observe-sources)
    # ------------------------------------------------------------------
    #
    # Read-only adapters (siehe sources.py) die Text aus fremden
    # Wissensquellen in die eigene FTS-Suche einspeisen -- foederiert,
    # nicht absorbiert: Originale bleiben, wo sie sind, es wird nur
    # indexiert. Konfiguration liegt in config.json unter
    # "observe_sources" (source_id -> {kind, ...}); Scan-Fortschritt
    # (fuer inkrementelles Tailing grosser JSONL-Transkripte) liegt in
    # einer separaten Laufzeitdatei in data_dir, nicht in der DB.

    # ------------------------------------------------------------------
    # Cloud credential alert
    # ------------------------------------------------------------------

    @staticmethod
    def _is_cloud_path(path) -> bool:
        """True if `path` lies inside the cloud-synced root."""
        if not path:
            return False
        try:
            Path(path).resolve().relative_to(CLOUD_ALERT_ROOT.resolve())
            return True
        except (ValueError, OSError):
            return False

    @staticmethod
    def record_cloud_alerts(findings) -> int:
        """Appends new (path, family) findings to the alert file.

        `findings` is an iterable of (source_path, families). Only the path
        and the family name are ever written -- never the value and never
        the surrounding text, because the alert file itself lives in the
        cloud folder it is warning about.

        Idempotent: a finding already listed is not appended again, so a
        nightly refresh does not grow the file without new information.
        Returns the number of newly written lines.
        """
        pairs = sorted({(str(p), f) for p, fams in findings for f in fams})
        if not pairs:
            return 0

        path = CLOUD_ALERT_FILE
        try:
            existing = path.read_text(encoding="utf-8") if path.exists() else ""
        except OSError:
            existing = ""

        new = [(p, f) for p, f in pairs if f"`{p}` | {f}" not in existing]
        if not new:
            return 0

        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8") as fh:
                if not existing:
                    fh.write(
                        "# SICHERHEITSBEFUND: Token-Signatur in "
                        "Cloud-Dokument\n\n"
                        "Zugangsdaten gehoeren nicht in einen Cloud-Ordner. "
                        "Jede Zeile ist ein Fund beim Indizieren.\n"
                        "Es wird **nur der Fundort und die Muster-Familie** "
                        "notiert -- nie der Wert, nie der umgebende Text.\n\n"
                        "| Datum | Quellpfad | Muster-Familie |\n"
                        "|---|---|---|\n")
                stamp = datetime.now().isoformat(timespec="seconds")
                for p, f in new:
                    fh.write(f"| {stamp} | `{p}` | {f} |\n")
        except OSError:
            return 0
        return len(new)

    def _observe_source_state_path(self) -> Path:
        return self.data_dir / "observe_sources_state.json"

    def _load_observe_source_state(self) -> Dict:
        path = self._observe_source_state_path()
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                pass
        return {}

    def _save_observe_source_state(self, state: Dict) -> None:
        path = self._observe_source_state_path()
        path.write_text(
            json.dumps(state, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    def observe_source_add(self, source_id: str, kind: str, **params) -> Dict:
        """Registriert eine neue observe-source (nur Konfiguration, kein Scan).

        Args:
            source_id: eindeutiger Schluessel (wird auch Namenspraefix
                der Eintraege: 'observed/<source_id>/...')
            kind: einer von sources.VALID_KINDS (markdown_dir,
                remember_files, sqlite_table, agent_transcripts)
            **params: kind-spezifische Konfiguration (path, glob,
                patterns, db_path, table, columns, format, ...) --
                siehe sources.py Modul-Docstring.
        """
        import sources
        if kind not in sources.VALID_KINDS:
            raise ValueError(
                f"Unbekannte observe-source kind: {kind!r} "
                f"(gueltig: {', '.join(sources.VALID_KINDS)})"
            )
        entry = {"kind": kind, "enabled": True, **params}
        self.config.setdefault("observe_sources", {})[source_id] = entry
        self._save_config()
        return entry

    def observe_source_remove(self, source_id: str) -> bool:
        """Entfernt eine observe-source-Konfiguration (Config, nicht die
        bereits indexierten Eintraege -- die bleiben bis delete()/consolidate()).
        """
        sources_cfg = self.config.get("observe_sources", {})
        if source_id not in sources_cfg:
            return False
        del sources_cfg[source_id]
        self._save_config()

        state = self._load_observe_source_state()
        if source_id in state:
            del state[source_id]
            self._save_observe_source_state(state)
        return True

    def observe_source_list(self) -> Dict:
        """Gibt die konfigurierten observe-sources zurueck (source_id -> config)."""
        return dict(self.config.get("observe_sources", {}))

    def observe_sources(self, source_id: Optional[str] = None) -> Dict:
        """Fuehrt die konfigurierten observe-source-Adapter aus (foederierte
        Cross-Source-Indexierung). Rein lesend gegenueber den Quellen: nur
        der eigene FTS-Index wird aktualisiert, Originale werden nie
        veraendert, verschoben oder geloescht.

        Args:
            source_id: nur diese eine Quelle aktualisieren (Default: alle)

        Returns:
            {source_id: {"kind": ..., "indexed": n, "skipped": n}} bzw.
            {"error": ...} pro Quelle bei Fehlern. Eine fehlkonfigurierte
            sqlite_table-Quelle (fehlende DB/Tabelle/View/Spalte) landet seit
            T-20260926-127399982 hier als klarer Grund (z.B. "table-missing:
            'foo'"), nicht mehr stillschweigend als indexed=0 -- siehe
            sources.SourceConfigError. Eine echt leere Tabelle bleibt davon
            unterschieden: sie liefert weiterhin regulaer indexed=0.
        """
        import sources

        configs = self.config.get("observe_sources", {})
        if source_id is not None:
            if source_id not in configs:
                return {"error": f"Unbekannte observe-source: {source_id}"}
            configs = {source_id: configs[source_id]}

        all_state = self._load_observe_source_state()
        stats: Dict[str, Dict] = {}

        for sid, cfg in configs.items():
            if not cfg.get("enabled", True):
                stats[sid] = {"skipped_disabled": True}
                continue

            kind = cfg.get("kind")
            file_state = all_state.setdefault(sid, {})
            indexed = 0
            skipped = 0
            # One connection for the whole source instead of three per item
            # (get + put's own + put's return-get). Each of those opened a
            # connection, ATTACHed the sibling DB and committed, which caps
            # throughput at ~20 items/s -- and a full agent-transcript
            # archive is six figures of items. Same upsert as put(), same
            # FTS (maintained by AFTER INSERT/UPDATE triggers), just batched.
            #
            # Looking the existing entry up in main (user.db) alone -- rather
            # than main-then-other, as get() does -- is safe here: an observed
            # entry is always written with target='user', so it can only ever
            # live in user.db.
            cloud_findings = []
            with self.connection("user") as conn:
                try:
                    for item in sources.scan(sid, cfg, state=file_state):
                        if item.redacted:
                            src = (item.meta.get("source_ref") or {}).get("path")
                            if self._is_cloud_path(src):
                                cloud_findings.append((src, item.redacted))
                        row = conn.execute(
                            "SELECT id, meta FROM main.everything WHERE name = ?",
                            (item.name,)).fetchone()
                        if row is not None:
                            try:
                                prev_meta = json.loads(row["meta"] or "{}")
                            except (json.JSONDecodeError, TypeError):
                                prev_meta = {}
                            if prev_meta.get("source_fingerprint") == item.fingerprint:
                                skipped += 1
                                continue

                        meta = dict(item.meta)
                        meta.update({
                            "source_id": sid,
                            "source_kind": kind,
                            "source_fingerprint": item.fingerprint,
                            "observed": True,
                        })
                        meta_json = json.dumps(meta, ensure_ascii=False)
                        now = self._now()
                        if row is not None:
                            conn.execute("""
                                UPDATE main.everything
                                SET content = ?, type = ?, tags = ?, meta = ?,
                                    pinned = ?, updated = ?
                                WHERE name = ?
                            """, (item.content, "observed", item.tags, meta_json,
                                  0, now, item.name))
                        else:
                            conn.execute("""
                                INSERT INTO main.everything
                                    (name, content, type, tags, meta, pinned,
                                     created, updated)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """, (item.name, item.content, "observed", item.tags,
                                  meta_json, 0, now, now))
                        indexed += 1
                        # Bounded transactions: a crash mid-scan keeps what was
                        # already committed, and the offset state is only saved
                        # after the source finishes, so the rest is simply
                        # re-read next time.
                        if indexed % 2000 == 0:
                            conn.commit()
                    conn.commit()
                    stats[sid] = {"kind": kind, "indexed": indexed, "skipped": skipped}
                    if cloud_findings:
                        written = self.record_cloud_alerts(cloud_findings)
                        stats[sid]["cloud_alerts"] = len(cloud_findings)
                        stats[sid]["cloud_alerts_new"] = written
                        # Console warning: this is a security finding, not a
                        # statistic. stderr so it stays visible even when a
                        # sync run's stdout is piped into a log.
                        print(f"WARNUNG [{sid}]: Token-Signatur in "
                              f"{len(cloud_findings)} Cloud-Dokument(en) gefunden "
                              f"-- {written} neu in {CLOUD_ALERT_FILE}",
                              file=sys.stderr)
                except Exception as e:
                    # Eine kaputte Quellen-Konfiguration darf den Refresh der
                    # anderen Quellen nicht abreissen (gleiches Prinzip wie
                    # sync()'s Fehlerbehandlung pro Datei).
                    with suppress(sqlite3.Error):
                        # Keep what was already scanned; the per-file offset
                        # state only advances for files that finished, so the
                        # unread remainder is picked up on the next refresh.
                        conn.commit()
                    stats[sid] = {
                        "error": f"{e.__class__.__name__}: {e}",
                        "indexed": indexed, "skipped": skipped,
                    }
                    # Printed here (not only returned in stats), so a
                    # misconfigured source (missing DB/table/column,
                    # T-20260926-127399982) is visible even to callers that
                    # never inspect the returned dict -- same reasoning as
                    # the cloud_findings warning above.
                    print(f"WARNUNG [{sid}]: {e.__class__.__name__}: {e}",
                          file=sys.stderr)

        self._save_observe_source_state(all_state)
        return stats

    # ------------------------------------------------------------------
    # Hilfsfunktionen
    # ------------------------------------------------------------------

    def _is_internal(self, rel: Union[str, Path, None] = None,
                     extra_excludes: Optional[List[str]] = None) -> bool:
        """True if a path relative to home points into an internal runtime dir,
        is an internal top-level file (config.json), or matches configured excludes.

        Shared skip logic for observe() and sync(). Compares whole path
        segments, not string prefixes — sibling names like
        '.absorber-notes.txt' are NOT skipped.
        """
        if rel is None and isinstance(self, (str, Path)):
            rel_path = str(self)
            cfg_excludes = []
        else:
            rel_path = str(rel)
            cfg_excludes = (
                self.config.get("exclude_patterns", [])
                if hasattr(self, "config") and isinstance(self.config, dict)
                else []
            )

        parts = rel_path.replace("\\", "/").split("/")
        if any(p.lower() in INTERNAL_SKIP_PREFIXES for p in parts):
            return True
        if len(parts) == 1 and parts[0] in INTERNAL_SKIP_FILES:
            return True
        # Credential-bearing filenames (.npmrc, *.pem, auth.json, ...)
        if bool(_is_excluded_path and _is_excluded_path(rel_path)):
            return True

        patterns = []
        if cfg_excludes and isinstance(cfg_excludes, (list, tuple)):
            patterns.extend(cfg_excludes)
        if extra_excludes and isinstance(extra_excludes, (list, tuple)):
            patterns.extend(extra_excludes)

        if patterns:
            rel_posix = rel_path.replace("\\", "/")
            for pat in patterns:
                pat_clean = pat.rstrip("/*")
                if (fnmatch.fnmatch(rel_posix, pat) or
                    fnmatch.fnmatch(parts[-1], pat) or
                    any(fnmatch.fnmatch(p, pat) for p in parts) or
                    (pat_clean and (
                        fnmatch.fnmatch(rel_posix, pat_clean) or
                        fnmatch.fnmatch(parts[-1], pat_clean) or
                        any(fnmatch.fnmatch(p, pat_clean) for p in parts)
                    ))):
                    return True

        return False

    @staticmethod
    def _safe_filename(raw, fallback: str) -> str:
        """Reduziert einen Dateinamen aus meta-Daten auf seinen Basisnamen.

        meta-JSON ist über put() frei setzbar und damit nicht vertrauenswürdig:
        absolute Pfade, '..' und Laufwerksangaben würden materialize() sonst
        außerhalb des Zielordners schreiben lassen (Path Traversal).
        """
        name = str(raw).replace("\\", "/").rsplit("/", 1)[-1]
        name = name.rsplit(":", 1)[-1].strip()
        if name in ("", ".", ".."):
            return fallback
        return name

    def _row_to_dict(self, row: sqlite3.Row) -> Dict:
        """Konvertiert eine DB-Row in ein Dict."""
        d = dict(row)
        # meta als JSON parsen
        if "meta" in d and isinstance(d["meta"], str):
            try:
                d["meta"] = json.loads(d["meta"])
            except (json.JSONDecodeError, TypeError):
                d["meta"] = {}
        return d

    def _extract_code(self, content: str) -> Optional[str]:
        """Extrahiert den ersten ```python Code-Block aus Markdown."""
        pattern = r'```python\s*\n(.*?)```'
        match = re.search(pattern, content, re.DOTALL)
        if match:
            return match.group(1).strip()
        return None

    def _build_runner(self, code: str, input_data: Dict) -> str:
        """Baut ein ausführbares Runner-Script."""
        input_json = json.dumps(input_data, ensure_ascii=False)
        return f'''# -*- coding: utf-8 -*-
# Auto-generated Gardener Runner
import json
import sys

payload = input = json.loads({repr(input_json)})

{code}

if 'execute' in dir():
    result = execute(payload)
    if result is not None:
        print(json.dumps(result, ensure_ascii=False, indent=2))
'''

    def _hash_file(self, file_path: Path) -> str:
        """Berechnet SHA256 einer Datei."""
        h = hashlib.sha256()
        with open(file_path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                h.update(chunk)
        return h.hexdigest()[:16]

    def _guess_mimetype(self, suffix: str) -> str:
        """Einfache Mimetype-Erkennung."""
        types = {
            '.pdf': 'application/pdf',
            '.doc': 'application/msword',
            '.docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
            '.xls': 'application/vnd.ms-excel',
            '.xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            '.png': 'image/png',
            '.jpg': 'image/jpeg',
            '.jpeg': 'image/jpeg',
            '.gif': 'image/gif',
            '.mp4': 'video/mp4',
            '.mp3': 'audio/mpeg',
            '.zip': 'application/zip',
        }
        return types.get(suffix.lower(), 'application/octet-stream')


# ---------------------------------------------------------------------------
# CLI (minimal)
# ---------------------------------------------------------------------------

def _parse_find_args(args: List[str]):
    """Trennt Optionen von Suchwörtern für `gardener find`.

    Das CLI kommt ohne argparse aus; ohne diese Trennung landete '--source'
    schlicht im Suchstring. Unterstützt '--flag wert' und '--flag=wert' sowie
    boolesche Flags wie '--pinned'; alles ohne führende '--' gilt als Suchwort.

    Returns:
        (opts, words, error) -- error ist None, wenn alles verstanden wurde
    """
    opts = {"source": None, "refresh-source": None, "type": None, "limit": 20, "pinned": None}
    words: List[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--"):
            if arg == "--pinned":
                opts["pinned"] = True
                i += 1
                continue
            if arg in ("--no-pinned", "--unpinned"):
                opts["pinned"] = False
                i += 1
                continue
            if "=" in arg:
                key, value = arg[2:].split("=", 1)
                step = 1
            else:
                key, value, step = arg[2:], None, 2
                if i + 1 < len(args):
                    value = args[i + 1]
            if key not in opts:
                return opts, words, f"Unbekannte Option: {arg}"
            if key == "pinned":
                if value is None or value == "":
                    opts["pinned"] = True
                else:
                    opts["pinned"] = value.strip().lower() in ("1", "true", "yes", "ja")
                i += step
                continue
            if value is None or value == "":
                return opts, words, f"Option --{key} braucht einen Wert."
            if key == "limit":
                try:
                    opts["limit"] = int(value)
                except ValueError:
                    return opts, words, f"Ungültiger Wert für --limit: {value}"
                if opts["limit"] < 1:
                    return opts, words, "--limit muss mindestens 1 sein."
            else:
                opts[key] = value
            i += step
        else:
            words.append(arg)
            i += 1
    return opts, words, None


def main():
    """Minimales CLI für Gardener."""
    from i18n import t
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    if len(sys.argv) > 1 and sys.argv[1] == "sleep":
        import argparse

        from sleep_union import sleep

        parser = argparse.ArgumentParser(prog="gardener sleep", description=t("cmd.sleep"))
        parser.add_argument("--db", required=True, help=t("sleep.db"))
        parser.add_argument("--agent", help=t("sleep.agent"))
        parser.add_argument("--if-due", action="store_true", help=t("sleep.if_due"))
        parser.add_argument("--dry-run", action="store_true", help=t("sleep.dry_run"))
        parser.add_argument("--no-decay", action="store_true", help=t("sleep.no_decay"))
        parser.add_argument("--report", help=t("sleep.report"))
        args = parser.parse_args(sys.argv[2:])
        try:
            outcome = sleep(args.db, agent=args.agent, if_due=args.if_due,
                            dry_run=args.dry_run, decay=not args.no_decay, report=args.report)
        except (OSError, ValueError, sqlite3.Error) as exc:
            parser.exit(1, f"{t('sleep.error')}: {exc}\n")
        for agent_id, item in outcome["agents"].items():
            skipped = item["uebersprungen"]
            if isinstance(skipped, str):
                skipped = [skipped]
            if skipped:
                print(f"{agent_id}: {t('sleep.skipped')} ({', '.join(skipped)})")
            else:
                print(f"{agent_id}: TTL {item['ttl_gesetzt']}, {t('sleep.deactivated')} "
                      f"{item['deaktiviert']}, {t('sleep.decayed')} "
                      f"{item['facts_decayed']}/{item['lessons_decayed']}")
        return

    af = Gardener()

    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help", "help"):
        print(t("help.title"))
        print()
        s = af.status()
        print(f"  {t('help.home')}:      {s['home']}")
        print(f"  {t('help.data')}:     {s['data_dir']}")
        print(f"  {t('help.system_db')}: {s['system_entries']} {t('help.entries')}")
        print(f"  {t('help.user_db')}:   {s['user_entries']} {t('help.entries')}")
        print(f"  {t('help.pinned')}:    {s['pinned_entries']} {t('help.entries')}")
        print(f"  {t('help.heap')}:     {s['blobs']['count']} {t('help.files')} ({s['blobs']['size_mb']} MB)")
        print(f"  {t('help.workspace')}: {s['workspace']['files']} {t('help.files')} ({s['workspace']['size_mb']} MB)")
        print()
        print(t("help.commands"))
        commands = [
            ("gardener find <query> [--pinned]", "cmd.find"),
            ("gardener gui [--port N] [--no-browser]", "cmd.gui"),
            ("gardener get <name>", "cmd.get"),
            ("gardener put <name> <text>", "cmd.put"),
            ("gardener run <name>", "cmd.run"),
            ("gardener absorb <datei>", "cmd.absorb"),
            ("gardener materialize <name>", "cmd.materialize"),
            ("gardener sync", "cmd.sync"),
            ("gardener observe", "cmd.observe"),
            ("gardener observe-source add <id> <kind> [k=v...]", "cmd.observe_source_add"),
            ("gardener observe-source list", "cmd.observe_source_list"),
            ("gardener observe-source remove <id>", "cmd.observe_source_remove"),
            ("gardener observe-source refresh [id]", "cmd.observe_source_refresh"),
            ("gardener memo <text>", "cmd.memo"),
            ("gardener lesson <titel> [text]", "cmd.lesson"),
            ("gardener recall <query>", "cmd.recall"),
            ("gardener consolidate", "cmd.consolidate"),
            ("gardener sleep --db <path> [options]", "cmd.sleep"),
            ("gardener session-end <text>", "cmd.session_end"),
            ("gardener tasks [status]", "cmd.tasks"),
            ("gardener task <name> [text]", "cmd.task"),
            ("gardener done <name>", "cmd.done"),
            ("gardener list [typ] [--pinned]", "cmd.list"),
            ("gardener pin <name>", "cmd.pin"),
            ("gardener unpin <name>", "cmd.unpin"),
            ("gardener delete <name>", "cmd.delete"),
            ("gardener status", "cmd.status"),
            ("gardener clean-workspace [name]", "cmd.clean_workspace"),
        ]
        for usage, label_key in commands:
            print(f"  {usage:<32} {t(label_key)}")
        print()
        print(f"  {t('help.find_filters')}")
        for flag, label_key in [
            ("--pinned", "help.find_pinned"),
            ("--source <id>[,<id>]", "help.find_source"),
            ("--refresh-source <id>[,<id>]", "help.find_refresh_source"),
            ("--type <typ>", "help.find_type"),
            ("--limit <n>", "help.find_limit"),
        ]:
            print(f"    {flag:<22} {t(label_key)}")
        print(f"    {t('help.find_listing')}")
        print(f"    {t('help.find_legacy')}")
        return

    cmd = sys.argv[1]

    if cmd == "find":
        opts, words, err = _parse_find_args(sys.argv[2:])
        if err:
            print(f"  {err}")
            print("  Nutzung: gardener find [--pinned] [--source <id>[,<id>]] [--type <typ>] "
                  "[--limit <n>] <query>")
            return
        query = " ".join(words)
        if not query and not opts["source"]:
            print("  Nutzung: gardener find [--pinned] [--source <id>[,<id>]] [--type <typ>] "
                  "[--limit <n>] <query>")
            print("  Ohne Suchbegriff braucht es mindestens --source "
                  "(dann wird die Quelle aufgelistet).")
            return

        if opts["refresh-source"]:
            for source_id in opts["refresh-source"].split(","):
                source_id = source_id.strip()
                if not source_id:
                    continue
                refreshed = af.observe_sources(source_id)
                if "error" in refreshed:
                    print(f"  [FEHLER] Refresh {source_id}: {refreshed['error']}")
                    return
                details = refreshed.get(source_id, {})
                if "error" in details:
                    print(f"  [FEHLER] Refresh {source_id}: {details['error']}")
                    return
                print(
                    f"  [REFRESH] {source_id}: "
                    f"{details.get('indexed', 0)} indexiert, "
                    f"{details.get('skipped', 0)} unverändert")
        results = af.find(query, type=opts["type"], limit=opts["limit"],
                          source=opts["source"], pinned=opts["pinned"])
        for r in results:
            src = r.get("source", "?")
            pin_badge = " [PIN]" if r.get("pinned") else ""
            print(f"  [{r['type']:10s}] {r['name']:30s} ({src}){pin_badge}")
        if not results:
            aktiv = [f"{k}={v}" for k, v in
                     (("--source", opts["source"]), ("--type", opts["type"]),
                      ("--pinned", "true" if opts["pinned"] is True else ("false" if opts["pinned"] is False else None))) if v]
            zusatz = f" (Filter aktiv: {', '.join(aktiv)})" if aktiv else ""
            print(f"  Keine Ergebnisse.{zusatz}")

    elif cmd == "gui":
        # Such-GUI für menschliche Nutzer (lokaler Webserver, read-only)
        import search_gui
        port = search_gui.DEFAULT_PORT
        open_browser = True
        args = sys.argv[2:]
        i = 0
        while i < len(args):
            if args[i] == "--port" and i + 1 < len(args):
                try:
                    port = int(args[i + 1])
                except ValueError:
                    print(f"  Ungültiger Port: {args[i + 1]}")
                    return
                i += 2
            elif args[i] == "--no-browser":
                open_browser = False
                i += 1
            else:
                print(f"  Unbekannte Option: {args[i]}")
                return
        search_gui.run(port=port, open_browser=open_browser)

    elif cmd == "get":
        name = sys.argv[2] if len(sys.argv) > 2 else ""
        entry = af.get(name)
        if entry:
            print(f"Name:    {entry['name']}")
            print(f"Typ:     {entry['type']}")
            print(f"Tags:    {entry['tags']}")
            print(f"Source:  {entry.get('source', '?')}")
            print(f"Updated: {entry['updated']}")
            print("---")
            print(entry['content'][:2000])
        else:
            print(f"  Nicht gefunden: {name}")

    elif cmd == "put":
        name = sys.argv[2] if len(sys.argv) > 2 else "unnamed"
        content = " ".join(sys.argv[3:]) if len(sys.argv) > 3 else ""
        entry = af.put(name, content=content)
        print(f"  [OK] {entry['name']} ({entry['type']})")

    elif cmd == "run":
        name = sys.argv[2] if len(sys.argv) > 2 else ""
        ok, output = af.run(name)
        print(f"  [{'OK' if ok else 'FEHLER'}] {output}")

    elif cmd == "absorb":
        path = sys.argv[2] if len(sys.argv) > 2 else ""
        try:
            entry = af.absorb(path)
        except (FileNotFoundError, IsADirectoryError, PermissionError) as e:
            print(f"  [FEHLER] Datei nicht lesbar: {path} ({e.__class__.__name__})")
            return
        print(f"  [OK] {entry['name']} absorbiert ({entry['meta'].get('storage', '?')})")

    elif cmd == "materialize":
        name = sys.argv[2] if len(sys.argv) > 2 else ""
        result = af.materialize(name)
        if result:
            print(f"  [OK] Materialisiert: {result}")
        else:
            print(f"  Nicht gefunden: {name}")

    elif cmd == "observe":
        observed = af.observe()
        print(f"  {len(observed)} Dateien beobachtet")
        for o in observed[:10]:
            print(f"    {o['name']}")

    elif cmd == "sync":
        result = af.sync()
        print(f"  Modus: {result['mode']}")
        print(f"  Absorbiert: {result['absorbed']}")
        print(f"  Beobachtet: {result['observed']}")

    elif cmd == "observe-source":
        sub = sys.argv[2] if len(sys.argv) > 2 else ""

        if sub == "add":
            if len(sys.argv) < 5:
                print("  Nutzung: gardener observe-source add <id> <kind> [key=value ...]")
            else:
                source_id, kind = sys.argv[3], sys.argv[4]
                params = {}
                for kv in sys.argv[5:]:
                    if "=" in kv:
                        k, v = kv.split("=", 1)
                        params[k] = v
                try:
                    entry = af.observe_source_add(source_id, kind, **params)
                    print(f"  [OK] '{source_id}' ({entry['kind']}) registriert")
                except ValueError as e:
                    print(f"  [FEHLER] {e}")

        elif sub == "list":
            configured = af.observe_source_list()
            for sid, cfg in configured.items():
                status = "on " if cfg.get("enabled", True) else "off"
                print(f"  [{status}] {sid:20s} {cfg.get('kind', '?')}")
            if not configured:
                print("  Keine observe-sources konfiguriert.")

        elif sub == "remove":
            source_id = sys.argv[3] if len(sys.argv) > 3 else ""
            if af.observe_source_remove(source_id):
                print(f"  [OK] '{source_id}' entfernt")
            else:
                print(f"  Nicht gefunden: {source_id}")

        elif sub == "refresh":
            source_id = sys.argv[3] if len(sys.argv) > 3 else None
            result = af.observe_sources(source_id)
            error_count = 0
            for sid, s in result.items():
                if sid == "error":
                    print(f"  [FEHLER] {s}")
                    error_count += 1
                elif "error" in s:
                    print(f"  [FEHLER] {sid}: {s['error']}")
                    error_count += 1
                elif s.get("skipped_disabled"):
                    print(f"  [--] {sid}: deaktiviert")
                else:
                    print(f"  [OK] {sid} ({s['kind']}): "
                          f"{s['indexed']} indexiert, {s['skipped']} unveraendert")
            if not result:
                print("  Keine observe-sources konfiguriert.")
            elif error_count:
                # T-20260926-127399982: a misconfigured sqlite_table source
                # (missing DB/table/column) now raises instead of silently
                # reporting indexed=0 -- this counter is the "at a glance"
                # signal that something needs attention, without having to
                # scan every per-source line for "[FEHLER]".
                print(f"  {error_count} von {len(result)} Quelle(n) mit Fehler.")

        else:
            print("  Nutzung: gardener observe-source <add|list|remove|refresh> ...")

    elif cmd == "list":
        args = sys.argv[2:]
        only_pinned = "--pinned" in args
        remaining = [a for a in args if a != "--pinned"]
        type_filter = remaining[0] if remaining else None
        entries = af.list(type=type_filter, pinned=True if only_pinned else None)
        for e in entries:
            src = e.get("source", "?")
            pin_badge = " [PIN]" if e.get("pinned") else ""
            print(f"  [{e['type']:10s}] {e['name']:40s} ({src}){pin_badge}")
        if not entries:
            print("  Keine Einträge.")

    elif cmd == "pin":
        name = sys.argv[2] if len(sys.argv) > 2 else ""
        if not name:
            print("  Nutzung: gardener pin <name>")
            return
        if af.pin(name):
            print(f"  [OK] '{name}' angepinnt (dauerhaft geschützt)")
        else:
            print(f"  Nicht gefunden: {name}")

    elif cmd == "unpin":
        name = sys.argv[2] if len(sys.argv) > 2 else ""
        if not name:
            print("  Nutzung: gardener unpin <name>")
            return
        if af.unpin(name):
            print(f"  [OK] Pinnadel von '{name}' entfernt")
        else:
            print(f"  Nicht gefunden: {name}")

    elif cmd == "delete":
        name = sys.argv[2] if len(sys.argv) > 2 else ""
        if af.delete(name):
            print(f"  [OK] '{name}' gelöscht")
        else:
            print(f"  Nicht gefunden: {name}")

    elif cmd == "status":
        s = af.status()
        print(json.dumps(s, indent=2, ensure_ascii=False))

    elif cmd == "memo":
        text = " ".join(sys.argv[2:]) if len(sys.argv) > 2 else ""
        entry = af.memo(text)
        print(f"  [OK] Memo gespeichert: {entry['name']}")

    elif cmd == "lesson":
        title = sys.argv[2] if len(sys.argv) > 2 else ""
        content = " ".join(sys.argv[3:]) if len(sys.argv) > 3 else ""
        entry = af.lesson(title, content)
        print(f"  [OK] Lesson: {entry['name']}")

    elif cmd == "recall":
        include_obs = False
        args = list(sys.argv[2:])
        if "--include-observed" in args:
            include_obs = True
            args.remove("--include-observed")
        elif "-o" in args:
            include_obs = True
            args.remove("-o")
        query = " ".join(args).strip()
        results = af.recall(query, include_observed=include_obs)
        for r in results:
            w = r.get("meta", {}).get("weight", 0)
            bar = "*" * int(w * 5) + " " * (5 - int(w * 5))
            print(f"  [{bar}] {r['name']:40s} ({r['type']})")
        if not results:
            if query:
                other_hits = af.find(query, limit=3)
                if other_hits:
                    print(f"  Keine Erinnerungen gefunden. (Hinweis: {len(other_hits)} Treffer in anderen Quellen/Typen vorhanden — nutze 'gardener find')")
                else:
                    print("  Keine Erinnerungen gefunden.")
            else:
                print("  Keine Erinnerungen gefunden.")

    elif cmd == "consolidate":
        stats = af.consolidate()
        print(f"  Decay:     {stats['decayed']} Einträge verblasst")
        print(f"  Vergessen: {stats['forgotten']} Einträge gelöscht")
        print(f"  Behalten:  {stats['kept']} Einträge stabil")

    elif cmd == "session-end":
        summary = " ".join(sys.argv[2:]) if len(sys.argv) > 2 else ""
        entry = af.session_end(summary)
        print(f"  [OK] Session gespeichert: {entry['name']}")

    elif cmd == "tasks":
        status_filter = sys.argv[2] if len(sys.argv) > 2 else None
        tasks = af.tasks(status_filter)
        if not tasks:
            print("  Keine Tasks.")
        for tk in tasks:
            m = tk.get("meta", {})
            st = m.get("status", "?")
            pr = m.get("priority", "normal")
            due = m.get("due", "")
            marker = "[x]" if st == "done" else "[ ]"
            print(f"  {marker} {tk['name']:30s} ({pr}) {due}")

    elif cmd == "task":
        name = sys.argv[2] if len(sys.argv) > 2 else "unnamed"
        content = " ".join(sys.argv[3:]) if len(sys.argv) > 3 else ""
        entry = af.task(name, content=content)
        print(f"  [OK] Task '{entry['name']}' erstellt")

    elif cmd == "done":
        name = sys.argv[2] if len(sys.argv) > 2 else ""
        entry = af.task_done(name)
        if entry:
            print(f"  [OK] Task '{name}' erledigt")
        else:
            print(f"  Task nicht gefunden: {name}")

    elif cmd == "clean-workspace":
        tool_name = None
        older_than = None
        args = sys.argv[2:]
        i = 0
        while i < len(args):
            arg = args[i]
            if arg == "--older-than" and i + 1 < len(args):
                try:
                    older_than = int(args[i + 1])
                except ValueError:
                    print(f"  Ungültiger Wert für --older-than: {args[i + 1]}")
                    return
                i += 2
            elif not arg.startswith("-") and tool_name is None:
                tool_name = arg
                i += 1
            else:
                print(f"  Unbekannte Option: {arg}")
                print("  Nutzung: gardener clean-workspace [name] [--older-than <sekunden>]")
                return

        res = af.clean_workspace(name=tool_name, max_age_seconds=older_than)
        freed_mb = round(res["freed_bytes"] / 1_000_000, 2)
        if res["files"] > 0 or res["dirs"] > 0:
            target_str = f" für '{tool_name}'" if tool_name else ""
            print(f"  Workspace{target_str} bereinigt: {res['files']} Datei(en), "
                  f"{res['dirs']} Ordner ({freed_mb} MB freigegeben).")
        else:
            print("  Workspace ist sauber (keine zu bereinigenden Dateien gefunden).")

    else:
        print(f"  Unbekannter Befehl: {cmd}")


if __name__ == "__main__":
    main()
