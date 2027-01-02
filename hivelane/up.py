"""What `hivelane up` and `hivelane join` do: set this repo up and put it in a
room. The arguments are in hivelane/up_cli.py.

`up` finds the room by itself (or makes one); `join` is told which by an invite
link. The steps they share are hivelane/agent_setup.py (hooks and agent files)
and hivelane/repo_connect.py (the daemon and the summary).
"""

from __future__ import annotations

import argparse
import os
from pathlib import Path
from typing import TYPE_CHECKING, Any, NamedTuple, Optional

from hivelane import cli_common, room_config
from hivelane.agent_setup import offer_status_line, setup_agent_docs, setup_hooks
from hivelane.cli_common import CommandFailed, ConfigError, display_path, mark, project_root, resolve_port, say
from hivelane.display_name import normalize_name, resolve_name
from hivelane.links import parse_invite_link
from hivelane.relay_rooms import bind_room_repo, create_room_with_owner, lookup_room_by_repo, owned_room_gone
from hivelane.repo_connect import connect_and_finish
from hivelane.room_args import check_transport, normalize_relay, normalize_room, room_and_link
from hivelane.room_config import (
    current_invite_secret,
    effective_e2e,
    ensure_room_key,
    project_file_values,
    repo_lookup_key_for,
    save_secret,
    warn_weak_key,
)

if TYPE_CHECKING:
    from hivelane.config import HivelaneConfig


class _OnRecord(NamedTuple):
    """The room this checkout already belongs to, as far as this machine knows."""

    in_file: Optional[str]  # .hivelane.toml's
    remembered: Optional[tuple[str, str]]  # (room, relay) from an earlier `up` or `join`
    # Remembered only by the checkout: the repo got its identity after it joined.
    new_identity: bool

    @property
    def room(self) -> Optional[str]:
        return self.in_file or (self.remembered[0] if self.remembered is not None else None)


class _Gone(NamedTuple):
    """A room we own that the relay no longer has, so this run replaces it."""

    room: str
    relay: str
    # Its replacement must be encrypted too, or the team would drop to
    # cleartext unasked.
    e2e: bool


class _Room(NamedTuple):
    """The room `up` settled on."""

    code: str
    relay: str
    created: bool = False
    from_lookup: bool = False


def up(args: argparse.Namespace) -> int:
    from hivelane import config as cfg

    root = project_root(args.root)
    port = resolve_port(args.port)
    room_flag, link = room_and_link(args.room) if args.room else (None, None)
    relay_flag = _relay_asked_for(args.relay, link)
    config = _load_config(root, relay=relay_flag)
    insecure = bool(getattr(args, "insecure", False)) or config.insecure
    check_transport(config.relay, insecure)
    name, name_source = resolve_name(args.name, config.name, root)
    svc = cli_common.load_service()

    say(f"hivelane: setting up {root}")

    # 1. agent hooks
    setup_hooks(root, skip=args.no_hooks, assume_yes=args.yes)
    if not args.no_hooks:
        offer_status_line(root, choice=args.status_line)
    setup_agent_docs(root, skip=getattr(args, "no_agent_docs", False), assume_yes=args.yes)

    # 2. the room: --room > .hivelane.toml > remembered on this machine > relay lookup > create a new room
    repo_id, lookup_key = repo_lookup_key_for(root)
    if getattr(args, "no_repo_lookup", False):
        lookup_key = None
    on_record = _room_on_record(root, repo_id, config)
    relay_chosen = relay_flag is not None or bool(os.environ.get(cfg.RELAY_ENV, "").strip())
    on_file = project_file_values(root)
    gone: Optional[_Gone] = None
    if room_flag is not None:
        room = _join_given_room(room_flag, link, on_record, config, assume_yes=args.yes)
    else:
        gone = _gone_room(on_record, config, on_file, relay_chosen=relay_chosen, insecure=insecure)
        if gone is not None:
            room = _find_or_create_room(gone.relay, lookup_key, replaces=gone.room)
        elif on_record.in_file:
            room = _Room(on_record.in_file, config.relay)
            say(f"  {mark('ok')} joining room {room.code} from {cfg.PROJECT_FILE}")
        elif on_record.remembered is not None:
            room = _rejoin_remembered_room(
                on_record.remembered,
                config,
                relay_chosen=relay_chosen,
                insecure=insecure,
                bind_to=lookup_key if on_record.new_identity else None,
            )
        else:
            room = _find_or_create_room(config.relay, lookup_key)

    e2e_flag = bool(getattr(args, "e2e", False))
    save_project = bool(getattr(args, "save_project", False))
    _update_project_file(
        root, on_file, room, save_project=save_project, e2e=e2e_flag, relay_asked=relay_flag is not None
    )
    _save_name(args.name, name, config)

    relay_override = room.relay if (relay_flag is not None or room.relay != config.relay) else None
    if not room.created and config.owner_token(room.code, relay=room.relay):
        # An owner's share link carries the relay's current invite secret
        # (it may have been rotated from the dashboard since).
        current_invite_secret(config, room.relay, room.code)
    link_key = link.key if link is not None else None
    e2e_active = effective_e2e(
        config, room.code, on_file, explicit_e2e=e2e_flag or bool(link_key) or (gone is not None and gone.e2e)
    )
    config = _load_config(root, relay=relay_override, room=room.code, name=name, e2e=True if e2e_active else None)

    # A key is generated only for a room this run made e2e (it created the
    # room, or just enabled --e2e): anyone else is joining a team that already
    # has one, and a fresh key would silently split them from it.
    if config.e2e and ensure_room_key(config, room.code, may_generate=room.created or e2e_flag):
        # A key was just generated into the personal file: the registration
        # below must carry it.
        config = _load_config(root, relay=relay_override, room=room.code, name=name, e2e=True)

    _remember_room(root, repo_id, room.code, config)
    return connect_and_finish(
        args, root, port, config, name, name_source, svc, via_repo_lookup=room.from_lookup, created_room=room.created
    )


