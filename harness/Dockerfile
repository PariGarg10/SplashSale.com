# Harness image: data generator, load/chaos tools, checker, benchmarks.
# It copies app/ only so the benchmarks can import the allocation and stock code directly.
FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/srv
WORKDIR /srv/harness
COPY requirements.txt /srv/requirements.txt
RUN pip install --no-cache-dir -r /srv/requirements.txt
COPY app /srv/app
COPY harness /srv/harness
CMD ["python", "check.py"]
