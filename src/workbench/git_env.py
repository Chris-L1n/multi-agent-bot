"""Child environment for Git operations bound to an independent review checkout."""
import os


# Repository-local environment named by git rev-parse --local-env-vars, plus namespace,
# quarantine and discovery settings that can redirect Git to an unrelated checkout.
_REPOSITORY_OVERRIDES = {
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_CEILING_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CONFIG",
    "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_DIR", "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    "GIT_GRAFT_FILE", "GIT_IMPLICIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_NAMESPACE", "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY", "GIT_PREFIX", "GIT_QUARANTINE_PATH", "GIT_REPLACE_REF_BASE", "GIT_SHALLOW_FILE",
    "GIT_WORK_TREE",
}


def checkout_env(environment=None):
    source = os.environ if environment is None else environment
    return {k: v for k, v in source.items() if k.upper() not in _REPOSITORY_OVERRIDES
            and not k.upper().startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_"))}
