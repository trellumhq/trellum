# Proposal only. PROBE_BASE must be an operator-reviewed Python image @sha256.
# No build/download occurs through the qualification CLI.
ARG PROBE_BASE
FROM ${PROBE_BASE}
USER 0:0
COPY guest.py.txt /probe/guest.py
RUN mkdir -p /input /work && printf 'synthetic-guest-v1\n' > /.trellum-qualification-guest \
    && printf 'synthetic-input-v1\n' > /input/canary \
    && chmod 0444 /.trellum-qualification-guest /input/canary /probe/guest.py \
    && chmod 0555 /input /probe
USER 10001:10001
ENTRYPOINT ["/usr/local/bin/python3", "-I", "-B", "/probe/guest.py"]
CMD ["inventory"]
