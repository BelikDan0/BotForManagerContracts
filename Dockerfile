FROM python:3.14-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

COPY requirements.txt .
RUN pip install --no-cache-dir --default-timeout=100 --retries=15 --resume-retries=15 -r requirements.txt

COPY . .

CMD ["sh", "-c", "alembic upgrade head && python -m src.bot.main"]