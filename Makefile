.PHONY: golden-update verify test lint fmt fmt-check typecheck mdlint

verify: lint fmt-check typecheck test mdlint

test:
	uv run pytest

lint:
	uv run ruff check .

fmt:
	uv run ruff format .

fmt-check:
	uv run ruff format --check .

typecheck:
	uv run pyright

mdlint:
	uv run pymarkdown --config .pymarkdown.json scan -r --respect-gitignore .

# Rewrite the golden files the tests render (read the diff, then commit it). Refused in CI (a set CI, GITHUB_ACTIONS or GITLAB_CI, even empty).
golden-update:
	@test -z "$${CI+x}$${GITHUB_ACTIONS+x}$${GITLAB_CI+x}" || { echo "golden-update is refused when CI, GITHUB_ACTIONS or GITLAB_CI is set (even empty)" >&2; exit 1; }
	TICKET_CREATE_UPDATE_GOLDEN=1 uv run pytest
