FROM python:3.11-slim

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd -g 1000 botuser \
    && useradd -m -u 1000 -g 1000 botuser

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=botuser:botuser config.py db.py media.py tiktok.py worker.py handlers.py webapp.py webapp.html main.py ./

RUN mkdir -p /app/data /tmp/tiktok_jobs \
    && chown -R botuser:botuser /app/data /tmp/tiktok_jobs

USER botuser

EXPOSE 8095

CMD ["python", "main.py"]
