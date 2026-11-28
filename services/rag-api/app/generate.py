"""Answer generation in three modes, streamed as simple events.

    scoped  - jurisdiction-partitioned retrieval (the design under test)
    naive   - one pooled search across all jurisdictions (typical RAG baseline)
    none    - no retrieval at all (model memory only)

Events yielded: {"type": "status"|"sources"|"delta"|"cite"|"done"|"error", ...}
"""
from __future__ import annotations

import re
import time
from typing import AsyncIterator

from . import bedrock, config, db, matrix, project as proj
from .retrieval import Passage, search_pooled, search_scoped
from .router import Route, route

SYSTEM_GROUNDED = """You are a geotechnical engineering assistant helping a consulting firm prepare geologic-hazard and geotechnical reports for a project whose sites fall under different local jurisdictions.

{project}

You are given numbered source passages. Each source's title starts with the jurisdiction it belongs to.

Rules:
- Requirements are jurisdiction-specific. State each jurisdiction's requirement separately and name the jurisdiction every time. Never apply one jurisdiction's requirement to another jurisdiction's site.
- Use only the provided sources for requirements, numbers, methods and definitions. Quote numbers and named methods exactly as written.
- If the sources for a jurisdiction do not address the point, say plainly that the loaded documents for that jurisdiction do not specify it. Do not fill the gap from another jurisdiction, from statewide guidance, or from general knowledge.
- Sources titled "Requirements matrix" are key values taken once from that city's full code, each with the sentence it came from. On those points they are complete: state the value exactly as given, and if an entry says the code does not specify something, say so even if no other passage mentions it.
- Sources from the Utah Geological Survey are statewide guidance, not local law. Use them for context and label them as guidance.
- When jurisdictions differ, show the difference directly; a compact table is welcome when comparing three or more items.
- Wording: refer to each authority by its name (for example "Draper City") or as "the city" or "the local code". Use the word "jurisdiction" sparingly, at most once or twice in an answer.
- Be concise and practical. Write for a practicing geotechnical engineer. Do not add a list of sources at the end.
{cite}
- This is decision support. Where a requirement drives design, remind the reader once, briefly, to confirm against the currently adopted code."""

# The naive baseline is what a typical RAG setup looks like: one pooled search on the raw
# question, a generic "answer from the documents" prompt, and no jurisdiction handling.
SYSTEM_NAIVE = """You are a geotechnical engineering assistant helping a consulting firm prepare geologic-hazard and geotechnical reports.

{project}

Answer the question using the provided sources. Be concise and practical. Write for a practicing geotechnical engineer. Do not add a list of sources at the end.
{cite}"""

SYSTEM_NONE = """You are a geotechnical engineering assistant helping a consulting firm prepare geologic-hazard and geotechnical reports for a project whose sites fall under different local jurisdictions.

{project}

Answer from your own knowledge. Be concise and practical. Write for a practicing geotechnical engineer."""

# Both retrieval setups get the same citing instruction, so they differ only in what is retrieved.
CITE_RULE = ("- Cite as you write: directly after each statement taken from a source, put that source's "
             "marker in square brackets, exactly as given, for example [S3] or [S3][S7]. Use only markers "
             "of sources you were given, and do not cite a source for something it does not say.")

# [S3], [S3, S7] or [S3][S7]; anything else in square brackets is ordinary text.
MARKER = re.compile(r"\[\s*S\d+(?:\s*,\s*S\d+)*\s*\]")

LIMIT_MESSAGE = ("The daily usage limit for this demo has been reached. It resets at midnight UTC. "
                 "Please try again tomorrow, or contact Caleb to raise the limit.")


