.PHONY: test demo lottery-demo run
test:
	python3 -m unittest
demo:
	python3 -m service demo
lottery-demo:
	python3 -m service --db state/lottery-demo.sqlite3 demo --scenario fixtures/lottery-demo.json
run:
	python3 -m service serve
