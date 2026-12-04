# Build context is the repository root so the versioned prompts/ and eval/ folders can be copied in.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 SERVICE_NAME=ai-assistant-service TIKTOKEN_CACHE_DIR=/opt/tiktoken
WORKDIR /app
COPY services/ai-assistant-service/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && python -c "import tiktoken; tiktoken.get_encoding('o200k_base')"
COPY services/ai-assistant-service/ /app/
COPY prompts /app/prompts
COPY eval /app/eval
RUN useradd --system --uid 10001 appuser && mkdir -p /app/data && chown -R appuser /app /opt/tiktoken
USER appuser
EXPOSE 8000
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
