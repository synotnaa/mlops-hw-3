PYTHON ?= python3
CONFIG ?= baseline
CONCURRENCY ?= 4
.PHONY: up seed model test health eval dev load down clean
up eval dev:
	$(PYTHON) run.py $@ $(CONFIG)
load:
	$(PYTHON) run.py load $(CONFIG) $(CONCURRENCY)
seed model test health down clean:
	$(PYTHON) run.py $@
