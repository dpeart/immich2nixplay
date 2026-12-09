FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    CONFIG=/config/config.yaml

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY immich2nixplay.py .

# config.yaml and state.json live here (map to /mnt/user/appdata/immich2nixplay on Unraid)
VOLUME ["/config"]

ENTRYPOINT ["python", "/app/immich2nixplay.py"]
