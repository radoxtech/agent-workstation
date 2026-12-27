# MCP server that reads web pages. It sees no files and no tokens, and it refuses
# addresses that are not public.
# Update: change requirements.in, then
#   uv pip compile --universal --python-version 3.14 --generate-hashes --no-header \
#     -o requirements.txt requirements.in
FROM python:3.14-slim@sha256:6d1ef73b35eb9aa9e2e268517bc82e2e8ec7a74dbac397b46c70b020331084d0

COPY mcp-fetch/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes --root-user-action=ignore -r /tmp/requirements.txt

USER nobody
ENV HOME=/tmp HOST=0.0.0.0 PORT=8000
EXPOSE 8000
CMD ["mcp-server-fetch", "--transport", "streamable-http", "--no-readability-js"]
