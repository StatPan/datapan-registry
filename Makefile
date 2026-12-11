.PHONY: regen verify-fast

PYTHON = uv run --no-project --python 3.12 --with jsonschema --with 'PyYAML==6.0.2' python

# New inputs and generators must be staged so the scratch checkout sees them.
regen:
	PYTHONDONTWRITEBYTECODE=1 $(PYTHON) scripts/verify-fast.py --write

verify-fast:
	PYTHONDONTWRITEBYTECODE=1 $(PYTHON) scripts/verify-fast.py --check
