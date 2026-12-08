---
name: add-endpoint
description: Add a new HTTP API endpoint to the incident management service. Use when asked to add, expose, or create an API route.
---

# Add an endpoint

TODO: The service and its web framework don't exist yet. Once they do, replace this with the project's concrete steps. If it follows `../observability_usecase/app/` (FastAPI), that would be:

1. Define request/response models (pydantic).
2. Add the route to the relevant `APIRouter` module.
3. Register the router on the app if it's a new module.
4. Read any config through the central config module, not `os.getenv` inline.
5. Add a test covering success and error paths (see `.claude/rules/testing.md`).
