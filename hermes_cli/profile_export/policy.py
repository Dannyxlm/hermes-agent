"""Export masking policy shared only over the job's private pipe, never logged or saved."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from agent import redact, redact_secret_sources, redact_vault_values
from agent.runtime_scope import bind_profile_scope
from agent.secret_scope import current_secret_scope
from hermes_cli import config_backend, env_loader
from hermes_constants import hermes_home_key


@dataclass(frozen=True, repr=False)
class MaskPolicy:
    vault: list[str]
    sources: list[str]
    environment: list[str]
    patterns: list[str]

    @classmethod
    def capture(cls, home: Path) -> MaskPolicy:
        # Hydrating here can run external commands and clear values supplied at runtime. Use the
        # owner's existing sources and its on-disk env. Never copy the gateway's whole environ.
        with bind_profile_scope(home, hydrate_secrets=False):
            key = hermes_home_key()
            if key != os.path.normcase(str(home.resolve(strict=True))):
                raise RuntimeError("Export owner changed")
            _require_sources(home, key)
            scope = current_secret_scope()
            values = redact._collect_env_secret_values(scope) if scope is not None else None
            if values is None:
                raise RuntimeError("Missing export scope")
            with redact._registry_lock:
                patterns = redact._plugin_patterns()
            return cls(
                list(redact_vault_values.vault_values(redact_vault_values.vault_scope())),
                redact_secret_sources.secret_source_values(key),
                list(values), patterns,
            )

    def install(self) -> None:
        # Worker only. A truncated payload or a worker with a different pattern set cannot export.
        for group in (self.vault, self.sources, self.environment, self.patterns):
            if not isinstance(group, list) or not all(isinstance(v, str) and v for v in group):
                raise RuntimeError("Incomplete export policy")
        if redact.register_redaction_patterns(self.patterns) != len(self.patterns):
            raise RuntimeError("Missing export patterns")

    def scrub(self, text: str) -> str:
        # Same order and sentinels as redact_sensitive_text(force=True). The isolated interpreter
        # does not have the gateway's exact-value registries or the target's scoped environment.
        for value in self.vault:
            text = text.replace(value, redact_vault_values.REDACTED_VAULT_VALUE)
        for value in self.sources:
            text = text.replace(value, redact_secret_sources.REDACTED_SECRET_SOURCE_VALUE)
        text = redact.redact_sensitive_text(text, force=True)
        for value in self.environment:
            text = text.replace(value, "***")
        return text


def _require_sources(home: Path, key: str) -> None:
    # The normal env loader deliberately treats inaccessible files as empty. Exports must refuse
    # instead. A cold or unsuccessful external source is not a usable masking context either.
    env = home / ".env"
    if env.exists() or env.is_symlink():
        if not env.is_file():
            raise RuntimeError("Missing profile environment")
        with env.open("rb"):
            pass
    config = home / "config.yaml"
    if config_backend.config_exists(config):
        doc = config_backend.read_config_doc_readonly(config) or {}
        if not env_loader.source_snapshot_ready(key, doc.get("secrets") or {}):
            raise RuntimeError("Missing profile source policy")
