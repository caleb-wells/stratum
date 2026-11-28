"""Thin Bedrock helpers: embeddings, re-ranking, and text generation through the Converse API."""
from __future__ import annotations

import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from typing import AsyncIterator

import boto3
from botocore.config import Config

from . import config


@lru_cache
def runtime():
    return boto3.client("bedrock-runtime", region_name=config.AWS_REGION,
                        config=Config(retries={"max_attempts": 5, "mode": "adaptive"}))


def _converse_args(model: str, system: str, messages: list[dict], max_tokens: int) -> dict:
    """`messages` are plain {"role", "content": str} turns."""
    args = {"modelId": model, "inferenceConfig": {"maxTokens": max_tokens},
            "messages": [{"role": m["role"], "content": [{"text": m["content"]}]} for m in messages]}
    if system:
        args["system"] = [{"text": system}]
    return args


def converse(model: str, system: str, messages: list[dict], max_tokens: int) -> dict:
    """One complete reply: {"text", "input_tokens", "output_tokens", "stop_reason"}."""
    resp = runtime().converse(**_converse_args(model, system, messages, max_tokens))
    text = "".join(b.get("text", "") for b in resp["output"]["message"]["content"])
    return {"text": text, "input_tokens": resp["usage"]["inputTokens"],
            "output_tokens": resp["usage"]["outputTokens"], "stop_reason": resp["stopReason"]}


async def converse_stream(model: str, system: str, messages: list[dict],
                          max_tokens: int) -> AsyncIterator[dict]:
    """Stream a reply as {"text": ...} pieces, then one {"done": True, ...usage} event.

    boto3 streams synchronously, so the call runs on a worker thread and hands events over.
    """
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue = asyncio.Queue()

    def work() -> None:
        final = {"done": True, "input_tokens": 0, "output_tokens": 0, "stop_reason": ""}
        try:
            resp = runtime().converse_stream(**_converse_args(model, system, messages, max_tokens))
            for event in resp["stream"]:
                if "contentBlockDelta" in event:
                    piece = event["contentBlockDelta"]["delta"].get("text")
                    if piece:
                        loop.call_soon_threadsafe(queue.put_nowait, {"text": piece})
                elif "messageStop" in event:
                    final["stop_reason"] = event["messageStop"].get("stopReason", "")
                elif "metadata" in event:
                    usage = event["metadata"].get("usage", {})
                    final["input_tokens"] = usage.get("inputTokens", 0)
                    final["output_tokens"] = usage.get("outputTokens", 0)
            loop.call_soon_threadsafe(queue.put_nowait, final)
        except Exception as exc:
            loop.call_soon_threadsafe(queue.put_nowait, exc)

    threading.Thread(target=work, daemon=True).start()
    while True:
        item = await queue.get()
        if isinstance(item, Exception):
            raise item
        yield item
        if item.get("done"):
            return


def embed(text: str) -> list[float]:
    body = json.dumps({"inputText": text[:20000], "dimensions": config.EMBED_DIMS, "normalize": True})
    resp = runtime().invoke_model(modelId=config.EMBED_MODEL, body=body)
    return json.loads(resp["body"].read())["embedding"]


def embed_many(texts: list[str], workers: int = 8) -> list[list[float]]:
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(embed, texts))


def rerank(query: str, documents: list[str], top_n: int) -> list[tuple[int, float]]:
    """Return (original index, relevance score) for the best `top_n` documents."""
    if not documents:
        return []
    body = json.dumps({"api_version": 2, "query": query, "documents": documents,
                       "top_n": min(top_n, len(documents))})
    resp = runtime().invoke_model(modelId=config.RERANK_MODEL, body=body)
    return [(r["index"], r["relevance_score"]) for r in json.loads(resp["body"].read())["results"]]
