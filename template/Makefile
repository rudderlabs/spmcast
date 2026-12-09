# Developer entry points for an spmcast repository.
SPMCAST ?= spmcast
BASE ?= origin/main

.PHONY: info sync check test affected rehearse workflows-reusable workflows-ejected

info:
	$(SPMCAST) info

sync:
	$(SPMCAST) sync

check:
	$(SPMCAST) check

test:
	$(SPMCAST) test $(if $(PKG),--package "$(PKG)")

affected:
	$(SPMCAST) affected --base "$(BASE)"

rehearse:
	$(SPMCAST) rehearse

workflows-reusable:
	$(SPMCAST) generate-github --mode reusable

workflows-ejected:
	$(SPMCAST) generate-github --mode ejected
