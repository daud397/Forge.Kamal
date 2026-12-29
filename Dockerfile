# Flat layout: every module sits at the repo root, so GitHub's web uploader
# can't lose the directory structure.
FROM python:3.12-slim

# trimesh needs these to read GLB and 3MF. STL works without them; the others
# fail at import time.
RUN apt-get update && apt-get install -y --no-install-recommends \
        libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Dependencies first, so editing a module doesn't reinstall scipy every build.
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY *.py ./
COPY index.html styles.css fonts.css *.woff2 app.js studio.js sharpen_x4.onnx ./

# Attach a Railway volume mounted at /app/data. No VOLUME directive here:
# Railway's builder rejects it outright and the build fails validation before
# any layer is built. The mount is configured in the dashboard instead.
RUN mkdir -p /app/data

ENV PORT=8000
# Railway's edge proxy is the one hop in front of the container. Without this
# the login rate limit sees every user as the proxy's address.
ENV TRUSTED_PROXY_HOPS=1
EXPOSE 8000

# Shell form so $PORT expands.
CMD uvicorn main:app --host 0.0.0.0 --port ${PORT}
