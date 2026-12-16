FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt && useradd --uid 10001 --no-create-home appuser
RUN install -d -o 10001 -g 10001 -m 0700 /data
COPY __init__.py app.py arena.py arena_protocol.py defense_protocol.py storefront.py memos.py releases.py storage.py ./training_service/
COPY templates/catalog.html templates/notes.html templates/memos.html templates/releases.html templates/arena.html ./training_service/templates/
COPY static/team-service.css ./training_service/static/
USER 10001:10001
EXPOSE 5000
CMD ["python", "-m", "training_service.app"]
