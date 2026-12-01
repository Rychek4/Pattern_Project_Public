"""
Pattern Project - Embeddings Module
Lazy-loaded sentence transformers for vector embeddings
"""

import os
import threading
from typing import Optional, List, Union
import numpy as np

from core.logger import log_loading_start, log_loading_complete, log_info, log_error

# Type hints for sentence_transformers (lazy import)
SentenceTransformer = None

# Global model instance
_model = None
_model_lock = threading.Lock()
_model_name: str = ""
_embedding_dimensions: int = 0


def load_embedding_model(model_name: str = "all-MiniLM-L6-v2") -> bool:
    """
    Load the embedding model. This is lazy-loaded to avoid startup delays.

    Args:
        model_name: Name of the sentence-transformers model to load

    Returns:
        True if successful, False otherwise
    """
    global _model, _model_name, _embedding_dimensions, SentenceTransformer

    with _model_lock:
        if _model is not None:
            return True

        try:
            log_loading_start("EMBEDDING MODEL")

            # Ensure HuggingFace cache is on a writable filesystem.
            # Default ~/.cache/huggingface may be read-only (e.g. /opt/pattern/).
            # Redirect to DATA_DIR which is always writable.
            if not os.environ.get("HF_HOME"):
                from config import DATA_DIR
                hf_cache = os.path.join(str(DATA_DIR), ".cache", "huggingface")
                os.makedirs(hf_cache, exist_ok=True)
                os.environ["HF_HOME"] = hf_cache
                log_info(f"Set HF_HOME to writable path: {hf_cache}", prefix="📦")

            log_info(f"Importing sentence_transformers library...", prefix="📦")

            # Lazy import to avoid startup delay
            from sentence_transformers import SentenceTransformer as ST
            SentenceTransformer = ST

            log_info(f"Loading model ({model_name})...", prefix="📦")

            _model = SentenceTransformer(model_name)
            _model_name = model_name

            # Get embedding dimensions by encoding a test string
            test_embedding = _model.encode("test", convert_to_numpy=True)
            _embedding_dimensions = len(test_embedding)

            log_loading_complete("Embedding model", f"{_embedding_dimensions} dimensions")

            return True

        except Exception as e:
            error_msg = str(e)
            log_error(f"Failed to load embedding model: {error_msg}")

            # Provide Windows-specific troubleshooting for DLL errors
            if "WinError 1114" in error_msg or "DLL" in error_msg:
                log_error("")
                log_error("=" * 60)
                log_error("WINDOWS DLL ERROR - Common with Microsoft Store Python")
                log_error("=" * 60)
                log_error("Try these solutions:")
                log_error("")
                log_error("1. Install Visual C++ Redistributable:")
                log_error("   https://aka.ms/vs/17/release/vc_redist.x64.exe")
                log_error("")
                log_error("2. Use standard Python instead of Microsoft Store version:")
                log_error("   https://www.python.org/downloads/")
                log_error("")
                log_error("3. Try CPU-only PyTorch:")
                log_error("   pip uninstall torch")
                log_error("   pip install torch --index-url https://download.pytorch.org/whl/cpu")
                log_error("")
                log_error("=" * 60)

            return False


def get_embedding(text: str) -> Optional[np.ndarray]:
    """
    Get the embedding vector for a text string.

    Args:
        text: The text to embed

    Returns:
        numpy array of the embedding, or None if model not loaded
    """
    with _model_lock:
        if _model is None:
            log_error("Embedding model not loaded. Call load_embedding_model() first.")
            return None

        try:
            embedding = _model.encode(text, convert_to_numpy=True)
            return embedding.astype(np.float32)
        except Exception as e:
            log_error(f"Failed to generate embedding: {e}")
            return None


# Below this many characters a text cannot reach the encoder's token window,
# so the precise check is skipped. 254 usable word-pieces is ~195 English words
# is ~1000 characters; 800 leaves margin for name- and identifier-dense text,
# which splits into more word-pieces per character than prose.
_TRUNCATION_CHECK_MIN_CHARS = 800


def truncated_token_count(text: str) -> Optional[int]:
    """Token count if `text` overflows the encoder's window, else None.

    sentence-transformers truncates past `max_seq_length` silently — no warning,
    no error — so a memory longer than the window is stored in full but embedded
    from its prefix alone. Retrieval, dedup and clustering then only ever see
    that prefix. Nothing else in the pipeline would surface this.

    Cheap by construction: short texts (the overwhelming majority) return on a
    length comparison and never touch the tokenizer.
    """
    if not text or len(text) < _TRUNCATION_CHECK_MIN_CHARS:
        return None
    with _model_lock:
        if _model is None:
            return None
        try:
            limit = getattr(_model, "max_seq_length", None)
            if not limit:
                return None
            n = len(_model.tokenizer.encode(text, add_special_tokens=True))
            return n if n > limit else None
        except Exception:
            return None  # Diagnostics must never block a memory from forming.


def get_embeddings_batch(texts: List[str]) -> Optional[np.ndarray]:
    """
    Get embedding vectors for multiple texts (more efficient than individual calls).

    Args:
        texts: List of texts to embed

    Returns:
        numpy array of shape (len(texts), embedding_dim), or None if failed
    """
    with _model_lock:
        if _model is None:
            log_error("Embedding model not loaded. Call load_embedding_model() first.")
            return None

        if not texts:
            return np.array([])

        try:
            embeddings = _model.encode(texts, convert_to_numpy=True)
            return embeddings.astype(np.float32)
        except Exception as e:
            log_error(f"Failed to generate batch embeddings: {e}")
            return None