# --- what `up` and `join` both do ------------------------------------------------


def _relay_asked_for(flag: Optional[str], link: Any) -> Optional[str]:
    """The relay from --relay, else from the invite link; None: the configured one."""
    if flag:
        return normalize_relay(flag)
    if link is not None and link.relay:
        return normalize_relay(link.relay)
    return None


def _load_config(root: Path, **overrides: Any) -> HivelaneConfig:
    from hivelane import config as cfg

    try:
        return cfg.load_config(root, **overrides)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None


def _save_name(flag: Optional[str], name: str, config: HivelaneConfig) -> None:
    """An explicit --name is remembered, or the next plain `hivelane up` would
    quietly rename you back to your git identity."""
    from hivelane import config as cfg

    if flag is None or normalize_name(config.name or "") == name:
        return
    try:
        path = cfg.write_personal_config(name=name)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None
    say(f"  {mark('ok')} saved name {name} to {path} (used in every repo)")


def _remember_room(root: Path, repo_id: str, room: str, config: HivelaneConfig) -> None:
    from hivelane import config as cfg

    try:
        cfg.remember_checkout(root, repo_id, room, config.relay)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None


# --- the room `up` settles on ------------------------------------------------------


def _room_on_record(root: Path, repo_id: str, config: HivelaneConfig) -> _OnRecord:
    from hivelane import config as cfg

    try:
        remembered = cfg.room_of_checkout(root, repo_id)
        new_identity = remembered is not None and bool(repo_id) and cfg.remembered_room(repo_id) is None
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None
    in_file = cfg.canonical_room(config.room) if config.room else None
    return _OnRecord(in_file, remembered, new_identity)


def _gone_room(
    on_record: _OnRecord, config: HivelaneConfig, on_file: dict[str, Any], *, relay_chosen: bool, insecure: bool
) -> Optional[_Gone]:
    """The room on record, if the relay says it no longer exists. A relay
    without --state forgets its rooms when it restarts. Rejoining one that is
    gone can never work, and only its owner may be told."""
    room = on_record.room
    if room is None:
        return None
    relay = config.relay
    if not on_record.in_file and on_record.remembered is not None and not relay_chosen:
        relay = on_record.remembered[1]
    check_transport(relay, insecure)
    owner = config.owner_token(room, relay=relay)
    if not owner or not owned_room_gone(relay, room, owner):
        return None
    say(f"  {mark('info')} room {room} no longer exists: the relay restarted, or nobody was in it for a while")
    return _Gone(room, relay, effective_e2e(config, room, on_file))


