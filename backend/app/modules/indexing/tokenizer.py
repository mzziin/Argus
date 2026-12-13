from functools import cache
from hashlib import sha256
from pathlib import Path

from tokenizers import Tokenizer

from app.integrations.git import SnapshotError

TOKEN_LIMIT = 512
_ASSET = Path(__file__).resolve().parents[3] / "assets" / "jina-code-tokenizer.json"
_SHA256 = "b01c78a902aa4facb2f47f95449f48e2f7bbfea5d2472ee2f6ce92323c6f86e5"


@cache
def _load_tokenizer(path: Path) -> Tokenizer:
    asset = path.read_bytes()
    if sha256(asset).hexdigest() != _SHA256:
        raise ValueError("Tokenizer asset checksum mismatch")
    tokenizer = Tokenizer.from_str(asset.decode("utf-8"))
    tokenizer.no_truncation()
    tokenizer.no_padding()
    return tokenizer


def count_source_tokens(text: str) -> int:
    try:
        return len(_load_tokenizer(_ASSET).encode(text, add_special_tokens=True))
    except Exception:  # noqa: BLE001 - tokenizer errors must not expose paths or source
        raise SnapshotError("Could not tokenize source file") from None
