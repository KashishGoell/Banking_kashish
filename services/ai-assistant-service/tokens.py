"""Token counting with tiktoken (o200k_base = GPT-4o family tokenizer; encodings are baked into the image)."""
import os
from functools import lru_cache

import tiktoken


@lru_cache
def encoder():
    return tiktoken.get_encoding(os.getenv("TOKENIZER_ENCODING", "o200k_base"))


def count_tokens(text: str) -> int:
    return len(encoder().encode(text or "", disallowed_special=()))


def truncate_tokens(text: str, max_tokens: int) -> str:
    tokens = encoder().encode(text or "", disallowed_special=())
    return text if len(tokens) <= max_tokens else encoder().decode(tokens[:max_tokens])


def estimate_cost(prompt_tokens: int, completion_tokens: int, embedding_tokens: int, settings) -> float:
    return round(prompt_tokens / 1e6 * settings.price_input_per_1m
                 + completion_tokens / 1e6 * settings.price_output_per_1m
                 + embedding_tokens / 1e6 * settings.price_embedding_per_1m, 8)
