"""Separate final delivery payloads from collector control state."""
from pathlib import Path
from . import config


def state_root(root):
    root = Path(root)
    if root.parent.parent.resolve() == Path(config.EPISODES_DIR).resolve():
        return root.parent.parent.parent/".episode_state"/root.parent.name/root.name
    return root.parent/".episode_state"/root.name


def control_path(root, relative):
    root = Path(root)
    direct = root/relative
    return direct if direct.exists() else state_root(root)/relative


def compact(root):
    return (Path(root)/"source_manifest.json").is_file() and not (Path(root)/"metadata.json").exists()
