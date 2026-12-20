# syntax=docker/dockerfile:1
FROM python:3.12-slim

# The ATor dashboard and search page, served as the UI. Pinned to a tested upstream commit;
# bump it with --build-arg ATOR_REF=<commit>.
ARG ATOR_REF=d95bc222033cc2ceaaa552199af01173770ef01c
ADD --keep-git-dir=false https://github.com/Project-ELYX/ATor.git#${ATOR_REF}:docs /usr/share/ator/site

COPY pyproject.toml README.md /build/
COPY src /build/src
RUN pip install --no-cache-dir /build && rm -rf /build

ENV PYTHONUNBUFFERED=1 \
    ATOR_DATA_DIR=/data \
    ATOR_SITE_DIR=/usr/share/ator/site

# 568 is TrueNAS's "apps" user; override with `user:` in compose elsewhere.
USER 568:568
VOLUME /data
EXPOSE 8080
ENTRYPOINT ["ator-local"]
CMD ["serve"]
