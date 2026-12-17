# The handwriting reader: Qwen3-VL-8B-Instruct (Apache-2.0, Q4_K_M quantization by Qwen) served by llama.cpp's
# llama-server (MIT) on the CPU. It reads, at night, the lines Tesseract read badly and the line classifier says are
# handwritten (soroka/pipeline/handwriting.py). Built once into its own image (soroka-reader:<version>, see
# ensure.sh): the model files are 5.8 GB, downloaded once and checked, not on every backend build.
# Measured on 36 handwritten Russian lines of this archive: 14% of the letters wrong (Tesseract 59%), ~25 s a line
# on 3 cores.
FROM ghcr.io/ggml-org/llama.cpp:server@sha256:bb30a85b3f1963cb1b731c0dc989a6762a5e9cfbb19005796aa0ee9cd8e01ba1
ARG HF=https://huggingface.co/Qwen/Qwen3-VL-8B-Instruct-GGUF/resolve/f982a07559d4a2f6c8744d840bf6fccab30eea96
RUN mkdir -p /models \
    && curl -fsSL -o /models/model.gguf $HF/Qwen3VL-8B-Instruct-Q4_K_M.gguf \
    && curl -fsSL -o /models/mmproj.gguf $HF/mmproj-Qwen3VL-8B-Instruct-Q8_0.gguf \
    && echo "67d1659bfe71b89d50b45a4ad1a9e5b997e5bb16ce5da66a6a6167abd569e9e2  /models/model.gguf" | sha256sum -c \
    && echo "c6ba85508d82f42590e6eb77d5340369ab6fecf107a7561d809523d8aa5f3bfd  /models/mmproj.gguf" | sha256sum -c
