"""Sentence-aware, token-sized chunking with overlap. Chunks may span pages; each chunk keeps page_start/page_end."""
import re
from dataclasses import dataclass

from tokens import encoder

SENTENCE_SPLIT = re.compile(r"(?<=[.!?:;])\s+|\n+")


@dataclass
class Chunk:
    index: int
    text: str
    page_start: int
    page_end: int
    tokens: int


def _units(pages: list[tuple[int, str]], max_unit: int) -> list[tuple[int, str, int]]:
    """Split pages into sentences (page, text, tokens); sentences longer than a chunk are split by tokens."""
    enc = encoder()
    units = []
    for page, text in pages:
        for sentence in SENTENCE_SPLIT.split(text):
            sentence = sentence.strip()
            if not sentence:
                continue
            toks = enc.encode(sentence, disallowed_special=())
            if len(toks) <= max_unit:
                units.append((page, sentence, len(toks)))
            else:
                for i in range(0, len(toks), max_unit):
                    piece = enc.decode(toks[i:i + max_unit])
                    units.append((page, piece, len(toks[i:i + max_unit])))
    return units


def chunk_pages(pages: list[tuple[int, str]], chunk_size: int, overlap: int) -> list[Chunk]:
    if chunk_size <= 0 or overlap < 0 or overlap >= chunk_size:
        raise ValueError("Require chunk_size > overlap >= 0")
    units = _units(pages, chunk_size)
    chunks: list[Chunk] = []
    current: list[tuple[int, str, int]] = []
    size = 0
    for unit in units:
        if current and size + unit[2] > chunk_size:
            chunks.append(_make(len(chunks), current))
            # carry the trailing sentences (up to `overlap` tokens) into the next chunk
            carry, carry_size = [], 0
            for u in reversed(current):
                if carry_size + u[2] > overlap:
                    break
                carry.insert(0, u)
                carry_size += u[2]
            current, size = carry, carry_size
        current.append(unit)
        size += unit[2]
    if current:  # after every flush a new unit is appended, so `current` always holds unseen text here
        chunks.append(_make(len(chunks), current))
    return chunks


def _make(index: int, units: list[tuple[int, str, int]]) -> Chunk:
    return Chunk(index=index, text=" ".join(u[1] for u in units), page_start=units[0][0], page_end=units[-1][0],
                 tokens=sum(u[2] for u in units))
