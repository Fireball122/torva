FROM python:3.13-slim

# adb installs the app on displays; the others are used by the PC, disk and backup tools.
RUN apt-get update \
 && apt-get install -y --no-install-recommends adb iputils-ping openssh-client openssl \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY server/requirements.txt server/
# The CPU build of torch first: the default one brings gigabytes of CUDA. It is only used to train wake words.
RUN pip install --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu \
 && pip install --no-cache-dir -r server/requirements.txt

COPY server server
COPY scripts scripts
COPY apps apps

# Everything Torva writes goes under /app/data, so the container can run as any user.
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 HOME=/app/data/home HF_HOME=/app/data/models/huggingface
EXPOSE 8765
CMD ["python", "-m", "server"]
