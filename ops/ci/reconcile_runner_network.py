"""Reconcile per-job networks and private daemon access without re-registering.

Input/output are piped Secret data and must never be printed to CI logs.
Runner credentials remain byte-for-byte; Secret values never reach logs.
"""
from __future__ import annotations

import base64
import json
import re
import sys


def automatic_network(config: str) -> str:
    lines = config.splitlines(keepends=True)
    sections = [index for index, line in enumerate(lines)
                if re.fullmatch(r"container:\s*(?:#[^\n]*)?\n?", line)]
    if len(sections) != 1:
        raise ValueError("Runner config must have one block-style container section")
    start = sections[0] + 1
    end = next((index for index in range(start, len(lines))
                if re.match(r"^[^\s#][^:]*:", lines[index])), len(lines))
    network = [index for index in range(start, end)
               if re.match(r"^  network:", lines[index])]
    if len(network) > 1:
        raise ValueError("Runner config contains duplicate container.network entries")
    if network:
        line = lines[network[0]]
        if re.fullmatch(r"  network:\s*(?:\"\"|'')\s*(?:#[^\n]*)?\n?", line):
            return config
        lines[network[0]] = '  network: ""\n'
    else:
        lines.insert(start, '  network: ""\n')
    return "".join(lines)


def secret_patch(secret: dict) -> dict | None:
    config = base64.b64decode(secret["data"]["config.yml"], validate=True).decode()
    updated = private_daemon(automatic_network(config))
    if updated == config:
        return None
    return {"data": {"config.yml": base64.b64encode(updated.encode()).decode()}}


def private_daemon(config: str) -> str:
    lines = config.splitlines(keepends=True)
    start = next(i for i, line in enumerate(lines)
                 if re.fullmatch(r"container:\s*(?:#[^\n]*)?\n?", line)) + 1
    end = next((i for i in range(start, len(lines)) if re.match(r"^[^\s#][^:]*:", lines[i])), len(lines))
    for key, value in (("docker_host", '"-"'), ("privileged", "false"), ("valid_volumes", "[]")):
        matches = [i for i in range(start, end) if re.match(rf"^  {key}:", lines[i])]
        if len(matches) > 1:
            raise ValueError(f"Duplicate container.{key}")
        if matches:
            index = matches[0]
            stop = index + 1
            while stop < end and (re.match(r"^    \S", lines[stop])
                                  or re.match(r"^  -\s", lines[stop])):
                stop += 1
            lines[index:stop] = [f"  {key}: {value}\n"]
            end -= stop - index - 1
        else:
            lines.insert(end, f"  {key}: {value}\n")
            end += 1
    # Remove the old global job env; the image job explicitly selects the
    # restricted build proxy, while runner process env points to the Unix socket.
    runner = [i for i, line in enumerate(lines) if re.match(r"^runner:", line)]
    if len(runner) > 1 or (runner and not re.fullmatch(r"runner:\s*(?:#[^\n]*)?\n?", lines[runner[0]])):
        raise ValueError("Runner section must be a single block")
    if runner:
        start = runner[0] + 1
        end = next((i for i in range(start, len(lines)) if re.match(r"^[^\s#][^:]*:", lines[i])), len(lines))
        envs = [i for i in range(start, end) if re.match(r"^  envs:", lines[i])]
        if len(envs) > 1:
            raise ValueError("Duplicate runner.envs")
        if envs and not re.fullmatch(r"  envs:\s*(?:\{\})?\s*(?:#[^\n]*)?\n?", lines[envs[0]]):
            raise ValueError("runner.envs must be a block or empty mapping")
        if envs and re.fullmatch(r"  envs:\s*(?:#[^\n]*)?\n?", lines[envs[0]]):
            start = envs[0] + 1
            stop = next((i for i in range(start, end) if re.match(r"^  \S", lines[i])), end)
            for index in reversed(range(start, stop)):
                if re.match(r"^    DOCKER_HOST:", lines[index]):
                    if index + 1 < stop and re.match(r"^      \S", lines[index + 1]):
                        raise ValueError("Docker host env must be scalar")
                    del lines[index]
                    stop -= 1
            if not any(re.match(r"^    \S", line) for line in lines[start:stop]):
                lines[envs[0]] = "  envs: {}\n"
    return "".join(lines)


if __name__ == "__main__":
    try:
        patch = secret_patch(json.load(sys.stdin))
    except (KeyError, ValueError, UnicodeDecodeError):
        print("Invalid runner connection config; refusing to alter credentials.", file=sys.stderr)
        raise SystemExit(1) from None
    if patch is not None:
        json.dump(patch, sys.stdout)
