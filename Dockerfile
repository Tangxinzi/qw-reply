FROM python:3.12-slim
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 QW_DATA=/app/data QW_BIND=0.0.0.0
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
RUN useradd -u 10001 -M service && mkdir /app/data && chown service /app/data
COPY *.py ./
COPY static ./static
USER service
EXPOSE 8765
CMD ["python", "app.py"]