def _join_given_room(room: str, link: Any, on_record: _OnRecord, config: HivelaneConfig, *, assume_yes: bool) -> _Room:
    """The room --room names, by code or by invite link."""
    from hivelane import config as cfg

    existing = on_record.room
    if existing and existing != room:
        source_desc = (
            f"{cfg.PROJECT_FILE} says room {existing}"
            if on_record.in_file
            else f"this repo is remembered in room {existing}"
        )
        if not cli_common.confirm(f"{source_desc}. Switch this repo to {room}?", assume_yes=assume_yes):
            raise CommandFailed(f"kept room {existing}; nothing else changed")
    say(f"  {mark('ok')} joining room {room}" + (f" (was {existing})" if existing and existing != room else ""))
    # A pasted invite link: its secrets go to the personal config only,
    # never .hivelane.toml (which is committed).
    if link is not None and link.invite:
        path = save_secret("invite_secrets", room, link.invite, config.relay)
        say(f"  {mark('ok')} saved the invite from the link to {path}; you will be let in without waiting")
    if link is not None and link.key:
        warn_weak_key(link.key, f"the key for room {room}")
        path = save_secret("room_keys", room, link.key)
        say(f"  {mark('ok')} saved end-to-end room key for {room} to {path}")
    return _Room(room, config.relay)


def _rejoin_remembered_room(
    remembered: tuple[str, str], config: HivelaneConfig, *, relay_chosen: bool, insecure: bool, bind_to: Optional[str]
) -> _Room:
    """The room this machine remembers, on the relay it was on unless another
    was asked for. `bind_to` is the repo's lookup key when the repo got its
    identity only after it joined: teammates then find our room by it."""
    room, remembered_relay = remembered
    relay = config.relay
    if not relay_chosen:
        relay = remembered_relay
        check_transport(relay, insecure)
    say(f"  {mark('ok')} joining remembered room {room} on {relay}")
    owner = config.owner_token(room, relay=relay)
    if bind_to is not None and owner:
        if bind_room_repo(relay, room, owner, bind_to):
            say(f"  {mark('ok')} room {room} now goes with this repo's new identity")
    return _Room(room, relay)


def _find_or_create_room(relay: str, lookup_key: Optional[str], *, replaces: Optional[str] = None) -> _Room:
    """The room the relay has for this repo, if a person agrees to join it,
    else a new one of our own."""
    looked_up = lookup_room_by_repo(relay, lookup_key) if lookup_key is not None else None
    if looked_up is None:
        return _create_room(relay, lookup_key, replaces=replaces)
    # Anyone on the relay can bind a repo's lookup key (it is derived
    # from the public remote URL), so a looked-up room is not proof of
    # a team room: joining it streams this repo's activity to whoever
    # owns it. Only a person at a terminal may say yes; --yes, agents
    # and scripts never auto-join it.
    if not cli_common.confirm(
        f"The relay has room {looked_up} registered for this repo's remote. Anyone on "
        "the relay can register a repo, and its owner sees your prompts and diffs. "
        "Join it only if a teammate told you this code. Ask its owner to let you in?",
        assume_yes=False,
        default=False,
    ):
        raise CommandFailed(
            f"did not join room {looked_up}, which the relay found for this repo. Ask a "
            "teammate for the invite link and run `hivelane up --room <link>`, or start "
            "your own room with `hivelane up --no-repo-lookup`"
        )
    say(f"  {mark('info')} joining room {looked_up} found for this repo; asking the owner to let you in")
    return _Room(looked_up, relay, from_lookup=True)


def _create_room(relay: str, lookup_key: Optional[str], *, replaces: Optional[str]) -> _Room:
    """A new room on `relay`, ours: its owner token and invite secret go to the
    personal config."""
    from hivelane import config as cfg

    room, owner_token, invite_secret = create_room_with_owner(relay, repo_key=lookup_key)
    say(f"  {mark('ok')} created room {room} on {relay}" + (f" to replace {replaces}" if replaces else ""))
    if replaces:
        say("      links to the old room are dead: send teammates the new one")
    if lookup_key is not None:
        say("      teammates who clone this repo will find it automatically")
    if owner_token:
        save_secret("owner_tokens", room, owner_token, relay)
        say(
            f"  {mark('ok')} you own room {room} (owner token saved to {cfg.personal_config_path()}); "
            + (
                "teammates you send the invite link come straight in, anyone with just the code waits for you"
                if invite_secret
                else "`hivelane room require-approval on` makes newcomers wait for you"
            )
        )
    if invite_secret:
        save_secret("invite_secrets", room, invite_secret, relay)
    return _Room(room, relay, created=True)


