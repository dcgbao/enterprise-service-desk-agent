"""Token counts for the configured embedding model."""

import tiktoken


def embedding_token_count(model: str, text: str) -> int:
    # OpenAIEmbeddings sends raw text with its automatic splitting disabled.
    encoding = tiktoken.get_encoding(tiktoken.encoding_name_for_model(model))
    return len(encoding.encode_ordinary(text))
