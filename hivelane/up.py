"""What `hivelane up` and `hivelane join` do: set this repo up and put it in a
room. The arguments are in hivelane/up_cli.py.

`up` finds the room by itself (or makes one); `join` is told which by an invite
link. The steps they share are hivelane/agent_setup.py (hooks and agent files)
and hivelane/repo_connect.py (the daemon and the summary).
"""

from __future__ import annotations

import argparse
import os
from typing import Any, Optional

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


def up(args: argparse.Namespace) -> int:
    from hivelane import config as cfg

    root = project_root(args.root)
    port = resolve_port(args.port)
    room_flag, link = room_and_link(args.room) if args.room else (None, None)
    if args.relay:
        relay_flag: Optional[str] = normalize_relay(args.relay)
    elif link is not None and link.relay:
        relay_flag = normalize_relay(link.relay)
    else:
        relay_flag = None
    link_key = link.key if link is not None else None
    try:
        config = cfg.load_config(root, relay=relay_flag)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None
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
    repo_id, lookup_key_raw = repo_lookup_key_for(root)
    lookup_key = None if getattr(args, "no_repo_lookup", False) else lookup_key_raw
    try:
        remembered = cfg.room_of_checkout(root, repo_id)
        # Known only by the checkout: the repo got its identity after it joined.
        new_identity = remembered is not None and bool(repo_id) and cfg.remembered_room(repo_id) is None
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None
    existing_file = cfg.canonical_room(config.room) if config.room else None
    existing = existing_file or (remembered[0] if remembered is not None else None)
    effective_relay = config.relay
    relay_chosen = relay_flag is not None or bool(os.environ.get(cfg.RELAY_ENV, "").strip())
    created_room = False
    from_lookup = False
    on_file = project_file_values(root)
    # The room this run replaces, and whether it was end-to-end encrypted: its
    # replacement must be too, or the team would drop to cleartext unasked.
    replaced: Optional[str] = None
    replaced_e2e = False
    if room_flag is None and existing is not None:
        # A relay without --state forgets its rooms when it restarts. Rejoining
        # one that is gone can never work, and only its owner may be told.
        room_relay = config.relay
        if not existing_file and remembered is not None and not relay_chosen:
            room_relay = remembered[1]
        check_transport(room_relay, insecure)
        owner = config.owner_token(existing, relay=room_relay)
        if owner and owned_room_gone(room_relay, existing, owner):
            say(
                f"  {mark('info')} room {existing} no longer exists: the relay restarted, or nobody "
                "was in it for a while"
            )
            replaced = existing
            replaced_e2e = effective_e2e(config, existing, on_file)
            effective_relay = room_relay
            existing_file = remembered = None
    if room_flag is not None:
        room = room_flag
        if existing and existing != room:
            source_desc = (
                f"{cfg.PROJECT_FILE} says room {existing}"
                if existing_file
                else f"this repo is remembered in room {existing}"
            )
            if not cli_common.confirm(f"{source_desc}. Switch this repo to {room}?", assume_yes=args.yes):
                raise CommandFailed(f"kept room {existing}; nothing else changed")
        say(f"  {mark('ok')} joining room {room}" + (f" (was {existing})" if existing and existing != room else ""))
        # A pasted invite link: its secrets go to the personal config only,
        # never .hivelane.toml (which is committed).
        if link is not None and link.invite:
            path = save_secret("invite_secrets", room, link.invite, effective_relay)
            say(f"  {mark('ok')} saved the invite from the link to {path}; you will be let in without waiting")
        if link is not None and link.key:
            warn_weak_key(link.key, f"the key for room {room}")
            path = save_secret("room_keys", room, link.key)
            say(f"  {mark('ok')} saved end-to-end room key for {room} to {path}")
    elif existing_file:
        room = existing_file
        say(f"  {mark('ok')} joining room {room} from {cfg.PROJECT_FILE}")
    elif remembered is not None:
        room, remembered_relay = remembered
        if not relay_chosen:
            effective_relay = remembered_relay
            check_transport(effective_relay, insecure)
        say(f"  {mark('ok')} joining remembered room {room} on {effective_relay}")
        owner = config.owner_token(room, relay=effective_relay)
        if new_identity and lookup_key is not None and owner:
            if bind_room_repo(effective_relay, room, owner, lookup_key):
                say(f"  {mark('ok')} room {room} now goes with this repo's new identity")
    else:
        looked_up = lookup_room_by_repo(effective_relay, lookup_key) if lookup_key is not None else None
        if looked_up is not None:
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
            room = looked_up
            from_lookup = True
            say(f"  {mark('info')} joining room {room} found for this repo; asking the owner to let you in")
        else:
            room, owner_token, invite_secret = create_room_with_owner(effective_relay, repo_key=lookup_key)
            created_room = True
            say(f"  {mark('ok')} created room {room} on {effective_relay}" + (f" to replace {replaced}" if replaced else ""))
            if replaced:
                say("      links to the old room are dead: send teammates the new one")
            if lookup_key is not None:
                say("      teammates who clone this repo will find it automatically")
            if owner_token:
                save_secret("owner_tokens", room, owner_token, effective_relay)
                say(
                    f"  {mark('ok')} you own room {room} (owner token saved to {cfg.personal_config_path()}); "
                    + (
                        "teammates you send the invite link come straight in, anyone with just the code waits for you"
                        if invite_secret
                        else "`hivelane room require-approval on` makes newcomers wait for you"
                    )
                )
            if invite_secret:
                save_secret("invite_secrets", room, invite_secret, effective_relay)

    save_project = bool(getattr(args, "save_project", False))
    e2e_flag = bool(getattr(args, "e2e", False))
    updates: dict[str, Any] = {}
    if save_project or ("room" in on_file and str(on_file.get("room", "")).upper() != room):
        if str(on_file.get("room", "")).upper() != room:
            updates["room"] = room
        if e2e_flag and on_file.get("e2e") is not True:
            updates["e2e"] = True
        # The relay is recorded when asked for, or when a new room lives on a
        # non-default relay: teammates can only join it there.
        if save_project and (relay_flag is not None or ("room" in updates and effective_relay != cfg.DEFAULT_RELAY)):
            if on_file.get("relay") != effective_relay:
                updates["relay"] = effective_relay
    if updates:
        try:
            path = cfg.write_project_config(root, **updates)
        except cfg.ConfigFileError as exc:
            raise ConfigError(str(exc)) from None
        say(
            f"  {mark('ok')} wrote {', '.join(updates)} to {display_path(path, root)} "
            "(commit it so teammates join the same room)"
        )
        if "room" in updates:
            say(
                f"  {mark('info')} the committed room code alone does not let anyone in: they wait for "
                "an owner's approval. Send teammates the invite link below instead."
            )

    # An explicit --name is remembered, or the next plain `hivelane up` would
    # quietly rename you back to your git identity.
    if args.name is not None and normalize_name(config.name or "") != name:
        try:
            path = cfg.write_personal_config(name=name)
        except cfg.ConfigFileError as exc:
            raise ConfigError(str(exc)) from None
        say(f"  {mark('ok')} saved name {name} to {path} (used in every repo)")

    relay_override = effective_relay if (relay_flag is not None or effective_relay != config.relay) else None
    if not created_room and config.owner_token(room, relay=effective_relay):
        # An owner's share link carries the relay's current invite secret
        # (it may have been rotated from the dashboard since).
        current_invite_secret(config, effective_relay, room)
    e2e_active = effective_e2e(config, room, on_file, explicit_e2e=e2e_flag or bool(link_key) or replaced_e2e)
    try:
        config = cfg.load_config(
            root,
            relay=relay_override,
            room=room,
            name=name,
            e2e=True if e2e_active else None,
        )
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None

    # A key is generated only for a room this run made e2e (it created the
    # room, or just enabled --e2e): anyone else is joining a team that already
    # has one, and a fresh key would silently split them from it.
    may_generate = created_room or e2e_flag or ("e2e" in updates)
    if config.e2e and ensure_room_key(config, room, may_generate=may_generate):
        # A key was just generated into the personal file: the registration
        # below must carry it.
        try:
            config = cfg.load_config(
                root,
                relay=relay_override,
                room=room,
                name=name,
                e2e=True,
            )
        except cfg.ConfigFileError as exc:
            raise ConfigError(str(exc)) from None

    try:
        cfg.remember_checkout(root, repo_id, room, config.relay)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None

    return connect_and_finish(
        args, root, port, config, name, name_source, svc, via_repo_lookup=from_lookup, created_room=created_room
    )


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

    if args.relay:
        relay_override: Optional[str] = normalize_relay(args.relay)
    elif target.relay:
        relay_override = normalize_relay(target.relay)
    else:
        relay_override = None

    try:
        config = cfg.load_config(root, relay=relay_override)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None
    insecure = bool(getattr(args, "insecure", False)) or config.insecure
    check_transport(config.relay, insecure)
    name, name_source = resolve_name(args.name, config.name, root)
    svc = cli_common.load_service()

    on_file = project_file_values(root)
    existing_file = cfg.canonical_room(config.room) if config.room else None
    if existing_file and existing_file != room and not cli_common.confirm(
        f"{cfg.PROJECT_FILE} says room {existing_file}. Join {room} instead?",
        assume_yes=args.yes,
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

    if args.name is not None and normalize_name(config.name or "") != name:
        try:
            path = cfg.write_personal_config(name=name)
        except cfg.ConfigFileError as exc:
            raise ConfigError(str(exc)) from None
        say(f"  {mark('ok')} saved name {name} to {path} (used in every repo)")

    e2e_active = effective_e2e(config, room, on_file, explicit_e2e=bool(target.key))
    try:
        config = cfg.load_config(
            root,
            relay=relay_override,
            room=room,
            name=name,
            e2e=True if e2e_active else None,
        )
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None

    if config.e2e:
        ensure_room_key(config, room, may_generate=False)

    repo_id = room_config.repo_id_for_root(root)
    try:
        cfg.remember_checkout(root, repo_id, room, config.relay)
    except cfg.ConfigFileError as exc:
        raise ConfigError(str(exc)) from None

    return connect_and_finish(args, root, port, config, name, name_source, svc)
