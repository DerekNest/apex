# Build context is apex/services/ (the whole monorepo-of-services root),
# not this directory — dashboard imports from common/, validation/,
# risk_execution/, and signal_service/ as sibling packages, so the image
# needs all of them, not just dashboard/. See docker-compose.yml's
# `build: {context: ., dockerfile: dashboard/Dockerfile}`.
#
# python:3.12-slim, not 3.14: matches Wissehr's own base image choice
# (backend/Dockerfile), and requirements.txt's pins were resolved against
# this repo's local Python 3.14 dev environment — re-resolve them if a
# build against this image ever fails to find a wheel, per that file's
# own header comment.
FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt ./

# torch's default PyPI wheel on Linux drags in the full CUDA/GPU dependency
# chain (nvidia-cublas alone is 542MB) even though this image never runs
# on a GPU — confirmed by actually building without this step first: the
# resulting image was 9.56GB, almost entirely nvidia-*/cuda-* packages.
# Installing the CPU-only build FIRST, from PyTorch's own CPU wheel index,
# means the `torch==2.12.1` requirement in requirements.txt (no local
# version tag) is already satisfied by the time `pip install -r
# requirements.txt` runs — PEP 440 matches `2.12.1+cpu` against a bare
# `==2.12.1` specifier, so pip sees it as satisfied and doesn't pull the
# GPU build over it. Scoped to this one RUN line, not requirements.txt
# itself, so local dev (macOS, no CUDA wheels to begin with) is unaffected.
RUN pip install --no-cache-dir torch==2.12.1 --index-url https://download.pytorch.org/whl/cpu
RUN pip install --no-cache-dir -r requirements.txt

COPY . .
EXPOSE 8000
CMD ["uvicorn", "dashboard.main:app", "--host", "0.0.0.0", "--port", "8000"]
