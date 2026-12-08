# Copyright (c) Microsoft Corporation.
# Licensed under the MIT License.

import subprocess


class GitHubCommandError(RuntimeError):
    def __init__(self, result: subprocess.CompletedProcess[str]):
        super().__init__(f"GitHub command failed: {result.stderr.strip()}")
        self.stdout = result.stdout


def gh(*arguments, body=None):
    result = subprocess.run(
        ["gh", *arguments], input=body, capture_output=True, text=True, check=False,
    )
    if result.returncode:
        raise GitHubCommandError(result)
    return result.stdout
