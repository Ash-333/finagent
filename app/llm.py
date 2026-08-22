"""Provider-neutral LLM access.

Everything model-related funnels through here. Swapping providers is an env
change (FINANCE_LLM_PROVIDER / FINANCE_LLM_MODEL) plus installing that
provider's adapter package — no call site changes.
"""
from __future__ import annotations

import logging
from functools import lru_cache
from typing import TypeVar

from langchain.chat_models import init_chat_model
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel

from app.config import get_settings

log = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


@lru_cache
def get_llm() -> BaseChatModel:
    s = get_settings()
    return init_chat_model(
        s.finance_llm_model,
        model_provider=s.finance_llm_provider,
        temperature=s.finance_llm_temperature,
    )


def extract(schema: type[T], system: str, content: str) -> T:
    """Run one structured-extraction call and return a validated `schema`.

    `with_structured_output` is the portable seam: every provider adapter
    implements it, using native tool-calling or JSON mode as available.
    """
    structured = get_llm().with_structured_output(schema)
    result = structured.invoke(
        [SystemMessage(content=system), HumanMessage(content=content)]
    )
    if not isinstance(result, schema):  # defensive: some adapters return dicts
        result = schema.model_validate(result)
    return result


def extract_batched(schema: type[T], system: str, chunks: list[str]) -> list[T]:
    """Extract over several chunks concurrently.

    Statement PDFs routinely exceed a comfortable single-call window, so pages
    are chunked upstream and stitched back together by the caller.
    """
    if not chunks:
        return []
    structured = get_llm().with_structured_output(schema)
    payloads = [
        [SystemMessage(content=system), HumanMessage(content=c)] for c in chunks
    ]
    results = structured.batch(payloads, config={"max_concurrency": 4})
    out: list[T] = []
    for r in results:
        out.append(r if isinstance(r, schema) else schema.model_validate(r))
    return out