def _source_block(n: int, p: Passage, plain: bool = False) -> str:
    """One passage as the model sees it, under the marker it must cite it by."""
    if plain:       # baseline: the document's own title and section, as a typical pipeline would pass
        head = f"[S{n}] {p.doc_title} | {p.section_path}"[:480]
    else:
        kind = "Statewide guidance, not local law." if p.layer == "state" else "Local requirement."
        head = f"[S{n}] {p.title[:480]}\n({p.doc_title}, pages {p.page_start}-{p.page_end}. {kind})"
    return f"{head}\n{p.text}"


def _file_for(url: str) -> str:
    return next((d["file"] for d in proj.manifest()["documents"] if d["url"] == url), "")


def _source(n: int, p: Passage) -> dict:
    return {"n": n, "id": p.id, "file": _file_for(p.url), "jurisdiction": p.jurisdiction, "jurisdiction_name": p.jurisdiction_name,
            "layer": p.layer, "title": p.title, "label": p.label, "doc_title": p.doc_title,
            "section": p.section_path,
            "pages": [p.page_start, p.page_end], "url": p.link, "text": p.text, "matrix": p.matrix}


def _text(content) -> str:
    return content if isinstance(content, str) else " ".join(
        b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text")


def retrieve(mode: str, messages: list[dict], project: dict) -> tuple[Route | None, list[Passage]]:
    """Run routing + retrieval for a mode. Returns passages in prompt order."""
    if mode == "none":
        return None, []
    if mode == "naive":                         # no routing, no query rewriting: just the question
        question = _text(messages[-1]["content"])[:config.MAX_MESSAGE_CHARS]
        return None, search_pooled(question, [question[:1000]])
    r = route(messages, project)
    if not r.needs_retrieval:
        return r, []
    state = project.get("state_guidance", []) if r.include_state else []
    by_j = search_scoped(r.question, r.queries, r.jurisdictions, state)
    pinned = matrix.rows(r.jurisdictions, r.parameters)      # exact lookup, independent of search
    ordered = [p for j in r.jurisdictions + state for p in pinned.get(j, []) + by_j.get(j, [])]
    return r, ordered


def build_request(mode: str, model_key: str, messages: list[dict], project: dict,
                  passages: list[Passage]) -> dict:
    """Arguments for bedrock.converse / converse_stream. Source n here is source n in the UI."""
    template = {"none": SYSTEM_NONE, "naive": SYSTEM_NAIVE}.get(mode, SYSTEM_GROUNDED)
    system = template.format(project=proj.describe(project), cite=CITE_RULE)
    turns = [{"role": m["role"], "content": _text(m["content"])[:config.MAX_MESSAGE_CHARS]}
             for m in messages[:-1][-config.MAX_HISTORY_MESSAGES:]
             if m["role"] in ("user", "assistant") and _text(m["content"]).strip()]
    question = _text(messages[-1]["content"])[:config.MAX_MESSAGE_CHARS]
    if passages:
        sources = "\n\n".join(_source_block(i + 1, p, plain=(mode == "naive")) for i, p in enumerate(passages))
        question = f"Sources:\n\n{sources}\n\nQuestion: {question}"
    turns.append({"role": "user", "content": question})
    history: list[dict] = []          # the API needs strict user/assistant alternation, user first
    for t in turns:
        if history and history[-1]["role"] == t["role"]:
            history[-1]["content"] += "\n\n" + t["content"]
        elif history or t["role"] == "user":
            history.append(dict(t))
    return {"model": config.ANSWER_MODELS[model_key], "system": system, "messages": history,
            "max_tokens": config.MAX_OUTPUT_TOKENS}


def split_markers(buffer: str, count: int, final: bool = False) -> tuple[list[dict], str]:
    """Turn streamed text into events, pulling citation markers out of the prose.

    Returns (events, text still held back). Text after an unclosed "[" is held until the
    bracket closes, so a marker split across two chunks is still recognised.
    """
    events: list[dict] = []
    pos = 0
    for m in MARKER.finditer(buffer):
        if m.start() > pos:
            events.append({"type": "delta", "text": buffer[pos:m.start()]})
        cited: list[int] = []
        for n in (int(x) for x in re.findall(r"\d+", m.group(0))):
            if 1 <= n <= count and n not in cited:      # a marker for a source that was never given is dropped
                cited.append(n)
        if cited:
            events.append({"type": "cite", "sources": cited})
        pos = m.end()
    rest = buffer[pos:]
    hold = ""
    if not final:
        cut = rest.rfind("[")
        if cut != -1 and "]" not in rest[cut:] and len(rest) - cut <= 40:
            rest, hold = rest[:cut], rest[cut:]
    if rest:
        events.append({"type": "delta", "text": rest})
    return events, hold


def strip_markers(text: str) -> str:
    return MARKER.sub("", text)


async def answer(mode: str, model_key: str, messages: list[dict],
                 project_id: str = "wasatch-front-portfolio") -> AsyncIterator[dict]:
    started = time.monotonic()
    project = proj.load(project_id)
    question = _text(messages[-1]["content"])

    # Refuse before spending anything if this request could not fit in what is left today.
    recent = messages[-(config.MAX_HISTORY_MESSAGES + 1):]
    estimate = (sum(min(len(_text(m["content"])), config.MAX_MESSAGE_CHARS) for m in recent) // 3
                + config.MAX_OUTPUT_TOKENS
                + (0 if mode == "none" else config.RETRIEVAL_TOKEN_ALLOWANCE))
    if not db.reserve_tokens(estimate, config.DAILY_TOKEN_LIMIT):
        yield {"type": "delta", "text": LIMIT_MESSAGE}
        yield {"type": "done", "usage": {}, "limited": True}
        return

    import asyncio
    if mode != "none":
        yield {"type": "status", "text": "Finding the relevant codes", "done": False}
    r, passages = await asyncio.to_thread(retrieve, mode, messages, project)
    if mode != "none":
        if mode == "scoped":
            names = ", ".join(proj.jurisdiction_name(j) for j in r.jurisdictions)
            label = f"Searched separately: {names}" + (" + statewide guidance" if r.include_state else "")
        else:
            label = "Searched all documents as one pool"
        yield {"type": "status", "text": f"{label} ({len(passages)} passages)", "done": True}
        yield {"type": "sources", "sources": [_source(i + 1, p) for i, p in enumerate(passages)]}

    request = build_request(mode, model_key, messages, project, passages)
    usage = {"input_tokens": 0, "output_tokens": 0}
    try:
        held = ""
        stop = ""
        async for piece in bedrock.converse_stream(**request):
            if piece.get("done"):
                usage = {"input_tokens": piece["input_tokens"], "output_tokens": piece["output_tokens"]}
                stop = piece["stop_reason"]
                continue
            events, held = split_markers(held + piece["text"], len(passages))
            for event in events:
                yield event
        for event in split_markers(held, len(passages), final=True)[0]:
            yield event
        if stop == "content_filtered":
            yield {"type": "delta", "text": "\n\nThe model declined to answer this request."}
        elif stop == "max_tokens":
            yield {"type": "delta", "text": "\n\n_(Answer cut off at the length limit.)_"}
    except Exception as exc:                    # surface a readable error in the chat
        yield {"type": "error", "text": f"The model call failed: {type(exc).__name__}: {str(exc)[:300]}"}
        # Real usage is unknown after a failure, so the reservation stays counted in full.
        usage = {"input_tokens": estimate, "output_tokens": 0}

    latency = int((time.monotonic() - started) * 1000)
    await asyncio.to_thread(db.settle_usage, estimate, usage["input_tokens"], usage["output_tokens"])
    await asyncio.to_thread(
        db.log_request, mode=mode, model=request["model"], question=question[:2000],
        route=r.dict() if r else None, chunk_ids=[p.id for p in passages],
        input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"], latency_ms=latency)
    yield {"type": "done", "usage": usage, "latency_ms": latency, "route": r.dict() if r else None}
