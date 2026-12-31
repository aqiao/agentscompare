ALTER TABLE run ADD COLUMN task_spec_hash TEXT;
ALTER TABLE run ADD COLUMN dependency_lock_hashes TEXT CHECK (
    dependency_lock_hashes IS NULL OR json_valid(dependency_lock_hashes)
);
ALTER TABLE run ADD COLUMN price_book_version TEXT REFERENCES price_book (version);
ALTER TABLE run ADD COLUMN config_sha256 TEXT;

CREATE TRIGGER run_snapshot_immutable
BEFORE UPDATE ON run
FOR EACH ROW
WHEN OLD.id IS NOT NEW.id
    OR OLD.task_id IS NOT NEW.task_id
    OR OLD.task_version IS NOT NEW.task_version
    OR OLD.task_spec_hash IS NOT NEW.task_spec_hash
    OR OLD.project_id IS NOT NEW.project_id
    OR OLD.base_commit IS NOT NEW.base_commit
    OR OLD.dependency_lock_hashes IS NOT NEW.dependency_lock_hashes
    OR OLD.agent_type IS NOT NEW.agent_type
    OR OLD.agent_version IS NOT NEW.agent_version
    OR OLD.adapter_version IS NOT NEW.adapter_version
    OR OLD.requested_model IS NOT NEW.requested_model
    OR OLD.mode IS NOT NEW.mode
    OR OLD.prompt_template_hash IS NOT NEW.prompt_template_hash
    OR OLD.policy_hash IS NOT NEW.policy_hash
    OR OLD.effective_config_hash IS NOT NEW.effective_config_hash
    OR OLD.price_book_version IS NOT NEW.price_book_version
    OR OLD.lifecycle_stage IS NOT NEW.lifecycle_stage
    OR OLD.isolation_level IS NOT NEW.isolation_level
    OR OLD.comparison_group_id IS NOT NEW.comparison_group_id
    OR OLD.run_order IS NOT NEW.run_order
    OR OLD.parent_run_id IS NOT NEW.parent_run_id
    OR OLD.config_sha256 IS NOT NEW.config_sha256
    OR OLD.created_at IS NOT NEW.created_at
BEGIN
    SELECT RAISE(ABORT, 'run_config_immutable');
END;
