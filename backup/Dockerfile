# Backup sidecar for ocellio (ADR-BR 06ad35e1, WP-BR1a): pg_dump | age, nothing else.
# pg_dump matches the server major (pgvector/pgvector:pg16); base pinned by digest,
# age pinned to the Alpine package version.
FROM postgres:16-alpine@sha256:721873c34ceb9f8d8fc265984940dc982404c105f19ad51be9fdc5970a6080ea

RUN apk add --no-cache age=1.3.2-r1

COPY --chmod=0755 ocellio-backup.sh /usr/local/bin/ocellio-backup

# Self-hosting mounts a named volume at /backup; it takes this ownership.
RUN mkdir -p /backup && chown postgres:postgres /backup

USER postgres
ENTRYPOINT ["/usr/local/bin/ocellio-backup"]
CMD ["loop"]
