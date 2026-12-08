"""Local document index, recommendations and recoverable file operations.

No model decision moves a file. The caller must pass a confirmed destination.
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import tempfile
import threading
import uuid
from contextlib import closing, contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable

import numpy as np

SUPPORTED = {".txt", ".md", ".pdf", ".docx"}
MAX_BYTES = 30 * 1024 * 1024
MAX_CHARS = 100_000

E5_MODEL_ID = "intfloat/multilingual-e5-small"
E5_CACHE_KEY = "e5-small-chunked-v2"
E5_CHUNK_CHARS = 1600
E5_CHUNK_OVERLAP = 200
E5_MAX_CHUNKS = 8
SYNTHETIC_FEEDBACK_PATH = "Подтверждённое решение"

_GENERIC_STEMS = {
    "document", "doc", "file", "scan", "untitled", "new", "copy", "final",
    "документ", "файл", "скан", "пример", "новый документ", "без названия",
}


class CancelledError(Exception):
    """Raised when a user cancels an in-progress background task."""


def fingerprint(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _decode_text_bytes(raw: bytes) -> str:
    if not raw:
        return ""
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    sample = raw[:4096]
    if b"\x00" in sample:
        # Check for BOM-less UTF-16LE/BE before rejecting as binary.
        even_zeros = sample[0::2].count(0)
        odd_zeros = sample[1::2].count(0)
        half = max(1, len(sample) // 2)
        if odd_zeros / half > 0.35 and even_zeros / half < 0.05:
            try:
                return raw.decode("utf-16-le")
            except UnicodeDecodeError:
                pass
        if even_zeros / half > 0.35 and odd_zeros / half < 0.05:
            try:
                return raw.decode("utf-16-be")
            except UnicodeDecodeError:
                pass
        raise ValueError("Файл похож на бинарный, а не текстовый")
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1251", errors="strict")
        # Reject binary blobs masquerading as cp1251 text.
        sample_text = text[:4096]
        control = sum(1 for ch in sample_text if ord(ch) < 32 and ch not in "\r\n\t\f")
        if sample_text and control / len(sample_text) > 0.05:
            raise ValueError("Файл похож на бинарный, а не текстовый")
        return text


def _iter_docx_table_lines(table) -> list[str]:
    lines: list[str] = []
    for row in table.rows:
        cells_text: list[str] = []
        for cell in row.cells:
            cell_parts = [p.text.strip() for p in cell.paragraphs if p.text.strip()]
            if cell_parts:
                cells_text.append(" ".join(cell_parts))
            for nested in cell.tables:
                lines.extend(_iter_docx_table_lines(nested))
        if cells_text:
            lines.append(" | ".join(cells_text))
    return lines


def _extract_docx_text(path: Path) -> str:
    from docx import Document as DocxDocument

    doc = DocxDocument(path)
    parts: list[str] = []
    seen_hf: set[str] = set()

    for section in doc.sections:
        for container in (
            section.header,
            section.first_page_header,
            section.footer,
            section.first_page_footer,
        ):
            if container is None:
                continue
            block = "\n".join(p.text.strip() for p in container.paragraphs if p.text.strip())
            if block and block not in seen_hf:
                seen_hf.add(block)
                parts.append(block)
            for table in container.tables:
                for line in _iter_docx_table_lines(table):
                    if line not in seen_hf:
                        seen_hf.add(line)
                        parts.append(line)

    parts.extend(p.text for p in doc.paragraphs if p.text.strip())
    for table in doc.tables:
        parts.extend(_iter_docx_table_lines(table))

    # Also capture text boxes (w:txbxContent) commonly used in forms and letterheads.
    body = getattr(doc.element, "body", None)
    if body is not None:
        for elem in body.iter():
            if not elem.tag.endswith("}txbxContent"):
                continue
            for para in elem.iter():
                if not para.tag.endswith("}p"):
                    continue
                box_line = "".join(
                    node.text for node in para.iter()
                    if node.tag.endswith("}t") and node.text
                ).strip()
                if box_line:
                    parts.append(box_line)

    return "\n".join(parts)


def extract(path: Path) -> str:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Ожидается обычный файл, не символическая ссылка")
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("Файл больше 30 МБ")
    suffix = path.suffix.lower()
    if suffix in {".txt", ".md"}:
        text = _decode_text_bytes(path.read_bytes())
    elif suffix == ".pdf":
        from pypdf import PdfReader

        reader = PdfReader(path)
        if reader.is_encrypted:
            raise ValueError("PDF защищён паролем")
        text = "\n".join((page.extract_text() or "") for page in reader.pages[:100])
    elif suffix == ".docx":
        text = _extract_docx_text(path)
    else:
        raise ValueError("Формат не поддерживается")
    if not text.strip():
        raise ValueError("Нет извлекаемого текста. Для сканов требуется OCR")
    return text[:MAX_CHARS]


def filename_hint(path: str) -> str:
    """Return cleaned filename tokens to supplement document text, ignoring synthetic names."""
    if not path or path == SYNTHETIC_FEEDBACK_PATH:
        return ""
    stem = Path(path).stem
    stem = re.sub(r"([a-zа-яё])([A-ZА-ЯЁ])", r"\1 \2", stem)
    cleaned = re.sub(r"[_\-.+()\[\]{}]+", " ", stem)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    lower = cleaned.casefold()
    if len(lower) < 3 or lower in _GENERIC_STEMS:
        return ""
    # Strip trailing copy counters like "document 1" if the remainder is generic.
    base_no_digits = re.sub(r"\s*\d+\s*$", "", lower).strip()
    if not base_no_digits or base_no_digits in _GENERIC_STEMS:
        return ""
    return cleaned


def _document_representation(doc: Document) -> str:
    hint = filename_hint(doc.path)
    return f"{hint}\n{doc.text}" if hint else doc.text


def _chunk_text(text: str, size: int = E5_CHUNK_CHARS, overlap: int = E5_CHUNK_OVERLAP,
                max_chunks: int = E5_MAX_CHUNKS) -> list[str]:
    text = text.strip()
    if not text:
        return [""]
    if len(text) <= size:
        return [text]
    step = max(1, size - overlap)
    chunks: list[str] = []
    for start in range(0, len(text), step):
        piece = text[start:start + size].strip()
        if piece:
            chunks.append(piece)
        if len(chunks) >= max_chunks or start + size >= len(text):
            break
    return chunks or [text[:size]]


@dataclass
class Document:
    path: str
    digest: str
    text: str
    folder: str = ""
    confirmed: bool = False


class Store:
    def __init__(self, path: Path | None = None):
        if path is None:
            if os.name == "nt":
                base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData/Local")
            else:
                base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
            path = base / "tyr-desktop" / "state.sqlite3"
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL;")
            db.execute("PRAGMA synchronous=NORMAL;")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS cache(path TEXT PRIMARY KEY, digest TEXT, text TEXT);
                CREATE TABLE IF NOT EXISTS feedback(digest TEXT PRIMARY KEY, text TEXT, folder TEXT);
                CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS moves(
                  id TEXT PRIMARY KEY, batch TEXT, source TEXT, destination TEXT, digest TEXT,
                  status TEXT, created TEXT DEFAULT CURRENT_TIMESTAMP);
                CREATE TABLE IF NOT EXISTS embeddings(
                  digest TEXT NOT NULL,
                  model TEXT NOT NULL,
                  dims INTEGER NOT NULL,
                  vector BLOB NOT NULL,
                  PRIMARY KEY (digest, model));
            """)
        if os.name != "nt":
            self.path.chmod(0o600)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path, timeout=30)) as db, db:
            yield db

    def get(self, key, default=None):
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def set(self, key, value):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))

    def document(self, path: Path, folder: str = "", db: sqlite3.Connection | None = None) -> Document:
        # Hash content rather than trusting mtime. Reject symlinks before resolving.
        if path.is_symlink():
            raise ValueError("Символическая ссылка пропущена")
        path = path.resolve()
        if path.stat().st_size > MAX_BYTES:
            raise ValueError("Файл больше 30 МБ")
        digest = fingerprint(path)
        key = str(path)
        if db is not None:
            row = db.execute("SELECT text FROM cache WHERE path=? AND digest=?", (key, digest)).fetchone()
        else:
            with self.connect() as conn:
                row = conn.execute("SELECT text FROM cache WHERE path=? AND digest=?", (key, digest)).fetchone()
        if row:
            return Document(key, digest, row[0], folder)
        text = extract(path)
        if fingerprint(path) != digest:
            raise ValueError("Файл изменился во время чтения")
        if db is not None:
            db.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?)", (key, digest, text))
        else:
            with self.connect() as conn:
                conn.execute("INSERT OR REPLACE INTO cache VALUES (?,?,?)", (key, digest, text))
        return Document(key, digest, text, folder)

    def get_embeddings(self, digests: list[str], model: str) -> dict[str, np.ndarray]:
        unique_digests = list(dict.fromkeys(digests))
        if not unique_digests:
            return {}
        found: dict[str, np.ndarray] = {}
        with self.connect() as db:
            for i in range(0, len(unique_digests), 500):
                batch = unique_digests[i:i + 500]
                placeholders = ",".join("?" for _ in batch)
                rows = db.execute(
                    f"SELECT digest, dims, vector FROM embeddings WHERE model=? AND digest IN ({placeholders})",
                    [model, *batch],
                ).fetchall()
                for digest, dims, blob in rows:
                    vec = np.frombuffer(blob, dtype=np.float32)
                    if vec.size == dims:
                        found[digest] = vec.copy()
        return found

    def save_embeddings(self, items: dict[str, np.ndarray], model: str) -> None:
        if not items:
            return
        rows = [
            (digest, model, int(vec.size), np.asarray(vec, dtype=np.float32).tobytes())
            for digest, vec in items.items()
        ]
        with self.connect() as db:
            db.executemany("INSERT OR REPLACE INTO embeddings VALUES (?,?,?,?)", rows)

    def learn(self, doc: Document, folder: str):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO feedback VALUES (?,?,?)", (doc.digest, doc.text, folder))

    def forget_feedback(self, digest: str) -> bool:
        with self.connect() as db:
            cursor = db.execute("DELETE FROM feedback WHERE digest=?", (digest,))
            return cursor.rowcount > 0

    def feedback_entries(self) -> list[tuple[str, str, str]]:
        with self.connect() as db:
            return db.execute("SELECT digest, text, folder FROM feedback ORDER BY rowid DESC").fetchall()

    def clear_feedback(self) -> int:
        with self.connect() as db:
            cursor = db.execute("DELETE FROM feedback")
            return cursor.rowcount

    def prune_cache(self) -> int:
        """Remove cache entries for files that no longer exist on disk."""
        with self.connect() as db:
            paths = [row[0] for row in db.execute("SELECT path FROM cache").fetchall()]
            stale = []
            for p in paths:
                try:
                    if not Path(p).is_file():
                        stale.append((p,))
                except OSError:
                    stale.append((p,))
            if stale:
                db.executemany("DELETE FROM cache WHERE path=?", stale)
                db.execute("""
                    DELETE FROM embeddings
                    WHERE digest NOT IN (SELECT digest FROM cache)
                      AND digest NOT IN (SELECT digest FROM feedback)
                """)
            return len(stale)

    def clear_cache(self) -> int:
        with self.connect() as db:
            count = db.execute("SELECT COUNT(*) FROM cache").fetchone()[0]
            db.execute("DELETE FROM cache")
            db.execute("DELETE FROM embeddings")
        with closing(sqlite3.connect(self.path, timeout=30)) as db:
            db.execute("VACUUM")
        return count

    def examples(self, folders: list[str]) -> list[Document]:
        with self.connect() as db:
            rows = db.execute("SELECT digest,text,folder FROM feedback").fetchall()
        return [Document(SYNTHETIC_FEEDBACK_PATH, digest, text, folder, True)
                for digest, text, folder in rows if folder in folders and Path(folder).is_dir()]

    def history(self):
        with self.connect() as db:
            return db.execute(
                "SELECT id,batch,source,destination,digest,status,created "
                "FROM moves ORDER BY created DESC,rowid DESC"
            ).fetchall()

    def status(self, operation, status):
        with self.connect() as db:
            db.execute("UPDATE moves SET status=? WHERE id=?", (status, operation))

    @staticmethod
    def _verify_path_state(path: Path, digest: str) -> str:
        """Return 'match', 'missing', or 'other' without raising on unreadable paths."""
        try:
            if not os.path.lexists(path):
                return "missing"
            if path.is_symlink() or not path.is_file():
                return "other"
            return "match" if fingerprint(path) == digest else "other"
        except OSError:
            return "other"

    def recover(self):
        """Reconcile interrupted moves without deleting, overwriting, or crashing on I/O errors."""
        for operation, _, source, destination, digest, status, _ in self.history():
            if status not in {"planned", "undoing"}:
                continue
            src_state = self._verify_path_state(Path(source), digest)
            dst_state = self._verify_path_state(Path(destination), digest)
            if status == "planned":
                if dst_state == "match" and src_state == "missing":
                    new = "done"
                elif src_state == "match" and dst_state == "missing":
                    new = "cancelled"
                else:
                    new = "needs_review"
            else:
                if src_state == "match" and dst_state == "missing":
                    new = "undone"
                elif dst_state == "match" and src_state == "missing":
                    new = "done"
                else:
                    new = "needs_review"
            self.status(operation, new)


