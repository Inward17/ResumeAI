"""
Download the ML models the backend loads on first use, so a fresh container
doesn't fetch ~1.9 GB on its first resume upload or GitHub check.

The Dockerfile runs this at build time (skip with --build-arg PREFETCH_MODELS=0).
It runs before the app code is copied, so it can't import the app; the names
below are checked against the app's constants in tests/test_deploy.py.
Files land where the app looks: HF_HOME (transformers) and FASTEMBED_CACHE_PATH
(fastembed), both set in the Dockerfile.
"""

# app/services/embedding_service.py EMBEDDING_MODEL (fastembed, ONNX, ~90 MB)
FASTEMBED_MODEL = "sentence-transformers/all-MiniLM-L6-v2"
# app/services/github_services_v2/config.py CODEBERT_MODEL (~500 MB) and BGE_MODEL (~1.3 GB),
# each at the commit the app pins (CODEBERT_REVISION, BGE_REVISION)
TRANSFORMERS_MODELS = (
    ("microsoft/codebert-base", "3b0952feddeffad0063f274080e3c23d75e7eb39"),
    ("BAAI/bge-large-en-v1.5", "d4aa6901d3a41ba39fb536a557fa166f842b0e09"),
)


def main():
    from fastembed import TextEmbedding
    from transformers import AutoModel, AutoTokenizer

    TextEmbedding(model_name=FASTEMBED_MODEL)
    # The same calls the app makes, so exactly the files it needs are cached
    for name, revision in TRANSFORMERS_MODELS:
        AutoTokenizer.from_pretrained(name, revision=revision)
        AutoModel.from_pretrained(name, revision=revision)
        print(f"cached {name}", flush=True)


if __name__ == "__main__":
    main()
