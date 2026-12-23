FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY convertors/ ./convertors/
COPY main.py xml_gar.py rs_env.py rs_logger.py ./

RUN mkdir -p /data/archives /data/tmp /app/logs

ENTRYPOINT ["python", "/app/main.py"]