def scan(
    store: Store,
    folder: Path,
    recursive: bool = False,
    label: str = "",
    cancel_event: threading.Event | None = None,
    progress_cb: Callable[[int, int, Path], None] | None = None,
):
    documents, errors = [], []
    folder = folder.resolve()
    paths: list[Path] = []
    for root, dirs, names in folder.walk():
        if cancel_event and cancel_event.is_set():
            raise CancelledError("Операция отменена")
        dirs[:] = [name for name in dirs if recursive and not name.startswith(".")
                   and not (root / name).is_junction()]
        paths.extend(root / name for name in names if not name.startswith("."))

    candidates = [p for p in sorted(paths) if p.is_file() and p.suffix.lower() in SUPPORTED]
    total = len(candidates)
    with store.connect() as db:
        for index, path in enumerate(candidates, start=1):
            if cancel_event and cancel_event.is_set():
                raise CancelledError("Операция отменена")
            if progress_cb is not None:
                progress_cb(index, total, path)
            try:
                documents.append(store.document(path, label, db=db))
            except Exception as exc:
                errors.append(f"{path.name}: {exc}")
    return documents, errors


@lru_cache(maxsize=1)
def semantic_encoder():
    from sentence_transformers import SentenceTransformer

    return SentenceTransformer(E5_MODEL_ID, device="cpu")


