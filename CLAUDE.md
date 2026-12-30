# Bitwig MCP Server

MCP server that lets Claude control Bitwig Studio. It translates MCP tool calls into OSC messages for the DrivenByMoss OSC extension running in Bitwig, and caches the OSC state Bitwig sends back.

## Commands

```bash
uv sync                  # set up .venv (run once in every new worktree)
make test                # unit tests (no Bitwig needed) - must pass before a PR
make check               # pre-commit (ruff, ruff-format, prettier), mypy, deptry - must pass before a PR
make test-integration    # needs Bitwig running with DrivenByMoss OSC; only when a plan asks for it
```

Formatting is ruff-format (there is no black). Run `make test` once before you change anything, so you know which failures were already there.

uv is the only Python toolchain. `.python-version` pins 3.12, so `.venv` is built on uv's Python. Run tools through `uv run`: `uv run pytest tests/test_tools.py::test_get_bitwig_tools`, `uv run mypy`, `uv run ruff check`. Don't use pip, conda or a bare `python`. The Makefile targets already call `uv run`.

## Code map

- `bitwig_mcp_server/osc/client.py`: `BitwigOSCClient`, one method per OSC address sent to Bitwig.
- `bitwig_mcp_server/osc/server.py`: `BitwigOSCServer`, receives OSC from Bitwig; `get_message(address)` returns the last cached value.
- `bitwig_mcp_server/osc/controller.py`: `BitwigOSCController`, owns `.client` and `.server`.
- `bitwig_mcp_server/mcp/tools.py`: tool schemas in `get_bitwig_tools()` and dispatch in `execute_tool()`.
- `bitwig_mcp_server/mcp/resources.py`: `_read_*_resource(controller, ...)` functions that format cached state as text.
- `bitwig_mcp_server/mcp/server.py`: MCP server wiring and lazy OSC connection.
- `bitwig_mcp_server/settings.py`: pydantic settings, env prefix `BITWIG_MCP_`.

OSC reference: https://github.com/git-moss/DrivenByMoss-Documentation/blob/master/Generic-Tools-Protocols/Open-Sound-Control-(OSC).md

## Reference

- `docs/bitwig-actions.md`: the catalog of all 782 Bitwig actions and the 20 DrivenByMoss action slots (the `/action/{slot}` IDs and the slot map).

## Conventions

- A new tool needs: a schema in `get_bitwig_tools()`, a branch in `execute_tool()`, its name in the list in `tests/test_tools.py::test_get_bitwig_tools`, and unit tests.
- Validate arguments and raise `ValueError` with a clear message, as the existing tools do.
- Track indices are 1-based.
- Unit tests never talk to Bitwig. Fake the controller with a dict of OSC values, using `_controller_with_messages` in `tests/test_tools.py`, and patch `bitwig_mcp_server.mcp.tools.asyncio.sleep` with `AsyncMock()`.
- Commit messages use conventional commits (`feat:`, `fix:`, `test:`, `docs:`, `chore:`), with a body that explains why.

## Ticket workflow

Work is tracked in Linear (team Prunesqualor, project "Bitwig MCP"). One session works on one ticket.

1. Read the ticket with the Linear MCP (`get_issue PRU-n` and `list_comments`). The description is the work plan. Follow it, and don't expand the scope.
2. Work in a dedicated git worktree under `.claude/worktrees/`, on the branch name Linear gives the issue (`gitBranchName`), branched from `origin/main`. Run `uv sync` there.
3. Move the issue to **In Progress**.
4. Implement the plan. Use subagents for independent parts if that helps.
5. Make sure `make test` and `make check` pass.
6. Push the branch and open a PR with `gh pr create`. Put `PRU-n` in the PR title. In the body, summarise the change and list anything that needs testing against live Bitwig.
7. Move the issue to **In Review** and add a short comment with the PR link.

Never commit to `main` (a pre-commit hook blocks it) and never merge your own PR. Tom tests against live Bitwig and merges.

If the plan turns out to be wrong or blocked (OSC doesn't behave as described, or a needed decision is missing), stop. Comment on the issue with what you found and leave it **In Progress**. Don't improvise a different design.
