FROM python:3.13-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Database and outbox live on a mounted volume so they survive redeploys.
ENV HITL_DB=/data/hitl.db HITL_OUTBOX=/data/outbox PORT=8000
RUN mkdir -p /data
EXPOSE 8000
CMD gunicorn wsgi:app --workers 1 --threads 8 --bind 0.0.0.0:${PORT} --timeout 180
