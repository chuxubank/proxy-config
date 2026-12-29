.DEFAULT_GOAL := help

export ANSIBLE_CONFIG := ansible.cfg

PLAYBOOK    ?=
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
# Only openwrt.yml needs the dynamic Proxmox inventory.
PLAYBOOK_INVENTORY = $(if $(filter openwrt.yml,$(notdir $(PLAYBOOK))),,--inventory inventory.yml)

.PHONY: help deps syntax check diff local local-install server pve openwrt openwrt-wan openwrt-upgrade \
        asus-status asus-failover asus-direct arch pull reload mcp lint cleanup test-services test ci android gemini-login

help: ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'

deps: ## Install Galaxy requirements and controller Python libraries
	ansible-galaxy install -r requirements.yml
	@py=$$(ansible --version | sed -n 's/.*python version.*(\([^)]*\))[[:space:]]*$$/\1/p'); \
	test -n "$$py"; \
	if command -v uv >/dev/null 2>&1; then \
		uv pip install --python "$$py" -r requirements.txt; \
	else \
		"$$py" -m pip install -r requirements.txt; \
	fi

syntax: ## Fast parse validation without querying dynamic inventory
	ansible-playbook local.yml --inventory inventory.yml --syntax-check $(EXTRA)
	ansible-playbook pve.yml --inventory inventory.yml --syntax-check $(EXTRA)
	ansible-playbook openwrt.yml --inventory inventory.yml --syntax-check $(EXTRA)
	ansible-playbook server.yml --inventory inventory.yml --syntax-check $(EXTRA)
	ansible-playbook cleanup.yml --inventory inventory.yml --syntax-check $(EXTRA)
	ansible-playbook arch.yml --inventory inventory.yml --syntax-check $(EXTRA)
	ansible-playbook android.yml --inventory inventory.yml --syntax-check $(EXTRA)
	ansible-playbook mcp.yml --inventory inventory.yml --syntax-check $(EXTRA)
	ansible-playbook asus.yml --inventory inventory.yml --syntax-check $(EXTRA)

check: ## Dry-run one playbook; set PLAYBOOK=<file>
	@test -n "$(PLAYBOOK)" || { echo "Set PLAYBOOK=<file> (e.g. make check PLAYBOOK=local.yml)" >&2; exit 1; }
	ansible-playbook $(PLAYBOOK) $(PLAYBOOK_INVENTORY) --check $(CHECK_FLAGS)

diff: ## Dry-run one playbook with diffs; set PLAYBOOK=<file>
	@test -n "$(PLAYBOOK)" || { echo "Set PLAYBOOK=<file> (e.g. make diff PLAYBOOK=local.yml)" >&2; exit 1; }
	ansible-playbook $(PLAYBOOK) $(PLAYBOOK_INVENTORY) --check --diff $(CHECK_FLAGS)

local: ## Apply workstation changes, skipping binary installs
	ansible-playbook local.yml --inventory inventory.yml --limit localhost --skip-tags install $(ROLE_FLAGS)

local-install: ## Apply workstation changes including binary installs
	ansible-playbook local.yml --inventory inventory.yml --limit localhost $(ROLE_FLAGS)

server: ## Deploy to the VPS group
	ansible-playbook server.yml --inventory inventory.yml $(LIMIT_FLAG) $(ROLE_FLAGS)

gemini-login: ## Forward this Mac's Chrome to Magpie's CDP socket and leave it open
	GEMINI_SSH_HOST=$${GEMINI_SSH_HOST:-bwg-cn2} python3 -B scripts/gemini_login.py

pve: ## Apply the Proxmox play
	ansible-playbook pve.yml --inventory inventory.yml --limit pve_group $(ROLE_FLAGS)

openwrt: ## Apply the OpenWrt play
	ansible-playbook openwrt.yml --limit OpenWrt $(ROLE_FLAGS)

openwrt-wan: ## Apply the OpenWrt play through the WAN SSH forward
	ansible-playbook openwrt.yml --limit OpenWrt -e openwrt_via_wan=true $(ROLE_FLAGS)

openwrt-upgrade: ## Sysupgrade OpenWrt then apply the guest play
	ansible-playbook openwrt.yml --limit OpenWrt -e openwrt_sysupgrade=true $(ROLE_FLAGS)

asus-status: ## Read-only ASUS Merlin main-router status (LAN SSH)
	ansible-playbook asus.yml --inventory inventory.yml --limit asus_group $(ROLE_FLAGS) -e asus_action=status

asus-failover: ## Fail LAN IPv4 clients over to the OpenWrt side router
	ansible-playbook asus.yml --inventory inventory.yml --limit asus_group $(ROLE_FLAGS) -e asus_action=enable

asus-direct: ## Persistently roll failover clients back to direct IPv4
	ansible-playbook asus.yml --inventory inventory.yml --limit asus_group $(ROLE_FLAGS) -e asus_action=disable

arch: ## Bootstrap an Arch Linux or CachyOS host (set LIMIT=<host>)
	@test -n "$(LIMIT)" || { echo "Set LIMIT=<host> (e.g. make arch LIMIT=localhost or LIMIT=archbox)" >&2; exit 1; }
	@if [ "$(LIMIT)" = "localhost" ]; then \
	  ansible-playbook arch.yml --inventory inventory.yml --limit localhost $(ROLE_FLAGS); \
	else \
	  ansible-playbook arch.yml --inventory '$(LIMIT),' $(ROLE_FLAGS); \
	fi

pull: ## Pull images and recreate containers that use a new one
	ansible-playbook server.yml --inventory inventory.yml $(LIMIT_FLAG) --tags pull $(SKIP_TAGS_FLAG) $(EXTRA)

reload: ## Pull images and recreate the deployed Compose project
	ansible-playbook server.yml --inventory inventory.yml $(LIMIT_FLAG) --tags pull,reload $(SKIP_TAGS_FLAG) $(EXTRA)

cleanup: ## Explicit VPS image/APT cleanup; preserve containers, volumes and logs
	ansible-playbook cleanup.yml --inventory inventory.yml $(LIMIT_FLAG) $(ROLE_FLAGS)

mcp: ## Probe MCP servers through ansible.mcp
	ansible-playbook mcp.yml --inventory inventory.yml $(LIMIT_FLAG) $(ROLE_FLAGS)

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
	python3 -B tests/test_make_targets.py
	python3 -B tests/test_gemini_login.py
	python3 -B tests/test_gemini_renewal.py
	python3 -B tests/pve_disk.py
	@py=$$(ansible --version | sed -n 's/.*python version.*(\([^)]*\))[[:space:]]*$$/\1/p'); \
	test -n "$$py"; \
	"$$py" -B tests/openwrt_test.py
	python3 -B tests/client-output.py
	ansible-playbook tests/services.yml --inventory tests/inventory.yml $(EXTRA)
	ansible-playbook tests/client-services.yml --inventory tests/inventory.yml $(EXTRA)

test: test-services ## Render and validate sing-box client profiles
	@command -v sing-box >/dev/null 2>&1 \
	  || { echo "sing-box not installed; needed for profile checks" >&2; exit 1; }
	ansible-playbook tests/sing-box.yml --inventory tests/inventory.yml $(EXTRA)

ci: syntax lint test ## CI checks (syntax, lint, and profile/service validation)

android: ## Install sing-box on the USB device and open its profile import
	ansible-playbook android.yml --inventory inventory.yml $(ROLE_FLAGS)
