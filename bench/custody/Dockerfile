# Custodian only. Build from the repository root:
#   docker build -f bench/custody/Dockerfile -t adl-custody .
FROM python:3.13-slim
COPY decision_ledger /app/decision_ledger
ENV PYTHONPATH=/app PYTHONDONTWRITEBYTECODE=1
RUN useradd --uid 61001 --create-home custodian \
    && install -d -o custodian -g custodian -m 0700 /var/lib/adl
USER custodian
VOLUME /var/lib/adl
ENTRYPOINT ["python", "-m", "decision_ledger", "custody"]