def training_examples(documents, feedback):
    """Duplicate copies are not extra evidence; conflicting labels are excluded."""
    groups = {}
    for doc in documents:
        groups.setdefault(doc.digest, []).append(doc)
    unique = {digest: docs[0] for digest, docs in groups.items() if len({d.folder for d in docs}) == 1}
    for doc in feedback:
        unique[doc.digest] = doc
    return list(unique.values())


class Recommender:
    def __init__(
        self,
        examples: list[Document],
        semantic: bool = False,
        store: Store | None = None,
        vector_cache: dict[str, np.ndarray] | None = None,
    ):
        self.examples = list(examples)
        self.semantic = semantic
        self.store = store
        self.vectorizer = None
        self.vector_cache: dict[str, np.ndarray] = dict(vector_cache or {})
        self._folder_names: list[str] = []
        self._folder_to_idx: dict[str, int] = {}
        self._centroids = None
        if not self.examples:
            self.matrix = None
            return
        if semantic:
            # Explicit opt-in; first activation downloads public model weights.
            self.encoder = semantic_encoder()
            self.matrix = self._encode_documents(self.examples)
        else:
            texts = [_document_representation(d) for d in self.examples]
            self.vectorizer, self.matrix = self._fit_tfidf(texts)
        self._build_centroids()

    @staticmethod
    def _fit_tfidf(texts: list[str]):
        from sklearn.feature_extraction.text import TfidfVectorizer
        from sklearn.pipeline import FeatureUnion

        max_df = 0.95 if len(texts) >= 10 else 1.0
        char_vec = TfidfVectorizer(
            analyzer="char_wb", ngram_range=(3, 5), max_features=30_000,
            sublinear_tf=True, max_df=max_df,
        )
        word_vec = TfidfVectorizer(
            analyzer="word", ngram_range=(1, 2), max_features=20_000,
            sublinear_tf=True, max_df=max_df, token_pattern=r"(?u)\b\w\w+\b",
        )
        union = FeatureUnion(
            [("char", char_vec), ("word", word_vec)],
            transformer_weights={"char": 0.65, "word": 0.35},
        )
        try:
            matrix = union.fit_transform(texts)
            return union, matrix
        except ValueError:
            # Fall back to char n-grams only if word vocabulary is empty.
            fallback = TfidfVectorizer(
                analyzer="char_wb", ngram_range=(3, 5), max_features=30_000, sublinear_tf=True,
            )
            return fallback, fallback.fit_transform(texts)

    def _build_centroids(self):
        from scipy import sparse
        from sklearn.preprocessing import normalize

        folder_indices: dict[str, list[int]] = {}
        for idx, example in enumerate(self.examples):
            if example.folder:
                folder_indices.setdefault(example.folder, []).append(idx)
        if not folder_indices:
            self._folder_names = []
            self._folder_to_idx = {}
            self._centroids = None
            return
        self._folder_names = sorted(folder_indices.keys())
        self._folder_to_idx = {name: i for i, name in enumerate(self._folder_names)}
        rows: list[int] = []
        cols: list[int] = []
        for fi, name in enumerate(self._folder_names):
            for ei in folder_indices[name]:
                rows.append(fi)
                cols.append(ei)
        selector = sparse.csr_matrix(
            (np.ones(len(rows), dtype=np.float32), (rows, cols)),
            shape=(len(self._folder_names), len(self.examples)),
        )
        self._centroids = normalize(selector @ self.matrix, norm="l2")

    def _encode_documents(self, docs: list[Document]) -> np.ndarray:
        if not docs:
            return np.empty((0, 0), dtype=np.float32)

        missing_digests = [d.digest for d in docs if d.digest not in self.vector_cache]
        if missing_digests and self.store is not None:
            cached = self.store.get_embeddings(missing_digests, E5_CACHE_KEY)
            self.vector_cache.update(cached)

        to_encode: dict[str, Document] = {}
        for doc in docs:
            if doc.digest not in self.vector_cache and doc.digest not in to_encode:
                to_encode[doc.digest] = doc

        if to_encode:
            flat_chunks: list[str] = []
            spans: list[tuple[str, int, int]] = []
            for digest, doc in to_encode.items():
                pieces = _chunk_text(_document_representation(doc))
                start = len(flat_chunks)
                flat_chunks.extend("passage: " + p for p in pieces)
                spans.append((digest, start, len(flat_chunks)))
            chunk_vectors = np.asarray(
                self.encoder.encode(flat_chunks, batch_size=32, normalize_embeddings=True),
                dtype=np.float32,
            )
            newly_computed: dict[str, np.ndarray] = {}
            for digest, start, end in spans:
                pooled = chunk_vectors[start:end].mean(axis=0)
                norm = float(np.linalg.norm(pooled))
                if norm > 0.0:
                    pooled = pooled / norm
                self.vector_cache[digest] = pooled
                newly_computed[digest] = pooled
            if self.store is not None:
                self.store.save_embeddings(newly_computed, E5_CACHE_KEY)

        return np.vstack([self.vector_cache[d.digest] for d in docs])

    def _encode_queries(self, texts: list[str], query: bool = False):
        if self.semantic:
            prefix = "query: " if query else "passage: "
            return np.asarray(
                self.encoder.encode([prefix + t[:E5_CHUNK_CHARS] for t in texts],
                                    batch_size=32, normalize_embeddings=True),
                dtype=np.float32,
            )
        return self.vectorizer.transform(texts)

    def similarities(self, text: str, query: bool = False):
        from sklearn.metrics.pairwise import cosine_similarity

        if self.matrix is None:
            return np.array([])
        vector = self._encode_queries([text], query=query)
        return cosine_similarity(vector, self.matrix)[0]

    def _score_document(self, doc: Document, scores: np.ndarray,
                        centroid_scores: np.ndarray | None) -> dict:
        grouped: dict[str, list[tuple[float, Document]]] = {}
        for i in np.argsort(-scores):
            example = self.examples[i]
            if example.folder:
                grouped.setdefault(example.folder, []).append((float(scores[i]), example))
        if not grouped:
            return {"folder": "", "score": 0.0, "margin": 0.0, "examples": [], "alternatives": [], "review": True}

        ranked = []
        for folder, items in grouped.items():
            top3 = items[:3]
            s1 = top3[0][0]
            # Damped fallback avoids penalizing populated folders relative to 1-file folders.
            s2 = top3[1][0] if len(top3) > 1 else 0.85 * s1
            s3 = top3[2][0] if len(top3) > 2 else 0.85 * s1
            if centroid_scores is not None and folder in self._folder_to_idx:
                csim = float(centroid_scores[self._folder_to_idx[folder]])
            else:
                csim = s1
            combined = 0.50 * s1 + 0.20 * s2 + 0.10 * s3 + 0.20 * csim
            ranked.append((combined, folder, top3))
        ranked.sort(reverse=True, key=lambda x: x[0])

        score, folder, evidence = ranked[0]
        margin = score - ranked[1][0] if len(ranked) > 1 else score
        # Heuristic review gate, never represented as calibrated confidence.
        threshold = 0.78 if self.semantic else 0.18
        min_margin = 0.025 if self.semantic else 0.03
        return {
            "folder": folder,
            "score": score,
            "margin": margin,
            "examples": evidence,
            "alternatives": [(s, f) for s, f, _ in ranked[:3]],
            "review": score < threshold or margin < min_margin,
        }

    def recommend_batch(self, docs: list[Document]) -> list[dict]:
        from sklearn.metrics.pairwise import cosine_similarity

        if not docs:
            return []
        exact_by_digest = {e.digest: e for e in self.examples if e.confirmed}
        results: list[dict | None] = [None] * len(docs)
        pending_indices: list[int] = []
        pending_docs: list[Document] = []

        for idx, doc in enumerate(docs):
            exact = exact_by_digest.get(doc.digest)
            if exact is not None:
                results[idx] = {
                    "folder": exact.folder,
                    "score": 1.0,
                    "margin": 1.0,
                    "examples": [(1.0, exact)],
                    "alternatives": [(1.0, exact.folder)],
                    "review": False,
                }
            elif self.matrix is None:
                results[idx] = {
                    "folder": "",
                    "score": 0.0,
                    "margin": 0.0,
                    "examples": [],
                    "alternatives": [],
                    "review": True,
                }
            else:
                pending_indices.append(idx)
                pending_docs.append(doc)

        if pending_docs:
            if self.semantic:
                query_matrix = self._encode_documents(pending_docs)
            else:
                query_matrix = self.vectorizer.transform([_document_representation(d) for d in pending_docs])
            sim_matrix = cosine_similarity(query_matrix, self.matrix)
            centroid_matrix = (
                cosine_similarity(query_matrix, self._centroids)
                if self._centroids is not None else None
            )
            for row_i, doc_idx in enumerate(pending_indices):
                c_row = centroid_matrix[row_i] if centroid_matrix is not None else None
                results[doc_idx] = self._score_document(pending_docs[row_i], sim_matrix[row_i], c_row)

        return [r for r in results if r is not None]

    def recommend(self, doc: Document):
        return self.recommend_batch([doc])[0]

    def update_document_path(self, old_path: str, new_path: str) -> None:
        """Update stored path after a move so search stays valid without re-indexing."""
        new_folder = str(Path(new_path).parent)
        for doc in self.examples:
            if doc.path == old_path:
                doc.path = new_path
                doc.folder = new_folder

    def search(self, query: str, limit: int = 20):
        scores = self.similarities(query, query=True)
        return [(float(scores[i]), self.examples[i]) for i in np.argsort(-scores)[:limit] if scores[i] > 0]


