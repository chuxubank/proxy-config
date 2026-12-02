.DEFAULT_GOAL := help

export ANSIBLE_CONFIG := ansible.cfg

PLAYBOOK    ?= playbook.yml
LIMIT       ?=
TAGS        ?=
SKIP_TAGS   ?=
EXTRA       ?=

# Assemble optional flags only when the matching variable is set.
LIMIT_FLAG       = $(if $(LIMIT),--limit '$(LIMIT)',)
TAGS_FLAG        = $(if $(TAGS),--tags $(TAGS),)
SKIP_TAGS_FLAG   = $(if $(SKIP_TAGS),--skip-tags $(SKIP_TAGS),)
CHECK_FLAGS      = $(LIMIT_FLAG) $(TAGS_FLAG) $(SKIP_TAGS_FLAG) $(EXTRA)
ROLE_FLAGS       = $(TAGS_FLAG) $(SKIP_TAGS_FLAG) $(EXTRA)
ANSIBLE_PLAYBOOK = ansible-playbook $(PLAYBOOK)

.PHONY: help deps syntax check diff local local-install server pve openwrt openwrt-wan openwrt-upgrade arch pull \
        reload mcp lint cleanup test-services test ci android

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

deps: ## Install Galaxy role/collection requirements
	ansible-galaxy install -r requirements.yml

syntax: ## Fast parse validation without querying dynamic inventory
	$(ANSIBLE_PLAYBOOK) --inventory inventory.yml --syntax-check $(EXTRA)
	ansible-playbook mcp.yml --inventory inventory.yml --syntax-check $(EXTRA)
	ansible-playbook server.yml --inventory inventory.yml --syntax-check $(EXTRA)
	ansible-playbook cleanup.yml --inventory inventory.yml --syntax-check $(EXTRA)
	ansible-playbook arch.yml --inventory inventory.yml --syntax-check $(EXTRA)
	ansible-playbook android.yml --inventory inventory.yml --syntax-check $(EXTRA)

check: ## Dry-run against the inventory (no changes)
	$(ANSIBLE_PLAYBOOK) --check $(CHECK_FLAGS)

diff: ## Dry-run with a diff of proposed changes
	$(ANSIBLE_PLAYBOOK) --check --diff $(CHECK_FLAGS)

local: ## Apply workstation changes, skipping binary installs
	$(ANSIBLE_PLAYBOOK) --limit localhost --skip-tags install $(ROLE_FLAGS)

local-install: ## Apply workstation changes including binary installs
	$(ANSIBLE_PLAYBOOK) --limit localhost $(ROLE_FLAGS)

server: ## Deploy to the VPS group
	ansible-playbook server.yml $(LIMIT_FLAG) $(ROLE_FLAGS)

pve: ## Apply the Proxmox play
	$(ANSIBLE_PLAYBOOK) --inventory inventory.yml --limit pve_group $(EXTRA)

openwrt: ## Apply the OpenWrt play
	$(ANSIBLE_PLAYBOOK) --limit OpenWrt $(EXTRA)

openwrt-wan: ## Apply the OpenWrt play through the WAN SSH forward
	$(ANSIBLE_PLAYBOOK) --limit OpenWrt -e openwrt_via_wan=true $(EXTRA)

openwrt-upgrade: ## Sysupgrade OpenWrt then apply the guest play
	$(ANSIBLE_PLAYBOOK) --limit OpenWrt -e openwrt_sysupgrade=true $(EXTRA)

arch: ## Bootstrap an Arch Linux or CachyOS host (set LIMIT=<host>)
	@test -n "$(LIMIT)" || { echo "Set LIMIT=<host> (e.g. make arch LIMIT=localhost or LIMIT=archbox)" >&2; exit 1; }
	@if [ "$(LIMIT)" = "localhost" ]; then \
	  ansible-playbook arch.yml --inventory inventory.yml --limit localhost $(ROLE_FLAGS); \
	else \
	  ansible-playbook arch.yml --inventory '$(LIMIT),' $(ROLE_FLAGS); \
	fi

pull: ## Pull images and recreate containers that use a new one
	ansible-playbook server.yml $(LIMIT_FLAG) --tags pull $(EXTRA)

reload: ## Pull images and recreate the deployed Compose project
	ansible-playbook server.yml $(LIMIT_FLAG) --tags pull,reload $(EXTRA)

cleanup: ## Explicit VPS image/APT cleanup; preserve containers, volumes and logs
	ansible-playbook cleanup.yml --inventory inventory.yml $(LIMIT_FLAG) $(EXTRA)

mcp: ## Probe MCP servers through ansible.mcp
	ansible-playbook mcp.yml --inventory inventory.yml $(EXTRA)

lint: ## Run ansible-lint if available
	@if command -v ansible-lint >/dev/null 2>&1; then \
	  ansible-lint; \
	elif [ -n "$$CI" ]; then \
	  echo "ansible-lint is required in CI" >&2; \
	  exit 1; \
	else \
	  echo "ansible-lint not installed; skipping"; \
	fi

test-services: ## Validate service lists, templates and client disable paths locally
	ansible-playbook tests/services.yml --inventory tests/inventory.yml $(EXTRA)
	ansible-playbook tests/client-services.yml --inventory tests/inventory.yml $(EXTRA)

test: test-services ## Render and validate sing-box client profiles
	@command -v sing-box >/dev/null 2>&1 \
	  || { echo "sing-box not installed; needed for profile checks" >&2; exit 1; }
	ansible-playbook tests/sing-box.yml --inventory tests/inventory.yml $(EXTRA)

ci: syntax lint test ## CI checks (syntax, lint, and profile/service validation)

android: ## Install the latest stable sing-box Android app on the USB device
	ansible-playbook android.yml --inventory inventory.yml $(EXTRA)
