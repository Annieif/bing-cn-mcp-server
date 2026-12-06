FROM python:3.12-slim

WORKDIR /app
COPY lite/server.py lite/client.py ./lite/

ENV PORT=8765
EXPOSE 8765

CMD ["sh", "-c", "python lite/server.py --http --host=0.0.0.0 --port=${PORT:-8765}"]
