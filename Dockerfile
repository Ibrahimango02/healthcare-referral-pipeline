FROM python:3.13.0-slim

ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt .

RUN pip install --no-cache-dir -r requirements.txt

COPY intake/ intake/

CMD ["python", "-m", "intake.worker"]