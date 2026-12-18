#!/usr/bin/env bash
set -Eeuo pipefail
# Keep failures actionable even when a command's output is redirected to a fixture.
trap 'rc=$?; printf "Install E2E failed (exit %s) at %s:%s: %s\n" "$rc" "${BASH_SOURCE[0]}" "$LINENO" "$BASH_COMMAND" >&2' ERR
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
tmp="$(mktemp -d)"
trap 'rm -rf -- "$tmp"' EXIT

# Source each suite so the ordered scenarios can reuse the installed fixtures.
source "$root/tests/install-e2e/fixtures.sh"
source "$root/tests/install-e2e/installation.sh"
source "$root/tests/install-e2e/upgrade.sh"
source "$root/tests/install-e2e/identity.sh"
source "$root/tests/install-e2e/rollback.sh"
source "$root/tests/install-e2e/instruction-budget.sh"
source "$root/tests/install-e2e/routing.sh"
source "$root/tests/install-e2e/v4-workflow.sh"

setup_install_fixtures
test_pi_claude_project_install
test_managed_marker_upgrade
test_pi_claude_global_install
test_global_upgrade_and_settings
test_web_access_install
test_antigravity_install
test_workflow_switches_and_rule_backups
setup_legacy_fixture
test_legacy_plugin_upgrade
test_personality_and_profile
test_claude_skill_rollback_and_retry
test_claude_v1_install
test_install_rollback
test_codex_install_and_workflow_links
test_instruction_size_limits
test_codex_agent_rollback
test_v4_workflow_install

setup_routing_fixtures
test_runtime_routing
test_runtime_uninstall_and_path_checks
test_routed_instruction_budgets
test_runtime_lifecycle_and_inputs
test_runtime_environment_and_file_preservation
test_runtime_linked_checkout_install
unset QUINTET_RT_TESTING QUINTET_RT_FAKE_ADAPTER

echo 'install E2E PASS: harnesses, workflow switching, scope, idempotence, settings, web, personality, legacy archive, codex, size limits, and heterogeneous runtime'
