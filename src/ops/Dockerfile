FROM python:3.12-alpine

# Unbuffered so request and error lines reach `docker compose logs ops` as they
# happen, not when a block buffer fills.
ENV PYTHONUNBUFFERED=1

# Pinned exactly, like luckperms-init's PyYAML: the console client is the one
# dependency, and a silent major bump of a protocol library is not a rebuild
# surprise worth having.
RUN pip install --no-cache-dir "websockets==17.4"

COPY ops.py /ops.py

# Nothing here needs root: it binds an unprivileged port, reads a mounted file,
# and talks HTTP and websockets to other containers.
USER nobody

EXPOSE 8080

ENTRYPOINT ["python3", "/ops.py"]
