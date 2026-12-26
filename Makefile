.PHONY: help setup known-hosts lint syntax maint-test agent-test builder-test forgejo-runner-test rsync-push-test tailnet-ports-test undo-test merge-deploy-test web-reader-test ping verify bootstrap baseline upgrade guest periphery-uninstall run

ANSIBLE_DIR := ansible
INVENTORY := inventory/hosts.yml
ANSIBLE_OPTS := -i $(INVENTORY)
# Override from CLI for per-run extras, e.g.
#   make upgrade EXTRA_VARS="-e komodo_onboarding_key=O-..."
EXTRA_VARS :=
LIMIT :=
TAGS :=
LIMIT_OPTS := $(if $(LIMIT),--limit $(LIMIT))
TAGS_OPTS := $(if $(TAGS),--tags $(TAGS))
VENV := .venv
VENV_BIN := $(CURDIR)/$(VENV)/bin

help: ## Show this help message
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "\033[36m%-20s\033[0m %s\n", $$1, $$2}'

setup: ## Install Python deps into .venv, Ansible collections and roles, create inventory/hosts.yml if missing
	@python3 -m venv $(VENV)
	@$(VENV_BIN)/pip install -q -r requirements.txt
	@$(VENV_BIN)/pip install -q --require-hashes --only-binary=:all: -r scripts/agent/house-requirements.txt
	@if [ -d ~/.ansible/collections/ansible_collections/community/general ] && \
		[ ! -f ~/.ansible/collections/ansible_collections/community/general/MANIFEST.json ]; then \
		quarantine=~/.local/state/homelab-infra/ansible-quarantine/community-general-$$(date -u +%Y%m%dT%H%M%SZ); \
		mkdir -p "$$(dirname "$$quarantine")"; \
		mv ~/.ansible/collections/ansible_collections/community/general "$$quarantine"; \
	fi
	@$(VENV_BIN)/ansible-galaxy install -r $(ANSIBLE_DIR)/requirements.yml -p ~/.ansible/roles --force
	@$(VENV_BIN)/ansible-galaxy collection install -r $(ANSIBLE_DIR)/requirements.yml
	@command -v op >/dev/null 2>&1 || echo "1Password CLI (op) not found; secret lookups will fail"
	@if [ ! -f $(ANSIBLE_DIR)/$(INVENTORY) ]; then \
		cp $(ANSIBLE_DIR)/inventory/hosts.example.yml $(ANSIBLE_DIR)/$(INVENTORY); \
		echo "Created $(ANSIBLE_DIR)/$(INVENTORY) from hosts.example.yml - edit it for your hosts"; \
	fi

known-hosts: ## Scan every ansible_host in the inventory into ansible/known_hosts
	@cd ansible && $(VENV_BIN)/ansible-inventory $(ANSIBLE_OPTS) --list \
		| $(VENV_BIN)/python3 -c "import json, sys; inv = json.load(sys.stdin); print('\n'.join(sorted({h['ansible_host'] for h in inv['_meta']['hostvars'].values() if 'ansible_host' in h})))" \
		| xargs -I{} ssh-keyscan -H {} > known_hosts 2>/dev/null; \
	sort -u -o known_hosts known_hosts

lint: ## Run ansible-lint and yamllint
	@cd ansible && $(VENV_BIN)/ansible-lint
	@$(VENV_BIN)/yamllint -c ansible/.yamllint ansible/ .github/workflows/

