FROM python:3.12-slim

RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin appuser

WORKDIR /app
COPY jf-auth-gate.py /app/jf-auth-gate.py
RUN chmod 0755 /app/jf-auth-gate.py

USER appuser
EXPOSE 8097

CMD ["python3", "/app/jf-auth-gate.py"]
