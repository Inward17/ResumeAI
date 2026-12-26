"""Embedding service for ResumeAI: the three models behind one OpenAI-compatible route.

Runs as a Gradio Space on ZeroGPU hardware, the only compute Space a free account can create.
The models run on the Space's CPU, so requests use none of the daily GPU quota.
POST /v1/embeddings {"input": [...], "model": "<name below>"} with "Authorization: Bearer <MODEL_API_KEY>".
Texts are never logged or stored.
"""
import hmac
import os
import threading

import gradio as gr
import numpy as np
import spaces
import torch
from fastapi import HTTPException, Request
from fastembed import TextEmbedding
from starlette.concurrency import run_in_threadpool
from transformers import AutoModel, AutoTokenizer

API_KEY = os.environ["MODEL_API_KEY"]  # no key, no service: the Space is public
MINILM = "sentence-transformers/all-MiniLM-L6-v2"
# Same models, commits and pooling (first token, normalised) as app/services/github_services_v2
PINNED = {
    "microsoft/codebert-base": "3b0952feddeffad0063f274080e3c23d75e7eb39",
    "BAAI/bge-large-en-v1.5": "d4aa6901d3a41ba39fb536a557fa166f842b0e09",
}
# The backend never sends more than 16 texts (MAX_REMOTE_TEXTS); more could outlast its timeout
MAX_INPUTS, MAX_BODY = 16, 4_000_000
BATCH = 4  # about 6 s for BGE-large: the longest another request waits for its turn
torch.set_num_threads(2)

minilm = TextEmbedding(MINILM)
loaded = {name: (AutoTokenizer.from_pretrained(name, revision=rev), AutoModel.from_pretrained(name, revision=rev).eval())
          for name, rev in PINNED.items()}
# One batch at a time (two would fight over the same CPU cores), and taken per batch, so saving a job
# waits for a few seconds of a code check, not for all of it
busy = threading.Lock()


def embed(model: str, texts: list[str]) -> list[list[float]]:
    if model == MINILM:
        with busy:
            return [v.tolist() for v in minilm.embed(texts)]
    tokenizer, net = loaded[model]
    out = []
    for i in range(0, len(texts), BATCH):
        batch = tokenizer(texts[i:i + BATCH], padding=True, truncation=True, max_length=512, return_tensors="pt")
        with busy, torch.no_grad():
            out.append(net(**batch).last_hidden_state[:, 0, :].numpy())
    vectors = np.vstack(out)
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    return (vectors / np.where(norms == 0, 1, norms)).tolist()


async def embeddings(request: Request):
    sent = request.headers.get("authorization", "").encode()
    if not hmac.compare_digest(sent, f"Bearer {API_KEY}".encode()):
        raise HTTPException(401, "Bad key")
    if int(request.headers.get("content-length") or MAX_BODY + 1) > MAX_BODY:
        raise HTTPException(413, "Too large")
    try:
        body = await request.json()
        texts, model = body["input"], body.get("model", MINILM)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise HTTPException(422, "Send {input: [text, ...], model}")
    if not (isinstance(texts, list) and 0 < len(texts) <= MAX_INPUTS and all(isinstance(t, str) for t in texts)):
        raise HTTPException(422, f"input must be 1-{MAX_INPUTS} texts")
    if model != MINILM and model not in PINNED:
        raise HTTPException(422, "Unknown model")
    vectors = await run_in_threadpool(embed, model, texts)
    return {"object": "list", "model": model,
            "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors)]}


@spaces.GPU(duration=5)
def gpu_check():  # ZeroGPU refuses to start a Space without a GPU function; nothing calls this one
    return "ok"


with gr.Blocks(title="ResumeAI models") as demo:
    gr.Markdown("Embedding service for ResumeAI. There is nothing to use on this page.")
    gr.Button("GPU check").click(gpu_check, outputs=gr.Textbox())

app, _, _ = demo.launch(server_name="0.0.0.0", server_port=7860, prevent_thread_lock=True, show_error=False)
app.add_api_route("/v1/embeddings", embeddings, methods=["POST"])
app.add_api_route("/health", lambda: {"status": "ok"}, methods=["GET"])
for _ in range(2):  # ahead of Gradio's catch-all page route
    app.router.routes.insert(0, app.router.routes.pop())
demo.block_thread()
