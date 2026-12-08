# One image for the API replicas, the mock payment provider and the test runner.
FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY app ./app
COPY mockpay ./mockpay
RUN useradd --create-home splashsale
USER splashsale
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]

FROM base AS test
USER root
COPY requirements-dev.txt .
RUN pip install --no-cache-dir -r requirements-dev.txt
COPY tests ./tests
COPY harness ./harness
COPY pytest.ini .
RUN chown -R splashsale /srv
USER splashsale
CMD ["pytest"]
