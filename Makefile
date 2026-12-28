PYTHON ?= python3

.PHONY: test lint run-waystation clean

test:
	$(PYTHON) -m unittest discover -s tests -t . -p "test_*.py" -v

lint:
	$(PYTHON) -m compileall -q meridian_pos tests

run-waystation:
	$(PYTHON) -m meridian_pos waystation --host 127.0.0.1 --port 8080

clean:
	find . -type d -name "__pycache__" -exec rm -rf {} +
	rm -rf .pytest_cache *.egg-info build dist
