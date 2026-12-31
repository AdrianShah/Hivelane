"""Which room a checkout belongs to, and what this machine holds for it: the
relay, the owner token and invite secret, the end-to-end key.

hivelane/config.py reads and writes the files; this is what the commands ask of
them. Callers in other modules reach repo_id_for_root as
`room_config.repo_id_for_root`, so a test can replace it for all of them.
"""

from __future__ import annotations

from hivelane.cli_common import ConfigError, mark, say
from hivelane.relay_rooms import fetch_invite_secret

# Type checkers treat any name TYPE_CHECKING as True.
TYPE_CHECKING = False
if TYPE_CHECKING:
    from pathlib import Path
    from typing import Any, Optional

    from hivelane.config import HivelaneConfig


def repo_id_for_root(root: Optional[Path]) -> str:
    """Compute the git-derived repo_id for `root` (or "" outside git / no identity)."""
    if root is None or not (root / ".git").exists():
        return ""
    from hivelane import gitinfo

    return gitinfo.compute_repo_id(root)


def repo_lookup_key_for(root: Path) -> tuple[str, Optional[str]]:
    """(repo_id, hashed relay lookup key) for `root`, or ("", None) outside git/remotes."""
    from hivelane import gitinfo

    repo_id = repo_id_for_root(root)
    if not repo_id:
        return "", None
    return repo_id, gitinfo.repo_lookup_key(repo_id)


def project_file_values(root: Path) -> dict[str, Any]:
    """The raw contents of `<root>/.hivelane.toml` ({} when absent)."""
    import tomllib

    from hivelane.config import PROJECT_FILE

    path = root / PROJECT_FILE
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_bytes().decode("utf-8-sig"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path} is not valid TOML ({exc})") from None


def resolve_repo_room(
    root: Optional[Path], config: HivelaneConfig
) -> tuple[Optional[str], str]:
    """(canonical room or None, relay) from `.hivelane.toml`, else remembered on this machine."""
    from hivelane import config as cfg

    if config.room:
        return cfg.canonical_room(config.room), config.relay
    if root is not None:
        remembered = cfg.room_of_checkout(root, repo_id_for_root(root))
        if remembered is not None:
            return remembered
    return None, config.relay


def save_secret(table: str, room: str, value: Optional[str], relay: Optional[str] = None) -> Path:
    """A per-room secret into the personal config (never .hivelane.toml),
    bound to the relay that issued it (see config.set_personal_secret)."""
    from hivelane import config as cfg

    try:
        return cfg.set_personal_secret(table, room, value, relay)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None


def current_invite_secret(config: HivelaneConfig, relay: str, room: str) -> Optional[str]:
    """The invite secret to put in this room's share link: the relay's
    current one when this machine owns the room (a rotation from the
    dashboard shows up here), else the one saved from a link. A fresher one
    from the relay is saved over the old. Only secrets that relay issued
    are used: an owner token is never sent to another relay."""
    saved = config.invite_secret(room, relay=relay)
    owner = config.owner_token(room, relay=relay)
    if owner:
        fetched = fetch_invite_secret(relay, room, owner)
        if fetched and fetched != saved:
            save_secret("invite_secrets", room, fetched, relay)
            return fetched
    return saved


def effective_e2e(
    config: HivelaneConfig,
    room: str,
    project_vals: dict[str, Any],
    *,
    explicit_e2e: bool = False,
) -> bool:
    """Whether `room` uses end-to-end encryption on this connection."""
    if explicit_e2e or config.e2e:
        return True
    if "e2e" in project_vals:
        return bool(project_vals["e2e"])
    return config.room_key(room, generic_env=False) is not None


def ensure_room_key(config: HivelaneConfig, room: str, *, may_generate: bool = True) -> bool:
    """An e2e room needs its passphrase on this machine: use the configured
    one, or (first teammate in, may_generate) generate one, store it in the
    personal config and show it once, to be handed to teammates out of band.
    Joining an existing e2e room without its key is an error naming
    `hivelane key set`. True when a key was generated (the caller's config
    predates it)."""
    from hivelane import config as cfg
    from hivelane import crypto

    if not crypto.available():
        raise ConfigError(
            f"{cfg.PROJECT_FILE} turns on end-to-end encryption (e2e = true), which needs "
            f"the e2e extra: {crypto.INSTALL_HINT}"
        )
    source = config.room_key_source(room)
    if source is not None and not (may_generate and source == cfg.ROOM_KEY_ENV):
        say(f"  {mark('ok')} end-to-end encrypted room (key from {source})")
        if source.startswith(cfg.ROOM_KEY_ENV):
            warn_weak_key(config.room_key(room) or "", source)
        return False
    if not may_generate:
        raise ConfigError(
            f"room {room} is end-to-end encrypted (e2e = true in {cfg.PROJECT_FILE}) and this "
            f"machine has no key for it. Ask a teammate for the room key (`hivelane key show {room}` "
            f"on their machine), run `hivelane key set {room}` and paste it, then `hivelane up` again"
        )
    if source == cfg.ROOM_KEY_ENV:
        # HIVELANE_ROOM_KEY belongs to some other room; it must not quietly
        # become the key of a brand-new one.
        raise ConfigError(
            f"{cfg.ROOM_KEY_ENV} is set, and would become the key of the new e2e room {room}. "
            f"Unset it (or set {cfg.room_key_env_name(room)} instead) and run `hivelane up` again"
        )
    passphrase = crypto.generate_passphrase()
    try:
        path = cfg.set_personal_secret("room_keys", room, passphrase)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None
    say(f"  {mark('ok')} end-to-end encrypted room: generated its key and saved it to {path}")
    say()
    say(f"  ROOM KEY   {passphrase}")
    say("  This is the only time it is shown here (`hivelane key show` prints it again).")
    say("  Send it to each teammate over a separate channel from the room code (a password")
    say(f"  manager, a DM): they run `hivelane key set {room}` and paste it. The relay never sees it.")
    say("  Dashboard viewers open the room link with #k=<key> appended, or paste the key when asked.")
    say()
    return True


def warn_weak_key(passphrase: str, what: str) -> None:
    """Say so when a room key is guessable: the relay holds ciphertext it can
    test guesses against offline, so a human passphrase protects little."""
    from hivelane import crypto

    problem = getattr(crypto, "passphrase_problem", None)
    reason = problem(passphrase) if problem is not None else None
    if reason:
        say(
            f"hivelane: warning: {what} is weak ({reason}); a generated key "
            "(`hivelane up --e2e` in a new room) is far safer",
            err=True,
        )
