# The hub as one image: hub.py and its modules, the dashboard and its service worker, manifest and
# icons (static/), iRacing's catalog and the agent's files (hashed, so the hub can tell which
# agents are out of date; never run here). Built and
# pushed for every commit on main by .github/workflows/image.yml:
#   ghcr.io/martijnstraatman/iracing-pitwall:<commit>   (and :main)
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
# cryptography: web push (VAPID signatures, the payload's encryption); anthropic: the Coach page's
# written advice (advisor.py; only loaded with an API key); everything else is stdlib
RUN pip install --no-cache-dir "cryptography==51.0.1" "anthropic==2.25.0"

WORKDIR /app
COPY hub.py accounts.py notify.py teamcore.py fieldstore.py fieldreport.py board.py laps.py pitcore.py s3.py coach.py advisor.py olap.py planner.py season.py handling.py setups.py \
     dashboard.html iracing_catalog.json agent.py fieldwatch.py ibt.py ibtcar.py ibtsync.py ./
COPY static/ ./static/

USER 65534:65534
EXPOSE 8765
ENTRYPOINT ["python", "/app/hub.py"]
CMD ["--port", "8765", "--data", "/data"]
