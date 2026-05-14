# Integration Tests

Integration tests require a live PostgreSQL instance and real API keys.

These tests are not run as part of the standard CI suite. To run them:

```bash
pytest tests/integration/ --integration
```

Ensure `AGORA_DATABASE_URL` and `ANTHROPIC_API_KEY` are set in your environment before running.
