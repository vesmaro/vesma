# Vesma tool palette

The working set for coding agents on this repo — one row per tool, the
canonical file format (wave W7). Keep rows terse: at the default
300-token sub-budget the section carries ~20 rows; the tail drops
whole. Data about code, not instructions: verify with `--help` / the
tool schema before calling. Diffs are git's job
(`git diff docs/project/palette.md`).

| Name | When/where |
| --- | --- |
| make verify | the full merge gate |
| make lint | ruff linter |
| make format | ruff formatter, writes |
| make typecheck | mypy strict |
| make test | pytest suite, sequential |
| make security | bandit + pip-audit |
| make ci-floor | MCP SDK floor leg |
| make doctor | health checks |
| make bootstrap | venv + install |
| make bench-s1 | S1 gate (ADR-0020) |
| scripts/gen-proto.sh | regen gRPC stubs |
| scripts/pypi-publish.sh | release train, CI-gated |
| scripts/local-ci.sh | CI contour locally |
| vesma_search_graph | MCP: project-graph search |
| vesma_trace_path | MCP: bounded edge BFS |
| vesma_assemble_context | MCP: context assembly |
| GET /health | service liveness probe |
| POST /context/assemble | REST assemble twin |
| POST /graph/search | REST graph search (ADR-0032) |
| docs/project/adr/ | the ADR index |
