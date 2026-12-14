# Образ сервиса агента. Тот же образ запускает и веб-интерфейс (см. docker-compose.yml).
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .
EXPOSE 8000 8501
# Состояние (out/state.db), журнал и календари лежат в /app/out — в compose это папка out/ снаружи контейнера.
CMD ["uvicorn", "visa_agent.service:app", "--host", "0.0.0.0", "--port", "8000"]
