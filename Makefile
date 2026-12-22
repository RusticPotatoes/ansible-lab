# ansible-lab: ansible-nas style workflow.
# Copy inventory.example.yml to inventory.local.yml (git-ignored) and edit it first.
INVENTORY ?= inventory.local.yml
PLAYBOOK ?= site.yml
ANSIBLE_PLAYBOOK ?= ansible-playbook
export PYTHONDONTWRITEBYTECODE = 1

.PHONY: help check dry-run test apply require-local-inventory

help:
	@echo "make check     syntax-check every playbook (uses inventory.example.yml)"
	@echo "make dry-run   --check --diff against INVENTORY (default inventory.local.yml)"
	@echo "make test      run the offline test suite"
	@echo "make apply     real run; needs a local inventory, never the example one"

check:
	$(ANSIBLE_PLAYBOOK) --syntax-check -i inventory.example.yml site.yml playbooks/lab-worker.yml playbooks/endora-service.yml

require-local-inventory:
	@case "$(INVENTORY)" in \
	  *inventory.example.yml) echo "refusing: INVENTORY must be your own local file, not the example inventory" >&2; exit 2;; \
	esac
	@test -f "$(INVENTORY)" || { echo "refusing: $(INVENTORY) not found; copy inventory.example.yml to inventory.local.yml and edit it" >&2; exit 2; }

dry-run: require-local-inventory
	$(ANSIBLE_PLAYBOOK) -i $(INVENTORY) $(PLAYBOOK) --check --diff

test:
	python3 -B -W error::ResourceWarning -m unittest discover -s tests -p 'test_*.py'

apply: require-local-inventory
	$(ANSIBLE_PLAYBOOK) -i $(INVENTORY) $(PLAYBOOK)