syntax: ## Syntax-check every playbook against hosts.example.yml
	@cd ansible && for playbook in playbooks/*.yml; do \
		$(VENV_BIN)/ansible-playbook -i inventory/hosts.example.yml "$$playbook" --syntax-check || exit 1; \
	done

maint-test: agent-test builder-test forgejo-runner-test rsync-push-test tailnet-ports-test undo-test merge-deploy-test web-reader-test ## Shellcheck and run the hermetic scheduled-maintenance, agent-dispatch, builder, Forgejo runner, rsync push notification, tailnet-only port, Renovate undo, merge deploy and web reader tests
	@shellcheck scripts/maint/*.sh tests/maint/*.sh
	@bash tests/maint/run-test.sh
	@bash tests/maint/interpret-test.sh
	@bash tests/maint/auth-check-test.sh

agent-test: ## Shellcheck and run the hermetic agent-dispatch, agent box and board tests
	@shellcheck $(addprefix scripts/agent/,agent-dispatch brain-gate mirror-publish ops-dispatch ops-gate review-claude $(addprefix box/,alert-dispatch.sh checkout-sync mirror-sync renovate-triage)) $(ANSIBLE_DIR)/roles/agent_box/files/find-credentials tests/agent/*.sh
	@bash tests/agent/dispatch-test.sh
	@bash tests/agent/ssh-test.sh
	@$(VENV_BIN)/python3 -m unittest discover -s tests/agent

builder-test: ## Shellcheck the builder's scripts and run the hermetic tests of what accepts its results
	@shellcheck tests/builder/*.sh $(addprefix $(ANSIBLE_DIR)/roles/,isolated_guest/files/reachable $(addprefix builder/files/,build-job check-isolation finish-job run-job agents/*))
	@python3 -m unittest discover -s tests/builder
	@bash tests/builder/job-test.sh

forgejo-runner-test: ## Shellcheck and run the hermetic Forgejo runner tests
	@shellcheck $(ANSIBLE_DIR)/roles/forgejo_runner/files/forgejo-runner-watchdog tests/forgejo_runner/*.sh
	@bash tests/forgejo_runner/watchdog-test.sh

rsync-push-test: ## Shellcheck and run the hermetic rsync push failure notification test
	@shellcheck tests/rsync_push/*.sh
	@bash tests/rsync_push/notify-test.sh

tailnet-ports-test: ## Shellcheck and run the tailnet-only port test, which needs Linux, nft and sudo for its packets
	@shellcheck tests/host_baseline/*.sh
	@bash tests/host_baseline/tailnet-ports-test.sh

undo-test: ## Run the hermetic Renovate undo tests
	@python3 -m unittest discover -s tests/undo

merge-deploy-test: ## Run the hermetic tests of deploying labelled merges
	@python3 tests/deploy/test_merge_deploy.py

web-reader-test: ## Shellcheck the reader's scripts and run the hermetic tests of what opens web pages
	@shellcheck tests/web_reader/*.sh $(addprefix $(ANSIBLE_DIR)/roles/web_reader/files/,check-isolation page-read)
	@python3 -m unittest discover -s tests/web_reader
	@bash tests/web_reader/sandbox-test.sh

ping: ## Check connectivity to all hosts
	@cd ansible && $(VENV_BIN)/ansible all $(ANSIBLE_OPTS) $(EXTRA_VARS) -m ping

verify: ## Run every read-only check (TAGS=security|tailnet_ports|reliability|log_shipping|tailscale|ssh_access|break_glass|dns|komodo|proxmox|zfs|isolated_guest|forgejo_runner|builder|web_reader|agent_box, LIMIT=host)
	@cd ansible && $(VENV_BIN)/ansible-playbook $(ANSIBLE_OPTS) $(EXTRA_VARS) $(LIMIT_OPTS) $(TAGS_OPTS) playbooks/verify.yml

bootstrap: ## Install Docker, Core, auth, Periphery, and GitOps. APPLY=1 to mutate, otherwise --check --diff
	@cd ansible && $(VENV_BIN)/ansible-playbook $(ANSIBLE_OPTS) $(EXTRA_VARS) $(LIMIT_OPTS) $(TAGS_OPTS) playbooks/bootstrap.yml $(if $(filter 1,$(APPLY)),,--check --diff)

baseline: ## Apply the host baseline. APPLY=1 to mutate, otherwise --check --diff
	@cd ansible && $(VENV_BIN)/ansible-playbook $(ANSIBLE_OPTS) $(EXTRA_VARS) $(LIMIT_OPTS) $(TAGS_OPTS) playbooks/baseline.yml $(if $(filter 1,$(APPLY)),,--check --diff)

upgrade: ## Upgrade Core then Periphery. APPLY=1 to mutate, otherwise --check --diff
	@cd ansible && $(VENV_BIN)/ansible-playbook $(ANSIBLE_OPTS) $(EXTRA_VARS) $(LIMIT_OPTS) $(TAGS_OPTS) playbooks/upgrade.yml $(if $(filter 1,$(APPLY)),,--check --diff)

guest: ## Create, snapshot, or resize an LXC. Set GUEST_ACTION; APPLY=1 to mutate, otherwise --check --diff
	@if [ -z "$(GUEST_ACTION)" ]; then \
		echo "GUEST_ACTION required (create, snapshot, or resize)"; \
		exit 1; \
	fi
	@if [ "$(APPLY)" = "1" ]; then \
		cd $(ANSIBLE_DIR) && APPLY=1 $(VENV_BIN)/ansible-playbook $(ANSIBLE_OPTS) $(EXTRA_VARS) $(LIMIT_OPTS) $(TAGS_OPTS) \
			-e "proxmox_guest_action=$(GUEST_ACTION) proxmox_guest_apply=true" playbooks/guest.yml; \
	else \
		cd $(ANSIBLE_DIR) && APPLY=0 $(VENV_BIN)/ansible-playbook $(ANSIBLE_OPTS) $(EXTRA_VARS) $(LIMIT_OPTS) $(TAGS_OPTS) \
			-e "proxmox_guest_action=$(GUEST_ACTION) proxmox_guest_apply=false" --check --diff playbooks/guest.yml; \
	fi

periphery-uninstall: ## Remove Komodo Periphery from every node. Requires APPLY=1
	@if [ "$(APPLY)" != "1" ]; then \
		echo "Refusing to uninstall Periphery without APPLY=1"; \
		exit 1; \
	fi
	@cd ansible && $(VENV_BIN)/ansible-playbook $(ANSIBLE_OPTS) $(EXTRA_VARS) $(LIMIT_OPTS) --tags periphery -e komodo_action=uninstall playbooks/bootstrap.yml

run: ## Run any playbook directly. APPLY=1 to mutate, otherwise --check --diff
	@if [ -z "$(PLAYBOOK)" ]; then \
		echo "PLAYBOOK variable required. Usage: make run PLAYBOOK=verify.yml"; \
		exit 1; \
	fi
	@cd ansible && $(VENV_BIN)/ansible-playbook $(ANSIBLE_OPTS) $(EXTRA_VARS) playbooks/$(PLAYBOOK) $(OPTS) $(if $(filter 1,$(APPLY)),,--check --diff)
