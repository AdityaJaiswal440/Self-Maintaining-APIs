# L2 sandbox image: Python only, non-root, no package installer. Customer code is never copied in.
# Build once per host, before verification:
#   docker build -t patchwright-sandbox:1 -f src/patchwright/verify/sandbox.Dockerfile src/patchwright/verify
FROM python:3.11-slim
RUN groupadd --gid 10001 sandbox \
 && useradd --uid 10001 --gid 10001 --no-create-home --home-dir /tmp sandbox \
 && python -m pip uninstall --yes --root-user-action=ignore pip
USER 10001:10001
WORKDIR /work
