# Verified Delivery Harness (VDH)

A delivery harness for Sim Hours (Factory contract v1). It takes a client order through discovery, a
versioned **mold**, agent-built product apps, an isolated holdout gate and a blue-green deployment. It
then serves the app's live traffic through its MCP front door.

> Status: Phase 0 (workspace, schemas, ledger, tooling). See [PLAN.md](PLAN.md) for the full blueprint.

## Quick start (dev)

```bash
uv sync                                  # Python 3.12 env + deps
cp .env.example .env                     # fill in secrets (never commit .env)
uv run vdh --help                        # subcommands
uv run vdh doctor config                 # check settings for the active profile
uv run vdh schemas export                # regenerate schemas/*.schema.json from the pydantic models
uv run vdh ledger verify                 # verify ledger hash chains + reconciliation
uv run pytest                            # tests
```

Registered coding harnesses and models: see `config/routing.yaml`. This section will be completed in Phase 7.

## Credits

Third-party components and which parts are ours: completed in Phase 7.
