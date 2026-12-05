#!/usr/bin/env python3
"""Builds what the demo store's instance gets from a deployment, without deploying.

    python rehearsal/render.py <output directory>

`make rehearse-demo-store` runs it and then `inside.sh`, in an Amazon Linux container. The
output directory receives:

- ``commands.sh``: the commands of the stack's Systems Manager association, taken from the
  synthesized template, with stand-ins for what only AWS knows (the bucket, the region,
  the secret, the store's address);
- ``assets/``: the three archives those commands fetch, packed from the working tree;
- ``commands-2.sh`` and one more archive: a second release, whose plugin has one more file;
- ``inside.sh`` and ``shims/``: the rehearsal itself and its stand-ins for the AWS CLI,
  systemd and swap.

The archives are packed here, not by the CDK: close to what a deployment uploads, and
enough to prove the commands and `provision.sh`, but not the same bytes.
"""

import fnmatch
import re
import shutil
import sys
import zipfile
from pathlib import Path
from typing import Any

import aws_cdk as cdk
from aws_cdk.assertions import Template

INFRA_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(INFRA_DIR))

from stacks.demo_store_stack import (  # noqa: E402
    PLUGIN_DIR,
    STORE_FILES_DIR,
    WORDPRESS_FILES_DIR,
    DemoStoreStack,
    plugin_excludes,
)

REHEARSAL_DIR = Path(__file__).resolve().parent
# No bundling and no asset staging: only the template is read.
CONTEXT = {"aws:cdk:bundling-stacks": [], "aws:cdk:disable-asset-staging": True}

# The rehearsal's store is reached inside its own container, over plain http.
SITE_URL = "http://localhost"
BUCKET = "rehearsal-assets"
SECOND_RELEASE = "2222222222222222"
SECOND_PLUGIN = "f" * 64 + ".zip"
# Left out of every archive, whatever the directory.
NEVER_PACKED = ["__pycache__", ".DS_Store", "Thumbs.db"]


def _resolve(node: Any) -> str:
    """A template value with its intrinsic functions worked out, AWS's parts made up."""
    if isinstance(node, str):
        return node
    if "Fn::Join" in node:
        separator, parts = node["Fn::Join"]
        return str(separator).join(_resolve(part) for part in parts)
    if "Fn::Sub" in node:
        return re.sub(
            r"cdk-[a-z0-9]+-assets-\$\{AWS::AccountId\}-\$\{AWS::Region\}", BUCKET, node["Fn::Sub"]
        )
    if node.get("Ref") == "AWS::Region":
        return "us-east-1"
    if "Ref" in node:
        return "arn:aws:secretsmanager:us-east-1:000000000000:secret:rehearsal"
    if "Fn::GetAtt" in node:
        return "rehearsal.invalid"
    raise ValueError(f"The rehearsal cannot work out {node}")


def association_commands() -> list[str]:
    stack = DemoStoreStack(cdk.App(context=CONTEXT), "Rehearsal")
    associations = Template.from_stack(stack).find_resources("AWS::SSM::Association")
    (association,) = associations.values()
    commands = [_resolve(line) for line in association["Properties"]["Parameters"]["commands"]]
    return [line.replace("https://rehearsal.invalid", SITE_URL) for line in commands]


def pack(source: Path, archive: Path, excludes: list[str]) -> None:
    """Zip a directory's contents, leaving out names that match a pattern at any depth."""
    patterns = [*excludes, *NEVER_PACKED]
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(source.rglob("*")):
            relative = path.relative_to(source)
            skipped = any(fnmatch.fnmatch(part, p) for part in relative.parts for p in patterns)
            if path.is_file() and not skipped:
                bundle.write(path, relative.as_posix())


def main(arguments: list[str]) -> int:
    if len(arguments) != 1:
        sys.stderr.write("usage: render.py <output directory>\n")
        return 2
    output = Path(arguments[0])
    assets = output / "assets"
    assets.mkdir(parents=True, exist_ok=True)

    commands = "\n".join(association_commands()) + "\n"
    keys = re.findall(rf"s3://{BUCKET}/([0-9a-f]{{64}}\.zip)", commands)
    sources = [(STORE_FILES_DIR, []), (WORDPRESS_FILES_DIR, []), (PLUGIN_DIR, plugin_excludes())]
    if len(keys) != len(sources):
        sys.stderr.write(f"Expected three archives in the commands, found {len(keys)}.\n")
        return 1
    for key, (source, excludes) in zip(keys, sources, strict=True):
        pack(source, assets / key, excludes)

    # The second release: the same plugin with one more file, under another name.
    releases = re.findall(r"/releases/([0-9a-f]{16})", commands)
    shutil.copy(assets / keys[2], assets / SECOND_PLUGIN)
    with zipfile.ZipFile(assets / SECOND_PLUGIN, "a") as bundle:
        bundle.writestr("second-release.txt", "second\n")
    second = commands.replace(releases[0], SECOND_RELEASE).replace(keys[2], SECOND_PLUGIN)

    (output / "commands.sh").write_text(commands, encoding="utf-8", newline="\n")
    (output / "commands-2.sh").write_text(second, encoding="utf-8", newline="\n")
    shutil.copy(REHEARSAL_DIR / "inside.sh", output / "inside.sh")
    shutil.copytree(REHEARSAL_DIR / "shims", output / "shims", dirs_exist_ok=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