def unique_destination(folder: Path, name: str):
    path = folder / name
    for index in range(10_000):
        candidate = path if index == 0 else path.with_name(f"{path.stem} ({index}){path.suffix}")
        if not os.path.lexists(candidate):
            return candidate
    raise ValueError("Не удалось подобрать свободное имя")


def _publish_staged_posix(stage: Path, destination: Path) -> None:
    try:
        os.link(stage, destination)
    except OSError as exc:
        if exc.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.EXDEV}:
            raise
        # Filesystems without hard-link support (FAT32, exFAT, some FUSE/SMB mounts).
        if os.path.lexists(destination):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), str(destination)) from exc
        stage.rename(destination)


def transfer(source: Path, destination: Path, digest: str):
    """Copy to staging, verify, publish exclusively, then unlink original.

    Never overwrite an existing destination, including a dangling symlink.
    """
    if source.is_symlink() or not source.is_file() or fingerprint(source) != digest:
        raise ValueError("Исходный файл изменился или недоступен. Повторите анализ")
    if os.name == "nt":
        try:
            source.rename(destination)  # On Windows rename refuses an existing destination.
            return
        except OSError as exc:
            if exc.winerror != 17:  # ERROR_NOT_SAME_DEVICE
                raise
        if not os.access(source, os.W_OK):
            raise PermissionError("Исходный файл доступен только для чтения")
    fd, temp = tempfile.mkstemp(prefix=".tyr-stage-", dir=destination.parent)
    os.close(fd)
    stage = Path(temp)
    try:
        shutil.copy2(source, stage)
        with stage.open("rb+" if os.name == "nt" else "rb") as stream:
            os.fsync(stream.fileno())
        if fingerprint(stage) != digest or fingerprint(source) != digest:
            raise ValueError("Содержимое файла изменилось во время копирования")
        if os.name == "nt":
            stage.rename(destination)
        else:
            _publish_staged_posix(stage, destination)
        try:
            if source.is_symlink() or fingerprint(source) != digest:
                raise ValueError("Источник изменился; удаление отменено")
            source.unlink()
        except Exception:
            # Keep both copies for recovery, never remove an uncertain destination.
            raise
    finally:
        stage.unlink(missing_ok=True)


