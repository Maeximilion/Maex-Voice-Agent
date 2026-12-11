# The sanitiser of menu uploads (#572, docs/23 §9): Pillow and pypdfium2 (its
# PDF renderer ships inside the wheel, no system package) and one script.
# Started by deploy/docker-compose.operator.yml with no network, a read-only
# root, no capability and its own user; nothing here runs as root.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

COPY requirements.txt /app/
RUN pip install --no-cache-dir --require-hashes -r /app/requirements.txt
COPY sanitiser.py /app/

USER 10001:10001
CMD ["python", "-I", "/app/sanitiser.py"]