def cosine_similarity(vec1: np.ndarray, vec2: np.ndarray) -> float:
    """
    Calculate cosine similarity between two vectors.

    Args:
        vec1: First embedding vector
        vec2: Second embedding vector

    Returns:
        Cosine similarity score (0 to 1)
    """
    dot_product = np.dot(vec1, vec2)
    norm1 = np.linalg.norm(vec1)
    norm2 = np.linalg.norm(vec2)

    if norm1 == 0 or norm2 == 0:
        return 0.0

    return float(dot_product / (norm1 * norm2))


def cosine_similarity_batch(query_vec: np.ndarray, vectors: np.ndarray) -> np.ndarray:
    """
    Calculate cosine similarity between a query vector and multiple vectors.

    Args:
        query_vec: Query embedding vector (1D)
        vectors: Matrix of vectors to compare against (2D: n_vectors x embedding_dim)

    Returns:
        Array of similarity scores
    """
    if len(vectors) == 0:
        return np.array([])

    # Normalize query
    query_norm = np.linalg.norm(query_vec)
    if query_norm == 0:
        return np.zeros(len(vectors))
    query_normalized = query_vec / query_norm

    # Normalize all vectors
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    norms[norms == 0] = 1  # Avoid division by zero
    vectors_normalized = vectors / norms

    # Compute all similarities at once
    similarities = np.dot(vectors_normalized, query_normalized)

    return similarities


def embedding_to_bytes(embedding: np.ndarray) -> bytes:
    """Convert embedding numpy array to bytes for database storage."""
    return embedding.astype(np.float32).tobytes()


def bytes_to_embedding(data: bytes, dimensions: int = 384) -> np.ndarray:
    """Convert bytes from database back to numpy array."""
    return np.frombuffer(data, dtype=np.float32).reshape(dimensions)


def safe_bytes_to_embedding(
    data: bytes, dimensions: int = 384
) -> Optional[np.ndarray]:
    """Convert bytes to embedding with validation.

    Returns None if data is empty, corrupted, or has wrong dimensions.
    Use this instead of bytes_to_embedding when the blob may be invalid
    (e.g. when reading raw database rows for analysis).
    """
    if not data:
        return None
    arr = np.frombuffer(data, dtype=np.float32)
    if len(arr) != dimensions:
        return None
    return arr


def unload_embedding_model() -> None:
    """
    Unload the embedding model, returning the system to degraded mode
    (no semantic memory). Used when the loaded model fails the store pin
    check — writing embeddings from a different model into the store would
    silently corrupt its metric space.
    """
    global _model, _model_name, _embedding_dimensions
    with _model_lock:
        _model = None
        _model_name = ""
        _embedding_dimensions = 0


# State-table key holding the embedding model the memory store was built with.
_EMBEDDING_PIN_STATE_KEY = "embedding_model_pin"


def verify_embedding_model_pin() -> bool:
    """
    Enforce that the loaded embedding model matches the one the memory
    store was built with.

    Every similarity threshold in the system (dedup bands, retrieval
    collapse, clustering) is meaningful only inside one model's metric
    space, and stored embeddings are only comparable to vectors from the
    same model. Adopting a different model means re-embedding the store
    and re-deriving every threshold — never mixing.

    The first verified run pins the currently loaded model into the state
    table. Later runs compare against the pin:

    Returns:
        True if the loaded model matches the pin (or was just pinned).
        False on mismatch — the caller must not write embeddings to the
        store, and should call unload_embedding_model() to drop into
        degraded mode. Also False if no model is loaded.
    """
    from core.database import get_database

    info = get_model_info()
    if not info["loaded"]:
        return False

    db = get_database()
    pin = db.get_state(_EMBEDDING_PIN_STATE_KEY)
    current = {"model_name": info["model_name"], "dimensions": info["dimensions"]}

    if not pin:
        db.set_state(_EMBEDDING_PIN_STATE_KEY, current)
        log_info(
            f"Pinned embedding model for this store: "
            f"{current['model_name']} ({current['dimensions']}d)",
            prefix="📌"
        )
        return True

    if (pin.get("model_name") == current["model_name"]
            and int(pin.get("dimensions") or 0) == current["dimensions"]):
        return True

    log_error("=" * 60)
    log_error("EMBEDDING MODEL MISMATCH — refusing semantic memory")
    log_error("=" * 60)
    log_error(f"Store was built with: {pin.get('model_name')} ({pin.get('dimensions')}d)")
    log_error(f"Loaded model:         {current['model_name']} ({current['dimensions']}d)")
    log_error("")
    log_error("Stored embeddings and all similarity thresholds are specific")
    log_error("to the pinned model's metric space. Running with a different")
    log_error("model would silently corrupt the memory store.")
    log_error("")
    log_error("To switch models intentionally: re-embed every stored memory")
    log_error("with the new model, re-derive the similarity thresholds in")
    log_error("config.py, then update the 'embedding_model_pin' state row.")
    log_error("=" * 60)
    try:
        from core.health_ledger import record_health_event
        record_health_event(
            "memory", "critical",
            f"Embedding model mismatch: store pinned to "
            f"{pin.get('model_name')} ({pin.get('dimensions')}d), "
            f"loaded {current['model_name']} ({current['dimensions']}d)"
        )
    except Exception:
        pass
    return False


def is_model_loaded() -> bool:
    """Check if the embedding model is loaded."""
    with _model_lock:
        return _model is not None


def get_model_info() -> dict:
    """Get information about the loaded model."""
    with _model_lock:
        return {
            "loaded": _model is not None,
            "model_name": _model_name,
            "dimensions": _embedding_dimensions
        }