def move(store: Store, doc: Document, folder: str, batch: str):
    source = Path(doc.path)
    target_folder = Path(folder)
    if target_folder.is_symlink() or target_folder.is_junction() or not target_folder.is_dir():
        raise ValueError("Папка назначения недоступна или является ссылкой")
    target_folder = target_folder.resolve()
    if source.parent.resolve() == target_folder:
        raise ValueError("Файл уже находится в этой папке")

    for attempt in range(5):
        destination = unique_destination(target_folder, source.name)
        operation = str(uuid.uuid4())
        with store.connect() as db:
            db.execute(
                "INSERT INTO moves(id,batch,source,destination,digest,status) VALUES (?,?,?,?,?,?)",
                (operation, batch, str(source), str(destination), doc.digest, "planned"),
            )
        try:
            transfer(source, destination, doc.digest)
        except FileExistsError:
            store.recover()
            if attempt == 4:
                raise
            continue
        except Exception:
            store.recover()
            raise
        store.status(operation, "done")
        store.learn(doc, str(target_folder))
        return destination
    raise ValueError("Не удалось подобрать свободное имя")


def undo(store: Store, operation: str, forget_feedback: bool = False):
    row = next((r for r in store.history() if r[0] == operation), None)
    if not row or row[5] != "done":
        raise ValueError("Операция недоступна для отмены")
    _, _, source, destination, digest, _, _ = row
    src, dst = Path(source), Path(destination)
    if os.path.lexists(src):
        raise ValueError("Исходное имя уже занято. Ничего не перезаписано")
    if not src.parent.is_dir():
        raise ValueError("Исходная папка больше не существует")
    store.status(operation, "undoing")
    try:
        transfer(dst, src, digest)
    except Exception:
        store.recover()
        raise
    store.status(operation, "undone")
    if forget_feedback:
        store.forget_feedback(digest)
