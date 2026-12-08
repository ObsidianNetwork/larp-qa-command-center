## Summary

- What changed and why?

## Verification Checklist

- [ ] `PYTHONPATH=src python -B -m pytest -v tests` passes (`0` failures)
- [ ] `node --check src/larp_qa/dashboard/static/app.js` exits `0`
- [ ] `PYTHONPATH=src python -B -m larp_qa.cli scrub-check . --json` returns `ok: true, violation_count: 0`
- [ ] Zero real title captures/screenshots, binaries, API tokens, or personal user-home paths
- [ ] MCP server remains within the `8-12` generic tool cap and preserves loopback-only dashboard security invariants
