.PHONY: test demo run
test:
	python3 -m unittest
demo:
	python3 -m service demo --ephemeral
run:
	python3 -m service serve
