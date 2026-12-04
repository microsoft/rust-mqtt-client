# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import subprocess


def gh(*arguments, body=None):
    result = subprocess.run(
        ["gh", *arguments], input=body, capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise RuntimeError(f"GitHub command failed: {result.stderr.strip()}")
    return result.stdout