def _update_project_file(
    root: Path, on_file: dict[str, Any], room: _Room, *, save_project: bool, e2e: bool, relay_asked: bool
) -> None:
    """Write the room to .hivelane.toml: with --save-project, or when the file
    already names another one."""
    from hivelane import config as cfg

    new_room = str(on_file.get("room", "")).upper() != room.code
    if not save_project and not ("room" in on_file and new_room):
        return
    updates: dict[str, Any] = {}
    if new_room:
        updates["room"] = room.code
    if e2e and on_file.get("e2e") is not True:
        updates["e2e"] = True
    # The relay is recorded when asked for, or when a new room lives on a
    # non-default relay: teammates can only join it there.
    if save_project and (relay_asked or (new_room and room.relay != cfg.DEFAULT_RELAY)):
        if on_file.get("relay") != room.relay:
            updates["relay"] = room.relay
    if not updates:
        return
    try:
        path = cfg.write_project_config(root, **updates)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None
    say(
        f"  {mark('ok')} wrote {', '.join(updates)} to {display_path(path, root)} "
        "(commit it so teammates join the same room)"
    )
    if new_room:
        say(
            f"  {mark('info')} the committed room code alone does not let anyone in: they wait for "
            "an owner's approval. Send teammates the invite link below instead."
        )


# --- join ----------------------------------------------------------------------------


def join(args: argparse.Namespace) -> int:
    from hivelane import config as cfg

    if args.server is not None or args.agent is not None:
        raise ConfigError(
            "`hivelane join` now joins from an invite link; the single-room foreground daemon "
            f"is `hivelane daemon {args.target} --name NAME --server URL --agent AGENT`"
        )

    try:
        target = parse_invite_link(args.target)
    except ValueError as exc:
        raise ConfigError(str(exc)) from None

    room = normalize_room(target.room)
    root = project_root(args.root)
    port = resolve_port(args.port)

    relay_override = _relay_asked_for(args.relay, target)
    config = _load_config(root, relay=relay_override)
    insecure = bool(getattr(args, "insecure", False)) or config.insecure
    check_transport(config.relay, insecure)
    name, name_source = resolve_name(args.name, config.name, root)
    svc = cli_common.load_service()

    on_file = project_file_values(root)
    existing_file = cfg.canonical_room(config.room) if config.room else None
    if (
        existing_file
        and existing_file != room
        and not cli_common.confirm(
            f"{cfg.PROJECT_FILE} says room {existing_file}. Join {room} instead?",
            assume_yes=args.yes,
        )
    ):
        raise CommandFailed(f"kept room {existing_file}; nothing else changed")

    say(f"hivelane: joining room {room} in {root}")

    # 1. agent hooks
    setup_hooks(root, skip=args.no_hooks, assume_yes=args.yes)
    if not args.no_hooks:
        offer_status_line(root, choice=args.status_line)

    # 2. save the invite secret and optional e2e key from the fragment & remember
    # the room on this machine (never writes .hivelane.toml)
    if target.invite:
        invite_path = save_secret("invite_secrets", room, target.invite, config.relay)
        say(f"  {mark('ok')} saved the invite for {room} to {invite_path}; you will be let in without waiting")
    if target.key:
        warn_weak_key(target.key, f"the key for room {room}")
        try:
            key_path = cfg.set_personal_secret("room_keys", room, target.key)
        except cfg.ConfigFileError as exc:
            raise ConfigError(str(exc)) from None
        say(f"  {mark('ok')} saved end-to-end room key for {room} to {key_path}")

    _save_name(args.name, name, config)

    e2e_active = effective_e2e(config, room, on_file, explicit_e2e=bool(target.key))
    config = _load_config(root, relay=relay_override, room=room, name=name, e2e=True if e2e_active else None)
    if config.e2e:
        ensure_room_key(config, room, may_generate=False)

    repo_id = room_config.repo_id_for_root(root)
    _remember_room(root, repo_id, room, config)
    return connect_and_finish(args, root, port, config, name, name_source, svc)
