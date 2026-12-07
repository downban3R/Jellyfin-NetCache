FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /var/lib/jellyfin-cache

COPY scheduler.py /usr/local/bin/scheduler.py
COPY jf-prewarm.py /usr/local/bin/jf-prewarm.py
COPY jf-cache-status /usr/local/bin/jf-cache-status

RUN chmod 0755 /usr/local/bin/scheduler.py /usr/local/bin/jf-prewarm.py /usr/local/bin/jf-cache-status \
    && ln -sf /usr/local/bin/jf-prewarm.py /usr/local/bin/jf-prewarm

WORKDIR /var/lib/jellyfin-cache

CMD ["python3", "/usr/local/bin/scheduler.py"]
