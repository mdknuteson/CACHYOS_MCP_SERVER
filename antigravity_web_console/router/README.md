1. Export key: `export VENICE_API_KEY=...` (or `ROUTER_API_KEY`).
2. Preflight: `python3 router/health.py`
3. Serve SSE + health on 127.0.0.1:8110: `python3 router/stream.py`
4. Refusal check: `python3 router/refuse.py <model> <class> "<reply>"`
5. Files: `models.yaml`, `classes.yaml`, `route.gbnf`, `refuse.py`, `stream.py`, `health.py`, `README.md`
