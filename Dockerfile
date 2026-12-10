FROM python:3.10-slim

WORKDIR /usr/src/app
COPY pyproject.toml README.md cache.py timeprox.py ./
RUN pip install --no-cache-dir .

EXPOSE 3000
CMD ["timeprox"]
